import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import urllib.request
import zipfile

try:
    import winreg
except ImportError:
    winreg = None  # Non-Windows platforms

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
    """Safety guard: only allow cleaning a dedicated Roblox folder (never drive root or system/user root dirs)."""
    resolved = target_dir.resolve()
    min_parts = 3 if watchdog.IS_WINDOWS else 2
    if len(resolved.parts) < min_parts:
        return False

    norm = resolved.as_posix().rstrip("/").lower()
    home_norm = Path.home().resolve().as_posix().rstrip("/").lower()
    forbidden_exact = {
        "",
        "/",
        home_norm,
        f"{home_norm}/desktop",
        f"{home_norm}/documents",
        f"{home_norm}/downloads",
        "c:",
        "c:/windows",
        "c:/program files",
        "c:/program files (x86)",
        "/applications",
        "/usr",
        "/system",
        "/users",
        "/home",
    }
    if norm in forbidden_exact:
        return False

    if watchdog.IS_MACOS and resolved.name.lower() == "roblox.app":
        return (resolved / "Contents" / "MacOS" / "RobloxPlayer").exists() or (resolved / "Contents").exists()

    if not resolved.exists() or not resolved.is_dir():
        return False

    return (
        (resolved / "RobloxPlayerBeta.exe").exists()
        or (resolved / "RobloxPlayerLauncher.exe").exists()
        or (resolved / "AppSettings.xml").exists()
        or not any(resolved.iterdir())
    )


def _is_roblox_version_dir(candidate: Path) -> bool:
    """Return True if candidate directory looks like a Roblox installation folder."""
    try:
        if not candidate.exists() or not candidate.is_dir():
            return False
        if watchdog.IS_MACOS and candidate.name.lower() == "roblox.app":
            return (candidate / "Contents").exists()
        return (
            (candidate / "RobloxPlayerBeta.exe").exists()
            or (candidate / "RobloxPlayerLauncher.exe").exists()
            or (candidate / "AppSettings.xml").exists()
        )
    except Exception:
        return False


def resolve_roblox_target_dir(raw_path: str) -> tuple[Path, Path]:
    """Resolve user-supplied Roblox file or folder path into (install_dir, exe_path).

    Supports both an executable path (e.g. D:\\Roblox\\RobloxPlayerBeta.exe)
    and a plain/empty/new directory path (e.g. D:\\Roblox).
    """
    cleaned = (raw_path or "").strip().strip('"')
    p = Path(cleaned)
    if p.name.lower().endswith(".app"):
        return p, p
    if p.is_dir() or (not p.exists() and not p.suffix):
        return p, p / watchdog.ROBLOX_PROCESS
    return p.parent, p


def _add_candidate_dir(found: list[Path], seen: set[str], candidate: Path | None) -> None:
    if candidate is None:
        return
    try:
        resolved = candidate.resolve()
        if not _is_roblox_version_dir(resolved) or not _is_safe_roblox_dir(resolved):
            return
        key = resolved.as_posix().lower() if watchdog.IS_WINDOWS else resolved.as_posix()
        if key not in seen:
            seen.add(key)
            found.append(resolved)
    except Exception:
        pass


def _find_windows_registry_roblox_dirs() -> list[Path]:
    """Query HKCU/HKLM registry keys (roblox-player protocol & Uninstall) for Roblox paths."""
    dirs: list[Path] = []
    if not watchdog.IS_WINDOWS or winreg is None:
        return dirs

    reg_queries = [
        (winreg.HKEY_CURRENT_USER, r"Software\Classes\roblox-player\shell\open\command"),
        (winreg.HKEY_CLASSES_ROOT, r"roblox-player\shell\open\command"),
        (winreg.HKEY_CURRENT_USER, r"Software\Roblox\RobloxPlayer\Installer"),
    ]
    for hive, subkey in reg_queries:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                val, _ = winreg.QueryValueEx(key, "")
                if isinstance(val, str):
                    m = re.search(r'"([^"]+RobloxPlayer(?:Beta|Launcher)?\.exe)"|([A-Za-z]:\\[^\s"]+RobloxPlayer(?:Beta|Launcher)?\.exe)', val, re.IGNORECASE)
                    if m:
                        exe_p = Path(m.group(1) or m.group(2))
                        dirs.append(exe_p.parent)
        except Exception:
            pass

    # Scan Uninstall keys for Bloxstrap / Fishstrap / Roblox Player DisplayIcon/InstallLocation
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        uninstall_root = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
        try:
            with winreg.OpenKey(hive, uninstall_root) as root_key:
                idx = 0
                while True:
                    try:
                        name = winreg.EnumKey(root_key, idx)
                        idx += 1
                    except OSError:
                        break
                    if not any(tag in name.lower() for tag in ("roblox", "bloxstrap", "fishstrap")):
                        continue
                    try:
                        with winreg.OpenKey(root_key, name) as item_key:
                            for val_name in ("InstallLocation", "DisplayIcon"):
                                try:
                                    raw_v, _ = winreg.QueryValueEx(item_key, val_name)
                                    if isinstance(raw_v, str) and raw_v.strip():
                                        cleaned = raw_v.strip().strip('"').split(",")[0]
                                        p = Path(cleaned)
                                        dirs.append(p.parent if p.suffix.lower() == ".exe" else p)
                                except OSError:
                                    pass
                    except OSError:
                        pass
        except OSError:
            pass

    return dirs


def find_installed_roblox_dirs(configured_exe: str = "") -> list[Path]:
    """Discover all installed Roblox folders anywhere on the machine (configured, running, registry, standard dirs)."""
    found: list[Path] = []
    seen: set[str] = set()

    # 1. Configured path from Watchdog settings (and sibling Versions/version-* if applicable)
    cfg_str = (configured_exe or "").strip().strip('"')
    if cfg_str:
        cfg_p = Path(cfg_str)
        if cfg_p.name.lower().endswith(".app"):
            _add_candidate_dir(found, seen, cfg_p)
        elif ".app/" in cfg_p.as_posix().lower() or ".app\\" in str(cfg_p).lower():
            for parent in [cfg_p, *cfg_p.parents]:
                if parent.name.lower().endswith(".app"):
                    _add_candidate_dir(found, seen, parent)
                    break
        else:
            cand = cfg_p.parent if cfg_p.is_file() or cfg_p.suffix else cfg_p
            _add_candidate_dir(found, seen, cand)

    # 2. Live running Roblox process executable path
    if watchdog.IS_WINDOWS:
        try:
            ps_res = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Get-Process RobloxPlayerBeta,RobloxPlayerLauncher -ErrorAction SilentlyContinue | "
                    "Where-Object { $_.Path } | Select-Object -ExpandProperty Path",
                ],
                capture_output=True,
                text=True,
                creationflags=watchdog.SUBPROCESS_FLAGS,
                timeout=6,
            )
            for ln in (ps_res.stdout or "").splitlines():
                ln = ln.strip()
                if ln:
                    _add_candidate_dir(found, seen, Path(ln).parent)
        except Exception:
            pass

        # 3. Registry discovery (finds custom drives / non-default folders)
        for reg_dir in _find_windows_registry_roblox_dirs():
            _add_candidate_dir(found, seen, reg_dir)
            if (reg_dir / "Versions").is_dir():
                for child in (reg_dir / "Versions").iterdir():
                    _add_candidate_dir(found, seen, child)

        # 4. Standard Windows / Launcher install roots
        roots: list[Path] = []
        for env_key in ("LOCALAPPDATA", "APPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
            val = os.environ.get(env_key)
            if not val:
                continue
            base = Path(val)
            for sub in (
                base / "Roblox" / "Versions",
                base / "Bloxstrap" / "Versions",
                base / "Fishstrap" / "Versions",
            ):
                roots.append(sub)

        for vroot in roots:
            try:
                if vroot.is_dir():
                    for child in vroot.iterdir():
                        _add_candidate_dir(found, seen, child)
            except Exception:
                pass

        # 5. Fast check for common custom-drive folders (no recursive disk scan)
        for drv in ("C", "D", "E", "F"):
            for custom in (Path(f"{drv}:\\Roblox"), Path(f"{drv}:\\Games\\Roblox")):
                try:
                    if custom.is_dir():
                        _add_candidate_dir(found, seen, custom)
                        if (custom / "Versions").is_dir():
                            for child in (custom / "Versions").iterdir():
                                _add_candidate_dir(found, seen, child)
                except Exception:
                    pass
    elif watchdog.IS_MACOS:
        for app_dir in (Path("/Applications/Roblox.app"), Path.home() / "Applications" / "Roblox.app"):
            _add_candidate_dir(found, seen, app_dir)
    else:
        for linux_dir in (
            Path.home() / ".local" / "share" / "applications",
            Path.home() / ".var" / "app" / "org.vinegarhq.Sober",
        ):
            _add_candidate_dir(found, seen, linux_dir)

    return found


def remove_roblox_versions(
    target_dirs: list[Path],
    logger: logging.Logger | None = None,
) -> tuple[int, list[str]]:
    """Kill running Roblox processes and delete the specified Roblox version directories safely.

    Returns (removed_dir_count, errors).
    """
    log = logger or logging.getLogger("watchdog")
    # Ensure Roblox & helper processes are not holding open file handles
    watchdog.kill_process_name(watchdog.ROBLOX_PROCESS)
    if watchdog.IS_WINDOWS:
        watchdog.kill_process_name("RobloxPlayerLauncher.exe")
        watchdog.kill_process_name("RobloxCrashHandler.exe")
    time.sleep(0.5)

    removed_dirs = 0
    errors: list[str] = []

    for raw_dir in target_dirs:
        t_dir = Path(raw_dir).resolve()
        if not t_dir.exists():
            continue
        if not _is_safe_roblox_dir(t_dir):
            msg = f"Từ chối xóa '{t_dir}' vì không vượt qua kiểm tra an toàn thư mục Roblox."
            log.warning(msg)
            errors.append(msg)
            continue

        try:
            # Dedicated version-* folder or macOS .app bundle can be removed completely
            if (
                t_dir.name.lower().startswith("version-")
                or t_dir.name.lower() == "roblox.app"
                or t_dir.parent.name.lower() == "versions"
            ):
                shutil.rmtree(t_dir)
                removed_dirs += 1
                log.warning(f"🗑️ Đã xóa hoàn toàn thư mục Roblox: {t_dir}")
            else:
                count = _clean_directory(t_dir, log)
                if not any(t_dir.iterdir()):
                    try:
                        t_dir.rmdir()
                    except Exception:
                        pass
                removed_dirs += 1 if count > 0 else 0
                log.warning(f"🗑️ Đã xóa {count} mục Roblox trong: {t_dir}")
        except Exception as exc:
            msg = f"Lỗi xóa '{t_dir}': {exc}"
            log.error(msg)
            errors.append(msg)

    return removed_dirs, errors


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
