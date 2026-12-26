"""NexusMask API: authentication, in-memory broker links and session control."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import secrets
import smtplib
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .bot_engine import run_web_session
from .risk import validate_session_settings

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path(os.getenv("NEXUS_DATA_DIR", str(ROOT / "backend" / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = Path(os.getenv("NEXUS_DB_PATH", str(DATA_DIR / "nexus.db")))
SECRET_KEY = os.getenv("NEXUS_SECRET_KEY", "").strip()
if SECRET_KEY and (len(SECRET_KEY) < 32 or "REPLACE_WITH" in SECRET_KEY):
    raise RuntimeError("NEXUS_SECRET_KEY must contain at least 32 characters.")
if not SECRET_KEY:
    # No manual secret setup is needed for a first Render deployment. Create a
    # private key in the app data directory; it remains stable while that
    # directory persists. For durable accounts across redeploys, mount a
    # persistent disk and point NEXUS_DATA_DIR at its mount path.
    secret_file = DATA_DIR / ".nexus_secret_key"
    try:
        with secret_file.open("x", encoding="utf-8") as secret_handle:
            secret_handle.write(secrets.token_urlsafe(48))
    except FileExistsError:
        pass
    SECRET_KEY = secret_file.read_text(encoding="utf-8").strip()
    if len(SECRET_KEY) < 32:
        raise RuntimeError(f"The generated signing key at {secret_file} is invalid; remove it and restart the app.")
TOKEN_SECONDS = 14 * 24 * 60 * 60
OTP_SECONDS = 10 * 60
PASSWORD_ITERATIONS = 310_000

ALLOWED_ORIGINS = [
    item.strip()
    for item in os.getenv(
        "NEXUS_ALLOWED_ORIGINS",
        "http://localhost:5500,http://127.0.0.1:5500,http://localhost:8000,http://127.0.0.1:8000",
    ).split(",")
    if item.strip()
]

app = FastAPI(title="NexusMask API", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


class Credentials(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128)


class ForgotPasswordRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class ResetPasswordRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    otp: str = Field(pattern=r"^[0-9]{6}$")
    new_password: str = Field(min_length=12, max_length=128)


class BrokerVerifyRequest(BaseModel):
    mode: str
    ssid: str = Field(min_length=8, max_length=10000)


class StartRequest(BaseModel):
    mode: str
    live_confirmed: bool = False
    timeframe_seconds: int
    expiry_seconds: int
    stake: float
    min_payout: float
    take_profit: float
    stop_loss: float
    max_trades: int
    martingale_max_level: int


@dataclass
class BrokerConnection:
    manager: Any
    client: Any
    mode: str
    balance: float
    connected_at: str


@dataclass
class BotSession:
    status: dict[str, Any] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    report: dict[str, Any] | None = None
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    settings: dict[str, Any] = field(default_factory=dict)


connections: dict[int, dict[str, BrokerConnection]] = {}
sessions: dict[int, BotSession] = {}
connection_lock = asyncio.Lock()


@contextmanager
def _db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _init_db() -> None:
    with _db() as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                salt TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS password_otps (
                email TEXT PRIMARY KEY COLLATE NOCASE,
                otp_hash TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                requested_at INTEGER NOT NULL
            )"""
        )


@app.on_event("startup")
async def startup() -> None:
    _init_db()


def _clean_email(email: str) -> str:
    value = email.strip().lower()
    if "@" not in value or value.startswith("@") or value.endswith("@") or "." not in value.split("@", 1)[1]:
        raise HTTPException(status_code=400, detail="Enter a valid email address.")
    return value


def _password_issue(password: str, email: str = "") -> str:
    if len(password) < 12:
        return "Use at least 12 characters."
    if not any(c.islower() for c in password):
        return "Add at least one lowercase letter."
    if not any(c.isupper() for c in password):
        return "Add at least one uppercase letter."
    if not any(c.isdigit() for c in password):
        return "Add at least one number."
    if not any(not c.isalnum() and not c.isspace() for c in password):
        return "Add at least one symbol."
    local = email.split("@", 1)[0].lower()
    if len(local) >= 4 and local in password.lower():
        return "Do not include your email name in your password."
    return ""


def _hash_password(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PASSWORD_ITERATIONS).hex()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _issue_token(user_id: int) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64(
        json.dumps(
            {"sub": str(user_id), "iat": int(time.time()), "exp": int(time.time()) + TOKEN_SECONDS},
            separators=(",", ":"),
        ).encode()
    )
    signed = f"{header}.{payload}".encode()
    signature = _b64(hmac.new(SECRET_KEY.encode(), signed, hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def _decode_token(token: str) -> int:
    try:
        header, payload, signature = token.split(".")
        expected = _b64(hmac.new(SECRET_KEY.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            raise ValueError("signature")
        padding = "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload + padding))
        if int(data.get("exp", 0)) < int(time.time()):
            raise ValueError("expired")
        return int(data["sub"])
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Your sign-in has expired. Please sign in again.") from exc


def current_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Please sign in to continue.")
    user_id = _decode_token(authorization[7:].strip())
    with _db() as db:
        user = db.execute("SELECT id, email, created_at FROM users WHERE id=?", (user_id,)).fetchone()
    if not user:
        raise HTTPException(status_code=401, detail="Your account could not be found. Please sign in again.")
    return {"id": int(user["id"]), "email": user["email"], "created_at": user["created_at"]}


def _user_payload(user: dict[str, Any]) -> dict[str, Any]:
    return {"id": user["id"], "email": user["email"]}


def _smtp_configured() -> bool:
    return bool(os.getenv("NEXUS_SMTP_HOST") and os.getenv("NEXUS_SMTP_FROM"))


def _send_otp_email(email: str, otp: str) -> None:
    host = os.environ["NEXUS_SMTP_HOST"]
    port = int(os.getenv("NEXUS_SMTP_PORT", "587"))
    username = os.getenv("NEXUS_SMTP_USER", "")
    password = os.getenv("NEXUS_SMTP_PASSWORD", "")
    sender = os.environ["NEXUS_SMTP_FROM"]
    use_tls = os.getenv("NEXUS_SMTP_TLS", "true").lower() == "true"
    message = EmailMessage()
    message["Subject"] = "NexusMask password reset code"
    message["From"] = sender
    message["To"] = email
    message.set_content(
        f"Your NexusMask password reset code is {otp}. It expires in 10 minutes. "
        "If you did not request this, you can ignore this email."
    )
    with smtplib.SMTP(host, port, timeout=20) as smtp:
        if use_tls:
            smtp.starttls()
        if username:
            smtp.login(username, password)
        smtp.send_message(message)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "NexusMask API"}


@app.post("/api/auth/signup")
async def signup(payload: Credentials) -> dict[str, Any]:
    email = _clean_email(payload.email)
    issue = _password_issue(payload.password, email)
    if issue:
        raise HTTPException(status_code=400, detail=issue)
    salt = secrets.token_bytes(16)
    created = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        with _db() as db:
            cur = db.execute(
                "INSERT INTO users(email,salt,password_hash,created_at) VALUES(?,?,?,?)",
                (email, salt.hex(), _hash_password(payload.password, salt), created),
            )
            user_id = int(cur.lastrowid)
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="An account with this email already exists.") from exc
    user = {"id": user_id, "email": email}
    return {"token": _issue_token(user_id), "user": _user_payload(user)}


@app.post("/api/auth/login")
async def login(payload: Credentials) -> dict[str, Any]:
    email = _clean_email(payload.email)
    with _db() as db:
        row = db.execute("SELECT id,email,salt,password_hash FROM users WHERE email=?", (email,)).fetchone()
    if not row:
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")
    salt = bytes.fromhex(row["salt"])
    candidate = _hash_password(payload.password, salt)
    if not hmac.compare_digest(candidate, row["password_hash"]):
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")
    user = {"id": int(row["id"]), "email": row["email"]}
    return {"token": _issue_token(user["id"]), "user": _user_payload(user)}


@app.get("/api/auth/me")
async def me(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return {"user": _user_payload(user)}


@app.post("/api/auth/forgot-password")
async def forgot_password(payload: ForgotPasswordRequest) -> dict[str, str]:
    if not _smtp_configured():
        raise HTTPException(status_code=503, detail="Password recovery email is not configured on the backend. Set the SMTP environment variables first.")
    email = _clean_email(payload.email)
    now = int(time.time())
    with _db() as db:
        user = db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
        previous = db.execute("SELECT requested_at FROM password_otps WHERE email=?", (email,)).fetchone()
        if previous and now - int(previous["requested_at"]) < 60:
            raise HTTPException(status_code=429, detail="Please wait one minute before requesting another code.")
        if not user:
            return {"message": "If this email belongs to a Nexus account, a verification code has been sent."}
        otp = f"{secrets.randbelow(1_000_000):06d}"
        otp_hash = hmac.new(SECRET_KEY.encode(), f"{email}:{otp}".encode(), hashlib.sha256).hexdigest()
        db.execute(
            "INSERT INTO password_otps(email,otp_hash,expires_at,requested_at) VALUES(?,?,?,?) "
            "ON CONFLICT(email) DO UPDATE SET otp_hash=excluded.otp_hash,expires_at=excluded.expires_at,requested_at=excluded.requested_at",
            (email, otp_hash, now + OTP_SECONDS, now),
        )
    try:
        await asyncio.to_thread(_send_otp_email, email, otp)
    except Exception as exc:
        with _db() as db:
            db.execute("DELETE FROM password_otps WHERE email=?", (email,))
        raise HTTPException(status_code=503, detail="The verification email could not be sent. Check backend SMTP settings.") from exc
    return {"message": "Check your registered email for the six-digit code. It expires in 10 minutes."}


@app.post("/api/auth/reset-password")
async def reset_password(payload: ResetPasswordRequest) -> dict[str, str]:
    email = _clean_email(payload.email)
    issue = _password_issue(payload.new_password, email)
    if issue:
        raise HTTPException(status_code=400, detail=issue)
    now = int(time.time())
    expected = hmac.new(SECRET_KEY.encode(), f"{email}:{payload.otp}".encode(), hashlib.sha256).hexdigest()
    with _db() as db:
        row = db.execute("SELECT otp_hash,expires_at FROM password_otps WHERE email=?", (email,)).fetchone()
        if not row or int(row["expires_at"]) < now or not hmac.compare_digest(row["otp_hash"], expected):
            raise HTTPException(status_code=400, detail="The verification code is invalid or expired.")
        salt = secrets.token_bytes(16)
        db.execute(
            "UPDATE users SET salt=?,password_hash=? WHERE email=?",
            (salt.hex(), _hash_password(payload.new_password, salt), email),
        )
        db.execute("DELETE FROM password_otps WHERE email=?", (email,))
    return {"message": "Password reset. Sign in with your new password."}


def _broker_class() -> Any:
    try:
        from BinaryOptionsToolsV2 import PocketOptionAsync
        return PocketOptionAsync
    except ImportError:
        try:
            from BinaryOptionsToolsV2.pocketoption import PocketOptionAsync
            return PocketOptionAsync
        except ImportError as exc:
            raise HTTPException(status_code=503, detail="BinaryOptionsToolsV2 is not installed on the backend.") from exc


async def _maybe_await(value: Any) -> Any:
    if hasattr(value, "__await__"):
        return await value
    return value


async def _close_manager(manager: Any) -> None:
    exit_method = getattr(manager, "__aexit__", None)
    if callable(exit_method):
        try:
            await _maybe_await(exit_method(None, None, None))
        except Exception:
            pass


async def _get_connection(user_id: int, mode: str) -> BrokerConnection | None:
    return connections.get(user_id, {}).get(mode)


@app.get("/api/bot/connections")
async def broker_connections(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    user_id = user["id"]
    stored = connections.get(user_id, {})
    result: dict[str, Any] = {"demo": None, "live": None}
    for mode in ("demo", "live"):
        conn = stored.get(mode)
        if conn:
            result[mode] = {
                "connected": True,
                "balance": conn.balance,
                "connected_at": conn.connected_at,
            }
        else:
            result[mode] = {"connected": False, "needs_relink": False}
    return {"connections": result}


@app.post("/api/bot/verify")
async def verify_broker(payload: BrokerVerifyRequest, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    mode = payload.mode.strip().lower()
    if mode not in {"demo", "live"}:
        raise HTTPException(status_code=400, detail="Choose demo or live account mode.")
    user_id = user["id"]
    active = sessions.get(user_id)
    if active and active.status.get("status") in {"starting", "running", "stopping"}:
        raise HTTPException(status_code=409, detail="Stop the active session before replacing a broker connection.")

    manager = _broker_class()(payload.ssid.strip())
    try:
        enter = getattr(manager, "__aenter__", None)
        if not callable(enter):
            raise RuntimeError("This broker SDK version does not expose the expected async connection interface.")
        client = await _maybe_await(enter())
        if client is None:
            client = manager
        wait_assets = getattr(client, "wait_for_assets", None)
        if callable(wait_assets):
            await _maybe_await(wait_assets(timeout=45.0))
        valid_checker = getattr(client, "is_ssid_valid", None)
        if callable(valid_checker):
            valid = await _maybe_await(valid_checker())
            if valid is False:
                raise RuntimeError("Pocket Option rejected the supplied SSID.")
        mode_checker = getattr(client, "is_demo", None)
        if not callable(mode_checker):
            raise RuntimeError("The broker SDK cannot confirm whether this connection is demo or live.")
        is_demo = await _maybe_await(mode_checker())
        if is_demo is None or bool(is_demo) != (mode == "demo"):
            raise RuntimeError(f"The supplied SSID is not a confirmed {mode.upper()} account.")
        balance = float(await _maybe_await(client.balance()))
        if not (balance >= 0):
            raise RuntimeError("Broker returned an invalid account balance.")
    except HTTPException:
        await _close_manager(manager)
        raise
    except Exception as exc:
        await _close_manager(manager)
        raise HTTPException(status_code=400, detail=str(exc) or "Could not verify the broker account.") from exc

    async with connection_lock:
        connections.setdefault(user_id, {})
        previous = connections[user_id].get(mode)
        connections[user_id][mode] = BrokerConnection(
            manager=manager,
            client=client,
            mode=mode,
            balance=balance,
            connected_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
    if previous:
        await _close_manager(previous.manager)
    return {"connected": True, "mode": mode, "balance": balance}


@app.post("/api/bot/forget")
async def forget_broker(user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    user_id = user["id"]
    active = sessions.get(user_id)
    if active and active.status.get("status") in {"starting", "running", "stopping"}:
        raise HTTPException(status_code=409, detail="Stop the active session before disconnecting broker accounts.")
    old = connections.pop(user_id, {})
    await asyncio.gather(*(_close_manager(item.manager) for item in old.values()))
    return {"disconnected": True}


def _append_event(session: BotSession, message: str, style: str = "") -> None:
    session.events.append({
        "time": datetime.now().astimezone().strftime("%H:%M:%S"),
        "message": message,
        "style": style if style in {"green", "red", "yellow"} else "",
    })
    if len(session.events) > 1500:
        session.events = session.events[-1000:]


async def _run_session(user_id: int, session: BotSession, connection: BrokerConnection) -> None:
    def on_status(update: dict[str, Any]) -> None:
        session.status.update(update)

    def on_event(message: str, style: str) -> None:
        _append_event(session, message, style)

    try:
        report = await run_web_session(
            connection.client,
            session.settings,
            session.stop_event,
            on_status,
            on_event,
        )
        session.report = report
        session.status.update(report)
    except asyncio.CancelledError:
        session.status["status"] = "stopped"
        session.status["stop_reason"] = "Backend task cancelled."
        _append_event(session, "Session task cancelled by the backend.", "yellow")
        raise
    except Exception as exc:
        session.status["status"] = "error"
        session.status["error"] = str(exc)
        session.status["stop_reason"] = str(exc)
        session.report = {
            "status": "error",
            "mode": connection.mode,
            "trades": int(session.status.get("trades", 0)),
            "wins": int(session.status.get("wins", 0)),
            "losses": int(session.status.get("losses", 0)),
            "pnl": float(session.status.get("pnl", 0.0)),
            "error": str(exc),
            "stop_reason": str(exc),
            "runtime_seconds": 0,
            "take_profit": session.settings.get("take_profit"),
            "stop_loss": session.settings.get("stop_loss"),
            "expiry": f"{session.settings.get('expiry_seconds', 0)} seconds",
            "martingale_max_level": session.settings.get("martingale_max_level", 0),
        }
        _append_event(session, f"SESSION ERROR | {exc}", "red")


@app.post("/api/bot/start")
async def start_bot(payload: StartRequest, user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    user_id = user["id"]
    mode = payload.mode.strip().lower()
    connection = await _get_connection(user_id, mode)
    if not connection:
        raise HTTPException(status_code=409, detail=f"No active {mode.upper()} broker connection. Link it in Settings first.")
    try:
        latest_balance = float(await _maybe_await(connection.client.balance()))
        settings = validate_session_settings(payload.model_dump(), latest_balance)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=409, detail=f"Could not verify broker balance: {exc}") from exc

    old_session = sessions.get(user_id)
    if old_session and old_session.status.get("status") in {"starting", "running", "stopping"}:
        raise HTTPException(status_code=409, detail="A bot session is already running for this account.")

    session = BotSession(
        status={
            "status": "starting",
            "mode": mode,
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "draws": 0,
            "pnl": 0.0,
            "win_rate": 0.0,
            "account_balance": latest_balance,
            "expiry_seconds": settings["expiry_seconds"],
            "take_profit": settings["take_profit"],
            "stop_loss": settings["stop_loss"],
            "martingale_level": 0,
            "martingale_max_level": settings["martingale_max_level"],
        },
        settings=settings,
    )
    _append_event(session, f"Starting {mode.upper()} session…", "yellow")
    sessions[user_id] = session
    session.task = asyncio.create_task(_run_session(user_id, session, connection))
    return {"status": "starting", "message": "Bot session accepted."}


@app.get("/api/bot/status")
async def bot_status(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    session = sessions.get(user["id"])
    if not session:
        return {
            "status": "idle",
            "mode": "demo",
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "draws": 0,
            "pnl": 0.0,
            "win_rate": 0.0,
            "account_balance": None,
        }
    return dict(session.status)


@app.get("/api/bot/events")
async def bot_events(after: int = Query(default=0, ge=0), user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    session = sessions.get(user["id"])
    if not session:
        return {"events": [], "next": 0}
    cursor = min(after, len(session.events))
    return {"events": session.events[cursor:], "next": len(session.events)}


@app.post("/api/bot/stop")
async def stop_bot(user: dict[str, Any] = Depends(current_user)) -> dict[str, str]:
    session = sessions.get(user["id"])
    if not session or session.status.get("status") not in {"starting", "running", "stopping"}:
        return {"status": "idle", "message": "No active bot session."}
    session.stop_event.set()
    session.status["status"] = "stopping"
    _append_event(session, "Stop requested. Any open contract will be allowed to expire and settle.", "yellow")
    return {"status": "stopping", "message": "Stop request accepted."}


@app.get("/api/bot/report")
async def bot_report(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    session = sessions.get(user["id"])
    if not session or not session.report:
        raise HTTPException(status_code=404, detail="No completed session report is available.")
    return session.report


@app.on_event("shutdown")
async def shutdown() -> None:
    for session in sessions.values():
        if session.status.get("status") in {"starting", "running", "stopping"}:
            session.stop_event.set()
    tasks = [s.task for s in sessions.values() if s.task and not s.task.done()]
    if tasks:
        try:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=30)
        except asyncio.TimeoutError:
            for task in tasks:
                task.cancel()
    all_connections = [conn for per_user in connections.values() for conn in per_user.values()]
    await asyncio.gather(*(_close_manager(conn.manager) for conn in all_connections))
    connections.clear()


# Serve the browser client from the same origin as the API in hosted deployments.
# Keep this mount last so it does not shadow API, health, or documentation routes.
app.mount("/", StaticFiles(directory=ROOT / "frontend", html=True), name="frontend")
