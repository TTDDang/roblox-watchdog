import asyncio
import base64
import ctypes
import io
import json
import logging
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import discord
from discord import app_commands
from discord.ext import commands
from PIL import ImageDraw, ImageGrab

import i18n
import roblox_updater
import watchdog


def get_device_name(cfg: dict | None = None) -> str:
    """Return configured device label or host computer name for multi-PC routing."""
    if cfg is None:
        try:
            cfg = watchdog.load_config()
        except Exception:
            cfg = {}
    custom = str(cfg.get("device_name") or "").strip()
    return custom or platform.node() or os.environ.get("COMPUTERNAME") or "PC"


def device_matches(target: str | None, local_name: str) -> bool:
    """Return True if `target` device selector matches `local_name`."""
    if not target or not target.strip():
        return False
    q = target.strip().lower()
    loc = (local_name or "").strip().lower()
    if not loc:
        return False
    return q == loc or q in loc


def draw_coordinate_grid(img, step: int = 200):
    """Draw a crisp pixel coordinate grid every `step` px with fine 100px sub-lines."""
    base = img.convert("RGBA")
    overlay = base.copy()
    w, h = base.size
    draw = ImageDraw.Draw(overlay)

    # Fine 100px dashed/faint lines
    half = step // 2
    for x in range(half, w, step):
        draw.line([(x, 0), (x, h)], fill=(0, 255, 255, 65), width=1)
    for y in range(half, h, step):
        draw.line([(0, y), (w, y)], fill=(0, 255, 255, 65), width=1)

    # Major 200px lines + readable coordinate badges
    for x in range(step, w, step):
        draw.line([(x, 0), (x, h)], fill=(255, 220, 0, 175), width=2)
        draw.rectangle([x - 24, 2, x + 24, 22], fill=(15, 17, 23, 220))
        draw.text((x - 18, 6), str(x), fill=(255, 230, 80, 255))
        draw.rectangle([x - 24, h - 24, x + 24, h - 4], fill=(15, 17, 23, 220))
        draw.text((x - 18, h - 20), str(x), fill=(255, 230, 80, 255))

    for y in range(step, h, step):
        draw.line([(0, y), (w, y)], fill=(255, 220, 0, 175), width=2)
        draw.rectangle([2, y - 10, 48, y + 10], fill=(15, 17, 23, 220))
        draw.text((8, y - 6), str(y), fill=(255, 230, 80, 255))
        draw.rectangle([w - 50, y - 10, w - 4, y + 10], fill=(15, 17, 23, 220))
        draw.text((w - 44, y - 6), str(y), fill=(255, 230, 80, 255))

    return overlay.convert("RGB")


VISUAL_KEYWORDS = (
    "màn hình", "man hinh", "screen", "nhìn", "nhin", "thấy", "thay",
    "nhấn", "nhan", "bấm", "bam", "click", "logo", "nút", "nut", "button",
    "lướt", "luot", "cuộn", "cuon", "scroll",
)


def parse_agent_actions(output: str, max_w: int = 1920, max_h: int = 1080) -> list[tuple[str, tuple]]:
    """Parse [CLICK: x, y], [KEY: name], and [SCROLL: x, y, clicks] directives."""
    actions: list[tuple[str, tuple]] = []
    for m in re.finditer(r"\[(CLICK|KEY|SCROLL):\s*([^\]]+)\]", output, re.IGNORECASE):
        kind = m.group(1).upper()
        arg = m.group(2).strip()
        if kind == "CLICK":
            parts = [p.strip() for p in arg.replace(" ", ",").split(",") if p.strip()]
            if len(parts) >= 2:
                try:
                    x = max(0, min(max_w - 1, int(float(parts[0]))))
                    y = max(0, min(max_h - 1, int(float(parts[1]))))
                    actions.append(("CLICK", (x, y)))
                except ValueError:
                    continue
        elif kind == "KEY" and arg:
            actions.append(("KEY", (arg.lower(),)))
        elif kind == "SCROLL":
            parts = [p.strip() for p in arg.replace(" ", ",").split(",") if p.strip()]
            try:
                if len(parts) == 1:
                    actions.append(("SCROLL", (None, None, int(float(parts[0])))))
                elif len(parts) >= 3:
                    x = max(0, min(max_w - 1, int(float(parts[0]))))
                    y = max(0, min(max_h - 1, int(float(parts[1]))))
                    clicks = int(float(parts[2]))
                    actions.append(("SCROLL", (x, y, clicks)))
            except ValueError:
                continue
    return actions


GEMINI_INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
GEMINI_FAST_MODEL = "gemini-3.8-flash"


def extract_interaction_text(data: dict) -> str:
    """Extract concatenated model text from a Gemini Interactions API JSON payload."""
    if isinstance(data.get("output_text"), str) and data["output_text"].strip():
        return data["output_text"].strip()
    parts: list[str] = []
    for step in data.get("steps") or []:
        if step.get("type") == "model_output":
            for block in step.get("content") or []:
                if block.get("type") == "text" and block.get("text"):
                    parts.append(str(block["text"]))
    return "".join(parts).strip()


def call_gemini_interactions(
    api_key: str,
    prompt_text: str,
    png_bytes: bytes | None = None,
    prev_id: str | None = None,
    model: str = GEMINI_FAST_MODEL,
) -> tuple[str, str | None]:
    """Call Gemini Interactions REST API directly (fast text + inline PNG vision)."""
    content_items: list[dict] = [{"type": "text", "text": prompt_text}]
    if png_bytes:
        content_items.append(
            {
                "type": "image",
                "data": base64.b64encode(png_bytes).decode("ascii"),
                "mime_type": "image/png",
            }
        )

    body: dict = {"model": model, "input": content_items}
    if prev_id:
        body["previous_interaction_id"] = prev_id

    req = urllib.request.Request(
        GEMINI_INTERACTIONS_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "x-goog-api-key": api_key.strip(),
            "Content-Type": "application/json",
            "Api-Revision": "2026-05-20",
            "User-Agent": "RobloxWatchdog/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return extract_interaction_text(data), data.get("id")


def grab_screen_image():
    """Capture screen across Windows, macOS, and Linux (Wayland/X11)."""
    if watchdog.IS_WINDOWS:
        return ImageGrab.grab(None, False, False)
    return ImageGrab.grab()


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def get_ram_usage_str() -> str:
    try:
        if watchdog.IS_WINDOWS:
            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                total_gb = stat.ullTotalPhys / (1024**3)
                used_gb = (stat.ullTotalPhys - stat.ullAvailPhys) / (1024**3)
                return f"{stat.dwMemoryLoad}% ({used_gb:.1f}/{total_gb:.1f} GB)"
        elif watchdog.IS_LINUX and Path("/proc/meminfo").exists():
            info: dict[str, int] = {}
            for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore").splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    nums = v.strip().split()
                    if nums and nums[0].isdigit():
                        info[k] = int(nums[0])
            total_kb = info.get("MemTotal", 0)
            avail_kb = info.get("MemAvailable", info.get("MemFree", 0))
            if total_kb > 0:
                used_kb = max(0, total_kb - avail_kb)
                pct = int(round((used_kb / total_kb) * 100))
                return f"{pct}% ({used_kb / (1024**2):.1f}/{total_kb / (1024**2):.1f} GB)"
        elif watchdog.IS_MACOS:
            tot_res = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=3)
            vm_res = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=3)
            if tot_res.returncode == 0 and vm_res.returncode == 0:
                total_bytes = int(tot_res.stdout.strip())
                page_size = 4096
                m_ps = re.search(r"page size of (\d+) bytes", vm_res.stdout)
                if m_ps:
                    page_size = int(m_ps.group(1))
                counts: dict[str, int] = {}
                for ln in vm_res.stdout.splitlines():
                    if ":" in ln:
                        k, v = ln.split(":", 1)
                        val_str = v.strip().rstrip(".")
                        if val_str.isdigit():
                            counts[k.strip()] = int(val_str)
                used_pages = (
                    counts.get("Pages active", 0)
                    + counts.get("Pages wired down", 0)
                    + counts.get("Pages occupied by compressor", 0)
                )
                used_bytes = used_pages * page_size
                pct = min(100, int(round((used_bytes / max(1, total_bytes)) * 100)))
                return f"{pct}% ({used_bytes / (1024**3):.1f}/{total_bytes / (1024**3):.1f} GB)"
    except Exception:
        pass
    return "—"


class ConfirmPowerView(discord.ui.View):
    def __init__(self, owner_id: int | None, action: str):
        super().__init__(timeout=60)
        self.owner_id = owner_id
        self.action = action  # "shutdown" | "restart" | "emergency"

    async def _is_allowed(self, interaction: discord.Interaction) -> bool:
        if self.owner_id and interaction.user.id != self.owner_id:
            await interaction.response.send_message("⛔ Bạn không có quyền điều khiển PC này.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="✅ Xác nhận thực hiện", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if not await self._is_allowed(interaction):
            return
        logger = logging.getLogger("watchdog")
        if self.action == "shutdown":
            watchdog.schedule_os_power("shutdown", 30)
            logger.warning("Đã nhận lệnh Tắt PC từ Discord (sau 30 giây).")
            await interaction.response.edit_message(
                content="⏻ **PC sẽ TẮT sau 30 giây!** Bấm nút bên dưới nếu muốn hủy.",
                view=CancelPowerView(self.owner_id),
            )
        elif self.action == "restart":
            watchdog.schedule_os_power("restart", 30)
            logger.warning("Đã nhận lệnh Khởi động lại PC từ Discord (sau 30 giây).")
            await interaction.response.edit_message(
                content="🔁 **PC sẽ KHỞI ĐỘNG LẠI sau 30 giây!** Bấm nút bên dưới nếu muốn hủy.",
                view=CancelPowerView(self.owner_id),
            )

    @discord.ui.button(label="❌ Hủy", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if not await self._is_allowed(interaction):
            return
        await interaction.response.edit_message(content="Đã hủy thao tác.", view=None)


class CancelPowerView(discord.ui.View):
    def __init__(self, owner_id: int | None):
        super().__init__(timeout=60)
        self.owner_id = owner_id

    @discord.ui.button(label="🛑 Hủy Shutdown / Restart ngay", style=discord.ButtonStyle.success)
    async def abort(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if self.owner_id and interaction.user.id != self.owner_id:
            await interaction.response.send_message("⛔ Bạn không có quyền.", ephemeral=True)
            return
        watchdog.abort_os_power()
        logging.getLogger("watchdog").info("Đã hủy lệnh Shutdown/Restart PC từ Discord.")
        await interaction.response.edit_message(content="✅ Đã **hủy lệnh tắt/khởi động lại PC** thành công!", view=None)


class ShutdownTimerModal(discord.ui.Modal, title="⏰ Custom Shutdown / Hẹn giờ"):
    time_input = discord.ui.TextInput(
        label="Thời gian (số phút HOẶC giờ HH:MM)",
        placeholder="Ví dụ: 60 (sau 60 phút) hoặc 07:30 (lúc 7h30 sáng)",
        default="60",
        min_length=1,
        max_length=10,
        required=True,
    )
    mode_input = discord.ui.TextInput(
        label="Chế độ: shutdown / restart / apps",
        placeholder="shutdown = Tắt PC | restart = Khởi động lại | apps = Chỉ tắt Game & Tool",
        default="shutdown",
        min_length=1,
        max_length=15,
        required=True,
    )

    def __init__(self, controller: "DiscordController"):
        super().__init__()
        self.controller = controller

    async def on_submit(self, interaction: discord.Interaction):
        spec = self.time_input.value.strip()
        raw_mode = self.mode_input.value.strip().lower()
        mode_map = {
            "shutdown": "shutdown",
            "off": "shutdown",
            "tat": "shutdown",
            "restart": "restart",
            "reboot": "restart",
            "apps": "apps_only",
            "game": "apps_only",
        }
        mode = mode_map.get(raw_mode, "shutdown")
        try:
            msg = self.controller.gui.schedule_custom_power(spec, mode)
        except ValueError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return

        embed = self.controller.build_status_embed("🖥️ Bảng điều khiển Roblox Watchdog")
        await interaction.response.send_message(
            f"{msg}\n*(Chọn **Hủy hẹn giờ** trong menu để hủy bất cứ lúc nào.)*",
            embed=embed,
            ephemeral=True,
        )


class RemoteInputModal(discord.ui.Modal, title="🖱️ Click / Phím / Cuộn từ xa"):
    click_xy = discord.ui.TextInput(
        label="Tọa độ (x, y) (tùy chọn)",
        placeholder="Ví dụ: 960, 540",
        required=False,
        max_length=20,
    )
    key_name = discord.ui.TextInput(
        label="Tên phím (space, esc, enter...) (tùy chọn)",
        placeholder="Ví dụ: space, esc, enter, e, w, f1...",
        required=False,
        max_length=15,
    )
    scroll_val = discord.ui.TextInput(
        label="Cuộn chuột (+ lên / - xuống) (tùy chọn)",
        placeholder="Ví dụ: -5 (lướt xuống 5 nấc) hoặc 5 (lướt lên 5 nấc)",
        required=False,
        max_length=10,
    )

    def __init__(self, controller: "DiscordController"):
        super().__init__()
        self.controller = controller

    async def on_submit(self, interaction: discord.Interaction):
        xy_str = self.click_xy.value.strip()
        key_str = self.key_name.value.strip()
        scroll_str = self.scroll_val.value.strip()
        actions_done: list[str] = []

        sx, sy = None, None
        if xy_str:
            try:
                parts = [p.strip() for p in xy_str.replace(" ", ",").split(",") if p.strip()]
                sx, sy = int(parts[0]), int(parts[1])
            except Exception:
                await interaction.response.send_message("❌ Tọa độ sai định dạng. Ví dụ đúng: `960, 540`", ephemeral=True)
                return

        if scroll_str:
            try:
                clicks = int(scroll_str)
                await asyncio.to_thread(watchdog.scroll_at, sx, sy, clicks)
                dir_txt = "lên" if clicks > 0 else "xuống"
                pos_txt = f" tại `({sx}, {sy})`" if sx is not None else ""
                actions_done.append(f"Lướt {dir_txt} {abs(clicks)} nấc{pos_txt}")
            except ValueError:
                await interaction.response.send_message("❌ Số nấc cuộn phải là số nguyên (vd: `-5` hoặc `5`).", ephemeral=True)
                return
        elif sx is not None and sy is not None:
            await asyncio.to_thread(watchdog.click_at, sx, sy)
            actions_done.append(f"Click `({sx}, {sy})`")

        if key_str:
            if await asyncio.to_thread(watchdog.press_key, key_str):
                actions_done.append(f"Bấm phím `{key_str}`")
            else:
                await interaction.response.send_message(f"❌ Không nhận diện được phím `{key_str}`.", ephemeral=True)
                return

        if not actions_done:
            await interaction.response.send_message("⚠️ Bạn chưa nhập tọa độ, phím hoặc số nấc cuộn nào.", ephemeral=True)
            return

        await interaction.response.send_message(f"✅ Đã thực hiện: {' + '.join(actions_done)}", ephemeral=True)


class FastChatModal(discord.ui.Modal, title="⚡ Chat nhanh (Gemini API ~2s)"):
    prompt_input = discord.ui.TextInput(
        label="Nhập câu hỏi hoặc lệnh nhìn màn hình",
        placeholder="Ví dụ: Nhìn màn hình rồi bấm vào nút Play giúp mình",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=1000,
    )
    extra_opts = discord.ui.TextInput(
        label="Tùy chọn: 'continue' / 'screen' (tùy chọn)",
        placeholder="Để trống = phiên mới | 'continue' = nhớ ngữ cảnh | 'screen' = kèm ảnh",
        required=False,
        max_length=30,
    )

    def __init__(self, controller: "DiscordController"):
        super().__init__()
        self.controller = controller

    async def on_submit(self, interaction: discord.Interaction):
        opts = self.extra_opts.value.strip().lower()
        continue_conv = "continue" in opts or "tiep" in opts
        with_screen = "screen" in opts or "anh" in opts
        await self.controller.handle_fast_chat(
            interaction, self.prompt_input.value.strip(), continue_conv=continue_conv, with_screen=with_screen
        )


class AgentPromptModal(discord.ui.Modal, title="🤖 Chat với Antigravity (agy)"):
    prompt_input = discord.ui.TextInput(
        label="Nhập yêu cầu cho Antigravity xử lý",
        placeholder="Ví dụ: Xem watchdog.log xem sao hay crash rồi sửa giúp mình",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=1000,
    )
    extra_opts = discord.ui.TextInput(
        label="Tùy chọn: 'continue' / 'screen' (tùy chọn)",
        placeholder="Để trống = phiên mới | gõ 'continue' = tiếp tục | 'screen' = kèm ảnh màn hình",
        required=False,
        max_length=30,
    )

    def __init__(self, controller: "DiscordController"):
        super().__init__()
        self.controller = controller

    async def on_submit(self, interaction: discord.Interaction):
        opts = self.extra_opts.value.strip().lower()
        continue_conv = "continue" in opts or "tiep" in opts
        with_screen = "screen" in opts or "anh" in opts
        await self.controller.handle_agent_prompt(
            interaction, self.prompt_input.value.strip(), continue_conv=continue_conv, with_screen=with_screen
        )


class AntiAfkModal(discord.ui.Modal, title="🕹️ Cài đặt Anti-AFK (Space)"):
    minutes_input = discord.ui.TextInput(
        label="Chu kỳ nhấn phím Space (phút, 0 = tắt)",
        placeholder="Ví dụ: 15 (nhấn Space mỗi 15 phút), 0 = tắt",
        default="15",
        min_length=1,
        max_length=4,
        required=True,
    )

    def __init__(self, controller: "DiscordController"):
        super().__init__()
        self.controller = controller

    async def on_submit(self, interaction: discord.Interaction):
        try:
            mins = int(self.minutes_input.value.strip())
            if mins < 0:
                raise ValueError
        except ValueError:
            await interaction.response.send_message("❌ Vui lòng nhập số phút >= 0 (0 = tắt).", ephemeral=True)
            return

        self.controller.set_anti_afk_mins(mins)
        msg = f"🕹️ Đã bật **Anti-AFK** (nhấn `Space` mỗi **{mins} phút**)." if mins > 0 else "🕹️ Đã **TẮT Anti-AFK**."
        await interaction.response.send_message(msg, ephemeral=True)


class SystemActionSelect(discord.ui.Select):
    def __init__(self, controller: "DiscordController"):
        self.controller = controller
        options = [
            discord.SelectOption(label="Chat nhanh (Gemini API ~2s)", value="fast_chat", emoji="⚡", description="Trả lời & nhìn màn hình bấm nút siêu nhanh (cần Gemini API Key)"),
            discord.SelectOption(label="Chat với Antigravity (agy CLI)", value="agent_chat", emoji="🤖", description="Nhờ Antigravity đọc log, sửa code, xử lý lỗi trực tiếp trên PC"),
            discord.SelectOption(label="Bật/Tắt Chế độ chỉ Roblox (Sạch)", value="toggle_roblox_only", emoji="🎮", description="Theo dõi Roblox không cần tool phụ (tự động cập nhật Panel)"),
            discord.SelectOption(label="Cài Anti-AFK (chống kick 20 phút)", value="set_anti_afk", emoji="🕹️", description="Nhấn Space định kỳ khi Roblox đang mở trên cùng"),
            discord.SelectOption(label="Click / Gửi phím từ xa (chữa cháy popup)", value="remote_input", emoji="🖱️", description="Bấm tọa độ x,y hoặc phím space/esc/enter từ điện thoại"),
            discord.SelectOption(label="Cập nhật Roblox Standalone (bản mới nhất)", value="update_roblox", emoji="⬇️", description="Tải bản mới từ Roblox CDN & xóa sạch file bản cũ"),
            discord.SelectOption(label="Custom Shutdown (phút / HH:MM / chế độ)", value="schedule_shutdown", emoji="⏰", description="Hẹn tắt PC, Restart hoặc chỉ tắt Game theo phút hoặc giờ"),
            discord.SelectOption(label="Khởi động lại Watchdog App", value="restart_app", emoji="♻️", description="Khởi động lại chính ứng dụng Watchdog trên PC"),
            discord.SelectOption(label="Khóa màn hình (Lock PC)", value="lock", emoji="🔒", description="Khóa phiên Windows ngay lập tức"),
            discord.SelectOption(label="Tắt PC (Shutdown - 30s)", value="shutdown", emoji="🔌", description="Tắt máy tính ở nhà (có xác nhận + nút hủy)"),
            discord.SelectOption(label="Khởi động lại PC (Restart - 30s)", value="restart", emoji="🔁", description="Restart máy tính (có xác nhận + nút hủy)"),
            discord.SelectOption(label="Hủy hẹn giờ Shutdown/Restart", value="abort_power", emoji="🛑", description="Chạy shutdown /a ngay lập tức"),
            discord.SelectOption(label="Dọn sạch thư mục Captures", value="clear_captures", emoji="🧹", description="Xóa ảnh lỗi cũ để giải phóng ổ cứng"),
        ]
        super().__init__(
            placeholder="⚡ Tiện ích hệ thống PC (Lock, Shutdown, Restart...)",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="wd_sys_select",
            row=2,
        )

    async def callback(self, interaction: discord.Interaction):
        owner_id = self.controller.owner_id
        if owner_id and interaction.user.id != owner_id:
            await interaction.response.send_message("⛔ Bạn không có quyền điều khiển PC này.", ephemeral=True)
            return

        choice = self.values[0]
        if choice == "fast_chat":
            await interaction.response.send_modal(FastChatModal(self.controller))
        elif choice == "agent_chat":
            await interaction.response.send_modal(AgentPromptModal(self.controller))
        elif choice == "toggle_roblox_only":
            await interaction.response.defer(thinking=False)
            new_state = self.controller.set_roblox_only_mode(None)
            embed = await asyncio.to_thread(self.controller.build_status_embed, "🖥️ Bảng điều khiển Roblox Watchdog")
            await interaction.edit_original_response(embed=embed, view=self.view)
            txt = "🎮 Đã **BẬT Chế độ chỉ Roblox** (bỏ qua tool phụ)." if new_state else "🔧 Đã **TẮT Chế độ chỉ Roblox** (theo dõi cả tool phụ)."
            await interaction.followup.send(txt, ephemeral=True)
        elif choice == "set_anti_afk":
            await interaction.response.send_modal(AntiAfkModal(self.controller))
        elif choice == "remote_input":
            await interaction.response.send_modal(RemoteInputModal(self.controller))
        elif choice == "update_roblox":
            await self.controller.handle_remote_roblox_update(interaction)
        elif choice == "restart_app":
            await interaction.response.send_message("♻️ Đang **khởi động lại Watchdog App** trên PC...", ephemeral=True)
            self.controller.gui.root.after(400, self.controller.gui._restart_app)
        elif choice == "schedule_shutdown":
            await interaction.response.send_modal(ShutdownTimerModal(self.controller))
        elif choice == "lock":
            watchdog.lock_workstation()
            await interaction.response.send_message("🔒 Đã **khóa màn hình PC**.", ephemeral=True)
        elif choice == "shutdown":
            await interaction.response.send_message(
                "⚠️ Bạn chắc chắn muốn **TẮT PC** ở nhà?",
                view=ConfirmPowerView(owner_id, "shutdown"),
                ephemeral=True,
            )
        elif choice == "restart":
            await interaction.response.send_message(
                "⚠️ Bạn chắc chắn muốn **KHỞI ĐỘNG LẠI PC** ở nhà?",
                view=ConfirmPowerView(owner_id, "restart"),
                ephemeral=True,
            )
        elif choice == "abort_power":
            self.controller.gui.cancel_shutdown_timer()
            await interaction.response.send_message("🛑 Đã hủy hẹn giờ Shutdown/Restart (`shutdown /a`).", ephemeral=True)
        elif choice == "clear_captures":
            count = 0
            if watchdog.CAPTURES_DIR.exists():
                for f in watchdog.CAPTURES_DIR.iterdir():
                    if f.is_file():
                        f.unlink(missing_ok=True)
                        count += 1
            await interaction.response.send_message(f"🧹 Đã dọn **{count}** file trong `captures/`.", ephemeral=True)


class ControlPanelView(discord.ui.View):
    def __init__(self, controller: "DiscordController"):
        super().__init__(timeout=None)
        self.controller = controller
        lang = i18n.get_active_lang()
        self.btn_screenshot.label = i18n.t("dc_btn_shot", lang)
        self.btn_grid_screenshot.label = i18n.t("dc_btn_grid", lang)
        self.btn_refresh.label = i18n.t("dc_btn_refresh", lang)
        self.btn_logs.label = i18n.t("dc_btn_logs", lang)
        self.btn_toggle.label = i18n.t("dc_btn_toggle", lang)
        self.btn_recover.label = i18n.t("dc_btn_recover", lang)
        self.btn_kill_apps.label = i18n.t("dc_btn_kill", lang)
        self.add_item(SystemActionSelect(controller))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # Multi-device guard: ignore button presses targeting another PC's panel message
        if interaction.message is not None:
            panel_id = self.controller.panel_message_id
            if panel_id and interaction.message.id != panel_id:
                return False
            if not panel_id and interaction.message.embeds:
                desc = interaction.message.embeds[0].description or ""
                if f"**`{get_device_name()}`**" not in desc:
                    return False
        return True

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:
        logging.getLogger("watchdog").error(f"Lỗi tương tác Discord ({getattr(item, 'custom_id', item)}): {error}")
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(f"❌ Lỗi xử lý nút: `{error}`", ephemeral=True)
            else:
                await interaction.followup.send(f"❌ Lỗi xử lý nút: `{error}`", ephemeral=True)
        except Exception:
            pass

    async def _is_allowed(self, interaction: discord.Interaction) -> bool:
        owner_id = self.controller.owner_id
        if owner_id and interaction.user.id != owner_id:
            await interaction.response.send_message("⛔ Bạn không có quyền điều khiển PC này.", ephemeral=True)
            return False
        return True

    # Row 0: Monitoring (safe, non-destructive)
    @discord.ui.button(label="📸 Chụp màn hình", style=discord.ButtonStyle.primary, custom_id="wd_screenshot", row=0)
    async def btn_screenshot(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if not await self._is_allowed(interaction):
            return
        await interaction.response.defer(thinking=False)
        try:
            watchdog.set_keep_awake(True)
            watchdog.wake_compositor()
            await asyncio.sleep(0.15)

            img = await asyncio.to_thread(grab_screen_image)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            img.close()
            buf.seek(0)

            fname = f"screen_{int(time.time())}.png"
            embed = await asyncio.to_thread(
                self.controller.build_status_embed, "🖥️ Bảng điều khiển Roblox Watchdog", fname
            )
            file = discord.File(buf, filename=fname)
            await interaction.edit_original_response(embed=embed, attachments=[file], view=self)
        except Exception as exc:
            logging.getLogger("watchdog").error(f"Lỗi chụp màn hình Discord: {exc}")
            await interaction.followup.send(f"❌ Không chụp được màn hình: `{exc}`", ephemeral=True)

    @discord.ui.button(label="📐 Chụp có lưới", style=discord.ButtonStyle.primary, custom_id="wd_grid_screenshot", row=0)
    async def btn_grid_screenshot(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if not await self._is_allowed(interaction):
            return
        await interaction.response.defer(thinking=False)
        try:
            watchdog.set_keep_awake(True)
            watchdog.wake_compositor()
            await asyncio.sleep(0.15)

            img = await asyncio.to_thread(grab_screen_image)
            grid_img = await asyncio.to_thread(draw_coordinate_grid, img, 200)
            img.close()
            buf = io.BytesIO()
            grid_img.save(buf, format="PNG")
            grid_img.close()
            buf.seek(0)

            fname = f"grid_{int(time.time())}.png"
            embed = await asyncio.to_thread(
                self.controller.build_status_embed, "🖥️ Bảng điều khiển Roblox Watchdog (Lưới tọa độ 200px)", fname
            )
            file = discord.File(buf, filename=fname)
            await interaction.edit_original_response(embed=embed, attachments=[file], view=self)
        except Exception as exc:
            logging.getLogger("watchdog").error(f"Lỗi chụp lưới tọa độ Discord: {exc}")
            await interaction.followup.send(f"❌ Không chụp được lưới tọa độ: `{exc}`", ephemeral=True)

    @discord.ui.button(label="🔄 Làm mới", style=discord.ButtonStyle.secondary, custom_id="wd_refresh", row=0)
    async def btn_refresh(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if not await self._is_allowed(interaction):
            return
        await interaction.response.defer(thinking=False)
        embed = await asyncio.to_thread(self.controller.build_status_embed, "🖥️ Bảng điều khiển Roblox Watchdog")
        await interaction.edit_original_response(embed=embed, view=self)

    @discord.ui.button(label="📋 Xem log", style=discord.ButtonStyle.secondary, custom_id="wd_logs", row=0)
    async def btn_logs(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if not await self._is_allowed(interaction):
            return
        tail = await asyncio.to_thread(self.controller.get_recent_logs, 18)
        await interaction.response.send_message(f"**📋 18 dòng log gần nhất:**\n```\n{tail}\n```", ephemeral=True)

    # Row 1: Game & Watchdog Control
    @discord.ui.button(label="▶ Bật / ⏸ Dừng", style=discord.ButtonStyle.primary, custom_id="wd_toggle", row=1)
    async def btn_toggle(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if not await self._is_allowed(interaction):
            return
        await interaction.response.defer(thinking=False)
        now_running = self.controller.toggle_watchdog()
        await asyncio.sleep(0.35)
        embed = await asyncio.to_thread(self.controller.build_status_embed, "🖥️ Bảng điều khiển Roblox Watchdog")
        await interaction.edit_original_response(embed=embed, view=self)
        msg = "🟢 Đã **BẬT** Watchdog!" if now_running else "⚪ Đã **DỪNG** Watchdog!"
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(label="🛠️ Khôi phục game", style=discord.ButtonStyle.success, custom_id="wd_recover", row=1)
    async def btn_recover(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if not await self._is_allowed(interaction):
            return
        ok = self.controller.trigger_recover()
        if ok:
            await interaction.response.send_message("🔄 Đã gửi lệnh **khôi phục Roblox & Tool**!", ephemeral=True)
        else:
            await interaction.response.send_message("⚠️ Watchdog chưa bật — hãy bấm **▶ Bật / ⏸ Dừng** trước nhé.", ephemeral=True)

    @discord.ui.button(label="⏹ Tắt Game & Tool", style=discord.ButtonStyle.danger, custom_id="wd_kill_apps", row=1)
    async def btn_kill_apps(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if not await self._is_allowed(interaction):
            return
        await interaction.response.defer(thinking=False)
        self.controller.stop_and_kill_apps()
        await asyncio.sleep(0.35)
        embed = await asyncio.to_thread(self.controller.build_status_embed, "🖥️ Bảng điều khiển Roblox Watchdog")
        await interaction.edit_original_response(embed=embed, view=self)
        await interaction.followup.send("⏹ Đã dừng Watchdog và ép tắt **Roblox + Tool riêng**.", ephemeral=True)


class DiscordController:
    def __init__(self, gui_ref) -> None:
        self.gui = gui_ref
        self.thread: threading.Thread | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.bot: commands.Bot | None = None
        self.owner_id: int | None = None
        self.channel_id: int | None = None
        self.panel_message_id: int | None = None
        self._ignored_delete_ids: set[int] = set()
        self._agent_busy = False
        self._last_interaction_id: str | None = None
        self.running = False

    def should_handle_interaction(
        self,
        channel_id: int | None,
        target_device: str | None = None,
        cfg: dict | None = None,
    ) -> bool:
        """Route slash commands cleanly across N devices sharing 1 Bot Token."""
        if cfg is None:
            try:
                cfg = watchdog.load_config()
            except Exception:
                cfg = {}
        local_dev = get_device_name(cfg)
        if target_device and target_device.strip():
            return device_matches(target_device, local_dev)
        if self.channel_id and channel_id and channel_id != self.channel_id:
            return False
        return bool(cfg.get("discord_primary_slash", True))

    def _find_agy_exe(self) -> str | None:
        found = shutil.which("agy")
        if found:
            return found
        default_path = Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe"
        if default_path.exists():
            return str(default_path)
        return None

    async def _capture_for_ai(self, prompt: str, with_screen: bool) -> tuple[int, int, bytes | None, Path | None]:
        need_screen = with_screen or any(kw in prompt.lower() for kw in VISUAL_KEYWORDS)
        if not need_screen:
            return 1920, 1080, None, None
        watchdog.CAPTURES_DIR.mkdir(exist_ok=True)
        snap_path = watchdog.CAPTURES_DIR / "discord_agent_screen.png"
        watchdog.set_keep_awake(True)
        watchdog.wake_compositor()
        await asyncio.sleep(0.15)
        img = await asyncio.to_thread(grab_screen_image)
        w, h = img.size
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        img.save(str(snap_path), format="PNG")
        img.close()
        return w, h, buf.getvalue(), snap_path

    async def _execute_and_reply(
        self,
        interaction: discord.Interaction,
        prefix: str,
        prompt: str,
        output: str,
        screen_w: int,
        screen_h: int,
    ) -> None:
        actions = parse_agent_actions(output, screen_w, screen_h)
        executed_notes: list[str] = []
        follow_file = None
        if actions:
            for kind, args in actions:
                if kind == "CLICK":
                    ax, ay = args
                    await asyncio.to_thread(watchdog.click_at, ax, ay)
                    executed_notes.append(f"Click `({ax}, {ay})`")
                    await asyncio.sleep(0.4)
                elif kind == "KEY":
                    kname = args[0]
                    if await asyncio.to_thread(watchdog.press_key, kname):
                        executed_notes.append(f"Phím `{kname}`")
                        await asyncio.sleep(0.25)
                elif kind == "SCROLL":
                    sx, sy, clicks = args
                    await asyncio.to_thread(watchdog.scroll_at, sx, sy, clicks)
                    dir_txt = "Lên" if clicks > 0 else "Xuống"
                    pos_txt = f" tại `({sx}, {sy})`" if sx is not None else ""
                    executed_notes.append(f"Cuộn {dir_txt} {abs(clicks)} nấc{pos_txt}")
                    await asyncio.sleep(0.4)

            if executed_notes:
                await asyncio.sleep(0.8)
                after_img = await asyncio.to_thread(grab_screen_image)
                buf_after = io.BytesIO()
                after_img.save(buf_after, format="PNG")
                after_img.close()
                buf_after.seek(0)
                follow_file = discord.File(buf_after, filename=f"after_action_{int(time.time())}.png")

        header = f"{prefix} *(yêu cầu: `{prompt[:60]}`)*:\n"
        action_banner = f"\n⚡ **Bot đã thực hiện:** {' → '.join(executed_notes)}" if executed_notes else ""
        full_reply = header + output + action_banner
        if len(full_reply) <= 1950:
            if follow_file:
                await interaction.followup.send(full_reply, file=follow_file)
            else:
                await interaction.followup.send(full_reply)
        else:
            preview = (output[:1450] + "\n...\n*(Xem đầy đủ trong file đính kèm)*") + action_banner
            buf = io.BytesIO(output.encode("utf-8"))
            files = [discord.File(buf, filename="ai_reply.txt")]
            if follow_file:
                files.append(follow_file)
            await interaction.followup.send(header + preview, files=files)

    async def handle_fast_chat(
        self,
        interaction: discord.Interaction,
        prompt: str,
        continue_conv: bool = False,
        with_screen: bool = False,
    ) -> None:
        if not self.owner_id or interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "⛔ Chỉ `User ID (Chủ PC)` mới được phép dùng lệnh này.", ephemeral=True
            )
            return

        api_key = str(watchdog.load_config().get("gemini_api_key") or "").strip()
        if not api_key:
            await interaction.response.send_message(
                "⚠️ Chưa có **Gemini API Key** trong tab **🤖 Discord** (tạo miễn phí tại aistudio.google.com/apikey rồi dán vào để dùng `/chat` tốc độ ~2 giây, hoặc dùng `/agent` cho `agy` CLI).",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        logger = logging.getLogger("watchdog")
        try:
            screen_w, screen_h, png_bytes, _ = await self._capture_for_ai(prompt, with_screen)
            sys_note = (
                "Trả lời ngắn gọn bằng tiếng Việt. "
                f"Nếu có ảnh màn hình PC ({screen_w}x{screen_h} px) và người dùng yêu cầu click, bấm phím hoặc lướt, "
                f"hãy ghi thẻ lệnh ở cuối câu trả lời:\n"
                f"[CLICK: x, y] (x: 0..{screen_w - 1}, y: 0..{screen_h - 1})\n"
                "[SCROLL: x, y, nấc] (>0 lướt lên, <0 lướt xuống) hoặc [KEY: space/esc/enter]\n\n"
            )
            prev_id = self._last_interaction_id if continue_conv else None
            t0 = time.time()
            reply, new_id = await asyncio.to_thread(
                call_gemini_interactions, api_key, sys_note + prompt, png_bytes, prev_id
            )
            if new_id:
                self._last_interaction_id = new_id
            elapsed = time.time() - t0
            output = reply or "(Gemini không trả về nội dung)"
            await self._execute_and_reply(
                interaction, f"⚡ **Gemini Flash ({elapsed:.1f}s)**", prompt, output, screen_w, screen_h
            )
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")[:300]
            logger.error(f"Lỗi Gemini API HTTP {exc.code}: {err_body}")
            await interaction.followup.send(f"❌ Lỗi Gemini API (`HTTP {exc.code}`): `{err_body}`")
        except Exception as exc:
            logger.error(f"Lỗi gọi Gemini API: {exc}")
            await interaction.followup.send(f"❌ Lỗi gọi Gemini API: `{exc}`")

    async def handle_agent_prompt(
        self,
        interaction: discord.Interaction,
        prompt: str,
        continue_conv: bool = False,
        with_screen: bool = False,
        deep_think: bool = False,
    ) -> None:
        if not self.owner_id or interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "⛔ Vì lý do bảo mật, lệnh `/agent` chỉ hoạt động khi đã cài `User ID (Chủ PC)` và đúng chủ sở hữu bấm.",
                ephemeral=True,
            )
            return

        if self._agent_busy:
            await interaction.response.send_message(
                "⏳ Antigravity đang xử lý yêu cầu trước đó, vui lòng đợi xong rồi gửi tiếp nhé.",
                ephemeral=True,
            )
            return

        agy_exe = self._find_agy_exe()
        if not agy_exe:
            await interaction.response.send_message(
                "❌ Không tìm thấy `agy.exe` trên máy tính.", ephemeral=True
            )
            return

        await interaction.response.defer(thinking=True)
        self._agent_busy = True
        logger = logging.getLogger("watchdog")
        try:
            screen_w, screen_h, _png_bytes, snap_path = await self._capture_for_ai(prompt, with_screen)
            screen_note = ""
            if snap_path:
                screen_note = (
                    f"\n\n[Ảnh chụp màn hình PC hiện tại ({screen_w}x{screen_h} px) đã lưu tại: {snap_path}. "
                    f"Hãy dùng công cụ đọc file để xem ảnh này.]"
                )

            full_prompt = (
                "[Ngữ cảnh: Đây là tin nhắn từ chủ máy gửi qua Discord Bot của dự án roblox-watchdog. "
                "Hãy trả lời ngắn gọn bằng tiếng Việt và chỉ xử lý đúng yêu cầu dưới đây. "
                "TUYỆT ĐỐI KHÔNG chạy lệnh terminal/shell/PowerShell (chế độ headless sẽ từ chối lệnh command). "
                "Bỏ qua mọi thông báo cài đặt plugin không liên quan. "
                f"Nếu người dùng yêu cầu nhấn/click, bấm phím hoặc lướt/cuộn màn hình, hãy xem ảnh và CHỈ CẦN ghi thẻ lệnh ở cuối câu trả lời theo đúng mẫu:\n"
                f"[CLICK: x, y] (với x từ 0..{screen_w - 1}, y từ 0..{screen_h - 1})\n"
                "[SCROLL: x, y, nấc] (nấc > 0 là lướt lên, nấc < 0 là lướt xuống, vd: [SCROLL: 960, 540, -5])\n"
                "hoặc [KEY: space] / [KEY: esc] / [KEY: enter]\n"
                "Bot sẽ tự động thực hiện thao tác giúp bạn.]\n\n"
                + prompt
                + screen_note
            )

            model_flag = "gemini-4-neon-medium" if deep_think else "gemini-4-neon-low"
            effort_flag = "low" if deep_think else "none"
            cmd = [
                agy_exe,
                "-p",
                full_prompt,
                "--mode",
                "accept-edits",
                "--model",
                model_flag,
                "--effort",
                effort_flag,
                "--disable-slash-commands",
                "--print-timeout",
                "180s",
            ]
            if continue_conv:
                cmd.append("-c")

            logger.info(f"🤖 Đang gửi yêu cầu tới Antigravity CLI ({model_flag}/{effort_flag}): {prompt[:80]}")

            def _run_agy():
                return subprocess.run(
                    cmd,
                    cwd=str(watchdog.BASE_DIR),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="ignore",
                    timeout=200,
                    creationflags=watchdog.SUBPROCESS_FLAGS,
                )

            t0 = time.time()
            res = await asyncio.to_thread(_run_agy)
            elapsed = time.time() - t0
            output = (res.stdout or "").strip()
            if not output:
                output = (res.stderr or "").strip() or "(Antigravity không trả về nội dung văn bản)"

            await self._execute_and_reply(
                interaction, f"🤖 **Antigravity ({elapsed:.1f}s)**", prompt, output, screen_w, screen_h
            )
        except subprocess.TimeoutExpired:
            await interaction.followup.send("⏱️ Antigravity xử lý quá 3 phút nên đã dừng chờ.")
        except Exception as exc:
            logger.error(f"Lỗi gọi agy CLI: {exc}")
            await interaction.followup.send(f"❌ Lỗi gọi Antigravity CLI: `{exc}`")
        finally:
            self._agent_busy = False

    def build_status_embed(self, title: str, screenshot_name: str | None = None) -> discord.Embed:
        procs = watchdog.get_running_processes()
        cfg = watchdog.load_config()
        roblox_only = watchdog.is_roblox_only(cfg)
        app_proc = "" if roblox_only else (cfg.get("my_app_process_name") or "").strip().lower()

        rb_up = watchdog.ROBLOX_PROCESS.lower() in procs
        ap_up = True if roblox_only else bool(app_proc and app_proc in procs)
        wd_running = bool(self.gui.worker_thread and self.gui.worker_thread.is_alive())
        pc_name = get_device_name(cfg)

        uptime_str = "00:00:00"
        if self.gui.start_ts and wd_running:
            elapsed = int(time.time() - self.gui.start_ts)
            h, rem = divmod(elapsed, 3600)
            m, s = divmod(rem, 60)
            uptime_str = f"{h:02d}:{m:02d}:{s:02d}"

        lang = i18n.get_active_lang()
        run_txt = i18n.t("dc_running", lang)
        stop_txt = i18n.t("dc_stopped", lang)
        off_txt = i18n.t("dc_off", lang)
        tool_val = i18n.t("dc_skipped", lang) if roblox_only else (run_txt if ap_up else off_txt)
        color = 0x22C55E if (wd_running and rb_up and ap_up) else (0xF59E0B if wd_running else 0x52525B)
        embed = discord.Embed(
            title=i18n.t("dc_panel_title", lang) if "Bảng điều khiển" in title else title,
            description=f"PC: **`{pc_name}`** • Roblox: **`{self.gui.roblox_version}`**",
            color=color,
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="🛡️ Watchdog", value=run_txt if wd_running else stop_txt, inline=True)
        embed.add_field(name="🎮 Roblox", value=run_txt if rb_up else off_txt, inline=True)
        embed.add_field(name="🔧 Companion App", value=tool_val, inline=True)

        embed.add_field(name="⏱️ Uptime", value=f"`{uptime_str}`", inline=True)
        embed.add_field(name="🔄 Hồi phục", value=f"`{self.gui.recovery_count} lần`", inline=True)
        embed.add_field(name="🧠 RAM PC", value=f"`{get_ram_usage_str()}`", inline=True)

        if getattr(self.gui, "shutdown_target_ts", None):
            left = max(0, int(self.gui.shutdown_target_ts - time.time()))
            lh, lrem = divmod(left, 3600)
            lm, ls = divmod(lrem, 60)
            lbl = getattr(self.gui, "shutdown_mode_label", "") or "Tắt PC"
            embed.add_field(name=f"⏰ Hẹn giờ ({lbl})", value=f"`Còn {lh:02d}:{lm:02d}:{ls:02d}`", inline=False)

        recent = self.get_recent_logs(3)
        embed.add_field(name="📝 Hoạt động gần nhất", value=f"```\n{recent}\n```", inline=False)
        embed.set_footer(text="Bấm 📸 để chụp ảnh trực tiếp lên bảng này • Gõ !panel để tạo bảng mới")

        if screenshot_name:
            embed.set_image(url=f"attachment://{screenshot_name}")
        return embed

    def get_recent_logs(self, lines: int = 12) -> str:
        try:
            if not watchdog.LOG_PATH.exists():
                return "(Chưa có log)"
            content = watchdog.LOG_PATH.read_text(encoding="utf-8", errors="ignore").splitlines()
            return "\n".join(content[-lines:])[-1000:] or "(Log trống)"
        except Exception as exc:
            return f"(Lỗi đọc log: {exc})"

    def toggle_watchdog(self) -> bool:
        currently_running = bool(self.gui.worker_thread and self.gui.worker_thread.is_alive())
        self.gui.root.after(0, self.gui._toggle_watchdog)
        return not currently_running

    async def _save_panel_id(self, msg_id: int | None) -> None:
        self.panel_message_id = msg_id
        try:
            cfg = watchdog.load_config()
            cfg["discord_panel_message_id"] = str(msg_id) if msg_id else ""
            watchdog.save_config(cfg)
        except Exception:
            pass

    async def _find_existing_panel(self, channel) -> discord.Message | None:
        # 1. Try saved message ID from config.json
        saved_id_str = str(watchdog.load_config().get("discord_panel_message_id") or "").strip()
        if saved_id_str.isdigit():
            try:
                msg = await channel.fetch_message(int(saved_id_str))
                if msg and self.bot and msg.author.id == self.bot.user.id:
                    return msg
            except Exception:
                pass

        # 2. Fallback: scan last 15 messages in the channel
        try:
            async for msg in channel.history(limit=15):
                if self.bot and msg.author.id == self.bot.user.id and msg.embeds:
                    title = msg.embeds[0].title or ""
                    if "Bảng điều khiển Roblox Watchdog" in title:
                        return msg
        except Exception:
            pass
        return None

    async def handle_remote_roblox_update(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            cfg = watchdog.load_config()
            exe_path = (cfg.get("roblox_exe_path") or "").strip()
            if not exe_path:
                await interaction.followup.send("❌ Chưa cấu hình đường dẫn `roblox_exe_path`.", ephemeral=True)
                return
            local_ver = watchdog.get_exe_file_version(exe_path) or "Chưa rõ"
            live = await asyncio.to_thread(watchdog.fetch_roblox_client_version)
            if not live:
                await interaction.followup.send("❌ Không kết nối được API phiên bản Roblox.", ephemeral=True)
                return
            live_ver, live_upload = live
            if local_ver == live_ver:
                await interaction.followup.send(
                    f"✅ Roblox trên máy đã là bản mới nhất (`{local_ver}` — `{live_upload}`).", ephemeral=True
                )
                return

            await interaction.followup.send(
                f"⬇️ Đang tải bản **`{live_ver}`** (`{live_upload}`) từ Roblox CDN & xóa bản cũ (`{local_ver}`)...\n"
                f"Sẽ báo lại ngay khi cài xong!",
                ephemeral=True,
            )
            target_dir = watchdog.Path(exe_path).parent
            await asyncio.to_thread(
                roblox_updater.download_and_install_version, live_upload, target_dir, None, True
            )
            self.gui.root.after(0, self.gui._refresh_roblox_versions)
            await interaction.followup.send(
                f"✅ Đã cập nhật xong Roblox Standalone lên **`{live_ver}`** tại `{target_dir}`!", ephemeral=True
            )
        except Exception as exc:
            logging.getLogger("watchdog").error(f"Lỗi cập nhật Roblox từ Discord: {exc}")
            await interaction.followup.send(f"❌ Lỗi cập nhật Roblox: `{exc}`", ephemeral=True)

    async def _find_all_existing_panels(self, channel) -> list[discord.Message]:
        found: list[discord.Message] = []
        seen_ids: set[int] = set()
        cfg = watchdog.load_config()
        local_dev = get_device_name(cfg)
        dev_marker = f"**`{local_dev}`**"
        saved_id_str = str(cfg.get("discord_panel_message_id") or "").strip()
        if saved_id_str.isdigit():
            try:
                msg = await channel.fetch_message(int(saved_id_str))
                if msg and self.bot and msg.author.id == self.bot.user.id:
                    desc = (msg.embeds[0].description or "") if msg.embeds else ""
                    if not desc or dev_marker in desc:
                        found.append(msg)
                        seen_ids.add(msg.id)
            except Exception:
                pass
        try:
            async for msg in channel.history(limit=20):
                if msg.id in seen_ids:
                    continue
                if self.bot and msg.author.id == self.bot.user.id and msg.embeds:
                    title = msg.embeds[0].title or ""
                    desc = msg.embeds[0].description or ""
                    if ("Bảng điều khiển" in title or "Control Panel" in title) and dev_marker in desc:
                        found.append(msg)
                        seen_ids.add(msg.id)
        except Exception:
            pass
        return found

    async def _post_panel(self, channel, reuse_existing: bool = False, delete_old: bool = False) -> None:
        embed = await asyncio.to_thread(self.build_status_embed, "🖥️ Bảng điều khiển Roblox Watchdog")
        view = ControlPanelView(self)
        existing_list = await self._find_all_existing_panels(channel)
        if reuse_existing and existing_list:
            primary = existing_list[0]
            await primary.edit(embed=embed, view=view)
            await self._save_panel_id(primary.id)
            # Clean up any extra duplicate panels if present
            for extra in existing_list[1:]:
                self._ignored_delete_ids.add(extra.id)
                try:
                    await extra.delete()
                except Exception:
                    pass
            logging.getLogger("watchdog").info("Đã tìm thấy Bảng điều khiển cũ trên Discord -> Cập nhật tại chỗ (không gửi trùng).")
            return
        if delete_old and existing_list:
            for old_msg in existing_list:
                self._ignored_delete_ids.add(old_msg.id)
                try:
                    await old_msg.delete()
                except Exception:
                    pass
        msg = await channel.send(embed=embed, view=view)
        await self._save_panel_id(msg.id)

    def send_panel_now(self) -> bool:
        if not (self.running and self.loop and self.bot and self.channel_id and not self.bot.is_closed()):
            return False

        async def _send():
            ch = self.bot.get_channel(self.channel_id)
            if ch is None:
                ch = await self.bot.fetch_channel(self.channel_id)
            if ch is not None:
                await self._post_panel(ch, reuse_existing=False, delete_old=True)

        asyncio.run_coroutine_threadsafe(_send(), self.loop)
        return True

    def set_roblox_only_mode(self, enabled: bool | None = None) -> bool:
        cfg = watchdog.load_config()
        new_val = (not bool(cfg.get("roblox_only_mode", False))) if enabled is None else bool(enabled)
        cfg["roblox_only_mode"] = new_val
        watchdog.save_config(cfg)
        self.gui.root.after(0, lambda: self.gui.roblox_only_var.set(new_val))
        logging.getLogger("watchdog").info(f"🎮 Chế độ chỉ Roblox: {'BẬT' if new_val else 'TẮT'}")
        return new_val

    def set_anti_afk_mins(self, minutes: int) -> int:
        mins = max(0, int(minutes))
        cfg = watchdog.load_config()
        cfg["anti_afk_mins"] = mins
        watchdog.save_config(cfg)
        self.gui.root.after(0, lambda: self.gui.anti_afk_var.set(str(mins)))
        logging.getLogger("watchdog").info(f"🕹️ Đã đặt Anti-AFK: {mins} phút (0 = tắt)")
        return mins

    def trigger_recover(self) -> bool:
        if self.gui.worker_thread and self.gui.worker_thread.is_alive() and self.gui.force_recover_event:
            self.gui.force_recover_event.set()
            return True
        return False

    def stop_and_kill_apps(self) -> None:
        if self.gui.worker_thread and self.gui.worker_thread.is_alive():
            self.gui.root.after(0, self.gui._toggle_watchdog)
        try:
            cfg = watchdog.load_config()
            app_proc = (cfg.get("my_app_process_name") or "").strip()
        except Exception:
            app_proc = ""
        watchdog.kill_process_name(watchdog.WERFAULT_PROCESS)
        watchdog.kill_process_name(watchdog.ROBLOX_PROCESS)
        if app_proc:
            watchdog.kill_process_name(app_proc)

    def start(self, token: str, channel_id: int, owner_id: int | None) -> None:
        if self.running:
            return
        self.channel_id = channel_id
        self.owner_id = owner_id
        self.running = True
        self.thread = threading.Thread(target=self._run_loop, args=(token,), daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.running = False
        if self.loop and self.bot and not self.bot.is_closed():
            try:
                fut = asyncio.run_coroutine_threadsafe(self.bot.close(), self.loop)
                fut.result(timeout=2.5)
            except Exception:
                pass

    def _run_loop(self, token: str) -> None:
        logger = logging.getLogger("watchdog")
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.loop = loop

        intents = discord.Intents.default()
        intents.message_content = True
        bot = commands.Bot(command_prefix="!", intents=intents)
        self.bot = bot

        @bot.event
        async def on_ready():
            logger.info(f"Discord Bot đã online: {bot.user}")
            if hasattr(self.gui, "_set_bot_online"):
                self.gui.root.after(0, self.gui._set_bot_online, True, str(bot.user))
            bot.add_view(ControlPanelView(self))
            if self.channel_id:
                ch = bot.get_channel(self.channel_id)
                if ch is None:
                    try:
                        ch = await bot.fetch_channel(self.channel_id)
                    except Exception as exc:
                        logger.error(f"Không truy cập được Channel {self.channel_id}: {exc}")
                        ch = None
                if ch is not None:
                    try:
                        if getattr(ch, "guild", None):
                            bot.tree.copy_global_to(guild=ch.guild)
                            await bot.tree.sync(guild=ch.guild)
                        else:
                            await bot.tree.sync()
                    except Exception as exc:
                        logger.warning(f"Không sync được lệnh /panel: {exc}")
                    try:
                        await self._post_panel(ch, reuse_existing=True)
                        logger.info(f"Bảng điều khiển đã sẵn sàng trên kênh #{getattr(ch, 'name', self.channel_id)}")
                    except Exception as exc:
                        logger.error(f"Không gửi được Bảng điều khiển (kiểm tra quyền Bot): {exc}")

        @bot.event
        async def on_raw_message_delete(payload: discord.RawMessageDeleteEvent):
            if payload.message_id in self._ignored_delete_ids:
                self._ignored_delete_ids.discard(payload.message_id)
                return
            if not self.channel_id or payload.channel_id != self.channel_id:
                return
            if self.panel_message_id and payload.message_id != self.panel_message_id:
                return
            logger.info("Bảng điều khiển Discord vừa bị xóa -> Tự động gửi lại.")
            await self._save_panel_id(None)
            ch = bot.get_channel(self.channel_id) or await bot.fetch_channel(self.channel_id)
            if ch is not None:
                try:
                    await self._post_panel(ch, reuse_existing=False, delete_old=False)
                except Exception as exc:
                    logger.error(f"Không thể gửi lại Bảng điều khiển: {exc}")

        @bot.tree.command(name="panel", description="Gửi lại bảng điều khiển mới (tự xóa bảng cũ)")
        async def slash_panel(interaction: discord.Interaction, may: str | None = None):
            if not self.should_handle_interaction(interaction.channel_id, may):
                return
            if self.owner_id and interaction.user.id != self.owner_id:
                await interaction.response.send_message("⛔ Bạn không có quyền.", ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True)
            await self._post_panel(interaction.channel, reuse_existing=False, delete_old=True)
            await interaction.followup.send(f"✅ [{get_device_name()}] Đã gửi lại bảng điều khiển mới!", ephemeral=True)

        @bot.tree.command(name="update_roblox", description="Kiểm tra và cập nhật Roblox Standalone từ CDN chính chủ")
        async def slash_update_roblox(interaction: discord.Interaction, may: str | None = None):
            if not self.should_handle_interaction(interaction.channel_id, may):
                return
            if self.owner_id and interaction.user.id != self.owner_id:
                await interaction.response.send_message("⛔ Bạn không có quyền.", ephemeral=True)
                return
            await self.handle_remote_roblox_update(interaction)

        @bot.tree.command(name="chat", description="Chat siêu nhanh (~2s) qua Gemini API (nhìn màn hình, bấm nút, lướt)")
        async def slash_chat(
            interaction: discord.Interaction,
            prompt: str,
            tiep_tuc: bool = False,
            kem_anh: bool = False,
            may: str | None = None,
        ):
            if not self.should_handle_interaction(interaction.channel_id, may):
                return
            await self.handle_fast_chat(
                interaction, prompt, continue_conv=tiep_tuc, with_screen=kem_anh
            )

        @bot.tree.command(name="agent", description="Chat với Antigravity CLI (agy) để đọc log / sửa code")
        async def slash_agent(
            interaction: discord.Interaction,
            prompt: str,
            tiep_tuc: bool = False,
            kem_anh: bool = False,
            suy_nghi_sau: bool = False,
            may: str | None = None,
        ):
            if not self.should_handle_interaction(interaction.channel_id, may):
                return
            await self.handle_agent_prompt(
                interaction, prompt, continue_conv=tiep_tuc, with_screen=kem_anh, deep_think=suy_nghi_sau
            )

        @bot.tree.command(name="click", description="Click chuột từ xa tại tọa độ (x, y)")
        async def slash_click(interaction: discord.Interaction, x: int, y: int, may: str | None = None):
            if not self.should_handle_interaction(interaction.channel_id, may):
                return
            if self.owner_id and interaction.user.id != self.owner_id:
                await interaction.response.send_message("⛔ Bạn không có quyền.", ephemeral=True)
                return
            watchdog.click_at(x, y)
            await interaction.response.send_message(f"🖱️ [{get_device_name()}] Đã click tại `({x}, {y})`.", ephemeral=True)

        @bot.tree.command(name="key", description="Bấm một phím từ xa (space, esc, enter, e, f1...)")
        async def slash_key(interaction: discord.Interaction, key: str, may: str | None = None):
            if not self.should_handle_interaction(interaction.channel_id, may):
                return
            if self.owner_id and interaction.user.id != self.owner_id:
                await interaction.response.send_message("⛔ Bạn không có quyền.", ephemeral=True)
                return
            if watchdog.press_key(key):
                await interaction.response.send_message(f"⌨️ [{get_device_name()}] Đã bấm phím `{key}`.", ephemeral=True)
            else:
                await interaction.response.send_message(f"❌ Phím không hợp lệ: `{key}`", ephemeral=True)

        @bot.tree.command(name="scroll", description="Lướt/cuộn chuột lên hoặc xuống từ xa")
        @app_commands.choices(
            huong=[
                app_commands.Choice(name="⬇️ Lướt xuống", value="down"),
                app_commands.Choice(name="⬆️ Lướt lên", value="up"),
            ]
        )
        async def slash_scroll(
            interaction: discord.Interaction,
            huong: app_commands.Choice[str],
            so_nac: int = 5,
            x: int | None = None,
            y: int | None = None,
            may: str | None = None,
        ):
            if not self.should_handle_interaction(interaction.channel_id, may):
                return
            if self.owner_id and interaction.user.id != self.owner_id:
                await interaction.response.send_message("⛔ Bạn không có quyền.", ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True)
            mag = max(1, min(30, abs(so_nac)))
            clicks = mag if huong.value == "up" else -mag
            await asyncio.to_thread(watchdog.scroll_at, x, y, clicks)
            await asyncio.sleep(0.4)
            img = await asyncio.to_thread(grab_screen_image)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            img.close()
            buf.seek(0)
            pos_txt = f" tại `({x}, {y})`" if (x is not None and y is not None) else ""
            await interaction.followup.send(
                f"🖱️ [{get_device_name()}] Đã **{huong.name}** `{mag}` nấc{pos_txt}.",
                file=discord.File(buf, filename="after_scroll.png"),
                ephemeral=True,
            )

        @bot.tree.command(name="roblox_only", description="Bật/Tắt chế độ chỉ theo dõi Roblox (không dùng tool phụ)")
        async def slash_roblox_only(interaction: discord.Interaction, bat: bool | None = None, may: str | None = None):
            if not self.should_handle_interaction(interaction.channel_id, may):
                return
            if self.owner_id and interaction.user.id != self.owner_id:
                await interaction.response.send_message("⛔ Bạn không có quyền.", ephemeral=True)
                return
            state = self.set_roblox_only_mode(bat)
            txt = "🎮 Đã **BẬT Chế độ chỉ Roblox** (bỏ qua tool phụ)." if state else "🔧 Đã **TẮT Chế độ chỉ Roblox** (theo dõi cả tool phụ)."
            await interaction.response.send_message(f"[{get_device_name()}] {txt}", ephemeral=True)

        @bot.tree.command(name="anti_afk", description="Đặt chu kỳ Anti-AFK nhấn Space (phút, 0 = tắt)")
        async def slash_anti_afk(interaction: discord.Interaction, phut: int, may: str | None = None):
            if not self.should_handle_interaction(interaction.channel_id, may):
                return
            if self.owner_id and interaction.user.id != self.owner_id:
                await interaction.response.send_message("⛔ Bạn không có quyền.", ephemeral=True)
                return
            mins = self.set_anti_afk_mins(phut)
            msg = f"🕹️ Đã bật **Anti-AFK** (nhấn `Space` mỗi **{mins} phút**)." if mins > 0 else "🕹️ Đã **TẮT Anti-AFK**."
            await interaction.response.send_message(f"[{get_device_name()}] {msg}", ephemeral=True)

        @bot.command(name="panel")
        async def cmd_panel(ctx: commands.Context, *, may: str | None = None):
            if not self.should_handle_interaction(ctx.channel.id, may):
                return
            if self.owner_id and ctx.author.id != self.owner_id:
                return
            await self._post_panel(ctx.channel, reuse_existing=False, delete_old=True)

        try:
            loop.run_until_complete(bot.start(token))
        except Exception as exc:
            logger.error(f"Lỗi Discord Bot: {exc}")
        finally:
            self.running = False
            if hasattr(self.gui, "_set_bot_online"):
                self.gui.root.after(0, self.gui._set_bot_online, False, "")
            loop.close()
