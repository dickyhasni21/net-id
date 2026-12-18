"""Helper Python untuk validasi ukuran file, upload/push ke GitHub, dan GitHub Pages."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from urllib.parse import quote

from scripts.build_manifest import (
    REPO_NAME,
    REPO_OWNER,
    ROOT_DIR,
    build_manifest,
)

GITHUB_MAX_FILE_BYTES = 100 * 1024 * 1024  # 100 MB hard limit GitHub
GITHUB_WARN_FILE_BYTES = 50 * 1024 * 1024  # 50 MB warning threshold


def _run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(cmd, cwd=ROOT_DIR, text=True, capture_output=True)
    if check and res.returncode != 0:
        raise RuntimeError(
            f"Command gagal ({' '.join(cmd)}):\n{res.stdout}\n{res.stderr}"
        )
    return res


def check_file_sizes(target_dir: Path | None = None) -> tuple[list[tuple[Path, float]], list[tuple[Path, float]]]:
    """Periksa apakah ada file yang melebihi batas ukuran GitHub."""
    oversized: list[tuple[Path, float]] = []
    warnings: list[tuple[Path, float]] = []
    scan_root = target_dir or ROOT_DIR

    for path in scan_root.rglob("*"):
        if not path.is_file():
            continue
        if ".git" in path.parts or "raw_videos" in path.parts:
            continue
        size = path.stat().st_size
        size_mb = round(size / (1024 * 1024), 2)
        if size >= GITHUB_MAX_FILE_BYTES:
            oversized.append((path.relative_to(ROOT_DIR), size_mb))
        elif size >= GITHUB_WARN_FILE_BYTES:
            warnings.append((path.relative_to(ROOT_DIR), size_mb))

    return oversized, warnings


PLAYER_ALLOWLIST = [
    "index.html",
    "assets",
    "scripts",
    "manage.py",
    "README.md",
    "HANDOFF.md",
    ".gitignore",
    ".nojekyll",
    "live_previews.json",
    "previews",
]


def push_player_only(message: str = "Update HLS player and Python toolkit") -> None:
    """Commit & push HANYA file kode player/script (tidak pernah menyentuh folder film atau clips.json)."""
    existing_paths = [p for p in PLAYER_ALLOWLIST if (ROOT_DIR / p).exists()]
    if not existing_paths:
        print("[Git] Tidak ada file player untuk di-push.")
        return

    # Pastikan tidak ada file video yang terlanjur ter-stage di index git
    _run(["git", "reset", "HEAD"], check=False)
    _run(["git", "add", "--", *existing_paths])

    staged = _run(["git", "diff", "--cached", "--name-only"]).stdout.strip().splitlines()
    bad = [
        f for f in staged
        if f.lower().endswith((".ts", ".mp4", ".mkv", ".vtt", ".srt"))
        or (f.lower().endswith(".m3u8") and not f.startswith("previews/"))
    ]
    if bad:
        _run(["git", "reset", "HEAD"], check=False)
        raise RuntimeError(f"Dibatalkan! Ada file video ikut ter-stage: {bad[:5]}")

    if not staged:
        print("[Git] Tidak ada perubahan file player/script untuk di-commit.")
    else:
        print(f"[Git] File player/script yang di-commit ({len(staged)} file): {', '.join(staged)}")
        commit_res = _run(["git", "commit", "-m", message])
        print(commit_res.stdout.strip())

    # Sinkronkan jika clips.json sebelumnya diperbarui via GitHub API
    _run(["git", "pull", "--rebase", "--autostash", "origin", "main"], check=False)

    push_res = _run(["git", "push", "-u", "origin", "main"])
    if push_res.stdout.strip():
        print(push_res.stdout.strip())
    if push_res.stderr.strip():
        print(push_res.stderr.strip())
    print("[OK] Push kode player ke origin/main selesai (0 file video ikut ter-push).")


def git_push(
    message: str = "Update HLS clips",
    folder_name: str | None = None,
) -> None:
    """Rescan clips.json, cek ukuran file, lalu commit & push ke GitHub."""
    manifest = build_manifest()
    print(f"[Manifest] {manifest['count']} clip tercatat di clips.json")

    target_path = (ROOT_DIR / folder_name) if folder_name else None
    oversized, warnings = check_file_sizes(target_path)
    for rel, mb in warnings:
        print(f"[PERINGATAN] File > 50 MB: {rel} ({mb} MB)")
    if oversized:
        details = "\n".join(f"  - {rel} ({mb} MB)" for rel, mb in oversized)
        raise RuntimeError(
            f"Ada file melebihi batas 100 MB GitHub! Perkecil durasi segmen HLS:\n{details}"
        )

    if folder_name:
        _run(["git", "add", folder_name, "clips.json"])
    else:
        _run(["git", "add", "-A"])

    status = _run(["git", "status", "--porcelain"]).stdout.strip()
    if not status:
        print("[Git] Tidak ada perubahan untuk di-commit.")
    else:
        commit_res = _run(["git", "commit", "-m", message])
        print(commit_res.stdout.strip())

    # Sinkronkan jika clips.json sebelumnya diperbarui via GitHub API
    _run(["git", "pull", "--rebase", "--autostash", "origin", "main"], check=False)

    push_res = _run(["git", "push", "-u", "origin", "main"])
    if push_res.stdout.strip():
        print(push_res.stdout.strip())
    if push_res.stderr.strip():
        print(push_res.stderr.strip())

    print("[OK] Upload ke GitHub selesai!")
    if folder_name:
        enc = quote(folder_name)
        print(f"  - Repo folder : https://github.com/{REPO_OWNER}/{REPO_NAME}/tree/main/{enc}")
        print(f"  - Player live : https://{REPO_OWNER}.github.io/{REPO_NAME}/?clip={enc}")


def enable_github_pages(
    repo: str = f"{REPO_OWNER}/{REPO_NAME}",
    branch: str = "main",
) -> dict:
    """Aktifkan atau cek status GitHub Pages untuk repo via gh api."""
    check_res = _run(["gh", "api", f"repos/{repo}/pages"], check=False)
    if check_res.returncode == 0:
        data = json.loads(check_res.stdout)
        print(f"[Pages] Sudah aktif: {data.get('html_url')}")
        return data

    payload = json.dumps({"source": {"branch": branch, "path": "/"}})
    create_res = subprocess.run(
        ["gh", "api", "--method", "POST", f"repos/{repo}/pages", "--input", "-"],
        cwd=ROOT_DIR,
        input=payload,
        text=True,
        capture_output=True,
    )
    if create_res.returncode != 0:
        raise RuntimeError(
            f"Gagal mengaktifkan GitHub Pages:\n{create_res.stdout}\n{create_res.stderr}"
        )
    data = json.loads(create_res.stdout)
    print(f"[Pages] Berhasil diaktifkan: {data.get('html_url')}")
    return data
