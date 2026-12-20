import ctypes
from datetime import datetime, timedelta
import logging
import os
from pathlib import Path
import queue
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog

try:
    import winreg
except ImportError:
    winreg = None

import customtkinter as ctk
from PIL import Image, ImageDraw
import pystray

import app_updater
import discord_bot
import i18n
import reporter
import roblox_updater
import watchdog

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

# Palette
BG = "#0d0f15"
SIDEBAR_BG = "#12151f"
CARD = "#181c28"
INPUT_BG = "#222738"
BORDER = "#2a3146"
FG = "#f3f4f6"
MUTED = "#94a3b8"
ACCENT = "#6366f1"
ACCENT_HOVER = "#4f46e5"
GREEN = "#22c55e"
GREEN_HOVER = "#16a34a"
GREEN_BG = "#063b1f"
AMBER = "#f59e0b"
AMBER_HOVER = "#d97706"
AMBER_BG = "#452305"
RED = "#ef4444"
RED_HOVER = "#dc2626"


class QueueLogHandler(logging.Handler):
    def __init__(self, log_queue: queue.Queue):
        super().__init__()
        self.log_queue = log_queue
        self.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s: %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        self.log_queue.put((record.levelname, self.format(record)))


SINGLETON_PORT = 47639


def acquire_singleton_lock(port: int = SINGLETON_PORT, wait_sec: float = 0.0) -> socket.socket | None:
    """Bind a localhost control socket to enforce single-instance GUI.

    If already bound by a running Watchdog instance, sends 'SHOW' to wake the
    existing window and returns None.
    """
    deadline = time.time() + max(0.0, wait_sec)
    while True:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind(("127.0.0.1", port))
            sock.listen(4)
            return sock
        except OSError:
            try:
                sock.close()
            except Exception:
                pass
            if time.time() < deadline:
                time.sleep(0.15)
                continue
            # Notify the existing instance to come to the foreground
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1.0) as client:
                    client.sendall(b"SHOW\n")
            except Exception:
                pass
            return None


class WatchdogGUI:
    def __init__(self, root: ctk.CTk, singleton_sock: socket.socket | None = None) -> None:
        self.root = root
        self._singleton_sock = singleton_sock
        self._closing = False
        self.stop_event: threading.Event | None = None
        self.force_recover_event: threading.Event | None = None
        self.worker_thread: threading.Thread | None = None
        self.start_ts: float | None = None
        self.recovery_count = 0
        self.roblox_version = "—"
        self.shutdown_target_ts: float | None = None
        self.shutdown_total_secs: int = 0
        self.shutdown_mode_label: str = ""
        self.custom_timer: threading.Timer | None = None
        self.log_queue: queue.Queue = queue.Queue()
        self.discord_ctrl = discord_bot.DiscordController(self)
        self.tray_icon = None

        self.lang = i18n.get_active_lang()
        self.local_app_version = app_updater.get_local_version_info()["version"]
        self._notified_remote_ver = ""
        self._update_busy = False
        self._crash_tracker = reporter.AutoCrashTracker(cooldown_sec=300)
        self._latest_crash_report: dict | None = None
        self._layout_state: tuple[int, int, int] | None = None
        self._resize_after_id: str | None = None
        self._kpi_cards: list[ctk.CTkFrame] = []
        self._timing_cells: list[ctk.CTkFrame] = []
        self._switch_widgets: list[ctk.CTkSwitch] = []

        sw = max(800, self.root.winfo_screenwidth())
        sh = max(600, self.root.winfo_screenheight())
        init_w, init_h, pos_x, pos_y, min_w, min_h = self._calc_initial_geometry(sw, sh)
        self.root.title(f"Roblox Watchdog v{self.local_app_version} • Pro Control")
        self.root.geometry(f"{init_w}x{init_h}+{pos_x}+{pos_y}")
        self.root.minsize(min_w, min_h)
        self.root.configure(fg_color=BG)

        self.nav_buttons: dict[str, ctk.CTkButton] = {}
        self.pages: dict[str, ctk.CTkFrame] = {}

        logger = watchdog.setup_logging()
        logger.addHandler(QueueLogHandler(self.log_queue))

        self._build_ui()
        self._load_cfg_to_ui()
        self._select_page("dashboard")
        self.root.bind("<Configure>", self._on_root_configure)
        self.root.after(120, self._apply_responsive_layout)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._poll_logs()
        self._tick_ui()
        self._start_singleton_listener()
        self._install_crash_hooks()
        self._maybe_autostart_bot()
        self.root.after(1800, self._check_pending_crash)
        self.root.after(2500, lambda: self._check_app_update(silent=True))
        self._schedule_periodic_update_check()
        if self.auto_start_var.get():
            self.root.after(600, self._toggle_watchdog)
        if "--minimized" in sys.argv or self.start_minimized_var.get():
            self.root.after(250, self._hide_to_tray)

    def _start_singleton_listener(self) -> None:
        sock = self._singleton_sock
        if sock is None:
            return

        def _accept_loop():
            while not self._closing:
                try:
                    sock.settimeout(0.6)
                    conn, _addr = sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    data = conn.recv(64)
                    if b"SHOW" in data and not self._closing:
                        self.root.after(0, self._show_from_tray)
                except Exception:
                    pass
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass

        threading.Thread(target=_accept_loop, daemon=True).start()

    def _release_singleton_lock(self) -> None:
        if self._singleton_sock is not None:
            try:
                self._singleton_sock.close()
            except Exception:
                pass
            self._singleton_sock = None

    # ── LAYOUT ───────────────────────────────────────────────────
    def _build_ui(self) -> None:
        self.root.grid_columnconfigure(1, weight=1)
        self.root.grid_rowconfigure(0, weight=1)

        # Left Sidebar (scrollable so bottom emergency button never clips on smaller displays)
        self.sidebar = ctk.CTkScrollableFrame(
            self.root,
            width=216,
            corner_radius=0,
            fg_color=SIDEBAR_BG,
            scrollbar_button_color=SIDEBAR_BG,
            scrollbar_button_hover_color=BORDER,
        )
        self.sidebar.grid(row=0, column=0, sticky="nsew")

        brand = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        brand.pack(fill="x", padx=14, pady=(12, 6))
        brand_top = ctk.CTkFrame(brand, fg_color="transparent")
        brand_top.pack(fill="x")
        ctk.CTkLabel(
            brand_top, text="🛡️ Watchdog", font=ctk.CTkFont("Segoe UI", 18, "bold"), text_color=FG
        ).pack(side="left")
        self.app_ver_badge = ctk.CTkLabel(
            brand_top,
            text=f"v{self.local_app_version}",
            font=ctk.CTkFont("Segoe UI", 10, "bold"),
            fg_color=INPUT_BG,
            text_color=ACCENT,
            corner_radius=6,
            padx=6,
            pady=1,
        )
        self.app_ver_badge.pack(side="right", pady=(2, 0))
        ctk.CTkLabel(
            brand, text=i18n.t("app_subtitle", self.lang), font=ctk.CTkFont("Segoe UI", 11), text_color=MUTED
        ).pack(anchor="w")

        upd_bar = ctk.CTkFrame(brand, fg_color="transparent")
        upd_bar.pack(fill="x", pady=(6, 0))
        self.check_upd_btn = ctk.CTkButton(
            upd_bar,
            text=i18n.t("btn_check_update", self.lang),
            height=25,
            corner_radius=7,
            font=ctk.CTkFont("Segoe UI", 11),
            fg_color=INPUT_BG,
            hover_color=BORDER,
            text_color=FG,
            command=lambda: self._check_app_update(silent=False),
        )
        self.check_upd_btn.pack(side="left", fill="x", expand=True)
        if app_updater.is_publisher_repo():
            self.publish_upd_btn = ctk.CTkButton(
                upd_bar,
                text=i18n.t("btn_publish_update", self.lang),
                width=74,
                height=25,
                corner_radius=7,
                font=ctk.CTkFont("Segoe UI", 11, "bold"),
                fg_color=ACCENT,
                hover_color=ACCENT_HOVER,
                text_color="#ffffff",
                command=self._open_publish_dialog,
            )
            self.publish_upd_btn.pack(side="left", padx=(6, 0))

        self.report_btn = ctk.CTkButton(
            brand,
            text=i18n.t("btn_report", self.lang),
            height=25,
            corner_radius=7,
            font=ctk.CTkFont("Segoe UI", 11),
            fg_color=INPUT_BG,
            hover_color=BORDER,
            text_color=MUTED,
            command=self._open_report_dialog,
        )
        self.report_btn.pack(fill="x", pady=(5, 0))

        # Status Pills
        pills = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        pills.pack(fill="x", padx=12, pady=(0, 8))
        self.status_lbl = ctk.CTkLabel(
            pills, text=i18n.t("status_stopped", self.lang), font=ctk.CTkFont("Segoe UI", 11, "bold"),
            fg_color=INPUT_BG, text_color=MUTED, corner_radius=8, height=26
        )
        self.status_lbl.pack(fill="x", pady=(0, 4))
        self.bot_badge = ctk.CTkLabel(
            pills, text=i18n.t("bot_offline", self.lang), font=ctk.CTkFont("Segoe UI", 11, "bold"),
            fg_color=INPUT_BG, text_color=MUTED, corner_radius=8, height=24
        )
        self.bot_badge.pack(fill="x")

        # Navigation
        nav_frame = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        nav_frame.pack(fill="x", padx=10, pady=(2, 8))
        for key, text in (
            ("dashboard", i18n.t("nav_dashboard", self.lang)),
            ("timer", i18n.t("nav_timer", self.lang)),
            ("settings", i18n.t("nav_settings", self.lang)),
            ("discord", i18n.t("nav_discord", self.lang)),
        ):
            btn = ctk.CTkButton(
                nav_frame,
                text=text,
                anchor="w",
                height=33,
                corner_radius=9,
                font=ctk.CTkFont("Segoe UI", 12, "bold"),
                fg_color="transparent",
                hover_color=INPUT_BG,
                text_color=MUTED,
                command=lambda k=key: self._select_page(k),
            )
            btn.pack(fill="x", pady=2)
            self.nav_buttons[key] = btn

        # Action Controls in Sidebar
        bottom = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        bottom.pack(fill="x", padx=12, pady=(4, 12))

        lang_row = ctk.CTkFrame(bottom, fg_color="transparent")
        lang_row.pack(fill="x", pady=(0, 6))
        ctk.CTkLabel(lang_row, text="🌐", font=ctk.CTkFont("Segoe UI", 13)).pack(side="left", padx=(0, 6))
        self.lang_var = tk.StringVar(value=i18n.LANGUAGES.get(self.lang, "Tiếng Việt"))
        ctk.CTkComboBox(
            lang_row,
            variable=self.lang_var,
            values=list(i18n.LANGUAGES.values()),
            height=26,
            fg_color=INPUT_BG,
            border_color=BORDER,
            button_color=ACCENT,
            command=self._on_language_change,
        ).pack(side="left", fill="x", expand=True)

        self.topmost_var = tk.BooleanVar(value=False)
        ctk.CTkSwitch(
            bottom,
            text=i18n.t("topmost", self.lang),
            variable=self.topmost_var,
            command=lambda: self.root.attributes("-topmost", self.topmost_var.get()),
            font=ctk.CTkFont("Segoe UI", 11),
            text_color=MUTED,
            progress_color=ACCENT,
        ).pack(anchor="w", pady=(0, 7))

        self.toggle_btn = ctk.CTkButton(
            bottom,
            text=i18n.t("btn_start", self.lang),
            command=self._toggle_watchdog,
            height=35,
            corner_radius=9,
            font=ctk.CTkFont("Segoe UI", 13, "bold"),
            fg_color=GREEN,
            hover_color=GREEN_HOVER,
            text_color="#052e16",
        )
        self.toggle_btn.pack(fill="x", pady=(0, 5))

        self.recover_btn = ctk.CTkButton(
            bottom,
            text=i18n.t("btn_recover", self.lang),
            command=self._trigger_recover,
            height=30,
            corner_radius=9,
            font=ctk.CTkFont("Segoe UI", 12),
            fg_color=INPUT_BG,
            hover_color=BORDER,
            state="disabled",
        )
        self.recover_btn.pack(fill="x", pady=(0, 4))

        ctk.CTkButton(
            bottom,
            text=i18n.t("btn_hide_tray", self.lang),
            command=self._hide_to_tray,
            height=30,
            corner_radius=9,
            font=ctk.CTkFont("Segoe UI", 12),
            fg_color=INPUT_BG,
            hover_color=BORDER,
        ).pack(fill="x", pady=(0, 4))

        ctk.CTkButton(
            bottom,
            text=i18n.t("btn_restart_app", self.lang),
            command=self._restart_app,
            height=30,
            corner_radius=9,
            font=ctk.CTkFont("Segoe UI", 12),
            fg_color=INPUT_BG,
            hover_color=BORDER,
        ).pack(fill="x", pady=(0, 4))

        ctk.CTkButton(
            bottom,
            text=i18n.t("btn_emergency", self.lang),
            command=self._emergency_exit,
            height=32,
            corner_radius=9,
            font=ctk.CTkFont("Segoe UI", 12, "bold"),
            fg_color="#7f1d1d",
            hover_color="#991b1b",
            text_color="#fecaca",
        ).pack(fill="x")

        # Main Content Container
        self.main_area = ctk.CTkFrame(self.root, fg_color=BG, corner_radius=0)
        self.main_area.grid(row=0, column=1, sticky="nsew", padx=18, pady=16)
        self.main_area.grid_columnconfigure(0, weight=1)
        self.main_area.grid_rowconfigure(0, weight=0)
        self.main_area.grid_rowconfigure(1, weight=0)
        self.main_area.grid_rowconfigure(2, weight=1)

        # App Update Notification Banner (shown only when remote version is newer)
        self.update_banner = ctk.CTkFrame(
            self.main_area, fg_color="#172554", border_color=ACCENT, border_width=1, corner_radius=12
        )
        self.update_banner_lbl = ctk.CTkLabel(
            self.update_banner,
            text="",
            font=ctk.CTkFont("Segoe UI", 12, "bold"),
            text_color="#e0e7ff",
            anchor="w",
            justify="left",
        )
        self.update_banner_lbl.pack(side="left", fill="x", expand=True, padx=(14, 10), pady=8)
        ctk.CTkButton(
            self.update_banner,
            text="✕",
            width=28,
            height=28,
            corner_radius=8,
            fg_color="transparent",
            hover_color="#1e3a8a",
            text_color="#93c5fd",
            command=self.update_banner.grid_forget,
        ).pack(side="right", padx=(4, 10), pady=6)
        self.update_install_btn = ctk.CTkButton(
            self.update_banner,
            text=i18n.t("upd_btn_install", self.lang),
            height=28,
            corner_radius=8,
            font=ctk.CTkFont("Segoe UI", 12, "bold"),
            fg_color=GREEN,
            hover_color=GREEN_HOVER,
            text_color="#052e16",
            command=self._apply_app_update,
        )
        self.update_install_btn.pack(side="right", padx=(0, 4), pady=6)

        # Auto-Detected Crash Banner (shown when Watchdog catches an internal error)
        self.crash_banner = ctk.CTkFrame(
            self.main_area, fg_color="#450a0a", border_color=RED, border_width=1, corner_radius=12
        )
        self.crash_banner_lbl = ctk.CTkLabel(
            self.crash_banner,
            text="",
            font=ctk.CTkFont("Segoe UI", 12, "bold"),
            text_color="#fecaca",
            anchor="w",
            justify="left",
        )
        self.crash_banner_lbl.pack(side="left", fill="x", expand=True, padx=(14, 10), pady=8)
        ctk.CTkButton(
            self.crash_banner,
            text="✕",
            width=28,
            height=28,
            corner_radius=8,
            fg_color="transparent",
            hover_color="#7f1d1d",
            text_color="#fca5a5",
            command=self.crash_banner.grid_forget,
        ).pack(side="right", padx=(4, 10), pady=6)
        ctk.CTkButton(
            self.crash_banner,
            text=i18n.t("crash_btn_send", self.lang),
            height=28,
            corner_radius=8,
            font=ctk.CTkFont("Segoe UI", 12, "bold"),
            fg_color=AMBER,
            hover_color=AMBER_HOVER,
            text_color="#451a03",
            command=self._open_detected_crash_report,
        ).pack(side="right", padx=(0, 4), pady=6)

        self._build_dashboard_page()
        self._build_timer_page()
        self._build_settings_page()
        self._build_discord_page()

    def _select_page(self, key: str) -> None:
        for k, page in self.pages.items():
            if k == key:
                page.grid(row=2, column=0, sticky="nsew")
                self.nav_buttons[k].configure(fg_color=ACCENT, text_color="#ffffff", hover_color=ACCENT_HOVER)
            else:
                page.grid_forget()
                self.nav_buttons[k].configure(fg_color="transparent", text_color=MUTED, hover_color=INPUT_BG)

    # ── PAGE 1: DASHBOARD & LOGS ─────────────────────────────────
    def _build_dashboard_page(self) -> None:
        page = ctk.CTkFrame(self.main_area, fg_color="transparent")
        self.pages["dashboard"] = page
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(2, weight=1)

        # 4 Rounded KPI Cards (responsive 4x1 or 2x2 grid)
        self.kpi_row = ctk.CTkFrame(page, fg_color="transparent")
        self.kpi_row.grid(row=0, column=0, sticky="ew", pady=(0, 12))

        self.kpi_roblox_val = self._make_kpi_card(self.kpi_row, 0, i18n.t("kpi_roblox", self.lang), "—", "Ver: —")
        self.kpi_tool_val = self._make_kpi_card(self.kpi_row, 1, i18n.t("kpi_tool", self.lang), "—", "Companion App")
        self.kpi_uptime_val = self._make_kpi_card(self.kpi_row, 2, i18n.t("kpi_uptime", self.lang), "00:00:00", i18n.t("kpi_recoveries", self.lang, n=0))
        self.kpi_sys_val = self._make_kpi_card(self.kpi_row, 3, i18n.t("kpi_sys", self.lang), "—", i18n.t("kpi_no_timer", self.lang))

        # Log Header Bar
        bar = ctk.CTkFrame(page, fg_color="transparent")
        bar.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        ctk.CTkLabel(
            bar, text=i18n.t("log_title", self.lang), font=ctk.CTkFont("Segoe UI", 14, "bold"), text_color=FG
        ).pack(side="left")

        ctk.CTkButton(
            bar, text=i18n.t("btn_clear_log", self.lang), width=86, height=28, corner_radius=8,
            fg_color=INPUT_BG, hover_color=BORDER, font=ctk.CTkFont("Segoe UI", 11),
            command=lambda: self.log_box.delete("1.0", "end"),
        ).pack(side="right")
        ctk.CTkButton(
            bar, text=i18n.t("btn_copy_log", self.lang), width=90, height=28, corner_radius=8,
            fg_color=INPUT_BG, hover_color=BORDER, font=ctk.CTkFont("Segoe UI", 11),
            command=self._copy_logs,
        ).pack(side="right", padx=(0, 6))
        ctk.CTkButton(
            bar, text=i18n.t("btn_open_captures", self.lang), width=110, height=28, corner_radius=8,
            fg_color=INPUT_BG, hover_color=BORDER, font=ctk.CTkFont("Segoe UI", 11),
            command=self._open_captures,
        ).pack(side="right", padx=(0, 6))

        # Log Box
        self.log_box = ctk.CTkTextbox(
            page,
            fg_color="#0a0c10",
            text_color="#e2e8f0",
            border_color=BORDER,
            border_width=1,
            corner_radius=12,
            font=ctk.CTkFont("Consolas", 12),
            wrap="word",
        )
        self.log_box.grid(row=2, column=0, sticky="nsew")
        self.log_box._textbox.tag_config("INFO", foreground="#cbd5e1")
        self.log_box._textbox.tag_config("WARNING", foreground=AMBER)
        self.log_box._textbox.tag_config("ERROR", foreground=RED)

    def _make_kpi_card(
        self, parent: ctk.CTkFrame, col: int, title: str, main_text: str, sub_text: str
    ) -> tuple[ctk.CTkLabel, ctk.CTkLabel]:
        card = ctk.CTkFrame(parent, fg_color=CARD, border_color=BORDER, border_width=1, corner_radius=12)
        self._kpi_cards.append(card)
        ctk.CTkLabel(card, text=title, font=ctk.CTkFont("Segoe UI", 10, "bold"), text_color=MUTED).pack(
            anchor="w", padx=14, pady=(10, 0)
        )
        main_lbl = ctk.CTkLabel(card, text=main_text, font=ctk.CTkFont("Segoe UI", 16, "bold"), text_color=FG)
        main_lbl.pack(anchor="w", padx=14, pady=(2, 0))
        sub_lbl = ctk.CTkLabel(card, text=sub_text, font=ctk.CTkFont("Segoe UI", 11), text_color=MUTED)
        sub_lbl.pack(anchor="w", padx=14, pady=(0, 10))
        return main_lbl, sub_lbl

    # ── PAGE 2: SHUTDOWN TIMER ───────────────────────────────────
    def _build_timer_page(self) -> None:
        page = ctk.CTkScrollableFrame(self.main_area, fg_color="transparent")
        self.pages["timer"] = page

        ctk.CTkLabel(
            page, text=i18n.t("timer_header", self.lang), font=ctk.CTkFont("Segoe UI", 18, "bold"), text_color=FG
        ).pack(anchor="w", pady=(0, 12))

        # Hero Card
        hero = ctk.CTkFrame(page, fg_color=CARD, border_color=BORDER, border_width=1, corner_radius=14)
        hero.pack(fill="x", pady=(0, 14))
        self.timer_big_lbl = ctk.CTkLabel(
            hero, text="00:00:00", font=ctk.CTkFont("Segoe UI", 38, "bold"), text_color=MUTED
        )
        self.timer_big_lbl.pack(anchor="w", padx=22, pady=(16, 0))
        self.timer_sub_lbl = ctk.CTkLabel(
            hero, text=i18n.t("timer_idle", self.lang), font=ctk.CTkFont("Segoe UI", 12), text_color=MUTED
        )
        self.timer_sub_lbl.pack(anchor="w", padx=22, pady=(2, 10))
        self.timer_progress = ctk.CTkProgressBar(
            hero, height=10, corner_radius=5, fg_color=INPUT_BG, progress_color=AMBER
        )
        self.timer_progress.set(0)
        self.timer_progress.pack(fill="x", padx=22, pady=(0, 18))

        # Config Card
        cfg_box = ctk.CTkFrame(page, fg_color=CARD, border_color=BORDER, border_width=1, corner_radius=14)
        cfg_box.pack(fill="x", pady=(0, 14))

        self.timer_mode_cd_lbl = i18n.t("timer_mode_cd", self.lang)
        self.timer_mode_clk_lbl = i18n.t("timer_mode_clk", self.lang)
        self.timer_input_type = tk.StringVar(value=self.timer_mode_cd_lbl)
        mode_seg = ctk.CTkSegmentedButton(
            cfg_box,
            values=[self.timer_mode_cd_lbl, self.timer_mode_clk_lbl],
            variable=self.timer_input_type,
            command=self._switch_timer_input_mode,
            font=ctk.CTkFont("Segoe UI", 12, "bold"),
            selected_color=ACCENT,
            selected_hover_color=ACCENT_HOVER,
            fg_color=INPUT_BG,
        )
        mode_seg.pack(fill="x", padx=18, pady=(16, 12))

        # Countdown Frame
        self.cd_frame = ctk.CTkFrame(cfg_box, fg_color="transparent")
        self.cd_hours_var = tk.StringVar(value="1")
        self.cd_mins_var = tk.StringVar(value="0")
        ctk.CTkLabel(self.cd_frame, text=i18n.t("timer_hours", self.lang), font=ctk.CTkFont("Segoe UI", 12), text_color=MUTED).pack(side="left")
        ctk.CTkEntry(self.cd_frame, textvariable=self.cd_hours_var, width=56, fg_color=INPUT_BG, border_color=BORDER).pack(
            side="left", padx=(6, 12)
        )
        ctk.CTkLabel(self.cd_frame, text=i18n.t("timer_mins", self.lang), font=ctk.CTkFont("Segoe UI", 12), text_color=MUTED).pack(side="left")
        ctk.CTkEntry(self.cd_frame, textvariable=self.cd_mins_var, width=56, fg_color=INPUT_BG, border_color=BORDER).pack(
            side="left", padx=(6, 16)
        )
        for lbl, h, m in (("15p", 0, 15), ("30p", 0, 30), ("1h", 1, 0), ("2h", 2, 0), ("4h", 4, 0), ("6h", 6, 0)):
            ctk.CTkButton(
                self.cd_frame, text=lbl, width=44, height=28, corner_radius=8,
                fg_color=INPUT_BG, hover_color=BORDER, font=ctk.CTkFont("Segoe UI", 11),
                command=lambda hh=h, mm=m: (self.cd_hours_var.set(str(hh)), self.cd_mins_var.set(str(mm))),
            ).pack(side="left", padx=3)

        # Clock Frame
        self.clk_frame = ctk.CTkFrame(cfg_box, fg_color="transparent")
        self.clk_hours_var = tk.StringVar(value="07")
        self.clk_mins_var = tk.StringVar(value="00")
        ctk.CTkLabel(self.clk_frame, text=i18n.t("timer_at", self.lang), font=ctk.CTkFont("Segoe UI", 12), text_color=MUTED).pack(side="left")
        ctk.CTkEntry(self.clk_frame, textvariable=self.clk_hours_var, width=56, fg_color=INPUT_BG, border_color=BORDER).pack(
            side="left", padx=(8, 4)
        )
        ctk.CTkLabel(self.clk_frame, text=":", font=ctk.CTkFont("Segoe UI", 14, "bold")).pack(side="left", padx=2)
        ctk.CTkEntry(self.clk_frame, textvariable=self.clk_mins_var, width=56, fg_color=INPUT_BG, border_color=BORDER).pack(
            side="left", padx=(4, 16)
        )
        for lbl, hh, mm in (("06:00", "06", "00"), ("07:00", "07", "00"), ("08:00", "08", "00"), ("23:00", "23", "00")):
            ctk.CTkButton(
                self.clk_frame, text=lbl, width=54, height=28, corner_radius=8,
                fg_color=INPUT_BG, hover_color=BORDER, font=ctk.CTkFont("Segoe UI", 11),
                command=lambda h=hh, m=mm: (self.clk_hours_var.set(h), self.clk_mins_var.set(m)),
            ).pack(side="left", padx=3)

        self.cd_frame.pack(fill="x", padx=18, pady=(0, 14))

        # Action Mode Segmented Button
        ctk.CTkLabel(cfg_box, text=i18n.t("timer_action_lbl", self.lang), font=ctk.CTkFont("Segoe UI", 12, "bold"), text_color=MUTED).pack(
            anchor="w", padx=18, pady=(0, 6)
        )
        self.act_shutdown_lbl = i18n.t("act_shutdown", self.lang)
        self.act_restart_lbl = i18n.t("act_restart", self.lang)
        self.act_apps_lbl = i18n.t("act_apps", self.lang)
        self.timer_action_label = tk.StringVar(value=self.act_shutdown_lbl)
        ctk.CTkSegmentedButton(
            cfg_box,
            values=[self.act_shutdown_lbl, self.act_restart_lbl, self.act_apps_lbl],
            variable=self.timer_action_label,
            font=ctk.CTkFont("Segoe UI", 12, "bold"),
            selected_color=AMBER,
            selected_hover_color=AMBER_HOVER,
            text_color=FG,
            fg_color=INPUT_BG,
        ).pack(fill="x", padx=18, pady=(0, 16))

        # Bottom Buttons
        act = ctk.CTkFrame(page, fg_color="transparent")
        act.pack(fill="x")
        ctk.CTkButton(
            act, text=i18n.t("btn_start_timer", self.lang), command=self._set_shutdown_timer_from_ui,
            height=40, corner_radius=10, font=ctk.CTkFont("Segoe UI", 13, "bold"),
            fg_color=AMBER, hover_color=AMBER_HOVER, text_color="#451a03",
        ).pack(side="left")
        ctk.CTkButton(
            act, text=i18n.t("btn_cancel_timer", self.lang), command=self.cancel_shutdown_timer,
            height=40, corner_radius=10, font=ctk.CTkFont("Segoe UI", 13),
            fg_color=INPUT_BG, hover_color=BORDER,
        ).pack(side="left", padx=10)
        self.notify_timer_discord_var = tk.BooleanVar(value=True)
        ctk.CTkSwitch(
            act, text=i18n.t("sw_notify_discord", self.lang), variable=self.notify_timer_discord_var,
            font=ctk.CTkFont("Segoe UI", 12), text_color=MUTED, progress_color=ACCENT,
        ).pack(side="right")

    def _switch_timer_input_mode(self, choice: str) -> None:
        if choice == self.timer_mode_clk_lbl:
            self.cd_frame.pack_forget()
            self.clk_frame.pack(fill="x", padx=18, pady=(0, 14), before=self.cd_frame.master.winfo_children()[-2])
        else:
            self.clk_frame.pack_forget()
            self.cd_frame.pack(fill="x", padx=18, pady=(0, 14), before=self.cd_frame.master.winfo_children()[-2])

    # ── PAGE 3: SETTINGS & PROFILES ──────────────────────────────
    def _build_settings_page(self) -> None:
        page = ctk.CTkScrollableFrame(self.main_area, fg_color="transparent")
        self.pages["settings"] = page

        # Profile Card
        p_card = ctk.CTkFrame(page, fg_color=CARD, border_color=BORDER, border_width=1, corner_radius=12)
        p_card.pack(fill="x", pady=(0, 12))
        p_in = ctk.CTkFrame(p_card, fg_color="transparent")
        p_in.pack(fill="x", padx=14, pady=12)
        ctk.CTkLabel(p_in, text=i18n.t("profile_lbl", self.lang), font=ctk.CTkFont("Segoe UI", 12, "bold")).pack(side="left")
        self.profile_var = tk.StringVar(value="Anime Adventures")
        self.profile_combo = ctk.CTkComboBox(
            p_in, variable=self.profile_var, values=["Anime Adventures"], width=210,
            fg_color=INPUT_BG, border_color=BORDER, button_color=ACCENT, command=self._on_profile_selected,
        )
        self.profile_combo.pack(side="left", padx=10)
        ctk.CTkButton(
            p_in, text=i18n.t("btn_save_profile", self.lang), width=115, height=30, corner_radius=8,
            fg_color=ACCENT, hover_color=ACCENT_HOVER, command=self._save_as_profile,
        ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            p_in, text=i18n.t("btn_del_profile", self.lang), width=76, height=30, corner_radius=8,
            fg_color=INPUT_BG, hover_color=BORDER, command=self._delete_profile,
        ).pack(side="left")

        # Roblox Standalone Version Downloader Card
        upd_card = ctk.CTkFrame(page, fg_color=CARD, border_color=BORDER, border_width=1, corner_radius=12)
        upd_card.pack(fill="x", pady=(0, 12))
        u_top = ctk.CTkFrame(upd_card, fg_color="transparent")
        u_top.pack(fill="x", padx=14, pady=(10, 6))
        ctk.CTkLabel(u_top, text=i18n.t("dl_title", self.lang), font=ctk.CTkFont("Segoe UI", 12, "bold")).pack(
            side="left"
        )
        self.local_ver_lbl = ctk.CTkLabel(
            u_top, text=i18n.t("dl_local_ver", self.lang, ver="—"), font=ctk.CTkFont("Segoe UI", 11), text_color=MUTED
        )
        self.local_ver_lbl.pack(side="right")

        u_row = ctk.CTkFrame(upd_card, fg_color="transparent")
        u_row.pack(fill="x", padx=14, pady=(0, 8))
        self.ver_choice_var = tk.StringVar(value="...")
        self.ver_combo = ctk.CTkComboBox(
            u_row, variable=self.ver_choice_var, values=[], width=200,
            fg_color=INPUT_BG, border_color=BORDER, button_color=ACCENT,
        )
        self.ver_combo.pack(side="left", fill="x", expand=True, padx=(0, 8))

        ctk.CTkButton(
            u_row, text="🔄", width=36, height=30, corner_radius=8,
            fg_color=INPUT_BG, hover_color=BORDER, command=self._refresh_roblox_versions,
        ).pack(side="left", padx=(0, 8))

        self.dl_ver_btn = ctk.CTkButton(
            u_row, text=i18n.t("dl_btn", self.lang), height=30, corner_radius=8,
            fg_color=GREEN, hover_color=GREEN_HOVER, text_color="#052e16",
            font=ctk.CTkFont("Segoe UI", 12, "bold"), command=self._start_roblox_download,
        )
        self.dl_ver_btn.pack(side="left")

        opt_row = ctk.CTkFrame(upd_card, fg_color="transparent")
        opt_row.pack(fill="x", padx=14, pady=(0, 6))
        self.clean_old_ver_var = tk.BooleanVar(value=True)
        ctk.CTkSwitch(
            opt_row, text=i18n.t("dl_clean_old", self.lang),
            variable=self.clean_old_ver_var, font=ctk.CTkFont("Segoe UI", 11), text_color=MUTED, progress_color=ACCENT,
        ).pack(side="left")
        self.rm_rbx_btn = ctk.CTkButton(
            opt_row,
            text=i18n.t("dl_remove_btn", self.lang),
            height=28,
            corner_radius=8,
            font=ctk.CTkFont("Segoe UI", 11, "bold"),
            fg_color="#7f1d1d",
            hover_color="#991b1b",
            text_color="#fecaca",
            command=self._open_remove_roblox_dialog,
        )
        self.rm_rbx_btn.pack(side="right")

        self.dl_status_lbl = ctk.CTkLabel(
            upd_card, text=i18n.t("dl_hint", self.lang),
            font=ctk.CTkFont("Segoe UI", 11), text_color=MUTED
        )
        self.dl_status_lbl.pack(anchor="w", padx=14, pady=(0, 4))
        self.dl_progress = ctk.CTkProgressBar(
            upd_card, height=8, corner_radius=4, fg_color=INPUT_BG, progress_color=GREEN
        )
        self.dl_progress.set(0)
        self.dl_progress.pack(fill="x", padx=14, pady=(0, 12))
        self._ver_entries: dict[str, str] = {}

        # Paths & Coordinates Card
        self.roblox_path_var = tk.StringVar()
        self.app_path_var = tk.StringVar()
        self.roblox_startup_var = tk.StringVar()
        self.wait_game_var = tk.StringVar()
        self.wait_attach_var = tk.StringVar()
        self.interval_var = tk.StringVar()
        self.hang_checks_var = tk.StringVar()
        self.update_interval_var = tk.StringVar()
        self.report_mins_var = tk.StringVar()
        self.freeze_mins_var = tk.StringVar()
        self.anti_afk_var = tk.StringVar()
        self.game_xy_var = tk.StringVar()
        self.play_xy_var = tk.StringVar()
        self.attach_title_var = tk.StringVar()
        self.attach_right_var = tk.StringVar()
        self.attach_top_var = tk.StringVar()

        path_card = ctk.CTkFrame(page, fg_color=CARD, border_color=BORDER, border_width=1, corner_radius=12)
        path_card.pack(fill="x", pady=(0, 12))
        path_card.grid_columnconfigure(1, weight=1)

        self._add_path_row(path_card, 0, "Roblox (File / Thư mục):", self.roblox_path_var, allow_folder=True)
        self._add_path_row(path_card, 1, "Tool riêng (.exe):", self.app_path_var)

        coord_row = ctk.CTkFrame(path_card, fg_color="transparent")
        coord_row.grid(row=2, column=0, columnspan=3, sticky="ew", padx=14, pady=(6, 6))
        for label, var in (("Chọn game (x,y):", self.game_xy_var), ("Nút Play (x,y):", self.play_xy_var)):
            ctk.CTkLabel(coord_row, text=label, font=ctk.CTkFont("Segoe UI", 12), text_color=MUTED).pack(side="left")
            ctk.CTkEntry(coord_row, textvariable=var, width=100, fg_color=INPUT_BG, border_color=BORDER).pack(
                side="left", padx=(6, 4)
            )
            ctk.CTkButton(
                coord_row, text="🎯 Chọn", width=70, height=28, corner_radius=8,
                fg_color=INPUT_BG, hover_color=BORDER,
                command=lambda v=var, lbl=label: self._pick_coordinate(v, lbl),
            ).pack(side="left", padx=(0, 18))

        attach_row = ctk.CTkFrame(path_card, fg_color="transparent")
        attach_row.grid(row=3, column=0, columnspan=3, sticky="ew", padx=14, pady=(2, 12))
        ctk.CTkLabel(attach_row, text="Tên cửa sổ Inject:", font=ctk.CTkFont("Segoe UI", 12), text_color=MUTED).pack(side="left")
        ctk.CTkEntry(
            attach_row,
            textvariable=self.attach_title_var,
            placeholder_text="Để trống = tự nhận",
            width=140,
            fg_color=INPUT_BG,
            border_color=BORDER,
        ).pack(side="left", padx=(6, 12))
        ctk.CTkLabel(attach_row, text="Cách phải:", font=ctk.CTkFont("Segoe UI", 11), text_color=MUTED).pack(side="left")
        ctk.CTkEntry(attach_row, textvariable=self.attach_right_var, width=48, fg_color=INPUT_BG, border_color=BORDER).pack(
            side="left", padx=(4, 10)
        )
        ctk.CTkLabel(attach_row, text="Cách trên:", font=ctk.CTkFont("Segoe UI", 11), text_color=MUTED).pack(side="left")
        ctk.CTkEntry(attach_row, textvariable=self.attach_top_var, width=48, fg_color=INPUT_BG, border_color=BORDER).pack(
            side="left", padx=(4, 0)
        )

        # Timings Card (responsive 3-col or 2-col grid)
        t_card = ctk.CTkFrame(page, fg_color=CARD, border_color=BORDER, border_width=1, corner_radius=12)
        t_card.pack(fill="x", pady=(0, 12))
        self.t_grid = ctk.CTkFrame(t_card, fg_color="transparent")
        self.t_grid.pack(fill="x", padx=14, pady=12)
        for label, var in (
            ("Đợi mở Roblox (s):", self.roblox_startup_var),
            ("Đợi vào game (s):", self.wait_game_var),
            ("Đợi Attach tool (s):", self.wait_attach_var),
            ("Chu kỳ quét (s):", self.interval_var),
            ("Ngưỡng đơ (lần):", self.hang_checks_var),
            ("Check Update (s):", self.update_interval_var),
            ("Báo cáo định kỳ (p):", self.report_mins_var),
            ("Kẹt khung hình (p):", self.freeze_mins_var),
            (i18n.t("lbl_anti_afk", self.lang), self.anti_afk_var),
        ):
            cell = ctk.CTkFrame(self.t_grid, fg_color="transparent")
            ctk.CTkLabel(cell, text=label, width=122, anchor="w", font=ctk.CTkFont("Segoe UI", 11), text_color=MUTED).pack(side="left")
            ctk.CTkEntry(cell, textvariable=var, width=54, fg_color=INPUT_BG, border_color=BORDER).pack(side="left")
            self._timing_cells.append(cell)

        # Switches Card (responsive 2-col or 1-col grid)
        sw_card = ctk.CTkFrame(page, fg_color=CARD, border_color=BORDER, border_width=1, corner_radius=12)
        sw_card.pack(fill="x", pady=(0, 12))
        self.sw_grid = ctk.CTkFrame(sw_card, fg_color="transparent")
        self.sw_grid.pack(fill="x", padx=16, pady=12)

        self.roblox_only_var = tk.BooleanVar()
        self.close_vn_var = tk.BooleanVar()
        self.auto_attach_var = tk.BooleanVar()
        self.check_log_var = tk.BooleanVar()
        self.check_update_var = tk.BooleanVar()
        self.wait_network_var = tk.BooleanVar()
        self.webhook_img_var = tk.BooleanVar()
        self.auto_start_var = tk.BooleanVar()
        self.start_minimized_var = tk.BooleanVar()
        self.win_startup_var = tk.BooleanVar()
        self.auto_detect_errors_var = tk.BooleanVar(value=True)
        self.auto_send_relay_var = tk.BooleanVar(value=False)

        switches = [
            (i18n.t("sw_roblox_only", self.lang), self.roblox_only_var, None),
            ("Tự đóng popup Roblox VN", self.close_vn_var, None),
            ("Tự bấm Attach", self.auto_attach_var, self._on_auto_attach_toggle),
            ("Quét log mất kết nối", self.check_log_var, None),
            ("Tự tắt khi Roblox Update", self.check_update_var, None),
            ("Chờ có mạng trước khi Rejoin", self.wait_network_var, None),
            ("Gửi kèm ảnh lỗi qua Webhook", self.webhook_img_var, None),
            ("Tự chạy giám sát khi mở app", self.auto_start_var, self._on_auto_start_toggle),
            ("Khởi động ẩn xuống Khay hệ thống", self.start_minimized_var, self._on_start_minimized_toggle),
            ("Tự khởi động cùng Windows", self.win_startup_var, self._on_win_startup_toggle),
            (i18n.t("sw_auto_detect_errors", self.lang), self.auto_detect_errors_var, None),
            (i18n.t("sw_auto_send_relay", self.lang), self.auto_send_relay_var, None),
        ]
        for text, var, cmd in switches:
            sw = ctk.CTkSwitch(
                self.sw_grid, text=text, variable=var, font=ctk.CTkFont("Segoe UI", 12),
                progress_color=ACCENT, command=cmd,
            )
            self._switch_widgets.append(sw)

        ctk.CTkButton(
            page, text=i18n.t("btn_save_all", self.lang), command=self._save_ui_to_cfg,
            height=40, corner_radius=10, font=ctk.CTkFont("Segoe UI", 13, "bold"),
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
        ).pack(anchor="w", pady=(2, 8))

    # ── PAGE 4: DISCORD REMOTE ───────────────────────────────────
    def _build_discord_page(self) -> None:
        page = ctk.CTkScrollableFrame(self.main_area, fg_color="transparent")
        self.pages["discord"] = page

        ctk.CTkLabel(
            page, text=i18n.t("discord_header", self.lang), font=ctk.CTkFont("Segoe UI", 18, "bold"), text_color=FG
        ).pack(anchor="w", pady=(0, 12))

        card = ctk.CTkFrame(page, fg_color=CARD, border_color=BORDER, border_width=1, corner_radius=14)
        card.pack(fill="x", pady=(0, 14))
        card.grid_columnconfigure(1, weight=1)

        self.webhook_var = tk.StringVar()
        self.bot_token_var = tk.StringVar()
        self.gemini_key_var = tk.StringVar()
        self.channel_id_var = tk.StringVar()
        self.owner_id_var = tk.StringVar()
        self._token_visible = False
        self._gemini_key_visible = False

        ctk.CTkLabel(card, text="Discord Webhook:", font=ctk.CTkFont("Segoe UI", 12), text_color=MUTED).grid(
            row=0, column=0, sticky="w", padx=(16, 8), pady=(14, 6)
        )
        ctk.CTkEntry(card, textvariable=self.webhook_var, fg_color=INPUT_BG, border_color=BORDER).grid(
            row=0, column=1, sticky="ew", padx=6, pady=(14, 6)
        )
        ctk.CTkButton(
            card, text="🔔 Test", width=76, height=30, corner_radius=8,
            fg_color=INPUT_BG, hover_color=BORDER, command=self._test_webhook,
        ).grid(row=0, column=2, padx=(6, 16), pady=(14, 6))

        ctk.CTkLabel(card, text="Bot Token:", font=ctk.CTkFont("Segoe UI", 12), text_color=MUTED).grid(
            row=1, column=0, sticky="w", padx=(16, 8), pady=6
        )
        self.token_entry = ctk.CTkEntry(card, textvariable=self.bot_token_var, show="*", fg_color=INPUT_BG, border_color=BORDER)
        self.token_entry.grid(row=1, column=1, sticky="ew", padx=6, pady=6)
        ctk.CTkButton(
            card, text="👁", width=76, height=30, corner_radius=8,
            fg_color=INPUT_BG, hover_color=BORDER, command=self._toggle_token_visibility,
        ).grid(row=1, column=2, padx=(6, 16), pady=6)

        ctk.CTkLabel(card, text="Gemini API Key:", font=ctk.CTkFont("Segoe UI", 12), text_color=MUTED).grid(
            row=2, column=0, sticky="w", padx=(16, 8), pady=6
        )
        self.gemini_entry = ctk.CTkEntry(card, textvariable=self.gemini_key_var, show="*", fg_color=INPUT_BG, border_color=BORDER)
        self.gemini_entry.grid(row=2, column=1, sticky="ew", padx=6, pady=6)
        ctk.CTkButton(
            card, text="👁", width=76, height=30, corner_radius=8,
            fg_color=INPUT_BG, hover_color=BORDER, command=self._toggle_gemini_visibility,
        ).grid(row=2, column=2, padx=(6, 16), pady=6)

        id_row = ctk.CTkFrame(card, fg_color="transparent")
        id_row.grid(row=3, column=0, columnspan=3, sticky="ew", padx=16, pady=(6, 14))
        id_row.grid_columnconfigure(1, weight=1)
        id_row.grid_columnconfigure(3, weight=1)
        ctk.CTkLabel(id_row, text="Channel ID:", font=ctk.CTkFont("Segoe UI", 12), text_color=MUTED).grid(
            row=0, column=0, sticky="w"
        )
        ctk.CTkEntry(id_row, textvariable=self.channel_id_var, fg_color=INPUT_BG, border_color=BORDER).grid(
            row=0, column=1, sticky="ew", padx=(8, 16)
        )
        ctk.CTkLabel(id_row, text="User ID (Chủ PC):", font=ctk.CTkFont("Segoe UI", 12), text_color=MUTED).grid(
            row=0, column=2, sticky="w"
        )
        ctk.CTkEntry(id_row, textvariable=self.owner_id_var, fg_color=INPUT_BG, border_color=BORDER).grid(
            row=0, column=3, sticky="ew", padx=(8, 0)
        )

        act = ctk.CTkFrame(page, fg_color="transparent")
        act.pack(fill="x", pady=(0, 14))
        self.bot_btn = ctk.CTkButton(
            act, text=i18n.t("btn_bot_on", self.lang), command=self._toggle_bot,
            height=38, corner_radius=10, font=ctk.CTkFont("Segoe UI", 13, "bold"),
            fg_color=GREEN, hover_color=GREEN_HOVER, text_color="#052e16",
        )
        self.bot_btn.pack(side="left")
        ctk.CTkButton(
            act, text=i18n.t("btn_resend_panel", self.lang), command=self._resend_panel,
            height=38, corner_radius=10, font=ctk.CTkFont("Segoe UI", 12),
            fg_color=INPUT_BG, hover_color=BORDER,
        ).pack(side="left", padx=10)
        ctk.CTkButton(
            act, text=i18n.t("btn_save_cfg", self.lang), command=self._save_ui_to_cfg,
            height=38, corner_radius=10, font=ctk.CTkFont("Segoe UI", 12, "bold"),
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
        ).pack(side="left")

        guide_card = ctk.CTkFrame(page, fg_color=CARD, border_color=BORDER, border_width=1, corner_radius=14)
        guide_card.pack(fill="x")
        guide = (
            "Tính năng điều khiển từ xa trên Discord:\n"
            "• /chat <yêu cầu>: Trả lời & nhìn ảnh bấm nút siêu nhanh (~2s) qua Gemini API (dán Gemini API Key ở trên).\n"
            "• /agent <yêu cầu>: Chạy Antigravity CLI (gemini-4-neon-low, không nghĩ sâu) để đọc log / sửa code trên PC.\n"
            "• Lệnh nhanh: /panel • /click x y • /scroll len/xuong • /key <phím> • /roblox_only • /anti_afk."
        )
        self.guide_lbl = ctk.CTkLabel(
            guide_card, text=guide, justify="left", anchor="w", wraplength=560,
            font=ctk.CTkFont("Segoe UI", 12), text_color=MUTED,
        )
        self.guide_lbl.pack(fill="x", padx=16, pady=14)

    # ── RESPONSIVE LAYOUT ENGINE ─────────────────────────────────
    @staticmethod
    def _calc_initial_geometry(screen_w: int, screen_h: int) -> tuple[int, int, int, int, int, int]:
        """Compute centered initial (w, h, x, y, min_w, min_h) adapted to display resolution/DPI."""
        sw = max(640, int(screen_w or 1280))
        sh = max(480, int(screen_h or 720))
        init_w = min(1020, max(760, int(sw * 0.72)))
        init_h = min(690, max(540, int(sh * 0.78)))
        init_w = min(init_w, max(640, sw - 40))
        init_h = min(init_h, max(460, sh - 60))
        pos_x = max(0, (sw - init_w) // 2)
        pos_y = max(0, (sh - init_h) // 2)
        min_w = min(660, max(520, sw - 60))
        min_h = min(460, max(380, sh - 80))
        return init_w, init_h, pos_x, pos_y, min_w, min_h

    @staticmethod
    def _responsive_columns(window_width: int) -> tuple[int, int, int]:
        """Return (kpi_cols, timing_cols, switch_cols) for a given window width."""
        if window_width >= 900:
            return (4, 3, 2)
        if window_width >= 760:
            return (2, 2, 2)
        return (2, 2, 1)

    def _on_root_configure(self, event=None) -> None:
        if event is not None and event.widget is not self.root:
            return
        if self._resize_after_id is not None:
            try:
                self.root.after_cancel(self._resize_after_id)
            except Exception:
                pass
        self._resize_after_id = self.root.after(60, self._apply_responsive_layout)

    def _apply_responsive_layout(self) -> None:
        self._resize_after_id = None
        try:
            w = int(self.root.winfo_width())
        except Exception:
            return
        if w < 200:
            return

        cols = self._responsive_columns(w)
        if self._layout_state != cols:
            self._layout_state = cols
            kpi_cols, timing_cols, switch_cols = cols

            # Adjust outer padding for compact vs wide windows
            pad_x, pad_y = (10, 10) if w < 780 else (18, 16)
            self.main_area.grid_configure(padx=pad_x, pady=pad_y)

            # Re-grid KPI cards (4x1 on wide, 2x2 on narrow/medium)
            for c in range(4):
                self.kpi_row.grid_columnconfigure(c, weight=(1 if c < kpi_cols else 0), uniform=("kpi" if c < kpi_cols else ""))
            for idx, card in enumerate(self._kpi_cards):
                r, c = divmod(idx, kpi_cols)
                px = (0, 8) if c < kpi_cols - 1 else (0, 0)
                py = (0, 8) if (kpi_cols == 2 and r == 0) else (0, 0)
                card.grid(row=r, column=c, sticky="ew", padx=px, pady=py)

            # Re-grid Settings timing inputs (3 cols or 2 cols)
            for idx, cell in enumerate(self._timing_cells):
                r, c = divmod(idx, timing_cols)
                cell.grid(row=r, column=c, sticky="w", padx=(0, 16), pady=4)

            # Re-grid Settings switches (2 cols or 1 col)
            for idx, sw in enumerate(self._switch_widgets):
                r, c = divmod(idx, switch_cols)
                sw.grid(row=r, column=c, sticky="w", padx=(0, 24), pady=5)

        # Update dynamic label wrap lengths on every resize
        try:
            self.guide_lbl.configure(wraplength=max(260, w - 310))
            self.update_banner_lbl.configure(wraplength=max(180, w - 500))
            self.crash_banner_lbl.configure(wraplength=max(180, w - 470))
        except Exception:
            pass

    # ── HELPERS ──────────────────────────────────────────────────
    def _add_path_row(
        self, parent: ctk.CTkFrame, row: int, label: str, var: tk.StringVar, allow_folder: bool = False
    ) -> None:
        pad_y = (12, 5) if row == 0 else (5, 5)
        ctk.CTkLabel(parent, text=label, font=ctk.CTkFont("Segoe UI", 12), text_color=MUTED).grid(
            row=row, column=0, sticky="w", padx=(14, 8), pady=pad_y
        )
        ctk.CTkEntry(parent, textvariable=var, fg_color=INPUT_BG, border_color=BORDER).grid(
            row=row, column=1, sticky="ew", padx=6, pady=pad_y
        )
        btn_box = ctk.CTkFrame(parent, fg_color="transparent")
        btn_box.grid(row=row, column=2, padx=(6, 14), pady=pad_y)
        if allow_folder:
            ctk.CTkButton(
                btn_box, text="📁 Thư mục", width=86, height=28, corner_radius=8,
                fg_color=ACCENT, hover_color=ACCENT_HOVER, text_color="#ffffff",
                command=lambda v=var: self._browse_roblox_folder(v),
            ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            btn_box, text="📄 File" if allow_folder else "Chọn...", width=66 if allow_folder else 74,
            height=28, corner_radius=8, fg_color=INPUT_BG, hover_color=BORDER,
            command=lambda v=var: self._browse_file(v),
        ).pack(side="left")

    def _browse_file(self, var: tk.StringVar) -> None:
        path = filedialog.askopenfilename(
            filetypes=[("Executable / App / Script", "*.exe;*.py;*.bat;*.sh;*.ahk;*.app"), ("All files", "*.*")]
        )
        if path:
            var.set(path.replace("/", "\\") if watchdog.IS_WINDOWS else path)
            if var is self.roblox_path_var:
                self._refresh_roblox_versions()

    def _browse_roblox_folder(self, var: tk.StringVar) -> None:
        folder = filedialog.askdirectory(
            mustexist=False,
            title="Chọn hoặc tạo thư mục cài đặt Roblox mới",
        )
        if not folder:
            return
        _dir, exe_p = roblox_updater.resolve_roblox_target_dir(folder)
        exe_str = str(exe_p).replace("/", "\\") if watchdog.IS_WINDOWS else str(exe_p)
        var.set(exe_str)
        if var is self.roblox_path_var:
            self._refresh_roblox_versions()

    def _toggle_token_visibility(self) -> None:
        self._token_visible = not self._token_visible
        self.token_entry.configure(show="" if self._token_visible else "*")

    def _toggle_gemini_visibility(self) -> None:
        self._gemini_key_visible = not self._gemini_key_visible
        self.gemini_entry.configure(show="" if self._gemini_key_visible else "*")

    def _copy_logs(self) -> None:
        content = self.log_box.get("1.0", "end-1c")
        self.root.clipboard_clear()
        self.root.clipboard_append(content)
        logging.getLogger("watchdog").info("Đã copy toàn bộ nhật ký vào Clipboard.")

    def _pick_coordinate(self, var: tk.StringVar, label: str) -> None:
        self.root.iconify()
        overlay = tk.Toplevel(self.root)
        overlay.attributes("-fullscreen", True)
        overlay.attributes("-topmost", True)
        try:
            overlay.attributes("-alpha", 0.25)
        except Exception:
            pass
        overlay.configure(bg="#000000", cursor="crosshair")

        tk.Label(
            overlay,
            text=f"Click vào vị trí cho '{label.rstrip(':')}'  —  Nhấn ESC để hủy",
            font=("Segoe UI", 13, "bold"),
            bg="#18181b",
            fg=GREEN,
            padx=16,
            pady=8,
        ).place(relx=0.5, y=28, anchor="n")

        def on_click(event=None):
            pos = watchdog.get_cursor_pos()
            if pos is not None:
                px, py = pos
            elif event is not None:
                px, py = int(event.x_root), int(event.y_root)
            else:
                px, py = 0, 0
            var.set(f"{px}, {py}")
            overlay.destroy()
            self.root.deiconify()
            logging.getLogger("watchdog").info(f"Đã lấy tọa độ {label.rstrip(':')}: ({px}, {py})")

        def on_cancel(_event=None):
            overlay.destroy()
            self.root.deiconify()

        overlay.bind("<Button-1>", on_click)
        overlay.bind("<Escape>", on_cancel)
        overlay.focus_force()

    # ── CONFIG & PROFILES ────────────────────────────────────────
    def _load_cfg_to_ui(self) -> None:
        cfg = watchdog.load_config()
        self.roblox_path_var.set(cfg.get("roblox_exe_path", ""))
        self.app_path_var.set(cfg.get("my_app_path", ""))
        self.roblox_startup_var.set(str(cfg.get("roblox_startup_wait_sec", 8)))
        self.wait_game_var.set(str(cfg.get("wait_after_roblox_sec", 18)))
        self.wait_attach_var.set(str(cfg.get("wait_after_app_launch_sec", 5)))
        self.interval_var.set(str(cfg.get("check_interval_sec", 5)))
        self.hang_checks_var.set(str(cfg.get("hang_threshold_checks", 3)))
        self.update_interval_var.set(str(cfg.get("update_check_interval_sec", 60)))
        self.report_mins_var.set(str(cfg.get("periodic_report_mins", 60)))
        self.freeze_mins_var.set(str(cfg.get("freeze_detect_mins", 10)))
        self.anti_afk_var.set(str(cfg.get("anti_afk_mins", 0)))
        clicks = cfg.get("roblox_join_clicks") or []
        if len(clicks) >= 1:
            self.game_xy_var.set(f"{clicks[0].get('x', 192)}, {clicks[0].get('y', 945)}")
        if len(clicks) >= 2:
            self.play_xy_var.set(f"{clicks[1].get('x', 905)}, {clicks[1].get('y', 268)}")
        raw_att_title = (cfg.get("attach_window_title") or "").strip()
        self.attach_title_var.set("" if raw_att_title.lower() == "companionapp" else raw_att_title)
        self.attach_right_var.set(str(cfg.get("attach_offset_from_right", 48)))
        self.attach_top_var.set(str(cfg.get("attach_offset_from_top", 56)))
        self.roblox_only_var.set(bool(cfg.get("roblox_only_mode", False)))
        self.close_vn_var.set(bool(cfg.get("close_vn_popup", True)))
        self.auto_attach_var.set(bool(cfg.get("auto_click_attach", True)))
        self.check_log_var.set(bool(cfg.get("check_roblox_disconnect_log", True)))
        self.check_update_var.set(bool(cfg.get("check_roblox_update", True)))
        self.wait_network_var.set(bool(cfg.get("wait_for_network", True)))
        self.webhook_img_var.set(bool(cfg.get("webhook_attach_error_image", True)))
        self.auto_start_var.set(bool(cfg.get("auto_start_watchdog", False)))
        self.start_minimized_var.set(bool(cfg.get("start_minimized", False)))
        self.win_startup_var.set(self._is_win_startup_enabled())
        self.auto_detect_errors_var.set(bool(cfg.get("auto_detect_errors", True)))
        self.auto_send_relay_var.set(bool(cfg.get("auto_send_crash_relay", False)))
        self.webhook_var.set(cfg.get("discord_webhook_url", ""))
        self.bot_token_var.set(cfg.get("discord_bot_token", ""))
        self.gemini_key_var.set(cfg.get("gemini_api_key", ""))
        self.channel_id_var.set(str(cfg.get("discord_channel_id", "")))
        self.owner_id_var.set(str(cfg.get("discord_owner_id", "")))
        self._refresh_profile_list(cfg)
        self.root.after(300, self._refresh_roblox_versions)

    def _refresh_roblox_versions(self) -> None:
        local_v = watchdog.get_exe_file_version(self.roblox_path_var.get().strip()) or "Chưa tìm thấy"
        self.local_ver_lbl.configure(text=f"Bản trên máy: {local_v}")

        def _fetch():
            versions = roblox_updater.get_known_versions(fetch_live=True)
            labels: list[str] = []
            mapping: dict[str, str] = {}
            for idx, item in enumerate(versions):
                ver = item.get("version", "?")
                up = item.get("upload", "")
                tag = " (Mới nhất)" if idx == 0 else ""
                lbl = f"{ver}{tag}  —  {up}"
                labels.append(lbl)
                mapping[lbl] = up

            def _apply():
                self._ver_entries = mapping
                if labels:
                    self.ver_combo.configure(values=labels)
                    self.ver_choice_var.set(labels[0])

            self.root.after(0, _apply)

        threading.Thread(target=_fetch, daemon=True).start()

    def _start_roblox_download(self) -> None:
        choice = self.ver_choice_var.get()
        upload = self._ver_entries.get(choice)
        if not upload:
            messagebox.showwarning("Chưa chọn phiên bản", "Hãy bấm nút 🔄 để tải danh sách phiên bản trước.")
            return
        exe_path_str = self.roblox_path_var.get().strip()
        if not exe_path_str or "Path\\To\\" in exe_path_str or "Path/To/" in exe_path_str:
            chosen_dir = filedialog.askdirectory(
                mustexist=False,
                title="Chọn hoặc tạo thư mục mới để tải Roblox vào",
            )
            if not chosen_dir:
                return
            exe_path_str = chosen_dir

        target_dir, expected_exe = roblox_updater.resolve_roblox_target_dir(exe_path_str)
        clean_exe_str = str(expected_exe).replace("/", "\\") if watchdog.IS_WINDOWS else str(expected_exe)
        self.roblox_path_var.set(clean_exe_str)

        if not messagebox.askyesno(
            "Xác nhận tải Roblox",
            f"Tải & giải nén bản chính chủ:\n{choice}\nvào thư mục:\n{target_dir}?\n\n(Roblox đang mở sẽ tự tắt để tránh lỗi ghi file)",
        ):
            return

        self.dl_ver_btn.configure(state="disabled", text="⏳ Đang tải...")
        self.dl_progress.set(0)

        clean_old = self.clean_old_ver_var.get()

        def _worker():
            try:
                roblox_updater.download_and_install_version(
                    upload,
                    target_dir,
                    on_progress=lambda r, t: self.root.after(
                        0, lambda: (self.dl_progress.set(r), self.dl_status_lbl.configure(text=t, text_color=FG))
                    ),
                    clean_old_files=clean_old,
                )
                self.root.after(0, lambda: (self._refresh_roblox_versions(), self._save_ui_to_cfg()))
            except Exception as exc:
                err_msg = f"❌ Lỗi tải Roblox: {exc}"
                logging.getLogger("watchdog").error(err_msg)
                self.root.after(0, lambda: self.dl_status_lbl.configure(text=err_msg, text_color=RED))
            finally:
                self.root.after(0, lambda: self.dl_ver_btn.configure(state="normal", text="⬇️ Tải & Cài bản này"))

        threading.Thread(target=_worker, daemon=True).start()

    def _open_remove_roblox_dialog(self) -> None:
        dlg = ctk.CTkToplevel(self.root)
        dlg.title(i18n.t("rm_rbx_title", self.lang))
        dlg.geometry("540x380")
        dlg.minsize(440, 300)
        dlg.configure(fg_color=BG)
        dlg.transient(self.root)
        dlg.grab_set()

        ctk.CTkLabel(
            dlg, text=i18n.t("rm_rbx_title", self.lang), font=ctk.CTkFont("Segoe UI", 15, "bold"), text_color=FG
        ).pack(anchor="w", padx=18, pady=(14, 4))

        info_lbl = ctk.CTkLabel(
            dlg, text=i18n.t("rm_rbx_scanning", self.lang), font=ctk.CTkFont("Segoe UI", 11), text_color=AMBER
        )
        info_lbl.pack(anchor="w", padx=18, pady=(0, 8))

        list_frame = ctk.CTkScrollableFrame(dlg, fg_color=CARD, border_color=BORDER, border_width=1, corner_radius=10)
        list_frame.pack(fill="both", expand=True, padx=18, pady=(0, 10))

        entries: list[tuple[Path, tk.BooleanVar]] = []

        def _render_list(dirs: list[Path]) -> None:
            for child in list_frame.winfo_children():
                child.destroy()
            entries.clear()
            if not dirs:
                info_lbl.configure(text=i18n.t("rm_rbx_none", self.lang), text_color=MUTED)
                return
            info_lbl.configure(
                text=f"Tìm thấy {len(dirs)} thư mục Roblox trên máy (tắt Roblox trước khi xóa):",
                text_color=MUTED,
            )
            for p in dirs:
                ver_txt = ""
                exe_cand = p / "RobloxPlayerBeta.exe"
                if exe_cand.exists():
                    v = watchdog.get_exe_file_version(str(exe_cand))
                    if v:
                        ver_txt = f"  (v{v})"
                var = tk.BooleanVar(value=True)
                ctk.CTkCheckBox(
                    list_frame,
                    text=f"{p}{ver_txt}",
                    variable=var,
                    font=ctk.CTkFont("Segoe UI", 11),
                    text_color=FG,
                    fg_color=RED,
                    hover_color=RED_HOVER,
                ).pack(anchor="w", padx=10, pady=5)
                entries.append((p, var))

        discovered: list[Path] = []

        def _scan():
            found = roblox_updater.find_installed_roblox_dirs(self.roblox_path_var.get().strip())
            discovered.extend(found)
            self.root.after(0, _render_list, list(discovered))

        threading.Thread(target=_scan, daemon=True).start()

        btn_row = ctk.CTkFrame(dlg, fg_color="transparent")
        btn_row.pack(fill="x", padx=18, pady=(0, 14))

        def _add_custom_dir():
            chosen = filedialog.askdirectory(parent=dlg, title="Chọn thư mục chứa phiên bản Roblox")
            if not chosen:
                return
            p = Path(chosen).resolve()
            if not roblox_updater._is_safe_roblox_dir(p):
                messagebox.showwarning(
                    "Thư mục không hợp lệ",
                    f"'{p}' không chứa file Roblox hợp lệ hoặc là thư mục hệ thống/gốc không được phép xóa.",
                    parent=dlg,
                )
                return
            key = p.as_posix().lower() if watchdog.IS_WINDOWS else p.as_posix()
            existing = {
                (d.resolve().as_posix().lower() if watchdog.IS_WINDOWS else d.resolve().as_posix())
                for d in discovered
            }
            if key not in existing:
                discovered.append(p)
                _render_list(list(discovered))

        del_btn = ctk.CTkButton(
            btn_row,
            text=i18n.t("rm_rbx_confirm_btn", self.lang),
            height=34,
            corner_radius=8,
            font=ctk.CTkFont("Segoe UI", 12, "bold"),
            fg_color="#dc2626",
            hover_color="#b91c1c",
            text_color="#ffffff",
        )

        def _do_delete():
            selected = [p for p, var in entries if var.get()]
            if not selected:
                messagebox.showwarning("Chưa chọn", "Hãy tick chọn ít nhất một thư mục để xóa.", parent=dlg)
                return
            msg_list = "\n".join(f"• {p}" for p in selected[:8])
            if len(selected) > 8:
                msg_list += f"\n... (+{len(selected) - 8} thư mục)"
            if not messagebox.askyesno(
                "Xác nhận xóa Roblox",
                f"Thao tác này sẽ đóng Roblox (nếu đang chạy) và xóa vĩnh viễn:\n\n{msg_list}",
                parent=dlg,
            ):
                return

            del_btn.configure(state="disabled")
            info_lbl.configure(text="⏳ Đang tắt Roblox và xóa thư mục đã chọn...", text_color=AMBER)

            def _worker():
                count, errs = roblox_updater.remove_roblox_versions(selected, logging.getLogger("watchdog"))
                self.root.after(0, _done_delete, count, errs)

            threading.Thread(target=_worker, daemon=True).start()

        def _done_delete(count: int, errs: list[str]):
            del_btn.configure(state="normal")
            self._refresh_roblox_versions()
            summary = i18n.t("rm_rbx_done", self.lang, n=count)
            if errs:
                summary += "\n\n⚠️ Một số lỗi:\n" + "\n".join(errs[:5])
                messagebox.showwarning("Hoàn tất một phần", summary, parent=dlg)
            else:
                self.dl_status_lbl.configure(text=f"🗑️ {summary}", text_color=GREEN)
                dlg.destroy()
                messagebox.showinfo("Hoàn tất", summary)

        del_btn.configure(command=_do_delete)
        ctk.CTkButton(
            btn_row,
            text=i18n.t("rm_rbx_add_dir", self.lang),
            height=34,
            corner_radius=8,
            fg_color=INPUT_BG,
            hover_color=BORDER,
            command=_add_custom_dir,
        ).pack(side="left")
        del_btn.pack(side="right")
        ctk.CTkButton(
            btn_row,
            text="Đóng",
            width=74,
            height=34,
            corner_radius=8,
            fg_color=INPUT_BG,
            hover_color=BORDER,
            command=dlg.destroy,
        ).pack(side="right", padx=(0, 8))

    def _refresh_profile_list(self, cfg: dict | None = None) -> None:
        cfg = cfg or watchdog.load_config()
        profiles = cfg.get("profiles") or {}
        if not profiles:
            profiles = {
                "Anime Adventures": {
                    "roblox_exe_path": cfg.get("roblox_exe_path", ""),
                    "my_app_path": cfg.get("my_app_path", ""),
                    "wait_after_roblox_sec": cfg.get("wait_after_roblox_sec", 18),
                    "game_xy": self.game_xy_var.get() or "192, 945",
                    "play_xy": self.play_xy_var.get() or "905, 268",
                }
            }
            cfg["profiles"] = profiles
            cfg["active_profile"] = "Anime Adventures"
            watchdog.save_config(cfg)
        names = list(profiles.keys())
        self.profile_combo.configure(values=names)
        active = cfg.get("active_profile") or names[0]
        self.profile_var.set(active if active in names else names[0])

    def _on_profile_selected(self, name: str) -> None:
        cfg = watchdog.load_config()
        prof = (cfg.get("profiles") or {}).get(name)
        if not prof:
            return
        self.roblox_path_var.set(prof.get("roblox_exe_path", self.roblox_path_var.get()))
        self.app_path_var.set(prof.get("my_app_path", self.app_path_var.get()))
        self.wait_game_var.set(str(prof.get("wait_after_roblox_sec", 18)))
        self.game_xy_var.set(prof.get("game_xy", "192, 945"))
        self.play_xy_var.set(prof.get("play_xy", "905, 268"))
        cfg["active_profile"] = name
        watchdog.save_config(cfg)
        self._save_ui_to_cfg()
        logging.getLogger("watchdog").info(f"🎮 Đã chuyển sang hồ sơ game: {name}")

    def _save_as_profile(self) -> None:
        name = simpledialog.askstring(
            "Lưu Hồ sơ Game", "Nhập tên hồ sơ (ví dụ: Anime Adventures, Blox Fruits...):",
            initialvalue=self.profile_var.get(), parent=self.root
        )
        if not name or not name.strip():
            return
        name = name.strip()
        cfg = watchdog.load_config()
        profiles = cfg.get("profiles") or {}
        profiles[name] = {
            "roblox_exe_path": self.roblox_path_var.get().strip(),
            "my_app_path": self.app_path_var.get().strip(),
            "wait_after_roblox_sec": int(self.wait_game_var.get().strip() or 18),
            "game_xy": self.game_xy_var.get().strip(),
            "play_xy": self.play_xy_var.get().strip(),
        }
        cfg["profiles"] = profiles
        cfg["active_profile"] = name
        watchdog.save_config(cfg)
        self._refresh_profile_list(cfg)
        self._save_ui_to_cfg()
        logging.getLogger("watchdog").info(f"💾 Đã lưu hồ sơ game: {name}")

    def _delete_profile(self) -> None:
        name = self.profile_var.get()
        cfg = watchdog.load_config()
        profiles = cfg.get("profiles") or {}
        if len(profiles) <= 1:
            messagebox.showinfo("Không thể xóa", "Cần giữ lại ít nhất 1 hồ sơ game.")
            return
        if name in profiles:
            del profiles[name]
            cfg["profiles"] = profiles
            cfg["active_profile"] = next(iter(profiles.keys()))
            watchdog.save_config(cfg)
            self._refresh_profile_list(cfg)
            logging.getLogger("watchdog").info(f"🗑️ Đã xóa hồ sơ game: {name}")

    def _parse_xy(self, text: str, default: tuple[int, int]) -> tuple[int, int]:
        parts = [p.strip() for p in text.split(",")]
        if len(parts) == 2:
            return int(parts[0]), int(parts[1])
        return default

    def _save_ui_to_cfg(self) -> None:
        try:
            cfg = watchdog.load_config()
            cfg["roblox_exe_path"] = self.roblox_path_var.get().strip()
            app_path = self.app_path_var.get().strip()
            cfg["my_app_path"] = app_path
            cfg["my_app_process_name"] = Path(app_path).name if app_path else ""
            cfg["roblox_startup_wait_sec"] = max(1, int(self.roblox_startup_var.get().strip()))
            cfg["wait_after_roblox_sec"] = max(1, int(self.wait_game_var.get().strip()))
            cfg["wait_after_app_launch_sec"] = max(1, int(self.wait_attach_var.get().strip()))
            cfg["check_interval_sec"] = int(self.interval_var.get().strip())
            cfg["hang_threshold_checks"] = int(self.hang_checks_var.get().strip())
            cfg["update_check_interval_sec"] = max(10, int(self.update_interval_var.get().strip()))
            cfg["periodic_report_mins"] = max(0, int(self.report_mins_var.get().strip() or 0))
            cfg["freeze_detect_mins"] = max(0, int(self.freeze_mins_var.get().strip() or 0))
            cfg["anti_afk_mins"] = max(0, int(self.anti_afk_var.get().strip() or 0))

            gx, gy = self._parse_xy(self.game_xy_var.get(), (192, 945))
            px, py = self._parse_xy(self.play_xy_var.get(), (905, 268))
            clicks = cfg.get("roblox_join_clicks") or [{}, {}]
            while len(clicks) < 2:
                clicks.append({})
            clicks[0].update({"x": gx, "y": gy, "wait_sec": clicks[0].get("wait_sec", 3)})
            clicks[1].update({"x": px, "y": py, "wait_sec": clicks[1].get("wait_sec", 2)})
            cfg["roblox_join_clicks"] = clicks

            cfg["roblox_only_mode"] = self.roblox_only_var.get()
            cfg["close_vn_popup"] = self.close_vn_var.get()
            cfg["auto_click_attach"] = self.auto_attach_var.get()
            cfg["attach_window_title"] = self.attach_title_var.get().strip()
            cfg["attach_offset_from_right"] = int(self.attach_right_var.get().strip() or 48)
            cfg["attach_offset_from_top"] = int(self.attach_top_var.get().strip() or 56)
            cfg["check_roblox_disconnect_log"] = self.check_log_var.get()
            cfg["check_roblox_update"] = self.check_update_var.get()
            cfg["wait_for_network"] = self.wait_network_var.get()
            cfg["webhook_attach_error_image"] = self.webhook_img_var.get()
            cfg["auto_start_watchdog"] = self.auto_start_var.get()
            cfg["start_minimized"] = self.start_minimized_var.get()
            cfg["auto_detect_errors"] = self.auto_detect_errors_var.get()
            cfg["auto_send_crash_relay"] = self.auto_send_relay_var.get()
            ok_startup = self._set_win_startup(self.win_startup_var.get(), prompt_uac_on_delete=True)
            if not ok_startup and not self.win_startup_var.get():
                self.win_startup_var.set(self._is_win_startup_enabled())
            cfg["discord_webhook_url"] = self.webhook_var.get().strip()
            cfg["discord_bot_token"] = self.bot_token_var.get().strip()
            cfg["gemini_api_key"] = self.gemini_key_var.get().strip()
            cfg["discord_channel_id"] = self.channel_id_var.get().strip()
            cfg["discord_owner_id"] = self.owner_id_var.get().strip()

            watchdog.save_config(cfg)
            logging.getLogger("watchdog").info("Đã lưu cấu hình mới vào config.json.")
        except Exception as exc:
            messagebox.showerror("Lỗi cấu hình", f"Không thể lưu cấu hình: {exc}")

    # ── OS STARTUP & SYSTEM TRAY ─────────────────────────────────
    @staticmethod
    def _is_win_admin() -> bool:
        if not watchdog.IS_WINDOWS:
            return False
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False

    @staticmethod
    def _build_windows_startup_parts(minimized: bool) -> tuple[Path, Path, str]:
        venv_pyw = watchdog.BASE_DIR / ".venv" / "Scripts" / "pythonw.exe"
        if venv_pyw.exists():
            pythonw = venv_pyw
        else:
            cand = Path(sys.executable).with_name("pythonw.exe")
            pythonw = cand if cand.exists() else Path(sys.executable)
        gui_script = Path(__file__).resolve()
        args = f'"{gui_script}" --minimized' if minimized else f'"{gui_script}"'
        return pythonw, gui_script, f'"{pythonw}" {args}'

    @staticmethod
    def _set_hkcu_run(cmd: str | None) -> None:
        if not watchdog.IS_WINDOWS or winreg is None:
            return
        run_subkey = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, run_subkey) as key:
            if cmd:
                winreg.SetValueEx(key, "RobloxWatchdog", 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, "RobloxWatchdog")
                except FileNotFoundError:
                    pass

    @staticmethod
    def _has_hkcu_run() -> bool:
        if not watchdog.IS_WINDOWS or winreg is None:
            return False
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
                val, _ = winreg.QueryValueEx(key, "RobloxWatchdog")
                return bool(str(val).strip())
        except OSError:
            return False

    def _startup_entry_path(self) -> Path:
        if watchdog.IS_MACOS:
            return Path.home() / "Library" / "LaunchAgents" / "com.ttddang.robloxwatchdog.plist"
        return Path.home() / ".config" / "autostart" / "roblox-watchdog.desktop"

    def _is_win_startup_enabled(self) -> bool:
        if watchdog.IS_WINDOWS:
            if self._has_hkcu_run():
                return True
            res = subprocess.run(
                ["schtasks", "/Query", "/TN", "RobloxWatchdog"],
                capture_output=True,
                creationflags=watchdog.SUBPROCESS_FLAGS,
            )
            return res.returncode == 0
        return self._startup_entry_path().exists()

    @staticmethod
    def _clear_windows_startup_folder_shortcuts() -> None:
        if not watchdog.IS_WINDOWS:
            return
        appdata = os.environ.get("APPDATA", "")
        if not appdata:
            return
        startup_dir = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        if not startup_dir.is_dir():
            return
        for item in startup_dir.iterdir():
            if "robloxwatchdog" in item.name.lower() or "start_watchdog" in item.name.lower():
                try:
                    item.unlink(missing_ok=True)
                except Exception:
                    pass

    def _delete_win_startup_task(self, task_name: str = "RobloxWatchdog", prompt_uac: bool = True) -> bool:
        """Delete scheduled task cleanly, requesting UAC elevation if needed."""
        q = subprocess.run(
            ["schtasks", "/Query", "/TN", task_name],
            capture_output=True,
            creationflags=watchdog.SUBPROCESS_FLAGS,
        )
        if q.returncode != 0:
            return True

        res = subprocess.run(
            ["schtasks", "/Delete", "/TN", task_name, "/F"],
            capture_output=True,
            text=True,
            creationflags=watchdog.SUBPROCESS_FLAGS,
        )
        if res.returncode == 0:
            return True

        if prompt_uac and watchdog.IS_WINDOWS:
            try:
                rc = ctypes.windll.shell32.ShellExecuteW(
                    None,
                    "runas",
                    "cmd.exe",
                    f'/c schtasks /End /TN "{task_name}" >nul 2>&1 & schtasks /Delete /TN "{task_name}" /F',
                    None,
                    0,
                )
                if rc > 32:
                    deadline = time.time() + 4.0
                    while time.time() < deadline:
                        chk = subprocess.run(
                            ["schtasks", "/Query", "/TN", task_name],
                            capture_output=True,
                            creationflags=watchdog.SUBPROCESS_FLAGS,
                        )
                        if chk.returncode != 0:
                            return True
                        time.sleep(0.25)
            except Exception:
                pass
        return False

    def _on_auto_start_toggle(self) -> None:
        try:
            cfg = watchdog.load_config()
            val = bool(self.auto_start_var.get())
            cfg["auto_start_watchdog"] = val
            watchdog.save_config(cfg)
            logging.getLogger("watchdog").info(
                f"💾 Tự chạy giám sát khi mở app: {'BẬT' if val else 'TẮT'}."
            )
        except Exception as exc:
            logging.getLogger("watchdog").warning(f"Không lưu được auto_start_watchdog: {exc}")

    def _on_auto_attach_toggle(self) -> None:
        try:
            cfg = watchdog.load_config()
            val = bool(self.auto_attach_var.get())
            cfg["auto_click_attach"] = val
            watchdog.save_config(cfg)
            logging.getLogger("watchdog").info(f"💾 Tự bấm Attach/Inject: {'BẬT' if val else 'TẮT'}.")
        except Exception as exc:
            logging.getLogger("watchdog").warning(f"Không lưu được auto_click_attach: {exc}")

    def _on_start_minimized_toggle(self) -> None:
        try:
            cfg = watchdog.load_config()
            val = bool(self.start_minimized_var.get())
            cfg["start_minimized"] = val
            watchdog.save_config(cfg)
            if self.win_startup_var.get():
                self._set_win_startup(True)
        except Exception as exc:
            logging.getLogger("watchdog").warning(f"Không lưu được start_minimized: {exc}")

    def _on_win_startup_toggle(self) -> None:
        want = bool(self.win_startup_var.get())
        ok = self._set_win_startup(want, prompt_uac_on_delete=True)
        if not ok and not want:
            self.win_startup_var.set(self._is_win_startup_enabled())

    def _set_win_startup(self, enable: bool, prompt_uac_on_delete: bool = False) -> bool:
        logger = logging.getLogger("watchdog")
        gui_script = Path(__file__).resolve()
        if watchdog.IS_WINDOWS:
            task_name = "RobloxWatchdog"
            if enable:
                pythonw, script_p, full_cmd = self._build_windows_startup_parts(self.start_minimized_var.get())
                task_created = False
                if self._is_win_admin():
                    import tempfile
                    from xml.sax.saxutils import escape as xml_escape

                    args_xml = f'"{script_p}" --minimized' if self.start_minimized_var.get() else f'"{script_p}"'
                    task_xml = (
                        '<?xml version="1.0" encoding="UTF-16"?>\n'
                        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
                        "  <Triggers><LogonTrigger><Enabled>true</Enabled></LogonTrigger></Triggers>\n"
                        "  <Principals><Principal id=\"Author\"><LogonType>InteractiveToken</LogonType>"
                        "<RunLevel>HighestAvailable</RunLevel></Principal></Principals>\n"
                        "  <Settings>\n"
                        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
                        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
                        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
                        "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
                        "    <Enabled>true</Enabled>\n"
                        "  </Settings>\n"
                        "  <Actions Context=\"Author\"><Exec>\n"
                        f"    <Command>{xml_escape(str(pythonw))}</Command>\n"
                        f"    <Arguments>{xml_escape(args_xml)}</Arguments>\n"
                        f"    <WorkingDirectory>{xml_escape(str(watchdog.BASE_DIR))}</WorkingDirectory>\n"
                        "  </Exec></Actions>\n"
                        "</Task>\n"
                    )
                    tmp_xml = None
                    try:
                        with tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False, encoding="utf-16") as tf:
                            tf.write(task_xml)
                            tmp_xml = tf.name
                        res = subprocess.run(
                            ["schtasks", "/Create", "/TN", task_name, "/XML", tmp_xml, "/F"],
                            capture_output=True,
                            text=True,
                            creationflags=watchdog.SUBPROCESS_FLAGS,
                        )
                        if res.returncode == 0:
                            task_created = True
                            self._set_hkcu_run(None)  # Avoid double-launch on logon
                            self._clear_windows_startup_folder_shortcuts()
                            logger.info("⚡ Đã bật tự khởi động cùng Windows (Task Scheduler Admin, chạy cả khi dùng pin).")
                    finally:
                        if tmp_xml:
                            Path(tmp_xml).unlink(missing_ok=True)

                if not task_created:
                    self._delete_win_startup_task(task_name, prompt_uac=False)
                    self._set_hkcu_run(full_cmd)
                    logger.info("⚡ Đã bật tự khởi động cùng Windows (Registry Startup HKCU).")
                return True

            was_enabled = self._is_win_startup_enabled()
            self._set_hkcu_run(None)
            self._clear_windows_startup_folder_shortcuts()
            task_deleted = self._delete_win_startup_task(task_name, prompt_uac=prompt_uac_on_delete)
            still_enabled = self._is_win_startup_enabled()
            if still_enabled or not task_deleted:
                msg = (
                    "Không thể xóa Task Scheduler 'RobloxWatchdog' cũ vì task đó được tạo với quyền Administrator.\n\n"
                    "Hãy đồng ý hộp thoại UAC khi tắt, hoặc chạy CMD/PowerShell Admin lệnh:\n"
                    "schtasks /Delete /TN RobloxWatchdog /F"
                )
                logger.error(msg.replace("\n\n", " "))
                if prompt_uac_on_delete:
                    messagebox.showerror("Cần quyền Admin để tắt Startup", msg, parent=self.root)
                return False
            if was_enabled:
                logger.info("✅ Đã tắt hoàn toàn tự khởi động cùng Windows.")
            return True

        entry_path = self._startup_entry_path()
        if enable:
            entry_path.parent.mkdir(parents=True, exist_ok=True)
            if watchdog.IS_MACOS:
                plist = (
                    '<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                    '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                    '<plist version="1.0">\n<dict>\n'
                    "  <key>Label</key><string>com.ttddang.robloxwatchdog</string>\n"
                    "  <key>ProgramArguments</key>\n  <array>\n"
                    f"    <string>{sys.executable}</string>\n"
                    f"    <string>{gui_script}</string>\n"
                    "    <string>--minimized</string>\n  </array>\n"
                    "  <key>RunAtLoad</key><true/>\n"
                    "</dict>\n</plist>\n"
                )
                entry_path.write_text(plist, encoding="utf-8")
                logger.info("⚡ Đã bật tự khởi động cùng macOS (LaunchAgent).")
            else:
                desktop = (
                    "[Desktop Entry]\n"
                    "Type=Application\n"
                    "Name=Roblox Watchdog\n"
                    f'Exec="{sys.executable}" "{gui_script}" --minimized\n'
                    "X-GNOME-Autostart-enabled=true\n"
                    "Terminal=false\n"
                )
                entry_path.write_text(desktop, encoding="utf-8")
                logger.info("⚡ Đã bật tự khởi động cùng Linux (~/.config/autostart).")
        else:
            if entry_path.exists():
                entry_path.unlink(missing_ok=True)
                logger.info("Đã tắt tự khởi động cùng hệ điều hành.")

    def _create_tray_image(self) -> Image.Image:
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((4, 4, 60, 60), fill=(99, 102, 241, 255))
        d.ellipse((14, 14, 50, 50), fill=(15, 17, 23, 255))
        d.ellipse((22, 22, 42, 42), fill=(34, 197, 94, 255))
        return img

    def _hide_to_tray(self) -> None:
        if self.tray_icon is not None:
            self.root.withdraw()
            return
        try:
            menu = pystray.Menu(
                pystray.MenuItem("Mở Roblox Watchdog", lambda _ic, _it: self.root.after(0, self._show_from_tray), default=True),
                pystray.MenuItem("Bắt đầu / Dừng giám sát", lambda _ic, _it: self.root.after(0, self._toggle_watchdog)),
                pystray.MenuItem("Khôi phục game ngay", lambda _ic, _it: self.root.after(0, self._trigger_recover)),
                pystray.MenuItem("🔁 Khởi động lại app", lambda _ic, _it: self.root.after(0, self._restart_app)),
                pystray.MenuItem("🚨 Khẩn cấp (Tắt hết)", lambda _ic, _it: self.root.after(0, self._emergency_exit)),
                pystray.MenuItem("Thoát Watchdog", lambda _ic, _it: self.root.after(0, self._on_close)),
            )
            self.tray_icon = pystray.Icon("RobloxWatchdog", self._create_tray_image(), "Roblox Watchdog", menu)
            threading.Thread(target=self.tray_icon.run, daemon=True).start()
            self.root.withdraw()
        except Exception as exc:
            logging.getLogger("watchdog").warning(f"System tray không khả dụng trên hệ thống này ({exc}); thu nhỏ cửa sổ.")
            self.tray_icon = None
            self.root.iconify()

    def _show_from_tray(self) -> None:
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
            self.tray_icon = None
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    # ── TIMER LOGIC ──────────────────────────────────────────────
    def parse_timer_spec(self, spec: str) -> tuple[int, str]:
        raw = spec.strip()
        if ":" in raw:
            parts = raw.split(":")
            if len(parts) != 2:
                raise ValueError("Định dạng giờ phải là HH:MM (ví dụ 07:30)")
            hh, mm = int(parts[0]), int(parts[1])
            if not (0 <= hh <= 23 and 0 <= mm <= 59):
                raise ValueError("Giờ phải từ 00:00 đến 23:59")
            now = datetime.now()
            target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            secs = max(30, int((target - now).total_seconds()))
            return secs, f"lúc {hh:02d}:{mm:02d}"

        mins = int(raw)
        if mins <= 0:
            raise ValueError("Thời gian phải lớn hơn 0 phút")
        return max(30, mins * 60), f"sau {mins} phút"

    def _set_shutdown_timer_from_ui(self) -> None:
        mode_map = {
            self.act_shutdown_lbl: "shutdown",
            self.act_restart_lbl: "restart",
            self.act_apps_lbl: "apps_only",
        }
        mode = mode_map.get(self.timer_action_label.get(), "shutdown")
        try:
            if self.timer_input_type.get() == self.timer_mode_clk_lbl:
                hh = int(self.clk_hours_var.get())
                mm = int(self.clk_mins_var.get())
                spec = f"{hh:02d}:{mm:02d}"
            else:
                total_mins = int(self.cd_hours_var.get() or 0) * 60 + int(self.cd_mins_var.get() or 0)
                if total_mins <= 0:
                    raise ValueError("Hãy chọn ít nhất 1 phút.")
                spec = str(total_mins)
            self.schedule_custom_power(spec, mode)
        except ValueError as exc:
            messagebox.showwarning("Sai thời gian", str(exc))

    def schedule_custom_power(self, spec: str, mode: str = "shutdown") -> str:
        seconds, desc = self.parse_timer_spec(spec)
        self.cancel_shutdown_timer(silent=True)

        if mode == "restart":
            watchdog.schedule_os_power("restart", seconds)
            self.shutdown_mode_label = "Restart PC"
        elif mode == "apps_only":
            self.shutdown_mode_label = "Tắt Game & Tool"

            def _kill_apps_later():
                self.shutdown_target_ts = None
                self.shutdown_total_secs = 0
                self.shutdown_mode_label = ""
                self.discord_ctrl.stop_and_kill_apps()
                logging.getLogger("watchdog").warning("⏰ Đã đến giờ hẹn -> Đã tắt Roblox & Tool riêng.")
                wh = (watchdog.load_config().get("discord_webhook_url") or "").strip()
                if wh:
                    watchdog.send_discord_webhook(wh, "⏰ **Roblox Watchdog**: Đã đến giờ hẹn và tắt Roblox + Tool riêng.")

            self.custom_timer = threading.Timer(seconds, _kill_apps_later)
            self.custom_timer.daemon = True
            self.custom_timer.start()
        else:
            watchdog.schedule_os_power("shutdown", seconds)
            self.shutdown_mode_label = "Tắt PC"

        self.shutdown_target_ts = time.time() + seconds
        self.shutdown_total_secs = seconds
        target_clock = datetime.fromtimestamp(self.shutdown_target_ts).strftime("%H:%M:%S")
        msg = f"⏰ Đã hẹn **{self.shutdown_mode_label}** {desc} (dự kiến {target_clock})."
        logging.getLogger("watchdog").warning(msg.replace("**", ""))

        if self.notify_timer_discord_var.get():
            wh = (watchdog.load_config().get("discord_webhook_url") or "").strip()
            if wh:
                watchdog.send_discord_webhook(wh, msg)
        return msg

    def cancel_shutdown_timer(self, silent: bool = False) -> None:
        if self.custom_timer:
            self.custom_timer.cancel()
            self.custom_timer = None
        watchdog.abort_os_power()
        self.shutdown_target_ts = None
        self.shutdown_total_secs = 0
        self.shutdown_mode_label = ""
        if not silent:
            logging.getLogger("watchdog").info("🛑 Đã hủy lịch hẹn giờ.")

    # ── DISCORD & WATCHDOG CONTROLS ──────────────────────────────
    def _test_webhook(self) -> None:
        url = self.webhook_var.get().strip()
        if not url:
            messagebox.showwarning("Thiếu Webhook", "Vui lòng dán Discord Webhook URL vào ô trước.")
            return
        ok = watchdog.send_discord_webhook(
            url, "✅ **Roblox Watchdog**: Kết nối Discord Webhook thành công!", logging.getLogger("watchdog")
        )
        if ok:
            logging.getLogger("watchdog").info("Đã gửi tin nhắn test tới Discord Webhook thành công!")
        else:
            messagebox.showerror("Lỗi Webhook", "Không gửi được tới Discord Webhook. Kiểm tra lại URL.")

    def _maybe_autostart_bot(self) -> None:
        if self.bot_token_var.get().strip() and self.channel_id_var.get().strip():
            self._toggle_bot()

    def _toggle_bot(self) -> None:
        if self.discord_ctrl.running:
            self.discord_ctrl.stop()
            self.bot_btn.configure(text=i18n.t("btn_bot_on", self.lang), fg_color=GREEN, hover_color=GREEN_HOVER, text_color="#052e16")
            self._set_bot_online(False, "")
            logging.getLogger("watchdog").info("Đã tắt Discord Bot.")
            return

        token = self.bot_token_var.get().strip()
        ch_str = self.channel_id_var.get().strip()
        ow_str = self.owner_id_var.get().strip()
        if not token or not ch_str:
            messagebox.showwarning("Thiếu thông tin Bot", "Vui lòng nhập Bot Token và Channel ID trước.")
            return
        try:
            ch_id = int(ch_str)
            ow_id = int(ow_str) if ow_str else None
        except ValueError:
            messagebox.showerror("Sai định dạng", "Channel ID và User ID phải là số.")
            return

        self._save_ui_to_cfg()
        self.discord_ctrl.start(token, ch_id, ow_id)
        self.bot_btn.configure(text=i18n.t("btn_bot_off", self.lang), fg_color=RED, hover_color=RED_HOVER, text_color="#ffffff")
        self.bot_badge.configure(text=i18n.t("bot_connecting", self.lang), text_color=AMBER, fg_color=AMBER_BG)
        logging.getLogger("watchdog").info("Đang kết nối Discord Bot...")

    def _set_bot_online(self, online: bool, name: str) -> None:
        if online:
            self.bot_badge.configure(text=i18n.t("bot_online", self.lang), text_color=GREEN, fg_color=GREEN_BG)
        else:
            self.bot_badge.configure(text=i18n.t("bot_offline", self.lang), text_color=MUTED, fg_color=INPUT_BG)
            self.bot_btn.configure(text=i18n.t("btn_bot_on", self.lang), fg_color=GREEN, hover_color=GREEN_HOVER, text_color="#052e16")

    def _resend_panel(self) -> None:
        if self.discord_ctrl.send_panel_now():
            logging.getLogger("watchdog").info("Đã gửi Bảng điều khiển mới lên Discord.")
        else:
            messagebox.showwarning("Bot chưa chạy", "Hãy bật Discord Bot trước khi gửi Panel.")

    def _toggle_watchdog(self) -> None:
        if self.worker_thread and self.worker_thread.is_alive():
            if self.stop_event and not self.stop_event.is_set():
                self.stop_event.set()
                logging.getLogger("watchdog").info("⏹️ Đã yêu cầu dừng Watchdog...")
            self.toggle_btn.configure(text="⏳ Đang dừng...", state="disabled", fg_color=INPUT_BG, hover_color=BORDER, text_color=MUTED)
            self.recover_btn.configure(state="disabled")
            self.start_ts = None
            self.root.after(150, self._wait_worker_stop)
            return

        self._save_ui_to_cfg()
        self.stop_event = threading.Event()
        self.force_recover_event = threading.Event()
        self.start_ts = time.time()
        self.recovery_count = 0

        self.toggle_btn.configure(text=i18n.t("btn_stop", self.lang), fg_color=RED, hover_color=RED_HOVER, text_color="#ffffff")
        self.recover_btn.configure(state="normal")

        def _safe_after(fn, *args):
            if not self._closing:
                try:
                    self.root.after(0, fn, *args)
                except Exception:
                    pass

        self.worker_thread = threading.Thread(
            target=watchdog.run_watchdog,
            kwargs={
                "stop_event": self.stop_event,
                "force_recover_event": self.force_recover_event,
                "on_status": lambda txt, st: _safe_after(self._update_status, txt, st),
                "on_recovery": lambda: _safe_after(self._inc_recovery),
                "on_proc_state": lambda rb, ap: _safe_after(self._update_procs, rb, ap),
                "on_version": lambda ver: _safe_after(self._update_version, ver),
            },
            daemon=True,
        )
        self.worker_thread.start()

    def _wait_worker_stop(self) -> None:
        if self._closing:
            return
        if self.worker_thread and self.worker_thread.is_alive():
            self.root.after(150, self._wait_worker_stop)
            return
        self.toggle_btn.configure(
            text=i18n.t("btn_start", self.lang),
            state="normal",
            fg_color=GREEN,
            hover_color=GREEN_HOVER,
            text_color="#052e16",
        )
        self.recover_btn.configure(state="disabled")
        self.status_lbl.configure(text=i18n.t("status_stopped", self.lang), text_color=MUTED, fg_color=INPUT_BG)

    def _trigger_recover(self) -> None:
        if self.force_recover_event:
            self.force_recover_event.set()

    def _on_language_change(self, display_name: str) -> None:
        code = next((k for k, v in i18n.LANGUAGES.items() if v == display_name), "vi")
        if code == self.lang:
            return
        cfg = watchdog.load_config()
        cfg["language"] = code
        watchdog.save_config(cfg)
        self._restart_app()

    def _open_captures(self) -> None:
        watchdog.CAPTURES_DIR.mkdir(exist_ok=True)
        watchdog.open_path(watchdog.CAPTURES_DIR)

    def _restart_app(self) -> None:
        """Cleanly restart Watchdog GUI (inherits Admin privileges without UAC prompt)."""
        logging.getLogger("watchdog").info("🔁 Đang khởi động lại Roblox Watchdog...")
        self._closing = True
        if self.stop_event:
            self.stop_event.set()
        self._release_singleton_lock()
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        try:
            self.discord_ctrl.stop()
        except Exception:
            pass
        script = Path(__file__).resolve()
        subprocess.Popen([sys.executable, str(script), "--wait-lock"], cwd=str(script.parent))
        self.root.destroy()
        os._exit(0)

    def _emergency_exit(self) -> None:
        self._closing = True
        if self.stop_event:
            self.stop_event.set()
        self._release_singleton_lock()
        self.cancel_shutdown_timer(silent=True)
        threading.Thread(target=self.discord_ctrl.stop, daemon=True).start()
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        try:
            cfg = watchdog.load_config()
            app_proc = (cfg.get("my_app_process_name") or "").strip()
        except Exception:
            app_proc = ""

        watchdog.kill_process_name(watchdog.WERFAULT_PROCESS)
        watchdog.kill_process_name(watchdog.ROBLOX_PROCESS)
        if app_proc:
            watchdog.kill_process_name(app_proc)
        try:
            self.root.destroy()
        except Exception:
            pass
        os._exit(0)

    def _update_status(self, text: str, state: str) -> None:
        if self._closing:
            return
        if self.stop_event and self.stop_event.is_set() and state != "stopped":
            return
        color_map = {
            "running": (GREEN, GREEN_BG, i18n.t("status_running", self.lang)),
            "recovering": (AMBER, AMBER_BG, i18n.t("status_recovering", self.lang)),
            "stopped": (MUTED, INPUT_BG, i18n.t("status_stopped", self.lang)),
        }
        fg, bg, lbl_txt = color_map.get(state, (MUTED, INPUT_BG, f"● {text}"))
        self.status_lbl.configure(text=lbl_txt, text_color=fg, fg_color=bg)
        if state == "stopped":
            self.toggle_btn.configure(
                text=i18n.t("btn_start", self.lang),
                state="normal",
                fg_color=GREEN,
                hover_color=GREEN_HOVER,
                text_color="#052e16",
            )
            self.recover_btn.configure(state="disabled")
            self.start_ts = None

    def _inc_recovery(self) -> None:
        self.recovery_count += 1

    def _update_version(self, ver: str) -> None:
        self.roblox_version = ver
        self.kpi_roblox_val[1].configure(text=f"Ver: {ver}")

    def _update_procs(self, roblox_up: bool, app_up: bool | None) -> None:
        up_txt = i18n.t("kpi_up", self.lang)
        down_txt = i18n.t("kpi_down", self.lang)
        self.kpi_roblox_val[0].configure(text=up_txt if roblox_up else down_txt, text_color=GREEN if roblox_up else RED)
        if app_up is None:
            self.kpi_tool_val[0].configure(text=i18n.t("kpi_skipped", self.lang), text_color=MUTED)
        else:
            self.kpi_tool_val[0].configure(text=up_txt if app_up else down_txt, text_color=GREEN if app_up else RED)

    def _tick_ui(self) -> None:
        if self._closing:
            return
        uptime_str = "00:00:00"
        if self.start_ts and self.worker_thread and self.worker_thread.is_alive():
            elapsed = int(time.time() - self.start_ts)
            h, rem = divmod(elapsed, 3600)
            m, s = divmod(rem, 60)
            uptime_str = f"{h:02d}:{m:02d}:{s:02d}"
        self.kpi_uptime_val[0].configure(text=uptime_str)
        self.kpi_uptime_val[1].configure(text=i18n.t("kpi_recoveries", self.lang, n=self.recovery_count))

        ram_str = discord_bot.get_ram_usage_str().split(" ")[0]
        self.kpi_sys_val[0].configure(text=f"RAM: {ram_str}")

        if self.shutdown_target_ts:
            left = max(0, int(self.shutdown_target_ts - time.time()))
            lh, lrem = divmod(left, 3600)
            lm, ls = divmod(lrem, 60)
            cd_str = f"{lh:02d}:{lm:02d}:{ls:02d}"
            target_clock = datetime.fromtimestamp(self.shutdown_target_ts).strftime("%H:%M:%S")
            self.kpi_sys_val[1].configure(text=f"⏰ {self.shutdown_mode_label}: {cd_str}", text_color=AMBER)
            self.timer_big_lbl.configure(text=cd_str, text_color=AMBER)
            self.timer_sub_lbl.configure(
                text=i18n.t("timer_running", self.lang, mode=self.shutdown_mode_label, clock=target_clock), text_color=FG
            )
            if self.shutdown_total_secs > 0:
                ratio = max(0.0, min(1.0, 1.0 - left / self.shutdown_total_secs))
                self.timer_progress.set(ratio)
        else:
            self.kpi_sys_val[1].configure(text=i18n.t("kpi_no_timer", self.lang), text_color=MUTED)
            self.timer_big_lbl.configure(text="00:00:00", text_color=MUTED)
            self.timer_sub_lbl.configure(text=i18n.t("timer_idle", self.lang), text_color=MUTED)
            self.timer_progress.set(0)

        if not self._closing:
            self.root.after(1000, self._tick_ui)

    # ── APP SELF-UPDATE & PUBLISH ───────────────────────────────
    def _schedule_periodic_update_check(self) -> None:
        # Re-check GitHub every 30 minutes while running
        self.root.after(30 * 60 * 1000, self._periodic_update_tick)

    def _periodic_update_tick(self) -> None:
        self._check_app_update(silent=True)
        self._schedule_periodic_update_check()

    def _check_app_update(self, silent: bool = True) -> None:
        if self._update_busy:
            return
        if not silent:
            self.check_upd_btn.configure(state="disabled")

        def _worker():
            try:
                info = app_updater.check_for_update()
                self.root.after(0, self._handle_update_check_result, info, silent, None)
            except Exception as exc:
                self.root.after(0, self._handle_update_check_result, None, silent, str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _handle_update_check_result(self, info: dict | None, silent: bool, err: str | None) -> None:
        if not self._update_busy:
            self.check_upd_btn.configure(state="normal")
        if err or not info:
            if not silent:
                msg = i18n.t("upd_check_fail", self.lang, err=err or "Unknown")
                logging.getLogger("watchdog").warning(msg)
                messagebox.showwarning("Update Check", msg)
            return

        if info["has_update"]:
            remote_ver = info["remote_version"]
            local_ver = info["local_version"]
            notes = f" — {info['notes']}" if info.get("notes") else ""
            banner_txt = i18n.t("upd_banner_text", self.lang, remote=remote_ver, local=local_ver, notes=notes)
            if len(banner_txt) > 130:
                banner_txt = banner_txt[:127] + "..."
            self.update_banner_lbl.configure(text=banner_txt)
            self.update_banner.grid(row=0, column=0, sticky="ew", pady=(0, 10))
            self.app_ver_badge.configure(text=f"⬆️ v{remote_ver}", fg_color=GREEN_BG, text_color=GREEN)

            if self._notified_remote_ver != remote_ver:
                self._notified_remote_ver = remote_ver
                logging.getLogger("watchdog").warning(
                    f"🆕 Có bản cập nhật mới v{remote_ver} (hiện tại v{local_ver}){notes}"
                )
                wh = (watchdog.load_config().get("discord_webhook_url") or "").strip()
                if wh:
                    threading.Thread(
                        target=watchdog.send_discord_webhook,
                        args=(
                            wh,
                            f"🆕 **Roblox Watchdog v{remote_ver}** đã phát hành{notes}\n"
                            "Mở Watchdog trên máy và bấm **Cập nhật & Khởi động lại** để nâng cấp.",
                        ),
                        daemon=True,
                    ).start()
        elif not silent:
            msg = i18n.t("upd_up_to_date", self.lang, ver=info["local_version"])
            logging.getLogger("watchdog").info(msg)
            messagebox.showinfo("Roblox Watchdog", msg)

    def _apply_app_update(self) -> None:
        if self._update_busy:
            return
        self._update_busy = True
        self.update_install_btn.configure(state="disabled", text=i18n.t("upd_btn_installing", self.lang))
        self.check_upd_btn.configure(state="disabled")
        logger = logging.getLogger("watchdog")
        logger.info("⬇️ Đang tải và cài đặt bản cập nhật mới...")

        def _worker():
            try:
                ok, detail = app_updater.apply_update(logger)
            except Exception as exc:
                ok, detail = False, str(exc)
            self.root.after(0, self._on_update_applied, ok, detail)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_update_applied(self, ok: bool, detail: str) -> None:
        self._update_busy = False
        self.check_upd_btn.configure(state="normal")
        if ok:
            self._restart_app()
            return
        self.update_install_btn.configure(state="normal", text=i18n.t("upd_btn_install", self.lang))
        messagebox.showerror("Update Failed", f"Không thể cập nhật tự động:\n{detail}")

    def _open_publish_dialog(self) -> None:
        dlg = ctk.CTkToplevel(self.root)
        dlg.title(i18n.t("upd_pub_title", self.lang))
        dlg.geometry("430x270")
        dlg.resizable(False, False)
        dlg.configure(fg_color=BG)
        dlg.transient(self.root)
        dlg.grab_set()

        ctk.CTkLabel(
            dlg, text=i18n.t("upd_pub_title", self.lang), font=ctk.CTkFont("Segoe UI", 15, "bold"), text_color=FG
        ).pack(anchor="w", padx=18, pady=(16, 10))

        row_v = ctk.CTkFrame(dlg, fg_color="transparent")
        row_v.pack(fill="x", padx=18, pady=(0, 8))
        ctk.CTkLabel(row_v, text="Version mới:", font=ctk.CTkFont("Segoe UI", 12), text_color=MUTED, width=100, anchor="w").pack(side="left")
        ver_var = tk.StringVar(value=app_updater.bump_patch_version(self.local_app_version))
        ctk.CTkEntry(row_v, textvariable=ver_var, height=32, fg_color=INPUT_BG, border_color=BORDER).pack(side="left", fill="x", expand=True)

        row_n = ctk.CTkFrame(dlg, fg_color="transparent")
        row_n.pack(fill="x", padx=18, pady=(0, 8))
        ctk.CTkLabel(row_n, text="Ghi chú:", font=ctk.CTkFont("Segoe UI", 12), text_color=MUTED, width=100, anchor="w").pack(side="left")
        notes_var = tk.StringVar(value="")
        notes_entry = ctk.CTkEntry(
            row_n,
            textvariable=notes_var,
            placeholder_text="Ví dụ: Sửa lỗi auto rejoin, tối ưu tốc độ...",
            height=32,
            fg_color=INPUT_BG,
            border_color=BORDER,
        )
        notes_entry.pack(side="left", fill="x", expand=True)
        dlg.after(80, notes_entry.focus_set)

        run_tests_var = tk.BooleanVar(value=True)
        ctk.CTkSwitch(
            dlg,
            text="Chạy unit test kiểm tra trước khi Push",
            variable=run_tests_var,
            font=ctk.CTkFont("Segoe UI", 12),
            text_color=FG,
            progress_color=ACCENT,
        ).pack(anchor="w", padx=18, pady=(4, 14))

        status_lbl = ctk.CTkLabel(dlg, text="", font=ctk.CTkFont("Segoe UI", 11), text_color=AMBER)
        status_lbl.pack(anchor="w", padx=18)

        btn_row = ctk.CTkFrame(dlg, fg_color="transparent")
        btn_row.pack(fill="x", padx=18, pady=(8, 16))

        pub_btn = ctk.CTkButton(
            btn_row,
            text="🚀 Commit & Push lên GitHub",
            height=36,
            corner_radius=8,
            font=ctk.CTkFont("Segoe UI", 12, "bold"),
            fg_color=ACCENT,
            hover_color=ACCENT_HOVER,
        )

        def _start_publish():
            pub_btn.configure(state="disabled")
            status_lbl.configure(text="⏳ Đang kiểm tra test & push lên GitHub...", text_color=AMBER)
            ver = ver_var.get().strip()
            notes = notes_var.get().strip()
            do_tests = run_tests_var.get()

            def _worker():
                ok, msg = app_updater.publish_update(ver, notes, run_tests=do_tests, logger=logging.getLogger("watchdog"))
                self.root.after(0, _done_publish, ok, msg, ver)

            threading.Thread(target=_worker, daemon=True).start()

        def _done_publish(ok: bool, msg: str, ver: str):
            pub_btn.configure(state="normal")
            if ok:
                self.local_app_version = app_updater.get_local_version_info()["version"]
                self.app_ver_badge.configure(text=f"v{self.local_app_version}")
                self.root.title(f"Roblox Watchdog v{self.local_app_version} • Pro Control")
                dlg.destroy()
                messagebox.showinfo("Phát hành thành công", msg)
            else:
                status_lbl.configure(text=f"❌ Lỗi: {msg[:90]}", text_color=RED)
                messagebox.showerror("Phát hành thất bại", msg)

        pub_btn.configure(command=_start_publish)
        pub_btn.pack(side="right")
        ctk.CTkButton(
            btn_row,
            text="Hủy",
            width=80,
            height=36,
            corner_radius=8,
            fg_color=INPUT_BG,
            hover_color=BORDER,
            command=dlg.destroy,
        ).pack(side="right", padx=(0, 8))

    def _open_report_dialog(self, prefill_pair: tuple[str, str] | None = None) -> None:
        dlg = ctk.CTkToplevel(self.root)
        dlg.title(i18n.t("rep_title", self.lang))
        dlg.geometry("580x540")
        dlg.minsize(480, 440)
        dlg.configure(fg_color=BG)
        dlg.transient(self.root)
        dlg.grab_set()

        ctk.CTkLabel(
            dlg, text=i18n.t("rep_title", self.lang), font=ctk.CTkFont("Segoe UI", 15, "bold"), text_color=FG
        ).pack(anchor="w", padx=18, pady=(14, 4))

        sec_banner = ctk.CTkLabel(
            dlg,
            text=i18n.t("rep_sec_note", self.lang),
            font=ctk.CTkFont("Segoe UI", 11),
            text_color=GREEN,
            fg_color=GREEN_BG,
            corner_radius=8,
            wraplength=530,
            justify="left",
            padx=10,
            pady=6,
        )
        sec_banner.pack(fill="x", padx=18, pady=(0, 10))

        top_row = ctk.CTkFrame(dlg, fg_color="transparent")
        top_row.pack(fill="x", padx=18, pady=(0, 8))
        cat_var = tk.StringVar(value="Auto-Crash" if prefill_pair else "Bug")
        ctk.CTkComboBox(
            top_row,
            variable=cat_var,
            values=["Bug", "Auto-Crash", "Feature Request", "Setup / Launcher", "Question"],
            width=140,
            fg_color=INPUT_BG,
            border_color=BORDER,
            button_color=ACCENT,
        ).pack(side="left", padx=(0, 8))
        title_var = tk.StringVar(value=prefill_pair[0] if prefill_pair else "")
        title_entry = ctk.CTkEntry(
            top_row,
            textvariable=title_var,
            placeholder_text="Tóm tắt ngắn vấn đề bạn gặp...",
            height=32,
            fg_color=INPUT_BG,
            border_color=BORDER,
        )
        title_entry.pack(side="left", fill="x", expand=True)
        dlg.after(80, title_entry.focus_set)

        desc_box = ctk.CTkTextbox(
            dlg, height=96, fg_color=INPUT_BG, border_color=BORDER, border_width=1, corner_radius=8, wrap="word"
        )
        desc_box.pack(fill="x", padx=18, pady=(0, 8))
        if prefill_pair:
            desc_box.insert("1.0", "Lỗi được phát hiện tự động bởi Watchdog (chi tiết bên dưới).")

        inc_logs_var = tk.BooleanVar(value=True)
        chk_row = ctk.CTkFrame(dlg, fg_color="transparent")
        chk_row.pack(fill="x", padx=18, pady=(0, 8))
        ctk.CTkSwitch(
            chk_row,
            text=i18n.t("rep_include_logs", self.lang),
            variable=inc_logs_var,
            font=ctk.CTkFont("Segoe UI", 11),
            text_color=MUTED,
            progress_color=ACCENT,
        ).pack(side="left")

        preview_box = ctk.CTkTextbox(
            dlg,
            fg_color="#0a0c10",
            text_color="#cbd5e1",
            border_color=BORDER,
            border_width=1,
            corner_radius=8,
            font=ctk.CTkFont("Consolas", 11),
            wrap="word",
        )
        preview_box.pack(fill="both", expand=True, padx=18, pady=(0, 10))

        def _build_safe_pair() -> tuple[str, str]:
            if prefill_pair and not desc_box.get("1.0", "end-1c").strip():
                return prefill_pair
            if prefill_pair:
                extra = reporter.sanitize_untrusted_text(desc_box.get("1.0", "end-1c"), max_len=400, allow_newlines=True)
                if extra and extra != "Lỗi được phát hiện tự động bởi Watchdog (chi tiết bên dưới).":
                    return title_var.get()[: reporter.MAX_TITLE_LEN], f"{extra}\n\n{prefill_pair[1]}"[: reporter.MAX_REPORT_CHARS]
                return prefill_pair
            return reporter.build_sanitized_report(
                category=cat_var.get(),
                title=title_var.get(),
                description=desc_box.get("1.0", "end-1c"),
                include_logs=inc_logs_var.get(),
            )

        def _refresh_preview() -> tuple[str, str]:
            t_str, b_str = _build_safe_pair()
            preview_box.configure(state="normal")
            preview_box.delete("1.0", "end")
            preview_box.insert("1.0", f"# {t_str}\n\n{b_str}")
            preview_box.configure(state="disabled")
            return t_str, b_str

        _refresh_preview()

        ctk.CTkButton(
            chk_row,
            text=i18n.t("rep_btn_preview", self.lang),
            height=26,
            width=120,
            corner_radius=7,
            fg_color=INPUT_BG,
            hover_color=BORDER,
            font=ctk.CTkFont("Segoe UI", 11),
            command=_refresh_preview,
        ).pack(side="right")

        btn_row = ctk.CTkFrame(dlg, fg_color="transparent")
        btn_row.pack(fill="x", padx=18, pady=(0, 14))

        def _send_github():
            t_str, b_str = _refresh_preview()
            if not title_var.get().strip() and not desc_box.get("1.0", "end-1c").strip():
                messagebox.showwarning("Thiếu nội dung", "Vui lòng nhập tiêu đề hoặc mô tả lỗi trước khi gửi.", parent=dlg)
                return
            try:
                reporter.open_github_issue_report(t_str, b_str)
                logging.getLogger("watchdog").info("🌐 Đã mở trang gửi báo cáo an toàn trên GitHub Issues.")
            except Exception as exc:
                messagebox.showerror("Lỗi", f"Không thể mở trình duyệt: {exc}", parent=dlg)

        def _copy_report():
            t_str, b_str = _refresh_preview()
            self.root.clipboard_clear()
            self.root.clipboard_append(f"{t_str}\n\n{b_str}")
            messagebox.showinfo("Đã copy", "Đã copy báo cáo đã làm sạch vào Clipboard!", parent=dlg)

        ctk.CTkButton(
            btn_row,
            text=i18n.t("rep_btn_github", self.lang),
            height=34,
            corner_radius=8,
            font=ctk.CTkFont("Segoe UI", 12, "bold"),
            fg_color=ACCENT,
            hover_color=ACCENT_HOVER,
            command=_send_github,
        ).pack(side="left")
        ctk.CTkButton(
            btn_row,
            text=i18n.t("rep_btn_copy", self.lang),
            height=34,
            corner_radius=8,
            fg_color=INPUT_BG,
            hover_color=BORDER,
            command=_copy_report,
        ).pack(side="left", padx=(8, 0))

        relay_url = reporter.get_effective_relay_url()
        if reporter.is_valid_https_relay_url(relay_url):
            direct_btn = ctk.CTkButton(
                btn_row,
                text=i18n.t("rep_btn_direct", self.lang),
                height=34,
                corner_radius=8,
                font=ctk.CTkFont("Segoe UI", 12, "bold"),
                fg_color=GREEN,
                hover_color=GREEN_HOVER,
                text_color="#052e16",
            )

            def _send_direct():
                t_str, b_str = _refresh_preview()
                if not title_var.get().strip() and not desc_box.get("1.0", "end-1c").strip():
                    messagebox.showwarning("Thiếu nội dung", "Vui lòng nhập tiêu đề hoặc mô tả lỗi.", parent=dlg)
                    return
                direct_btn.configure(state="disabled")

                def _w():
                    ok, msg = reporter.submit_relay_report(relay_url, t_str, b_str)
                    self.root.after(0, lambda: _done_direct(ok, msg))

                threading.Thread(target=_w, daemon=True).start()

            def _done_direct(ok: bool, msg: str):
                direct_btn.configure(state="normal")
                if ok:
                    messagebox.showinfo("Hoàn tất", msg, parent=dlg)
                else:
                    messagebox.showwarning("Không gửi được", msg, parent=dlg)

            direct_btn.configure(command=_send_direct)
            direct_btn.pack(side="left", padx=(8, 0))

        ctk.CTkButton(
            btn_row,
            text="Đóng",
            width=70,
            height=34,
            corner_radius=8,
            fg_color=INPUT_BG,
            hover_color=BORDER,
            command=dlg.destroy,
        ).pack(side="right")

    # ── AUTO ERROR / CRASH DETECTION HOOKS ───────────────────────
    def _install_crash_hooks(self) -> None:
        self._orig_sys_excepthook = sys.excepthook
        self._orig_threading_excepthook = getattr(threading, "excepthook", None)

        def _sys_hook(exc_type, exc_val, tb_obj):
            self._on_unexpected_exception("main_thread", exc_type, exc_val, tb_obj)
            if self._orig_sys_excepthook:
                try:
                    self._orig_sys_excepthook(exc_type, exc_val, tb_obj)
                except Exception:
                    pass

        def _thread_hook(args):
            self._on_unexpected_exception(f"thread:{getattr(args.thread, 'name', 'bg')}", args.exc_type, args.exc_value, args.exc_traceback)
            if self._orig_threading_excepthook:
                try:
                    self._orig_threading_excepthook(args)
                except Exception:
                    pass

        def _tk_callback_hook(exc_type, exc_val, tb_obj):
            self._on_unexpected_exception("ui_callback", exc_type, exc_val, tb_obj)

        sys.excepthook = _sys_hook
        if hasattr(threading, "excepthook"):
            threading.excepthook = _thread_hook
        self.root.report_callback_exception = _tk_callback_hook

    def _on_unexpected_exception(self, source: str, exc_type, exc_val, tb_obj) -> None:
        if self._closing or exc_type in (KeyboardInterrupt, SystemExit):
            return
        try:
            title, body, fp = reporter.build_exception_report(source, exc_type, exc_val, tb_obj)
        except Exception:
            return
        if not self._crash_tracker.should_report(fp):
            return

        try:
            logging.getLogger("watchdog").error(f"🐛 Tự phát hiện ngoại lệ ({source}): {exc_type.__name__}: {exc_val}")
        except Exception:
            pass

        if not self.auto_detect_errors_var.get():
            return

        summary = reporter.sanitize_untrusted_text(f"{getattr(exc_type, '__name__', 'Error')}: {exc_val}", 80, False)
        crash_info = {"title": title, "body": body, "fingerprint": fp, "summary": summary}

        try:
            self.root.after(0, self._show_detected_crash_banner, crash_info)
        except Exception:
            reporter.save_pending_crash(title, body, fp)

        relay_url = reporter.get_effective_relay_url()
        if relay_url and self.auto_send_relay_var.get():
            def _auto_send():
                ok, msg = reporter.submit_relay_report(relay_url, title, body)
                if ok:
                    try:
                        logging.getLogger("watchdog").info("📨 Đã tự động gửi báo cáo lỗi đã làm sạch về Relay.")
                    except Exception:
                        pass
                else:
                    try:
                        logging.getLogger("watchdog").warning(f"Relay từ chối/chưa gửi tự động: {msg}")
                    except Exception:
                        pass

            threading.Thread(target=_auto_send, daemon=True).start()

    def _show_detected_crash_banner(self, crash_info: dict) -> None:
        if self._closing:
            return
        self._latest_crash_report = crash_info
        msg = i18n.t("crash_banner_text", self.lang, summary=crash_info.get("summary", "Error"))
        self.crash_banner_lbl.configure(text=msg)
        self.crash_banner.grid(row=1, column=0, sticky="ew", pady=(0, 8))

    def _check_pending_crash(self) -> None:
        if self._closing or not self.auto_detect_errors_var.get():
            return
        pending = reporter.pop_pending_crash()
        if not pending:
            return
        summary = reporter.sanitize_untrusted_text(pending.get("title", "Startup Crash"), 80, False)
        crash_info = {
            "title": pending["title"],
            "body": pending["body"],
            "fingerprint": pending.get("fingerprint", ""),
            "summary": summary,
        }
        self._show_detected_crash_banner(crash_info)
        relay_url = reporter.get_effective_relay_url()
        if relay_url and self.auto_send_relay_var.get():
            threading.Thread(
                target=reporter.submit_relay_report,
                args=(relay_url, pending["title"], pending["body"]),
                daemon=True,
            ).start()

    def _open_detected_crash_report(self) -> None:
        if not self._latest_crash_report:
            self._open_report_dialog()
            return
        self._open_report_dialog(prefill_pair=(self._latest_crash_report["title"], self._latest_crash_report["body"]))

    def _poll_logs(self) -> None:
        if self._closing:
            return
        while not self.log_queue.empty():
            level, msg = self.log_queue.get_nowait()
            tag = level if level in ("INFO", "WARNING", "ERROR") else "INFO"
            self.log_box._textbox.insert("end", msg + "\n", tag)
            self.log_box._textbox.see("end")
        if not self._closing:
            self.root.after(150, self._poll_logs)

    def _on_close(self) -> None:
        self._closing = True
        if self.stop_event:
            self.stop_event.set()
        self._release_singleton_lock()
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
            self.tray_icon = None
        t = threading.Thread(target=self.discord_ctrl.stop, daemon=True)
        t.start()
        t.join(timeout=0.4)
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass
        os._exit(0)


def main() -> None:
    try:
        os.chdir(str(watchdog.BASE_DIR))
        wait_lock = 3.0 if "--wait-lock" in sys.argv else 0.0
        singleton_sock = acquire_singleton_lock(wait_sec=wait_lock)
        if singleton_sock is None:
            # Another Watchdog instance is already open (and was just signaled to focus)
            return
        root = ctk.CTk()
        WatchdogGUI(root, singleton_sock=singleton_sock)
        root.mainloop()
    except Exception as exc:
        import traceback

        err_txt = traceback.format_exc()
        crash_file = watchdog.BASE_DIR / "watchdog_crash.log"
        try:
            crash_file.write_text(err_txt, encoding="utf-8")
            t_str, b_str, fp = reporter.build_exception_report("main_startup", type(exc), exc, exc.__traceback__, err_txt)
            reporter.save_pending_crash(t_str, b_str, fp)
        except Exception:
            pass
        try:
            messagebox.showerror(
                "Roblox Watchdog - Startup Error",
                f"Không thể khởi động giao diện:\n{exc}\n\nChi tiết đã lưu tại: {crash_file}",
            )
        except Exception:
            print(err_txt, file=sys.stderr)
        raise


if __name__ == "__main__":
    main()
