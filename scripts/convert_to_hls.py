"""Konversi video ke HLS (.m3u8 + .ts) dengan segmen adaptif, progress/ETA live, & auto-resume FFmpeg."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from scripts.build_manifest import IGNORED_DIRS, ROOT_DIR
from scripts.github_api import MAX_FILE_MB
from scripts.subtitles import VIDEO_EXTENSIONS, convert_and_bundle_subtitles

CONVERT_STATE_FILE = ".convert_state.json"


def resolve_video_input(input_path: Path) -> tuple[Path, Path, str | None]:
    """Resolve input berupa file video ATAU folder berisi 1 video + subtitle.

    Return (video_file, subtitle_search_dir, suggested_folder_name).
    """
    p = Path(input_path).resolve()
    if p.is_file():
        return p, p.parent, None
    if p.is_dir():
        videos = sorted(
            f for f in p.iterdir()
            if f.is_file() and f.suffix.lower() in VIDEO_EXTENSIONS
        )
        if not videos:
            raise FileNotFoundError(f"Tidak ditemukan file video di dalam folder: {p}")
        if len(videos) > 1:
            names = ", ".join(v.name for v in videos[:5])
            raise ValueError(
                f"Folder '{p.name}' berisi {len(videos)} file video ({names}). "
                "Gunakan vid.py untuk batch folder berisi banyak video, atau arahkan ke 1 file/folder video."
            )
        return videos[0], p, p.name
    raise FileNotFoundError(f"File atau folder video tidak ditemukan: {p}")


def _find_binary(name: str) -> str:
    exe_name = f"{name}.exe" if os.name == "nt" else name
    candidates: list[str] = []
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory:
            continue
        exe = Path(directory) / exe_name
        if exe.is_file():
            candidates.append(str(exe))

    for cand in candidates:
        parent = Path(cand).parent
        sibling = parent / ("ffprobe.exe" if os.name == "nt" else "ffprobe")
        if sibling.is_file() and "imagemagick" not in cand.lower():
            return cand

    for cand in candidates:
        if "imagemagick" not in cand.lower():
            return cand

    fallback = shutil.which(name)
    if fallback:
        return fallback
    raise RuntimeError(f"{name} tidak ditemukan di PATH. Pastikan FFmpeg sudah terpasang.")


def find_ffmpeg() -> str:
    return _find_binary("ffmpeg")


def find_ffprobe() -> str | None:
    try:
        return _find_binary("ffprobe")
    except RuntimeError:
        return None


def probe_video_info(input_path: Path) -> dict[str, Any]:
    """Ambil durasi, codec video, codec audio, dan ukuran file via ffprobe."""
    info: dict[str, Any] = {
        "duration": None,
        "vcodec": None,
        "acodec": None,
        "sizeBytes": input_path.stat().st_size if input_path.is_file() else 0,
    }
    ffprobe = find_ffprobe()
    if not ffprobe:
        return info
    res = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,codec_name",
            "-of",
            "json",
            str(input_path),
        ],
        text=True,
        capture_output=True,
    )
    if res.returncode != 0 or not res.stdout:
        return info
    try:
        data = json.loads(res.stdout)
        dur = float((data.get("format") or {}).get("duration") or 0)
        if dur > 0:
            info["duration"] = dur
        for st in data.get("streams") or []:
            ctype = st.get("codec_type")
            cname = (st.get("codec_name") or "").lower()
            if ctype == "video" and not info["vcodec"]:
                info["vcodec"] = cname
            elif ctype == "audio" and not info["acodec"]:
                info["acodec"] = cname
    except (ValueError, json.JSONDecodeError):
        pass
    return info


def probe_video_duration(input_path: Path) -> float | None:
    return probe_video_info(input_path).get("duration")


def choose_adaptive_segment_time(
    duration_sec: float | None,
    size_bytes: int = 0,
    target_chunk_mb: float = 3.0,
) -> int:
    """Hitung durasi segmen HLS (detik) agar ukuran tiap .ts mendekati target_chunk_mb (default ~3 MB)."""
    if duration_sec and duration_sec > 0 and size_bytes > 0:
        mb_per_sec = (size_bytes / (1024 * 1024)) / duration_sec
        if mb_per_sec > 0:
            raw_sec = target_chunk_mb / mb_per_sec
            # Clamp ke 2..10 detik (standar streaming HLS agar start & seek tetap responsif)
            max_sec = 10 if target_chunk_mb <= 6.0 else 20
            return max(2, min(max_sec, int(round(raw_sec))))
    return 6


def sanitize_folder_name(name: str) -> str:
    """Bersihkan nama folder dari karakter ilegal OS sambil mempertahankan spasi/huruf/angka."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", name.strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        raise ValueError("Nama folder tidak boleh kosong.")
    if cleaned.lower() in IGNORED_DIRS or cleaned.startswith("."):
        raise ValueError(f"Nama folder '{cleaned}' dicadangkan oleh sistem, gunakan nama lain.")
    return cleaned


def _format_hms(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _parse_ffmpeg_time(value: str) -> float | None:
    parts = value.strip().split(":")
    if len(parts) != 3:
        return None
    try:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    except ValueError:
        return None


def _parse_m3u8_entries(m3u8_path: Path) -> tuple[list[dict[str, Any]], bool]:
    """Parse daftar segmen valid & marker discontinuity dari file .m3u8.

    Return (entries, has_endlist).
    Tiap entry: {"type": "seg", "duration": float, "file": str} atau {"type": "discont"}.
    """
    if not m3u8_path.is_file():
        return [], False

    text = m3u8_path.read_text(encoding="utf-8", errors="ignore")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    has_endlist = any(line == "#EXT-X-ENDLIST" for line in lines)

    entries: list[dict[str, Any]] = []
    pending_dur: float | None = None
    pending_discont = False

    for line in lines:
        if line == "#EXT-X-DISCONTINUITY":
            pending_discont = True
        elif line.startswith("#EXTINF:"):
            raw = line.split(":", 1)[1].split(",", 1)[0].strip()
            try:
                pending_dur = float(raw)
            except ValueError:
                pending_dur = None
        elif not line.startswith("#") and pending_dur is not None:
            seg_path = m3u8_path.parent / line
            if seg_path.is_file() and seg_path.stat().st_size > 0:
                if pending_discont and any(e["type"] == "seg" for e in entries):
                    entries.append({"type": "discont"})
                pending_discont = False
                entries.append({"type": "seg", "duration": pending_dur, "file": line})
            pending_dur = None

    return entries, has_endlist


def _write_clean_m3u8(
    m3u8_path: Path,
    entries: list[dict[str, Any]],
    *,
    finished: bool,
    default_target_dur: int = 20,
) -> None:
    """Tulis ulang index.m3u8 standar VOD HLS yang rapi & valid."""
    seg_durs = [float(e["duration"]) for e in entries if e["type"] == "seg"]
    target_dur = max(1, math.ceil(max(seg_durs))) if seg_durs else default_target_dur

    out_lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:6",
        f"#EXT-X-TARGETDURATION:{target_dur}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        "#EXT-X-INDEPENDENT-SEGMENTS",
    ]
    for e in entries:
        if e["type"] == "discont":
            out_lines.append("#EXT-X-DISCONTINUITY")
        else:
            out_lines.append(f"#EXTINF:{float(e['duration']):.6f},")
            out_lines.append(str(e["file"]))

    if finished:
        out_lines.append("#EXT-X-ENDLIST")

    m3u8_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


def _cleanup_orphan_ts(out_dir: Path, valid_entries: list[dict[str, Any]]) -> int:
    """Hapus file .ts yang tidak tercatat (setengah tertulis akibat Ctrl+C)."""
    keep = {e["file"] for e in valid_entries if e["type"] == "seg"}
    removed = 0
    for ts_file in out_dir.glob("*.ts"):
        if ts_file.name not in keep:
            try:
                ts_file.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def _next_segment_number(entries: list[dict[str, Any]]) -> int:
    max_idx = -1
    for e in entries:
        if e["type"] != "seg":
            continue
        m = re.search(r"(\d+)\.ts$", str(e["file"]), re.IGNORECASE)
        if m:
            max_idx = max(max_idx, int(m.group(1)))
    return max_idx + 1


def _entries_total_duration(entries: list[dict[str, Any]]) -> float:
    return sum(float(e["duration"]) for e in entries if e["type"] == "seg")


def _entries_seg_count(entries: list[dict[str, Any]]) -> int:
    return sum(1 for e in entries if e["type"] == "seg")


def _load_convert_state(out_dir: Path) -> dict[str, Any]:
    p = out_dir / CONVERT_STATE_FILE
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def _save_convert_state(out_dir: Path, state: dict[str, Any]) -> None:
    (out_dir / CONVERT_STATE_FILE).write_text(
        json.dumps(state, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _run_ffmpeg_with_progress(
    cmd: list[str],
    out_dir: Path,
    duration_sec: float | None,
    est_segs: int,
    *,
    prior_ts: int = 0,
    prior_sec: float = 0.0,
    report_every_ts: int = 10,
) -> None:
    """Jalankan FFmpeg dan cetak progress + ETA (mulai di 1 ts baru, lalu tiap kelipatan report_every_ts)."""
    progress_cmd = [cmd[0], "-progress", "pipe:1", "-nostats", *cmd[1:]]

    proc = subprocess.Popen(
        progress_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="ignore",
        bufsize=1,
    )

    stderr_tail: deque[str] = deque(maxlen=60)

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            stderr_tail.append(line.rstrip())

    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_err.start()

    start_time = time.monotonic()
    first_report_done = False
    next_milestone = ((prior_ts // report_every_ts) + 1) * report_every_ts
    session_encoded_sec = 0.0

    def _print_progress(total_ts_done: int, is_final: bool = False) -> None:
        elapsed = max(0.001, time.monotonic() - start_time)
        ts_files = list(out_dir.glob("*.ts"))
        total_mb = 0.0
        for f in ts_files:
            try:
                total_mb += f.stat().st_size / (1024 * 1024)
            except OSError:
                pass

        cum_sec = prior_sec + session_encoded_sec
        if duration_sec and duration_sec > 0 and session_encoded_sec > 0:
            pct = 100.0 if is_final else min(99.9, (cum_sec / duration_sec) * 100.0)
            speed_x = session_encoded_sec / elapsed
            rem_sec = 0.0 if is_final else max(0.0, (duration_sec - cum_sec) / max(speed_x, 0.01))
            time_info = f"{cum_sec/60:.1f}/{duration_sec/60:.1f} mnt | {speed_x:.1f}x"
        else:
            pct = 100.0 if is_final else min(99.9, (total_ts_done / max(est_segs, 1)) * 100.0)
            new_ts = max(1, total_ts_done - prior_ts)
            rate = new_ts / elapsed
            rem_sec = 0.0 if is_final else (max(0, est_segs - total_ts_done) / max(rate, 1e-6))
            time_info = f"{rate*60:.1f} ts/mnt"

        eta_str = "00:00" if is_final else _format_hms(rem_sec)
        print(
            f"[FFmpeg] {total_ts_done}/{est_segs} ts ({pct:.1f}%) | {time_info} | "
            f"Elapsed {_format_hms(elapsed)} | ETA {eta_str} | {total_mb:.1f} MB",
            flush=True,
        )

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            if key == "out_time_us" and val.isdigit():
                session_encoded_sec = int(val) / 1_000_000.0
            elif key == "out_time" and session_encoded_sec == 0.0:
                parsed = _parse_ffmpeg_time(val)
                if parsed is not None:
                    session_encoded_sec = parsed
            elif key == "progress":
                ts_count_now = len(list(out_dir.glob("*.ts")))
                if val == "continue":
                    completed_ts = max(prior_ts, ts_count_now - 1)
                    if not first_report_done and completed_ts > prior_ts:
                        _print_progress(completed_ts, is_final=False)
                        first_report_done = True
                        if completed_ts >= next_milestone:
                            next_milestone = ((completed_ts // report_every_ts) + 1) * report_every_ts
                    elif completed_ts >= next_milestone:
                        _print_progress(completed_ts, is_final=False)
                        next_milestone = ((completed_ts // report_every_ts) + 1) * report_every_ts
                elif val == "end":
                    _print_progress(ts_count_now, is_final=True)

        proc.wait()
        t_err.join(timeout=2)
    except KeyboardInterrupt:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        raise

    if proc.returncode != 0:
        raise RuntimeError("FFmpeg gagal:\n" + "\n".join(stderr_tail))


def convert_video_to_hls(
    input_path: Path,
    folder_name: str | None = None,
    title: str | None = None,
    description: str = "",
    tags: list[str] | None = None,
    segment_time: int | None = None,
    chunk_mb: float = 3.0,
    crf: int | None = None,
    max_height: int | None = None,
    reencode: bool = False,
    overwrite: bool = True,
    force_convert: bool = False,
    report_every_ts: int = 10,
) -> Path:
    """Convert/remux file video menjadi HLS di <ROOT>/<folder_name>/ (default: -c copy super cepat!) + auto-konversi .srt -> .vtt."""
    src, sub_search_dir, dir_suggested_name = resolve_video_input(Path(input_path))

    target_folder = sanitize_folder_name(folder_name or dir_suggested_name or src.stem)
    clip_title = title or target_folder
    out_dir = ROOT_DIR / target_folder
    playlist_path = out_dir / "index.m3u8"
    part_playlist_path = out_dir / "part.m3u8"
    thumb_path = out_dir / "thumb.jpg"

    ffmpeg = find_ffmpeg()
    src_stat = src.stat()
    info = probe_video_info(src)
    duration_sec = info["duration"]
    vcodec = info["vcodec"]
    acodec = info["acodec"]

    # Tentukan mode: stream copy (-c copy) default jika video sudah h264 dan user tidak minta re-encode
    need_video_reencode = bool(
        reencode
        or crf is not None
        or max_height is not None
        or (vcodec not in {None, "h264"})
    )
    need_audio_reencode = bool(acodec is not None and acodec not in {"aac", "mp3"})
    use_full_copy = not need_video_reencode and not need_audio_reencode
    eff_crf = 23 if crf is None else crf

    chosen_seg = segment_time or choose_adaptive_segment_time(
        duration_sec, src_stat.st_size, target_chunk_mb=chunk_mb
    )
    est_segs = max(1, int(duration_sec / chosen_seg) + 1) if duration_sec else 1

    existing_entries: list[dict[str, Any]] = []
    resuming = False

    if out_dir.exists() and not force_convert:
        cstate = _load_convert_state(out_dir)
        same_source = (
            not cstate
            or (
                cstate.get("sourceSize") == src_stat.st_size
                and cstate.get("sourceMtime") == src_stat.st_mtime
            )
        )

        # Gabungkan sisa part.m3u8 jika sesi resume sebelumnya terhenti paksa
        base_entries, base_done = _parse_m3u8_entries(playlist_path)
        part_entries, _ = _parse_m3u8_entries(part_playlist_path)
        if part_entries:
            if base_entries:
                base_entries.append({"type": "discont"})
            base_entries.extend(part_entries)
            _write_clean_m3u8(playlist_path, base_entries, finished=False, default_target_dur=chosen_seg)
            try:
                part_playlist_path.unlink()
            except OSError:
                pass

        if same_source and base_done and _entries_seg_count(base_entries) > 0:
            print(
                f"[Resume] Konversi '{target_folder}/' sudah selesai 100% "
                f"({_entries_seg_count(base_entries)} segmen .ts) -> skip FFmpeg!",
                flush=True,
            )
            bundled_subs = convert_and_bundle_subtitles(src, out_dir, search_dir=sub_search_dir)
            meta_file = out_dir / "meta.json"
            if meta_file.is_file():
                try:
                    existing_meta = json.loads(meta_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    existing_meta = {}
            else:
                existing_meta = {"title": clip_title, "description": description, "tags": tags or []}
            existing_meta["subtitles"] = bundled_subs
            meta_file.write_text(json.dumps(existing_meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            return out_dir

        if same_source and _entries_seg_count(base_entries) > 0:
            existing_entries = base_entries
            resuming = True
            if cstate.get("segmentTime"):
                chosen_seg = int(cstate["segmentTime"])
                est_segs = max(1, int(duration_sec / chosen_seg) + 1) if duration_sec else est_segs
            removed = _cleanup_orphan_ts(out_dir, existing_entries)
            if removed:
                print(f"[Resume] Membersihkan {removed} file .ts setengah tertulis dari jeda sebelumnya.", flush=True)
        elif not overwrite:
            raise FileExistsError(
                f"Folder '{target_folder}' sudah ada. Gunakan --force-convert untuk menimpa."
            )
        else:
            print(f"[Info] Menimpa folder lama lokal: {target_folder}/", flush=True)
            shutil.rmtree(out_dir)
    elif out_dir.exists() and force_convert:
        print(f"[Info] Konversi ulang dari awal (--force-convert): {target_folder}/", flush=True)
        shutil.rmtree(out_dir)

    out_dir.mkdir(parents=True, exist_ok=True)
    _save_convert_state(
        out_dir,
        {
            "sourceVideo": str(src),
            "sourceSize": src_stat.st_size,
            "sourceMtime": src_stat.st_mtime,
            "segmentTime": chosen_seg,
            "mode": "copy" if use_full_copy else ("vcopy-aac" if not need_video_reencode else "reencode"),
            "crf": eff_crf if need_video_reencode else None,
            "maxHeight": max_height,
        },
    )

    prior_ts = _entries_seg_count(existing_entries)
    prior_sec = _entries_total_duration(existing_entries)
    next_start_num = _next_segment_number(existing_entries) if resuming else 0

    if duration_sec and prior_sec >= max(0.0, duration_sec - 1.0) and prior_ts > 0:
        _write_clean_m3u8(playlist_path, existing_entries, finished=True, default_target_dur=chosen_seg)
        print(f"[Resume] Semua segmen ({prior_ts} ts) sudah lengkap, menyelesaikan playlist!", flush=True)
    else:
        if duration_sec:
            src_mb = src_stat.st_size / (1024 * 1024)
            est_mb_per_ts = (src_mb / duration_sec) * chosen_seg if duration_sec > 0 else 0.0
            print(
                f"[Probe] Durasi {duration_sec/60:.1f} mnt ({src_mb:.1f} MB) | "
                f"Codec: {vcodec or '?'}/{acodec or '?'} -> segmen {chosen_seg}s "
                f"(~{est_mb_per_ts:.2f} MB/ts, estimasi ~{est_segs} file .ts)",
                flush=True,
            )

        segment_pattern = out_dir / "seg_%04d.ts"
        active_m3u8 = part_playlist_path if resuming else playlist_path

        cmd = [ffmpeg, "-y"]
        if resuming and prior_sec > 0:
            cmd.extend(["-ss", f"{prior_sec:.3f}"])
        cmd.extend(["-i", str(src), "-map", "0:v:0", "-map", "0:a?"])

        if use_full_copy:
            print("[Mode] STREAM COPY (-c copy) — potong cepat tanpa re-encode!", flush=True)
            cmd.extend(["-c", "copy"])
            if vcodec == "h264":
                cmd.extend(["-bsf:v", "h264_mp4toannexb"])
        elif not need_video_reencode:
            print(f"[Mode] VIDEO COPY + AUDIO AAC (video tidak di-reencode, audio {acodec} -> aac)", flush=True)
            cmd.extend(["-c:v", "copy"])
            if vcodec == "h264":
                cmd.extend(["-bsf:v", "h264_mp4toannexb"])
            cmd.extend(["-c:a", "aac", "-b:a", "128k", "-ac", "2"])
        else:
            reason = f"codec={vcodec}" if vcodec not in {None, "h264"} else "diminta user"
            print(f"[Mode] RE-ENCODE libx264 ({reason}, crf={eff_crf}, max_height={max_height or 'asli'})", flush=True)
            vf_filters: list[str] = []
            if max_height:
                vf_filters.append(f"scale=-2:'min({max_height},ih)'")
            cmd.extend(
                [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    str(eff_crf),
                    "-pix_fmt",
                    "yuv420p",
                    "-sc_threshold",
                    "0",
                    "-force_key_frames",
                    f"expr:gte(t,n_forced*{chosen_seg})",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                    "-ac",
                    "2",
                ]
            )
            if vf_filters:
                cmd.extend(["-vf", ",".join(vf_filters)])

        cmd.extend(
            [
                "-f",
                "hls",
                "-hls_time",
                str(chosen_seg),
                "-hls_list_size",
                "0",
                "-hls_segment_filename",
                str(segment_pattern),
            ]
        )
        if need_video_reencode:
            cmd.extend(["-hls_flags", "independent_segments"])
        if resuming and next_start_num > 0:
            cmd.extend(["-start_number", str(next_start_num)])
        cmd.append(str(active_m3u8))

        if resuming:
            print(
                f"[Resume FFmpeg] Melanjutkan '{target_folder}/' dari segmen #{next_start_num} "
                f"({prior_sec/60:.1f} mnt selesai, update tiap {report_every_ts} ts) ...",
                flush=True,
            )
        else:
            print(
                f"[FFmpeg] Mengonversi '{src.name}' -> '{target_folder}/' "
                f"(update di 1 ts lalu tiap {report_every_ts} ts) ...",
                flush=True,
            )

        try:
            _run_ffmpeg_with_progress(
                cmd=cmd,
                out_dir=out_dir,
                duration_sec=duration_sec,
                est_segs=est_segs,
                prior_ts=prior_ts,
                prior_sec=prior_sec,
                report_every_ts=report_every_ts,
            )
        except KeyboardInterrupt:
            # Simpan semua segmen selesai ke index.m3u8 (tanpa ENDLIST) agar nanti bisa lanjut persis di sini!
            new_entries, _ = _parse_m3u8_entries(active_m3u8)
            merged = list(existing_entries)
            if resuming and new_entries:
                if merged:
                    merged.append({"type": "discont"})
                merged.extend(new_entries)
            elif not resuming:
                merged = new_entries

            if merged:
                _write_clean_m3u8(playlist_path, merged, finished=False, default_target_dur=chosen_seg)
                _cleanup_orphan_ts(out_dir, merged)
            if part_playlist_path.is_file():
                try:
                    part_playlist_path.unlink()
                except OSError:
                    pass

            saved_count = _entries_seg_count(merged)
            saved_min = _entries_total_duration(merged) / 60.0
            print(
                f"\n[Checkpoint] Tersimpan {saved_count}/{est_segs} segmen .ts ({saved_min:.1f} mnt) di '{target_folder}/'.\n"
                f"Jalankan ulang perintah yang sama kapan saja untuk MELANJUTKAN dari segmen #{saved_count}!",
                flush=True,
            )
            raise

        # FFmpeg selesai 100% -> gabungkan dan tulis index.m3u8 final dengan #EXT-X-ENDLIST
        new_entries, _ = _parse_m3u8_entries(active_m3u8)
        final_entries = list(existing_entries)
        if resuming:
            if final_entries and new_entries:
                final_entries.append({"type": "discont"})
            final_entries.extend(new_entries)
        else:
            final_entries = new_entries

        _write_clean_m3u8(playlist_path, final_entries, finished=True, default_target_dur=chosen_seg)
        _cleanup_orphan_ts(out_dir, final_entries)
        if part_playlist_path.is_file():
            try:
                part_playlist_path.unlink()
            except OSError:
                pass

    # Validasi cepat ukuran setiap segmen .ts
    max_bytes = int(MAX_FILE_MB * 1024 * 1024)
    ts_files = sorted(out_dir.glob("*.ts"))
    oversized = [f for f in ts_files if f.stat().st_size > max_bytes]
    if oversized:
        names = ", ".join(f"{f.name} ({f.stat().st_size / (1024*1024):.1f} MB)" for f in oversized)
        raise RuntimeError(
            f"Ada segmen .ts melebihi batas aman {MAX_FILE_MB:.0f} MB: {names}. "
            f"Coba kecilkan --segment-time atau naikkan --crf."
        )

    # Extract thumbnail jika belum ada
    if not thumb_path.is_file():
        thumb_ts = "00:00:03" if (duration_sec and duration_sec > 5) else "00:00:01"
        thumb_cmd = [
            ffmpeg,
            "-y",
            "-ss",
            thumb_ts,
            "-i",
            str(src),
            "-frames:v",
            "1",
            "-vf",
            "scale=640:-2",
            "-q:v",
            "3",
            str(thumb_path),
        ]
        thumb_res = subprocess.run(thumb_cmd, text=True, capture_output=True)
        if thumb_res.returncode != 0 or not thumb_path.is_file():
            thumb_cmd[3] = "00:00:00"
            subprocess.run(thumb_cmd, text=True, capture_output=True)

    # Auto-deteksi & konversi seluruh subtitle (.srt / .vtt) di sebelah video menjadi WebVTT
    bundled_subs = convert_and_bundle_subtitles(src, out_dir, search_dir=sub_search_dir)

    meta = {
        "title": clip_title,
        "description": description,
        "tags": tags or [],
        "sourceFile": src.name,
        "segmentTime": chosen_seg,
        "subtitles": bundled_subs,
        "createdAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    (out_dir / "meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    total_mb = sum(
        p.stat().st_size for p in out_dir.rglob("*") if p.is_file() and not p.name.startswith(".")
    ) / (1024 * 1024)
    sub_note = f", {len(bundled_subs)} subtitle .vtt" if bundled_subs else ""
    print(
        f"[OK] Konversi selesai: {playlist_path} ({len(ts_files)} segmen .ts{sub_note}, total {total_mb:.2f} MB)",
        flush=True,
    )
    return out_dir


def create_sample_clip(
    folder_name: str = "sample-clip",
    title: str = "Sample Clip — Uji Coba HLS",
    duration: int = 12,
    overwrite: bool = True,
) -> Path:
    """Buat 1 video clip HLS uji coba di <ROOT>/<folder_name>/."""
    ffmpeg = find_ffmpeg()
    target_folder = sanitize_folder_name(folder_name)
    out_dir = ROOT_DIR / target_folder
    if out_dir.exists():
        if not overwrite:
            raise FileExistsError(f"Folder sample sudah ada: {out_dir}")
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    playlist_path = out_dir / "index.m3u8"
    segment_pattern = out_dir / "seg_%04d.ts"
    thumb_path = out_dir / "thumb.jpg"

    cmd = [
        ffmpeg,
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size=1280x720:rate=24:duration={duration}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:beep_factor=2:duration={duration}",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "24",
        "-pix_fmt",
        "yuv420p",
        "-sc_threshold",
        "0",
        "-force_key_frames",
        "expr:gte(t,n_forced*4)",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        "-shortest",
        "-f",
        "hls",
        "-hls_time",
        "4",
        "-hls_playlist_type",
        "vod",
        "-hls_flags",
        "independent_segments",
        "-hls_segment_filename",
        str(segment_pattern),
        str(playlist_path),
    ]

    print(f"[FFmpeg] Membuat sample HLS ({duration}s) di '{target_folder}/' ...")
    res = subprocess.run(cmd, text=True, capture_output=True)
    if res.returncode != 0:
        raise RuntimeError(f"Gagal membuat sample HLS:\n{res.stderr[-1500:]}")

    first_ts = out_dir / "seg_0000.ts"
    if first_ts.is_file():
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-ss",
                "00:00:01",
                "-i",
                str(first_ts),
                "-frames:v",
                "1",
                "-vf",
                "scale=640:-2",
                "-q:v",
                "3",
                str(thumb_path),
            ],
            text=True,
            capture_output=True,
        )

    meta = {
        "title": title,
        "description": "Clip uji coba bawaan untuk memastikan player HLS (.m3u8 + .ts) berjalan lancar.",
        "tags": ["sample", "hls", "720p"],
        "createdAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    (out_dir / "meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"[OK] Sample clip dibuat: {playlist_path}")
    return out_dir
