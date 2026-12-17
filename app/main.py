"""TapoVault - manual RTSP recording with a small web GUI.

One camera (Tapo C500 in v1). Go2rtc (sidecar container) holds the single
connection to the camera; ffmpeg records from go2rtc locally so the GUI
preview and the recording never fight over the camera's one stream slot.
Credentials live only in config/settings.json (chmod 600) and the generated
go2rtc.yaml; they are never returned by the API or written to logs.
"""
import base64
import hashlib
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from psycopg.rows import dict_row
from pydantic import BaseModel

import psycopg
from argon2 import PasswordHasher
from cryptography.fernet import Fernet

APP_DIR = Path(__file__).resolve().parent
CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", APP_DIR / "config"))
SETTINGS_FILE = CONFIG_DIR / "settings.json"
GO2RTC_CONFIG = Path(os.environ.get("GO2RTC_CONFIG", APP_DIR / "go2rtc-config" / "go2rtc.yaml"))
RECORDINGS_ROOT = Path(os.environ.get("RECORDINGS_ROOT", "/recordings"))
GO2RTC_RTSP = os.environ.get("GO2RTC_RTSP", "rtsp://127.0.0.1:8554/cam1")
GO2RTC_API = os.environ.get("GO2RTC_API", "http://127.0.0.1:1984")
MEDIA_EXTS = {".mp4", ".mkv", ".mov", ".ts"}

# Postgres (account system): connection from env (config/db.env in compose).
PGHOST = os.environ.get("PGHOST", "127.0.0.1")
PGPORT = int(os.environ.get("PGPORT", "5432"))
PGDATABASE = os.environ.get("PGDATABASE", "taporecorder")
PGUSER = os.environ.get("PGUSER", "taporecorder_app")
PGPASSWORD = os.environ.get("PGPASSWORD", "")
SESSION_COOKIE = "tr_session"
SESSION_DAYS = 7
PBKDF2_ITERATIONS = 600_000

app = FastAPI(title="TapoVault")


# ---------------------------------------------------------------- settings
DEFAULTS = {
    "camera_name": "Tapo C500",
    "camera_ip": "",
    "camera_username": "",
    "camera_password": "",
    "rtsp_port": 554,
    "stream_path": "/stream1",
    "use_go2rtc_relay": True,
    "format": "mp4",            # mp4 | mkv
    "segment_minutes": 10,
    "include_audio": True,
    "record_subfolder": "",     # relative to RECORDINGS_ROOT
    "retention_days": 0,        # 0 = off
    "retention_max_gb": 0,      # 0 = off
    # Fingerprint of the last login that passed a connection test (set only
    # on success). Used to warn when a Save replaces a working login with
    # one that fails. working_hash is never exposed via the API.
    "working_hash": "",
    "working_user": "",
    "working_ip": "",
}


def load_settings() -> dict:
    s = dict(DEFAULTS)
    try:
        data = json.loads(SETTINGS_FILE.read_text())
        if isinstance(data, dict):
            s.update({k: data[k] for k in DEFAULTS if k in data})
    except Exception:
        pass
    return s


def save_settings(s: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(SETTINGS_FILE)


def masked(s: dict) -> dict:
    out = dict(s)
    out["camera_password"] = ""
    out["password_set"] = bool(s.get("camera_password"))
    out.pop("working_hash", None)  # credential fingerprint: never expose
    return out


# ---------------------------------------------------------------- helpers
def clean_segment(v: str, default="") -> str:
    """One safe relative path segment (no ../, no leading /)."""
    v = (v or "").strip().replace("\\", "/")
    parts = [p for p in v.split("/") if p not in ("", ".", "..")]
    return "/".join(parts) if parts else default


def safe_name(v: str) -> str:
    v = re.sub(r"[^A-Za-z0-9 _-]", "_", (v or "camera").strip())
    return v.strip(" .") or "camera"


def rtsp_url(s: dict, password: str | None = None) -> str:
    user = quote(s.get("camera_username") or "", safe="")
    pw = quote(password if password is not None else (s.get("camera_password") or ""), safe="")
    ip = (s.get("camera_ip") or "").strip()
    port = int(s.get("rtsp_port") or 554)
    path = s.get("stream_path") or "/stream1"
    if not path.startswith("/"):
        path = "/" + path
    auth = f"{user}:{pw}@" if user else ""
    return f"rtsp://{auth}{ip}:{port}{path}"


def sanitize(text: str, s: dict) -> str:
    out = text or ""
    for secret in {s.get("camera_password") or "", rtsp_url(s)}:
        if secret:
            out = out.replace(secret, "***")
    # belt & braces: mask anything that looks like rtsp://user:pass@
    out = re.sub(r"rtsp://[^/\s@]+@", "rtsp://***@", out)
    return out[-2000:]


def write_go2rtc_config(s: dict) -> None:
    lines = [
        "# Generated by TapoVault GUI - do not edit by hand.",
        "streams:",
    ]
    streams = {}
    if (s.get("camera_ip") or "").strip() and not legacy_claimed():
        streams["cam1"] = rtsp_url(s)
    streams.update(camera_streams())
    if not streams:
        lines.append("  cam1: []")
    for name, url in streams.items():
        lines.append(f"  {name}: \"{url.replace(chr(34), '').replace(chr(39), '')}\"")
    # Loopback only: go2rtc's API/RTSP/WebRTC have no auth of their own, and
    # the browser never talks to go2rtc directly anymore (MJPEG preview and
    # recording both go through this app on 127.0.0.1). Binding all interfaces
    # would let anyone on the LAN pull streams / read stream URLs (with
    # camera passwords) via :1984 and :8554.
    lines += ["api:", "  listen: \"127.0.0.1:1984\"", "rtsp:", "  listen: \"127.0.0.1:8554\"",
              "webrtc:", "  listen: \"127.0.0.1:8555\"", ""]
    GO2RTC_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = GO2RTC_CONFIG.with_suffix(".tmp")
    tmp.write_text("\n".join(lines))
    try:
        os.chmod(tmp, 0o640)
    except OSError:
        pass
    tmp.replace(GO2RTC_CONFIG)


def push_go2rtc_stream(s: dict, attempts: int = 2, delay: float = 1.5) -> bool:
    """Apply cam1 source to the running go2rtc via its API.

    The config file alone is NOT enough: go2rtc does not reload it on
    change (verified). PUT /api/streams applies instantly and also
    persists the stream back into go2rtc.yaml (needs the RW mount).
    Returns True on success; the file written by write_go2rtc_config()
    remains the fallback for the next go2rtc restart.
    """
    ip = (s.get("camera_ip") or "").strip()
    for attempt in range(attempts):
        try:
            if ip:
                qs = urllib.parse.urlencode({"name": "cam1", "src": rtsp_url(s)})
                req = urllib.request.Request(f"{GO2RTC_API}/api/streams?{qs}", method="PUT")
            else:
                qs = urllib.parse.urlencode({"name": "cam1"})
                req = urllib.request.Request(f"{GO2RTC_API}/api/streams?{qs}", method="DELETE")
            with urllib.request.urlopen(req, timeout=3) as r:
                r.read()
            return True
        except Exception:
            if attempt + 1 < attempts:
                time.sleep(delay)
    return False


def output_dir(s: dict) -> Path:
    parts = [RECORDINGS_ROOT]
    sub = clean_segment(s.get("record_subfolder", ""))
    if sub:
        parts.append(sub)
    parts.append(safe_name(s.get("camera_name", "camera")))
    parts.append(datetime.now().strftime("%Y-%m-%d"))
    d = Path(*parts)
    d.mkdir(parents=True, exist_ok=True)
    return d


def list_media(scope: Path | None = None) -> list[dict]:
    items = []
    base = scope or RECORDINGS_ROOT
    if not base.exists():
        return items
    for p in base.rglob("*"):
        if p.is_file() and p.suffix.lower() in MEDIA_EXTS:
            st = p.stat()
            items.append({
                "path": str(p.relative_to(RECORDINGS_ROOT)),
                "name": p.name,
                "size": st.st_size,
                "mtime": st.st_mtime,
            })
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items


def legacy_scope(s: dict) -> Path:
    parts = [RECORDINGS_ROOT]
    sub = clean_segment(s.get("record_subfolder", ""))
    if sub:
        parts.append(Path(sub))
    parts.append(Path(safe_name(s.get("camera_name", "camera"))))
    return Path(*parts)


def apply_retention(s: dict, scope: Path | None = None) -> None:
    """Delete oldest files, but ONLY inside this camera's folder (scope)."""
    days = int(s.get("retention_days") or 0)
    max_bytes = float(s.get("retention_max_gb") or 0) * 1024 ** 3
    if not days and not max_bytes:
        return
    items = list_media(scope or legacy_scope(s))  # newest first
    cutoff = time.time() - days * 86400 if days else 0
    total = sum(i["size"] for i in items)
    for i in reversed(items):  # oldest first
        victim = (cutoff and i["mtime"] < cutoff) or (max_bytes and total > max_bytes)
        if not victim:
            continue
        try:
            (RECORDINGS_ROOT / i["path"]).unlink()
            total -= i["size"]
        except OSError:
            pass


def disk_stats() -> dict:
    try:
        u = shutil.disk_usage(RECORDINGS_ROOT if RECORDINGS_ROOT.exists() else Path("/"))
        return {"total": u.total, "free": u.free, "used_percent": round(100 * u.used / u.total, 1) if u.total else 0}
    except OSError:
        return {"total": 0, "free": 0, "used_percent": 0}


# ---------------------------------------------------------------- recorder
class Recorder:
    def __init__(self):
        self.thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self.proc: subprocess.Popen | None = None
        self.started_at: float | None = None
        self.last_error = ""
        self.attempts = 0
        self.current_dir: Path | None = None
        self.log_lines: deque[str] = deque(maxlen=30)
        self.source: str | None = None

    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def build_cmd(self, s: dict, source: str, outdir: Path) -> list[str]:
        ext = "mp4" if s.get("format") == "mp4" else "mkv"
        pattern = str(outdir / f"%Y-%m-%d_%H-%M-%S.{ext}")
        # Input timestamp flags: Tapo/go2rtc RTSP packets can arrive with
        # unset/non-monotonic DTS, which made the segment muxer warn
        # ("Timestamps are unset in a packet" / "Non-monotonic DTS").
        # Wallclock timestamps + generated PTS give every packet a clean,
        # monotonic timestamp before copy/mux.
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning",
               "-use_wallclock_as_timestamps", "1", "-fflags", "+genpts",
               "-rtsp_transport", "tcp", "-i", source,
               "-map", "0:v:0"]
        if s.get("include_audio"):
            cmd += ["-map", "0:a:0?"]
        else:
            cmd += ["-an"]
        cmd += ["-c:v", "copy"]
        if s.get("include_audio"):
            if ext == "mp4":
                cmd += ["-c:a", "aac", "-ac", "1", "-b:a", "48k"]
            else:
                cmd += ["-c:a", "copy"]
        seg = max(1, int(s.get("segment_minutes") or 10)) * 60
        cmd += ["-f", "segment", "-segment_time", str(seg),
                "-segment_format", "mp4" if ext == "mp4" else "matroska",
                "-reset_timestamps", "1", "-strftime", "1",
                "-avoid_negative_ts", "make_zero"]
        if ext == "mp4":
            # output options must come BEFORE the output filename
            cmd += ["-movflags", "frag_keyframe+empty_moov+default_base_moof"]
        cmd += [pattern]
        return cmd

    def _loop(self, s: dict, outdir: Path):
        source = self.source or (GO2RTC_RTSP if s.get("use_go2rtc_relay", True) else rtsp_url(s))
        self.current_dir = outdir
        while not self.stop_event.is_set():
            self.attempts += 1
            cmd = self.build_cmd(s, source, self.current_dir)
            self.log_lines.clear()
            try:
                self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                             stderr=subprocess.STDOUT, text=True, bufsize=1)
                assert self.proc.stdout
                for line in self.proc.stdout:
                    clean = sanitize(line.rstrip(), s)
                    # Known-benign first-packet notices from the go2rtc relay
                    # on a fresh producer connection (verified: output files
                    # probe with start_time=0 and correct duration; ffmpeg
                    # auto-corrects DTS). Suppress only these two lines so
                    # they don't masquerade as recording errors in the GUI.
                    if "Timestamps are unset in a packet" in clean or "Non-monotonic DTS" in clean:
                        continue
                    self.log_lines.append(clean[:300])
                self.proc.wait()
            except Exception as e:  # ffmpeg missing etc.
                self.last_error = sanitize(f"{type(e).__name__}: {e}", s)
            self.proc = None
            if self.stop_event.is_set():
                break
            self.last_error = self.log_lines[-1] if self.log_lines else "ffmpeg exited (no output)"
            # reconnect delay, interruptible
            for _ in range(10):
                if self.stop_event.is_set():
                    break
                time.sleep(0.5)
        self.started_at = None

    def start(self, s: dict, outdir: Path | None = None, source: str | None = None) -> None:
        if self.running:
            return
        if not (s.get("camera_ip") or "").strip():
            raise ValueError("Camera IP is not set - fill in Connection settings first.")
        RECORDINGS_ROOT.mkdir(parents=True, exist_ok=True)
        target = outdir or output_dir(s)
        target.mkdir(parents=True, exist_ok=True)
        apply_retention(s, scope=target.parent)
        self.stop_event.clear()
        self.last_error = ""
        self.attempts = 0
        self.started_at = time.time()
        self.source = source
        self.current_dir = target
        self.thread = threading.Thread(target=self._loop, args=(s, self.current_dir), daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.send_signal(signal.SIGINT)  # clean finalize
                self.proc.wait(timeout=10)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        if self.thread:
            self.thread.join(timeout=12)

    def status(self, s: dict) -> dict:
        cur = None
        if self.current_dir and self.current_dir.exists():
            files = sorted(self.current_dir.glob("*.*"), key=lambda p: p.stat().st_mtime if p.exists() else 0)
            cur = files[-1].name if files else None
        return {
            "recording": self.running,
            "started_at": self.started_at,
            "current_file": cur,
            "output_dir": str(self.current_dir.relative_to(RECORDINGS_ROOT)) if self.current_dir else None,
            "attempts": self.attempts,
            "last_error": self.last_error if self.running else self.last_error,
            "ffmpeg_running": bool(self.proc and self.proc.poll() is None),
            "log_tail": list(self.log_lines)[-5:],
        }


recorder = Recorder()
_go2rtc_cache = {"t": 0.0, "data": None}


def go2rtc_status() -> dict:
    now = time.time()
    if _go2rtc_cache["data"] is not None and now - _go2rtc_cache["t"] < 5:
        return _go2rtc_cache["data"]
    data = {"reachable": False, "source_connected": False, "streams": []}
    try:
        with urllib.request.urlopen(f"{GO2RTC_API}/api/streams", timeout=3) as r:
            payload = json.loads(r.read().decode())
        data["reachable"] = True
        for name, info in (payload or {}).items():
            producers = (info or {}).get("producers") or []
            brev = sum((r.get("bytes") or 0) for p in producers
                       for r in (p.get("receivers") or []))
            data["streams"].append({"name": name, "producers": len(producers),
                                    "bytes_recv": brev})
            if name == "cam1" and producers:
                data["source_connected"] = True
    except Exception:
        pass
    _go2rtc_cache.update(t=now, data=data)
    return data


def retention_loop():
    while True:
        time.sleep(3600)
        try:
            apply_retention(load_settings())
        except Exception:
            pass


# ---------------------------------------------------------------- auth / DB
def db_conn():
    return psycopg.connect(host=PGHOST, port=PGPORT, dbname=PGDATABASE,
                           user=PGUSER, password=PGPASSWORD, connect_timeout=5)


def init_db() -> bool:
    for attempt in range(15):
        try:
            with db_conn() as conn, conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS users (
                        id SERIAL PRIMARY KEY,
                        username TEXT NOT NULL UNIQUE,
                        password_hash TEXT NOT NULL,
                        role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('admin','user')),
                        is_active BOOLEAN NOT NULL DEFAULT TRUE,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        last_login_at TIMESTAMPTZ
                    )""")
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS sessions (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        token_hash TEXT NOT NULL UNIQUE,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                        expires_at TIMESTAMPTZ NOT NULL,
                        user_agent TEXT
                    )""")
                cur.execute("CREATE INDEX IF NOT EXISTS sessions_token_hash_idx ON sessions(token_hash)")
                cur.execute("CREATE INDEX IF NOT EXISTS sessions_expires_idx ON sessions(expires_at)")
            init_camera_schema()
            log_event("[db] schema ready (postgresql, db=taporecorder)")
            return True
        except Exception as e:
            log_event(f"[db] init attempt {attempt + 1}/15 failed: {type(e).__name__}")
            time.sleep(2)
    log_event("[db] WARNING database unavailable - auth endpoints will return 503")
    return False


def db_users_count() -> int:
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM users")
        return int(cur.fetchone()[0])


# Password hashing: Argon2id (OWASP first choice; memory-hard vs GPU/ASIC).
# Legacy PBKDF2-HMAC-SHA256 hashes are still verified and transparently
# upgraded to Argon2id on the next successful login (see auth_login).
_password_hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=4)


def hash_password(pw: str) -> str:
    return _password_hasher.hash(pw)


def verify_password(pw: str, stored: str) -> bool:
    try:
        if stored.startswith("pbkdf2_sha256$"):
            _algo, iters, salt_hex, hash_hex = stored.split("$")
            dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt_hex), int(iters))
            return secrets.compare_digest(dk.hex(), hash_hex)
        return _password_hasher.verify(stored, pw)
    except Exception:
        return False


_DUMMY_HASH = hash_password("dummy-password-for-timing-equalization")
_login_fails: dict[str, tuple[int, float]] = {}  # "user|ip" -> (fail_count, locked_until_epoch)


def create_session(user_id: int, ua: str) -> str:
    token = secrets.token_urlsafe(48)
    th = hashlib.sha256(token.encode()).hexdigest()
    expires = datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO sessions(user_id, token_hash, expires_at, user_agent) VALUES(%s,%s,%s,%s)",
                    (user_id, th, expires, (ua or "")[:300]))
    return token


def session_user(token: str | None) -> dict | None:
    if not token:
        return None
    th = hashlib.sha256(token.encode()).hexdigest()
    with db_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("DELETE FROM sessions WHERE token_hash=%s AND expires_at <= now()", (th,))
        cur.execute("""SELECT u.id, u.username, u.password_hash, u.role, u.is_active,
                              u.created_at, u.last_login_at
                       FROM sessions s JOIN users u ON u.id = s.user_id
                       WHERE s.token_hash=%s AND s.expires_at > now() AND u.is_active""", (th,))
        return cur.fetchone()


def delete_session(token: str | None) -> None:
    if not token:
        return
    th = hashlib.sha256(token.encode()).hexdigest()
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM sessions WHERE token_hash=%s", (th,))


def optional_user(request: Request) -> dict | None:
    return session_user(request.cookies.get(SESSION_COOKIE))


def get_current_user(request: Request) -> dict:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise HTTPException(401, "Not authenticated")
    try:
        user = session_user(token)
    except Exception as e:
        log_event(f"[auth] session lookup failed: {type(e).__name__}")
        raise HTTPException(503, "Database unavailable")
    if not user:
        raise HTTPException(401, "Not authenticated")
    return user


def require_admin(user: dict = Depends(get_current_user)) -> dict:
    if user.get("role") != "admin":
        raise HTTPException(403, "Admin only")
    return user


def pub_user(u: dict) -> dict:
    return {
        "id": u["id"],
        "username": u["username"],
        "role": u["role"],
        "is_active": bool(u.get("is_active", True)),
        "created_at": u["created_at"].isoformat() if isinstance(u.get("created_at"), datetime) else str(u.get("created_at")),
        "last_login_at": u["last_login_at"].isoformat() if isinstance(u.get("last_login_at"), datetime) else None,
    }


def login_response(user: dict, request: Request):
    token = create_session(user["id"], request.headers.get("user-agent") or "")
    resp = JSONResponse({"user": pub_user(user)})
    resp.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax", path="/",
                    max_age=SESSION_DAYS * 86400, secure=(request.url.scheme == "https"))
    return resp


# ---------------------------------------------------------------- API
class SettingsIn(BaseModel):
    camera_name: str = "Tapo C500"
    camera_ip: str = ""
    camera_username: str = ""
    camera_password: str = ""
    clear_password: bool = False
    rtsp_port: int = 554
    stream_path: str = "/stream1"
    use_go2rtc_relay: bool = True
    format: str = "mp4"
    segment_minutes: int = 10
    include_audio: bool = True
    record_subfolder: str = ""
    retention_days: int = 0
    retention_max_gb: float = 0


@app.on_event("startup")
def on_startup():
    init_db()
    RECORDINGS_ROOT.mkdir(parents=True, exist_ok=True)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    s = load_settings()
    save_settings(s)
    try:
        write_go2rtc_config(s)
    except OSError:
        pass
    write_camera_ips()
    # go2rtc may still be starting; retry the API push in the background.
    threading.Thread(target=lambda: push_go2rtc_stream(s, attempts=6, delay=2), daemon=True).start()
    threading.Thread(target=retention_loop, daemon=True).start()


@app.get("/api/health")
def health():
    return {"ok": True, "time": datetime.now(timezone.utc).isoformat()}


class LoginIn(BaseModel):
    username: str
    password: str


class RegisterIn(BaseModel):
    username: str
    password: str
    role: str = "user"


class ChangePwIn(BaseModel):
    current_password: str
    new_password: str


@app.get("/api/auth/me")
def auth_me(request: Request):
    try:
        count = db_users_count()
        user = optional_user(request)
    except Exception as e:
        log_event(f"[auth] me lookup failed: {type(e).__name__}")
        raise HTTPException(503, "Database unavailable")
    return {"user": pub_user(user) if user else None, "registration_open": count == 0}


@app.post("/api/auth/register")
def auth_register(inp: RegisterIn, request: Request):
    uname = inp.username.strip().lower()
    if not re.fullmatch(r"[a-z0-9_.-]{3,32}", uname):
        raise HTTPException(400, "Username must be 3-32 characters: letters, digits, _ . -")
    if len(inp.password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters")
    try:
        count = db_users_count()
        bootstrap = count == 0
        role = "admin" if bootstrap else "user"
        if not bootstrap:
            me = optional_user(request)
            if not me:
                raise HTTPException(401, "Registration is closed. Log in as an admin to create accounts.")
            if me.get("role") != "admin":
                raise HTTPException(403, "Only admins can create accounts.")
            if inp.role in ("admin", "user"):
                role = inp.role
    except HTTPException:
        raise
    except Exception as e:
        log_event(f"[auth] register lookup failed: {type(e).__name__}")
        raise HTTPException(503, "Database unavailable")
    try:
        with db_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("INSERT INTO users(username, password_hash, role) VALUES(%s,%s,%s) "
                        "RETURNING id, username, role, is_active, created_at, last_login_at",
                        (uname, hash_password(inp.password), role))
            user = cur.fetchone()
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "Username already exists")
    except Exception as e:
        log_event(f"[auth] register insert failed: {type(e).__name__}")
        raise HTTPException(503, "Database unavailable")
    log_event(f"[auth] registered user={uname} role={role} bootstrap={bootstrap}")
    if bootstrap:
        return login_response(user, request)
    return JSONResponse({"user": pub_user(user)}, status_code=201)


@app.post("/api/auth/login")
def auth_login(inp: LoginIn, request: Request):
    uname = inp.username.strip().lower()
    try:
        with db_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT * FROM users WHERE username=%s", (uname,))
            user = cur.fetchone()
    except Exception as e:
        log_event(f"[auth] login lookup failed: {type(e).__name__}")
        raise HTTPException(503, "Database unavailable")
    client_ip = request.client.host if request.client else ""
    lock_key = f"{uname}|{client_ip}"
    rec = _login_fails.get(lock_key)
    if rec and rec[1] > time.time():
        log_event(f"[auth] login locked user={uname} ip={client_ip}")
        raise HTTPException(429, "Too many failed login attempts. Try again in a few minutes.")
    ok = False
    if user and user.get("is_active"):
        ok = verify_password(inp.password, user.get("password_hash") or "")
    else:
        verify_password(inp.password, _DUMMY_HASH)  # equalize timing
    if not ok:
        count = (rec[0] if rec else 0) + 1
        _login_fails[lock_key] = (count, time.time() + 300 if count >= 5 else 0)
        log_event(f"[auth] login failed user={uname} attempts={count}")
        raise HTTPException(401, "Invalid username or password")
    _login_fails.pop(lock_key, None)
    if (user.get("password_hash") or "").startswith("pbkdf2_sha256$"):
        try:
            with db_conn() as conn, conn.cursor() as cur:
                cur.execute("UPDATE users SET password_hash=%s WHERE id=%s",
                            (hash_password(inp.password), user["id"]))
            log_event(f"[auth] password hash upgraded pbkdf2->argon2id user={uname}")
        except Exception:
            pass
    try:
        with db_conn() as conn, conn.cursor() as cur:
            cur.execute("UPDATE users SET last_login_at=now() WHERE id=%s", (user["id"],))
    except Exception:
        pass
    log_event(f"[auth] login ok user={uname}")
    return login_response(user, request)


@app.post("/api/auth/logout")
def auth_logout(request: Request):
    try:
        delete_session(request.cookies.get(SESSION_COOKIE))
    except Exception:
        pass
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@app.get("/api/auth/users", dependencies=[Depends(require_admin)])
def auth_users():
    with db_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT id, username, role, is_active, created_at, last_login_at "
                    "FROM users ORDER BY id")
        rows = cur.fetchall()
    return {"users": [pub_user(r) for r in rows]}


@app.delete("/api/auth/users/{user_id}", dependencies=[Depends(require_admin)])
def auth_delete_user(user_id: int, user: dict = Depends(get_current_user)):
    if user_id == user["id"]:
        raise HTTPException(400, "You cannot delete your own account")
    with db_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT id, username, role FROM users WHERE id=%s", (user_id,))
        target = cur.fetchone()
        if not target:
            raise HTTPException(404, "User not found")
        if target["role"] == "admin":
            cur.execute("SELECT count(*) FROM users WHERE role='admin' AND is_active")
            if int(cur.fetchone()["count"]) <= 1:
                raise HTTPException(400, "Cannot delete the last admin")
        cur.execute("DELETE FROM users WHERE id=%s", (user_id,))
    log_event(f"[auth] deleted user={target['username']} by={user['username']}")
    return {"deleted": user_id}


@app.post("/api/auth/change-password", dependencies=[Depends(get_current_user)])
def auth_change_password(request: Request, inp: ChangePwIn, user: dict = Depends(get_current_user)):
    if len(inp.new_password) < 8:
        raise HTTPException(400, "New password must be at least 8 characters")
    if not verify_password(inp.current_password, user.get("password_hash") or ""):
        raise HTTPException(401, "Current password is incorrect")
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("UPDATE users SET password_hash=%s WHERE id=%s",
                    (hash_password(inp.new_password), user["id"]))
        cur.execute("DELETE FROM sessions WHERE user_id=%s", (user["id"],))
    log_event(f"[auth] password changed user={user['username']}")
    return login_response(user, request)


@app.get("/api/settings", dependencies=[Depends(require_admin)])
def get_settings():
    return masked(load_settings())


def persist_settings(new: dict) -> dict:
    """Validate + save settings and apply to go2rtc. Raises OSError on file errors."""
    if legacy_claimed():
        raise HTTPException(409, "This camera is managed under Cameras now; edit it there.")
    new["camera_ip"] = (new.get("camera_ip") or "").strip()
    new["rtsp_port"] = int(new.get("rtsp_port") or 554)
    new["segment_minutes"] = max(1, int(new.get("segment_minutes") or 10))
    new["retention_days"] = max(0, int(new.get("retention_days") or 0))
    new["retention_max_gb"] = max(0.0, float(new.get("retention_max_gb") or 0))
    if new.get("format") not in ("mp4", "mkv"):
        new["format"] = "mp4"
    new["record_subfolder"] = clean_segment(new.get("record_subfolder", ""))
    save_settings(new)
    write_go2rtc_config(new)
    applied = push_go2rtc_stream(new)
    log_event(f"[settings] saved ip={new.get('camera_ip')} user={new.get('camera_username')} "
              f"password_set={bool(new.get('camera_password'))} go2rtc_applied={applied}")
    return {**masked(new), "go2rtc_applied": applied}


def save_with_warning(new: dict) -> dict:
    """Persist settings; if this replaces a previously working login,
    probe the new login once and attach a warning if it fails."""
    old = load_settings()
    old_hash = old.get("working_hash") or ""
    old_user = old.get("working_user") or ""
    base = dict(new)
    for k in ("working_hash", "working_user", "working_ip"):
        if not base.get(k):
            base[k] = old.get(k, "")
    result = persist_settings(base)
    warning = None
    new_hash = login_hash((base.get("camera_ip") or "").strip(),
                          base.get("camera_username") or "",
                          base.get("camera_password") or "")
    if old_hash and new_hash != old_hash:
        if (base.get("camera_ip") or "").strip():
            probe = probe_rtsp(base)
            if not probe.get("ok"):
                first = str(probe.get("error") or "connection test failed").strip().splitlines()[0][:160]
                warning = (f"WARNING: this Save changed the login from your last working one "
                           f"(user '{old_user}') and the new login FAILED the connection test: {first} "
                           f"The camera will reject the saved credentials - re-enter the working "
                           f"username/password and Save again.")
        else:
            warning = (f"WARNING: saved credentials were cleared/changed from your last working login "
                       f"(user '{old_user}'). Re-enter the working username/password and Save again.")
        if warning:
            log_event(f"[settings] {warning}")
    result["warning"] = warning
    return result


@app.post("/api/settings", dependencies=[Depends(require_admin)])
def post_settings(inp: SettingsIn):
    s = load_settings()
    new = inp.model_dump()
    pw = new.pop("camera_password", "")
    clear = new.pop("clear_password", False)
    if clear:
        pw = ""
    elif not pw:
        pw = s.get("camera_password", "")
    new["camera_password"] = pw
    try:
        return save_with_warning(new)
    except OSError as e:
        return JSONResponse({**masked(new), "go2rtc_write_error": str(e)}, status_code=207)


@app.post("/api/settings-form", dependencies=[Depends(require_admin)])
async def post_settings_form(request: Request):
    """No-JavaScript fallback: plain HTML form POST (password stays in the
    POST body, never in the URL). Overrides saved settings only for fields
    present in the form; recording-settings fields live outside the form
    and keep their saved values here (JS path sends everything)."""
    # parse_qs on purpose: avoids needing python-multipart for request.form()
    raw = (await request.body()).decode("utf-8", "replace")
    form = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
    new = dict(load_settings())
    for k in ("camera_name", "camera_ip", "camera_username", "stream_path"):
        if k in form:
            new[k] = str(form[k])
    if "rtsp_port" in form:
        try:
            new["rtsp_port"] = int(float(str(form["rtsp_port"])))
        except (TypeError, ValueError):
            pass
    # checkbox: present in form data only when checked
    new["use_go2rtc_relay"] = "use_go2rtc_relay" in form
    if "clear_password" in form:
        new["camera_password"] = ""
    elif "camera_password" in form and str(form["camera_password"]):
        new["camera_password"] = str(form["camera_password"])
    warning = None
    try:
        warning = save_with_warning(new).get("warning")
    except Exception:
        pass
    url = "/?savewarning=" + urllib.parse.quote(warning) if warning else "/"
    return RedirectResponse(url=url, status_code=303)


def log_event(msg: str) -> None:
    # Safe diagnostics for `docker compose logs`: never includes passwords.
    print(msg, flush=True)


def login_hash(ip: str, user: str, pw: str) -> str:
    return hashlib.sha256(f"{ip}\n{user}\n{pw}".encode()).hexdigest()


def probe_rtsp(merged: dict) -> dict:
    """One ffprobe connection test (never a retry loop). On success, records
    this login's fingerprint as the last working login."""
    if not (merged.get("camera_ip") or "").strip():
        log_event("[test-connection] ok=False reason=empty-ip")
        return {"ok": False, "error": "Camera IP is empty."}
    url = rtsp_url(merged)
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-timeout", "10000000",
             "-show_entries", "stream=codec_name,codec_type,width,height,avg_frame_rate",
             "-of", "json", url],
            capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        log_event(f"[test-connection] ok=False ip={merged.get('camera_ip')} user={merged.get('camera_username')} reason=timeout")
        return {"ok": False, "error": "Timed out after 20s - camera unreachable or wrong IP/port."}
    except Exception as e:
        log_event(f"[test-connection] ok=False ip={merged.get('camera_ip')} user={merged.get('camera_username')} reason={type(e).__name__}")
        return {"ok": False, "error": sanitize(f"{type(e).__name__}: {e}", merged)}
    if r.returncode != 0:
        err = sanitize((r.stderr or r.stdout or "ffprobe failed"), merged)
        hint = ""
        low = err.lower()
        if "401" in low or "unauthorized" in low or "403" in low:
            hint = " Authentication failed - check the Camera Account username/password (Tapo app > Advanced Settings > Camera Account), not your Tapo cloud login."
        elif "connection refused" in low or "no route" in low or "timed out" in low:
            hint = " Camera unreachable - check IP, that it is on the same LAN (192.168.1.x), and set a DHCP reservation."
        first = err.strip().splitlines()[0][:160] if err.strip() else "ffprobe failed"
        log_event(f"[test-connection] ok=False ip={merged.get('camera_ip')} user={merged.get('camera_username')} error={first}")
        return {"ok": False, "error": err.strip()[-600:] + hint}
    try:
        streams = json.loads(r.stdout or "{}").get("streams", [])
    except Exception:
        streams = []
    desc = []
    for st in streams:
        if st.get("codec_type") == "video":
            desc.append(f"video {st.get('codec_name')} {st.get('width')}x{st.get('height')}")
        elif st.get("codec_type") == "audio":
            desc.append(f"audio {st.get('codec_name')}")
        else:
            desc.append(f"{st.get('codec_type')} {st.get('codec_name')}")
    try:
        cur = load_settings()
        cur["working_hash"] = login_hash((merged.get("camera_ip") or "").strip(),
                                         merged.get("camera_username") or "",
                                         merged.get("camera_password") or "")
        cur["working_user"] = merged.get("camera_username") or ""
        cur["working_ip"] = (merged.get("camera_ip") or "").strip()
        save_settings(cur)
    except Exception:
        pass
    log_event(f"[test-connection] ok=True ip={merged.get('camera_ip')} user={merged.get('camera_username')} streams={','.join(desc)}")
    return {"ok": True, "streams": desc, "stream_count": len(streams)}


@app.post("/api/test", dependencies=[Depends(require_admin)])
def test_connection(inp: SettingsIn):
    s = load_settings()
    merged = dict(s)
    merged.update(inp.model_dump())
    if not inp.camera_password:
        merged["camera_password"] = s.get("camera_password", "")
    return probe_rtsp(merged)


@app.get("/api/status", dependencies=[Depends(require_admin)])
def status():
    s = load_settings()
    items = list_media()
    return {
        "recorder": recorder.status(s),
        "go2rtc": go2rtc_status(),
        "camera_configured": bool((s.get("camera_ip") or "").strip()),
        "disk": disk_stats(),
        "recordings": {"count": len(items), "total_size": sum(i["size"] for i in items)},
        "recordings_root": str(RECORDINGS_ROOT),
    }


@app.post("/api/record/start", dependencies=[Depends(require_admin)])
def record_start():
    if legacy_claimed():
        raise HTTPException(409, "This camera is managed under Cameras now; use /api/cameras/{id}/record/start.")
    s = load_settings()
    try:
        recorder.start(s)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return recorder.status(s)


@app.post("/api/record/stop", dependencies=[Depends(require_admin)])
def record_stop():
    if legacy_claimed():
        raise HTTPException(409, "This camera is managed under Cameras now; use /api/cameras/{id}/record/stop.")
    recorder.stop()
    return recorder.status(load_settings())


@app.get("/api/folders", dependencies=[Depends(require_admin)])
def folders():
    subs = [""]
    try:
        subs += sorted(str(p.relative_to(RECORDINGS_ROOT))
                       for p in RECORDINGS_ROOT.rglob("*") if p.is_dir()
                       and ".thumbs" not in p.relative_to(RECORDINGS_ROOT).parts
                       and "snapshots" not in p.relative_to(RECORDINGS_ROOT).parts)
    except OSError:
        pass
    return {"root": str(RECORDINGS_ROOT), "folders": subs, "disk": disk_stats()}


class FolderIn(BaseModel):
    name: str


@app.post("/api/folders", dependencies=[Depends(require_admin)])
def create_folder(inp: FolderIn):
    rel = clean_segment(inp.name)
    if not rel:
        raise HTTPException(400, "Invalid folder name.")
    target = RECORDINGS_ROOT / rel
    target.mkdir(parents=True, exist_ok=True)
    return {"folder": rel}


@app.get("/api/recordings")
def recordings(request: Request, camera_id: int | None = None, user: dict = Depends(get_current_user)):
    items = list_media()
    if user["role"] != "admin":
        allowed = [c["path_prefix"] + "/" for c, _ in accessible_cameras(user)]
        items = [i for i in items if any(i["path"].startswith(a) for a in allowed)]
    if camera_id is not None:
        cam, _ = get_cam_or_404(camera_id, user, "view")
        items = [i for i in items if i["path"].startswith(cam["path_prefix"] + "/")]
    return {"items": items[:1000]}


def resolve_under_root(rel: str) -> Path:
    rel = clean_segment(rel)
    p = (RECORDINGS_ROOT / rel).resolve()
    if not p.is_relative_to(RECORDINGS_ROOT.resolve()):
        raise HTTPException(404, "Not found.")
    return p


@app.get("/thumb/{path:path}")
def thumbnail(path: str, request: Request):
    """JPEG thumbnail for a recording (generated once, cached in .thumbs/)."""
    user = get_current_user(request)
    ensure_path(user, clean_segment(path), "view")
    src = resolve_under_root(path)
    if not src.is_file() or src.suffix.lower() not in MEDIA_EXTS:
        raise HTTPException(404, "Not found.")
    cache = RECORDINGS_ROOT / ".thumbs" / (path + ".v2.jpg")  # v2: old cache contained black frames
    if cache.exists():
        return FileResponse(cache, media_type="image/jpeg")
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.parent / f".{threading.get_ident()}.tmp.jpg"
    # Output seeking (-i before -ss): input seeking on fragmented MP4 can
    # land before the first keyframe and yield a black frame (which then
    # got cached). Decode from the start to the target second instead and
    # reject near-empty (black) results by file size.
    attempts = [
        ["-i", str(src), "-ss", "2"],
        ["-i", str(src), "-ss", "10"],
        ["-ss", "2", "-i", str(src)],
    ]
    for seek_args in attempts:
        r = subprocess.run(["ffmpeg", "-v", "error"] + seek_args +
                           ["-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "6",
                            "-y", str(tmp)], capture_output=True, text=True, timeout=25)
        if r.returncode == 0 and tmp.exists() and tmp.stat().st_size >= 3000:
            tmp.replace(cache)
            return FileResponse(cache, media_type="image/jpeg")
    raise HTTPException(404, "Thumbnail unavailable.")


@app.post("/api/snapshot", dependencies=[Depends(require_admin)])
def snapshot():
    """Grab one full-resolution JPEG frame via the go2rtc relay, saved to
    snapshots/<camera>/<timestamp>.jpg under the recordings root."""
    s = load_settings()
    if not (s.get("camera_ip") or "").strip():
        raise HTTPException(400, "Camera not configured.")
    source = GO2RTC_RTSP if s.get("use_go2rtc_relay", True) else rtsp_url(s)
    outdir = RECORDINGS_ROOT / "snapshots" / safe_name(s.get("camera_name", "camera"))
    outdir.mkdir(parents=True, exist_ok=True)
    out = outdir / (datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + ".jpg")
    r = subprocess.run(["ffmpeg", "-v", "error", "-rtsp_transport", "tcp", "-i", source,
                        "-frames:v", "1", "-q:v", "3", "-y", str(out)],
                       capture_output=True, text=True, timeout=25)
    if r.returncode != 0 or not out.exists():
        raise HTTPException(502, sanitize(r.stderr or "snapshot failed", s)[:300])
    return {"path": str(out.relative_to(RECORDINGS_ROOT))}


@app.get("/play/{path:path}")
def play(path: str, request: Request):
    user = get_current_user(request)
    ensure_path(user, clean_segment(path), "view")
    p = resolve_under_root(path)
    if not p.is_file() or (p.suffix.lower() not in MEDIA_EXTS and p.suffix.lower() != ".jpg"):
        raise HTTPException(404, "Not found.")
    download = request.query_params.get("download")
    mt = ("image/jpeg" if p.suffix.lower() == ".jpg"
          else "video/mp4" if p.suffix == ".mp4" else "video/x-matroska")
    return FileResponse(p, filename=None if not download else p.name, media_type=mt)


@app.delete("/api/recordings/{path:path}")
def delete_recording(path: str, request: Request):
    user = get_current_user(request)
    ensure_path(user, clean_segment(path), "manage")
    p = resolve_under_root(path)
    if not p.is_file() or (p.suffix.lower() not in MEDIA_EXTS and p.suffix.lower() != ".jpg"):
        raise HTTPException(404, "Not found.")
    p.unlink()
    return {"deleted": path}


# ---------------------------------------------------------------- multi-camera
CAMERA_KEY_FILE = Path(os.environ.get("CAMERA_KEY_FILE", str(CONFIG_DIR / "camera.key")))
MAX_CONCURRENT_RECORDINGS = int(os.environ.get("MAX_CONCURRENT_RECORDINGS", "4"))
camera_recorders: dict[int, "Recorder"] = {}
LEVELS = {"view": 1, "record": 2, "manage": 3, "owner": 4}
LEGACY_PREFIX = "Records/Tapo C500"
DEAD_SOURCE = "rtsp://127.0.0.1:59999/dead"
HOST_RE = re.compile(r"^[A-Za-z0-9.\-]{1,253}$")


def _load_fernet() -> Fernet:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if not CAMERA_KEY_FILE.exists():
        fd = os.open(CAMERA_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(Fernet.generate_key())
    return Fernet(CAMERA_KEY_FILE.read_bytes().strip())


_fernet = _load_fernet()


def enc_secret(plain: str) -> str:
    return _fernet.encrypt(plain.encode()).decode() if plain else ""


def dec_secret(token: str) -> str:
    return _fernet.decrypt(token.encode()).decode() if token else ""


CAMERA_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS cameras (
        id SERIAL PRIMARY KEY,
        owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
        name TEXT NOT NULL,
        ip TEXT NOT NULL DEFAULT '',
        rtsp_port INTEGER NOT NULL DEFAULT 554,
        stream_path TEXT NOT NULL DEFAULT '/stream1',
        username TEXT NOT NULL DEFAULT '',
        password_enc TEXT NOT NULL DEFAULT '',
        use_relay BOOLEAN NOT NULL DEFAULT TRUE,
        format TEXT NOT NULL DEFAULT 'mp4',
        segment_minutes INTEGER NOT NULL DEFAULT 10,
        include_audio BOOLEAN NOT NULL DEFAULT TRUE,
        retention_days INTEGER NOT NULL DEFAULT 0,
        retention_max_gb NUMERIC NOT NULL DEFAULT 0,
        working_hash TEXT NOT NULL DEFAULT '',
        working_user TEXT NOT NULL DEFAULT '',
        working_ip TEXT NOT NULL DEFAULT '',
        stream_name TEXT NOT NULL DEFAULT '',
        path_prefix TEXT NOT NULL UNIQUE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS camera_shares (
        camera_id INTEGER NOT NULL REFERENCES cameras(id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        permission TEXT NOT NULL CHECK (permission IN ('view','record','manage')),
        granted_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (camera_id, user_id))""",
    """CREATE TABLE IF NOT EXISTS camera_profiles (
        id SERIAL PRIMARY KEY,
        owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        rtsp_port INTEGER NOT NULL DEFAULT 554,
        stream_path TEXT NOT NULL DEFAULT '/stream1',
        username TEXT NOT NULL DEFAULT '',
        password_enc TEXT NOT NULL DEFAULT '',
        use_relay BOOLEAN NOT NULL DEFAULT TRUE,
        format TEXT NOT NULL DEFAULT 'mp4',
        segment_minutes INTEGER NOT NULL DEFAULT 10,
        include_audio BOOLEAN NOT NULL DEFAULT TRUE,
        retention_days INTEGER NOT NULL DEFAULT 0,
        retention_max_gb NUMERIC NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (owner_id, name))""",
    """CREATE TABLE IF NOT EXISTS audit_log (
        id SERIAL PRIMARY KEY,
        user_id INTEGER,
        camera_id INTEGER,
        action TEXT NOT NULL,
        ip TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
    "CREATE INDEX IF NOT EXISTS cameras_owner_idx ON cameras(owner_id)",
    "CREATE INDEX IF NOT EXISTS camera_shares_user_idx ON camera_shares(user_id)",
]


def init_camera_schema() -> None:
    with db_conn() as conn, conn.cursor() as cur:
        for stmt in CAMERA_SCHEMA:
            cur.execute(stmt)


def audit(user: dict | None, camera_id: int | None, action: str, request: Request | None) -> None:
    try:
        ip = request.client.host if request and request.client else None
        with db_conn() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO audit_log(user_id, camera_id, action, ip) VALUES(%s,%s,%s,%s)",
                        (user["id"] if user else None, camera_id, action, ip))
    except Exception as e:
        log_event(f"[audit] write failed: {type(e).__name__}")


def stream_of(cam: dict) -> str:
    return cam.get("stream_name") or f"cam_{cam['id']}"


def fetch_camera(cid: int) -> dict | None:
    with db_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT c.*, u.username AS owner_name FROM cameras c "
                    "LEFT JOIN users u ON u.id = c.owner_id WHERE c.id = %s", (cid,))
        return cur.fetchone()


def share_map(user: dict) -> dict[int, str]:
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT camera_id, permission FROM camera_shares WHERE user_id = %s", (user["id"],))
        return {int(r[0]): r[1] for r in cur.fetchall()}


def camera_perm(user: dict, cam: dict, shares: dict[int, str] | None = None) -> str | None:
    if user["role"] == "admin" or cam["owner_id"] == user["id"]:
        return "owner"
    if shares is None:
        shares = share_map(user)
    return shares.get(cam["id"])


def require_level(perm: str | None, minimum: str) -> None:
    if not perm or LEVELS[perm] < LEVELS[minimum]:
        raise HTTPException(403, "Insufficient permission")


def get_cam_or_404(cid: int, user: dict, minimum: str = "view") -> tuple[dict, str]:
    cam = fetch_camera(cid)
    perm = camera_perm(user, cam) if cam else None
    if not cam or not perm:
        raise HTTPException(404, "Camera not found")
    require_level(perm, minimum)
    return cam, perm


def accessible_cameras(user: dict) -> list[tuple[dict, str]]:
    shares = share_map(user)
    with db_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT c.*, u.username AS owner_name FROM cameras c "
                    "LEFT JOIN users u ON u.id = c.owner_id ORDER BY c.id")
        rows = cur.fetchall()
    out = []
    for r in rows:
        perm = camera_perm(user, r, shares)
        if perm:
            out.append((r, perm))
    return out


def perm_for_relpath(user: dict, rel: str) -> str | None:
    for cam, perm in accessible_cameras(user):
        if rel.startswith(cam["path_prefix"] + "/"):
            return perm
    # Files outside any camera folder (e.g. unclaimed legacy) are admin-only.
    return "owner" if user["role"] == "admin" else None


def ensure_path(user: dict, rel: str, minimum: str = "view") -> None:
    perm = perm_for_relpath(user, rel)
    if not perm:
        raise HTTPException(404, "Not found.")
    require_level(perm, minimum)


def write_camera_ips() -> None:
    """Distinct camera IPs -> config/camera-ips.txt; the host's
    tapo-cam-routes.sh pins each of them to source 192.168.1.200."""
    try:
        with db_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT DISTINCT ip FROM cameras WHERE ip <> ''")
            ips = sorted({r[0] for r in cur.fetchall()
                          if re.fullmatch(r"[0-9.]+", r[0] or "") and not r[0].startswith("127.")})
    except Exception:
        return
    try:
        p = CONFIG_DIR / "camera-ips.txt"
        tmp = p.with_suffix(".tmp")
        tmp.write_text("\n".join(ips) + ("\n" if ips else ""))
        tmp.replace(p)
    except OSError:
        pass


def legacy_claimed() -> bool:
    try:
        with db_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM cameras WHERE path_prefix = %s", (LEGACY_PREFIX,))
            return cur.fetchone() is not None
    except Exception:
        return False


def cam_settings(cam: dict) -> dict:
    """Internal settings dict for rtsp_url / Recorder. Contains the decrypted
    password: never return this dict from an API."""
    return {
        "camera_name": cam["name"], "camera_ip": cam["ip"],
        "camera_username": cam["username"],
        "camera_password": dec_secret(cam["password_enc"]),
        "rtsp_port": cam["rtsp_port"], "stream_path": cam["stream_path"],
        "use_go2rtc_relay": cam["use_relay"], "format": cam["format"],
        "segment_minutes": cam["segment_minutes"], "include_audio": cam["include_audio"],
        "record_subfolder": "", "retention_days": cam["retention_days"],
        "retention_max_gb": float(cam["retention_max_gb"]),
    }


def camera_recording(cid: int) -> bool:
    rec = camera_recorders.get(cid)
    return bool(rec and rec.running)


def pub_camera(cam: dict, perm: str) -> dict:
    return {
        "id": cam["id"], "name": cam["name"], "ip": cam["ip"],
        "rtsp_port": cam["rtsp_port"], "stream_path": cam["stream_path"],
        "username": cam["username"], "password_set": bool(cam["password_enc"]),
        "use_relay": cam["use_relay"], "format": cam["format"],
        "segment_minutes": cam["segment_minutes"], "include_audio": cam["include_audio"],
        "retention_days": cam["retention_days"], "retention_max_gb": float(cam["retention_max_gb"]),
        "owner_id": cam["owner_id"], "owner_name": cam.get("owner_name"),
        "my_permission": perm, "stream_name": stream_of(cam),
        "path_prefix": cam["path_prefix"] if perm in ("owner", "manage") else None,
        "working": bool(cam["working_hash"]), "recording": camera_recording(cam["id"]),
    }


def camera_streams() -> dict[str, str]:
    """go2rtc stream name -> source URL for every camera with an IP."""
    out = {}
    try:
        with db_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT * FROM cameras WHERE ip <> '' ORDER BY id")
            for cam in cur.fetchall():
                out[stream_of(cam)] = rtsp_url(cam_settings(cam))
    except Exception:
        pass
    return out


def go2rtc_put(name: str, src: str) -> bool:
    for attempt in range(2):
        try:
            qs = urllib.parse.urlencode({"name": name, "src": src})
            req = urllib.request.Request(f"{GO2RTC_API}/api/streams?{qs}", method="PUT")
            with urllib.request.urlopen(req, timeout=3) as r:
                r.read()
            return True
        except Exception:
            if attempt == 0:
                time.sleep(1.5)
    return False


def ffprobe_url(url: str, secrets_dict: dict) -> tuple[bool, list[str], str]:
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-timeout", "10000000",
                            "-show_entries", "stream=codec_name,codec_type,width,height",
                            "-of", "json", url], capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        return False, [], "Timed out after 20s - camera unreachable or wrong IP/port."
    if r.returncode != 0:
        return False, [], sanitize((r.stderr or r.stdout or "ffprobe failed").strip(), secrets_dict)[-600:]
    try:
        streams = json.loads(r.stdout or "{}").get("streams", [])
    except Exception:
        streams = []
    desc = []
    for st in streams:
        if st.get("codec_type") == "video":
            desc.append(f"video {st.get('codec_name')} {st.get('width')}x{st.get('height')}")
        elif st.get("codec_type") == "audio":
            desc.append(f"audio {st.get('codec_name')}")
    return True, desc, ""


class CameraIn(BaseModel):
    name: str
    ip: str = ""
    rtsp_port: int = 554
    stream_path: str = "/stream1"
    username: str = ""
    password: str = ""
    use_relay: bool = True
    format: str = "mp4"
    segment_minutes: int = 10
    include_audio: bool = True
    retention_days: int = 0
    retention_max_gb: float = 0
    owner_id: int | None = None
    profile_id: str = ""


class ShareIn(BaseModel):
    user_id: int
    permission: str


class TransferIn(BaseModel):
    owner_id: int
    keep_share: bool = True


def validate_camera(inp: CameraIn) -> dict:
    name = (inp.name or "").strip()
    if not name or len(name) > 64:
        raise HTTPException(400, "Camera name is required (max 64 characters).")
    ip = (inp.ip or "").strip()
    if ip and not HOST_RE.match(ip):
        raise HTTPException(400, "Camera IP/host looks invalid.")
    if not 1 <= inp.rtsp_port <= 65535:
        raise HTTPException(400, "RTSP port must be 1-65535.")
    path = inp.stream_path if inp.stream_path.startswith("/") else "/" + inp.stream_path
    if inp.format not in ("mp4", "mkv"):
        raise HTTPException(400, "Format must be mp4 or mkv.")
    if not 1 <= inp.segment_minutes <= 1440:
        raise HTTPException(400, "Segment length must be 1-1440 minutes.")
    return {
        "name": name, "ip": ip, "rtsp_port": inp.rtsp_port, "stream_path": path,
        "username": inp.username or "", "use_relay": inp.use_relay, "format": inp.format,
        "segment_minutes": inp.segment_minutes, "include_audio": inp.include_audio,
        "retention_days": max(0, inp.retention_days),
        "retention_max_gb": max(0.0, float(inp.retention_max_gb)),
    }


def user_row(uid: int) -> dict | None:
    with db_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT id, username, role FROM users WHERE id = %s", (uid,))
        return cur.fetchone()


# ---------------------------------------------------------------- camera profiles
# Built-in one-click presets + per-user custom profiles. Applying a profile
# fills the camera form with sane defaults so a first-time user only needs
# the camera IP + its Camera Account credentials. Custom profiles may also
# store the camera-account password (Fernet-encrypted, like cameras); it is
# applied server-side at camera creation when the form password is blank.
_PROFILE_HELP = ("Tapo app → camera → ⚙️ Advanced Settings → Camera Account: "
                 "create a username + password (not your TP-Link cloud login), "
                 "then enter the camera IP here, Test, and Save. Tip: set a "
                 "DHCP reservation for the camera in your router.")

BUILTIN_PROFILES = [
    {"id": "builtin:tapoc500", "name": "Tapo C500 — 1080p PTZ (outdoor)",
     "description": "Pan/tilt outdoor camera. " + _PROFILE_HELP,
     "rtsp_port": 554, "stream_path": "/stream1", "username": "", "use_relay": True,
     "format": "mp4", "segment_minutes": 10, "include_audio": True,
     "retention_days": 0, "retention_max_gb": 0},
    {"id": "builtin:tapoc210", "name": "Tapo C200 / C210 — 1080p PTZ (indoor)",
     "description": "Pan/tilt indoor camera. " + _PROFILE_HELP,
     "rtsp_port": 554, "stream_path": "/stream1", "username": "", "use_relay": True,
     "format": "mp4", "segment_minutes": 10, "include_audio": True,
     "retention_days": 0, "retention_max_gb": 0},
    {"id": "builtin:tapoc120", "name": "Tapo C120 / C320 — 2K/4MP (outdoor)",
     "description": "Higher-resolution outdoor camera (stream1). " + _PROFILE_HELP,
     "rtsp_port": 554, "stream_path": "/stream1", "username": "", "use_relay": True,
     "format": "mp4", "segment_minutes": 10, "include_audio": True,
     "retention_days": 0, "retention_max_gb": 0},
    {"id": "builtin:tapoc100", "name": "Tapo C100 / C110 — 1080p (indoor)",
     "description": "Fixed indoor camera. " + _PROFILE_HELP,
     "rtsp_port": 554, "stream_path": "/stream1", "username": "", "use_relay": True,
     "format": "mp4", "segment_minutes": 10, "include_audio": True,
     "retention_days": 0, "retention_max_gb": 0},
    {"id": "builtin:tapoc410", "name": "Tapo C410 / C420 — battery/solar",
     "description": "Battery models only serve RTSP when hardwired/always-on; "
                    "on battery they usually will not connect. " + _PROFILE_HELP,
     "rtsp_port": 554, "stream_path": "/stream1", "username": "", "use_relay": True,
     "format": "mp4", "segment_minutes": 10, "include_audio": True,
     "retention_days": 0, "retention_max_gb": 0},
    {"id": "builtin:generic-tapo", "name": "Generic Tapo (RTSP)",
     "description": "Any Tapo camera with RTSP enabled via a Camera Account. " + _PROFILE_HELP,
     "rtsp_port": 554, "stream_path": "/stream1", "username": "", "use_relay": True,
     "format": "mp4", "segment_minutes": 10, "include_audio": True,
     "retention_days": 0, "retention_max_gb": 0},
    {"id": "builtin:generic-rtsp", "name": "Generic RTSP camera",
     "description": "Non-Tapo RTSP camera: adjust port/path to your model. "
                    "Use the stream URL from the camera manual (e.g. /stream1, /live/ch00_0).",
     "rtsp_port": 554, "stream_path": "/stream1", "username": "", "use_relay": True,
     "format": "mp4", "segment_minutes": 10, "include_audio": True,
     "retention_days": 0, "retention_max_gb": 0},
]


def pub_profile(row: dict) -> dict:
    return {
        "id": f"custom:{row['id']}", "name": row["name"], "builtin": False,
        "description": "Your saved profile.",
        "rtsp_port": row["rtsp_port"], "stream_path": row["stream_path"],
        "username": row["username"], "has_password": bool(row["password_enc"]),
        "use_relay": bool(row["use_relay"]), "format": row["format"],
        "segment_minutes": row["segment_minutes"], "include_audio": bool(row["include_audio"]),
        "retention_days": row["retention_days"], "retention_max_gb": float(row["retention_max_gb"]),
    }


def fetch_profile(pid: int) -> dict | None:
    with db_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM camera_profiles WHERE id = %s", (pid,))
        return cur.fetchone()


def resolve_profile(ref: str, user: dict) -> tuple[dict | None, str | None]:
    """(profile row/dict, decrypted password or None) for 'builtin:<slug>' or
    'custom:<id>'. Custom profiles are private to their owner (admins may
    use any); unknown/inaccessible refs return (None, None)."""
    if not ref:
        return None, None
    if ref.startswith("builtin:"):
        for b in BUILTIN_PROFILES:
            if b["id"] == ref:
                return b, None
        return None, None
    if ref.startswith("custom:") and ref[7:].isdigit():
        row = fetch_profile(int(ref[7:]))
        if row and (row["owner_id"] == user["id"] or user["role"] == "admin"):
            return row, (dec_secret(row["password_enc"]) or None)
    return None, None


class ProfileIn(BaseModel):
    name: str
    rtsp_port: int = 554
    stream_path: str = "/stream1"
    username: str = ""
    password: str = ""
    use_relay: bool = True
    format: str = "mp4"
    segment_minutes: int = 10
    include_audio: bool = True
    retention_days: int = 0
    retention_max_gb: float = 0


@app.get("/api/camera-profiles")
def profiles_list(user: dict = Depends(get_current_user)):
    out = [{**b, "builtin": True, "has_password": False} for b in BUILTIN_PROFILES]
    with db_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        if user["role"] == "admin":
            cur.execute("SELECT * FROM camera_profiles ORDER BY owner_id, name")
        else:
            cur.execute("SELECT * FROM camera_profiles WHERE owner_id = %s ORDER BY name", (user["id"],))
        out += [pub_profile(r) for r in cur.fetchall()]
    return {"profiles": out}


@app.post("/api/camera-profiles")
def profiles_create(inp: ProfileIn, request: Request, user: dict = Depends(get_current_user)):
    name = (inp.name or "").strip()
    if not name or len(name) > 64:
        raise HTTPException(400, "Profile name is required (max 64 characters).")
    if not 1 <= inp.rtsp_port <= 65535:
        raise HTTPException(400, "RTSP port must be 1-65535.")
    if inp.format not in ("mp4", "mkv"):
        raise HTTPException(400, "Format must be mp4 or mkv.")
    if not 1 <= inp.segment_minutes <= 1440:
        raise HTTPException(400, "Segment length must be 1-1440 minutes.")
    path = inp.stream_path if inp.stream_path.startswith("/") else "/" + inp.stream_path
    try:
        with db_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("""INSERT INTO camera_profiles(owner_id, name, rtsp_port, stream_path, username,
                              password_enc, use_relay, format, segment_minutes, include_audio,
                              retention_days, retention_max_gb)
                           VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
                        (user["id"], name, inp.rtsp_port, path, inp.username or "",
                         enc_secret(inp.password), inp.use_relay, inp.format, inp.segment_minutes,
                         inp.include_audio, max(0, inp.retention_days),
                         max(0.0, float(inp.retention_max_gb))))
            row = cur.fetchone()
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "You already have a profile with this name.")
    audit(user, None, f"profile_create:{name}", request)
    return {"profile": pub_profile(row)}


@app.delete("/api/camera-profiles/{pid}")
def profiles_delete(pid: int, user: dict = Depends(get_current_user)):
    row = fetch_profile(pid)
    if not row or (row["owner_id"] != user["id"] and user["role"] != "admin"):
        raise HTTPException(404, "Profile not found")
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM camera_profiles WHERE id = %s", (pid,))
    return {"deleted": pid}


@app.get("/api/users/public")
def users_public(user: dict = Depends(get_current_user)):
    with db_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT id, username FROM users WHERE is_active ORDER BY username")
        return {"users": cur.fetchall()}


@app.get("/api/cameras")
def cameras_list(user: dict = Depends(get_current_user)):
    return {"cameras": [pub_camera(c, p) for c, p in accessible_cameras(user)]}


@app.post("/api/cameras")
def cameras_create(inp: CameraIn, request: Request, user: dict = Depends(get_current_user)):
    f = validate_camera(inp)
    profile_pw = None
    if inp.profile_id:
        prof, profile_pw = resolve_profile(inp.profile_id, user)
        if prof and not f["username"]:
            f["username"] = prof.get("username") or ""
    owner = user
    if inp.owner_id is not None and inp.owner_id != user["id"]:
        if user["role"] != "admin":
            raise HTTPException(403, "Only admins can create cameras for other users.")
        owner = user_row(inp.owner_id)
        if not owner:
            raise HTTPException(404, "Owner not found")
    prefix = f"users/{owner['username']}/{safe_name(f['name'])}"
    warning = None
    if f["ip"]:
        with db_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT u.username FROM cameras c LEFT JOIN users u ON u.id = c.owner_id "
                        "WHERE c.ip = %s", (f["ip"],))
            other = cur.fetchone()
        if other:
            if user["role"] == "admin":
                warning = f"This IP is already registered to user '{other[0]}'. Share that camera instead of adding a duplicate."
            else:
                warning = "This IP is already registered by another account. Ask its owner to share it with you instead."
    if f["ip"].startswith("192.168."):
        hint = "On the host run `systemctl restart tapo-cam-route` so this camera IP is routed via 192.168.1.200."
        warning = f"{warning} {hint}" if warning else hint
    try:
        with db_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("""INSERT INTO cameras(owner_id, name, ip, rtsp_port, stream_path, username,
                              password_enc, use_relay, format, segment_minutes, include_audio,
                              retention_days, retention_max_gb, path_prefix)
                           VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                        (owner["id"], f["name"], f["ip"], f["rtsp_port"], f["stream_path"], f["username"],
                         enc_secret(inp.password or profile_pw or ""), f["use_relay"], f["format"], f["segment_minutes"],
                         f["include_audio"], f["retention_days"], f["retention_max_gb"], prefix))
            new_id = cur.fetchone()["id"]
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "A camera with this name already exists for this owner.")
    cam = fetch_camera(new_id)
    if cam["ip"]:
        go2rtc_put(stream_of(cam), rtsp_url(cam_settings(cam)))
    write_camera_ips()
    audit(user, new_id, "camera_create", request)
    log_event(f"[cameras] created id={new_id} owner={owner['username']} ip={f['ip']}")
    perm = camera_perm(user, cam)
    return {"camera": pub_camera(cam, perm), "warning": warning}


@app.get("/api/cameras/{cid}")
def cameras_get(cid: int, user: dict = Depends(get_current_user)):
    cam, perm = get_cam_or_404(cid, user, "view")
    return {"camera": pub_camera(cam, perm)}


@app.put("/api/cameras/{cid}")
def cameras_update(cid: int, inp: CameraIn, request: Request, user: dict = Depends(get_current_user)):
    cam, perm = get_cam_or_404(cid, user, "manage")
    f = validate_camera(inp)
    new_pw = enc_secret(inp.password) if inp.password else cam["password_enc"]
    creds_changed = (f["ip"] != cam["ip"] or f["username"] != cam["username"]
                     or f["rtsp_port"] != cam["rtsp_port"] or f["stream_path"] != cam["stream_path"]
                     or (inp.password != "" and new_pw != cam["password_enc"]))
    working_hash = "" if creds_changed else cam["working_hash"]
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE cameras SET name=%s, ip=%s, rtsp_port=%s, stream_path=%s, username=%s,
                          password_enc=%s, use_relay=%s, format=%s, segment_minutes=%s, include_audio=%s,
                          retention_days=%s, retention_max_gb=%s, working_hash=%s, updated_at=now()
                       WHERE id=%s""",
                    (f["name"], f["ip"], f["rtsp_port"], f["stream_path"], f["username"], new_pw,
                     f["use_relay"], f["format"], f["segment_minutes"], f["include_audio"],
                     f["retention_days"], f["retention_max_gb"], working_hash, cid))
    if creds_changed:
        audit(user, cid, "cred_change", request)
    cam = fetch_camera(cid)
    if cam["ip"]:
        go2rtc_put(stream_of(cam), rtsp_url(cam_settings(cam)))
    write_camera_ips()
    return {"camera": pub_camera(cam, perm)}


class RecSettingsIn(BaseModel):
    format: str = "mp4"
    segment_minutes: int = 10
    include_audio: bool = True
    retention_days: int = 0
    retention_max_gb: float = 0


@app.post("/api/cameras/{cid}/recording-settings")
def cameras_recording_settings(cid: int, inp: RecSettingsIn, request: Request,
                               user: dict = Depends(get_current_user)):
    """Recording-only settings. Requires `record` permission (not manage),
    so a record-share can tune its own recording without touching the
    camera connection credentials."""
    cam, perm = get_cam_or_404(cid, user, "record")
    if inp.format not in ("mp4", "mkv"):
        raise HTTPException(400, "Format must be mp4 or mkv.")
    if not 1 <= inp.segment_minutes <= 1440:
        raise HTTPException(400, "Segment length must be 1-1440 minutes.")
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE cameras SET format=%s, segment_minutes=%s, include_audio=%s,
                          retention_days=%s, retention_max_gb=%s, updated_at=now() WHERE id=%s""",
                    (inp.format, inp.segment_minutes, inp.include_audio,
                     max(0, inp.retention_days), max(0.0, float(inp.retention_max_gb)), cid))
    audit(user, cid, "recording_settings", request)
    return {"camera": pub_camera(fetch_camera(cid), perm)}


@app.delete("/api/cameras/{cid}")
def cameras_delete(cid: int, request: Request, user: dict = Depends(get_current_user)):
    cam, perm = get_cam_or_404(cid, user, "owner")
    _t = _ptz_timers.pop(cid, None)
    if _t:
        _t.cancel()
    rec = camera_recorders.pop(cid, None)
    if rec and rec.running:
        rec.stop()
    go2rtc_put(stream_of(cam), DEAD_SOURCE)
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM cameras WHERE id = %s", (cid,))
    write_camera_ips()
    audit(user, cid, "camera_delete", request)
    log_event(f"[cameras] deleted id={cid} (recordings kept under {cam['path_prefix']})")
    return {"deleted": cid, "recordings_kept_at": cam["path_prefix"]}


@app.post("/api/cameras/{cid}/test")
def cameras_test(cid: int, request: Request, user: dict = Depends(get_current_user)):
    cam, perm = get_cam_or_404(cid, user, "manage")
    s = cam_settings(cam)
    if not cam["ip"]:
        return {"ok": False, "error": "Camera IP is empty."}
    ok, streams, err = ffprobe_url(rtsp_url(s), s)
    log_event(f"[camera-test] id={cid} ip={cam['ip']} user={cam['username']} ok={ok}"
              + ("" if ok else f" error={err.splitlines()[0][:120] if err else ''}"))
    if ok:
        with db_conn() as conn, conn.cursor() as cur:
            cur.execute("UPDATE cameras SET working_hash=%s, working_user=%s, working_ip=%s WHERE id=%s",
                        (login_hash(cam["ip"], cam["username"], s["camera_password"]),
                         cam["username"], cam["ip"], cid))
        return {"ok": True, "streams": streams}
    return {"ok": False, "error": err}


@app.get("/api/cameras/{cid}/shares")
def shares_list(cid: int, user: dict = Depends(get_current_user)):
    cam, perm = get_cam_or_404(cid, user, "owner")
    with db_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT s.user_id, u.username, s.permission FROM camera_shares s "
                    "JOIN users u ON u.id = s.user_id WHERE s.camera_id = %s ORDER BY u.username", (cid,))
        return {"shares": cur.fetchall()}


@app.post("/api/cameras/{cid}/shares")
def shares_grant(cid: int, inp: ShareIn, request: Request, user: dict = Depends(get_current_user)):
    cam, perm = get_cam_or_404(cid, user, "owner")
    if inp.permission not in ("view", "record", "manage"):
        raise HTTPException(400, "Permission must be view, record or manage.")
    target = user_row(inp.user_id)
    if not target:
        raise HTTPException(404, "User not found")
    if target["id"] == cam["owner_id"]:
        raise HTTPException(400, "The owner already has full access.")
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO camera_shares(camera_id, user_id, permission, granted_by)
                       VALUES(%s,%s,%s,%s)
                       ON CONFLICT (camera_id, user_id)
                       DO UPDATE SET permission = EXCLUDED.permission, granted_by = EXCLUDED.granted_by""",
                    (cid, target["id"], inp.permission, user["id"]))
    audit(user, cid, f"share_grant:{inp.permission}:user={target['id']}", request)
    return {"ok": True}


@app.delete("/api/cameras/{cid}/shares/{uid}")
def shares_revoke(cid: int, uid: int, request: Request, user: dict = Depends(get_current_user)):
    get_cam_or_404(cid, user, "owner")
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM camera_shares WHERE camera_id = %s AND user_id = %s", (cid, uid))
        removed = cur.rowcount
    if not removed:
        raise HTTPException(404, "Share not found")
    audit(user, cid, f"share_revoke:user={uid}", request)
    return {"ok": True}


@app.post("/api/cameras/{cid}/transfer")
def cameras_transfer(cid: int, inp: TransferIn, request: Request, user: dict = Depends(get_current_user)):
    cam, perm = get_cam_or_404(cid, user, "owner")
    target = user_row(inp.owner_id)
    if not target:
        raise HTTPException(404, "User not found")
    old_owner = cam["owner_id"]
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("UPDATE cameras SET owner_id = %s, updated_at = now() WHERE id = %s", (target["id"], cid))
        cur.execute("DELETE FROM camera_shares WHERE camera_id = %s AND user_id = %s", (cid, target["id"]))
        if inp.keep_share and old_owner and old_owner != target["id"]:
            cur.execute("""INSERT INTO camera_shares(camera_id, user_id, permission, granted_by)
                           VALUES(%s,%s,'record',%s) ON CONFLICT (camera_id, user_id) DO NOTHING""",
                        (cid, old_owner, user["id"]))
    audit(user, cid, f"transfer:to={target['id']}", request)
    return {"ok": True, "owner_id": target["id"]}


@app.post("/api/cameras/claim-legacy", dependencies=[Depends(require_admin)])
def cameras_claim_legacy(request: Request, user: dict = Depends(get_current_user)):
    """Turn the single camera from config/settings.json into a camera row
    owned by the calling admin, keeping its recordings in place."""
    if legacy_claimed():
        raise HTTPException(409, "The legacy camera is already claimed.")
    s = load_settings()
    if not (s.get("camera_ip") or "").strip():
        raise HTTPException(400, "No legacy camera configured in settings.")
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO cameras(owner_id, name, ip, rtsp_port, stream_path, username,
                          password_enc, use_relay, format, segment_minutes, include_audio,
                          retention_days, retention_max_gb, working_hash, working_user, working_ip,
                          stream_name, path_prefix)
                       VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'cam1',%s) RETURNING id""",
                    (user["id"], s.get("camera_name") or "Tapo C500", s["camera_ip"].strip(),
                     int(s.get("rtsp_port") or 554), s.get("stream_path") or "/stream1",
                     s.get("camera_username") or "", enc_secret(s.get("camera_password") or ""),
                     bool(s.get("use_go2rtc_relay", True)), s.get("format") or "mp4",
                     int(s.get("segment_minutes") or 10), bool(s.get("include_audio", True)),
                     int(s.get("retention_days") or 0), float(s.get("retention_max_gb") or 0),
                     s.get("working_hash") or "", s.get("working_user") or "", s.get("working_ip") or "",
                     LEGACY_PREFIX))
        new_id = cur.fetchone()[0]
    write_go2rtc_config(s)
    # Swap the live stream name cam1 -> cam_<id> without ever having two
    # producers to the same camera stream: neutralize cam1 first, then
    # point the new stream at the camera.
    cam = fetch_camera(new_id)
    go2rtc_put("cam1", DEAD_SOURCE)
    if cam:
        go2rtc_put(stream_of(cam), rtsp_url(cam_settings(cam)))
    write_camera_ips()
    audit(user, new_id, "claim_legacy", request)
    log_event(f"[cameras] legacy camera claimed as id={new_id} by {user['username']}")
    return {"claimed": new_id}


def camera_dir(cam: dict) -> Path:
    return RECORDINGS_ROOT / cam["path_prefix"] / datetime.now().strftime("%Y-%m-%d")


def running_recordings() -> int:
    return sum(1 for r in camera_recorders.values() if r.running)


@app.post("/api/cameras/{cid}/record/start")
def camera_record_start(cid: int, request: Request, user: dict = Depends(get_current_user)):
    cam, perm = get_cam_or_404(cid, user, "record")
    if not cam["ip"]:
        raise HTTPException(400, "Camera IP is not set.")
    rec = camera_recorders.get(cid) or Recorder()
    if not rec.running:
        if running_recordings() >= MAX_CONCURRENT_RECORDINGS:
            raise HTTPException(409, f"Too many recordings running (limit {MAX_CONCURRENT_RECORDINGS}).")
        s = cam_settings(cam)
        source = (f"rtsp://127.0.0.1:8554/{stream_of(cam)}" if cam["use_relay"] else rtsp_url(s))
        try:
            rec.start(s, outdir=camera_dir(cam), source=source)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except OSError as e:
            raise HTTPException(500, f"Cannot start recording: {e.strerror or e}")
        camera_recorders[cid] = rec
        audit(user, cid, "record_start", request)
    return {"recording": rec.running, "current_file": rec.status(cam_settings(cam))["current_file"]}


@app.post("/api/cameras/{cid}/record/stop")
def camera_record_stop(cid: int, request: Request, user: dict = Depends(get_current_user)):
    get_cam_or_404(cid, user, "record")
    rec = camera_recorders.get(cid)
    if rec and rec.running:
        rec.stop()
        audit(user, cid, "record_stop", request)
    return {"recording": False}


@app.get("/api/cameras/{cid}/status")
def camera_status(cid: int, user: dict = Depends(get_current_user)):
    cam, perm = get_cam_or_404(cid, user, "view")
    rec = camera_recorders.get(cid)
    rs = rec.status(cam_settings(cam)) if rec else {"recording": False, "attempts": 0,
                                                     "last_error": "", "current_file": None,
                                                     "started_at": None, "log_tail": []}
    g = go2rtc_status()
    stream = next((s for s in g.get("streams", []) if s["name"] == stream_of(cam)), {})
    return {"recorder": rs, "source_connected": bool(stream.get("producers")),
            "bytes_recv": stream.get("bytes_recv", 0)}


@app.get("/api/cameras/{cid}/preview.mjpg")
async def camera_preview(cid: int, user: dict = Depends(get_current_user)):
    cam, perm = get_cam_or_404(cid, user, "view")
    source = (f"rtsp://127.0.0.1:8554/{stream_of(cam)}" if cam["use_relay"]
              else rtsp_url(cam_settings(cam)))
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp", "-i", source,
           "-map", "0:v:0", "-vf", "scale=640:-2,fps=10", "-c:v", "mjpeg", "-q:v", "8",
           "-f", "mpjpeg", "pipe:1"]

    async def gen():
        import asyncio
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            assert proc.stdout
            while True:
                chunk = await proc.stdout.read(8192)
                if not chunk:
                    break
                yield chunk
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3)
                except Exception:
                    proc.kill()

    return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=ffmpeg")


@app.get("/api/cameras/{cid}/snapshots")
def camera_snapshots(cid: int, user: dict = Depends(get_current_user)):
    cam, perm = get_cam_or_404(cid, user, "view")
    base = RECORDINGS_ROOT / cam["path_prefix"] / "snapshots"
    items = []
    if base.exists():
        for p in sorted(base.glob("*.jpg"), key=lambda x: x.stat().st_mtime, reverse=True):
            st = p.stat()
            items.append({"path": str(p.relative_to(RECORDINGS_ROOT)), "name": p.name,
                          "size": st.st_size, "mtime": st.st_mtime})
    return {"items": items[:500]}


@app.get("/api/audit", dependencies=[Depends(require_admin)])
def audit_list(limit: int = 100):
    limit = max(1, min(500, limit))
    with db_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute("""SELECT a.id, a.action, a.ip, a.created_at, u.username, c.name AS camera_name
                       FROM audit_log a
                       LEFT JOIN users u ON u.id = a.user_id
                       LEFT JOIN cameras c ON c.id = a.camera_id
                       ORDER BY a.id DESC LIMIT %s""", (limit,))
        rows = cur.fetchall()
    out = []
    for r in rows:
        created = r["created_at"]
        out.append({**r, "created_at": created.isoformat() if isinstance(created, datetime) else str(created)})
    return {"audit": out}


@app.post("/api/cameras/{cid}/snapshot")
def camera_snapshot(cid: int, user: dict = Depends(get_current_user)):
    cam, perm = get_cam_or_404(cid, user, "view")
    source = (f"rtsp://127.0.0.1:8554/{stream_of(cam)}" if cam["use_relay"]
              else rtsp_url(cam_settings(cam)))
    outdir = RECORDINGS_ROOT / cam["path_prefix"] / "snapshots"
    outdir.mkdir(parents=True, exist_ok=True)
    out = outdir / (datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + ".jpg")
    r = subprocess.run(["ffmpeg", "-v", "error", "-rtsp_transport", "tcp", "-i", source,
                        "-frames:v", "1", "-q:v", "3", "-y", str(out)],
                       capture_output=True, text=True, timeout=25)
    if r.returncode != 0 or not out.exists():
        raise HTTPException(502, sanitize(r.stderr or "snapshot failed", cam_settings(cam))[:300])
    return {"path": str(out.relative_to(RECORDINGS_ROOT))}


# ---------------------------------------------------------------- PTZ (ONVIF)
# Tapo exposes all ONVIF services on http://<ip>:2020/onvif/service with
# WS-Security UsernameToken (PasswordDigest = SHA1(nonce+created+password),
# Base64). Implemented directly over urllib + ElementTree: no zeep/WSDL deps.
_ptz_cache: dict[str, tuple[float, str]] = {}   # "cid|ip|user" -> (ts, profile_token)
_ptz_timers: dict[int, threading.Timer] = {}


def _onvif_call(cam: dict, action: str, ns_uri: str, body_inner: str) -> ET.Element:
    s = cam_settings(cam)
    ip = (s["camera_ip"] or "").strip()
    user = s["camera_username"]
    pw = s["camera_password"]
    nonce_raw = secrets.token_bytes(20)
    nonce_b64 = base64.b64encode(nonce_raw).decode()
    created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    digest = base64.b64encode(hashlib.sha1(nonce_raw + created.encode() + pw.encode()).digest()).decode()
    envelope = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<soap:Envelope xmlns:soap="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:wsa="http://www.w3.org/2005/08/addressing" '
        'xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd" '
        'xmlns:wsu="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
        '<soap:Header>'
        '<wsse:Security soap:mustUnderstand="true">'
        '<wsse:UsernameToken>'
        f'<wsse:Username>{xml_escape(user)}</wsse:Username>'
        f'<wsse:Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">{digest}</wsse:Password>'
        f'<wsse:Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">{nonce_b64}</wsse:Nonce>'
        f'<wsu:Created>{created}</wsu:Created>'
        '</wsse:UsernameToken>'
        '</wsse:Security>'
        f'<wsa:Action soap:mustUnderstand="true">{ns_uri}/{action}</wsa:Action>'
        '</soap:Header>'
        f'<soap:Body>{body_inner}</soap:Body>'
        '</soap:Envelope>'
    )
    req = urllib.request.Request(f"http://{ip}:2020/onvif/service",
                                 data=envelope.encode(), method="POST",
                                 headers={"Content-Type": "text/xml; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=6) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"ONVIF HTTP {e.code} on {action}")
    root = ET.fromstring(raw)
    for el in root.iter():
        if _local(el.tag) == "Fault":
            msg = ""
            for sub in el.iter():
                if _local(sub.tag) in ("faultstring", "faultString") and sub.text:
                    msg = sub.text.strip()
                    break
            raise RuntimeError(f"ONVIF fault on {action}: {msg or 'unknown'}")
    return root


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def ptz_profile(cam: dict) -> str:
    key = f"{cam['id']}|{cam['ip']}|{cam['username']}"
    hit = _ptz_cache.get(key)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    try:
        root = _onvif_call(cam, "GetProfiles", "http://www.onvif.org/ver10/media/wsdl",
                           '<GetProfiles xmlns="http://www.onvif.org/ver10/media/wsdl"/>')
    except Exception:
        if hit:
            return hit[1]  # stale token is better than failing Stop/Move
        raise
    token = None
    for el in root.iter():
        # Tapo uses <Profiles token="profile_1"> (plural); standard ONVIF may use <Profile>.
        if _local(el.tag) in ("Profile", "Profiles"):
            token = el.attrib.get("token") or el.attrib.get("Token")
            if not token:
                for sub in el.iter():
                    if _local(sub.tag) == "token" and sub.text:
                        token = sub.text.strip()
                        break
            break
    if not token:
        if hit:
            return hit[1]
        raise RuntimeError("camera returned no media profile")
    _ptz_cache[key] = (time.time(), token)
    return token


def _ptz_stop_inner(cam: dict) -> None:
    tok = xml_escape(ptz_profile(cam))
    _onvif_call(cam, "Stop", "http://www.onvif.org/ver20/ptz/wsdl",
                '<Stop xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
                f'<ProfileToken>{tok}</ProfileToken>'
                '<PanTilt>true</PanTilt><Zoom>false</Zoom></Stop>')


def _ptz_watchdog(cid: int, cam: dict) -> None:
    _ptz_timers.pop(cid, None)
    try:
        _ptz_stop_inner(cam)
    except Exception:
        pass


def ptz_move(cam: dict, direction: str, speed: float) -> None:
    cid = cam["id"]
    old = _ptz_timers.pop(cid, None)
    if old:
        old.cancel()
    ns = "http://www.onvif.org/ver20/ptz/wsdl"
    tok = xml_escape(ptz_profile(cam))
    if direction == "home":
        try:
            _onvif_call(cam, "GotoHomePosition", ns,
                        f'<GotoHomePosition xmlns="{ns}"><ProfileToken>{tok}</ProfileToken></GotoHomePosition>')
        except Exception:
            _onvif_call(cam, "AbsoluteMove", ns,
                        f'<AbsoluteMove xmlns="{ns}"><ProfileToken>{tok}</ProfileToken>'
                        '<Position><tt:PanTilt xmlns:tt="http://www.onvif.org/ver10/schema" x="0" y="0"/>'
                        '<tt:Zoom xmlns:tt="http://www.onvif.org/ver10/schema" x="0"/></Position>'
                        '<Speed><tt:PanTilt xmlns:tt="http://www.onvif.org/ver10/schema" x="0.5" y="0.5"/>'
                        '<tt:Zoom xmlns:tt="http://www.onvif.org/ver10/schema" x="0.5"/></Speed></AbsoluteMove>')
        return
    vel = {"left": (-speed, 0.0), "right": (speed, 0.0),
           "up": (0.0, speed), "down": (0.0, -speed)}[direction]
    _onvif_call(cam, "ContinuousMove", ns,
                f'<ContinuousMove xmlns="{ns}"><ProfileToken>{tok}</ProfileToken>'
                f'<Velocity><tt:PanTilt xmlns:tt="http://www.onvif.org/ver10/schema" x="{vel[0]}" y="{vel[1]}"/>'
                '<tt:Zoom xmlns:tt="http://www.onvif.org/ver10/schema" x="0"/></Velocity>'
                '<Timeout>PT5S</Timeout></ContinuousMove>')
    timer = threading.Timer(4.0, _ptz_watchdog, args=(cid, cam))
    timer.daemon = True
    _ptz_timers[cid] = timer
    timer.start()


class PtzIn(BaseModel):
    direction: str = "right"
    speed: float = 0.6


@app.post("/api/cameras/{cid}/ptz/move")
def ptz_move_ep(cid: int, inp: PtzIn, request: Request, user: dict = Depends(get_current_user)):
    cam, perm = get_cam_or_404(cid, user, "manage")
    if inp.direction not in ("left", "right", "up", "down", "home", "stop"):
        raise HTTPException(400, "Invalid PTZ direction.")
    speed = min(1.0, max(0.1, float(inp.speed or 0.6)))
    try:
        if inp.direction == "stop":
            old = _ptz_timers.pop(cid, None)
            if old:
                old.cancel()
            _ptz_stop_inner(cam)
        else:
            ptz_move(cam, inp.direction, speed)
    except Exception as e:
        log_event(f"[ptz] move failed cam={cid} dir={inp.direction}: {type(e).__name__}: {str(e)[:120]}")
        raise HTTPException(502, "PTZ command failed: " + sanitize(str(e), cam_settings(cam))[:200])
    audit(user, cid, f"ptz:{inp.direction}", request)
    log_event(f"[ptz] cam={cid} dir={inp.direction} speed={speed} by={user['username']}")
    return {"ok": True, "direction": inp.direction}


@app.post("/api/cameras/{cid}/ptz/stop")
def ptz_stop_ep(cid: int, request: Request, user: dict = Depends(get_current_user)):
    cam, perm = get_cam_or_404(cid, user, "manage")
    old = _ptz_timers.pop(cid, None)
    if old:
        old.cancel()
    try:
        _ptz_stop_inner(cam)
    except Exception as e:
        raise HTTPException(502, "PTZ stop failed: " + sanitize(str(e), cam_settings(cam))[:200])
    return {"ok": True}


# ---------------------------------------------------------------- GUI
INDEX_HTML = (Path(__file__).resolve().parent / "gui.html").read_text()


@app.get("/preview.mjpg", dependencies=[Depends(require_admin)])
async def preview_mjpg():
    """Same-origin MJPEG preview via ffmpeg (port 8099 only).

    The browser never needs to reach go2rtc's ports (1984/8555) directly:
    ffmpeg pulls the relayed RTSP locally and re-streams it as MJPEG,
    which every browser renders in a plain <img> tag. One ffmpeg process
    per viewer; it is terminated when the client disconnects.
    """
    s = load_settings()
    if not (s.get("camera_ip") or "").strip():
        return JSONResponse({"error": "camera not configured"}, status_code=404)
    source = GO2RTC_RTSP if s.get("use_go2rtc_relay", True) else rtsp_url(s)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
           "-rtsp_transport", "tcp", "-i", source,
           "-map", "0:v:0", "-vf", "scale=640:-2,fps=10",
           "-c:v", "mjpeg", "-q:v", "8", "-f", "mpjpeg", "pipe:1"]

    async def gen():
        # Async subprocess: on client disconnect Starlette cancels this
        # generator at the await point, so the finally reliably terminates
        # ffmpeg. (A sync generator in a threadpool was leaking one orphan
        # ffmpeg encoder per disconnected viewer.)
        import asyncio
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            assert proc.stdout
            while True:
                chunk = await proc.stdout.read(8192)
                if not chunk:
                    break
                yield chunk
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=ffmpeg")


@app.get("/gui.js")
def gui_js():
    # Compiled TypeScript frontend (app/frontend/main.ts -> static/gui.js at build).
    p = Path(__file__).resolve().parent / "static" / "gui.js"
    if not p.exists():
        return JSONResponse({"error": "frontend not built"}, status_code=404)
    return FileResponse(p, media_type="application/javascript",
                        headers={"Cache-Control": "no-store",
                                 "X-Content-Type-Options": "nosniff"})


@app.get("/preview-full", response_class=HTMLResponse)
def preview_full(request: Request):
    # Fullscreen version of the same-origin MJPEG preview (no WebRTC/1984 needed).
    # ?cam=<id> selects the per-camera stream (permission-checked by that route).
    cam = (request.query_params.get("cam") or "").strip()
    src = f"/api/cameras/{int(cam)}/preview.mjpg" if cam.isdigit() else "/preview.mjpg"
    html = ("<!doctype html><title>Tapo C500 preview</title>"
            "<body style='margin:0;background:#000;height:100vh;height:100dvh'>"
            f"<img src='{src}' alt='Tapo C500 live preview' "
            "style='width:100vw;height:100vh;height:100dvh;object-fit:contain;display:block'></body>")
    return HTMLResponse(html, headers={
        "Cache-Control": "no-store, no-cache, must-revalidate",
        "Pragma": "no-cache", "Expires": "0",
        "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'self'; img-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'"})


@app.get("/", response_class=HTMLResponse)
def index():
    # no-store: never let a browser/proxy cache this single-page GUI,
    # or users keep running an old broken HTML/JS copy after updates.
    return HTMLResponse(INDEX_HTML, headers={
        "Cache-Control": "no-store, no-cache, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self'; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'",
    })
