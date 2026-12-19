"""Century Renata – daily water quality log.

Residents: read-only dashboard at "/".
Manager: logs in with MANAGER_PIN, adds technicians (name + PIN), can also save readings.
Technician: logs in with name + PIN and saves pH / TDS / hardness readings.
"""
import csv
import hashlib
import hmac
import io
import os
import re
import secrets
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone

from flask import Flask, Response, g, jsonify, request, send_from_directory

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(APP_DIR, "data", "water.db"))
# Manager PIN. TECH_PASSWORD is still accepted so existing deployments keep working.
MANAGER_PIN = os.environ.get("MANAGER_PIN") or os.environ.get("TECH_PASSWORD", "")
SESSION_HOURS = 12

app = Flask(__name__, static_folder=os.path.join(APP_DIR, "static"), static_url_path="/static")

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
  id TEXT PRIMARY KEY,
  date TEXT NOT NULL,
  point TEXT NOT NULL CHECK (point IN ('before','after')),
  ph REAL NOT NULL,
  tds REAL NOT NULL,
  hardness REAL NOT NULL,
  by TEXT NOT NULL DEFAULT '',
  remarks TEXT NOT NULL DEFAULT '',
  ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_readings_date ON readings(date);
CREATE TABLE IF NOT EXISTS technicians (
  name TEXT PRIMARY KEY COLLATE NOCASE,
  salt TEXT NOT NULL,
  pin_hash TEXT NOT NULL,
  created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY,
  role TEXT NOT NULL,
  name TEXT NOT NULL,
  expires REAL NOT NULL
);
"""


def db():
    if "db" not in g:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.executescript(SCHEMA)
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


# ---- brute-force protection (per IP, in memory) ----
_fails = {}
MAX_FAILS, WINDOW = 5, 300


def _ip():
    return request.headers.get("X-Forwarded-For", request.remote_addr or "?").split(",")[0].strip()


def _locked(ip):
    now = time.time()
    recent = [t for t in _fails.get(ip, []) if now - t < WINDOW]
    _fails[ip] = recent
    return len(recent) >= MAX_FAILS


def _fail(ip):
    _fails.setdefault(ip, []).append(time.time())


def _hash_pin(pin, salt):
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 100_000).hex()


def _valid_pin(pin):
    return bool(re.fullmatch(r"\d{4,8}", pin or ""))


def _new_session(role, name):
    token = secrets.token_urlsafe(24)
    exp = time.time() + SESSION_HOURS * 3600
    db().execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
    db().execute("INSERT INTO sessions (token,role,name,expires) VALUES (?,?,?,?)", (token, role, name, exp))
    db().commit()
    return token


def current_user():
    token = request.headers.get("X-Token", "")
    if not token:
        return None
    r = db().execute("SELECT role,name FROM sessions WHERE token=? AND expires>?", (token, time.time())).fetchone()
    return dict(r) if r else None


def require(role=None):
    """Return (user, error_response). role='manager' limits to the manager."""
    u = current_user()
    if not u:
        return None, (jsonify(error="Please log in again."), 401)
    if role == "manager" and u["role"] != "manager":
        return None, (jsonify(error="Only the manager can do this."), 403)
    return u, None


def row_to_dict(r):
    return {k: r[k] for k in r.keys()}


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/readings")
def list_readings():
    rows = db().execute("SELECT * FROM readings ORDER BY date DESC, point LIMIT 2000").fetchall()
    resp = jsonify([row_to_dict(r) for r in rows])
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/api/readings.csv")
def export_csv():
    rows = db().execute("SELECT date,point,ph,tds,hardness,by,remarks,ts FROM readings ORDER BY date DESC, point").fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date", "sample", "pH", "TDS_mg_L", "hardness_mg_L", "tested_by", "remarks", "logged_at"])
    for r in rows:
        w.writerow([r["date"], r["point"], r["ph"], r["tds"], r["hardness"], r["by"], r["remarks"], r["ts"]])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=water-quality.csv"})


# ---------------- login ----------------
@app.post("/api/login")
def login():
    ip = _ip()
    if _locked(ip):
        return jsonify(error="Too many attempts. Please try again in a few minutes."), 429
    body = request.get_json(silent=True) or {}
    name = str(body.get("name", "")).strip()
    pin = str(body.get("pin", "")).strip()
    # Manager: PIN only (name may be blank or "manager").
    if MANAGER_PIN and name.lower() in ("", "manager") and hmac.compare_digest(pin.encode(), MANAGER_PIN.encode()):
        return jsonify(ok=True, role="manager", name="Manager", token=_new_session("manager", "Manager"))
    # Technician: name + PIN.
    if name:
        t = db().execute("SELECT * FROM technicians WHERE name=?", (name,)).fetchone()
        if t and hmac.compare_digest(_hash_pin(pin, t["salt"]), t["pin_hash"]):
            return jsonify(ok=True, role="technician", name=t["name"], token=_new_session("technician", t["name"]))
    _fail(ip)
    if not MANAGER_PIN and not name:
        return jsonify(error="Manager PIN is not set on the server yet."), 503
    return jsonify(error="Incorrect name or PIN."), 401


@app.post("/api/logout")
def logout():
    token = request.headers.get("X-Token", "")
    db().execute("DELETE FROM sessions WHERE token=?", (token,))
    db().commit()
    return jsonify(ok=True)


# ---------------- technicians (manager only) ----------------
@app.get("/api/technicians")
def list_techs():
    _, err = require("manager")
    if err:
        return err
    rows = db().execute("SELECT name,created FROM technicians ORDER BY name").fetchall()
    return jsonify([row_to_dict(r) for r in rows])


@app.post("/api/technicians")
def add_tech():
    _, err = require("manager")
    if err:
        return err
    body = request.get_json(silent=True) or {}
    name = re.sub(r"\s+", " ", str(body.get("name", "")).strip())
    pin = str(body.get("pin", "")).strip()
    if not (2 <= len(name) <= 40):
        return jsonify(error="Name must be 2 to 40 characters."), 400
    if name.lower() == "manager":
        return jsonify(error="That name is reserved."), 400
    if not _valid_pin(pin):
        return jsonify(error="PIN must be 4 to 8 digits."), 400
    salt = secrets.token_hex(16)
    db().execute(
        """INSERT INTO technicians (name,salt,pin_hash,created) VALUES (?,?,?,?)
           ON CONFLICT(name) DO UPDATE SET salt=excluded.salt, pin_hash=excluded.pin_hash""",
        (name, salt, _hash_pin(pin, salt), datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )
    db().execute("DELETE FROM sessions WHERE role='technician' AND name=? COLLATE NOCASE", (name,))
    db().commit()
    return jsonify(ok=True, name=name)


@app.delete("/api/technicians/<name>")
def delete_tech(name):
    _, err = require("manager")
    if err:
        return err
    db().execute("DELETE FROM technicians WHERE name=?", (name,))
    db().execute("DELETE FROM sessions WHERE role='technician' AND name=? COLLATE NOCASE", (name,))
    db().commit()
    return jsonify(ok=True)


# ---------------- readings ----------------
def _num(body, key, lo, hi):
    try:
        v = float(body.get(key))
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number.")
    if not (lo <= v <= hi) or v != v:
        raise ValueError(f"{key} must be between {lo} and {hi}.")
    return v


@app.post("/api/readings")
def save_reading():
    user, err = require()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    try:
        d = str(body.get("date", ""))
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
            raise ValueError("date must be YYYY-MM-DD.")
        if datetime.strptime(d, "%Y-%m-%d").date() > date.today() + timedelta(days=1):
            raise ValueError("date cannot be in the future.")
        point = body.get("point")
        if point not in ("before", "after"):
            raise ValueError("sample must be 'before' or 'after'.")
        ph = _num(body, "ph", 0, 14)
        tds = _num(body, "tds", 0, 20000)
        hard = _num(body, "hardness", 0, 5000)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    # Technicians are recorded under their own name; the manager can type one.
    by = user["name"] if user["role"] == "technician" else (str(body.get("by", "")).strip()[:60] or "Manager")
    rid = f"{d}_{point}"
    db().execute(
        """INSERT INTO readings (id,date,point,ph,tds,hardness,by,remarks,ts)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET ph=excluded.ph, tds=excluded.tds, hardness=excluded.hardness,
             by=excluded.by, remarks=excluded.remarks, ts=excluded.ts""",
        (rid, d, point, ph, tds, hard, by, str(body.get("remarks", ""))[:300].strip(),
         datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )
    db().commit()
    return jsonify(ok=True, id=rid)


@app.delete("/api/readings/<rid>")
def delete_reading(rid):
    _, err = require("manager")
    if err:
        return err
    db().execute("DELETE FROM readings WHERE id=?", (rid,))
    db().commit()
    return jsonify(ok=True)


@app.get("/healthz")
def healthz():
    return jsonify(ok=True)


if __name__ == "__main__":
    if not MANAGER_PIN:
        print("WARNING: MANAGER_PIN is not set – nobody can log in until you set it.")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
