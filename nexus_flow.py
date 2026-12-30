#!/usr/bin/env python3
"""
Nexus Flow - Main HTTP Server, System Tray & Background Worker.
Run this file: python nexus_flow.py
"""
import base64
import datetime
import hmac
import io
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from PIL import Image, ImageDraw
import pystray

try:
    import webview
    HAS_WEBVIEW = True
except ImportError:
    HAS_WEBVIEW = False

from config import (
    DATA_DIR, DB_REF, ICON_PNG_PATH, PORT, STATIC_DIR, SYNC_COND, SYNC_SEQ,
    TOKEN, TRAY, WindowsShortcutManager, bump_sync, clean_task_fields,
    get_local_wifi_ip, get_or_create_pairing_token, log, notify,
    start_windows_global_hotkey, unlock_windows_firewall_port
)
from db import AssistantDatabase, firebase_sync_worker
from ai_engine import OmnivoreResearchEngine, SmartTaskParser, process_universal_command

LOOPBACK = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
MAX_BODY = 1_000_000


class ApiError(Exception):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


def _int(body, key):
    try:
        return int(body.get(key))
    except (TypeError, ValueError):
        raise ApiError(f"Invalid {key}")


def load_static_file(filename, fallback=""):
    path = os.path.join(STATIC_DIR, filename)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    return fallback


class AssistantRequestHandler(BaseHTTPRequestHandler):
    db: AssistantDatabase = None
    research: OmnivoreResearchEngine = None
    show_window_callback = None
    server_version = "NexusFlow"
    sys_version = ""

    def log_message(self, format, *args):
        pass

    def _is_local(self):
        return self.client_address[0] in LOOPBACK

    def _host_ok(self):
        host = (self.headers.get("Host") or "").strip().lower()
        name = host[:host.find("]") + 1] if host.startswith("[") else host.split(":")[0]
        allowed = {"127.0.0.1", "localhost", "[::1]", get_local_wifi_ip(), socket.gethostname().lower()}
        return name in allowed

    def _token_ok(self, query):
        supplied = query.get("auth", [""])[0] or self.headers.get("X-Nexus-Token", "")
        return hmac.compare_digest(supplied.encode("utf-8"), TOKEN["v"].encode("utf-8"))

    def _authorize(self, query, local_only=False):
        if not self._host_ok():
            raise ApiError("Bad host header", 403)
        if self._is_local():
            return
        if local_only:
            raise ApiError("This action is only available on the PC", 403)
        if self.db.get_kv("lan_access", "1") != "1":
            raise ApiError("Phone access is turned off on the PC", 403)
        if not self._token_ok(query):
            raise ApiError("Unauthorized pairing token", 401)

    def _check_origin(self):
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
            raise ApiError("Cross-origin request blocked", 403)

    def _base_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")

    def _send_json(self, data, status=200):
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._base_headers()
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, page):
        nonce = secrets.token_urlsafe(16)
        raw = page.replace("__NONCE__", nonce).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self._base_headers()
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self' https://*.firebaseio.com https://*.firebasedatabase.app; "
            "manifest-src 'self'; worker-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        )
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            raise ApiError("Bad Content-Length")
        if length > MAX_BODY:
            raise ApiError("Request too large", 413)
        if length == 0:
            return {}
        if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
            raise ApiError("JSON required", 415)
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError("Invalid JSON")
        if not isinstance(body, dict):
            raise ApiError("JSON object required")
        return body

    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            q, path = parse_qs(parsed.query), parsed.path
            if path == "/":
                self._authorize(q, local_only=True)
                self._send_html(load_static_file("dashboard.html", "<h1>Missing static/dashboard.html</h1>"))
            elif path in ("/m", "/mobile"):
                self._authorize(q)
                self._send_html(load_static_file("mobile.html", "<h1>Missing static/mobile.html</h1>"))
            elif path == "/manifest.json":
                auth_q = q.get("auth", [""])[0]
                start = f"/m?auth={urllib.parse.quote(auth_q)}" if auth_q else "/m"
                manifest = {
                    "name": "Nexus Flow",
                    "short_name": "NexusFlow",
                    "start_url": start,
                    "display": "standalone",
                    "background_color": "#EEF1EE",
                    "theme_color": "#1B201F",
                    "icons": [{"src": "/icon.png", "sizes": "256x256", "type": "image/png"}]
                }
                self._send_json(manifest)
            elif path == "/sw.js":
                sw_code = load_static_file(
                    "sw.js",
                    "self.addEventListener('install',e=>self.skipWaiting());"
                    "self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));"
                    "self.addEventListener('fetch',e=>{});"
                )
                raw = sw_code.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self._base_headers()
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif path in ("/icon.png", "/favicon.ico"):
                WindowsShortcutManager.ensure_ico_file()
                if os.path.exists(ICON_PNG_PATH):
                    with open(ICON_PNG_PATH, "rb") as f:
                        raw = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                else:
                    self.send_response(204)
                    self.end_headers()
            elif path == "/api/events":
                self._authorize(q)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                last_seen = SYNC_SEQ["v"]
                for _ in range(120):
                    with SYNC_COND:
                        SYNC_COND.wait(timeout=15.0)
                        cur_seq = SYNC_SEQ["v"]
                        cap_seq = SYNC_SEQ["focus_capture"]
                    if cur_seq != last_seen:
                        last_seen = cur_seq
                        payload = json.dumps({"seq": cur_seq, "focus_capture": cap_seq})
                        self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                    else:
                        self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
            elif path == "/api/state":
                self._authorize(q)
                self._send_json(self.db.get_full_state())
            elif path == "/api/models":
                self._authorize(q)
                self._send_json({"models": self.research.get_installed_ollama_models()})
            elif path == "/api/alerts":
                self._authorize(q)
                try:
                    since = int(q.get("since", ["-1"])[0])
                except ValueError:
                    since = -1
                self._send_json(self.db.get_alerts(since))
            elif path == "/api/qr":
                self._authorize(q, local_only=True)
                self._send_json({"png": self._make_qr()})
            elif path == "/api/show_window":
                self._authorize(q, local_only=True)
                if self.show_window_callback:
                    self.show_window_callback()
                bump_sync(focus_capture=True)
                self._send_json({"ok": True})
            else:
                raise ApiError("Not found", 404)
        except ApiError as e:
            self._send_json({"error": str(e)}, e.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log.exception("GET %s failed", self.path)
            try:
                self._send_json({"error": "Server error"}, 500)
            except Exception:
                pass

    def _make_qr(self):
        try:
            import qrcode
            img = qrcode.make(f"http://{get_local_wifi_ip()}:{PORT}/m?auth={TOKEN['v']}")
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception:
            return None

    LOCAL_ONLY = {"/api/shortcuts", "/api/backup_now", "/api/export_data", "/api/import_data",
                  "/api/open_data_dir", "/api/regenerate_token"}

    def do_POST(self):
        try:
            parsed = urlparse(self.path)
            q, path = parse_qs(parsed.query), parsed.path
            self._authorize(q, local_only=path in self.LOCAL_ONLY)
            self._check_origin()
            body = self._read_body()
            handler = getattr(self, "_post_" + path.replace("/api/", "", 1), None) if path.startswith("/api/") else None
            if handler is None:
                raise ApiError("Not found", 404)
            self._send_json(handler(body))
        except ApiError as e:
            self._send_json({"error": str(e)}, e.status)
        except ValueError as e:
            self._send_json({"error": str(e)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log.exception("POST %s failed", self.path)
            self._send_json({"error": "Server error"}, 500)

    def _post_universal(self, b):
        return process_universal_command(
            self.db, b.get("query", ""), b.get("tag", "Study"),
            self.research, b.get("mode", "auto"), str(b.get("model", ""))[:100]
        )

    def _post_research(self, b):
        return self.research.query(b.get("query", ""), b.get("mode", "auto"), str(b.get("model", ""))[:100])

    def _post_shortcuts(self, b):
        action = b.get("action", "")
        if action == "create_desktop":
            WindowsShortcutManager.create_desktop_shortcut()
            notify("✓ Desktop icon ready", "Nexus Flow shortcut placed on your Desktop.")
        elif action == "enable_startup":
            WindowsShortcutManager.set_windows_startup(True, True)
            notify("🟢 Auto-start enabled", "Nexus Flow will start silently in the tray with Windows.")
        elif action == "disable_startup":
            WindowsShortcutManager.set_windows_startup(False)
            notify("⚪ Auto-start disabled", "Removed Nexus Flow from Windows Startup.")
        elif action == "open_firewall":
            unlock_windows_firewall_port(PORT)
        else:
            raise ApiError("Unknown action")
        return WindowsShortcutManager.get_shortcut_status()

    def _post_propose_task(self, b):
        return SmartTaskParser.propose_task_details(b.get("text", ""), b.get("tag", "Study"))

    def _post_confirm_task(self, b):
        f = clean_task_fields(b)
        self.db.add_task(f)
        notify("✓ Saved to Nexus Flow", f"{f['label']} · {f['due_date']} {f['due_time']}")
        return {"ok": True}

    def _post_update_task(self, b):
        self.db.update_task(_int(b, "id"), clean_task_fields(b, require_all=False))
        return {"ok": True}

    def _post_toggle_task(self, b):
        self.db.toggle_task(_int(b, "id"))
        return {"ok": True}

    def _post_switch_type(self, b):
        self.db.switch_item_type(_int(b, "id"))
        return {"ok": True}

    def _post_delete_task(self, b):
        self.db.delete_task(_int(b, "id"))
        return {"ok": True}

    def _post_reschedule_overdue(self, b):
        moved = self.db.reschedule_overdue()
        return {"ok": True, "moved": moved}

    def _post_energy(self, b):
        self.db.set_kv("energy", max(1, min(3, _int(b, "energy"))))
        return {"ok": True}

    def _post_set_focus(self, b):
        self.db.set_active_focus_task(b.get("task_id") or "", b.get("title", ""), b.get("sub", ""),
                                      b.get("duration_min", 25))
        return {"ok": True}

    def _post_timer(self, b):
        action = b.get("action")
        if action not in ("start", "pause", "reset"):
            raise ApiError("Invalid action")
        self.db.timer_action(action)
        return {"ok": True}

    def _post_complete_focus(self, b):
        self.db.complete_focus()
        return {"ok": True}

    def _post_clear_focus(self, b):
        self.db.clear_focus_card()
        return {"ok": True}

    def _post_snooze_alarm(self, b):
        self.db.snooze_task(_int(b, "id"), 10)
        return {"ok": True}

    def _post_break_smaller(self, b):
        title = str(b.get("title", "Study Session"))[:200]
        base = re.sub(r"^Step \d/\d:\s*", "", title).strip() or "Study Session"
        parts = self.research.suggest_steps(base) or [
            f"2m starter: Open materials & write 1 line ({base})",
            f"10m active practice ({base})",
            f"Quick 5m review ({base})"
        ]
        now = datetime.datetime.now()
        labels = []
        for i, (txt, off) in enumerate(zip(parts, (1, 12, 25)), start=1):
            label = f"Step {i}/3: {txt}"[:200]
            labels.append(label)
            when = now + datetime.timedelta(minutes=off)
            self.db.add_task({"label": label, "due_date": when.date().isoformat(), "due_time": when.strftime("%H:%M"),
                              "duration_min": 10, "tag": "Study", "item_type": "task", "raw_input": title,
                              "time_phrase": f"+{off}m micro-step", "repeat": "none"})
        self.db.set_active_focus_task("", labels[0], "Broken down into a 2-minute activation step.", 10)
        return {"ok": True}

    def _post_add_thought(self, b):
        self.db.add_thought(b.get("text", ""))
        return {"ok": True}

    def _post_delete_thought(self, b):
        self.db.delete_thought(_int(b, "id"))
        return {"ok": True}

    def _post_add_note(self, b):
        self.db.add_note(b.get("title", "Note"), b.get("body", ""))
        return {"ok": True}

    def _post_delete_note(self, b):
        self.db.delete_note(_int(b, "id"))
        return {"ok": True}

    def _post_save_settings(self, b):
        if "lan_access" in b and not self._is_local():
            raise ApiError("Only the PC can change phone access", 403)
        self.db.set_settings(b)
        return {"ok": True}

    def _post_save_ui_config(self, b):
        self.db.save_ui_config(b)
        return {"ok": True}

    def _post_backup_now(self, b):
        return {"ok": True, "path": self.db.backup_now()}

    def _post_export_data(self, b):
        return {"ok": True, "path": self.db.export_json()}

    def _post_import_data(self, b):
        return self.db.import_data(b)

    def _post_open_data_dir(self, b):
        try:
            if os.name == "nt":
                os.startfile(DATA_DIR)  # noqa
            else:
                webbrowser.open("file://" + DATA_DIR)
        except Exception:
            raise ApiError("Could not open folder", 500)
        return {"ok": True}

    def _post_regenerate_token(self, b):
        TOKEN["v"] = get_or_create_pairing_token(force_new=True)
        bump_sync()
        return {"ok": True}


def create_tray_icon_image():
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((6, 6, 58, 58), fill=(31, 42, 42, 255), outline=(143, 181, 163, 255), width=5)
    d.ellipse((22, 22, 42, 42), fill=(143, 181, 163, 255))
    return img


def is_port_in_use(port=PORT):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex(("127.0.0.1", port)) == 0


def main():
    local_url = f"http://127.0.0.1:{PORT}"
    WindowsShortcutManager.ensure_ico_file()

    if is_port_in_use(PORT):
        try:
            urllib.request.urlopen(f"{local_url}/api/show_window", timeout=2.0)
        except Exception:
            pass
        sys.exit(0)

    if os.name == "nt" and not os.path.exists(WindowsShortcutManager.get_desktop_shortcut_path()):
        threading.Thread(target=WindowsShortcutManager.create_desktop_shortcut, daemon=True).start()

    db = AssistantDatabase()
    research = OmnivoreResearchEngine()
    DB_REF["db"] = db
    AssistantRequestHandler.db = db
    AssistantRequestHandler.research = research

    window_ref = {"win": None}

    def show_window(icon=None, item=None):
        win = window_ref["win"]
        if win is not None:
            try:
                win.show()
                win.restore()
            except Exception:
                log.exception("show window failed")
        else:
            webbrowser.open(local_url)

    AssistantRequestHandler.show_window_callback = show_window

    try:
        server = ThreadingHTTPServer(("0.0.0.0", PORT), AssistantRequestHandler)
    except OSError:
        log.exception("could not bind port %s", PORT)
        sys.exit(1)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    stop_event = threading.Event()
    start_windows_global_hotkey(show_window, stop_event)
    threading.Thread(target=firebase_sync_worker, args=(db, stop_event), daemon=True).start()

    def background_worker():
        tick = 0
        hf_start = 0.0
        while not stop_event.is_set():
            try:
                finished = db.check_timer_finished()
                if finished is not None:
                    notify("🎉 Focus sprint complete!", f"Great job, {db.get_settings()['user_name']}. Drink some water.")
                if db.get_kv("focus_state") == "running":
                    if hf_start == 0.0:
                        hf_start = time.time()
                    elif time.time() - hf_start >= 75 * 60:
                        notify("💧 Hyperfocus Check-in", "You've been focusing for 75 mins! Drink water and stretch.")
                        hf_start = time.time()
                else:
                    hf_start = 0.0

                if tick % 5 == 0:
                    for item in db.check_due_alarms():
                        notify(f"⏰ Now active: {item['label']}", f"Loaded into your Focus Card ({item['duration_min']} min)")
                if tick % 600 == 0:
                    db.maybe_daily_backup()
            except Exception:
                log.exception("background worker error")
            tick += 1
            stop_event.wait(1.0)

    threading.Thread(target=background_worker, daemon=True).start()

    def quit_app(icon, item):
        stop_event.set()
        try:
            icon.stop()
        except Exception:
            pass
        if window_ref["win"] is not None:
            try:
                window_ref["win"].destroy()
            except Exception:
                pass
        try:
            server.shutdown()
            db.close()
        except Exception:
            pass
        os._exit(0)

    ip_now = get_local_wifi_ip()
    tray = pystray.Icon("Nexus Flow", create_tray_icon_image(), f"Nexus Flow ({ip_now}:{PORT})", pystray.Menu(
        pystray.MenuItem("⚡ Open Nexus Flow (Ctrl+Alt+Space)", show_window, default=True),
        pystray.MenuItem("💾 Backup now", lambda i, it: db.backup_now()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("✕ Exit completely", quit_app)))
    TRAY["icon"] = tray
    threading.Thread(target=tray.run, daemon=True).start()

    start_minimized = "--minimized" in sys.argv
    if HAS_WEBVIEW:
        win = webview.create_window("Nexus Flow", local_url, width=1320, height=820, min_size=(940, 580),
                                    hidden=start_minimized, background_color="#1B201F")
        window_ref["win"] = win

        def on_closing():
            win.hide()
            return False

        win.events.closing += on_closing
        webview.start()
    else:
        if not start_minimized:
            webbrowser.open(local_url)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            quit_app(tray, None)


if __name__ == "__main__":
    main()