"""Client GitHub API murni Python untuk multi-repo otomatis & safe batched upload (size + file count)."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

API_BASE = "https://api.github.com"
DEFAULT_OWNER = "dickyhasni21"
MAIN_REPO_NAME = "net-id"
DATA_REPO_PREFIX = "net-id-data-"
DEFAULT_BRANCH = "main"

# Batas aman default (bisa dioverride via CLI)
MAX_FILE_MB = 95.0          # GitHub hard limit = 100 MB per file
MAX_BATCH_FILES = 25        # Maks jumlah file per batch/commit API
MAX_BATCH_MB = 35.0         # Maks total MB per batch/commit API
MAX_REPO_MB = 5000.0        # Ambang auto-pindah repo baru (default 5 GB, bisa diatur via --max-repo-mb)
MAX_REPO_FILES = 5000       # Ambang jumlah file per repo agar tree API tetap cepat
BLOB_DELAY_SEC = 0.12       # Jeda kecil antar blob agar aman dari secondary rate limit


def _git_blob_sha(data: bytes) -> str:
    header = f"blob {len(data)}\0".encode("ascii")
    return hashlib.sha1(header + data).hexdigest()


def encode_url_path(rel_path: str) -> str:
    return "/".join(quote(part, safe="") for part in rel_path.strip("/").split("/"))


def raw_github_url(owner: str, repo: str, branch: str, rel_path: str) -> str:
    return f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{encode_url_path(rel_path)}"


def get_gh_token() -> str:
    res = subprocess.run(["gh", "auth", "token"], text=True, capture_output=True)
    token = (res.stdout or "").strip()
    if res.returncode != 0 or not token:
        raise RuntimeError(
            "Token GitHub CLI tidak ditemukan. Jalankan 'gh auth login' terlebih dahulu."
        )
    return token


@dataclass
class BatchPlan:
    index: int
    total_batches: int
    files: list[tuple[Path, str, int]]  # (local_path, repo_rel_path, size_bytes)
    total_bytes: int


class GitHubAPIClient:
    """Client REST GitHub API berbasis urllib dengan retry & rate-limit backoff otomatis."""

    def __init__(self, token: str | None = None, owner: str = DEFAULT_OWNER) -> None:
        self.token = token or get_gh_token()
        self.owner = owner

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        timeout: int = 120,
        max_retries: int = 6,
    ) -> Any:
        url = path if path.startswith("http") else f"{API_BASE}{path}"
        body = json.dumps(payload).encode("utf-8") if payload is not None else None

        for attempt in range(1, max_retries + 1):
            headers = {
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "filem-hls-python-uploader",
            }
            if body is not None:
                headers["Content-Type"] = "application/json"

            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read()
                    if not raw:
                        return None
                    return json.loads(raw.decode("utf-8"))
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="ignore")
                except Exception:
                    pass

                retryable = exc.code in {408, 429, 500, 502, 503, 504}
                # HTML 400 dari edge proxy GitHub = payload upload terpotong/gangguan jaringan sesaat
                if exc.code == 400 and "<html" in err_body.lower():
                    retryable = True
                if exc.code == 403 and (
                    "rate limit" in err_body.lower()
                    or exc.headers.get("X-RateLimit-Remaining") == "0"
                    or exc.headers.get("Retry-After")
                ):
                    retryable = True

                if retryable and attempt < max_retries:
                    retry_after = exc.headers.get("Retry-After")
                    wait_sec = float(retry_after) if retry_after and retry_after.isdigit() else min(60.0, 2.0 ** attempt)
                    print(
                        f"  [Retry {attempt}/{max_retries}] HTTP {exc.code}, tunggu {wait_sec:.1f}s..."
                    )
                    time.sleep(wait_sec)
                    continue

                raise RuntimeError(
                    f"GitHub API {method} {path} gagal (HTTP {exc.code}): {err_body[:600]}"
                ) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt < max_retries:
                    wait_sec = min(30.0, 2.0 ** attempt)
                    print(
                        f"  [Retry {attempt}/{max_retries}] Gangguan jaringan ({exc}), tunggu {wait_sec:.1f}s..."
                    )
                    time.sleep(wait_sec)
                    continue
                raise RuntimeError(f"GitHub API {method} {path} gagal: {exc}") from exc

        raise RuntimeError(f"GitHub API {method} {path} gagal setelah {max_retries} percobaan.")

    def list_data_repos(self, prefix: str = DATA_REPO_PREFIX) -> list[dict[str, Any]]:
        """Ambil semua repo penyimpanan dengan pola <prefix><angka>, terurut dari angka terkecil."""
        pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$", re.IGNORECASE)
        matched: list[tuple[int, dict[str, Any]]] = []
        page = 1
        while True:
            items = self.request(
                "GET",
                f"/user/repos?affiliation=owner&per_page=100&page={page}&sort=created&direction=asc",
            )
            if not items:
                break
            for repo in items:
                owner_login = (repo.get("owner") or {}).get("login", "")
                if owner_login.lower() != self.owner.lower():
                    continue
                m = pattern.match(repo.get("name", ""))
                if m:
                    matched.append((int(m.group(1)), repo))
            if len(items) < 100:
                break
            page += 1

        matched.sort(key=lambda pair: pair[0])
        return [repo for _, repo in matched]

    def create_data_repo(self, name: str, description: str) -> dict[str, Any]:
        """Buat repo data publik baru dengan auto_init=True agar branch main langsung siap."""
        print(f"[GitHub] Membuat repo data baru: {self.owner}/{name} ...")
        repo = self.request(
            "POST",
            "/user/repos",
            {
                "name": name,
                "description": description,
                "private": False,
                "auto_init": True,
                "has_issues": False,
                "has_projects": False,
                "has_wiki": False,
            },
        )
        branch = repo.get("default_branch") or DEFAULT_BRANCH
        # Tunggu initial commit selesai dibuat oleh GitHub
        for _ in range(15):
            try:
                self.request("GET", f"/repos/{self.owner}/{name}/git/ref/heads/{branch}")
                break
            except RuntimeError:
                time.sleep(1.0)
        return repo

    def get_branch_head(self, repo_name: str, branch: str = DEFAULT_BRANCH) -> tuple[str, str]:
        """Return (commit_sha, tree_sha) untuk HEAD branch."""
        ref = self.request("GET", f"/repos/{self.owner}/{repo_name}/git/ref/heads/{branch}")
        commit_sha = ref["object"]["sha"]
        commit = self.request("GET", f"/repos/{self.owner}/{repo_name}/git/commits/{commit_sha}")
        return commit_sha, commit["tree"]["sha"]

    def get_repo_tree_blobs(self, repo_name: str, tree_sha: str) -> dict[str, str]:
        """Return mapping {path: blob_sha} untuk seluruh file di tree repo."""
        tree = self.request(
            "GET",
            f"/repos/{self.owner}/{repo_name}/git/trees/{tree_sha}?recursive=1",
        )
        blobs: dict[str, str] = {}
        for item in tree.get("tree", []):
            if item.get("type") == "blob":
                blobs[item["path"]] = item["sha"]
        return blobs

    def select_or_create_data_repo(
        self,
        clip_size_mb: float,
        clip_file_count: int,
        existing_repo: str | None = None,
        max_repo_mb: float = MAX_REPO_MB,
        max_repo_files: int = MAX_REPO_FILES,
        prefix: str = DATA_REPO_PREFIX,
        always_new: bool = True,
    ) -> tuple[str, str]:
        """Pilih repo data untuk clip ini; default selalu buat repo filem-data-N baru untuk setiap film baru.

        - Jika clip sudah pernah terdaftar (existing_repo), pakai repo miliknya untuk update.
        - Jika film baru dan always_new=True (default), selalu buat repo baru (nomor terakhir + 1).

        Return (repo_name, default_branch).
        """
        data_repos = self.list_data_repos(prefix=prefix)

        # Jika clip ini sebelumnya sudah terdaftar di suatu repo data, gunakan repo yang sama untuk update
        if existing_repo and existing_repo.startswith(f"{self.owner}/{prefix}"):
            target_short = existing_repo.split("/", 1)[1]
            for repo in data_repos:
                if repo["name"] == target_short:
                    branch = repo.get("default_branch") or DEFAULT_BRANCH
                    print(f"[Repo] Menggunakan repo existing untuk update clip ini: {self.owner}/{target_short}")
                    return target_short, branch

        # Untuk film baru: selalu buat repo baru filem-data-(last+1)
        if data_repos:
            latest = data_repos[-1]
            latest_name = latest["name"]
            if not always_new:
                branch = latest.get("default_branch") or DEFAULT_BRANCH
                size_mb = float(latest.get("size", 0)) / 1024.0
                _, tree_sha = self.get_branch_head(latest_name, branch)
                file_count = len(self.get_repo_tree_blobs(latest_name, tree_sha))

                print(
                    f"[Repo Check] {self.owner}/{latest_name}: "
                    f"{size_mb:.1f}/{max_repo_mb:.0f} MB | {file_count}/{max_repo_files} file"
                )
                if (size_mb + clip_size_mb) <= max_repo_mb and (file_count + clip_file_count) <= max_repo_files:
                    return latest_name, branch

                print(
                    f"[Repo Check] {latest_name} akan melewati batas aman "
                    f"(+{clip_size_mb:.1f} MB, +{clip_file_count} file) -> buat repo baru."
                )
            else:
                print(
                    f"[Repo] Mode 1 film = 1 repo baru aktif "
                    f"(repo terakhir: {latest_name}) -> membuat repo baru untuk film ini."
                )
            last_num = int(re.search(r"(\d+)$", latest_name).group(1))
            next_num = last_num + 1
        else:
            next_num = 1

        new_name = f"{prefix}{next_num}"
        created = self.create_data_repo(
            name=new_name,
            description=f"HLS video clip data storage #{next_num} for {self.owner}/{MAIN_REPO_NAME}",
        )
        return created["name"], (created.get("default_branch") or DEFAULT_BRANCH)

    def build_safe_batches(
        self,
        local_folder: Path,
        remote_folder_name: str,
        existing_blobs: dict[str, str],
        max_batch_files: int = MAX_BATCH_FILES,
        max_batch_mb: float = MAX_BATCH_MB,
        max_file_mb: float = MAX_FILE_MB,
    ) -> tuple[list[BatchPlan], list[str], int]:
        """Susun daftar file menjadi batch aman (dibatasi jumlah file DAN total MB per batch).

        Return (batches, stale_remote_paths, skipped_count).
        """
        max_file_bytes = int(max_file_mb * 1024 * 1024)
        max_batch_bytes = int(max_batch_mb * 1024 * 1024)

        all_files = sorted(
            p for p in local_folder.rglob("*")
            if p.is_file() and not p.name.startswith(".")
        )
        if not all_files:
            raise RuntimeError(f"Tidak ada file di folder: {local_folder}")

        # Validasi batas ukuran per file sebelum upload dimulai
        oversized: list[str] = []
        for fpath in all_files:
            sz = fpath.stat().st_size
            if sz > max_file_bytes:
                oversized.append(f"{fpath.name} ({sz / (1024 * 1024):.2f} MB)")
        if oversized:
            raise RuntimeError(
                f"Ada file melebihi batas aman {max_file_mb:.0f} MB per file GitHub: "
                + ", ".join(oversized)
                + ". Perkecil --segment-time atau naikkan --crf."
            )

        # Prioritaskan segmen .ts dulu (0), lalu thumb/meta/subtitle .vtt (1), dan .m3u8 paling akhir (2)
        def _sort_key(p: Path) -> tuple[int, str]:
            ext = p.suffix.lower()
            if ext == ".m3u8":
                return (2, p.as_posix().lower())
            if ext in {".json", ".vtt"} or p.name.startswith(("thumb.", "poster.")):
                return (1, p.as_posix().lower())
            return (0, p.as_posix().lower())

        ordered_files = sorted(all_files, key=_sort_key)

        expected_remote_paths: set[str] = set()
        to_upload: list[tuple[Path, str, int]] = []
        skipped = 0

        for fpath in ordered_files:
            rel_inside = fpath.relative_to(local_folder).as_posix()
            repo_rel = f"{remote_folder_name}/{rel_inside}"
            expected_remote_paths.add(repo_rel)

            raw_bytes = fpath.read_bytes()
            local_sha = _git_blob_sha(raw_bytes)
            if existing_blobs.get(repo_rel) == local_sha:
                skipped += 1
                continue
            to_upload.append((fpath, repo_rel, len(raw_bytes)))

        # Cari file lama di folder remote yang sudah tidak ada di hasil konversi baru
        prefix = f"{remote_folder_name}/"
        stale_remote = sorted(
            p for p in existing_blobs if p.startswith(prefix) and p not in expected_remote_paths
        )

        # Pecah ke batch dengan batas ganda: jumlah file <= max_batch_files DAN total MB <= max_batch_mb
        raw_batches: list[list[tuple[Path, str, int]]] = []
        current: list[tuple[Path, str, int]] = []
        current_bytes = 0

        for item in to_upload:
            _, _, sz = item
            would_exceed_files = len(current) >= max_batch_files
            would_exceed_bytes = (current_bytes + sz) > max_batch_bytes
            if current and (would_exceed_files or would_exceed_bytes):
                raw_batches.append(current)
                current = []
                current_bytes = 0
            current.append(item)
            current_bytes += sz

        if current:
            raw_batches.append(current)

        # Jika semua file sudah identik tapi masih ada file lama yang perlu dihapus
        if not raw_batches and stale_remote:
            raw_batches.append([])

        total = len(raw_batches)
        plans = [
            BatchPlan(
                index=idx,
                total_batches=total,
                files=batch,
                total_bytes=sum(x[2] for x in batch),
            )
            for idx, batch in enumerate(raw_batches, start=1)
        ]
        return plans, stale_remote, skipped

    def upload_folder_batched(
        self,
        local_folder: Path,
        remote_folder_name: str,
        repo_name: str,
        branch: str = DEFAULT_BRANCH,
        max_batch_files: int = MAX_BATCH_FILES,
        max_batch_mb: float = MAX_BATCH_MB,
    ) -> dict[str, Any]:
        """Upload folder HLS ke repo target secara aman per batch (size + file count)."""
        commit_sha, tree_sha = self.get_branch_head(repo_name, branch)
        existing_blobs = self.get_repo_tree_blobs(repo_name, tree_sha)

        plans, stale_remote, skipped = self.build_safe_batches(
            local_folder=local_folder,
            remote_folder_name=remote_folder_name,
            existing_blobs=existing_blobs,
            max_batch_files=max_batch_files,
            max_batch_mb=max_batch_mb,
        )

        if skipped:
            print(f"[Resume] {skipped} file sudah identik di GitHub, dilewati otomatis.")

        if not plans:
            print(f"[OK] Folder '{remote_folder_name}/' sudah up-to-date di {self.owner}/{repo_name}.")
            return {
                "repo": f"{self.owner}/{repo_name}",
                "branch": branch,
                "batches": 0,
                "uploadedFiles": 0,
                "skippedFiles": skipped,
            }

        total_uploaded = 0
        for plan in plans:
            batch_mb = plan.total_bytes / (1024 * 1024)
            print(
                f"[Batch {plan.index}/{plan.total_batches}] "
                f"Mengupload {len(plan.files)} file ({batch_mb:.2f} MB) -> {self.owner}/{repo_name} ..."
            )

            tree_entries: list[dict[str, Any]] = []
            for file_idx, (fpath, repo_rel, sz) in enumerate(plan.files, start=1):
                b64 = base64.b64encode(fpath.read_bytes()).decode("ascii")
                blob = self.request(
                    "POST",
                    f"/repos/{self.owner}/{repo_name}/git/blobs",
                    {"content": b64, "encoding": "base64"},
                )
                tree_entries.append(
                    {
                        "path": repo_rel,
                        "mode": "100644",
                        "type": "blob",
                        "sha": blob["sha"],
                    }
                )
                total_uploaded += 1
                if file_idx % 5 == 0 or file_idx == len(plan.files):
                    print(
                        f"    blob {file_idx}/{len(plan.files)}: {fpath.name} "
                        f"({sz / (1024 * 1024):.2f} MB)"
                    )
                if BLOB_DELAY_SEC > 0 and file_idx < len(plan.files):
                    time.sleep(BLOB_DELAY_SEC)

            # Bersihkan file stale hanya di batch terakhir
            is_final = plan.index == plan.total_batches
            if is_final and stale_remote:
                for stale_path in stale_remote:
                    tree_entries.append(
                        {
                            "path": stale_path,
                            "mode": "100644",
                            "type": "blob",
                            "sha": None,
                        }
                    )

            new_tree = self.request(
                "POST",
                f"/repos/{self.owner}/{repo_name}/git/trees",
                {"base_tree": tree_sha, "tree": tree_entries},
            )
            msg = (
                f"Upload {remote_folder_name} "
                f"(batch {plan.index}/{plan.total_batches}: {len(plan.files)} files, {batch_mb:.2f} MB)"
            )
            new_commit = self.request(
                "POST",
                f"/repos/{self.owner}/{repo_name}/git/commits",
                {
                    "message": msg,
                    "tree": new_tree["sha"],
                    "parents": [commit_sha],
                },
            )
            self.request(
                "PATCH",
                f"/repos/{self.owner}/{repo_name}/git/refs/heads/{branch}",
                {"sha": new_commit["sha"], "force": False},
            )
            commit_sha = new_commit["sha"]
            tree_sha = new_tree["sha"]
            print(f"[Batch {plan.index}/{plan.total_batches}] Selesai [OK] (commit {commit_sha[:7]})")

        return {
            "repo": f"{self.owner}/{repo_name}",
            "branch": branch,
            "batches": len(plans),
            "uploadedFiles": total_uploaded,
            "skippedFiles": skipped,
        }

    def delete_remote_folder(
        self,
        repo_name: str,
        remote_folder_name: str,
        branch: str = DEFAULT_BRANCH,
    ) -> int:
        """Hapus semua file dalam 1 folder di repo GitHub dalam 1 commit API."""
        commit_sha, tree_sha = self.get_branch_head(repo_name, branch)
        existing_blobs = self.get_repo_tree_blobs(repo_name, tree_sha)
        prefix = f"{remote_folder_name}/"
        targets = sorted(p for p in existing_blobs if p.startswith(prefix))
        if not targets:
            return 0

        entries = [
            {"path": p, "mode": "100644", "type": "blob", "sha": None}
            for p in targets
        ]
        new_tree = self.request(
            "POST",
            f"/repos/{self.owner}/{repo_name}/git/trees",
            {"base_tree": tree_sha, "tree": entries},
        )
        new_commit = self.request(
            "POST",
            f"/repos/{self.owner}/{repo_name}/git/commits",
            {
                "message": f"Delete HLS clip folder: {remote_folder_name}",
                "tree": new_tree["sha"],
                "parents": [commit_sha],
            },
        )
        self.request(
            "PATCH",
            f"/repos/{self.owner}/{repo_name}/git/refs/heads/{branch}",
            {"sha": new_commit["sha"], "force": False},
        )
        return len(targets)

    def fetch_remote_json(
        self,
        repo_name: str,
        file_path: str,
        branch: str = DEFAULT_BRANCH,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Ambil file JSON dari repo via Contents API. Return (data, sha)."""
        try:
            res = self.request(
                "GET",
                f"/repos/{self.owner}/{repo_name}/contents/{encode_url_path(file_path)}?ref={branch}",
            )
        except RuntimeError as exc:
            if "HTTP 404" in str(exc):
                return None, None
            raise
        raw = base64.b64decode(res["content"])
        return json.loads(raw.decode("utf-8")), res["sha"]

    def put_remote_file(
        self,
        repo_name: str,
        file_path: str,
        content_bytes: bytes,
        message: str,
        branch: str = DEFAULT_BRANCH,
        sha: str | None = None,
    ) -> dict[str, Any]:
        """Upload/update 1 file kecil (misal clips.json) via Contents API tanpa git lokal."""
        if sha is None:
            try:
                existing = self.request(
                    "GET",
                    f"/repos/{self.owner}/{repo_name}/contents/{encode_url_path(file_path)}?ref={branch}",
                )
                sha = existing.get("sha")
            except RuntimeError as exc:
                if "HTTP 404" not in str(exc):
                    raise

        payload: dict[str, Any] = {
            "message": message,
            "content": base64.b64encode(content_bytes).decode("ascii"),
            "branch": branch,
        }
        if sha:
            payload["sha"] = sha

        return self.request(
            "PUT",
            f"/repos/{self.owner}/{repo_name}/contents/{encode_url_path(file_path)}",
            payload,
        )
