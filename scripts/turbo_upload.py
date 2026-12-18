"""Mode Upload Turbo: push biner langsung via shallow blobless git clone (tanpa base64 & 0 MB disk lokal)."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from scripts.github_api import (
    DEFAULT_BRANCH,
    MAX_FILE_MB,
    GitHubAPIClient,
)

TURBO_MAX_BATCH_FILES = 50   # Maks jumlah file per git push batch
TURBO_MAX_BATCH_MB = 150.0   # Maks MB per git push batch (jauh di bawah limit 2 GB GitHub)
TURBO_REFRESH_EVERY = 3      # Reset temp clone setiap N batch agar disk temp tetap ringan (<450 MB)


def _run_git(
    cmd: list[str],
    cwd: Path,
    *,
    env: dict[str, str] | None = None,
    timeout: int = 600,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except KeyboardInterrupt:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        raise
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
        raise RuntimeError(f"Git timeout ({timeout}s): {' '.join(cmd)}\n{err[-600:]}")

    res = subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    if res.returncode != 0:
        raise RuntimeError(
            f"Git gagal ({' '.join(cmd)}):\n{(res.stdout or '')[-500:]}\n{(res.stderr or '')[-800:]}"
        )
    return res


def _link_or_copy(src: Path, dst: Path) -> None:
    """Pakai hardlink NTFS (0 MB ruang ekstra & instan!) jika satu drive, fallback copy2."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _rmtree_force(path: Path) -> None:
    """Hapus folder di Windows termasuk file read-only di dalam .git/objects/pack."""
    if not path.exists():
        return

    def _on_err(func, p, _exc_info) -> None:
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass

    shutil.rmtree(path, onerror=_on_err)


def _prepare_blobless_workspace(
    repo_url: str,
    branch: str,
    workdir: Path,
    git_env: dict[str, str],
) -> None:
    """Buat shallow blobless clone (0 MB download video lama) + read-tree HEAD (tanpa checkout file lama)."""
    _rmtree_force(workdir)
    workdir.mkdir(parents=True, exist_ok=True)

    _run_git(
        [
            "git",
            "clone",
            "--depth=1",
            "--filter=blob:none",
            "--no-checkout",
            "--single-branch",
            "--branch",
            branch,
            repo_url,
            str(workdir),
        ],
        cwd=workdir.parent,
        env=git_env,
        timeout=180,
    )

    no_fetch_env = {**git_env, "GIT_NO_LAZY_FETCH": "1"}
    # Nonaktifkan kompresi zlib & delta pada video .ts (sudah terkompresi H.264 -> jauh lebih cepat!)
    configs = [
        ["git", "config", "core.compression", "0"],
        ["git", "config", "pack.compression", "0"],
        ["git", "config", "pack.window", "0"],
        ["git", "config", "pack.depth", "0"],
        ["git", "config", "http.postBuffer", "524288000"],
        ["git", "config", "http.version", "HTTP/1.1"],
        ["git", "config", "user.name", "dickyhasni21"],
        ["git", "config", "user.email", "242733084+dickyhasni21@users.noreply.github.com"],
        # Populasikan index dengan tree HEAD saat ini TANPA mengunduh/checkout blob lama!
        ["git", "read-tree", "HEAD"],
    ]
    for cfg in configs:
        _run_git(cfg, cwd=workdir, env=no_fetch_env, timeout=60)


def upload_folder_turbo(
    gh: GitHubAPIClient,
    local_folder: Path,
    remote_folder_name: str,
    repo_name: str,
    branch: str = DEFAULT_BRANCH,
    max_batch_files: int = TURBO_MAX_BATCH_FILES,
    max_batch_mb: float = TURBO_MAX_BATCH_MB,
    max_file_mb: float = MAX_FILE_MB,
    max_retries: int = 5,
) -> dict[str, Any]:
    """Upload folder HLS via shallow blobless git push per batch biner (3-5x lebih cepat dari REST API)."""
    _, tree_sha = gh.get_branch_head(repo_name, branch)
    existing_blobs = gh.get_repo_tree_blobs(repo_name, tree_sha)

    plans, stale_remote, skipped = gh.build_safe_batches(
        local_folder=local_folder,
        remote_folder_name=remote_folder_name,
        existing_blobs=existing_blobs,
        max_batch_files=max_batch_files,
        max_batch_mb=max_batch_mb,
        max_file_mb=max_file_mb,
    )

    if skipped:
        print(f"[Resume] {skipped} file sudah identik di GitHub, dilewati otomatis.", flush=True)

    if not plans:
        print(
            f"[OK] Folder '{remote_folder_name}/' sudah up-to-date di {gh.owner}/{repo_name}.",
            flush=True,
        )
        return {
            "repo": f"{gh.owner}/{repo_name}",
            "branch": branch,
            "batches": 0,
            "uploadedFiles": 0,
            "skippedFiles": skipped,
        }

    repo_url = f"https://github.com/{gh.owner}/{repo_name}.git"
    git_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    # Blokir promisor lazy-fetch setelah clone agar Git TIDAK PERNAH mengunduh ulang .ts lama!
    no_fetch_env = {**git_env, "GIT_NO_LAZY_FETCH": "1"}

    total_uploaded = 0
    total_bytes_uploaded = 0
    t_all_start = time.monotonic()

    tmp_root = Path(tempfile.mkdtemp(prefix="filem_turbo_"))
    workdir = tmp_root / "repo"

    try:
        batches_in_workspace = 0

        for plan in plans:
            if batches_in_workspace == 0 or batches_in_workspace >= TURBO_REFRESH_EVERY:
                _prepare_blobless_workspace(repo_url, branch, workdir, git_env)
                batches_in_workspace = 0

            batch_mb = plan.total_bytes / (1024 * 1024)
            print(
                f"[Turbo {plan.index}/{plan.total_batches}] "
                f"Menyiapkan & push {len(plan.files)} file ({batch_mb:.2f} MB) -> {gh.owner}/{repo_name} ...",
                flush=True,
            )

            t_batch = time.monotonic()
            rel_paths: list[str] = []
            for fpath, repo_rel, _ in plan.files:
                dst = workdir / Path(*repo_rel.split("/"))
                _link_or_copy(fpath, dst)
                rel_paths.append(repo_rel)

            if rel_paths:
                _run_git(["git", "add", "-f", "--", *rel_paths], cwd=workdir, env=no_fetch_env, timeout=300)

            is_final = plan.index == plan.total_batches
            if is_final and stale_remote:
                _run_git(
                    ["git", "rm", "--cached", "--ignore-unmatch", "--", *stale_remote],
                    cwd=workdir,
                    env=no_fetch_env,
                    timeout=120,
                )

            msg = (
                f"Upload {remote_folder_name} "
                f"(turbo {plan.index}/{plan.total_batches}: {len(plan.files)} files, {batch_mb:.2f} MB)"
            )
            # Gunakan git plumbing (write-tree --missing-ok + commit-tree + update-ref)
            # alih-alih 'git commit' agar Git TIDAK memicu promisor lazy-fetch blob .ts lama!
            tree_sha = _run_git(
                ["git", "write-tree", "--missing-ok"],
                cwd=workdir,
                env=no_fetch_env,
                timeout=120,
            ).stdout.strip()
            parent_sha = _run_git(
                ["git", "rev-parse", "HEAD"],
                cwd=workdir,
                env=no_fetch_env,
                timeout=60,
            ).stdout.strip()
            commit_sha = _run_git(
                ["git", "commit-tree", tree_sha, "-p", parent_sha, "-m", msg],
                cwd=workdir,
                env=no_fetch_env,
                timeout=120,
            ).stdout.strip()
            _run_git(
                ["git", "update-ref", f"refs/heads/{branch}", commit_sha, parent_sha],
                cwd=workdir,
                env=no_fetch_env,
                timeout=60,
            )

            # Push biner dengan auto-retry + backoff bila ada gangguan jaringan sesaat
            for attempt in range(1, max_retries + 1):
                try:
                    _run_git(
                        ["git", "push", "origin", branch],
                        cwd=workdir,
                        env=no_fetch_env,
                        timeout=600,
                    )
                    break
                except RuntimeError as exc:
                    if attempt >= max_retries:
                        raise
                    wait_sec = min(45.0, 3.0 * (2 ** (attempt - 1)))
                    print(
                        f"  [Retry {attempt}/{max_retries}] Push tersendat, tunggu {wait_sec:.0f}s... "
                        f"({str(exc).splitlines()[-1][:140]})",
                        flush=True,
                    )
                    time.sleep(wait_sec)

            # Hapus file kerja lokal batch ini dari workdir
            for rel in rel_paths:
                p = workdir / Path(*rel.split("/"))
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass

            dt = max(0.01, time.monotonic() - t_batch)
            mbps = batch_mb / dt
            total_uploaded += len(plan.files)
            total_bytes_uploaded += plan.total_bytes
            batches_in_workspace += 1

            # Estimasi ETA sisa batch
            elapsed_all = max(0.01, time.monotonic() - t_all_start)
            done_mb = total_bytes_uploaded / (1024 * 1024)
            rem_bytes = sum(p.total_bytes for p in plans[plan.index:])
            rem_mb = rem_bytes / (1024 * 1024)
            avg_mbps = done_mb / elapsed_all if done_mb > 0 else mbps
            eta_sec = int(rem_mb / max(avg_mbps, 0.01))
            eta_m, eta_s = divmod(eta_sec, 60)
            eta_h, eta_m = divmod(eta_m, 60)
            eta_str = f"{eta_h:02d}:{eta_m:02d}:{eta_s:02d}" if eta_h else f"{eta_m:02d}:{eta_s:02d}"

            print(
                f"[Turbo {plan.index}/{plan.total_batches}] Selesai [OK] "
                f"({dt:.1f}s | {mbps:.2f} MB/s | ETA {eta_str})",
                flush=True,
            )
    finally:
        _rmtree_force(tmp_root)

    return {
        "repo": f"{gh.owner}/{repo_name}",
        "branch": branch,
        "batches": len(plans),
        "uploadedFiles": total_uploaded,
        "skippedFiles": skipped,
    }
