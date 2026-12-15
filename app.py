"""
Concrete crack and healing monitor - server
Run:  python app.py      then open http://localhost:5000
Needs: pip install Flask requests Pillow
"""
import json
import os
import sqlite3
import time

import requests
from flask import Flask, jsonify, render_template, request
from PIL import Image, ImageChops

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(APP_DIR, "monitor2.db")
IMAGE_DIR = os.path.join(APP_DIR, "static", "images")

# Telegram phone alert. Leave both empty to switch it off.
TELEGRAM_TOKEN = ""
TELEGRAM_CHAT_ID = ""

# Colour range counted as "healed" (yellow deposit). PIL HSV scale, 0-255.
# Tune these for your camera and lighting.
HEAL_HUE = (25, 45)
HEAL_SAT_MIN = 44
HEAL_VAL_MIN = 115

app = Flask(__name__)
last_telegram = 0


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = db()
    conn.execute("""CREATE TABLE IF NOT EXISTS readings (
        id INTEGER PRIMARY KEY AUTOINCREMENT, t REAL, device_id TEXT,
        temperature REAL, humidity REAL, moisture REAL, vibration INTEGER,
        vib_per_min INTEGER, health INTEGER, status TEXT, lv TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS images (
        id INTEGER PRIMARY KEY AUTOINCREMENT, t REAL, filename TEXT, healed_pct REAL)""")
    conn.commit()
    conn.close()


def level(v, watch_hi=None, alert_hi=None, watch_lo=None, alert_lo=None):
    """Return 'ok', 'watch' or 'alert' for one reading. Limits are placeholders: adjust them."""
    if v is None:
        return "ok"
    if (alert_hi is not None and v > alert_hi) or (alert_lo is not None and v < alert_lo):
        return "alert"
    if (watch_hi is not None and v > watch_hi) or (watch_lo is not None and v < watch_lo):
        return "watch"
    return "ok"


def healed_percent(path):
    """Share of the photo (in %) that has the yellow healed colour."""
    im = Image.open(path).convert("RGB")
    im.thumbnail((320, 320))
    h, s, v = im.convert("HSV").split()
    mask = h.point(lambda p: 255 if HEAL_HUE[0] <= p <= HEAL_HUE[1] else 0)
    mask = ImageChops.multiply(mask, s.point(lambda p: 255 if p >= HEAL_SAT_MIN else 0))
    mask = ImageChops.multiply(mask, v.point(lambda p: 255 if p >= HEAL_VAL_MIN else 0))
    return round(100.0 * mask.histogram()[255] / (im.width * im.height), 1)


def send_telegram(text):
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        return
    try:
        requests.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                     params={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=5)
    except Exception as e:
        print("Telegram failed:", e)


@app.route("/")
def dashboard():
    return render_template("dashboard.html")


@app.route("/api/sensor", methods=["POST"])
def sensor():
    global last_telegram
    d = request.get_json(force=True, silent=True) or {}

    def num(key):
        try:
            return float(d[key])
        except (KeyError, TypeError, ValueError):
            return None

    temp, hum, moist = num("temperature"), num("humidity"), num("moisture")
    vib = int(bool(d.get("vibration", 0)))
    now = time.time()

    conn = db()
    hits = conn.execute("SELECT COUNT(*) FROM readings WHERE t > ? AND vibration = 1",
                        (now - 60,)).fetchone()[0] + vib

    lv = {
        "temperature": level(temp, watch_hi=40, alert_hi=45, watch_lo=15, alert_lo=5),
        "humidity": level(hum, watch_hi=80, alert_hi=85, watch_lo=30),
        "moisture": level(moist, watch_hi=59.9),
        "vibration": level(hits, watch_hi=2, alert_hi=9),
    }
    penalty = {"ok": 0, "watch": 10, "alert": 30}
    health = max(0, 100 - sum(penalty[x] for x in lv.values()))
    status = "alert" if "alert" in lv.values() else "watch" if "watch" in lv.values() else "ok"

    conn.execute("""INSERT INTO readings (t, device_id, temperature, humidity, moisture,
                    vibration, vib_per_min, health, status, lv) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                 (now, d.get("device_id", "esp8266"), temp, hum, moist, vib, hits,
                  health, status, json.dumps(lv)))
    conn.commit()
    conn.close()

    if status == "alert" and now - last_telegram > 600:
        last_telegram = now
        send_telegram(f"ALERT on the concrete block: {lv} | temp {temp}, humidity {hum}, "
                      f"moisture {moist}, vibration {hits}/min")

    return jsonify(status=status, health=health,
                   cmd="ALARM_ON" if status == "alert" else "ALARM_OFF")


@app.route("/api/image", methods=["POST"])
def image():
    f = request.files.get("image")
    if not f:
        return jsonify(status="error", message="no image field"), 400
    name = f"{request.form.get('device_id', 'esp32cam')}_{time.strftime('%Y%m%d_%H%M%S')}.jpg"
    path = os.path.join(IMAGE_DIR, name)
    f.save(path)
    try:
        pct = healed_percent(path)
    except Exception as e:
        print("Photo analysis failed:", e)
        pct = None
    conn = db()
    conn.execute("INSERT INTO images (t, filename, healed_pct) VALUES (?,?,?)",
                 (time.time(), name, pct))
    conn.commit()
    conn.close()
    return jsonify(status="ok", filename=name, healed_pct=pct)


@app.route("/api/state")
def state():
    conn = db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM readings ORDER BY id DESC LIMIT 8")]
    imgs = [dict(r) for r in conn.execute("SELECT * FROM images ORDER BY id DESC LIMIT 6")]
    conn.close()
    for r in rows:
        r["lv"] = json.loads(r["lv"])
    return jsonify(readings=rows, images=imgs)


os.makedirs(IMAGE_DIR, exist_ok=True)
init_db()  # runs on every start, including when Render starts the app with gunicorn

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
