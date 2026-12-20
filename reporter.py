import hashlib
import json
import os
from pathlib import Path
import platform
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

import app_updater
import watchdog

GITHUB_ISSUES_NEW_URL = f"https://github.com/{app_updater.GITHUB_OWNER}/{app_updater.GITHUB_REPO}/issues/new"
PENDING_CRASH_PATH = watchdog.BASE_DIR / "pending_crash_report.json"

# Author can optionally set a public HTTPS Cloudflare Worker relay URL here later
# (NEVER put a raw Discord webhook or bot token in public source code!)
DEFAULT_FEEDBACK_RELAY_URL = ""

# Strict limits so payloads cannot exhaust memory, terminal buffers, or URL limits
MAX_TITLE_LEN = 120
MAX_DESC_LEN = 1500
MAX_LOG_LINES = 25
MAX_LOG_CHARS = 1400
MAX_REPORT_CHARS = 3500
RELAY_COOLDOWN_SEC = 60

# Regexes for redaction & malware/injection defense
_ANSI_ESC_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~]|\][^\x07\x1B]*(?:\x07|\x1B\\))")
_BIDI_AND_ZW_RE = re.compile(r"[\u200B-\u200F\u202A-\u202E\u2060-\u206F\uFEFF]")
_DISCORD_WEBHOOK_RE = re.compile(r"https?://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/[^\s\]\)\"'>]+", re.IGNORECASE)
_DISCORD_TOKEN_RE = re.compile(r"\b[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{6,8}\.[A-Za-z0-9_-]{20,}\b")
_GOOGLE_API_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b")
_GITHUB_TOKEN_RE = re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{16,}\b")
_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9\-._~+/]+=*")
_WIN_USER_PATH_RE = re.compile(r"([A-Za-z]:\\Users\\)([^\\/\r\n\"']+)", re.IGNORECASE)
_UNIX_USER_PATH_RE = re.compile(r"(/(?:Users|home)/)([^/\r\n\"']+)")
_UNC_PATH_RE = re.compile(r"(?<![A-Za-z0-9:])\\\\[A-Za-z0-9_.-]+(?:\\[^\s\]\)\"']+)+")
_DANGEROUS_SCHEME_RE = re.compile(
    r"(?i)\b(?:javascript|vbscript|data|file|ms-msdt|ms-appinstaller|search-ms|mhtml)\s*:"
)
_HTTP_URL_RE = re.compile(r"\b(https?)://([^\s\]\)\"'>]+)", re.IGNORECASE)
_LONG_BASE64_RE = re.compile(r"(?<![A-Za-z0-9_/-])[A-Za-z0-9+/]{120,}={0,2}(?![A-Za-z0-9_/-])")
_MENTION_RE = re.compile(r"@(everyone|here)\b|<@!?\d+>|<@&\d+>", re.IGNORECASE)

_ALLOWED_SAFE_HOSTS = (
    "github.com/TTDDang/roblox-watchdog",
    "setup.rbxcdn.com/",
)

_last_relay_send_ts: float = 0.0


def redact_sensitive_info(text: str) -> str:
    """Scrub tokens, webhooks, API keys, and local OS usernames from untrusted logs/text."""
    if not text:
        return ""
    s = _DISCORD_WEBHOOK_RE.sub("[REDACTED-WEBHOOK]", text)
    s = _DISCORD_TOKEN_RE.sub("[REDACTED-TOKEN]", s)
    s = _GOOGLE_API_KEY_RE.sub("[REDACTED-API-KEY]", s)
    s = _GITHUB_TOKEN_RE.sub("[REDACTED-GH-TOKEN]", s)
    s = _BEARER_RE.sub(r"\1[REDACTED-BEARER]", s)
    s = _WIN_USER_PATH_RE.sub(r"\1<USER>", s)
    s = _UNIX_USER_PATH_RE.sub(r"\1<USER>", s)
    return s


def _defang_urls(text: str) -> str:
    def _repl(match: re.Match) -> str:
        scheme = match.group(1).lower()
        rest = match.group(2)
        for allowed in _ALLOWED_SAFE_HOSTS:
            if rest.lower().startswith(allowed.lower()):
                return f"{scheme}://{rest}"
        defanged = "hxxps" if scheme == "https" else "hxxp"
        return f"{defanged}://{rest}"

    return _HTTP_URL_RE.sub(_repl, text)


def sanitize_untrusted_text(text: str, max_len: int = MAX_DESC_LEN, allow_newlines: bool = True) -> str:
    """Sanitize arbitrary user text/logs to pure safe plain text.

    Defenses applied:
    - Strip ANSI/VT terminal escapes, NUL bytes, non-printable control chars, and Unicode bidi overrides
    - Redact Discord webhooks, bot tokens, Gemini/GitHub API keys, and OS user paths
    - Block UNC paths (`\\\\host\\share`), dangerous URI schemes (`javascript:`, `file://`, `ms-msdt:`, `data:`)
    - Defang untrusted external HTTP/HTTPS links (`hxxp://` / `hxxps://`) to prevent phishing/malware links
    - Neutralize embedded base64 blobs (`>=120` chars), Discord mentions, and triple backticks
    """
    if not text:
        return ""

    s = str(text)
    s = _ANSI_ESC_RE.sub("", s)
    s = _BIDI_AND_ZW_RE.sub("", s)
    s = redact_sensitive_info(s)
    s = _UNC_PATH_RE.sub("[BLOCKED-UNC-PATH]", s)
    s = _DANGEROUS_SCHEME_RE.sub("[BLOCKED-URI]:", s)
    s = _defang_urls(s)
    s = _LONG_BASE64_RE.sub("[REDACTED-BLOB]", s)
    s = _MENTION_RE.sub("[mention]", s)
    # Prevent breaking out of Markdown fenced code blocks
    s = s.replace("```", "` ` `")

    cleaned_chars: list[str] = []
    for ch in s:
        code = ord(ch)
        if ch in ("\n", "\t"):
            cleaned_chars.append(ch if allow_newlines else " ")
        elif ch == "\r":
            continue
        elif code < 32 or code == 127:
            continue
        else:
            cleaned_chars.append(ch)
    out = "".join(cleaned_chars).strip()

    # Defuse spreadsheet formula injection prefix if pasted into CSV/issue tables
    safe_lines: list[str] = []
    for line in out.splitlines():
        if line.startswith(("=CMD|", "=HYPERLINK(", "+CMD|", "-CMD|", "@SUM(")):
            line = "'" + line
        safe_lines.append(line)
    out = "\n".join(safe_lines) if allow_newlines else " ".join(safe_lines)

    if len(out) > max_len:
        out = out[: max(0, max_len - 3)].rstrip() + "..."
    return out


def collect_safe_diagnostics(include_logs: bool = True) -> dict:
    """Collect strictly non-sensitive environment metadata and redacted recent log lines."""
    app_ver = app_updater.get_local_version_info().get("version", "0.0.0")
    cfg = {}
    try:
        cfg = watchdog.load_config()
    except Exception:
        cfg = {}

    env_info = {
        "app_version": app_ver,
        "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "python": platform.python_version(),
        "language": str(cfg.get("language", "vi")),
        "roblox_only_mode": bool(cfg.get("roblox_only_mode", False)),
        "check_roblox_update": bool(cfg.get("check_roblox_update", True)),
    }

    log_tail = ""
    if include_logs and watchdog.LOG_PATH.exists():
        try:
            raw_lines = watchdog.LOG_PATH.read_text(encoding="utf-8", errors="ignore").splitlines()
            tail = "\n".join(raw_lines[-MAX_LOG_LINES:])
            log_tail = sanitize_untrusted_text(tail, max_len=MAX_LOG_CHARS, allow_newlines=True)
        except Exception:
            log_tail = ""

    return {"env": env_info, "logs": log_tail}


def build_sanitized_report(
    category: str,
    title: str,
    description: str,
    include_logs: bool = True,
) -> tuple[str, str]:
    """Build a strictly plain-text, sanitized (title, markdown_body) report."""
    safe_cat = sanitize_untrusted_text(category or "Bug", max_len=32, allow_newlines=False) or "Bug"
    safe_title = sanitize_untrusted_text(title or "User Report", max_len=MAX_TITLE_LEN, allow_newlines=False)
    if not safe_title:
        safe_title = "User Report"
    full_title = f"[{safe_cat}] {safe_title}"[:MAX_TITLE_LEN]

    safe_desc = sanitize_untrusted_text(description, max_len=MAX_DESC_LEN, allow_newlines=True)
    if not safe_desc:
        safe_desc = "(Không có mô tả chi tiết)"

    diag = collect_safe_diagnostics(include_logs=include_logs)
    env = diag["env"]

    parts = [
        f"### {safe_cat}",
        safe_desc,
        "",
        "### Environment (Auto-Sanitized)",
        f"- App Version: `v{env['app_version']}`",
        f"- OS: `{env['os']}` | Python: `{env['python']}`",
        f"- Mode: `roblox_only={env['roblox_only_mode']}` | `lang={env['language']}`",
    ]
    if include_logs and diag["logs"]:
        parts.extend(["", "### Recent Redacted Logs", "```text", diag["logs"], "```"])

    body = "\n".join(parts)
    if len(body) > MAX_REPORT_CHARS:
        body = body[: MAX_REPORT_CHARS - 20].rstrip() + "\n...(truncated)"
    return full_title, body


def build_github_issue_url(title: str, body: str) -> str:
    """Build a safe GitHub Issue creation URL with sanitized query parameters."""
    params = urllib.parse.urlencode({"title": title[:MAX_TITLE_LEN], "body": body[:2400]})
    return f"{GITHUB_ISSUES_NEW_URL}?{params}"


def open_github_issue_report(title: str, body: str) -> str:
    """Open the pre-filled sanitized GitHub Issue page in the default browser."""
    url = build_github_issue_url(title, body)
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.netloc != "github.com":
        raise ValueError("Refused unsafe report destination URL")
    webbrowser.open(url, new=2)
    return url


def is_valid_https_relay_url(url: str) -> bool:
    """Allow only HTTPS endpoints (never file://, http://, or local loopback) for optional report relay."""
    raw = (url or "").strip()
    if not raw:
        return False
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme != "https" or not parsed.netloc:
        return False
    host = (parsed.hostname or "").lower()
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
        return False
    return True


def submit_relay_report(relay_url: str, title: str, body: str) -> tuple[bool, str]:
    """Optional HTTPS-only JSON plain-text report submission (no binary attachments, rate-limited)."""
    global _last_relay_send_ts
    if not is_valid_https_relay_url(relay_url):
        return False, "URL relay không hợp lệ (chỉ chấp nhận HTTPS công khai)."

    now = time.time()
    wait = int(RELAY_COOLDOWN_SEC - (now - _last_relay_send_ts))
    if wait > 0:
        return False, f"Vui lòng đợi {wait}s trước khi gửi báo cáo tiếp theo."

    payload = {
        "content": f"📩 **{sanitize_untrusted_text(title, MAX_TITLE_LEN, False)}**\n{body}"[:1950],
        "allowed_mentions": {"parse": []},
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        relay_url.strip(),
        data=data,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "RobloxWatchdog-Reporter/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            if 200 <= resp.status < 300:
                _last_relay_send_ts = time.time()
                return True, "Đã gửi báo cáo văn bản an toàn thành công!"
            return False, f"Server trả về HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP Error {exc.code}"
    except Exception as exc:
        return False, str(exc)


def get_effective_relay_url(cfg: dict | None = None) -> str:
    """Return configured HTTPS relay URL (or author's public relay URL if set)."""
    if cfg is None:
        try:
            cfg = watchdog.load_config()
        except Exception:
            cfg = {}
    url = (cfg.get("feedback_relay_url") or DEFAULT_FEEDBACK_RELAY_URL or "").strip()
    return url if is_valid_https_relay_url(url) else ""


def compute_error_fingerprint(exc_type_name: str, tb_text: str) -> str:
    """Generate a short deterministic hash for deduplicating identical crashes."""
    lines = [ln.strip() for ln in (tb_text or "").splitlines() if "File " in ln]
    top_frame = lines[-1] if lines else ""
    top_frame = redact_sensitive_info(top_frame)
    sig = f"{exc_type_name}|{top_frame}"
    return hashlib.sha256(sig.encode("utf-8", errors="ignore")).hexdigest()[:12]


def build_exception_report(
    source: str,
    exc_type: type[BaseException] | str,
    exc_value: BaseException | str,
    tb_obj=None,
    tb_text_override: str = "",
) -> tuple[str, str, str]:
    """Convert an unexpected Python exception/traceback into a sanitized (title, body, fingerprint)."""
    type_name = exc_type if isinstance(exc_type, str) else getattr(exc_type, "__name__", "Error")
    raw_tb = tb_text_override or "".join(
        traceback.format_exception(
            exc_type if not isinstance(exc_type, str) else Exception,
            exc_value if isinstance(exc_value, BaseException) else Exception(str(exc_value)),
            tb_obj,
        )
    )
    fp = compute_error_fingerprint(type_name, raw_tb)
    sanitized_tb = sanitize_untrusted_text(raw_tb, max_len=1100, allow_newlines=True)
    desc = (
        f"Watchdog auto-detected an unhandled `{sanitize_untrusted_text(type_name, 60, False)}` "
        f"in `{sanitize_untrusted_text(source, 40, False)}` (`#{fp}`):\n\n"
        f"```text\n{sanitized_tb}\n```"
    )
    title, body = build_sanitized_report(
        category="Auto-Crash",
        title=f"{type_name}: {sanitize_untrusted_text(str(exc_value), 70, False)}",
        description=desc,
        include_logs=True,
    )
    return title, body, fp


def save_pending_crash(title: str, body: str, fingerprint: str) -> None:
    """Persist a sanitized crash report so the next launch can notify/send after a fatal crash."""
    try:
        payload = {
            "title": sanitize_untrusted_text(title, MAX_TITLE_LEN, False),
            "body": sanitize_untrusted_text(body, MAX_REPORT_CHARS, True),
            "fingerprint": str(fingerprint)[:16],
            "ts": int(time.time()),
        }
        PENDING_CRASH_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def pop_pending_crash() -> dict | None:
    """Read and clear any sanitized crash report saved from a previous fatal exit."""
    if not PENDING_CRASH_PATH.exists():
        return None
    try:
        data = json.loads(PENDING_CRASH_PATH.read_text(encoding="utf-8"))
        PENDING_CRASH_PATH.unlink(missing_ok=True)
        if isinstance(data, dict) and data.get("title") and data.get("body"):
            return data
    except Exception:
        try:
            PENDING_CRASH_PATH.unlink(missing_ok=True)
        except Exception:
            pass
    return None


class AutoCrashTracker:
    """Thread-safe deduplication & cooldown tracker so identical exceptions don't spam."""

    def __init__(self, cooldown_sec: int = 300) -> None:
        self.cooldown_sec = max(30, cooldown_sec)
        self._seen: dict[str, float] = {}

    def should_report(self, fingerprint: str) -> bool:
        now = time.time()
        last = self._seen.get(fingerprint)
        if last is not None and (now - last) < self.cooldown_sec:
            return False
        self._seen[fingerprint] = now
        return True
