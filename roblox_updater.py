import hashlib
import io
import json
import logging
from pathlib import Path
import shutil
import urllib.request
import zipfile

import watchdog

CDN_BASE = "https://setup.rbxcdn.com"

# Standard official Roblox WindowsPlayer package -> destination subfolder map
PACKAGE_EXTRACT_MAP = {
    "RobloxApp.zip": "",
    "WebView2.zip": "",
    "WebView2RuntimeInstaller.zip": "WebView2RuntimeInstaller",
    "shaders.zip": "shaders",
    "ssl.zip": "ssl",
    "content-avatar.zip": "content/avatar",
    "content-configs.zip": "content/configs",
    "content-fonts.zip": "content/fonts",
    "content-sky.zip": "content/sky",
    "content-sounds.zip": "content/sounds",
    "content-textures2.zip": "content/textures",
    "content-models.zip": "content/models",
    "content-platform-fonts.zip": "PlatformContent/pc/fonts",
    "content-platform-dictionaries.zip": "PlatformContent/pc/shared_compression_dictionaries",
    "content-terrain.zip": "PlatformContent/pc/terrain",
    "content-textures3.zip": "PlatformContent/pc/textures",
    "extracontent-luapackages.zip": "ExtraContent/LuaPackages",
    "extracontent-translations.zip": "ExtraContent/translations",
    "extracontent-models.zip": "ExtraContent/models",
    "extracontent-textures.zip": "ExtraContent/textures",
    "extracontent-places.zip": "ExtraContent/places",
}

APP_SETTINGS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Settings>
\t<ContentFolder>content</ContentFolder>
\t<BaseUrl>http://www.roblox.com</BaseUrl>
</Settings>
"""

DEFAULT_SEED_VERSIONS = [
    {"version": "0.750.0.7502041", "upload": "version-70bb79661b974de9"},
    {"version": "0.749.0.7491426", "upload": "version-a6be0dc9d0dd480e"},
]


def get_known_versions(fetch_live: bool = True) -> list[dict]:
    """Return list of {'version': ..., 'upload': ...} ordered newest to oldest."""
    cfg = watchdog.load_config()
    known: list[dict] = list(cfg.get("known_roblox_versions") or DEFAULT_SEED_VERSIONS)

    if fetch_live:
        live = watchdog.fetch_roblox_client_version()
        if live:
            ver_num, upload = live
            known = [v for v in known if v.get("upload") != upload]
            known.insert(0, {"version": ver_num, "upload": upload})
            cfg["known_roblox_versions"] = known[:20]
            try:
                watchdog.save_config(cfg)
            except Exception:
                pass
    return known


def _fetch_bytes(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "RobloxWatchdog/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _parse_manifest(manifest_text: str) -> list[tuple[str, str]]:
    """Parse rbxPkgManifest.txt into list of (pkg_name, md5_hex)."""
    lines = [ln.strip() for ln in manifest_text.splitlines() if ln.strip()]
    if lines and lines[0] == "v0":
        lines = lines[1:]
    pkgs: list[tuple[str, str]] = []
    i = 0
    while i + 3 < len(lines):
        name = lines[i]
        md5_hex = lines[i + 1].lower()
        pkgs.append((name, md5_hex))
        i += 4
    return pkgs


def _is_safe_roblox_dir(target_dir: Path) -> bool:
    """Safety guard: only allow cleaning a dedicated Roblox folder (never drive root or system dir)."""
    resolved = target_dir.resolve()
    if len(resolved.parts) < 3:
        return False
    lowered = str(resolved).lower()
    forbidden = ("\\windows", "\\program files", "\\users\\admin\\desktop", "\\users\\admin\\documents")
    if any(lowered.endswith(f) for f in forbidden):
        return False
    return (resolved / "RobloxPlayerBeta.exe").exists() or (resolved / "AppSettings.xml").exists() or not any(resolved.iterdir())


def _clean_directory(target_dir: Path, logger: logging.Logger) -> int:
    """Delete all old files and subfolders inside target_dir safely. Returns removed count."""
    removed = 0
    for item in list(target_dir.iterdir()):
        try:
            if item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink()
            removed += 1
        except Exception as exc:
            logger.warning(f"Không thể xóa '{item.name}': {exc}")
    return removed


def download_and_install_version(
    version_upload: str,
    target_dir: Path,
    on_progress=None,
    clean_old_files: bool = True,
) -> None:
    """Download official Roblox WindowsPlayer packages from setup.rbxcdn.com, verify MD5, optionally clean old files, and extract."""
    logger = logging.getLogger("watchdog")
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    def report(ratio: float, text: str) -> None:
        if on_progress:
            on_progress(ratio, text)

    report(0.02, f"Đang tải manifest của {version_upload} từ Roblox CDN...")
    manifest_url = f"{CDN_BASE}/{version_upload}-rbxPkgManifest.txt"
    manifest_txt = _fetch_bytes(manifest_url, timeout=15).decode("utf-8", errors="ignore")
    all_pkgs = _parse_manifest(manifest_txt)

    pkgs_to_get = [(name, md5) for name, md5 in all_pkgs if name in PACKAGE_EXTRACT_MAP]
    if not pkgs_to_get:
        raise RuntimeError(f"Manifest của {version_upload} không có gói WindowsPlayer hợp lệ.")

    # Phase 1: Download & MD5-verify all packages BEFORE touching old files on disk
    downloaded: list[tuple[str, bytes]] = []
    total = len(pkgs_to_get)
    for idx, (pkg_name, expected_md5) in enumerate(pkgs_to_get, start=1):
        report((idx - 1) / (total * 1.3), f"Đang tải ({idx}/{total}): {pkg_name}...")
        pkg_url = f"{CDN_BASE}/{version_upload}-{pkg_name}"
        data = _fetch_bytes(pkg_url, timeout=60)

        actual_md5 = hashlib.md5(data).hexdigest().lower()
        if expected_md5 and actual_md5 != expected_md5:
            raise RuntimeError(f"Sai mã kiểm tra MD5 cho {pkg_name} (mong đợi {expected_md5}, nhận {actual_md5}).")
        downloaded.append((pkg_name, data))

    # Ensure Roblox isn't locking files
    watchdog.kill_process_name(watchdog.ROBLOX_PROCESS)

    # Phase 2: Safely clean old version files if requested
    if clean_old_files:
        if _is_safe_roblox_dir(target_dir):
            report(0.78, "🧹 Đang dọn sạch file phiên bản cũ...")
            removed = _clean_directory(target_dir, logger)
            logger.info(f"🧹 Đã xóa {removed} mục cũ trong {target_dir}")
        else:
            logger.warning(f"Bỏ qua bước xóa cũ vì '{target_dir}' không giống thư mục Roblox riêng.")

    # Phase 3: Extract verified packages
    for idx, (pkg_name, data) in enumerate(downloaded, start=1):
        report(0.80 + 0.18 * (idx / total), f"Đang giải nén ({idx}/{total}): {pkg_name}...")
        dest_sub = PACKAGE_EXTRACT_MAP[pkg_name]
        dest_dir = (target_dir / dest_sub).resolve() if dest_sub else target_dir.resolve()
        dest_dir.mkdir(parents=True, exist_ok=True)

        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for member in zf.infolist():
                member_path = (dest_dir / member.filename).resolve()
                if not str(member_path).startswith(str(dest_dir)):
                    continue
                zf.extract(member, dest_dir)

        logger.info(f"Đã cài đặt {pkg_name} (MD5 OK)")

    (target_dir / "AppSettings.xml").write_text(APP_SETTINGS_XML, encoding="utf-8")
    report(1.0, f"✅ Đã cài xong {version_upload} vào {target_dir}!")
    logger.info(f"✅ Cập nhật Roblox Standalone ({version_upload}) hoàn tất tại {target_dir}")
