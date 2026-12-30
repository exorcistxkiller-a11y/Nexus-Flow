#!/usr/bin/env python3
"""
Nexus Flow - SQLite Database, Location Memory Vault & Firebase Cloud Sync Worker.
"""
import collections
import datetime
import json
import os
import re
import sqlite3
import ssl
import threading
import time
import urllib.request

from config import (
    BACKUP_DIR, DATA_DIR, DB_FILE_PATH, DEFAULT_FIREBASE_URL, DEFAULT_UI_CONFIG,
    EXPORT_DIR, PORT, SYNC_SEQ, THEME_JSON_PATH, TOKEN, WindowsShortcutManager,
    bump_sync, clean_firebase_url, clean_task_fields, get_local_wifi_ip, log,
    next_occurrence, sanitize_ui_config
)


class AssistantDatabase:
    IDLE_TITLE = "No task right now"
    IDLE_SUB = "Resting · Your next scheduled task or reminder will appear here automatically."
    SETTINGS_DEFAULTS = {
        "app_name": "Nexus Flow",
        "user_name": "Zakwan",
        "sound": "1",
        "toast": "1",
        "default_focus": "25",
        "lan_access": "1",
        "auto_backup": "1",
        "firebase_url": DEFAULT_FIREBASE_URL,
        "ntfy_topic": "",
    }

    def __init__(self, db_path=DB_FILE_PATH, theme_path=THEME_JSON_PATH):
        self.db_path = db_path
        self.theme_path = theme_path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.alerts = collections.deque(maxlen=50)
        self.alert_seq = 0
        self._last_backup_day = None
        self._init_schema()
        if not os.path.exists(self.theme_path):
            self.save_ui_config(DEFAULT_UI_CONFIG)
        self._init_backup_marker()

    def get_ui_config(self):
        merged = json.loads(json.dumps(DEFAULT_UI_CONFIG))
        try:
            if os.path.exists(self.theme_path):
                with open(self.theme_path, "r", encoding="utf-8") as f:
                    merged.update(sanitize_ui_config(json.load(f)))
        except Exception:
            log.exception("theme load failed")
        return merged

    def save_ui_config(self, new_cfg):
        merged = self.get_ui_config()
        merged.update(sanitize_ui_config(new_cfg))
        tmp = self.theme_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(merged, f, indent=2)
        os.replace(tmp, self.theme_path)
        bump_sync()
        return merged

    def _ensure_column(self, table, col, ddl):
        cols = [r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")]
        if col not in cols:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

    def _init_schema(self):
        with self.lock:
            c = self.conn
            c.execute("""CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT NOT NULL, due_date TEXT NOT NULL,
                due_time TEXT NOT NULL, duration_min INTEGER DEFAULT 25, tag TEXT DEFAULT 'Study',
                item_type TEXT DEFAULT 'task', raw_input TEXT DEFAULT '', time_phrase TEXT DEFAULT '',
                done INTEGER DEFAULT 0, notified INTEGER DEFAULT 0, created_at INTEGER NOT NULL)""")
            self._ensure_column("tasks", "item_type", "TEXT DEFAULT 'task'")
            self._ensure_column("tasks", "raw_input", "TEXT DEFAULT ''")
            self._ensure_column("tasks", "time_phrase", "TEXT DEFAULT ''")
            self._ensure_column("tasks", "repeat_rule", "TEXT DEFAULT 'none'")
            self._ensure_column("tasks", "completed_at", "TEXT")
            c.execute("CREATE INDEX IF NOT EXISTS idx_tasks_due ON tasks (done, notified, due_date, due_time)")
            c.execute("""CREATE TABLE IF NOT EXISTS parked_thoughts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, created_at TEXT NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS notes_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS focus_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, minutes INTEGER NOT NULL,
                label TEXT DEFAULT '', created_at INTEGER NOT NULL)""")
            c.execute("CREATE TABLE IF NOT EXISTS state_kv (key TEXT PRIMARY KEY, val TEXT NOT NULL)")
            defaults = dict(self.SETTINGS_DEFAULTS)
            defaults.update({"energy": "2", "focus_task_id": "", "focus_title": self.IDLE_TITLE,
                             "focus_sub": self.IDLE_SUB, "focus_duration": "25", "focus_rem_sec": "1500",
                             "focus_state": "idle", "focus_end_ts": ""})
            for k, v in defaults.items():
                c.execute("INSERT OR IGNORE INTO state_kv (key, val) VALUES (?, ?)", (k, v))
            cur_fb = c.execute("SELECT val FROM state_kv WHERE key = 'firebase_url'").fetchone()
            if cur_fb and not cur_fb["val"].strip():
                c.execute("UPDATE state_kv SET val = ? WHERE key = 'firebase_url'", (DEFAULT_FIREBASE_URL,))
            c.commit()

    def get_kv(self, key, default=""):
        with self.lock:
            row = self.conn.execute("SELECT val FROM state_kv WHERE key = ?", (key,)).fetchone()
            return row["val"] if row else default

    def set_kv(self, key, val):
        with self.lock:
            self.conn.execute("INSERT OR REPLACE INTO state_kv (key, val) VALUES (?, ?)", (key, str(val)))
            self.conn.commit()
        bump_sync()

    def _set_many(self, pairs):
        for k, v in pairs.items():
            self.conn.execute("INSERT OR REPLACE INTO state_kv (key, val) VALUES (?, ?)", (k, str(v)))
        self.conn.commit()
        bump_sync()

    def _all_kv(self):
        return {r["key"]: r["val"] for r in self.conn.execute("SELECT key, val FROM state_kv")}

    def get_settings(self):
        with self.lock:
            kv = self._all_kv()
        return {k: kv.get(k, d) for k, d in self.SETTINGS_DEFAULTS.items()}

    def set_settings(self, data):
        if not isinstance(data, dict):
            raise ValueError("Invalid settings")
        for k, v in data.items():
            if k not in self.SETTINGS_DEFAULTS:
                continue
            v = str(v).strip() if not isinstance(v, bool) else ("1" if v else "0")
            if k in ("app_name", "user_name"):
                v = v[:40] or self.SETTINGS_DEFAULTS[k]
            elif k in ("sound", "toast", "lan_access", "auto_backup"):
                v = "1" if v.lower() in ("1", "true", "yes", "on") else "0"
            elif k == "default_focus":
                try:
                    v = str(max(5, min(120, int(v))))
                except ValueError:
                    v = "25"
            elif k == "firebase_url":
                v = clean_firebase_url(v)[:250]
            elif k == "ntfy_topic":
                v = re.sub(r"[^A-Za-z0-9_\-]", "", v)[:80]
            self.set_kv(k, v)

    def get_full_state(self):
        with self.lock:
            tasks = [dict(r) for r in self.conn.execute(
                "SELECT *, repeat_rule AS repeat FROM tasks ORDER BY done ASC, due_date ASC, due_time ASC, id DESC")]
            parked = [dict(r) for r in self.conn.execute("SELECT * FROM parked_thoughts ORDER BY id DESC")]
            notes = [dict(r) for r in self.conn.execute("SELECT * FROM notes_items ORDER BY id DESC")]
            kv = self._all_kv()
            stats = self.get_stats()
        ip = get_local_wifi_ip()
        settings = {k: kv.get(k, d) for k, d in self.SETTINGS_DEFAULTS.items()}
        tid = kv.get("focus_task_id", "")
        end_ts = kv.get("focus_end_ts", "")
        return {
            "now_ts": time.time(),
            "today": datetime.date.today().isoformat(),
            "app_name": settings["app_name"], "user_name": settings["user_name"], "settings": settings,
            "tasks": tasks, "parked": parked, "notes": notes, "stats": stats,
            "energy": int(kv.get("energy", "2") or 2),
            "focus": {
                "state": kv.get("focus_state", "idle"),
                "task_id": int(tid) if tid.isdigit() else None,
                "title": kv.get("focus_title", self.IDLE_TITLE),
                "sub": kv.get("focus_sub", self.IDLE_SUB),
                "duration": int(kv.get("focus_duration", "25") or 25),
                "rem": int(float(kv.get("focus_rem_sec", "1500") or 1500)),
                "end_ts": float(end_ts) if end_ts else 0,
            },
            "ui_config": self.get_ui_config(),
            "data_dir": DATA_DIR,
            "shortcuts": WindowsShortcutManager.get_shortcut_status(),
            "lan_ip": ip,
            "mobile_url": f"http://{ip}:{PORT}/m?auth={TOKEN['v']}",
            "backups": len([f for f in os.listdir(BACKUP_DIR) if f.endswith(".db")]),
        }

    def search_location_memory(self, query):
        """Searches Notes and Parked Thoughts for item locations (e.g., 'where are my keys?')."""
        ql = query.lower()
        stop = {"where", "is", "are", "my", "the", "did", "i", "put", "leave", "left", "keep",
                "kept", "find", "lookup", "locate", "kidhar", "kahan", "ha", "hai", "hain", "meri", "mera", "mere"}
        terms = [w for w in re.findall(r"[a-z0-9]+", ql) if w not in stop and len(w) >= 2]
        if not terms:
            return "🔍 Ask with an item name (e.g., 'where are my keys?' or 'where is my charger?')."
        with self.lock:
            notes = self.conn.execute("SELECT title, body, created_at FROM notes_items ORDER BY id DESC").fetchall()
            thoughts = self.conn.execute("SELECT text, created_at FROM parked_thoughts ORDER BY id DESC").fetchall()
        matches = []
        for n in notes:
            hay = f"{n['title']} {n['body']}".lower()
            score = sum(1 for t in terms if t in hay or t.rstrip("s") in hay)
            if score > 0:
                matches.append((score, f"📓 Note ({n['title']} · {n['created_at']}): {n['body']}"))
        for th in thoughts:
            hay = th["text"].lower()
            score = sum(1 for t in terms if t in hay or t.rstrip("s") in hay)
            if score > 0:
                matches.append((score, f"💭 Thought ({th['created_at']}): {th['text']}"))
        matches.sort(key=lambda x: x[0], reverse=True)
        if matches:
            return "📍 Found in your Location & Memory Vault:\n" + "\n".join(m[1] for m in matches[:4])
        return f"🔍 No saved location found for '{', '.join(terms)}'. Tip: Tell the Command Bar 'my {terms[0]} is on the desk' to remember it!"

    def import_cloud_state(self, state):
        if not isinstance(state, dict):
            return
        with self.lock:
            c = self.conn
            try:
                if "tasks" in state and isinstance(state["tasks"], list):
                    c.execute("DELETE FROM tasks")
                    for t in state["tasks"]:
                        if not isinstance(t, dict) or not t.get("label"):
                            continue
                        c.execute(
                            """INSERT INTO tasks (id, label, due_date, due_time, duration_min, tag, item_type,
                               raw_input, time_phrase, done, notified, created_at, completed_at, repeat_rule)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (t.get("id"), str(t.get("label"))[:200],
                             t.get("due_date") or datetime.date.today().isoformat(),
                             t.get("due_time") or "Anytime", int(t.get("duration_min") or 25),
                             t.get("tag") or "Study", t.get("item_type") or "task",
                             t.get("raw_input") or "", t.get("time_phrase") or "",
                             1 if t.get("done") else 0, 1 if t.get("notified") else 0,
                             int(t.get("created_at") or time.time()), t.get("completed_at"),
                             t.get("repeat") or "none"))
                if "parked" in state and isinstance(state["parked"], list):
                    c.execute("DELETE FROM parked_thoughts")
                    for th in state["parked"]:
                        if isinstance(th, dict) and th.get("text"):
                            c.execute("INSERT INTO parked_thoughts (id, text, created_at) VALUES (?,?,?)",
                                      (th.get("id"), str(th.get("text"))[:1000],
                                       th.get("created_at") or datetime.datetime.now().strftime("%d %b · %I:%M %p")))
                if "notes" in state and isinstance(state["notes"], list):
                    c.execute("DELETE FROM notes_items")
                    for n in state["notes"]:
                        if isinstance(n, dict) and n.get("body") is not None:
                            c.execute("INSERT INTO notes_items (id, title, body, created_at) VALUES (?,?,?,?)",
                                      (n.get("id"), str(n.get("title") or "Note")[:120], str(n.get("body"))[:20000],
                                       n.get("created_at") or datetime.datetime.now().strftime("%d %b · %I:%M %p")))
                c.commit()
            except Exception:
                log.exception("Cloud state import failed")
        bump_sync()

    def get_stats(self):
        today = datetime.date.today()
        t = today.isoformat()
        with self.lock:
            done_today = self.conn.execute(
                "SELECT COUNT(*) c FROM tasks WHERE done = 1 AND substr(completed_at, 1, 10) = ?", (t,)).fetchone()["c"]
            focus_today = self.conn.execute(
                "SELECT COALESCE(SUM(minutes), 0) s FROM focus_sessions WHERE day = ?", (t,)).fetchone()["s"]
            week_start = (today - datetime.timedelta(days=6)).isoformat()
            focus_week = self.conn.execute(
                "SELECT COALESCE(SUM(minutes), 0) s FROM focus_sessions WHERE day >= ?", (week_start,)).fetchone()["s"]
            days = {r["d"] for r in self.conn.execute(
                "SELECT DISTINCT day d FROM focus_sessions UNION "
                "SELECT DISTINCT substr(completed_at, 1, 10) d FROM tasks WHERE completed_at IS NOT NULL")}
        streak = 0
        cur = today if t in days else today - datetime.timedelta(days=1)
        while cur.isoformat() in days and streak < 3650:
            streak += 1
            cur -= datetime.timedelta(days=1)
        return {"done_today": done_today, "focus_today": focus_today, "focus_week": focus_week, "streak": streak}

    def clear_focus_card(self):
        with self.lock:
            self._set_many({"focus_task_id": "", "focus_title": self.IDLE_TITLE, "focus_sub": self.IDLE_SUB,
                            "focus_duration": "25", "focus_rem_sec": "1500", "focus_state": "idle", "focus_end_ts": ""})

    def set_active_focus_task(self, task_id, title, sub, duration_min=25):
        duration_min = max(1, min(600, int(duration_min)))
        with self.lock:
            self._set_many({"focus_task_id": str(task_id or ""), "focus_title": str(title)[:200],
                            "focus_sub": str(sub)[:300], "focus_duration": duration_min,
                            "focus_rem_sec": duration_min * 60, "focus_state": "paused", "focus_end_ts": ""})

    def timer_action(self, action):
        with self.lock:
            state = self.get_kv("focus_state", "idle")
            if state == "idle":
                return
            now = time.time()
            rem = int(float(self.get_kv("focus_rem_sec", "1500") or 1500))
            dur = int(self.get_kv("focus_duration", "25") or 25)
            end = float(self.get_kv("focus_end_ts", "") or 0)
            if action == "start" and state != "running":
                if state == "finished" or rem <= 0:
                    rem = dur * 60
                self._set_many({"focus_state": "running", "focus_rem_sec": rem, "focus_end_ts": now + rem})
            elif action == "pause" and state == "running":
                self._set_many({"focus_state": "paused", "focus_rem_sec": max(0, int(round(end - now))), "focus_end_ts": ""})
            elif action == "reset":
                self._set_many({"focus_state": "paused", "focus_rem_sec": dur * 60, "focus_end_ts": ""})

    def record_session(self, minutes, label=""):
        if minutes < 1:
            return
        with self.lock:
            self.conn.execute("INSERT INTO focus_sessions (day, minutes, label, created_at) VALUES (?, ?, ?, ?)",
                              (datetime.date.today().isoformat(), int(minutes), str(label)[:200], int(time.time())))
            self.conn.commit()
        bump_sync()

    def check_timer_finished(self):
        with self.lock:
            if self.get_kv("focus_state") != "running":
                return None
            end = float(self.get_kv("focus_end_ts", "") or 0)
            if time.time() < end:
                return None
            title = self.get_kv("focus_title")
            dur = int(self.get_kv("focus_duration", "25") or 25)
            self._set_many({"focus_state": "finished", "focus_rem_sec": 0, "focus_end_ts": ""})
            self.record_session(dur, title)
            return title

    def complete_focus(self):
        task_id = None
        with self.lock:
            state = self.get_kv("focus_state", "idle")
            tid = self.get_kv("focus_task_id", "")
            title = self.get_kv("focus_title")
            dur = int(self.get_kv("focus_duration", "25") or 25)
            rem = int(float(self.get_kv("focus_rem_sec", "1500") or 1500))
            end = float(self.get_kv("focus_end_ts", "") or 0)
            if state == "running":
                elapsed = dur * 60 - max(0, int(end - time.time()))
            elif state == "paused":
                elapsed = dur * 60 - rem
            else:
                elapsed = 0
            self.record_session(elapsed // 60, title)
            if tid.isdigit():
                task_id = int(tid)
        if task_id is not None:
            with self.lock:
                row = self.conn.execute("SELECT done FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row and not row["done"]:
                self.toggle_task(task_id)
        self.clear_focus_card()

    def add_task(self, f):
        with self.lock:
            cur = self.conn.execute(
                """INSERT INTO tasks (label, due_date, due_time, duration_min, tag, item_type, raw_input,
                   time_phrase, repeat_rule, done, notified, created_at) VALUES (?,?,?,?,?,?,?,?,?,0,0,?)""",
                (f["label"], f["due_date"], f["due_time"], f["duration_min"], f["tag"], f["item_type"],
                 f["raw_input"].strip() or f["label"], f["time_phrase"].strip(), f["repeat"], int(time.time())))
            self.conn.commit()
            rowid = cur.lastrowid
        bump_sync()
        return rowid

    def update_task(self, task_id, f):
        cols = {"label": "label", "due_date": "due_date", "due_time": "due_time", "duration_min": "duration_min",
                "tag": "tag", "item_type": "item_type", "repeat": "repeat_rule"}
        sets, vals = [], []
        for k, col in cols.items():
            if k in f:
                sets.append(f"{col} = ?")
                vals.append(f[k])
        if not sets:
            return
        if "due_date" in f or "due_time" in f:
            sets.append("notified = 0")
        with self.lock:
            self.conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id = ?", (*vals, task_id))
            self.conn.commit()
        bump_sync()

    def toggle_task(self, task_id):
        spawn = None
        clear = False
        with self.lock:
            row = self.conn.execute("SELECT *, repeat_rule AS repeat FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                return
            new_done = 0 if row["done"] else 1
            completed = datetime.datetime.now().isoformat(timespec="seconds") if new_done else None
            self.conn.execute("UPDATE tasks SET done = ?, completed_at = ? WHERE id = ?", (new_done, completed, task_id))
            self.conn.commit()
            if new_done and row["repeat"] in ("daily", "weekdays", "weekly"):
                nd = next_occurrence(row["due_date"], row["repeat"])
                dup = self.conn.execute(
                    "SELECT 1 FROM tasks WHERE label = ? AND due_date = ? AND due_time = ? AND done = 0",
                    (row["label"], nd, row["due_time"])).fetchone()
                if not dup:
                    spawn = {"label": row["label"], "due_date": nd, "due_time": row["due_time"],
                             "duration_min": row["duration_min"], "tag": row["tag"], "item_type": row["item_type"],
                             "raw_input": row["raw_input"] or "", "time_phrase": f"🔁 {row['repeat']}", "repeat": row["repeat"]}
            if new_done and self.get_kv("focus_task_id") == str(task_id):
                clear = True
        if spawn:
            self.add_task(spawn)
        if clear:
            self.clear_focus_card()
        bump_sync()

    def switch_item_type(self, task_id):
        with self.lock:
            row = self.conn.execute("SELECT item_type FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row:
                self.conn.execute("UPDATE tasks SET item_type = ? WHERE id = ?",
                                  ("reminder" if row["item_type"] == "task" else "task", task_id))
                self.conn.commit()
        bump_sync()

    def delete_task(self, task_id):
        with self.lock:
            focused = self.get_kv("focus_task_id") == str(task_id)
            self.conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            self.conn.commit()
        if focused:
            self.clear_focus_card()
        bump_sync()

    def snooze_task(self, task_id, minutes=10):
        with self.lock:
            dt = datetime.datetime.now() + datetime.timedelta(minutes=minutes)
            self.conn.execute(
                "UPDATE tasks SET due_date = ?, due_time = ?, time_phrase = ?, notified = 0 WHERE id = ?",
                (dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M"), f"Snoozed +{minutes}m", task_id))
            self.conn.commit()
            focused = self.get_kv("focus_task_id") == str(task_id)
        if focused:
            self.clear_focus_card()
        bump_sync()

    def reschedule_overdue(self):
        now = datetime.datetime.now()
        today, hhmm = now.strftime("%Y-%m-%d"), now.strftime("%H:%M")
        target = now + datetime.timedelta(hours=1)
        with self.lock:
            cur = self.conn.execute(
                """UPDATE tasks SET due_date = ?, due_time = ?, time_phrase = '🌱 Rescheduled +1h', notified = 0
                   WHERE done = 0 AND due_time != 'Anytime' AND (due_date < ? OR (due_date = ? AND due_time < ?))""",
                (target.strftime("%Y-%m-%d"), target.strftime("%H:%M"), today, today, hhmm))
            self.conn.commit()
            moved = cur.rowcount
        bump_sync()
        return moved

    def add_thought(self, text):
        text = str(text).strip()[:1000]
        if not text:
            return
        with self.lock:
            self.conn.execute("INSERT INTO parked_thoughts (text, created_at) VALUES (?, ?)",
                              (text, datetime.datetime.now().strftime("%d %b · %I:%M %p")))
            self.conn.commit()
        bump_sync()

    def delete_thought(self, tid):
        with self.lock:
            self.conn.execute("DELETE FROM parked_thoughts WHERE id = ?", (tid,))
            self.conn.commit()
        bump_sync()

    def add_note(self, title, body):
        title = str(title).strip()[:120] or "Note"
        body = str(body).strip()[:20000]
        with self.lock:
            self.conn.execute("INSERT INTO notes_items (title, body, created_at) VALUES (?, ?, ?)",
                              (title, body, datetime.datetime.now().strftime("%d %b · %I:%M %p")))
            self.conn.commit()
        bump_sync()

    def delete_note(self, nid):
        with self.lock:
            self.conn.execute("DELETE FROM notes_items WHERE id = ?", (nid,))
            self.conn.commit()
        bump_sync()

    def push_alert(self, item, missed):
        self.alert_seq += 1
        self.alerts.append({"seq": self.alert_seq, "id": item["id"], "label": item["label"], "tag": item["tag"],
                            "due_time": item["due_time"], "item_type": item["item_type"], "missed": missed,
                            "duration_min": item["duration_min"]})

    def get_alerts(self, since):
        with self.lock:
            if since < 0:
                return {"seq": self.alert_seq, "alerts": []}
            return {"seq": self.alert_seq, "alerts": [a for a in self.alerts if a["seq"] > since]}

    def check_due_alarms(self):
        now = datetime.datetime.now()
        today, hhmm = now.strftime("%Y-%m-%d"), now.strftime("%H:%M")
        due_list = []
        with self.lock:
            rows = self.conn.execute(
                """SELECT * FROM tasks WHERE done = 0 AND notified = 0 AND due_time != 'Anytime'
                   AND (due_date < ? OR (due_date = ? AND due_time <= ?)) ORDER BY due_date ASC, due_time ASC""",
                (today, today, hhmm)).fetchall()
            for r in rows:
                item = dict(r)
                try:
                    due_dt = datetime.datetime.fromisoformat(f"{item['due_date']}T{item['due_time']}")
                    missed = (now - due_dt) > datetime.timedelta(minutes=15)
                except ValueError:
                    missed = False
                item["missed"] = missed
                due_list.append(item)
                self.conn.execute("UPDATE tasks SET notified = 1 WHERE id = ?", (item["id"],))
                self.push_alert(item, missed)
            if due_list:
                self.conn.commit()
                if self.get_kv("focus_state") != "running":
                    first = due_list[0]
                    kind = "⏰ Reminder" if first["item_type"] == "reminder" else "📋 Task"
                    sub = f"{kind} ({first['tag']}) · Scheduled for {first['due_time']}"
                    if first.get("time_phrase"):
                        sub += f" [{first['time_phrase']}]"
                    self.set_active_focus_task(first["id"], first["label"], sub, first["duration_min"])
                bump_sync()
        return due_list

    def _init_backup_marker(self):
        try:
            files = sorted(f for f in os.listdir(BACKUP_DIR) if f.endswith(".db"))
            if files:
                m = os.path.getmtime(os.path.join(BACKUP_DIR, files[-1]))
                self._last_backup_day = datetime.date.fromtimestamp(m).isoformat()
        except Exception:
            pass

    def backup_now(self):
        path = os.path.join(BACKUP_DIR, f"nexus_flow_{datetime.datetime.now():%Y%m%d_%H%M%S}.db")
        with self.lock:
            dest = sqlite3.connect(path)
            try:
                self.conn.backup(dest)
            finally:
                dest.close()
        files = sorted(f for f in os.listdir(BACKUP_DIR) if f.endswith(".db"))
        for old in files[:-10]:
            try:
                os.remove(os.path.join(BACKUP_DIR, old))
            except Exception:
                pass
        self._last_backup_day = datetime.date.today().isoformat()
        return path

    def maybe_daily_backup(self):
        if self.get_kv("auto_backup", "1") == "1" and self._last_backup_day != datetime.date.today().isoformat():
            try:
                self.backup_now()
            except Exception:
                log.exception("auto backup failed")

    def export_json(self):
        with self.lock:
            data = {
                "app": "nexus_flow", "version": 2, "exported_at": datetime.datetime.now().isoformat(timespec="seconds"),
                "tasks": [dict(r) for r in self.conn.execute("SELECT *, repeat_rule AS repeat FROM tasks")],
                "thoughts": [dict(r) for r in self.conn.execute("SELECT * FROM parked_thoughts")],
                "notes": [dict(r) for r in self.conn.execute("SELECT * FROM notes_items")],
                "settings": self.get_settings(),
            }
        path = os.path.join(EXPORT_DIR, f"nexus_flow_export_{datetime.datetime.now():%Y%m%d_%H%M%S}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        return path

    def import_data(self, data):
        if not isinstance(data, dict) or data.get("app") != "nexus_flow":
            raise ValueError("Not a Nexus Flow export file")
        counts = {"tasks": 0, "thoughts": 0, "notes": 0}
        for t in list(data.get("tasks", []))[:5000]:
            try:
                f = clean_task_fields(t)
                tid = self.add_task(f)
                if t.get("done") and f["repeat"] == "none":
                    self.toggle_task(tid)
                counts["tasks"] += 1
            except (ValueError, TypeError):
                continue
        for th in list(data.get("thoughts", []))[:5000]:
            if isinstance(th, dict) and th.get("text"):
                self.add_thought(th["text"])
                counts["thoughts"] += 1
        for n in list(data.get("notes", []))[:5000]:
            if isinstance(n, dict) and n.get("body") is not None:
                self.add_note(n.get("title", "Note"), n.get("body", ""))
                counts["notes"] += 1
        return counts

    def close(self):
        try:
            self.backup_now()
        except Exception:
            pass
        with self.lock:
            self.conn.close()


def firebase_sync_worker(db: AssistantDatabase, stop_event: threading.Event):
    ssl_ctx = ssl.create_default_context()
    last_pushed_seq = 0
    last_cloud_ts = 0.0

    while not stop_event.is_set():
        stop_event.wait(2.5)
        if stop_event.is_set():
            break
        fb_url = clean_firebase_url(db.get_kv("firebase_url", ""))
        if not fb_url.startswith("https://") or ("firebaseio.com" not in fb_url and "firebasedatabase.app" not in fb_url):
            continue

        cur_seq = SYNC_SEQ["v"]
        if cur_seq != last_pushed_seq:
            try:
                state = db.get_full_state()
                ts = time.time()
                payload = {
                    "_cloud_ts": ts,
                    "app_name": state["app_name"],
                    "user_name": state["user_name"],
                    "tasks": state["tasks"],
                    "parked": state["parked"],
                    "notes": state["notes"],
                    "focus": state["focus"],
                }
                req = urllib.request.Request(
                    f"{fb_url}/sync_state.json",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="PUT"
                )
                with urllib.request.urlopen(req, timeout=8.0, context=ssl_ctx):
                    last_pushed_seq = cur_seq
                    last_cloud_ts = ts
            except Exception as e:
                log.warning("Firebase push error: %s", e)

        try:
            req_ts = urllib.request.Request(f"{fb_url}/sync_state/_cloud_ts.json")
            with urllib.request.urlopen(req_ts, timeout=5.0, context=ssl_ctx) as r:
                raw_ts = r.read().decode("utf-8").strip()
                remote_ts = float(raw_ts) if raw_ts and raw_ts != "null" else 0.0

            if remote_ts > last_cloud_ts + 1.5:
                req_full = urllib.request.Request(f"{fb_url}/sync_state.json")
                with urllib.request.urlopen(req_full, timeout=8.0, context=ssl_ctx) as r2:
                    remote_state = json.loads(r2.read().decode("utf-8"))
                if isinstance(remote_state, dict):
                    db.import_cloud_state(remote_state)
                    last_cloud_ts = remote_ts
                    last_pushed_seq = SYNC_SEQ["v"]
        except Exception:
            pass

        stop_event.wait(4.0)