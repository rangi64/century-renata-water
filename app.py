"""Century Renata – daily water quality log.

Residents: read-only dashboard at "/".
Technician: logs in with TECH_PASSWORD and saves pH / TDS / hardness readings.
"""
import csv
import hmac
import io
import os
import re
import sqlite3
import time
from datetime import date, datetime, timezone

from flask import Flask, Response, g, jsonify, request, send_from_directory

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(APP_DIR, "data", "water.db"))
TECH_PASSWORD = os.environ.get("TECH_PASSWORD", "")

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


# ---- simple brute-force protection (per IP, in memory) ----
_fails = {}
MAX_FAILS, WINDOW = 5, 300


def _ip():
    return request.headers.get("X-Forwarded-For", request.remote_addr or "?").split(",")[0].strip()


def _locked(ip):
    now = time.time()
    recent = [t for t in _fails.get(ip, []) if now - t < WINDOW]
    _fails[ip] = recent
    return len(recent) >= MAX_FAILS


def _password_ok(pw):
    return bool(TECH_PASSWORD) and hmac.compare_digest(str(pw or "").encode(), TECH_PASSWORD.encode())


def require_tech():
    """Return an error response, or None when the request is authorised."""
    ip = _ip()
    if not TECH_PASSWORD:
        return jsonify(error="Technician password is not configured on the server."), 503
    if _locked(ip):
        return jsonify(error="Too many attempts."), 429
    if not _password_ok(request.headers.get("X-Tech-Key")):
        _fails.setdefault(ip, []).append(time.time())
        return jsonify(error="Unauthorised."), 401
    return None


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


@app.post("/api/login")
def login():
    ip = _ip()
    if _locked(ip):
        return jsonify(error="Too many attempts."), 429
    pw = (request.get_json(silent=True) or {}).get("password")
    if _password_ok(pw):
        return jsonify(ok=True)
    _fails.setdefault(ip, []).append(time.time())
    return jsonify(error="Incorrect password."), 401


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
    err = require_tech()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    try:
        d = str(body.get("date", ""))
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
            raise ValueError("date must be YYYY-MM-DD.")
        if datetime.strptime(d, "%Y-%m-%d").date() > date.today():
            raise ValueError("date cannot be in the future.")
        point = body.get("point")
        if point not in ("before", "after"):
            raise ValueError("sample must be 'before' or 'after'.")
        ph = _num(body, "ph", 0, 14)
        tds = _num(body, "tds", 0, 20000)
        hard = _num(body, "hardness", 0, 5000)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    rid = f"{d}_{point}"
    db().execute(
        """INSERT INTO readings (id,date,point,ph,tds,hardness,by,remarks,ts)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET ph=excluded.ph, tds=excluded.tds, hardness=excluded.hardness,
             by=excluded.by, remarks=excluded.remarks, ts=excluded.ts""",
        (rid, d, point, ph, tds, hard,
         str(body.get("by", ""))[:60].strip(), str(body.get("remarks", ""))[:300].strip(),
         datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )
    db().commit()
    return jsonify(ok=True, id=rid)


@app.delete("/api/readings/<rid>")
def delete_reading(rid):
    err = require_tech()
    if err:
        return err
    db().execute("DELETE FROM readings WHERE id=?", (rid,))
    db().commit()
    return jsonify(ok=True)


@app.get("/healthz")
def healthz():
    return jsonify(ok=True)


if __name__ == "__main__":
    if not TECH_PASSWORD:
        print("WARNING: TECH_PASSWORD is not set – saving readings is disabled until you set it.")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
