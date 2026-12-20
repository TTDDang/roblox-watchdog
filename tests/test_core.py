from pathlib import Path
import sys
import tempfile
import unittest

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app_updater
import discord_bot
import gui
import i18n
import reporter
import roblox_updater
import watchdog


class TestRobloxUpdater(unittest.TestCase):
    def test_parse_manifest(self):
        sample = (
            "v0\n"
            "RobloxApp.zip\n"
            "2244677170700e59cd4807371a2fb96b\n"
            "142897635\n"
            "180424235\n"
            "shaders.zip\n"
            "abcdef0123456789abcdef0123456789\n"
            "1234\n"
            "5678\n"
        )
        pkgs = roblox_updater._parse_manifest(sample)
        self.assertEqual(
            pkgs,
            [
                ("RobloxApp.zip", "2244677170700e59cd4807371a2fb96b"),
                ("shaders.zip", "abcdef0123456789abcdef0123456789"),
            ],
        )

    def test_is_safe_roblox_dir(self):
        self.assertFalse(roblox_updater._is_safe_roblox_dir(Path("C:\\")))
        self.assertFalse(roblox_updater._is_safe_roblox_dir(Path("C:\\Windows")))
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            # Empty dedicated directory is safe
            self.assertTrue(roblox_updater._is_safe_roblox_dir(p))
            # Directory with random non-Roblox file is NOT safe
            (p / "notes.txt").write_text("hi", encoding="utf-8")
            self.assertFalse(roblox_updater._is_safe_roblox_dir(p))
            # Directory containing AppSettings.xml is safe
            (p / "AppSettings.xml").write_text("<Settings/>", encoding="utf-8")
            self.assertTrue(roblox_updater._is_safe_roblox_dir(p))

    def test_find_and_remove_custom_roblox_dir(self):
        orig_kill = roblox_updater.watchdog.kill_process_name
        roblox_updater.watchdog.kill_process_name = lambda *_a, **_k: None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                ver_dir = Path(tmp) / "CustomLocation" / "version-abc123"
                ver_dir.mkdir(parents=True)
                exe_path = ver_dir / "RobloxPlayerBeta.exe"
                exe_path.write_bytes(b"MZ")
                (ver_dir / "AppSettings.xml").write_text("<Settings/>", encoding="utf-8")

                found = roblox_updater.find_installed_roblox_dirs(str(exe_path))
                self.assertIn(ver_dir.resolve(), found)

                removed, errs = roblox_updater.remove_roblox_versions([ver_dir])
                self.assertEqual(removed, 1)
                self.assertEqual(errs, [])
                self.assertFalse(ver_dir.exists())

                # Non-Roblox folder should be refused safely
                unsafe_dir = Path(tmp) / "RandomUserFolder"
                unsafe_dir.mkdir()
                (unsafe_dir / "important.txt").write_text("keep", encoding="utf-8")
                removed2, errs2 = roblox_updater.remove_roblox_versions([unsafe_dir])
                self.assertEqual(removed2, 0)
                self.assertEqual(len(errs2), 1)
                self.assertTrue((unsafe_dir / "important.txt").exists())
        finally:
            roblox_updater.watchdog.kill_process_name = orig_kill

    def test_resolve_roblox_target_dir_supports_new_empty_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Existing directory without exe yet
            empty_dir = Path(tmp) / "BrandNewRoblox"
            empty_dir.mkdir()
            d1, e1 = roblox_updater.resolve_roblox_target_dir(str(empty_dir))
            self.assertEqual(d1, empty_dir)
            self.assertEqual(e1, empty_dir / roblox_updater.watchdog.ROBLOX_PROCESS)

            # Non-existent folder path (no suffix)
            future_dir = Path(tmp) / "NotCreatedYet"
            d2, e2 = roblox_updater.resolve_roblox_target_dir(str(future_dir))
            self.assertEqual(d2, future_dir)
            self.assertEqual(e2, future_dir / roblox_updater.watchdog.ROBLOX_PROCESS)

            # Full exe path
            exe_p = empty_dir / "RobloxPlayerBeta.exe"
            d3, e3 = roblox_updater.resolve_roblox_target_dir(str(exe_p))
            self.assertEqual(d3, empty_dir)
            self.assertEqual(e3, exe_p)


class TestVisionAndGrid(unittest.TestCase):
    def test_find_vn_popup_close_pos_ignores_white_titlebar(self):
        # 1920x1080 dark screen with white 30px titlebar + centered 600px white popup + dark X at (690, 62)
        img = Image.new("RGB", (1920, 1080), (60, 60, 60))
        d = ImageDraw.Draw(img)
        d.rectangle([0, 0, 1919, 30], fill=(255, 255, 255))  # Windows titlebar
        d.rectangle([660, 38, 1260, 1000], fill=(255, 255, 255))  # Centered popup
        d.line([(682, 54), (698, 70)], fill=(20, 20, 20), width=3)  # Dark X icon
        d.line([(682, 70), (698, 54)], fill=(20, 20, 20), width=3)

        pos = watchdog.find_vn_popup_close_pos(img)
        self.assertIsNotNone(pos)
        cx, cy = pos
        self.assertAlmostEqual(cx, 690, delta=4)
        self.assertAlmostEqual(cy, 62, delta=4)

    def test_find_vn_popup_close_pos_works_on_compact_laptop_1280x720(self):
        # On 1280x720 (or 1080p@150% DPI), 640px wide popup is 50% of width and starts lower (~85px)
        img = Image.new("RGB", (1280, 720), (50, 50, 50))
        d = ImageDraw.Draw(img)
        d.rectangle([320, 85, 960, 680], fill=(248, 248, 248))
        # Dark X in top-right corner at (935, 108)
        d.line([(928, 101), (942, 115)], fill=(30, 30, 30), width=3)
        d.line([(928, 115), (942, 101)], fill=(30, 30, 30), width=3)

        pos = watchdog.find_vn_popup_close_pos(img)
        self.assertIsNotNone(pos)
        cx, cy = pos
        self.assertAlmostEqual(cx, 935, delta=5)
        self.assertAlmostEqual(cy, 108, delta=5)

    def test_draw_coordinate_grid(self):
        src = Image.new("RGB", (800, 600), (20, 20, 30))
        out = discord_bot.draw_coordinate_grid(src, step=200)
        self.assertEqual(out.size, (800, 600))
        self.assertEqual(out.mode, "RGB")


class TestTimerSpec(unittest.TestCase):
    def test_parse_minutes(self):
        secs, desc = gui.WatchdogGUI.parse_timer_spec(None, "45")
        self.assertEqual(secs, 45 * 60)
        self.assertIn("45", desc)

    def test_parse_clock_time(self):
        secs, desc = gui.WatchdogGUI.parse_timer_spec(None, "07:30")
        self.assertGreaterEqual(secs, 30)
        self.assertLessEqual(secs, 24 * 3600)
        self.assertIn("07:30", desc)

    def test_parse_invalid(self):
        with self.assertRaises(ValueError):
            gui.WatchdogGUI.parse_timer_spec(None, "0")
        with self.assertRaises(ValueError):
            gui.WatchdogGUI.parse_timer_spec(None, "25:99")


class TestI18n(unittest.TestCase):
    def test_all_five_languages_complete(self):
        self.assertEqual(set(i18n.LANGUAGES.keys()), {"vi", "en", "zh", "es", "pt"})
        base_keys = set(i18n.TRANSLATIONS["en"].keys())
        for code in i18n.LANGUAGES:
            self.assertEqual(set(i18n.TRANSLATIONS[code].keys()), base_keys, f"Missing keys in {code}")
            self.assertTrue(i18n.t("btn_start", lang=code))


class TestRobloxOnlyMode(unittest.TestCase):
    def test_is_roblox_only_flag(self):
        self.assertFalse(watchdog.is_roblox_only({}))
        self.assertFalse(watchdog.is_roblox_only({"roblox_only_mode": False}))
        self.assertTrue(watchdog.is_roblox_only({"roblox_only_mode": True}))


class TestAgentActions(unittest.TestCase):
    def test_parse_agent_actions(self):
        sample = "Mình thấy nút rồi.\n[CLICK: 1850, 420]\n[KEY: space]\n[SCROLL: 960, 540, -5]\n[SCROLL: 3]\n[CLICK: 9999, -10]"
        parsed = discord_bot.parse_agent_actions(sample, max_w=1920, max_h=1080)
        self.assertEqual(
            parsed,
            [
                ("CLICK", (1850, 420)),
                ("KEY", ("space",)),
                ("SCROLL", (960, 540, -5)),
                ("SCROLL", (None, None, 3)),
                ("CLICK", (1919, 0)),
            ],
        )

    def test_extract_interaction_text(self):
        payload = {
            "id": "v1_abc",
            "steps": [
                {"type": "thought", "summary": [{"type": "text", "text": "thinking"}]},
                {"type": "model_output", "content": [{"type": "text", "text": "Hello "}, {"type": "text", "text": "[CLICK: 100, 200]"}]},
            ],
        }
        self.assertEqual(discord_bot.extract_interaction_text(payload), "Hello [CLICK: 100, 200]")


class TestCrossPlatform(unittest.TestCase):
    def test_os_flags_and_subprocess_flags(self):
        active_count = sum(bool(x) for x in (watchdog.IS_WINDOWS, watchdog.IS_MACOS, watchdog.IS_LINUX))
        self.assertEqual(active_count, 1)
        self.assertIsInstance(watchdog.SUBPROCESS_FLAGS, int)
        if not watchdog.IS_WINDOWS:
            self.assertEqual(watchdog.SUBPROCESS_FLAGS, 0)

    def test_ram_usage_string_format(self):
        ram = discord_bot.get_ram_usage_str()
        self.assertIsInstance(ram, str)
        self.assertTrue(len(ram) >= 1)

    def test_get_running_processes_returns_dict(self):
        procs = watchdog.get_running_processes()
        self.assertIsInstance(procs, dict)
        self.assertGreater(len(procs), 0)
        sample_name, sample_pids = next(iter(procs.items()))
        self.assertIsInstance(sample_name, str)
        self.assertIsInstance(sample_pids, list)


class TestAppUpdater(unittest.TestCase):
    def test_parse_and_bump_semver(self):
        self.assertGreater(app_updater.parse_semver("1.2.1"), app_updater.parse_semver("1.2.0"))
        self.assertGreater(app_updater.parse_semver("v2.0.0"), app_updater.parse_semver("1.9.9"))
        self.assertEqual(app_updater.parse_semver("1.2"), (1, 2, 0))
        self.assertEqual(app_updater.bump_patch_version("1.2.0"), "1.2.1")

    def test_protected_relpaths(self):
        self.assertTrue(app_updater._is_protected_relpath(("config.json",), "config.json"))
        self.assertTrue(app_updater._is_protected_relpath((".venv", "Scripts", "python.exe"), "python.exe"))
        self.assertTrue(app_updater._is_protected_relpath(("captures", "a.png"), "a.png"))
        self.assertTrue(app_updater._is_protected_relpath(("watchdog.log",), "watchdog.log"))
        self.assertFalse(app_updater._is_protected_relpath(("gui.py",), "gui.py"))
        self.assertFalse(app_updater._is_protected_relpath(("version.json",), "version.json"))

    def test_local_version_readable(self):
        info = app_updater.get_local_version_info()
        self.assertRegex(info["version"], r"^\d+\.\d+\.\d+$")


class TestResponsiveLayout(unittest.TestCase):
    def test_calc_initial_geometry_scales_with_screen(self):
        # 1280x720 (e.g. 1080p at 150% DPI or small laptop) must fit comfortably inside screen
        w, h, x, y, mw, mh = gui.WatchdogGUI._calc_initial_geometry(1280, 720)
        self.assertLessEqual(w, 1240)
        self.assertLessEqual(h, 660)
        self.assertGreaterEqual(x, 0)
        self.assertGreaterEqual(y, 0)
        self.assertLess(mw, w)
        self.assertLess(mh, h)

        # 2560x1440 screen caps at comfortable desktop size
        w2, h2, *_ = gui.WatchdogGUI._calc_initial_geometry(2560, 1440)
        self.assertEqual((w2, h2), (1020, 690))

    def test_responsive_columns_breakpoints(self):
        self.assertEqual(gui.WatchdogGUI._responsive_columns(1020), (4, 3, 2))
        self.assertEqual(gui.WatchdogGUI._responsive_columns(820), (2, 2, 2))
        self.assertEqual(gui.WatchdogGUI._responsive_columns(680), (2, 2, 1))


class TestSafeReporter(unittest.TestCase):
    def test_sanitize_blocks_malware_vectors_and_secrets(self):
        fake_token = ".".join(["M" * 24, "AbCdEf", "x" * 27])
        dirty = (
            "\x1b[31mFAKE\x1b[0m \u202eevil.exe\u202c\n"
            f"Token: {fake_token}\n"
            "Key: " + "AIza" + "SyDummyTestKey1234567890abcdefg\n"
            "Webhook: " + "https://discord.com/api/" + "webhooks/123456789/secretTokenHere\n"
            "Path: C:\\Users\\VictimName\\Desktop\\secret.txt\n"
            "UNC: \\\\192.168.1.99\\share\\dropper.exe\n"
            "URI: javascript:alert(1) ms-msdt:/id file:///C:/bad.bat\n"
            "Link: https://evil-dropper.example/payload.exe\n"
            "Mention: @everyone ```injected```\n"
            "=CMD|' /C calc'!A0\n"
            "Blob: " + ("A" * 140)
        )
        clean = reporter.sanitize_untrusted_text(dirty, max_len=3000)
        self.assertNotIn("\x1b", clean)
        self.assertNotIn("\u202e", clean)
        self.assertIn("[REDACTED-TOKEN]", clean)
        self.assertIn("[REDACTED-API-KEY]", clean)
        self.assertIn("[REDACTED-WEBHOOK]", clean)
        self.assertIn("C:\\Users\\<USER>", clean)
        self.assertNotIn("VictimName", clean)
        self.assertIn("[BLOCKED-UNC-PATH]", clean)
        self.assertIn("[BLOCKED-URI]:", clean)
        self.assertIn("hxxps://evil-dropper.example/payload.exe", clean)
        self.assertNotIn("https://evil-dropper", clean)
        self.assertNotIn("@everyone", clean)
        self.assertNotIn("```", clean)
        self.assertIn("'=CMD|", clean)
        self.assertIn("[REDACTED-BLOB]", clean)

    def test_relay_url_must_be_public_https(self):
        self.assertFalse(reporter.is_valid_https_relay_url(""))
        self.assertFalse(reporter.is_valid_https_relay_url("http://example.com/hook"))
        self.assertFalse(reporter.is_valid_https_relay_url("https://localhost/hook"))
        self.assertFalse(reporter.is_valid_https_relay_url("file:///C:/Windows/System32"))
        self.assertTrue(reporter.is_valid_https_relay_url("https://relay.example.com/report"))

    def test_build_github_issue_url_valid_https(self):
        title, body = reporter.build_sanitized_report("Bug", "Crash test", "Test https://evil.test/x", include_logs=False)
        url = reporter.build_github_issue_url(title, body)
        self.assertTrue(url.startswith("https://github.com/TTDDang/roblox-watchdog/issues/new?"))
        self.assertIn("hxxps%3A%2F%2Fevil.test", url)


class TestSingleInstanceAndStartup(unittest.TestCase):
    def test_singleton_lock_rejects_second_instance_and_signals_show(self):
        import socket

        # Find a free loopback test port first
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        test_port = probe.getsockname()[1]
        probe.close()

        lock1 = gui.acquire_singleton_lock(port=test_port, wait_sec=0.0)
        self.assertIsNotNone(lock1)
        try:
            lock2 = gui.acquire_singleton_lock(port=test_port, wait_sec=0.0)
            self.assertIsNone(lock2)
            lock1.settimeout(1.0)
            conn, _ = lock1.accept()
            with conn:
                msg = conn.recv(32)
            self.assertEqual(msg, b"SHOW\n")
        finally:
            lock1.close()

    def test_build_windows_startup_parts_respects_minimized(self):
        pyw_a, script_a, cmd_vis = gui.WatchdogGUI._build_windows_startup_parts(minimized=False)
        pyw_b, script_b, cmd_min = gui.WatchdogGUI._build_windows_startup_parts(minimized=True)
        self.assertTrue(script_a.name == "gui.py" and script_a == script_b)
        self.assertEqual(pyw_a, pyw_b)
        self.assertNotIn("--minimized", cmd_vis)
        self.assertIn("--minimized", cmd_min)

    def test_delete_win_startup_task_reports_denied_without_uac(self):
        import types

        orig_run = gui.subprocess.run
        calls = []

        def _fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "/Query" in cmd:
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")
            return types.SimpleNamespace(returncode=1, stdout="", stderr="ERROR: Access is denied.")

        gui.subprocess.run = _fake_run
        try:
            ok = gui.WatchdogGUI._delete_win_startup_task(None, "RobloxWatchdog", prompt_uac=False)
            self.assertFalse(ok)
            self.assertTrue(any("/Delete" in c for c in calls))
        finally:
            gui.subprocess.run = orig_run


class TestAutoCrashDetection(unittest.TestCase):
    def test_build_exception_report_sanitizes_and_fingerprints(self):
        fake_tb = 'Traceback (most recent call last):\n  File "C:\\Users\\Alice\\app\\gui.py", line 42, in run\nValueError: bad token ' + "AIza" + "SyTest1234567890abcdefghijklmno"
        title, body, fp = reporter.build_exception_report("ui_callback", ValueError, "boom", tb_text_override=fake_tb)
        self.assertTrue(title.startswith("[Auto-Crash] ValueError:"))
        self.assertIn("C:\\Users\\<USER>", body)
        self.assertNotIn("Alice", body)
        self.assertIn("[REDACTED-API-KEY]", body)
        self.assertEqual(len(fp), 12)

        # Identical top frame yields identical fingerprint
        _, _, fp2 = reporter.build_exception_report("ui_callback", ValueError, "boom2", tb_text_override=fake_tb)
        self.assertEqual(fp, fp2)

    def test_crash_tracker_cooldown_and_pending_crash_roundtrip(self):
        tracker = reporter.AutoCrashTracker(cooldown_sec=300)
        self.assertTrue(tracker.should_report("abc123def456"))
        self.assertFalse(tracker.should_report("abc123def456"))
        self.assertTrue(tracker.should_report("zzz999888777"))

        orig_path = reporter.PENDING_CRASH_PATH
        with tempfile.TemporaryDirectory() as tmp:
            reporter.PENDING_CRASH_PATH = Path(tmp) / "pending.json"
            try:
                reporter.save_pending_crash("[Auto-Crash] Test", "Safe body", "fp1234")
                popped = reporter.pop_pending_crash()
                self.assertIsNotNone(popped)
                self.assertEqual(popped["fingerprint"], "fp1234")
                self.assertIsNone(reporter.pop_pending_crash())
            finally:
                reporter.PENDING_CRASH_PATH = orig_path


class TestWatchdogReliability(unittest.TestCase):
    def test_spawn_process_or_open_falls_back_on_winerror740(self):
        import logging

        orig_popen = watchdog.subprocess.Popen
        orig_open = watchdog.open_path
        opened = []

        def _fake_popen(*_a, **_k):
            raise OSError("The requested operation requires elevation")

        watchdog.subprocess.Popen = _fake_popen
        watchdog.open_path = lambda target: opened.append(str(target))
        try:
            pid = watchdog._spawn_process_or_open(["C:\\fake\\tool.exe"], "C:\\fake", "C:\\fake\\tool.exe", logging.getLogger("watchdog"))
            self.assertIsNone(pid)
            self.assertEqual(opened, ["C:\\fake\\tool.exe"])
        finally:
            watchdog.subprocess.Popen = orig_popen
            watchdog.open_path = orig_open

    def test_run_watchdog_resets_status_on_startup_config_error(self):
        orig_load = watchdog.load_config
        orig_procs = watchdog.get_running_processes
        statuses = []

        watchdog.load_config = lambda: {
            "roblox_exe_path": "C:\\NonExistentFolder12345\\RobloxPlayerBeta.exe",
            "check_roblox_update": False,
            "launch_on_start": True,
            "roblox_only_mode": True,
            "wait_for_network": False,
        }
        watchdog.get_running_processes = lambda: {}
        try:
            watchdog.run_watchdog(
                on_status=lambda txt, st: statuses.append((txt, st)),
            )
            self.assertTrue(statuses)
            self.assertEqual(statuses[-1][1], "stopped")
        finally:
            watchdog.load_config = orig_load
            watchdog.get_running_processes = orig_procs

    def test_clean_path_and_companion_matching(self):
        self.assertEqual(watchdog._clean_path_str('  "C:\\Tools\\MyApp.exe"  '), "C:\\Tools\\MyApp.exe")
        self.assertFalse(watchdog._is_placeholder_app_path("D:\\CompanionApp\\RealExecutor.exe"))
        self.assertTrue(watchdog._is_placeholder_app_path("C:\\Path\\To\\CompanionApp.exe"))
        self.assertEqual(
            watchdog._resolve_app_proc_name({"my_app_path": '"D:\\Tools\\Loader.exe"', "my_app_process_name": "CompanionApp.exe"}),
            "loader.exe",
        )
        self.assertTrue(
            watchdog._match_attach_window(
                pid=100, title="Real Window", target_title="companionapp",
                target_pid=100, app_pids=set(), app_stem="loader",
            )
        )
        self.assertTrue(
            watchdog._match_attach_window(
                pid=999, title="Loader UI", target_title="",
                target_pid=None, app_pids=set(), app_stem="loader",
            )
        )


class TestMultiDeviceDiscord(unittest.TestCase):
    def test_device_matches_and_routing(self):
        self.assertTrue(discord_bot.device_matches("laptop", "Laptop-Win11"))
        self.assertTrue(discord_bot.device_matches("Desktop", "Desktop"))
        self.assertFalse(discord_bot.device_matches("Desktop", "Laptop-Win11"))

        ctrl = discord_bot.DiscordController(None)
        ctrl.channel_id = 111111

        desktop_cfg = {"device_name": "Desktop", "discord_primary_slash": True}
        laptop_cfg = {"device_name": "Laptop", "discord_primary_slash": False}

        # 1. Per-channel isolation: command in channel 222222 ignored by controller bound to 111111
        self.assertFalse(ctrl.should_handle_interaction(222222, target_device=None, cfg=desktop_cfg))
        # Matching channel handled by primary
        self.assertTrue(ctrl.should_handle_interaction(111111, target_device=None, cfg=desktop_cfg))
        # Non-primary ignores untagged slash commands even on same channel
        self.assertFalse(ctrl.should_handle_interaction(111111, target_device=None, cfg=laptop_cfg))

        # 2. Explicit `may` selector routes exclusively to matching device
        self.assertFalse(ctrl.should_handle_interaction(111111, target_device="Laptop", cfg=desktop_cfg))
        self.assertTrue(ctrl.should_handle_interaction(111111, target_device="Laptop", cfg=laptop_cfg))


if __name__ == "__main__":
    unittest.main()
