from datetime import datetime
import io
import json
import logging
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

BASE_DIR = Path(__file__).resolve().parent
VERSION_FILE = BASE_DIR / "version.json"

GITHUB_OWNER = "TTDDang"
GITHUB_REPO = "roblox-watchdog"
GITHUB_BRANCH = "main"

RAW_VERSION_URL = f"https://raw.githubusercontent.com/{GITHUB_OWNER}/{GITHUB_REPO}/{GITHUB_BRANCH}/version.json"
API_COMMIT_URL = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/commits/{GITHUB_BRANCH}"
ZIP_ARCHIVE_URL = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/archive/refs/heads/{GITHUB_BRANCH}.zip"

# Files and directories that MUST never be overwritten during self-update
PROTECTED_TOP_LEVEL = {
    "config.json",
    "captures",
    ".git",
    ".venv",
    "venv",
    "__pycache__",
}
PROTECTED_SUFFIXES = (".log", ".bak", ".pyc", ".pyo")

SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def parse_semver(ver_str: str) -> tuple[int, ...]:
    """Parse version string like 'v1.2.3' into an integer tuple for safe comparison."""
    nums = re.findall(r"\d+", str(ver_str or ""))
    if not nums:
        return (0, 0, 0)
    parts = [int(n) for n in nums[:4]]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def bump_patch_version(ver_str: str) -> str:
    """Increment the patch component of a semantic version string (e.g., 1.2.0 -> 1.2.1)."""
    parts = list(parse_semver(ver_str)[:3])
    parts[2] += 1
    return ".".join(str(x) for x in parts)


def get_local_version_info() -> dict:
    """Read local version.json, returning safe defaults if missing."""
    if VERSION_FILE.exists():
        try:
            data = json.loads(VERSION_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("version"):
                return {
                    "version": str(data.get("version", "0.0.0")).strip(),
                    "notes": str(data.get("notes", "")).strip(),
                    "updated_at": str(data.get("updated_at", "")).strip(),
                }
        except Exception:
            pass
    return {"version": "0.0.0", "notes": "", "updated_at": ""}


def _http_get_json(url: str, timeout: int = 10) -> dict | list:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "RobloxWatchdog-Updater/1.0",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def check_for_update(timeout: int = 10) -> dict:
    """Check GitHub for a newer release in version.json.

    Uses GitHub Commit API to discover the latest commit SHA (bypassing Raw CDN
    5-minute caching), then reads version.json from that exact SHA. Falls back
    to the branch raw URL if the API is rate-limited.
    """
    local_info = get_local_version_info()
    local_ver = local_info["version"]

    remote_sha = ""
    commit_msg = ""
    try:
        commit_data = _http_get_json(API_COMMIT_URL, timeout=timeout)
        if isinstance(commit_data, dict):
            remote_sha = str(commit_data.get("sha") or "")[:12]
            commit_msg = str((commit_data.get("commit") or {}).get("message") or "").splitlines()[0]
    except Exception:
        remote_sha = ""

    ver_url = (
        f"https://raw.githubusercontent.com/{GITHUB_OWNER}/{GITHUB_REPO}/{remote_sha}/version.json"
        if remote_sha
        else f"{RAW_VERSION_URL}?t={int(time.time())}"
    )

    remote_data = _http_get_json(ver_url, timeout=timeout)
    if not isinstance(remote_data, dict):
        raise ValueError("Invalid version.json payload from GitHub")

    remote_ver = str(remote_data.get("version") or "0.0.0").strip()
    remote_notes = str(remote_data.get("notes") or commit_msg or "").strip()
    updated_at = str(remote_data.get("updated_at") or "").strip()

    has_update = parse_semver(remote_ver) > parse_semver(local_ver)
    return {
        "has_update": has_update,
        "local_version": local_ver,
        "remote_version": remote_ver,
        "notes": remote_notes,
        "updated_at": updated_at,
        "sha": remote_sha,
    }


def is_publisher_repo() -> bool:
    """Return True if running inside a git checkout of the repository."""
    return (BASE_DIR / ".git").exists() and shutil.which("git") is not None


def _is_protected_relpath(rel_parts: tuple[str, ...], filename: str) -> bool:
    if not rel_parts:
        return True
    if rel_parts[0] in PROTECTED_TOP_LEVEL:
        return True
    lower_name = filename.lower()
    if lower_name.endswith(PROTECTED_SUFFIXES) or lower_name.startswith(".env"):
        return True
    return False


def _sync_requirements_if_needed(old_req_text: str | None, logger: logging.Logger | None = None) -> None:
    req_file = BASE_DIR / "requirements.txt"
    if not req_file.exists():
        return
    new_req_text = req_file.read_text(encoding="utf-8", errors="ignore")
    if old_req_text == new_req_text:
        return
    if logger:
        logger.info("📦 requirements.txt đã thay đổi — đang cập nhật thư viện...")
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-r", str(req_file)],
        cwd=str(BASE_DIR),
        capture_output=True,
        text=True,
        creationflags=SUBPROCESS_FLAGS,
        timeout=180,
    )


def apply_update(logger: logging.Logger | None = None) -> tuple[bool, str]:
    """Download and apply latest main branch files while preserving user config & logs.

    Prefers `git pull --ff-only` when running in a clean git clone so git history stays
    in sync; otherwise overlays files cleanly from the GitHub ZIP archive.
    """
    req_file = BASE_DIR / "requirements.txt"
    old_req = req_file.read_text(encoding="utf-8", errors="ignore") if req_file.exists() else None

    if is_publisher_repo():
        status_res = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            creationflags=SUBPROCESS_FLAGS,
            timeout=15,
        )
        dirty = bool((status_res.stdout or "").strip())
        if status_res.returncode == 0 and not dirty:
            pull_res = subprocess.run(
                ["git", "pull", "--ff-only", "origin", GITHUB_BRANCH],
                cwd=str(BASE_DIR),
                capture_output=True,
                text=True,
                creationflags=SUBPROCESS_FLAGS,
                timeout=45,
            )
            if pull_res.returncode == 0:
                _sync_requirements_if_needed(old_req, logger)
                new_ver = get_local_version_info()["version"]
                if logger:
                    logger.info(f"✅ Đã cập nhật qua Git lên v{new_ver}.")
                return True, new_ver

    req = urllib.request.Request(ZIP_ARCHIVE_URL, headers={"User-Agent": "RobloxWatchdog-Updater/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        zip_bytes = resp.read()

    updated_count = 0
    with tempfile.TemporaryDirectory() as tmp_dir:
        stage_root = Path(tmp_dir).resolve()
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            members = [m for m in zf.infolist() if not m.is_dir()]
            if not members:
                return False, "Archive trống"
            # GitHub archives wrap everything in `<repo>-<branch>/...`
            top_prefix = members[0].filename.split("/")[0]
            for member in members:
                raw_parts = [p for p in Path(member.filename).parts if p]
                if len(raw_parts) < 2 or raw_parts[0] != top_prefix:
                    continue
                rel_parts = tuple(raw_parts[1:])
                if _is_protected_relpath(rel_parts, rel_parts[-1]):
                    continue
                target_path = (BASE_DIR / Path(*rel_parts)).resolve()
                # Zip-Slip guard
                target_path.relative_to(BASE_DIR.resolve())
                staged_path = (stage_root / Path(*rel_parts)).resolve()
                staged_path.relative_to(stage_root)
                staged_path.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src, staged_path.open("wb") as dst:
                    shutil.copyfileobj(src, dst)

            # Copy validated files over BASE_DIR
            for rel_file in stage_root.rglob("*"):
                if not rel_file.is_file():
                    continue
                rel = rel_file.relative_to(stage_root)
                dest = BASE_DIR / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(rel_file, dest)
                if rel.name.endswith(".sh") and sys.platform != "win32":
                    try:
                        dest.chmod(dest.stat().st_mode | 0o111)
                    except Exception:
                        pass
                updated_count += 1

    _sync_requirements_if_needed(old_req, logger)
    new_ver = get_local_version_info()["version"]
    if logger:
        logger.info(f"✅ Đã tải & cập nhật {updated_count} file lên v{new_ver}.")
    return True, new_ver


def publish_update(
    new_version: str,
    notes: str,
    run_tests: bool = True,
    logger: logging.Logger | None = None,
) -> tuple[bool, str]:
    """Bump version.json, optionally run unit tests, commit tracked changes, and push to origin."""
    if not is_publisher_repo():
        return False, "Thư mục này không phải Git repository để phát hành."

    clean_ver = new_version.strip().lstrip("vV")
    if not re.match(r"^\d+\.\d+\.\d+$", clean_ver):
        return False, "Phiên bản phải có dạng X.Y.Z (ví dụ 1.2.1)."

    clean_notes = (notes or "Cập nhật cải thiện & sửa lỗi").strip()

    if run_tests:
        test_res = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            creationflags=SUBPROCESS_FLAGS,
            timeout=60,
        )
        if test_res.returncode != 0:
            err = (test_res.stderr or test_res.stdout or "Unit tests failed").strip()
            return False, f"Unit test thất bại, đã hủy phát hành:\n{err[-400:]}"

    prev_content = VERSION_FILE.read_text(encoding="utf-8") if VERSION_FILE.exists() else None
    payload = {
        "version": clean_ver,
        "notes": clean_notes,
        "updated_at": datetime.now().strftime("%Y-%m-%d"),
    }
    VERSION_FILE.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    try:
        # Stage all changes respecting .gitignore, then explicitly unstage any sensitive patterns if tracked
        add_res = subprocess.run(
            ["git", "add", "-A"],
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            creationflags=SUBPROCESS_FLAGS,
            timeout=20,
        )
        if add_res.returncode != 0:
            raise RuntimeError(add_res.stderr.strip() or "git add thất bại")

        for secret_glob in ("config.json", "*.log", "*.env", ".env*"):
            subprocess.run(
                ["git", "reset", "-q", "--", secret_glob],
                cwd=str(BASE_DIR),
                capture_output=True,
                creationflags=SUBPROCESS_FLAGS,
            )

        commit_msg = f"Release v{clean_ver}: {clean_notes}"
        cmt_res = subprocess.run(
            ["git", "commit", "-m", commit_msg],
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            creationflags=SUBPROCESS_FLAGS,
            timeout=30,
        )
        if cmt_res.returncode != 0:
            msg = (cmt_res.stderr or cmt_res.stdout or "git commit thất bại").strip()
            raise RuntimeError(msg)

        push_res = subprocess.run(
            ["git", "push", "origin", GITHUB_BRANCH],
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            creationflags=SUBPROCESS_FLAGS,
            timeout=45,
        )
        if push_res.returncode != 0:
            msg = (push_res.stderr or push_res.stdout or "git push thất bại").strip()
            raise RuntimeError(msg)

        if logger:
            logger.info(f"🚀 Đã phát hành v{clean_ver} lên GitHub: {clean_notes}")
        return True, f"Đã phát hành thành công v{clean_ver} lên GitHub!"
    except Exception as exc:
        if prev_content is not None:
            VERSION_FILE.write_text(prev_content, encoding="utf-8")
        return False, str(exc)
