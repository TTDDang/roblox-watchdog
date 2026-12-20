import ctypes
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")
SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)

WM_CLOSE = 0x0010
WM_NULL = 0x0000
SMTO_ABORTIFHUNG = 0x0002
SW_MAXIMIZE = 3
SW_RESTORE = 9
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_WHEEL = 0x0800
WHEEL_DELTA = 120
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
KEYEVENTF_KEYUP = 0x0002

user32 = None
kernel32 = None
wintypes = None
RECT = None
WNDENUMPROC = None

if IS_WINDOWS:
    from ctypes import wintypes as _wintypes

    wintypes = _wintypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsHungAppWindow.argtypes = [wintypes.HWND]
    user32.IsHungAppWindow.restype = wintypes.BOOL
    user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    user32.SendMessageTimeoutW.restype = wintypes.LPARAM
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos.restype = wintypes.BOOL
    user32.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_ulong]
    user32.mouse_event.restype = None
    user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_ulong]
    user32.keybd_event.restype = None


def set_keep_awake(enable: bool) -> None:
    """Prevent Windows from suspending DWM/display composition while Watchdog is running."""
    if not IS_WINDOWS or kernel32 is None:
        return
    try:
        flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED) if enable else ES_CONTINUOUS
        kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


def open_path(target: str | Path) -> None:
    """Open a file, folder, or URI across Windows, macOS, and Linux."""
    t_str = str(target)
    if IS_WINDOWS:
        os.startfile(t_str)
    elif IS_MACOS:
        subprocess.Popen(["open", t_str])
    else:
        subprocess.Popen(["xdg-open", t_str])


def get_cursor_pos() -> tuple[int, int] | None:
    if IS_WINDOWS and user32 is not None and wintypes is not None:
        pt = wintypes.POINT()
        if user32.GetCursorPos(ctypes.byref(pt)):
            return int(pt.x), int(pt.y)
    return None


def lock_workstation() -> None:
    if IS_WINDOWS and user32 is not None:
        user32.LockWorkStation()
    elif IS_MACOS:
        subprocess.run(["pmset", "displaysleepnow"], capture_output=True)
    else:
        subprocess.run(["loginctl", "lock-session"], capture_output=True)


def schedule_os_power(action: str, seconds: int) -> None:
    """Schedule OS shutdown or restart cross-platform."""
    secs = max(30, int(seconds))
    mins = max(1, (secs + 59) // 60)
    if IS_WINDOWS:
        flag = "/r" if action == "restart" else "/s"
        subprocess.run(["shutdown", "/a"], capture_output=True, creationflags=SUBPROCESS_FLAGS)
        subprocess.run(["shutdown", flag, "/t", str(secs)], capture_output=True, creationflags=SUBPROCESS_FLAGS)
    elif IS_MACOS:
        if secs <= 60:
            verb = "restart" if action == "restart" else "shut down"
            subprocess.Popen(["osascript", "-e", f'tell application "System Events" to {verb}'])
        else:
            flag = "-r" if action == "restart" else "-h"
            subprocess.Popen(["shutdown", flag, f"+{mins}"])
    else:
        flag = "-r" if action == "restart" else "-h"
        subprocess.Popen(["shutdown", flag, f"+{mins}"])


def abort_os_power() -> None:
    if IS_WINDOWS:
        subprocess.run(["shutdown", "/a"], capture_output=True, creationflags=SUBPROCESS_FLAGS)
    else:
        subprocess.run(["shutdown", "-c"], capture_output=True)


def wake_compositor() -> None:
    if IS_WINDOWS and user32 is not None:
        user32.mouse_event(MOUSEEVENTF_MOVE, 0, 0, 0, 0)


VK_MAP = {
    "esc": 0x1B, "escape": 0x1B, "enter": 0x0D, "return": 0x0D,
    "space": 0x20, "tab": 0x09, "backspace": 0x08,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74,
    "f6": 0x75, "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
}
MAC_KEYCODE_MAP = {
    "esc": 53, "escape": 53, "enter": 36, "return": 36,
    "space": 49, "tab": 48, "backspace": 51,
    "up": 126, "down": 125, "left": 123, "right": 124,
}


def press_key(key_name: str) -> bool:
    """Press and release a keyboard key by name across Windows, macOS, and Linux."""
    k = key_name.strip().lower()
    if IS_WINDOWS and user32 is not None:
        vk = VK_MAP.get(k)
        if vk is None and len(k) == 1 and k.isalnum():
            vk = ord(k.upper())
        if vk is None:
            return False
        user32.keybd_event(vk, 0, 0, 0)
        time.sleep(0.08)
        user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
        return True
    if IS_MACOS:
        if k in MAC_KEYCODE_MAP:
            subprocess.run(["osascript", "-e", f'tell application "System Events" to key code {MAC_KEYCODE_MAP[k]}'], capture_output=True)
            return True
        if len(k) == 1 and k.isalnum():
            subprocess.run(["osascript", "-e", f'tell application "System Events" to keystroke "{k}"'], capture_output=True)
            return True
        return False
    if shutil.which("xdotool"):
        xdo_map = {"esc": "Escape", "enter": "Return", "space": "space", "tab": "Tab", "backspace": "BackSpace", "up": "Up", "down": "Down", "left": "Left", "right": "Right"}
        sym = xdo_map.get(k, k)
        subprocess.run(["xdotool", "key", sym], capture_output=True)
        return True
    return False


def is_internet_online(timeout: float = 4.0) -> bool:
    """Return True if roblox.com:443 is reachable."""
    try:
        with socket.create_connection(("clientsettings.roblox.com", 443), timeout=timeout):
            return True
    except OSError:
        return False


ROBLOX_PROCESS = "RobloxPlayerBeta.exe" if IS_WINDOWS else ("RobloxPlayer" if IS_MACOS else "sober")
WERFAULT_PROCESS = "WerFault.exe" if IS_WINDOWS else ""
DISCONNECT_LOG_MARKERS = (
    "Lost connection with the server",
    "You were kicked from this experience",
    "Same account launched from different device",
    "Error Code: 277",
    "Error Code: 279",
    "Error Code: 267",
)
RECONNECT_LOG_MARKERS = (
    "Connection accepted",
    "Joining game",
)
OUTDATED_LOG_MARKERS = (
    "Error Code: 280",
    "Your version of Roblox may be out of date",
)

ROBLOX_VERSION_API = "https://clientsettings.roblox.com/v2/client-version/WindowsPlayer"
BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_PATH = BASE_DIR / "watchdog.log"
CAPTURES_DIR = BASE_DIR / "captures"


def setup_logging() -> logging.Logger:
    logger = logging.getLogger("watchdog")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger
    fmt = logging.Formatter("[%(asctime)s] %(levelname)s: %(message)s", "%Y-%m-%d %H:%M:%S")

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    file_handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
    file_handler.setFormatter(fmt)

    logger.addHandler(console)
    logger.addHandler(file_handler)
    return logger


def save_config(cfg: dict) -> None:
    with CONFIG_PATH.open("w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
        f.write("\n")


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        example_path = BASE_DIR / "config.example.json"
        if example_path.exists():
            CONFIG_PATH.write_text(example_path.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            raise FileNotFoundError(f"Không tìm thấy file cấu hình: {CONFIG_PATH}")
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def get_running_processes() -> dict[str, list[int]]:
    """Return a mapping of lowercase process name -> list of PIDs (Windows, macOS, Linux)."""
    procs: dict[str, list[int]] = {}
    if IS_WINDOWS:
        result = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            creationflags=SUBPROCESS_FLAGS,
        )
        for line in result.stdout.splitlines():
            line = line.strip()
            if not line or not line.startswith('"'):
                continue
            parts = [p.strip('"') for p in line.split('","')]
            if len(parts) >= 2:
                name = parts[0].lower()
                try:
                    pid = int(parts[1])
                    procs.setdefault(name, []).append(pid)
                except ValueError:
                    continue
        return procs

    result = subprocess.run(["ps", "-eo", "pid=,comm="], capture_output=True, text=True, errors="ignore")
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2:
            try:
                pid = int(parts[0])
                name = Path(parts[1]).name.lower()
                procs.setdefault(name, []).append(pid)
            except ValueError:
                continue
    return procs


def enum_visible_windows() -> list[tuple[int, int, str]]:
    """Return list of (hwnd, pid, title) for all visible top-level windows."""
    if not IS_WINDOWS or user32 is None or WNDENUMPROC is None or wintypes is None:
        return []
    windows: list[tuple[int, int, str]] = []

    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        windows.append((hwnd, pid.value, title))
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return windows


def is_window_hung(hwnd: int, timeout_ms: int = 1500) -> bool:
    if not IS_WINDOWS or user32 is None:
        return False
    if user32.IsHungAppWindow(hwnd):
        return True
    res = ctypes.c_ulong(0)
    ok = user32.SendMessageTimeoutW(
        hwnd, WM_NULL, 0, 0, SMTO_ABORTIFHUNG, timeout_ms, ctypes.byref(res)
    )
    return ok == 0


def find_error_windows(
    windows: list[tuple[int, int, str]],
    keywords: list[str],
    werfault_pids: set[int],
    my_app_pids: set[int],
) -> list[tuple[int, int, str]]:
    """Find visible error/crash dialog windows."""
    matches: list[tuple[int, int, str]] = []
    lowered_kw = [k.lower() for k in keywords if k]
    for hwnd, pid, title in windows:
        if pid in werfault_pids:
            matches.append((hwnd, pid, title or "WerFault"))
            continue
        t_low = title.lower()
        if any(kw in t_low for kw in lowered_kw):
            # Avoid matching the watchdog's own console window
            if pid == os.getpid():
                continue
            matches.append((hwnd, pid, title))
            continue
        # Also catch small modal error boxes belonging to my_app with empty/generic titles
        if pid in my_app_pids and any(w in t_low for w in ("warning", "fatal", "lỗi")):
            matches.append((hwnd, pid, title))
    return matches


def kill_pid(pid: int) -> None:
    if IS_WINDOWS:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            creationflags=SUBPROCESS_FLAGS,
        )
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def kill_process_name(name: str) -> None:
    if not name:
        return
    if IS_WINDOWS:
        subprocess.run(
            ["taskkill", "/F", "/IM", name],
            capture_output=True,
            creationflags=SUBPROCESS_FLAGS,
        )
    else:
        subprocess.run(["pkill", "-9", "-f", name], capture_output=True)


def check_roblox_log_disconnect(session_start_ts: float) -> str | None:
    """Check latest Roblox log modified after session_start_ts for disconnect messages."""
    if IS_WINDOWS:
        local_app = os.environ.get("LOCALAPPDATA")
        if not local_app:
            return None
        log_dir = Path(local_app) / "Roblox" / "logs"
    elif IS_MACOS:
        log_dir = Path.home() / "Library" / "Logs" / "Roblox"
    else:
        log_dir = Path.home() / ".var" / "app" / "org.vinegarhq.Sober" / "data" / "sober" / "roblox" / "logs"
    if not log_dir.exists():
        return None
    try:
        logs = sorted(log_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return None
    if not logs:
        return None
    latest = logs[0]
    try:
        if latest.stat().st_mtime < session_start_ts:
            return None
        # Read tail of the log (last 32 KB)
        with latest.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 32768), os.SEEK_SET)
            tail = f.read().decode("utf-8", errors="ignore")
        for marker in OUTDATED_LOG_MARKERS:
            if marker in tail:
                return f"OUTDATED:{marker}"
        for marker in DISCONNECT_LOG_MARKERS:
            idx = tail.rfind(marker)
            if idx != -1:
                after = tail[idx + len(marker) :]
                if any(ok in after for ok in RECONNECT_LOG_MARKERS):
                    return None
                return marker
    except OSError:
        return None
    return None


def click_at(x: int, y: int) -> None:
    if IS_WINDOWS and user32 is not None:
        user32.SetCursorPos(x, y)
        time.sleep(0.05)
        # Trigger real mouse-move events so Roblox UI updates hover state (pointer -> hand)
        user32.mouse_event(MOUSEEVENTF_MOVE, 2, 0, 0, 0)
        time.sleep(0.05)
        user32.mouse_event(MOUSEEVENTF_MOVE, -2, 0, 0, 0)
        time.sleep(0.15)
        user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        time.sleep(0.12)
        user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    elif IS_MACOS and shutil.which("cliclick"):
        subprocess.run(["cliclick", f"c:{x},{y}"], capture_output=True)
    elif shutil.which("xdotool"):
        subprocess.run(["xdotool", "mousemove", str(x), str(y), "click", "1"], capture_output=True)


def scroll_at(x: int | None = None, y: int | None = None, clicks: int = -5) -> None:
    """Move cursor (optional) and scroll mouse wheel. Positive = up, negative = down."""
    if IS_WINDOWS and user32 is not None:
        if x is not None and y is not None:
            user32.SetCursorPos(int(x), int(y))
            time.sleep(0.05)
            user32.mouse_event(MOUSEEVENTF_MOVE, 2, 0, 0, 0)
            time.sleep(0.05)
            user32.mouse_event(MOUSEEVENTF_MOVE, -2, 0, 0, 0)
            time.sleep(0.1)

        step = 1 if clicks > 0 else -1
        for _ in range(abs(int(clicks))):
            dw_data = ctypes.c_uint32(step * WHEEL_DELTA).value
            user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, dw_data, 0)
            time.sleep(0.04)
    elif shutil.which("xdotool"):
        if x is not None and y is not None:
            subprocess.run(["xdotool", "mousemove", str(int(x)), str(int(y))], capture_output=True)
        btn = "4" if clicks > 0 else "5"
        for _ in range(abs(int(clicks))):
            subprocess.run(["xdotool", "click", btn], capture_output=True)


def find_vn_popup_close_pos(img=None) -> tuple[int, int] | None:
    """Use PIL + numpy to locate the 'X' close button on the Roblox VN popup across resolutions & DPI scales."""
    try:
        from PIL import ImageGrab
        import numpy as np

        provided_img = img is not None
        if img is None:
            img = ImageGrab.grab()
        arr = np.asarray(img.convert("RGB"))
        h, w, _ = arr.shape

        y1, y2 = max(16, int(h * 0.028)), int(h * 0.28)
        x1, x2 = int(w * 0.15), int(w * 0.85)
        roi = arr[y1:y2, x1:x2]

        # White / off-white modal header, ignoring full-width titlebars (>72% width) and tiny specks (<15%)
        white = (roi[:, :, 0] > 225) & (roi[:, :, 1] > 225) & (roi[:, :, 2] > 225)
        row_counts = white.sum(axis=1)
        popup_rows = np.where((row_counts > int(w * 0.15)) & (row_counts < int(w * 0.72)))[0]
        if len(popup_rows) == 0:
            return None

        top_rel = int(popup_rows[0])
        col_mask = white[top_rel : min(top_rel + 40, roi.shape[0]), :].mean(axis=0) > 0.65
        popup_cols = np.where(col_mask)[0]
        if len(popup_cols) == 0:
            return None

        left_rel = int(popup_cols[0])
        right_rel = int(popup_cols[-1])

        dy1, dy2 = top_rel + max(6, int(h * 0.008)), top_rel + max(55, int(h * 0.055))
        dx_inner = max(6, int(w * 0.004))
        dx_outer = max(65, int(w * 0.045))

        # Check top-left corner first (standard Roblox VN popup), then top-right fallback
        corners = [
            (left_rel + dx_inner, left_rel + dx_outer),
            (max(left_rel, right_rel - dx_outer), max(left_rel, right_rel - dx_inner)),
        ]
        for cx1, cx2 in corners:
            box = roi[dy1:dy2, cx1:cx2]
            if box.size == 0:
                continue
            dark = (box[:, :, 0] < 150) & (box[:, :, 1] < 150) & (box[:, :, 2] < 150)
            ys, xs = np.where(dark)
            if len(xs) >= 5:
                cx = x1 + cx1 + int(np.median(xs))
                cy = y1 + dy1 + int(np.median(ys))
                # Map grabbed pixels to SetCursorPos coordinate space if DPI-scaled
                if not provided_img and IS_WINDOWS and user32 is not None:
                    try:
                        sys_w = int(user32.GetSystemMetrics(0))
                        sys_h = int(user32.GetSystemMetrics(1))
                        if sys_w > 0 and sys_h > 0 and (sys_w != w or sys_h != h):
                            cx = int(round(cx * sys_w / w))
                            cy = int(round(cy * sys_h / h))
                    except Exception:
                        pass
                return cx, cy
        return None
    except Exception:
        return None


def find_window_by_title(title_exact_or_sub: str, exact: bool = False) -> tuple[int, int, str] | None:
    target = title_exact_or_sub.lower()
    for hwnd, pid, title in enum_visible_windows():
        t_low = title.lower()
        if (exact and t_low == target) or (not exact and target in t_low):
            return hwnd, pid, title
    return None


def _clean_path_str(raw: str | None) -> str:
    """Strip whitespace and surrounding quotes (e.g. from Explorer 'Copy as path')."""
    return (raw or "").strip().strip('"').strip("'")


def _is_placeholder_app_path(path_str: str) -> bool:
    if not path_str:
        return True
    if "Path\\To\\" in path_str or "Path/To/" in path_str:
        return True
    return Path(path_str).name.lower() == "companionapp.exe"


def _resolve_app_proc_name(cfg: dict) -> str:
    """Resolve companion app process name cleanly, repairing empty/placeholder entries."""
    app_cfg_path = _clean_path_str(cfg.get("my_app_path"))
    raw_proc = (cfg.get("my_app_process_name") or "").strip().lower()
    if app_cfg_path and not _is_placeholder_app_path(app_cfg_path):
        if not raw_proc or raw_proc == "companionapp.exe":
            return Path(app_cfg_path).name.lower()
    return raw_proc


def _spawn_process_or_open(cmd: list[str], cwd: str, fallback_target: Path | str, logger: logging.Logger) -> int | None:
    """Launch a subprocess, falling back to OS shell open (UAC-capable) on WinError 740 / OSError."""
    try:
        proc = subprocess.Popen(cmd, cwd=cwd)
        return proc.pid
    except OSError as exc:
        logger.warning(f"Popen gặp lỗi ({exc}), thử mở qua hệ điều hành...")
        open_path(fallback_target)
        return None


def launch_roblox(cfg: dict, logger: logging.Logger, stop_event: threading.Event | None = None) -> None:
    roblox_exe = _clean_path_str(cfg.get("roblox_exe_path"))
    is_placeholder = "Path\\To\\" in roblox_exe or "Path/To/" in roblox_exe
    if roblox_exe and not is_placeholder:
        exe_path = Path(roblox_exe)
        if not exe_path.exists():
            raise FileNotFoundError(f"Không tìm thấy Roblox tại: {exe_path} (vui lòng chọn lại file/thư mục Roblox trong Cấu hình)")
        logger.info(f"Đang mở trực tiếp Roblox: {exe_path}")
        _spawn_process_or_open([str(exe_path)], str(exe_path.parent), exe_path, logger)

        startup_wait = int(cfg.get("roblox_startup_wait_sec", 6))
        logger.info(f"Đợi {startup_wait}s để cửa sổ Roblox hiện lên...")
        if _interruptible_sleep(startup_wait, stop_event):
            return

        roblox_win = None
        for _ in range(10):
            if stop_event and stop_event.is_set():
                return
            roblox_win = find_window_by_title("Roblox", exact=True)
            if not roblox_win:
                rb_pids = set(get_running_processes().get(ROBLOX_PROCESS.lower(), []))
                for hwnd_c, pid_c, title_c in enum_visible_windows():
                    if pid_c in rb_pids and "roblox" in (title_c or "").lower():
                        roblox_win = (hwnd_c, pid_c, title_c)
                        break
            if roblox_win:
                break
            if _interruptible_sleep(1, stop_event):
                return

        if not roblox_win:
            logger.warning("Không tìm thấy cửa sổ 'Roblox' sau khi mở.")
            return

        hwnd = roblox_win[0]
        if cfg.get("maximize_roblox", True):
            user32.ShowWindow(hwnd, SW_MAXIMIZE)
            user32.SetForegroundWindow(hwnd)
            if _interruptible_sleep(1.5, stop_event):
                return
        else:
            user32.ShowWindow(hwnd, SW_RESTORE)
            user32.SetForegroundWindow(hwnd)
            if _interruptible_sleep(0.5, stop_event):
                return

        if cfg.get("close_vn_popup", False):
            # Poll up to ~6s because WebView popup on laptops often finishes rendering after window maximize
            clicked_any = False
            for attempt in range(7):
                if stop_event and stop_event.is_set():
                    return
                pos = find_vn_popup_close_pos()
                if pos:
                    px, py = pos
                    clicked_any = True
                    logger.info(f"Tự động phát hiện dấu X popup VN tại ({px}, {py}) - bấm đóng...")
                    click_at(px, py)
                    if _interruptible_sleep(0.8, stop_event):
                        return
                    # Verify whether popup closed cleanly
                    if not find_vn_popup_close_pos():
                        logger.info("✅ Popup Roblox VN đã đóng thành công.")
                        break
                else:
                    if attempt == 0:
                        logger.info("Đang chờ popup Roblox VN xuất hiện để tự đóng...")
                    if _interruptible_sleep(0.9, stop_event):
                        return
            if not clicked_any:
                logger.info("ℹ️ Không phát hiện popup Roblox VN trên màn hình (bỏ qua bước đóng popup).")

        for step in cfg.get("roblox_join_clicks") or []:
            if stop_event and stop_event.is_set():
                return
            x, y = int(step["x"]), int(step["y"])
            wait_s = float(step.get("wait_sec", 2))
            desc = step.get("desc", "")
            logger.info(f"Thao tác vào game: {desc} tại ({x}, {y})")
            click_at(x, y)
            if _interruptible_sleep(wait_s, stop_event):
                return
        return

    private_url = (cfg.get("private_server_url") or "").strip()
    place_id = str(cfg.get("place_id") or "").strip()

    if private_url:
        target = private_url
    elif place_id and place_id != "REPLACE_WITH_PLACE_ID":
        target = f"roblox://experiences/start?placeId={place_id}"
    else:
        raise ValueError("Chưa cấu hình 'roblox_exe_path', 'place_id' hoặc 'private_server_url' trong config.json")

    logger.info(f"Đang mở Roblox: {target}")
    open_path(target)


def launch_my_app(cfg: dict, logger: logging.Logger) -> int | None:
    app_path_str = _clean_path_str(cfg.get("my_app_path"))
    if _is_placeholder_app_path(app_path_str):
        logger.warning("Chưa cấu hình 'my_app_path' trong config.json, bỏ qua bước mở tool riêng.")
        return None

    app_path = Path(app_path_str)
    if not app_path.exists():
        logger.error(f"Không tìm thấy file tool riêng: {app_path}")
        return None

    args = cfg.get("my_app_args") or []
    cwd = str(app_path.parent)
    logger.info(f"Đang khởi động tool riêng: {app_path}")

    if app_path.suffix.lower() == ".py":
        return _spawn_process_or_open([sys.executable, str(app_path), *args], cwd, app_path, logger)
    if app_path.suffix.lower() in (".exe", ".bat", ".cmd", ".sh"):
        return _spawn_process_or_open([str(app_path), *args], cwd, app_path, logger)

    # Other file types (.app, .ahk, shortcuts, etc.)
    open_path(app_path)
    return None


def capture_evidence(
    reason: str,
    windows: list[tuple[int, int, str]],
    logger: logging.Logger,
) -> Path | None:
    """Save a screenshot and visible window list before killing processes. Returns PNG path."""
    try:
        CAPTURES_DIR.mkdir(exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")

        win_txt = CAPTURES_DIR / f"{stamp}_windows.txt"
        lines = [f"Reason: {reason}", f"Time: {stamp}", "", "Visible windows (PID | Title):"]
        for _hwnd, pid, title in windows:
            if title.strip():
                lines.append(f"  {pid:>6} | {title}")
        win_txt.write_text("\n".join(lines), encoding="utf-8")

        png_path = CAPTURES_DIR / f"{stamp}_screen.png"
        try:
            from PIL import ImageGrab
            set_keep_awake(True)
            wake_compositor()
            time.sleep(0.1)
            img = ImageGrab.grab(all_screens=False) if (IS_WINDOWS or IS_MACOS) else ImageGrab.grab()
            img.save(str(png_path), format="PNG")
            img.close()
        except Exception:
            if IS_WINDOWS:
                ps_cmd = (
                    "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
                    "$b = [System.Windows.Forms.SystemInformation]::VirtualScreen; "
                    "$bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height; "
                    "$g = [System.Drawing.Graphics]::FromImage($bmp); "
                    "$g.CopyFromScreen($b.Left, $b.Top, 0, 0, $bmp.Size); "
                    f"$bmp.Save('{str(png_path)}', [System.Drawing.Imaging.ImageFormat]::Png); "
                    "$g.Dispose(); $bmp.Dispose()"
                )
                subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps_cmd],
                    capture_output=True,
                    timeout=5,
                    creationflags=SUBPROCESS_FLAGS,
                )
            elif IS_MACOS and shutil.which("screencapture"):
                subprocess.run(["screencapture", "-x", str(png_path)], capture_output=True, timeout=5)
            elif IS_LINUX and shutil.which("gnome-screenshot"):
                subprocess.run(["gnome-screenshot", "-f", str(png_path)], capture_output=True, timeout=5)
        logger.info(f"Đã lưu ảnh hiện trường tại: {png_path}")
        # Auto-cleanup old captures to prevent disk bloat (keep newest 30 pairs)
        all_pngs = sorted(CAPTURES_DIR.glob("*_screen.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old_png in all_pngs[30:]:
            old_txt = old_png.with_name(old_png.name.replace("_screen.png", "_windows.txt"))
            old_png.unlink(missing_ok=True)
            old_txt.unlink(missing_ok=True)
        return png_path if png_path.exists() else None
    except Exception as exc:
        logger.warning(f"Không thể chụp ảnh hiện trường: {exc}")
        return None


def capture_screen_thumbnail():
    """Return a lightweight 160x90 grayscale numpy array for visual freeze detection."""
    try:
        from PIL import ImageGrab
        import numpy as np
        img = ImageGrab.grab(all_screens=False).convert("L").resize((160, 90))
        arr = np.asarray(img, dtype=np.float32)
        img.close()
        return arr
    except Exception:
        return None


def _match_attach_window(
    pid: int,
    title: str,
    target_title: str,
    target_pid: int | None,
    app_pids: set[int],
    app_stem: str,
) -> bool:
    """Match a visible window belonging to the companion tool via explicit title, PID, process, or stem."""
    t_low = (title or "").lower()
    if target_title and target_title != "companionapp" and target_title in t_low:
        return True
    if target_pid and pid == target_pid:
        return True
    if pid in app_pids:
        return True
    if app_stem and app_stem not in ("companionapp", "yourtool") and app_stem in t_low:
        return True
    return False


def click_attach_button(
    cfg: dict,
    logger: logging.Logger,
    target_pid: int | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    """Wait for the tool's main window and click its Attach button."""
    if not cfg.get("auto_click_attach", False):
        logger.info("ℹ️ Bỏ qua bước tự bấm Attach (tùy chọn 'Tự bấm Attach' đang TẮT).")
        return

    raw_title = (cfg.get("attach_window_title") or "").strip()
    target_title = raw_title.lower()
    app_path_str = _clean_path_str(cfg.get("my_app_path"))
    app_proc_name = _resolve_app_proc_name(cfg)
    app_stem = Path(app_path_str).stem.lower() if app_path_str else (Path(app_proc_name).stem.lower() if app_proc_name else "")

    offset_right = int(cfg.get("attach_offset_from_right", 48))
    offset_top = int(cfg.get("attach_offset_from_top", 56))
    wait_sec = max(1, int(cfg.get("wait_after_app_launch_sec", 5)))
    label_hint = raw_title if (raw_title and target_title != "companionapp") else (app_proc_name or "tool phụ")

    logger.info(f"Đợi {wait_sec}s để cửa sổ '{label_hint}' tải xong trước khi bấm Attach...")
    if _interruptible_sleep(wait_sec, stop_event):
        return

    if not IS_WINDOWS or user32 is None:
        return

    for _ in range(12):
        if stop_event and stop_event.is_set():
            return
        procs = get_running_processes()
        app_pids = set(procs.get(app_proc_name, [])) if app_proc_name else set()

        for hwnd, pid, title in enum_visible_windows():
            if not _match_attach_window(pid, title, target_title, target_pid, app_pids, app_stem):
                continue
            rect = RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                width = rect.right - rect.left
                height = rect.bottom - rect.top
                if width > 250 and height > 150:
                    user32.ShowWindow(hwnd, SW_RESTORE)
                    user32.SetForegroundWindow(hwnd)
                    if _interruptible_sleep(0.4, stop_event):
                        return
                    click_x = rect.right - offset_right
                    click_y = rect.top + offset_top
                    logger.info(f"Bấm Attach tại ({click_x}, {click_y}) trên cửa sổ '{title}' (PID={pid})")
                    click_at(click_x, click_y)
                    return
        if _interruptible_sleep(1, stop_event):
            return

    logger.warning(f"Không tìm thấy cửa sổ '{label_hint}' (PID={target_pid}) để bấm Attach.")


def recover(
    cfg: dict,
    logger: logging.Logger,
    error_windows: list[tuple[int, int, str]],
    tracked_app_pid: int | None,
    reason: str = "",
    windows: list[tuple[int, int, str]] | None = None,
    stop_event: threading.Event | None = None,
) -> tuple[int | None, float]:
    if stop_event and stop_event.is_set():
        return tracked_app_pid, time.time()

    if reason and windows is not None:
        capture_evidence(reason, windows, logger)

    # 1. Close error dialogs first
    error_pids: set[int] = set()
    for hwnd, pid, title in error_windows:
        logger.info(f"Đang đóng hộp thoại lỗi: '{title}' (PID={pid})")
        if IS_WINDOWS and user32 is not None:
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        if pid and pid != os.getpid():
            error_pids.add(pid)

    if _interruptible_sleep(1, stop_event):
        return tracked_app_pid, time.time()

    # 2. Force-kill WerFault, error-box owners, Roblox, and user's app
    for pid in error_pids:
        kill_pid(pid)
    kill_process_name(WERFAULT_PROCESS)
    kill_process_name(ROBLOX_PROCESS)

    if not is_roblox_only(cfg):
        if tracked_app_pid:
            kill_pid(tracked_app_pid)
        app_proc_name = (cfg.get("my_app_process_name") or "").strip()
        if app_proc_name and app_proc_name.lower() not in ("python.exe", "pythonw.exe", "cmd.exe"):
            kill_process_name(app_proc_name)

    if _interruptible_sleep(3, stop_event):
        return None, time.time()

    # 3. Relaunch Roblox
    session_start = time.time()
    launch_roblox(cfg, logger, stop_event=stop_event)
    if stop_event and stop_event.is_set():
        return None, session_start

    wait_sec = int(cfg.get("wait_after_roblox_sec", 20))
    logger.info(f"Đợi {wait_sec}s để Roblox vào game ổn định...")
    if _interruptible_sleep(wait_sec, stop_event):
        return None, session_start

    # 4. Relaunch companion app and click Attach (skipped in Roblox-only mode)
    if is_roblox_only(cfg):
        return None, session_start
    new_pid = launch_my_app(cfg, logger)
    click_attach_button(cfg, logger, target_pid=new_pid, stop_event=stop_event)
    return new_pid, session_start


def get_exe_file_version(exe_path: str) -> str | None:
    """Read full StringFileInfo FileVersion (e.g. '0.749.0.7491426') from a Windows .exe."""
    if not IS_WINDOWS:
        return None
    try:
        path = Path(exe_path)
        if not path.exists():
            return None
        ver_dll = ctypes.WinDLL("version", use_last_error=True)
        size = ver_dll.GetFileVersionInfoSizeW(str(path), None)
        if not size:
            return None
        buf = ctypes.create_string_buffer(size)
        if not ver_dll.GetFileVersionInfoW(str(path), 0, size, buf):
            return None

        lp_buf = ctypes.c_void_p()
        u_len = wintypes.UINT()
        # Query translation table for StringFileInfo language/codepage
        if ver_dll.VerQueryValueW(buf, "\\VarFileInfo\\Translation", ctypes.byref(lp_buf), ctypes.byref(u_len)):
            if u_len.value >= 4:
                lang_cp = ctypes.cast(lp_buf, ctypes.POINTER(wintypes.WORD))
                subblock = f"\\StringFileInfo\\{lang_cp[0]:04x}{lang_cp[1]:04x}\\FileVersion"
                val_ptr = ctypes.c_void_p()
                val_len = wintypes.UINT()
                if ver_dll.VerQueryValueW(buf, subblock, ctypes.byref(val_ptr), ctypes.byref(val_len)) and val_len.value:
                    raw = ctypes.wstring_at(val_ptr)
                    parts = [p.strip() for p in raw.replace(",", ".").split(".") if p.strip()]
                    if len(parts) >= 3:
                        return ".".join(parts)
    except Exception:
        return None
    return None


def fetch_roblox_client_version() -> tuple[str, str] | None:
    """Fetch current WindowsPlayer (version, clientVersionUpload) from Roblox API."""
    try:
        req = urllib.request.Request(
            ROBLOX_VERSION_API,
            headers={"User-Agent": "RobloxWatchdog/1.0"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            ver = str(data.get("version") or "")
            upload = str(data.get("clientVersionUpload") or "")
            if upload:
                return ver, upload
    except Exception:
        return None
    return None


def send_discord_webhook(
    webhook_url: str,
    message: str,
    logger: logging.Logger | None = None,
    image_path: Path | None = None,
) -> bool:
    """Send a notification message (and optional PNG image) to a Discord Webhook URL."""
    url = (webhook_url or "").strip()
    if not url:
        return False
    try:
        if image_path and Path(image_path).exists():
            boundary = f"----WatchdogBoundary{uuid.uuid4().hex}"
            img_bytes = Path(image_path).read_bytes()
            fname = Path(image_path).name
            payload_json = json.dumps({"content": message}).encode("utf-8")
            body = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="payload_json"\r\n'
                f"Content-Type: application/json\r\n\r\n"
            ).encode("utf-8") + payload_json + (
                f"\r\n--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="{fname}"\r\n'
                f"Content-Type: image/png\r\n\r\n"
            ).encode("utf-8") + img_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
            req = urllib.request.Request(
                url,
                data=body,
                headers={
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                    "User-Agent": "RobloxWatchdog/1.0",
                },
                method="POST",
            )
        else:
            payload = json.dumps({"content": message}).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "RobloxWatchdog/1.0",
                },
                method="POST",
            )
        with urllib.request.urlopen(req, timeout=12) as resp:
            return 200 <= resp.status < 300
    except Exception as exc:
        if logger:
            logger.warning(f"Không gửi được Discord Webhook: {exc}")
        return False


def is_roblox_only(cfg: dict) -> bool:
    return bool(cfg.get("roblox_only_mode", False))


def get_foreground_pid() -> int:
    if not IS_WINDOWS or user32 is None or wintypes is None:
        return 0
    fg_hwnd = user32.GetForegroundWindow()
    if not fg_hwnd:
        return 0
    fg_pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(fg_hwnd, ctypes.byref(fg_pid))
    return fg_pid.value


def _interruptible_sleep(seconds: float, stop_event: threading.Event | None) -> bool:
    """Sleep in small chunks so stop_event can interrupt immediately. Returns True if stopped."""
    if stop_event is None:
        time.sleep(seconds)
        return False
    return stop_event.wait(seconds)


def run_watchdog(
    stop_event: threading.Event | None = None,
    force_recover_event: threading.Event | None = None,
    on_status=None,
    on_recovery=None,
    on_proc_state=None,
    on_version=None,
) -> None:
    logger = setup_logging()
    cfg = load_config()

    interval = max(2, int(cfg.get("check_interval_sec", 5)))
    hang_threshold = max(1, int(cfg.get("hang_threshold_checks", 3)))
    keywords = cfg.get("error_window_keywords") or []
    app_proc_name = "" if is_roblox_only(cfg) else _resolve_app_proc_name(cfg)
    check_log = bool(cfg.get("check_roblox_disconnect_log", True))

    tracked_app_pid: int | None = None
    session_start_ts = time.time()
    hang_counter = 0

    def set_status(text: str, state: str = "running") -> None:
        if on_status:
            on_status(text, state)

    def stop_for_roblox_update(msg: str) -> None:
        logger.error(msg)
        webhook = (cfg.get("discord_webhook_url") or "").strip()
        if webhook:
            send_discord_webhook(webhook, msg, logger)
        kill_process_name(WERFAULT_PROCESS)
        kill_process_name(ROBLOX_PROCESS)
        if tracked_app_pid:
            kill_pid(tracked_app_pid)
        if app_proc_name and app_proc_name not in ("python.exe", "pythonw.exe", "cmd.exe"):
            kill_process_name(app_proc_name)
        set_status("ĐÃ DỪNG (ROBLOX UPDATE)", "stopped")

    def is_version_outdated(latest: tuple[str, str]) -> str | None:
        """Compare live server version against local RobloxPlayerBeta.exe FileVersion (and baseline)."""
        latest_ver_num, latest_upload = latest
        if local_exe_ver and latest_ver_num and latest_ver_num != local_exe_ver:
            return (
                f"🚨 PHÁT HIỆN ROBLOX UPDATE MỚI! "
                f"Bản trên máy: `{local_exe_ver}` ≠ Server Roblox: `{latest_ver_num}` (`{latest_upload}`). "
                f"Đã ép tắt Roblox & Tool và dừng Watchdog!"
            )
        if baseline_ver is not None and latest_upload != baseline_ver[1]:
            return (
                f"🚨 PHÁT HIỆN ROBLOX UPDATE MỚI: "
                f"`{baseline_ver[0]}` (`{baseline_ver[1]}`) -> `{latest_ver_num}` (`{latest_upload}`). "
                f"Đã ép tắt Roblox & Tool và dừng Watchdog!"
            )
        return None

    def do_recover(error_windows, reason: str, windows) -> bool:
        """Returns True if recovery was aborted due to a Roblox update."""
        nonlocal tracked_app_pid, session_start_ts, hang_counter, last_freeze_thumb, last_freeze_check
        hang_counter = 0

        # Capture evidence screenshot BEFORE killing anything so we can attach it to Discord
        evidence_png: Path | None = None
        if reason and windows is not None:
            evidence_png = capture_evidence(reason, windows, logger)

        # Wait for internet if offline (prevents infinite recovery loop during Wi-Fi drop)
        if cfg.get("wait_for_network", True) and not is_internet_online():
            logger.warning("🌐 Mất kết nối mạng / không ping được Roblox -> Đợi có mạng lại...")
            set_status("ĐANG CHỜ CÓ MẠNG...", "recovering")
            while not (stop_event and stop_event.is_set()):
                if _interruptible_sleep(15, stop_event):
                    return False
                if is_internet_online():
                    logger.info("🌐 Đã có mạng trở lại! Tiếp tục khôi phục...")
                    break

        if cfg.get("check_roblox_update", True):
            latest = fetch_roblox_client_version()
            if latest:
                outdated_msg = is_version_outdated(latest)
                if outdated_msg:
                    stop_for_roblox_update(outdated_msg)
                    return True

        set_status("ĐANG KHÔI PHỤC...", "recovering")
        if on_recovery:
            on_recovery()
        webhook = (cfg.get("discord_webhook_url") or "").strip()
        if webhook:
            attach = evidence_png if cfg.get("webhook_attach_error_image", True) else None
            send_discord_webhook(
                webhook, f"⚠️ **Roblox Watchdog** đang khôi phục: `{reason}`", logger, image_path=attach
            )
        tracked_app_pid, session_start_ts = recover(
            cfg, logger, error_windows, tracked_app_pid,
            reason="", windows=None, stop_event=stop_event,
        )
        last_freeze_thumb = None
        last_freeze_check = time.time()
        if not (stop_event and stop_event.is_set()):
            set_status("ĐANG GIÁM SÁT", "running")
        return False

    local_exe_ver: str | None = None
    try:
        roblox_exe_cfg = (cfg.get("roblox_exe_path") or "").strip()
        if roblox_exe_cfg:
            local_exe_ver = get_exe_file_version(roblox_exe_cfg)
            if local_exe_ver:
                logger.info(f"Phiên bản file Roblox trên máy: {local_exe_ver}")

        baseline_ver: tuple[str, str] | None = None
        last_update_check = 0.0
        last_report_ts = time.time()
        last_freeze_check = time.time()
        last_anti_afk = time.time()
        last_freeze_thumb = None
        start_ts_local = time.time()
        if cfg.get("check_roblox_update", True):
            baseline_ver = fetch_roblox_client_version()
            last_update_check = time.time()
            if baseline_ver:
                logger.info(f"Phiên bản Roblox trên server: {baseline_ver[0]} ({baseline_ver[1]})")
                if on_version:
                    on_version(local_exe_ver or baseline_ver[0])
                outdated_msg = is_version_outdated(baseline_ver)
                if outdated_msg:
                    stop_for_roblox_update(outdated_msg)
                    return
            else:
                logger.warning("Không kiểm tra được phiên bản Roblox lúc khởi động (sẽ thử lại sau).")

        logger.info("=== Roblox Watchdog đã khởi động ===")
        set_keep_awake(True)
        set_status("ĐANG GIÁM SÁT", "running")

        if cfg.get("launch_on_start", True):
            procs = get_running_processes()
            roblox_up = ROBLOX_PROCESS.lower() in procs
            roblox_only = is_roblox_only(cfg)
            app_up = True if roblox_only else bool(app_proc_name and app_proc_name in procs)
            if not roblox_up or not app_up:
                logger.info("Roblox hoặc tool riêng chưa chạy -> Tiến hành khởi động ban đầu.")
                set_status("ĐANG KHỞI ĐỘNG GAME...", "recovering")
                tracked_app_pid, session_start_ts = recover(
                    cfg, logger, [], tracked_app_pid, stop_event=stop_event
                )
                if not (stop_event and stop_event.is_set()):
                    set_status("ĐANG GIÁM SÁT", "running")

        while not (stop_event and stop_event.is_set()):
            try:
                cfg = load_config()
                interval = max(2, int(cfg.get("check_interval_sec", 5)))
                hang_threshold = max(1, int(cfg.get("hang_threshold_checks", 3)))
                keywords = cfg.get("error_window_keywords") or []
                roblox_only = is_roblox_only(cfg)
                app_cfg_path = _clean_path_str(cfg.get("my_app_path"))
                app_proc_name = "" if roblox_only else _resolve_app_proc_name(cfg)
                check_log = bool(cfg.get("check_roblox_disconnect_log", True))

                procs = get_running_processes()
                windows = enum_visible_windows()

                roblox_pids = set(procs.get(ROBLOX_PROCESS.lower(), []))
                werfault_pids = set(procs.get(WERFAULT_PROCESS.lower(), []))
                my_app_pids: set[int] = set()
                if not roblox_only:
                    if tracked_app_pid and any(tracked_app_pid in pids for pids in procs.values()):
                        my_app_pids.add(tracked_app_pid)
                    if app_proc_name:
                        my_app_pids.update(procs.get(app_proc_name, []))

                if on_proc_state:
                    on_proc_state(bool(roblox_pids), None if roblox_only else bool(my_app_pids))

                if force_recover_event and force_recover_event.is_set():
                    force_recover_event.clear()
                    logger.info("Người dùng yêu cầu khôi phục thủ công.")
                    if do_recover([], "Manual recovery", windows):
                        break
                    continue

                # 0. Check for Roblox client update
                if cfg.get("check_roblox_update", True):
                    upd_interval = max(10, int(cfg.get("update_check_interval_sec", 60)))
                    if time.time() - last_update_check >= upd_interval:
                        last_update_check = time.time()
                        latest_ver = fetch_roblox_client_version()
                        if latest_ver:
                            outdated_msg = is_version_outdated(latest_ver)
                            if outdated_msg:
                                stop_for_roblox_update(outdated_msg)
                                break
                            if baseline_ver is None:
                                baseline_ver = latest_ver
                                logger.info(f"Đã ghi nhận phiên bản Roblox: {baseline_ver[0]} ({baseline_ver[1]})")
                                if on_version:
                                    on_version(local_exe_ver or baseline_ver[0])

                # 1. Check for error/crash boxes
                error_windows = find_error_windows(windows, keywords, werfault_pids, my_app_pids)
                if error_windows:
                    logger.warning(f"Phát hiện hộp thoại lỗi ({len(error_windows)} cửa sổ). Khởi động lại toàn bộ...")
                    if do_recover(error_windows, f"Error window: {[t for _, _, t in error_windows]}", windows):
                        break
                    continue

                # 2. Check if Roblox crashed/closed
                if not roblox_pids:
                    logger.warning("Không thấy RobloxPlayerBeta.exe đang chạy. Khởi động lại...")
                    if do_recover([], "Roblox process missing", windows):
                        break
                    continue

                # 3. Check if companion app crashed/closed (only when configured & not Roblox-only)
                if not roblox_only and not my_app_pids and not _is_placeholder_app_path(app_cfg_path):
                    logger.warning("Tool riêng đã bị tắt/crash. Khởi động lại toàn bộ...")
                    if do_recover([], "My app process missing", windows):
                        break
                    continue

                # 4. Check if Roblox or user's app is hung (Not Responding)
                hung_detected = False
                hung_title = ""
                for hwnd, pid, title in windows:
                    if pid in roblox_pids or pid in my_app_pids:
                        if is_window_hung(hwnd):
                            hung_detected = True
                            hung_title = title or str(pid)
                            logger.warning(f"Cửa sổ '{hung_title}' đang bị đơ (Not Responding)...")
                            break

                if hung_detected:
                    hang_counter += 1
                    if hang_counter >= hang_threshold:
                        logger.warning(f"Đơ liên tiếp {hang_counter} lần. Tiến hành ép tắt và mở lại...")
                        if do_recover([], f"Window hung: {hung_title}", windows):
                            break
                        continue
                else:
                    hang_counter = 0

                # 5. Check Roblox logs for outdated (Error 280) or disconnect
                if check_log:
                    marker = check_roblox_log_disconnect(session_start_ts)
                    if marker:
                        if marker.startswith("OUTDATED:"):
                            stop_for_roblox_update(
                                f"🚨 PHÁT HIỆN LỖI PHIÊN BẢN CŨ TRONG LOG ({marker.replace('OUTDATED:', '')}). "
                                f"Đã ép tắt Roblox & Tool và dừng Watchdog!"
                            )
                            break
                        logger.warning(f"Phát hiện Roblox bị ngắt kết nối trong log ('{marker}'). Rejoin...")
                        if do_recover([], f"Roblox log disconnect: {marker}", windows):
                            break
                        continue

                # 6. Visual Freeze Detector (only checks when Roblox is the active foreground window)
                freeze_mins = int(cfg.get("freeze_detect_mins", 0))
                if freeze_mins > 0 and (time.time() - last_freeze_check >= freeze_mins * 60):
                    last_freeze_check = time.time()
                    if get_foreground_pid() not in roblox_pids:
                        last_freeze_thumb = None
                    else:
                        thumb = capture_screen_thumbnail()
                        if thumb is not None and last_freeze_thumb is not None:
                            import numpy as np
                            diff = float(np.mean(np.abs(thumb - last_freeze_thumb)))
                            if diff < 1.2:
                                logger.warning(f"Phát hiện kẹt khung hình suốt {freeze_mins} phút (diff={diff:.2f}). Khôi phục...")
                                if do_recover([], f"Visual freeze ({freeze_mins}m, diff={diff:.2f})", windows):
                                    break
                                continue
                        last_freeze_thumb = thumb

                # 7. Anti-AFK gentle Space tap (optional: anti_afk_mins > 0, only when Roblox is foreground)
                anti_afk_mins = int(cfg.get("anti_afk_mins", 0))
                if anti_afk_mins > 0 and (time.time() - last_anti_afk >= anti_afk_mins * 60):
                    last_anti_afk = time.time()
                    if get_foreground_pid() in roblox_pids:
                        press_key("space")
                        logger.info(f"🕹️ Anti-AFK ({anti_afk_mins}p): Đã nhấn phím Space giữ kết nối.")

                # 8. Periodic Auto-Report to Discord Webhook (optional: periodic_report_mins > 0)
                report_mins = int(cfg.get("periodic_report_mins", 0))
                webhook_url = (cfg.get("discord_webhook_url") or "").strip()
                if report_mins > 0 and webhook_url and (time.time() - last_report_ts >= report_mins * 60):
                    last_report_ts = time.time()
                    elapsed = int(time.time() - start_ts_local)
                    h, rem = divmod(elapsed, 3600)
                    m, s = divmod(rem, 60)
                    rep_png = capture_evidence("Periodic report", windows, logger)
                    tool_stat = "⚪ Bỏ qua" if roblox_only else ("🟢 Bật" if my_app_pids else "🔴 Tắt")
                    send_discord_webhook(
                        webhook_url,
                        f"📊 **Báo cáo định kỳ Roblox Watchdog**\n"
                        f"• Uptime: `{h:02d}:{m:02d}:{s:02d}` | Roblox: `🟢 Bật` | Tool: `{tool_stat}`",
                        logger,
                        image_path=rep_png,
                    )

                if _interruptible_sleep(interval, stop_event):
                    break

            except KeyboardInterrupt:
                logger.info("Đã dừng Watchdog theo yêu cầu người dùng.")
                break
            except Exception as exc:
                logger.error(f"Lỗi trong vòng lặp Watchdog: {exc}")
                if _interruptible_sleep(interval, stop_event):
                    break
    except Exception as exc:
        logger.error(f"❌ Watchdog dừng do lỗi cấu hình/khởi chạy: {exc}")
    finally:
        set_keep_awake(False)
        set_status("ĐÃ DỪNG", "stopped")
        logger.info("=== Roblox Watchdog đã dừng ===")


def main() -> None:
    run_watchdog()


if __name__ == "__main__":
    main()
