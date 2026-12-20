# Cross-Platform Process Watchdog & Discord Remote Controller

A lightweight process automation utility built with Python, `CustomTkinter`, and `discord.py` to supervise long-running desktop applications across **Windows 10/11**, **macOS**, and **Linux**, automatically recover from crashes/freezes, and monitor or control a machine remotely from a phone via Discord.

> Built and battle-tested over multi-day unattended sessions on Windows 10/11, with native platform adapters for macOS and Linux.

---

## Key Features

### 1. Automated Watchdog & Crash Recovery (`watchdog.py`)
- **Roblox-Only Mode & Anti-AFK:** Supervise Roblox cleanly without any companion executable (`roblox_only_mode`), plus an optional foreground-guarded Anti-AFK (`anti_afk_mins`) to prevent 20-minute idle disconnects.
- **Multi-signal fault detection:** Monitors target processes (`tasklist`), Windows Error Reporting (`WerFault.exe`), error dialog titles (`EnumWindows`), hung windows (`IsHungAppWindow` / `SendMessageTimeoutW`), and application logs.
- **Foreground-aware Visual Freeze Detector:** Periodically compares downscaled grayscale screen thumbnails (`PIL` + `numpy`) to catch silent loading-screen freezes—automatically skipped whenever the user Alt-Tabs into another application (`GetForegroundWindow`).
- **Network-aware Recovery:** Verifies connectivity before attempting recovery so temporary Wi-Fi drops don't cause endless relaunch loops.
- **Version Guard:** Reads the local executable's `StringFileInfo\FileVersion` directly via Windows `version.dll` and compares it against the live deployment version API, stopping cleanly when an upstream update is detected.
- **Evidence Capture:** Saves timestamped screenshots and visible window dumps into `captures/` (with automatic retention cleanup) and optionally attaches the error screenshot to Discord Webhook alerts via multipart HTTP POST.

### 2. Modern Desktop UI & System Tray (`gui.py`)
- **Sidebar Dark UI (`CustomTkinter`):** 4 live KPI cards (process states, uptime, recovery count, RAM usage via `GlobalMemoryStatusEx`) and real-time color-coded logs.
- **Multi-language UI (5 Languages):** Instant switching between **Tiếng Việt**, **English**, **中文 (简体)**, **Español**, and **Português** (`i18n.py`) across both the Desktop UI and Discord Control Panel.
- **Interactive Coordinate Picker (`🎯`):** Translucent fullscreen overlay that captures exact DPI-aware cursor coordinates (`GetCursorPos`) without clicking through to underlying apps.
- **Multi-Profile Support:** Save, switch, and delete per-app configurations (paths, wait timings, click sequences).
- **Custom Power Timer:** Dedicated countdown (`HH:MM` or minutes) supporting **Shutdown**, **Restart**, or **Stop Target Apps Only**, synchronized with Discord.
- **Background Operation:** Minimize directly to the Windows System Tray (`pystray`) and optional UAC-free startup via Windows Task Scheduler (`schtasks`).

### 3. Discord Remote Control (`discord_bot.py`)
- **Persistent In-Place Dashboard:** Reuses existing control panel messages on restart (no duplicate channel spam), auto-reposts if accidentally deleted, and locks all actions to a single configured owner `User ID`.
- **Live Screen Inspection:** One-tap full screenshot (`📸`) and **200px Coordinate Grid Overlay** (`📐`) drawn with `PIL.ImageDraw` so remote `/click x y` and `/key <key>` commands can be aimed accurately from a phone.
- **Remote Utilities:** Toggle watchdog, trigger recovery, stop apps, lock workstation, schedule/cancel power timers, inspect recent logs, and trigger standalone client updates.

### 4. Official CDN Standalone Updater (`roblox_updater.py`)
- Fetches `rbxPkgManifest.txt` directly from Roblox's official CDN (`setup.rbxcdn.com`), verifies every package's **MD5 checksum**, prevents Zip-Slip path traversal, and safely cleans old version files only after all downloads succeed.

---

## Project Structure

```text
roblox-watchdog/
├── watchdog.py          # Core Win32 monitoring, log inspection, visual freeze & recovery engine
├── gui.py               # CustomTkinter dark sidebar GUI, coordinate picker, timer & System Tray
├── discord_bot.py       # Discord Bot persistent UI views, modals, slash commands & grid overlay
├── roblox_updater.py    # Official CDN manifest downloader with MD5 verification & safe cleanup
├── app_updater.py       # In-app auto-updater & GitHub release publisher (preserves config.json)
├── reporter.py          # Security-hardened bug reporter (sanitized plain text, zero binary uploads)
├── version.json         # Current application version metadata checked by clients
├── i18n.py              # Multi-language dictionary (vi, en, zh, es, pt)
├── start_watchdog.bat   # Windows launcher (auto-detects Python, installs deps, surfaces errors)
├── start_watchdog.sh    # macOS & Linux launcher (.venv bootstrap + launches gui.py)
├── config.example.json  # Template configuration (copy to config.json; secrets excluded by .gitignore)
├── requirements.txt     # Python dependencies
└── tests/
    └── test_core.py     # Unit tests for pure logic (manifest parsing, timer specs, grid, CV)
```

---

## Quick Start

### Windows 10 / 11
1. Install **Python 3.10+** (check **"Add python.exe to PATH"** and **"tcl/tk and IDLE"**, or run `winget install Python.Python.3.12`) and clone/download the repository.
2. Double-click **`start_watchdog.bat`** — it automatically finds Python (skipping Microsoft Store stubs), creates `.venv` and installs `requirements.txt` on the first run if needed, and displays clear diagnostics if anything is missing.

### macOS & Linux
1. Ensure Python 3.10+ and Tk are installed:
   - **macOS:** `brew install python python-tk` (grant **Screen Recording** & **Accessibility** permissions when prompted).
   - **Debian / Ubuntu:** `sudo apt update && sudo apt install -y python3 python3-venv python3-tk xdotool`
   - **Fedora / Arch:** `sudo dnf install -y python3 python3-tkinter xdotool` or `sudo pacman -S python tk xdotool`
2. Run the launcher:
   ```bash
   chmod +x start_watchdog.sh
   ./start_watchdog.sh
   ```

### Manual / Developer Run
```bash
git clone https://github.com/TTDDang/roblox-watchdog.git
cd roblox-watchdog
python -m pip install -r requirements.txt
python gui.py
```

### Run Unit Tests
```bash
python -m unittest discover -s tests -v
```

---

## Technical Challenges & Engineering Notes

Several subtle Windows and Discord edge cases surfaced during multi-day testing and shaped the final implementation:

1. **`SetCursorPos` alone does not trigger UI hover states:** Teleporting the cursor with `SetCursorPos` left game/DirectX buttons stuck in non-hover state so clicks failed to register. Sending tiny relative `MOUSEEVENTF_MOVE` nudges (`+2px`, `-2px`) before `MOUSEEVENTF_LEFTDOWN` reliably activates hover and click handling.
2. **16-bit overflow in `VS_FIXEDFILEINFO`:** Reading `dwFileVersionLS & 0xFFFF` truncated build numbers larger than `65535` (e.g., `7491426 % 65536 = 20322`). Switching to `\VarFileInfo\Translation` + `\StringFileInfo\<lang><cp>\FileVersion` via `version.dll` extracts the exact version string.
3. **Stale screenshots when the monitor is powered off:** Two issues stacked—Windows DWM suspended frame composition during long idle periods, and Discord cached `attachment://screen.png` when editing the same message. Combining `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)` with unique timestamped filenames (`screen_<ts>.png`) resolved both.
4. **Discord `MESSAGE_DELETE` race condition:** Replacing a panel via HTTP `delete()` followed immediately by resetting a boolean flag still triggered `on_raw_message_delete` ~100ms later when the Gateway event arrived. Tracking self-deleted IDs in an `_ignored_delete_ids` set eliminated duplicate panel reposts.
5. **False positives in Visual Freeze Detection:** Comparing whole-screen thumbnails caused false recoveries when Alt-Tabbed into static apps (browser/docs). Guarding comparisons with `GetForegroundWindow()` ensures freeze detection only runs when the target application is actively in the foreground.

---

## Optional Auto-Crash Relay (Zero Exposed Secrets)

Never embed a raw Discord Webhook URL in public source code. To receive automatic plain-text crash reports in a private Discord channel, deploy a free 15-line **Cloudflare Worker** holding `env.DISCORD_WEBHOOK` as a Worker Secret, then set its `https://...workers.dev` URL in `reporter.py` (`DEFAULT_FEEDBACK_RELAY_URL`) or `config.json` (`feedback_relay_url`):

```javascript
export default {
  async fetch(request, env) {
    if (request.method !== "POST") return new Response("Method Not Allowed", { status: 405 });
    const data = await request.json().catch(() => null);
    if (!data || typeof data.content !== "string") return new Response("Bad Request", { status: 400 });
    await fetch(env.DISCORD_WEBHOOK, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content: data.content.slice(0, 1950), allowed_mentions: { parse: [] } }),
    });
    return new Response("OK", { status: 200 });
  },
};
```

---

## License

MIT License — see [LICENSE](LICENSE).
