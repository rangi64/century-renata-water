# Century Renata – Water Quality Log

Daily **pH, TDS and hardness** readings for the apartment water softener.
Residents see a live dashboard (latest status, trend charts, history). Only the manager and registered technicians, with a PIN, can add or correct readings.

## Run locally
```bash
pip install -r requirements.txt
MANAGER_PIN='1234' python app.py   # http://localhost:5000
```
Without `MANAGER_PIN`, nobody can log in (safe default).

## Deploy so all residents can open it
**PythonAnywhere (free, files persist):** upload the folder, create a Flask web app pointing to `app.py`, set `MANAGER_PIN` in the WSGI file (`os.environ[...]`), reload.

**Render / Railway:** new Web Service from this repo, build `pip install -r requirements.txt`, start `gunicorn app:app`, add env vars `MANAGER_PIN` and `DB_PATH=/var/data/water.db`, and attach a persistent disk at `/var/data`. Free tiers without a disk lose data on redeploy.

Share the link (or a QR code) in the resident WhatsApp group / notice board.

## Using it
- Manager: log in with the manager PIN (leave the name blank). Under **Manage technicians** add each technician's name and a 4–8 digit PIN. Adding the same name again changes the PIN. The manager can also add and delete readings.
- Technician: log in with name + PIN, pick date and sample (before/after softener), enter values, **Save**. Saving the same date and sample again replaces the entry.
- Export all data: `/api/readings.csv`

## Limits (edit in `static/index.html`, object `LIMITS`)
Defaults: pH 6.5–8.5, TDS 20–30 mg/L good (watch otherwise, action at 50 and above), hardness after softener ≤ 75 mg/L (watch up to 200, action above). These are starting points; confirm with your water consultant.

## Security notes
Use HTTPS (Render/PythonAnywhere provide it) and a strong password. Failed logins are rate-limited per IP.
