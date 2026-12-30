#!/usr/bin/env python3
"""
Nexus Flow - Configuration, Security Tokens, OS Integration & Validation.
"""
import ctypes
from ctypes import wintypes
import datetime
import json
import logging
import logging.handlers
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from PIL import Image, ImageDraw

try:
    import winsound
    HAS_WINSOUND = True
except ImportError:
    HAS_WINSOUND = False

# ==============================================================================
# PATHS & LOGGING
# ==============================================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPT_PATH = os.path.join(BASE_DIR, "nexus_flow.py")
STATIC_DIR = os.path.join(BASE_DIR, "static")
DATA_DIR = os.path.join(BASE_DIR, "nexus_flow_data")
BACKUP_DIR = os.path.join(DATA_DIR, "backups")
EXPORT_DIR = os.path.join(DATA_DIR, "exports")

for _d in (STATIC_DIR, DATA_DIR, BACKUP_DIR, EXPORT_DIR):
    os.makedirs(_d, exist_ok=True)

LOG_FILE_PATH = os.path.join(DATA_DIR, "nexus_flow.log")
if sys.stdout is None or sys.stderr is None:
    _log_handle = open(LOG_FILE_PATH, "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _log_handle
    if sys.stderr is None:
        sys.stderr = _log_handle

log = logging.getLogger("nexus_flow")
log.setLevel(logging.INFO)
if not log.handlers:
    _fh = logging.handlers.RotatingFileHandler(LOG_FILE_PATH, maxBytes=500_000, backupCount=2, encoding="utf-8")
    _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(_fh)

PORT = 8765
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TAGS = ("Study", "Project", "Personal")
ITEM_TYPES = ("task", "reminder")
REPEATS = ("none", "daily", "weekdays", "weekly")
DEFAULT_FIREBASE_URL = "https://nexus-flow-61ecf-default-rtdb.firebaseio.com"

DB_FILE_PATH = os.path.join(DATA_DIR, "nexus_flow.db")
THEME_JSON_PATH = os.path.join(DATA_DIR, "theme_layout.json")
ICON_FILE_PATH = os.path.join(DATA_DIR, "nexus_flow.ico")
ICON_PNG_PATH = os.path.join(DATA_DIR, "nexus_flow.png")
TOKEN_FILE_PATH = os.path.join(DATA_DIR, "pairing_token.txt")

OLD_DB_PATH = os.path.join(BASE_DIR, "audhd_assistant.db")
if os.path.exists(OLD_DB_PATH) and not os.path.exists(DB_FILE_PATH):
    try:
        shutil.copy2(OLD_DB_PATH, DB_FILE_PATH)
    except Exception:
        log.exception("legacy db copy failed")

DB_REF = {"db": None}
TRAY = {"icon": None}

# Real-time SSE Change Broadcaster
SYNC_COND = threading.Condition()
SYNC_SEQ = {"v": 1, "focus_capture": 0}


def bump_sync(focus_capture=False):
    with SYNC_COND:
        SYNC_SEQ["v"] += 1
        if focus_capture:
            SYNC_SEQ["focus_capture"] += 1
        SYNC_COND.notify_all()


_ip_cache = {"ip": None, "ts": 0.0}


def get_local_wifi_ip():
    now = time.time()
    if _ip_cache["ip"] and now - _ip_cache["ts"] < 30:
        return _ip_cache["ip"]
    ip = "127.0.0.1"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
    except Exception:
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            pass
    _ip_cache.update(ip=ip, ts=now)
    return ip


def clean_firebase_url(raw_url):
    u = str(raw_url or "").strip()
    u = re.sub(r":null/?$", "", u, flags=re.IGNORECASE)
    u = re.sub(r"/sync_state\.json$", "", u, flags=re.IGNORECASE)
    return u.rstrip("/")


def unlock_windows_firewall_port(port=PORT):
    if os.name != "nt":
        return False
    args = (f"advfirewall firewall add rule name=NexusFlowSync dir=in action=allow protocol=TCP "
            f"localport={int(port)} profile=private remoteip=localsubnet")
    ps = f"Start-Process -FilePath netsh -ArgumentList '{args}' -Verb RunAs -WindowStyle Hidden"
    try:
        subprocess.run(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                       timeout=20, creationflags=NO_WINDOW)
        return True
    except Exception:
        log.exception("firewall rule failed")
        return False


def get_or_create_pairing_token(force_new=False):
    if not force_new and os.path.exists(TOKEN_FILE_PATH):
        try:
            with open(TOKEN_FILE_PATH, "r", encoding="utf-8") as f:
                tok = f.read().strip()
            if len(tok) >= 16:
                return tok
        except Exception:
            pass
    tok = secrets.token_urlsafe(24)
    try:
        with open(TOKEN_FILE_PATH, "w", encoding="utf-8") as f:
            f.write(tok)
        try:
            os.chmod(TOKEN_FILE_PATH, 0o600)
        except Exception:
            pass
    except Exception:
        log.exception("could not persist token")
    return tok


TOKEN = {"v": get_or_create_pairing_token()}


def _ps_env_run(script, env_extra, timeout=10, wait=True):
    env = dict(os.environ)
    env.update({k: str(v) for k, v in env_extra.items()})
    cmd = ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", script]
    if wait:
        return subprocess.run(cmd, env=env, timeout=timeout, creationflags=NO_WINDOW)
    return subprocess.Popen(cmd, env=env, creationflags=NO_WINDOW)


def _beep():
    try:
        winsound.MessageBeep(winsound.MB_ICONASTERISK)
    except Exception:
        pass


def _push_ntfy(topic, title, message):
    try:
        clean_title = str(title).encode("ascii", "ignore").decode("ascii").strip() or "Nexus Flow"
        req = urllib.request.Request(
            f"https://ntfy.sh/{urllib.parse.quote(topic.strip())}",
            data=str(message).encode("utf-8"),
            method="POST"
        )
        req.add_header("Title", clean_title[:60])
        req.add_header("Tags", "bell")
        urllib.request.urlopen(req, timeout=4.0)
    except Exception as e:
        log.warning("ntfy push failed: %s", e)


def notify(title, message):
    db = DB_REF["db"]
    settings = db.get_settings() if db else {}

    topic = settings.get("ntfy_topic", "").strip()
    if topic:
        threading.Thread(target=_push_ntfy, args=(topic, title, message), daemon=True).start()

    if settings.get("sound", "1") == "1" and HAS_WINSOUND:
        threading.Thread(target=_beep, daemon=True).start()
    if settings.get("toast", "1") != "1":
        return
    icon = TRAY["icon"]
    try:
        if icon is not None and getattr(icon, "HAS_NOTIFICATION", False):
            icon.notify(str(message)[:250], str(title)[:60])
            return
    except Exception:
        log.exception("tray notify failed")
    if os.name == "nt":
        script = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
            "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
            "$n = $t.GetElementsByTagName('text'); "
            "$n.Item(0).AppendChild($t.CreateTextNode($env:NF_TITLE)) > $null; "
            "$n.Item(1).AppendChild($t.CreateTextNode($env:NF_MSG)) > $null; "
            "$toast = [Windows.UI.Notifications.ToastNotification]::new($t); "
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Nexus Flow').Show($toast)"
        )
        try:
            _ps_env_run(script, {"NF_TITLE": title, "NF_MSG": message}, wait=False)
        except Exception:
            log.exception("powershell toast failed")


def start_windows_global_hotkey(on_trigger_callback, stop_event):
    if os.name != "nt":
        return

    def _hotkey_loop():
        user32 = ctypes.windll.user32
        MOD_ALT = 0x0001
        MOD_CONTROL = 0x0002
        MOD_NOREPEAT = 0x4000
        VK_SPACE = 0x20
        WM_HOTKEY = 0x0312
        HOTKEY_ID = 101

        if not user32.RegisterHotKey(None, HOTKEY_ID, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_SPACE):
            log.info("Global hotkey Ctrl+Alt+Space already in use.")
            return
        msg = wintypes.MSG()
        try:
            while not stop_event.is_set():
                if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                        try:
                            on_trigger_callback()
                            bump_sync(focus_capture=True)
                        except Exception:
                            log.exception("hotkey callback error")
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                else:
                    time.sleep(0.08)
        finally:
            user32.UnregisterHotKey(None, HOTKEY_ID)

    threading.Thread(target=_hotkey_loop, daemon=True).start()


class WindowsShortcutManager:
    _desktop_cache = None

    @staticmethod
    def ensure_ico_file():
        if os.path.exists(ICON_FILE_PATH) and os.path.exists(ICON_PNG_PATH):
            return ICON_FILE_PATH
        try:
            img = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            d.ellipse((16, 16, 240, 240), fill=(31, 42, 42, 255), outline=(143, 181, 163, 255), width=16)
            d.ellipse((78, 78, 178, 178), fill=(143, 181, 163, 255))
            d.ellipse((106, 106, 150, 150), fill=(238, 241, 238, 255))
            img.save(ICON_FILE_PATH, format="ICO", sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
            img.save(ICON_PNG_PATH, format="PNG")
        except Exception:
            log.exception("ico creation failed")
        return ICON_FILE_PATH

    @staticmethod
    def get_pythonw_path():
        pw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        return pw if os.path.exists(pw) else sys.executable

    @classmethod
    def get_desktop_shortcut_path(cls):
        if cls._desktop_cache:
            return cls._desktop_cache
        path = os.path.join(os.path.expanduser("~"), "Desktop", "Nexus Flow.lnk")
        if os.name == "nt":
            try:
                out = subprocess.check_output(
                    ["powershell", "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"],
                    encoding="utf-8", timeout=8, creationflags=NO_WINDOW).strip()
                if out and os.path.isdir(out):
                    path = os.path.join(out, "Nexus Flow.lnk")
            except Exception:
                pass
        cls._desktop_cache = path
        return path

    @staticmethod
    def get_startup_shortcut_path():
        appdata = os.environ.get("APPDATA", "")
        return os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup", "Nexus Flow.lnk")

    @classmethod
    def _create_shortcut(cls, lnk_path, extra_args=""):
        if os.name != "nt":
            return False
        try:
            os.makedirs(os.path.dirname(lnk_path), exist_ok=True)
            script = ("$w = New-Object -ComObject WScript.Shell; $s = $w.CreateShortcut($env:NF_LNK); "
                      "$s.TargetPath = $env:NF_TARGET; $s.Arguments = $env:NF_ARGS; "
                      "$s.WorkingDirectory = $env:NF_CWD; $s.IconLocation = $env:NF_ICO; "
                      "$s.Description = 'Nexus Flow - Focus, Reminders and Local AI Workspace'; $s.Save()")
            _ps_env_run(script, {
                "NF_LNK": lnk_path, "NF_TARGET": cls.get_pythonw_path(),
                "NF_ARGS": f'"{SCRIPT_PATH}" {extra_args}'.strip(),
                "NF_CWD": BASE_DIR, "NF_ICO": cls.ensure_ico_file(),
            })
            return os.path.exists(lnk_path)
        except Exception:
            log.exception("shortcut creation failed")
            return False

    @classmethod
    def create_desktop_shortcut(cls):
        return cls._create_shortcut(cls.get_desktop_shortcut_path())

    @classmethod
    def set_windows_startup(cls, enable=True, start_minimized=True):
        lnk = cls.get_startup_shortcut_path()
        if enable:
            return cls._create_shortcut(lnk, "--minimized" if start_minimized else "")
        try:
            if os.path.exists(lnk):
                os.remove(lnk)
            return True
        except Exception:
            return False

    @classmethod
    def get_shortcut_status(cls):
        return {"desktop_exists": os.path.exists(cls.get_desktop_shortcut_path()),
                "startup_enabled": os.path.exists(cls.get_startup_shortcut_path())}


# ==============================================================================
# UI CONFIG & TASK FIELD VALIDATION
# ==============================================================================
NAV_KEYS = ["today", "tasks", "reminders", "notes", "calendar", "settings", "thoughts"]
LEFT_KEYS = ["focus_card", "add_bar", "schedule_list"]
RIGHT_KEYS = ["energy_card", "research_card", "thoughts_card", "progress_card"]

DEFAULT_UI_CONFIG = {
    "preset": "sage",
    "bg_color": "#EEF1EE", "card_color": "#FFFFFF", "subtle_color": "#DDE6E0",
    "ink_color": "#1F2A2A", "muted_color": "#4B5757", "accent_color": "#8FB5A3",
    "ui_zoom": 100, "font_scale": 96, "sidebar_width": 215, "left_col_ratio": 56,
    "card_radius": 22, "research_height": 145, "thoughts_height": 105,
    "sidebar_pos": "left", "swap_columns": False, "compact_mode": True,
    "nav_order": list(NAV_KEYS), "left_order": list(LEFT_KEYS), "right_order": list(RIGHT_KEYS),
}
HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
COLOR_KEYS = ("bg_color", "card_color", "subtle_color", "ink_color", "muted_color", "accent_color")
NUM_RANGES = {"ui_zoom": (75, 135), "font_scale": (85, 125), "sidebar_width": (180, 310),
              "left_col_ratio": (35, 68), "card_radius": (10, 36),
              "research_height": (90, 380), "thoughts_height": (70, 300)}
ORDER_KEYS = {"nav_order": NAV_KEYS, "left_order": LEFT_KEYS, "right_order": RIGHT_KEYS}


def sanitize_ui_config(raw):
    out = {}
    if not isinstance(raw, dict):
        return out
    for k in COLOR_KEYS:
        v = raw.get(k)
        if isinstance(v, str) and HEX_RE.match(v):
            out[k] = v
    if isinstance(raw.get("preset"), str) and re.match(r"^[a-z0-9_]{1,20}$", raw["preset"]):
        out["preset"] = raw["preset"]
    for k, (lo, hi) in NUM_RANGES.items():
        if k in raw:
            try:
                out[k] = max(lo, min(hi, int(raw[k])))
            except (TypeError, ValueError):
                pass
    if raw.get("sidebar_pos") in ("left", "right"):
        out["sidebar_pos"] = raw["sidebar_pos"]
    if "swap_columns" in raw:
        out["swap_columns"] = bool(raw["swap_columns"])
    if "compact_mode" in raw:
        out["compact_mode"] = bool(raw["compact_mode"])
    for k, valid in ORDER_KEYS.items():
        v = raw.get(k)
        if isinstance(v, list):
            seen = []
            for item in v:
                if item in valid and item not in seen:
                    seen.append(item)
            out[k] = seen + [x for x in valid if x not in seen]
    return out


TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def clean_task_fields(d, require_all=True):
    if not isinstance(d, dict):
        raise ValueError("Invalid task data")
    out = {}
    if "label" in d or require_all:
        label = str(d.get("label", "")).strip()[:200]
        if not label:
            raise ValueError("Title is required")
        out["label"] = label
    if "due_date" in d or require_all:
        try:
            out["due_date"] = datetime.date.fromisoformat(str(d.get("due_date", datetime.date.today().isoformat()))).isoformat()
        except ValueError:
            raise ValueError("Invalid date")
    if "due_time" in d or require_all:
        t = str(d.get("due_time", "Anytime")).strip()
        if t != "Anytime" and not TIME_RE.match(t):
            raise ValueError("Invalid time")
        out["due_time"] = t
    if "duration_min" in d or require_all:
        try:
            out["duration_min"] = max(1, min(600, int(d.get("duration_min", 25))))
        except (TypeError, ValueError):
            raise ValueError("Invalid duration")
    if "tag" in d or require_all:
        tag = d.get("tag", "Study")
        out["tag"] = tag if tag in TAGS else "Study"
    if "item_type" in d or require_all:
        it = d.get("item_type", "task")
        out["item_type"] = it if it in ITEM_TYPES else "task"
    if "repeat" in d or require_all:
        rp = d.get("repeat", "none")
        out["repeat"] = rp if rp in REPEATS else "none"
    if "raw_input" in d or require_all:
        out["raw_input"] = str(d.get("raw_input", ""))[:300]
    if "time_phrase" in d or require_all:
        out["time_phrase"] = str(d.get("time_phrase", ""))[:200]
    return out


def next_occurrence(due_date_str, rule):
    d = datetime.date.fromisoformat(due_date_str)
    today = datetime.date.today()
    step = datetime.timedelta(days=7 if rule == "weekly" else 1)
    nxt = d + step
    for _ in range(800):
        if nxt > today and (rule != "weekdays" or nxt.weekday() < 5):
            break
        nxt += step
    return nxt.isoformat()