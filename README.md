# NexusMask Web Bot

An organised browser frontend + FastAPI backend + Pocket Option bot package. The frontend and API can run together as one FastAPI service on Render, or as separate processes for local browser testing.

## Project layout

```text
NexusMask_WebApp/
├── app.py                 # Render / Uvicorn ASGI entry point
├── requirements.txt       # Root dependency file for Render
├── backend/
│   ├── app.py
│   ├── bot_engine.py
│   ├── risk.py
│   └── requirements.txt
├── bot/
│   ├── NexusMask_5s_Bot.py
│   └── web_strategy_adapter.py
├── frontend/
│   ├── index.html
│   ├── css/styles.css
│   ├── js/app.js
│   ├── js/config.js
│   └── assets/
├── tests/
├── .env.example
└── README.md
```

## Local browser test (no deployment)

For local browser testing, the frontend and API run as separate processes. The included frontend config detects port `5500` and points API calls to `http://127.0.0.1:8000`. On Render, FastAPI serves both frontend and API from the same origin, so the frontend automatically uses relative API paths.

### 1. Extract and install

On an Ubuntu shell (including Ubuntu running inside Termux), install Python tools if needed, then extract the ZIP and enter the project folder:

```bash
apt update
apt install -y python3 python3-venv python3-pip unzip
cd ~
unzip NexusMask_WebApp.zip
cd ~/NexusMask_WebApp
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

If the ZIP is in another folder, use its full path in the `unzip` command. The trading integration needs an internet connection and a BinaryOptionsToolsV2 version compatible with the installed Python/platform.

### 2. Start the API (terminal 1)

From the project root, with the virtual environment active:

```bash
cd ~/NexusMask_WebApp
source .venv/bin/activate
export NEXUS_ENV=development
export NEXUS_ALLOWED_ORIGINS=http://127.0.0.1:5500,http://localhost:5500
python -m uvicorn backend.app:app --host 127.0.0.1 --port 8000
```

Leave this terminal running. Check the backend in your browser at:

- Health check: `http://127.0.0.1:8000/health`
- Interactive API docs: `http://127.0.0.1:8000/docs`

The health endpoint should return a successful response before you test the web interface.

### 3. Start the website (terminal 2)

Open another Ubuntu/Termux terminal, then run:

```bash
cd ~/NexusMask_WebApp/frontend
python3 -m http.server 5500 --bind 127.0.0.1
```

Leave this terminal running too. Open the browser on the **same phone/device** and visit:

`http://127.0.0.1:5500`

Do not open `index.html` as a `file://` URL; use the local HTTP address above.

### 4. Test the account and web interface

1. Create a Nexus account in the web app and sign in. Use a test email address you control; email-based password recovery requires SMTP configuration and is not needed for initial login testing.
2. Start by linking your **Pocket Option DEMO** account using its own SSID. The backend verifies the account mode before it accepts the connection.
3. Open Settings, switch the account selector to **LIVE**, and link the separate LIVE account SSID. The backend keeps DEMO and LIVE connections in separate slots for that user, so you can switch between them without replacing one with the other.
4. Return to DEMO first. Use a small base stake, low trade cap, conservative Martingale levels (or 0), and clearly defined TP/SL. Confirm the selected expiry and review the live session status/report.
5. Test LIVE mode only after DEMO behaviour is understood. LIVE mode requires the explicit acknowledgement in Settings, uses real funds, caps the session stop-loss at 10% of verified balance, and caps the maximum trades at 100.

**Both account modes are implemented and selectable.** Each mode must be linked separately with the matching Pocket Option SSID. The API checks the broker-reported account type both when linking and before a session/order; a DEMO SSID cannot be used as LIVE, or vice versa. Whether your installed BinaryOptionsToolsV2 release can connect and verify both modes must be confirmed against your actual broker accounts.

### 5. Stop the local test

Stop each server with `Ctrl+C` in its own terminal. Broker connections are held in backend memory, so stopping/restarting the API clears them and you must link the account again.

## What the web engine includes

- User-selected contract expiry: 5, 10, 15, 30, 60, 120 or 180 seconds.
- Automatic analysis timeframe: 5s expiry → 5s candles; 10s → 5s; 15s → 5s; 30s → 15s; 60s → 30s; 120s → 60s; 180s → 60s.
- Minimum payout threshold of at least 92%.
- User-entered Martingale recovery levels from 0–10, using a 2× multiplier after losses. Wins reset to base stake; draws keep the current level; exhausting the configured ladder resets it.
- Session take-profit and stop-loss checks, maximum trade count and current session status/report.
- Independent DEMO and LIVE broker connections per user, plus explicit LIVE acknowledgement and server-side account-mode verification.
- Broker SSIDs held in backend process memory; raw SSIDs are not written to the account database or logs.

The EMA 8/21, RSI(2), activity confirmation and signal-ranking logic from the uploaded bot are kept in the strategy module. The web adapter adds configurable timeframe/freshness and payout handling around those signal functions. The standalone bot file remains in `bot/NexusMask_5s_Bot.py`; the web session engine applies the requested expiry, stake progression and risk controls.

## TP/SL and Martingale limitation

TP and SL are **session entry limits**, not broker-side early-close orders. An already-open fixed-expiry contract must settle before the engine prevents another entry. The final P/L can cross the TP target by the result of that last contract. Before each order, the backend checks the stake against the remaining stop-loss budget and account balance; an unsafe recovery stake can reset to base stake or halt new entries. Martingale increases exposure and does not guarantee recovery or improve signal probability.

## Tests

From the project root, with dependencies installed:

```bash
source .venv/bin/activate
python -m unittest discover -s tests -v
python -m py_compile backend/app.py backend/bot_engine.py backend/risk.py bot/NexusMask_5s_Bot.py bot/web_strategy_adapter.py
node --check frontend/js/app.js
```

## Deploy on Render from GitHub (frontend + API together)

No custom environment variables are required for the first deployment. Render automatically provides the `PORT` variable used by the start command. The app creates its own private signing key and local SQLite database the first time it starts.

### 1. Put the project in GitHub

Create a GitHub repository, then upload the **contents inside** the `NexusMask_WebApp` folder. Make sure `app.py` and `requirements.txt` are directly at the top level of the repository, alongside the `backend`, `bot`, `frontend` and `tests` folders. Do not upload only the ZIP file.

Your repository should look like this:

```text
repository-root/
├── app.py
├── requirements.txt
├── backend/
├── bot/
├── frontend/
├── tests/
└── README.md
```

### 2. Import the repository into Render

In Render, choose **New + → Web Service**, connect GitHub, and select this repository. Use these settings:

- **Runtime:** Python 3
- **Root Directory:** leave blank when `app.py` is at the top level of the repository
- **Build Command:** `pip install -r requirements.txt`
- **Start Command:** `uvicorn app:app --host 0.0.0.0 --port $PORT`
- **Health Check Path:** `/health`

If you uploaded the whole `NexusMask_WebApp` folder as a subfolder inside the repository instead, set **Root Directory** to `NexusMask_WebApp`.

### 3. Environment variables

For the first deployment, leave Render's **Environment Variables** section empty. You do not need to create `NEXUS_ENV`, `NEXUS_SECRET_KEY`, or `NEXUS_DATA_DIR` yourself. Render supplies `PORT` automatically, and the app generates its own private key on startup.

Optional, only when you later attach a Render persistent disk mounted at `/var/data`, add this one variable:

| Key | Value |
|---|---|
| `NEXUS_DATA_DIR` | `/var/data` |

The database and generated signing key are kept in that directory. Without a persistent disk, they use the service's local filesystem; account records can be lost when Render replaces or redeploys the instance, and users may need to sign in again. Persistent storage is a later upgrade, not a requirement to get the app running.

Email-based password recovery also needs SMTP settings. It is optional; account registration and normal sign-in do not require an email service. The Pocket Option SSID is entered into the app itself after it opens; it is not a Render environment variable and must not be committed to GitHub.

The frontend and API are served by the same FastAPI service. No separate static site, frontend URL, or CORS configuration is needed for this deployment.

### Important runtime limitations

The bot's active broker connections and sessions are held in process memory. Keep the Render service to **one worker / one instance**; multiple workers or instances will not share broker sessions. A restart disconnects broker sessions, so the account must be linked again. Render sleep/restart behaviour and available outbound networking can affect broker connectivity. Verify DEMO operation before using LIVE funds.

This first backend is single-process and stores broker clients in memory. It is not yet a production design for thousands of simultaneous users or multiple API workers; that requires shared session/worker coordination, persistent account storage, secure secret handling, broker connection lifecycle management and monitoring.
