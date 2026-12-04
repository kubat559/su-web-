import base64
import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from flask import Flask, jsonify, render_template, request, send_from_directory

try:
    from pywebpush import webpush, WebPushException
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization
    WEBPUSH_AVAILABLE = True
except ImportError:
    WEBPUSH_AVAILABLE = False

ISTANBUL_TZ = ZoneInfo("Europe/Istanbul")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "su_hatirlatici.db")
VAPID_PATH = os.path.join(DATA_DIR, "vapid.json")

os.makedirs(DATA_DIR, exist_ok=True)

app = Flask(__name__, static_folder="static", template_folder="templates")


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def ensure_vapid_keys():
    if os.path.exists(VAPID_PATH):
        with open(VAPID_PATH, "r", encoding="utf-8") as f:
            return json.load(f)

    if not WEBPUSH_AVAILABLE:
        return {"public_key": "", "private_pem": ""}

    private_key = ec.generate_private_key(ec.SECP256R1())
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    public_key = b64url_encode(public_bytes)
    keys = {"public_key": public_key, "private_pem": private_pem}
    with open(VAPID_PATH, "w", encoding="utf-8") as f:
        json.dump(keys, f, indent=2)
    return keys


VAPID_KEYS = ensure_vapid_keys()


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db():
    conn = get_db()
    with conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS profiles (
                device_id TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT 'Misafir',
                daily_goal_ml INTEGER NOT NULL DEFAULT 3000,
                is_customized INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS daily_logs (
                device_id TEXT NOT NULL,
                log_date TEXT NOT NULL,
                water_ml INTEGER NOT NULL DEFAULT 0,
                water_goal_ml INTEGER NOT NULL DEFAULT 3000,
                water_events TEXT NOT NULL DEFAULT '[]',
                completed_exercises TEXT NOT NULL DEFAULT '[]',
                PRIMARY KEY (device_id, log_date)
            );

            CREATE TABLE IF NOT EXISTS alarms (
                id TEXT PRIMARY KEY,
                device_id TEXT NOT NULL,
                hour INTEGER NOT NULL,
                minute INTEGER NOT NULL,
                label TEXT NOT NULL DEFAULT 'Su İçme Vakti',
                enabled INTEGER NOT NULL DEFAULT 1,
                last_triggered_date TEXT DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS interval_settings (
                device_id TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 0,
                hours INTEGER NOT NULL DEFAULT 2,
                minutes INTEGER NOT NULL DEFAULT 0,
                seconds INTEGER NOT NULL DEFAULT 0,
                next_trigger_ts REAL NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT NOT NULL,
                endpoint TEXT NOT NULL UNIQUE,
                subscription_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
    conn.close()


init_db()


def now_tr() -> datetime:
    return datetime.now(ISTANBUL_TZ)


def today_str() -> str:
    return now_tr().strftime("%Y-%m-%d")


def get_device_id() -> str:
    dev_id = (
        request.headers.get("X-Device-Id")
        or request.cookies.get("su_device_id")
        or (request.get_json(silent=True) or {}).get("device_id")
        or ""
    ).strip()
    if not dev_id or len(dev_id) < 8 or len(dev_id) > 80:
        return ""
    return dev_id


def ensure_profile_and_today(conn, device_id: str):
    cur = conn.cursor()
    prof = cur.execute(
        "SELECT * FROM profiles WHERE device_id = ?", (device_id,)
    ).fetchone()
    if not prof:
        created = now_tr().isoformat()
        cur.execute(
            "INSERT INTO profiles (device_id, name, daily_goal_ml, is_customized, created_at) VALUES (?, ?, ?, 0, ?)",
            (device_id, "Benim Profilim", 3000, created),
        )
        default_alarms = [
            (str(uuid.uuid4())[:8], device_id, 5, 40, "⚡ 05:40 Günün Su Saati", 1),
            (str(uuid.uuid4())[:8], device_id, 9, 0, "Sabah Suyu", 1),
            (str(uuid.uuid4())[:8], device_id, 13, 0, "Öğle Suyu", 1),
            (str(uuid.uuid4())[:8], device_id, 18, 0, "Akşam Suyu", 1),
        ]
        cur.executemany(
            "INSERT INTO alarms (id, device_id, hour, minute, label, enabled, last_triggered_date) VALUES (?, ?, ?, ?, ?, ?, '')",
            default_alarms,
        )
        cur.execute(
            "INSERT OR IGNORE INTO interval_settings (device_id, enabled, hours, minutes, seconds, next_trigger_ts) VALUES (?, 0, 2, 0, 0, 0)",
            (device_id,),
        )
        conn.commit()
        prof = cur.execute(
            "SELECT * FROM profiles WHERE device_id = ?", (device_id,)
        ).fetchone()

    t_date = today_str()
    day_row = cur.execute(
        "SELECT * FROM daily_logs WHERE device_id = ? AND log_date = ?",
        (device_id, t_date),
    ).fetchone()
    if not day_row:
        cur.execute(
            "INSERT INTO daily_logs (device_id, log_date, water_ml, water_goal_ml, water_events, completed_exercises) VALUES (?, ?, 0, ?, '[]', '[]')",
            (device_id, t_date, prof["daily_goal_ml"]),
        )
        conn.commit()
        day_row = cur.execute(
            "SELECT * FROM daily_logs WHERE device_id = ? AND log_date = ?",
            (device_id, t_date),
        ).fetchone()

    return prof, day_row


def build_state_payload(conn, device_id: str):
    prof, day_row = ensure_profile_and_today(conn, device_id)
    cur = conn.cursor()
    alarms = [
        dict(r)
        for r in cur.execute(
            "SELECT id, hour, minute, label, enabled FROM alarms WHERE device_id = ? ORDER BY hour, minute",
            (device_id,),
        ).fetchall()
    ]
    interval_row = cur.execute(
        "SELECT enabled, hours, minutes, seconds, next_trigger_ts FROM interval_settings WHERE device_id = ?",
        (device_id,),
    ).fetchone()
    push_count = cur.execute(
        "SELECT COUNT(*) AS c FROM push_subscriptions WHERE device_id = ?",
        (device_id,),
    ).fetchone()["c"]

    history_rows = cur.execute(
        "SELECT log_date, water_ml, water_goal_ml, water_events, completed_exercises FROM daily_logs WHERE device_id = ? ORDER BY log_date DESC LIMIT 60",
        (device_id,),
    ).fetchall()

    history = []
    for h in history_rows:
        history.append(
            {
                "date": h["log_date"],
                "water_ml": h["water_ml"],
                "water_goal_ml": h["water_goal_ml"],
                "water_events": json.loads(h["water_events"] or "[]"),
                "completed_exercises": json.loads(h["completed_exercises"] or "[]"),
            }
        )

    return {
        "device_id": device_id,
        "today": day_row["log_date"],
        "server_time": now_tr().strftime("%H:%M:%S"),
        "profile": {
            "name": prof["name"],
            "daily_goal_ml": prof["daily_goal_ml"],
            "is_customized": bool(prof["is_customized"]),
        },
        "today_data": {
            "water_ml": day_row["water_ml"],
            "water_goal_ml": prof["daily_goal_ml"],
            "water_events": json.loads(day_row["water_events"] or "[]"),
            "completed_exercises": json.loads(day_row["completed_exercises"] or "[]"),
        },
        "alarms": alarms,
        "interval": dict(interval_row)
        if interval_row
        else {"enabled": 0, "hours": 2, "minutes": 0, "seconds": 0, "next_trigger_ts": 0},
        "push_enabled": push_count > 0,
        "vapid_public_key": VAPID_KEYS.get("public_key", ""),
        "history": history,
    }


def send_push_to_device(conn, device_id: str, title: str, body: str):
    if not WEBPUSH_AVAILABLE or not VAPID_KEYS.get("private_pem"):
        return 0
    rows = conn.execute(
        "SELECT id, endpoint, subscription_json FROM push_subscriptions WHERE device_id = ?",
        (device_id,),
    ).fetchall()
    sent = 0
    payload = json.dumps({"title": title, "body": body, "url": "/"})
    for row in rows:
        try:
            sub_info = json.loads(row["subscription_json"])
            webpush(
                subscription_info=sub_info,
                data=payload,
                vapid_private_key=VAPID_KEYS["private_pem"],
                vapid_claims={"sub": "mailto:admin@suhatirlatici.local"},
            )
            sent += 1
        except WebPushException as ex:
            status = getattr(getattr(ex, "response", None), "status_code", None)
            if status in (404, 410):
                conn.execute("DELETE FROM push_subscriptions WHERE id = ?", (row["id"],))
                conn.commit()
        except Exception:
            pass
    return sent


def scheduler_loop():
    while True:
        try:
            conn = get_db()
            now = now_tr()
            now_ts = time.time()
            cur_date = now.strftime("%Y-%m-%d")
            cur_hour = now.hour
            cur_minute = now.minute

            # 1) Check interval timers
            active_intervals = conn.execute(
                "SELECT device_id, hours, minutes, seconds, next_trigger_ts FROM interval_settings WHERE enabled = 1"
            ).fetchall()
            for iv in active_intervals:
                period = max(5, iv["hours"] * 3600 + iv["minutes"] * 60 + iv["seconds"])
                nxt = iv["next_trigger_ts"] or 0
                if nxt > 0 and now_ts >= nxt:
                    # Advance next trigger cleanly without piling up missed ones
                    new_nxt = now_ts + period
                    conn.execute(
                        "UPDATE interval_settings SET next_trigger_ts = ? WHERE device_id = ?",
                        (new_nxt, iv["device_id"]),
                    )
                    conn.commit()
                    send_push_to_device(
                        conn,
                        iv["device_id"],
                        "💧 Su İçme Vakti!",
                        f"Aralıklı sayacın doldu ({now.strftime('%H:%M:%S')}). Şimdi bir bardak su iç!",
                    )

            # 2) Check daily alarms (exact Istanbul hour & minute, once per date)
            due_alarms = conn.execute(
                "SELECT id, device_id, label, hour, minute FROM alarms WHERE enabled = 1 AND hour = ? AND minute = ? AND (last_triggered_date IS NULL OR last_triggered_date != ?)",
                (cur_hour, cur_minute, cur_date),
            ).fetchall()
            for al in due_alarms:
                conn.execute(
                    "UPDATE alarms SET last_triggered_date = ? WHERE id = ?",
                    (cur_date, al["id"]),
                )
                conn.commit()
                hhmm = f"{al['hour']:02d}:{al['minute']:02d}"
                send_push_to_device(
                    conn,
                    al["device_id"],
                    f"⏰ {hhmm} — {al['label']}",
                    "Günlük su hatırlatıcı alarmın çaldı! Hedefini tamamlamayı unutma 💧",
                )

            conn.close()
        except Exception:
            pass
        time.sleep(1)


_scheduler_started = False
_scheduler_lock = threading.Lock()


def start_scheduler_once():
    global _scheduler_started
    with _scheduler_lock:
        if not _scheduler_started:
            t = threading.Thread(target=scheduler_loop, daemon=True)
            t.start()
            _scheduler_started = True


start_scheduler_once()


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/sw.js")
def service_worker():
    resp = send_from_directory(os.path.join(BASE_DIR, "static"), "sw.js", mimetype="application/javascript")
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/manifest.json")
def manifest():
    return send_from_directory(os.path.join(BASE_DIR, "static"), "manifest.json", mimetype="application/manifest+json")


@app.route("/api/state", methods=["GET"])
def api_state():
    dev_id = get_device_id()
    if not dev_id:
        dev_id = "dev_" + str(uuid.uuid4())
    conn = get_db()
    payload = build_state_payload(conn, dev_id)
    conn.close()
    resp = jsonify(payload)
    resp.set_cookie("su_device_id", dev_id, max_age=60 * 60 * 24 * 365 * 3, samesite="Lax")
    return resp


@app.route("/api/profile", methods=["POST"])
def api_profile():
    dev_id = get_device_id()
    if not dev_id:
        return jsonify({"error": "device_id required"}), 400
    data = request.get_json(force=True) or {}
    name = (data.get("name") or "Benim Profilim").strip()[:40] or "Benim Profilim"
    try:
        goal = max(500, min(10000, int(data.get("daily_goal_ml", 3000))))
    except Exception:
        goal = 3000

    conn = get_db()
    ensure_profile_and_today(conn, dev_id)
    with conn:
        conn.execute(
            "UPDATE profiles SET name = ?, daily_goal_ml = ?, is_customized = 1 WHERE device_id = ?",
            (name, goal, dev_id),
        )
        conn.execute(
            "UPDATE daily_logs SET water_goal_ml = ? WHERE device_id = ? AND log_date = ?",
            (goal, dev_id, today_str()),
        )
    payload = build_state_payload(conn, dev_id)
    conn.close()
    return jsonify(payload)


@app.route("/api/water/add", methods=["POST"])
def api_water_add():
    dev_id = get_device_id()
    if not dev_id:
        return jsonify({"error": "device_id required"}), 400
    data = request.get_json(force=True) or {}
    amount = int(data.get("ml", 250))
    conn = get_db()
    _, day_row = ensure_profile_and_today(conn, dev_id)
    events = json.loads(day_row["water_events"] or "[]")
    new_ml = max(0, day_row["water_ml"] + amount)
    if amount > 0:
        events.insert(0, {"time": now_tr().strftime("%H:%M"), "ml": amount})
    elif amount < 0 and events:
        events.pop(0)

    with conn:
        conn.execute(
            "UPDATE daily_logs SET water_ml = ?, water_events = ? WHERE device_id = ? AND log_date = ?",
            (new_ml, json.dumps(events, ensure_ascii=False), dev_id, day_row["log_date"]),
        )
    payload = build_state_payload(conn, dev_id)
    conn.close()
    return jsonify(payload)


@app.route("/api/water/undo", methods=["POST"])
def api_water_undo():
    dev_id = get_device_id()
    if not dev_id:
        return jsonify({"error": "device_id required"}), 400
    conn = get_db()
    _, day_row = ensure_profile_and_today(conn, dev_id)
    events = json.loads(day_row["water_events"] or "[]")
    new_ml = day_row["water_ml"]
    if events:
        last = events.pop(0)
        new_ml = max(0, new_ml - int(last.get("ml", 0)))
    with conn:
        conn.execute(
            "UPDATE daily_logs SET water_ml = ?, water_events = ? WHERE device_id = ? AND log_date = ?",
            (new_ml, json.dumps(events, ensure_ascii=False), dev_id, day_row["log_date"]),
        )
    payload = build_state_payload(conn, dev_id)
    conn.close()
    return jsonify(payload)


@app.route("/api/workout/toggle", methods=["POST"])
def api_workout_toggle():
    dev_id = get_device_id()
    if not dev_id:
        return jsonify({"error": "device_id required"}), 400
    data = request.get_json(force=True) or {}
    ex_id = (data.get("exercise_id") or "").strip()
    ex_name = (data.get("exercise_name") or ex_id).strip()
    if not ex_id:
        return jsonify({"error": "exercise_id required"}), 400

    conn = get_db()
    _, day_row = ensure_profile_and_today(conn, dev_id)
    completed = json.loads(day_row["completed_exercises"] or "[]")
    # Store objects {id, name, time} or migrate plain strings cleanly
    normalized = []
    found = False
    for item in completed:
        if isinstance(item, dict):
            if item.get("id") == ex_id:
                found = True
            else:
                normalized.append(item)
        elif item == ex_id:
            found = True
        else:
            normalized.append({"id": item, "name": item, "time": ""})
    if not found:
        normalized.append({"id": ex_id, "name": ex_name, "time": now_tr().strftime("%H:%M")})

    with conn:
        conn.execute(
            "UPDATE daily_logs SET completed_exercises = ? WHERE device_id = ? AND log_date = ?",
            (json.dumps(normalized, ensure_ascii=False), dev_id, day_row["log_date"]),
        )
    payload = build_state_payload(conn, dev_id)
    conn.close()
    return jsonify(payload)


@app.route("/api/alarms", methods=["POST"])
def api_alarms_create():
    dev_id = get_device_id()
    if not dev_id:
        return jsonify({"error": "device_id required"}), 400
    data = request.get_json(force=True) or {}
    hour = max(0, min(23, int(data.get("hour", 8))))
    minute = max(0, min(59, int(data.get("minute", 0))))
    label = (data.get("label") or "Su İçme Vakti").strip()[:50] or "Su İçme Vakti"
    alarm_id = str(uuid.uuid4())[:8]

    conn = get_db()
    ensure_profile_and_today(conn, dev_id)
    with conn:
        conn.execute(
            "INSERT INTO alarms (id, device_id, hour, minute, label, enabled, last_triggered_date) VALUES (?, ?, ?, ?, ?, 1, '')",
            (alarm_id, dev_id, hour, minute, label),
        )
    payload = build_state_payload(conn, dev_id)
    conn.close()
    return jsonify(payload)


@app.route("/api/alarms/<alarm_id>/toggle", methods=["POST"])
def api_alarms_toggle(alarm_id):
    dev_id = get_device_id()
    if not dev_id:
        return jsonify({"error": "device_id required"}), 400
    conn = get_db()
    with conn:
        conn.execute(
            "UPDATE alarms SET enabled = CASE WHEN enabled = 1 THEN 0 ELSE 1 END WHERE id = ? AND device_id = ?",
            (alarm_id, dev_id),
        )
    payload = build_state_payload(conn, dev_id)
    conn.close()
    return jsonify(payload)


@app.route("/api/alarms/<alarm_id>", methods=["DELETE"])
def api_alarms_delete(alarm_id):
    dev_id = get_device_id()
    if not dev_id:
        return jsonify({"error": "device_id required"}), 400
    conn = get_db()
    with conn:
        conn.execute("DELETE FROM alarms WHERE id = ? AND device_id = ?", (alarm_id, dev_id))
    payload = build_state_payload(conn, dev_id)
    conn.close()
    return jsonify(payload)


@app.route("/api/interval", methods=["POST"])
def api_interval_update():
    dev_id = get_device_id()
    if not dev_id:
        return jsonify({"error": "device_id required"}), 400
    data = request.get_json(force=True) or {}
    hours = max(0, min(23, int(data.get("hours", 0))))
    minutes = max(0, min(59, int(data.get("minutes", 0))))
    seconds = max(0, min(59, int(data.get("seconds", 0))))
    enabled = 1 if data.get("enabled") else 0
    total_sec = max(5, hours * 3600 + minutes * 60 + seconds) if enabled else 0
    next_ts = (time.time() + total_sec) if enabled else 0

    conn = get_db()
    ensure_profile_and_today(conn, dev_id)
    with conn:
        conn.execute(
            """
            INSERT INTO interval_settings (device_id, enabled, hours, minutes, seconds, next_trigger_ts)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(device_id) DO UPDATE SET
                enabled = excluded.enabled,
                hours = excluded.hours,
                minutes = excluded.minutes,
                seconds = excluded.seconds,
                next_trigger_ts = excluded.next_trigger_ts
            """,
            (dev_id, enabled, hours, minutes, seconds, next_ts),
        )
    payload = build_state_payload(conn, dev_id)
    conn.close()
    return jsonify(payload)


@app.route("/api/push/subscribe", methods=["POST"])
def api_push_subscribe():
    dev_id = get_device_id()
    if not dev_id:
        return jsonify({"error": "device_id required"}), 400
    data = request.get_json(force=True) or {}
    sub = data.get("subscription")
    if not sub or not sub.get("endpoint"):
        return jsonify({"error": "invalid subscription"}), 400

    conn = get_db()
    ensure_profile_and_today(conn, dev_id)
    with conn:
        conn.execute(
            """
            INSERT INTO push_subscriptions (device_id, endpoint, subscription_json, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(endpoint) DO UPDATE SET
                device_id = excluded.device_id,
                subscription_json = excluded.subscription_json
            """,
            (dev_id, sub["endpoint"], json.dumps(sub), now_tr().isoformat()),
        )
    payload = build_state_payload(conn, dev_id)
    conn.close()
    return jsonify(payload)


@app.route("/api/push/test", methods=["POST"])
def api_push_test():
    dev_id = get_device_id()
    if not dev_id:
        return jsonify({"error": "device_id required"}), 400
    conn = get_db()
    sent = send_push_to_device(
        conn,
        dev_id,
        "💧 Test Bildirimi Başarılı!",
        "Telefon bildirimlerin aktif. Alarmların ve sayacın bu şekilde bildirim gönderecek!",
    )
    conn.close()
    return jsonify({"sent": sent})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5001, debug=False)
