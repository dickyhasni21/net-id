"""Registry manifest clips.json — mendukung multi-repo & clip yang sudah dihapus di lokal."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from scripts.github_api import (
    DEFAULT_BRANCH,
    DEFAULT_OWNER,
    MAIN_REPO_NAME,
    raw_github_url,
)

ROOT_DIR = Path(__file__).resolve().parent.parent
MANIFEST_PATH = ROOT_DIR / "clips.json"

REPO_OWNER = DEFAULT_OWNER
REPO_NAME = MAIN_REPO_NAME
REPO_BRANCH = DEFAULT_BRANCH

IGNORED_DIRS = {
    ".git",
    ".github",
    ".venv",
    "venv",
    "__pycache__",
    "assets",
    "scripts",
    "raw_videos",
    "node_modules",
}

THUMB_CANDIDATES = ("thumb.jpg", "thumb.png", "thumb.webp", "poster.jpg", "poster.png")
PLAYLIST_PRIORITY = ("master.m3u8", "index.m3u8", "playlist.m3u8")


def _humanize_name(name: str) -> str:
    words = re.split(r"[-_\s]+", name.strip())
    return " ".join(w.capitalize() for w in words if w) or name


def _find_playlist(folder: Path) -> Path | None:
    for name in PLAYLIST_PRIORITY:
        candidate = folder / name
        if candidate.is_file():
            return candidate
    m3u8_files = sorted(folder.glob("*.m3u8"))
    return m3u8_files[0] if m3u8_files else None


def _parse_media_playlist(m3u8_path: Path) -> tuple[float, int]:
    """Return (duration_seconds, segment_count) from a media .m3u8 playlist."""
    try:
        text = m3u8_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return 0.0, 0

    lines = [line.strip() for line in text.splitlines() if line.strip()]

    if any(line.startswith("#EXT-X-STREAM-INF") for line in lines):
        for line in lines:
            if not line.startswith("#") and line.lower().endswith(".m3u8"):
                variant_path = (m3u8_path.parent / line).resolve()
                if variant_path.is_file():
                    return _parse_media_playlist(variant_path)
        return 0.0, 0

    duration = 0.0
    segments = 0
    for line in lines:
        if line.startswith("#EXTINF:"):
            raw = line.split(":", 1)[1].split(",", 1)[0].strip()
            try:
                duration += float(raw)
            except ValueError:
                pass
            segments += 1

    if segments == 0:
        segments = sum(
            1
            for line in lines
            if not line.startswith("#")
            and line.lower().endswith((".ts", ".m4s", ".aac"))
        )

    return round(duration, 2), segments


def _folder_stats(folder: Path) -> tuple[int, int]:
    """Return (total_bytes, file_count)."""
    total_bytes = 0
    file_count = 0
    for item in folder.rglob("*"):
        if item.is_file() and not item.name.startswith("."):
            file_count += 1
            try:
                total_bytes += item.stat().st_size
            except OSError:
                pass
    return total_bytes, file_count


def _format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def inspect_clip_folder(
    folder: Path,
    repo_full_name: str = f"{REPO_OWNER}/{REPO_NAME}",
    branch: str = REPO_BRANCH,
) -> dict[str, Any]:
    """Bangun metadata 1 clip dari folder HLS lokal."""
    playlist = _find_playlist(folder)
    if playlist is None:
        raise FileNotFoundError(f"Tidak ditemukan file .m3u8 di: {folder}")

    folder_name = folder.name
    meta_path = folder / "meta.json"
    meta: dict[str, Any] = {}
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            meta = {}

    duration_sec, segment_count = _parse_media_playlist(playlist)
    size_bytes, file_count = _folder_stats(folder)

    src_rel = f"{folder_name}/{playlist.relative_to(folder).as_posix()}"
    thumb_rel: str | None = None
    for candidate_name in THUMB_CANDIDATES:
        cand = folder / candidate_name
        if cand.is_file():
            thumb_rel = f"{folder_name}/{candidate_name}"
            break

    owner, repo_short = repo_full_name.split("/", 1)
    remote_url = raw_github_url(owner, repo_short, branch, src_rel)
    remote_thumb = (
        raw_github_url(owner, repo_short, branch, thumb_rel) if thumb_rel else None
    )

    # Kumpulkan metadata subtitle WebVTT (.vtt) dari meta.json atau fallback scan folder subs/
    subtitles_out: list[dict[str, Any]] = []
    meta_subs = meta.get("subtitles")
    if isinstance(meta_subs, list) and meta_subs:
        for s in meta_subs:
            if not isinstance(s, dict):
                continue
            rel_file = str(s.get("file") or "").lstrip("/")
            if not rel_file:
                continue
            if not (folder / Path(*rel_file.split("/"))).is_file():
                continue
            sub_src = f"{folder_name}/{rel_file}"
            subtitles_out.append(
                {
                    "id": str(s.get("id") or Path(rel_file).stem),
                    "lang": str(s.get("lang") or "und"),
                    "label": str(s.get("label") or _humanize_name(Path(rel_file).stem)),
                    "src": sub_src,
                    "remoteUrl": raw_github_url(owner, repo_short, branch, sub_src),
                    "default": bool(s.get("default", False)),
                }
            )
    else:
        subs_dir = folder / "subs"
        if subs_dir.is_dir():
            for idx, vtt_file in enumerate(sorted(subs_dir.glob("*.vtt"), key=lambda p: p.name.lower())):
                sub_src = f"{folder_name}/subs/{vtt_file.name}"
                subtitles_out.append(
                    {
                        "id": vtt_file.stem,
                        "lang": "und",
                        "label": _humanize_name(vtt_file.stem),
                        "src": sub_src,
                        "remoteUrl": raw_github_url(owner, repo_short, branch, sub_src),
                        "default": idx == 0,
                    }
                )

    stat = playlist.stat()
    default_created = datetime.fromtimestamp(
        stat.st_mtime, tz=timezone.utc
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    entry: dict[str, Any] = {
        "id": folder_name,
        "folder": folder_name,
        "title": str(meta.get("title") or _humanize_name(folder_name)),
        "description": str(meta.get("description") or ""),
        "tags": list(meta.get("tags") or []),
        "repo": repo_full_name,
        "branch": branch,
        "src": src_rel,
        "remoteUrl": remote_url,
        "thumbnail": thumb_rel,
        "remoteThumbnail": remote_thumb,
        "duration": duration_sec,
        "durationLabel": _format_duration(duration_sec),
        "segments": segment_count,
        "fileCount": file_count,
        "sizeMB": round(size_bytes / (1024 * 1024), 2),
        "createdAt": str(meta.get("createdAt") or default_created),
    }
    if subtitles_out:
        entry["subtitles"] = subtitles_out
    return entry


def make_manifest_payload(clips: list[dict[str, Any]]) -> dict[str, Any]:
    ordered = sorted(clips, key=lambda c: str(c.get("id", "")).lower())
    return {
        "repo": {
            "owner": REPO_OWNER,
            "name": REPO_NAME,
            "branch": REPO_BRANCH,
            "pagesUrl": f"https://{REPO_OWNER}.github.io/{REPO_NAME}/",
            "rawUrl": f"https://raw.githubusercontent.com/{REPO_OWNER}/{REPO_NAME}/{REPO_BRANCH}/",
            "githubUrl": f"https://github.com/{REPO_OWNER}/{REPO_NAME}",
        },
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "count": len(ordered),
        "clips": ordered,
    }


def load_manifest(manifest_path: Path = MANIFEST_PATH) -> dict[str, Any]:
    if manifest_path.is_file():
        try:
            return json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    return make_manifest_payload([])


def save_manifest(
    clips: list[dict[str, Any]],
    manifest_path: Path = MANIFEST_PATH,
) -> dict[str, Any]:
    payload = make_manifest_payload(clips)
    manifest_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return payload


def upsert_clip_in_list(
    existing_clips: list[dict[str, Any]],
    clip_entry: dict[str, Any],
) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {
        str(c.get("id")): c for c in existing_clips if c.get("id")
    }
    by_id[str(clip_entry["id"])] = clip_entry
    return list(by_id.values())


def build_manifest(
    root_dir: Path = ROOT_DIR,
    manifest_path: Path = MANIFEST_PATH,
    preserve_remote: bool = True,
) -> dict[str, Any]:
    """Scan folder HLS lokal di root repo dan gabungkan dengan entry remote yang sudah ada."""
    existing_map: dict[str, dict[str, Any]] = {}
    if preserve_remote:
        current = load_manifest(manifest_path)
        for item in current.get("clips", []):
            cid = item.get("id")
            if cid:
                # Lengkapi remoteUrl untuk entry lama jika belum ada
                repo_full = item.get("repo") or f"{REPO_OWNER}/{REPO_NAME}"
                branch = item.get("branch") or REPO_BRANCH
                owner, rname = repo_full.split("/", 1)
                if not item.get("remoteUrl") and item.get("src"):
                    item["remoteUrl"] = raw_github_url(owner, rname, branch, item["src"])
                if not item.get("remoteThumbnail") and item.get("thumbnail"):
                    item["remoteThumbnail"] = raw_github_url(owner, rname, branch, item["thumbnail"])
                if isinstance(item.get("subtitles"), list):
                    for sub in item["subtitles"]:
                        if isinstance(sub, dict) and not sub.get("remoteUrl") and sub.get("src"):
                            sub["remoteUrl"] = raw_github_url(owner, rname, branch, sub["src"])
                item["repo"] = repo_full
                item["branch"] = branch
                existing_map[cid] = item

    for entry in sorted(root_dir.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir():
            continue
        if entry.name.startswith(".") or entry.name.lower() in IGNORED_DIRS:
            continue
        if _find_playlist(entry) is None:
            continue

        prev = existing_map.get(entry.name, {})
        repo_full = prev.get("repo") or f"{REPO_OWNER}/{REPO_NAME}"
        branch = prev.get("branch") or REPO_BRANCH
        existing_map[entry.name] = inspect_clip_folder(
            entry, repo_full_name=repo_full, branch=branch
        )

    return save_manifest(list(existing_map.values()), manifest_path=manifest_path)


if __name__ == "__main__":
    result = build_manifest()
    print(f"Manifest diperbarui: {MANIFEST_PATH} ({result['count']} clip)")
    for item in result["clips"]:
        print(
            f"  - [{item['folder']}] {item['title']} | {item['durationLabel']} "
            f"| {item['segments']} segmen | {item['sizeMB']} MB | repo: {item['repo']}"
        )
