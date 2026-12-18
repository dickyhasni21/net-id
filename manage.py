"""CLI Python super simple untuk konversi HLS, multi-repo upload aman (batched), & hemat disk lokal.

Pemakaian utama (1 perintah = convert HLS -> upload aman per batch ke filem-data-N -> update clips.json -> hapus lokal):
    python manage.py "video.mp4" -f "nama folder"

Opsi berguna:
    --keep-local         Simpan juga folder HLS di lokal setelah upload
    --no-push            Konversi lokal saja tanpa upload ke GitHub
    --batch-files 25     Maks jumlah file per batch API (default: 25)
    --batch-mb 35        Maks MB per batch API (default: 35)
    --max-repo-mb 700    Batas MB per repo sebelum auto buat repo baru (default: 700)

Perintah tambahan:
    python manage.py serve                  # Preview lokal (auto play lokal / fallback repo)
    python manage.py list                   # Lihat semua clip & repo penyimpanannya
    python manage.py status                 # Cek kapasitas repo filem-data-* & disk lokal
    python manage.py sync                   # Sinkronkan clips.json terbaru dari GitHub
    python manage.py delete -f "nama"       # Hapus clip dari repo & clips.json
    python manage.py cleanup                # Hapus folder clip lokal yang sudah ada di GitHub
    python manage.py scan                   # Scan folder lokal & gabungkan ke clips.json
    python manage.py push-player -m "msg"   # Push update kode player/script (bukan video)
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path
from urllib.parse import quote

from scripts.build_manifest import (
    IGNORED_DIRS,
    MANIFEST_PATH,
    REPO_BRANCH,
    REPO_NAME,
    REPO_OWNER,
    ROOT_DIR,
    build_manifest,
    inspect_clip_folder,
    load_manifest,
    make_manifest_payload,
    save_manifest,
    upsert_clip_in_list,
)
from scripts.convert_to_hls import (
    _format_hms,
    convert_video_to_hls,
    create_sample_clip,
    resolve_video_input,
    sanitize_folder_name,
)
from scripts.subtitles import convert_and_bundle_subtitles
from scripts.deploy_git import enable_github_pages, push_player_only
from scripts.github_api import (
    DATA_REPO_PREFIX,
    DEFAULT_BRANCH,
    MAX_BATCH_FILES,
    MAX_BATCH_MB,
    MAX_REPO_FILES,
    MAX_REPO_MB,
    GitHubAPIClient,
)
from scripts.serve import run_server
from scripts.turbo_upload import (
    TURBO_MAX_BATCH_FILES,
    TURBO_MAX_BATCH_MB,
    upload_folder_turbo,
)

SUBCOMMANDS = {
    "resume",
    "preview",
    "watch",
    "serve",
    "list",
    "status",
    "sync",
    "delete",
    "cleanup",
    "scan",
    "sample",
    "push-player",
    "pages",
}

STATE_FILENAME = ".upload_state.json"


def _load_upload_state(folder_dir: Path) -> dict:
    state_path = folder_dir / STATE_FILENAME
    if state_path.is_file():
        try:
            return json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def _save_upload_state(folder_dir: Path, state: dict) -> None:
    state_path = folder_dir / STATE_FILENAME
    state_path.write_text(
        json.dumps(state, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _find_partial_repo_for_folder(gh: GitHubAPIClient, folder_name: str) -> tuple[str, str] | None:
    """Cari apakah sudah ada batch parsial dari folder_name di salah satu repo filem-data-*."""
    prefix = f"{folder_name}/"
    for repo in reversed(gh.list_data_repos(prefix=DATA_REPO_PREFIX)):
        name = repo["name"]
        branch = repo.get("default_branch") or DEFAULT_BRANCH
        _, tree_sha = gh.get_branch_head(name, branch)
        blobs = gh.get_repo_tree_blobs(name, tree_sha)
        if any(p.startswith(prefix) for p in blobs):
            return name, branch
    return None


def _upload_clip_and_register(
    out_dir: Path,
    *,
    target_repo: str | None = None,
    keep_local: bool = False,
    upload_mode: str = "turbo",
    max_batch_files: int | None = None,
    max_batch_mb: float | None = None,
    max_repo_mb: float = MAX_REPO_MB,
    max_repo_files: int = MAX_REPO_FILES,
) -> dict:
    """Upload folder HLS ke repo data (turbo biner / API), update clips.json di repo utama, lalu hapus lokal."""
    gh = GitHubAPIClient(owner=REPO_OWNER)

    eff_batch_files = max_batch_files or (
        TURBO_MAX_BATCH_FILES if upload_mode == "turbo" else MAX_BATCH_FILES
    )
    eff_batch_mb = max_batch_mb or (
        TURBO_MAX_BATCH_MB if upload_mode == "turbo" else MAX_BATCH_MB
    )

    # 1. Baca clips.json terbaru dari repo utama agar clip lama tidak hilang
    remote_manifest, remote_sha = gh.fetch_remote_json(REPO_NAME, "clips.json", REPO_BRANCH)
    base_clips = list((remote_manifest or load_manifest()).get("clips", []))

    existing_entry = next((c for c in base_clips if c.get("id") == out_dir.name), None)
    existing_repo = existing_entry.get("repo") if existing_entry else None

    # 2. Hitung ukuran & jumlah file clip ini
    temp_info = inspect_clip_folder(out_dir)
    clip_mb = float(temp_info["sizeMB"])
    clip_files = int(temp_info["fileCount"])

    # 3. Pilih repo tujuan (kunci dari .upload_state.json / batch parsial jika resume)
    state = _load_upload_state(out_dir)
    locked_repo = state.get("repo")
    locked_branch = state.get("branch")

    if target_repo:
        repo_short = target_repo.split("/", 1)[1] if "/" in target_repo else target_repo
        branch = DEFAULT_BRANCH
    elif locked_repo:
        repo_short = locked_repo.split("/", 1)[1] if "/" in locked_repo else locked_repo
        branch = locked_branch or DEFAULT_BRANCH
        print(f"[Resume] Melanjutkan ke repo terkunci: {REPO_OWNER}/{repo_short}")
    else:
        partial = _find_partial_repo_for_folder(gh, out_dir.name)
        if partial:
            repo_short, branch = partial
            print(f"[Resume] Ditemukan upload parsial sebelumnya di: {REPO_OWNER}/{repo_short}")
        else:
            repo_short, branch = gh.select_or_create_data_repo(
                clip_size_mb=clip_mb,
                clip_file_count=clip_files,
                existing_repo=existing_repo,
                max_repo_mb=max_repo_mb,
                max_repo_files=max_repo_files,
            )

    repo_full = f"{REPO_OWNER}/{repo_short}"
    state.update({"folder": out_dir.name, "repo": repo_full, "branch": branch, "converted": True})
    _save_upload_state(out_dir, state)
    mode_label = "TURBO (biner git push)" if upload_mode == "turbo" else "API (REST blobs)"
    print(
        f"[Target] Repo: {repo_full} (branch: {branch}) | Mode: {mode_label} | "
        f"Batch aman: <= {eff_batch_files} file & <= {eff_batch_mb:.0f} MB",
        flush=True,
    )

    # 4. Upload aman per batch
    try:
        if upload_mode == "turbo":
            upload_folder_turbo(
                gh=gh,
                local_folder=out_dir,
                remote_folder_name=out_dir.name,
                repo_name=repo_short,
                branch=branch,
                max_batch_files=eff_batch_files,
                max_batch_mb=eff_batch_mb,
            )
        else:
            gh.upload_folder_batched(
                local_folder=out_dir,
                remote_folder_name=out_dir.name,
                repo_name=repo_short,
                branch=branch,
                max_batch_files=eff_batch_files,
                max_batch_mb=eff_batch_mb,
            )
    except KeyboardInterrupt:
        print(
            f"\n[Dijeda] Upload '{out_dir.name}' dihentikan aman (Ctrl+C). "
            f"Batch yang sudah selesai tetap tersimpan di {repo_full}."
        )
        print(f'Untuk lanjut lain waktu tanpa convert ulang:\n  python manage.py resume -f "{out_dir.name}"')
        raise SystemExit(130)

    # 5. Update clips.json (selalu ambil SHA & isi terbaru right before put agar aman dari konflik)
    fresh_manifest, fresh_sha = gh.fetch_remote_json(REPO_NAME, "clips.json", REPO_BRANCH)
    latest_clips = list((fresh_manifest or load_manifest()).get("clips", []))
    clip_entry = inspect_clip_folder(out_dir, repo_full_name=repo_full, branch=branch)
    merged_clips = upsert_clip_in_list(latest_clips, clip_entry)
    payload = save_manifest(merged_clips)
    content_bytes = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    gh.put_remote_file(
        repo_name=REPO_NAME,
        file_path="clips.json",
        content_bytes=content_bytes,
        message=f"Register HLS clip: {out_dir.name} ({repo_short})",
        branch=REPO_BRANCH,
        sha=fresh_sha,
    )
    print(f"[Manifest] clips.json di {REPO_OWNER}/{REPO_NAME} diperbarui ({payload['count']} clip).")

    # 6. Auto-hapus folder lokal agar hardisk tidak penuh
    if not keep_local:
        shutil.rmtree(out_dir)
        print(f"[Clean] Folder lokal '{out_dir.name}/' dihapus otomatis (hemat {clip_mb:.2f} MB di PC).")
    else:
        print(f"[Keep] Folder lokal '{out_dir.name}/' tetap dipertahankan (--keep-local).")

    enc = quote(out_dir.name)
    print("\n=== SELESAI ===")
    print(f"  Data Repo  : https://github.com/{repo_full}/tree/{branch}/{enc}")
    print(f"  Player URL : https://{REPO_OWNER}.github.io/{REPO_NAME}/?clip={enc}")
    return clip_entry


def _run_direct_convert(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog='python manage.py "video.mp4" -f "nama folder"',
        description="Konversi video ke HLS, upload aman per batch ke multi-repo GitHub, lalu bersihkan lokal.",
    )
    parser.add_argument("video", type=Path, help="Path file video (.mp4, .mkv, dll) ATAU folder berisi video + .srt")
    parser.add_argument("-f", "--folder", help="Nama folder tujuan (default: nama file video)")
    parser.add_argument("--title", help="Judul clip di player (default: nama folder)")
    parser.add_argument("--desc", default="", help="Deskripsi singkat clip")
    parser.add_argument("--tags", default="", help="Tag dipisah koma (opsional)")
    parser.add_argument(
        "--chunk-mb",
        type=float,
        default=3.0,
        help="Target ukuran tiap segmen .ts dalam MB agar streaming lancar (default: 3.0 MB)",
    )
    parser.add_argument(
        "--segment-time",
        type=int,
        default=None,
        help="Paksa durasi per segmen .ts (detik). Kosongkan = otomatis hitung dari --chunk-mb.",
    )
    parser.add_argument("--crf", type=int, default=None, help="Aktifkan re-encode H.264 dengan CRF tertentu (misal 23)")
    parser.add_argument("--max-height", type=int, default=None, help="Aktifkan re-encode & resize tinggi maksimal (misal 720)")
    parser.add_argument("--reencode", action="store_true", help="Paksa re-encode video (default: -c copy potong cepat)")
    parser.add_argument("--repo", help="Paksa upload ke nama repo tertentu (opsional)")
    parser.add_argument(
        "--upload-mode",
        choices=["turbo", "api"],
        default="turbo",
        help="Mode upload: turbo (default, biner 3-5x lebih cepat) atau api (REST blobs)",
    )
    parser.add_argument("--batch-files", type=int, default=None, help="Maks file per batch (default turbo: 50, api: 25)")
    parser.add_argument("--batch-mb", type=float, default=None, help="Maks MB per batch (default turbo: 150, api: 35)")
    parser.add_argument("--max-repo-mb", type=float, default=MAX_REPO_MB, help=f"Batas MB per repo data (default: {MAX_REPO_MB})")
    parser.add_argument("--max-repo-files", type=int, default=MAX_REPO_FILES, help=f"Batas file per repo data (default: {MAX_REPO_FILES})")
    parser.add_argument("--keep-local", action="store_true", help="Jangan hapus folder HLS lokal setelah upload")
    parser.add_argument("--no-push", action="store_true", help="Konversi lokal saja tanpa upload ke GitHub")
    parser.add_argument("--force-convert", action="store_true", help="Paksa convert ulang FFmpeg walau hasil lokal sudah ada")

    args = parser.parse_args(argv)
    tags = [t.strip() for t in args.tags.split(",") if t.strip()]

    src, sub_search_dir, dir_suggested_name = resolve_video_input(args.video)
    target_folder = sanitize_folder_name(args.folder or dir_suggested_name or src.stem)
    out_dir = ROOT_DIR / target_folder
    existing_state = _load_upload_state(out_dir)

    can_resume_existing = (
        not args.force_convert
        and out_dir.is_dir()
        and (out_dir / "index.m3u8").is_file()
        and existing_state.get("converted") is True
        and src.is_file()
        and existing_state.get("sourceSize") == src.stat().st_size
        and existing_state.get("sourceMtime") == src.stat().st_mtime
    )

    if can_resume_existing:
        print(
            f"[Resume] Hasil konversi '{target_folder}/' dari file sumber yang sama sudah selesai -> "
            "skip FFmpeg, refresh subtitle .srt -> .vtt, lalu lanjut upload!"
        )
        bundled_subs = convert_and_bundle_subtitles(src, out_dir, search_dir=sub_search_dir)
        meta_file = out_dir / "meta.json"
        if meta_file.is_file():
            try:
                existing_meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing_meta = {}
        else:
            existing_meta = {"title": args.title or target_folder, "description": args.desc, "tags": tags}
        existing_meta["subtitles"] = bundled_subs
        meta_file.write_text(json.dumps(existing_meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    else:
        try:
            out_dir = convert_video_to_hls(
                input_path=args.video,
                folder_name=args.folder or dir_suggested_name,
                title=args.title,
                description=args.desc,
                tags=tags,
                segment_time=args.segment_time,
                chunk_mb=args.chunk_mb,
                crf=args.crf,
                max_height=args.max_height,
                reencode=args.reencode,
                overwrite=True,
                force_convert=args.force_convert,
            )
        except KeyboardInterrupt:
            return 130

        stat = src.stat()
        _save_upload_state(
            out_dir,
            {
                "folder": out_dir.name,
                "sourceVideo": str(src),
                "sourceSize": stat.st_size,
                "sourceMtime": stat.st_mtime,
                "converted": True,
            },
        )

    if args.no_push:
        build_manifest(preserve_remote=True)
        print(f"[OK] Disimpan lokal di '{out_dir.name}/' (skip upload karena --no-push).")
        return 0

    _upload_clip_and_register(
        out_dir,
        target_repo=args.repo,
        keep_local=args.keep_local,
        upload_mode=args.upload_mode,
        max_batch_files=args.batch_files,
        max_batch_mb=args.batch_mb,
        max_repo_mb=args.max_repo_mb,
        max_repo_files=args.max_repo_files,
    )
    return 0


def _cmd_preview(folder_name: str, repo_override: str | None = None, publish: bool = True) -> None:
    """Buat playlist preview live dari segmen .ts yang SUDAH ter-upload di repo data (read-only terhadap repo data!)."""
    import math
    from datetime import datetime, timezone
    from scripts.build_manifest import _format_duration
    from scripts.convert_to_hls import _parse_m3u8_entries
    from scripts.github_api import raw_github_url

    target = sanitize_folder_name(folder_name)
    gh = GitHubAPIClient(owner=REPO_OWNER)

    if repo_override:
        repo_short = repo_override.split("/", 1)[1] if "/" in repo_override else repo_override
        branch = DEFAULT_BRANCH
    else:
        found = _find_partial_repo_for_folder(gh, target)
        if not found:
            raise RuntimeError(f"Belum ada segmen '{target}/' yang ter-upload di repo {DATA_REPO_PREFIX}*.")
        repo_short, branch = found

    _, tree_sha = gh.get_branch_head(repo_short, branch)
    blobs = gh.get_repo_tree_blobs(repo_short, tree_sha)
    prefix = f"{target}/"
    uploaded_ts = {
        p[len(prefix):] for p in blobs if p.startswith(prefix) and p.lower().endswith(".ts")
    }
    if not uploaded_ts:
        raise RuntimeError(f"Belum ada file .ts untuk '{target}/' di {REPO_OWNER}/{repo_short}.")

    # Ambil durasi akurat dari index.m3u8 lokal jika ada (read-only), else estimasi 8s/segmen
    local_m3u8 = ROOT_DIR / target / "index.m3u8"
    dur_map: dict[str, float] = {}
    if local_m3u8.is_file():
        entries, _ = _parse_m3u8_entries(local_m3u8)
        for e in entries:
            if e["type"] == "seg":
                dur_map[str(e["file"])] = float(e["duration"])

    ordered_ts = sorted(uploaded_ts)
    seg_durs = [dur_map.get(name, 8.0) for name in ordered_ts]
    target_dur = max(1, math.ceil(max(seg_durs)))
    total_dur = sum(seg_durs)

    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:6",
        f"#EXT-X-TARGETDURATION:{target_dur}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
    ]
    for name, dur in zip(ordered_ts, seg_durs):
        url = raw_github_url(REPO_OWNER, repo_short, branch, f"{target}/{name}")
        lines.append(f"#EXTINF:{dur:.6f},")
        lines.append(url)
    lines.append("#EXT-X-ENDLIST")

    previews_dir = ROOT_DIR / "previews"
    previews_dir.mkdir(exist_ok=True)
    m3u8_rel = f"previews/{target}.m3u8"
    (ROOT_DIR / m3u8_rel).write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Baca live_previews.json lokal
    lp_path = ROOT_DIR / "live_previews.json"
    existing_lp: list[dict] = []
    if lp_path.is_file():
        try:
            existing_lp = list(json.loads(lp_path.read_text(encoding="utf-8")).get("clips", []))
        except (OSError, json.JSONDecodeError):
            existing_lp = []

    repo_full = f"{REPO_OWNER}/{repo_short}"
    preview_entry = {
        "id": target,
        "folder": target,
        "title": f"{target} (Live Upload Preview — {len(ordered_ts)} ts)",
        "description": f"Preview live streaming langsung dari {repo_full} ({len(ordered_ts)} segmen .ts yang sudah ter-upload sejauh ini).",
        "tags": ["preview", "uploading", repo_short],
        "repo": repo_full,
        "branch": branch,
        "src": m3u8_rel,
        "remoteUrl": raw_github_url(REPO_OWNER, REPO_NAME, REPO_BRANCH, m3u8_rel),
        "thumbnail": None,
        "remoteThumbnail": None,
        "duration": round(total_dur, 2),
        "durationLabel": _format_duration(total_dur),
        "segments": len(ordered_ts),
        "sizeMB": 0,
        "createdAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    merged = upsert_clip_in_list(existing_lp, preview_entry)
    lp_payload = {
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "count": len(merged),
        "clips": merged,
    }
    lp_path.write_text(json.dumps(lp_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(
        f"[Preview] Dibuat {m3u8_rel} ({len(ordered_ts)} segmen .ts = {_format_duration(total_dur)}) "
        f"streaming langsung dari {repo_full}!"
    )

    if publish:
        push_player_only(message=f"Update live preview: {target} ({len(ordered_ts)} ts)")


def _cmd_watch(folder_name: str, total_ts: int | None, every_ts: int = 10) -> None:
    """Pantau read-only proses konversi FFmpeg yang sedang berjalan di terminal lain (tiap N ts + ETA)."""
    target = sanitize_folder_name(folder_name)
    folder = ROOT_DIR / target
    if not folder.is_dir():
        raise FileNotFoundError(f"Folder '{target}/' belum ditemukan.")

    print(
        f"[Watch] Memantau '{target}/' (update tiap {every_ts} ts, Ctrl+C untuk keluar tanpa mengganggu FFmpeg)...",
        flush=True,
    )
    last_reported = -1
    try:
        while True:
            ts_files = sorted(folder.glob("*.ts"))
            count = len(ts_files)
            if count > 0:
                oldest_mtime = min(f.stat().st_mtime for f in ts_files)
                newest_mtime = max(f.stat().st_mtime for f in ts_files)
                elapsed = max(1.0, time.time() - oldest_mtime)
                total_mb = sum(f.stat().st_size for f in ts_files) / (1024 * 1024)
                rate_per_sec = count / elapsed

                done_m3u8 = (folder / "index.m3u8").is_file() and (
                    "#EXT-X-ENDLIST" in (folder / "index.m3u8").read_text(encoding="utf-8", errors="ignore")
                )

                should_print = (
                    last_reported < 0
                    or done_m3u8
                    or (count - last_reported) >= every_ts
                )
                if should_print:
                    if total_ts and total_ts > 0:
                        pct = min(100.0, (count / total_ts) * 100.0)
                        rem = max(0, total_ts - count) / max(rate_per_sec, 1e-6)
                        eta_txt = "00:00" if done_m3u8 else _format_hms(rem)
                        print(
                            f"[Watch] {count}/{total_ts} ts ({pct:.1f}%) | "
                            f"{rate_per_sec*60:.1f} ts/mnt | Elapsed {_format_hms(elapsed)} | "
                            f"ETA {eta_txt} | {total_mb:.1f} MB",
                            flush=True,
                        )
                    else:
                        print(
                            f"[Watch] {count} ts | {rate_per_sec*60:.1f} ts/mnt | "
                            f"Elapsed {_format_hms(elapsed)} | {total_mb:.1f} MB",
                            flush=True,
                        )
                    last_reported = count

                if done_m3u8:
                    print("[Watch] Konversi HLS selesai (#EXT-X-ENDLIST ditemukan)!", flush=True)
                    return

                # Jika sudah lama tidak ada perubahan (folder mungkin sudah selesai & terhapus)
                if (time.time() - newest_mtime) > 300 and not folder.exists():
                    return
            time.sleep(2.0)
    except KeyboardInterrupt:
        print("\n[Watch] Pemantauan dihentikan (proses FFmpeg tetap berjalan).", flush=True)


def _cmd_list() -> None:
    manifest = load_manifest()
    clips = manifest.get("clips", [])
    print(f"Total clip terdaftar di clips.json: {len(clips)}")
    for idx, c in enumerate(clips, start=1):
        folder = c.get("folder") or c.get("id")
        has_local = (ROOT_DIR / folder).is_dir()
        loc_tag = "LOKAL+REPO" if has_local else "REPO ONLY"
        print(
            f"  {idx:2d}. {folder}/ | {c.get('durationLabel', '—')} | "
            f"{c.get('segments', 0)} segmen | {c.get('sizeMB', 0)} MB | "
            f"{c.get('repo', '?')} [{loc_tag}]"
        )


def _cmd_status() -> None:
    gh = GitHubAPIClient(owner=REPO_OWNER)
    data_repos = gh.list_data_repos(prefix=DATA_REPO_PREFIX)
    print(f"=== Status Multi-Repo ({REPO_OWNER}/{DATA_REPO_PREFIX}*) ===")
    if not data_repos:
        print("  Belum ada repo data (akan dibuat otomatis saat upload pertama).")
    for repo in data_repos:
        name = repo["name"]
        branch = repo.get("default_branch") or DEFAULT_BRANCH
        size_mb = float(repo.get("size", 0)) / 1024.0
        _, tree_sha = gh.get_branch_head(name, branch)
        file_count = len(gh.get_repo_tree_blobs(name, tree_sha))
        print(
            f"  - {REPO_OWNER}/{name}: {size_mb:.2f}/{MAX_REPO_MB:.0f} MB | "
            f"{file_count}/{MAX_REPO_FILES} file"
        )

    local_clip_bytes = 0
    local_folders: list[str] = []
    for entry in sorted(ROOT_DIR.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir() or entry.name.startswith(".") or entry.name.lower() in IGNORED_DIRS:
            continue
        if any(entry.glob("*.m3u8")):
            local_folders.append(entry.name)
            local_clip_bytes += sum(f.stat().st_size for f in entry.rglob("*") if f.is_file())

    print(f"\n=== Status Disk Lokal ({ROOT_DIR}) ===")
    print(
        f"  Folder clip lokal: {len(local_folders)} ({local_clip_bytes / (1024*1024):.2f} MB)"
        + (f" -> {', '.join(local_folders)}" if local_folders else "")
    )


def _cmd_sync() -> None:
    gh = GitHubAPIClient(owner=REPO_OWNER)
    remote_manifest, _ = gh.fetch_remote_json(REPO_NAME, "clips.json", REPO_BRANCH)
    if not remote_manifest:
        print("clips.json belum ada di repo remote.")
        return
    MANIFEST_PATH.write_text(
        json.dumps(remote_manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"[Sync] clips.json lokal disinkronkan dari {REPO_OWNER}/{REPO_NAME} ({remote_manifest.get('count', 0)} clip).")


def _cmd_delete(folder_name: str) -> None:
    target = sanitize_folder_name(folder_name)
    gh = GitHubAPIClient(owner=REPO_OWNER)
    remote_manifest, remote_sha = gh.fetch_remote_json(REPO_NAME, "clips.json", REPO_BRANCH)
    clips = list((remote_manifest or load_manifest()).get("clips", []))

    entry = next((c for c in clips if c.get("id") == target or c.get("folder") == target), None)
    if entry:
        repo_full = entry.get("repo") or f"{REPO_OWNER}/{REPO_NAME}"
        repo_short = repo_full.split("/", 1)[1]
        branch = entry.get("branch") or REPO_BRANCH
        deleted_count = gh.delete_remote_folder(repo_short, target, branch)
        print(f"[GitHub] Dihapus {deleted_count} file dari {repo_full}/{target}/")

        remaining = [c for c in clips if c.get("id") != entry.get("id")]
        payload = save_manifest(remaining)
        content_bytes = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        gh.put_remote_file(
            repo_name=REPO_NAME,
            file_path="clips.json",
            content_bytes=content_bytes,
            message=f"Remove HLS clip: {target}",
            branch=REPO_BRANCH,
            sha=remote_sha,
        )
        print(f"[Manifest] '{target}' dihapus dari clips.json.")
    else:
        print(f"[Info] '{target}' tidak ditemukan di clips.json.")

    local_dir = ROOT_DIR / target
    if local_dir.is_dir():
        shutil.rmtree(local_dir)
        print(f"[Local] Folder lokal '{target}/' ikut dihapus.")


def _cmd_cleanup() -> None:
    manifest = load_manifest()
    remote_ids = {c.get("folder") or c.get("id") for c in manifest.get("clips", [])}
    freed = 0
    removed: list[str] = []
    for entry in sorted(ROOT_DIR.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir() or entry.name.startswith(".") or entry.name.lower() in IGNORED_DIRS:
            continue
        if entry.name in remote_ids and any(entry.glob("*.m3u8")):
            freed += sum(f.stat().st_size for f in entry.rglob("*") if f.is_file())
            shutil.rmtree(entry)
            removed.append(entry.name)

    if removed:
        print(
            f"[Cleanup] Menghapus {len(removed)} folder lokal ({freed / (1024*1024):.2f} MB): "
            + ", ".join(removed)
        )
    else:
        print("[Cleanup] Sudah bersih — tidak ada folder clip lokal yang perlu dihapus.")


def _run_subcommand(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python manage.py")
    sub = parser.add_subparsers(dest="command", required=True)

    p_resume = sub.add_parser("resume", help="Lanjutkan upload folder HLS lokal tanpa convert ulang FFmpeg")
    p_resume.add_argument("-f", "--folder", required=True, help="Nama folder HLS lokal yang ingin dilanjutkan")
    p_resume.add_argument("--repo", help="Paksa repo tujuan (opsional)")
    p_resume.add_argument("--upload-mode", choices=["turbo", "api"], default="turbo")
    p_resume.add_argument("--batch-files", type=int, default=None)
    p_resume.add_argument("--batch-mb", type=float, default=None)
    p_resume.add_argument("--max-repo-mb", type=float, default=MAX_REPO_MB)
    p_resume.add_argument("--max-repo-files", type=int, default=MAX_REPO_FILES)
    p_resume.add_argument("--keep-local", action="store_true")

    p_prev = sub.add_parser("preview", help="Buat & tampilkan preview live dari segmen .ts yang sudah ter-upload")
    p_prev.add_argument("-f", "--folder", required=True, help="Nama folder clip yang sedang di-upload")
    p_prev.add_argument("--repo", default=None, help="Nama repo data (opsional, otomatis dideteksi)")
    p_prev.add_argument("--local-only", action="store_true", help="Jangan push ke GitHub Pages, simpan lokal saja")

    p_watch = sub.add_parser("watch", help="Pantau read-only progress konversi .ts & ETA yang sedang berjalan")
    p_watch.add_argument("-f", "--folder", required=True, help="Nama folder clip yang sedang dikonversi")
    p_watch.add_argument("--total", type=int, default=None, help="Estimasi total file .ts (misal 494)")
    p_watch.add_argument("--every", type=int, default=10, help="Interval laporan tiap berapa .ts (default: 10)")

    p_serve = sub.add_parser("serve", help="Jalankan server lokal (auto play lokal / fallback repo)")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--no-browser", action="store_true")

    sub.add_parser("list", help="Tampilkan daftar semua clip & lokasi reponya")
    sub.add_parser("status", help="Cek penggunaan kapasitas repo filem-data-* & disk lokal")
    sub.add_parser("sync", help="Ambil clips.json terbaru dari GitHub")

    p_del = sub.add_parser("delete", help="Hapus clip dari GitHub & clips.json")
    p_del.add_argument("-f", "--folder", required=True, help="Nama folder clip yang ingin dihapus")

    sub.add_parser("cleanup", help="Hapus folder clip lokal yang sudah aman di GitHub")
    sub.add_parser("scan", help="Scan folder HLS lokal & gabungkan ke clips.json")

    p_sample = sub.add_parser("sample", help="Buat sample clip HLS uji coba")
    p_sample.add_argument("-f", "--folder", default="sample-clip")
    p_sample.add_argument("--title", default="Sample Clip — Uji Coba HLS")
    p_sample.add_argument("--duration", type=int, default=12)
    p_sample.add_argument("--upload", action="store_true", help="Upload ke multi-repo via API")
    p_sample.add_argument("--keep-local", action="store_true")

    p_push = sub.add_parser("push-player", help="Git push update kode player/script ke repo utama")
    p_push.add_argument("-m", "--message", default="Update HLS player and Python toolkit")

    sub.add_parser("pages", help="Cek/aktifkan GitHub Pages")

    args = parser.parse_args(argv)

    if args.command == "resume":
        target = sanitize_folder_name(args.folder)
        out_dir = ROOT_DIR / target
        if not out_dir.is_dir() or not any(out_dir.glob("*.m3u8")):
            raise FileNotFoundError(
                f"Folder HLS '{target}/' tidak ditemukan atau konversi belum selesai (belum ada .m3u8)."
            )
        _upload_clip_and_register(
            out_dir,
            target_repo=args.repo,
            keep_local=args.keep_local,
            upload_mode=args.upload_mode,
            max_batch_files=args.batch_files,
            max_batch_mb=args.batch_mb,
            max_repo_mb=args.max_repo_mb,
            max_repo_files=args.max_repo_files,
        )
    elif args.command == "preview":
        _cmd_preview(args.folder, repo_override=args.repo, publish=not args.local_only)
    elif args.command == "watch":
        _cmd_watch(args.folder, total_ts=args.total, every_ts=args.every)
    elif args.command == "serve":
        run_server(host=args.host, port=args.port, open_browser=not args.no_browser)
    elif args.command == "list":
        _cmd_list()
    elif args.command == "status":
        _cmd_status()
    elif args.command == "sync":
        _cmd_sync()
    elif args.command == "delete":
        _cmd_delete(args.folder)
    elif args.command == "cleanup":
        _cmd_cleanup()
    elif args.command == "scan":
        data = build_manifest(preserve_remote=True)
        print(f"Manifest clips.json diperbarui: {data['count']} clip.")
    elif args.command == "sample":
        out_dir = create_sample_clip(
            folder_name=args.folder,
            title=args.title,
            duration=args.duration,
            overwrite=True,
        )
        if args.upload:
            _upload_clip_and_register(out_dir, keep_local=args.keep_local)
        else:
            build_manifest(preserve_remote=True)
    elif args.command == "push-player":
        push_player_only(message=args.message)
    elif args.command == "pages":
        enable_github_pages()

    return 0


def main(argv: list[str] | None = None) -> int:
    # Pastikan stdout/stderr aman untuk UTF-8 saat dipanggil via pipe di Windows
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help"}:
        print(__doc__.strip())
        return 0
    if args[0] in SUBCOMMANDS:
        return _run_subcommand(args)
    return _run_direct_convert(args)


if __name__ == "__main__":
    raise SystemExit(main())
