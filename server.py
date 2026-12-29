#!/usr/bin/env python3
"""
MServer - A web-based Minecraft server controller and manager
Python/Flask implementation with multi-server support and RBAC
"""

import os
import io
import copy
import re
import gzip
import json
import shutil
import signal
import stat
import atexit
import zipfile
import subprocess
import threading
import uuid
import time
import struct
import requests
import hashlib
import hmac
import secrets
import socket
import select
import pyotp
import qrcode
import argparse
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from enum import Enum
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse
from contextlib import ExitStack, contextmanager
from functools import wraps
from concurrent.futures import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

# Load environment variables from .env *before* importing local modules, so any
# module-level env reads in them (e.g. db.py's DB_PATH) see the configured values.
load_dotenv()

from flask import Flask, request, jsonify, send_from_directory, send_file, session, redirect, make_response, g as request_g
from flask_socketio import SocketIO, emit, join_room, leave_room
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFProtect, generate_csrf, CSRFError
from flask.sessions import SecureCookieSessionInterface
from werkzeug.datastructures import FileStorage, ImmutableMultiDict
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix

from db import get_db, init_db, rollback_stray_transaction


# ── Typed environment-variable helpers ────────────────────────────────────────
# Keep every os.environ read consistent and validated. Empty/unset always falls
# back to the code default, so an existing install with no extra .env keys is
# unchanged. (_env_path is defined below, after BASE_DIR, since it needs it.)
def _env_str(key, default):
    """Return a stripped string env var, or `default` if unset/blank."""
    val = os.environ.get(key)
    val = val.strip() if val is not None else ''
    return val if val else default

def _env_int(key, default):
    """Return an int env var; warn and fall back to `default` on a bad value."""
    raw = os.environ.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        import warnings
        warnings.warn(f"{key}={raw!r} is not a valid integer; using default {default}.", stacklevel=2)
        return default

def _env_bool(key, default=False):
    """Return a bool env var. True set: 1/true/yes/on (case-insensitive)."""
    raw = os.environ.get(key)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ('1', 'true', 'yes', 'on')


# Load environment variables from .env file (loaded above, before local imports)

# Initialize Flask app
app = Flask(__name__, static_folder='public', static_url_path='')

# --- SECRET_KEY validation ---
_raw_secret = os.environ.get('SECRET_KEY', '')
if not _raw_secret:
    if os.environ.get('FLASK_ENV', 'production') != 'development':
        raise SystemExit(
            "SECRET_KEY not set in environment — refusing to start in production. "
            "Set SECRET_KEY in .env (re-run install.sh update, or generate one with "
            "`python3 -c \"import secrets; print(secrets.token_hex(32))\"`)."
        )
    import warnings
    warnings.warn(
        "SECRET_KEY not set in environment — a random key has been generated. "
        "Sessions will be invalidated on every restart. Set SECRET_KEY in .env to persist sessions.",
        stacklevel=2
    )
    _raw_secret = secrets.token_hex(32)
elif len(_raw_secret) < 32:
    import warnings
    warnings.warn(
        f"SECRET_KEY is short ({len(_raw_secret)} characters). "
        "Minimum 32 characters is recommended for production security. "
        "Consider regenerating your SECRET_KEY in .env.",
        stacklevel=2
    )
app.config['SECRET_KEY'] = _raw_secret

# Bounds for PERMANENT_SESSION_LIFETIME (seconds): floor avoids sessions that
# expire before a user can do anything useful; ceiling avoids an absurdly
# large value effectively creating non-expiring sessions.
PERMANENT_SESSION_LIFETIME_MIN_SECONDS = 300       # 5 minutes
PERMANENT_SESSION_LIFETIME_MAX_SECONDS = 2592000   # 30 days

def _clamp_session_lifetime(seconds):
    """Clamp a session-lifetime value (seconds) into the sane bounds above,
    warning if the caller's value was out of range."""
    clamped = max(PERMANENT_SESSION_LIFETIME_MIN_SECONDS,
                  min(PERMANENT_SESSION_LIFETIME_MAX_SECONDS, seconds))
    if clamped != seconds:
        import warnings
        warnings.warn(
            f"PERMANENT_SESSION_LIFETIME={seconds} is out of range "
            f"[{PERMANENT_SESSION_LIFETIME_MIN_SECONDS}, {PERMANENT_SESSION_LIFETIME_MAX_SECONDS}]; "
            f"clamped to {clamped}.", stacklevel=2
        )
    return clamped

app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(
    seconds=_clamp_session_lifetime(_env_int('PERMANENT_SESSION_LIFETIME', 604800))
)
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
# SESSION_COOKIE_SECURE in .env: true (always Secure), false (never), or auto —
# Secure when the request arrived over HTTPS (directly, or via a proxy's
# X-Forwarded-Proto through ProxyFix), plain over HTTP. Auto lets the panel be
# reached directly over HTTP (e.g. while the proxy is down) without weakening
# the cookie handed out through the HTTPS proxy.
SESSION_COOKIE_SECURE_MODE = _env_str('SESSION_COOKIE_SECURE', 'false').strip().lower()
if SESSION_COOKIE_SECURE_MODE != 'auto':
    SESSION_COOKIE_SECURE_MODE = 'true' if _env_bool('SESSION_COOKIE_SECURE', False) else 'false'
app.config['SESSION_COOKIE_SECURE'] = SESSION_COOKIE_SECURE_MODE == 'true'


class _PerRequestSecureSessionInterface(SecureCookieSessionInterface):
    """Session interface for SESSION_COOKIE_SECURE=auto: the Secure flag follows the request scheme."""

    def get_cookie_secure(self, app):
        return request.is_secure


if SESSION_COOKIE_SECURE_MODE == 'auto':
    app.session_interface = _PerRequestSecureSessionInterface()
# Optional: scope session cookie to a domain (e.g. .twistar.org for subdomain sharing)
_cookie_domain = _env_str('SESSION_COOKIE_DOMAIN', '')
if _cookie_domain:
    app.config['SESSION_COOKIE_DOMAIN'] = _cookie_domain
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0  # Disable caching for development
app.config['WTF_CSRF_TIME_LIMIT'] = None     # Token valid for full session lifetime
# Max upload size (large world ZIPs). Override with MAX_UPLOAD_SIZE_GB in .env.
app.config['MAX_CONTENT_LENGTH'] = _env_int('MAX_UPLOAD_SIZE_GB', 25) * 1024 * 1024 * 1024

# Configure ProxyFix for reverse proxy (e.g., Nginx) headers
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# Initialize CSRF Protection
csrf = CSRFProtect(app)

# Pre-authentication routes (login, register, MFA verify, logout, csrf-token) are
# exempted via @csrf.exempt decorators. They rely on rate limiting for protection.
# CSRF tokens are session-bound and cannot be reliably issued before a session exists
# (e.g. first visit via raw IP without prior cookie).

@app.errorhandler(CSRFError)
def handle_csrf_error(e):
    """Return JSON instead of HTML for CSRF failures so the frontend can parse the error"""
    return api_error('CSRF token missing or invalid. Please refresh the page and try again.', 403)

# Initialize SocketIO with threading async mode and tuned ping settings.
# Threading mode works natively with the existing subprocess/thread-based
# architecture. The simple-websocket package provides real WebSocket support
# (not just long-polling) without requiring gevent monkey-patching.
#
# CORS: set CORS_ORIGINS in .env to a comma-separated list of allowed origins,
# e.g. CORS_ORIGINS=https://panel.example.com,https://example.com
# Unset — or "*", which older installs shipped with — means same-origin only:
# None makes Socket.IO accept just the panel's own scheme://host (it honours
# X-Forwarded-Proto/Host, so this works behind the reverse proxy). The socket
# is authenticated by the session cookie, so "any origin" was never a setting
# anyone needed; it only let another host on the same site drive the console
# with a logged-in user's cookie (issue #106).
_cors_env = _env_str('CORS_ORIGINS', '')
_socketio_cors: object = [o.strip() for o in _cors_env.split(',') if o.strip()] if _cors_env and _cors_env != '*' else None

socketio = SocketIO(
    app,
    manage_session=False,
    async_mode='threading',
    ping_interval=_env_int('SOCKETIO_PING_INTERVAL', 25),
    ping_timeout=_env_int('SOCKETIO_PING_TIMEOUT', 60),
    cors_allowed_origins=_socketio_cors
)

# Rate limiting
limiter = Limiter(
    key_func=get_remote_address,
    app=app,
    default_limits=[_env_str('RATE_LIMIT_DEFAULT', '100 per 15 minutes')],
    storage_uri="memory://"
)

# The default limit above is counted per endpoint per client IP, and it is sized
# for actions, not for reads the UI repeats on a timer: the dashboard alone
# polls /api/servers every 10s — 90 of the default 100 per 15 minutes from one
# tab — so a second tab or a second user behind the same NAT got 429s and the
# server list silently stopped updating (issue #108). Routes the frontend polls
# or re-reads on every socket event carry this limit instead; it still bounds
# abuse, at a rate ordinary use cannot reach.
POLLED_READ_LIMIT = _env_str('RATE_LIMIT_POLLED', '240 per minute')


@limiter.request_filter
def _approved_replay_not_limited():
    """A request re-run by _replay_held_request() was counted when it was made."""
    return request_g.get('approved_replay', False)


@app.errorhandler(429)
def handle_rate_limited(e):
    """JSON instead of Flask-Limiter's HTML page, so the frontend can show it."""
    return api_error('Too many requests — please wait a moment and try again.', 429,
                     code='RATE_LIMITED')

# Flask-Limiter only wraps HTTP routes — it has no hook into SocketIO event
# handlers, so 'command'/'subscribe' spam could bypass the HTTP-only limits.
# This is a minimal, independent per-connection sliding-window counter keyed by
# the socket session id, applied to the socketio.on() handlers below.
SOCKET_COMMAND_RATE_LIMIT = _env_int('SOCKET_COMMAND_RATE_LIMIT', 20)            # commands
SOCKET_COMMAND_RATE_WINDOW = _env_int('SOCKET_COMMAND_RATE_WINDOW_SECONDS', 10)  # per N seconds
SOCKET_SUBSCRIBE_RATE_LIMIT = _env_int('SOCKET_SUBSCRIBE_RATE_LIMIT', 30)
SOCKET_SUBSCRIBE_RATE_WINDOW = _env_int('SOCKET_SUBSCRIBE_RATE_WINDOW_SECONDS', 10)

_socket_rate_lock = threading.Lock()
_socket_rate_hits = defaultdict(deque)  # (sid, event) -> deque[monotonic timestamps]

# Tracks each connected user's active websocket session ids, so a live
# permission change (group edit, server unsharing, group reassignment) can
# drop an already-connected socket's room membership immediately instead of
# waiting for it to reconnect. See _resync_user_rooms().
_user_sockets_lock = threading.Lock()
_user_sockets = defaultdict(set)  # user_id -> set of sids


def _socket_rate_limited(event, limit, window_seconds):
    """True if this socket connection has exceeded `limit` hits of `event`
    within the trailing `window_seconds`; otherwise records this hit and
    returns False."""
    key = (request.sid, event)
    now = time.monotonic()
    with _socket_rate_lock:
        hits = _socket_rate_hits[key]
        while hits and now - hits[0] > window_seconds:
            hits.popleft()
        if len(hits) >= limit:
            return True
        hits.append(now)
        return False

# Configuration
PORT = _env_int('PORT', 3000)
BASE_DIR = Path(__file__).parent.absolute()

def _env_path(key, default):
    """Return a resolved absolute Path from an env var, or `default` (a Path).
    Relative values are resolved against BASE_DIR; `~` is expanded."""
    raw = os.environ.get(key)
    if raw is None or not raw.strip():
        return Path(default).resolve()
    p = Path(raw.strip()).expanduser()
    if not p.is_absolute():
        p = BASE_DIR / p
    return p.resolve()

# Core directories. SERVERS_DIR / BACKUPS_DIR / DB_PATH are operator-overridable
# via .env (e.g. to put servers/backups/db on a separate volume). SERVERS_DIR is
# also the trusted containment base for per-server file routes — see
# is_server_path_allowed(); _env_path always returns a resolved absolute path so
# that containment re-pins cleanly to the configured location.
SERVERS_DIR = _env_path('SERVERS_DIR', BASE_DIR / 'servers')
BACKUPS_DIR = _env_path('BACKUPS_DIR', BASE_DIR / 'backups')
UPLOADS_DIR = BASE_DIR / 'uploads'
HELD_REQUESTS_DIR = UPLOADS_DIR / 'held'   # requests waiting for approval, uploads included
JOBS_TMP_DIR = UPLOADS_DIR / 'jobs'   # prepared zip-download artifacts produced by JobManager
RESOURCEPACKS_DIR = BASE_DIR / 'public' / 'resourcepacks'
SETTINGS_PATH = BASE_DIR / 'settings.json'
DB_PATH = _env_path('DB_PATH', BASE_DIR / 'msc.db')
TOOLS_DIR = BASE_DIR / 'tools'
VERSION_FILE = BASE_DIR / 'version'

# Java join/leave console lines. Anchored to the log prefix so the *whole*
# message has to be "<name> joined the game": a bare search for that text also
# matched chat ("<Steve> : Admin joined the game"), letting any player fake
# joins — and with them the notification emails, webhook and in-game event
# messages (issue #103). Covers vanilla "[12:00:00] [Server thread/INFO]: ",
# Paper "[12:00:00 INFO]: " and Forge's extra "[logger/]" group.
_JAVA_LOG_PREFIX = r'^\[[^\]]*\](?: \[[^\]]*\])*: '
_JAVA_PLAYER_NAME = r'([A-Za-z0-9_.\-]{1,32})'
JAVA_JOIN_RE = re.compile(_JAVA_LOG_PREFIX + _JAVA_PLAYER_NAME + r' joined the game\s*$')
JAVA_LEAVE_RE = re.compile(_JAVA_LOG_PREFIX + _JAVA_PLAYER_NAME + r' left the game\s*$')

# Per-server panel-side cache of Bedrock gamertag -> XUID, learned from the
# "Player connected: <name>, xuid: <id>" console lines. Bedrock's permissions.json
# is keyed by XUID only and there is no public gamertag->XUID lookup, so this is
# the only way to manage operators for a player who is not currently online.
BEDROCK_XUID_CACHE = '.mserver_xuids.json'

# Per-server panel-side ban list for Bedrock, which has no ban list of its own
# (issue #82). The panel owns the server process and sees every join on the
# console, so it enforces these by kicking on connect. Note the consequence:
# this is a panel policy, not a server one — it only holds while the server runs
# under the panel.
BEDROCK_BANS_FILE = '.mserver_bans.json'

# The server.sh launcher the panel writes for a Bedrock server. It must `exec`
# bedrock_server so the process the panel holds IS the server: the first
# version ran it as a child of bash, and Kill (or the forced kill after a slow
# Stop) then ended only the bash wrapper, leaving bedrock_server running and
# holding its ports while the panel showed it stopped (issue #109).
MAX_EDITABLE_FILE_BYTES = 10 * 1024 * 1024  # files/read holds the file in memory

SERVER_CATEGORIES = ('unmodded', 'modded', 'bedrock')

BEDROCK_LAUNCHER_LEGACY_LINE = 'LD_LIBRARY_PATH=. ./bedrock_server\n'
BEDROCK_LAUNCHER_EXEC_LINES = 'export LD_LIBRARY_PATH=.\nexec ./bedrock_server\n'
BEDROCK_LAUNCHER = '#!/bin/bash\ncd "$(dirname "$0")"\n' + BEDROCK_LAUNCHER_EXEC_LINES


def upgrade_bedrock_launcher(launcher_path):
    """Rewrite a panel-generated legacy server.sh to the exec form, in place.

    Only touches a launcher that still contains the exact line the panel used
    to write; an operator's own script is left alone. Best-effort: a launcher
    that cannot be read or written is simply started as it is.
    """
    try:
        text = Path(launcher_path).read_text(encoding='utf-8')
        if BEDROCK_LAUNCHER_LEGACY_LINE in text and 'exec ' not in text:
            Path(launcher_path).write_text(
                text.replace(BEDROCK_LAUNCHER_LEGACY_LINE, BEDROCK_LAUNCHER_EXEC_LINES),
                encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        pass

# ── Tunable configuration (env-overridable) ───────────────────────────────────
DEFAULT_JAVA_ARGS = _env_str('DEFAULT_JAVA_ARGS', '-Xmx4G -Xms1G')  # default JVM args for new servers
JAVA_BINARY = _env_str('JAVA_BINARY', 'java')                        # java executable (name on PATH or absolute path)
MFA_TIMEOUT_SECONDS = _env_int('MFA_TIMEOUT_SECONDS', 300)           # pending-MFA login window
SMTP_TIMEOUT_SECONDS = _env_int('SMTP_TIMEOUT_SECONDS', 20)          # connect/read timeout for outgoing mail
MAX_RESOURCEPACK_SIZE_MB = _env_int('MAX_RESOURCEPACK_SIZE_MB', 100) # per-server resource pack upload cap

# --- Crash detection / automatic restart (issue #40) ---
# A server process that exits without the panel asking it to is treated as a
# crash. CRASH_RESTART_DELAY_SECONDS is the pause before the auto-restart so a
# port or lock file has time to clear; CRASH_WINDOW_SECONDS is the sliding
# window the per-server attempt budget is counted over, which is what stops a
# server that crashes on every boot from restarting forever.
CRASH_RESTART_DELAY_SECONDS = _env_int('CRASH_RESTART_DELAY_SECONDS', 10)
CRASH_WINDOW_SECONDS = _env_int('CRASH_WINDOW_SECONDS', 3600)
# A Java server that was answering on its port and then stays UNRESPONSIVE
# (process alive, port shut) for this long is hung — auto-restart kills and
# relaunches it. A server that has not opened its port yet in this lifecycle is
# never treated as hung: a large modpack can take longer than this to boot, and
# killing it mid-start only guarantees it never finishes (issue #117).
HANG_RESTART_SECONDS = _env_int('HANG_RESTART_SECONDS', 300)
# How long a server gets to save and exit after `stop` before it is killed.
STOP_TIMEOUT_SECONDS = max(5, _env_int('STOP_TIMEOUT_SECONDS', 60))

# Days finished jobs and read/dismissed notifications are kept; 0 = forever.
HISTORY_RETENTION_DAYS = _env_int('HISTORY_RETENTION_DAYS', 90)

# Disk space that requests waiting for approval may take up together.
HELD_REQUESTS_MAX_GB = _env_int('HELD_REQUESTS_MAX_GB', 50)

# --- Rollback points (issue #40) ---
# How long a server must stay up after a risky change before the rollback point
# taken for it is marked 'verified'. Shorter than this and a crash is assumed to
# be caused by the change.
ROLLBACK_HEALTH_WINDOW_SECONDS = _env_int('ROLLBACK_HEALTH_WINDOW_SECONDS', 180)

# --- Per-server resource limits (issue #40) ---
# How often a running instance samples its own process tree's CPU/RAM, and how
# many consecutive over-limit samples are needed before the limit_action fires.
# Requiring several in a row keeps a momentary chunk-generation spike from
# tripping the cap.
RESOURCE_SAMPLE_SECONDS = _env_int('RESOURCE_SAMPLE_SECONDS', 10)
RESOURCE_BREACH_SAMPLES = _env_int('RESOURCE_BREACH_SAMPLES', 3)
# Headroom the sampler allows above the configured memory cap before it calls a
# breach. A JVM's resident set legitimately exceeds its -Xmx heap by metaspace,
# thread stacks, the code cache and direct buffers, so alarming at exactly the
# cap would fire on every healthy Java server the moment the limit is set.
RESOURCE_MEMORY_GRACE_PERCENT = _env_int('RESOURCE_MEMORY_GRACE_PERCENT', 25)

# Ensure directories exist
for directory in [SERVERS_DIR, BACKUPS_DIR, UPLOADS_DIR, HELD_REQUESTS_DIR, JOBS_TMP_DIR, TOOLS_DIR, RESOURCEPACKS_DIR]:
    directory.mkdir(parents=True, exist_ok=True)


# ==================== Version Helper Functions ====================

def read_version_file():
    """
    Read version from version file.
    Returns version string or None if file doesn't exist or is invalid.
    Supports both 'version=X.X.X' and 'X.X.X' formats.
    """
    try:
        if not VERSION_FILE.exists():
            return None

        content = VERSION_FILE.read_text().strip()

        # Try 'version=X.X.X' format first
        if '=' in content:
            parts = content.split('=', 1)
            if len(parts) == 2:
                version = parts[1].strip()
                # Validate format
                if version and all(c.isdigit() or c == '.' for c in version):
                    return version

        # Try plain 'X.X.X' format
        if all(c.isdigit() or c == '.' for c in content):
            return content

        return None
    except Exception as e:
        print(f"[Version] Error reading version file: {e}")
        return None


# --- Minecraft version era helpers ---
# 26.1 renumbered Java Edition (1.21.x -> 26.x) and restructured the world folder:
# dimensions moved under world/dimensions/<namespace>/<dim>/ and per-player files
# under world/players/{data,stats,advancements}/.  Upgrading a world is one-way.
# MC_LEGACY_MAX: highest version in the old world format.  Legacy servers may
#   upgrade/downgrade within this tier but cannot cross to the modern era.
# MC_MODERN_MIN: first version with the new world storage format.
MC_LEGACY_MAX = '1.21.11'
MC_MODERN_MIN = '26.1'


def _parse_mc_version_tuple(v):
    """Convert a MC version string to a sortable integer tuple (a, b, c).
    Strips modloader suffixes (e.g. '1.21.3-53.0.26' -> '1.21.3').
    Handles '1.21.4', '1.26', '26.1', etc.
    """
    base = str(v).split('-')[0]
    parts = re.findall(r'\d+', base)
    nums = [int(p) for p in parts[:3]]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def mc_version_is_modern(v):
    """Return True if version is in the 26.1+ (new world format) era."""
    m = re.match(r'(\d+)(?:\.(\d+))?', str(v).strip())
    if not m:
        return False
    major, minor = int(m.group(1)), int(m.group(2) or 0)
    # New scheme '26.1', '26.2', '27.x' — a bare major ('26') and snapshots
    # ('26w14a') land here too. '1.26'-style names never shipped but are still
    # accepted, since older configs were written against that guess.
    return major >= 26 or (major == 1 and minor >= 26)


def compare_mc_versions(v1, v2):
    """Compare two MC version strings. Returns -1, 0, or 1."""
    t1 = _parse_mc_version_tuple(v1)
    t2 = _parse_mc_version_tuple(v2)
    if t1 < t2:
        return -1
    if t1 > t2:
        return 1
    return 0


def get_current_version():
    """
    Get current version with fallback to git if version file doesn't exist.
    Returns tuple: (version_string, source)
    source can be: 'file', 'git', or 'unknown'
    """
    # Try reading from version file first
    file_version = read_version_file()
    if file_version:
        return (file_version, 'file')

    # Fallback to git
    try:
        result = subprocess.run(
            ['git', 'describe', '--tags', '--always', '--abbrev=7'],
            cwd=BASE_DIR,
            capture_output=True,
            text=True,
            timeout=5
        )
        if result.returncode == 0:
            version = result.stdout.strip()
            return (version, 'git')
    except Exception as e:
        print(f"[Version] Error getting version from git: {e}")

    return ('unknown', 'unknown')


# ==================== Settings Manager ====================

class SettingsManager:
    """Manages application settings including branding"""
    
    DEFAULT_SETTINGS = {
        'branding': {
            'siteTitle': 'MServer',
            'siteIcon': '',
            'footerAddition': '',
            'baseUrl': '',
            'gameHostname': '',
        },
        'app': {
            'enableRegistration': True,
            'globalMaxBackups': 10,
            'autoDeleteExpiredBackups': False,
            'enableModrinth': True,
            'policies': {
                'registration':       'require_approval',
                'serverCreate':       'allow',
                'serverDelete':       'allow',
                'serverEdit':         'allow',
                'serverLifecycle':    'allow',
                'backupCreate':       'allow',
                'backupDelete':       'allow',
                'backupRestore':      'allow',
                'fileUpload':         'allow',
                'modManagement':      'allow',
                'playerManagement':   'allow',
            }
        },
        'mfa': {
            'requireMfaForAdmins': False,
            'requireMfaForAllUsers': False
        },
        'smtp': {
            'enabled': False,
            'host': '',
            'port': 587,
            'secure': True,
            'username': '',
            'password': '',
            'fromEmail': '',
            'fromName': 'MServer'
        },
        'externalBackup': {
            'enabled': False,
            'type': 'ftp',  # 'ftp' or 's3'
            's3': {
                'bucket': '',
                'region': 'us-east-1',
                'accessKey': '',
                'secretKey': '',
                'prefix': 'backups/'
            },
            'ftp': {
                'host': '',
                'port': 21,
                'username': '',
                'password': '',
                'remotePath': '/backups/',
                'passive': True
            }
        },
        'webhook': {
            'enabled': False,
            'url': '',
            'secret': ''
        },
        'emailTemplates': {}
    }
    
    def __init__(self):
        self._save_lock = threading.Lock()
        self.settings = self._load_settings()
    
    def _load_settings(self):
        """Load settings from file, filling in any key the file lacks.

        Defaults are deep-copied on the way in: handing out the class-level
        DEFAULT_SETTINGS dicts themselves meant the first update on a fresh
        install rewrote the defaults for the rest of the process.

        A file that exists but cannot be parsed is NOT silently replaced by
        defaults — that dropped the SMTP/webhook/backup credentials and reset
        the policies and MFA requirement without a word. It is copied aside as
        settings.json.corrupt-<timestamp> and reported, and the panel then runs
        on defaults until the operator restores it (issue #113).
        """
        defaults = copy.deepcopy(self.DEFAULT_SETTINGS)
        if SETTINGS_PATH.exists():
            try:
                with open(SETTINGS_PATH, 'r') as f:
                    settings = json.load(f)
                if not isinstance(settings, dict):
                    raise ValueError('settings.json does not contain a JSON object')
                # Merge with defaults to ensure all keys exist
                for key, value in defaults.items():
                    if key not in settings:
                        settings[key] = value
                    elif isinstance(value, dict) and isinstance(settings[key], dict):
                        for k, v in value.items():
                            if k not in settings[key]:
                                settings[key][k] = v
                return settings
            except Exception as e:
                saved_as = SETTINGS_PATH.with_name(
                    f"{SETTINGS_PATH.name}.corrupt-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
                try:
                    shutil.copy2(SETTINGS_PATH, saved_as)
                except OSError:
                    saved_as = None
                print(f"[Settings] ⚠️  {SETTINGS_PATH} could not be read ({e}). "
                      f"Starting with DEFAULT settings"
                      + (f"; the unreadable file was kept as {saved_as.name}." if saved_as else "."),
                      flush=True)
        return defaults
    
    def _save_settings(self):
        """Save settings to file.

        Written to a temp file and moved into place, under a lock, so neither a
        crash mid-write nor two concurrent saves can leave a truncated file.
        """
        with self._save_lock:
            tmp_path = SETTINGS_PATH.with_name(SETTINGS_PATH.name + '.tmp')
            with open(tmp_path, 'w') as f:
                json.dump(self.settings, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, SETTINGS_PATH)
    
    def get_settings(self):
        """Get all settings"""
        return self.settings
    
    def get_branding(self):
        """Get branding settings"""
        return self.settings.get('branding', self.DEFAULT_SETTINGS['branding'])
    
    def update_branding(self, branding_data):
        """Update branding settings"""
        if 'branding' not in self.settings:
            self.settings['branding'] = {}
        
        for key in ['siteTitle', 'siteIcon', 'footerAddition', 'baseUrl', 'gameHostname']:
            if key in branding_data:
                self.settings['branding'][key] = branding_data[key]
        
        self._save_settings()
        return self.settings['branding']
    
    def get_app_settings(self):
        """Get app settings"""
        return self.settings.get('app', self.DEFAULT_SETTINGS['app'])
    
    def update_app_settings(self, app_data):
        """Update app settings"""
        if 'app' not in self.settings:
            self.settings['app'] = {}

        for key in ['enableRegistration', 'autoDeleteExpiredBackups', 'enableModrinth']:
            if key in app_data:
                self.settings['app'][key] = bool(app_data[key])
        if 'globalMaxBackups' in app_data:
            # Compared numerically by the retention code; a non-number stored
            # here made every cleanup raise. An unusable value is ignored.
            try:
                self.settings['app']['globalMaxBackups'] = max(0, int(app_data['globalMaxBackups']))
            except (TypeError, ValueError):
                pass

        if 'policies' in app_data and isinstance(app_data['policies'], dict):
            self.update_policies(app_data['policies'])

        self._save_settings()
        return self.settings['app']

    VALID_POLICIES = {'allow', 'notify', 'require_approval'}
    POLICY_KEYS = {
        'registration', 'serverCreate', 'serverDelete', 'serverEdit',
        'serverLifecycle', 'backupCreate', 'backupDelete', 'backupRestore',
        'fileUpload', 'modManagement', 'playerManagement',
    }

    def get_policies(self):
        """Get all action policies"""
        defaults = self.DEFAULT_SETTINGS['app']['policies']
        return {**defaults, **self.settings.get('app', {}).get('policies', {})}

    def get_policy(self, action_type):
        """Get the policy for a specific action type"""
        return self.get_policies().get(action_type, 'allow')

    def update_policies(self, policies_data):
        """Update action policies (only known keys and valid values accepted)"""
        if 'app' not in self.settings:
            self.settings['app'] = {}
        if 'policies' not in self.settings['app']:
            self.settings['app']['policies'] = {}
        for key, value in policies_data.items():
            if key in self.POLICY_KEYS and value in self.VALID_POLICIES:
                self.settings['app']['policies'][key] = value
        self._save_settings()
        return self.get_policies()
    
    def update_mfa_settings(self, mfa_data):
        """Update MFA settings"""
        if 'mfa' not in self.settings:
            self.settings['mfa'] = {}
        
        for key in ['requireMfaForAdmins', 'requireMfaForAllUsers']:
            if key in mfa_data:
                self.settings['mfa'][key] = mfa_data[key]
        
        self._save_settings()
        return self.settings['mfa']
    
    def get_smtp_settings(self):
        """Get SMTP settings (without password for security)"""
        smtp = self.settings.get('smtp', self.DEFAULT_SETTINGS['smtp']).copy()
        # Don't expose the password
        if 'password' in smtp:
            smtp['password'] = '********' if smtp['password'] else ''
        return smtp
    
    def get_smtp_settings_full(self):
        """Get full SMTP settings including password (for internal use)"""
        return self.settings.get('smtp', self.DEFAULT_SETTINGS['smtp'])
    
    def update_smtp_settings(self, smtp_data):
        """Update SMTP settings"""
        if 'smtp' not in self.settings:
            self.settings['smtp'] = self.DEFAULT_SETTINGS['smtp'].copy()
        
        for key in ['enabled', 'host', 'port', 'secure', 'username', 'fromEmail', 'fromName']:
            if key in smtp_data:
                self.settings['smtp'][key] = smtp_data[key]
        
        # Only update password if it's not the placeholder
        if 'password' in smtp_data and smtp_data['password'] != '********':
            self.settings['smtp']['password'] = smtp_data['password']
        
        self._save_settings()
        return self.get_smtp_settings()
    
    def is_smtp_configured(self):
        """Check if SMTP is properly configured"""
        smtp = self.settings.get('smtp', {})
        return (
            smtp.get('enabled', False) and
            smtp.get('host') and
            smtp.get('fromEmail')
        )

    def get_external_backup_settings(self):
        """Get external backup settings (passwords masked)"""
        ext = self.settings.get('externalBackup',
                                self.DEFAULT_SETTINGS['externalBackup']).copy()
        # Deep copy and mask secrets
        ext = json.loads(json.dumps(ext))
        if ext.get('s3', {}).get('secretKey'):
            ext['s3']['secretKey'] = '********'
        if ext.get('ftp', {}).get('password'):
            ext['ftp']['password'] = '********'
        return ext

    def get_external_backup_settings_full(self):
        """Get full external backup settings including secrets (internal use)"""
        return self.settings.get('externalBackup',
                                 self.DEFAULT_SETTINGS['externalBackup'])

    def update_external_backup_settings(self, data):
        """Update external backup settings"""
        if 'externalBackup' not in self.settings:
            self.settings['externalBackup'] = json.loads(
                json.dumps(self.DEFAULT_SETTINGS['externalBackup'])
            )
        ext = self.settings['externalBackup']

        for key in ['enabled', 'type']:
            if key in data:
                ext[key] = data[key]

        if 's3' in data:
            if 's3' not in ext:
                ext['s3'] = {}
            for key in ['bucket', 'region', 'accessKey', 'prefix']:
                if key in data['s3']:
                    ext['s3'][key] = data['s3'][key]
            if 'secretKey' in data['s3'] and data['s3']['secretKey'] != '********':
                ext['s3']['secretKey'] = data['s3']['secretKey']

        if 'ftp' in data:
            if 'ftp' not in ext:
                ext['ftp'] = {}
            for key in ['host', 'port', 'username', 'remotePath', 'passive']:
                if key in data['ftp']:
                    ext['ftp'][key] = data['ftp'][key]
            if 'password' in data['ftp'] and data['ftp']['password'] != '********':
                ext['ftp']['password'] = data['ftp']['password']

        self._save_settings()
        return self.get_external_backup_settings()

    def get_webhook_settings(self):
        """Get webhook settings (secret masked)"""
        s = self.settings.get('webhook', self.DEFAULT_SETTINGS['webhook']).copy()
        s['secret'] = '********' if s.get('secret') else ''
        return s

    def get_webhook_settings_full(self):
        """Get webhook settings including secret (internal use)"""
        return self.settings.get('webhook', self.DEFAULT_SETTINGS['webhook'])

    def update_webhook_settings(self, data):
        """Update webhook settings"""
        if 'webhook' not in self.settings:
            self.settings['webhook'] = self.DEFAULT_SETTINGS['webhook'].copy()
        for key in ['enabled', 'url']:
            if key in data:
                self.settings['webhook'][key] = data[key]
        if 'secret' in data and data['secret'] != '********':
            self.settings['webhook']['secret'] = data['secret']
        self._save_settings()
        return self.get_webhook_settings()

    def get_email_templates(self):
        """Return effective email templates (stored overrides merged with defaults)"""
        result = {}
        stored = self.settings.get('emailTemplates', {})
        for name, default in EmailService.DEFAULT_TEMPLATES.items():
            result[name] = stored.get(name, default).copy()
        return result

    def update_email_template(self, name, template_data):
        """Override a single email template"""
        if name not in EmailService.DEFAULT_TEMPLATES:
            return False, "Unknown template name"
        if 'emailTemplates' not in self.settings:
            self.settings['emailTemplates'] = {}
        self.settings['emailTemplates'][name] = {
            'subject': template_data.get('subject', EmailService.DEFAULT_TEMPLATES[name]['subject']),
            'html': template_data.get('html', EmailService.DEFAULT_TEMPLATES[name]['html']),
            'text': template_data.get('text', EmailService.DEFAULT_TEMPLATES[name].get('text', ''))
        }
        self._save_settings()
        return True, "Template updated"

    def reset_email_template(self, name):
        """Reset a template to its built-in default"""
        stored = self.settings.get('emailTemplates', {})
        if name in stored:
            del stored[name]
            self._save_settings()
        return True


# ==================== Email Service ====================

class EmailService:
    """Handles email sending via SMTP"""

    DEFAULT_TEMPLATES = {
        'backup_complete': {
            'subject': '[{{ siteTitle }}] Backup Complete: {{ serverName }}',
            'html': (
                '<html><body style="font-family:Arial,sans-serif;background-color:#1a1a2e;color:#e0e0e0;padding:20px;">'
                '<div style="max-width:600px;margin:0 auto;background-color:#16213e;border-radius:8px;padding:30px;">'
                '<h2 style="color:#10b981;margin-top:0;">✅ Backup Completed Successfully</h2>'
                '<p style="margin:10px 0;"><strong>Server:</strong> {{ serverName }}</p>'
                '<p style="margin:10px 0;"><strong>Backup Name:</strong> {{ backupName }}</p>'
                '<p style="margin:10px 0;"><strong>Time:</strong> {{ timestamp }}</p>'
                '<hr style="border:1px solid #333;margin:20px 0;">'
                '<p style="color:#888;font-size:12px;">This is an automated notification from {{ siteTitle }}.</p>'
                '</div></body></html>'
            ),
            'text': 'Backup Completed Successfully\nServer: {{ serverName }}\nBackup: {{ backupName }}\nTime: {{ timestamp }}'
        },
        'backup_failure': {
            'subject': '[{{ siteTitle }}] Backup Failed: {{ serverName }}',
            'html': (
                '<html><body style="font-family:Arial,sans-serif;background-color:#1a1a2e;color:#e0e0e0;padding:20px;">'
                '<div style="max-width:600px;margin:0 auto;background-color:#16213e;border-radius:8px;padding:30px;">'
                '<h2 style="color:#ef4444;margin-top:0;">❌ Backup Failed</h2>'
                '<p style="margin:10px 0;"><strong>Server:</strong> {{ serverName }}</p>'
                '<p style="margin:10px 0;"><strong>Error:</strong> {{ error }}</p>'
                '<p style="margin:10px 0;"><strong>Time:</strong> {{ timestamp }}</p>'
                '<hr style="border:1px solid #333;margin:20px 0;">'
                '<p style="color:#888;font-size:12px;">This is an automated notification from {{ siteTitle }}.</p>'
                '</div></body></html>'
            ),
            'text': 'Backup Failed\nServer: {{ serverName }}\nError: {{ error }}\nTime: {{ timestamp }}'
        },
        'server_start': {
            'subject': '[{{ siteTitle }}] Server Started: {{ serverName }}',
            'html': (
                '<html><body style="font-family:Arial,sans-serif;background-color:#1a1a2e;color:#e0e0e0;padding:20px;">'
                '<div style="max-width:600px;margin:0 auto;background-color:#16213e;border-radius:8px;padding:30px;">'
                '<h2 style="color:#10b981;margin-top:0;">🟢 Server Started</h2>'
                '<p style="margin:10px 0;"><strong>Server:</strong> {{ serverName }}</p>'
                '<p style="margin:10px 0;"><strong>Time:</strong> {{ timestamp }}</p>'
                '<hr style="border:1px solid #333;margin:20px 0;">'
                '<p style="color:#888;font-size:12px;">This is an automated notification from {{ siteTitle }}.</p>'
                '</div></body></html>'
            ),
            'text': 'Server Started\nServer: {{ serverName }}\nTime: {{ timestamp }}'
        },
        'server_stop': {
            'subject': '[{{ siteTitle }}] Server Stopped: {{ serverName }}',
            'html': (
                '<html><body style="font-family:Arial,sans-serif;background-color:#1a1a2e;color:#e0e0e0;padding:20px;">'
                '<div style="max-width:600px;margin:0 auto;background-color:#16213e;border-radius:8px;padding:30px;">'
                '<h2 style="color:#e0a800;margin-top:0;">🔴 Server Stopped</h2>'
                '<p style="margin:10px 0;"><strong>Server:</strong> {{ serverName }}</p>'
                '<p style="margin:10px 0;"><strong>Time:</strong> {{ timestamp }}</p>'
                '<hr style="border:1px solid #333;margin:20px 0;">'
                '<p style="color:#888;font-size:12px;">This is an automated notification from {{ siteTitle }}.</p>'
                '</div></body></html>'
            ),
            'text': 'Server Stopped\nServer: {{ serverName }}\nTime: {{ timestamp }}'
        },
        'server_crash': {
            'subject': '[{{ siteTitle }}] Server Crashed: {{ serverName }}',
            'html': (
                '<html><body style="font-family:Arial,sans-serif;background-color:#1a1a2e;color:#e0e0e0;padding:20px;">'
                '<div style="max-width:600px;margin:0 auto;background-color:#16213e;border-radius:8px;padding:30px;">'
                '<h2 style="color:#ef4444;margin-top:0;">💥 Server Crashed</h2>'
                '<p style="margin:10px 0;"><strong>Server:</strong> {{ serverName }}</p>'
                '<p style="margin:10px 0;"><strong>Exit code:</strong> {{ exitCode }}</p>'
                '<p style="margin:10px 0;"><strong>Uptime before the crash:</strong> {{ uptime }}s</p>'
                '<p style="margin:10px 0;"><strong>Time:</strong> {{ timestamp }}</p>'
                '<hr style="border:1px solid #333;margin:20px 0;">'
                '<p style="color:#888;font-size:12px;">This is an automated notification from {{ siteTitle }}.</p>'
                '</div></body></html>'
            ),
            'text': ('Server Crashed\nServer: {{ serverName }}\nExit code: {{ exitCode }}\n'
                     'Uptime: {{ uptime }}s\nTime: {{ timestamp }}')
        },
        'player_join': {
            'subject': '[{{ siteTitle }}] Player Joined: {{ player }} on {{ serverName }}',
            'html': (
                '<html><body style="font-family:Arial,sans-serif;background-color:#1a1a2e;color:#e0e0e0;padding:20px;">'
                '<div style="max-width:600px;margin:0 auto;background-color:#16213e;border-radius:8px;padding:30px;">'
                '<h2 style="color:#667eea;margin-top:0;">👤 Player Joined</h2>'
                '<p style="margin:10px 0;"><strong>Player:</strong> {{ player }}</p>'
                '<p style="margin:10px 0;"><strong>Server:</strong> {{ serverName }}</p>'
                '<p style="margin:10px 0;"><strong>Time:</strong> {{ timestamp }}</p>'
                '<hr style="border:1px solid #333;margin:20px 0;">'
                '<p style="color:#888;font-size:12px;">This is an automated notification from {{ siteTitle }}.</p>'
                '</div></body></html>'
            ),
            'text': 'Player Joined\nPlayer: {{ player }}\nServer: {{ serverName }}\nTime: {{ timestamp }}'
        },
        'player_leave': {
            'subject': '[{{ siteTitle }}] Player Left: {{ player }} on {{ serverName }}',
            'html': (
                '<html><body style="font-family:Arial,sans-serif;background-color:#1a1a2e;color:#e0e0e0;padding:20px;">'
                '<div style="max-width:600px;margin:0 auto;background-color:#16213e;border-radius:8px;padding:30px;">'
                '<h2 style="color:#9ca3af;margin-top:0;">👋 Player Left</h2>'
                '<p style="margin:10px 0;"><strong>Player:</strong> {{ player }}</p>'
                '<p style="margin:10px 0;"><strong>Server:</strong> {{ serverName }}</p>'
                '<p style="margin:10px 0;"><strong>Time:</strong> {{ timestamp }}</p>'
                '<hr style="border:1px solid #333;margin:20px 0;">'
                '<p style="color:#888;font-size:12px;">This is an automated notification from {{ siteTitle }}.</p>'
                '</div></body></html>'
            ),
            'text': 'Player Left\nPlayer: {{ player }}\nServer: {{ serverName }}\nTime: {{ timestamp }}'
        },
        'critical_alert': {
            'subject': '[{{ siteTitle }}] ⚠️ Critical Alert: {{ alertType }}',
            'html': (
                '<html><body style="font-family:Arial,sans-serif;background-color:#1a1a2e;color:#e0e0e0;padding:20px;">'
                '<div style="max-width:600px;margin:0 auto;background-color:#16213e;border-radius:8px;padding:30px;">'
                '<h2 style="color:#ef4444;margin-top:0;">⚠️ Critical Alert</h2>'
                '<p style="margin:10px 0;"><strong>Alert Type:</strong> {{ alertType }}</p>'
                '<p style="margin:10px 0;"><strong>Details:</strong> {{ details }}</p>'
                '<p style="margin:10px 0;"><strong>Time:</strong> {{ timestamp }}</p>'
                '<hr style="border:1px solid #333;margin:20px 0;">'
                '<p style="color:#888;font-size:12px;">This is an automated notification from {{ siteTitle }}.</p>'
                '</div></body></html>'
            ),
            'text': 'Critical Alert\nType: {{ alertType }}\nDetails: {{ details }}\nTime: {{ timestamp }}'
        },
    }

    def __init__(self, settings_manager):
        self.settings_manager = settings_manager

    # ---- Jinja2 helpers ----

    def _render(self, template_str, context, html=True):
        """Render a Jinja2 template string with the given context.

        Sandboxed: the template text is operator-editable (panel.settings.manage,
        via the email-template routes), and a plain Environment lets a template
        walk from any value to Python internals — i.e. run code as the panel
        user. The built-in templates only substitute variables, which the
        sandbox allows (issue #98).
        """
        from jinja2.sandbox import SandboxedEnvironment
        env = SandboxedEnvironment(autoescape=html)
        return env.from_string(template_str).render(**context)

    def _get_template(self, event_type):
        """Return the active template for an event type (stored override or default)."""
        stored = self.settings_manager.settings.get('emailTemplates', {}).get(event_type)
        return stored if stored else self.DEFAULT_TEMPLATES.get(event_type)

    # ---- Core send method ----

    def send_email(self, to_email, subject, html_content, text_content=None):
        """Send an email using configured SMTP settings"""
        if not self.settings_manager.is_smtp_configured():
            app.logger.warning('[Email] Attempted to send email but SMTP is not configured')
            return False, "SMTP is not configured"
        
        smtp_settings = self.settings_manager.get_smtp_settings_full()
        
        try:
            # Create message
            msg = MIMEMultipart('alternative')
            msg['Subject'] = subject
            msg['From'] = f"{smtp_settings['fromName']} <{smtp_settings['fromEmail']}>"
            msg['To'] = to_email
            
            # Add text part
            if text_content:
                msg.attach(MIMEText(text_content, 'plain'))
            
            # Add HTML part
            msg.attach(MIMEText(html_content, 'html'))
            
            # Connect to SMTP server. Always with a timeout: without one an
            # unresponsive host blocked the calling thread forever. Port 465
            # speaks TLS from the first byte (implicit TLS), so STARTTLS on a
            # plain connection can never work there.
            host = smtp_settings['host']
            port = int(smtp_settings.get('port') or 587)
            if smtp_settings.get('secure', True) and port == 465:
                server = smtplib.SMTP_SSL(host, port, timeout=SMTP_TIMEOUT_SECONDS)
            elif smtp_settings.get('secure', True):
                server = smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT_SECONDS)
                server.starttls()
            else:
                server = smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT_SECONDS)
            
            # Login if credentials provided
            if smtp_settings.get('username') and smtp_settings.get('password'):
                server.login(smtp_settings['username'], smtp_settings['password'])
            
            # Send email
            server.sendmail(smtp_settings['fromEmail'], to_email, msg.as_string())
            server.quit()
            
            return True, "Email sent successfully"
        except smtplib.SMTPAuthenticationError:
            app.logger.error(f'[Email] SMTP authentication failed sending to {to_email}')
            return False, "SMTP authentication failed"
        except smtplib.SMTPException as e:
            app.logger.error(f'[Email] SMTP error sending to {to_email}: {e}')
            return False, f"SMTP error: {str(e)}"
        except Exception as e:
            app.logger.error(f'[Email] Failed to send email to {to_email}: {e}')
            return False, f"Failed to send email: {str(e)}"

    # ---- Template-based event notifications ----

    def send_event_notification(self, event_type, context, recipients):
        """Render a template for event_type and send to the list of recipient emails."""
        template = self._get_template(event_type)
        if not template:
            app.logger.warning(f'[Email] No template found for event type: {event_type}')
            return []
        site_title = self.settings_manager.get_branding().get('siteTitle', 'MServer')
        ctx = {'siteTitle': site_title, 'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'), **context}
        subject = self._render(template.get('subject', '[{{ siteTitle }}] Notification'), ctx, html=False)
        html_content = self._render(template.get('html', '<p>Notification</p>'), ctx, html=True)
        text_tpl = template.get('text', '')
        text_content = self._render(text_tpl, ctx, html=False) if text_tpl else None
        results = []
        for email in recipients:
            ok, msg = self.send_email(email, subject, html_content, text_content)
            if not ok:
                app.logger.warning(f'[Email] Failed to send {event_type} notification to {email}: {msg}')
            results.append((email, ok, msg))
        return results

    # ---- Legacy direct-send methods (kept for backwards compatibility) ----

    def send_test_email(self, to_email):
        """Send a test email to verify SMTP configuration"""
        site_title = self.settings_manager.get_branding().get('siteTitle', 'MServer')
        subject = f"[{site_title}] Test Email"
        html_content = f"""
        <html>
        <body style="font-family: Arial, sans-serif; background-color: #1a1a2e; color: #e0e0e0; padding: 20px;">
            <div style="max-width: 600px; margin: 0 auto; background-color: #16213e; border-radius: 8px; padding: 30px;">
                <h2 style="color: #667eea; margin-top: 0;">🎮 {site_title} - Test Email</h2>
                <p>This is a test email to verify your SMTP configuration is working correctly.</p>
                <p style="margin: 10px 0;"><strong>Sent at:</strong> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</p>
                <hr style="border: 1px solid #333; margin: 20px 0;">
                <p style="color: #10b981;">✅ If you're reading this, your email settings are configured correctly!</p>
            </div>
        </body>
        </html>
        """
        text_content = f"{site_title} - Test Email\n\nThis is a test email to verify your SMTP configuration is working correctly.\n\nSent at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\nIf you're reading this, your email settings are configured correctly!"
        
        return self.send_email(to_email, subject, html_content, text_content)


# ==================== Webhook Service ====================

class WebhookService:
    """Delivers event notifications to a configured HTTP webhook endpoint."""

    def __init__(self, settings_manager):
        self.settings_manager = settings_manager

    def dispatch(self, event_type, payload):
        """POST JSON payload to the configured webhook URL.

        Returns (success: bool, message: str).
        If webhook is not enabled/configured, returns silently as (False, reason).
        """
        settings = self.settings_manager.get_webhook_settings_full()
        if not settings.get('enabled'):
            return False, "Webhook not enabled"
        url = settings.get('url', '').strip()
        if not url:
            return False, "Webhook URL not configured"
        # Basic URL validation — must be http(s)
        if not url.startswith(('http://', 'https://')):
            return False, "Invalid webhook URL scheme"

        body = json.dumps(payload).encode('utf-8')
        headers = {
            'Content-Type': 'application/json',
            'User-Agent': 'MServer/1.0',
            'X-MSC-Event': event_type,
        }
        secret = settings.get('secret', '').strip()
        if secret:
            sig = hmac.new(secret.encode('utf-8'), body, hashlib.sha256).hexdigest()
            headers['X-MSC-Signature'] = f'sha256={sig}'

        try:
            resp = requests.post(url, data=body, headers=headers, timeout=10)
            if resp.status_code < 400:
                return True, f"Delivered (HTTP {resp.status_code})"
            return False, f"Webhook endpoint returned HTTP {resp.status_code}"
        except requests.RequestException as e:
            app.logger.error(f'[Webhook] Delivery failed for event {event_type}: {e}')
            return False, str(e)


# ==================== System Stats Manager ====================

class StatsManager:
    """Manages system statistics collection and storage — backed by SQLite."""

    RETENTION_DAYS = _env_int('STATS_RETENTION_DAYS', 7)

    def __init__(self):
        self._stop_event = threading.Event()
        self._start_collection()

    def stop(self):
        """Signal the background collection thread to stop."""
        self._stop_event.set()

    def _cleanup_old_stats(self):
        """Delete stats older than the retention period from the DB."""
        cutoff = (datetime.now() - timedelta(days=self.RETENTION_DAYS)).isoformat()
        conn = get_db()
        conn.execute('DELETE FROM stats_history WHERE timestamp < ?', (cutoff,))
        conn.commit()
    
    def _get_system_stats(self, blocking_cpu_sample=True):
        """Get current system statistics.

        blocking_cpu_sample=False uses psutil's non-blocking cpu_percent
        (comparison against the last call) instead of sleeping 1s inline —
        used by the background collection loop so it stays responsive to stop().
        """
        stats = {
            'timestamp': datetime.now().isoformat(),
            'cpu': 0,
            'memory': {'used': 0, 'total': 0, 'percent': 0},
            'disk': {'used': 0, 'total': 0, 'percent': 0}
        }

        try:
            # Try to use psutil if available
            import psutil
            stats['cpu'] = psutil.cpu_percent(interval=1 if blocking_cpu_sample else None)

            mem = psutil.virtual_memory()
            stats['memory'] = {
                'used': mem.used,
                'total': mem.total,
                'percent': mem.percent
            }
            
            disk = psutil.disk_usage('/')
            stats['disk'] = {
                'used': disk.used,
                'total': disk.total,
                'percent': disk.percent
            }
        except ImportError:
            # Fallback to reading from /proc on Linux
            try:
                # CPU usage from /proc/stat
                with open('/proc/stat', 'r') as f:
                    cpu_line = f.readline()
                    cpu_times = list(map(int, cpu_line.split()[1:8]))
                    idle = cpu_times[3]
                    total = sum(cpu_times)
                    # Store for next calculation
                    if hasattr(self, '_last_cpu'):
                        idle_delta = idle - self._last_cpu[0]
                        total_delta = total - self._last_cpu[1]
                        if total_delta > 0:
                            stats['cpu'] = round(100 * (1 - idle_delta / total_delta), 1)
                    self._last_cpu = (idle, total)
                
                # Memory from /proc/meminfo
                with open('/proc/meminfo', 'r') as f:
                    meminfo = {}
                    for line in f:
                        parts = line.split()
                        if len(parts) >= 2:
                            key = parts[0].rstrip(':')
                            value = int(parts[1]) * 1024  # Convert KB to bytes
                            meminfo[key] = value
                    
                    total = meminfo.get('MemTotal', 0)
                    available = meminfo.get('MemAvailable', meminfo.get('MemFree', 0))
                    used = total - available
                    stats['memory'] = {
                        'used': used,
                        'total': total,
                        'percent': round(100 * used / total, 1) if total > 0 else 0
                    }
                
                # Disk usage
                statvfs = os.statvfs('/')
                total = statvfs.f_blocks * statvfs.f_frsize
                free = statvfs.f_bavail * statvfs.f_frsize
                used = total - free
                stats['disk'] = {
                    'used': used,
                    'total': total,
                    'percent': round(100 * used / total, 1) if total > 0 else 0
                }
            except Exception as e:
                print(f"Failed to get system stats: {e}")
        
        return stats
    
    def _collect_stats(self):
        """Background thread: collect stats every 10 seconds and persist to SQLite."""
        try:
            import psutil
            psutil.cpu_percent(interval=None)  # prime; first call's value is meaningless
        except ImportError:
            pass

        while not self._stop_event.is_set():
            try:
                stats = self._get_system_stats(blocking_cpu_sample=False)
                conn = get_db()
                conn.execute(
                    '''INSERT INTO stats_history
                       (timestamp, cpu, memory_used, memory_total, memory_percent,
                        disk_used, disk_total, disk_percent)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                    (stats['timestamp'],
                     stats['cpu'],
                     stats['memory']['used'],
                     stats['memory']['total'],
                     stats['memory']['percent'],
                     stats['disk']['used'],
                     stats['disk']['total'],
                     stats['disk']['percent'])
                )
                conn.commit()
                self._cleanup_old_stats()

                socketio.emit('stats_update', stats, to='stats_viewers', namespace='/')
            except Exception as e:
                print(f"Stats collection error: {e}")

            self._stop_event.wait(10)

    def _start_collection(self):
        """Start the stats collection thread."""
        thread = threading.Thread(target=self._collect_stats, daemon=True)
        thread.start()

    def get_current_stats(self):
        """Get the most recent stats (live reading, not from DB)."""
        return self._get_system_stats()

    def get_history(self, hours=24):
        """Get stats history for the specified number of hours from SQLite."""
        cutoff = (datetime.now() - timedelta(hours=hours)).isoformat()
        rows = get_db().execute(
            'SELECT * FROM stats_history WHERE timestamp > ? ORDER BY timestamp',
            (cutoff,)
        ).fetchall()
        return [
            {
                'timestamp': r['timestamp'],
                'cpu':       r['cpu'],
                'memory': {
                    'used':    r['memory_used'],
                    'total':   r['memory_total'],
                    'percent': r['memory_percent'],
                },
                'disk': {
                    'used':    r['disk_used'],
                    'total':   r['disk_total'],
                    'percent': r['disk_percent'],
                },
            }
            for r in rows
        ]


# ==================== Backup Helpers ====================

def verify_backup_file(backup_path, final_name=None):
    """Verify a ZIP backup's integrity and compute its SHA-256 checksum.

    Returns (ok: bool, checksum: str|None, error: str|None).
    Also writes a .sha256 sidecar file next to the backup. final_name is the
    name the archive will be renamed to, for one still being written.
    """
    backup_path = Path(backup_path)
    try:
        with zipfile.ZipFile(backup_path, 'r') as zf:
            bad = zf.testzip()
            if bad is not None:
                return False, None, f"Corrupt entry in ZIP: {bad}"

        sha256 = hashlib.sha256()
        with open(backup_path, 'rb') as f:
            for chunk in iter(lambda: f.read(65536), b''):
                sha256.update(chunk)
        checksum = sha256.hexdigest()

        final_path = backup_path.with_name(final_name) if final_name else backup_path
        final_path.with_suffix('.sha256').write_text(f"{checksum}  {final_path.name}\n")

        return True, checksum, None
    except zipfile.BadZipFile as e:
        return False, None, f"Bad ZIP file: {e}"
    except Exception as e:
        return False, None, str(e)


def upload_backup_to_external(backup_path, server_id, backup_name):
    """Upload a backup file to configured external storage (S3 or FTP).

    Returns (ok: bool, message: str).
    """
    ext = settings_manager.get_external_backup_settings_full()
    if not ext.get('enabled', False):
        return True, 'External backup not enabled'

    storage_type = ext.get('type', 'ftp')
    backup_path = Path(backup_path)

    if storage_type == 's3':
        try:
            import boto3
            s3_cfg = ext.get('s3', {})
            bucket = s3_cfg.get('bucket', '')
            region = s3_cfg.get('region', 'us-east-1')
            access_key = s3_cfg.get('accessKey', '')
            secret_key = s3_cfg.get('secretKey', '')
            prefix = s3_cfg.get('prefix', 'backups/').rstrip('/') + '/'

            if not bucket:
                return False, 'S3 bucket not configured'

            s3 = boto3.client(
                's3',
                region_name=region,
                aws_access_key_id=access_key or None,
                aws_secret_access_key=secret_key or None,
            )
            key = f"{prefix}{server_id}/{backup_name}"
            s3.upload_file(str(backup_path), bucket, key)
            return True, f"Uploaded to s3://{bucket}/{key}"
        except ImportError:
            return False, 'boto3 is not installed. Run: pip install boto3'
        except Exception as e:
            return False, f"S3 upload failed: {e}"

    elif storage_type == 'ftp':
        import ftplib
        ftp_cfg = ext.get('ftp', {})
        host = ftp_cfg.get('host', '')
        try:
            port = int(ftp_cfg.get('port') or 21)
        except (TypeError, ValueError):
            return False, 'The FTP port is not a number'
        username = ftp_cfg.get('username', '')
        password = ftp_cfg.get('password', '')
        remote_path = ftp_cfg.get('remotePath', '/backups/').rstrip('/') + '/'
        passive = ftp_cfg.get('passive', True)

        if not host:
            return False, 'FTP host not configured'

        try:
            ftp = ftplib.FTP()
            ftp.connect(host, port, timeout=30)
            ftp.login(username, password)
            ftp.set_pasv(passive)

            # Ensure remote directory exists
            remote_dir = f"{remote_path}{server_id}"
            try:
                ftp.mkd(remote_dir)
            except ftplib.error_perm:
                pass  # Directory already exists

            with open(backup_path, 'rb') as f:
                ftp.storbinary(f"STOR {remote_dir}/{backup_name}", f)
            ftp.quit()
            return True, f"Uploaded to ftp://{host}{remote_dir}/{backup_name}"
        except Exception as e:
            return False, f"FTP upload failed: {e}"

    return False, f"Unknown external storage type: {storage_type}"


# Scratch directory _job_restore unpacks into, inside the server's own directory
# so the swap is a rename. Never part of a backup.
RESTORE_STAGING_PREFIX = '.mserver-restore-'


def _iter_backup_files(server_path):
    """Yield every regular file under server_path that belongs in a backup."""
    for root, dirs, files in os.walk(server_path):
        dirs[:] = [d for d in dirs if not d.startswith(RESTORE_STAGING_PREFIX)]
        for name in files:
            path = Path(root) / name
            if path == Path(server_path) / 'backup_manifest.json':
                continue  # left by an earlier restore; the archive gets its own
            try:
                # Regular files only: opening a FIFO would block forever.
                if stat.S_ISREG(path.stat().st_mode):
                    yield path
            except OSError:
                continue  # deleted since os.walk listed it, or a dangling symlink


def unused_backup_name(backup_dir, name):
    """name, or name with -2, -3, … before .zip if there is such a backup
    already. Names are stamped to the second, and a second backup within it
    would replace the first, along with what a rollback point relies on."""
    stem, number = name.removesuffix('.zip'), 2
    while (Path(backup_dir) / name).exists():
        name = f'{stem}-{number}.zip'
        number += 1
    return name


def write_server_backup(server_path, backup_path, compression_level=6, on_file=None):
    """
    Archive a whole server directory into backup_path. The one writer behind
    manual, scheduled and pre-version-change backups.

    Args:
        server_path: Directory to archive.
        backup_path: Final .zip path.
        compression_level: Deflate level, clamped to 0-9.
        on_file: Optional callback(index, total) run before each file; it may
            raise (e.g. JobCancelled) to abandon the backup.

    Returns:
        (size, checksum) of the finished, verified archive. Raises if the
        archive cannot be written or does not read back cleanly.

    Side effects:
        Writes to '<name>.partial' and renames it into place only once it has
        verified, so a failed, cancelled or interrupted backup never appears in
        the backup list as if it were usable. Files that vanish while the
        archive is being written (a live server rotating logs) are skipped.
    """
    server_path, backup_path = Path(server_path), Path(backup_path)
    level = max(0, min(9, int(compression_level)))
    partial = backup_path.with_name(backup_path.name + '.partial')
    try:
        files = list(_iter_backup_files(server_path))
        written = 0
        # strict_timestamps=False: a file dated before 1980 would otherwise
        # abort the whole backup.
        with zipfile.ZipFile(partial, 'w', zipfile.ZIP_DEFLATED, compresslevel=level,
                             strict_timestamps=False) as zipf:
            for i, path in enumerate(files):
                if on_file:
                    on_file(i, len(files))
                try:
                    zipf.write(path, path.relative_to(server_path))
                    written += 1
                except FileNotFoundError:
                    continue
            zipf.writestr('backup_manifest.json', json.dumps({
                'type': 'full',
                'created': datetime.now().strftime('%Y-%m-%dT%H-%M-%S'),
                'file_count': written,
            }, indent=2))
        size = partial.stat().st_size
        ok, checksum, error = verify_backup_file(partial, final_name=backup_path.name)
        if not ok:
            raise Exception(f'The backup did not verify: {error}')
        os.replace(partial, backup_path)
        return size, checksum
    except BaseException:
        partial.unlink(missing_ok=True)
        if not backup_path.exists():
            backup_path.with_suffix('.sha256').unlink(missing_ok=True)
        raise


# ==================== Cron Expressions ====================

_CRON_DAY_NAMES = ('sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat')


def _cron_weekday_field(field):
    """
    Translate a cron day-of-week field into one APScheduler reads the same way.

    Cron counts from Sunday (0, with 7 as a second Sunday); APScheduler counts
    from Monday and rejects 7, so passing the field through unchanged ran every
    numeric weekday a day late. The result names the days, which both agree on.
    """
    def number(token):
        token = token.strip().lower()
        if token in _CRON_DAY_NAMES:
            return _CRON_DAY_NAMES.index(token)
        if token.isdigit() and int(token) <= 7:
            return int(token)
        raise ValueError(f"'{token}' is not a day of the week (0-7 or sun-sat)")

    days = set()
    for part in field.split(','):
        span, slash, step = part.partition('/')
        if slash and not (step.isdigit() and int(step) > 0):
            raise ValueError(f"'{part}' has an invalid step")
        step = int(step) if slash else 1
        if span == '*':
            start, end = 0, 6
        elif '-' in span:
            low, high = span.split('-', 1)
            start, end = number(low), number(high)
            if end < start:
                end += 7  # fri-mon wraps over the weekend
        else:
            start = number(span)
            end = 6 if slash else start
        days.update(d % 7 for d in range(start, end + 1, step))
    if len(days) == 7:
        return '*'
    return ','.join(_CRON_DAY_NAMES[d] for d in sorted(days))


def cron_trigger(expression):
    """
    Build a CronTrigger from a standard 5-field cron expression.

    Raises ValueError with a message fit to show the user when the expression
    is malformed. Every user-supplied expression goes through here, so all
    three schedulers accept, reject and interpret the same things.
    """
    parts = str(expression or '').split()
    if len(parts) != 5:
        raise ValueError('A cron expression needs 5 fields: minute hour day month weekday')
    try:
        return CronTrigger(minute=parts[0], hour=parts[1], day=parts[2], month=parts[3],
                           day_of_week=_cron_weekday_field(parts[4]))
    except ValueError as e:
        raise ValueError(f'Invalid cron expression: {e}')


def _int_in_range(value, low, high, label):
    """value as an int within [low, high], or ValueError naming the field."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = None
    if number is None or isinstance(value, bool) or not low <= number <= high:
        raise ValueError(f'{label} must be a number between {low} and {high}')
    return number


# ==================== Backup Scheduler ====================

class BackupScheduler:
    """Manages scheduled automated backups for servers — backed by SQLite."""

    def __init__(self):
        self.scheduler = BackgroundScheduler()
        self.scheduler.start()
        self._restore_schedules()

    # ── Row helpers ───────────────────────────────────────────────────────────

    @staticmethod
    def _row_to_schedule_dict(row):
        """Convert a backup_schedules DB row to the camelCase dict the app expects."""
        if row is None:
            return None
        return {
            'enabled':          bool(row['enabled']),
            'type':             row['schedule_type'],
            'hour':             row['hour'],
            'minute':           row['minute'],
            'dayOfWeek':        row['day_of_week'],
            'cron':             row['cron'],
            'compressionLevel': row['compression_level'],
            'stopServer':       bool(row['stop_server']),
            'restartAfter':     bool(row['restart_after']),
        }

    # ── Startup restore ───────────────────────────────────────────────────────

    def _restore_schedules(self):
        """Re-register APScheduler jobs from the database on startup."""
        rows = get_db().execute(
            'SELECT * FROM backup_schedules WHERE enabled=1'
        ).fetchall()
        for row in rows:
            # This runs while server.py is being imported: one unusable row must
            # not stop the whole panel from booting.
            try:
                self._add_job(row['server_id'], self._row_to_schedule_dict(row))
            except Exception as e:
                print(f"[Scheduler] Ignoring invalid backup schedule for {row['server_id']}: {e}")

    # ── APScheduler job management ────────────────────────────────────────────

    def _add_job(self, server_id, schedule):
        """Add (or replace) the APScheduler cron job for a server's backup schedule."""
        job_id = f"backup_{server_id}"
        trigger = self._build_trigger(schedule)
        try:
            self.scheduler.remove_job(job_id)
        except Exception:
            pass

        self.scheduler.add_job(
            self._execute_backup, trigger,
            args=[server_id], id=job_id,
            replace_existing=True, max_instances=1
        )

    @staticmethod
    def _build_trigger(schedule):
        """The CronTrigger for a schedule dict; ValueError if it is not valid."""
        schedule_type = schedule.get('type', 'daily')
        if schedule_type == 'custom':
            return cron_trigger(schedule.get('cron'))
        if schedule_type not in ('hourly', 'daily', 'weekly'):
            raise ValueError('Schedule type must be hourly, daily, weekly or custom')
        minute = _int_in_range(schedule.get('minute', 0), 0, 59, 'Minute')
        if schedule_type == 'hourly':
            return CronTrigger(minute=minute)
        hour = _int_in_range(schedule.get('hour', 3), 0, 23, 'Hour')
        if schedule_type == 'daily':
            return CronTrigger(hour=hour, minute=minute)
        # 0 = Monday, matching both the UI's day list and APScheduler.
        day = _int_in_range(schedule.get('dayOfWeek', 0), 0, 6, 'Day of week')
        return CronTrigger(day_of_week=day, hour=hour, minute=minute)

    # ── Backup execution ──────────────────────────────────────────────────────

    def _execute_backup(self, server_id):
        """
        Run one scheduled backup for a server. APScheduler job body.

        Args:
            server_id: Id of the server to back up. Unknown ids and servers
                whose serverPath is missing are logged and skipped.

        Returns:
            None — this runs on a scheduler thread with no caller to report
            to. Every failure is swallowed and reported through the side
            effects below instead of raising.

        Side effects (in order):
            - Fires the 'backup_start' in-game message event.
            - If the server is running and the schedule's stopServer is set
              (the default), warns players over three 10s intervals, then
              stops the server and waits for it to exit. With
              stopServer=False the server keeps running and the archive may
              be inconsistent.
            - Holds the server's job lock throughout, so it never overlaps a
              manual backup, restore or delete of the same server.
            - Writes backups/<server_id>/scheduled-backup-<ts>.zip via
              write_server_backup(). An archive that does not verify is a
              failed backup: it is discarded and nothing is pruned.
            - Attempts the configured external upload; only warns on failure.
            - Logs a backup_events row, and prunes old backups when the app
              setting autoDeleteExpiredBackups is on.
            - Restarts the server if it stopped it and restartAfter is set —
              whether or not the backup succeeded.
            - Emits 'backup_completed' (or 'backup_failed') to the
              server_<id> Socket.IO room and dispatches the
              'backup_complete' / 'backup_failure' notification off-thread.
        """
        print(f"[Scheduler] Starting scheduled backup for server: {server_id}")
        with job_manager.server_lock(server_id):
            self._run_scheduled_backup(server_id)

    def _run_scheduled_backup(self, server_id):
        """Body of _execute_backup(), run while holding the server's job lock."""
        schedule = self.get_schedule(server_id) or {}
        was_running = False
        try:
            server_config = server_manager.get_server_config(server_id)
            if not server_config:
                print(f"[Scheduler] Server {server_id} not found")
                return

            try:
                message_scheduler.fire_event(server_id, 'backup_start')
            except Exception:
                pass

            server_path = Path(server_config.get('serverPath', SERVERS_DIR))
            if not server_path.exists():
                print(f"[Scheduler] Server path not found for {server_id}")
                return

            instance = server_manager.servers.get(server_id)
            running = instance is not None and instance.is_running()
            if running and schedule.get('stopServer', True):
                print(f"[Scheduler] Stopping server {server_id} for backup")
                server_manager.send_command(server_id, "say [Backup] Server will restart in 30 seconds for scheduled backup!")
                time.sleep(10)
                server_manager.send_command(server_id, "say [Backup] Server restarting in 20 seconds...")
                time.sleep(10)
                server_manager.send_command(server_id, "say [Backup] Server restarting in 10 seconds...")
                time.sleep(10)
                was_running = True
                running = False
            elif running:
                print(f"[Scheduler] Server {server_id} is running, backup may be inconsistent (stopServer=False)")

            backup_dir = BACKUPS_DIR / server_id
            backup_dir.mkdir(parents=True, exist_ok=True)

            timestamp         = datetime.now().strftime('%Y-%m-%dT%H-%M-%S')
            compression_level = schedule.get('compressionLevel', 6)
            backup_name       = f'scheduled-backup-{timestamp}.zip'
            backup_path       = backup_dir / backup_name

            print(f"[Scheduler] Creating full backup: {backup_name}")
            if running:
                size, checksum = write_server_backup(server_path, backup_path, compression_level)
            else:
                with server_manager.maintenance(server_id, 'a scheduled backup'):
                    if was_running:
                        server_manager.stop_and_wait(server_id)
                    size, checksum = write_server_backup(server_path, backup_path, compression_level)
            print(f"[Scheduler] Backup created: {backup_name} ({size} bytes)")

            ext_ok, ext_msg = upload_backup_to_external(backup_path, server_id, backup_name)
            if not ext_ok:
                print(f"[Scheduler] External upload warning: {ext_msg}")

            self._log_backup_event(server_id, {
                'type': 'scheduled',
                'backupName': backup_name,
                'size': size,
                'success': True,
                'checksum': checksum,
            })

            if settings_manager.get_app_settings().get('autoDeleteExpiredBackups', False):
                self._cleanup_old_backups(server_id)

            socketio.emit('backup_completed', {
                'serverId': server_id,
                'backup':   backup_name,
                'size':     size,
                'scheduled': True,
                'verified':  True,
                'checksum':  checksum,
            }, to=f'server_{server_id}', namespace='/')

            _backup_ctx = {
                'serverId':   server_id,
                'serverName': server_config.get('name', server_id),
                'backupName': backup_name,
                'size':        size,
            }
            threading.Thread(
                target=dispatch_notification,
                args=('backup_complete', _backup_ctx), daemon=True
            ).start()

            print(f"[Scheduler] Scheduled backup completed for server: {server_id}")

        except Exception as e:
            print(f"[Scheduler] Backup failed for server {server_id}: {e}")
            self._log_backup_event(server_id, {
                'type':        'scheduled',
                'backupName': None,
                'success':     False,
                'error':       str(e),
            })
            socketio.emit('backup_failed', {'serverId': server_id, 'error': str(e), 'scheduled': True},
                          to=f'server_{server_id}', namespace='/')
            try:
                _fail_cfg  = server_manager.get_server_config(server_id)
                _fail_name = _fail_cfg.get('name', server_id) if _fail_cfg else server_id
            except Exception:
                _fail_name = server_id
            threading.Thread(
                target=dispatch_notification,
                args=('backup_failure', {'serverId': server_id, 'serverName': _fail_name, 'error': str(e)}),
                daemon=True
            ).start()
        finally:
            if was_running and schedule.get('restartAfter', True):
                print(f"[Scheduler] Restarting server {server_id}")
                started, message = server_manager.start_server(server_id)
                if not started:
                    print(f"[Scheduler] Could not restart {server_id}: {message}")

    # ── Backup event log ──────────────────────────────────────────────────────

    def _log_backup_event(self, server_id, event):
        """Insert a backup event row into backup_events."""
        conn = get_db()
        try:
            conn.execute(
                '''INSERT INTO backup_events
                   (server_id, timestamp, type, backup_name, size, success, error, checksum)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                (server_id,
                 event.get('timestamp', datetime.now().isoformat()),
                 event.get('type', 'manual'),
                 event.get('backupName'),
                 event.get('size'),
                 1 if event.get('success', True) else 0,
                 event.get('error'),
                 event.get('checksum'))
            )
            conn.commit()
            # Trim to 500 events per server
            conn.execute(
                '''DELETE FROM backup_events WHERE id IN (
                       SELECT id FROM backup_events WHERE server_id=?
                       ORDER BY timestamp DESC LIMIT -1 OFFSET 500
                   )''',
                (server_id,)
            )
            conn.commit()
        except Exception as e:
            print(f"[Backup] Failed to log backup event: {e}")

    def get_backup_history(self, server_id):
        """Return backup event history for a server (newest first, max 500)."""
        rows = get_db().execute(
            '''SELECT * FROM backup_events WHERE server_id=?
               ORDER BY timestamp DESC LIMIT 500''',
            (server_id,)
        ).fetchall()
        return [
            {
                'id':         r['id'],
                'timestamp':  r['timestamp'],
                'type':       r['type'],
                'backupName': r['backup_name'],
                'size':       r['size'],
                'success':    bool(r['success']),
                'error':      r['error'],
                'checksum':   r['checksum'],
            }
            for r in rows
        ]

    # ── Backup retention ──────────────────────────────────────────────────────

    def _cleanup_old_backups(self, server_id, max_backups=None):
        """Remove backups exceeding the global retention limit. Returns deleted count."""
        if max_backups is None:
            max_backups = settings_manager.get_app_settings().get('globalMaxBackups', 0)
        if max_backups <= 0:
            return 0

        backup_dir = BACKUPS_DIR / server_id
        if not backup_dir.exists():
            return 0

        backups = [
            (item, item.stat().st_mtime)
            for item in backup_dir.iterdir()
            if item.suffix == '.zip' and not item.name.startswith('_')
        ]
        backups.sort(key=lambda x: x[1], reverse=True)

        deleted = 0
        for backup_file, _ in backups[max_backups:]:
            try:
                backup_file.unlink()
                sidecar = backup_file.with_suffix('.sha256')
                if sidecar.exists():
                    sidecar.unlink()
                print(f"[Backup] Removed expired backup: {backup_file.name}")
                deleted += 1
            except Exception as e:
                print(f"[Backup] Failed to remove expired backup {backup_file.name}: {e}")
        return deleted

    # ── Schedule CRUD ─────────────────────────────────────────────────────────

    def set_schedule(self, server_id, schedule_config):
        """Upsert a backup schedule for a server. Raises ValueError, with
        nothing saved, if the schedule is not one that can be run."""
        self._build_trigger(schedule_config)
        level = _int_in_range(schedule_config.get('compressionLevel', 6), 0, 9, 'Compression level')
        # Hour, minute and weekday are only validated above for the types that
        # use them; store in-range values for the rest.
        def _stored(key, default, high):
            try:
                return max(0, min(high, int(schedule_config.get(key, default))))
            except (TypeError, ValueError):
                return default
        conn = get_db()
        conn.execute(
            '''INSERT OR REPLACE INTO backup_schedules
               (server_id, enabled, schedule_type, hour, minute, day_of_week, cron,
                compression_level, stop_server, restart_after)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (server_id,
             1 if schedule_config.get('enabled', True) else 0,
             schedule_config.get('type', 'daily'),
             _stored('hour', 3, 23),
             _stored('minute', 0, 59),
             _stored('dayOfWeek', 0, 6),
             str(schedule_config.get('cron') or ''),
             level,
             1 if schedule_config.get('stopServer', True) else 0,
             1 if schedule_config.get('restartAfter', True) else 0)
        )
        conn.commit()

        if schedule_config.get('enabled', True):
            self._add_job(server_id, self.get_schedule(server_id))
        else:
            try:
                self.scheduler.remove_job(f"backup_{server_id}")
            except Exception:
                pass

        return self.get_schedule(server_id)

    def get_schedule(self, server_id):
        """Get the backup schedule dict for a server, enriched with next-run time."""
        row = get_db().execute(
            'SELECT * FROM backup_schedules WHERE server_id=?', (server_id,)
        ).fetchone()
        if row is None:
            return None
        schedule = self._row_to_schedule_dict(row)
        try:
            job = self.scheduler.get_job(f"backup_{server_id}")
            if job and job.next_run_time:
                schedule['nextRun'] = job.next_run_time.isoformat()
        except Exception:
            pass
        return schedule

    def delete_schedule(self, server_id):
        """Delete a backup schedule for a server."""
        conn = get_db()
        result = conn.execute(
            'DELETE FROM backup_schedules WHERE server_id=?', (server_id,)
        )
        conn.commit()
        try:
            self.scheduler.remove_job(f"backup_{server_id}")
        except Exception:
            pass
        return result.rowcount > 0


# ==================== Task Scheduler ====================

class TaskScheduler:
    """Manages scheduled tasks for servers (start/stop/reboot/commands) — backed by SQLite."""

    def __init__(self, server_manager, socketio):
        self.server_manager = server_manager
        self.socketio       = socketio
        self.scheduler      = BackgroundScheduler()
        self.scheduler.start()
        self._restore_tasks()

    # ── Row helper ────────────────────────────────────────────────────────────

    @staticmethod
    def _row_to_task_dict(row):
        """Convert a tasks DB row to the camelCase dict the app expects."""
        if row is None:
            return None
        return {
            'id':                   row['id'],
            'name':                 row['name'],
            'action':               row['action'],
            'interval':             row['interval'],
            'enabled':              bool(row['enabled']),
            'command':              row['command'],
            'runs':                 row['runs'],
            'runCount':             row['run_count'],
            'lastRun':              row['last_run'],
            'deleteAfterExecution': bool(row['delete_after_execution']),
            'deleteAfterRunsCount': bool(row['delete_after_runs_count']),
            'createdAt':            row['created'],
        }

    # ── Startup restore ───────────────────────────────────────────────────────

    def _restore_tasks(self):
        """Re-register APScheduler jobs for all enabled tasks on startup."""
        rows = get_db().execute('SELECT * FROM tasks WHERE enabled=1').fetchall()
        for row in rows:
            self._add_job(row['server_id'], row['id'], self._row_to_task_dict(row))

    # ── APScheduler job management ────────────────────────────────────────────

    def _add_job(self, server_id, task_id, task):
        """Add (or replace) the APScheduler cron job for a task."""
        job_id   = f"task_{server_id}_{task_id}"
        cron_expr = task.get('interval', '0 3 * * *')
        try:
            self.scheduler.remove_job(job_id)
        except Exception:
            pass
        try:
            self.scheduler.add_job(
                self._execute_task, trigger=cron_trigger(cron_expr),
                id=job_id, args=[server_id, task_id]
            )
            print(f"[TaskScheduler] Added job {job_id}: {cron_expr}")
        except Exception as e:
            print(f"[TaskScheduler] Failed to add job {job_id}: {e}")

    # ── Task execution ────────────────────────────────────────────────────────

    def _execute_task(self, server_id, task_id):
        """Execute a scheduled task."""
        print(f"[TaskScheduler] Executing task {task_id} for server {server_id}")
        try:
            conn = get_db()
            row  = conn.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
            if not row:
                print(f"[TaskScheduler] Task {task_id} not found")
                return
            task = self._row_to_task_dict(row)
            if not task['enabled']:
                print(f"[TaskScheduler] Task {task_id} is disabled")
                return

            action = task.get('action', '')
            if action == 'START':
                self._execute_start(server_id, task)
            elif action == 'STOP':
                self._execute_stop(server_id, task)
            elif action == 'REBOOT':
                self._execute_reboot(server_id, task)
            elif action == 'COMMAND':
                self._execute_command(server_id, task)

            # Increment run counter
            conn.execute(
                'UPDATE tasks SET run_count=run_count+1, last_run=? WHERE id=?',
                (datetime.now().isoformat(), task_id)
            )
            conn.commit()
            row       = conn.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
            task      = self._row_to_task_dict(row)
            run_count = task['runCount']

            if task['deleteAfterExecution']:
                self.delete_task(server_id, task_id)
                print(f"[TaskScheduler] Deleted task {task_id} after execution")
            elif task['runs'] > 0 and run_count >= task['runs']:
                if task['deleteAfterRunsCount']:
                    self.delete_task(server_id, task_id)
                    print(f"[TaskScheduler] Deleted task {task_id} after {run_count} runs")
                else:
                    conn.execute('UPDATE tasks SET enabled=0 WHERE id=?', (task_id,))
                    conn.commit()
                    try:
                        self.scheduler.remove_job(f"task_{server_id}_{task_id}")
                    except Exception:
                        pass
                    print(f"[TaskScheduler] Disabled task {task_id} after {run_count} runs")

            print(f"[TaskScheduler] Task {task_id} executed successfully")
        except Exception as e:
            print(f"[TaskScheduler] Task execution failed for {task_id}: {e}")

    def _is_server_running(self, server_id):
        """Whether the panel currently holds a running process for this server."""
        instance = self.server_manager.servers.get(server_id)
        return instance is not None and instance.is_running()

    def _execute_start(self, server_id, task):
        """
        Scheduled-task handler: start the server. APScheduler job body.

        Args:
            server_id: Server to start.
            task: The task row; unused for this action, taken for the common
                handler signature.

        Returns:
            None. An already-running server is logged and skipped, and every
            exception is caught and printed — a failure must not kill the
            scheduler thread or stop later tasks firing.
        """
        try:
            if not self._is_server_running(server_id):
                started, message = self.server_manager.start_server(server_id)
                if started:
                    print(f"[TaskScheduler] Started server {server_id}")
                else:
                    print(f"[TaskScheduler] Failed to start server {server_id}: {message}")
            else:
                print(f"[TaskScheduler] Server {server_id} is already running")
        except Exception as e:
            print(f"[TaskScheduler] Failed to start server {server_id}: {e}")

    def _execute_stop(self, server_id, task):
        """
        Scheduled-task handler: stop the server. APScheduler job body.

        Args:
            server_id: Server to stop.
            task: The task row; unused, taken for the common handler signature.

        Returns:
            None. A server that is not running is logged and skipped; exceptions
            are caught and printed rather than raised.
        """
        try:
            if self._is_server_running(server_id):
                self.server_manager.stop_server(server_id)
                print(f"[TaskScheduler] Stopped server {server_id}")
            else:
                print(f"[TaskScheduler] Server {server_id} is not running")
        except Exception as e:
            print(f"[TaskScheduler] Failed to stop server {server_id}: {e}")

    def _execute_reboot(self, server_id, task):
        """
        Scheduled-task handler: restart the server. APScheduler job body.

        Args:
            server_id: Server to reboot.
            task: The task row; unused, taken for the common handler signature.

        Returns:
            None; exceptions are caught and printed.

        Side effects:
            Stops the server, waits for the process to exit plus a 3s settle,
            then starts it again. A server that was already stopped is simply
            started.
        """
        try:
            if self._is_server_running(server_id):
                print(f"[TaskScheduler] Rebooting server {server_id}...")
                self.server_manager.stop_and_wait(server_id)
                time.sleep(3)
            started, message = self.server_manager.start_server(server_id)
            if started:
                print(f"[TaskScheduler] Server {server_id} rebooted successfully")
            else:
                print(f"[TaskScheduler] Failed to restart server {server_id}: {message}")
        except Exception as e:
            print(f"[TaskScheduler] Failed to reboot server {server_id}: {e}")

    def _execute_command(self, server_id, task):
        """
        Scheduled-task handler: send a console command. APScheduler job body.

        Args:
            server_id: Server to send to.
            task: The task row; 'command' is the line written to stdin.

        Returns:
            None. An empty command, or a server that is not running, is logged
            and skipped — the command is not queued for later. Exceptions are
            caught and printed.
        """
        try:
            command = task.get('command', '')
            if command and self._is_server_running(server_id):
                self.server_manager.send_command(server_id, command)
                print(f"[TaskScheduler] Executed command '{command}' on server {server_id}")
            elif not command:
                print("[TaskScheduler] No command specified for task")
            else:
                print(f"[TaskScheduler] Server {server_id} is not running, cannot execute command")
        except Exception as e:
            print(f"[TaskScheduler] Failed to execute command on server {server_id}: {e}")

    # ── Task CRUD ─────────────────────────────────────────────────────────────

    def create_task(self, server_id, task_config):
        """Create a new scheduled task for a server."""
        task_id = str(int(datetime.now().timestamp() * 1000))
        conn = get_db()
        conn.execute(
            '''INSERT INTO tasks
               (id, server_id, name, action, interval, enabled, command, runs,
                run_count, last_run, delete_after_execution, delete_after_runs_count, created)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, ?)''',
            (task_id, server_id,
             task_config.get('name', 'Unnamed Task'),
             task_config.get('action', 'START'),
             task_config.get('interval', '0 3 * * *'),
             1 if task_config.get('enabled', True) else 0,
             task_config.get('command', ''),
             int(task_config.get('runs', 0)),
             1 if task_config.get('deleteAfterExecution', False) else 0,
             1 if task_config.get('deleteAfterRunsCount', False) else 0,
             datetime.now().isoformat())
        )
        conn.commit()

        task = self._row_to_task_dict(
            conn.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        )
        if task['enabled']:
            self._add_job(server_id, task_id, task)
        return task

    def update_task(self, server_id, task_id, task_config):
        """Update an existing task."""
        conn = get_db()
        row = conn.execute('SELECT * FROM tasks WHERE id=? AND server_id=?',
                           (task_id, server_id)).fetchone()
        if row is None:
            return None

        task = self._row_to_task_dict(row)
        conn.execute(
            '''UPDATE tasks SET name=?, action=?, interval=?, command=?, runs=?,
               enabled=?, delete_after_execution=?, delete_after_runs_count=?
               WHERE id=?''',
            (task_config.get('name',                 task['name']),
             task_config.get('action',               task['action']),
             task_config.get('interval',             task['interval']),
             task_config.get('command',              task.get('command', '')),
             int(task_config.get('runs',             task['runs'])),
             1 if task_config.get('enabled',         task['enabled']) else 0,
             1 if task_config.get('deleteAfterExecution',  task['deleteAfterExecution']) else 0,
             1 if task_config.get('deleteAfterRunsCount',  task['deleteAfterRunsCount']) else 0,
             task_id)
        )
        conn.commit()

        updated = self._row_to_task_dict(
            conn.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        )
        if updated['enabled']:
            self._add_job(server_id, task_id, updated)
        else:
            try:
                self.scheduler.remove_job(f"task_{server_id}_{task_id}")
            except Exception:
                pass
        return updated

    def delete_task(self, server_id, task_id):
        """Delete a task."""
        conn = get_db()
        result = conn.execute('DELETE FROM tasks WHERE id=? AND server_id=?',
                              (task_id, server_id))
        conn.commit()
        try:
            self.scheduler.remove_job(f"task_{server_id}_{task_id}")
        except Exception:
            pass
        return result.rowcount > 0

    def get_tasks(self, server_id):
        """Get all tasks for a server, enriched with next-run times."""
        rows = get_db().execute(
            'SELECT * FROM tasks WHERE server_id=? ORDER BY created', (server_id,)
        ).fetchall()
        result = []
        for row in rows:
            t = self._row_to_task_dict(row)
            try:
                job = self.scheduler.get_job(f"task_{server_id}_{row['id']}")
                if job and job.next_run_time:
                    t['nextRun'] = job.next_run_time.isoformat()
            except Exception:
                pass
            result.append(t)
        return result

    def get_task(self, server_id, task_id):
        """Get a specific task, enriched with next-run time."""
        row = get_db().execute(
            'SELECT * FROM tasks WHERE id=? AND server_id=?', (task_id, server_id)
        ).fetchone()
        if row is None:
            return None
        t = self._row_to_task_dict(row)
        try:
            job = self.scheduler.get_job(f"task_{server_id}_{task_id}")
            if job and job.next_run_time:
                t['nextRun'] = job.next_run_time.isoformat()
        except Exception:
            pass
        return t


# ==================== Server Message Scheduler ====================

class MessageScheduler:
    """Manages scheduled and event-triggered server messages — backed by SQLite."""

    EVENT_TRIGGERS = ['backup_start', 'backup_complete', 'server_start', 'server_stop', 'server_crash']

    def __init__(self, server_manager):
        self.server_manager = server_manager
        self.scheduler = BackgroundScheduler()
        self.scheduler.start()
        self._restore_jobs()

    @staticmethod
    def _row_to_dict(row):
        """
        Convert a scheduled_messages row to the frontend's camelCase shape,
        turning the integer flag columns into booleans. None for a missing row.
        """
        if row is None:
            return None
        return {
            'id':            row['id'],
            'serverId':      row['server_id'],
            'name':          row['name'],
            'trigger':       row['trigger'],
            'cronExpr':      row['cron_expr'],
            'msgType':       row['msg_type'],
            'target':        row['target'],
            'message':       row['message'],
            'color':         row['color'],
            'bold':          bool(row['bold']),
            'italic':        bool(row['italic']),
            'underlined':    bool(row['underlined']),
            'strikethrough': bool(row['strikethrough']),
            'obfuscated':    bool(row['obfuscated']),
            'enabled':       bool(row['enabled']),
            'runCount':      row['run_count'],
            'lastRun':       row['last_run'],
            'createdAt':     row['created'],
        }

    def _restore_jobs(self):
        """
        Re-register APScheduler jobs for every enabled cron message. Called from
        __init__, since the scheduler is in-memory and starts empty on each boot.
        """
        rows = get_db().execute(
            "SELECT * FROM scheduled_messages WHERE enabled=1 AND trigger='cron'"
        ).fetchall()
        for row in rows:
            self._add_cron_job(row['server_id'], row['id'], row['cron_expr'])

    def _add_cron_job(self, server_id, msg_id, cron_expr):
        """
        Register (or re-register) one cron-triggered message with APScheduler.

        Args:
            server_id, msg_id: Identify the message; together they form the
                APScheduler job id "msg_<server>_<msg>".
            cron_expr: Standard 5-field expression (minute hour day month
                day-of-week). Empty, malformed, or any other field count is
                ignored — no job is scheduled and the message simply never fires.

        Side effects:
            Removes any existing job with the same id first, so this doubles as
            the re-schedule path and can never leave two jobs for one message.
            Failures are printed, not raised: a bad expression must not take down
            the caller (a create/update request, or _restore_jobs at boot).
        """
        job_id = f"msg_{server_id}_{msg_id}"
        try:
            self.scheduler.remove_job(job_id)
        except Exception:
            pass
        if not cron_expr:
            return
        try:
            self.scheduler.add_job(
                self._execute_message, trigger=cron_trigger(cron_expr),
                id=job_id, args=[server_id, msg_id]
            )
        except Exception as e:
            print(f"[MessageScheduler] Failed to add cron job {job_id}: {e}")

    def _build_command(self, msg, is_bedrock):
        """
        Turn a stored message row into the console command that sends it.

        Args:
            msg: A _row_to_dict() message — msgType ('say', 'msg', 'chat',
                'title', 'subtitle', 'actionbar'), target, message, color and the
                five style flags.
            is_bedrock: Selects Bedrock's tellraw/titreaw "rawtext" form, which
                supports no colour or style flags, over Java's JSON component.

        Returns:
            The command string, or None when the target is unusable or the type
            is unrecognised — the caller sends nothing in that case.

        Side effects:
            None; pure string building. Text and target are re-sanitised here
            rather than trusted from the row, so a message stored before this
            hardening (or written through the raw API) still cannot smuggle a
            second console command past stdin.
        """
        msg_type = msg['msgType']
        # Sanitize at send time so rows created before this hardening (or via
        # the raw API) can't smuggle a second console command past stdin.
        message = _safe_console_text(msg['message'])
        target = _safe_message_target(msg['target'])
        color = msg['color'] if msg['color'] in VALID_MESSAGE_COLORS else 'white'
        if not target:
            return None
        safe = message.replace('\\', '\\\\').replace('"', '\\"')

        if msg_type == 'say':
            return f'say {message}'
        elif msg_type == 'msg':
            return f'msg {target} {message}'
        elif msg_type == 'chat':
            if is_bedrock:
                return f'tellraw {target} {{"rawtext":[{{"text":"{safe}"}}]}}'
            parts = [f'"text":"{safe}"', f'"color":"{color}"']
            if msg['bold']:
                parts.append('"bold":true')
            if msg['italic']:
                parts.append('"italic":true')
            if msg['underlined']:
                parts.append('"underlined":true')
            if msg['strikethrough']:
                parts.append('"strikethrough":true')
            if msg['obfuscated']:
                parts.append('"obfuscated":true')
            return f'tellraw {target} {{{",".join(parts)}}}'
        elif msg_type in ('title', 'subtitle', 'actionbar'):
            if is_bedrock:
                return f'titleraw {target} {msg_type} {{"rawtext":[{{"text":"{safe}"}}]}}'
            parts = [f'"text":"{safe}"', f'"color":"{color}"']
            if msg['bold']:
                parts.append('"bold":true')
            if msg['italic']:
                parts.append('"italic":true')
            return f'title {target} {msg_type} {{{",".join(parts)}}}'
        return None

    def _execute_message(self, server_id, msg_id):
        """
        Send one scheduled message now, if its server is up. Job/event body.

        Args:
            server_id: Server to send to.
            msg_id: Row to send. Re-read from the DB rather than trusted from the
                scheduler, so an edit or disable between firings takes effect.

        Returns:
            None. A disabled row, a deleted row, a stopped server or an
            unbuildable command are all silent no-ops; exceptions are caught and
            printed so one bad message never kills the scheduler thread.

        Side effects:
            Writes the command to the server's stdin, then bumps run_count and
            stamps last_run (committed). Both only happen when the command was
            actually sent.
        """
        try:
            conn = get_db()
            row = conn.execute('SELECT * FROM scheduled_messages WHERE id=?', (msg_id,)).fetchone()
            if not row or not row['enabled']:
                return
            msg = self._row_to_dict(row)
            instance = self.server_manager.servers.get(server_id)
            if not instance or not instance.is_running():
                print(f"[MessageScheduler] Server {server_id} not running, skipping message {msg_id}")
                return

            server_config = self.server_manager.get_server_config(server_id)
            is_bedrock = server_config and server_config.get('category') == 'bedrock'
            command = self._build_command(msg, is_bedrock)
            if command:
                instance.send_command(command)
                conn.execute(
                    'UPDATE scheduled_messages SET run_count=run_count+1, last_run=? WHERE id=?',
                    (datetime.now().isoformat(), msg_id)
                )
                conn.commit()
                print(f"[MessageScheduler] Sent message {msg_id} to server {server_id}: {command}")
        except Exception as e:
            print(f"[MessageScheduler] Failed to execute message {msg_id}: {e}")

    def fire_event(self, server_id, event_type):
        """Called by event hooks (backup, start, stop, crash) to fire matching messages."""
        try:
            rows = get_db().execute(
                'SELECT * FROM scheduled_messages WHERE server_id=? AND trigger=? AND enabled=1',
                (server_id, event_type)
            ).fetchall()
            for row in rows:
                self._execute_message(server_id, row['id'])
        except Exception as e:
            print(f"[MessageScheduler] Error firing event {event_type} for {server_id}: {e}")

    def create_message(self, server_id, config):
        """
        Create a scheduled message and, if it is a cron one, schedule it.

        Args:
            server_id: Server the message belongs to.
            config: 'name', 'trigger' ('cron' or an event name such as
                'backup_start'), 'cronExpr' (cron triggers only), 'msgType',
                'target', 'message', 'color', the five style flags, and 'enabled'
                (default True). Every field has a default, so a partial config is
                accepted.

        Returns:
            The created message as a dict (the _row_to_dict() shape).

        Side effects:
            Inserts the scheduled_messages row and commits. Registers an
            APScheduler job only when the message is enabled, cron-triggered and
            carries an expression; event-triggered messages are dispatched by
            fire_event() instead and are never scheduled.
        """
        msg_id = str(int(datetime.now().timestamp() * 1000))
        trigger = config.get('trigger', 'cron')
        cron_expr = config.get('cronExpr', '') if trigger == 'cron' else None
        conn = get_db()
        conn.execute(
            '''INSERT INTO scheduled_messages
               (id, server_id, name, trigger, cron_expr, msg_type, target, message,
                color, bold, italic, underlined, strikethrough, obfuscated,
                enabled, run_count, last_run, created)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?)''',
            (msg_id, server_id,
             config.get('name', 'Unnamed Message'),
             trigger,
             cron_expr,
             config.get('msgType', 'say'),
             config.get('target', '@a'),
             config.get('message', ''),
             config.get('color', 'white'),
             1 if config.get('bold') else 0,
             1 if config.get('italic') else 0,
             1 if config.get('underlined') else 0,
             1 if config.get('strikethrough') else 0,
             1 if config.get('obfuscated') else 0,
             1 if config.get('enabled', True) else 0,
             datetime.now().isoformat())
        )
        conn.commit()
        msg = self._row_to_dict(
            conn.execute('SELECT * FROM scheduled_messages WHERE id=?', (msg_id,)).fetchone()
        )
        if msg['enabled'] and trigger == 'cron' and cron_expr:
            self._add_cron_job(server_id, msg_id, cron_expr)
        return msg

    def update_message(self, server_id, msg_id, config):
        """
        Update a scheduled message and re-sync its APScheduler job.

        Args:
            server_id: Owning server — part of the lookup, so a message cannot be
                edited through another server's route.
            msg_id: Message to update.
            config: Partial; any field left out keeps its current value.

        Returns:
            The updated message dict, or None if no such message exists for that
            server.

        Side effects:
            Updates the row and commits, then always removes the existing
            APScheduler job and re-adds it only if the message is still enabled,
            cron-triggered and has an expression — so disabling a message, or
            switching it to an event trigger, actually stops it firing.
        """
        conn = get_db()
        row = conn.execute(
            'SELECT * FROM scheduled_messages WHERE id=? AND server_id=?',
            (msg_id, server_id)
        ).fetchone()
        if row is None:
            return None
        old = self._row_to_dict(row)
        trigger = config.get('trigger', old['trigger'])
        cron_expr = config.get('cronExpr', old['cronExpr']) if trigger == 'cron' else None
        conn.execute(
            '''UPDATE scheduled_messages SET name=?, trigger=?, cron_expr=?, msg_type=?,
               target=?, message=?, color=?, bold=?, italic=?, underlined=?,
               strikethrough=?, obfuscated=?, enabled=?
               WHERE id=?''',
            (config.get('name', old['name']),
             trigger,
             cron_expr,
             config.get('msgType', old['msgType']),
             config.get('target', old['target']),
             config.get('message', old['message']),
             config.get('color', old['color']),
             1 if config.get('bold', old['bold']) else 0,
             1 if config.get('italic', old['italic']) else 0,
             1 if config.get('underlined', old['underlined']) else 0,
             1 if config.get('strikethrough', old['strikethrough']) else 0,
             1 if config.get('obfuscated', old['obfuscated']) else 0,
             1 if config.get('enabled', old['enabled']) else 0,
             msg_id)
        )
        conn.commit()
        updated = self._row_to_dict(
            conn.execute('SELECT * FROM scheduled_messages WHERE id=?', (msg_id,)).fetchone()
        )
        job_id = f"msg_{server_id}_{msg_id}"
        try:
            self.scheduler.remove_job(job_id)
        except Exception:
            pass
        if updated['enabled'] and trigger == 'cron' and cron_expr:
            self._add_cron_job(server_id, msg_id, cron_expr)
        return updated

    def delete_message(self, server_id, msg_id):
        """
        Delete a scheduled message and unschedule it.

        Args:
            server_id: Owning server — part of the WHERE clause, so a message
                cannot be deleted through another server's route.
            msg_id: Message to delete.

        Returns:
            True if a row was deleted, False if nothing matched.

        Side effects:
            Deletes the row, commits, and removes the APScheduler job if one
            exists (harmless when it does not).
        """
        conn = get_db()
        result = conn.execute(
            'DELETE FROM scheduled_messages WHERE id=? AND server_id=?',
            (msg_id, server_id)
        )
        conn.commit()
        try:
            self.scheduler.remove_job(f"msg_{server_id}_{msg_id}")
        except Exception:
            pass
        return result.rowcount > 0

    def get_messages(self, server_id):
        """
        List a server's scheduled messages, oldest first.

        Args:
            server_id: Server to list for.

        Returns:
            List of message dicts. Cron messages additionally carry 'nextRun'
            (ISO timestamp) when APScheduler holds a live job for them — absent
            if the message is disabled or its expression failed to parse, which
            is what makes a silently-not-running message visible in the UI.
        """
        rows = get_db().execute(
            'SELECT * FROM scheduled_messages WHERE server_id=? ORDER BY created',
            (server_id,)
        ).fetchall()
        result = []
        for row in rows:
            m = self._row_to_dict(row)
            if m['trigger'] == 'cron':
                try:
                    job = self.scheduler.get_job(f"msg_{server_id}_{row['id']}")
                    if job and job.next_run_time:
                        m['nextRun'] = job.next_run_time.isoformat()
                except Exception:
                    pass
            result.append(m)
        return result

    def test_message(self, server_id, config):
        """Send a message immediately without saving it."""
        instance = self.server_manager.servers.get(server_id)
        if not instance or not instance.is_running():
            return False, "Server is not running"
        server_config = self.server_manager.get_server_config(server_id)
        is_bedrock = server_config and server_config.get('category') == 'bedrock'
        command = self._build_command(config, is_bedrock)
        if not command:
            return False, "Invalid message type or target"
        instance.send_command(command)
        return True, command


# ==================== Permission Groups ====================

class GroupManager:
    """Manages permission groups backed by SQLite with in-memory cache."""

    # The catalog is the source of truth for the group editor's checkboxes, so it
    # must only list permissions that are actually enforced somewhere in code
    # (issues #71/#79) — a checkbox for an unchecked permission is a lie about
    # what the panel restricts. Anything added here needs a matching guard.
    ALL_PERMISSIONS = [
        # Panel
        'panel.users.view', 'panel.users.manage',
        'panel.groups.view', 'panel.groups.manage',
        'panel.approvals.manage',
        'panel.settings.view', 'panel.settings.manage',
        'panel.jars.manage', 'panel.tools.manage',
        'panel.stats.view', 'panel.panel.backup',
        # Server
        'servers.create', 'servers.access.all',
    ]

    PERMISSION_CATEGORIES = {
        'Panel': [
            'panel.users.view', 'panel.users.manage',
            'panel.groups.view', 'panel.groups.manage',
            'panel.approvals.manage',
            'panel.settings.view', 'panel.settings.manage',
            'panel.jars.manage', 'panel.tools.manage',
            'panel.stats.view', 'panel.panel.backup',
        ],
        'Server': [
            'servers.create', 'servers.access.all',
        ],
    }

    PERMISSION_LABELS = {
        'panel.users.view': 'View Users',
        'panel.users.manage': 'Manage Users',
        'panel.groups.view': 'View Groups',
        'panel.groups.manage': 'Manage Groups',
        'panel.approvals.manage': 'Manage Approvals',
        'panel.settings.view': 'View Settings',
        'panel.settings.manage': 'Manage Settings',
        'panel.jars.manage': 'Manage Server JARs',
        'panel.tools.manage': 'Manage Tools',
        'panel.stats.view': 'View System Stats',
        'panel.panel.backup': 'Panel Backup/Restore',
        'servers.create': 'Create Servers',
        'servers.access.all': 'Access All Servers',
    }

    def __init__(self):
        self._cache = None
        self._lock = threading.Lock()

    def _ensure_cache(self):
        if self._cache is None:
            self._load_cache()

    def _load_cache(self):
        try:
            conn = get_db()
            rows = conn.execute('SELECT * FROM groups').fetchall()
            self._cache = {r['id']: self._row_to_dict(r) for r in rows}
        except Exception:
            self._cache = {}

    def _invalidate(self):
        with self._lock:
            self._load_cache()

    def prune_stale_permissions(self):
        """Drop stored permission strings that are no longer in the catalog.

        Groups seeded or saved before #71/#79 still carry the removed granular
        `servers.*` strings. Nothing enforces them, and update_group() already
        filters them out on the next save — this just stops them from lingering
        in the DB and in the /api/auth/me payload. Wildcards are kept, matching
        create_group()/update_group() validation. Called once after init_db(),
        which seeds the built-in groups."""
        try:
            conn = get_db()
            rows = conn.execute('SELECT id, permissions FROM groups').fetchall()
        except Exception:
            return
        changed = False
        for r in rows:
            try:
                perms = json.loads(r['permissions'] or '[]')
            except Exception:
                continue
            kept = [p for p in perms
                    if p in self.ALL_PERMISSIONS or p.endswith('.*') or p == '*']
            if len(kept) != len(perms):
                conn.execute('UPDATE groups SET permissions=? WHERE id=?',
                             (json.dumps(kept), r['id']))
                changed = True
        if changed:
            conn.commit()
            self._invalidate()

    @staticmethod
    def _row_to_dict(row):
        """
        Convert a groups row to the frontend's camelCase shape, JSON-decoding the
        permissions list (a corrupt blob becomes []). None for a missing row.
        """
        if row is None:
            return None
        perms = []
        try:
            perms = json.loads(row['permissions'] or '[]')
        except Exception:
            pass
        return {
            'id': row['id'],
            'name': row['name'],
            'permissions': perms,
            'isDefault': bool(row['is_default']),
            'isBuiltin': bool(row['is_builtin']),
            'priority': row['priority'],
            'created': row['created'],
        }

    # ── Permission checking ──────────────────────────────────────────────────

    def has_permission(self, group_id, permission):
        """
        Test whether a group holds a permission. The core RBAC check.

        Args:
            group_id: Group to test. A falsy id or an unknown group is False —
                never an error, so a user with no group simply has no rights.
            permission: Dotted permission string, e.g. 'panel.jars.manage'.

        Returns:
            True if the group holds '*' (admin), the exact permission, or any
            prefix wildcard covering it ('panel.*', 'panel.jars.*', …).

        Side effects:
            None beyond populating the in-memory group cache on first use. Reads
            that cache, not the DB — every mutating method calls _invalidate(),
            which is what keeps the two in step.
        """
        self._ensure_cache()
        if not group_id:
            return False
        group = self._cache.get(group_id)
        if not group:
            return False
        perms = group.get('permissions', [])
        if '*' in perms:
            return True
        if permission in perms:
            return True
        parts = permission.split('.')
        for i in range(1, len(parts)):
            wildcard = '.'.join(parts[:i]) + '.*'
            if wildcard in perms:
                return True
        return False

    def is_admin_group(self, group_id):
        """
        Whether a group is an admin group — i.e. holds the '*' wildcard.

        Args:
            group_id: Group to test; falsy or unknown is False.

        Returns:
            bool. This is the check behind @admin_required.
        """
        self._ensure_cache()
        if not group_id:
            return False
        group = self._cache.get(group_id)
        return group is not None and '*' in group.get('permissions', [])

    def get_permissions_for_group(self, group_id):
        """
        Expand a group's stored permissions into the concrete list it grants.

        Args:
            group_id: Group to resolve; an unknown group yields [].

        Returns:
            A list of real permission strings from ALL_PERMISSIONS — every
            wildcard resolved, so the UI can tick individual checkboxes rather
            than render '*' or 'panel.*'. An admin group returns everything.
            Wildcards for permissions that no longer exist simply drop out.
        """
        self._ensure_cache()
        group = self._cache.get(group_id)
        if not group:
            return []
        perms = group.get('permissions', [])
        if '*' in perms:
            return list(self.ALL_PERMISSIONS)
        resolved = []
        for p in self.ALL_PERMISSIONS:
            if p in perms:
                resolved.append(p)
                continue
            parts = p.split('.')
            for i in range(1, len(parts)):
                wildcard = '.'.join(parts[:i]) + '.*'
                if wildcard in perms:
                    resolved.append(p)
                    break
        return resolved

    # ── CRUD ─────────────────────────────────────────────────────────────────

    def get_group(self, group_id):
        """Fetch one group as a dict from the cache, or None if unknown."""
        self._ensure_cache()
        return self._cache.get(group_id)

    def get_all_groups(self):
        """All groups as dicts, highest priority first (the UI's display order)."""
        self._ensure_cache()
        # A non-integer priority (a row written before the route validated it,
        # issue #96) sorts as 0 instead of raising for every caller.
        return sorted(self._cache.values(),
                      key=lambda g: -(g['priority'] if isinstance(g['priority'], int) else 0))

    def create_group(self, name, permissions, is_default=False):
        """
        Create a custom (non-builtin) group.

        Args:
            name: Display name. Not checked for uniqueness here — update_group()
                is what enforces that.
            permissions: Permission strings. Anything not in ALL_PERMISSIONS, not
                a '.*' wildcard and not '*' is silently dropped, so a stale
                client cannot store a permission the app no longer knows.
            is_default: Make this the group new users land in.

        Returns:
            The new group id.

        Side effects:
            Inserts the row with is_builtin=0 and priority=0, clears is_default
            on every other group when is_default is set (it is exclusive),
            commits, and invalidates the permission cache.
        """
        conn = get_db()
        group_id = str(uuid.uuid4())[:8]
        valid_perms = [p for p in permissions if p in self.ALL_PERMISSIONS or p.endswith('.*') or p == '*']
        conn.execute(
            '''INSERT INTO groups (id, name, permissions, is_default, is_builtin, priority, created)
               VALUES (?, ?, ?, ?, 0, 0, ?)''',
            (group_id, name, json.dumps(valid_perms), 1 if is_default else 0,
             datetime.now().isoformat())
        )
        if is_default:
            conn.execute('UPDATE groups SET is_default=0 WHERE id != ?', (group_id,))
        conn.commit()
        self._invalidate()
        return group_id

    def update_group(self, group_id, name=None, permissions=None, is_default=None, priority=None):
        """
        Update a group's name, permissions, default flag and/or priority.

        Args:
            group_id: Group to update.
            name: New display name. Rejected for built-in groups and for a name
                another group already uses (case-insensitive).
            permissions: Replacement list — not merged. Entries outside
                ALL_PERMISSIONS that are not wildcards are dropped. 'builtin-admin'
                always keeps '*' whatever is passed, so the admin group cannot be
                demoted into a locked-out panel.
            is_default: Only True does anything; a group is un-defaulted by making
                another one default, since exactly one must hold the flag.
            priority: Sort order used when listing groups.

        Returns:
            (True, message) on success, (False, reason) if the group is unknown or
            a rule above rejected the change. Each field is applied independently,
            so an early rejection can leave earlier fields already written.

        Side effects:
            Writes the row, commits, and invalidates the permission cache — which
            is what makes a permission change take effect on the next request
            rather than at the next restart.
        """
        group = self.get_group(group_id)
        if not group:
            return False, 'Group not found'
        conn = get_db()
        if name is not None:
            if group['isBuiltin']:
                return False, 'Cannot rename built-in groups'
            existing = conn.execute(
                'SELECT id FROM groups WHERE name=? COLLATE NOCASE AND id != ?',
                (name, group_id)).fetchone()
            if existing:
                return False, 'A group with that name already exists'
            conn.execute('UPDATE groups SET name=? WHERE id=?', (name, group_id))
        if permissions is not None:
            if group_id == 'builtin-admin':
                permissions = list(set(permissions) | {'*'})
            valid_perms = [p for p in permissions if p in self.ALL_PERMISSIONS or p.endswith('.*') or p == '*']
            if '*' not in valid_perms and self._leaves_no_admin(group_id):
                conn.rollback()
                return False, 'This would leave the panel without an administrator'
            conn.execute('UPDATE groups SET permissions=? WHERE id=?',
                         (json.dumps(valid_perms), group_id))
        if is_default is not None and is_default:
            conn.execute('UPDATE groups SET is_default=0')
            conn.execute('UPDATE groups SET is_default=1 WHERE id=?', (group_id,))
        if priority is not None:
            conn.execute('UPDATE groups SET priority=? WHERE id=?', (priority, group_id))
        conn.commit()
        self._invalidate()
        return True, 'Group updated'

    def delete_group(self, group_id):
        """
        Delete a custom group and re-home its members.

        Args:
            group_id: Group to delete.

        Returns:
            (True, message), or (False, reason) for an unknown group, a built-in
            group, or the current default group — refusing the last two is what
            guarantees every user always has a group to fall back to.

        Side effects:
            Moves every user in the group to the default group *before* deleting
            it, commits, and invalidates the permission cache. Users keep their
            accounts but silently lose whatever the old group granted.
        """
        group = self.get_group(group_id)
        if not group:
            return False, 'Group not found'
        if group['isBuiltin']:
            return False, 'Cannot delete built-in groups'
        conn = get_db()
        default_id = self.get_default_group_id()
        if default_id == group_id:
            return False, 'Cannot delete the default group'
        if self._leaves_no_admin(group_id):
            return False, 'This would leave the panel without an administrator'
        conn.execute('UPDATE users SET group_id=? WHERE group_id=?',
                     (default_id, group_id))
        conn.execute('DELETE FROM groups WHERE id=?', (group_id,))
        conn.commit()
        self._invalidate()
        return True, 'Group deleted'

    def get_default_group_id(self):
        """
        Id of the group new users are placed in, falling back to 'builtin-user'
        when no group carries the flag.
        """
        self._ensure_cache()
        for gid, g in self._cache.items():
            if g.get('isDefault'):
                return gid
        return 'builtin-user'

    def get_admin_group_ids(self):
        """Ids of every group holding '*': the built-in one and any an
        administrator made."""
        self._ensure_cache()
        return [gid for gid in self._cache if self.is_admin_group(gid)]

    def _leaves_no_admin(self, group_id):
        """True if this admin group's members are the only usable admins, so
        that demoting or deleting it would lock everyone out."""
        others = [gid for gid in self.get_admin_group_ids() if gid != group_id]
        marks = ','.join('?' * len(others))
        return self.is_admin_group(group_id) and not get_db().execute(
            f'SELECT 1 FROM users WHERE group_id IN ({marks}) AND account_disabled=0 '
            'AND approved=1 AND is_anti_lockout=0', others).fetchone()

    def get_admin_group_id(self):
        """Id of the built-in admin group. Fixed, not looked up."""
        return 'builtin-admin'

    def set_default_group(self, group_id):
        """
        Make one group the default for new users.

        Args:
            group_id: Group to promote; unknown ids return False and change
                nothing.

        Returns:
            True if the flag moved.

        Side effects:
            Clears is_default everywhere, then sets it on this group (the flag is
            exclusive), commits, and invalidates the cache.
        """
        self._ensure_cache()
        if group_id not in self._cache:
            return False
        conn = get_db()
        conn.execute('UPDATE groups SET is_default=0')
        conn.execute('UPDATE groups SET is_default=1 WHERE id=?', (group_id,))
        conn.commit()
        self._invalidate()
        return True

    def get_user_count(self, group_id):
        """Number of users currently in a group. Used to warn before deleting one."""
        conn = get_db()
        row = conn.execute('SELECT COUNT(*) AS cnt FROM users WHERE group_id=?',
                           (group_id,)).fetchone()
        return row['cnt'] if row else 0

    # ── Server group access (sharing) ────────────────────────────────────────

    def get_server_groups(self, server_id):
        """
        Groups a server is shared with, as dicts. Rows referring to a since-
        deleted group are skipped rather than raising.
        """
        self._ensure_cache()
        conn = get_db()
        rows = conn.execute(
            'SELECT group_id FROM server_group_access WHERE server_id=?',
            (server_id,)).fetchall()
        return [self._cache[r['group_id']] for r in rows
                if r['group_id'] in self._cache]

    def get_server_group_ids(self, server_id):
        """
        Ids of the groups a server is shared with. The id-only counterpart of
        get_server_groups(), and one of the three things can_access_server()
        checks.
        """
        conn = get_db()
        rows = conn.execute(
            'SELECT group_id FROM server_group_access WHERE server_id=?',
            (server_id,)).fetchall()
        return [r['group_id'] for r in rows]

    def set_server_groups(self, server_id, group_ids):
        """
        Replace the set of groups a server is shared with.

        Args:
            server_id: Server whose sharing is being set.
            group_ids: The complete new set — not merged. Unknown ids are
                skipped, so a stale client cannot create a dangling grant.

        Side effects:
            Deletes every existing server_group_access row for the server before
            inserting the new ones, then commits. Passing an empty list is how
            sharing is turned off, and it revokes access for anyone who reached
            the server only through a group.
        """
        self._ensure_cache()
        conn = get_db()
        conn.execute('DELETE FROM server_group_access WHERE server_id=?',
                     (server_id,))
        for gid in group_ids:
            if gid in self._cache:
                conn.execute(
                    'INSERT OR IGNORE INTO server_group_access (server_id, group_id) VALUES (?, ?)',
                    (server_id, gid))
        conn.commit()


group_manager = GroupManager()


# ==================== User Management & RBAC ====================

class UserManager:
    """Manages users, authentication, and role-based access control — backed by SQLite."""

    # The permanent hidden anti-lockout admin. Exactly one row carries
    # is_anti_lockout=1. It normally stays disabled and hidden from the user list;
    # it is activated (enabled + a fresh password logged to the server log) only
    # when no real admin can log in. Its identifying fields are fixed and cannot
    # be edited or deleted through the UI/API.
    ANTI_LOCKOUT_USERNAME = 'admin'
    ANTI_LOCKOUT_NAME = 'Admin'
    ANTI_LOCKOUT_EMAIL = 'Admin@local'

    # An account auto-disabled by failed logins unlocks itself this many seconds
    # after disabled_at; a disabled account with no disabled_at stays locked.
    LOCKOUT_DURATION_SECONDS = 1800

    # Password policy. _validate_password() is the single enforcement point — every
    # path that sets a password goes through it (register, create_user,
    # create_first_admin, change_password, reset_password, and the admin
    # reset-password route). Mirrored client-side by validatePassword() in
    # public/utils.js; that copy is a courtesy so the user is told before the round
    # trip, this one is the authority. Keep the two minimums in step.
    PASSWORD_MIN_LENGTH = 12

    _DEFAULT_NOTIF_PREFS = {
        'backupComplete': False,
        'backupFailure': False,
        'serverStart': False,
        'serverStop': False,
        'playerJoin': False,
        'playerLeave': False,
        'criticalAlerts': False,
    }

    def __init__(self):
        self._totp_lock = threading.Lock()
        self._last_totp_step = {}   # user_id -> last accepted TOTP time step
        self._ensure_anti_lockout_admin_exists()

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _validate_username(self, username):
        """Check a username against the account-name rules.

        Returns an error message, or None when the username is acceptable.
        """
        if len(username) < 3 or len(username) > 32:
            return "Username must be 3-32 characters"
        if not username.replace('_', '').replace('-', '').isalnum():
            return "Username can only contain letters, numbers, underscores, and hyphens"
        if username.lower() == self.ANTI_LOCKOUT_USERNAME:
            return "That username is reserved"
        return None

    @classmethod
    def _validate_password(cls, password, label="Password"):
        """Check a password against PASSWORD_MIN_LENGTH + complexity.

        Returns an error message, or None when the password is acceptable. Every
        path that sets a password goes through here so the policy cannot drift
        between them (it did: create_user once accepted 6 characters with no
        complexity while the other three required 12 — see issue #91).
        """
        password = password or ''
        if len(password) < cls.PASSWORD_MIN_LENGTH:
            return f"{label} must be at least {cls.PASSWORD_MIN_LENGTH} characters"
        if not any(c.isupper() for c in password):
            return "Password must contain at least one uppercase letter"
        if not any(c.islower() for c in password):
            return "Password must contain at least one lowercase letter"
        if not any(c.isdigit() for c in password):
            return "Password must contain at least one number"
        return None

    @staticmethod
    def _row_to_dict(row):
        """Convert a sqlite3.Row to the camelCase user dict expected by the rest of the app."""
        if row is None:
            return None
        prefs = {}
        try:
            prefs = json.loads(row['notification_prefs'] or '{}')
        except Exception:
            pass
        gid = row['group_id']
        group = group_manager.get_group(gid) if gid else None
        return {
            'username':             row['username'],
            'password':             row['password'],
            'groupId':              gid,
            'groupName':            group['name'] if group else None,
            'name':                 row['name'],
            'email':                row['email'],
            'mfaEnabled':           bool(row['mfa_enabled']),
            'mfaSecret':            row['mfa_secret'],
            'mfaRecoveryCode':      row['mfa_recovery_code'],
            'approved':             bool(row['approved']),
            'created':              row['created'],
            'lastLogin':            row['last_login'],
            'failedLoginAttempts':  row['failed_login_attempts'],
            'accountDisabled':      bool(row['account_disabled']),
            'disabledAt':           row['disabled_at'],
            'isAntiLockout':        bool(row['is_anti_lockout']),
            'sessionVersion':       (row['session_version'] or 0) if 'session_version' in row.keys() else 0,
            'notificationPrefs':    prefs,
        }

    @classmethod
    def _is_locked(cls, row):
        """True if the account is currently unable to log in.

        A failed-login lockout carries a disabled_at timestamp and expires on its
        own after LOCKOUT_DURATION_SECONDS, so a stale account_disabled flag past
        that window is not reported as locked."""
        if not row['account_disabled']:
            return False
        disabled_at = row['disabled_at']
        if not disabled_at:
            return True
        try:
            elapsed = (datetime.now() - datetime.fromisoformat(disabled_at)).total_seconds()
        except (TypeError, ValueError):
            return True
        return elapsed < cls.LOCKOUT_DURATION_SECONDS

    def _ensure_anti_lockout_admin_exists(self):
        """Ensure the permanent hidden anti-lockout 'admin' account exists.

        Created once (disabled, hidden) with a random placeholder password that is
        never revealed. A real, logged password is only set when the account is
        activated by _activate_anti_lockout_admin(). This replaces the old
        auto-created default admin: a clean install has no usable admin and is
        steered to the first-run setup flow instead.
        """
        conn = get_db()
        row = conn.execute('SELECT id FROM users WHERE is_anti_lockout=1').fetchone()
        if row:
            return
        # Don't collide with a pre-existing real account named 'admin' (legacy DBs).
        existing = conn.execute(
            'SELECT id FROM users WHERE username=? COLLATE NOCASE',
            (self.ANTI_LOCKOUT_USERNAME,)
        ).fetchone()
        if existing:
            return
        user_id = str(uuid.uuid4())[:8]
        placeholder = secrets.token_urlsafe(24)  # never logged; account starts disabled
        conn.execute(
            '''INSERT INTO users
               (id, username, password, group_id, name, email, mfa_enabled, approved, created,
                failed_login_attempts, account_disabled, disabled_at, is_anti_lockout, notification_prefs)
               VALUES (?, ?, ?, ?, ?, ?, 0, 1, ?, 0, 1, NULL, 1, '{}')''',
            (user_id, self.ANTI_LOCKOUT_USERNAME, generate_password_hash(placeholder),
             group_manager.get_admin_group_id(),
             self.ANTI_LOCKOUT_NAME, self.ANTI_LOCKOUT_EMAIL, datetime.now().isoformat())
        )
        conn.commit()

    def needs_setup(self):
        """True on a clean install: no real (non-anti-lockout) admin has ever been
        created. Used to gate the first-run setup flow, which is open to anyone
        who can reach the panel — so once an admin has existed it stays False,
        even if every admin is later disabled or deleted. Those cases use the
        hidden admin for recovery."""
        if self._count_real_admins() > 0:
            self._mark_setup_complete()
            return False
        return not self._setup_was_completed()

    def _setup_was_completed(self):
        return get_db().execute(
            "SELECT 1 FROM db_meta WHERE key='setup_completed'").fetchone() is not None

    def _mark_setup_complete(self):
        if not self._setup_was_completed():
            conn = get_db()
            conn.execute("INSERT OR REPLACE INTO db_meta (key, value) VALUES ('setup_completed', '1')")
            conn.commit()

    def _count_real_admins(self, usable_only=False):
        """Count members of any admin group other than the hidden anti-lockout
        account, in any state or only those able to log in."""
        groups = group_manager.get_admin_group_ids()
        marks = ','.join('?' * len(groups))
        usable = ' AND account_disabled=0 AND approved=1' if usable_only else ''
        return get_db().execute(
            f'SELECT COUNT(*) FROM users WHERE group_id IN ({marks}) AND is_anti_lockout=0{usable}',
            groups).fetchone()[0]

    def _get_anti_lockout_id(self):
        row = get_db().execute('SELECT id FROM users WHERE is_anti_lockout=1').fetchone()
        return row['id'] if row else None

    def _is_anti_lockout(self, user_id):
        """True if the given user id is the permanent hidden anti-lockout account."""
        row = get_db().execute(
            'SELECT is_anti_lockout FROM users WHERE id=?', (user_id,)
        ).fetchone()
        return bool(row and row['is_anti_lockout'])

    # ── Authentication ────────────────────────────────────────────────────────

    def authenticate(self, username, password):
        """
        Check credentials and maintain the failed-attempt lockout.

        Args:
            username: Matched case-insensitively (COLLATE NOCASE).
            password: Plaintext, compared against the stored hash.

        Returns:
            (user_id, user_dict) on success. Otherwise (None, message) with a
            message safe to show the user: bad credentials (identical for an
            unknown username and a wrong password, so the response does not
            reveal which accounts exist), a temporary lockout, an
            administratively disabled account, or "Account pending approval".
            MFA is not considered here — the caller decides that from the
            returned user_dict.

        Side effects:
            Every branch writes to the users row and commits. Success resets
            failed_login_attempts and stamps last_login. A failure increments
            failed_login_attempts and, at 5, sets account_disabled with a
            disabled_at timestamp; that lockout auto-expires after
            LOCKOUT_DURATION_SECONDS, cleared lazily on the next attempt
            rather than by any scheduled job. Locking an account also runs
            _check_anti_lockout(), which is what guarantees a recovery admin
            still exists when every real admin has locked themselves out.
        """
        conn = get_db()
        row = conn.execute(
            'SELECT * FROM users WHERE username=? COLLATE NOCASE', (username,)
        ).fetchone()

        if row is None:
            return None, "Invalid username or password"

        user_id = row['id']

        if row['account_disabled']:
            # Auto-expire lockout after 30 minutes
            disabled_at = row['disabled_at']
            if disabled_at:
                locked_dt = datetime.fromisoformat(disabled_at)
                elapsed = (datetime.now() - locked_dt).total_seconds()
                if elapsed >= self.LOCKOUT_DURATION_SECONDS:
                    conn.execute(
                        'UPDATE users SET account_disabled=0, failed_login_attempts=0, disabled_at=NULL WHERE id=?',
                        (user_id,)
                    )
                    conn.commit()
                    # Fall through to password check below
                else:
                    return None, "Account temporarily locked due to too many failed attempts. Try again later."
            else:
                return None, "Account has been disabled. Please contact an administrator."

        if check_password_hash(row['password'], password):
            if not row['approved'] and not group_manager.is_admin_group(row['group_id']):
                return None, "Account pending approval"

            # With MFA enrolled the password is only half the login, so the
            # failure counter is not cleared here — record_mfa_success() does
            # that. Clearing it now would let someone who knows the password
            # reset the count before every batch of code guesses (issue #105).
            if row['mfa_enabled']:
                conn.execute('UPDATE users SET last_login=? WHERE id=?',
                             (datetime.now().isoformat(), user_id))
            else:
                conn.execute(
                    'UPDATE users SET failed_login_attempts=0, last_login=? WHERE id=?',
                    (datetime.now().isoformat(), user_id)
                )
            conn.commit()
            return user_id, self._row_to_dict(row)
        else:
            new_attempts = row['failed_login_attempts'] + 1
            if new_attempts >= 5:
                conn.execute(
                    'UPDATE users SET failed_login_attempts=?, account_disabled=1, disabled_at=? WHERE id=?',
                    (new_attempts, datetime.now().isoformat(), user_id)
                )
                conn.commit()
                self._check_anti_lockout()
                return None, "Account temporarily locked due to too many failed attempts. Try again later."

            conn.execute(
                'UPDATE users SET failed_login_attempts=? WHERE id=?',
                (new_attempts, user_id)
            )
            conn.commit()
            return None, "Invalid username or password"

    # ── Registration / Creation ───────────────────────────────────────────────

    def register(self, username, password):
        """Register a new user (pending approval)."""
        error = self._validate_username(username) or self._validate_password(password)
        if error:
            return None, error

        reg_policy = settings_manager.get_policy('registration')
        require_approval = reg_policy == 'require_approval'
        user_id = str(uuid.uuid4())[:8]
        default_prefs = json.dumps({k: False for k in self._DEFAULT_NOTIF_PREFS})

        conn = get_db()
        try:
            conn.execute(
                '''INSERT INTO users
                   (id, username, password, group_id, name, email, approved, created,
                    failed_login_attempts, account_disabled, is_anti_lockout, notification_prefs)
                   VALUES (?, ?, ?, ?, '', '', ?, ?, 0, 0, 0, ?)''',
                (user_id, username, generate_password_hash(password),
                 group_manager.get_default_group_id(),
                 0 if require_approval else 1,
                 datetime.now().isoformat(), default_prefs)
            )
            conn.commit()
        except Exception as e:
            if 'UNIQUE' in str(e).upper():
                return None, "Username already exists"
            raise

        if reg_policy == 'notify':
            notification_manager.notify_admins(
                'action_notify', 'New user registered',
                f'{username} has registered an account.',
                ref_type='user', ref_id=user_id)
        elif require_approval:
            notification_manager.notify_admins(
                'approval_request', 'User registration — approval needed',
                f'{username} has registered and is awaiting approval.',
                link='/settings.html#approvals',
                ref_type='user', ref_id=user_id)

        if require_approval:
            return user_id, "Registration successful. Please wait for admin approval."
        return user_id, "Registration successful. You can now log in."

    def create_user(self, username, password, group_id=None, email=''):
        """Create a user directly (admin function, auto-approved)."""
        error = self._validate_username(username) or self._validate_password(password)
        if error:
            return None, error
        if group_id is None:
            group_id = group_manager.get_default_group_id()
        if not group_manager.get_group(group_id):
            return None, "Invalid group"

        user_id = str(uuid.uuid4())[:8]
        default_prefs = json.dumps({k: False for k in self._DEFAULT_NOTIF_PREFS})

        conn = get_db()
        try:
            conn.execute(
                '''INSERT INTO users
                   (id, username, password, group_id, name, email, approved, created,
                    failed_login_attempts, account_disabled, is_anti_lockout, notification_prefs)
                   VALUES (?, ?, ?, ?, '', ?, 1, ?, 0, 0, 0, ?)''',
                (user_id, username, generate_password_hash(password), group_id, email,
                 datetime.now().isoformat(), default_prefs)
            )
            conn.commit()
        except Exception as e:
            if 'UNIQUE' in str(e).upper():
                return None, "Username already exists"
            raise

        if group_manager.is_admin_group(group_id):
            self._deactivate_anti_lockout_admin()

        return user_id, "User created successfully"

    def create_first_admin(self, username, password, name='', email=''):
        """Create the first real admin during first-run setup. Only allowed on a
        clean install (no real admin yet); enforced here as defence in depth in
        addition to the route guard."""
        if not self.needs_setup():
            return None, "Setup has already been completed"
        username = (username or '').strip()
        error = self._validate_username(username) or self._validate_password(password)
        if error:
            return None, error

        user_id = str(uuid.uuid4())[:8]
        default_prefs = json.dumps({k: False for k in self._DEFAULT_NOTIF_PREFS})
        conn = get_db()
        try:
            conn.execute(
                '''INSERT INTO users
                   (id, username, password, group_id, name, email, approved, created,
                    failed_login_attempts, account_disabled, is_anti_lockout, notification_prefs)
                   VALUES (?, ?, ?, ?, ?, ?, 1, ?, 0, 0, 0, ?)''',
                (user_id, username, generate_password_hash(password),
                 group_manager.get_admin_group_id(),
                 (name or '').strip(), (email or '').strip(),
                 datetime.now().isoformat(), default_prefs)
            )
            conn.commit()
        except Exception as e:
            if 'UNIQUE' in str(e).upper():
                return None, "Username already exists"
            raise

        # A real admin now exists; make sure the hidden admin is disabled/hidden.
        self._deactivate_anti_lockout_admin()
        return user_id, "Admin account created"

    # ── Lookups ───────────────────────────────────────────────────────────────

    def get_user(self, user_id):
        """Get full user dict by ID (includes password hash — internal use)."""
        row = get_db().execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
        return self._row_to_dict(row)

    def get_user_by_id(self, user_id):
        """Get safe user dict by ID (for admin panel — no password)."""
        row = get_db().execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
        if row is None:
            return None
        gid = row['group_id']
        group = group_manager.get_group(gid) if gid else None
        return {
            'id':        row['id'],
            'username':  row['username'],
            'name':      row['name'],
            'email':     row['email'],
            'groupId':   gid,
            'groupName': group['name'] if group else None,
            'mfaEnabled': bool(row['mfa_enabled']),
            'approved':  bool(row['approved']),
            'created':   row['created'],
            'lastLogin': row['last_login'],
            'accountDisabled': bool(row['account_disabled']),
            'disabledAt': row['disabled_at'],
            'locked':    self._is_locked(row),
        }

    def get_all_users(self, include_anti_lockout=False):
        """Get all users as safe dicts (for admin panel).

        The permanent hidden anti-lockout account is excluded unless
        include_anti_lockout is True (only when the requester IS that account)."""
        if include_anti_lockout:
            rows = get_db().execute('SELECT * FROM users ORDER BY created').fetchall()
        else:
            rows = get_db().execute(
                'SELECT * FROM users WHERE is_anti_lockout=0 ORDER BY created'
            ).fetchall()
        result = []
        for r in rows:
            gid = r['group_id']
            group = group_manager.get_group(gid) if gid else None
            result.append({
                'id':        r['id'],
                'username':  r['username'],
                'name':      r['name'],
                'email':     r['email'],
                'groupId':   gid,
                'groupName': group['name'] if group else None,
                'mfaEnabled': bool(r['mfa_enabled']),
                'approved':  bool(r['approved']),
                'created':   r['created'],
                'lastLogin': r['last_login'],
                'accountDisabled': bool(r['account_disabled']),
                'disabledAt': r['disabled_at'],
                'locked':    self._is_locked(r),
                'isAntiLockout': bool(r['is_anti_lockout']),
            })
        return result

    # ── Approval & role ───────────────────────────────────────────────────────

    def approve_user(self, user_id):
        """Approve a pending user."""
        conn = get_db()
        result = conn.execute(
            'UPDATE users SET approved=1 WHERE id=?', (user_id,)
        )
        conn.commit()
        if result.rowcount == 0:
            return False
        row = conn.execute('SELECT group_id FROM users WHERE id=?', (user_id,)).fetchone()
        if row and group_manager.is_admin_group(row['group_id']) and self._has_active_admin():
            self._deactivate_anti_lockout_admin()
        return True

    def _has_active_admin(self):
        """Return True if at least one non-disabled, approved, non-anti-lockout admin exists."""
        return self._count_real_admins(usable_only=True) > 0

    def _check_anti_lockout(self):
        """If no real admin can currently log in, activate the hidden admin.

        Skipped when a real admin is active, and skipped on a clean install (no
        real admin ever created — the setup flow handles that and we must not
        expose the hidden admin to an unconfigured panel)."""
        if self._has_active_admin():
            return
        if self.needs_setup():
            return
        self._activate_anti_lockout_admin()

    def _activate_anti_lockout_admin(self):
        """Enable the hidden admin with a fresh 16-character password and log it to
        the server log. Resets the account to its fixed identity and disables MFA.
        Returns the plaintext password (also printed), or None if unavailable."""
        conn = get_db()
        user_id = self._get_anti_lockout_id()
        if not user_id:
            self._ensure_anti_lockout_admin_exists()
            user_id = self._get_anti_lockout_id()
            if not user_id:
                return None

        import string
        alphabet = string.ascii_letters + string.digits
        password = ''.join(secrets.choice(alphabet) for _ in range(16))

        conn.execute(
            '''UPDATE users
               SET password=?, group_id=?, name=?, email=?, approved=1,
                   mfa_enabled=0, mfa_secret=NULL, mfa_recovery_code=NULL,
                   account_disabled=0, failed_login_attempts=0, disabled_at=NULL
               WHERE id=?''',
            (generate_password_hash(password), group_manager.get_admin_group_id(),
             self.ANTI_LOCKOUT_NAME, self.ANTI_LOCKOUT_EMAIL, user_id)
        )
        conn.commit()

        print(f"""
{'='*80}
⚠️  ANTI-LOCKOUT ADMIN ACTIVATED ⚠️
{'='*80}
No active administrator account could be found, so the built-in emergency
admin account has been ENABLED:

  USERNAME: {self.ANTI_LOCKOUT_USERNAME}
  PASSWORD: {password}

⚠️  IMPORTANT:
  1. Log in with these credentials immediately.
  2. Re-enable or create a permanent admin account.
  3. This account is hidden and will be disabled again automatically once a
     normal admin is active. MFA is never required for it.
  4. This password is shown ONLY in this log line.
{'='*80}
""", flush=True)
        return password

    def _deactivate_anti_lockout_admin(self):
        """Re-hide (disable) the permanent hidden admin once a real admin is active.
        Never deletes it. Only acts when a real active admin exists, so it can never
        lock the operator out."""
        if not self._has_active_admin():
            return
        conn = get_db()
        conn.execute(
            'UPDATE users SET account_disabled=1, disabled_at=NULL WHERE is_anti_lockout=1'
        )
        conn.commit()

    def enable_account(self, user_id):
        """Enable a disabled user account and reset failed attempts."""
        if self._is_anti_lockout(user_id):
            return False, "This account is managed by the system"
        conn = get_db()
        result = conn.execute(
            'UPDATE users SET account_disabled=0, failed_login_attempts=0, disabled_at=NULL WHERE id=?',
            (user_id,)
        )
        conn.commit()
        if result.rowcount == 0:
            return False, "User not found"
        if self._has_active_admin():
            self._deactivate_anti_lockout_admin()
        return True, "Account enabled successfully"

    def update_user_group(self, user_id, group_id):
        """Update user's group."""
        if self._is_anti_lockout(user_id):
            return False
        if not group_manager.get_group(group_id):
            return False
        conn = get_db()
        result = conn.execute('UPDATE users SET group_id=? WHERE id=?', (group_id, user_id))
        conn.commit()
        if result.rowcount == 0:
            return False
        if group_manager.is_admin_group(group_id):
            self._deactivate_anti_lockout_admin()
        else:
            self._check_anti_lockout()
        return True

    def delete_user(self, user_id):
        """Delete a user."""
        if self._is_anti_lockout(user_id):
            return False
        conn = get_db()
        result = conn.execute('DELETE FROM users WHERE id=?', (user_id,))
        conn.commit()
        if result.rowcount == 0:
            return False
        # Deleting the last active admin should fail over to the hidden admin.
        self._check_anti_lockout()
        return True

    # ── Password management ───────────────────────────────────────────────────

    def change_password(self, user_id, old_password, new_password):
        """Change user password (requires current password)."""
        if self._is_anti_lockout(user_id):
            return False, "This account is managed by the system"
        row = get_db().execute('SELECT password FROM users WHERE id=?', (user_id,)).fetchone()
        if row is None:
            return False, "User not found"
        if not check_password_hash(row['password'], old_password):
            return False, "Current password is incorrect"
        error = self._validate_password(new_password, label="New password")
        if error:
            return False, error
        conn = get_db()
        conn.execute('UPDATE users SET password=? WHERE id=?',
                     (generate_password_hash(new_password), user_id))
        conn.commit()
        return True, "Password changed successfully"

    def reset_password(self, user_id, new_password):
        """Admin reset user password (no old password required)."""
        if self._is_anti_lockout(user_id): return False
        if self._validate_password(new_password): return False
        conn = get_db()
        result = conn.execute('UPDATE users SET password=? WHERE id=?',
                              (generate_password_hash(new_password), user_id))
        conn.commit()
        return result.rowcount > 0

    # ── Profile updates ───────────────────────────────────────────────────────

    def update_username(self, user_id, new_username):
        """Update user's username."""
        if self._is_anti_lockout(user_id):
            return False, "This account is managed by the system"
        if new_username.lower() == self.ANTI_LOCKOUT_USERNAME:
            return False, "That username is reserved"
        if len(new_username) < 3 or len(new_username) > 32:
            return False, "Username must be 3-32 characters"
        if not new_username.replace('_', '').replace('-', '').isalnum():
            return False, "Username can only contain letters, numbers, underscores, and hyphens"
        conn = get_db()
        try:
            result = conn.execute('UPDATE users SET username=? WHERE id=?', (new_username, user_id))
            conn.commit()
        except Exception as e:
            if 'UNIQUE' in str(e).upper():
                return False, "Username already exists"
            raise
        if result.rowcount == 0:
            return False, "User not found"
        return True, "Username updated successfully"

    def update_name(self, user_id, name):
        """Update user's display name."""
        if self._is_anti_lockout(user_id):
            return False, "This account is managed by the system"
        if len(name) > 100:
            return False, "Name must be 100 characters or less"
        conn = get_db()
        result = conn.execute('UPDATE users SET name=? WHERE id=?', (name, user_id))
        conn.commit()
        return (True, "Name updated successfully") if result.rowcount else (False, "User not found")

    def update_email(self, user_id, email):
        """Update user's email address."""
        if self._is_anti_lockout(user_id):
            return False, "This account is managed by the system"
        if email and len(email) > 254:
            return False, "Email must be 254 characters or less"
        if email and '@' not in email:
            return False, "Invalid email format"
        conn = get_db()
        result = conn.execute('UPDATE users SET email=? WHERE id=?', (email, user_id))
        conn.commit()
        return (True, "Email updated successfully") if result.rowcount else (False, "User not found")

    # ── Notification preferences ──────────────────────────────────────────────

    def get_notification_prefs(self, user_id):
        """Return the notification preference dict for a user (merged with defaults)."""
        row = get_db().execute(
            'SELECT notification_prefs FROM users WHERE id=?', (user_id,)
        ).fetchone()
        if row is None:
            return None
        try:
            stored = json.loads(row['notification_prefs'] or '{}')
        except Exception:
            stored = {}
        return {**self._DEFAULT_NOTIF_PREFS, **stored}

    def update_notification_prefs(self, user_id, prefs):
        """Update notification preferences (only known keys accepted)."""
        current = self.get_notification_prefs(user_id)
        if current is None:
            return False
        for key in self._DEFAULT_NOTIF_PREFS:
            if key in prefs:
                current[key] = bool(prefs[key])
        conn = get_db()
        result = conn.execute(
            'UPDATE users SET notification_prefs=? WHERE id=?',
            (json.dumps(current), user_id)
        )
        conn.commit()
        return result.rowcount > 0

    def get_notification_recipients(self, pref_key, server_id=None):
        """Return email addresses of users who have pref_key enabled.

        Only approved accounts are included. With server_id given — every
        per-server event — a user is included only if they could open that
        server in the panel (servers.access.all, owner, or a group it is shared
        with): the same rule as can_access_server(). Without this the emails
        told any opted-in user about servers, and the players on them, that
        they have no access to (issue #107).
        """
        conn = get_db()
        rows = conn.execute(
            'SELECT id, email, group_id, notification_prefs FROM users '
            'WHERE email != \'\' AND approved=1'
        ).fetchall()
        owner = None
        shared_groups = set()
        if server_id:
            server = conn.execute('SELECT owner FROM servers WHERE id=?', (server_id,)).fetchone()
            owner = server['owner'] if server else None
            shared_groups = set(group_manager.get_server_group_ids(server_id))
        recipients = []
        for row in rows:
            try:
                prefs = json.loads(row['notification_prefs'] or '{}')
            except Exception:
                prefs = {}
            if not prefs.get(pref_key, False):
                continue
            if server_id and not (
                    group_manager.has_permission(row['group_id'], 'servers.access.all')
                    or row['id'] == owner
                    or row['group_id'] in shared_groups):
                continue
            recipients.append(row['email'])
        return recipients

    # ── MFA ───────────────────────────────────────────────────────────────────

    def generate_mfa_secret(self, user_id):
        """Generate a new TOTP secret for user."""
        row = get_db().execute('SELECT id FROM users WHERE id=?', (user_id,)).fetchone()
        if row is None:
            return None, "User not found"
        return pyotp.random_base32(), "Secret generated successfully"

    def generate_recovery_code(self):
        """Generate a recovery code in format XXXXXXXX-XXXXXXXX-XXXXXXXX."""
        parts = [''.join(secrets.choice('ABCDEF0123456789') for _ in range(8)) for _ in range(3)]
        return '-'.join(parts)

    def verify_totp(self, secret, code, user_id=None):
        """Verify a TOTP code (current 30s step, or one step either side).

        With user_id given — the login path — a code is single-use: the time
        step it matched is remembered and that step or any earlier one is
        refused afterwards, so a code observed in transit cannot be replayed
        inside its validity window (issue #105). The memory is per-process,
        which is all a ~90s window needs.
        """
        totp = pyotp.TOTP(secret)
        now = time.time()
        matched_step = None
        for offset in (0, -1, 1):
            if totp.verify(str(code).strip(), for_time=now + offset * 30):
                matched_step = int(now // 30) + offset
                break
        if matched_step is None:
            return False
        if user_id is not None:
            with self._totp_lock:
                if matched_step <= self._last_totp_step.get(user_id, -1):
                    return False
                self._last_totp_step[user_id] = matched_step
        return True

    def is_login_blocked(self, user_id):
        """True if the account is locked or disabled right now, or is gone."""
        row = get_db().execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
        return row is None or self._is_locked(row)

    def record_mfa_failure(self, user_id):
        """Count a wrong MFA/recovery code like a wrong password.

        Returns True if this failure locked the account (5 failures, same
        30-minute lockout as authenticate()).
        """
        conn = get_db()
        row = conn.execute(
            'SELECT failed_login_attempts FROM users WHERE id=?', (user_id,)).fetchone()
        if row is None:
            return False
        attempts = (row['failed_login_attempts'] or 0) + 1
        if attempts >= 5:
            conn.execute(
                'UPDATE users SET failed_login_attempts=?, account_disabled=1, disabled_at=? WHERE id=?',
                (attempts, datetime.now().isoformat(), user_id))
            conn.commit()
            self._check_anti_lockout()
            return True
        conn.execute('UPDATE users SET failed_login_attempts=? WHERE id=?', (attempts, user_id))
        conn.commit()
        return False

    def record_mfa_success(self, user_id):
        """Clear the failure counter once the second factor has been accepted."""
        conn = get_db()
        conn.execute('UPDATE users SET failed_login_attempts=0 WHERE id=?', (user_id,))
        conn.commit()

    def enable_mfa(self, user_id, secret, recovery_code):
        """Enable MFA for user with hashed recovery code."""
        if self._is_anti_lockout(user_id):
            return False, "MFA cannot be enabled for this account"
        row = get_db().execute('SELECT id FROM users WHERE id=?', (user_id,)).fetchone()
        if row is None:
            return False, "User not found"
        conn = get_db()
        conn.execute(
            'UPDATE users SET mfa_enabled=1, mfa_secret=?, mfa_recovery_code=? WHERE id=?',
            (secret, generate_password_hash(recovery_code), user_id)
        )
        conn.commit()
        return True, "MFA enabled successfully"

    def disable_mfa(self, user_id):
        """Disable MFA for user."""
        row = get_db().execute('SELECT id FROM users WHERE id=?', (user_id,)).fetchone()
        if row is None:
            return False, "User not found"
        conn = get_db()
        conn.execute(
            'UPDATE users SET mfa_enabled=0, mfa_secret=NULL, mfa_recovery_code=NULL WHERE id=?',
            (user_id,)
        )
        conn.commit()
        return True, "MFA disabled successfully"

    def verify_recovery_code(self, user_id, recovery_code):
        """Verify and consume recovery code (one-time use)."""
        row = get_db().execute(
            'SELECT mfa_recovery_code FROM users WHERE id=?', (user_id,)
        ).fetchone()
        if row is None or not row['mfa_recovery_code']:
            return False
        if check_password_hash(row['mfa_recovery_code'], recovery_code):
            self.disable_mfa(user_id)
            return True
        return False

    def user_has_permission(self, user, permission):
        """Check if a user dict has a specific permission via their group."""
        gid = user.get('groupId') if isinstance(user, dict) else None
        return group_manager.has_permission(gid, permission)

    def get_user_permissions(self, user):
        """Return the full resolved permission list for a user."""
        gid = user.get('groupId') if isinstance(user, dict) else None
        if not gid:
            return []
        return group_manager.get_permissions_for_group(gid)


# Initialize database (creates tables if not present — safe on every boot)
init_db()
group_manager.prune_stale_permissions()

# Initialize managers (settings_manager must be first as UserManager uses it)
settings_manager = SettingsManager()
user_manager = UserManager()
stats_manager = StatsManager()
email_service = EmailService(settings_manager)
webhook_service = WebhookService(settings_manager)


def dispatch_notification(event_type, context):
    """Fan out a notification event: send email to subscribed users and fire webhook.

    This function is safe to call from background threads.  All network I/O is
    caught internally so a delivery failure never propagates to the caller.
    """
    # Map camelCase pref key → event_type string
    _PREF_MAP = {
        'backup_complete': 'backupComplete',
        'backup_failure': 'backupFailure',
        'server_start':   'serverStart',
        'server_stop':    'serverStop',
        # A crash is exactly what the critical-alerts preference is for, so it
        # reuses that opt-in rather than adding a checkbox nobody asked for.
        'server_crash':   'criticalAlerts',
        'player_join':    'playerJoin',
        'player_leave':   'playerLeave',
        'critical_alert': 'criticalAlerts',
    }
    pref_key = _PREF_MAP.get(event_type)
    if pref_key:
        recipients = user_manager.get_notification_recipients(
            pref_key, server_id=context.get('serverId'))
        if recipients:
            try:
                email_service.send_event_notification(event_type, context, recipients)
            except Exception as e:
                app.logger.error(f'[Notify] Email dispatch error for {event_type}: {e}')
    # Always attempt webhook (service checks its own enabled flag)
    try:
        webhook_service.dispatch(event_type, {
            'event': event_type,
            'timestamp': datetime.now().isoformat(),
            **context
        })
    except Exception as e:
        app.logger.error(f'[Notify] Webhook dispatch error for {event_type}: {e}')

    # Fire event-triggered server messages
    server_id = context.get('serverId')
    if server_id and event_type in MessageScheduler.EVENT_TRIGGERS:
        try:
            message_scheduler.fire_event(server_id, event_type)
        except Exception as e:
            app.logger.error(f'[Notify] Message event dispatch error for {event_type}: {e}')


# ==================== Notification Manager ====================

class NotificationManager:
    """In-app notification system for admin alerts and user feedback."""

    def create(self, user_id, ntype, title, message='', link=None,
               ref_type=None, ref_id=None):
        """
        Create one notification for one user and push it to their bell.

        Args:
            user_id: Recipient.
            ntype: Type tag ('action_notify', 'approval_request', …); the UI uses
                it to pick an icon.
            title: Headline text.
            message: Body text.
            link: Optional in-panel URL the notification opens.
            ref_type, ref_id: What the notification is about (e.g. 'server' +
                id) — the handle dismiss_by_ref() uses to retract it later.

        Returns:
            The created notification as a dict.

        Side effects:
            Inserts the notifications row, commits, and emits 'notification:new'
            to the recipient's Socket.IO room. A failed emit is swallowed — the
            row is written either way, so an offline user still sees it on their
            next page load.
        """
        nid = str(uuid.uuid4())
        conn = get_db()
        conn.execute(
            '''INSERT INTO notifications
               (id, user_id, type, title, message, link, ref_type, ref_id, created)
               VALUES (?,?,?,?,?,?,?,?,?)''',
            (nid, user_id, ntype, title, message, link, ref_type, ref_id,
             datetime.now(timezone.utc).isoformat())
        )
        conn.commit()
        note = self._row_to_dict(conn.execute(
            'SELECT * FROM notifications WHERE id=?', (nid,)).fetchone())
        try:
            socketio.emit('notification:new', {'notification': note},
                          to=f'user_{user_id}')
        except Exception:
            pass
        return note

    def notify_admins(self, ntype, title, message='', link=None,
                      ref_type=None, ref_id=None):
        """
        Send the same notification to every user who can act on it.

        Recipients are the members of any group holding '*' or
        'panel.approvals.manage' — so a non-admin group given only the approvals
        permission still gets the alerts it is expected to handle.

        Args:
            ntype, title, message, link, ref_type, ref_id: As create().

        Returns:
            The list of notifications created — empty when no group qualifies.

        Side effects:
            One create() per recipient, so one call can write several rows and
            emit several events.
        """
        conn = get_db()
        admin_gids = [g['id'] for g in group_manager.get_all_groups()
                      if group_manager.has_permission(g['id'], 'panel.approvals.manage')]
        if not admin_gids:
            return []
        placeholders = ','.join(['?'] * len(admin_gids))
        admins = conn.execute(
            f"SELECT id FROM users WHERE group_id IN ({placeholders})",
            admin_gids).fetchall()
        notes = []
        for row in admins:
            notes.append(self.create(row['id'], ntype, title, message,
                                     link, ref_type, ref_id))
        return notes

    def get_for_user(self, user_id, include_dismissed=False, limit=50):
        """
        A user's notifications, newest first.

        Args:
            user_id: Whose notifications to read; scoping is by user_id in the
                query, so this cannot return another user's rows.
            include_dismissed: False (the default) hides dismissed ones — what
                the bell dropdown shows.
            limit: Cap on rows returned (default 50).

        Returns:
            List of notification dicts.
        """
        conn = get_db()
        if include_dismissed:
            rows = conn.execute(
                '''SELECT * FROM notifications WHERE user_id=?
                   ORDER BY created DESC LIMIT ?''',
                (user_id, limit)).fetchall()
        else:
            rows = conn.execute(
                '''SELECT * FROM notifications WHERE user_id=? AND dismissed=0
                   ORDER BY created DESC LIMIT ?''',
                (user_id, limit)).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def unread_count(self, user_id):
        """Count of a user's unread, undismissed notifications — the bell's badge."""
        conn = get_db()
        row = conn.execute(
            '''SELECT COUNT(*) AS cnt FROM notifications
               WHERE user_id=? AND read=0 AND dismissed=0''',
            (user_id,)).fetchone()
        return row['cnt'] if row else 0

    def mark_read(self, notification_id, user_id):
        """
        Mark one notification read. No-op unless it belongs to user_id, which is
        what stops one user marking another's. Commits.
        """
        conn = get_db()
        conn.execute(
            'UPDATE notifications SET read=1 WHERE id=? AND user_id=?',
            (notification_id, user_id))
        conn.commit()

    def dismiss(self, notification_id, user_id):
        """
        Dismiss one notification (also marks it read), scoped to its owner.
        Dismissed rows are hidden, not deleted. Commits.
        """
        conn = get_db()
        conn.execute(
            'UPDATE notifications SET dismissed=1, read=1 WHERE id=? AND user_id=?',
            (notification_id, user_id))
        conn.commit()

    def mark_all_read(self, user_id):
        """Mark all of a user's unread notifications read. Commits."""
        conn = get_db()
        conn.execute(
            'UPDATE notifications SET read=1 WHERE user_id=? AND read=0',
            (user_id,))
        conn.commit()

    def dismiss_all(self, user_id):
        """Dismiss all of a user's notifications (also marks them read). Commits."""
        conn = get_db()
        conn.execute(
            'UPDATE notifications SET dismissed=1, read=1 WHERE user_id=? AND dismissed=0',
            (user_id,))
        conn.commit()

    def dismiss_by_ref(self, ref_type, ref_id):
        """
        Dismiss every notification pointing at one thing, for every user.

        Used to retract alerts that no longer need action — e.g. once a pending
        action is approved, the request notification is cleared from all the
        admins who received it, so only the admin who acted doesn't see a stale
        prompt. Commits.
        """
        conn = get_db()
        conn.execute(
            'UPDATE notifications SET dismissed=1, read=1 WHERE ref_type=? AND ref_id=?',
            (ref_type, ref_id))
        conn.commit()

    @staticmethod
    def _row_to_dict(row):
        """
        Convert a notifications row to the frontend's camelCase shape, with the
        read/dismissed flags as booleans. None for a missing row.
        """
        if not row:
            return None
        return {
            'id': row['id'], 'userId': row['user_id'], 'type': row['type'],
            'title': row['title'], 'message': row['message'],
            'link': row['link'], 'refType': row['ref_type'],
            'refId': row['ref_id'], 'read': bool(row['read']),
            'dismissed': bool(row['dismissed']), 'created': row['created'],
        }

notification_manager = NotificationManager()


# ==================== Pending Action Manager ====================

POLICY_ACTION_LABELS = {
    'registration':       'User Registration',
    'serverCreate':       'Server Creation',
    'serverDelete':       'Server Deletion',
    'serverEdit':         'Server Edit',
    'serverLifecycle':    'Server Start/Stop/Restart',
    'backupCreate':       'Backup Creation',
    'backupDelete':       'Backup Deletion',
    'backupRestore':      'Backup Restore',
    'fileUpload':         'File Change',
    'modManagement':      'Mod Management',
    'playerManagement':   'Player Management',
}

class PendingActionManager:
    """Manages actions that require admin approval before execution."""

    def create(self, action_type, user_id, payload, target_id=None, action_id=None):
        """
        Queue an action for admin approval instead of running it.

        Called by check_action_policy() when the policy for the action type is
        'require_approval', after _hold_request() has stored the request
        itself under the same id.

        Args:
            action_type: Policy key, e.g. 'serverDelete' or 'playerManagement'.
            user_id: The requester, notified when the action is reviewed.
            payload: What the approver is shown, JSON-encoded into the row.
            target_id: Usually the server the action applies to.
            action_id: Id the request is held under.

        Returns:
            The new pending action's id, returned to the caller as 'pendingId'.

        Side effects:
            Inserts the pending_actions row (status 'pending') and commits, then
            notifies every admin with an 'approval_request' linking to the
            approvals tab. Nothing is executed here.
        """
        action_id = action_id or str(uuid.uuid4())
        conn = get_db()
        conn.execute(
            '''INSERT INTO pending_actions
               (id, action_type, target_id, user_id, payload, created)
               VALUES (?,?,?,?,?,?)''',
            (action_id, action_type, target_id, user_id,
             json.dumps(payload), datetime.now(timezone.utc).isoformat())
        )
        conn.commit()

        user = user_manager.get_user_by_id(user_id)
        username = user.get('username', 'Unknown') if user else 'Unknown'
        label = POLICY_ACTION_LABELS.get(action_type, action_type)
        notification_manager.notify_admins(
            'approval_request',
            f'{label} — approval needed',
            f'{username} has requested: {label}',
            link='/settings.html#approvals',
            ref_type='pending_action', ref_id=action_id
        )
        return action_id

    def get_pending(self):
        """All actions still awaiting review, newest first — the approvals queue."""
        conn = get_db()
        rows = conn.execute(
            '''SELECT * FROM pending_actions WHERE status='pending'
               ORDER BY created DESC''').fetchall()
        return [self._row_to_dict(r) for r in rows]

    def get_by_id(self, action_id):
        """Fetch one pending action by id, in any status; None if unknown."""
        conn = get_db()
        row = conn.execute(
            'SELECT * FROM pending_actions WHERE id=?', (action_id,)).fetchone()
        return self._row_to_dict(row)

    def approve(self, action_id, admin_id, note=None):
        """
        Claim a queued action and hand it back to the caller to execute.

        Args:
            action_id: The action to approve.
            admin_id: Reviewing admin, recorded on the row.
            note: Optional reviewer note.

        Returns:
            The approved action dict — but ONLY for the call that actually moved
            the row out of 'pending'. A second approve, or an approve on an
            already-rejected action, returns None, because the caller executes
            whatever it gets back and must not do so twice (issue #92).

        Side effects:
            Flips the row to 'approved' with the reviewer and timestamp, and
            commits. Nobody is told yet: the route executes the action and then
            calls finish_approval(), or reopen() if it could not be done.
        """
        conn = get_db()
        now = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            '''UPDATE pending_actions
               SET status='approved', reviewed_by=?, review_note=?, reviewed=?
               WHERE id=? AND status='pending' ''',
            (admin_id, note, now, action_id))
        conn.commit()

        # Only the call that actually moved the row out of 'pending' gets the
        # action back. Without this, a second approve (double-click, retry, two
        # admins at once) — or an approve on an already-rejected action — would
        # still return it and the route would execute it again (issue #92).
        if cur.rowcount == 0:
            return None

        return self.get_by_id(action_id)

    def reopen(self, action_id):
        """Put an action that was approved but could not be done back in the
        queue, so that it can be tried again or rejected."""
        conn = get_db()
        conn.execute(
            '''UPDATE pending_actions
               SET status='pending', reviewed_by=NULL, review_note=NULL, reviewed=NULL
               WHERE id=? AND status='approved' ''', (action_id,))
        conn.commit()

    def finish_approval(self, action):
        """Tell the requester that an approved action was done, and dismiss the
        approval request for every admin who received one."""
        action_id = action['id']
        label = POLICY_ACTION_LABELS.get(action['actionType'], action['actionType'])
        # Before the notification below: it carries the same ref, so dismissing
        # afterwards took the requester's answer away with the admins' request.
        notification_manager.dismiss_by_ref('pending_action', action_id)
        notification_manager.create(
            action['userId'], 'action_approved',
            f'{label} approved',
            f'Your request for {label} has been approved.',
            ref_type='pending_action', ref_id=action_id)

    def reject(self, action_id, admin_id, note=None):
        """
        Reject a queued action so it is never executed.

        Args:
            action_id: The action to reject.
            admin_id: Reviewing admin, recorded on the row.
            note: Optional reason; included in the requester's notification.

        Returns:
            The rejected action dict, or None if the row was not still pending —
            the same guard as approve(), so a repeat call cannot re-notify the
            requester (issue #92).

        Side effects:
            Flips the row to 'rejected' with the reviewer and timestamp, commits,
            notifies the requester (with the reason when one was given), and
            dismisses the outstanding approval-request notifications for this
            action.
        """
        conn = get_db()
        now = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            '''UPDATE pending_actions
               SET status='rejected', reviewed_by=?, review_note=?, reviewed=?
               WHERE id=? AND status='pending' ''',
            (admin_id, note, now, action_id))
        conn.commit()

        # Same guard as approve(): a repeated reject must not re-notify the
        # requester, and an already-approved action must not report as
        # rejected (issue #92).
        if cur.rowcount == 0:
            return None

        action = self.get_by_id(action_id)
        if not action:
            return None

        label = POLICY_ACTION_LABELS.get(action['actionType'], action['actionType'])
        msg = f'Your request for {label} has been rejected.'
        if note:
            msg += f' Reason: {note}'
        notification_manager.dismiss_by_ref('pending_action', action_id)  # see approve()
        notification_manager.create(
            action['userId'], 'action_rejected',
            f'{label} rejected', msg,
            ref_type='pending_action', ref_id=action_id)
        return action

    @staticmethod
    def _row_to_dict(row):
        """
        Convert a pending_actions row to the frontend's camelCase shape,
        JSON-decoding the stored payload. None for a missing row.
        """
        if not row:
            return None
        return {
            'id': row['id'], 'actionType': row['action_type'],
            'targetId': row['target_id'], 'userId': row['user_id'],
            'payload': json.loads(row['payload'] or '{}'),
            'status': row['status'], 'reviewedBy': row['reviewed_by'],
            'reviewNote': row['review_note'], 'created': row['created'],
            'reviewed': row['reviewed'],
        }

pending_action_manager = PendingActionManager()


# ==================== Policy Check Helper ====================

_POLICY_STRICTNESS = {'allow': 0, 'notify': 1, 'require_approval': 2}


class HeldRequestsFull(Exception):
    """Requests waiting for approval already use HELD_REQUESTS_MAX_GB."""


@app.errorhandler(HeldRequestsFull)
def _held_requests_full(e):
    return api_error('Too much is waiting for approval already. Ask an admin to review '
                     'the open requests, then try again.', 507)


def _file_stamp(path):
    """Identity of a file's current contents, or None if there is no file."""
    try:
        st = Path(path).stat()
        return [st.st_mtime_ns, st.st_size]
    except OSError:
        return None


def _hold_request(action_id, user_id, replay_json=None, replaces=None):
    """
    Store the current request, uploaded files included, so that it can be run
    again by _replay_held_request() once an admin approves it.

    Args:
        action_id: Pending action it belongs to; names the folder under
            HELD_REQUESTS_DIR.
        replay_json: Body to run it with instead of the one that was sent.
        replaces: File the request overwrites as a whole. If that file changes
            in the meantime the approval is refused, because running the
            request would undo the change.

    Raises HeldRequestsFull when the held requests take up too much space.
    """
    held_bytes = sum(f.stat().st_size for f in HELD_REQUESTS_DIR.rglob('*') if f.is_file())
    if held_bytes + (request.content_length or 0) > HELD_REQUESTS_MAX_GB * 1024 ** 3:
        raise HeldRequestsFull()

    folder = HELD_REQUESTS_DIR / action_id
    folder.mkdir(parents=True, mode=0o700)
    try:
        files = []
        for i, (field, upload) in enumerate(request.files.items(multi=True)):
            upload.stream.seek(0)
            upload.save(str(folder / f'file{i}'))
            files.append({'field': field, 'filename': upload.filename, 'stored': f'file{i}'})
        (folder / 'request.json').write_text(json.dumps({
            'userId': user_id,
            'method': request.method,
            'path': quote(request.path, safe='/'),
            'query': request.query_string.decode('latin-1'),
            'json': request.get_json(silent=True) if replay_json is None else replay_json,
            'form': list(request.form.items(multi=True)),
            'files': files,
            'replaces': str(replaces) if replaces else None,
            'replacesStamp': _file_stamp(replaces) if replaces else None,
        }), encoding='utf-8')
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def _discard_held_request(action_id):
    """Delete the stored request of an action that has been done or rejected."""
    shutil.rmtree(HELD_REQUESTS_DIR / action_id, ignore_errors=True)


def _replay_held_request(action):
    """
    Run a held request through its own route, as the user who made it.

    Every check the route makes is made again, against the server as it is now:
    the requester must still have access, and the route's own validation and
    locking apply. Only the action policy (request_g.approved_replay) and the rate
    limit are skipped.

    Returns (done, result): the route's JSON body, or an error message.
    """
    folder = HELD_REQUESTS_DIR / action['id']
    try:
        held = json.loads((folder / 'request.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False, 'The stored request is missing. Ask the user to send it again.'

    user = user_manager.get_user(held['userId'])
    if (not user or not user.get('approved')
            or (user.get('accountDisabled') and not user.get('disabledAt'))):
        return False, 'The user who asked for this no longer has an active account.'
    if held['replaces'] and _file_stamp(held['replaces']) != held['replacesStamp']:
        return False, ('The file has changed since this was requested, and approving it would undo '
                       'that change. Reject it and ask the user to make the edit again.')

    uploads = []
    # A context of its own, so that nothing here reaches the admin's session or request_g.
    with app.app_context(), app.test_request_context(
            held['path'], method=held['method'], query_string=held['query'], json=held['json']):
        try:
            for f in held['files']:
                uploads.append((f['field'], FileStorage(
                    stream=open(folder / f['stored'], 'rb'), filename=f['filename'], name=f['field'])))
            request.form = ImmutableMultiDict([tuple(item) for item in held['form']])
            request.files = ImmutableMultiDict(uploads)
            _begin_session(held['userId'])
            request_g.approved_replay = True
            if request.routing_exception:
                raise request.routing_exception
            response = app.make_response(app.view_functions[request.endpoint](**request.view_args))
            body = response.get_json(silent=True) or {}
            done = response.status_code < 400 and body.get('success') is not False
            return done, body if done else (body.get('error') or f'HTTP {response.status_code}')
        except ServerBusy as e:
            return False, str(e)
        except Exception as e:
            app.logger.exception(f'Approved action {action["id"]} failed')
            return False, str(e)
        finally:
            for _field, upload in uploads:
                upload.close()


def _sweep_held_requests():
    """Delete stored requests that no open action refers to any more."""
    try:
        open_ids = {a['id'] for a in pending_action_manager.get_pending()}
        for folder in HELD_REQUESTS_DIR.iterdir():
            # An hour's grace: the folder is written before its row, and an
            # approval that is running right now is not 'pending'.
            if folder.name not in open_ids and time.time() - folder.stat().st_mtime > 3600:
                action = pending_action_manager.get_by_id(folder.name)
                reviewed = action and action.get('reviewed')
                if reviewed and datetime.now(timezone.utc) - datetime.fromisoformat(reviewed) < timedelta(hours=1):
                    continue
                shutil.rmtree(folder, ignore_errors=True)
    except Exception as e:
        print(f'[Approvals] Could not clean up held requests: {e}')


def check_action_policy(action_type, user, payload, target_id=None,
                        execute_fn=None, description=None,
                        replay_json=None, replaces=None):
    """
    Enforce the action policy for non-admin users.
    Returns (result_dict, http_status_code).
    - 'allow': execute_fn() runs immediately.
    - 'notify': execute_fn() runs, admins are notified.
    - 'require_approval': the request is held; admins are notified. Approving
      it runs the same request again, which then passes this check.

    action_type may be a tuple of policy keys, for something that more than one
    of them governs: the strictest applies. payload is what the approver sees.
    See _hold_request() for replay_json and replaces.
    """
    if request_g.get('approved_replay'):
        return execute_fn() if execute_fn else ({'allowed': True}, 200)

    if not isinstance(action_type, str):
        action_type = max(action_type, key=lambda t: _POLICY_STRICTNESS[settings_manager.get_policy(t)])
    is_admin = group_manager.is_admin_group(user.get('groupId'))
    policy = settings_manager.get_policy(action_type)

    if is_admin or policy == 'allow':
        if execute_fn:
            return execute_fn()
        return {'allowed': True}, 200

    user_id = user.get('id') or session.get('user_id')
    label = POLICY_ACTION_LABELS.get(action_type, action_type)
    username = user.get('username', 'Unknown')

    if policy == 'notify':
        notification_manager.notify_admins(
            'action_notify',
            f'{label} — {username}',
            description or f'{username} performed: {label}',
            ref_type='server' if target_id else None,
            ref_id=target_id)
        if execute_fn:
            return execute_fn()
        return {'allowed': True}, 200

    # require_approval
    pending_id = str(uuid.uuid4())
    _hold_request(pending_id, user_id, replay_json=replay_json, replaces=replaces)
    uploaded = [f for f in (HELD_REQUESTS_DIR / pending_id).glob('file*')]
    if uploaded:
        payload = {**payload, 'fileSize': sum(f.stat().st_size for f in uploaded)}
    pending_action_manager.create(
        action_type, user_id, {**payload, 'held': True}, target_id=target_id, action_id=pending_id)
    return {
        'pending': True,
        'pendingId': pending_id,
        'message': f'Your request for {label} has been submitted and is awaiting admin approval.'
    }, 202


def _policy_gate(server_id, action_type, payload, description, **hold):
    """
    Apply the action policy to a per-server route before it does its work.

    Args:
        payload: What an approver is shown.
        description: Completes "<username> … "<server>"." for admins who are
            only notified, e.g. 'edited the properties of'.
        hold: replay_json / replaces, see _hold_request().

    Returns None if the route may go on, else the response to return.
    """
    _, user = get_current_user()
    server_name = (server_manager.get_server_config(server_id) or {}).get('name', server_id)
    result, status = check_action_policy(
        action_type, user, {'serverId': server_id, 'serverName': server_name, **payload},
        target_id=server_id,
        description=f'{user.get("username", "Unknown")} {description} "{server_name}".', **hold)
    return None if status == 200 else (jsonify(result), status)


# Files in a server's own directory that have a policy of their own.
_PLAYER_LIST_FILES = {
    'ops.json', 'whitelist.json', 'banned-players.json', 'banned-ips.json',
    'permissions.json', 'allowlist.json', '.mserver_bans.json', '.mserver_xuids.json',
}
_SERVER_SETUP_FILES = {
    'server.properties', 'managed.conf', 'canned_commands.conf',
    'server.jar', 'server.sh', 'bedrock_server',
}


def _file_policies(server_path, relative):
    """
    Policy keys that govern a file manager change to this path.

    Always fileUpload, plus the key of whatever the file really is: otherwise
    the file manager would be a way around the policy on mods, players or
    server settings.
    """
    base = Path(server_path).resolve()
    full = (base / relative).resolve()
    parts = full.relative_to(base).parts
    policies = ['fileUpload']
    if not parts:
        return policies
    if parts[0] in ('mods', 'plugins') and (len(parts) == 1 or full.is_dir() or '.jar' in full.name.lower()):
        policies.append('modManagement')
    if parts[-1] in _PLAYER_LIST_FILES or 'playerdata' in parts or 'players' in parts:
        policies.append('playerManagement')
    if len(parts) == 1 and parts[0] in _SERVER_SETUP_FILES:
        policies.append('serverEdit')
    return tuple(policies)


def _preview(text, limit=4000):
    """Start of a text, for an approver to read."""
    text = str(text)
    return text if len(text) <= limit else f'{text[:limit]}\n… ({len(text) - limit} more characters)'


# ==================== Authentication Decorators ====================

def _session_stamp(user):
    """Short digest of the credentials a session was issued against.

    Sessions are signed client-side cookies with no server-side record, so
    there is nothing to delete when a password is changed or reset. Instead the
    session carries this digest of the user's current password hash, MFA secret
    and session_version, and get_current_user() rejects a session whose digest
    no longer matches — every cookie issued before the change dies with it
    (issue #104). session_version is the part logout bumps.
    """
    material = f"{user.get('password') or ''}|{user.get('mfaSecret') or ''}"
    # Appended only once it is non-zero, so sessions issued before the column
    # existed (version 0) keep the stamp they already carry.
    if user.get('sessionVersion'):
        material += f"|{user['sessionVersion']}"
    return hashlib.sha256(material.encode('utf-8')).hexdigest()[:16]


def _begin_session(user_id):
    """Replace the current session with a fully authenticated one for user_id.

    Clears first, so a session id fixed before login never carries over.
    Returns the user dict the session was issued for.
    """
    user = user_manager.get_user(user_id)
    session.clear()
    session.permanent = True
    session['user_id'] = user_id
    session['username'] = user['username']
    session['group_id'] = user.get('groupId')
    session['stamp'] = _session_stamp(user)
    return user


def _restamp_session():
    """Re-issue the current session's stamp after the user changed their own
    credentials, so the session that made the change survives it."""
    user = user_manager.get_user(session.get('user_id'))
    if user:
        session['stamp'] = _session_stamp(user)


def get_current_user():
    """Get the currently logged in user from session"""
    user_id = session.get('user_id')
    if user_id:
        user = user_manager.get_user(user_id)
        if user and user.get('approved', False):
            # Administratively disabled (no disabled_at): the hidden
            # anti-lockout admin once a real admin is back. A failed-login
            # lockout (which has a disabled_at) deliberately does NOT end live
            # sessions — otherwise anyone could log a user out by guessing
            # their password five times.
            if user.get('accountDisabled') and not user.get('disabledAt'):
                return None, None
            if session.get('stamp') != _session_stamp(user):
                return None, None
            return user_id, user
    return None, None

def login_required(f):
    """Decorator to require login for a route"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        user_id, user = get_current_user()
        if not user:
            return api_error('Authentication required', 401, code='AUTH_REQUIRED')
        return f(*args, **kwargs)
    return decorated_function

def permission_required(*permissions):
    """Decorator requiring the current user to have ALL listed permissions."""
    def decorator(f):
        """Bind the view to the permission check."""
        @wraps(f)
        def decorated_function(*args, **kwargs):
            """
            Reject unauthenticated (401) or under-permissioned (403) callers, else
            run the view.
            """
            user_id, user = get_current_user()
            if not user:
                return api_error('Authentication required', 401, code='AUTH_REQUIRED')
            for perm in permissions:
                if not user_manager.user_has_permission(user, perm):
                    return api_error('Insufficient permissions', 403, code='FORBIDDEN')
            return f(*args, **kwargs)
        return decorated_function
    return decorator

def admin_required(f):
    """Decorator: user must be in a group with the wildcard permission."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        user_id, user = get_current_user()
        if not user:
            return api_error('Authentication required', 401, code='AUTH_REQUIRED')
        if not group_manager.is_admin_group(user.get('groupId')):
            return api_error('Insufficient permissions', 403, code='FORBIDDEN')
        return f(*args, **kwargs)
    return decorated_function

def can_access_server(server_id):
    """Check if current user can access a specific server"""
    user_id, user = get_current_user()
    if not user:
        return False
    if user_manager.user_has_permission(user, 'servers.access.all'):
        return True
    server_config = server_manager.get_server_config(server_id)
    if server_config and server_config.get('owner') == user_id:
        return True
    user_group_id = user.get('groupId')
    if user_group_id:
        shared_ids = group_manager.get_server_group_ids(server_id)
        if user_group_id in shared_ids:
            return True
    return False

def server_access_required(f):
    """Decorator to require access to a specific server"""
    @wraps(f)
    def decorated_function(server_id, *args, **kwargs):
        user_id, user = get_current_user()
        if not user:
            return api_error('Authentication required', 401, code='AUTH_REQUIRED')
        if not can_access_server(server_id):
            return api_error('Access denied to this server', 403, code='FORBIDDEN')
        # servers.access.all passes can_access_server() for any id, including
        # one with no row. Stop here rather than let a route run against a
        # server that does not exist (issue #94).
        if not server_manager.get_server_config(server_id):
            return api_error('Server not found', 404)
        return f(server_id, *args, **kwargs)
    return decorated_function


# ==================== JAR/Version Manager ====================

class JarVersionManager:
    """Manager for Minecraft server JAR files and versions"""
    
    # Server executables directory
    EXECUTABLES_DIR = BASE_DIR / 'serverexecutables'
    
    def _scan_local_jars(self):
        """
        Scan serverexecutables directory for available JAR files.
        Returns dict: {server_type: [{version, filename, path, size}]}
        """
        local_jars = {}
        
        if not self.EXECUTABLES_DIR.exists():
            return local_jars
        
        for type_dir in self.EXECUTABLES_DIR.iterdir():
            if not type_dir.is_dir():
                continue
            
            server_type = type_dir.name.lower()
            local_jars[server_type] = []
            
            for jar_file in type_dir.iterdir():
                if not jar_file.is_file():
                    continue
                if jar_file.suffix not in ['.jar', '.zip']:
                    continue
                if jar_file.name.startswith('.'):
                    continue
                
                # Parse version from filename
                version = self._extract_version(jar_file.name, server_type)
                if version:
                    local_jars[server_type].append({
                        'version': version,
                        'filename': jar_file.name,
                        'path': str(jar_file),
                        'size': jar_file.stat().st_size
                    })
        
        return local_jars
    
    def _extract_version(self, filename, server_type):
        """
        Extract version from JAR filename.
        Handles patterns like:
          - vanilla-1.21.4.jar -> 1.21.4
          - paper-1.21.4-232.jar -> 1.21.4 (build 232)
          - forge-1.21.3-53.0.26-installer.jar -> 1.21.3-53.0.26
          - neoforge-21.4.156-installer.jar -> 21.4.156
        """
        import re
        
        # Remove extension
        name = filename.replace('.jar', '').replace('.zip', '')
        
        # Remove -installer suffix
        name = name.replace('-installer', '')
        
        # Pattern for different server types
        patterns = {
            'vanilla': r'vanilla-([\d.]+)',
            'paper': r'paper-([\d.]+)(?:-\d+)?',
            'folia': r'folia-([\d.]+)(?:-\d+)?',
            'purpur': r'purpur-([\d.]+)(?:-\d+)?',
            'forge': r'forge-([\d.]+-[\d.]+)',
            'neoforge': r'neoforge-([\d.]+(?:-beta)?)',
        }
        
        # Try specific pattern first
        if server_type in patterns:
            match = re.search(patterns[server_type], name, re.IGNORECASE)
            if match:
                return match.group(1)
        
        # Generic fallback: type-VERSION or just VERSION
        generic = re.search(rf'{server_type}-([\d.-]+)', name, re.IGNORECASE)
        if generic:
            return generic.group(1)
        
        # Very generic: just find version-like string
        version_match = re.search(r'(\d+\.\d+(?:\.\d+)?(?:-[\d.]+)?)', name)
        if version_match:
            return version_match.group(1)
        
        return None
    
    def get_local_jar_info(self, server_type, version):
        """
        Get info about a specific local JAR file.
        Returns: {filename, path, size} or None if not found
        """
        local_jars = self._scan_local_jars()
        
        if server_type not in local_jars:
            return None
        
        for jar in local_jars[server_type]:
            if jar['version'] == version:
                return jar
        
        return None
    
    def copy_jar_to_server(self, server_type, version, dest_path):
        """
        Copy a local JAR file to the server directory.
        Returns: (success: bool, message: str)
        """
        jar_info = self.get_local_jar_info(server_type, version)
        
        if not jar_info:
            return False, f'JAR file not found for {server_type} version {version}'
        
        source_path = Path(jar_info['path'])
        dest_path = Path(dest_path)
        
        if not source_path.exists():
            return False, f'Source JAR file not found: {source_path}'
        
        try:
            # Ensure destination directory exists
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            
            # Copy the JAR file
            shutil.copy2(source_path, dest_path)
            
            return True, str(dest_path)
        except Exception as e:
            return False, f'Failed to copy JAR: {str(e)}'


# Initialize JAR manager
jar_manager = JarVersionManager()


# ==================== NBT Parser/Editor ====================

class NBTEditor:
    """
    Pure Python NBT (Named Binary Tag) parser and editor for Minecraft .dat files.
    Supports both compressed (gzip) and uncompressed NBT files.
    """
    
    # Tag type constants
    TAG_END = 0
    TAG_BYTE = 1
    TAG_SHORT = 2
    TAG_INT = 3
    TAG_LONG = 4
    TAG_FLOAT = 5
    TAG_DOUBLE = 6
    TAG_BYTE_ARRAY = 7
    TAG_STRING = 8
    TAG_LIST = 9
    TAG_COMPOUND = 10
    TAG_INT_ARRAY = 11
    TAG_LONG_ARRAY = 12
    
    TAG_NAMES = {
        0: 'End', 1: 'Byte', 2: 'Short', 3: 'Int', 4: 'Long',
        5: 'Float', 6: 'Double', 7: 'ByteArray', 8: 'String',
        9: 'List', 10: 'Compound', 11: 'IntArray', 12: 'LongArray'
    }
    
    def __init__(self):
        self.compression = None  # 'gzip' or None
    
    def read_file(self, filepath):
        """Read and parse an NBT file, returns tree structure"""
        filepath = Path(filepath)
        
        with open(filepath, 'rb') as f:
            data = f.read()
        
        # Try gzip first
        try:
            decompressed = gzip.decompress(data)
            self.compression = 'gzip'
            data = decompressed
        except:
            self.compression = None
        
        reader = io.BytesIO(data)
        return self._read_named_tag(reader)
    
    def write_file(self, filepath, nbt_data):
        """Write NBT data back to file"""
        filepath = Path(filepath)
        
        writer = io.BytesIO()
        self._write_named_tag(writer, nbt_data)
        
        data = writer.getvalue()
        
        if self.compression == 'gzip':
            data = gzip.compress(data)
        
        with open(filepath, 'wb') as f:
            f.write(data)
    
    def _read_named_tag(self, reader):
        """Read a named tag from the stream"""
        tag_type = struct.unpack('>B', reader.read(1))[0]
        
        if tag_type == self.TAG_END:
            return None
        
        name_length = struct.unpack('>H', reader.read(2))[0]
        name = reader.read(name_length).decode('utf-8')
        
        value = self._read_tag_payload(reader, tag_type)
        
        return {
            'type': tag_type,
            'typeName': self.TAG_NAMES.get(tag_type, 'Unknown'),
            'name': name,
            'value': value
        }
    
    def _read_tag_payload(self, reader, tag_type):
        """
        Read one NBT payload of a known type from the stream.

        Args:
            reader: File-like positioned at the start of the payload — the
                tag id and name have already been consumed by the caller.
            tag_type: One of the TAG_* constants, telling this how many
                bytes to read and how to interpret them.

        Returns:
            The decoded value, in the panel's JSON-friendly form: a Python
            number for the scalar tags, str for TAG_STRING, list of numbers
            for the three array tags, {'listType', 'items': [{'type',
            'typeName', 'value'}]} for TAG_LIST, and a list of named-tag
            dicts for TAG_COMPOUND. None for an unrecognised tag_type.

        Side effects:
            Advances the reader by exactly the payload's length — the caller
            depends on that to reach the next tag. Recurses through
            TAG_LIST/TAG_COMPOUND (via _read_named_tag), so a deeply nested
            structure recurses as deep as the file does. All values are
            big-endian, per the NBT spec. A truncated or malformed file
            raises out of struct/decode; the route layer catches it.
        """
        if tag_type == self.TAG_BYTE:
            return struct.unpack('>b', reader.read(1))[0]
        
        elif tag_type == self.TAG_SHORT:
            return struct.unpack('>h', reader.read(2))[0]
        
        elif tag_type == self.TAG_INT:
            return struct.unpack('>i', reader.read(4))[0]
        
        elif tag_type == self.TAG_LONG:
            return struct.unpack('>q', reader.read(8))[0]
        
        elif tag_type == self.TAG_FLOAT:
            return struct.unpack('>f', reader.read(4))[0]
        
        elif tag_type == self.TAG_DOUBLE:
            return struct.unpack('>d', reader.read(8))[0]
        
        elif tag_type == self.TAG_BYTE_ARRAY:
            length = struct.unpack('>i', reader.read(4))[0]
            return list(struct.unpack(f'>{length}b', reader.read(length)))
        
        elif tag_type == self.TAG_STRING:
            length = struct.unpack('>H', reader.read(2))[0]
            return reader.read(length).decode('utf-8')
        
        elif tag_type == self.TAG_LIST:
            list_type = struct.unpack('>B', reader.read(1))[0]
            length = struct.unpack('>i', reader.read(4))[0]
            items = []
            for _ in range(length):
                items.append({
                    'type': list_type,
                    'typeName': self.TAG_NAMES.get(list_type, 'Unknown'),
                    'value': self._read_tag_payload(reader, list_type)
                })
            return {'listType': list_type, 'items': items}
        
        elif tag_type == self.TAG_COMPOUND:
            children = []
            while True:
                child = self._read_named_tag(reader)
                if child is None:
                    break
                children.append(child)
            return children
        
        elif tag_type == self.TAG_INT_ARRAY:
            length = struct.unpack('>i', reader.read(4))[0]
            return list(struct.unpack(f'>{length}i', reader.read(length * 4)))
        
        elif tag_type == self.TAG_LONG_ARRAY:
            length = struct.unpack('>i', reader.read(4))[0]
            return list(struct.unpack(f'>{length}q', reader.read(length * 8)))
        
        return None
    
    def _write_named_tag(self, writer, tag):
        """Write a named tag to the stream"""
        tag_type = tag['type']
        name = tag['name']
        
        writer.write(struct.pack('>B', tag_type))
        name_bytes = name.encode('utf-8')
        writer.write(struct.pack('>H', len(name_bytes)))
        writer.write(name_bytes)
        
        self._write_tag_payload(writer, tag_type, tag['value'])
    
    def _write_tag_payload(self, writer, tag_type, value):
        """Write tag payload based on type"""
        if tag_type == self.TAG_BYTE:
            writer.write(struct.pack('>b', int(value)))
        
        elif tag_type == self.TAG_SHORT:
            writer.write(struct.pack('>h', int(value)))
        
        elif tag_type == self.TAG_INT:
            writer.write(struct.pack('>i', int(value)))
        
        elif tag_type == self.TAG_LONG:
            writer.write(struct.pack('>q', int(value)))
        
        elif tag_type == self.TAG_FLOAT:
            writer.write(struct.pack('>f', float(value)))
        
        elif tag_type == self.TAG_DOUBLE:
            writer.write(struct.pack('>d', float(value)))
        
        elif tag_type == self.TAG_BYTE_ARRAY:
            writer.write(struct.pack('>i', len(value)))
            writer.write(struct.pack(f'>{len(value)}b', *value))
        
        elif tag_type == self.TAG_STRING:
            value_bytes = value.encode('utf-8')
            writer.write(struct.pack('>H', len(value_bytes)))
            writer.write(value_bytes)
        
        elif tag_type == self.TAG_LIST:
            list_type = value['listType']
            items = value['items']
            writer.write(struct.pack('>B', list_type))
            writer.write(struct.pack('>i', len(items)))
            for item in items:
                self._write_tag_payload(writer, list_type, item['value'])
        
        elif tag_type == self.TAG_COMPOUND:
            for child in value:
                self._write_named_tag(writer, child)
            writer.write(struct.pack('>B', self.TAG_END))
        
        elif tag_type == self.TAG_INT_ARRAY:
            writer.write(struct.pack('>i', len(value)))
            writer.write(struct.pack(f'>{len(value)}i', *value))
        
        elif tag_type == self.TAG_LONG_ARRAY:
            writer.write(struct.pack('>i', len(value)))
            writer.write(struct.pack(f'>{len(value)}q', *value))
    
    def to_dict(self, nbt_data):
        """Convert NBT tree structure to a simple Python dict"""
        def convert(tag):
            tag_type = tag['type']
            value = tag['value']
            if tag_type == self.TAG_COMPOUND:
                result = {}
                for child in value:
                    result[child['name']] = convert(child)
                return result
            elif tag_type == self.TAG_LIST:
                return [convert(item) for item in value['items']]
            else:
                return value
        return convert(nbt_data)
    
    def update_value(self, nbt_data, path, new_value):
        """
        Update a value at a specific path in the NBT tree.
        Path is a list of keys/indices like ['Data', 'Player', 'Pos', 0]
        """
        if not path:
            return nbt_data
        
        current = nbt_data
        for i, key in enumerate(path[:-1]):
            if current['type'] == self.TAG_COMPOUND:
                for child in current['value']:
                    if child['name'] == key:
                        current = child
                        break
            elif current['type'] == self.TAG_LIST:
                current = current['value']['items'][int(key)]
        
        # Set the final value
        final_key = path[-1]
        if current['type'] == self.TAG_COMPOUND:
            for child in current['value']:
                if child['name'] == final_key:
                    child['value'] = new_value
                    break
        elif current['type'] == self.TAG_LIST:
            current['value']['items'][int(final_key)]['value'] = new_value
        else:
            current['value'] = new_value
        
        return nbt_data
    
    def add_tag(self, nbt_data, parent_path, new_tag):
        """Add a new tag to a compound or list"""
        current = nbt_data
        for key in parent_path:
            if current['type'] == self.TAG_COMPOUND:
                for child in current['value']:
                    if child['name'] == key:
                        current = child
                        break
            elif current['type'] == self.TAG_LIST:
                current = current['value']['items'][int(key)]
        
        if current['type'] == self.TAG_COMPOUND:
            current['value'].append(new_tag)
        elif current['type'] == self.TAG_LIST:
            current['value']['items'].append(new_tag)
        
        return nbt_data
    
    def delete_tag(self, nbt_data, path):
        """Delete a tag at the specified path"""
        if not path:
            return nbt_data
        
        current = nbt_data
        for key in path[:-1]:
            if current['type'] == self.TAG_COMPOUND:
                for child in current['value']:
                    if child['name'] == key:
                        current = child
                        break
            elif current['type'] == self.TAG_LIST:
                current = current['value']['items'][int(key)]
        
        final_key = path[-1]
        if current['type'] == self.TAG_COMPOUND:
            current['value'] = [c for c in current['value'] if c['name'] != final_key]
        elif current['type'] == self.TAG_LIST:
            del current['value']['items'][int(final_key)]
        
        return nbt_data


# Initialize NBT editor
nbt_editor = NBTEditor()


# ==================== Server Status Enum ====================

class ServerStatus(Enum):
    """Server status states"""
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    UNRESPONSIVE = "unresponsive"


# ==================== Server Manager ====================

# Console commands that grant/revoke in-game operator status. Blocked at the
# console (HTTP, SocketIO, and public API all funnel through
# ServerManager.send_command) because they let any caller with console access
# bypass the panel's own permission model entirely — e.g. a public API key
# scoped to CONSOLE only (not WRITE/ADMIN) has no dedicated op-management
# endpoint, but could otherwise 'op' a player and gain full in-game control.
# The Operators tab (add_operator route) is the supported way to do this,
# gated at the same @server_access_required level with proper auditing.
#
# Matched wherever the verb can actually be invoked, not just at the start of
# the string: after "execute ... run", and with a "namespace:" prefix
# (minecraft:op on Bukkit-family servers). Console input is also required to be
# a single line — see ServerManager.send_command — since every extra line would
# be a separate command the first-line check never sees (issue #102).
_CMD_NAMESPACE = r'(?:[a-z0-9_.-]+:)?'
BLOCKED_CONSOLE_COMMANDS = re.compile(
    rf'^\s*/?\s*{_CMD_NAMESPACE}(?:execute\b.*\brun\s*/?\s*{_CMD_NAMESPACE})?(op|deop)\b', re.IGNORECASE)

# A shutdown typed at the panel console. Matched by ServerInstance.send_command
# so crash detection (issue #40) can tell the operator's own `stop` from a
# server that died on its own — otherwise auto-restart would immediately undo a
# deliberate shutdown.
SELF_STOP_COMMAND = re.compile(r'^\s*/?\s*(stop|shutdown)\s*$', re.IGNORECASE)


# ── Per-server resource-limit helpers (issue #40) ─────────────────────────────
# Semantics, fixed here so every reader agrees:
#   memory_limit_mb    0 = unlimited. Otherwise the cap on the server process
#                      tree's resident memory, in MiB. For Java it also caps
#                      the JVM's -Xmx (lowering it, never raising it), the only *hard* cap
#                      the panel can impose without root; the sampler is what
#                      catches native/off-heap overrun and covers Bedrock,
#                      which has no equivalent knob.
#   cpu_limit_percent  0 = unlimited. Otherwise a percentage of the *whole
#                      host's* CPU capacity, not of one core: 25% on an 8-core
#                      box is two cores' worth. Enforced by pinning the process
#                      to that many cores (CPU affinity), and measured by
#                      dividing psutil's core-summed percentage by the core
#                      count so both sides speak the same units.
MIN_MEMORY_LIMIT_MB = 256          # below this a JVM cannot start at all
MAX_MEMORY_LIMIT_MB = 1024 * 1024  # 1 TiB — a sanity ceiling, not a real target
LIMIT_ACTIONS = ('warn', 'stop')


def _clamp_memory_limit(value):
    """Coerce a memory cap to a whole number of MiB, or 0 for unlimited."""
    try:
        mb = int(value)
    except (TypeError, ValueError):
        return 0
    if mb <= 0:
        return 0
    return max(MIN_MEMORY_LIMIT_MB, min(MAX_MEMORY_LIMIT_MB, mb))


def _clamp_cpu_limit(value):
    """Coerce a CPU cap to a whole percentage of host capacity, or 0 for unlimited."""
    try:
        pct = int(value)
    except (TypeError, ValueError):
        return 0
    if pct <= 0:
        return 0
    return min(100, pct)


def _clamp_limit_action(value):
    """Coerce the over-limit action to a supported one, defaulting to 'warn'."""
    action = str(value or '').strip().lower()
    return action if action in LIMIT_ACTIONS else 'warn'


def _clamp_restart_attempts(value):
    """Coerce the auto-restart budget to 1-20 attempts per CRASH_WINDOW_SECONDS."""
    try:
        attempts = int(value)
    except (TypeError, ValueError):
        return 3
    return max(1, min(20, attempts))


def _apply_memory_limit_to_java_args(java_args, memory_limit_mb):
    """Return java_args with -Xmx (and, if larger, -Xms) forced down to the cap.

    The JVM heap flag is the one hard memory cap the panel can set without root,
    so a configured limit overrides a larger -Xmx the operator typed rather than
    merely warning about it. It only ever lowers: arguments whose -Xmx is
    already at or under the cap are returned untouched — a limit is a ceiling,
    not a grant (issue #118). With no (parseable) -Xmx at all, one is added at
    the cap. -Xms is lowered only when it would exceed the new -Xmx, since a
    JVM refuses to start with an initial heap above its maximum. A limit of 0
    (unlimited) returns the arguments untouched.
    """
    if not memory_limit_mb or memory_limit_mb <= 0:
        return java_args

    def _to_mb(token):
        match = re.fullmatch(r'(\d+)([kKmMgGtT]?)', token)
        if not match:
            return None
        size = int(match.group(1))
        return size * {'': 1 / (1024 * 1024), 'k': 1 / 1024, 'm': 1,
                       'g': 1024, 't': 1024 * 1024}[match.group(2).lower()]

    for token in (java_args or '').split():
        if token.lower().startswith('-xmx'):
            xmx_mb = _to_mb(token[4:])
            if xmx_mb is not None and xmx_mb <= memory_limit_mb:
                return java_args  # already within the cap

    kept = []
    xms_mb = None
    for token in (java_args or '').split():
        lowered = token.lower()
        if lowered.startswith('-xmx'):
            continue  # replaced below
        if lowered.startswith('-xms'):
            xms_mb = _to_mb(token[4:])
            continue  # re-emitted below, possibly lowered
        kept.append(token)

    args = [f'-Xmx{memory_limit_mb}M']
    if xms_mb is not None:
        # Floored at 1 MiB: rounding a sub-MiB -Xms (a bare-byte value like
        # "-Xms2048") down to 0 would produce a flag the JVM rejects outright.
        args.append(f'-Xms{max(1, int(min(xms_mb, memory_limit_mb)))}M')
    return ' '.join(args + kept)


def _cpu_cores_for_limit(cpu_limit_percent):
    """Translate a host-capacity percentage into a whole number of cores.

    Always at least one core: a server pinned to zero cores would never run.
    Returns None when there is no limit or the core count is unknown, meaning
    "do not touch affinity".
    """
    if not cpu_limit_percent or cpu_limit_percent <= 0:
        return None
    total = os.cpu_count() or 0
    if total <= 0:
        return None
    cores = int(round(total * cpu_limit_percent / 100.0))
    return max(1, min(total, cores))


def _row_get(row, key, default=None):
    """Read a column from a sqlite3.Row, returning `default` when it is absent.

    sqlite3.Row raises IndexError for a column the query did not return, and a
    NULL column reads as None. Both mean "no value" for the callers here, which
    read columns added by db._apply_column_migrations() — a connection that was
    already open when the migration ran still has the old columns cached in its
    statement for `SELECT *`.
    """
    try:
        value = row[key]
    except (IndexError, KeyError):
        return default
    return default if value is None else value


class ServerManager:
    """Manages multiple Minecraft server instances — backed by SQLite."""

    def __init__(self):
        self.servers = {}  # server_id -> ServerInstance (in-memory runtime state only)
        self.lock = threading.Lock()
        # Serializes port-conflict-check + commit so two concurrent requests can't
        # both pass the "port is free" check and write the same port to two servers.
        self.port_lock = threading.Lock()
        # Ids of duplicated servers whose files are still being copied in by a
        # duplicate_server job; start_server() refuses them until it finishes.
        self.copying = set()
        # server_id -> what is being done to its files right now (a backup, a
        # restore, ...). start_server() refuses these; see maintenance().
        self._maintenance = {}
        # Crashed servers waiting out the auto-restart delay. Stopping one
        # removes it, which cancels the restart.
        self.pending_restarts = set()
        # Set once the panel is shutting down, so nothing starts behind it.
        self.shutting_down = False

    def status_of(self, server_id):
        """
        A server's status for the UI.

        Its ServerStatus value, or 'restarting' for one that crashed and is
        waiting out the delay before its automatic restart. That is no state of
        the process (there is none), but the operator has to see it to be able
        to cancel it with Stop.
        """
        instance = self.servers.get(server_id)
        if server_id in self.pending_restarts and not (instance and instance.is_running()):
            return 'restarting'
        return instance.get_status().value if instance else ServerStatus.STOPPED.value

    def broadcast_status(self, server_id):
        """Push status_of() to everyone watching this server."""
        instance = self.servers.get(server_id)
        socketio.emit('message', {
            'type': 'status', 'serverId': server_id, 'status': self.status_of(server_id),
            'running': bool(instance and instance.is_running()),
        }, to=f'server_{server_id}', namespace='/')

    @contextmanager
    def maintenance(self, server_id, reason):
        """
        Keep a server from being started while its files are worked on.

        reason completes "…while <reason> is in progress" for the user. Callers
        restart the server, if they stopped it, after leaving the block. Holds
        for one caller at a time: the server's job lock is what serialises them.
        """
        with self.lock:
            self._maintenance[server_id] = reason
        try:
            yield
        finally:
            with self.lock:
                self._maintenance.pop(server_id, None)

    def stop_and_wait(self, server_id, timeout=None):
        """
        Stop a running server and block until its process has exited.

        stop_server() only sends `stop` and returns; anything about to read,
        replace or delete the server's files needs the process gone first.
        Kills it if it outlives the timeout (default: a little longer than
        STOP_TIMEOUT_SECONDS, after which stop() kills it itself).
        """
        instance = self.servers.get(server_id)
        if not instance or not instance.is_running():
            return
        self.stop_server(server_id)
        deadline = time.time() + (timeout or STOP_TIMEOUT_SECONDS + 5)
        while instance.is_running() and time.time() < deadline:
            time.sleep(0.5)
        if instance.is_running():
            instance.kill()

    # ── Internal row → dict helper ────────────────────────────────────────────

    @staticmethod
    def _row_to_config(row):
        """Convert a sqlite3.Row from the servers table to a config dict."""
        if row is None:
            return None
        return {
            'name':       row['name'],
            'serverPath': row['server_path'],
            'executable': row['executable'],
            'javaArgs':   row['java_args'],
            'serverType': row['server_type'],
            'version':    row['version'],
            'owner':      row['owner'],
            'autoStart':  bool(row['auto_start']),
            'approved':   bool(row['approved']),
            'category':   row['category'],
            'created':    row['created'],
            # Per-server resource limits and crash handling (issue #40). Read
            # with a fallback so a row from a connection opened before the
            # additive migration ran still yields a complete config.
            'memoryLimitMb':   _row_get(row, 'memory_limit_mb', 0),
            'cpuLimitPercent': _row_get(row, 'cpu_limit_percent', 0),
            'limitAction':     _row_get(row, 'limit_action', 'warn'),
            'autoRestart':     bool(_row_get(row, 'auto_restart', 0)),
            'restartAttempts': _row_get(row, 'restart_attempts', 3),
        }

    # ── CRUD ──────────────────────────────────────────────────────────────────

    def get_server_config(self, server_id):
        """Get configuration dict for a specific server."""
        row = get_db().execute('SELECT * FROM servers WHERE id=?', (server_id,)).fetchone()
        return self._row_to_config(row)

    def get_all_server_ids(self):
        """Return a list of all server IDs (approved and pending)."""
        rows = get_db().execute('SELECT id FROM servers').fetchall()
        return [r['id'] for r in rows]

    def get_servers_list(self, include_pending=False):
        """Get list of all configured servers with their runtime status."""
        if include_pending:
            rows = get_db().execute('SELECT * FROM servers ORDER BY created').fetchall()
        else:
            rows = get_db().execute(
                'SELECT * FROM servers WHERE approved=1 ORDER BY created'
            ).fetchall()

        servers = []
        for row in rows:
            server_id = row['id']
            server_config = self._row_to_config(row)

            instance = self.servers.get(server_id)
            is_running = instance is not None and instance.is_running()
            status = self.status_of(server_id)

            port = self.get_server_port(server_id)

            server_dir = Path(server_config.get('serverPath', ''))
            managed = self._read_managed_conf(server_dir) if server_dir.exists() else {}

            engine_from_conf = managed.get('Engine') or server_config.get('serverType')
            version_from_conf = managed.get('Version') or server_config.get('version')
            if engine_from_conf and engine_from_conf.lower() == 'imported':
                engine_from_conf = managed.get('Engine') or None

            servers.append({
                'id':         server_id,
                'name':       server_config.get('name', 'Unnamed Server'),
                'serverPath': server_config.get('serverPath', ''),
                'executable': server_config.get('executable', 'server.jar'),
                'javaArgs':   server_config.get('javaArgs', DEFAULT_JAVA_ARGS),
                'autoStart':  server_config.get('autoStart', False),
                'serverType': engine_from_conf,
                'version':    version_from_conf,
                'owner':      server_config.get('owner'),
                'created':    server_config.get('created'),
                'approved':   server_config.get('approved', True),
                'running':    is_running,
                'status':     status,
                'port':       port,
                'category':   server_config.get('category', 'unmodded'),
                'memoryLimitMb':   server_config.get('memoryLimitMb', 0),
                'cpuLimitPercent': server_config.get('cpuLimitPercent', 0),
                'limitAction':     server_config.get('limitAction', 'warn'),
                'autoRestart':     server_config.get('autoRestart', False),
                'restartAttempts': server_config.get('restartAttempts', 3),
            })
        return servers

    def get_pending_servers(self):
        """Get list of servers pending approval."""
        rows = get_db().execute(
            'SELECT * FROM servers WHERE approved=0 ORDER BY created'
        ).fetchall()
        return [
            {
                'id':      r['id'],
                'name':    r['name'],
                'type':    r['server_type'],
                'owner':   r['owner'],
                'created': r['created'],
            }
            for r in rows
        ]

    def approve_server(self, server_id):
        """Approve a pending server."""
        conn = get_db()
        result = conn.execute('UPDATE servers SET approved=1 WHERE id=?', (server_id,))
        conn.commit()
        return result.rowcount > 0

    def reject_server(self, server_id):
        """Reject (delete) a pending server. False if there is no such server
        or it has already been approved — those go through the delete route."""
        config = self.get_server_config(server_id)
        if not config or config['approved']:
            return False
        return self.delete_server(server_id)

    def create_server(self, name, server_path='', executable='server.jar',
                      java_args=DEFAULT_JAVA_ARGS, server_type=None, version=None,
                      owner=None, approved=True, category='unmodded', port=None,
                      memory_limit_mb=0, cpu_limit_percent=0, limit_action='warn',
                      auto_restart=False, restart_attempts=3):
        """Create a new server configuration.

        The resource-limit and auto-restart arguments (issue #40) all default to
        the panel-wide "off" values, so an existing caller that does not pass
        them creates an unrestricted server exactly as before.
        """
        server_id = str(uuid.uuid4())[:8]

        server_dir = Path(server_path) if server_path else SERVERS_DIR / server_id
        server_dir.mkdir(parents=True, exist_ok=True)

        is_bedrock = category == 'bedrock'
        is_modded = category == 'modded'
        engine_name = 'Vanilla'
        if is_bedrock:
            engine_name = 'Bedrock'
        elif is_modded and server_type:
            engine_name = server_type.title()

        self._create_managed_conf(server_dir, server_id, name, engine=engine_name,
                                  owner=owner, version=version, port=port)
        self._ensure_canned_commands_conf(server_dir)

        conn = get_db()
        conn.execute(
            '''INSERT INTO servers
               (id, name, server_path, executable, java_args, server_type, version,
                owner, auto_start, approved, category, created,
                memory_limit_mb, cpu_limit_percent, limit_action,
                auto_restart, restart_attempts)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (server_id, name, str(server_dir), executable, java_args,
             server_type, version, owner, 1 if approved else 0,
             category, datetime.now().isoformat(),
             _clamp_memory_limit(memory_limit_mb), _clamp_cpu_limit(cpu_limit_percent),
             _clamp_limit_action(limit_action),
             1 if auto_restart else 0, _clamp_restart_attempts(restart_attempts))
        )
        conn.commit()
        return server_id

    def update_server(self, server_id, **kwargs):
        """Update server configuration fields."""
        row = get_db().execute('SELECT * FROM servers WHERE id=?', (server_id,)).fetchone()
        if row is None:
            return False

        category = kwargs.get('category', row['category'])
        kwargs['executable'] = 'server.sh' if category == 'bedrock' else 'server.jar'

        # Build dynamic SET clause for provided kwargs
        col_map = {
            'name': 'name', 'serverPath': 'server_path', 'executable': 'executable',
            'javaArgs': 'java_args', 'serverType': 'server_type', 'version': 'version',
            'owner': 'owner', 'autoStart': 'auto_start', 'approved': 'approved',
            'category': 'category',
            'memoryLimitMb': 'memory_limit_mb', 'cpuLimitPercent': 'cpu_limit_percent',
            'limitAction': 'limit_action', 'autoRestart': 'auto_restart',
            'restartAttempts': 'restart_attempts',
        }
        # Anything the client can PUT is clamped here rather than at the route,
        # so every writer (routes, template deploy, API) gets the same bounds.
        sanitizers = {
            'memoryLimitMb': _clamp_memory_limit,
            'cpuLimitPercent': _clamp_cpu_limit,
            'limitAction': _clamp_limit_action,
            'restartAttempts': _clamp_restart_attempts,
        }
        sets, values = [], []
        for k, v in kwargs.items():
            col = col_map.get(k)
            if col:
                if k in sanitizers:
                    v = sanitizers[k](v)
                sets.append(f'{col}=?')
                values.append(1 if v is True else (0 if v is False else v))
        if not sets and 'publicModsDownload' not in kwargs:
            return True
        if sets:
            values.append(server_id)
            conn = get_db()
            conn.execute(f'UPDATE servers SET {", ".join(sets)} WHERE id=?', values)
            conn.commit()

        server_config = self.get_server_config(server_id)
        # What the panel itself does about a crash or an overrun applies to a
        # running server at once; the caps are part of how it was launched.
        instance = self.servers.get(server_id)
        if instance is not None:
            instance.auto_restart = server_config['autoRestart']
            instance.restart_attempts = server_config['restartAttempts']
            instance.limit_action = server_config['limitAction']
        server_dir = Path(server_config.get('serverPath', ''))
        managed_conf_path = server_dir / 'managed.conf'
        if managed_conf_path.exists():
            managed_config = self._read_managed_conf(server_dir)
            if 'category' in kwargs:
                managed_config.pop('Modded', None)
            if 'autoStart' in kwargs:
                managed_config['AutoStart'] = 'true' if kwargs['autoStart'] else 'false'
            if 'publicModsDownload' in kwargs:
                managed_config['PublicModsDownload'] = 'true' if kwargs['publicModsDownload'] else 'false'
            self._write_managed_conf(server_dir, managed_config)
        return True

    def delete_server(self, server_id, delete_files=False):
        """
        Delete a server configuration (and optionally its files).

        Returns False for an unknown server. Raises if deleteFiles was asked
        for and the directory could not be removed; the row is kept then, so
        the server stays visible and the delete can be retried.

        Side effects:
            Stops the server and waits for it to exit first — a server still
            saving would recreate files behind the delete. Also drops its
            in-memory schedules; the rows behind them go with the server's.
        """
        config = self.get_server_config(server_id)
        if config is None:
            return False

        self.pending_restarts.discard(server_id)
        with self.maintenance(server_id, 'its deletion'):
            self.stop_and_wait(server_id)
            self.servers.pop(server_id, None)

            server_path = Path(config['serverPath'])
            if delete_files:
                if server_path.exists():
                    try:
                        shutil.rmtree(server_path)
                    except OSError as e:
                        raise Exception(f'Could not delete the server files: {e}')
            else:
                try:
                    (server_path / 'managed.conf').unlink(missing_ok=True)
                except OSError as e:
                    print(f"Error removing managed.conf: {e}")

            conn = get_db()
            conn.execute('DELETE FROM servers WHERE id=?', (server_id,))
            conn.commit()

        for scheduler, prefix in ((backup_scheduler.scheduler, f'backup_{server_id}'),
                                  (task_scheduler.scheduler, f'task_{server_id}_'),
                                  (message_scheduler.scheduler, f'msg_{server_id}_')):
            for job in scheduler.get_jobs():
                if job.id.startswith(prefix):
                    try:
                        scheduler.remove_job(job.id)
                    except Exception:
                        pass  # finished in the meantime
        return True
    
    # Required fields for managed.conf
    MANAGED_CONF_REQUIRED_FIELDS = [
        'ManagedBy',
        'ServerId',
        'ServerName',
        'Engine',
        'Version',
        'Port',
        'Owner',
        'AutoStart',
        'CreatedAt',
        'EULAAccepted',
    ]
    
    def _create_managed_conf(self, server_dir, server_id, name, engine=None, owner=None, version=None, port=None, auto_start=False):
        """Create or update the managed.conf file for a server"""
        managed_conf_path = Path(server_dir) / 'managed.conf'
        
        # Determine engine based on category
        if engine is None:
            engine = 'Vanilla'
        
        # Version is now required - default to 'Unknown' if not provided
        if not version:
            version = 'Unknown'
        
        # Port defaults to 25565 if not provided
        if not port:
            port = '25565'
        
        config = {
            'ManagedBy': 'MServer',
            'ServerId': server_id,
            'ServerName': name,
            'Engine': engine,
            'Version': version,
            'Port': str(port),
            'Owner': owner or 'admin',
            'AutoStart': 'true' if auto_start else 'false',
            'CreatedAt': datetime.now().isoformat(),
            'EULAAccepted': 'false',
            'LastStarted': '',
            'PublicVisible': 'true'
        }
        
        # If file exists, preserve existing settings
        if managed_conf_path.exists():
            existing = self._read_managed_conf(server_dir)
            config.update(existing)
            config['ServerId'] = server_id  # Always update these
            config['ServerName'] = name
            if engine:
                config['Engine'] = engine
            if owner:
                config['Owner'] = owner
            # Remove deprecated Modded field if present
            config.pop('Modded', None)
        
        self._write_managed_conf(server_dir, config)
    
    def _read_managed_conf(self, server_dir):
        """Read the managed.conf file"""
        managed_conf_path = Path(server_dir) / 'managed.conf'
        config = {}
        if managed_conf_path.exists():
            try:
                with open(managed_conf_path, 'r') as f:
                    for line in f:
                        line = line.strip()
                        if '=' in line and not line.startswith('#'):
                            key, value = line.split('=', 1)
                            config[key.strip()] = value.strip()
            except Exception:
                pass
        return config
    
    def _write_managed_conf(self, server_dir, config):
        """Write the managed.conf file"""
        managed_conf_path = Path(server_dir) / 'managed.conf'
        try:
            with open(managed_conf_path, 'w') as f:
                f.write("# MServer Managed Server Configuration\n")
                f.write("# Do not edit this file manually unless you know what you're doing\n\n")
                for key, value in config.items():
                    f.write(f"{key}={_one_line(value)}\n")
        except Exception as e:
            print(f"Error writing managed.conf: {e}")
    
    def validate_managed_conf(self, server_id):
        """
        Validate that managed.conf has all required fields.
        Returns (is_valid, missing_fields) tuple.
        """
        server_config = self.get_server_config(server_id)
        if not server_config:
            return False, ['Server not found']
        
        server_dir = Path(server_config.get('serverPath', ''))
        managed_conf_path = server_dir / 'managed.conf'
        
        if not managed_conf_path.exists():
            return False, ['managed.conf file not found']
        
        config = self._read_managed_conf(server_dir)
        
        missing_fields = []
        for field in self.MANAGED_CONF_REQUIRED_FIELDS:
            if field not in config or not config[field]:
                missing_fields.append(field)
        
        return len(missing_fields) == 0, missing_fields
    
    def is_managed(self, server_id):
        """Check if a server has a managed.conf file"""
        server_config = self.get_server_config(server_id)
        if not server_config:
            return False
        
        server_dir = Path(server_config.get('serverPath', ''))
        managed_conf_path = server_dir / 'managed.conf'
        return managed_conf_path.exists()
    
    def enable_management(self, server_id):
        """Create managed.conf for an existing server that doesn't have one"""
        server_config = self.get_server_config(server_id)
        if not server_config:
            return False, "Server not found"
        
        server_dir = Path(server_config.get('serverPath', ''))
        if not server_dir.exists():
            return False, "Server directory not found"
        
        # Check if already managed
        managed_conf_path = server_dir / 'managed.conf'
        if managed_conf_path.exists():
            return True, "Server is already managed"
        
        # Create managed.conf
        name = server_config.get('name', 'Unknown Server')
        category = server_config.get('category', 'unmodded')
        is_modded = category == 'modded'
        is_bedrock = category == 'bedrock'
        server_type = server_config.get('serverType', '')
        owner = server_config.get('owner', 'admin')
        version = server_config.get('version', 'Unknown')  # Default to 'Unknown' if not set
        
        # Determine engine name
        engine_name = 'Vanilla'
        if is_bedrock:
            engine_name = 'Bedrock'
        elif is_modded and server_type:
            engine_name = server_type.title()
        
        # Get port from server.properties if available
        port = self.get_server_port(server_id)
        
        self._create_managed_conf(server_dir, server_id, name, engine=engine_name, owner=owner, version=version, port=port)
        
        return True, "Management enabled"
    
    @staticmethod
    def _eula_txt_accepted(server_dir):
        """True if the server's own eula.txt carries eula=true.

        This is what the JVM actually enforces, so it is the authority for a
        server the panel did not create — an imported one, or one whose operator
        edited eula.txt by hand — where managed.conf has no EULAAccepted at all."""
        eula_path = Path(server_dir) / 'eula.txt'
        try:
            for line in eula_path.read_text(errors='ignore').splitlines():
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                key, _, value = line.partition('=')
                if key.strip().lower() == 'eula':
                    return value.strip().lower() == 'true'
        except OSError:
            return False
        return False

    def check_eula_accepted(self, server_id):
        """Check if EULA has been accepted for a server"""
        server_config = self.get_server_config(server_id)
        if not server_config:
            return False

        server_dir = Path(server_config.get('serverPath', ''))
        managed_conf = self._read_managed_conf(server_dir)
        if managed_conf.get('EULAAccepted', 'false').lower() == 'true':
            return True
        return self._eula_txt_accepted(server_dir)

    def accept_eula(self, server_id):
        """Accept the EULA for a server"""
        server_config = self.get_server_config(server_id)
        if not server_config:
            return False, "Server not found"
        
        server_dir = Path(server_config.get('serverPath', ''))
        
        # Update managed.conf
        managed_conf = self._read_managed_conf(server_dir)
        managed_conf['EULAAccepted'] = 'true'
        managed_conf['EULAAcceptedAt'] = datetime.now().isoformat()
        self._write_managed_conf(server_dir, managed_conf)
        
        # Create/update eula.txt
        eula_path = server_dir / 'eula.txt'
        try:
            with open(eula_path, 'w') as f:
                f.write("# By setting this to TRUE, you agree to the Minecraft EULA\n")
                f.write("# https://aka.ms/MinecraftEULA\n")
                f.write("eula=true\n")
            return True, "EULA accepted"
        except Exception as e:
            return False, f"Failed to write eula.txt: {e}"
    
    def import_server_from_zip(self, name, zip_path, java_args=DEFAULT_JAVA_ARGS,
                               executable_name=None, owner=None, approved=True,
                               category='unmodded', port=None, engine=None):
        """
        Extract a ZIP of an existing server directory into a new managed one.

        Args:
            name: Display name; blank takes the ServerName of the archive's
                own managed.conf.
            zip_path: Path to the uploaded archive. Not consumed — the caller
                owns its cleanup.
            java_args: Launch arguments for the new server row.
            executable_name: JAR inside the archive to use. Ignored if it is
                missing or not a .jar; auto-detection then takes over.
            owner: User id recorded as the owner, in both the DB row and
                managed.conf.
            approved: False writes the row unapproved (server exists on disk
                but cannot be started until an admin approves it).
            category: 'unmodded', 'modded' or 'bedrock'.
            port: Port to run on; None keeps the one in the archive's
                server.properties. See settle_port() for what happens when
                another server has it.
            engine: Engine label for a fresh managed.conf; when omitted it is
                guessed from category. Unused if the archive has one.

        Returns:
            (True, server_id) on success, (False, error_message) on failure.
            Never raises.

        Side effects:
            Creates servers/<new-id>/ and extracts into it via
            safe_extractall(), which rejects traversal, absolute and symlink
            members. Flattens a single wrapping directory when the archive
            was zipped with its folder. Renames the detected JAR to
            server.jar (the panel's fixed name), preferring an explicit
            executable_name, then a known name such as paper.jar, then any
            'server'/'paper'-ish JAR. Reuses the archive's managed.conf when
            present — re-stamping ServerId/Owner and taking its ServerName
            and Version — otherwise writes a new one. Inserts the servers
            row with server_type='imported' and commits. On any failure the
            whole new directory is removed, so a partial import leaves
            nothing behind.
        """
        server_id = str(uuid.uuid4())[:8]
        server_dir = SERVERS_DIR / server_id

        try:
            server_dir.mkdir(parents=True, exist_ok=True)

            with zipfile.ZipFile(zip_path, 'r') as zipf:
                # Rejects path-traversal/absolute/symlink members and verifies
                # every member resolves inside server_dir before extracting.
                safe_extractall(zipf, server_dir)

            shutil.rmtree(server_dir / '__MACOSX', ignore_errors=True)
            entries = list(server_dir.iterdir())
            if len(entries) == 1 and entries[0].is_dir():
                # Renamed first: the folder may contain an entry of its own name.
                wrapper = entries[0].rename(server_dir / f'.import-{server_id}')
                for item in wrapper.iterdir():
                    item.rename(server_dir / item.name)
                wrapper.rmdir()

            is_bedrock = category == 'bedrock'
            found_jar = None
            # A plain file name only: joined to server_dir, a path would let the
            # rename below take a file from anywhere the panel can write.
            if executable_name and Path(executable_name).name == executable_name:
                target = server_dir / executable_name
                if target.is_file() and target.suffix == '.jar':
                    found_jar = target

            if not found_jar and not is_bedrock:
                priority_names = ['server.jar', 'paper.jar', 'purpur.jar', 'folia.jar',
                                  'forge.jar', 'neoforge.jar']
                fallback = None
                for item in server_dir.iterdir():
                    if item.suffix == '.jar' and item.is_file():
                        if item.name in priority_names:
                            found_jar = item
                            break
                        elif ('server' in item.name.lower() or 'paper' in item.name.lower()) and not fallback:
                            fallback = item
                if not found_jar:
                    found_jar = fallback

            if found_jar and found_jar.name != 'server.jar':
                standard_jar = server_dir / 'server.jar'
                if standard_jar.exists():
                    standard_jar.unlink()
                found_jar.rename(standard_jar)

            executable = 'server.sh' if is_bedrock else 'server.jar'
            if is_bedrock:
                binary = server_dir / 'bedrock_server'
                if not binary.is_file():
                    raise ValueError('No bedrock_server found in the archive')
                binary.chmod(0o755)
                launcher = server_dir / 'server.sh'
                if not launcher.exists():
                    launcher.write_text(BEDROCK_LAUNCHER)
                launcher.chmod(0o755)

            managed_conf_path = server_dir / 'managed.conf'
            if managed_conf_path.exists():
                existing_conf = self._read_managed_conf(server_dir)
                existing_conf['ServerId'] = server_id
                if owner:
                    existing_conf['Owner'] = owner
                existing_conf.pop('Modded', None)
                if name:
                    existing_conf['ServerName'] = name
                if engine:
                    existing_conf['Engine'] = engine
                existing_conf.setdefault('Port', port or '25565')
                existing_conf.setdefault('AutoStart', 'false')
                existing_conf.setdefault('LastStarted', '')
                self._write_managed_conf(server_dir, existing_conf)
                imported_name    = existing_conf.get('ServerName') or 'Imported Server'
                imported_version = existing_conf.get('Version', 'Unknown')
            else:
                if not engine:
                    engine = 'Bedrock' if category == 'bedrock' else (
                             'Unknown' if category == 'modded' else 'Vanilla')
                imported_name    = name or 'Imported Server'
                self._create_managed_conf(server_dir, server_id, imported_name,
                                          engine=engine, owner=owner, port=port or '25565')
                imported_version = 'Unknown'

            conn = get_db()
            conn.execute(
                '''INSERT INTO servers
                   (id, name, server_path, executable, java_args, server_type, version,
                    owner, auto_start, approved, category, created)
                   VALUES (?, ?, ?, ?, ?, 'imported', ?, ?, 0, ?, ?, ?)''',
                (server_id, imported_name, str(server_dir), executable, java_args,
                 imported_version, owner, 1 if approved else 0,
                 category, datetime.now().isoformat())
            )
            conn.commit()
            return True, server_id
        except Exception as e:
            if server_dir.exists():
                shutil.rmtree(server_dir)
            return False, str(e)

    def settle_port(self, server_id, requested=None):
        """
        Give a server that arrived with its own server.properties a free port.

        Args:
            requested: Port the user asked for, or None to keep the one in the
                file (the edition's default if it names none).

        Returns:
            A sentence for the user if the server had to be moved to another
            port, else None.

        Side effects:
            Writes the port into server.properties and managed.conf, under
            port_lock so nothing else can claim it in between.
        """
        config = self.get_server_config(server_id)
        server_dir = Path(config['serverPath'])
        is_bedrock = config.get('category') == 'bedrock'
        default = 19132 if is_bedrock else 25565
        with self.port_lock:
            current = self.get_server_ports(server_id)
            wanted = _parse_port(requested) or _parse_port(current.get('server-port')) or default
            used = self.get_all_used_ports(exclude_server_id=server_id)

            # Bedrock binds a second port for IPv6: the next one, or its own.
            if is_bedrock and str(wanted) == current.get('server-port'):
                second = _parse_port(current.get('server-portv6')) or wanted + 1
            else:
                second = wanted + 1
            ports = (wanted, second) if is_bedrock else (wanted,)
            note = None
            if any(str(p) in used for p in ports):
                span = 2 if is_bedrock else 1
                port = next((p for p in range(default, 65536 - span)
                             if not any(str(p + i) in used for i in range(span))), None)
                if port is None:
                    return 'No free port is available. Set one in the server properties.'
                note = f'Port {wanted} is used by another server, so this one was moved to {port}.'
                ports = (port, port + 1)[:span]
            updates = dict(zip(self.BOUND_PORT_KEYS, map(str, ports)))
            if any(current.get(key) != value for key, value in updates.items()):
                _set_properties_keys(server_dir / 'server.properties', updates)
            managed = self._read_managed_conf(server_dir)
            if managed and managed.get('Port') != updates['server-port']:
                managed['Port'] = updates['server-port']
                self._write_managed_conf(server_dir, managed)
        return note

    def register_restored_server(self, server_id, owner=None):
        """
        Give a server directory restored under SERVERS_DIR its servers row.

        The all-servers backup archive holds only the server directories, so
        a server restored onto a panel that has never seen it (a fresh
        install, or one deleted since the backup) has files but no row — and
        the row is what the server list is built from. The row is rebuilt
        from the directory's own managed.conf, the same record the list
        already prefers for Engine/Version.

        Args:
            server_id: Directory name under SERVERS_DIR; kept as the row id so
                the restored managed.conf's ServerId still matches.
            owner: Fallback owner (the restoring user) when managed.conf names
                a user this panel does not have.

        Returns:
            True if a row was inserted, False if the server already had one
            (left untouched) or its directory is missing.

        Side effects:
            Inserts and commits the servers row. Writes a managed.conf when
            the directory has none. javaArgs and the resource limits are not
            in managed.conf, so they come back as the panel defaults.
        """
        server_dir = SERVERS_DIR / server_id
        if not server_dir.is_dir():
            return False
        conn = get_db()
        if conn.execute('SELECT 1 FROM servers WHERE id=?', (server_id,)).fetchone():
            return False

        managed = self._read_managed_conf(server_dir)
        engine = managed.get('Engine', '').strip()
        has_jar = (server_dir / 'server.jar').exists()
        if engine.lower() == 'bedrock' or (not has_jar and (server_dir / 'server.sh').exists()):
            category = 'bedrock'
        elif engine.lower() in ('', 'vanilla'):
            category = 'unmodded'
        else:
            category = 'modded'

        conf_owner = managed.get('Owner')
        if not (conf_owner and user_manager.get_user(conf_owner)):
            conf_owner = owner

        name = managed.get('ServerName') or server_id
        if not managed:
            self._create_managed_conf(
                server_dir, server_id, name, owner=conf_owner,
                engine='Bedrock' if category == 'bedrock' else 'Vanilla')

        conn.execute(
            '''INSERT INTO servers
               (id, name, server_path, executable, java_args, server_type, version,
                owner, auto_start, approved, category, created)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)''',
            (server_id, name, str(server_dir),
             'server.sh' if category == 'bedrock' else 'server.jar',
             DEFAULT_JAVA_ARGS, engine.lower() or None,
             managed.get('Version') or 'Unknown', conf_owner,
             1 if managed.get('AutoStart', '').lower() == 'true' else 0,
             category, managed.get('CreatedAt') or datetime.now().isoformat())
        )
        conn.commit()
        return True

    def start_server(self, server_id):
        """Start a Minecraft server"""
        with self.lock:
            if server_id in self.servers and self.servers[server_id].is_running():
                return False, "Server is already running"
            
            server_config = self.get_server_config(server_id)
            if not server_config:
                return False, "Server configuration not found"

            # A server created under a require_approval policy exists on disk
            # but must not run until an admin approves it. Enforced here, the
            # one place every start funnels through (routes, public API,
            # scheduled tasks, auto-start), rather than per route (issue #100).
            if not server_config.get('approved', True):
                return False, "This server is waiting for admin approval and cannot be started yet."
            if self.shutting_down:
                return False, "The panel is shutting down."
            if server_id in self._maintenance:
                return False, f"This server cannot be started while {self._maintenance[server_id]} is in progress."
            if server_id in self.copying:
                return False, "This server's files are still being copied from the original. Try again when the duplicate task finishes."
            
            server_path = Path(server_config.get('serverPath', ''))
            executable = server_config.get('executable', 'server.jar')
            java_args = server_config.get('javaArgs', DEFAULT_JAVA_ARGS)
            is_bedrock = server_config.get('category') == 'bedrock'
            
            if not server_path.exists():
                return False, "Server path does not exist"
            
            executable_path = server_path / executable
            if not executable_path.exists():
                return False, f"Server executable '{executable}' not found"

            # Without an accepted EULA the JVM prints the notice and exits at once,
            # which looks like a crash in the console (issue #55). Bedrock has no
            # eula.txt, matching the /eula route's exemption.
            if not is_bedrock and not self.check_eula_accepted(server_id):
                return False, "Minecraft EULA has not been accepted for this server. Accept it before starting."

            # Ensure canned_commands.conf exists (create if missing for older servers)
            self._ensure_canned_commands_conf(server_path)

            try:
                # Resource limits and crash handling are read fresh on every
                # start, so editing them takes effect on the next launch without
                # the panel having to touch a live process.
                instance = ServerInstance(
                    server_id, server_path, executable, java_args, is_bedrock=is_bedrock,
                    memory_limit_mb=server_config.get('memoryLimitMb', 0),
                    cpu_limit_percent=server_config.get('cpuLimitPercent', 0),
                    limit_action=server_config.get('limitAction', 'warn'),
                    auto_restart=server_config.get('autoRestart', False),
                    restart_attempts=server_config.get('restartAttempts', 3))
                instance.start()
                self.servers[server_id] = instance
                self.pending_restarts.discard(server_id)
                
                # Update LastStarted in managed.conf
                managed_conf_path = server_path / 'managed.conf'
                if managed_conf_path.exists():
                    managed_config = self._read_managed_conf(server_path)
                    managed_config['LastStarted'] = datetime.now().isoformat()
                    # Also sync Port from server.properties if available
                    port = self.get_server_port(server_id)
                    if port:
                        managed_config['Port'] = port
                    self._write_managed_conf(server_path, managed_config)
                
                return True, "Server started"
            except Exception as e:
                return False, str(e)
    
    def stop_server(self, server_id):
        """Stop a Minecraft server gracefully. For a crashed server waiting to
        be restarted automatically, this cancels the restart instead."""
        with self.lock:
            if server_id in self.pending_restarts:
                self.pending_restarts.discard(server_id)
                instance = self.servers.get(server_id)
                if not instance or not instance.is_running():
                    self.broadcast_status(server_id)
                    return True, "Automatic restart cancelled"
            if server_id not in self.servers:
                return False, "Server is not running"
            
            instance = self.servers[server_id]
            if not instance.is_running():
                del self.servers[server_id]
                return False, "Server is not running"
            
            instance.stop()
            return True, "Server stopping..."

    def restart_server(self, server_id):
        """Restart a server: stop it (if running), wait for the process to exit,
        pause 5s so the stopped state is visible, then start it again. Runs in a
        background thread so the request returns immediately. Returns (True, message)."""
        def _worker():
            self.stop_and_wait(server_id)
            time.sleep(5)
            started, message = self.start_server(server_id)
            if not started:
                print(f"[Restart] Could not start {server_id}: {message}")
        threading.Thread(target=_worker, daemon=True).start()
        return True, "Server restarting"

    def kill_server(self, server_id):
        """Forcefully kill a Minecraft server process"""
        with self.lock:
            self.pending_restarts.discard(server_id)
            if server_id not in self.servers:
                return False, "Server is not running"
            
            instance = self.servers[server_id]
            if not instance.is_running():
                del self.servers[server_id]
                return False, "Server is not running"
            
            instance.kill()
            del self.servers[server_id]
            return True, "Server killed"
    
    def send_command(self, server_id, command):
        """Send a command to a running server"""
        command = command if isinstance(command, str) else ''
        if '\n' in command or '\r' in command:
            return False, "A console command must be a single line."
        if BLOCKED_CONSOLE_COMMANDS.search(command):
            return False, "The 'op'/'deop' commands are blocked from the console — use the Operators tab (or its API) instead."

        if server_id not in self.servers:
            return False, "Server is not running"

        instance = self.servers[server_id]
        if not instance.is_running():
            return False, "Server is not running"
        
        instance.send_command(command)
        return True, "Command sent"
    
    def get_server_port(self, server_id):
        """Get the port number from server.properties"""
        try:
            server_path = self.get_server_path(server_id)
            properties_path = server_path / 'server.properties'
            
            if properties_path.exists():
                with open(properties_path, 'r', encoding='utf-8') as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith('#') and '=' in line:
                            key, value = line.split('=', 1)
                            if key.strip() == 'server-port':
                                # The owner can write anything here, and the
                                # port is shown to others.
                                return value.strip() if _parse_port(value) else None
            return None
        except Exception:
            return None
    
    def get_all_server_ports(self, exclude_server_id=None):
        """Get all server ports currently in use (excluding a specific server if specified)"""
        ports = {}
        for server_id in self.get_all_server_ids():
            if exclude_server_id and server_id == exclude_server_id:
                continue
            port = self.get_server_port(server_id)
            if port:
                ports[server_id] = port
        return ports

    # Every server.properties key that makes a server bind a port. Java only has
    # 'server-port'; Bedrock also binds 'server-portv6', and both are UDP, so a
    # Bedrock server can collide with another server's IPv6 port just as easily
    # as its IPv4 one (issue #44).
    BOUND_PORT_KEYS = ('server-port', 'server-portv6')

    def get_server_ports(self, server_id):
        """Every port this server claims in server.properties, as {key: port}."""
        ports = {}
        try:
            properties_path = self.get_server_path(server_id) / 'server.properties'
            if properties_path.exists():
                with open(properties_path, 'r', encoding='utf-8') as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith('#') and '=' in line:
                            key, value = line.split('=', 1)
                            key, value = key.strip(), value.strip()
                            if key in self.BOUND_PORT_KEYS and value:
                                ports[key] = value
        except Exception:
            pass
        return ports

    def get_all_used_ports(self, exclude_server_id=None):
        """Map every port claimed by any server to the server holding it.

        Unlike get_all_server_ports() (keyed by server, IPv4 only), this is keyed
        by port and covers both bound-port keys, so it answers "is this port
        free?" directly.
        """
        used = {}
        for server_id in self.get_all_server_ids():
            if exclude_server_id and server_id == exclude_server_id:
                continue
            for port in self.get_server_ports(server_id).values():
                used.setdefault(port, server_id)
        return used

    def _ensure_canned_commands_conf(self, server_dir):
        """Create canned_commands.conf in server_dir if it does not already exist."""
        conf_path = Path(server_dir) / 'canned_commands.conf'
        if not conf_path.exists():
            default = {'autoExecute': False, 'commands': []}
            conf_path.write_text(json.dumps(default, indent=2), encoding='utf-8')

    def get_server_path(self, server_id):
        """Get the directory of a specific server.

        Raises LookupError for an id with no servers row. This used to fall
        back to SERVERS_DIR, which made every caller treat the parent of *all*
        servers as this one's directory — a restore or zip job that outlived
        its server then cleared or archived every server (issue #94).
        """
        server_config = self.get_server_config(server_id)
        if not server_config or not server_config.get('serverPath'):
            raise LookupError(f'Server not found: {server_id}')
        return Path(server_config['serverPath'])


class CrashSupervisor:
    """Per-server budget for automatic restarts, over a sliding time window.

    Crash-restarting is only safe while the crash is transient. A server that
    fails on every boot — a broken mod, a corrupt world, a port already taken —
    would otherwise be relaunched forever, burning CPU and filling the log with
    the same failure. So each restart is stamped, stamps older than
    CRASH_WINDOW_SECONDS are forgotten, and once a server has spent its budget
    inside the window the panel stops trying and says so.

    State is deliberately in-memory and keyed by server id rather than held on
    the instance: ServerManager builds a *new* ServerInstance on every start, so
    anything stored on the instance would reset with each restart and the budget
    would never actually run out. It resets on a panel restart, which is the
    right behaviour — that is a new attempt by the operator.
    """

    def __init__(self):
        self._attempts = defaultdict(list)  # server_id -> [epoch seconds]
        self._lock = threading.Lock()

    def register(self, server_id, max_attempts):
        """Charge one restart attempt against a server's budget.

        Returns:
            (allowed, used) — allowed is False when the budget for the current
            window is already spent, in which case the attempt is not recorded.
            used is the number of attempts inside the window including this one.
        """
        now = time.time()
        with self._lock:
            recent = [t for t in self._attempts[server_id] if now - t < CRASH_WINDOW_SECONDS]
            if len(recent) >= max(1, int(max_attempts)):
                self._attempts[server_id] = recent
                return False, len(recent)
            recent.append(now)
            self._attempts[server_id] = recent
            return True, len(recent)

    def reset(self, server_id):
        """Clear a server's history — called once it has proven it stays up."""
        with self._lock:
            self._attempts.pop(server_id, None)

    def used(self, server_id):
        """How many restarts a server has used inside the current window."""
        now = time.time()
        with self._lock:
            recent = [t for t in self._attempts[server_id] if now - t < CRASH_WINDOW_SECONDS]
            self._attempts[server_id] = recent
            return len(recent)


crash_supervisor = CrashSupervisor()


class ServerInstance:
    """Represents a running Minecraft server instance"""
    
    def __init__(self, server_id, server_path, executable, java_args, is_bedrock=False,
                 memory_limit_mb=0, cpu_limit_percent=0, limit_action='warn',
                 auto_restart=False, restart_attempts=3):
        """
        Build the wrapper for one Minecraft server process.

        Args:
            server_id: Id used for the Socket.IO room and DB lookups.
            server_path: The server's directory; also the process's cwd.
            executable: 'server.jar' for Java, 'server.sh' for Bedrock.
            java_args: JVM arguments; ignored for Bedrock.
            is_bedrock: Selects the Bedrock launch and status-detection paths.
            memory_limit_mb: Resident-memory cap in MiB, 0 for unlimited. For
                Java it is also forced into the launch arguments as -Xmx.
            cpu_limit_percent: Share of total host CPU capacity, 0 for
                unlimited; applied as a CPU affinity mask at start().
            limit_action: 'warn' or 'stop' — what a sustained breach does.
            auto_restart: Relaunch the server when it exits without the panel
                asking, or hangs past HANG_RESTART_SECONDS.
            restart_attempts: Auto-restart budget per CRASH_WINDOW_SECONDS.

        No process is started here — construction only sets up state. start()
        spawns the subprocess and the reader/monitor threads. The console ring
        buffer is capped at max_buffer_size lines, which is what a newly
        subscribing client is replayed.
        """
        self.server_id = server_id
        self.server_path = Path(server_path)
        self.executable = executable
        self.java_args = java_args
        self.is_bedrock = is_bedrock
        self.process = None
        self.output_buffer = []
        self.max_buffer_size = 1000
        self.status = ServerStatus.STOPPED
        self.start_time = None
        self.server_port = None
        self._status_monitor_thread = None
        self._stop_status_monitor = False
        self.online_players = {}  # name -> join_time (epoch float)
        self._start_notified = False  # ensure server-start notification fires once per start

        # --- Resource limits and crash handling (issue #40) ---
        self.memory_limit_mb = _clamp_memory_limit(memory_limit_mb)
        self.cpu_limit_percent = _clamp_cpu_limit(cpu_limit_percent)
        self.limit_action = _clamp_limit_action(limit_action)
        self.auto_restart = bool(auto_restart)
        self.restart_attempts = _clamp_restart_attempts(restart_attempts)
        # True once the panel itself asked the process to end. _monitor_process
        # reads it to tell "the operator pressed Stop" from "the server died",
        # which is the whole basis of crash detection — without it every normal
        # shutdown would look like a crash and trigger an auto-restart.
        self._intentional_stop = False
        self._cpu_affinity = None      # cores actually pinned, or None
        self._ps_procs = {}            # pid -> psutil.Process, kept across samples
        self._resource_usage = {}      # last sample, served by get_resource_usage()
        self._breach_samples = 0       # consecutive over-limit samples
        self._breach_notified = False  # one breach alert per lifecycle
        self._unresponsive_since = None
        self._hang_handled = False
        self._was_responsive = False   # port has answered at least once this lifecycle
        self._probe_host = None        # address the readiness probe connects to
    
    def start(self):
        """Start the server process"""
        # Clear the output buffer on start for fresh logs
        self.output_buffer = []
        self.online_players = {}
        self._start_notified = False
        self.status = ServerStatus.STARTING
        self.start_time = time.time()
        self.server_port = None  # Will be read from properties
        # Per-lifecycle limit/crash state, reset so a relaunched instance does
        # not inherit the previous run's breach counters.
        self._intentional_stop = False
        self._ps_procs = {}
        self._resource_usage = {}
        self._breach_samples = 0
        self._breach_notified = False
        self._unresponsive_since = None
        self._hang_handled = False
        self._was_responsive = False   # port has answered at least once this lifecycle
        self._probe_host = None        # address the readiness probe connects to

        # Set environment
        env = os.environ.copy()
        env.pop('SECRET_KEY', None)  # signs panel sessions; no business of a plugin
        env['PYTHONUNBUFFERED'] = '1'
        
        if self.is_bedrock:
            # Bedrock server: run the server.sh wrapper script
            executable_path = self.server_path / self.executable
            upgrade_bedrock_launcher(executable_path)
            # The launcher execs this binary, and neither an upload nor an
            # archive made elsewhere is sure to have kept its execute bit.
            binary = self.server_path / 'bedrock_server'
            if binary.is_file() and not os.access(binary, os.X_OK):
                binary.chmod(binary.stat().st_mode | 0o755)
            args = ['bash', str(executable_path)]
        else:
            # Java server: run java -jar. A configured memory cap is folded into
            # the JVM heap flags here — -Xmx is the only hard memory limit the
            # panel can impose without root, so it wins over the operator's args.
            launch_args = _apply_memory_limit_to_java_args(self.java_args, self.memory_limit_mb)
            args = [JAVA_BINARY] + launch_args.split() + ['-jar', self.executable, 'nogui']
        
        self.process = subprocess.Popen(
            args,
            cwd=str(self.server_path),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,  # Merge stderr into stdout for unified output
            text=False,  # Use binary mode for better control
            bufsize=0,  # Unbuffered
            env=env
        )

        self._apply_cpu_affinity()

        # Start threads
        threading.Thread(target=self._read_output_unbuffered, daemon=True).start()
        threading.Thread(target=self._monitor_process, daemon=True).start()
        
        # Start status monitoring
        self._stop_status_monitor = False
        self._status_monitor_thread = threading.Thread(target=self._monitor_status, daemon=True)
        self._status_monitor_thread.start()
        
        # Broadcast initial status
        self._broadcast({'type': 'status', 'serverId': self.server_id, 'status': self.status.value, 'running': True})
    
    def _read_output_unbuffered(self):
        """
        Stream the server process's stdout to subscribers. Thread body.

        Reads the raw fd rather than iterating the pipe, because Python's
        line iteration blocks until a full line arrives — a Minecraft server
        writes a prompt-like partial line and pauses, which would otherwise
        leave the console looking frozen. Takes no arguments and returns
        nothing; runs until the process exits.

        How it batches: select() with a 0.01s timeout, then complete lines
        are flushed immediately, while a trailing partial line is only sent
        once it exceeds 100 bytes or 0.1s has passed since the last partial
        flush — enough to show progress without emitting one message per
        character. Any output still buffered after the process exits is
        flushed at the end. Decoding is UTF-8 with replacement, falling back
        to latin-1, so a mod logging non-UTF-8 bytes cannot kill the reader.

        Side effects:
            For every chunk: broadcasts an 'output' message to the server's
            Socket.IO room, appends to the instance's console ring buffer
            (what a newly-subscribing client is replayed), and — for complete
            lines only — runs _parse_player_events(), which is what maintains
            the online-player list and the Bedrock XUID cache. A partial line
            is not parsed, so events are never matched against half a line.
            An unexpected exception is reported to the room as an 'error'
            message and ends the stream; the process itself keeps running.
        """
        try:
            buffer = b''
            fd = self.process.stdout.fileno()
            last_partial_send = 0
            
            while self.process.poll() is None:
                # Use select to check if data is available (timeout 0.01s for faster response)
                ready, _, _ = select.select([fd], [], [], 0.01)
                
                if ready:
                    # Data is available, read it
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        # stdout closed while the process lives on; select()
                        # would report it ready forever.
                        self.process.wait()
                    if chunk:
                        buffer += chunk
                        
                        # Process all complete lines in the buffer
                        while b'\n' in buffer:
                            line_bytes, buffer = buffer.split(b'\n', 1)
                            line_bytes += b'\n'
                            try:
                                line = line_bytes.decode('utf-8', errors='replace')
                            except:
                                line = line_bytes.decode('latin-1', errors='replace')
                            self._broadcast({'type': 'output', 'data': line, 'serverId': self.server_id})
                            self._add_to_buffer(line)
                            self._parse_player_events(line)
                            last_partial_send = 0  # Reset partial send timer
                        
                        # Send partial line only if:
                        # 1. Buffer has content AND
                        # 2. Either buffer is large (>100 bytes) OR 0.1s has passed since last partial send
                        # This prevents sending every single character while still showing progress
                        current_time = time.time()
                        if buffer and (len(buffer) > 100 or (last_partial_send and current_time - last_partial_send > 0.1)):
                            try:
                                line = buffer.decode('utf-8', errors='replace')
                            except:
                                line = buffer.decode('latin-1', errors='replace')
                            self._broadcast({'type': 'output', 'data': line, 'serverId': self.server_id})
                            self._add_to_buffer(line)
                            buffer = b''
                            last_partial_send = current_time
            
            # Read any remaining output after process exits
            remaining = buffer + (self.process.stdout.read() or b'')
            for line_bytes in remaining.splitlines(keepends=True):
                line = line_bytes.decode('utf-8', errors='replace')
                self._broadcast({'type': 'output', 'data': line, 'serverId': self.server_id})
                self._add_to_buffer(line)
        except Exception as e:
            self._broadcast({'type': 'error', 'data': f'Stream error: {str(e)}\n', 'serverId': self.server_id})
    
    def _monitor_process(self):
        """Monitor the process and notify when it exits.

        Thread body; returns when the process does. An exit the panel did not
        ask for is a crash: _intentional_stop is set by stop()/kill() and by the
        limit and hang handlers, so anything reaching here with it still False
        ended on its own — a JVM failure, an OOM kill, or an in-game /stop.
        """
        if self.process:
            self.process.wait()
            code = self.process.returncode
            crashed = not self._intentional_stop
            self._stop_status_monitor = True
            self.status = ServerStatus.STOPPED
            self.online_players = {}
            self._start_notified = False
            self._broadcast({'type': 'info', 'data': f'Server stopped with code {code}\n', 'serverId': self.server_id})
            # Not self.status: a hung server killed for a restart is 'restarting'.
            server_manager.broadcast_status(self.server_id)
            # Notify subscribers that the server stopped
            try:
                cfg = server_manager.get_server_config(self.server_id)
                sname = cfg.get('name', self.server_id) if cfg else self.server_id
                threading.Thread(
                    target=dispatch_notification,
                    args=('server_stop', {'serverName': sname, 'serverId': self.server_id}),
                    daemon=True
                ).start()
            except Exception:
                pass
            if crashed:
                self._handle_crash(code)

    # ── Resource limits (issue #40) ──────────────────────────────────────────

    def _apply_cpu_affinity(self):
        """Pin the freshly-spawned process to a slice of the host's cores.

        A CPU cap is expressed as a share of total host capacity, which maps
        directly onto a core count — pinning is the one CPU restriction
        available to an unprivileged panel (cgroup quotas need root).

        The slice starts at an offset derived from the server id rather than at
        core 0, so several capped servers spread across the machine instead of
        all contending for the same low-numbered cores, and a given server lands
        on the same cores every launch. Best-effort: sched_setaffinity is
        Linux-only and can be refused, in which case the server still runs
        uncapped and the console says so.
        """
        cores = _cpu_cores_for_limit(self.cpu_limit_percent)
        if not cores or not self.process:
            return
        if not hasattr(os, 'sched_setaffinity'):
            self._note('CPU limit ignored: this platform has no CPU affinity support.')
            return
        total = os.cpu_count() or cores
        offset = int(hashlib.sha256(self.server_id.encode()).hexdigest()[:8], 16) % total
        cpu_set = sorted({(offset + i) % total for i in range(cores)})
        try:
            os.sched_setaffinity(self.process.pid, cpu_set)
            self._cpu_affinity = cpu_set
            self._note(f'CPU limit {self.cpu_limit_percent}% — pinned to '
                       f'{len(cpu_set)}/{total} core(s): {cpu_set}')
        except OSError as e:
            self._note(f'CPU limit could not be applied: {e}')

    def _sample_resources(self):
        """Measure this server's whole process tree and enforce the memory cap.

        Called from the status monitor every RESOURCE_SAMPLE_SECONDS. Sums RSS
        and CPU across the launcher and its children, because a Bedrock server
        runs under a bash wrapper and a Java server may fork helpers — charging
        only the direct child would under-report both.

        psutil.Process objects are cached in self._ps_procs across samples on
        purpose: cpu_percent(interval=None) reports usage *since the previous
        call on that same object*, so a freshly-constructed object always reads
        0.0 and the CPU column would never leave zero.

        Side effects:
            Updates self._resource_usage (what get_resource_usage() serves) and,
            after RESOURCE_BREACH_SAMPLES consecutive readings above the cap
            plus its grace margin, calls _handle_limit_breach().
        """
        try:
            import psutil
        except ImportError:
            return
        if not self.is_running():
            return
        try:
            root = self._ps_procs.get(self.process.pid) or psutil.Process(self.process.pid)
            live = {self.process.pid: root}
            for child in root.children(recursive=True):
                live[child.pid] = self._ps_procs.get(child.pid) or child
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            return
        self._ps_procs = live

        rss = 0
        cpu = 0.0
        for proc in live.values():
            try:
                rss += proc.memory_info().rss
                cpu += proc.cpu_percent(interval=None)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue

        total_cores = os.cpu_count() or 1
        self._resource_usage = {
            'memoryBytes': rss,
            'memoryMb': round(rss / (1024 * 1024), 1),
            # Host share, to match how cpu_limit_percent is defined. psutil sums
            # across cores, so a process using two full cores on an 8-core box
            # reads 200% here and 25% after the divide.
            'cpuPercent': round(cpu / total_cores, 1),
            'cpuPercentOfCores': round(cpu, 1),
            'processes': len(live),
            'sampled': datetime.now().isoformat(),
        }

        if not self.memory_limit_mb:
            return
        threshold = self.memory_limit_mb * (1024 * 1024) * (1 + RESOURCE_MEMORY_GRACE_PERCENT / 100.0)
        if rss > threshold:
            self._breach_samples += 1
            if self._breach_samples >= RESOURCE_BREACH_SAMPLES:
                self._breach_samples = 0
                self._handle_limit_breach(rss)
        else:
            self._breach_samples = 0

    def _handle_limit_breach(self, rss_bytes):
        """React to a sustained memory overrun: always warn, optionally stop.

        'stop' marks the shutdown as intentional first, so the crash detector
        does not then treat the panel's own enforcement as a crash and restart
        straight back into the same overrun.
        """
        used_mb = round(rss_bytes / (1024 * 1024))
        message = (f'Memory limit exceeded: using {used_mb} MB against a '
                   f'{self.memory_limit_mb} MB cap '
                   f'(+{RESOURCE_MEMORY_GRACE_PERCENT}% grace).')
        self._note(message)
        if not self._breach_notified:
            self._breach_notified = True
            self._alert_owner_and_admins('Server over its memory limit', message)
        if self.limit_action == 'stop':
            self._note('Limit action is "stop" — stopping the server.')
            self._intentional_stop = True
            try:
                server_manager.stop_server(self.server_id)
            except Exception as e:
                self._note(f'Failed to stop server after limit breach: {e}')

    def get_resource_usage(self):
        """Return the last resource sample alongside this server's configured caps."""
        return {
            'usage': dict(self._resource_usage),
            'limits': {
                'memoryLimitMb': self.memory_limit_mb,
                'cpuLimitPercent': self.cpu_limit_percent,
                'limitAction': self.limit_action,
                'cpuAffinity': self._cpu_affinity,
                'hostCores': os.cpu_count() or 0,
            },
            'autoRestart': self.auto_restart,
            'restartAttempts': self.restart_attempts,
        }

    # ── Crash detection and automatic restart (issue #40) ────────────────────

    def _note(self, text):
        """Write a [MServer] line to this server's console stream and buffer."""
        line = f'[MServer] {text}\n'
        try:
            self._broadcast({'type': 'info', 'data': line, 'serverId': self.server_id})
            self._add_to_buffer(line)
        except Exception:
            pass

    def _server_name(self):
        """Best-effort display name for notifications; falls back to the id."""
        try:
            cfg = server_manager.get_server_config(self.server_id)
            return cfg.get('name', self.server_id) if cfg else self.server_id
        except Exception:
            return self.server_id

    def _alert_owner_and_admins(self, title, message):
        """Raise an in-app notification for this server's owner and for admins.

        Fully guarded and fire-and-forget: this runs on monitor threads where an
        exception would kill crash detection for the server.
        """
        def _send():
            try:
                name = self._server_name()
                full_title = f'{title} — {name}'
                notification_manager.notify_admins(
                    'system', full_title, message,
                    ref_type='server', ref_id=self.server_id)
                cfg = server_manager.get_server_config(self.server_id)
                owner = cfg.get('owner') if cfg else None
                if owner:
                    # notify_admins already covered the owner if they are one.
                    user = user_manager.get_user_by_id(owner)
                    if user and not group_manager.is_admin_group(user.get('groupId')):
                        notification_manager.create(
                            owner, 'system', full_title, message,
                            ref_type='server', ref_id=self.server_id)
            except Exception as e:
                app.logger.error(f'[Crash] Alert dispatch failed for {self.server_id}: {e}')
        threading.Thread(target=_send, daemon=True).start()

    def _handle_crash(self, exit_code):
        """Record an unrequested exit and, when configured, restart the server.

        Called from _monitor_process once the process has gone. Note what counts
        as a crash: any exit the panel did not initiate, including a `/stop`
        typed in-game. The panel is the lifecycle authority here, and a server
        with auto-restart on is one the operator has asked to stay up.

        Side effects:
            Writes a console line, fires the 'server_crash' notification event
            (email/webhook/in-game message triggers), alerts the owner and
            admins, fails any rollback point still waiting on this server to
            prove healthy, and — if auto-restart is on and the crash budget is
            not spent — relaunches after CRASH_RESTART_DELAY_SECONDS.
        """
        uptime = int(time.time() - self.start_time) if self.start_time else 0
        detail = f'exited unexpectedly with code {exit_code} after {uptime}s'
        self._note(f'Crash detected — {detail}.')

        name = self._server_name()
        threading.Thread(
            target=dispatch_notification,
            args=('server_crash', {'serverName': name, 'serverId': self.server_id,
                                   'exitCode': exit_code, 'uptime': uptime}),
            daemon=True
        ).start()

        # A change guarded by a rollback point is the prime suspect for a server
        # that will not stay up; flag it so the operator is offered the undo.
        try:
            rollback_manager.mark_crashed(self.server_id, detail)
        except Exception as e:
            app.logger.error(f'[Crash] Rollback bookkeeping failed for {self.server_id}: {e}')

        if not self.auto_restart:
            self._alert_owner_and_admins(
                'Server crashed', f'"{name}" {detail}. Automatic restart is off.')
            return

        allowed, used = crash_supervisor.register(self.server_id, self.restart_attempts)
        if not allowed:
            self._note(f'Automatic restart giving up: {used} restarts already used in the '
                       f'last {CRASH_WINDOW_SECONDS // 60} minutes.')
            self._alert_owner_and_admins(
                'Server crash loop',
                f'"{name}" {detail}. It has been restarted {used} time(s) in the last '
                f'{CRASH_WINDOW_SECONDS // 60} minutes, which is its whole budget, so '
                f'automatic restart has stopped. Start it by hand once the cause is fixed.')
            return

        self._note(f'Automatic restart in {CRASH_RESTART_DELAY_SECONDS}s '
                   f'(attempt {used} of {self.restart_attempts}).')
        self._alert_owner_and_admins(
            'Server crashed — restarting',
            f'"{name}" {detail}. Restarting automatically (attempt {used} of '
            f'{self.restart_attempts}).')
        server_manager.pending_restarts.add(self.server_id)
        server_manager.broadcast_status(self.server_id)
        threading.Thread(target=self._delayed_restart, args=(CRASH_RESTART_DELAY_SECONDS,),
                         daemon=True).start()

    def _delayed_restart(self, delay):
        """Sleep out the cool-down, then ask the manager to start this server again.

        The delay lets the listening port and any world lock file clear before
        the next launch. Skips the restart if something else already started the
        server in the meantime, or if a Stop or Kill cancelled it by taking the
        server out of server_manager.pending_restarts.
        """
        time.sleep(delay)
        try:
            if self.server_id not in server_manager.pending_restarts:
                self._note('Automatic restart cancelled.')
                return
            server_manager.pending_restarts.discard(self.server_id)
            current = server_manager.servers.get(self.server_id)
            if current is not None and current is not self and current.is_running():
                return
            ok, msg = server_manager.start_server(self.server_id)
            if not ok:
                server_manager.broadcast_status(self.server_id)
                self._note(f'Automatic restart failed: {msg}')
                self._alert_owner_and_admins(
                    'Automatic restart failed',
                    f'"{self._server_name()}" could not be restarted: {msg}')
        except Exception as e:
            app.logger.error(f'[Crash] Restart failed for {self.server_id}: {e}')

    def _handle_hang(self):
        """Kill and relaunch a server that has been UNRESPONSIVE for too long.

        Returns True if a kill-and-restart was started, False if nothing was
        done (already handled, or the restart budget is spent) — the caller
        keeps monitoring in that case.

        A live process whose port never opens is stuck, not slow — the status
        monitor has already waited out the startup grace period. The kill is
        flagged intentional so _handle_crash does not also fire and double-count
        the restart, but the attempt is still charged to the same crash budget,
        because a boot-loop that hangs is as damaging as one that crashes.
        """
        if self._hang_handled:
            return False
        self._hang_handled = True
        name = self._server_name()
        detail = (f'unresponsive for over {HANG_RESTART_SECONDS // 60} minute(s) — the '
                  f'process is alive but stopped answering on its port')
        self._note(f'Hang detected — {detail}. Killing and restarting.')

        allowed, used = crash_supervisor.register(self.server_id, self.restart_attempts)
        if not allowed:
            self._note(f'Automatic restart giving up: {used} restarts already used in the '
                       f'last {CRASH_WINDOW_SECONDS // 60} minutes.')
            self._alert_owner_and_admins(
                'Server hung', f'"{name}" is {detail}, and its automatic-restart budget '
                f'is spent. Stop or kill it by hand.')
            return False

        self._alert_owner_and_admins(
            'Server hung — restarting',
            f'"{name}" is {detail}. Restarting automatically (attempt {used} of '
            f'{self.restart_attempts}).')

        def _worker():
            self._intentional_stop = True
            try:
                server_manager.kill_server(self.server_id)
            except Exception as e:
                self._note(f'Failed to kill hung server: {e}')
                return
            server_manager.pending_restarts.add(self.server_id)
            server_manager.broadcast_status(self.server_id)
            self._delayed_restart(CRASH_RESTART_DELAY_SECONDS)
        threading.Thread(target=_worker, daemon=True).start()
        return True

    def _start_health_watch(self):
        """Watch a freshly-started server long enough to call it healthy.

        Started once per lifecycle, on the first transition into RUNNING. If the
        server is still up ROLLBACK_HEALTH_WINDOW_SECONDS later it has survived
        long enough to clear two pieces of bookkeeping: any rollback point still
        waiting on this server is marked verified, and the crash budget is
        reset so an old burst of failures cannot count against a future one.
        A server that dies inside the window leaves both alone — the crash path
        owns that case.
        """
        def _watch():
            deadline = time.time() + ROLLBACK_HEALTH_WINDOW_SECONDS
            while time.time() < deadline:
                time.sleep(2)
                if not self.is_running():
                    return
            try:
                crash_supervisor.reset(self.server_id)
                rollback_manager.mark_healthy(self.server_id)
            except Exception as e:
                app.logger.error(f'[Health] Post-start check failed for {self.server_id}: {e}')
        threading.Thread(target=_watch, daemon=True).start()

    def _parse_player_events(self, line):
        """Parse console output for player join/leave events and update online_players"""
        # Java Minecraft: "[HH:MM:SS] [Server thread/INFO]: PlayerName joined the game"
        # Also handles Paper/Spigot/Folia variants
        join_match = JAVA_JOIN_RE.match(line)
        if join_match:
            name = join_match.group(1)
            self.online_players[name] = time.time()
            self._broadcast({'type': 'player_join', 'serverId': self.server_id, 'player': name})
            self._dispatch_player_event('player_join', name)
            return

        leave_match = JAVA_LEAVE_RE.match(line)
        if leave_match:
            name = leave_match.group(1)
            self.online_players.pop(name, None)
            self._broadcast({'type': 'player_leave', 'serverId': self.server_id, 'player': name})
            self._dispatch_player_event('player_leave', name)
            return

        # Bedrock: "Player connected: PlayerName, xuid: 2535412345678901"
        bedrock_join = re.search(r'Player connected:\s+([^,]+)', line)
        if bedrock_join:
            name = bedrock_join.group(1).strip()
            self._remember_bedrock_xuid(name, line)
            self.online_players[name] = time.time()
            self._broadcast({'type': 'player_join', 'serverId': self.server_id, 'player': name})
            self._dispatch_player_event('player_join', name)
            self._enforce_bedrock_ban(name, line)
            return

        bedrock_leave = re.search(r'Player disconnected:\s+([^,]+)', line)
        if bedrock_leave:
            name = bedrock_leave.group(1).strip()
            self._remember_bedrock_xuid(name, line)
            self.online_players.pop(name, None)
            self._broadcast({'type': 'player_leave', 'serverId': self.server_id, 'player': name})
            self._dispatch_player_event('player_leave', name)

    def _enforce_bedrock_ban(self, name, line):
        """Kick a banned player the moment they connect (issue #82).

        Bedrock has no ban list of its own, so the panel keeps one and enforces
        it here — the panel owns the process and sees every join. Best-effort by
        design and fully guarded: this runs in the console reader thread, where
        an exception would take down console streaming for this server."""
        try:
            if not self.is_bedrock:
                return
            match = re.search(r'xuid:\s*(\d+)', line)
            ban = _bedrock_ban_for(self.server_path, name=name,
                                   xuid=match.group(1) if match else None)
            if not ban:
                return
            target = _safe_bedrock_name(name)
            if not target:
                return
            reason = _safe_console_text(ban.get('reason')) or 'Banned by an operator'
            self.send_command(f'kick "{target}" {reason}')
            notice = f'[MServer] Kicked banned player {name}: {reason}\n'
            self._broadcast({'type': 'output', 'data': notice, 'serverId': self.server_id})
            self._add_to_buffer(notice)
        except Exception:
            pass

    def _remember_bedrock_xuid(self, name, line):
        """Cache the gamertag -> XUID pair carried by a Bedrock connect/disconnect line.

        permissions.json is keyed by XUID and Bedrock exposes no gamertag lookup,
        so this cache is what lets the Operators tab work for a player who isn't
        online. Persisted beside the server so it survives a panel restart."""
        match = re.search(r'xuid:\s*(\d+)', line)
        if not name or not match:
            return
        xuid = match.group(1)
        try:
            cache_file = self.server_path / BEDROCK_XUID_CACHE
            cache = {}
            if cache_file.exists():
                with open(cache_file, 'r', encoding='utf-8') as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    cache = loaded
            if cache.get(name) == xuid:
                return
            cache[name] = xuid
            with open(cache_file, 'w', encoding='utf-8') as f:
                json.dump(cache, f, indent=2)
        except Exception:
            pass

    def _dispatch_start_notification(self):
        """Fire the server-start notification once per start, in a background thread.

        Also the once-per-lifecycle hook for _start_health_watch(), which is what
        eventually marks a rollback point verified and clears the crash budget.
        """
        if self._start_notified:
            return
        self._start_notified = True
        self._start_health_watch()
        try:
            cfg = server_manager.get_server_config(self.server_id)
            sname = cfg.get('name', self.server_id) if cfg else self.server_id
            threading.Thread(
                target=dispatch_notification,
                args=('server_start', {'serverName': sname, 'serverId': self.server_id}),
                daemon=True
            ).start()
        except Exception:
            pass

    def _dispatch_player_event(self, event_type, player_name):
        """Fire player join/leave notification in a background thread."""
        try:
            cfg = server_manager.get_server_config(self.server_id)
            sname = cfg.get('name', self.server_id) if cfg else self.server_id
            threading.Thread(
                target=dispatch_notification,
                args=(event_type, {'serverName': sname, 'serverId': self.server_id, 'player': player_name}),
                daemon=True
            ).start()
        except Exception:
            pass

    def _broadcast(self, data):
        """Push a message to clients subscribed to THIS server's room.

        Emitting globally would leak one server's live console/player events and
        status to every authenticated client (the frontend only filters by
        serverId client-side). Clients join 'server_<id>' on connect/subscribe
        only after the same access check used by the HTTP routes, so scoping the
        emit to that room enforces per-server access on the realtime stream too."""
        socketio.emit('message', data, to=f'server_{self.server_id}', namespace='/')
    
    def _add_to_buffer(self, line):
        """Add line to output buffer"""
        self.output_buffer.append(line)
        if len(self.output_buffer) > self.max_buffer_size:
            self.output_buffer.pop(0)
    
    def _check_tcp_port(self, port, timeout=1):
        """Check if server is responding on TCP port"""
        if not port:
            return False
        try:
            # create_connection resolves the host itself, so an IPv6 server-ip
            # works as well as an IPv4 one.
            with socket.create_connection((self._get_probe_host(), port), timeout=timeout):
                return True
        except Exception:
            return False

    def _get_probe_host(self):
        """Address the readiness probe should connect to.

        'localhost' unless server.properties pins the server to one address
        with server-ip: a server bound to a specific address does not answer on
        localhost, and probing there made it look permanently unresponsive
        (issue #117). Read once per lifecycle.
        """
        if self._probe_host:
            return self._probe_host
        host = 'localhost'
        props_file = self.server_path / 'server.properties'
        try:
            with open(props_file, 'r') as f:
                for line in f:
                    line = line.strip()
                    if line.startswith('server-ip='):
                        value = line.split('=', 1)[1].strip()
                        if value and value not in ('0.0.0.0', '::'):
                            host = value
                        break
        except OSError:
            pass
        self._probe_host = host
        return host
    
    def _get_server_port(self):
        """Extract server port from server.properties"""
        if self.server_port:
            return self.server_port
        
        props_file = self.server_path / 'server.properties'
        if props_file.exists():
            try:
                with open(props_file, 'r') as f:
                    for line in f:
                        line = line.strip()
                        if line.startswith('server-port='):
                            self.server_port = int(line.split('=')[1])
                            return self.server_port
            except Exception:
                pass
        return 25565  # Default Minecraft port
    
    def _monitor_status(self):
        """
        Poll this instance's real state and publish transitions. Thread body.

        Loops every 2s until self._stop_status_monitor is set; takes no
        arguments and returns nothing. The status itself is the output —
        read from self.status and broadcast to subscribers.

        How readiness is decided differs by edition:
            - Java: the server is RUNNING once its TCP port accepts a
              connection, STARTING for the first 30s while it does not, and
              UNRESPONSIVE after that — a live process that never opens its
              port (a crashed world load, a stuck mod) is visibly stuck
              rather than falsely "running".
            - Bedrock: process-liveness only, with a 10s startup grace
              period, because Bedrock answers on UDP and has no equivalent
              cheap readiness check.
        A dead or missing process is STOPPED on either edition.

        Side effects:
            Mutates self.status and emits a 'status' message to the server's
            Socket.IO room on every change (never on an unchanged poll), and
            calls _dispatch_start_notification() on the first transition into
            RUNNING, so a start notification goes out once per lifecycle
            rather than once per poll.

            This loop is also where the two per-server watchdogs run (issue
            #40): every RESOURCE_SAMPLE_SECONDS it calls _sample_resources(),
            which measures the process tree and enforces the memory cap, and on
            Java it tracks how long the port has stayed shut — with
            auto-restart on, a process still unresponsive after
            HANG_RESTART_SECONDS is handed to _handle_hang() and this thread
            returns.
        """
        ticks = 0
        sample_every = max(1, RESOURCE_SAMPLE_SECONDS // 2)  # loop period is 2s
        while not self._stop_status_monitor:
            if self.process is None or self.process.poll() is not None:
                # Process not running
                if self.status != ServerStatus.STOPPED:
                    self.status = ServerStatus.STOPPED
                    self._broadcast({'type': 'status', 'serverId': self.server_id, 'status': self.status.value})
                time.sleep(2)
                continue

            # Process is running, check state
            elapsed = time.time() - self.start_time if self.start_time else 0

            ticks += 1
            if ticks % sample_every == 0:
                try:
                    self._sample_resources()
                except Exception as e:
                    app.logger.error(f'[Limits] Sampling failed for {self.server_id}: {e}')

            # Shutting down: the port closes long before the world is saved, so
            # the readiness checks below would relabel it running/unresponsive.
            if self.status == ServerStatus.STOPPING:
                time.sleep(2)
                continue

            # Bedrock servers: simplified status detection (process-based only)
            # Bedrock uses UDP for queries which is more complex, so we just check if process is running
            if self.is_bedrock:
                if elapsed < 10:
                    # Short startup grace period for Bedrock
                    if self.status != ServerStatus.STARTING:
                        self.status = ServerStatus.STARTING
                        self._broadcast({
                            'type': 'status',
                            'serverId': self.server_id,
                            'status': self.status.value,
                            'running': True
                        })
                else:
                    # Process is running, assume server is ready
                    if self.status != ServerStatus.RUNNING:
                        self.status = ServerStatus.RUNNING
                        self._broadcast({
                            'type': 'status',
                            'serverId': self.server_id,
                            'status': self.status.value,
                            'running': True
                        })
                        self._dispatch_start_notification()
            else:
                # Java servers: TCP port-based detection
                port = self._get_server_port()
                tcp_responsive = self._check_tcp_port(port)
                
                new_status = None
                
                if tcp_responsive:
                    # Server is responding on TCP port
                    if self.status != ServerStatus.RUNNING:
                        new_status = ServerStatus.RUNNING
                elif elapsed < 30:
                    # Within startup grace period
                    if self.status != ServerStatus.STARTING:
                        new_status = ServerStatus.STARTING
                else:
                    # Process running but not responding after 30s
                    if self.status != ServerStatus.UNRESPONSIVE:
                        new_status = ServerStatus.UNRESPONSIVE

                # Hang watchdog: track how long the port has been shut and, with
                # auto-restart on, recycle a process that is alive but stuck.
                # Only a server that was reachable earlier in this lifecycle
                # can be hung; one that never opened its port is still booting.
                if tcp_responsive:
                    self._unresponsive_since = None
                    self._was_responsive = True
                else:
                    if self._unresponsive_since is None and elapsed >= 30:
                        self._unresponsive_since = time.time()
                    if (self.auto_restart and not self._intentional_stop
                            and self._was_responsive and self._unresponsive_since
                            and time.time() - self._unresponsive_since >= HANG_RESTART_SECONDS):
                        # Returns True only when it is about to kill and
                        # relaunch — then this instance is finished. With the
                        # restart budget spent the process stays up, so the
                        # loop has to keep watching it.
                        if self._handle_hang():
                            return

                if new_status and new_status != self.status:
                    self.status = new_status
                    self._broadcast({
                        'type': 'status',
                        'serverId': self.server_id,
                        'status': self.status.value,
                        'running': self.status in [ServerStatus.STARTING, ServerStatus.RUNNING, ServerStatus.UNRESPONSIVE]
                    })
                    # Dispatch server-start notification once per lifecycle
                    if new_status == ServerStatus.RUNNING:
                        self._dispatch_start_notification()
            
            time.sleep(2)  # Check every 2 seconds
    
    def get_status(self):
        """Get current server status"""
        return self.status
    
    def is_running(self):
        """Check if the server is running"""
        return self.process is not None and self.process.poll() is None
    
    def send_command(self, command):
        """Send a command to the server.

        A `stop` typed at the panel console counts as the panel asking the
        server to end, so it is flagged intentional here — otherwise crash
        detection would see the exit as a crash and auto-restart would undo the
        operator's own shutdown. An in-game `/stop` by an op still reads as a
        crash: nothing tells the panel it was deliberate.
        """
        if self.is_running():
            if SELF_STOP_COMMAND.match(command or ''):
                self._intentional_stop = True
            # Write as bytes since we're using binary mode
            self.process.stdin.write((command + '\n').encode('utf-8'))
            self.process.stdin.flush()
    
    def stop(self):
        """Stop the server gracefully by sending 'stop' command"""
        if self.is_running():
            # Flagged before the command goes out: _monitor_process may see the
            # exit the instant the server obeys, and an exit observed with this
            # still False is what crash detection treats as a crash.
            self._intentional_stop = True
            self.status = ServerStatus.STOPPING
            self._broadcast({'type': 'status', 'serverId': self.server_id, 'status': self.status.value, 'running': True})
            self.send_command('stop')
            
            def force_kill():
                time.sleep(STOP_TIMEOUT_SECONDS)
                if self.is_running():
                    self._note(f'Still running {STOP_TIMEOUT_SECONDS}s after stop — killing it.')
                    self.process.kill()
            
            threading.Thread(target=force_kill, daemon=True).start()
    
    def kill(self):
        """Forcefully kill the server process immediately"""
        if self.is_running():
            self._intentional_stop = True
            self.status = ServerStatus.STOPPING
            self._broadcast({'type': 'status', 'serverId': self.server_id, 'status': self.status.value})
            self.process.kill()
            self.process.wait()
            self._stop_status_monitor = True
            self.status = ServerStatus.STOPPED
    
    def get_recent_output(self, lines=100):
        """Get recent output from the buffer"""
        return self.output_buffer[-lines:]


# Initialize server manager
server_manager = ServerManager()

# ---- Auto-start servers after a short delay ----
def _auto_start_servers():
    """Start all servers marked autoStart=True, 15 seconds after the controller launches.

    The delay gives the web server, database, and networking time to fully
    initialise before Minecraft JVMs start competing for CPU.  Servers are
    started sequentially (30-second gap between each) to reduce the CPU spike
    that occurs during JVM initialisation.
    """
    time.sleep(15)
    all_servers = server_manager.get_servers_list(include_pending=False)
    auto_start_ids = [
        s['id'] for s in all_servers
        if s.get('autoStart', False) and s.get('approved', True)
    ]
    if not auto_start_ids:
        return
    print(f"[AutoStart] {len(auto_start_ids)} server(s) queued for auto-start")
    for idx, server_id in enumerate(auto_start_ids):
        name = server_manager.get_server_config(server_id).get('name', server_id)
        success, msg = server_manager.start_server(server_id)
        if success:
            print(f"[AutoStart] Started: {name}")
        else:
            print(f"[AutoStart] Failed to start '{name}': {msg}")
        if idx < len(auto_start_ids) - 1:
            time.sleep(30)

threading.Thread(target=_auto_start_servers, daemon=True).start()
# ------------------------------------------------

# Initialize backup scheduler
backup_scheduler = BackupScheduler()

# Initialize task scheduler
task_scheduler = TaskScheduler(server_manager, socketio)

# Initialize message scheduler
message_scheduler = MessageScheduler(server_manager)

# ==================== Rollback Points (issue #40) ====================

class RollbackManager:
    """Tracks the safety backups the panel takes before a risky change.

    A backup on its own is just a ZIP among other ZIPs. A rollback point is the
    record of what a particular archive was taken *for* — which version the
    server was on, which one it moved to, and whether the server has since
    proven it still works. That record is what turns "restore a backup" into
    one-click undo of a specific change.

    Lifecycle of a point's status:
        pending      the change is applied; the server has not yet run long
                     enough to prove it is fine.
        verified     the server started and stayed up past
                     ROLLBACK_HEALTH_WINDOW_SECONDS (set by
                     ServerInstance._start_health_watch).
        failed       the server crashed before clearing that window (set by
                     ServerInstance._handle_crash). This is the state that
                     offers the operator the undo.
        rolled_back  the archive was restored over the server.
        dismissed    the operator cleared it by hand.

    Points are per-server and never delete the archive they name; removing a
    point only forgets the association.
    """

    OPEN_STATUS = 'pending'

    def create(self, server_id, backup_name, kind='version_change', label='',
               from_version=None, to_version=None, engine=None, created_by=None):
        """Record a new rollback point and return it.

        Any point already 'pending' for this server is superseded — marked
        'verified' with a note — because the newer change is now the thing under
        test, and leaving two open points would make a later crash ambiguous
        about which change to undo. A newer version change also closes any
        'failed' point, whose change it replaces; the point can still be
        rolled back to from the list.
        """
        conn = get_db()
        conn.execute(
            """UPDATE rollback_points
               SET status='verified', detail='Superseded by a newer change', resolved=?
               WHERE server_id=? AND status=?""",
            (datetime.now().isoformat(), server_id, self.OPEN_STATUS))
        if kind == 'version_change':
            conn.execute(
                """UPDATE rollback_points
                   SET status='dismissed', detail='Superseded by a newer change', resolved=?
                   WHERE server_id=? AND status='failed'""",
                (datetime.now().isoformat(), server_id))
        point_id = str(uuid.uuid4())
        conn.execute(
            '''INSERT INTO rollback_points
               (id, server_id, kind, backup_name, label, from_version, to_version,
                engine, status, created, created_by)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
            (point_id, server_id, kind, backup_name, label or '', from_version,
             to_version, engine, self.OPEN_STATUS, datetime.now().isoformat(), created_by))
        conn.commit()
        self._changed(server_id)
        return self.get(point_id)

    @staticmethod
    def _changed(server_id):
        """Tell everyone watching the server to read its rollback points again."""
        socketio.emit('message', {'type': 'rollback_points', 'serverId': server_id},
                      to=f'server_{server_id}', namespace='/')

    def get(self, point_id):
        """Return one rollback point as a dict, or None."""
        row = get_db().execute(
            'SELECT * FROM rollback_points WHERE id=?', (point_id,)).fetchone()
        return self._row_to_dict(row) if row else None

    def list_for_server(self, server_id, limit=25):
        """Return a server's rollback points, newest first."""
        rows = get_db().execute(
            'SELECT * FROM rollback_points WHERE server_id=? ORDER BY created DESC LIMIT ?',
            (server_id, limit)).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def open_point(self, server_id):
        """Return the server's one still-unproven point, or None."""
        row = get_db().execute(
            'SELECT * FROM rollback_points WHERE server_id=? AND status=? '
            'ORDER BY created DESC LIMIT 1', (server_id, self.OPEN_STATUS)).fetchone()
        return self._row_to_dict(row) if row else None

    def set_status(self, point_id, status, detail=None):
        """Move a point to a new status, stamping the time it was resolved."""
        conn = get_db()
        conn.execute(
            'UPDATE rollback_points SET status=?, detail=?, resolved=? WHERE id=?',
            (status, detail, datetime.now().isoformat(), point_id))
        conn.commit()
        point = self.get(point_id)
        if point:
            self._changed(point['serverId'])
        return point

    def close_newer(self, point):
        """Close the open points of changes made after this one, once it has
        been rolled back to: those changes are gone from the server too."""
        conn = get_db()
        conn.execute(
            """UPDATE rollback_points
               SET status='dismissed', detail='Undone by rolling back to an earlier point', resolved=?
               WHERE server_id=? AND created>? AND status IN ('pending', 'failed')""",
            (datetime.now().isoformat(), point['serverId'], point['created']))
        conn.commit()

    def mark_healthy(self, server_id):
        """Promote a still-pending point to 'verified' — the change held up.

        Called from the post-start health watch, so the common case (the update
        worked) resolves itself and the operator is never asked about it.
        """
        conn = get_db()
        cur = conn.execute(
            """UPDATE rollback_points
               SET status='verified', detail=?, resolved=?
               WHERE server_id=? AND status=?""",
            (f'Server ran for {ROLLBACK_HEALTH_WINDOW_SECONDS}s after the change',
             datetime.now().isoformat(), server_id, self.OPEN_STATUS))
        conn.commit()
        if cur.rowcount:
            self._changed(server_id)
        return cur.rowcount

    def mark_crashed(self, server_id, detail):
        """Fail a still-pending point — the server died before proving itself.

        Returns the failed point, or None when the server had no point open (an
        ordinary crash unrelated to any tracked change).

        Side effects:
            Alerts admins and the server's owner that a one-click rollback is
            available, since a crash right after a version change is exactly the
            case the rollback point exists for.
        """
        point = self.open_point(server_id)
        if not point:
            return None
        failed = self.set_status(point['id'], 'failed', detail)
        try:
            config = server_manager.get_server_config(server_id)
            name = config.get('name', server_id) if config else server_id
            change = point.get('label') or (
                f"version change {point.get('fromVersion') or '?'} → "
                f"{point.get('toVersion') or '?'}")
            if point['kind'] == 'manual':
                change = f'the restore point "{change}" was taken'
            notification_manager.notify_admins(
                'system', f'Update may have failed — {name}',
                f'"{name}" {detail} after {change}. A rollback point from before the '
                f'change is available: restore it from the server\'s Backups tab to undo it.',
                ref_type='server', ref_id=server_id)
            owner = config.get('owner') if config else None
            if owner:
                user = user_manager.get_user_by_id(owner)
                if user and not group_manager.is_admin_group(user.get('groupId')):
                    notification_manager.create(
                        owner, 'system', f'Update may have failed — {name}',
                        f'"{name}" {detail} after {change}. A rollback point from before '
                        f'the change is available in the server\'s Backups tab.',
                        ref_type='server', ref_id=server_id)
        except Exception as e:
            app.logger.error(f'[Rollback] Failure alert error for {server_id}: {e}')
        return failed

    def delete(self, point_id):
        """Forget a rollback point. The archive it names is left on disk."""
        point = self.get(point_id)
        if not point:
            return False
        conn = get_db()
        conn.execute('DELETE FROM rollback_points WHERE id=?', (point_id,))
        conn.commit()
        self._changed(point['serverId'])
        return True

    @staticmethod
    def _row_to_dict(row):
        """Convert a rollback_points row to its API shape.

        backupExists is resolved here rather than stored, because backup
        retention can prune the archive out from under a point at any time and a
        point whose archive is gone must not offer a Roll Back button.
        """
        backup_path = BACKUPS_DIR / row['server_id'] / row['backup_name']
        exists = backup_path.is_file()
        return {
            'id': row['id'],
            'serverId': row['server_id'],
            'kind': row['kind'],
            'backupName': row['backup_name'],
            'label': row['label'],
            'fromVersion': row['from_version'],
            'toVersion': row['to_version'],
            'engine': row['engine'],
            'status': row['status'],
            'detail': row['detail'],
            'created': row['created'],
            'resolved': row['resolved'],
            'createdBy': row['created_by'],
            'backupExists': exists,
            'backupSize': backup_path.stat().st_size if exists else 0,
        }


rollback_manager = RollbackManager()


# ==================== Server Templates (issue #40) ====================

# server.properties keys never captured into a template. Ports and bind
# addresses must stay unique per server — copying them in would hand every
# deployed server the same port and guarantee a start-up conflict — and the RCON
# password is a secret that has no business travelling inside an exportable,
# shareable file.
TEMPLATE_EXCLUDED_PROPERTIES = {
    'server-port', 'server-portv6', 'query.port', 'rcon.port',
    'rcon.password', 'server-ip',
}


def _real_version(value):
    """Return a usable Minecraft version string, or None for a placeholder."""
    text = str(value or '').strip()
    return None if text.lower() in ('', 'unknown', 'none', 'imported') else text


def _upstream_versions(server_type):
    """The engine's upstream versions as plain strings, newest first.

    get_versions() returns dicts for vanilla and strings for every other
    engine; callers comparing or picking versions only want the strings.
    """
    versions = jar_bucket.get_versions(server_type) if server_type else []
    return [v['version'] if isinstance(v, dict) else str(v) for v in versions]


def _resolve_template_version(server_type, version):
    """Turn a template's stored version into the one to deploy.

    A template may store 'latest' to track the newest release, resolved here at
    deploy time. Bedrock is left as 'latest': its installer only ever fetches
    the current build, and the wizard records it the same way. Returns None
    when 'latest' cannot be resolved (unknown engine, upstream unreachable).
    """
    version = _real_version(version)
    if not version or version.lower() != 'latest' or server_type == 'bedrock':
        return version
    versions = _upstream_versions(server_type)
    return versions[0] if versions else None


class TemplateManager:
    """CRUD for server templates: reusable recipes for creating servers.

    A template holds configuration only — category, engine, version, JVM args,
    resource limits and a snapshot of server.properties. Deliberately no world
    data, no JARs and no mods: that keeps a template a few kilobytes of JSON
    that is safe to export, e-mail and import somewhere else, and it means
    deploying one goes through exactly the same provisioning path as the create
    wizard rather than a second, divergent one.

    Visibility is owner-plus-shared: a user sees their own templates and any
    marked shared; admins see all. Editing and deleting are owner-or-admin.
    """

    def create(self, data, owner):
        """Insert a template from an API payload and return it."""
        template_id = str(uuid.uuid4())[:8]
        fields = self._sanitize(data)
        conn = get_db()
        conn.execute(
            '''INSERT INTO server_templates
               (id, name, description, category, server_type, version, java_args,
                properties, memory_limit_mb, cpu_limit_percent, limit_action,
                auto_restart, restart_attempts, owner, shared, use_count, created)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)''',
            (template_id, fields['name'], fields['description'], fields['category'],
             fields['serverType'], fields['version'], fields['javaArgs'],
             json.dumps(fields['properties']), fields['memoryLimitMb'],
             fields['cpuLimitPercent'], fields['limitAction'],
             1 if fields['autoRestart'] else 0, fields['restartAttempts'],
             owner, 1 if fields['shared'] else 0, datetime.now().isoformat()))
        conn.commit()
        return self.get(template_id)

    def create_from_server(self, server_id, data, owner):
        """Build a template out of an existing server's configuration.

        Reads the live config plus the server's own server.properties, so the
        template captures what the server actually runs with rather than what it
        was created with. TEMPLATE_EXCLUDED_PROPERTIES are dropped on the way in.
        """
        config = server_manager.get_server_config(server_id)
        if not config:
            return None
        server_dir = Path(config.get('serverPath', ''))
        managed = server_manager._read_managed_conf(server_dir) if server_dir.exists() else {}
        engine = managed.get('Engine') or config.get('serverType')
        if engine and engine.lower() in ('imported', 'unknown'):
            engine = None

        payload = {
            'name': data.get('name') or f"{config.get('name', 'Server')} template",
            'description': data.get('description', ''),
            'category': config.get('category', 'unmodded'),
            'serverType': (engine or '').lower() or None,
            # managed.conf writes the literal string 'Unknown' for a server
            # whose version was never recorded (an import, say). Carrying that
            # into a template would make deploy try to download a JAR for a
            # version called "Unknown"; a null version means "no JAR" instead.
            'version': _real_version(managed.get('Version') or config.get('version')),
            'javaArgs': config.get('javaArgs', ''),
            'properties': self._read_properties(server_dir),
            'memoryLimitMb': config.get('memoryLimitMb', 0),
            'cpuLimitPercent': config.get('cpuLimitPercent', 0),
            'limitAction': config.get('limitAction', 'warn'),
            'autoRestart': config.get('autoRestart', False),
            'restartAttempts': config.get('restartAttempts', 3),
            'shared': data.get('shared', False),
        }
        return self.create(payload, owner)

    def get(self, template_id):
        """Return one template as a dict, or None."""
        row = get_db().execute(
            'SELECT * FROM server_templates WHERE id=?', (template_id,)).fetchone()
        return self._row_to_dict(row) if row else None

    def list_visible(self, user_id, is_admin=False):
        """Templates the caller may use: their own plus shared ones (admins: all)."""
        conn = get_db()
        if is_admin:
            rows = conn.execute(
                'SELECT * FROM server_templates ORDER BY created DESC').fetchall()
        else:
            rows = conn.execute(
                'SELECT * FROM server_templates WHERE owner=? OR shared=1 '
                'ORDER BY created DESC', (user_id,)).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def update(self, template_id, data):
        """Apply a partial update; unknown keys are ignored."""
        current = self.get(template_id)
        if not current:
            return None
        merged = {**current, **{k: v for k, v in data.items() if k in current}}
        fields = self._sanitize(merged)
        conn = get_db()
        conn.execute(
            '''UPDATE server_templates
               SET name=?, description=?, category=?, server_type=?, version=?,
                   java_args=?, properties=?, memory_limit_mb=?, cpu_limit_percent=?,
                   limit_action=?, auto_restart=?, restart_attempts=?, shared=?, updated=?
               WHERE id=?''',
            (fields['name'], fields['description'], fields['category'],
             fields['serverType'], fields['version'], fields['javaArgs'],
             json.dumps(fields['properties']), fields['memoryLimitMb'],
             fields['cpuLimitPercent'], fields['limitAction'],
             1 if fields['autoRestart'] else 0, fields['restartAttempts'],
             1 if fields['shared'] else 0, datetime.now().isoformat(), template_id))
        conn.commit()
        return self.get(template_id)

    def delete(self, template_id):
        """Delete a template. Servers already deployed from it are untouched."""
        conn = get_db()
        cur = conn.execute('DELETE FROM server_templates WHERE id=?', (template_id,))
        conn.commit()
        return cur.rowcount > 0

    def record_use(self, template_id):
        """Bump the deploy counter so popular templates are visible as such."""
        conn = get_db()
        conn.execute('UPDATE server_templates SET use_count=use_count+1 WHERE id=?',
                     (template_id,))
        conn.commit()

    def can_manage(self, template, user_id, is_admin=False):
        """Whether this user may edit or delete the template."""
        return bool(is_admin or (template and template.get('owner') == user_id))

    def to_export(self, template):
        """Portable form of a template: no ids, no owner, no usage counters.

        Those are properties of *this* panel's copy, not of the recipe, and
        carrying them across would let an import collide with a local id or
        claim an owner that does not exist here.
        """
        return {
            'mserverTemplate': 1,
            'exported': datetime.now().isoformat(),
            'name': template['name'],
            'description': template['description'],
            'category': template['category'],
            'serverType': template['serverType'],
            'version': template['version'],
            'javaArgs': template['javaArgs'],
            'properties': template['properties'],
            'memoryLimitMb': template['memoryLimitMb'],
            'cpuLimitPercent': template['cpuLimitPercent'],
            'limitAction': template['limitAction'],
            'autoRestart': template['autoRestart'],
            'restartAttempts': template['restartAttempts'],
        }

    def deploy_payload(self, template, name, server_properties=None, version=None):
        """Translate a template into the body /api/servers already understands.

        Deploying reuses the create route's provisioning helper rather than
        reimplementing it, so a template-created server gets the same policy
        checks, port-conflict handling, EULA stub and JAR copy as a wizard-created
        one — there is no second code path to keep in step.

        'version' is the already-resolved version to deploy (see
        _resolve_template_version); when omitted the template's own is used.
        """
        properties = dict(template.get('properties') or {})
        if server_properties:
            properties.update({k: v for k, v in server_properties.items()
                               if k not in TEMPLATE_EXCLUDED_PROPERTIES})
        # Re-checked rather than trusted: a template stored before placeholder
        # versions were filtered out can still hold the string 'Unknown', and
        # asking the bucket for a JAR of version "Unknown" only ever fails.
        version = _real_version(version or template['version'])
        payload = {
            'name': name,
            'category': template['category'],
            'serverEngine': template['serverType'],
            'version': version,
            'javaArgs': template['javaArgs'] or DEFAULT_JAVA_ARGS,
            'downloadJar': bool(template['serverType'] and version),
            'serverProperties': properties,
            'memoryLimitMb': template['memoryLimitMb'],
            'cpuLimitPercent': template['cpuLimitPercent'],
            'limitAction': template['limitAction'],
            'autoRestart': template['autoRestart'],
            'restartAttempts': template['restartAttempts'],
        }
        return payload

    # Built-in templates offered by Quick Deploy on a fresh install. Owned by no
    # one and shared, so every user can deploy them and only admins can edit.
    DEFAULT_TEMPLATES = (
        {
            'name': 'Vanilla Java',
            'description': 'The official Minecraft Java Edition server, always on the latest release.',
            'category': 'unmodded',
            'serverType': 'vanilla',
            'version': 'latest',
            'properties': {
                'gamemode': 'survival',
                'difficulty': 'normal',
                'max-players': '20',
                'view-distance': '10',
                'motd': 'A Minecraft Server',
            },
            'shared': True,
        },
        {
            'name': 'Bedrock',
            'description': 'The official Bedrock Dedicated Server, always on the latest build.',
            'category': 'bedrock',
            'serverType': 'bedrock',
            'version': 'latest',
            'properties': {
                'gamemode': 'survival',
                'difficulty': 'normal',
                'max-players': '10',
            },
            'shared': True,
        },
    )

    def seed_defaults(self):
        """Insert DEFAULT_TEMPLATES once per database.

        Guarded by a db_meta flag rather than by looking for the templates, so
        an admin who deletes a default does not get it back on the next boot.
        """
        conn = get_db()
        seeded = conn.execute(
            "SELECT 1 FROM db_meta WHERE key='default_templates_seeded'").fetchone()
        if seeded:
            return
        # Listings are newest first; insert in reverse so the first entry of
        # DEFAULT_TEMPLATES is the first card Quick Deploy shows.
        for template in reversed(self.DEFAULT_TEMPLATES):
            self.create(template, None)
        conn.execute(
            "INSERT OR REPLACE INTO db_meta (key, value) VALUES ('default_templates_seeded', '1')")
        conn.commit()

    # ── Internals ────────────────────────────────────────────────────────────

    @staticmethod
    def _read_properties(server_dir):
        """Snapshot a server's server.properties, minus the per-server keys."""
        properties = {}
        path = server_dir / 'server.properties'
        if not path.is_file():
            return properties
        try:
            for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                key, value = line.split('=', 1)
                key = key.strip()
                if key and key not in TEMPLATE_EXCLUDED_PROPERTIES:
                    properties[key] = value.strip()
        except Exception:
            pass
        return properties

    @staticmethod
    def _sanitize(data):
        """Coerce an arbitrary payload into the exact fields a template stores.

        Everything is bounded here — name length, property count, allowed
        category — so neither the create route, the import route nor an edit can
        write a template the deploy path would then choke on. Property values
        are stringified and stripped of newlines, since they end up as lines in
        a generated server.properties.
        """
        category = str(data.get('category') or 'unmodded').strip().lower()
        if category not in ('unmodded', 'modded', 'bedrock'):
            category = 'unmodded'

        raw_properties = data.get('properties')
        properties = {}
        if isinstance(raw_properties, dict):
            for key, value in list(raw_properties.items())[:200]:
                key = str(key).strip()
                if not key or key in TEMPLATE_EXCLUDED_PROPERTIES:
                    continue
                if isinstance(value, bool):
                    value = 'true' if value else 'false'
                properties[key[:100]] = str(value).replace('\n', ' ').replace('\r', ' ')[:500]

        server_type = data.get('serverType') or data.get('serverEngine')
        server_type = str(server_type).strip().lower()[:40] if server_type else None

        return {
            'name': (str(data.get('name') or 'Untitled template').strip() or
                     'Untitled template')[:100],
            'description': str(data.get('description') or '').strip()[:500],
            'category': category,
            'serverType': server_type,
            'version': str(data.get('version')).strip()[:40] if data.get('version') else None,
            'javaArgs': str(data.get('javaArgs') or '').strip()[:500],
            'properties': properties,
            'memoryLimitMb': _clamp_memory_limit(data.get('memoryLimitMb')),
            'cpuLimitPercent': _clamp_cpu_limit(data.get('cpuLimitPercent')),
            'limitAction': _clamp_limit_action(data.get('limitAction')),
            'autoRestart': bool(data.get('autoRestart')),
            'restartAttempts': _clamp_restart_attempts(data.get('restartAttempts')),
            'shared': bool(data.get('shared')),
        }

    @staticmethod
    def _row_to_dict(row):
        """Convert a server_templates row to its API shape."""
        try:
            properties = json.loads(row['properties'] or '{}')
        except (ValueError, TypeError):
            properties = {}
        return {
            'id': row['id'],
            'name': row['name'],
            'description': row['description'],
            'category': row['category'],
            'serverType': row['server_type'],
            'version': row['version'],
            'javaArgs': row['java_args'],
            'properties': properties,
            'memoryLimitMb': row['memory_limit_mb'],
            'cpuLimitPercent': row['cpu_limit_percent'],
            'limitAction': row['limit_action'],
            'autoRestart': bool(row['auto_restart']),
            'restartAttempts': row['restart_attempts'],
            'owner': row['owner'],
            'shared': bool(row['shared']),
            'useCount': row['use_count'],
            'created': row['created'],
            'updated': row['updated'],
        }


template_manager = TemplateManager()
template_manager.seed_defaults()



# ==================== Background Job Queue ====================

class JobCancelled(Exception):
    """Raised by a job handler (or its progress callback) when a job is cancelled."""
    pass


class JobManager:
    """Unified background task queue for long-running operations.

    Heavy operations (backups, restores, server deletion, zip downloads)
    submit a job here instead of blocking the HTTP request thread.
    Jobs are persisted in the `jobs` table (so the task list and
    history survive a restart), run in a bounded thread pool, and report live
    progress over Socket.IO (push) plus the GET /api/jobs/<id> poll endpoint.

    Concurrency model: a global ThreadPoolExecutor runs several jobs at once
    across DIFFERENT servers, but a per-server lock serializes jobs that touch
    the SAME server (so e.g. a backup and a delete can never overlap).
    """

    # Statuses considered "still active" (used for recovery + UI filtering)
    ACTIVE_STATUSES = ('queued', 'running')

    def __init__(self, socketio, server_manager, max_workers=4):
        """
        Build the job queue.

        Args:
            socketio: Used to push job_* events to the owner and admins.
            server_manager: Handed to handlers that need it.
            max_workers: Size of the thread pool, i.e. how many jobs run at once.

        Handlers are registered afterwards with register(), since they are
        defined below this class. The dicts guarded by _guard track only
        in-flight state; job history lives in the jobs table, and init_db()
        flips rows left 'running' by a crash to 'failed' at boot.
        """
        self.socketio = socketio
        self.server_manager = server_manager
        self.executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix='job')
        self.handlers = {}                 # type -> handler(job_id, params, progress_cb, cancel_evt)
        self.abort_handlers = {}           # type -> on_abort(params), see register()
        self._guard = threading.Lock()      # protects the dicts below
        self._server_locks = {}             # server_id -> threading.Lock
        self._cancel_flags = {}             # job_id -> threading.Event
        self._futures = {}                  # job_id -> Future
        self._last_pct = {}                 # job_id -> last emitted progress int (throttle)
        # init_db() already flips interrupted rows to 'failed' on boot.

    # ---- registration ----
    def register(self, job_type, handler, on_abort=None):
        """Register a handler for a job type. handler(job_id, params, progress_cb, cancel_evt).

        on_abort(params), if given, runs whenever a job of this type fails or is
        cancelled — including one cancelled before its handler ever ran, which
        no cleanup inside the handler can cover."""
        self.handlers[job_type] = handler
        if on_abort:
            self.abort_handlers[job_type] = on_abort

    # ---- helpers ----
    def server_lock(self, server_id):
        """Return (creating on first use) the lock that serialises jobs for
        one server. Jobs on different servers run concurrently. Work outside
        the queue that rewrites a server's files takes it too."""
        with self._guard:
            lock = self._server_locks.get(server_id)
            if lock is None:
                lock = threading.Lock()
                self._server_locks[server_id] = lock
            return lock

    @staticmethod
    def _row_to_dict(row):
        """Convert a jobs row to the frontend's camelCase shape, JSON-decoding
        the stored params/result blobs (a corrupt blob becomes None). Returns
        None for a missing row."""
        if row is None:
            return None
        d = dict(row)
        # camelCase + JSON-decode for the frontend
        for key in ('params', 'result'):
            if d.get(key):
                try:
                    d[key] = json.loads(d[key])
                except (ValueError, TypeError):
                    d[key] = None
        return {
            'id': d['id'],
            'type': d['type'],
            'serverId': d.get('server_id'),
            'title': d['title'],
            'status': d['status'],
            'progress': d.get('progress', 0),
            'message': d.get('message'),
            'params': d.get('params'),
            'result': d.get('result'),
            'error': d.get('error'),
            'createdBy': d.get('created_by'),
            'created': d.get('created'),
            'started': d.get('started'),
            'finished': d.get('finished'),
        }

    def _emit(self, event, job):
        """Emit a job event to the owner's user room and the admins room."""
        try:
            # One emit to both rooms: an admin who started the job is in both,
            # and would be told twice by two.
            owner = job.get('createdBy')
            rooms = ['admins'] + ([f'user_{owner}'] if owner else [])
            self.socketio.emit(event, {'job': job}, to=rooms)
        except Exception as e:
            print(f"[JobManager] emit failed for {event}: {e}")

    # ---- public read API ----
    def get_job(self, job_id):
        """Look up one job by id; None if it does not exist."""
        row = get_db().execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
        return self._row_to_dict(row)

    def list_jobs(self, *, is_admin, user_id, owned_server_ids=None, limit=100):
        """List jobs visible to a user. Admins see all; users see their own jobs
        plus jobs for servers they own."""
        if is_admin:
            rows = get_db().execute(
                'SELECT * FROM jobs ORDER BY created DESC LIMIT ?', (limit,)
            ).fetchall()
        else:
            owned = list(owned_server_ids or [])
            placeholders = ','.join('?' * len(owned)) if owned else ''
            clause = 'created_by=?'
            params = [user_id]
            if owned:
                clause += f' OR server_id IN ({placeholders})'
                params.extend(owned)
            rows = get_db().execute(
                f'SELECT * FROM jobs WHERE {clause} ORDER BY created DESC LIMIT ?',
                (*params, limit)
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    # ---- submission ----
    def submit(self, job_type, title, params=None, created_by=None, server_id=None):
        """
        Queue a job and return its id immediately.

        Args:
            job_type: Must already be register()ed, else ValueError.
            title: Human label shown in the jobs UI.
            params: Handler-specific dict, JSON-encoded into the row.
            created_by: User id; determines who sees the job and its events.
            server_id: When set, this job serialises against other jobs for
                the same server (see server_lock).

        Returns:
            The new job id. The work has not started when this returns —
            poll GET /api/jobs/<id> or listen for the job_* events.

        Side effects:
            Inserts the 'queued' jobs row and commits, allocates the job's
            cancel flag, emits 'job_queued', and submits _run() to the
            executor. Because the row is persisted, a job survives a restart
            as history (init_db() flips still-running rows to 'failed').
        """
        if job_type not in self.handlers:
            raise ValueError(f'Unknown job type: {job_type}')
        job_id = str(uuid.uuid4())
        now = datetime.now().isoformat()
        conn = get_db()
        conn.execute(
            '''INSERT INTO jobs
               (id, type, server_id, title, status, progress, message, params,
                result, error, created_by, created, started, finished)
               VALUES (?, ?, ?, ?, 'queued', 0, ?, ?, NULL, NULL, ?, ?, NULL, NULL)''',
            (job_id, job_type, server_id, title, 'Queued',
             json.dumps(params or {}), created_by, now)
        )
        conn.commit()
        with self._guard:
            self._cancel_flags[job_id] = threading.Event()
            self._last_pct[job_id] = 0
        self._emit('job_queued', self.get_job(job_id))
        future = self.executor.submit(self._run, job_id)
        with self._guard:
            self._futures[job_id] = future
        return job_id

    def cancel(self, job_id):
        """Request cancellation. Returns True if the job was active."""
        job = self.get_job(job_id)
        if not job or job['status'] not in self.ACTIVE_STATUSES:
            return False
        with self._guard:
            evt = self._cancel_flags.get(job_id)
            future = self._futures.get(job_id)
        if evt:
            evt.set()
        # If still queued (not yet started), try to cancel the future outright.
        if future and future.cancel():
            self._finish(job_id, 'cancelled', error='Cancelled before starting')
        return True

    # ---- internal lifecycle ----
    def _set_running(self, job_id):
        """Flip the row to 'running', stamp `started`, and emit 'job_started'."""
        conn = get_db()
        conn.execute(
            "UPDATE jobs SET status='running', started=?, message=? WHERE id=?",
            (datetime.now().isoformat(), 'Starting…', job_id)
        )
        conn.commit()
        self._emit('job_started', self.get_job(job_id))

    def progress(self, job_id, pct, message=None):
        """Progress callback handed to handlers. Throttled to whole-percent steps.
        Raises JobCancelled if cancellation was requested."""
        with self._guard:
            evt = self._cancel_flags.get(job_id)
        if evt and evt.is_set():
            raise JobCancelled()
        pct = max(0, min(100, int(pct)))
        with self._guard:
            last = self._last_pct.get(job_id, -1)
            changed = (pct != last)
            self._last_pct[job_id] = pct
        # Skip redundant writes when neither percent nor message advanced.
        if not changed and message is None:
            return
        conn = get_db()
        if message is not None:
            conn.execute('UPDATE jobs SET progress=?, message=? WHERE id=?', (pct, message, job_id))
        else:
            conn.execute('UPDATE jobs SET progress=? WHERE id=?', (pct, job_id))
        conn.commit()
        self._emit('job_progress', self.get_job(job_id))

    def _finish(self, job_id, status, *, result=None, error=None):
        """
        Terminal transition for a job: write the outcome and clean up.

        Args:
            job_id: The job to close out.
            status: 'completed', 'failed' or 'cancelled'.
            result: Handler return value, JSON-encoded into the row.
            error: Message stored for a failure or cancellation.

        Side effects:
            Updates the row (a completed job is forced to 100%; anything else
            keeps whatever progress it reached), commits, emits the matching
            job_completed/job_failed/job_cancelled event, and drops the job's
            in-memory cancel flag, future and progress-throttle entries.
        """
        conn = get_db()
        if status == 'completed':
            final_pct = 100
        else:
            current = self.get_job(job_id)
            final_pct = current.get('progress', 0) if current else 0
        conn.execute(
            'UPDATE jobs SET status=?, progress=?, result=?, error=?, finished=? WHERE id=?',
            (status,
             final_pct,
             json.dumps(result) if result is not None else None,
             error,
             datetime.now().isoformat(),
             job_id)
        )
        conn.commit()
        if status != 'completed':
            job = self.get_job(job_id)
            on_abort = self.abort_handlers.get(job['type']) if job else None
            if on_abort:
                try:
                    on_abort(job.get('params') or {})
                except Exception as e:
                    print(f"[JobManager] Cleanup after {job['type']} {job_id} failed: {e}")
        event = {'completed': 'job_completed', 'failed': 'job_failed',
                 'cancelled': 'job_cancelled'}.get(status, 'job_completed')
        self._emit(event, self.get_job(job_id))
        # Drop in-memory tracking for this job.
        with self._guard:
            self._cancel_flags.pop(job_id, None)
            self._futures.pop(job_id, None)
            self._last_pct.pop(job_id, None)

    def _run(self, job_id):
        """
        Executor body for one job: acquire, dispatch, and close it out.

        Args:
            job_id: The queued job to run.

        Returns:
            None — the outcome is written to the row by _finish() and pushed
            over Socket.IO. Never raises: a handler exception becomes a
            'failed' job (with the traceback printed), JobCancelled becomes
            'cancelled'.

        Side effects:
            Takes the per-server lock when the job names a server, so jobs on
            one server serialise while jobs on different servers run in
            parallel — and re-checks cancellation after that wait, since a
            job can sit behind the lock for a long time. Hands the handler a
            progress callback bound to this job id and the cancel event, then
            forces 100% before completing.
        """
        job = self.get_job(job_id)
        if not job:
            return
        with self._guard:
            evt = self._cancel_flags.get(job_id)
        # Cancelled while still queued.
        if evt and evt.is_set():
            self._finish(job_id, 'cancelled', error='Cancelled before starting')
            return
        handler = self.handlers.get(job['type'])
        if handler is None:
            self._finish(job_id, 'failed', error=f"No handler for job type '{job['type']}'")
            return
        server_id = job.get('serverId')
        lock = self.server_lock(server_id) if server_id else None
        if lock:
            lock.acquire()
        try:
            # Re-check cancellation after possibly waiting on the server lock.
            if evt and evt.is_set():
                self._finish(job_id, 'cancelled', error='Cancelled before starting')
                return
            self._set_running(job_id)
            params = job.get('params') or {}
            progress_cb = lambda pct, message=None: self.progress(job_id, pct, message)
            result = handler(job_id, params, progress_cb, evt)
            self.progress(job_id, 100)
            self._finish(job_id, 'completed', result=result if isinstance(result, dict) else None)
        except JobCancelled:
            self._finish(job_id, 'cancelled', error='Cancelled')
        except Exception as e:
            import traceback
            traceback.print_exc()
            self._finish(job_id, 'failed', error=str(e))
        finally:
            if lock:
                lock.release()


# Initialize job manager (handlers are registered below, after their functions
# are defined). Singletons it depends on (socketio, server_manager) already exist.
job_manager = JobManager(socketio, server_manager)


# ---- Job handlers --------------------------------------------------------------
# Each handler runs in a background worker thread with signature
#   handler(job_id, params, progress, cancel) -> dict | None
# `progress(pct, message=None)` reports progress and raises JobCancelled if the
# job was cancelled; `cancel` is the threading.Event for cooperative checks inside
# tight loops. Input validation lives in the routes (so the user gets an immediate
# error); these handlers assume params are already validated. Globals they use
# (verify_backup_file, safe_extractall, jar_manager, etc.) are resolved at call
# time, so registering before those are defined is fine.

def _job_backup(job_id, params, progress, cancel):
    """
    JobManager handler for an on-demand backup. Runs on a worker thread.

    The manual counterpart of BackupScheduler._execute_backup(): same
    archive format, but cancellable, progress-reporting, and it reports
    failure by raising rather than by swallowing.

    Args:
        job_id: Id of the jobs row (unused here; the runner owns the row).
        params: 'serverId' (required), 'compressionLevel' (0-9, clamped,
            default 6), 'backupType' (label for the event log, default
            'manual') and 'customName' (defaults to backup-<timestamp>.zip).
            'rollbackPoint' (with optional 'rollbackLabel' and 'createdBy')
            additionally registers the finished archive as a rollback point.
        progress: Callback(pct, message=None) pushed to the client over
            Socket.IO — 5-85% is the archive walk, then verify and restart.
        cancel: threading.Event the runner sets when the user cancels;
            checked once per file.

    Returns:
        {'backup', 'size', 'verified', 'checksum'} — stored as the job's
        result. Raises JobCancelled on cancellation, or the original
        exception on failure; the runner records either as the job's status.

    Side effects:
        Stops a running server first (a 'say' warning, then waits for it to
        exit) and restarts it afterwards — including on the cancel and
        failure paths, so a failed backup never leaves the server down.
        Writes backups/<server_id>/<name>.zip via write_server_backup(),
        attempts the configured external upload (warn-only), logs a
        backup_events row either way, and prunes old backups when
        autoDeleteExpiredBackups is on. An archive that does not verify is a
        failed backup, and a failed or cancelled run leaves no file behind.
    """
    server_id = params['serverId']
    compression_level = max(0, min(9, int(params.get('compressionLevel', 6))))
    backup_type = str(params.get('backupType', 'manual'))
    server_path = server_manager.get_server_path(server_id)
    if not server_path.exists():
        raise Exception('Server path not found')

    timestamp = datetime.now().strftime('%Y-%m-%dT%H-%M-%S')
    backup_dir = BACKUPS_DIR / server_id
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_name = unused_backup_name(backup_dir, params.get('customName') or f'backup-{timestamp}.zip')
    backup_path = backup_dir / backup_name

    def on_file(i, total):
        if cancel and cancel.is_set():
            raise JobCancelled()
        if i % 50 == 0:
            progress(5 + int((i / max(total, 1)) * 80))  # 5–85%

    instance = server_manager.servers.get(server_id)
    was_running = instance is not None and instance.is_running()
    try:
        with server_manager.maintenance(server_id, 'a backup'):
            if was_running:
                progress(2, 'Stopping server…')
                server_manager.send_command(server_id, "say [Backup] Server is being stopped for a backup...")
                time.sleep(2)
                server_manager.stop_and_wait(server_id)
            progress(5, 'Archiving files…')
            size, checksum = write_server_backup(server_path, backup_path, compression_level, on_file)
        progress(88, 'Finishing…')

        ext_ok, ext_msg = upload_backup_to_external(backup_path, server_id, backup_name)
        if not ext_ok:
            print(f"[Backup] External upload warning: {ext_msg}")

        backup_scheduler._log_backup_event(server_id, {
            'type': backup_type, 'backupName': backup_name, 'size': size,
            'checksum': checksum, 'success': True
        })

        if settings_manager.get_app_settings().get('autoDeleteExpiredBackups', False):
            backup_scheduler._cleanup_old_backups(server_id)

        # Registered only after the archive exists and verifies — a rollback
        # point that names a missing or broken ZIP is worse than none at all.
        # Deliberately before the restart, so the point is on record even if the
        # server then fails to come back up.
        point_id = None
        if params.get('rollbackPoint'):
            point = rollback_manager.create(
                server_id, backup_name, kind='manual',
                label=params.get('rollbackLabel') or 'Manual restore point',
                created_by=params.get('createdBy'))
            point_id = point['id'] if point else None

        return {'backup': backup_name, 'size': size, 'verified': True, 'checksum': checksum,
                'rollbackPointId': point_id}

    except JobCancelled:
        raise
    except Exception as e:
        backup_scheduler._log_backup_event(server_id, {
            'type': backup_type, 'backupName': backup_name, 'success': False, 'error': str(e)
        })
        raise
    finally:
        if was_running:
            _restart_after_job(server_id)


def _restart_after_job(server_id):
    """Bring back a server a job stopped. Never raises: the job's own outcome
    is what gets reported, with a console note if the restart did not work."""
    try:
        started, message = server_manager.start_server(server_id)
    except Exception as e:
        started, message = False, str(e)
    if not started:
        print(f"[JobManager] Could not restart {server_id}: {message}")


def _job_restore(job_id, params, progress, cancel):
    """
    JobManager handler that restores a server from a backup archive.

    Args:
        job_id: Id of the jobs row (unused).
        params: 'serverId' and 'backupName' — the name is already sanitised
            by the submitting route, which is why it is joined directly here.
        progress: Callback(pct, message=None).
        cancel: threading.Event; honoured until the new files are swapped in.

    Returns:
        {'backup': backup_name}. Raises on failure, or JobCancelled.

    Side effects:
        Replaces everything in the server directory with the archive's
        contents. The archive is unpacked into a scratch directory next to the
        live files first, and only then swapped in by renaming, so a failure
        or cancellation at any point leaves the server as it was. That needs
        room for both copies; without it the job fails before touching
        anything. A running server is stopped for this and started again
        whatever the outcome.
    """
    server_id = params['serverId']
    backup_name = params['backupName']  # already sanitized in the route
    backup_path = BACKUPS_DIR / server_id / backup_name
    server_path = server_manager.get_server_path(server_id)

    # Prove the archive is usable before anything is stopped or deleted. The
    # directory is cleared ahead of the extract, so a missing, truncated or
    # unsafe archive discovered only at extract time used to leave the server
    # with nothing at all (issue #99).
    progress(2, 'Checking backup…')
    if not backup_path.is_file():
        raise Exception(f'Backup not found: {backup_name}')
    try:
        with zipfile.ZipFile(backup_path, 'r') as zipf:
            validate_zip_members(zipf, server_path)
            bad_member = zipf.testzip()
    except zipfile.BadZipFile as e:
        raise Exception(f'Backup is not a readable ZIP archive: {e}')
    if bad_member is not None:
        raise Exception(f'Backup is corrupt (bad entry: {bad_member}); nothing was changed')

    if cancel and cancel.is_set():
        raise JobCancelled()
    instance = server_manager.servers.get(server_id)
    was_running = instance is not None and instance.is_running()
    try:
        with server_manager.maintenance(server_id, 'a restore'):
            if was_running:
                progress(15, 'Stopping server…')
                server_manager.send_command(server_id, "say [Restore] Server is being stopped to restore a backup...")
                time.sleep(2)
                server_manager.stop_and_wait(server_id)
            _replace_directory_from_zip(backup_path, server_path, job_id, progress, cancel)
        return {'backup': backup_name}
    finally:
        if was_running:
            _restart_after_job(server_id)


def _replace_directory_from_zip(zip_path, target_dir, tag, progress, cancel=None):
    """
    Make target_dir hold exactly what zip_path contains, or leave it untouched.

    Args:
        zip_path: Archive, already validated by the caller.
        target_dir: Live directory whose contents are replaced.
        tag: Unique suffix for the two scratch directories.
        progress: Callback(pct, message=None), used from 20% to 90%.
        cancel: threading.Event, honoured until the swap starts.

    Side effects:
        Unpacks into target_dir/.mserver-restore-<tag>, moves the current
        contents into target_dir/.mserver-previous-<tag>, moves the new ones
        up, then deletes the previous ones. A failure during the swap moves
        everything back. Everything stays on one filesystem, so the moves are
        renames.
    """
    target_dir = Path(target_dir)
    staging = target_dir / f'{RESTORE_STAGING_PREFIX}{tag}'
    previous = target_dir / f'.mserver-previous-{tag}'

    # Unpacked but never swapped in, e.g. the panel was killed mid-restore.
    for leftover in target_dir.glob(RESTORE_STAGING_PREFIX + '*'):
        shutil.rmtree(leftover, ignore_errors=True)

    try:
        with zipfile.ZipFile(zip_path, 'r') as zipf:
            needed = sum(info.file_size for info in zipf.infolist())
            free = shutil.disk_usage(target_dir).free
            if needed > free:
                raise Exception(
                    f'Not enough disk space to restore: needs {needed / 1024**3:.1f} GB, '
                    f'{free / 1024**3:.1f} GB free. Nothing was changed.')
            progress(20, 'Extracting backup…')
            staging.mkdir()
            safe_extractall(zipf, staging)
        # Raises JobCancelled if that was asked for meanwhile.
        progress(80, 'Replacing server files…')
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    moved_out, moved_in = [], []
    try:
        previous.mkdir()
        for item in list(target_dir.iterdir()):
            if item not in (staging, previous):
                item.rename(previous / item.name)
                moved_out.append(item.name)
        for item in list(staging.iterdir()):
            item.rename(target_dir / item.name)
            moved_in.append(item.name)
    except BaseException:
        for name in moved_in:
            (target_dir / name).rename(staging / name)
        for name in moved_out:
            (previous / name).rename(target_dir / name)
        previous.rmdir()
        shutil.rmtree(staging, ignore_errors=True)
        raise
    staging.rmdir()
    shutil.rmtree(previous, ignore_errors=True)


def _job_delete_server(job_id, params, progress, cancel):
    """
    JobManager handler that deletes a server.

    Args:
        job_id: Id of the jobs row (unused).
        params: 'serverId', and 'deleteFiles' — False (the default) removes
            only the DB row and leaves servers/<id>/ on disk.
        progress: Callback(pct, message=None).
        cancel: Accepted for the handler signature but not honoured; rmtree
            cannot be interrupted mid-call, so this job is effectively
            uncancellable once it starts.

    Returns:
        {'deleted': True}. Raises if the server id is unknown.

    Side effects:
        Delegates to ServerManager.delete_server(), which stops the server,
        optionally removes its directory, and deletes the row. **Not
        reversible** — with deleteFiles the world goes with it.
    """
    server_id = params['serverId']
    delete_files = bool(params.get('deleteFiles', False))
    progress(10, 'Stopping server…')
    # delete_server() stops the server, removes files (if requested), and the DB row.
    # rmtree is not interruptible mid-call, so this job is best-effort cancellable.
    if server_id in server_manager.copying:
        raise Exception('This server is still being copied. Cancel the duplicate task or wait for it to finish.')
    progress(40, 'Removing files…' if delete_files else 'Removing configuration…')
    ok = server_manager.delete_server(server_id, delete_files=delete_files)
    if not ok:
        raise Exception('Server not found')
    return {'deleted': True}


# Top-level entries of a server directory, by what the duplicate form calls
# them. Everything not listed is always copied (server.jar, eula.txt, ...).
_DUPLICATE_MOD_ENTRIES = {'mods', 'plugins', 'config', 'defaultconfigs'}
_DUPLICATE_PLAYER_ENTRIES = {
    'ops.json', 'whitelist.json', 'banned-players.json', 'banned-ips.json',
    'permissions.json', 'allowlist.json', BEDROCK_BANS_FILE,
}
# Never copied: the panel rewrites managed.conf for the copy, and the rest is
# runtime output that belongs to the original.
_DUPLICATE_SKIP_ENTRIES = {'managed.conf', 'logs', 'crash-reports', 'debug', 'cache'}


def _parse_port(value):
    """A port number as an int, or None if value is not one."""
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def _one_line(value):
    """A value as it may be written to a key=value file: without the control
    characters that would let it start a line, and so a key, of its own."""
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return re.sub(r'[\x00-\x1f\x7f]', '', str(value))


def _is_world_dir(path):
    """A Java world folder (has level.dat) or Bedrock's worlds/ directory."""
    return path.is_dir() and (path.name == 'worlds' or (path / 'level.dat').is_file())


def _world_directory(server_id):
    """
    Where this server keeps its world: the folder named by level-name in
    server.properties, which is under worlds/ on Bedrock. Raises ValueError if
    level-name points outside the server's directory.
    """
    config = server_manager.get_server_config(server_id) or {}
    server_path = server_manager.get_server_path(server_id).resolve()
    is_bedrock = config.get('category') == 'bedrock'
    name = 'Bedrock level' if is_bedrock else 'world'
    properties_path = server_path / 'server.properties'
    if properties_path.exists():
        for line in properties_path.read_text(encoding='utf-8', errors='replace').splitlines():
            key, sep, value = line.partition('=')
            if sep and key.strip() == 'level-name' and value.strip():
                name = value.strip()
    parent = server_path / 'worlds' if is_bedrock else server_path
    world = (parent / name).resolve()
    if parent not in world.parents:
        raise ValueError(f'level-name in server.properties is not a usable folder name: {name}')
    return world


def _set_properties_keys(properties_path, updates):
    """Rewrite the given keys of a server.properties in place, appending any
    that are missing, and leave every other line as it was."""
    lines = properties_path.read_text(encoding='utf-8').splitlines() if properties_path.exists() else []
    pending = dict(updates)
    out = []
    for line in lines:
        key = line.split('=', 1)[0].strip() if '=' in line and not line.lstrip().startswith('#') else None
        if key in pending:
            out.append(f'{key}={_one_line(pending.pop(key))}')
        else:
            out.append(line)
    out.extend(f'{k}={_one_line(v)}' for k, v in pending.items())
    properties_path.write_text('\n'.join(out) + '\n', encoding='utf-8')


def _side_ports_for_copy(source_props, server_port):
    """
    New RCON and query ports for a duplicated server.

    Args:
        source_props: The original's server.properties as a dict.
        server_port: The copy's own game port.

    Returns:
        The keys to change, only those the original sets. Copied as they are,
        both servers would ask for the same ports and the one started second
        would run without RCON or query.
    """
    changes = {}
    if source_props.get('query.port'):
        # UDP, so it can share the number of the (TCP) game port — which is
        # also Minecraft's own default.
        changes['query.port'] = str(server_port)
    if source_props.get('rcon.port'):
        taken = set(server_manager.get_all_used_ports())
        for server_id in server_manager.get_all_server_ids():
            try:
                taken.add(_properties_dict(server_manager.get_server_path(server_id)).get('rcon.port'))
            except (LookupError, OSError):
                continue
        start = (_parse_port(source_props['rcon.port']) or 25575) + 1
        for port in [*range(start, 65536), *range(1024, start)]:
            if str(port) not in taken:
                changes['rcon.port'] = str(port)
                break
    return changes


def _properties_dict(server_dir):
    """A server's server.properties as a dict; empty if there is none."""
    path = Path(server_dir) / 'server.properties'
    if not path.is_file():
        return {}
    pairs = (line.split('=', 1) for line in path.read_text(encoding='utf-8', errors='replace').splitlines()
             if '=' in line and not line.lstrip().startswith('#'))
    return {key.strip(): value.strip() for key, value in pairs}


def _job_duplicate_server(job_id, params, progress, cancel):
    """
    JobManager handler that copies one server's files into a duplicate.

    Args:
        job_id: Id of the jobs row (unused).
        params: 'sourceId' and 'targetId' (the row the route already created),
            'copyWorld', 'copyMods', 'copyPlayers' (bools — see the
            _DUPLICATE_* sets for what each covers), 'ports' (the
            server.properties keys to set, e.g. {'server-port': '25566'}) and
            'motd' (optional; Java motd or Bedrock server-name).
        progress: Callback(pct, message=None).
        cancel: threading.Event checked once per file.

    Returns:
        {'serverId': <targetId>, 'files': <count copied>}.

    Side effects:
        Copies the selected entries into the target directory (symlinks are
        skipped, not followed), writes the requested ports and motd into the
        copy's server.properties, and rebuilds its managed.conf from the
        original's with the copy's id, name, owner and port. The target stays
        in server_manager.copying until this returns, so it cannot be started
        half-copied. If the job fails or is cancelled the partial copy is
        deleted again (_abort_duplicate_server).
    """
    source_id, target_id = params['sourceId'], params['targetId']
    try:
        source_dir = server_manager.get_server_path(source_id)
        target_dir = server_manager.get_server_path(target_id)
        target_cfg = server_manager.get_server_config(target_id)

        entries = []
        for entry in source_dir.iterdir():
            name = entry.name
            if entry.is_symlink() or name in _DUPLICATE_SKIP_ENTRIES:
                continue
            if name in _DUPLICATE_MOD_ENTRIES and not params.get('copyMods', True):
                continue
            if name in _DUPLICATE_PLAYER_ENTRIES and not params.get('copyPlayers', True):
                continue
            if not params.get('copyWorld', True) and _is_world_dir(entry):
                continue
            entries.append(entry)

        progress(2, 'Listing files…')
        files = []
        for entry in entries:
            if entry.is_file():
                files.append(entry)
            elif entry.is_dir():
                # os.walk does not descend into symlinked directories.
                for root, _dirs, names in os.walk(entry):
                    files.extend(p for p in (Path(root) / n for n in names)
                                 if p.is_file() and not p.is_symlink())
        total = len(files) or 1
        progress(5, f'Copying {len(files)} files…')
        for i, src in enumerate(files):
            if cancel and cancel.is_set():
                raise JobCancelled()
            dest = target_dir / src.relative_to(source_dir)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            if i % 25 == 0:
                progress(5 + int((i / total) * 90), f'Copying files… {i}/{len(files)}')

        progress(96, 'Configuring the copy…')
        props = dict(params.get('ports') or {})
        motd = params.get('motd')
        if motd:
            props['server-name' if target_cfg.get('category') == 'bedrock' else 'motd'] = motd
        with server_manager.port_lock:
            # From the original: the copied file already has these same values,
            # and would count as taking them.
            props.update(_side_ports_for_copy(
                _properties_dict(source_dir), props.get('server-port', '')))
            if props:
                _set_properties_keys(target_dir / 'server.properties', props)

        managed = server_manager._read_managed_conf(source_dir)
        managed.update({
            'ServerId': target_id,
            'ServerName': target_cfg.get('name', ''),
            'Owner': target_cfg.get('owner') or 'admin',
            'Port': props.get('server-port', managed.get('Port', '')),
            'AutoStart': 'false',
            'CreatedAt': datetime.now().isoformat(),
            'LastStarted': '',
        })
        server_manager._write_managed_conf(target_dir, managed)
        progress(100, f'Copied {len(files)} files')
        server_manager.copying.discard(target_id)
        return {'serverId': target_id, 'files': len(files)}
    except FileNotFoundError as e:
        raise Exception(f'A file disappeared while it was being copied ({e.filename}). '
                        f'Stop the original server and try again.')


def _abort_duplicate_server(params):
    """Remove the half-made copy of a duplicate job that did not finish. The
    row and directory were created for this job alone; the original is untouched."""
    target_id = params['targetId']
    try:
        server_manager.delete_server(target_id, delete_files=True)
    finally:
        server_manager.copying.discard(target_id)


def _job_zip_download(job_id, params, progress, cancel):
    """
    JobManager handler that zips a server folder for download.

    Args:
        job_id: Id of the jobs row; also names the output file.
        params: 'serverId' and 'requestedPath' (relative to the server
            directory; '' means the whole server folder).
        progress: Callback(pct, message=None); 2-98% covers the archive walk.
        cancel: threading.Event checked once per file.

    Returns:
        {'download': True, 'filename': <suggested name>, 'size': ...} —
        the caller fetches the bytes from the download route, which resolves
        the artifact by job id. Raises if the path is missing or is not a
        directory, or JobCancelled if the user cancels.

    Side effects:
        Writes uploads/jobs/<job_id>.zip, which stays on disk after the job
        finishes so the client can collect it. A cancelled run deletes its
        partial archive. Note the path is joined without an is_safe_path()
        check here — the submitting route is what validates containment.
    """
    server_id = params['serverId']
    requested_path = params.get('requestedPath', '')
    server_path = server_manager.get_server_path(server_id)
    full_path = server_path / requested_path
    if not full_path.exists() or not full_path.is_dir():
        raise Exception('Path not found or not a directory')

    folder_name = full_path.name or 'server'
    download_name = f'{folder_name}.zip'
    out_path = JOBS_TMP_DIR / f'{job_id}.zip'

    all_files = [p for p in full_path.rglob('*') if p.is_file()]
    total = len(all_files) or 1
    progress(2, 'Archiving files…')
    try:
        with zipfile.ZipFile(out_path, 'w', zipfile.ZIP_DEFLATED, strict_timestamps=False) as zf:
            for i, fp in enumerate(all_files):
                if cancel and cancel.is_set():
                    raise JobCancelled()
                try:
                    zf.write(str(fp), str(fp.relative_to(full_path)))
                except FileNotFoundError:
                    continue  # deleted by the live server since it was listed
                if i % 25 == 0:
                    progress(2 + int((i / total) * 96))  # 2–98%
    except BaseException:
        out_path.unlink(missing_ok=True)
        raise

    size = out_path.stat().st_size
    return {'download': True, 'filename': download_name, 'size': size}


def _job_jar_download(job_id, params, progress, cancel):
    """Download one server JAR into the shared bucket (serverexecutables/).

    Not tied to a server, so several run concurrently across the job pool.
    `progress`/`cancel` come from the JobManager; download_jar raises
    JobCancelled on cancel so the task ends as 'cancelled'."""
    server_type = params['type']
    version = params['version']
    result = jar_bucket.download_jar(server_type, version,
                                     progress_cb=progress, cancel=cancel)
    if not result.get('success'):
        raise Exception(result.get('error', 'Download failed'))
    return result


def _job_rollback(job_id, params, progress, cancel):
    """
    JobManager handler that undoes a tracked change by restoring its rollback point.

    Args:
        job_id: Id of the jobs row (unused).
        params: 'serverId' and 'pointId'.
        progress: Callback(pct, message=None).
        cancel: threading.Event, passed straight through to the restore.

    Returns:
        {'backup', 'pointId', 'version'} — version is the one the server was
        put back on, or None when the archive carried no managed.conf.

    Side effects:
        Delegates the destructive part to _job_restore rather than repeating it,
        so a rollback and a plain restore behave identically (same stop/clear/
        extract/restart, same safety checks). What this adds on top is the
        metadata: the archive restores the server's old managed.conf, and the
        servers row is then re-synced from it, because the row and managed.conf
        disagreeing about the version is what makes the panel show the wrong
        JAR and offer the wrong upgrades. Finally the point is marked
        'rolled_back'. If the restore raises, the point is left untouched and
        still available to retry.
    """
    server_id = params['serverId']
    point_id = params['pointId']
    point = rollback_manager.get(point_id)
    if not point or point['serverId'] != server_id:
        raise Exception('Rollback point not found')
    if not point['backupExists']:
        raise Exception(f"The backup for this rollback point is gone: {point['backupName']}")

    result = _job_restore(job_id, {'serverId': server_id,
                                   'backupName': point['backupName']}, progress, cancel)

    progress(95, 'Restoring version metadata…')
    restored_version = None
    try:
        server_dir = server_manager.get_server_path(server_id)
        managed = server_manager._read_managed_conf(server_dir)
        restored_version = managed.get('Version') or point.get('fromVersion')
        if restored_version:
            server_manager.update_server(server_id, version=restored_version)
    except Exception as e:
        app.logger.error(f'[Rollback] Version re-sync failed for {server_id}: {e}')

    rollback_manager.close_newer(point)
    rollback_manager.set_status(
        point_id, 'rolled_back',
        f"Restored {point['backupName']}" +
        (f" (back to {restored_version})" if restored_version else ''))

    return {'backup': result.get('backup'), 'pointId': point_id, 'version': restored_version}


job_manager.register('backup', _job_backup)
job_manager.register('rollback', _job_rollback)
job_manager.register('restore', _job_restore)
job_manager.register('delete_server', _job_delete_server)
job_manager.register('zip_download', _job_zip_download)
job_manager.register('jar_download', _job_jar_download)
job_manager.register('duplicate_server', _job_duplicate_server, on_abort=_abort_duplicate_server)


def _prune_history():
    """
    Delete finished jobs and read or dismissed notifications older than
    HISTORY_RETENTION_DAYS. Unread notifications and jobs that have not
    finished stay however old they are. 0 keeps everything.
    """
    if HISTORY_RETENTION_DAYS <= 0:
        return
    conn = get_db()
    try:
        age = timedelta(days=HISTORY_RETENTION_DAYS)
        # Jobs are stamped in local time, notifications in UTC.
        conn.execute(
            "DELETE FROM jobs WHERE status NOT IN ('queued', 'running') "
            'AND COALESCE(finished, created) < ?', ((datetime.now() - age).isoformat(),))
        conn.execute(
            'DELETE FROM notifications WHERE (read=1 OR dismissed=1) AND created < ?',
            ((datetime.now(timezone.utc) - age).isoformat(),))
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f'[Cleanup] Could not prune old history: {e}')


def _cleanup_job_artifacts(max_age_hours=24):
    """Remove prepared zip-download artifacts that are stale or orphaned.

    A completed artifact is kept until it ages out (so the user has time to
    download it); artifacts whose job no longer exists or failed/was cancelled
    are removed immediately. In-progress (queued/running) artifacts are left
    alone since they may be mid-write.
    """
    try:
        now = time.time()
        for f in JOBS_TMP_DIR.glob('*.zip'):
            try:
                job = job_manager.get_job(f.stem)
                stale = (now - f.stat().st_mtime) > max_age_hours * 3600
                if job is None:
                    remove = True
                elif job['status'] in ('failed', 'cancelled'):
                    remove = True
                elif job['status'] == 'completed':
                    remove = stale
                else:
                    remove = False  # queued/running — leave it
                if remove:
                    f.unlink()
            except Exception:
                pass
    except Exception as e:
        print(f"[JobManager] artifact cleanup error: {e}")


# Sweep prepared zip artifacts periodically, reusing the backup scheduler's
# APScheduler instance. The first run fires shortly after boot to clear anything
# left behind by a previous process.
backup_scheduler.scheduler.add_job(
    _cleanup_job_artifacts, 'interval', hours=6,
    id='job_artifact_cleanup', replace_existing=True,
    next_run_time=datetime.now() + timedelta(seconds=30)
)
backup_scheduler.scheduler.add_job(
    _sweep_held_requests, 'interval', hours=6,
    id='held_request_cleanup', replace_existing=True,
    next_run_time=datetime.now() + timedelta(seconds=45)
)
backup_scheduler.scheduler.add_job(
    _prune_history, 'interval', hours=24,
    id='history_cleanup', replace_existing=True,
    next_run_time=datetime.now() + timedelta(seconds=60)
)

# Initialize API Manager. Pass the dependencies its routes need explicitly —
# api_manager.py must not `from server import X` itself: this app is launched
# as `python server.py`, so it's registered as sys.modules['__main__'], not
# sys.modules['server']. A `from server import` from within a module that's
# only ever imported BY this already-running script would re-execute this
# entire file as a second, independent module (re-running the module-level
# signal.signal() call below off the main thread, which raises on every call).
from api_manager import init_api_manager, api_v1
init_api_manager(app, server_manager, get_current_user, group_manager, read_version_file)

# Exempt API v1 from CSRF protection (uses API key authentication)
csrf.exempt(api_v1)
# ...and give it its own per-IP ceiling in place of the default: each key
# already carries a per-minute limit (require_api_key), which the
# 100-per-15-minutes default undercut for every key regardless of what it was
# configured with (issue #108). This one only bounds unauthenticated noise.
limiter.limit(_env_str('RATE_LIMIT_API_V1', '600 per minute'))(api_v1)


def is_safe_path(base_path, requested_path):
    """Check if the requested path is within the base path (prevent directory traversal)"""
    try:
        base = Path(base_path).resolve()
        full = (base / requested_path).resolve()
        # Proper containment check (avoids the str.startswith prefix bug where
        # e.g. base "/srv/foo" would wrongly accept "/srv/foobar").
        return full == base or base in full.parents
    except Exception:
        return False


def is_server_path_allowed(server_path):
    """Ensure a server's base directory stays within SERVERS_DIR.

    The per-server file routes trust the stored serverPath as the base for
    is_safe_path(). If a user could set serverPath to an arbitrary location
    (e.g. "/"), every file read/write/delete route would operate against the
    whole filesystem. Constrain all server directories to live under SERVERS_DIR.
    """
    try:
        base = SERVERS_DIR.resolve()
        full = Path(server_path).resolve()
        # Strictly inside: SERVERS_DIR itself is the parent of every server, so
        # a server rooted there would have all of them as its files (issue #93).
        return base in full.parents
    except Exception:
        return False


def server_path_conflict(server_path, exclude_server_id=None):
    """Name of an existing server whose directory overlaps server_path, or None.

    is_server_path_allowed() only proves a path is under SERVERS_DIR. That is
    not enough to hand it to a new server row: if it equals, contains, or sits
    inside another server's directory, the new row's file routes operate on
    that other server's files without ever passing can_access_server() for it
    (issue #93).
    """
    full = Path(server_path).resolve()
    rows = get_db().execute('SELECT id, name, server_path FROM servers').fetchall()
    for row in rows:
        if exclude_server_id and row['id'] == exclude_server_id:
            continue
        try:
            other = Path(row['server_path']).resolve()
        except Exception:
            continue
        if full == other or other in full.parents or full in other.parents:
            return row['name']
    return None


def validate_zip_members(zipf, dest_dir):
    """Raise ValueError if any member of zipf is unsafe to extract into dest_dir:
    an absolute or '..'-containing name, a symlink, or a name whose *resolved*
    target falls outside dest_dir (a plain '..' substring check isn't enough —
    see issue #14). Callers doing custom member-by-member extraction (e.g.
    import_world) should call this before writing anything.
    """
    dest = Path(dest_dir).resolve()
    for info in zipf.infolist():
        name = info.filename
        if name.startswith('/') or '..' in Path(name).parts:
            raise ValueError(f'Unsafe path in archive: {name}')
        # Reject symlink members (S_IFLNK == 0o120000 in the high 16 bits).
        if (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise ValueError(f'Archive contains a symbolic link: {name}')
        target = (dest / name).resolve()
        if target != dest and dest not in target.parents:
            raise ValueError(f'Path escapes destination: {name}')


def safe_extractall(zipf, dest_dir, skip=None):
    """Extract a zip archive, rejecting path-traversal and symlink members.

    zipfile.extractall() sanitizes ".."/absolute names but still happily writes
    symlink members, which a crafted archive can use to escape dest_dir on a
    follow-up write. Validate every member before extracting.

    `skip`, if given, is called with each member's name and returning True leaves
    that member on disk untouched — for archives that must not clobber existing
    files (the Bedrock update keeps the operator's world and configs this way).
    Validation still covers every member, skipped ones included, so a hostile
    archive can't hide behind the skip-list.
    """
    validate_zip_members(zipf, dest_dir)
    members = None
    if skip is not None:
        members = [info for info in zipf.infolist() if not skip(info.filename)]
    zipf.extractall(dest_dir, members)
    # extractall() drops permissions; a launcher or bedrock_server restored
    # without its execute bit cannot be started again.
    for info in (members if members is not None else zipf.infolist()):
        if not info.is_dir() and (info.external_attr >> 16) & 0o100:
            path = Path(dest_dir) / info.filename
            if path.is_file():
                path.chmod(path.stat().st_mode | 0o111)


class ServerBusy(Exception):
    """A server's files cannot be worked on right now; the text says why."""


@app.errorhandler(ServerBusy)
def _server_busy_response(error):
    return api_error(str(error), 409)


@contextmanager
def exclusive_server_files(server_id, reason, stop=False):
    """
    Hold a server's files for work done outside the job queue.

    Takes the same per-server lock the job queue uses, so it cannot overlap a
    backup, restore or delete, and keeps the server from being started until
    the block ends.

    Args:
        reason: Completes "…while <reason> is in progress".
        stop: Stop a running server first instead of refusing.

    Raises ServerBusy (a 409 for the client) if a job holds the server, or if
    it is running and stop is not set.
    """
    lock = job_manager.server_lock(server_id)
    if not lock.acquire(blocking=False):
        raise ServerBusy('Another task is working on this server. Try again when it has finished.')
    try:
        with server_manager.maintenance(server_id, reason):
            instance = server_manager.servers.get(server_id)
            if stop:
                server_manager.stop_and_wait(server_id)
            elif instance and instance.is_running():
                raise ServerBusy('The server must be stopped first')
            yield
    finally:
        lock.release()


def with_exclusive_server_files(reason):
    """Route decorator form of exclusive_server_files(); goes under
    @server_access_required."""
    def decorator(f):
        @wraps(f)
        def wrapper(server_id, *args, **kwargs):
            with exclusive_server_files(server_id, reason):
                return f(server_id, *args, **kwargs)
        return wrapper
    return decorator


@contextmanager
def replacing_file(dest_path):
    """
    Yield a temporary path beside dest_path and move it into place at the end.

    Whatever dest_path held survives a failed or rejected write: the move is
    skipped if the block raises or has removed the temporary file.
    """
    dest_path = Path(dest_path)
    tmp_path = dest_path.with_name(f'.{uuid.uuid4().hex}.part')
    try:
        yield tmp_path
        if tmp_path.exists():
            os.replace(tmp_path, dest_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def reject_if_not_zip(saved_path):
    """After saving an upload that must be a ZIP/JAR (JARs are ZIP archives),
    verify the actual content — not just the filename extension — really is a
    zip. Deletes the file and returns an error response tuple on mismatch, so
    a polyglot file can't ride an extension check onto disk unexamined.
    Returns None when the file is a valid zip."""
    if not zipfile.is_zipfile(saved_path):
        Path(saved_path).unlink(missing_ok=True)
        return api_error('Uploaded file is not a valid ZIP/JAR archive', 400)
    return None


def _upload_is_zip(upload):
    """Whether an upload that has not been saved yet is a ZIP/JAR archive."""
    upload.stream.seek(0)
    is_zip = zipfile.is_zipfile(upload.stream)
    upload.stream.seek(0)
    return is_zip


# Magic-number signatures for the image types accepted for the branding favicon.
_IMAGE_MAGIC_BYTES = {
    'png': (b'\x89PNG\r\n\x1a\n',),
    'jpg': (b'\xff\xd8\xff',),
    'jpeg': (b'\xff\xd8\xff',),
    'gif': (b'GIF87a', b'GIF89a'),
    'ico': (b'\x00\x00\x01\x00',),
}


def reject_if_not_image(file_storage, file_ext):
    """Verify an uploaded favicon's leading bytes match its claimed extension,
    rejecting content/extension mismatches (e.g. an HTML/SVG polyglot saved
    with a .png name and later served as a static asset). Resets the stream
    position so the caller can still .save() it. Returns an error response
    tuple on mismatch, None if the content matches."""
    signatures = _IMAGE_MAGIC_BYTES.get(file_ext, ())
    file_storage.seek(0)
    header = file_storage.read(16)
    file_storage.seek(0)
    if not any(header.startswith(sig) for sig in signatures):
        return api_error(f'File content does not match a valid {file_ext.upper()} image', 400)
    return None


# ==================== API Response Helpers ====================
# See issue #28: response shapes across routes historically mixed
# {'success': True, ...}, {'error': ...}-only, and raw un-enveloped data.
# New/touched routes should use these so every JSON response carries a
# top-level `success` boolean, even the raw-shape GET/list endpoints that
# previously omitted it — existing fields are never renamed or nested, only
# `success` is added, so this is safe to adopt incrementally route by route.

def api_success(data=None, status=200, **extra):
    """Standard success JSON response: always includes `success: true`.
    `data`, if given, is merged flat at the top level (matches the existing
    {'success': True, ...fields} convention already used across server.py)."""
    body = {'success': True}
    if data:
        body.update(data)
    body.update(extra)
    return jsonify(body), status


def api_error(message, status=400, **extra):
    """Standard error JSON response: always includes `success: false`
    alongside the existing `error` key every route already returns."""
    body = {'success': False, 'error': message}
    body.update(extra)
    return jsonify(body), status


# ==================== CSRF Token Endpoint ====================

@app.route('/api/csrf-token', methods=['GET'])
@csrf.exempt
@limiter.limit(POLLED_READ_LIMIT)
def get_csrf_token():
    """Get CSRF token for authenticated sessions"""
    token = generate_csrf()
    return jsonify({'csrfToken': token})


# ==================== Static Files & Page Routes ====================

@app.route('/')
def index():
    """Serve main page - redirects to first-run setup or login as needed."""
    if user_manager.needs_setup():
        return redirect('/setup')
    user_id, user = get_current_user()
    if not user:
        return redirect('/login.html')
    return send_from_directory('public', 'index.html')

@app.route('/login.html')
def login_page():
    """Serve login page"""
    if user_manager.needs_setup():
        return redirect('/setup')
    return send_from_directory('public', 'login.html')

@app.route('/setup')
@app.route('/setup.html')
def setup_page():
    """Serve the first-run setup page (create the initial admin account).

    Only reachable on a clean install. Once an admin exists it redirects away so
    the create-admin form can never be reached on a configured panel."""
    if not user_manager.needs_setup():
        return redirect('/')
    return send_from_directory('public', 'setup.html')

@app.route('/public.html')
def public_page():
    """Serve public status page (no auth required)"""
    return send_from_directory('public', 'public.html')


# ==================== First-Run Setup API ====================

@app.route('/api/setup/status', methods=['GET'])
@csrf.exempt
def api_setup_status():
    """Whether the panel still needs its first admin account created."""
    return api_success(needsSetup=user_manager.needs_setup())

@app.route('/api/setup/admin', methods=['POST'])
@csrf.exempt
@limiter.limit("10 per hour")
def api_setup_create_admin():
    """Create the first admin account on a clean install. Hard-gated by
    needs_setup() so it is inert once any real admin exists (and during a lockout,
    where the hidden admin is the recovery path instead)."""
    if not user_manager.needs_setup():
        return api_error('Setup has already been completed', 403)
    data = request.get_json(silent=True) or {}
    username = data.get('username', '')
    password = data.get('password', '')
    name = data.get('name', '')
    email = data.get('email', '')
    if not username or not password:
        return api_error('Username and password required', 400)
    user_id, message = user_manager.create_first_admin(username, password, name, email)
    if not user_id:
        return api_error(message, 400)
    return api_success(message=message)

@app.route('/settings.html')
@login_required
def settings_page():
    """Serve settings page — requires at least one panel permission."""
    user_id, user = get_current_user()
    if not any(user_manager.user_has_permission(user, p)
               for p in group_manager.ALL_PERMISSIONS if p.startswith('panel.')):
        return redirect('/')
    return send_from_directory('public', 'settings.html')

@app.route('/<path:path>')
def static_files(path):
    """Serve static files"""
    # Allow certain files without auth (CSS, JS, and public pages)
    public_files = ['styles.css', 'app.js', 'login.js', 'public.js', 'settings.js', 'utils.js', 'setup.js']
    if path in public_files or path.startswith('assets/'):
        response = send_from_directory('public', path)
        # Add cache-control headers to prevent caching of JS/CSS files
        # This ensures users get the latest version after updates
        if path.endswith('.js') or path.endswith('.css'):
            response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
            response.headers['Pragma'] = 'no-cache'
            response.headers['Expires'] = '0'
        return response
    
    # Check auth for other files
    user_id, user = get_current_user()
    if not user:
        return redirect('/login.html')
    
    response = send_from_directory('public', path)
    # Add cache-control headers for authenticated files too
    if path.endswith('.js') or path.endswith('.css'):
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    return response


# ==================== Authentication API ====================

@app.route('/api/auth/login', methods=['POST'])
@csrf.exempt
@limiter.limit("10 per minute")
def api_login():
    """
    Authenticate a username/password and open (or defer) the session.

    Args:
        JSON body: 'username' and 'password'.

    Returns:
        One of four shapes, all 200 except the failures:
        - Success: api_success(user={'id', 'username', 'groupId',
          'groupName'}) — the session is now fully authenticated.
        - MFA enrolled: api_success(mfaRequired=True); the client must call
          /api/auth/mfa/verify-login next.
        - MFA mandatory but not enrolled: api_success(mfaSetupRequired=True);
          the client must complete enrollment.
        - 400 for missing credentials, 401 with the reason for a failed
          authenticate() (bad credentials, locked or disabled account).

    Side effects:
        Always clears the session before writing anything to it, so a
        session id fixed before login never carries into an authenticated
        one. Which keys it then writes depends on the branch: a full session
        (user_id/username/group_id), a challenge session ('temp_user_id',
        'mfa_required', 'mfa_timestamp'), or an enrollment session
        ('mfa_enroll_user_id', 'mfa_enroll_timestamp'). The last two carry no
        user_id and so grant no panel access on their own.

        MFA can be mandatory by policy (requireMfaForAllUsers /
        requireMfaForAdmins). Rather than locking out a user who has not
        enrolled, that case issues the enrollment session. The hidden
        anti-lockout admin is exempt from enforcement — it is the recovery
        path and must stay usable.
    """
    data = request.get_json()
    username = data.get('username', '')
    password = data.get('password', '')
    
    if not username or not password:
        return api_error('Username and password required', 400)

    user_id, result = user_manager.authenticate(username, password)

    if user_id is None:
        return api_error(result, 401)

    # Check if MFA is enabled for this user
    if result.get('mfaEnabled', False):
        # Regenerate session before storing any auth state (prevents session fixation)
        session.clear()
        session['temp_user_id'] = user_id
        session['mfa_required'] = True
        session['mfa_timestamp'] = time.time()

        return api_success(mfaRequired=True, message='MFA verification required')
    
    # Check MFA policies. The hidden anti-lockout admin is never subject to MFA
    # enforcement — it is the recovery path and must always be usable.
    mfa_settings = settings_manager.get_settings().get('mfa', {})
    require_all = mfa_settings.get('requireMfaForAllUsers', False)
    require_admin = mfa_settings.get('requireMfaForAdmins', False)

    if not result.get('isAntiLockout', False) and (require_all or (require_admin and group_manager.is_admin_group(result.get('groupId')))):
        if not result.get('mfaEnabled', False):
            # MFA is mandatory but this user hasn't enrolled yet. Instead of locking
            # them out, grant a limited "enrollment" session that can ONLY complete
            # MFA setup (see api_mfa_enroll_setup/verify). It carries no user_id, so
            # it grants no access to the panel; it is promoted to a full session only
            # once MFA is successfully verified.
            session.clear()
            session['mfa_enroll_user_id'] = user_id
            session['mfa_enroll_timestamp'] = time.time()
            return api_success(mfaSetupRequired=True,
                                message='MFA is required for your account. Set it up now to continue.')

    # Regenerate session before setting auth data (prevents session fixation)
    _begin_session(user_id)

    return api_success(user={
        'id': user_id,
        'username': result['username'],
        'groupId': result.get('groupId'),
        'groupName': result.get('groupName'),
    })

@app.route('/api/auth/logout', methods=['POST'])
@csrf.exempt
def api_logout():
    """Log out user.

    Clearing the cookie only makes this browser forget it; a copy of the same
    cookie would still be accepted. Bumping session_version changes the
    session stamp, which revokes it server-side. The stamp is per user, not
    per device, so this signs the account out everywhere (issue #104).
    """
    user_id, user = get_current_user()
    if user:
        conn = get_db()
        conn.execute('UPDATE users SET session_version = session_version + 1 WHERE id=?', (user_id,))
        conn.commit()
    session.clear()
    return api_success()

@app.route('/api/auth/register', methods=['POST'])
@csrf.exempt
@limiter.limit("5 per hour")
def api_register():
    """Register new user"""
    # Check if registration is enabled
    if not settings_manager.get_app_settings().get('enableRegistration', True):
        return api_error('Registration is currently disabled', 403)

    data = request.get_json()
    username = data.get('username', '')
    password = data.get('password', '')

    if not username or not password:
        return api_error('Username and password required', 400)

    user_id, message = user_manager.register(username, password)

    if user_id is None:
        return api_error(message, 400)

    return api_success(message=message)

@app.route('/api/auth/me', methods=['GET'])
@limiter.limit(POLLED_READ_LIMIT)
def api_current_user():
    """Get current logged in user"""
    user_id, user = get_current_user()

    if not user:
        return api_error('Not authenticated', 401)

    return api_success({
        'id': user_id,
        'username': user['username'],
        'name': user.get('name', ''),
        'displayName': user.get('name', ''),
        'email': user.get('email', ''),
        'groupId': user.get('groupId'),
        'groupName': user.get('groupName'),
        'permissions': user_manager.get_user_permissions(user),
        'mfaEnabled': user.get('mfaEnabled', False),
        'features': {'modrinth': _modrinth_enabled()},
    })

@app.route('/api/auth/password', methods=['POST'])
@login_required
def api_change_password():
    """Change current user's password"""
    user_id = session.get('user_id')
    data = request.get_json()

    old_password = data.get('oldPassword', '')
    new_password = data.get('newPassword', '')

    success, message = user_manager.change_password(user_id, old_password, new_password)

    if not success:
        return api_error(message, 400)

    # Every other session for this account is now invalid; keep this one.
    _restamp_session()
    return api_success(message=message)

@app.route('/api/auth/profile/username', methods=['PUT'])
@login_required
def api_update_username():
    """Update current user's username"""
    user_id = session.get('user_id')
    data = request.get_json()

    new_username = data.get('username', '').strip()

    if not new_username:
        return api_error('Username is required', 400)

    success, message = user_manager.update_username(user_id, new_username)

    if not success:
        return api_error(message, 400)

    # Update session with new username
    session['username'] = new_username

    return api_success(message=message)

@app.route('/api/auth/profile/name', methods=['PUT'])
@login_required
def api_update_name():
    """Update current user's display name"""
    user_id = session.get('user_id')
    data = request.get_json()

    name = data.get('name', '').strip()

    success, message = user_manager.update_name(user_id, name)

    if not success:
        return api_error(message, 400)

    return api_success(message=message)

@app.route('/api/auth/profile/email', methods=['PUT'])
@login_required
def api_update_email():
    """Update current user's email address"""
    user_id = session.get('user_id')
    data = request.get_json()

    email = data.get('email', '').strip()

    success, message = user_manager.update_email(user_id, email)

    if not success:
        return api_error(message, 400)

    return api_success(message=message)

# ==================== MFA API ====================

@app.route('/api/auth/mfa/setup', methods=['POST'])
@login_required
def api_mfa_setup():
    """Generate MFA secret and QR code for setup"""
    user_id = session.get('user_id')
    user = user_manager.get_user(user_id)

    if not user:
        return api_error('User not found', 404)

    # Replacing an existing enrolment needs proof, and the disable route
    # (which asks for the password) is where that proof is taken.
    if user.get('mfaEnabled'):
        return api_error('MFA is already enabled. Disable it first to set it up again.', 400)

    # Generate secret. Kept in the session so the verify step enables exactly
    # the secret this server issued, not one supplied by the client.
    secret, _ = user_manager.generate_mfa_secret(user_id)
    session['mfa_pending_secret'] = secret

    # Generate QR code
    username = user['username']
    app_name = settings_manager.get_branding().get('siteTitle', 'MServer')

    totp_uri = pyotp.totp.TOTP(secret).provisioning_uri(
        name=username,
        issuer_name=app_name
    )

    # Generate QR code as base64 image
    qr = qrcode.QRCode(version=1, box_size=10, border=5)
    qr.add_data(totp_uri)
    qr.make(fit=True)

    img = qr.make_image(fill_color="black", back_color="white")

    # Convert to base64
    img_buffer = io.BytesIO()
    img.save(img_buffer, format='PNG')
    img_buffer.seek(0)
    import base64
    img_base64 = 'data:image/png;base64,' + base64.b64encode(img_buffer.getvalue()).decode()

    return api_success(secret=secret, qrCode=img_base64, manualEntry=secret)

@app.route('/api/auth/mfa/verify', methods=['POST'])
@login_required
def api_mfa_verify():
    """Verify TOTP code and enable MFA"""
    user_id = session.get('user_id')
    data = request.get_json()

    secret = session.get('mfa_pending_secret')
    code = data.get('code', '')

    if not secret:
        return api_error('MFA setup has not been started, or has expired. Start it again.', 400)
    if not code:
        return api_error('Verification code is required', 400)

    current = user_manager.get_user(user_id)
    if current and current.get('mfaEnabled'):
        return api_error('MFA is already enabled. Disable it first to set it up again.', 400)

    # Verify the code
    if not user_manager.verify_totp(secret, code):
        return api_error('Invalid verification code', 400)

    # Generate recovery code
    recovery_code = user_manager.generate_recovery_code()

    # Enable MFA
    success, message = user_manager.enable_mfa(user_id, secret, recovery_code)

    if not success:
        return api_error(message, 400)

    session.pop('mfa_pending_secret', None)
    _restamp_session()
    return api_success(message='MFA enabled successfully', recoveryCode=recovery_code)

@app.route('/api/auth/mfa/disable', methods=['POST'])
@login_required
def api_mfa_disable():
    """Disable MFA for current user"""
    user_id = session.get('user_id')
    data = request.get_json()

    password = data.get('password', '')

    if not password:
        return api_error('Password required to disable MFA', 400)

    # Verify password
    user = user_manager.get_user(user_id)
    if not check_password_hash(user['password'], password):
        return api_error('Invalid password', 401)

    success, message = user_manager.disable_mfa(user_id)

    if not success:
        return api_error(message, 400)

    _restamp_session()
    return api_success(message=message)

@app.route('/api/auth/mfa/verify-login', methods=['POST'])
@csrf.exempt
@limiter.limit("10 per minute")
def api_mfa_verify_login():
    """
    Second leg of login: verify the MFA challenge and promote the session.

    Reached only after api_login() left a half-authenticated session holding
    'temp_user_id' — that key, not anything in the body, identifies the user,
    so the challenge cannot be answered for someone else.

    Args:
        JSON body: 'code' (required) — a TOTP code, or a recovery code when
        'useRecovery' is true.

    Returns:
        200 api_success(message=..., user={'id', 'username', 'groupId',
        'groupName'}); 400 when no MFA verification is pending, the pending
        one is older than MFA_TIMEOUT_SECONDS (default 5 min), the code is
        missing, or TOTP is not enrolled; 401 for a wrong code; 404 if the
        pending user no longer exists.

    Side effects:
        On success clears the session and rebuilds it with user_id/username/
        group_id — regenerating rather than upgrading in place, so a fixated
        pre-login session cannot survive into an authenticated one. On
        timeout the temp keys are dropped and the user starts over. A
        successful recovery code is single-use and **disables MFA** on the
        account, which is why the response message differs from a TOTP login.
    """
    temp_user_id = session.get('temp_user_id')
    mfa_timestamp = session.get('mfa_timestamp')

    if not temp_user_id:
        return api_error('No pending MFA verification', 400)

    # Check for MFA timeout (default 5 minutes; MFA_TIMEOUT_SECONDS in .env)
    if mfa_timestamp:
        mfa_age = time.time() - mfa_timestamp
        if mfa_age > MFA_TIMEOUT_SECONDS:
            session.pop('temp_user_id', None)
            session.pop('mfa_required', None)
            session.pop('mfa_timestamp', None)
            return api_error('MFA verification timeout. Please login again.', 400)

    data = request.get_json()
    code = data.get('code', '')
    use_recovery = data.get('useRecovery', False)

    if not code:
        return api_error('Code is required', 400)

    user = user_manager.get_user(temp_user_id)
    if not user:
        return api_error('User not found', 404)
    # The account may have been locked or disabled since the password step, for
    # one by wrong codes sent through another pending login.
    if user_manager.is_login_blocked(temp_user_id):
        session.clear()
        return api_error('This account is locked or disabled. Try again later.', 401)

    verified = False

    def _failed(reason):
        """Count the failure; a fifth one locks the account and ends this challenge."""
        if user_manager.record_mfa_failure(temp_user_id):
            session.clear()
            return api_error('Account temporarily locked due to too many failed attempts. '
                             'Try again later.', 401)
        return api_error(reason, 401)

    if use_recovery:
        # Verify recovery code
        verified = user_manager.verify_recovery_code(temp_user_id, code)
        if verified:
            # Recovery code disables MFA
            message = 'MFA has been disabled using recovery code'
        else:
            return _failed('Invalid recovery code')
    else:
        # Verify TOTP code
        if not user.get('mfaSecret'):
            return api_error('MFA not enabled for this user', 400)

        verified = user_manager.verify_totp(user.get('mfaSecret'), code, user_id=temp_user_id)
        if not verified:
            return _failed('Invalid verification code')
        message = 'Login successful'

    if verified:
        user_manager.record_mfa_success(temp_user_id)
        # Complete login - clear temp session and regenerate to prevent session fixation
        # (a recovery code has just disabled MFA, so _begin_session re-reads
        # the user rather than stamping the session from the stale dict)
        _begin_session(temp_user_id)

        return api_success(message=message, user={
            'id': temp_user_id,
            'username': user['username'],
            'groupId': user.get('groupId'),
            'groupName': user.get('groupName'),
        })

    return api_error('Verification failed', 401)


# Forced MFA enrollment at login. When a policy (requireMfaForAll/Admins) mandates
# MFA but the user has none, api_login hands out a limited enrollment session
# (session['mfa_enroll_user_id']) instead of rejecting them. These two endpoints
# are the only thing that session can do, and a successful verify promotes it to a
# full authenticated session.
MFA_ENROLL_TIMEOUT = 600  # 10 minutes

def _get_mfa_enroll_user():
    """Resolve the user behind a pending forced-enrollment session, or (None, error_response)."""
    user_id = session.get('mfa_enroll_user_id')
    ts = session.get('mfa_enroll_timestamp')
    if not user_id:
        return None, api_error('No pending MFA enrollment', 400)
    if ts and time.time() - ts > MFA_ENROLL_TIMEOUT:
        session.pop('mfa_enroll_user_id', None)
        session.pop('mfa_enroll_timestamp', None)
        return None, api_error('Enrollment timed out. Please log in again.', 400)
    user = user_manager.get_user(user_id)
    if not user:
        return None, api_error('User not found', 404)
    # An enrollment session is given out on the password alone. If MFA has been
    # set up since, completing this one would replace the real second factor.
    if user.get('mfaEnabled') or user_manager.is_login_blocked(user_id):
        session.clear()
        return None, api_error('This enrollment is no longer valid. Please log in again.', 400)
    return (user_id, user), None

@app.route('/api/auth/mfa/enroll/setup', methods=['POST'])
@csrf.exempt
@limiter.limit("10 per minute")
def api_mfa_enroll_setup():
    """Generate a TOTP secret + QR for a user completing forced MFA enrollment at login."""
    resolved, err = _get_mfa_enroll_user()
    if err:
        return err
    user_id, user = resolved

    secret, _ = user_manager.generate_mfa_secret(user_id)
    session['mfa_enroll_secret'] = secret
    app_name = settings_manager.get_branding().get('siteTitle', 'MServer')
    totp_uri = pyotp.totp.TOTP(secret).provisioning_uri(
        name=user['username'], issuer_name=app_name)

    qr = qrcode.QRCode(version=1, box_size=10, border=5)
    qr.add_data(totp_uri)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    img_buffer = io.BytesIO()
    img.save(img_buffer, format='PNG')
    img_buffer.seek(0)
    import base64
    img_base64 = 'data:image/png;base64,' + base64.b64encode(img_buffer.getvalue()).decode()

    return api_success(secret=secret, qrCode=img_base64, manualEntry=secret)

@app.route('/api/auth/mfa/enroll/verify', methods=['POST'])
@csrf.exempt
@limiter.limit("10 per minute")
def api_mfa_enroll_verify():
    """Verify the TOTP code during forced enrollment, enable MFA, and promote to a full session."""
    resolved, err = _get_mfa_enroll_user()
    if err:
        return err
    user_id, user = resolved

    data = request.get_json() or {}
    secret = session.get('mfa_enroll_secret')
    code = data.get('code', '')
    if not secret:
        return api_error('MFA setup has not been started, or has expired. Start it again.', 400)
    if not code:
        return api_error('Verification code is required', 400)
    if not user_manager.verify_totp(secret, code):
        return api_error('Invalid verification code', 400)

    recovery_code = user_manager.generate_recovery_code()
    success, message = user_manager.enable_mfa(user_id, secret, recovery_code)
    if not success:
        return api_error(message, 400)

    # Promote the limited enrollment session into a full authenticated session.
    _begin_session(user_id)

    return api_success(message='MFA enabled successfully', recoveryCode=recovery_code)


# ==================== Admin API ====================

@app.route('/api/admin/users', methods=['GET'])
@permission_required('panel.users.view')
def api_get_users():
    """Get all users (admin only). The hidden anti-lockout admin is only included
    when the requester IS that account."""
    _uid, _user = get_current_user()
    include_hidden = bool(_user and _user.get('isAntiLockout'))
    return api_success(users=user_manager.get_all_users(include_anti_lockout=include_hidden))

@app.route('/api/admin/users', methods=['POST'])
@permission_required('panel.users.manage')
def api_create_user():
    """Create a new user (admin only)"""
    data = request.get_json()
    username = data.get('username', '').strip()
    password = data.get('password', '')
    group_id = data.get('groupId', group_manager.get_default_group_id())
    email = data.get('email', '').strip()

    if not username or not password:
        return api_error('Username and password required', 400)

    if not group_manager.get_group(group_id):
        return api_error('Invalid group', 400)

    denied = _group_assign_denied(group_id)
    if denied:
        return denied

    user_id, message = user_manager.create_user(username, password, group_id, email)

    if not user_id:
        return api_error(message, 400)

    return api_success(userId=user_id, message=message)

@app.route('/api/admin/users/<user_id>/approve', methods=['POST'])
@permission_required('panel.users.manage')
def api_approve_user(user_id):
    """Approve a pending user"""
    denied = _admin_target_denied(user_id)
    if denied:
        return denied
    if user_manager.approve_user(user_id):
        return api_success()
    return api_error('User not found', 404)

def _actor_is_admin():
    """True if the current session user belongs to an admin (wildcard) group."""
    _, actor = get_current_user()
    return bool(actor and group_manager.is_admin_group(actor.get('groupId')))

def _admin_target_denied(user_id):
    """Error response if a non-admin caller is acting on an admin account, else None.

    panel.users.manage is a delegable permission, so on its own it must not be
    enough to reset, edit or remove an administrator — that would make it a
    path to full admin (issue #95). Only another admin may touch an admin.

    The same goes for an account that holds a permission the caller does not:
    resetting its password would be a way to use that permission.
    """
    if _actor_is_admin():
        return None
    target = user_manager.get_user(user_id)
    if not target:
        return None
    if group_manager.is_admin_group(target.get('groupId')):
        return api_error('Only an administrator can modify an administrator account', 403)
    if _group_exceeds_actor(target.get('groupId')):
        return api_error('This account has permissions you do not hold', 403)
    return None

def _group_exceeds_actor(group_id):
    """True if a group holds a permission the caller lacks.

    The default group never counts: every new account lands in it, so handling
    its members is what panel.users.manage is for.
    """
    if _actor_is_admin() or not group_id or group_id == group_manager.get_default_group_id():
        return False
    _, actor = get_current_user()
    return any(group_manager.has_permission(group_id, p)
               and not user_manager.user_has_permission(actor, p)
               for p in group_manager.ALL_PERMISSIONS)

def _group_assign_denied(group_id):
    """Error response if the caller may not put a user in this group, else None."""
    if _actor_is_admin():
        return None
    if group_manager.is_admin_group(group_id):
        return api_error('Only an administrator can assign an admin group', 403)
    if _group_exceeds_actor(group_id):
        return api_error('You cannot assign a group that holds permissions you do not', 403)
    return None

@app.route('/api/admin/users/<user_id>/group', methods=['PUT'])
@permission_required('panel.users.manage')
def api_update_user_group(user_id):
    """Update user group"""
    data = request.get_json()
    group_id = data.get('groupId')

    if not group_id:
        return api_error('Group ID required', 400)

    if user_id == session.get('user_id'):
        return api_error('Cannot change your own group', 400)

    # A delegated user-manager can't mint admins, or hand out more than they
    # hold, through another account...
    denied = _group_assign_denied(group_id)
    if denied:
        return denied
    # ...and only an admin may move an existing admin out of an admin group.
    denied = _admin_target_denied(user_id)
    if denied:
        return denied

    if user_manager.update_user_group(user_id, group_id):
        # Drop the target's live socket from any room the new group no longer covers.
        _resync_user_rooms(user_id)
        return api_success()
    return api_error('Invalid group or user not found', 400)

@app.route('/api/admin/users/<user_id>/password', methods=['POST'])
@permission_required('panel.users.manage')
def api_reset_user_password(user_id):
    """Reset user password (admin only)"""
    denied = _admin_target_denied(user_id)
    if denied:
        return denied
    data = request.get_json()
    new_password = data.get('password', '')

    error = UserManager._validate_password(new_password)
    if error:
        return api_error(error, 400)

    if user_manager.reset_password(user_id, new_password):
        return api_success()
    return api_error('User not found', 404)

@app.route('/api/admin/users/<user_id>/mfa', methods=['DELETE'])
@permission_required('panel.users.manage')
def api_clear_user_mfa(user_id):
    """Clear user MFA (admin only)"""
    # Prevent clearing own MFA
    if user_id == session.get('user_id'):
        return api_error('Cannot clear your own MFA. Use the profile settings instead.', 400)
    denied = _admin_target_denied(user_id)
    if denied:
        return denied

    success, message = user_manager.disable_mfa(user_id)
    if success:
        return api_success(message=message)
    return api_error(message, 404)

@app.route('/api/admin/users/<user_id>/enable', methods=['POST'])
@permission_required('panel.users.manage')
def api_enable_user_account(user_id):
    """Enable a disabled user account (admin only)"""
    denied = _admin_target_denied(user_id)
    if denied:
        return denied
    success, message = user_manager.enable_account(user_id)
    if success:
        return api_success(message=message)
    return api_error(message, 404)

@app.route('/api/admin/users/<user_id>', methods=['GET'])
@permission_required('panel.users.view')
def api_get_user(user_id):
    """Get a specific user's details (admin only)"""
    user = user_manager.get_user_by_id(user_id)
    if user:
        return api_success(user=user)
    return api_error('User not found', 404)

@app.route('/api/admin/users/<user_id>/username', methods=['PUT'])
@permission_required('panel.users.manage')
def api_admin_update_username(user_id):
    """Update a user's username (admin only)"""
    denied = _admin_target_denied(user_id)
    if denied:
        return denied
    data = request.get_json()
    new_username = data.get('username', '').strip()

    if not new_username:
        return api_error('Username required', 400)

    success, message = user_manager.update_username(user_id, new_username)
    if success:
        return api_success(message=message)
    return api_error(message, 400)

@app.route('/api/admin/users/<user_id>/name', methods=['PUT'])
@permission_required('panel.users.manage')
def api_admin_update_name(user_id):
    """Update a user's display name (admin only)"""
    denied = _admin_target_denied(user_id)
    if denied:
        return denied
    data = request.get_json()
    name = data.get('name', '').strip()

    success, message = user_manager.update_name(user_id, name)
    if success:
        return api_success(message=message)
    return api_error(message, 400)

@app.route('/api/admin/users/<user_id>/email', methods=['PUT'])
@permission_required('panel.users.manage')
def api_admin_update_email(user_id):
    """Update a user's email address (admin only)"""
    denied = _admin_target_denied(user_id)
    if denied:
        return denied
    data = request.get_json()
    email = data.get('email', '').strip()

    success, message = user_manager.update_email(user_id, email)
    if success:
        return api_success(message=message)
    return api_error(message, 400)

@app.route('/api/admin/users/<user_id>', methods=['DELETE'])
@permission_required('panel.users.manage')
def api_delete_user(user_id):
    """Delete a user"""
    # Prevent deleting self
    if user_id == session.get('user_id'):
        return api_error('Cannot delete your own account', 400)
    denied = _admin_target_denied(user_id)
    if denied:
        return denied

    if user_manager.delete_user(user_id):
        # Drop any live socket the deleted user still holds open from every room.
        _resync_user_rooms(user_id)
        return api_success()
    return api_error('User not found', 404)


# ==================== Admin Server Approval API ====================

@app.route('/api/admin/servers/pending', methods=['GET'])
@permission_required('panel.approvals.manage')
def api_get_pending_servers():
    """Get list of servers pending approval"""
    pending = server_manager.get_pending_servers()
    # Enrich with owner usernames
    for server in pending:
        owner_id = server.get('owner')
        if owner_id:
            user = user_manager.get_user_by_id(owner_id)
            server['owner'] = user.get('username', 'Unknown') if user else 'Unknown'
    return api_success(servers=pending)

@app.route('/api/admin/servers/<server_id>/approve', methods=['POST'])
@permission_required('panel.approvals.manage')
def api_approve_server(server_id):
    """Approve a pending server"""
    if server_manager.approve_server(server_id):
        return api_success()
    return api_error('Server not found', 404)

@app.route('/api/admin/servers/<server_id>/reject', methods=['DELETE'])
@permission_required('panel.approvals.manage')
def api_reject_server(server_id):
    """Reject (delete) a pending server"""
    if server_manager.reject_server(server_id):
        return api_success()
    return api_error('Server not found', 404)


# ==================== Group Management API ====================

@app.route('/api/admin/groups', methods=['GET'])
@permission_required('panel.groups.view')
def api_get_groups():
    """List all permission groups."""
    groups = group_manager.get_all_groups()
    for g in groups:
        g['userCount'] = group_manager.get_user_count(g['id'])
    return api_success(groups=groups)

@app.route('/api/admin/groups/permissions', methods=['GET'])
@permission_required('panel.groups.view')
def api_get_permissions_catalog():
    """Return the full permission catalog for UI rendering."""
    return api_success({
        'permissions': group_manager.ALL_PERMISSIONS,
        'categories': group_manager.PERMISSION_CATEGORIES,
        'labels': group_manager.PERMISSION_LABELS,
    })

def _group_grant_error(permissions):
    """Error response if the caller may not store this permission list, else None.

    panel.groups.manage is delegable, so a non-admin holding it must not be
    able to hand out more than they have themselves: no wildcards ('*' or a
    'panel.*' prefix, which has_permission() honours), and no permission their
    own group lacks. Without this a group manager could grant their own group
    everything short of '*' (issue #96).
    """
    if not isinstance(permissions, list) or not all(isinstance(p, str) for p in permissions):
        return api_error('permissions must be a list of permission names', 400)
    if _actor_is_admin():
        return None
    _, actor = get_current_user()
    for perm in permissions:
        if perm == '*' or perm.endswith('.*'):
            return api_error('Only an administrator can grant wildcard permissions', 403)
        if perm in group_manager.ALL_PERMISSIONS and not user_manager.user_has_permission(actor, perm):
            return api_error(f'You cannot grant a permission you do not hold: {perm}', 403)
    return None


def _admin_group_denied(group_id):
    """Error response if a non-admin caller is acting on an admin group, else None."""
    if group_manager.is_admin_group(group_id) and not _actor_is_admin():
        return api_error('Only an administrator can change an admin group', 403)
    return None


@app.route('/api/admin/groups', methods=['POST'])
@permission_required('panel.groups.manage')
def api_create_group():
    """Create a new permission group."""
    data = request.get_json()
    name = (data.get('name') or '').strip()
    if not name:
        return api_error('Group name is required', 400)
    permissions = data.get('permissions', [])
    is_default = bool(data.get('isDefault', False))
    # Only an admin may author an admin (wildcard) group, or grant anything
    # the caller does not hold.
    denied = _group_grant_error(permissions)
    if denied:
        return denied
    try:
        group_id = group_manager.create_group(name, permissions, is_default)
    except Exception as e:
        if 'UNIQUE' in str(e).upper():
            return api_error('A group with that name already exists', 400)
        raise
    return api_success(groupId=group_id)

@app.route('/api/admin/groups/<group_id>', methods=['GET'])
@permission_required('panel.groups.view')
def api_get_group(group_id):
    """Get a single group's details."""
    group = group_manager.get_group(group_id)
    if not group:
        return api_error('Group not found', 404)
    group = dict(group)
    group['userCount'] = group_manager.get_user_count(group_id)
    return api_success(group=group)

@app.route('/api/admin/groups/<group_id>', methods=['PUT'])
@permission_required('panel.groups.manage')
def api_update_group(group_id):
    """Update a permission group."""
    data = request.get_json()
    permissions = data.get('permissions')
    denied = _admin_group_denied(group_id)
    if not denied and permissions is not None:
        denied = _group_grant_error(permissions)
    if not denied and data.get('isDefault'):
        denied = _group_assign_denied(group_id)
    if denied:
        return denied
    priority = data.get('priority')
    if priority is not None:
        # Stored as-is and sorted on by get_all_groups(); a non-number here
        # used to break the groups list for everyone.
        if isinstance(priority, bool) or not isinstance(priority, (int, float, str)):
            return api_error('priority must be a whole number', 400)
        try:
            priority = int(priority)
        except (ValueError, OverflowError):
            return api_error('priority must be a whole number', 400)
    ok, msg = group_manager.update_group(
        group_id,
        name=data.get('name'),
        permissions=permissions,
        is_default=data.get('isDefault'),
        priority=priority,
    )
    if not ok:
        return api_error(msg, 400)
    if permissions is not None:
        # Permission changes can affect every connected member of this group at once.
        _resync_all_connected_rooms()
    return api_success(message=msg)

@app.route('/api/admin/groups/<group_id>', methods=['DELETE'])
@permission_required('panel.groups.manage')
def api_delete_group(group_id):
    """Delete a custom permission group."""
    denied = _admin_group_denied(group_id)
    if denied:
        return denied
    ok, msg = group_manager.delete_group(group_id)
    if not ok:
        return api_error(msg, 400)
    # Deleting a group reassigns its members elsewhere — resync everyone connected.
    _resync_all_connected_rooms()
    return api_success(message=msg)

@app.route('/api/admin/groups/<group_id>/default', methods=['POST'])
@permission_required('panel.groups.manage')
def api_set_default_group(group_id):
    """Set a group as the default for new registrations."""
    # New registrations land in the default group, and admin-group accounts
    # skip the approval check in authenticate() — so making an admin group the
    # default is itself an admin-level decision.
    denied = _group_assign_denied(group_id)
    if denied:
        return denied
    if group_manager.set_default_group(group_id):
        return api_success()
    return api_error('Group not found', 404)


# ==================== Server Sharing API ====================

@app.route('/api/servers/<server_id>/access', methods=['GET'])
@server_access_required
def api_get_server_access(server_id):
    """Get server access info: owner and shared groups."""
    server_config = server_manager.get_server_config(server_id)
    owner_id = server_config.get('owner') if server_config else None
    owner = user_manager.get_user_by_id(owner_id) if owner_id else None
    shared_groups = group_manager.get_server_groups(server_id)
    # Whoever may change sharing (same rule as the PUT below) also gets the
    # groups there are to share with, so the server settings UI does not need
    # the admin-only group list. Groups that already reach every server are
    # left out — sharing with them would change nothing.
    user_id, user = get_current_user()
    can_manage = (user_manager.user_has_permission(user, 'servers.access.all')
                  or owner_id == user_id)
    result = {
        'owner': {'id': owner_id, 'username': owner['username'], 'name': owner.get('name', '')} if owner else None,
        'sharedGroups': [{'id': g['id'], 'name': g['name']} for g in shared_groups],
        'canManage': can_manage,
    }
    if can_manage:
        result['availableGroups'] = [
            {'id': g['id'], 'name': g['name']}
            for g in group_manager.get_all_groups()
            if not group_manager.has_permission(g['id'], 'servers.access.all')
        ]
        # Accounts the server can be handed to (POST .../owner): only the
        # fields needed to pick one, never emails or login state.
        result['availableOwners'] = [
            {'id': u['id'], 'username': u['username'], 'name': u.get('name') or ''}
            for u in user_manager.get_all_users()
            if u['approved'] and not u['accountDisabled']
        ]
    return api_success(result)

@app.route('/api/servers/<server_id>/access', methods=['PUT'])
@server_access_required
def api_update_server_access(server_id):
    """Update server sharing — set which groups have access."""
    user_id, user = get_current_user()
    server_config = server_manager.get_server_config(server_id)
    if not user_manager.user_has_permission(user, 'servers.access.all'):
        if not server_config or server_config.get('owner') != user_id:
            return api_error('Only the server owner can change sharing', 403)
    data = request.get_json() or {}
    group_ids = data.get('groupIds', [])
    if not isinstance(group_ids, list):
        return api_error('groupIds must be a list of group ids', 400)
    group_manager.set_server_groups(server_id, group_ids)
    # Unsharing can revoke access for every connected member of an affected group.
    _resync_all_connected_rooms()
    return api_success()

@app.route('/api/servers/<server_id>/owner', methods=['POST'])
@server_access_required
def api_transfer_server_owner(server_id):
    """
    Assign the server to another account.

    Same rule as changing sharing: the current owner or a user with
    servers.access.all. Members of a shared group can use the server but
    cannot give it away.

    Args:
        JSON body: 'userId' — the new owner; must be an approved, enabled account.

    Returns:
        api_success(owner={id, username, name}); 403 for a caller who may not
        transfer, 400 for an unknown, unapproved or disabled target or for the
        current owner.

    Side effects:
        Updates servers.owner and the Owner line of managed.conf, resyncs the
        previous owner's socket rooms (they may have just lost access), and
        notifies the new owner — and the previous one when someone else made
        the change.
    """
    user_id, user = get_current_user()
    server_config = server_manager.get_server_config(server_id)
    old_owner_id = server_config.get('owner')
    if not user_manager.user_has_permission(user, 'servers.access.all') and old_owner_id != user_id:
        return api_error('Only the server owner can transfer ownership', 403)

    new_owner_id = str((request.get_json(silent=True) or {}).get('userId') or '').strip()
    new_owner = user_manager.get_user_by_id(new_owner_id) if new_owner_id else None
    if (not new_owner or (user_manager.get_user(new_owner_id) or {}).get('isAntiLockout')
            or not new_owner.get('approved') or new_owner.get('accountDisabled')):
        return api_error('Choose an active account to transfer the server to', 400)
    if new_owner_id == old_owner_id:
        return api_error('That account already owns this server', 400)

    conn = get_db()
    conn.execute('UPDATE servers SET owner=? WHERE id=?', (new_owner_id, server_id))
    conn.commit()
    server_dir = Path(server_config.get('serverPath', ''))
    if (server_dir / 'managed.conf').exists():
        managed = server_manager._read_managed_conf(server_dir)
        managed['Owner'] = new_owner_id
        server_manager._write_managed_conf(server_dir, managed)

    if old_owner_id:
        _resync_user_rooms(old_owner_id)

    server_name = server_config.get('name', server_id)
    actor_name = user.get('username', 'Unknown')
    notification_manager.create(
        new_owner_id, 'action_notify', 'Server assigned to you',
        f'{actor_name} made you the owner of "{server_name}".',
        ref_type='server', ref_id=server_id)
    if old_owner_id and old_owner_id != user_id:
        notification_manager.create(
            old_owner_id, 'action_notify', 'Server ownership changed',
            f'{actor_name} transferred "{server_name}" to {new_owner.get("username", "another user")}.',
            ref_type='server', ref_id=server_id)

    return api_success(owner={'id': new_owner_id, 'username': new_owner.get('username', ''),
                              'name': new_owner.get('name') or ''})


# ==================== Notification API ====================

@app.route('/api/notifications', methods=['GET'])
@limiter.limit(POLLED_READ_LIMIT)
@login_required
def api_get_notifications():
    """
    Notifications for the current user, plus the unread count for the badge.

    Query params: 'includeDismissed' ('true' to include dismissed ones) and
    'limit' (default 50). Scoped to the session user — there is no way to
    read another user's notifications through this route.
    """
    user_id, _ = get_current_user()
    include_dismissed = request.args.get('includeDismissed', 'false').lower() == 'true'
    limit = max(1, min(request.args.get('limit', 50, type=int) or 50, 200))
    return api_success({
        'notifications': notification_manager.get_for_user(user_id, include_dismissed, limit),
        'unreadCount': notification_manager.unread_count(user_id)
    })

@app.route('/api/notifications/unread-count', methods=['GET'])
@limiter.limit(POLLED_READ_LIMIT)
@login_required
def api_notification_unread_count():
    user_id, _ = get_current_user()
    return api_success(unreadCount=notification_manager.unread_count(user_id))

@app.route('/api/notifications/<notification_id>/read', methods=['POST'])
@login_required
def api_notification_read(notification_id):
    user_id, _ = get_current_user()
    notification_manager.mark_read(notification_id, user_id)
    return api_success()

@app.route('/api/notifications/<notification_id>/dismiss', methods=['POST'])
@login_required
def api_notification_dismiss(notification_id):
    user_id, _ = get_current_user()
    notification_manager.dismiss(notification_id, user_id)
    return api_success()

@app.route('/api/notifications/read-all', methods=['POST'])
@login_required
def api_notifications_read_all():
    user_id, _ = get_current_user()
    notification_manager.mark_all_read(user_id)
    return api_success()

@app.route('/api/notifications/dismiss-all', methods=['POST'])
@login_required
def api_notifications_dismiss_all():
    user_id, _ = get_current_user()
    notification_manager.dismiss_all(user_id)
    return api_success()


# ==================== Pending Action Approval API ====================

@app.route('/api/admin/pending-actions', methods=['GET'])
@permission_required('panel.approvals.manage')
def api_get_pending_actions():
    pending = pending_action_manager.get_pending()
    for action in pending:
        user = user_manager.get_user_by_id(action.get('userId'))
        action['username'] = user.get('username', 'Unknown') if user else 'Unknown'
        action['actionLabel'] = POLICY_ACTION_LABELS.get(action['actionType'], action['actionType'])
    return api_success(actions=pending)

@app.route('/api/admin/pending-actions/<action_id>/approve', methods=['POST'])
@permission_required('panel.approvals.manage')
def api_approve_pending_action(action_id):
    """
    Approve a queued action and run it.

    Args:
        action_id: Pending action to approve (path param).
        JSON body: optional 'note' recorded against the review.

    Returns:
        200 api_success(executionResult=<what the replay returned>); 404 if
        the action does not exist or has already been reviewed; 409 with the
        reason if it could not be done, in which case it stays in the queue.
        Guarded by 'panel.approvals.manage'.

    Side effects:
        Executes the deferred work via _execute_approved_action() — which for
        a job-backed action only *starts* it — then notifies the requester and
        deletes the stored request. Approving is idempotent: a repeat call is
        a 404 rather than a second execution (issue #92).
    """
    admin_id, _ = get_current_user()
    data = request.get_json(silent=True) or {}
    note = data.get('note', '')

    action = pending_action_manager.approve(action_id, admin_id, note)
    if not action:
        return api_error('Pending action not found or already reviewed', 404)

    done, result = _execute_approved_action(action)
    if not done:
        pending_action_manager.reopen(action_id)
        return api_error(f'{result} The request is still waiting for approval.', 409)
    pending_action_manager.finish_approval(action)
    _discard_held_request(action_id)
    return api_success(executionResult=result)

@app.route('/api/admin/pending-actions/<action_id>/reject', methods=['POST'])
@permission_required('panel.approvals.manage')
def api_reject_pending_action(action_id):
    """
    Reject a queued action so it never runs.

    Args:
        action_id: Pending action to reject (path param).
        JSON body: optional 'note' — the reason, shown to the requester.

    Returns:
        200 api_success(); 404 if the action does not exist or has already
        been reviewed. Guarded by 'panel.approvals.manage'.

    Side effects:
        Marks the action rejected, notifies the requester and deletes the
        stored request with its uploads. Nothing is executed, and the row is
        kept for the audit view.
    """
    admin_id, _ = get_current_user()
    data = request.get_json(silent=True) or {}
    note = data.get('note', '')

    action = pending_action_manager.reject(action_id, admin_id, note)
    if not action:
        return api_error('Pending action not found or already reviewed', 404)
    _discard_held_request(action_id)
    return api_success()


_NOT_STORED = ('This was requested before the panel kept such requests. '
               'Reject it and ask the user to send it again.')


def _execute_approved_action(action):
    """
    Run a queued action once an admin has approved it.

    Args:
        action: A pending_actions row as PendingActionManager returns it.

    Returns:
        (done, result): done is False if nothing was carried out, and result
        is then the reason as text; otherwise a small dict shown to the admin,
        such as {'jobId': ...} for work handed to the job queue. Never raises.
    """
    if action['payload'].get('held'):
        return _replay_held_request(action)
    result = _execute_unheld_action(action)
    if result.get('error') or result.get('success') is False:
        return False, result.get('error') or result.get('message') or 'It could not be done.'
    return True, result


def _execute_unheld_action(action):
    """
    Run an action queued by a version that did not store the request yet.

    Works from the payload alone, on behalf of the user who asked. Uploads and
    player changes cannot be done this way. Returns a small dict describing the
    outcome, with 'error' set if it failed. Never raises.
    """
    action_type = action['actionType']
    payload = action['payload']
    user_id = action['userId']
    target_id = action.get('targetId')

    try:
        if action_type == 'serverDelete':
            sid = payload.get('serverId', target_id)
            job_id = job_manager.submit(
                'delete_server', f'Delete: {payload.get("serverName", sid)}',
                params={'serverId': sid, 'deleteFiles': payload.get('deleteFiles', False)},
                created_by=user_id, server_id=sid)
            return {'jobId': job_id}

        if action_type == 'serverEdit':
            safe = {k: v for k, v in payload.items()
                    if k not in ('id', 'created', 'owner', 'serverPath', 'approved')}
            server_manager.update_server(target_id, **safe)
            return {'updated': True}

        if action_type == 'serverLifecycle':
            act = payload.get('action', 'start')
            sid = payload.get('serverId', target_id)
            if act == 'start':
                ok, msg = server_manager.start_server(sid)
            elif act == 'stop':
                ok, msg = server_manager.stop_server(sid)
            elif act == 'restart':
                ok, msg = server_manager.restart_server(sid)
            elif act == 'kill':
                ok, msg = server_manager.kill_server(sid)
            else:
                return {'error': f'Unknown lifecycle action: {act}'}
            return {'success': ok, 'message': msg}

        if action_type == 'backupCreate':
            sid = payload.get('serverId', target_id)
            job_params = {k: v for k, v in payload.items() if k != 'serverName'}
            cfg = server_manager.get_server_config(sid) or {}
            job_id = job_manager.submit(
                'backup', f'Backup: {cfg.get("name", sid)}',
                params=job_params, created_by=user_id, server_id=sid)
            return {'jobId': job_id}

        if action_type == 'backupDelete':
            sid = payload.get('serverId', target_id)
            if payload.get('expired'):
                return {'deleted': backup_scheduler._cleanup_old_backups(sid)}
            backup_path = _find_backup(sid, payload.get('backupName', ''))
            if not backup_path:
                return {'error': 'Backup not found or invalid path'}
            _delete_backup_file(backup_path)
            return {'deleted': True}

        if action_type == 'fileUpload':
            return {'error': _NOT_STORED}

        if action_type == 'modManagement':
            sid = payload.get('serverId', target_id)
            act = payload.get('action')
            mod_type = payload.get('modType', 'plugins')
            fname = payload.get('filename', '')
            server_path = server_manager.get_server_path(sid)
            mod_dir = server_path / mod_type

            if act == 'enable':
                disabled_path = mod_dir / fname
                enabled_name = fname.rsplit('.disabled', 1)[0]
                if disabled_path.exists():
                    disabled_path.rename(mod_dir / enabled_name)
                    return {'enabled': enabled_name}
            elif act == 'disable':
                mod_path = mod_dir / fname
                if mod_path.exists():
                    mod_path.rename(mod_dir / (fname + '.disabled'))
                    return {'disabled': fname + '.disabled'}
            elif act == 'delete':
                mod_path = mod_dir / fname
                if mod_path.exists():
                    mod_path.unlink()
                    return {'deleted': True}
            elif act == 'upload':
                return {'error': _NOT_STORED}
            elif act == 'modrinth_install':
                body, status = _modrinth_download(
                    sid, payload.get('url', ''), fname, mod_type, payload.get('sha512', ''))
                if status == 200:
                    return {'installed': body.get('filename')}
                return {'error': body.get('error', 'Modrinth install failed')}
            return {'error': f'Mod action {act} could not be completed'}

        if action_type == 'playerManagement':
            return {'error': _NOT_STORED}

        return {'error': f'Unknown action type: {action_type}'}

    except Exception as e:
        app.logger.error(f'Error executing approved action {action["id"]}: {e}')
        return {'error': str(e)}


# ==================== Policy Settings API ====================

@app.route('/api/settings/policies', methods=['GET'])
@permission_required('panel.settings.manage')
def api_get_policies():
    return api_success({'policies': settings_manager.get_policies()})

@app.route('/api/settings/policies', methods=['PUT'])
@permission_required('panel.settings.manage')
def api_update_policies():
    data = request.get_json()
    if not data or not isinstance(data, dict):
        return api_error('Invalid data', 400)
    updated = settings_manager.update_policies(data)
    return api_success({'policies': updated})


# ==================== Public API (No Auth Required) ====================

@app.route('/api/public/servers', methods=['GET'])
@limiter.limit(POLLED_READ_LIMIT)
def api_public_servers():
    """Get server status for public view — name, status, address, owner."""
    servers = server_manager.get_servers_list()
    game_hostname = settings_manager.get_branding().get('gameHostname', '')
    public_servers = []
    for s in servers:
        sid = s.get('id', '')
        server_dir = Path(s['serverPath'])
        managed = server_manager._read_managed_conf(server_dir) if server_dir.exists() else {}
        if managed.get('PublicVisible', 'true').lower() == 'false':
            continue
        port = s.get('port') or managed.get('Port', '25565')
        address = f'{game_hostname}:{port}' if game_hostname else ''
        owner_name = ''
        owner_id = s.get('owner')
        if owner_id:
            owner_user = user_manager.get_user_by_id(owner_id)
            if owner_user:
                owner_name = owner_user.get('name') or owner_user.get('username', '')
        entry = {
            'name': s['name'],
            'running': s['running'],
            'address': address,
            'ownerName': owner_name,
            'serverType': s.get('serverType'),
            'version': s.get('version'),
        }
        # Players of a modded server need its mods to join. The id is only
        # published when there is a mod pack to fetch with it.
        if _public_mods_download_allowed(s, managed):
            mod_files = _enabled_mod_files(server_dir, 'mods')
            if mod_files:
                entry['id'] = sid
                entry['modCount'] = len(mod_files)
                entry['modsSize'] = sum(p.stat().st_size for p in mod_files)
        public_servers.append(entry)
    return api_success(servers=public_servers)


def _public_mods_download_allowed(server, managed):
    """Whether the public page may offer this server's mods: a modded server
    the owner has not opted out of it for (managed.conf PublicModsDownload)."""
    return (server.get('category') == 'modded'
            and managed.get('PublicModsDownload', 'true').lower() != 'false')


@app.route('/api/public/servers/<server_id>/mods.zip', methods=['GET'])
@limiter.limit('30 per 15 minutes')
def api_public_mods_download(server_id):
    """
    Download a public modded server's enabled mods as one zip — no login.

    Only what the public server list already advertises: an approved server
    that is publicly visible, modded, and has not turned the mod pack off.
    Anything else is a 404, so the route does not confirm that a hidden
    server exists. Plugins are never included; players don't install those.
    """
    cfg = server_manager.get_server_config(server_id)
    if not cfg or not cfg.get('approved'):
        return api_error('Not found', 404)
    server_dir = Path(cfg.get('serverPath', ''))
    managed = server_manager._read_managed_conf(server_dir) if server_dir.exists() else {}
    if (managed.get('PublicVisible', 'true').lower() == 'false'
            or not _public_mods_download_allowed(cfg, managed)):
        return api_error('Not found', 404)
    zip_path = _build_modpack_zip(server_id, 'mods')
    if not zip_path:
        return api_error('Not found', 404)
    return send_file(zip_path, as_attachment=True,
                     download_name=_modpack_download_name(cfg.get('name'), 'mods'))


# ==================== Server Management API ====================

@app.route('/api/servers', methods=['GET'])
@limiter.limit(POLLED_READ_LIMIT)
@login_required
def get_servers():
    """Get list of servers accessible to the current user"""
    user_id, user = get_current_user()
    all_servers = server_manager.get_servers_list()

    if user_manager.user_has_permission(user, 'servers.access.all'):
        return api_success({'servers': all_servers})

    user_group_id = user.get('groupId')
    user_servers = []
    for s in all_servers:
        if s.get('owner') == user_id:
            user_servers.append(s)
        elif user_group_id and user_group_id in group_manager.get_server_group_ids(s.get('id', '')):
            user_servers.append(s)
    return api_success({'servers': user_servers})


def _generate_server_properties(custom_properties, server_name='A Minecraft Server'):
    """
    Build the text of a fresh Java server.properties file.

    Args:
        custom_properties: Caller's overrides, merged over the built-in
            defaults. Any key is accepted, including ones not in the default
            set. Values are stringified, with bools rendered lowercase so the
            file reads like a hand-written one rather than 'True'/'False'.
        server_name: Used only to build the default motd; ignored when the
            caller supplies its own 'motd'.

    Returns:
        The complete file contents as a string (comment header, then every
        key sorted alphabetically, trailing newline). A motd longer than the
        59-character client limit is silently truncated. Nothing is written —
        the caller owns the file.
    """
    # Default server.properties template with common settings
    default_properties = {
        'server-port': '25565',
        'max-players': '20',
        'gamemode': 'survival',
        'difficulty': 'easy',
        'motd': f'{server_name}, Powered by MServer',
        'level-name': 'world',
        'online-mode': 'true',
        'white-list': 'false',
        'enable-command-block': 'false',
        'spawn-protection': '16',
        'view-distance': '10',
        'simulation-distance': '10',
        'pvp': 'true',
        'allow-flight': 'false',
        'allow-nether': 'true',
        'spawn-npcs': 'true',
        'spawn-animals': 'true',
        'spawn-monsters': 'true',
        'generate-structures': 'true',
        'max-world-size': '29999984',
        'enable-rcon': 'false',
        'enable-query': 'false',
        'enable-status': 'true',
        'enforce-whitelist': 'false',
        'network-compression-threshold': '256',
        'sync-chunk-writes': 'true',
    }
    
    # Merge custom properties (convert all values to strings). Booleans are
    # rendered lowercase so the file reads like a hand-written server.properties
    # rather than Python's 'True'/'False'.
    for key, value in custom_properties.items():
        if isinstance(value, bool):
            default_properties[key] = 'true' if value else 'false'
        else:
            default_properties[key] = str(value)
    
    # Truncate motd if needed (59 char limit)
    if 'motd' in default_properties and len(default_properties['motd']) > 59:
        default_properties['motd'] = default_properties['motd'][:59]
    
    # Build the properties file content
    lines = [
        '# Minecraft server properties',
        '# Generated by MServer',
        ''
    ]
    
    for key, value in sorted(default_properties.items()):
        lines.append(f'{_one_line(key)}={_one_line(value)}')

    return '\n'.join(lines) + '\n'


def _bedrock_int_property(properties, key, default, minimum, maximum):
    """Read a numeric Bedrock property from a request body, clamped to its allowed range"""
    try:
        value = int(str(properties.get(key, default)).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


def _bedrock_level_name(raw, default='Bedrock level'):
    """Sanitize level-name — it becomes a directory under worlds/ and a properties value"""
    name = re.sub(r'[\x00-\x1f\x7f]', ' ', str(raw or ''))
    name = name.replace('/', '').replace('\\', '').strip()
    if not name or name.strip('.') == '':
        return default
    return name[:64]


def _find_port_conflict(requested_ports, exclude_server_id=None):
    """First requested port already claimed by another server, as (port, name).

    Returns None when every requested port is free. Callers hold
    server_manager.port_lock across this and the write that claims the port.
    """
    used = server_manager.get_all_used_ports(exclude_server_id=exclude_server_id)
    for port in requested_ports:
        other_id = used.get(str(port))
        if other_id:
            cfg = server_manager.get_server_config(other_id) or {}
            return str(port), cfg.get('name', 'Unknown Server')
    return None


@app.route('/api/servers', methods=['POST'])
@permission_required('servers.create')
def create_server():
    """Create a server from the wizard's JSON body.

    A thin wrapper: the work lives in _provision_server(), which the template
    deploy route calls with a body it builds itself, so a templated server and
    a wizard-created one are provisioned by exactly the same code.
    """
    user_id, user = get_current_user()
    data = request.get_json()
    if not isinstance(data, dict):
        return api_error('A JSON object is required', 400)
    return _provision_server(data, user_id, user)


def _provision_server(data, user_id, user):
    """
    Create a server: DB row, directory, and its initial config files.

    Args:
        data: The create payload — 'name' (default 'New Server'),
            'serverPath' (optional; must resolve inside SERVERS_DIR),
            'javaArgs' (default
            DEFAULT_JAVA_ARGS), 'category' ('unmodded', 'modded' or
            'bedrock'; picks server.jar vs server.sh as the executable),
            'serverEngine' / legacy 'serverType', 'version', 'downloadJar'
            (copy a JAR from the bucket) and 'serverProperties' (the wizard's
            server.properties values), plus the per-server resource limits
            ('memoryLimitMb', 'cpuLimitPercent', 'limitAction') and crash
            handling ('autoRestart', 'restartAttempts').
        user_id, user: The caller, already resolved — this is a helper, not
            a route, so it cannot read the session itself.

    Returns:
        200 {'success': True, 'serverId': ...}; plus 'pendingApproval' and a
        message when the serverCreate policy holds it for approval, and
        'warning' when the JAR copy failed — the rest of the directory is
        still built in that case, so the operator only has to supply the JAR.
        400 for a serverPath outside SERVERS_DIR or a 'server-port' another
        server already claims.

    Side effects:
        Inserts the servers row owned by the caller, creates servers/<id>/,
        and — for Java servers — copies the requested JAR in, writes an
        eula.txt stub (eula=false; the operator still has to accept), and
        writes server.properties. Bedrock stops after the row: the archive,
        server.properties and launcher all come from the separate
        /setup-bedrock call. Under a 'notify' policy admins are notified;
        under 'require_approval' the row is written unapproved.

        The duplicate-port check and the create/write both happen under
        server_manager.port_lock so two concurrent requests cannot both pass
        the "port is free" test and then claim it (issue #11). This stays a
        synchronous route rather than a queued job because several frontend
        wizards need the serverId back immediately, and the work is only a
        row plus a local file copy.
    """
    name = str(data.get('name') or '').strip() or 'New Server'
    server_path = data.get('serverPath') or ''
    # Reject server paths outside SERVERS_DIR — a user-controlled base directory
    # would let the per-server file routes read/write anywhere on disk (RCE).
    if server_path:
        # Choosing the directory is an operator decision: an existing folder
        # under SERVERS_DIR may be a deleted server's leftover files, which a
        # regular user has no claim to. Everyone else gets servers/<id>/.
        if not user_manager.user_has_permission(user, 'servers.access.all'):
            return api_error('Only administrators can choose a custom server directory. '
                             'Leave the path empty to create one automatically.', 403)
        if not is_server_path_allowed(server_path):
            return api_error('Invalid server path: must be a directory inside the servers directory', 400)
        conflict = server_path_conflict(server_path)
        if conflict:
            return api_error(f'That directory is already in use by server: {conflict}', 400)
    java_args = data.get('javaArgs') or DEFAULT_JAVA_ARGS
    category = data.get('category') or 'unmodded'
    if category not in SERVER_CATEGORIES:
        return api_error(f'category must be one of: {", ".join(SERVER_CATEGORIES)}', 400)
    executable = 'server.sh' if category == 'bedrock' else 'server.jar'
    server_engine = data.get('serverEngine')  # New: engine (paper, folia, etc.)
    server_type = data.get('serverType') or server_engine  # Backward compat
    version = data.get('version')
    download_jar = data.get('downloadJar', False)
    server_properties = data.get('serverProperties') or {}  # Server properties from form
    if not isinstance(server_properties, dict):
        return api_error('serverProperties must be an object', 400)
    if 'server-port' in server_properties and not _parse_port(server_properties['server-port']):
        return api_error('server-port must be a number between 1 and 65535', 400)
    # An admin may point a new server at a directory left behind by an old one;
    # its server.properties is kept unless the request brings its own.
    keeps_properties = bool(
        server_path and not server_properties
        and (Path(server_path) / 'server.properties').exists())
    
    # Check action policy for server creation
    is_admin = group_manager.is_admin_group(user.get('groupId'))
    policy = settings_manager.get_policy('serverCreate')
    approved = is_admin or policy != 'require_approval'

    # Check for duplicate port and create the server + server.properties under a
    # single lock so two concurrent requests can't both pass the "port is free"
    # check and then each write the same port to a different server (issue #11).
    with server_manager.port_lock:
        # A Java server.properties is about to be written without a port: the
        # generator would fall back to 25565 unchecked, so every template
        # deploy (templates never carry a port) and every portless create
        # landed on the same one. Claim the first free port instead; it then
        # goes through the same duplicate check as a requested one (issue #119).
        if category != 'bedrock' and not keeps_properties and 'server-port' not in server_properties:
            used_ports = server_manager.get_all_used_ports()
            free_port = next((p for p in range(25565, 65536) if str(p) not in used_ports), None)
            if free_port is None:
                return api_error('No free port is available for this server', 400)
            server_properties = {**server_properties, 'server-port': str(free_port)}

        if 'server-port' in server_properties:
            conflict = _find_port_conflict((_parse_port(server_properties['server-port']),))
            if conflict:
                return api_error(f'Port {conflict[0]} is already in use by server: {conflict[1]}', 400)

        # Create server locally. This is fast (DB row + a local JAR copy + a couple of
        # config files) and is invoked from several frontend wizards that expect a
        # synchronous {serverId}, so it stays inline rather than going on the job queue.
        server_id = server_manager.create_server(
            name=name,
            server_path=server_path,
            executable=executable,
            java_args=java_args,
            server_type=server_type,
            version=version,
            owner=user_id,
            approved=approved,
            category=category,
            port=server_properties.get('server-port'),
            memory_limit_mb=data.get('memoryLimitMb', 0),
            cpu_limit_percent=data.get('cpuLimitPercent', 0),
            limit_action=data.get('limitAction', 'warn'),
            auto_restart=data.get('autoRestart', False),
            restart_attempts=data.get('restartAttempts', 3)
        )

        # Get server directory for creating files
        server_config = server_manager.get_server_config(server_id)
        server_dir = Path(server_config['serverPath'])

        # Handle Bedrock server setup
        if category == 'bedrock':
            # server.properties is written by setup-bedrock after ZIP extraction.
            # Until then the ports would be unclaimed — the conflict checks read
            # server.properties — so a second Bedrock server created before the
            # first finished installing got the same port. Claim them now with a
            # stub; setup-bedrock preserves it through extraction and then
            # rewrites the whole file.
            port_v4 = str(server_properties.get('server-port') or '').strip()
            if port_v4.isdigit() and int(port_v4) < 65535:
                (server_dir / 'server.properties').write_text(
                    f'server-port={port_v4}\nserver-portv6={int(port_v4) + 1}\n',
                    encoding='utf-8')
            response = {'success': True, 'serverId': server_id}
            if not approved:
                response['pendingApproval'] = True
                response['message'] = 'Server created and pending admin approval'
            if not is_admin and policy == 'notify':
                notification_manager.notify_admins(
                    'action_notify', f'Server created — {user.get("username", "Unknown")}',
                    f'{user.get("username", "Unknown")} created Bedrock server "{name}".',
                    ref_type='server', ref_id=server_id)
            return jsonify(response)

        # Copy JAR from serverexecutables if requested (Java servers only)
        jar_warning = None
        if download_jar and server_type and version:
            jar_path = server_dir / executable

            # Copy the local JAR file to the server directory
            success, result = jar_manager.copy_jar_to_server(server_type, version, jar_path)
            if not success:
                # Carry the failure as a warning instead of returning here: the
                # server row already exists, and bailing out early left it with
                # no eula.txt and no server.properties, so it could never start
                # and had no port for the conflict checker to see. The operator
                # can drop a JAR in by hand; a half-built directory they cannot.
                jar_warning = f'Server created but JAR copy failed: {result}'

        # Create eula.txt for convenience
        eula_path = server_dir / 'eula.txt'
        if not eula_path.exists():
            eula_path.write_text('# By setting this to TRUE, you agree to the Minecraft EULA\neula=false\n')

        # Create server.properties with the provided settings
        if server_properties:
            properties_path = server_dir / 'server.properties'
            properties_content = _generate_server_properties(server_properties, name)
            properties_path.write_text(properties_content, encoding='utf-8')

    response = {'success': True, 'serverId': server_id}
    if jar_warning:
        response['warning'] = jar_warning
    if not approved:
        response['pendingApproval'] = True
        response['message'] = 'Server created and pending admin approval'
    if not is_admin and policy == 'notify':
        notification_manager.notify_admins(
            'action_notify', f'Server created — {user.get("username", "Unknown")}',
            f'{user.get("username", "Unknown")} created server "{name}".',
            ref_type='server', ref_id=server_id)

    return jsonify(response)


@app.route('/api/servers/<server_id>/setup-bedrock', methods=['POST'])
@server_access_required
def setup_bedrock_server(server_id):
    """
    Install the Bedrock Dedicated Server into an already-created server row.

    Validates everything it can up front, then hands the slow part (fetch,
    extract, configure) to a background thread so the request returns at
    once. Anything checked here fails as a plain 400 instead of disappearing
    into the progress feed after a ~100MB download.

    Args:
        server_id: Target server (path param). Must exist and have
            category == 'bedrock'.
        JSON body (all optional): 'serverName'; 'serverProperties' — the
            wizard's values ('server-port', 'server-portv6', 'max-players',
            'gamemode', 'force-gamemode', 'difficulty', 'level-seed',
            'allow-list' (or legacy 'white-list'), 'view-distance',
            'tick-distance', 'player-idle-timeout', 'level-name');
            'source' — 'auto' (default: use a cached build, download only if
            the bucket has none), 'local' (require a cached build) or
            'download' (force a fresh one); and 'localFile' to pin a specific
            cached archive, which implies source='local'.

    Returns:
        202-style api_success(progressId=..., message=...) as soon as the
        worker is running — progressId is the handle for the progress feed,
        not a completed install. 404 if the server does not exist; 400 for a
        non-Bedrock server, an invalid source/localFile, no matching cached
        build, an out-of-range or duplicate port, or IPv4 and IPv6 ports that
        collide.

    Side effects:
        Registers a progress entry with jar_bucket and starts a daemon thread
        running do_bedrock_setup() (see its docstring for what that writes).
        Note the IPv6 port: Bedrock binds both stacks, the wizard only asks
        for the IPv4 port, so server-portv6 is derived as IPv4 + 1 unless it
        is given explicitly — hardcoding 19133 would stop the second server
        from ever binding IPv6 (issue #44).
    """
    server_config = server_manager.get_server_config(server_id)
    if not server_config:
        return api_error('Server not found', 404)

    if server_config.get('category') != 'bedrock':
        return api_error('Server is not a Bedrock server', 400)

    server_dir = Path(server_config['serverPath'])
    progress_id = str(uuid.uuid4())
    
    # Accept server properties and name from request body
    data = request.get_json(silent=True) or {}
    server_properties = data.get('serverProperties', {})
    server_name = data.get('serverName', server_config.get('name', 'Bedrock Server'))

    # --- Where the Bedrock archive comes from (issue #43) ---
    # 'auto' (the default) installs from a cached archive in the JAR bucket and
    # only downloads when the bucket holds none — that is what makes creation
    # work on an offline host, or when the Minecraft CDN is unreachable.
    # 'local' pins a known-good cached build, 'download' forces a fresh one.
    # Resolving it here means a bad pin is a plain 400 instead of a failure
    # buried in the progress feed.
    source = str(data.get('source') or 'auto').strip().lower()
    if source not in ('auto', 'local', 'download'):
        return api_error('source must be one of: auto, local, download', 400)

    local_file = str(data.get('localFile') or '').strip()
    if local_file:
        if source == 'download':
            return api_error('localFile cannot be combined with source=download', 400)
        if not JarBucketManager.JAR_FILENAME_RE.match(local_file):
            return api_error('Invalid localFile name', 400)
        source = 'local'

    local_zip = None if source == 'download' else jar_bucket.find_local_bedrock_zip(local_file or None)
    if source == 'local' and not local_zip:
        return api_error(
            f'No usable cached Bedrock server named "{local_file}" in the JAR bucket'
            if local_file else
            'No cached Bedrock server in the JAR bucket (serverexecutables/bedrock)', 400)

    # --- Port assignment + collision check (issue #44) ---
    # create_server() only runs its duplicate-port check when the request carries
    # a 'server-port', and the wizard posts serverProperties:{} for Bedrock — the
    # port arrives here instead, so this is the only place it can be checked.
    #
    # Bedrock binds UDP on an IPv4 *and* an IPv6 port. The wizard only asks for
    # the IPv4 one, so derive the IPv6 port from it the way Bedrock's own
    # 19132/19133 defaults do rather than hardcoding 19133 — otherwise every
    # server created through the wizard claims 19133 and the second one can
    # never bind IPv6.
    #
    # Checking here, before the thread starts, means a clash is a plain 400
    # rather than a failure buried in the progress feed after a ~100MB download.
    # Run again on an installed server this is an update: it keeps the ports and
    # every setting the request does not mention.
    is_update = (server_dir / 'bedrock_server').exists()
    current_ports = server_manager.get_server_ports(server_id)
    port_v4 = _parse_port(server_properties.get(
        'server-port', current_ports.get('server-port', 19132)))
    if port_v4 is None:
        return api_error('server-port must be a number between 1 and 65535', 400)

    requested_v6 = server_properties.get('server-portv6')
    if requested_v6 is None and str(port_v4) == current_ports.get('server-port'):
        requested_v6 = current_ports.get('server-portv6')
    v6_derived = requested_v6 is None
    port_v6 = _parse_port(port_v4 + 1) if v6_derived else _parse_port(requested_v6)
    if port_v6 is None:
        # Say which port the caller actually has control over.
        return api_error(
            f'No IPv6 port is available for IPv4 port {port_v4} — pick a lower server-port'
            if v6_derived else 'server-portv6 must be a number between 1 and 65535', 400)
    if port_v6 == port_v4:
        return api_error(f'The IPv4 and IPv6 ports must differ (both are {port_v4})', 400)

    with server_manager.port_lock:
        conflict = _find_port_conflict((port_v4, port_v6), exclude_server_id=server_id)
    if conflict:
        port, owner = conflict
        if str(port) == str(port_v6):
            detail = ' (the IPv6 port, derived as IPv4 + 1)' if v6_derived else ' (the IPv6 port)'
        else:
            detail = ''
        return api_error(f'Port {port}{detail} is already in use by server: {owner}', 400)

    if is_update:
        held = _policy_gate(server_id, 'serverEdit', {'action': 'update Bedrock server'},
                            'updated the Bedrock server of')
        if held:
            return held

    # The worker checks this again; asked here too so that the usual case is a
    # plain error instead of a failure in the progress feed.
    with exclusive_server_files(server_id, 'the Bedrock setup'):
        pass

    # Initialize progress
    jar_bucket.set_progress(progress_id, {
        'status': 'initializing',
        'message': 'Starting Bedrock server download...',
        'kind': 'bedrock',
        'serverId': server_id,
        'progress': 0,
        'step': 1
    })

    def do_bedrock_setup():
        """
        Worker body of the setup: run steps 2-5 on a background thread.

        Closes over everything the request already validated (server_dir,
        progress_id, source/local_zip, port_v4/port_v6, server_name,
        server_properties). Takes no arguments and returns nothing — the
        outcome is published only through jar_bucket progress updates, which
        the client polls or receives over Socket.IO: a terminal
        status='complete' (progress 100, success=True) or status='error'
        with a message. Exceptions never escape the thread.

        Side effects:
            - Obtains the archive: uses the cached bucket build if there is
              one, else streams the CDN download to a hidden .part file,
              verifies it really is a Bedrock archive, and renames it into
              serverexecutables/bedrock so the next install works offline.
              If the bucket is not writable it downloads a throwaway copy
              into the server directory and deletes it afterwards.
            - Extracts over the server directory via safe_extractall(),
              skipping the preserve set (server.properties, permissions.json,
              allowlist.json, worlds/ and the panel's two dot-files) so an
              update never clobbers operator state.
            - chmods bedrock_server and writes the server.sh launcher that
              ServerInstance actually executes.
            - Writes server.properties from the wizard's values, with control
              characters stripped so no value can inject extra lines.
            - Re-checks both ports under server_manager.port_lock immediately
              before that write: the request-time check happened before a
              multi-minute download, so first writer wins and the loser fails
              here rather than silently sharing a port (issue #44).
            - Updates the server row with executable='server.sh'.
        """
        # A cached archive belongs to the operator and is never deleted; only a
        # throwaway copy downloaded into the server directory is cleaned up.
        zip_path = local_zip
        keep_zip = True
        temp_path = None
        try:
            if zip_path:
                # Step 2: nothing to fetch — the bucket already holds a build
                jar_bucket.update_progress(
                    progress_id,
                    status='downloading',
                    message=f'Using cached Bedrock server: {zip_path.name}',
                    source='local',
                    localFile=zip_path.name,
                    progress=80,
                    step=2,
                )
            else:
                # Step 2: Fetch download URL
                jar_bucket.update_progress(
                    progress_id,
                    status='downloading',
                    message='Fetching Bedrock server download URL...',
                    source='download',
                    progress=5,
                    step=2,
                )

                download_url, _ = jar_bucket._fetch_bedrock_download_url()
                if not download_url:
                    jar_bucket.update_progress(
                        progress_id,
                        status='error',
                        error='Could not get Bedrock server download URL. Put a Bedrock '
                              'server zip in serverexecutables/bedrock to install without '
                              'reaching the Minecraft CDN.',
                    )
                    return

                # Download the zip
                jar_bucket.update_progress(
                    progress_id,
                    status='downloading',
                    message='Downloading latest Bedrock server...',
                    progress=10,
                    step=2,
                )

                # Download into the JAR bucket, not the server directory, so the
                # next Bedrock server can be created from the local copy — one
                # online install is all an offline host needs (issue #43). If the
                # bucket isn't writable, fall back to the old throwaway copy.
                bucket_dir = jar_bucket.bedrock_bucket_dir()
                try:
                    bucket_dir.mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
                if bucket_dir.is_dir() and os.access(bucket_dir, os.W_OK):
                    target_dir = bucket_dir
                else:
                    target_dir = server_dir
                    keep_zip = False

                # The CDN names the file after the build (bedrock-server-<ver>.zip),
                # which is what lets the bucket hold more than one pinned build.
                cached_name = os.path.basename(urlparse(download_url).path)
                if not JarBucketManager.JAR_FILENAME_RE.match(cached_name):
                    cached_name = 'bedrock_server.zip'

                # Write to a hidden temp name and rename once complete, so a
                # concurrent setup never picks up a half-written archive.
                temp_path = target_dir / f'.{uuid.uuid4().hex}.part'

                # (connect, read) timeout — read applies per chunk, so a stalled
                # connection fails in seconds instead of holding the worker for
                # the full download budget (issue #13).
                response = requests.get(download_url, stream=True, timeout=(10, 30), headers={
                    'User-Agent': 'Mozilla/5.0 (Linux; x86_64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36'
                })
                response.raise_for_status()

                total_size = int(response.headers.get('content-length', 0))
                downloaded = 0

                with open(temp_path, 'wb') as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)
                            downloaded += len(chunk)
                            if total_size:
                                pct = 10 + int((downloaded / total_size) * 70)  # 10-80%
                                jar_bucket.update_progress(
                                    progress_id,
                                    status='downloading',
                                    message=f'Downloading... ({downloaded // 1024 // 1024} MB / {total_size // 1024 // 1024} MB)',
                                    progress=pct,
                                    total=total_size,
                                    downloaded=downloaded,
                                    step=2,
                                )

                # Only a real Bedrock archive earns a place in the bucket: a
                # truncated download or a CDN error page would otherwise sit
                # there as litter for every later install to skip over.
                if not jar_bucket.is_bedrock_zip(temp_path):
                    temp_path.unlink()
                    temp_path = None
                    raise Exception(
                        'Downloaded file is not a Bedrock server archive — no '
                        f'{JarBucketManager.BEDROCK_ZIP_MEMBER} inside {cached_name}')

                zip_path = target_dir / cached_name
                os.replace(temp_path, zip_path)
                temp_path = None

            # Step 3: Extract the zip
            jar_bucket.update_progress(
                progress_id,
                status='downloading',
                message='Extracting Bedrock server files...',
                progress=85,
                step=3,
            )
            
            # Preserve existing user files
            preserve_files = {'server.properties', 'permissions.json', 'allowlist.json', 'worlds',
                              BEDROCK_XUID_CACHE, BEDROCK_BANS_FILE}
            
            def is_preserved(name):
                return (any(name.startswith(pf) for pf in preserve_files)
                        and (server_dir / name).exists())

            with zipfile.ZipFile(zip_path, 'r') as zip_ref:
                safe_extractall(zip_ref, server_dir, skip=is_preserved)
            
            # Set executable permissions on Linux
            if os.name != 'nt':
                bedrock_exe = server_dir / 'bedrock_server'
                if bedrock_exe.exists():
                    os.chmod(str(bedrock_exe), 0o744)
            
            # Create server.sh launcher wrapper
            server_sh = server_dir / 'server.sh'
            with open(str(server_sh), 'w') as f:
                f.write(BEDROCK_LAUNCHER)
            if os.name != 'nt':
                os.chmod(str(server_sh), 0o755)
            
            # The bucket copy stays — it is what makes the next creation work
            # offline. Only a throwaway download into the server directory goes.
            if not keep_zip:
                zip_path.unlink()
            
            # Step 4: Write server.properties with user-selected settings
            jar_bucket.update_progress(
                progress_id,
                status='downloading',
                message='Writing server.properties...',
                progress=92,
                step=4,
            )
            
            properties_path = server_dir / 'server.properties'
            bedrock_props = {
                'server-name': server_name,
                'server-port': port_v4,
                'server-portv6': port_v6,
                'max-players': server_properties.get('max-players', 10),
                'gamemode': server_properties.get('gamemode', 'survival'),
                'force-gamemode': 'true' if server_properties.get('force-gamemode') else 'false',
                'difficulty': server_properties.get('difficulty', 'easy'),
                'level-seed': server_properties.get('level-seed', ''),
                'allow-cheats': 'false',
                'online-mode': 'true',
                # Bedrock's documented key is 'allow-list'; 'white-list' is accepted
                # here so older API clients keep working (issue #51)
                'allow-list': 'true' if server_properties.get(
                    'allow-list', server_properties.get('white-list')) else 'false',
                # Allowed ranges come from the Bedrock server.properties documentation
                'view-distance': _bedrock_int_property(server_properties, 'view-distance', 32, 4, 255),
                'tick-distance': _bedrock_int_property(server_properties, 'tick-distance', 4, 4, 12),
                'player-idle-timeout': _bedrock_int_property(server_properties, 'player-idle-timeout', 30, 0, 10080),
                'level-name': _bedrock_level_name(server_properties.get('level-name')),
                'default-player-permission-level': 'member',
            }
            lines = [
                '# Bedrock server properties',
                '# Generated by MServer',
                '',
            ]
            for key, value in bedrock_props.items():
                lines.append(f'{key}={_one_line(value)}')

            # Re-check under the lock and write while still holding it. The
            # request-time check above happened before a multi-minute download,
            # so a second Bedrock setup could have claimed these ports since;
            # whoever writes server.properties first wins, and the loser fails
            # here instead of silently sharing the port (issue #44).
            with server_manager.port_lock:
                conflict = _find_port_conflict((port_v4, port_v6), exclude_server_id=server_id)
                if conflict:
                    port, owner = conflict
                    raise Exception(
                        f'Port {port} was taken by server "{owner}" while this server '
                        f'was downloading. Delete this server and create it again on a free port.')
                if is_update and properties_path.exists():
                    keep = {'server-port', 'server-portv6', *server_properties}
                    if 'white-list' in server_properties:
                        keep.add('allow-list')
                    if 'serverName' in data:
                        keep.add('server-name')
                    _set_properties_keys(
                        properties_path, {k: v for k, v in bedrock_props.items() if k in keep})
                else:
                    properties_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
            
            # Update server config with the correct executable
            server_manager.update_server(server_id, executable='server.sh', version='latest')
            
            jar_bucket.update_progress(
                progress_id,
                status='complete',
                message='Bedrock server setup complete!',
                progress=100,
                step=5,
                success=True,
            )

        except Exception as e:
            if temp_path is not None and temp_path.exists():
                temp_path.unlink()
            # Never remove a cached bucket archive on failure — only the copy
            # this run made for its own use.
            if zip_path is not None and not keep_zip and zip_path.exists():
                zip_path.unlink()

            jar_bucket.update_progress(
                progress_id,
                status='error',
                error=f'Bedrock setup failed: {str(e)}',
            )
    
    def run_bedrock_setup():
        try:
            with exclusive_server_files(server_id, 'the Bedrock setup'):
                do_bedrock_setup()
        except ServerBusy as e:
            jar_bucket.update_progress(progress_id, status='error', error=str(e))

    thread = threading.Thread(target=run_bedrock_setup, daemon=True)
    thread.start()

    return api_success(progressId=progress_id, message='Starting Bedrock server setup...')


@app.route('/api/servers/import', methods=['POST'])
@permission_required('servers.create')
@limiter.limit("5 per 15 minutes")
def import_server():
    """
    Create a server from an uploaded ZIP of an existing server directory.

    Args:
        Multipart body: 'file' — a .zip of the server folder. Form fields:
            'name' (blank takes the archive's own), 'executableName' (the
            name of the JAR in the archive; auto-detected when blank),
            'javaArgs' (default DEFAULT_JAVA_ARGS), 'category' ('unmodded',
            'modded' or 'bedrock'; default 'unmodded'), 'port' (blank keeps
            the archive's) and 'engine'.

    Returns:
        200 {'success': True, 'serverId': ...}, plus 'pendingApproval' and a
        message when the serverCreate policy holds it for approval and
        'warning' when its port was taken and it was given another; 400 if
        the upload is missing, is not a .zip, or the extraction/registration
        fails; 500 on an unexpected error.

    Side effects:
        Saves the upload to uploads/ and removes it in a finally block.
        Delegates the real work to
        ServerManager.import_server_from_zip(), which extracts into a new
        servers/<id>/ directory and inserts the servers row owned by the
        caller. Under a 'require_approval' serverCreate policy the row is
        written unapproved (the server exists on disk but cannot be started
        until an admin approves it); under 'notify' it is created immediately
        and admins get a notification.
    """
    user_id, user = get_current_user()
    
    if 'file' not in request.files:
        return api_error('No file uploaded', 400)

    file = request.files['file']
    if not file.filename.endswith('.zip'):
        return api_error('File must be a ZIP archive', 400)

    name = request.form.get('name', '').strip()
    executable_name = request.form.get('executableName', '').strip()
    java_args = request.form.get('javaArgs', DEFAULT_JAVA_ARGS)
    category = request.form.get('category', 'unmodded')
    port = request.form.get('port', '').strip() or None
    engine = request.form.get('engine', '').strip() or None
    if category not in SERVER_CATEGORIES:
        return api_error(f'category must be one of: {", ".join(SERVER_CATEGORIES)}', 400)
    if port and not _parse_port(port):
        return api_error('port must be a number between 1 and 65535', 400)
    
    # Check action policy for server creation
    is_admin = group_manager.is_admin_group(user.get('groupId'))
    policy = settings_manager.get_policy('serverCreate')
    approved = is_admin or policy != 'require_approval'

    # Save uploaded file temporarily
    filename = secure_filename(file.filename)
    # Unique per request: two uploads of e.g. "world.zip" used to share one
    # temp file and overwrite — or delete — each other's.
    temp_path = UPLOADS_DIR / f'{uuid.uuid4().hex}-{filename}'
    
    try:
        file.save(str(temp_path))
        
        success, result = server_manager.import_server_from_zip(
            name, temp_path, java_args,
            executable_name=executable_name or None,
            owner=user_id,
            approved=approved,
            category=category,
            port=port,
            engine=engine
        )
        
        if success:
            response = {'success': True, 'serverId': result}
            port_note = server_manager.settle_port(result, port)
            if port_note:
                response['warning'] = port_note
            name = (server_manager.get_server_config(result) or {}).get('name', name)
            if not approved:
                response['pendingApproval'] = True
                response['message'] = 'Server imported and pending admin approval'
            if not is_admin and policy == 'notify':
                notification_manager.notify_admins(
                    'action_notify', f'Server imported — {user.get("username", "Unknown")}',
                    f'{user.get("username", "Unknown")} imported server "{name}".',
                    ref_type='server', ref_id=result)
            return jsonify(response)
        else:
            return api_error(result, 400)
    except Exception as e:
        return api_error(f'Import failed: {str(e)}', 500)
    finally:
        # Clean up temp file
        if temp_path.exists():
            temp_path.unlink()

@app.route('/api/servers/<server_id>/import-world', methods=['POST'])
@server_access_required
@limiter.limit("5 per 15 minutes")
def import_world(server_id):
    """
    Import a world ZIP into an existing server as its world folder, the one
    named by level-name in server.properties.

    level.dat may sit at the archive root or in a folder at any depth. With
    several candidates the one named like the server's world wins, then the
    shallowest that is not a separate Nether/End folder.

    Args:
        server_id: Target server (path param).
        Multipart body: 'file' — a .zip. Rate-limited to 5 per 15 minutes.

    Returns:
        200 api_success(); 400 for a missing/non-zip file, a corrupt archive,
        a ZIP whose members fail containment validation, or one with no
        locatable world; 404 if the server does not exist; 409 if it is
        running or another task holds it; 500 otherwise. Subject to the
        fileUpload policy.

    Side effects:
        **Destructive** — the existing world is replaced and there is no undo.
        That happens last: the archive is checked, unpacked to a scratch
        directory inside the server folder and searched for level.dat first,
        and the old world is moved aside until the new one is in place. The
        upload lands in uploads/; both it and the scratch directory are
        removed on all paths.
    """
    if 'file' not in request.files:
        return api_error('No file uploaded', 400)

    file = request.files['file']
    if not file.filename.endswith('.zip'):
        return api_error('File must be a ZIP archive', 400)

    server_config = server_manager.get_server_config(server_id)
    if not server_config:
        return api_error('Server not found', 404)

    try:
        world_dir = _world_directory(server_id)
    except ValueError as e:
        return api_error(str(e), 400)
    if not _upload_is_zip(file):
        return api_error('Invalid or corrupted ZIP file', 400)
    held = _policy_gate(server_id, 'fileUpload',
                        {'action': 'import world', 'filename': file.filename},
                        f'imported the world "{file.filename}" into')
    if held:
        return held
    return _import_world(server_id, file, server_config, world_dir)


@with_exclusive_server_files('a world import')
def _import_world(server_id, file, server_config, world_dir):
    """Replace a stopped server's world with an uploaded ZIP; see import_world()."""
    server_path = Path(server_config['serverPath']).resolve()
    scratch = server_path / f'{RESTORE_STAGING_PREFIX}{uuid.uuid4().hex}'
    filename = secure_filename(file.filename)
    # Unique per request: two uploads of e.g. "world.zip" used to share one
    # temp file and overwrite — or delete — each other's.
    temp_path = UPLOADS_DIR / f'{uuid.uuid4().hex}-{filename}'

    try:
        file.save(str(temp_path))

        unpacked = scratch / 'new'
        unpacked.mkdir(parents=True)
        with zipfile.ZipFile(temp_path, 'r') as zipf:
            try:
                safe_extractall(zipf, unpacked)
            except ValueError as e:
                return api_error(f'Invalid ZIP: {e}', 400)

        candidates = [p.parent for p in unpacked.rglob('level.dat') if p.is_file()]
        if not candidates:
            return api_error('Could not locate a valid world in the ZIP (level.dat not found)', 400)
        # A Spigot/Paper backup has world, world_nether and world_the_end side
        # by side, each with a level.dat of its own.
        imported = min(candidates, key=lambda p: (
            p.name != world_dir.name,
            p.name.endswith(('_nether', '_the_end')),
            len(p.parts), p.name))

        old_world = scratch / 'old'
        world_dir.parent.mkdir(parents=True, exist_ok=True)
        if world_dir.exists():
            world_dir.rename(old_world)
        try:
            imported.rename(world_dir)
        except OSError:
            if old_world.exists():
                old_world.rename(world_dir)
            raise

        return api_success()
    except zipfile.BadZipFile:
        return api_error('Invalid or corrupted ZIP file', 400)
    except Exception as e:
        return api_error(str(e), 500)
    finally:
        temp_path.unlink(missing_ok=True)
        shutil.rmtree(scratch, ignore_errors=True)

@app.route('/api/servers/<server_id>/upload-jar', methods=['POST'])
@server_access_required
@limiter.limit("10 per 15 minutes")
def upload_custom_jar(server_id):
    """Upload a custom JAR file for a server. Subject to the fileUpload policy."""
    if 'file' not in request.files:
        return api_error('No file uploaded', 400)

    file = request.files['file']
    if not file.filename.endswith('.jar'):
        return api_error('File must be a JAR file', 400)

    server_config = server_manager.get_server_config(server_id)
    if not server_config:
        return api_error('Server not found', 404)

    if server_config.get('category') == 'bedrock':
        return api_error('Bedrock servers do not use a JAR file', 400)
    if not _upload_is_zip(file):
        return api_error('Uploaded file is not a valid ZIP/JAR archive', 400)

    held = _policy_gate(server_id, _file_policies(server_config['serverPath'], 'server.jar'),
                        {'action': 'replace server JAR', 'filename': file.filename},
                        f'uploaded the server JAR "{file.filename}" to')
    if held:
        return held
    return _install_custom_jar(server_id, file, server_config)


@with_exclusive_server_files('a JAR upload')
def _install_custom_jar(server_id, file, server_config):
    """Make an uploaded JAR a stopped server's server.jar."""
    # The panel always launches server.jar — update_server() pins the
    # executable to that name — so the upload has to land under it. Saving it
    # under its own name left the server with a JAR it never ran (issue #110).
    # Written to a temp name first so a rejected upload cannot clobber a
    # working server.jar.
    server_path = Path(server_config['serverPath'])
    jar_path = server_path / 'server.jar'
    tmp_path = server_path / f'.upload-{uuid.uuid4().hex}.jar'

    try:
        file.save(str(tmp_path))

        rejected = reject_if_not_zip(tmp_path)
        if rejected:
            return rejected

        os.replace(tmp_path, jar_path)
        server_manager.update_server(server_id, serverType='custom')

        return api_success(executable='server.jar')
    except Exception as e:
        tmp_path.unlink(missing_ok=True)
        return api_error(str(e), 500)

@app.route('/api/servers/<server_id>', methods=['GET'])
@server_access_required
def get_server(server_id):
    """Get a specific server's configuration"""
    config = server_manager.get_server_config(server_id)
    if not config:
        return api_error('Server not found', 404)

    instance = server_manager.servers.get(server_id)
    is_running = instance is not None and instance.is_running()
    status = server_manager.status_of(server_id)

    # Enrich with managed.conf Engine/Version (authoritative source)
    server_dir = Path(config.get('serverPath', ''))
    managed = server_manager._read_managed_conf(server_dir) if server_dir.exists() else {}
    engine = managed.get('Engine') or config.get('serverType')
    version = managed.get('Version') or config.get('version')
    if engine and engine.lower() == 'imported':
        engine = None

    return api_success({
        'id': server_id,
        'running': is_running,
        'status': status,
        **config,
        'serverType': engine,
        'version': version,
        'publicModsDownload': managed.get('PublicModsDownload', 'true').lower() != 'false',
    })

@app.route('/api/servers/<server_id>', methods=['PUT'])
@server_access_required
def update_server(server_id):
    """
    Update a server's configuration. Subject to the serverEdit policy.

    JSON body: any of the fields GET returns; the edit form sends all of them.
    Only those that differ from the current settings are applied, so that is
    also all an approver sees and all that a later approval changes. Memory and
    CPU limits take effect at the server's next start, the rest at once.
    """
    _user_id, user = get_current_user()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return api_error('A JSON object is required', 400)
    if 'name' in data and not str(data['name'] or '').strip():
        return api_error('Server name is required', 400)
    if 'category' in data and data['category'] not in SERVER_CATEGORIES:
        return api_error(f'category must be one of: {", ".join(SERVER_CATEGORIES)}', 400)

    current = server_manager.get_server_config(server_id)
    server_dir = Path(current['serverPath'])
    managed = server_manager._read_managed_conf(server_dir) if server_dir.exists() else {}
    current['publicModsDownload'] = managed.get('PublicModsDownload', 'true').lower() != 'false'
    shown = {'serverType': managed.get('Engine'), 'version': managed.get('Version')}  # as GET has them
    # Approval is granted only through /api/admin/servers/<id>/approve, and the
    # launch file name follows from the category.
    fixed = ('created', 'owner', 'serverPath', 'approved', 'executable')
    changes = {k: v for k, v in data.items()
               if k in current and k not in fixed and v != current[k] and not (v and v == shown.get(k))}
    # managed.conf keeps an AutoStart of its own, which the edit form prefers.
    if 'autoStart' in data and 'AutoStart' in managed:
        if bool(data['autoStart']) != (managed['AutoStart'].lower() == 'true'):
            changes['autoStart'] = data['autoStart']
    if not changes:
        return api_success()

    def do_update():
        if server_manager.update_server(server_id, **changes):
            return jsonify({'success': True}), 200
        return api_error('Server not found', 404)

    server_name = current['name']
    result, status = check_action_policy(
        'serverEdit', user, {'action': 'edit settings', **changes, 'serverName': server_name},
        target_id=server_id, execute_fn=do_update, replay_json=changes,
        description=f'{user.get("username","Unknown")} edited server "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

@app.route('/api/servers/<server_id>', methods=['DELETE'])
@server_access_required
def delete_server(server_id):
    """Queue server deletion on the unified job queue (rmtree can be slow)."""
    user_id, user = get_current_user()
    delete_files = request.args.get('deleteFiles', 'false').lower() == 'true'

    cfg = server_manager.get_server_config(server_id)
    if not cfg:
        return api_error('Server not found', 404)
    server_name = cfg.get('name', server_id)

    def do_delete():
        job_id = job_manager.submit(
            'delete_server', f'Delete: {server_name}',
            params={'serverId': server_id, 'deleteFiles': delete_files},
            created_by=user_id, server_id=server_id)
        return jsonify({'started': True, 'jobId': job_id}), 202

    result, status = check_action_policy(
        'serverDelete', user,
        {'serverId': server_id, 'deleteFiles': delete_files, 'serverName': server_name},
        target_id=server_id, execute_fn=do_delete,
        description=f'{user.get("username","Unknown")} deleted server "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

@app.route('/api/servers/<server_id>/duplicate', methods=['POST'])
@server_access_required
def duplicate_server(server_id):
    """
    Create a copy of a server under a new name and port.

    Args:
        server_id: The server to copy (path param).
        JSON body: 'name' (required), 'port' (required; for Bedrock the IPv6
            port is derived as port + 1, as the create wizard does), 'motd'
            (optional), 'copyWorld' / 'copyMods' / 'copyPlayers' (default
            true), 'copySharing' (default false — share the copy with the
            same groups) and 'autoRestart' (default: the original's).

    Returns:
        202 {'started': True, 'jobId': ..., 'serverId': <new id>} plus
        'pendingApproval' when the serverCreate policy holds it. 403 without
        servers.create, 400 for a missing name or a bad or taken port.

    Side effects:
        Creates the new row (owned by the caller, like any created server)
        and claims its ports with a server.properties stub under
        server_manager.port_lock, then queues a duplicate_server job that
        copies the files. The job is serialized with the original's other
        jobs, so it never copies mid-backup or mid-restore; copying a running
        server's world is allowed but may catch it mid-save.
    """
    user_id, user = get_current_user()
    if not user_manager.user_has_permission(user, 'servers.create'):
        return api_error('You do not have permission to create servers', 403)
    source = server_manager.get_server_config(server_id)
    data = request.get_json(silent=True) or {}

    name = str(data.get('name') or '').strip()
    if not name:
        return api_error('Enter a name for the copy', 400)
    if len(name) > 100:
        return api_error('The name can be at most 100 characters', 400)

    is_bedrock = source.get('category') == 'bedrock'
    try:
        port = int(str(data.get('port', '')).strip())
    except (TypeError, ValueError):
        port = 0
    if not 1 <= port <= (65534 if is_bedrock else 65535):
        return api_error('Port must be a number between 1 and 65535', 400)
    ports = {'server-port': str(port)}
    if is_bedrock:
        ports['server-portv6'] = str(port + 1)

    # One line, no control characters: it lands in server.properties.
    motd = re.sub(r'[\x00-\x1f\x7f]', '', str(data.get('motd') or '')).strip()[:120]

    is_admin = group_manager.is_admin_group(user.get('groupId'))
    policy = settings_manager.get_policy('serverCreate')
    approved = is_admin or policy != 'require_approval'
    source_dir = Path(source['serverPath'])
    source_managed = server_manager._read_managed_conf(source_dir) if source_dir.exists() else {}

    with server_manager.port_lock:
        conflict = _find_port_conflict(ports.values())
        if conflict:
            conflict_port, owner_name = conflict
            detail = ' (the IPv6 port, port + 1)' if conflict_port != str(port) else ''
            return api_error(f'Port {conflict_port}{detail} is already in use by server: {owner_name}', 400)
        target_id = server_manager.create_server(
            name=name,
            executable=source.get('executable', 'server.jar'),
            java_args=source.get('javaArgs', DEFAULT_JAVA_ARGS),
            server_type=source.get('serverType'),
            version=source_managed.get('Version') or source.get('version'),
            owner=user_id,
            approved=approved,
            category=source.get('category', 'unmodded'),
            port=port,
            memory_limit_mb=source.get('memoryLimitMb', 0),
            cpu_limit_percent=source.get('cpuLimitPercent', 0),
            limit_action=source.get('limitAction', 'warn'),
            auto_restart=bool(data.get('autoRestart', source.get('autoRestart', False))),
            restart_attempts=source.get('restartAttempts', 3),
        )
        server_manager.copying.add(target_id)
        # Claim the ports now; the job copies the real file over this and
        # then writes the same ports back into it.
        target_dir = server_manager.get_server_path(target_id)
        (target_dir / 'server.properties').write_text(
            ''.join(f'{k}={v}\n' for k, v in ports.items()), encoding='utf-8')

    if data.get('copySharing'):
        group_manager.set_server_groups(target_id, group_manager.get_server_group_ids(server_id))

    source_name = source.get('name', server_id)
    job_id = job_manager.submit(
        'duplicate_server', f'Duplicate: {source_name} → {name}',
        params={
            'sourceId': server_id, 'targetId': target_id, 'ports': ports, 'motd': motd,
            'copyWorld': bool(data.get('copyWorld', True)),
            'copyMods': bool(data.get('copyMods', True)),
            'copyPlayers': bool(data.get('copyPlayers', True)),
        },
        created_by=user_id, server_id=server_id)

    if not is_admin and policy == 'notify':
        notification_manager.notify_admins(
            'action_notify', f'Server created — {user.get("username", "Unknown")}',
            f'{user.get("username", "Unknown")} duplicated "{source_name}" as "{name}".',
            ref_type='server', ref_id=target_id)
    response = {'started': True, 'jobId': job_id, 'serverId': target_id}
    if not approved:
        response['pendingApproval'] = True
    return jsonify(response), 202

@app.route('/api/servers/<server_id>/managed', methods=['GET'])
@server_access_required
def check_managed(server_id):
    """Check if a server has managed.conf and validate its fields"""
    is_managed = server_manager.is_managed(server_id)

    if not is_managed:
        return api_success({'managed': False, 'valid': False, 'missingFields': ['managed.conf file not found']})

    # Validate managed.conf
    is_valid, missing_fields = server_manager.validate_managed_conf(server_id)

    # Get current managed.conf data
    server_config = server_manager.get_server_config(server_id)
    server_dir = Path(server_config.get('serverPath', ''))
    managed_data = server_manager._read_managed_conf(server_dir)

    return api_success({
        'managed': True,
        'valid': is_valid,
        'missingFields': missing_fields,
        'data': managed_data
    })

@app.route('/api/servers/<server_id>/managed/enable', methods=['POST'])
@server_access_required
def enable_management(server_id):
    """Create managed.conf for a server"""
    success, message = server_manager.enable_management(server_id)
    if success:
        return api_success({'message': message})
    return api_error(message, 400)

@app.route('/api/servers/<server_id>/managed/update', methods=['POST'])
@server_access_required
def update_managed_conf(server_id):
    """Update fields in managed.conf"""
    data = request.get_json()

    if not data:
        return api_error('No data provided', 400)

    server_config = server_manager.get_server_config(server_id)
    if not server_config:
        return api_error('Server not found', 404)

    changes = {field: value for field, value in data.items()
               if field in server_manager.MANAGED_CONF_REQUIRED_FIELDS or field == 'EULAAcceptedAt'}
    held = _policy_gate(server_id, 'serverEdit', {'action': 'edit managed.conf', **changes},
                        'edited managed.conf of')
    if held:
        return held

    server_dir = Path(server_config.get('serverPath', ''))
    managed_conf = server_manager._read_managed_conf(server_dir)
    managed_conf.update(changes)

    server_manager._write_managed_conf(server_dir, managed_conf)

    return api_success({'message': 'Configuration updated'})


# ==================== Canned Commands API ====================

@app.route('/api/servers/<server_id>/canned-commands', methods=['GET'])
@server_access_required
def get_canned_commands(server_id):
    """Return the canned_commands.conf for a server, creating it if missing."""
    server_path = server_manager.get_server_path(server_id)
    conf_path = server_path / 'canned_commands.conf'
    server_manager._ensure_canned_commands_conf(server_path)
    try:
        data = json.loads(conf_path.read_text(encoding='utf-8'))
        # Migrate pre-rename (snake_case) files written before issue #29's camelCase pass
        data = {
            'autoExecute': data.get('autoExecute', data.get('auto_execute', False)),
            'commands': [
                {'cmdName': c.get('cmdName', c.get('cmd_name', '')), 'cmd': c.get('cmd', '')}
                for c in data.get('commands', [])
            ],
        }
        return api_success(data)
    except Exception as e:
        return api_error(str(e), 500)

@app.route('/api/servers/<server_id>/canned-commands', methods=['PUT'])
@server_access_required
def save_canned_commands(server_id):
    """Save (overwrite) the canned_commands.conf for a server."""
    server_path = server_manager.get_server_path(server_id)
    body = request.get_json()
    if body is None:
        return api_error('Invalid JSON', 400)

    auto_execute = bool(body.get('autoExecute', False))
    raw_commands = body.get('commands', [])

    # Sanitise each command entry
    commands = []
    for item in raw_commands:
        cmd_name = str(item.get('cmdName', '')).strip()[:25]
        cmd = str(item.get('cmd', '')).strip()
        if cmd_name and cmd:
            commands.append({'cmdName': cmd_name, 'cmd': cmd})

    conf_data = {'autoExecute': auto_execute, 'commands': commands}
    conf_path = server_path / 'canned_commands.conf'
    held = _policy_gate(
        server_id, 'serverEdit',
        {'action': 'edit quick commands', 'autoExecute': auto_execute,
         'commands': _preview('\n'.join(f'{c["cmdName"]}: {c["cmd"]}' for c in commands))},
        'edited the quick commands of', replaces=conf_path)
    if held:
        return held
    try:
        conf_path.write_text(json.dumps(conf_data, indent=2), encoding='utf-8')
        return api_success()
    except Exception as e:
        return api_error(str(e), 500)


@app.route('/api/servers/<server_id>/change-version', methods=['POST'])
@server_access_required
def change_server_version(server_id):
    """Change the server version.

    Era rules
    ---------
    Modern (26.1+): may only upgrade, never downgrade.  Cross-era moves blocked.
    Legacy (<=1.21.11): may upgrade/downgrade within the legacy tier only.
      Downgrades are allowed but include a warning in the response.
      Upgrades are capped at MC_LEGACY_MAX (1.21.11).
      Cannot cross to the modern era — create a new server instead.

    Subject to the serverEdit policy.
    """
    data = request.get_json()

    if not data:
        return api_error('No data provided', 400)

    new_version = data.get('version')

    if not new_version:
        return api_error('Version is required', 400)

    server_config = server_manager.get_server_config(server_id)
    if not server_config:
        return api_error('Server not found', 404)

    if server_config.get('category') == 'bedrock':
        # This route only swaps server.jar; for Bedrock it used to record the
        # new version and leave the old build in place.
        return api_error('Changing the version of a Bedrock server is not supported here', 400)

    server_dir = Path(server_config.get('serverPath', ''))
    managed_conf = server_manager._read_managed_conf(server_dir)
    current_version = managed_conf.get('Version') or server_config.get('version') or ''

    current_modern = mc_version_is_modern(current_version)
    new_modern = mc_version_is_modern(new_version)

    # --- Modern -> Legacy: blocked (the new world storage format is one-way) ---
    if current_modern and not new_modern:
        return api_error(
            f'Cannot downgrade a modern (26.1+) server to legacy version {new_version}. '
            f'The new world storage format is not backwards-compatible. '
            f'Create a new server if you need a legacy version.', 400)

    # --- Legacy -> Legacy: cap upgrades at the legacy tier max ---
    # (Crossing to a modern version is allowed below and is NOT subject to this cap.)
    if not current_modern and not new_modern and compare_mc_versions(new_version, MC_LEGACY_MAX) > 0:
        return api_error(
            f'Legacy servers cannot be upgraded beyond {MC_LEGACY_MAX} within the legacy tier. '
            f'Select a modern (26.1+) version to migrate to the new world format.', 400)

    held = _policy_gate(server_id, 'serverEdit',
                        {'action': 'change version', 'from': current_version, 'to': new_version},
                        f'changed the version from {current_version} to {new_version} on')
    if held:
        return held
    return _apply_version_change(server_id, new_version, current_version)


@with_exclusive_server_files('a version change')
def _apply_version_change(server_id, new_version, current_version):
    """Back up a stopped server, swap its server.jar and record the new version.
    The caller has checked that the change is allowed."""
    server_config = server_manager.get_server_config(server_id)
    server_dir = Path(server_config['serverPath'])
    managed_conf = server_manager._read_managed_conf(server_dir)
    current_modern = mc_version_is_modern(current_version)
    new_modern = mc_version_is_modern(new_version)

    # --- Determine warnings (informational only; these do NOT block the change) ---
    # world_conversion_warning: ONLY a Legacy -> Modern crossing triggers the one-way
    #   world-storage conversion. Same-generation changes never show it.
    # downgrade_warning: a same-generation downgrade (legacy->legacy or modern->modern)
    #   warns about feature differences / possible world corruption.
    world_conversion_warning = None
    downgrade_warning = None
    if not current_modern and new_modern:
        world_conversion_warning = (
            f'Minecraft {new_version} uses a new world storage format. Upgrading from '
            f'{current_version} will automatically convert your world the next time the '
            f'server starts, but this conversion is one-way and cannot be undone. '
            f'A backup has been created automatically.'
        )
    elif compare_mc_versions(new_version, current_version) < 0:
        downgrade_warning = (
            f'Downgrading from {current_version} to {new_version}: newer world data and '
            f'features may be incompatible with the older version and can cause feature '
            f'loss or world corruption. A backup has been created automatically.'
        )

    # Always create a safety backup before changing versions. World conversions
    # (Legacy -> Modern) are one-way and downgrades can corrupt data, so a backup
    # is mandatory — if it fails, abort the version change.
    try:
        # Create backup directory for this server
        backup_dir = BACKUPS_DIR / server_id
        backup_dir.mkdir(parents=True, exist_ok=True)

        timestamp = datetime.now().strftime('%Y-%m-%dT%H-%M-%S')
        backup_name = unused_backup_name(backup_dir, f'pre-version-change-{timestamp}.zip')
        backup_path = backup_dir / backup_name

        bk_size, checksum = write_server_backup(server_dir, backup_path)
        backup_scheduler._log_backup_event(server_id, {
            'type': 'pre-version-change',
            'backupName': backup_name,
            'size': bk_size,
            'is_incremental': False,
            'compressionLevel': 6,
            'verified': True,
            'checksum': checksum,
            'success': True
        })
    except Exception as e:
        return api_error(f'Failed to create mandatory pre-change backup: {str(e)}', 500)

    # Copy the new version JAR into the server directory (download first if needed)
    engine = managed_conf.get('Engine', server_config.get('serverType', 'vanilla'))
    server_type = engine.lower() if engine else 'vanilla'
    jar_dest = server_dir / 'server.jar'

    # Try local copy first; if the JAR isn't cached, download it from upstream
    jar_ok, jar_msg = jar_manager.copy_jar_to_server(server_type, new_version, jar_dest)
    if not jar_ok:
        dl_result = jar_bucket.download_jar(server_type, new_version)
        if not dl_result.get('success'):
            return api_error(
                f'Failed to download {server_type} {new_version} JAR: {dl_result.get("error", "Unknown error")}', 500)
        # Now copy the freshly-downloaded JAR
        jar_ok, jar_msg = jar_manager.copy_jar_to_server(server_type, new_version, jar_dest)
        if not jar_ok:
            return api_error(f'Downloaded JAR but failed to copy to server: {jar_msg}', 500)

    # Update version in DB and managed.conf
    server_manager.update_server(server_id, version=new_version)

    # Update version in managed.conf
    managed_conf['Version'] = new_version
    server_manager._write_managed_conf(server_dir, managed_conf)

    # Register the safety backup as a rollback point now that the change has
    # actually been committed — registered any earlier and an aborted swap would
    # leave the panel offering to undo a change that never happened. From here
    # the server's next run decides the point's fate: survive
    # ROLLBACK_HEALTH_WINDOW_SECONDS and it is marked verified, crash before
    # that and it is marked failed and offered as a one-click undo (issue #40).
    user_id, _user = get_current_user()
    rollback_point = None
    try:
        rollback_point = rollback_manager.create(
            server_id, backup_name, kind='version_change',
            label=f'Version change {current_version} → {new_version}',
            from_version=current_version, to_version=new_version,
            engine=engine, created_by=user_id)
    except Exception as e:
        app.logger.error(f'[Rollback] Could not record rollback point for {server_id}: {e}')

    response = {
        'success': True,
        'message': f'Version updated from {current_version} to {new_version}',
        'oldVersion': current_version,
        'newVersion': new_version,
        'backupCreated': True,
        'rollbackPointId': rollback_point['id'] if rollback_point else None,
    }
    # Surface at most one warning: the one-way conversion notice takes precedence.
    if world_conversion_warning:
        response['warning'] = world_conversion_warning
    elif downgrade_warning:
        response['warning'] = downgrade_warning
    return jsonify(response)

@app.route('/api/servers/<server_id>/eula', methods=['GET'])
@server_access_required
def check_eula(server_id):
    """Check if EULA has been accepted for a server"""
    # Bedrock servers don't require EULA acceptance
    server_config = server_manager.get_server_config(server_id)
    if server_config and server_config.get('category') == 'bedrock':
        return api_success({'accepted': True})
    accepted = server_manager.check_eula_accepted(server_id)
    return api_success({'accepted': accepted})

@app.route('/api/servers/<server_id>/eula/accept', methods=['POST'])
@server_access_required
def accept_eula(server_id):
    """Accept the EULA for a server"""
    success, message = server_manager.accept_eula(server_id)
    if success:
        return api_success({'message': message})
    return api_error(message, 400)

@app.route('/api/servers/<server_id>/start', methods=['POST'])
@server_access_required
def start_server(server_id):
    """Start a server"""
    user_id, user = get_current_user()
    cfg = server_manager.get_server_config(server_id)
    server_name = cfg.get('name', server_id) if cfg else server_id

    def do_start():
        success, message = server_manager.start_server(server_id)
        if success:
            return jsonify({'success': True, 'message': message}), 200
        return api_error(message, 400)

    result, status = check_action_policy(
        'serverLifecycle', user, {'serverId': server_id, 'action': 'start', 'serverName': server_name},
        target_id=server_id, execute_fn=do_start,
        description=f'{user.get("username","Unknown")} started server "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

@app.route('/api/servers/<server_id>/stop', methods=['POST'])
@server_access_required
def stop_server(server_id):
    """Stop a server gracefully"""
    user_id, user = get_current_user()
    cfg = server_manager.get_server_config(server_id)
    server_name = cfg.get('name', server_id) if cfg else server_id

    def do_stop():
        success, message = server_manager.stop_server(server_id)
        if success:
            return jsonify({'success': True, 'message': message}), 200
        return api_error(message, 400)

    result, status = check_action_policy(
        'serverLifecycle', user, {'serverId': server_id, 'action': 'stop', 'serverName': server_name},
        target_id=server_id, execute_fn=do_stop,
        description=f'{user.get("username","Unknown")} stopped server "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

@app.route('/api/servers/<server_id>/restart', methods=['POST'])
@server_access_required
def restart_server(server_id):
    """Restart a server: stop it, then start it again after a short delay"""
    user_id, user = get_current_user()
    cfg = server_manager.get_server_config(server_id)
    server_name = cfg.get('name', server_id) if cfg else server_id

    def do_restart():
        success, message = server_manager.restart_server(server_id)
        if success:
            return jsonify({'success': True, 'message': message}), 200
        return api_error(message, 400)

    result, status = check_action_policy(
        'serverLifecycle', user, {'serverId': server_id, 'action': 'restart', 'serverName': server_name},
        target_id=server_id, execute_fn=do_restart,
        description=f'{user.get("username","Unknown")} restarted server "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

@app.route('/api/servers/<server_id>/kill', methods=['POST'])
@server_access_required
def kill_server(server_id):
    """Forcefully kill a server process"""
    user_id, user = get_current_user()
    cfg = server_manager.get_server_config(server_id)
    server_name = cfg.get('name', server_id) if cfg else server_id

    def do_kill():
        success, message = server_manager.kill_server(server_id)
        if success:
            return jsonify({'success': True, 'message': message}), 200
        return api_error(message, 400)

    result, status = check_action_policy(
        'serverLifecycle', user, {'serverId': server_id, 'action': 'kill', 'serverName': server_name},
        target_id=server_id, execute_fn=do_kill,
        description=f'{user.get("username","Unknown")} killed server "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

@app.route('/api/servers/<server_id>/command', methods=['POST'])
@server_access_required
def send_command(server_id):
    """Send a command to a server"""
    data = request.get_json()
    command = data.get('command', '')
    
    success, message = server_manager.send_command(server_id, command)
    if success:
        return api_success()
    return api_error(message, 400)

@app.route('/api/servers/<server_id>/output', methods=['GET'])
@server_access_required
def get_server_output(server_id):
    """Get recent output from a server"""
    instance = server_manager.servers.get(server_id)
    if not instance:
        return api_success(output=[])

    lines = request.args.get('lines', 100, type=int)
    return api_success(output=instance.get_recent_output(lines))


# ==================== File Explorer API ====================

@app.route('/api/servers/<server_id>/files', methods=['GET'])
@server_access_required
def list_files(server_id):
    """List files in a server's directory"""
    requested_path = request.args.get('path', '')
    server_path = server_manager.get_server_path(server_id)
    
    if not is_safe_path(server_path, requested_path):
        return api_error('Access denied', 403)

    full_path = server_path / requested_path

    if not full_path.exists():
        return api_error('Path not found', 404)

    if full_path.is_file():
        return api_success({'isFile': True, 'path': requested_path})

    files = []
    try:
        for item in full_path.iterdir():
            try:
                stat = item.stat()
            except OSError:
                try:
                    stat = item.lstat()  # a link whose target is gone
                except OSError:
                    continue             # deleted while listing
            files.append({
                'name': item.name,
                'isDirectory': item.is_dir(),
                'size': stat.st_size,
                'modified': datetime.fromtimestamp(stat.st_mtime).isoformat()
            })
    except PermissionError:
        return api_error('Permission denied', 403)

    return api_success({'files': files, 'currentPath': requested_path})

@app.route('/api/servers/<server_id>/files/read', methods=['GET'])
@server_access_required
def read_server_file(server_id):
    """Read file content"""
    requested_path = request.args.get('path', '')
    server_path = server_manager.get_server_path(server_id)
    
    if not is_safe_path(server_path, requested_path):
        return api_error('Access denied', 403)

    full_path = server_path / requested_path

    if not full_path.is_file():
        return api_error('File not found', 404)
    if full_path.stat().st_size > MAX_EDITABLE_FILE_BYTES:
        return api_error('This file is too large to open in the editor. Download it instead.', 413)

    try:
        content = full_path.read_text(encoding='utf-8')
        return api_success({'content': content})
    except UnicodeDecodeError:
        return api_error('This is not a text file', 415)
    except Exception as e:
        return api_error(str(e), 500)

@app.route('/api/servers/<server_id>/files/write', methods=['POST'])
@server_access_required
def write_server_file(server_id):
    """Write file content. Subject to the policies in _file_policies()."""
    data = request.get_json()
    file_path = data.get('path', '')
    content = data.get('content', '')
    server_path = server_manager.get_server_path(server_id)
    
    if not is_safe_path(server_path, file_path):
        return api_error('Access denied', 403)

    full_path = server_path / file_path
    held = _policy_gate(server_id, _file_policies(server_path, file_path),
                        {'action': 'edit file', 'path': file_path, 'content': _preview(content)},
                        f'edited "{file_path}" on', replaces=full_path)
    if held:
        return held

    try:
        full_path.write_text(content, encoding='utf-8')
        return jsonify({'success': True})
    except Exception as e:
        return api_error(str(e), 500)

@app.route('/api/servers/<server_id>/logs', methods=['GET'])
@server_access_required
def read_server_logs(server_id):
    """Read latest.log from the logs folder"""
    server_config = server_manager.get_server_config(server_id)
    if not server_config:
        return jsonify({'content': 'Server not found.', 'success': False})
    
    # Bedrock servers don't have log files - they only output to console
    if server_config.get('category') == 'bedrock':
        return jsonify({
            'content': 'Bedrock servers do not store log files.\n\nConsole output is available in the Console tab while the server is running.',
            'success': False
        })
    
    server_path = server_manager.get_server_path(server_id)
    logs_path = server_path / 'logs' / 'latest.log'
    
    if not logs_path.exists():
        return jsonify({'content': 'No logs available. The server may not have been started yet.', 'success': False})
    
    try:
        content = logs_path.read_text(encoding='utf-8', errors='replace')
        return jsonify({'content': content, 'success': True})
    except Exception as e:
        return jsonify({'content': f'Error reading logs: {str(e)}', 'success': False})

# ==================== NBT File Endpoints ====================

# nbt_editor is one shared NBTEditor, and it carries per-file state between
# calls: read_file() records the file's compression on the instance and
# write_file() reads it back. Two NBT requests interleaving on different
# threads could therefore write a file with the other one's compression
# (issue #113). The files are small and edits are rare, so the routes simply
# take turns.
_nbt_lock = threading.Lock()


def _nbt_serialized(f):
    """Run an NBT route while holding _nbt_lock."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        with _nbt_lock:
            return f(*args, **kwargs)
    return decorated_function


@app.route('/api/servers/<server_id>/nbt/read', methods=['GET'])
@server_access_required
@_nbt_serialized
def read_nbt_file(server_id):
    """Read and parse an NBT file (.dat)"""
    requested_path = request.args.get('path', '')
    server_path = server_manager.get_server_path(server_id)
    
    if not is_safe_path(server_path, requested_path):
        return api_error('Access denied', 403)

    full_path = server_path / requested_path

    if not full_path.exists():
        return api_error('File not found', 404)

    try:
        nbt_data = nbt_editor.read_file(full_path)
        return jsonify({
            'success': True,
            'data': nbt_data,
            'compression': nbt_editor.compression
        })
    except Exception as e:
        return api_error(f'Failed to parse NBT file: {str(e)}', 500)

@app.route('/api/servers/<server_id>/nbt/write', methods=['POST'])
@server_access_required
@_nbt_serialized
def write_nbt_file(server_id):
    """Write modified NBT data back to file"""
    data = request.get_json()
    file_path = data.get('path', '')
    nbt_data = data.get('data')
    compression = data.get('compression', 'gzip')
    server_path = server_manager.get_server_path(server_id)
    
    if not is_safe_path(server_path, file_path):
        return api_error('Access denied', 403)

    full_path = server_path / file_path
    held = _policy_gate(server_id, _file_policies(server_path, file_path),
                        {'action': 'edit NBT file', 'path': file_path},
                        f'edited "{file_path}" on', replaces=full_path)
    if held:
        return held

    try:
        nbt_editor.compression = compression
        nbt_editor.write_file(full_path, nbt_data)
        return jsonify({'success': True, 'message': 'NBT file saved'})
    except Exception as e:
        return api_error(f'Failed to write NBT file: {str(e)}', 500)

@app.route('/api/servers/<server_id>/nbt/update', methods=['POST'])
@server_access_required
@_nbt_serialized
def update_nbt_value(server_id):
    """Update a single value in an NBT file"""
    data = request.get_json()
    file_path = data.get('path', '')
    tag_path = data.get('tagPath', [])
    new_value = data.get('value')
    server_path = server_manager.get_server_path(server_id)
    
    if not is_safe_path(server_path, file_path):
        return api_error('Access denied', 403)

    full_path = server_path / file_path
    held = _policy_gate(server_id, _file_policies(server_path, file_path),
                        {'action': 'change NBT value', 'path': file_path,
                         'tag': _preview(tag_path, 500), 'value': _preview(new_value)},
                        f'edited "{file_path}" on')
    if held:
        return held

    try:
        nbt_data = nbt_editor.read_file(full_path)
        nbt_data = nbt_editor.update_value(nbt_data, tag_path, new_value)
        nbt_editor.write_file(full_path, nbt_data)
        return jsonify({'success': True, 'message': 'Value updated'})
    except Exception as e:
        return api_error(f'Failed to update NBT value: {str(e)}', 500)

@app.route('/api/servers/<server_id>/nbt/add', methods=['POST'])
@server_access_required
@_nbt_serialized
def add_nbt_tag(server_id):
    """Add a new tag to an NBT file"""
    data = request.get_json()
    file_path = data.get('path', '')
    parent_path = data.get('parentPath', [])
    new_tag = data.get('tag')
    server_path = server_manager.get_server_path(server_id)
    
    if not is_safe_path(server_path, file_path):
        return api_error('Access denied', 403)

    full_path = server_path / file_path
    held = _policy_gate(server_id, _file_policies(server_path, file_path),
                        {'action': 'add NBT tag', 'path': file_path,
                         'parent': _preview(parent_path, 500), 'tag': _preview(new_tag)},
                        f'edited "{file_path}" on')
    if held:
        return held

    try:
        nbt_data = nbt_editor.read_file(full_path)
        nbt_data = nbt_editor.add_tag(nbt_data, parent_path, new_tag)
        nbt_editor.write_file(full_path, nbt_data)
        return jsonify({'success': True, 'message': 'Tag added'})
    except Exception as e:
        return api_error(f'Failed to add NBT tag: {str(e)}', 500)

@app.route('/api/servers/<server_id>/nbt/delete', methods=['POST'])
@server_access_required
@_nbt_serialized
def delete_nbt_tag(server_id):
    """Delete a tag from an NBT file"""
    data = request.get_json()
    file_path = data.get('path', '')
    tag_path = data.get('tagPath', [])
    server_path = server_manager.get_server_path(server_id)
    
    if not is_safe_path(server_path, file_path):
        return api_error('Access denied', 403)

    full_path = server_path / file_path
    held = _policy_gate(server_id, _file_policies(server_path, file_path),
                        {'action': 'delete NBT tag', 'path': file_path,
                         'tag': _preview(tag_path, 500)},
                        f'edited "{file_path}" on')
    if held:
        return held

    try:
        nbt_data = nbt_editor.read_file(full_path)
        nbt_data = nbt_editor.delete_tag(nbt_data, tag_path)
        nbt_editor.write_file(full_path, nbt_data)
        return jsonify({'success': True, 'message': 'Tag deleted'})
    except Exception as e:
        return api_error(f'Failed to delete NBT tag: {str(e)}', 500)


# ==================== Player Management Endpoints ====================

def get_player_uuid(player_name):
    """Look up a JAVA player's UUID from the Mojang API. Java only (issue #49).

    Mojang has no record of Bedrock players — they are identified by XUID, and
    Bedrock exposes no gamertag lookup at all — so this returns (None, None) for
    every Bedrock gamertag. Never call it on a Bedrock path: resolve those with
    _bedrock_resolve_xuid(), which reads the console-learned XUID cache and
    allowlist.json, or takes an XUID directly. The three player routes that use
    this (ops / whitelist / ban) each return from their _is_bedrock_server()
    branch before reaching it; keep it that way when adding another.

    Returns (uuid_with_dashes, canonical_name) or (None, None).
    """
    try:
        response = requests.get(
            f'https://api.mojang.com/users/profiles/minecraft/{quote(player_name, safe="")}',
            timeout=5)
        if response.status_code == 200:
            data = response.json()
            # Format UUID with dashes
            uuid_raw = data.get('id', '')
            if len(uuid_raw) == 32:
                uuid_formatted = f"{uuid_raw[:8]}-{uuid_raw[8:12]}-{uuid_raw[12:16]}-{uuid_raw[16:20]}-{uuid_raw[20:]}"
                return uuid_formatted, data.get('name', player_name)
        return None, None
    except Exception:
        return None, None


def _running_instance(server_id):
    """Return the live ServerInstance if the server is running, else None.

    Player-management actions (op/ban/whitelist/...) must be applied through the
    server console while it is running: this makes them take effect immediately
    AND lets the server persist its own ops.json/whitelist.json/banned-*.json.
    Editing those files directly behind a running server's back doesn't apply
    live and gets overwritten from the server's in-memory state on its next
    change. Direct file editing is therefore only correct while the server is
    stopped."""
    inst = server_manager.servers.get(server_id)
    return inst if (inst and inst.is_running()) else None


def _safe_player_token(name):
    """Sanitize a player name for use in a single console command line.

    Returns the trimmed name, or None if it isn't a single safe token. Java
    usernames are [A-Za-z0-9_]{1,16}; rejecting anything else stops a name with
    whitespace/newlines from smuggling a second console command."""
    if not name:
        return None
    name = name.strip()
    if not re.match(r'^[A-Za-z0-9_]{1,16}$', name):
        return None
    return name


def _safe_console_text(text):
    """Collapse newlines so free text (e.g. a ban reason) stays on one console line."""
    return re.sub(r'[\r\n]+', ' ', str(text or '')).strip()


VALID_MESSAGE_COLORS = {
    'black', 'dark_blue', 'dark_green', 'dark_aqua', 'dark_red',
    'dark_purple', 'gold', 'gray', 'dark_gray', 'blue', 'green',
    'aqua', 'red', 'light_purple', 'yellow', 'white'
}


def _safe_message_target(target):
    """Validate a message target for use in a single console command line.

    Accepts a selector (@a/@p/@r/@s/@e, optionally with one [...] argument
    block) or a player name (letters/digits/underscore; interior spaces
    allowed for Bedrock gamertags). Returns the trimmed target, or None —
    anything else (newlines especially) could smuggle a second command."""
    target = (target or '').strip()
    if re.match(r'^@[aprse](\[[^\[\]\r\n]*\])?$', target):
        return target
    if re.match(r'^[A-Za-z0-9_][A-Za-z0-9_ ]{0,31}$', target):
        return target
    return None


def _run_player_action(server_id, payload, execute_fn, description):
    """Run a player-management change under the playerManagement policy.

    payload describes the change for an approver; description completes
    "<username> … on <server>".
    """
    _, user = get_current_user()
    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)
    result, status = check_action_policy(
        'playerManagement', user,
        {'serverId': server_id, 'serverName': server_name, **payload},
        target_id=server_id, execute_fn=execute_fn,
        description=f'{user.get("username", "Unknown")} {description} on "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status


def _name_from_json_by_uuid(server_path, filename, uuid):
    """Resolve a player's name from a Minecraft list file (ops/whitelist/banned) by uuid."""
    f = server_path / filename
    if f.exists():
        try:
            with open(f, 'r') as fh:
                for entry in json.load(fh):
                    if entry.get('uuid') == uuid:
                        return entry.get('name')
        except Exception:
            pass
    return None


def _resolve_java_player(server_path, player_name, player_uuid):
    """Resolve a Java player to (uuid, name) for the ops/whitelist/ban routes.

    The stopped-server path of add_operator(), add_to_whitelist() and
    ban_player() all need the same two values before they can append an entry
    to ops.json / whitelist.json / banned-players.json. A running server is
    driven by console command instead and returns before reaching this.

    Args:
        server_path: The server directory, searched for usercache.json.
        player_name: Name from the request body; may be ''.
        player_uuid: UUID from the request body; may be ''. Takes precedence
            over player_name when both are supplied.

    Returns:
        (uuid, name, None) on success, or (None, None, error_response) when
        the caller should return that response as-is — 400 if neither
        identifier was supplied, 404 if a name could not be resolved. Callers
        follow the same shape as reject_if_not_zip():

            resolved_uuid, actual_name, error = _resolve_java_player(...)
            if error:
                return error

    Side effects:
        A name-only request calls get_player_uuid(), which hits the Mojang
        API with a 5s timeout — so this is Java-only and must never be reached
        on a Bedrock path, where it would always 404 (see get_player_uuid).
        A supplied UUID is trusted as given and never fails: usercache.json is
        consulted only to put a friendly name on it, and a UUID the cache does
        not know still resolves, falling back to the supplied name, or to the
        UUID itself when no name was sent.
    """
    if player_uuid:
        usercache_file = server_path / 'usercache.json'
        if usercache_file.exists():
            try:
                with open(usercache_file, 'r') as f:
                    for entry in json.load(f):
                        if entry.get('uuid') == player_uuid:
                            return player_uuid, entry.get('name', player_uuid), None
            except Exception:
                pass
        return player_uuid, player_name or player_uuid, None

    if player_name:
        resolved_uuid, actual_name = get_player_uuid(player_name)
        if not resolved_uuid:
            return None, None, api_error(
                f'Could not find player "{player_name}". Make sure the name is correct.', 404)
        return resolved_uuid, actual_name, None

    return None, None, api_error('Player name or UUID is required', 400)


# ==================== Bedrock player management ====================
#
# Bedrock Dedicated Server stores none of the Java files. Operators live in
# permissions.json keyed by XUID, the allow list lives in allowlist.json
# (name + optional xuid + ignoresPlayerLimit), player data is inside the world's
# LevelDB, and there is no ban list at all. Both JSON files are re-read on demand
# by the 'permission reload' / 'allowlist reload' console commands, so the panel
# writes the file and then asks a running server to reload it — unlike Java,
# where the file must be driven through op/whitelist/ban console commands.

BEDROCK_PERMISSIONS = ('visitor', 'member', 'operator')

BEDROCK_NO_BANS_MESSAGE = (
    'Bedrock Dedicated Server does not expose client IPs on the console, so the '
    'panel cannot enforce IP bans. Ban the player instead, or use the allow list.'
)


def _is_bedrock_server(server_id):
    """True if this server is a Bedrock server."""
    cfg = server_manager.get_server_config(server_id)
    return bool(cfg and cfg.get('category') == 'bedrock')


def _safe_bedrock_name(name):
    """Sanitize a Bedrock gamertag for use in a single console command line.

    Gamertags are 3-16 characters and may contain spaces, so unlike Java names
    they get quoted when sent; anything with a quote, backslash or newline is
    rejected so it cannot close the quoting and smuggle a second command."""
    name = (name or '').strip()
    if not re.match(r'^[A-Za-z0-9_][A-Za-z0-9_ .\-]{0,31}$', name):
        return None
    return name


def _safe_xuid(xuid):
    """Return the XUID if it is a plain decimal id, else None."""
    xuid = str(xuid or '').strip()
    return xuid if re.match(r'^\d{1,20}$', xuid) else None


def _read_json_list(path):
    """Read a JSON array from path, returning [] when missing or unreadable."""
    if not path.exists():
        return []
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _write_json_list(path, data):
    """Write a JSON array, matching the formatting Bedrock itself uses."""
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2)


def _bedrock_known_players(server_path):
    """Return the known gamertag <-> XUID pairs for a Bedrock server.

    Sources, merged in increasing order of trust: the panel's console-learned
    cache, then allowlist.json (Bedrock fills in the xuid there itself on first
    join). Returns (by_name_lower, by_xuid)."""
    by_name, by_xuid = {}, {}

    def record(name, xuid):
        if not xuid:
            return
        if name:
            by_name[name.lower()] = xuid
            by_xuid[xuid] = name

    try:
        cache_file = server_path / BEDROCK_XUID_CACHE
        if cache_file.exists():
            with open(cache_file, 'r', encoding='utf-8') as f:
                cache = json.load(f)
            if isinstance(cache, dict):
                for name, xuid in cache.items():
                    record(name, _safe_xuid(xuid))
    except Exception:
        pass

    for entry in _read_json_list(server_path / 'allowlist.json'):
        if isinstance(entry, dict):
            record(entry.get('name'), _safe_xuid(entry.get('xuid')))

    return by_name, by_xuid


def _bedrock_resolve_xuid(server_path, name=None, xuid=None):
    """Resolve a Bedrock player's XUID from an explicit value or a known gamertag."""
    explicit = _safe_xuid(xuid)
    if explicit:
        return explicit
    if not name:
        return None
    by_name, _ = _bedrock_known_players(server_path)
    return by_name.get(name.strip().lower())


def _bedrock_reload(server_id, subsystem):
    """Ask a running Bedrock server to re-read permissions.json / allowlist.json.

    Returns True if the reload was sent (i.e. the change is live), False if the
    server is stopped and will simply pick the file up at next start."""
    inst = _running_instance(server_id)
    if not inst:
        return False
    inst.send_command(f'{subsystem} reload')
    return True


def _bedrock_applied_suffix(live):
    """Say plainly whether a running server was asked to reload the file."""
    return ' (reloaded on the running server)' if live else ' (applies on next start)'


def _bedrock_apply_permission(server_id, server_path, xuid, permission, label):
    """Upsert a permissions.json entry and reload it on a running server."""
    try:
        perms_file = server_path / 'permissions.json'
        entries = _read_json_list(perms_file)
        for entry in entries:
            if isinstance(entry, dict) and _safe_xuid(entry.get('xuid')) == xuid:
                entry['permission'] = permission
                break
        else:
            # Only the two documented keys — BDS validates this file on load.
            entries.append({'permission': permission, 'xuid': xuid})
        _write_json_list(perms_file, entries)
        live = _bedrock_reload(server_id, 'permission')
        return jsonify({
            'success': True,
            'message': f'{label} set to {permission}{_bedrock_applied_suffix(live)}'
        }), 200
    except Exception as e:
        return api_error(str(e), 500)


def _bedrock_remove_permission(server_id, server_path, xuid, label):
    """Drop a permissions.json entry (back to the server-wide default permission)."""
    try:
        perms_file = server_path / 'permissions.json'
        entries = _read_json_list(perms_file)
        remaining = [e for e in entries
                     if not (isinstance(e, dict) and _safe_xuid(e.get('xuid')) == xuid)]
        if len(remaining) == len(entries):
            return api_error('No permission entry for that XUID', 404)
        _write_json_list(perms_file, remaining)
        live = _bedrock_reload(server_id, 'permission')
        return jsonify({
            'success': True,
            'message': f'{label} removed from permissions.json{_bedrock_applied_suffix(live)}'
        }), 200
    except Exception as e:
        return api_error(str(e), 500)


def _bedrock_permission_label(server_path, xuid, name=None):
    """Best display name for a Bedrock player: given name, known gamertag, else XUID."""
    if name:
        return name
    _, by_xuid = _bedrock_known_players(server_path)
    return by_xuid.get(xuid) or xuid


# ── Panel-side ban list (issue #82) ───────────────────────────────────────────
#
# BDS has no ban list, so the panel keeps its own and enforces it by kicking on
# connect — see ServerInstance._enforce_bedrock_ban. Two consequences the UI has
# to be honest about: the ban only holds while the server runs under the panel,
# and the player is kicked just after connecting rather than blocked at the door.

def _bedrock_ban_expiry(expires):
    """Parse a ban's expiry into an aware datetime, or None for a permanent ban.

    Raises ValueError on a value that is neither 'forever' nor a parseable
    timestamp, so a typo can't quietly become a permanent ban."""
    expires = str(expires or 'forever').strip()
    if not expires or expires.lower() == 'forever':
        return None
    when = datetime.fromisoformat(expires.replace('Z', '+00:00'))
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _bedrock_ban_expired(entry, now=None):
    """True if this ban entry's expiry has passed."""
    try:
        when = _bedrock_ban_expiry(entry.get('expires'))
    except ValueError:
        return False  # unparseable: keep enforcing rather than silently lifting it
    return when is not None and (now or datetime.now(timezone.utc)) >= when


def _bedrock_active_bans(server_path):
    """The panel's Bedrock ban entries that are still in force."""
    return [e for e in _read_json_list(server_path / BEDROCK_BANS_FILE)
            if isinstance(e, dict) and not _bedrock_ban_expired(e)]


def _bedrock_ban_for(server_path, name=None, xuid=None):
    """Return the in-force ban entry matching this player, if any.

    The XUID is authoritative; the gamertag is the fallback for a ban placed
    before the player was ever seen, since Bedrock only reveals an XUID on
    connect. Read straight from disk on every call: the file is tiny, joins are
    infrequent, and it keeps the enforcement path free of cache invalidation."""
    xuid = _safe_xuid(xuid)
    lname = (name or '').strip().lower()
    for entry in _bedrock_active_bans(server_path):
        if xuid and _safe_xuid(entry.get('xuid')) == xuid:
            return entry
        if lname and str(entry.get('name', '')).strip().lower() == lname:
            return entry
    return None


def _bedrock_kick_if_online(server_id, name, reason):
    """Kick a just-banned player who is already connected. True if a kick was sent."""
    inst = _running_instance(server_id)
    if not inst:
        return False
    online = next((p for p in inst.online_players if p.lower() == name.lower()), None)
    target = _safe_bedrock_name(online) if online else None
    if not target:
        return False
    inst.send_command(f'kick "{target}" {_safe_console_text(reason)}'.strip())
    return True


@app.route('/api/servers/<server_id>/players/online', methods=['GET'])
@limiter.limit(POLLED_READ_LIMIT)
@server_access_required
def get_online_players(server_id):
    """Get currently online players tracked from console output"""
    instance = server_manager.servers.get(server_id)
    if not instance or not instance.is_running():
        return api_success({'online': [], 'count': 0})
    players = [
        {'name': name, 'since': since}
        for name, since in instance.online_players.items()
    ]
    return api_success({'online': players, 'count': len(players)})

@app.route('/api/servers/<server_id>/players/<uuid>/stats', methods=['GET'])
@server_access_required
def get_player_stats(server_id, uuid):
    """Read player statistics from world/stats/<uuid>.json"""
    server_path = server_manager.get_server_path(server_id)
    stats_file = None

    for item in server_path.iterdir():
        if not item.is_dir():
            continue
        # 26.1+ path: world/players/stats/<uuid>.json  (see get_playerdata)
        new_path = item / 'players' / 'stats' / f'{uuid}.json'
        if new_path.exists():
            stats_file = new_path
            break
        # Legacy (<= 1.21.x) path: world/stats/<uuid>.json
        old_path = item / 'stats' / f'{uuid}.json'
        if old_path.exists():
            stats_file = old_path
            break

    if not stats_file:
        return api_error('Stats file not found for this player', 404)

    try:
        with open(stats_file, 'r', encoding='utf-8') as f:
            raw = json.load(f)

        # Flatten nested stat categories
        stats = raw.get('stats', raw)
        flat = {}
        for category, entries in stats.items():
            if isinstance(entries, dict):
                for stat_key, value in entries.items():
                    display_cat = category.replace('minecraft:', '')
                    display_key = stat_key.replace('minecraft:', '')
                    flat[f'{display_cat}.{display_key}'] = value

        highlights = {
            'playtimeTicks': flat.get('custom.play_time', flat.get('custom.play_one_minute', 0)),
            'deaths': flat.get('custom.deaths', 0),
            'playerKills': flat.get('custom.player_kills', 0),
            'mobKills': flat.get('custom.mob_kills', 0),
            'damageDealt': flat.get('custom.damage_dealt', 0),
            'damageTaken': flat.get('custom.damage_taken', 0),
            'jumps': flat.get('custom.jump', 0),
            'distanceWalkedCm': flat.get('custom.walk_one_cm', 0),
        }
        return api_success({'stats': flat, 'highlights': highlights})
    except Exception as e:
        return api_error(str(e), 500)

@app.route('/api/servers/<server_id>/players/<uuid>/inventory', methods=['GET'])
@server_access_required
@_nbt_serialized
def get_player_inventory(server_id, uuid):
    """Extract inventory, armor and ender chest from player NBT data"""
    server_path = server_manager.get_server_path(server_id)
    player_dat = None

    for item in server_path.iterdir():
        if not item.is_dir():
            continue
        # 26.1+ path: world/players/data/<uuid>.dat  (see get_playerdata)
        new_path = item / 'players' / 'data' / f'{uuid}.dat'
        if new_path.exists():
            player_dat = new_path
            break
        # Legacy (<= 1.21.x) path: world/playerdata/<uuid>.dat
        old_path = item / 'playerdata' / f'{uuid}.dat'
        if old_path.exists():
            player_dat = old_path
            break

    if not player_dat:
        return api_error('Player data file not found', 404)

    try:
        nbt_data = nbt_editor.read_file(player_dat)
        nbt_json = nbt_editor.to_dict(nbt_data)

        inventory = nbt_json.get('Inventory') or []
        # A player's armor and off-hand are inventory slots up to 1.21.4 and
        # entries of 'equipment' from 1.21.5 on.
        equipment = nbt_json.get('equipment') or {}
        worn = [equipment.get(slot) for slot in ('head', 'chest', 'legs', 'feet')]
        armor = [i for i in worn if i] or [i for i in inventory if i.get('Slot') in (100, 101, 102, 103)]
        offhand = ([equipment['offhand']] if equipment.get('offhand')
                   else [i for i in inventory if i.get('Slot') == -106])

        return api_success({
            'inventory': [i for i in inventory if i.get('Slot') not in (100, 101, 102, 103, -106)],
            'armor': armor,
            'enderChest': nbt_json.get('EnderItems') or [],
            'offhand': offhand,
            'health': nbt_json.get('Health'),
            'food': nbt_json.get('foodLevel'),
            'xpLevel': nbt_json.get('XpLevel'),
            'gameType': nbt_json.get('playerGameType'),
        })
    except Exception as e:
        return api_error(str(e), 500)

@app.route('/api/servers/<server_id>/players/banned-ips', methods=['GET'])
@server_access_required
def get_banned_ips(server_id):
    """Get banned IPs list (Bedrock exposes no client IPs)"""
    if _is_bedrock_server(server_id):
        return api_success({'bannedIps': [], 'supported': False, 'message': BEDROCK_NO_BANS_MESSAGE})

    server_path = server_manager.get_server_path(server_id)
    banned_ips_file = server_path / 'banned-ips.json'
    try:
        if banned_ips_file.exists():
            with open(banned_ips_file, 'r') as f:
                banned_ips = json.load(f)
            return api_success({'bannedIps': banned_ips})
        return api_success({'bannedIps': []})
    except Exception as e:
        return api_error(str(e), 500)

@app.route('/api/servers/<server_id>/players/banned-ips', methods=['POST'])
@server_access_required
def ban_ip(server_id):
    """Ban an IP address (Bedrock exposes no client IPs)"""
    if _is_bedrock_server(server_id):
        return api_error(BEDROCK_NO_BANS_MESSAGE, 400, supported=False)

    data = request.get_json()
    ip_address = data.get('ip', '').strip()
    reason = data.get('reason', 'Banned By Admin')
    expires = data.get('expires', 'forever')

    if not ip_address:
        return api_error('IP address is required', 400)

    # Validate IP address format (IPv4/IPv6/wildcards Minecraft allows)
    if not re.match(r'^[\d\.\:a-fA-F\*]+$', ip_address):
        return api_error('Invalid IP address format', 400)

    server_path = server_manager.get_server_path(server_id)
    banned_ips_file = server_path / 'banned-ips.json'

    def do_ban():
        # Running server: ban-ip live via console (kicks matching players and lets the
        # server persist banned-ips.json itself; a file edit wouldn't apply until restart).
        inst = _running_instance(server_id)
        if inst:
            cmd = f'ban-ip {ip_address} {_safe_console_text(reason)}'.strip()
            inst.send_command(cmd)
            return jsonify({'success': True, 'message': f'{ip_address} has been banned (applied live)'}), 200

        try:
            banned_ips = []
            if banned_ips_file.exists():
                with open(banned_ips_file, 'r') as f:
                    banned_ips = json.load(f)

            for entry in banned_ips:
                if entry.get('ip') == ip_address:
                    return api_error(f'{ip_address} is already banned', 400)

            banned_ips.append({
                'ip': ip_address,
                'created': datetime.now().strftime('%Y-%m-%d %H:%M:%S +0000'),
                'source': 'MServer',
                'expires': expires,
                'reason': reason
            })

            with open(banned_ips_file, 'w') as f:
                json.dump(banned_ips, f, indent=2)

            return jsonify({'success': True, 'message': f'{ip_address} has been banned'}), 200
        except Exception as e:
            return api_error(str(e), 500)

    return _run_player_action(
        server_id, {'action': 'ban_ip', 'ip': ip_address, 'reason': reason}, do_ban,
        f'banned the IP address {ip_address}')

@app.route('/api/servers/<server_id>/players/banned-ips/<path:ip_address>', methods=['DELETE'])
@server_access_required
def unban_ip(server_id, ip_address):
    """Unban an IP address (Bedrock exposes no client IPs)"""
    if _is_bedrock_server(server_id):
        return api_error(BEDROCK_NO_BANS_MESSAGE, 400, supported=False)

    server_path = server_manager.get_server_path(server_id)
    banned_ips_file = server_path / 'banned-ips.json'

    def do_unban():
        # Running server: pardon-ip live via console (server persists banned-ips.json itself).
        inst = _running_instance(server_id)
        if inst and re.match(r'^[\d\.\:a-fA-F\*]+$', ip_address or ''):
            inst.send_command(f'pardon-ip {ip_address}')
            return jsonify({'success': True, 'message': f'{ip_address} has been unbanned (applied live)'}), 200

        try:
            if not banned_ips_file.exists():
                return api_error('Banned IPs file not found', 404)

            with open(banned_ips_file, 'r') as f:
                banned_ips = json.load(f)

            original_len = len(banned_ips)
            banned_ips = [e for e in banned_ips if e.get('ip') != ip_address]

            if len(banned_ips) == original_len:
                return api_error('IP not found in ban list', 404)

            with open(banned_ips_file, 'w') as f:
                json.dump(banned_ips, f, indent=2)

            return jsonify({'success': True, 'message': f'{ip_address} has been unbanned'}), 200
        except Exception as e:
            return api_error(str(e), 500)

    return _run_player_action(
        server_id, {'action': 'unban_ip', 'ip': ip_address}, do_unban,
        f'unbanned the IP address {ip_address}')

@app.route('/api/servers/<server_id>/players/message', methods=['POST'])
@server_access_required
def message_players(server_id):
    """
    Send an in-game message by building the right console command for it.

    Args:
        server_id: Target server (path param).
        JSON body: 'message' (required), 'type' — 'chat' (default, tellraw),
            'say', 'msg', 'title', 'subtitle' or 'actionbar' — 'target' (a
            selector @a/@p/@r/@s/@e or a player name; default '@a'), 'color'
            (must be in VALID_MESSAGE_COLORS, otherwise silently forced to
            'white') and the style flags 'bold', 'italic', 'underlined',
            'strikethrough', 'obfuscated'.

    Returns:
        200 {'success': True, 'message': <human label>, 'command': <the
        command actually sent>}; 400 for an empty message, an invalid
        target, '/msg' aimed at @a, an unknown type, or when the server is
        not running to receive the command.

    Side effects:
        Writes one line to the running server's stdin — nothing is persisted
        by the panel. Message text and target are sanitised
        (_safe_console_text / _safe_message_target) and quotes and
        backslashes are escaped before being embedded in the JSON payload, so
        a crafted message cannot inject a second command. Bedrock is handled
        separately throughout: it takes tellraw/titleraw with a "rawtext"
        payload and supports no colour or style flags.
    """
    data = request.get_json()
    msg_type = data.get('type', 'chat')
    target = _safe_message_target(data.get('target', '@a'))
    message = _safe_console_text(data.get('message', ''))
    color = data.get('color', 'white')
    bold = data.get('bold', False)
    italic = data.get('italic', False)
    underlined = data.get('underlined', False)
    strikethrough = data.get('strikethrough', False)
    obfuscated = data.get('obfuscated', False)

    if not message:
        return api_error('Message is required', 400)
    if not target:
        return api_error('Invalid target: use @a/@p/@r/@s/@e or a player name', 400)

    server_config = server_manager.get_server_config(server_id)
    is_bedrock = server_config and server_config.get('category') == 'bedrock'

    safe = message.replace('\\', '\\\\').replace('"', '\\"')

    if color not in VALID_MESSAGE_COLORS:
        color = 'white'

    if msg_type == 'say':
        command = f'say {message}'
    elif msg_type == 'msg':
        if not target or target.startswith('@a'):
            return api_error('/msg requires a specific player target, not @a', 400)
        command = f'msg {target} {message}'
    elif msg_type == 'chat':
        if is_bedrock:
            command = f'tellraw {target} {{"rawtext":[{{"text":"{safe}"}}]}}'
        else:
            parts = [f'"text":"{safe}"', f'"color":"{color}"']
            if bold:
                parts.append('"bold":true')
            if italic:
                parts.append('"italic":true')
            if underlined:
                parts.append('"underlined":true')
            if strikethrough:
                parts.append('"strikethrough":true')
            if obfuscated:
                parts.append('"obfuscated":true')
            command = f'tellraw {target} {{{",".join(parts)}}}'
    elif msg_type == 'title':
        if is_bedrock:
            command = f'titleraw {target} title {{"rawtext":[{{"text":"{safe}"}}]}}'
        else:
            parts = [f'"text":"{safe}"', '"bold":true', f'"color":"{color}"']
            if italic:
                parts.append('"italic":true')
            command = f'title {target} title {{{",".join(parts)}}}'
    elif msg_type == 'subtitle':
        if is_bedrock:
            command = f'titleraw {target} subtitle {{"rawtext":[{{"text":"{safe}"}}]}}'
        else:
            parts = [f'"text":"{safe}"', f'"color":"{color}"']
            if bold:
                parts.append('"bold":true')
            if italic:
                parts.append('"italic":true')
            command = f'title {target} subtitle {{{",".join(parts)}}}'
    elif msg_type == 'actionbar':
        if is_bedrock:
            command = f'titleraw {target} actionbar {{"rawtext":[{{"text":"{safe}"}}]}}'
        else:
            parts = [f'"text":"{safe}"', f'"color":"{color}"']
            if bold:
                parts.append('"bold":true')
            command = f'title {target} actionbar {{{",".join(parts)}}}'
    else:
        return api_error(f'Unknown message type: {msg_type}', 400)

    success, msg = server_manager.send_command(server_id, command)
    if not success:
        return api_error(msg, 400)

    type_labels = {
        'say': '/say broadcast',
        'msg': f'/msg to {target}',
        'chat': 'tellraw',
        'title': 'title',
        'subtitle': 'subtitle',
        'actionbar': 'action bar'
    }
    return jsonify({'success': True, 'message': f'{type_labels.get(msg_type, msg_type)} sent to {target}', 'command': command})


# ==================== Scheduled / Event Messages API ====================

@app.route('/api/servers/<server_id>/messages', methods=['GET'])
@server_access_required
def get_scheduled_messages(server_id):
    """Get all scheduled/event messages for a server."""
    return api_success({'messages': message_scheduler.get_messages(server_id)})

@app.route('/api/servers/<server_id>/messages', methods=['POST'])
@server_access_required
def create_scheduled_message(server_id):
    """Create a new scheduled/event message."""
    data = request.get_json()
    if not data.get('message', '').strip():
        return api_error('Message text is required', 400)
    trigger = data.get('trigger', 'cron')
    if trigger == 'cron' and not data.get('cronExpr', '').strip():
        return api_error('Cron expression is required for scheduled messages', 400)
    if trigger != 'cron' and trigger not in MessageScheduler.EVENT_TRIGGERS:
        return api_error(f'Unknown event trigger: {trigger}', 400)
    if trigger == 'cron':
        try:
            cron_trigger(data['cronExpr'])
        except ValueError as e:
            return api_error(str(e), 400)
    msg = message_scheduler.create_message(server_id, data)
    return api_success({'message': msg}, 201)

@app.route('/api/servers/<server_id>/messages/<msg_id>', methods=['PUT'])
@server_access_required
def update_scheduled_message(server_id, msg_id):
    """Update an existing scheduled/event message."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return api_error('Expected a JSON object', 400)
    if 'message' in data and not str(data['message'] or '').strip():
        return api_error('Message text is required', 400)
    if 'trigger' in data and data['trigger'] not in ('cron', *MessageScheduler.EVENT_TRIGGERS):
        return api_error(f'Unknown event trigger: {data["trigger"]}', 400)
    if data.get('trigger', 'cron') == 'cron' and 'cronExpr' in data:
        try:
            cron_trigger(data['cronExpr'])
        except ValueError as e:
            return api_error(str(e), 400)
    msg = message_scheduler.update_message(server_id, msg_id, data)
    if msg is None:
        return api_error('Message not found', 404)
    return api_success({'message': msg})

@app.route('/api/servers/<server_id>/messages/<msg_id>', methods=['DELETE'])
@server_access_required
def delete_scheduled_message(server_id, msg_id):
    """Delete a scheduled/event message."""
    if message_scheduler.delete_message(server_id, msg_id):
        return api_success()
    return api_error('Message not found', 404)

@app.route('/api/servers/<server_id>/messages/test', methods=['POST'])
@server_access_required
def test_scheduled_message(server_id):
    """Test-fire a message immediately without saving."""
    data = request.get_json()
    if not data.get('message', '').strip():
        return api_error('Message text is required', 400)
    success, result = message_scheduler.test_message(server_id, data)
    if not success:
        return api_error(result, 400)
    return api_success({'command': result})


@app.route('/api/servers/<server_id>/players/ops', methods=['GET'])
@server_access_required
def get_operators(server_id):
    """Get list of operators — ops.json on Java, permissions.json on Bedrock"""
    server_path = server_manager.get_server_path(server_id)

    if _is_bedrock_server(server_id):
        _, by_xuid = _bedrock_known_players(server_path)
        operators = []
        for entry in _read_json_list(server_path / 'permissions.json'):
            if not isinstance(entry, dict):
                continue
            xuid = _safe_xuid(entry.get('xuid'))
            if not xuid:
                continue
            operators.append({
                'xuid': xuid,
                'name': by_xuid.get(xuid, ''),
                'permission': str(entry.get('permission', 'member')).lower(),
            })
        return api_success({'operators': operators, 'bedrock': True})

    ops_file = server_path / 'ops.json'

    # ops.json sits in the server directory, so anyone with access to the server
    # can put anything in it. Return only the four known fields, coerced to
    # their types, rather than relaying the file verbatim to the UI (issue #97).
    operators = []
    for entry in _read_json_list(ops_file):
        if not isinstance(entry, dict):
            continue
        try:
            level = max(0, min(4, int(entry.get('level', 4))))
        except (TypeError, ValueError):
            level = 4
        operators.append({
            'uuid': str(entry.get('uuid') or ''),
            'name': str(entry.get('name') or ''),
            'level': level,
            'bypassesPlayerLimit': bool(entry.get('bypassesPlayerLimit', False)),
        })
    return api_success({'operators': operators})

@app.route('/api/servers/<server_id>/players/ops', methods=['POST'])
@server_access_required
def add_operator(server_id):
    """
    Grant operator status (Java) / set a permission level (Bedrock).

    Args:
        server_id: Target server (path param).
        JSON body: 'name' and/or 'uuid' (at least one; a running Java server
            needs 'name', since `op` is name-based and so also works in
            offline mode), plus Java-only 'level' (default 4) and
            'bypassesPlayerLimit'. Bedrock instead takes 'permission'
            ('visitor' | 'member' | 'operator', default 'operator') and
            accepts an 'xuid' in either 'xuid' or 'uuid'.

    Returns:
        200 {'success': True, 'message': ...}; 400 for a missing/invalid
        identifier, an unknown Bedrock permission, or a player who is already
        an operator; 404 when a Java name cannot be resolved to a UUID or
        when no XUID is known for a Bedrock gamertag; 500 on a file error.
        Routed through check_action_policy(), so a non-admin under a
        require_approval policy gets the 202 {'pending': True, ...} shape and
        nothing is applied until an admin approves.

    Side effects (exactly one path runs):
        - Bedrock: writes the XUID-keyed entry into permissions.json and
          sends `permission reload`. The XUID must already be known — the
          panel only learns one from a `Player connected:` console line, so
          an unseen player has to join once or have their XUID entered by
          hand.
        - Java, server running: sends `op <name>` over the console, which
          takes effect immediately; the server persists ops.json itself.
          'level' and 'bypassesPlayerLimit' are not applied on this path —
          the console command uses the server's own defaults.
        - Java, server stopped: resolves the UUID (from the body, from
          usercache.json, or via the Mojang lookup) and appends the entry to
          ops.json with the requested level.
    """
    user_id, user = get_current_user()
    data = request.get_json()
    player_name = data.get('name', '').strip()
    player_uuid = data.get('uuid', '').strip()
    level = data.get('level', 4)
    bypass_limit = data.get('bypassesPlayerLimit', False)

    server_path = server_manager.get_server_path(server_id)
    ops_file = server_path / 'ops.json'
    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)

    # Bedrock: permissions.json keyed by XUID, applied with 'permission reload'.
    if _is_bedrock_server(server_id):
        permission = str(data.get('permission') or 'operator').strip().lower()
        if permission not in BEDROCK_PERMISSIONS:
            return api_error(f'Permission must be one of: {", ".join(BEDROCK_PERMISSIONS)}', 400)

        display = _safe_bedrock_name(player_name) if player_name else None
        if player_name and not display:
            return api_error('Invalid gamertag', 400)

        xuid = _bedrock_resolve_xuid(server_path, name=display,
                                     xuid=data.get('xuid') or player_uuid)
        if not xuid:
            return api_error(
                f'No XUID is known for "{player_name or "that player"}". Bedrock keys operators '
                'by XUID — have the player join once (the panel records their XUID from the '
                'console) or enter their XUID directly.', 404)

        label = _bedrock_permission_label(server_path, xuid, display)

        def do_bedrock_permission():
            return _bedrock_apply_permission(server_id, server_path, xuid, permission, label)

        result, status = check_action_policy(
            'playerManagement', user,
            {'serverId': server_id, 'action': 'add_op', 'player': label,
             'permission': permission, 'serverName': server_name},
            target_id=server_id, execute_fn=do_bedrock_permission,
            description=f'{user.get("username","Unknown")} set "{label}" to {permission} on "{server_name}".')
        return jsonify(result) if isinstance(result, dict) else result, status

    # Running server: apply live via console so it takes effect immediately and
    # the server persists ops.json itself. Uses only the name, so this also works
    # on offline-mode servers where Mojang UUID lookup would fail.
    inst = _running_instance(server_id)
    if inst:
        live_name = _safe_player_token(player_name)
        if not live_name:
            return api_error('A valid player name is required to op a player on a running server', 400)

        def do_add_op_live():
            inst.send_command(f'op {live_name}')
            return jsonify({'success': True, 'message': f'{live_name} granted operator (applied live)'}), 200

        result, status = check_action_policy(
            'playerManagement', user,
            {'serverId': server_id, 'action': 'add_op', 'player': live_name, 'serverName': server_name},
            target_id=server_id, execute_fn=do_add_op_live,
            description=f'{user.get("username","Unknown")} added operator "{live_name}" on "{server_name}".')
        return jsonify(result) if isinstance(result, dict) else result, status

    resolved_uuid, actual_name, error = _resolve_java_player(
        server_path, player_name, player_uuid)
    if error:
        return error

    def do_add_op():
        try:
            ops = []
            if ops_file.exists():
                with open(ops_file, 'r') as f:
                    ops = json.load(f)
            for op in ops:
                if op.get('uuid') == resolved_uuid:
                    return api_error(f'{actual_name} is already an operator', 400)
            ops.append({
                'uuid': resolved_uuid, 'name': actual_name,
                'level': int(level), 'bypassesPlayerLimit': bool(bypass_limit)
            })
            with open(ops_file, 'w') as f:
                json.dump(ops, f, indent=2)
            return jsonify({'success': True, 'message': f'{actual_name} added as operator'}), 200
        except Exception as e:
            return api_error(str(e), 500)

    result, status = check_action_policy(
        'playerManagement', user,
        {'serverId': server_id, 'action': 'add_op', 'player': actual_name, 'serverName': server_name},
        target_id=server_id, execute_fn=do_add_op,
        description=f'{user.get("username","Unknown")} added operator "{actual_name}" on "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

@app.route('/api/servers/<server_id>/players/ops/<uuid>', methods=['PUT'])
@server_access_required
def update_operator(server_id, uuid):
    """Update an operator's settings (Bedrock: <uuid> is the player's XUID)"""
    data = request.get_json()
    level = data.get('level', 4)
    bypass_limit = data.get('bypassesPlayerLimit', False)

    server_path = server_manager.get_server_path(server_id)

    if _is_bedrock_server(server_id):
        xuid = _safe_xuid(uuid)
        if not xuid:
            return api_error('Invalid XUID', 400)
        permission = str(data.get('permission') or '').strip().lower()
        if permission not in BEDROCK_PERMISSIONS:
            return api_error(f'Permission must be one of: {", ".join(BEDROCK_PERMISSIONS)}', 400)
        label = _bedrock_permission_label(server_path, xuid)
        return _run_player_action(
            server_id, {'action': 'update_op', 'xuid': xuid, 'permission': permission},
            lambda: _bedrock_apply_permission(server_id, server_path, xuid, permission, label),
            f'set "{label}" to {permission}')

    def do_update():
        ops_file = server_path / 'ops.json'

        try:
            if not ops_file.exists():
                return api_error('Ops file not found', 404)

            with open(ops_file, 'r') as f:
                ops = json.load(f)

            found = False
            for op in ops:
                if op.get('uuid') == uuid:
                    op['level'] = int(level)
                    op['bypassesPlayerLimit'] = bool(bypass_limit)
                    found = True
                    break

            if not found:
                return api_error('Operator not found', 404)

            with open(ops_file, 'w') as f:
                json.dump(ops, f, indent=2)

            return jsonify({'success': True, 'message': 'Operator updated'}), 200
        except Exception as e:
            return api_error(str(e), 500)

    return _run_player_action(
        server_id, {'action': 'update_op', 'uuid': uuid, 'level': level}, do_update,
        'changed an operator')

@app.route('/api/servers/<server_id>/players/ops/<uuid>', methods=['DELETE'])
@server_access_required
def remove_operator(server_id, uuid):
    """
    Revoke a player's operator status.

    Args:
        server_id: Target server (path param).
        uuid: Java — the operator's UUID as stored in ops.json. Bedrock —
            the player's XUID, since permissions.json is XUID-keyed.

    Returns:
        200 {'success': True, 'message': ...}; 404 when there is no ops.json
        or no matching entry; 400 for a malformed Bedrock XUID; 500 on a file
        error. Routed through check_action_policy(), so a non-admin under a
        require_approval policy gets the 202 {'pending': True, ...} shape and
        nothing is applied until an admin approves.

    Side effects (exactly one path runs):
        - Bedrock: removes the permissions.json entry and sends
          `permission reload` if the server is running.
        - Java, server running: sends `deop <name>` — the server owns
          ops.json and persists the change itself.
        - Java, server stopped: rewrites ops.json without the entry.
    """
    user_id, user = get_current_user()
    server_path = server_manager.get_server_path(server_id)
    ops_file = server_path / 'ops.json'
    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)

    # Bedrock: drop the permissions.json entry and reload it on a running server.
    if _is_bedrock_server(server_id):
        xuid = _safe_xuid(uuid)
        if not xuid:
            return api_error('Invalid XUID', 400)
        label = _bedrock_permission_label(server_path, xuid)

        def do_bedrock_remove():
            return _bedrock_remove_permission(server_id, server_path, xuid, label)

        result, status = check_action_policy(
            'playerManagement', user,
            {'serverId': server_id, 'action': 'remove_op', 'xuid': xuid, 'serverName': server_name},
            target_id=server_id, execute_fn=do_bedrock_remove,
            description=f'{user.get("username","Unknown")} removed the permission entry for "{label}" on "{server_name}".')
        return jsonify(result) if isinstance(result, dict) else result, status

    # Running server: deop live via console (server persists ops.json itself).
    inst = _running_instance(server_id)
    live_name = _safe_player_token(_name_from_json_by_uuid(server_path, 'ops.json', uuid)) if inst else None
    if inst and live_name:
        def do_remove_live():
            inst.send_command(f'deop {live_name}')
            return jsonify({'success': True, 'message': f'{live_name} removed from operators (applied live)'}), 200

        result, status = check_action_policy(
            'playerManagement', user,
            {'serverId': server_id, 'action': 'remove_op', 'uuid': uuid, 'serverName': server_name},
            target_id=server_id, execute_fn=do_remove_live,
            description=f'{user.get("username","Unknown")} removed operator "{live_name}" on "{server_name}".')
        return jsonify(result) if isinstance(result, dict) else result, status

    def do_remove():
        try:
            if not ops_file.exists():
                return api_error('Ops file not found', 404)
            with open(ops_file, 'r') as f:
                ops = json.load(f)
            original_len = len(ops)
            ops = [op for op in ops if op.get('uuid') != uuid]
            if len(ops) == original_len:
                return api_error('Operator not found', 404)
            with open(ops_file, 'w') as f:
                json.dump(ops, f, indent=2)
            return jsonify({'success': True, 'message': 'Operator removed'}), 200
        except Exception as e:
            return api_error(str(e), 500)

    result, status = check_action_policy(
        'playerManagement', user,
        {'serverId': server_id, 'action': 'remove_op', 'uuid': uuid, 'serverName': server_name},
        target_id=server_id, execute_fn=do_remove,
        description=f'{user.get("username","Unknown")} removed operator on "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

@app.route('/api/servers/<server_id>/players/whitelist', methods=['GET'])
@server_access_required
def get_whitelist(server_id):
    """Get the whitelist — whitelist.json on Java, allowlist.json on Bedrock"""
    server_path = server_manager.get_server_path(server_id)

    if _is_bedrock_server(server_id):
        entries = []
        for entry in _read_json_list(server_path / 'allowlist.json'):
            if not isinstance(entry, dict):
                continue
            entries.append({
                'name': entry.get('name', ''),
                'xuid': _safe_xuid(entry.get('xuid')) or '',
                'ignoresPlayerLimit': bool(entry.get('ignoresPlayerLimit', False)),
            })
        return api_success({'whitelist': entries, 'bedrock': True})

    whitelist_file = server_path / 'whitelist.json'

    try:
        if whitelist_file.exists():
            with open(whitelist_file, 'r') as f:
                whitelist = json.load(f)
            return api_success({'whitelist': whitelist})
        return api_success({'whitelist': []})
    except Exception as e:
        return api_error(str(e), 500)

@app.route('/api/servers/<server_id>/players/whitelist', methods=['POST'])
@server_access_required
def add_to_whitelist(server_id):
    """
    Add a player to the whitelist (Java) / allow list (Bedrock).

    Args:
        server_id: Target server (path param).
        JSON body: 'name' and/or 'uuid' (at least one; Bedrock and running
            Java servers need 'name', since both apply the change by
            gamertag/username). Bedrock also accepts 'xuid' and
            'ignoresPlayerLimit'.

    Returns:
        200 {'success': True, 'message': ...}; 400 for a missing/invalid
        identifier or an already-listed player; 404 when a Java name cannot
        be resolved to a UUID; 500 on a file error. Routed through
        check_action_policy(), so a non-admin under a require_approval policy
        gets the 202 {'pending': True, ...} shape and nothing is applied
        until an admin approves.

    Side effects (exactly one path runs):
        - Bedrock: appends a name-keyed entry to allowlist.json (Bedrock
          fills in the xuid itself on first join; the panel supplies one when
          its gamertag cache already knows it), then sends
          `allowlist reload`. The message says whether the reload was
          actually delivered (server running) or takes effect on next start.
        - Java, server running: sends `whitelist add <name>` over the console
          — the server persists whitelist.json itself and reloads
          enforcement. Name-only, so offline-mode servers work.
        - Java, server stopped: resolves the UUID (from the body, from
          usercache.json, or via the Mojang lookup) and appends the entry to
          whitelist.json.
    """
    user_id, user = get_current_user()
    data = request.get_json()
    player_name = data.get('name', '').strip()
    player_uuid = data.get('uuid', '').strip()

    server_path = server_manager.get_server_path(server_id)
    whitelist_file = server_path / 'whitelist.json'
    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)

    # Bedrock: allowlist.json entries are name-keyed (Bedrock fills in the xuid
    # itself on first join), applied with 'allowlist reload'.
    if _is_bedrock_server(server_id):
        name = _safe_bedrock_name(player_name)
        if not name:
            return api_error('A valid gamertag is required', 400)
        ignores_limit = bool(data.get('ignoresPlayerLimit', False))
        xuid = _safe_xuid(data.get('xuid')) or _bedrock_resolve_xuid(server_path, name=name)

        def do_bedrock_allow():
            try:
                allow_file = server_path / 'allowlist.json'
                entries = _read_json_list(allow_file)
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    if (str(entry.get('name', '')).strip().lower() == name.lower()
                            or (xuid and _safe_xuid(entry.get('xuid')) == xuid)):
                        return api_error(f'{name} is already on the allow list', 400)
                new_entry = {'ignoresPlayerLimit': ignores_limit, 'name': name}
                if xuid:
                    new_entry['xuid'] = xuid
                entries.append(new_entry)
                _write_json_list(allow_file, entries)
                live = _bedrock_reload(server_id, 'allowlist')
                return jsonify({
                    'success': True,
                    'message': f'{name} added to the allow list{_bedrock_applied_suffix(live)}'
                }), 200
            except Exception as e:
                return api_error(str(e), 500)

        result, status = check_action_policy(
            'playerManagement', user,
            {'serverId': server_id, 'action': 'whitelist_add', 'player': name, 'serverName': server_name},
            target_id=server_id, execute_fn=do_bedrock_allow,
            description=f'{user.get("username","Unknown")} added "{name}" to the allow list on "{server_name}".')
        return jsonify(result) if isinstance(result, dict) else result, status

    # Running server: apply live via console (server persists whitelist.json
    # itself and reloads enforcement). Name-only, so offline-mode works too.
    inst = _running_instance(server_id)
    if inst:
        live_name = _safe_player_token(player_name)
        if not live_name:
            return api_error('A valid player name is required to whitelist a player on a running server', 400)

        def do_add_live():
            inst.send_command(f'whitelist add {live_name}')
            return jsonify({'success': True, 'message': f'{live_name} added to whitelist (applied live)'}), 200

        result, status = check_action_policy(
            'playerManagement', user,
            {'serverId': server_id, 'action': 'whitelist_add', 'player': live_name, 'serverName': server_name},
            target_id=server_id, execute_fn=do_add_live,
            description=f'{user.get("username","Unknown")} whitelisted "{live_name}" on "{server_name}".')
        return jsonify(result) if isinstance(result, dict) else result, status

    resolved_uuid, actual_name, error = _resolve_java_player(
        server_path, player_name, player_uuid)
    if error:
        return error

    def do_add():
        try:
            whitelist = []
            if whitelist_file.exists():
                with open(whitelist_file, 'r') as f:
                    whitelist = json.load(f)
            for player in whitelist:
                if player.get('uuid') == resolved_uuid:
                    return api_error(f'{actual_name} is already whitelisted', 400)
            whitelist.append({'uuid': resolved_uuid, 'name': actual_name})
            with open(whitelist_file, 'w') as f:
                json.dump(whitelist, f, indent=2)
            return jsonify({'success': True, 'message': f'{actual_name} added to whitelist'}), 200
        except Exception as e:
            return api_error(str(e), 500)

    result, status = check_action_policy(
        'playerManagement', user,
        {'serverId': server_id, 'action': 'whitelist_add', 'player': actual_name, 'serverName': server_name},
        target_id=server_id, execute_fn=do_add,
        description=f'{user.get("username","Unknown")} whitelisted "{actual_name}" on "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

@app.route('/api/servers/<server_id>/players/whitelist/<uuid>', methods=['DELETE'])
@server_access_required
def remove_from_whitelist(server_id, uuid):
    """
    Drop a player from the whitelist / allow list.

    Args:
        server_id: Target server (path param).
        uuid: Java — the player's UUID as stored in whitelist.json. Bedrock —
            allowlist.json entries have no UUID, so this carries the XUID
            when Bedrock has filled one in and the gamertag otherwise.

    Returns:
        200 {'success': True, 'message': ...}; 404 when there is no list file
        or no matching entry; 400 for an unusable Bedrock identifier; 500 on
        a file error. Routed through check_action_policy(), so a non-admin
        under a require_approval policy gets the 202 {'pending': True, ...}
        shape and nothing is applied until an admin approves.

    Side effects (exactly one path runs):
        - Bedrock: rewrites allowlist.json without the entry, then sends
          `allowlist reload`. The message says whether the reload was
          actually delivered (server running) or takes effect on next start.
        - Java, server running: sends `whitelist remove <name>` — the server
          owns whitelist.json and reloads enforcement itself.
        - Java, server stopped: rewrites whitelist.json without the entry.
    """
    user_id, user = get_current_user()
    server_path = server_manager.get_server_path(server_id)
    whitelist_file = server_path / 'whitelist.json'
    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)

    # Bedrock: allowlist.json entries have no UUID, so the path segment carries
    # the XUID when Bedrock has filled one in and the gamertag otherwise.
    if _is_bedrock_server(server_id):
        target_xuid = _safe_xuid(uuid)
        target_name = None if target_xuid else _safe_bedrock_name(uuid)
        if not target_xuid and not target_name:
            return api_error('Invalid allow-list entry', 400)
        label = target_name or _bedrock_permission_label(server_path, target_xuid)

        def matches(entry):
            if not isinstance(entry, dict):
                return False
            if target_xuid:
                return _safe_xuid(entry.get('xuid')) == target_xuid
            return str(entry.get('name', '')).strip().lower() == target_name.lower()

        def do_bedrock_remove_allow():
            try:
                allow_file = server_path / 'allowlist.json'
                entries = _read_json_list(allow_file)
                remaining = [e for e in entries if not matches(e)]
                if len(remaining) == len(entries):
                    return api_error('Player not found on the allow list', 404)
                _write_json_list(allow_file, remaining)
                live = _bedrock_reload(server_id, 'allowlist')
                return jsonify({
                    'success': True,
                    'message': f'{label} removed from the allow list{_bedrock_applied_suffix(live)}'
                }), 200
            except Exception as e:
                return api_error(str(e), 500)

        result, status = check_action_policy(
            'playerManagement', user,
            {'serverId': server_id, 'action': 'whitelist_remove', 'player': label, 'serverName': server_name},
            target_id=server_id, execute_fn=do_bedrock_remove_allow,
            description=f'{user.get("username","Unknown")} removed "{label}" from the allow list on "{server_name}".')
        return jsonify(result) if isinstance(result, dict) else result, status

    # Running server: remove live via console (server persists whitelist.json itself).
    inst = _running_instance(server_id)
    live_name = _safe_player_token(_name_from_json_by_uuid(server_path, 'whitelist.json', uuid)) if inst else None
    if inst and live_name:
        def do_remove_live():
            inst.send_command(f'whitelist remove {live_name}')
            return jsonify({'success': True, 'message': f'{live_name} removed from whitelist (applied live)'}), 200

        result, status = check_action_policy(
            'playerManagement', user,
            {'serverId': server_id, 'action': 'whitelist_remove', 'uuid': uuid, 'serverName': server_name},
            target_id=server_id, execute_fn=do_remove_live,
            description=f'{user.get("username","Unknown")} removed "{live_name}" from whitelist on "{server_name}".')
        return jsonify(result) if isinstance(result, dict) else result, status

    def do_remove():
        try:
            if not whitelist_file.exists():
                return api_error('Whitelist file not found', 404)
            with open(whitelist_file, 'r') as f:
                whitelist = json.load(f)
            original_len = len(whitelist)
            whitelist = [p for p in whitelist if p.get('uuid') != uuid]
            if len(whitelist) == original_len:
                return api_error('Player not found in whitelist', 404)
            with open(whitelist_file, 'w') as f:
                json.dump(whitelist, f, indent=2)
            return jsonify({'success': True, 'message': 'Player removed from whitelist'}), 200
        except Exception as e:
            return api_error(str(e), 500)

    result, status = check_action_policy(
        'playerManagement', user,
        {'serverId': server_id, 'action': 'whitelist_remove', 'uuid': uuid, 'serverName': server_name},
        target_id=server_id, execute_fn=do_remove,
        description=f'{user.get("username","Unknown")} removed player from whitelist on "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

@app.route('/api/servers/<server_id>/players/banned', methods=['GET'])
@server_access_required
def get_banned_players(server_id):
    """Get banned players — banned-players.json on Java, the panel's list on Bedrock"""
    if _is_bedrock_server(server_id):
        server_path = server_manager.get_server_path(server_id)
        return api_success({'banned': _bedrock_active_bans(server_path), 'bedrock': True})

    server_path = server_manager.get_server_path(server_id)
    banned_file = server_path / 'banned-players.json'

    try:
        if banned_file.exists():
            with open(banned_file, 'r') as f:
                banned = json.load(f)
            return api_success({'banned': banned})
        return api_success({'banned': []})
    except Exception as e:
        return api_error(str(e), 500)

@app.route('/api/servers/<server_id>/players/banned', methods=['POST'])
@server_access_required
def ban_player(server_id):
    """
    Ban a player, by whichever of the three routes fits the server's state.

    Args:
        server_id: Target server (path param).
        JSON body: 'name' and/or 'uuid' (at least one; Bedrock needs 'name',
            and a running Java server needs 'name' since the console `ban`
            command is name-based and works in offline mode), 'reason'
            (default 'Banned By Admin') and 'expires' ('forever' or an
            ISO-8601 timestamp). Bedrock also accepts an explicit 'xuid'.

    Returns:
        200 {'success': True, 'message': ...}; 400 for a missing/invalid
        identifier, a malformed Bedrock expiry, or an already-banned player;
        404 when a Java name cannot be resolved to a UUID; 500 on a file
        error. Routed through check_action_policy(), so a non-admin under a
        require_approval policy gets the 202 {'pending': True, ...} shape and
        nothing is applied until an admin approves.

    Side effects (exactly one path runs):
        - Bedrock: appends to the panel's own .mserver_bans.json (Bedrock has
          no native ban list or ban command), dropping already-lapsed entries
          while the file is being rewritten, resolves the XUID from the
          gamertag cache when possible, and kicks the player if they are
          online. Enforcement afterwards happens on connect.
        - Java, server running: sends `ban <name> <reason>` over the console,
          which kicks immediately and lets the server persist
          banned-players.json itself — a direct file edit would not take
          effect until restart.
        - Java, server stopped: resolves the UUID (from the body, from
          usercache.json, or via the Mojang lookup) and appends the entry to
          banned-players.json.
    """
    user_id, user = get_current_user()
    data = request.get_json()
    player_name = data.get('name', '').strip()
    player_uuid = data.get('uuid', '').strip()
    reason = data.get('reason', 'Banned By Admin')
    expires = data.get('expires', 'forever')

    server_path = server_manager.get_server_path(server_id)
    banned_file = server_path / 'banned-players.json'
    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)

    # Bedrock has no ban list and no ban command, so the panel keeps its own and
    # enforces it by kicking on connect (issue #82).
    if _is_bedrock_server(server_id):
        name = _safe_bedrock_name(player_name)
        if not name:
            return api_error('A valid gamertag is required', 400)
        try:
            _bedrock_ban_expiry(expires)
        except ValueError:
            return api_error('Expiry must be "forever" or an ISO-8601 timestamp', 400)
        ban_reason = _safe_console_text(reason)[:200] or 'Banned By Admin'
        xuid = _safe_xuid(data.get('xuid')) or _bedrock_resolve_xuid(server_path, name=name)
        bans_file = server_path / BEDROCK_BANS_FILE

        def do_bedrock_ban():
            try:
                # Drop lapsed entries while we're rewriting the file anyway
                entries = [e for e in _read_json_list(bans_file)
                           if isinstance(e, dict) and not _bedrock_ban_expired(e)]
                for entry in entries:
                    if ((xuid and _safe_xuid(entry.get('xuid')) == xuid)
                            or str(entry.get('name', '')).strip().lower() == name.lower()):
                        return api_error(f'{name} is already banned', 400)
                entries.append({
                    'name': name, 'xuid': xuid or '',
                    'created': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S +0000'),
                    'source': 'MServer', 'expires': expires, 'reason': ban_reason,
                })
                _write_json_list(bans_file, entries)
                kicked = _bedrock_kick_if_online(server_id, name, ban_reason)
                return jsonify({
                    'success': True,
                    'message': f'{name} has been banned' + (' and kicked' if kicked else '')
                }), 200
            except Exception as e:
                return api_error(str(e), 500)

        result, status = check_action_policy(
            'playerManagement', user,
            {'serverId': server_id, 'action': 'ban', 'player': name,
             'reason': ban_reason, 'serverName': server_name},
            target_id=server_id, execute_fn=do_bedrock_ban,
            description=f'{user.get("username","Unknown")} banned "{name}" on "{server_name}".')
        return jsonify(result) if isinstance(result, dict) else result, status

    # Running server: ban live via console. This kicks the player immediately,
    # blocks reconnection, and lets the server persist banned-players.json itself
    # (a direct file edit would not take effect until restart). Name-only, so
    # offline-mode servers work too.
    inst = _running_instance(server_id)
    if inst:
        live_name = _safe_player_token(player_name)
        if not live_name:
            return api_error('A valid player name is required to ban a player on a running server', 400)
        live_reason = _safe_console_text(reason)
        cmd = f'ban {live_name} {live_reason}'.strip()

        def do_ban_live():
            inst.send_command(cmd)
            return jsonify({'success': True, 'message': f'{live_name} has been banned (applied live)'}), 200

        result, status = check_action_policy(
            'playerManagement', user,
            {'serverId': server_id, 'action': 'ban', 'player': live_name, 'reason': reason, 'serverName': server_name},
            target_id=server_id, execute_fn=do_ban_live,
            description=f'{user.get("username","Unknown")} banned "{live_name}" on "{server_name}".')
        return jsonify(result) if isinstance(result, dict) else result, status

    resolved_uuid, actual_name, error = _resolve_java_player(
        server_path, player_name, player_uuid)
    if error:
        return error

    def do_ban():
        try:
            banned = []
            if banned_file.exists():
                with open(banned_file, 'r') as f:
                    banned = json.load(f)
            for player in banned:
                if player.get('uuid') == resolved_uuid:
                    return api_error(f'{actual_name} is already banned', 400)
            banned.append({
                'uuid': resolved_uuid, 'name': actual_name,
                'created': datetime.now().strftime('%Y-%m-%d %H:%M:%S +0000'),
                'source': 'MServer', 'expires': expires, 'reason': reason
            })
            with open(banned_file, 'w') as f:
                json.dump(banned, f, indent=2)
            return jsonify({'success': True, 'message': f'{actual_name} has been banned'}), 200
        except Exception as e:
            return api_error(str(e), 500)

    result, status = check_action_policy(
        'playerManagement', user,
        {'serverId': server_id, 'action': 'ban', 'player': actual_name, 'reason': reason, 'serverName': server_name},
        target_id=server_id, execute_fn=do_ban,
        description=f'{user.get("username","Unknown")} banned "{actual_name}" on "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

@app.route('/api/servers/<server_id>/players/banned/<uuid>', methods=['DELETE'])
@server_access_required
def unban_player(server_id, uuid):
    """
    Lift a ban, by whichever of the three routes fits the server's state.

    Args:
        server_id: Target server (path param).
        uuid: Java — the banned player's UUID as it appears in
            banned-players.json. Bedrock — the XUID, or the gamertag when
            the panel banned a player it never learned an XUID for.

    Returns:
        200 {'success': True, 'message': ...}; 404 when there is no ban list
        or no matching entry; 400 for an unusable Bedrock identifier; 500 on
        a file error. Like every playerManagement route this goes through
        check_action_policy(), so a non-admin under a require_approval policy
        gets the 202 {'pending': True, 'pendingId': ...} shape instead and
        nothing is applied until an admin approves.

    Side effects (exactly one path runs):
        - Bedrock: removes the entry from the panel's own .mserver_bans.json
          (Bedrock has no native ban list). Already-connected players are not
          kicked; the entry simply stops being enforced on connect.
        - Java, server running: sends `pardon <name>` over the console —
          the server owns banned-players.json and would overwrite a direct
          edit, so the file is left to it.
        - Java, server stopped: rewrites banned-players.json without the
          matching entry.
    """
    user_id, user = get_current_user()
    server_path = server_manager.get_server_path(server_id)
    banned_file = server_path / 'banned-players.json'
    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)

    # Bedrock: drop the entry from the panel's own ban list (issue #82)
    if _is_bedrock_server(server_id):
        target_xuid = _safe_xuid(uuid)
        target_name = None if target_xuid else _safe_bedrock_name(uuid)
        if not target_xuid and not target_name:
            return api_error('Invalid ban entry', 400)
        bans_file = server_path / BEDROCK_BANS_FILE

        def matches(entry):
            if not isinstance(entry, dict):
                return False
            if target_xuid:
                return _safe_xuid(entry.get('xuid')) == target_xuid
            return str(entry.get('name', '')).strip().lower() == target_name.lower()

        def do_bedrock_unban():
            try:
                entries = _read_json_list(bans_file)
                remaining = [e for e in entries if not matches(e)]
                if len(remaining) == len(entries):
                    return api_error('Player not found in the ban list', 404)
                _write_json_list(bans_file, remaining)
                return jsonify({
                    'success': True,
                    'message': f'{target_name or target_xuid} unbanned'
                }), 200
            except Exception as e:
                return api_error(str(e), 500)

        result, status = check_action_policy(
            'playerManagement', user,
            {'serverId': server_id, 'action': 'unban',
             'player': target_name or target_xuid, 'serverName': server_name},
            target_id=server_id, execute_fn=do_bedrock_unban,
            description=f'{user.get("username","Unknown")} unbanned "{target_name or target_xuid}" on "{server_name}".')
        return jsonify(result) if isinstance(result, dict) else result, status

    # Running server: pardon live via console (server persists banned-players.json itself).
    inst = _running_instance(server_id)
    live_name = _safe_player_token(_name_from_json_by_uuid(server_path, 'banned-players.json', uuid)) if inst else None
    if inst and live_name:
        def do_unban_live():
            inst.send_command(f'pardon {live_name}')
            return jsonify({'success': True, 'message': f'{live_name} unbanned (applied live)'}), 200

        result, status = check_action_policy(
            'playerManagement', user,
            {'serverId': server_id, 'action': 'unban', 'uuid': uuid, 'serverName': server_name},
            target_id=server_id, execute_fn=do_unban_live,
            description=f'{user.get("username","Unknown")} unbanned "{live_name}" on "{server_name}".')
        return jsonify(result) if isinstance(result, dict) else result, status

    def do_unban():
        try:
            if not banned_file.exists():
                return api_error('Banned players file not found', 404)
            with open(banned_file, 'r') as f:
                banned = json.load(f)
            original_len = len(banned)
            banned = [p for p in banned if p.get('uuid') != uuid]
            if len(banned) == original_len:
                return api_error('Player not found in ban list', 404)
            with open(banned_file, 'w') as f:
                json.dump(banned, f, indent=2)
            return jsonify({'success': True, 'message': 'Player unbanned'}), 200
        except Exception as e:
            return api_error(str(e), 500)

    result, status = check_action_policy(
        'playerManagement', user,
        {'serverId': server_id, 'action': 'unban', 'uuid': uuid, 'serverName': server_name},
        target_id=server_id, execute_fn=do_unban,
        description=f'{user.get("username","Unknown")} unbanned a player on "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

@app.route('/api/servers/<server_id>/players/kick', methods=['POST'])
@server_access_required
def kick_player(server_id):
    """Kick an online player.

    Bedrock's only moderation command — it has no ban — and it works the same on
    Java, so both editions share this route."""
    user_id, user = get_current_user()
    data = request.get_json() or {}
    player_name = (data.get('name') or '').strip()
    reason = _safe_console_text(data.get('reason', ''))

    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)

    inst = _running_instance(server_id)
    if not inst:
        return api_error('The server must be running to kick a player', 400)

    if cfg.get('category') == 'bedrock':
        # Gamertags may contain spaces, so quote the target.
        name = _safe_bedrock_name(player_name)
        if not name:
            return api_error('A valid gamertag is required', 400)
        command = f'kick "{name}" {reason}'.strip()
    else:
        name = _safe_player_token(player_name)
        if not name:
            return api_error('A valid player name is required', 400)
        command = f'kick {name} {reason}'.strip()

    def do_kick():
        inst.send_command(command)
        return jsonify({'success': True, 'message': f'{name} has been kicked'}), 200

    result, status = check_action_policy(
        'playerManagement', user,
        {'serverId': server_id, 'action': 'kick', 'player': name,
         'reason': reason, 'serverName': server_name},
        target_id=server_id, execute_fn=do_kick,
        description=f'{user.get("username","Unknown")} kicked "{name}" on "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status


def _whitelist_property(server_id):
    """Return (property_key, console_command, legacy_key) for the whitelist toggle.

    Bedrock documents 'allow-list' in server.properties and its only console command
    is 'allowlist' — 'whitelist' does not exist there. BDS does still honour a
    'white-list' line as a legacy alias (verified against BDS 1.26.32.2, where
    'allow-list' takes precedence when both are present), and older panel versions
    wrote exactly that, so reads fall back to it and the toggle rewrites it."""
    server_config = server_manager.get_server_config(server_id)
    if server_config and server_config.get('category') == 'bedrock':
        return 'allow-list', 'allowlist', 'white-list'
    return 'white-list', 'whitelist', None


@app.route('/api/servers/<server_id>/players/whitelist-status', methods=['GET'])
@server_access_required
def get_whitelist_status(server_id):
    """Return whether whitelist is enabled in server.properties"""
    key, _command, legacy = _whitelist_property(server_id)
    server_path = server_manager.get_server_path(server_id)
    properties_path = server_path / 'server.properties'
    if not properties_path.exists():
        return api_success({'enabled': False, 'available': False})
    try:
        legacy_value = None
        with open(properties_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line.startswith(f'{key}='):
                    value = line.split('=', 1)[1].strip().lower()
                    return api_success({'enabled': value == 'true', 'available': True, 'property': key})
                if legacy and line.startswith(f'{legacy}='):
                    legacy_value = line.split('=', 1)[1].strip().lower()
        if legacy_value is not None:
            return api_success({'enabled': legacy_value == 'true', 'available': True, 'property': legacy})
        return api_success({'enabled': False, 'available': True, 'property': key})
    except Exception as e:
        return api_error(str(e), 500)

@app.route('/api/servers/<server_id>/players/whitelist-toggle', methods=['PATCH'])
@server_access_required
def toggle_whitelist_setting(server_id):
    """
    Turn the whitelist (Java) / allow-list (Bedrock) in server.properties on or off.

    JSON body: optional 'enabled', the wanted state. Without it the current
    state is flipped, which for a request that waits for approval may no longer
    be what the user saw.
    """
    wanted = (request.get_json(silent=True) or {}).get('enabled')
    if wanted is not None and not isinstance(wanted, bool):
        return api_error('enabled must be true or false', 400)
    key, command, legacy = _whitelist_property(server_id)
    server_path = server_manager.get_server_path(server_id)
    properties_path = server_path / 'server.properties'
    if not properties_path.exists():
        return api_error('server.properties not found', 404)

    def do_toggle():
        try:
            with open(properties_path, 'r', encoding='utf-8') as f:
                lines = f.readlines()

            current = False
            for line in lines:
                stripped = line.strip()
                if stripped.startswith(f'{key}='):
                    current = stripped.split('=', 1)[1].strip().lower() == 'true'
                    break
                if legacy and stripped.startswith(f'{legacy}='):
                    current = stripped.split('=', 1)[1].strip().lower() == 'true'

            new_enabled = not current if wanted is None else wanted
            new_line = f'{key}={"true" if new_enabled else "false"}\n'
            updated = []
            written = False
            for line in lines:
                stripped = line.strip()
                # A legacy Bedrock 'white-list' line is rewritten under the current key so
                # the two can never disagree, and an absent key is appended rather than
                # silently dropped.
                if stripped.startswith(f'{key}=') or (legacy and stripped.startswith(f'{legacy}=')):
                    if not written:
                        updated.append(new_line)
                        written = True
                    continue
                updated.append(line)
            if not written:
                if updated and not updated[-1].endswith('\n'):
                    updated[-1] += '\n'
                updated.append(new_line)

            with open(properties_path, 'w', encoding='utf-8') as f:
                f.writelines(updated)
            # server.properties isn't re-read by a running server, so also toggle
            # enforcement live. (The file edit above keeps it persistent across restarts.)
            inst = _running_instance(server_id)
            if inst:
                inst.send_command(f'{command} on' if new_enabled else f'{command} off')
            return api_success({'enabled': new_enabled, 'property': key})
        except Exception as e:
            return api_error(str(e), 500)

    return _run_player_action(
        server_id, {'action': 'toggle_whitelist', **({} if wanted is None else {'enabled': wanted})}, do_toggle, 'switched the whitelist on or off')

@app.route('/api/servers/<server_id>/players/playerdata', methods=['GET'])
@server_access_required
def get_playerdata(server_id):
    """
    List the per-player .dat files in the server's world folder.

    Args:
        server_id: Target server (path param).

    Returns:
        200 api_success with 'players' — one entry per .dat file: 'uuid'
        (the filename stem), 'filename', 'path' (relative to the server
        directory, the handle the NBT editor routes take), 'size' and
        'modified'. Bedrock servers always return an empty list plus a
        'message' explaining that player state lives in the world LevelDB
        and is managed through permissions.json/allowlist.json instead;
        Java servers with no playerdata folder yet return the same empty
        shape with a different message. 500 on a read error.

    Side effects:
        None — directory listing and stat only. Note that the world folder
        is probed for both known layouts: 26.1+ (<world>/players/data/) is
        checked before legacy (<world>/playerdata/), and only the first
        world-like subdirectory that matches is used.
    """
    # Check if this is a Bedrock server
    server_config = server_manager.get_server_config(server_id)
    if server_config and server_config.get('category') == 'bedrock':
        return api_success({
            'players': [],
            'message': 'Bedrock servers store player data in LevelDB format (worlds/db/). Individual player data files are not accessible. Use permissions.json and allowlist.json to manage players.'
        })
    
    server_path = server_manager.get_server_path(server_id)

    # Player data lives only in the main world folder (nether/end never had it).
    # Legacy (<= 1.21.x): world/playerdata/<uuid>.dat
    # 26.1+:              world/players/data/<uuid>.dat, next to players/stats/
    #                     and players/advancements/
    # Both layouts are live in the wild: 26.1 restructured the world folder and
    # migrates the old one on first launch, so a panel install can hold servers of
    # either era — probe for both. The 26.1+ form is identified by the data/
    # subdirectory, which also keeps it distinct from pre-1.7.6 worlds, where
    # world/players/ holds <username>.dat files directly (never supported here).
    # Search all subdirectories for either layout.
    playerdata_path = None

    for item in server_path.iterdir():
        if not item.is_dir():
            continue
        # 26.1+ layout first
        new_path = item / 'players' / 'data'
        if new_path.exists():
            playerdata_path = new_path
            break
        # Legacy layout
        old_path = item / 'playerdata'
        if old_path.exists():
            playerdata_path = old_path
            break
    
    if not playerdata_path or not playerdata_path.exists():
        return api_success({'players': [], 'message': 'No playerdata folder found'})

    try:
        players = []
        for item in playerdata_path.iterdir():
            if item.suffix == '.dat':
                stat = item.stat()
                players.append({
                    'uuid': item.stem,
                    'filename': item.name,
                    'path': str(item.relative_to(server_path)),
                    'size': stat.st_size,
                    'modified': datetime.fromtimestamp(stat.st_mtime).isoformat()
                })

        return api_success({'players': players})
    except Exception as e:
        return api_error(str(e), 500)

@app.route('/api/servers/<server_id>/files/create', methods=['POST'])
@server_access_required
def create_server_file(server_id):
    """Create file or directory. Subject to the policies in _file_policies()."""
    data = request.get_json()
    file_path = data.get('path', '')
    file_type = data.get('type', 'file')
    server_path = server_manager.get_server_path(server_id)
    
    if not is_safe_path(server_path, file_path):
        return api_error('Access denied', 403)

    full_path = server_path / file_path
    kind = 'folder' if file_type == 'directory' else 'file'
    held = _policy_gate(server_id, _file_policies(server_path, file_path),
                        {'action': f'create {kind}', 'path': file_path},
                        f'created the {kind} "{file_path}" on')
    if held:
        return held

    try:
        if file_type == 'directory':
            full_path.mkdir(parents=True, exist_ok=True)
        else:
            full_path.parent.mkdir(parents=True, exist_ok=True)
            full_path.touch()
        return jsonify({'success': True})
    except Exception as e:
        return api_error(str(e), 500)

@app.route('/api/servers/<server_id>/files/delete', methods=['DELETE'])
@server_access_required
def delete_server_file(server_id):
    """Delete file or directory. Subject to the policies in _file_policies()."""
    data = request.get_json()
    file_path = data.get('path', '')
    server_path = server_manager.get_server_path(server_id)
    
    if not is_safe_path(server_path, file_path):
        return api_error('Access denied', 403)

    full_path = server_path / file_path

    if not full_path.exists() and not full_path.is_symlink():
        return api_error('File not found', 404)
    # is_safe_path() accepts the directory itself, which an empty path means.
    if full_path.resolve() == server_path.resolve():
        return api_error('The server directory itself cannot be deleted here', 400)
    held = _policy_gate(server_id, _file_policies(server_path, file_path),
                        {'action': 'delete', 'path': file_path}, f'deleted "{file_path}" from')
    if held:
        return held

    try:
        if full_path.is_dir() and not full_path.is_symlink():
            shutil.rmtree(full_path)
        else:
            full_path.unlink()
        return jsonify({'success': True})
    except Exception as e:
        return api_error(str(e), 500)

@app.route('/api/servers/<server_id>/files/download', methods=['GET'])
@server_access_required
def download_server_file(server_id):
    """Download a file"""
    requested_path = request.args.get('path', '')
    server_path = server_manager.get_server_path(server_id)
    
    if not is_safe_path(server_path, requested_path):
        return api_error('Access denied', 403)

    full_path = server_path / requested_path

    if not full_path.is_file():
        return api_error('File not found', 404)

    return send_file(full_path, as_attachment=True)


@app.route('/api/servers/<server_id>/files/zip', methods=['POST'])
@server_access_required
def zip_server_folder(server_id):
    """Queue a folder-archive job. The zip is built in the background; when the
    job completes, download it from GET /api/jobs/<job_id>/download."""
    data = request.get_json(silent=True) or {}
    requested_path = data.get('path', request.args.get('path', ''))
    server_path = server_manager.get_server_path(server_id)

    if not is_safe_path(server_path, requested_path):
        return api_error('Access denied', 403)

    full_path = server_path / requested_path

    if not full_path.exists():
        return api_error('Path not found', 404)

    if not full_path.is_dir():
        return api_error('Path is not a directory', 400)

    folder_name = full_path.name or 'server'
    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)
    job_id = job_manager.submit(
        'zip_download', f'Zip {folder_name}: {server_name}',
        params={'serverId': server_id, 'requestedPath': requested_path},
        created_by=get_current_user()[0],
        server_id=server_id
    )
    return jsonify({'started': True, 'jobId': job_id}), 202

@app.route('/api/servers/<server_id>/files/upload', methods=['POST'])
@limiter.limit("10 per 15 minutes")
@server_access_required
def upload_server_file(server_id):
    """
    Upload a file into a server's directory.

    Args:
        server_id: Target server (path param).
        Multipart body: 'file'; form field 'path' — the destination
            directory relative to the server root ('' means the root).

    Returns:
        200 {'success': True}; 403 if 'path' escapes the server directory;
        400 if no file was sent; 500 on a write error. Routed through
        check_action_policy(), so a non-admin under a require_approval
        policy (see _file_policies) gets the 202 {'pending': True, ...} shape
        and the upload is kept until an admin approves or rejects it.

    Side effects:
        Creates the destination directory if needed and writes the file,
        overwriting any existing file of the same name. The filename is
        passed through secure_filename() and the destination is checked
        with is_safe_path() before anything is written.
    """
    user_id, user = get_current_user()
    if 'file' not in request.files:
        return api_error('No file uploaded', 400)

    file = request.files['file']
    target_path = request.form.get('path', '')
    server_path = server_manager.get_server_path(server_id)

    if not is_safe_path(server_path, target_path):
        return api_error('Access denied', 403)

    filename = secure_filename(file.filename)
    if not filename:
        return api_error('Invalid filename', 400)
    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)

    def do_upload():
        dest_dir = server_path / target_path
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / filename
        try:
            file.save(str(dest_path))
            return jsonify({'success': True}), 200
        except Exception as e:
            return api_error(str(e), 500)

    result, status = check_action_policy(
        _file_policies(server_path, Path(target_path) / filename), user,
        {'serverId': server_id, 'action': 'upload file', 'filename': filename,
         'path': target_path or '/', 'serverName': server_name},
        target_id=server_id, execute_fn=do_upload,
        description=f'{user.get("username","Unknown")} uploaded "{filename}" to "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status


# ==================== Mods/Plugins API ====================

@app.route('/api/servers/<server_id>/mods', methods=['GET'])
@server_access_required
def list_mods(server_id):
    """List mods and plugins for a server"""
    server_path = server_manager.get_server_path(server_id)
    
    result = {
        'plugins': [],
        'mods': []
    }
    
    # List plugins folder
    plugins_dir = server_path / 'plugins'
    if plugins_dir.exists():
        for item in plugins_dir.iterdir():
            if item.is_file() and (item.suffix == '.jar' or item.name.endswith('.jar.disabled')):
                stat = item.stat()
                result['plugins'].append({
                    'name': item.name,
                    'size': stat.st_size,
                    'modified': stat.st_mtime * 1000
                })
    
    # List mods folder
    mods_dir = server_path / 'mods'
    if mods_dir.exists():
        for item in mods_dir.iterdir():
            if item.is_file() and (item.suffix == '.jar' or item.name.endswith('.jar.disabled')):
                stat = item.stat()
                result['mods'].append({
                    'name': item.name,
                    'size': stat.st_size,
                    'modified': stat.st_mtime * 1000
                })
    
    # Sort by name
    result['plugins'].sort(key=lambda x: x['name'].lower())
    result['mods'].sort(key=lambda x: x['name'].lower())

    return api_success(result)


# Cached mod-pack zips, one per server and folder. Kept out of JOBS_TMP_DIR:
# _cleanup_job_artifacts() deletes every *.zip there that is not a job.
MODPACK_CACHE_DIR = UPLOADS_DIR / 'modpacks'
_modpack_lock = threading.Lock()


def _enabled_mod_files(server_path, mod_type):
    """The enabled .jar files directly inside servers/<id>/<mod_type>/, by name.

    Symlinks are skipped: the public mod-pack route serves these files to
    anyone, and a link named foo.jar could point anywhere on the host.
    """
    mod_dir = Path(server_path) / mod_type
    if not mod_dir.is_dir():
        return []
    files = [p for p in mod_dir.iterdir()
             if p.suffix == '.jar' and not p.is_symlink() and p.is_file()]
    return sorted(files, key=lambda p: p.name.lower())


def _build_modpack_zip(server_id, mod_type):
    """
    Zip a server's enabled mods (or plugins) for download.

    Returns the archive path, or None when there is nothing to pack. The zip
    is cached under MODPACK_CACHE_DIR and named by a digest of the file names,
    sizes and mtimes, so repeat downloads — the public page can be hit by every
    player — reuse it until a mod is added, removed, toggled or updated. JARs
    are already compressed, so the archive is stored, not deflated.
    """
    server_path = server_manager.get_server_path(server_id)
    files = _enabled_mod_files(server_path, mod_type)
    if not files:
        return None
    signature = hashlib.sha256('\n'.join(
        f'{p.name}:{p.stat().st_size}:{p.stat().st_mtime_ns}' for p in files
    ).encode('utf-8')).hexdigest()[:16]
    prefix = f'{server_id}_{mod_type}_'
    out_path = MODPACK_CACHE_DIR / f'{prefix}{signature}.zip'
    with _modpack_lock:
        if out_path.exists():
            return out_path
        MODPACK_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        for old in MODPACK_CACHE_DIR.glob(f'{prefix}*.zip'):
            try:
                old.unlink()
            except OSError:
                pass
        part_path = out_path.with_suffix('.part')
        try:
            with zipfile.ZipFile(part_path, 'w', zipfile.ZIP_STORED) as zf:
                for p in files:
                    zf.write(str(p), p.name)
            part_path.replace(out_path)
        finally:
            if part_path.exists():
                part_path.unlink()
    return out_path


def _modpack_download_name(server_name, mod_type):
    """'My Server-mods.zip', reduced to characters safe in a filename."""
    base = secure_filename(server_name or '') or 'server'
    return f'{base}-{mod_type}.zip'


@app.route('/api/servers/<server_id>/mods/<mod_type>/download-all', methods=['GET'])
@server_access_required
def download_all_mods(server_id, mod_type):
    """Download every enabled mod (or plugin) of a server as one zip."""
    if mod_type not in ['plugins', 'mods']:
        return api_error('Invalid mod type', 400)
    zip_path = _build_modpack_zip(server_id, mod_type)
    if not zip_path:
        return api_error(f'This server has no enabled {mod_type} to download', 404)
    cfg = server_manager.get_server_config(server_id) or {}
    return send_file(zip_path, as_attachment=True,
                     download_name=_modpack_download_name(cfg.get('name'), mod_type))


@app.route('/api/servers/<server_id>/mods/<mod_type>/<filename>/download', methods=['GET'])
@server_access_required
def download_mod(server_id, mod_type, filename):
    """Download a single mod or plugin JAR (enabled or disabled)."""
    if mod_type not in ['plugins', 'mods']:
        return api_error('Invalid mod type', 400)
    mod_dir = server_manager.get_server_path(server_id) / mod_type
    mod_path, error = _mod_file_or_error(mod_dir, filename)
    if error:
        return error
    if not mod_path.is_file():
        return api_error('Mod not found', 404)
    # A disabled mod downloads under its real name, ready to drop into a client.
    download_name = filename[:-len('.disabled')] if filename.endswith('.disabled') else filename
    return send_file(mod_path, as_attachment=True, download_name=download_name)

@app.route('/api/servers/<server_id>/mods/upload', methods=['POST'])
@limiter.limit("20 per 15 minutes")
@server_access_required
def upload_mod(server_id):
    """
    Upload a mod or plugin JAR.

    Args:
        server_id: Target server (path param).
        Multipart body: 'file' — must end in .jar; form field 'type' —
            'plugins' (default) or 'mods', which picks the destination
            folder.

    Returns:
        200 {'success': True, 'filename': ...}; 400 for a missing file, an
        unknown type, or a non-.jar name; 500 on a write error. Routed
        through check_action_policy(), so a non-admin under a
        require_approval modManagement policy gets the 202
        {'pending': True, ...} shape and the upload is kept until an admin
        approves or rejects it.

    Side effects:
        Creates mods/ or plugins/ if needed and writes the JAR there,
        overwriting a same-named file. After the write the file is checked
        with reject_if_not_zip() — a JAR is a zip, so a file merely renamed
        to .jar is refused. The server only picks the mod up on its next
        restart.
    """
    user_id, user = get_current_user()
    if 'file' not in request.files:
        return api_error('No file uploaded', 400)

    file = request.files['file']
    mod_type = request.form.get('type', 'plugins')

    if mod_type not in ['plugins', 'mods']:
        return api_error('Invalid mod type', 400)

    if not file.filename.endswith('.jar'):
        return api_error('File must be a JAR file', 400)

    server_path = server_manager.get_server_path(server_id)
    filename = secure_filename(file.filename)
    if not filename.endswith('.jar'):  # ".jar" and "模组.jar" both reduce to "jar"
        return api_error('Invalid filename', 400)
    if not _upload_is_zip(file):
        return api_error('Uploaded file is not a valid ZIP/JAR archive', 400)
    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)

    def do_upload():
        target_dir = server_path / mod_type
        target_dir.mkdir(parents=True, exist_ok=True)
        dest_path = target_dir / filename
        try:
            with replacing_file(dest_path) as tmp_path:
                file.save(str(tmp_path))
                rejected = reject_if_not_zip(tmp_path)
                if rejected:
                    return rejected
            return jsonify({'success': True, 'filename': filename}), 200
        except Exception as e:
            return api_error(str(e), 500)

    result, status = check_action_policy(
        'modManagement', user,
        {'serverId': server_id, 'filename': filename, 'modType': mod_type, 'action': 'upload', 'serverName': server_name},
        target_id=server_id, execute_fn=do_upload,
        description=f'{user.get("username","Unknown")} uploaded {mod_type[:-1]} "{filename}" to "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

def _mod_file_or_error(mod_dir, filename):
    """Resolve a mod/plugin file name to a path directly inside mod_dir.

    Returns (path, None), or (None, error_response). The name is checked for
    containment, not spelling: real mod files carry characters that
    secure_filename() strips ('+', spaces, brackets — fabric-api-0.92.0+1.20.1.jar),
    and comparing against its output made those mods unmanageable (issue #111).
    """
    if (not filename or filename in ('.', '..') or '/' in filename or '\\' in filename
            or '\x00' in filename or not is_safe_path(mod_dir, filename)):
        return None, api_error('Invalid filename', 400)
    path = mod_dir / filename
    if path.resolve().parent != Path(mod_dir).resolve():
        return None, api_error('Invalid filename', 400)
    return path, None


@app.route('/api/servers/<server_id>/mods/<mod_type>/<filename>/enable', methods=['POST'])
@server_access_required
def enable_mod(server_id, mod_type, filename):
    """Enable a disabled mod"""
    user_id, user = get_current_user()
    if mod_type not in ['plugins', 'mods']:
        return api_error('Invalid mod type', 400)

    server_path = server_manager.get_server_path(server_id)
    mod_dir = server_path / mod_type

    disabled_path, error = _mod_file_or_error(mod_dir, filename)
    if error:
        return error
    if not disabled_path.is_file() or not filename.endswith('.disabled'):
        return api_error('Disabled mod not found', 404)

    enabled_name = filename.rsplit('.disabled', 1)[0]
    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)

    def do_enable():
        enabled_path = mod_dir / enabled_name
        try:
            disabled_path.rename(enabled_path)
            return jsonify({'success': True, 'filename': enabled_name}), 200
        except Exception as e:
            return api_error(str(e), 500)

    result, status = check_action_policy(
        'modManagement', user,
        {'serverId': server_id, 'filename': filename, 'modType': mod_type, 'action': 'enable', 'serverName': server_name},
        target_id=server_id, execute_fn=do_enable,
        description=f'{user.get("username","Unknown")} enabled {mod_type[:-1]} "{enabled_name}" on "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

@app.route('/api/servers/<server_id>/mods/<mod_type>/<filename>/disable', methods=['POST'])
@server_access_required
def disable_mod(server_id, mod_type, filename):
    """Disable a mod by renaming it"""
    user_id, user = get_current_user()
    if mod_type not in ['plugins', 'mods']:
        return api_error('Invalid mod type', 400)

    server_path = server_manager.get_server_path(server_id)
    mod_dir = server_path / mod_type

    mod_path, error = _mod_file_or_error(mod_dir, filename)
    if error:
        return error
    if not mod_path.is_file():
        return api_error('Mod not found', 404)

    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)

    def do_disable():
        disabled_path = mod_dir / (filename + '.disabled')
        try:
            mod_path.rename(disabled_path)
            return jsonify({'success': True, 'filename': filename + '.disabled'}), 200
        except Exception as e:
            return api_error(str(e), 500)

    result, status = check_action_policy(
        'modManagement', user,
        {'serverId': server_id, 'filename': filename, 'modType': mod_type, 'action': 'disable', 'serverName': server_name},
        target_id=server_id, execute_fn=do_disable,
        description=f'{user.get("username","Unknown")} disabled {mod_type[:-1]} "{filename}" on "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

@app.route('/api/servers/<server_id>/mods/<mod_type>/<filename>', methods=['DELETE'])
@server_access_required
def delete_mod(server_id, mod_type, filename):
    """Delete a mod or plugin"""
    user_id, user = get_current_user()
    if mod_type not in ['plugins', 'mods']:
        return api_error('Invalid mod type', 400)

    server_path = server_manager.get_server_path(server_id)
    mod_dir = server_path / mod_type

    mod_path, error = _mod_file_or_error(mod_dir, filename)
    if error:
        return error
    if not mod_path.is_file():
        return api_error('Mod not found', 404)

    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)

    def do_delete():
        try:
            mod_path.unlink()
            return jsonify({'success': True}), 200
        except Exception as e:
            return api_error(str(e), 500)

    result, status = check_action_policy(
        'modManagement', user,
        {'serverId': server_id, 'filename': filename, 'modType': mod_type, 'action': 'delete', 'serverName': server_name},
        target_id=server_id, execute_fn=do_delete,
        description=f'{user.get("username","Unknown")} deleted {mod_type[:-1]} "{filename}" from "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status


# ==================== Modrinth Integration ====================

MODRINTH_API = 'https://api.modrinth.com/v2'
# Modrinth asks for a User-Agent that uniquely identifies the application and
# its version, and blocks generic ones.
MODRINTH_UA  = f'TwiStarSystems/MServer/{read_version_file() or "unknown"} (github.com/TwiStarSystems/MServer)'

# A project's Modrinth `environment` values, grouped by where it works. The
# field is an array aggregated over the project's versions; legacy projects
# that were never classified carry 'unknown' or no value at all, and those are
# treated as working in both, since that is what the old server_side flag
# (still applied below) already allowed.
MODRINTH_ENV_SINGLEPLAYER = ('singleplayer_only',)
MODRINTH_ENV_MULTIPLAYER  = ('dedicated_server_only',)
MODRINTH_ENV_BOTH = (
    'client_and_server', 'server_only', 'server_only_client_optional',
    'client_only_server_optional', 'client_or_server',
    'client_or_server_prefers_both', 'unknown',
)
MODRINTH_ENV_FILTERS = ('singleplayer', 'both', 'multiplayer')
MODRINTH_ENV_DEFAULT = ('both', 'multiplayer')


def _modrinth_enabled():
    """Whether the admin has left the Modrinth integration switched on."""
    return bool(settings_manager.get_app_settings().get('enableModrinth', True))


def _modrinth_disabled_error():
    return api_error('The Modrinth integration is disabled in Settings', 403)


def _modrinth_env_facets(selected):
    """Search facets that keep only the selected environment groups.

    Excluding the unwanted exclusive groups (rather than listing the wanted
    values) keeps projects with no environment value at all — most plugins.
    The 'both' group has too many values to exclude, so dropping it switches
    to listing the exclusive groups that remain instead.
    """
    selected = set(selected)
    if 'both' in selected:
        facets = []
        if 'singleplayer' not in selected:
            facets += [[f'environment!={e}'] for e in MODRINTH_ENV_SINGLEPLAYER]
        if 'multiplayer' not in selected:
            facets += [[f'environment!={e}'] for e in MODRINTH_ENV_MULTIPLAYER]
        return facets
    values = []
    if 'singleplayer' in selected:
        values += MODRINTH_ENV_SINGLEPLAYER
    if 'multiplayer' in selected:
        values += MODRINTH_ENV_MULTIPLAYER
    return [[f'environment:{e}' for e in values]]


def _modrinth_env_group(environments):
    """Collapse a project's environment array to one display group."""
    envs = set(environments or [])
    if envs & set(MODRINTH_ENV_BOTH) or not envs:
        return 'both'
    if envs & set(MODRINTH_ENV_SINGLEPLAYER) and envs & set(MODRINTH_ENV_MULTIPLAYER):
        return 'both'
    if envs & set(MODRINTH_ENV_SINGLEPLAYER):
        return 'singleplayer'
    if envs & set(MODRINTH_ENV_MULTIPLAYER):
        return 'multiplayer'
    return 'both'


# Modrinth allows 300 API requests a minute per IP, and every panel user's
# requests leave from the panel's one IP — so the panel keeps its own,
# lower, shared budget (MODRINTH_RATE_LIMIT) and also obeys the
# X-Ratelimit-* headers Modrinth sends back. CDN downloads are not API
# calls and are not counted.
MODRINTH_RATE_LIMIT = max(1, _env_int('MODRINTH_RATE_LIMIT', 250))
MODRINTH_RATE_MAX_WAIT = 20     # seconds a request may queue before giving up


class ModrinthRateLimited(requests.exceptions.RequestException):
    """The panel's Modrinth budget is spent for longer than a request may wait."""

    def __init__(self, retry_after):
        self.retry_after = max(1, int(retry_after + 0.999))
        super().__init__(f'Modrinth rate limit reached — try again in {self.retry_after}s')


class _ModrinthRateLimiter:
    """Sliding one-minute window shared by every thread in the process."""

    def __init__(self, per_minute):
        self.per_minute = per_minute
        self._sent = deque()
        self._blocked_until = 0.0
        self._lock = threading.Lock()

    def acquire(self, max_wait=MODRINTH_RATE_MAX_WAIT):
        deadline = time.monotonic() + max_wait
        while True:
            with self._lock:
                now = time.monotonic()
                while self._sent and now - self._sent[0] >= 60:
                    self._sent.popleft()
                wait = max(self._blocked_until - now, 0.0)
                if not wait and len(self._sent) >= self.per_minute:
                    wait = 60 - (now - self._sent[0])
                if wait <= 0:
                    self._sent.append(now)
                    return
            if time.monotonic() + wait > deadline:
                raise ModrinthRateLimited(wait)
            time.sleep(min(wait, 1.0))

    def observe(self, resp):
        """Pause everyone until Modrinth's window resets when it says we're out."""
        try:
            remaining = int(resp.headers.get('X-Ratelimit-Remaining', ''))
            reset = int(resp.headers.get('X-Ratelimit-Reset', '') or 60)
        except ValueError:
            return
        if remaining <= 1 or resp.status_code == 429:
            with self._lock:
                self._blocked_until = max(self._blocked_until, time.monotonic() + max(reset, 1))


_modrinth_rate = _ModrinthRateLimiter(MODRINTH_RATE_LIMIT)


def _modrinth_request(method, path, params=None, json_body=None, timeout=15):
    """Send one Modrinth API request through the shared rate limiter.

    Returns the response unchecked (callers raise_for_status or inspect the
    status). A 429 is retried once after Modrinth's reset when that is
    short enough; otherwise ModrinthRateLimited is raised.
    """
    headers = {'User-Agent': MODRINTH_UA}
    for attempt in range(2):
        _modrinth_rate.acquire()
        resp = requests.request(method, f'{MODRINTH_API}{path}', headers=headers,
                                params=params, json=json_body, timeout=timeout)
        _modrinth_rate.observe(resp)
        if resp.status_code != 429:
            return resp
        try:
            reset = int(resp.headers.get('X-Ratelimit-Reset', '') or 60)
        except ValueError:
            reset = 60
        if attempt or reset > MODRINTH_RATE_MAX_WAIT:
            raise ModrinthRateLimited(reset)
        time.sleep(max(reset, 1))
    return resp


def _modrinth_get_or_none(path, params=None):
    """_modrinth_get() for something a mod only refers to: None if Modrinth no
    longer has it, so one withdrawn library does not fail the whole check."""
    resp = _modrinth_request('GET', path, params=params)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json()


def _modrinth_get(path, params=None, timeout=15):
    """GET a Modrinth API path and return its JSON (raises on HTTP errors)."""
    resp = _modrinth_request('GET', path, params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _modrinth_error_response(e):
    """The api_error for a failed Modrinth call."""
    if isinstance(e, ModrinthRateLimited):
        return api_error(str(e), 503, retryAfter=e.retry_after)
    if isinstance(e, requests.exceptions.Timeout):
        return api_error('Modrinth API timed out', 504)
    return api_error(f'Modrinth API error: {str(e)}', 502)


MODRINTH_SORTS = ('relevance', 'downloads', 'follows', 'newest', 'updated')
MODRINTH_BROWSE_LIMIT = '60 per minute'
# The per-mod check calls its route once per JAR; the shared outbound limit
# above is what actually protects Modrinth.
MODRINTH_CHECK_LIMIT = '300 per minute'
MODRINTH_MAX_LIMIT = 100        # Modrinth silently caps a search page at 100
MODRINTH_TAG_TTL = 3600
_modrinth_tag_cache = {'at': 0.0, 'data': None}
_modrinth_tag_lock = threading.Lock()
_MODRINTH_TAG_RE = re.compile(r'^[a-z0-9_.+-]{1,64}$')

# Loaders the panel can actually run, by Browse tab. Modrinth's loader tag
# list also has client-only and legacy ones (iris, babric, liteloader …).
MODRINTH_TAB_LOADERS = {
    'mod':    ('fabric', 'forge', 'neoforge', 'quilt'),
    'plugin': ('paper', 'purpur', 'folia', 'spigot', 'bukkit', 'sponge',
               'velocity', 'bungeecord', 'waterfall'),
}

# Every loader tag Modrinth has, used to split loaders out of a hit's
# categories (search returns both in one list).
MODRINTH_ALL_LOADERS = frozenset((
    'babric', 'bta-babric', 'bukkit', 'bungeecord', 'canvas', 'datapack',
    'fabric', 'folia', 'forge', 'geyser', 'iris', 'java-agent',
    'legacy-fabric', 'liteloader', 'minecraft', 'modloader', 'neoforge',
    'nilloader', 'optifine', 'ornithe', 'paper', 'purpur', 'quilt', 'rift',
    'spigot', 'sponge', 'vanilla', 'velocity', 'waterfall',
))



@app.route('/api/modrinth/tags', methods=['GET'])
@login_required
def modrinth_tags():
    """Filter options for the Modrinth browser, from Modrinth's tag endpoints.

    Returns:
        200 api_success with 'categories' (names, for mods and plugins —
        Modrinth files plugin categories under the mod type), 'loaders'
        ({'mod': [...], 'plugin': [...]}, limited to loaders a server can
        run) and 'gameVersions' ([{'version', 'type'}], newest first, type
        being release/snapshot/beta/alpha). 403 if the integration is
        disabled, 502/504 if Modrinth fails and nothing is cached.

    Side effects:
        Cached in-process for an hour; a failed refresh serves the stale
        copy. Category icons are deliberately dropped: they are raw SVG
        markup and would have to be injected unescaped.
    """
    if not _modrinth_enabled():
        return _modrinth_disabled_error()
    with _modrinth_tag_lock:
        cached = _modrinth_tag_cache['data']
        if cached and time.time() - _modrinth_tag_cache['at'] < MODRINTH_TAG_TTL:
            return api_success(cached)
        try:
            categories = _modrinth_get('/tag/category')
            loaders    = _modrinth_get('/tag/loader')
            versions   = _modrinth_get('/tag/game_version')
        except requests.exceptions.RequestException as e:
            if cached:
                return api_success(cached)
            return _modrinth_error_response(e)

        known_loaders = {l.get('name') for l in loaders}
        data = {
            'categories': sorted({c['name'] for c in categories
                                  if c.get('project_type') == 'mod'
                                  and c.get('header') == 'categories'}),
            'loaders': {tab: [l for l in names if l in known_loaders]
                        for tab, names in MODRINTH_TAB_LOADERS.items()},
            'gameVersions': [{'version': v['version'], 'type': v.get('version_type', 'release')}
                             for v in versions if v.get('version')],
        }
        _modrinth_tag_cache.update(at=time.time(), data=data)
        return api_success(data)


# Each filter click re-runs the search, so the default per-endpoint window is
# too tight; this still stays well under Modrinth's 300/min per panel IP.
@app.route('/api/servers/<server_id>/mods/search', methods=['GET'])
@limiter.limit(MODRINTH_BROWSE_LIMIT)
@server_access_required
def modrinth_search(server_id):
    """
    Proxy a Modrinth project search to keep credentials/UA server-side.

    Args:
        server_id: Target server (path param) — used only for the access
            guard; the search itself is not server-specific.
        Query params: 'query' (free text), 'projectType' ('mod', 'plugin'
            or 'modpack'; default 'mod'), 'loader' (fabric, forge, paper …),
            'mcVersion', 'categories' (comma list; a project must have
            all of them, as on modrinth.com), 'openSource' ('1' for open
            source only), 'sort' (relevance, downloads, follows, newest,
            updated), 'environments' (comma list of 'singleplayer', 'both',
            'multiplayer'; default 'both,multiplayer'), 'limit' (default 20,
            1–100) and 'offset' (floored at 0).

    Returns:
        200 api_success with 'hits' (slimmed project records: projectId,
        slug, title, description, iconUrl, downloads, follows, dateModified,
        categories, loaders, versions, gameVersions, latestVersion,
        projectType, author, environment — one of
        'singleplayer'/'both'/'multiplayer'), plus 'totalHits', 'offset' and
        'limit' for paging. 400 if no environment group is selected, 403 if
        the integration is disabled, 504 if Modrinth times out, 502 on any
        other Modrinth error.

    Side effects:
        Read-only; one outbound GET to Modrinth's /search. The facets are
        built here, not by the client: every search is constrained to
        server_side:required/optional so client-only projects never appear,
        and the environment groups narrow it further (see
        _modrinth_env_facets).
    """
    if not _modrinth_enabled():
        return _modrinth_disabled_error()

    query        = request.args.get('query', '').strip()
    project_type = request.args.get('projectType', 'mod')   # mod | plugin | modpack
    loader       = request.args.get('loader', '')             # fabric, forge, spigot, paper …
    mc_version   = request.args.get('mcVersion', '')
    sort         = request.args.get('sort', 'relevance')
    categories   = [c for c in request.args.get('categories', '').split(',') if c]
    open_source  = request.args.get('openSource') == '1'
    try:
        limit  = min(max(int(request.args.get('limit', 20)), 1), MODRINTH_MAX_LIMIT)
        offset = max(int(request.args.get('offset', 0)), 0)
    except ValueError:
        return api_error('limit and offset must be integers', 400)
    if project_type not in ('mod', 'plugin', 'modpack'):
        return api_error('projectType must be mod, plugin or modpack', 400)
    if sort not in MODRINTH_SORTS:
        return api_error(f'sort must be one of {", ".join(MODRINTH_SORTS)}', 400)
    # Facet values are interpolated into the facet strings, so a ':' or ']'
    # in one could reshape the filter.
    if any(not _MODRINTH_TAG_RE.match(v) for v in [loader, mc_version, *categories] if v) \
            or len(categories) > 20:
        return api_error('Invalid loader, version or category', 400)
    if 'environments' in request.args:
        environments = [e for e in request.args['environments'].split(',')
                        if e in MODRINTH_ENV_FILTERS]
        if not environments:
            return api_error('Select at least one of Singleplayer, Singleplayer + Multiplayer or Multiplayer', 400)
    else:
        environments = list(MODRINTH_ENV_DEFAULT)

    # Modrinth has had its own 'plugin' project type since 2024; the older
    # project_type:mod + Bukkit-loader query now matches almost nothing.
    facets = [[f'project_type:{project_type}']]
    if loader:
        facets.append([f'categories:{loader}'])
    if mc_version:
        facets.append([f'versions:{mc_version}'])
    facets.extend([f'categories:{c}'] for c in categories)
    if open_source:
        facets.append(['open_source:true'])

    # Always prefer server-side content
    facets.append(['server_side:required', 'server_side:optional'])
    if set(environments) != set(MODRINTH_ENV_FILTERS):
        facets.extend(_modrinth_env_facets(environments))

    params = {
        'query': query,
        'limit': limit,
        'offset': offset,
        'facets': json.dumps(facets),
        'index': sort,
    }

    try:
        data = _modrinth_get('/search', params=params)
        loader_names = MODRINTH_ALL_LOADERS
        # Slim down the response to only what the frontend needs
        hits = []
        for h in data.get('hits', []):
            hits.append({
                'projectId':    h.get('project_id'),
                'slug':         h.get('slug'),
                'title':        h.get('title'),
                'description':  h.get('description'),
                'iconUrl':      h.get('icon_url'),
                'downloads':    h.get('downloads', 0),
                'follows':      h.get('follows', 0),
                'dateModified': h.get('date_modified'),
                # Modrinth mixes loaders into categories; split them back out
                'categories':   [c for c in h.get('display_categories', h.get('categories', []))
                                 if c not in loader_names],
                'loaders':      [c for c in h.get('categories', []) if c in loader_names],
                'versions':     h.get('versions', []),
                'gameVersions': h.get('versions', []),
                'latestVersion': h.get('latest_version'),
                'projectType':  h.get('project_type'),
                'author':       h.get('author'),
                'environment':  _modrinth_env_group(h.get('environment')),
            })
        return api_success({
            'hits':     hits,
            'totalHits': data.get('total_hits', 0),
            'offset':   data.get('offset', 0),
            'limit':    data.get('limit', limit),
        })
    except requests.exceptions.RequestException as e:
        return _modrinth_error_response(e)


@app.route('/api/servers/<server_id>/mods/modrinth/versions/<project_id>', methods=['GET'])
@limiter.limit(MODRINTH_BROWSE_LIMIT)
@server_access_required
def modrinth_project_versions(server_id, project_id):
    """Return available versions for a Modrinth project, filtered by loader/mc_version."""
    if not _modrinth_enabled():
        return _modrinth_disabled_error()
    # Validate project_id is safe (base62 or slug)
    if not re.match(r'^[a-zA-Z0-9_\-]{1,64}$', project_id):
        return api_error('Invalid project ID', 400)

    loader     = request.args.get('loader', '')
    mc_version = request.args.get('mcVersion', '')

    params = {'include_changelog': 'false'}
    if loader:
        params['loaders'] = json.dumps([loader])
    if mc_version:
        params['game_versions'] = json.dumps([mc_version])

    try:
        versions = _modrinth_get(f'/project/{project_id}/version', params=params)
        slim = []
        for v in versions:
            # Pick the primary file (.jar only)
            jar_file = next((f for f in v.get('files', []) if f.get('primary') and f['filename'].endswith('.jar')), None)
            if jar_file is None:
                jar_file = next((f for f in v.get('files', []) if f['filename'].endswith('.jar')), None)
            if jar_file is None:
                continue
            slim.append({
                'versionId':    v.get('id'),
                'versionNumber': v.get('version_number'),
                'name':         v.get('name'),
                'loaders':      v.get('loaders', []),
                'gameVersions': v.get('game_versions', []),
                'datePublished': v.get('date_published'),
                'versionType':  v.get('version_type'),
                'filename':     jar_file['filename'],
                'url':          jar_file['url'],
                'size':         jar_file.get('size', 0),
                'sha512':       jar_file.get('hashes', {}).get('sha512'),
                'sha1':         jar_file.get('hashes', {}).get('sha1'),
            })
        return api_success({'versions': slim})
    except requests.exceptions.RequestException as e:
        return _modrinth_error_response(e)


# A Modrinth file name as saved: one path component, no leading dot. Not
# secure_filename(), which strips the '+' most mod versions carry
# (fabric-api-0.163.0+26.3.jar) — the same reason _mod_file_or_error()
# checks containment instead of spelling (issue #111).
_MODRINTH_FILENAME_RE = re.compile(r'^[A-Za-z0-9_\-+\[\]()][A-Za-z0-9_.\-+\[\]() ]{0,200}\.jar\Z')


def _modrinth_download(server_id, url, safe_filename, mod_type, sha512_expected=''):
    """Download one Modrinth file into the server's mods/ or plugins/ folder.

    Shared by the install route and by the approval replay, so an install that
    was held for approval runs exactly the code a direct one does. Inputs are
    re-checked here because the replay calls this with a stored payload.

    Returns (body_dict, http_status).
    """
    if not _modrinth_enabled():
        return {'success': False, 'error': 'The Modrinth integration is disabled in Settings'}, 403
    if mod_type not in ('mods', 'plugins'):
        return {'success': False, 'error': 'modType must be mods or plugins'}, 400
    if not url.startswith('https://cdn.modrinth.com/'):
        return {'success': False, 'error': 'Only Modrinth CDN URLs are permitted'}, 400
    if not _MODRINTH_FILENAME_RE.match(safe_filename or ''):
        return {'success': False, 'error': 'Invalid filename'}, 400

    server_path = server_manager.get_server_path(server_id)
    target_dir  = server_path / mod_type
    target_dir.mkdir(parents=True, exist_ok=True)
    dest_path   = target_dir / safe_filename

    try:
        resp = requests.get(url, headers={'User-Agent': MODRINTH_UA}, timeout=120, stream=True)
        resp.raise_for_status()

        sha512_actual = hashlib.sha512()
        with replacing_file(dest_path) as tmp_path:
            with open(tmp_path, 'wb') as f:
                for chunk in resp.iter_content(65536):
                    f.write(chunk)
                    sha512_actual.update(chunk)

            # Verify integrity if hash provided
            if sha512_expected and sha512_actual.hexdigest() != sha512_expected:
                tmp_path.unlink()
                return {'success': False, 'error': 'SHA-512 integrity check failed — nothing installed'}, 409

        return {'success': True, 'filename': safe_filename}, 200
    except requests.exceptions.Timeout:
        return {'success': False, 'error': 'Download timed out'}, 504
    except requests.exceptions.RequestException as e:
        return {'success': False, 'error': f'Download failed: {str(e)}'}, 502
    except Exception as e:
        return {'success': False, 'error': str(e)}, 500


@app.route('/api/servers/<server_id>/mods/modrinth/install', methods=['POST'])
@limiter.limit("30 per 10 minutes")
@server_access_required
def modrinth_install(server_id):
    """Download a mod/plugin version from Modrinth and save it to the server.

    Subject to the modManagement policy like every other way of adding a mod:
    this route used to skip check_action_policy(), so under require_approval a
    user could not upload a mod but could install any mod from Modrinth
    (issue #101).
    """
    if not _modrinth_enabled():
        return _modrinth_disabled_error()
    user_id, user = get_current_user()
    data       = request.get_json(silent=True) or {}
    url        = data.get('url', '').strip()
    filename   = data.get('filename', '').strip()
    mod_type   = data.get('modType', 'mods')   # 'mods' or 'plugins'
    sha512_expected = data.get('sha512', '')

    # Validate inputs
    if not url or not filename:
        return api_error('url and filename are required', 400)
    if mod_type not in ('mods', 'plugins'):
        return api_error('modType must be mods or plugins', 400)
    if not filename.endswith('.jar'):
        return api_error('filename must be a .jar file', 400)

    # Only allow downloads from Modrinth CDN
    if not url.startswith('https://cdn.modrinth.com/'):
        return api_error('Only Modrinth CDN URLs are permitted', 400)

    safe_filename = filename if _MODRINTH_FILENAME_RE.match(filename) else secure_filename(filename)
    if not safe_filename or not _MODRINTH_FILENAME_RE.match(safe_filename):
        return api_error('Invalid filename', 400)

    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)

    def do_install():
        body, status = _modrinth_download(server_id, url, safe_filename, mod_type, sha512_expected)
        return jsonify(body), status

    result, status = check_action_policy(
        'modManagement', user,
        {'serverId': server_id, 'filename': safe_filename, 'modType': mod_type,
         'action': 'modrinth_install', 'url': url, 'sha512': sha512_expected,
         'serverName': server_name},
        target_id=server_id, execute_fn=do_install,
        description=f'{user.get("username","Unknown")} installed {mod_type[:-1]} "{safe_filename}" from Modrinth on "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status


_jar_hash_cache = {}            # (path, size, mtime_ns) -> sha512 hexdigest
_jar_hash_lock = threading.Lock()


def _jar_sha512(path):
    """SHA-512 of one file, cached by path/size/mtime so a re-check of an
    unchanged mods folder doesn't re-read every JAR. None if unreadable."""
    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path), st.st_size, st.st_mtime_ns)
    with _jar_hash_lock:
        cached = _jar_hash_cache.get(key)
    if cached:
        return cached
    sha = hashlib.sha512()
    try:
        with open(str(path), 'rb') as f:
            for chunk in iter(lambda: f.read(65536), b''):
                sha.update(chunk)
    except OSError:
        return None
    digest = sha.hexdigest()
    with _jar_hash_lock:
        if len(_jar_hash_cache) > 5000:
            _jar_hash_cache.clear()
        _jar_hash_cache[key] = digest
    return digest


def _installed_jar_hashes(server_path):
    """SHA-512 of every JAR in the server's mods/ and plugins/ folders.

    Returns {hexdigest: {'path': Path, 'folder': 'mods'|'plugins'}};
    unreadable files are skipped.
    """
    hashes = {}
    for folder in ('mods', 'plugins'):
        folder_path = server_path / folder
        if not folder_path.exists():
            continue
        for item in folder_path.iterdir():
            if not (item.is_file() and item.suffix == '.jar'):
                continue
            digest = _jar_sha512(item)
            if digest:
                hashes[digest] = {'path': item, 'folder': folder}
    return hashes


MODRINTH_IDENTIFY_TTL = 120
_modrinth_identify_cache = {}   # server_id -> (time, frozenset(hashes), result)
_modrinth_identify_lock = threading.Lock()


def _identify_installed(server_id, hashes):
    """Ask Modrinth which project/version each installed JAR is.

    Returns {project_id: {'version': version, 'folder': ..., 'hash': ...}}.
    Cached per server for MODRINTH_IDENTIFY_TTL while the set of JARs is
    unchanged, so a per-mod check of a whole folder costs one lookup, not
    one per mod.
    """
    if not hashes:
        return {}
    key = frozenset(hashes)
    with _modrinth_identify_lock:
        hit = _modrinth_identify_cache.get(server_id)
        if hit and hit[1] == key and time.time() - hit[0] < MODRINTH_IDENTIFY_TTL:
            return hit[2]
    resp = _modrinth_request('POST', '/version_files',
                             json_body={'hashes': list(hashes), 'algorithm': 'sha512'}, timeout=20)
    resp.raise_for_status()
    installed = {}
    for h, ver in resp.json().items():
        if h in hashes and ver.get('project_id'):
            installed[ver['project_id']] = {'version': ver, 'folder': hashes[h]['folder'], 'hash': h}
    with _modrinth_identify_lock:
        _modrinth_identify_cache[server_id] = (time.time(), key, installed)
    return installed


def _modrinth_jar_file(version):
    """The version's primary .jar file record, or its first .jar, or None."""
    files = version.get('files', [])
    return (next((f for f in files if f.get('primary') and f['filename'].endswith('.jar')), None)
            or next((f for f in files if f['filename'].endswith('.jar')), None))


def _modrinth_update_entry(current_filename, folder, latest):
    """The update record the UI acts on, or None if `latest` has no JAR."""
    jar = _modrinth_jar_file(latest)
    if not jar:
        return None
    return {
        'currentFilename': current_filename,
        'folder':          folder,
        'projectId':       latest.get('project_id'),
        'versionId':       latest.get('id'),
        'versionNumber':   latest.get('version_number'),
        'filename':        jar['filename'],
        'url':             jar['url'],
        'sha512':          jar.get('hashes', {}).get('sha512'),
        'size':            jar.get('size', 0),
    }


MODRINTH_DEP_MAX = 30           # most dependency lookups one check may make
_MODRINTH_ID_RE = re.compile(r'^[a-zA-Z0-9]{1,16}$')


def _resolve_modrinth_dependencies(roots, installed, loader, mc_version,
                                   reverse_incompatible=False, extra_names=()):
    """Resolve the required libraries `roots` (version objects) need.

    `installed` is _identify_installed()'s map. Projects already installed,
    or among the roots, count as present. Follows 'required' dependencies
    transitively within a MODRINTH_DEP_MAX lookup budget and records
    'incompatible' ones that hit an installed project; with
    reverse_incompatible it also reports installed mods that declare a root
    incompatible. Raises requests exceptions on Modrinth failure.

    Returns the dependency route's body (missing / unresolved /
    incompatible / truncated) plus 'names', {project_id: title} for every
    project mentioned and for extra_names.
    """
    present = set(installed) | {r.get('project_id') for r in roots}
    folder_of = {pid: i['folder'] for pid, i in installed.items()}

    planned = {}            # project_id -> resolved library record
    order = []
    unresolved = {}
    incompatible = {}
    required_by = defaultdict(list)
    lookups = 0
    truncated = False

    def visit(version, parent_pid):
        nonlocal lookups, truncated
        for dep in version.get('dependencies') or []:
            dep_pid = dep.get('project_id')
            kind = dep.get('dependency_type')
            if kind == 'incompatible':
                if dep_pid in installed and dep_pid != parent_pid:
                    incompatible.setdefault(dep_pid, set()).add(parent_pid)
                continue
            if kind != 'required':
                continue
            if not dep_pid and not dep.get('version_id'):
                continue         # external file only; nothing to fetch
            if dep_pid:
                if parent_pid not in required_by[dep_pid]:
                    required_by[dep_pid].append(parent_pid)
                if dep_pid in present or dep_pid in planned or dep_pid in unresolved:
                    continue
            if lookups >= MODRINTH_DEP_MAX:
                truncated = True
                return
            lookups += 1
            if dep.get('version_id'):
                candidate = _modrinth_get_or_none(f"/version/{dep['version_id']}")
                if candidate is None:
                    if dep_pid:
                        unresolved[dep_pid] = True
                    continue
                dep_pid = candidate.get('project_id')
                if dep_pid in present or dep_pid in planned:
                    continue
                if parent_pid not in required_by[dep_pid]:
                    required_by[dep_pid].append(parent_pid)
            else:
                params = {'include_changelog': 'false'}
                if loader:
                    params['loaders'] = json.dumps([loader])
                if mc_version:
                    params['game_versions'] = json.dumps([mc_version])
                candidates = [c for c in _modrinth_get_or_none(f'/project/{dep_pid}/version', params=params) or []
                              if _modrinth_jar_file(c)]
                # Newest first; prefer a release over a beta/alpha
                candidate = next((c for c in candidates if c.get('version_type') == 'release'),
                                 candidates[0] if candidates else None)
            if not candidate or not _modrinth_jar_file(candidate):
                unresolved[dep_pid] = True
                continue
            jar = _modrinth_jar_file(candidate)
            planned[dep_pid] = {
                'projectId':     dep_pid,
                'versionId':     candidate.get('id'),
                'versionNumber': candidate.get('version_number'),
                'filename':      jar['filename'],
                'url':           jar['url'],
                'sha512':        jar.get('hashes', {}).get('sha512'),
                'size':          jar.get('size', 0),
                'folder':        folder_of.get(parent_pid),
            }
            visit(candidate, dep_pid)       # its own requirements first …
            order.append(dep_pid)           # … then the library itself

    for root in roots:
        visit(root, root.get('project_id'))
    # … and the other direction: an installed mod that declares a mod
    # being installed incompatible.
    if reverse_incompatible:
        root_pids = {r.get('project_id') for r in roots}
        for pid, info in installed.items():
            for dep in info['version'].get('dependencies') or []:
                if dep.get('dependency_type') == 'incompatible' \
                        and dep.get('project_id') in root_pids and dep['project_id'] != pid:
                    incompatible.setdefault(pid, set()).add(dep['project_id'])

    names = {}
    wanted = set(planned) | set(unresolved) | set(incompatible) | set(extra_names) \
        | {p for parents in required_by.values() for p in parents} \
        | {p for parents in incompatible.values() for p in parents}
    wanted.discard(None)
    if wanted:
        for proj in _modrinth_get('/projects', params={'ids': json.dumps(sorted(wanted))}, timeout=20):
            names[proj['id']] = proj.get('title') or proj.get('slug') or proj['id']

    def title(pid):
        return names.get(pid, pid)

    missing = []
    for pid in order:
        rec = dict(planned[pid], title=title(pid),
                   requiredBy=[title(p) for p in required_by[pid]])
        # A library pulled in by another library goes where that one goes
        if not rec['folder']:
            rec['folder'] = next((planned[p]['folder'] for p in required_by[pid]
                                  if p in planned and planned[p]['folder']), None)
        missing.append(rec)

    return {
        'missing':      missing,
        'unresolved':   [{'projectId': pid, 'title': title(pid),
                          'requiredBy': [title(p) for p in required_by[pid]]} for pid in unresolved],
        'incompatible': [{'projectId': pid, 'title': title(pid),
                          'conflictsWith': [title(p) for p in sorted(parents)]}
                         for pid, parents in incompatible.items()],
        'truncated':    truncated,
        'names':        names,
    }


def _modrinth_context_args():
    """(loader, mc_version, error_response) from the request's query."""
    loader     = request.args.get('loader', '')
    mc_version = request.args.get('mcVersion', '')
    if any(v and not _MODRINTH_TAG_RE.match(v) for v in (loader, mc_version)):
        return loader, mc_version, api_error('Invalid loader or version', 400)
    return loader, mc_version, None


@app.route('/api/servers/<server_id>/mods/dependencies', methods=['GET'])
@limiter.limit(MODRINTH_BROWSE_LIMIT)
@server_access_required
def modrinth_dependencies(server_id):
    """
    Work out which required libraries are missing for a set of mod versions.

    Args:
        server_id: Target server (path param).
        Query params: 'versionIds' — comma list (1–100) of Modrinth version
            ids about to be installed (the install/update flows; the
            installed mods are checked one at a time by /mods/check).
            'loader' and 'mcVersion' constrain which version of a library
            is picked.

    Returns:
        200 api_success with:
        'missing' — libraries to install, in install order (a library's own
            requirements come before it): projectId, title, versionId,
            versionNumber, filename, url, sha512, size, requiredBy (titles),
            folder (where the requiring mod lives, when it is installed).
        'unresolved' — required projects with no version for this
            loader/game version: projectId, title, requiredBy.
        'incompatible' — installed projects a checked version declares
            incompatible: projectId, title, conflictsWith.
        'truncated' — true if the MODRINTH_DEP_MAX lookup budget ran out
            (the per-mod check gives each mod its own budget).
        400 on a missing or malformed version id, 403 if the integration is disabled,
        503 if the panel's Modrinth rate limit is exhausted, 504/502 on
        Modrinth errors.

    Side effects:
        Read-only. Identifies the server's JARs by hash (one POST
        /version_files, cached briefly), so a library already present is
        not offered again even if it was uploaded by hand; then one bulk
        /versions GET, one lookup per missing library (resolved
        transitively) and one bulk /projects GET for names. Only 'required'
        dependencies are followed; 'embedded' ones ship inside the mod.
    """
    if not _modrinth_enabled():
        return _modrinth_disabled_error()
    loader, mc_version, error = _modrinth_context_args()
    if error:
        return error
    version_ids = [v for v in request.args.get('versionIds', '').split(',') if v]
    if not version_ids or len(version_ids) > 100 \
            or any(not _MODRINTH_ID_RE.match(v) for v in version_ids):
        return api_error('Invalid version id', 400)

    server_path = server_manager.get_server_path(server_id)
    try:
        installed = _identify_installed(server_id, _installed_jar_hashes(server_path))
        roots = _modrinth_get('/versions', params={'ids': json.dumps(version_ids)}, timeout=20)
        result = _resolve_modrinth_dependencies(roots, installed, loader, mc_version,
                                                reverse_incompatible=True)
    except requests.exceptions.RequestException as e:
        return _modrinth_error_response(e)
    result.pop('names')
    return api_success(result)


@app.route('/api/servers/<server_id>/mods/check', methods=['GET'])
@limiter.limit(MODRINTH_CHECK_LIMIT)
@server_access_required
def modrinth_check_mod(server_id):
    """
    Check one installed mod/plugin: is it on Modrinth, is there an update,
    and are its required libraries installed.

    Backs both Check Updates (the UI walks the folders calling this once
    per JAR, so every mod gets its own MODRINTH_DEP_MAX dependency budget
    and a slow or failing mod doesn't sink the rest) and the per-row Check
    button.

    Args:
        server_id: Target server (path param).
        Query params: 'folder' ('mods' or 'plugins'), 'filename' (a .jar
            directly in that folder), 'loader', 'mcVersion'.

    Returns:
        200 api_success with 'filename', 'folder', 'status'
        ('not_on_modrinth', 'up_to_date' or 'update'), 'projectId', 'title',
        'currentVersion', 'update' (currentFilename, folder, projectId,
        versionId, versionNumber, filename, url, sha512, size — or null)
        and the missing / unresolved / incompatible / truncated fields of
        /mods/dependencies for the installed version. 400 on a bad folder
        or filename, 404 if the file is gone, 403 if the integration is
        disabled, 503 (with 'retryAfter' seconds) when the panel's Modrinth
        rate limit is exhausted, 504/502 on Modrinth errors.

    Side effects:
        Read-only. Hashes the file (cached by size/mtime), identifies the
        folder's JARs (cached for MODRINTH_IDENTIFY_TTL), then one
        /version_file/<hash>/update lookup and the dependency lookups.
    """
    if not _modrinth_enabled():
        return _modrinth_disabled_error()
    loader, mc_version, error = _modrinth_context_args()
    if error:
        return error
    folder = request.args.get('folder', '')
    if folder not in ('mods', 'plugins'):
        return api_error('folder must be mods or plugins', 400)
    server_path = server_manager.get_server_path(server_id)
    jar_path, error = _mod_file_or_error(server_path / folder, request.args.get('filename', ''))
    if error:
        return error
    if not jar_path.name.endswith('.jar'):
        return api_error('Only .jar files can be checked', 400)
    if not jar_path.is_file():
        return api_error('Mod not found', 404)
    digest = _jar_sha512(jar_path)
    if not digest:
        return api_error('Could not read the file', 500)

    body = {'filename': jar_path.name, 'folder': folder, 'status': 'not_on_modrinth',
            'projectId': None, 'title': jar_path.name, 'currentVersion': None, 'update': None,
            'missing': [], 'unresolved': [], 'incompatible': [], 'truncated': False}
    try:
        installed = _identify_installed(server_id, _installed_jar_hashes(server_path))
        current = next((i['version'] for i in installed.values() if i['hash'] == digest), None)
        if current is None:
            return api_success(body)
        pid = current.get('project_id')
        body.update(projectId=pid, currentVersion=current.get('version_number'), status='up_to_date')

        update_body = {}
        if loader:
            update_body['loaders'] = [loader]
        if mc_version:
            update_body['game_versions'] = [mc_version]
        resp = _modrinth_request('POST', f'/version_file/{digest}/update',
                                 params={'algorithm': 'sha512'}, json_body=update_body)
        if resp.status_code != 404:      # 404: no version for this loader/game version
            resp.raise_for_status()
            latest = resp.json()
            entry = _modrinth_update_entry(jar_path.name, folder, latest)
            if entry and entry['sha512'] and entry['sha512'] != digest:
                body.update(status='update', update=entry)

        deps = _resolve_modrinth_dependencies([current], installed, loader, mc_version,
                                              extra_names=[pid])
    except requests.exceptions.RequestException as e:
        return _modrinth_error_response(e)
    body['title'] = deps.pop('names').get(pid, jar_path.name)
    body.update(deps)
    return api_success(body)


# ==================== Properties API ====================

@app.route('/api/servers/<server_id>/properties/exists', methods=['GET'])
@server_access_required
def check_properties_exists(server_id):
    """Check if server.properties file exists"""
    server_path = server_manager.get_server_path(server_id)
    properties_path = server_path / 'server.properties'

    return api_success({'exists': properties_path.exists()})

@app.route('/api/servers/<server_id>/properties', methods=['GET'])
@server_access_required
def get_properties(server_id):
    """Get server properties"""
    server_path = server_manager.get_server_path(server_id)
    properties_path = server_path / 'server.properties'
    
    if not properties_path.exists():
        return api_error('server.properties not found. Start the server at least once to generate it.', 404)

    try:
        properties = {}
        with open(properties_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                # Skip comments and empty lines
                if line and not line.startswith('#'):
                    if '=' in line:
                        key, value = line.split('=', 1)
                        properties[key.strip()] = value.strip()

        return api_success({'properties': properties})
    except Exception as e:
        return api_error(str(e), 500)

@app.route('/api/servers/<server_id>/properties', methods=['POST'])
@server_access_required
def save_properties(server_id):
    """
    Write edited server.properties values back to disk.

    Args:
        server_id: Target server (path param).
        JSON body: {'properties': {key: value, ...}} — a partial map. Keys
            already in the file are updated in place; keys that are not are
            appended under an "# Added by MServer" header. Keys absent from
            the map are left untouched, so this never drops a property.

    Returns:
        200 {'success': True}; 404 if the server has no server.properties
        yet (it is created on first server start, not here); 400 for a
        missing body or a 'server-port' that another server already claims;
        500 on a read/write error.

    Side effects:
        Rewrites server.properties, preserving comments, blank lines and
        key order. Held changes only reach the running server on its next
        restart. The port check and the write happen together under
        server_manager.port_lock so two concurrent saves cannot both pass
        the "port is free" test and assign the same port (issue #11).
    """
    server_path = server_manager.get_server_path(server_id)
    properties_path = server_path / 'server.properties'
    
    if not properties_path.exists():
        return api_error('server.properties not found', 404)

    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('properties'), dict):
        return api_error('Missing properties', 400)

    new_properties = {_one_line(key).strip(): _one_line(value)
                      for key, value in data['properties'].items()}
    if any(not key or '=' in key or key.startswith('#') for key in new_properties):
        return api_error('Invalid property name', 400)

    # The form sends every property. Only what the user changed is held for
    # approval, so that approving it later leaves everything else alone.
    current = _properties_dict(server_path)
    changes = {k: v for k, v in new_properties.items() if current.get(k) != v}
    if changes:
        held = _policy_gate(
            server_id, 'serverEdit',
            {'action': 'edit server.properties',
             'changes': _preview('\n'.join(
                 f'{k}=(hidden)' if 'password' in k else f'{k}={v}' for k, v in changes.items()))},
            'edited the properties of', replay_json={'properties': changes})
        if held:
            return held

    # Check for duplicate port and write the file under a single lock so two
    # concurrent requests can't both pass the "port is free" check and then each
    # commit the same port to a different server (issue #11).
    with server_manager.port_lock:
        ports = {k: new_properties[k] for k in server_manager.BOUND_PORT_KEYS if k in new_properties}
        if not all(_parse_port(port) for port in ports.values()):
            return api_error('Ports must be numbers between 1 and 65535', 400)
        conflict = _find_port_conflict(ports.values(), exclude_server_id=server_id)
        if conflict:
            return api_error(f'Port {conflict[0]} is already in use by server: {conflict[1]}', 400)

        try:
            # Read existing file to preserve comments and order
            lines = []
            with open(properties_path, 'r', encoding='utf-8') as f:
                for line in f:
                    stripped = line.strip()
                    # Preserve comments and empty lines
                    if not stripped or stripped.startswith('#'):
                        lines.append(line)
                    elif '=' in stripped:
                        key, _ = stripped.split('=', 1)
                        key = key.strip()
                        # Update with new value if exists, otherwise keep original
                        if key in new_properties:
                            lines.append(f'{key}={new_properties[key]}\n')
                            # Mark as processed
                            new_properties.pop(key)
                        else:
                            lines.append(line)
                    else:
                        lines.append(line)

            # Append any new properties that weren't in the original file
            if new_properties:
                lines.append('\n# Added by MServer\n')
                for key, value in new_properties.items():
                    lines.append(f'{key}={value}\n')

            # Write back to file
            with open(properties_path, 'w', encoding='utf-8') as f:
                f.writelines(lines)

            return jsonify({'success': True})
        except Exception as e:
            return api_error(str(e), 500)


# ==================== Resource Pack API ====================

@app.route('/api/servers/<server_id>/resourcepack', methods=['GET'])
@server_access_required
def get_resourcepack_info(server_id):
    """Get resource pack information for a server"""
    server_config = server_manager.get_server_config(server_id)
    if server_config and server_config.get('category') == 'bedrock':
        return api_error('Resource packs are not supported for Bedrock servers', 400)

    resourcepack_path = RESOURCEPACKS_DIR / f"{server_id}.zip"

    if not resourcepack_path.exists():
        return api_success({'exists': False})

    try:
        stat = resourcepack_path.stat()

        # Calculate SHA1 hash
        sha1_hash = hashlib.sha1()
        with open(resourcepack_path, 'rb') as f:
            while chunk := f.read(8192):
                sha1_hash.update(chunk)

        # Get base URL from settings
        base_url = settings_manager.get_branding().get('baseUrl', '')
        pack_url = f"{base_url.rstrip('/')}/resourcepacks/{server_id}.zip" if base_url else ''

        return api_success({
            'exists': True,
            'filename': resourcepack_path.name,
            'size': stat.st_size,
            'uploaded': datetime.fromtimestamp(stat.st_mtime).isoformat(),
            'sha1': sha1_hash.hexdigest(),
            'url': pack_url
        })
    except Exception as e:
        return api_error(str(e), 500)

@app.route('/api/servers/<server_id>/resourcepack/upload', methods=['POST'])
@server_access_required
def upload_resourcepack(server_id):
    """
    Store a resource pack for a server and point server.properties at it.

    Args:
        server_id: Target server (path param). Bedrock servers are rejected.
        Multipart body: 'file' — a .zip no larger than
            MAX_RESOURCEPACK_SIZE_MB (default 100MB, set in .env). The saved
            file is re-checked with reject_if_not_zip(), so a mislabelled
            upload is refused after it lands.

    Returns:
        200 {'success': True, 'filename', 'size', 'sha1', 'url',
        'propertiesUpdated'} on success; 400 for a Bedrock server, a missing
        or non-zip file, an oversized file, or an unset branding baseUrl
        (the pack URL cannot be built without it); 500 on an unexpected
        error.

    Side effects:
        Writes public/resourcepacks/<server_id>.zip, overwriting any
        previous pack for the server, then rewrites the server's
        server.properties in place — replacing resource-pack and
        resource-pack-sha1 if present, appending them under a comment header
        if not. The file is only rewritten when it already exists; it is
        never created here. Clients pick the pack up on their next join.
    """
    server_config = server_manager.get_server_config(server_id)
    if server_config and server_config.get('category') == 'bedrock':
        return api_error('Resource packs are not supported for Bedrock servers', 400)

    if 'file' not in request.files:
        return api_error('No file provided', 400)

    file = request.files['file']

    if file.filename == '':
        return api_error('No file selected', 400)

    # Check file extension
    if not file.filename.lower().endswith('.zip'):
        return api_error('File must be a .zip file', 400)

    # Check file size (default 100MB; MAX_RESOURCEPACK_SIZE_MB in .env)
    MAX_SIZE = MAX_RESOURCEPACK_SIZE_MB * 1024 * 1024
    file.seek(0, os.SEEK_END)
    file_size = file.tell()
    file.seek(0)

    if file_size > MAX_SIZE:
        return api_error(f'File size exceeds {MAX_RESOURCEPACK_SIZE_MB}MB limit (size: {file_size / (1024*1024):.2f}MB)', 400)
    
    base_url = settings_manager.get_branding().get('baseUrl', '')
    if not base_url:
        return api_error('Base URL is not configured. Please set it in Settings > Branding.', 400)
    if not _upload_is_zip(file):
        return api_error('Uploaded file is not a valid ZIP/JAR archive', 400)

    held = _policy_gate(server_id, 'fileUpload',
                        {'action': 'upload resource pack', 'filename': file.filename},
                        'uploaded a resource pack to')
    if held:
        return held

    try:
        # Save the file
        resourcepack_path = RESOURCEPACKS_DIR / f"{server_id}.zip"
        with replacing_file(resourcepack_path) as tmp_path:
            file.save(str(tmp_path))
            rejected = reject_if_not_zip(tmp_path)
            if rejected:
                return rejected

        # Calculate SHA1 hash
        sha1_hash = hashlib.sha1()
        with open(resourcepack_path, 'rb') as f:
            while chunk := f.read(8192):
                sha1_hash.update(chunk)
        
        sha1_hex = sha1_hash.hexdigest()
        
        pack_url = f"{base_url.rstrip('/')}/resourcepacks/{server_id}.zip"
        
        # Update server.properties if it exists
        properties_path = server_manager.get_server_path(server_id) / 'server.properties'
        if properties_path.exists():
            # Read existing properties
            lines = []
            resource_pack_found = False
            resource_pack_sha1_found = False
            
            with open(properties_path, 'r', encoding='utf-8') as f:
                for line in f:
                    stripped = line.strip()
                    if stripped.startswith('resource-pack='):
                        lines.append(f'resource-pack={pack_url}\n')
                        resource_pack_found = True
                    elif stripped.startswith('resource-pack-sha1='):
                        lines.append(f'resource-pack-sha1={sha1_hex}\n')
                        resource_pack_sha1_found = True
                    else:
                        lines.append(line)
            
            # Add properties if they don't exist
            if not resource_pack_found or not resource_pack_sha1_found:
                lines.append('\n# Resource Pack Configuration (added by MServer)\n')
                if not resource_pack_found:
                    lines.append(f'resource-pack={pack_url}\n')
                if not resource_pack_sha1_found:
                    lines.append(f'resource-pack-sha1={sha1_hex}\n')
            
            # Write back
            with open(properties_path, 'w', encoding='utf-8') as f:
                f.writelines(lines)
        
        stat = resourcepack_path.stat()
        
        return jsonify({
            'success': True,
            'filename': resourcepack_path.name,
            'size': stat.st_size,
            'sha1': sha1_hex,
            'url': pack_url,
            'propertiesUpdated': properties_path.exists()
        })
    except Exception as e:
        return api_error(str(e), 500)

@app.route('/api/servers/<server_id>/resourcepack', methods=['DELETE'])
@server_access_required
def delete_resourcepack(server_id):
    """Delete resource pack for a server"""
    server_config = server_manager.get_server_config(server_id)
    if server_config and server_config.get('category') == 'bedrock':
        return api_error('Resource packs are not supported for Bedrock servers', 400)

    resourcepack_path = RESOURCEPACKS_DIR / f"{server_id}.zip"

    if not resourcepack_path.exists():
        return api_error('No resource pack found', 404)
    held = _policy_gate(server_id, 'fileUpload', {'action': 'delete resource pack'},
                        'deleted the resource pack of')
    if held:
        return held

    try:
        resourcepack_path.unlink()

        # Remove from server.properties if it exists
        properties_path = server_manager.get_server_path(server_id) / 'server.properties'
        if properties_path.exists():
            lines = []
            with open(properties_path, 'r', encoding='utf-8') as f:
                for line in f:
                    stripped = line.strip()
                    # Remove resource pack lines
                    if not stripped.startswith('resource-pack=') and not stripped.startswith('resource-pack-sha1='):
                        lines.append(line)

            with open(properties_path, 'w', encoding='utf-8') as f:
                f.writelines(lines)

        return jsonify({'success': True})
    except Exception as e:
        return api_error(str(e), 500)


# ==================== Backup API ====================

def _find_backup(server_id, name):
    """Path of one of this server's backups, or None.

    Checked for containment, not spelling: the list shows every .zip in the
    folder, and comparing against secure_filename() left the ones copied in by
    hand ("My backup (1).zip") impossible to restore, download or delete.
    """
    if not isinstance(name, str) or not name or '/' in name or '\\' in name or '\x00' in name:
        return None
    path = BACKUPS_DIR / server_id / name
    if path.suffix.lower() != '.zip' or path.is_symlink() or not path.is_file():
        return None
    return path


def _backup_or_error(server_id, name):
    """(path, None) for an existing backup, else (None, error response)."""
    path = _find_backup(server_id, name)
    return (path, None) if path else (None, api_error('Backup not found', 404))


def _delete_backup_file(path):
    """Remove an archive and its checksum file."""
    path.unlink()
    path.with_suffix('.sha256').unlink(missing_ok=True)


@app.route('/api/servers/<server_id>/backups', methods=['GET'])
@server_access_required
def list_backups(server_id):
    """List backups for a server"""
    backup_dir = BACKUPS_DIR / server_id

    if not backup_dir.exists():
        return api_success({'backups': []})

    # Auto-detect every backup by scanning the folder for .zip files. All backups
    # (manual, scheduled, pre-version-change, pre-jar-update, imported, or files
    # copied in by hand) are .zip, so a case-insensitive suffix match surfaces them
    # all without relying on any index or naming convention.
    backups = []
    for item in backup_dir.iterdir():
        if item.is_file() and item.suffix.lower() == '.zip':
            stat = item.stat()
            entry = {
                'name': item.name,
                'size': stat.st_size,
                'created': datetime.fromtimestamp(stat.st_mtime).isoformat(),
                'isScheduled': item.name.startswith('scheduled-backup-'),
                'hasChecksum': item.with_suffix('.sha256').exists()
            }
            backups.append(entry)

    backups.sort(key=lambda x: x['created'], reverse=True)

    # Mark expired backups beyond the global retention limit
    max_backups = settings_manager.get_app_settings().get('globalMaxBackups', 0)
    for i, b in enumerate(backups):
        b['expired'] = bool(max_backups > 0 and i >= max_backups)

    return api_success({'backups': backups})

@app.route('/api/servers/<server_id>/backups/create', methods=['POST'])
@limiter.limit("5 per 15 minutes")
@server_access_required
def create_backup(server_id):
    """Queue a manual backup on the unified job queue."""
    user_id, user = get_current_user()
    server_path = server_manager.get_server_path(server_id)

    if not server_path.exists():
        return api_error('Server path not found', 400)

    data = request.get_json(silent=True) or {}
    try:
        compression_level = _int_in_range(data.get('compressionLevel', 6), 0, 9, 'Compression level')
    except ValueError as e:
        return api_error(str(e), 400)
    backup_type = str(data.get('backupType', 'manual'))

    custom_name = str(data.get('customName') or '').strip()
    if custom_name:
        custom_name = secure_filename(custom_name)
        if not custom_name:
            return api_error('Invalid backup name', 400)
        if not custom_name.lower().endswith('.zip'):
            custom_name += '.zip'
        if (BACKUPS_DIR / server_id / custom_name).exists():
            return api_error('A backup with that name already exists', 409)

    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)
    job_params = {'serverId': server_id, 'compressionLevel': compression_level,
                  'backupType': backup_type}
    if custom_name:
        job_params['customName'] = custom_name

    def do_backup():
        job_id = job_manager.submit(
            'backup', f'Backup: {server_name}',
            params=job_params, created_by=user_id, server_id=server_id)
        return jsonify({'started': True, 'jobId': job_id}), 202

    result, status = check_action_policy(
        'backupCreate', user,
        {**job_params, 'serverName': server_name},
        target_id=server_id, execute_fn=do_backup,
        description=f'{user.get("username","Unknown")} created backup for "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

@app.route('/api/servers/<server_id>/backups/download', methods=['GET'])
@server_access_required
def download_backup(server_id):
    """Download a backup"""
    backup_path, error = _backup_or_error(server_id, request.args.get('name', ''))
    if error:
        return error

    return send_file(backup_path, as_attachment=True)

@app.route('/api/servers/<server_id>/backups/delete', methods=['DELETE'])
@server_access_required
def delete_backup(server_id):
    """Delete a backup"""
    user_id, user = get_current_user()
    data = request.get_json(silent=True) or {}
    backup_name = data.get('name', '')
    backup_path, error = _backup_or_error(server_id, backup_name)
    if error:
        return error

    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)

    def do_delete():
        try:
            _delete_backup_file(backup_path)
            return jsonify({'success': True}), 200
        except Exception as e:
            return api_error(str(e), 500)

    result, status = check_action_policy(
        'backupDelete', user,
        {'serverId': server_id, 'backupName': backup_name, 'serverName': server_name},
        target_id=server_id, execute_fn=do_delete,
        description=f'{user.get("username","Unknown")} deleted backup "{backup_name}" from "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

@app.route('/api/servers/<server_id>/backups/rename', methods=['POST'])
@server_access_required
def rename_backup(server_id):
    """
    Rename a stored backup archive.

    Args:
        server_id: Target server (path param).
        JSON body: 'oldName' and 'newName'. newName is passed through
            secure_filename() and given '.zip' if absent.

    Returns:
        200 {'success': True, 'newName': ...}; 400 for an empty new name; 404
        if there is no such backup; 409 if the target name is taken; 500 on a
        filesystem error.

    Side effects:
        Renames the archive in place and, when one exists, its companion
        .sha256 file — so verification keeps working after the rename.
        Rollback points made from the archive are pointed at the new name.
    """
    data = request.get_json(silent=True) or {}
    old_path, error = _backup_or_error(server_id, data.get('oldName', ''))
    if error:
        return error
    new_name = secure_filename(str(data.get('newName') or ''))
    if not new_name:
        return api_error('Invalid backup name', 400)
    if not new_name.lower().endswith('.zip'):
        new_name += '.zip'
    new_path = old_path.with_name(new_name)
    if new_path.exists():
        return api_error('A backup with that name already exists', 409)

    try:
        old_path.rename(new_path)
        checksum_old = old_path.with_suffix('.sha256')
        if checksum_old.exists():
            checksum_old.rename(new_path.with_suffix('.sha256'))
        # A rollback point finds its archive by name.
        conn = get_db()
        conn.execute('UPDATE rollback_points SET backup_name=? WHERE server_id=? AND backup_name=?',
                     (new_name, server_id, old_path.name))
        conn.commit()
        return jsonify({'success': True, 'newName': new_name})
    except Exception as e:
        return api_error(str(e), 500)

@app.route('/api/servers/<server_id>/backups/restore', methods=['POST'])
@server_access_required
def restore_backup(server_id):
    """Restore a backup. Stops the server if running, clears the server directory,
    extracts the backup, then restarts the server if it was running.
    Returns 202 immediately; result is pushed via socket events:
      restore_completed / restore_failed
    Subject to the backupRestore policy.
    """
    data = request.get_json(silent=True) or {}
    backup_name = data.get('name', '')
    _path, error = _backup_or_error(server_id, backup_name)
    if error:
        return error

    held = _policy_gate(server_id, 'backupRestore', {'action': 'restore', 'backupName': backup_name},
                        f'restored the backup "{backup_name}" on')
    if held:
        return held

    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)
    job_id = job_manager.submit(
        'restore', f'Restore: {server_name}',
        params={'serverId': server_id, 'backupName': backup_name},
        created_by=get_current_user()[0],
        server_id=server_id
    )
    return jsonify({'started': True, 'jobId': job_id}), 202


@app.route('/api/servers/<server_id>/backups/import', methods=['POST'])
@server_access_required
def import_backup(server_id):
    """Import a backup ZIP file uploaded by the user"""
    if 'file' not in request.files:
        return api_error('No file provided', 400)

    f = request.files['file']
    if not f or not f.filename:
        return api_error('No file selected', 400)

    filename = secure_filename(f.filename)
    if not filename.lower().endswith('.zip'):
        return api_error('Only .zip files are supported', 400)
    if not _upload_is_zip(f):
        return api_error('Uploaded file is not a valid ZIP archive', 400)

    held = _policy_gate(server_id, 'fileUpload', {'action': 'import backup', 'filename': filename},
                        f'imported the backup "{filename}" to')
    if held:
        return held

    backup_dir = BACKUPS_DIR / server_id
    backup_dir.mkdir(parents=True, exist_ok=True)

    dest_path = backup_dir / filename

    # Avoid overwriting an existing file by appending a timestamp
    if dest_path.exists():
        ts = datetime.now().strftime('%Y%m%dT%H%M%S')
        stem = filename[:-4]
        filename = f"{stem}-imported-{ts}.zip"
        dest_path = backup_dir / filename

    try:
        f.save(str(dest_path))

        # Validate it is a real zip
        if not zipfile.is_zipfile(dest_path):
            dest_path.unlink()
            return api_error('Uploaded file is not a valid ZIP archive', 400)

        size = dest_path.stat().st_size
        return jsonify({'success': True, 'backup': filename, 'size': size})
    except Exception as e:
        if dest_path.exists():
            dest_path.unlink()
        return api_error(str(e), 500)


# ==================== Backup Schedule API ====================

@app.route('/api/servers/<server_id>/backups/schedule', methods=['GET'])
@server_access_required
def get_backup_schedule(server_id):
    """Get the backup schedule for a server"""
    schedule = backup_scheduler.get_schedule(server_id)
    if schedule:
        return api_success({'schedule': schedule})
    return api_success({'schedule': None})

@app.route('/api/servers/<server_id>/backups/schedule', methods=['POST'])
@server_access_required
def set_backup_schedule(server_id):
    """Set or update the backup schedule for a server"""
    data = request.get_json()
    
    # Validate server exists
    server_config = server_manager.get_server_config(server_id)
    if not server_config:
        return api_error('Server not found', 404)

    held = _policy_gate(server_id, 'backupCreate',
                        {'action': 'schedule backups',
                         **{k: data[k] for k in ('enabled', 'type', 'hour', 'minute', 'dayOfWeek', 'cron')
                            if k in data}},
                        'set the backup schedule of')
    if held:
        return held

    try:
        schedule = backup_scheduler.set_schedule(server_id, {
            'enabled': data.get('enabled', True),
            'type': data.get('type', 'daily'),
            'hour': data.get('hour', 3),
            'minute': data.get('minute', 0),
            'dayOfWeek': data.get('dayOfWeek', 0),
            'cron': data.get('cron', ''),
            'stopServer': data.get('stopServer', True),
            'restartAfter': data.get('restartAfter', True),
            'compressionLevel': data.get('compressionLevel', 6),
        })
    except ValueError as e:
        return api_error(str(e), 400)

    return jsonify({'success': True, 'schedule': schedule})

@app.route('/api/servers/<server_id>/backups/schedule', methods=['DELETE'])
@server_access_required
def delete_backup_schedule(server_id):
    """Delete the backup schedule for a server"""
    if backup_scheduler.delete_schedule(server_id):
        return jsonify({'success': True})
    return api_error('No schedule found for this server', 404)

@app.route('/api/servers/<server_id>/backups/delete-expired', methods=['POST'])
@server_access_required
def delete_expired_backups_for_server(server_id):
    """Delete all expired backups for a single server"""
    max_backups = settings_manager.get_app_settings().get('globalMaxBackups', 0)
    if max_backups <= 0:
        return api_error('No backup retention limit is configured. Set "Hold X Backups" in Game Server Settings first.', 400)
    _, user = get_current_user()
    cfg = server_manager.get_server_config(server_id) or {}
    server_name = cfg.get('name', server_id)

    def do_delete():
        deleted = backup_scheduler._cleanup_old_backups(server_id, max_backups)
        return jsonify({'success': True, 'deleted': deleted}), 200

    result, status = check_action_policy(
        'backupDelete', user,
        {'serverId': server_id, 'expired': True, 'serverName': server_name},
        target_id=server_id, execute_fn=do_delete,
        description=f'{user.get("username","Unknown")} deleted the expired backups of "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status

@app.route('/api/backups/delete-expired', methods=['POST'])
@permission_required('panel.settings.manage')
def delete_all_expired_backups():
    """Delete expired backups across all servers (admin only)"""
    max_backups = settings_manager.get_app_settings().get('globalMaxBackups', 0)
    if max_backups <= 0:
        return api_error('No backup retention limit is configured. Set "Hold X Backups" in Game Server Settings first.', 400)
    total_deleted = 0
    for server_id in list(server_manager.get_all_server_ids()):
        total_deleted += backup_scheduler._cleanup_old_backups(server_id, max_backups)
    return api_success(deleted=total_deleted)

@app.route('/api/servers/<server_id>/backups/history', methods=['GET'])
@server_access_required
def get_backup_history(server_id):
    """Get the backup event history for a server"""
    events = backup_scheduler.get_backup_history(server_id)
    return api_success({'events': events})


@app.route('/api/servers/<server_id>/backups/verify', methods=['POST'])
@server_access_required
def verify_backup(server_id):
    """Verify a backup file's integrity and compute its checksum"""
    data = request.get_json(silent=True) or {}
    backup_name = data.get('name', '')
    backup_path, error = _backup_or_error(server_id, backup_name)
    if error:
        return error

    ok, checksum, error = verify_backup_file(backup_path)

    return jsonify({
        'success': ok,
        'backup': backup_name,
        'checksum': checksum,
        'error': error
    })

# ==================== Rollback Points (issue #40) ====================

@app.route('/api/servers/<server_id>/rollback-points', methods=['GET'])
@limiter.limit(POLLED_READ_LIMIT)
@server_access_required
def get_rollback_points(server_id):
    """List this server's rollback points, newest first.

    Also returns the one point still 'pending' or 'failed', if any, as
    'openPoint' — that is what the UI puts a banner on, so it does not have to
    re-derive it from the list.
    """
    points = rollback_manager.list_for_server(server_id)
    failed = next((p for p in points if p['status'] == 'failed'), None)
    pending = next((p for p in points if p['status'] == 'pending'), None)
    return api_success({
        'points': points,
        'openPoint': failed or pending,
        'healthWindowSeconds': ROLLBACK_HEALTH_WINDOW_SECONDS,
    })


@app.route('/api/servers/<server_id>/rollback-points', methods=['POST'])
@server_access_required
def create_rollback_point(server_id):
    """Take a backup now and register it as a manual restore point.

    Queued on the job manager like any other backup — the archive can take
    minutes on a large world — so this returns 202 with a jobId. The rollback
    point itself is only recorded once the archive exists and verifies, inside
    the job (see _job_backup).
    """
    user_id, user = get_current_user()
    data = request.get_json() or {}

    config = server_manager.get_server_config(server_id)
    if not config:
        return api_error('Server not found', 404)
    server_name = config.get('name', server_id)

    label = str(data.get('label') or 'Manual restore point').strip()[:120]
    try:
        compression_level = max(0, min(9, int(data.get('compressionLevel', 6))))
    except (TypeError, ValueError):
        return api_error('compressionLevel must be a number from 0 to 9', 400)
    timestamp = datetime.now().strftime('%Y-%m-%dT%H-%M-%S')

    # The policy payload is the job's params verbatim (plus serverName, which
    # the approval executor strips): an approved 'backupCreate' action is
    # re-submitted straight from this payload, so anything missing here would
    # come back as a plain backup with no rollback point attached.
    job_params = {
        'serverId': server_id,
        'compressionLevel': compression_level,
        'backupType': 'restore-point',
        'customName': f'restore-point-{timestamp}.zip',
        'rollbackPoint': True,
        'rollbackLabel': label,
        'createdBy': user_id,
    }

    def do_create():
        job_id = job_manager.submit(
            'backup', f'Restore point: {server_name}',
            params=job_params, created_by=user_id, server_id=server_id)
        return jsonify({'started': True, 'jobId': job_id}), 202

    result, status = check_action_policy(
        'backupCreate', user, {**job_params, 'serverName': server_name},
        target_id=server_id, execute_fn=do_create,
        description=f'{user.get("username","Unknown")} created a restore point for "{server_name}".')
    return jsonify(result) if isinstance(result, dict) else result, status


@app.route('/api/servers/<server_id>/rollback-points/<point_id>/restore', methods=['POST'])
@server_access_required
def restore_rollback_point(server_id, point_id):
    """Roll the server back to this point — the one-click undo.

    Queued as a 'rollback' job: the same destructive restore as
    /backups/restore (the server directory is emptied and replaced with the
    archive's contents), plus a re-sync of the version metadata afterwards.
    Subject to the backupRestore policy, like /backups/restore.
    """
    user_id, _user = get_current_user()

    point = rollback_manager.get(point_id)
    if not point or point['serverId'] != server_id:
        return api_error('Rollback point not found', 404)
    # An already-restored point stays usable on purpose: its archive is still a
    # perfectly good backup, and refusing would force the operator over to the
    # Backups tab to do the same thing by hand.
    if not point['backupExists']:
        return api_error(
            f"The backup for this rollback point is no longer on disk "
            f"({point['backupName']}). It may have been pruned by backup retention.", 410)
    held = _policy_gate(server_id, 'backupRestore',
                        {'action': 'roll back', 'point': point['label'], 'backupName': point['backupName']},
                        f'rolled back to "{point["label"]}" on')
    if held:
        return held

    config = server_manager.get_server_config(server_id)
    server_name = config.get('name', server_id) if config else server_id

    job_id = job_manager.submit(
        'rollback', f'Roll back: {server_name}',
        params={'serverId': server_id, 'pointId': point_id},
        created_by=user_id, server_id=server_id)
    return jsonify({'started': True, 'jobId': job_id}), 202


@app.route('/api/servers/<server_id>/rollback-points/<point_id>/dismiss', methods=['POST'])
@server_access_required
def dismiss_rollback_point(server_id, point_id):
    """Clear a rollback point without restoring it — "the change is fine".

    Leaves the backup archive alone; only the panel's offer to undo goes away.
    """
    point = rollback_manager.get(point_id)
    if not point or point['serverId'] != server_id:
        return api_error('Rollback point not found', 404)
    _user_id, user = get_current_user()
    updated = rollback_manager.set_status(
        point_id, 'dismissed', f'Dismissed by {user.get("username", "a user")}')
    return api_success({'point': updated})


@app.route('/api/servers/<server_id>/rollback-points/<point_id>', methods=['DELETE'])
@server_access_required
def delete_rollback_point(server_id, point_id):
    """Forget a rollback point. The backup it names stays in the Backups list."""
    point = rollback_manager.get(point_id)
    if not point or point['serverId'] != server_id:
        return api_error('Rollback point not found', 404)
    rollback_manager.delete(point_id)
    return api_success({'deleted': point_id})


# ==================== Per-server Resource Usage (issue #40) ====================

@app.route('/api/servers/<server_id>/resources', methods=['GET'])
@limiter.limit(POLLED_READ_LIMIT)
@server_access_required
def get_server_resources(server_id):
    """Report a server's configured caps and, when it is running, its live usage.

    Usage comes from the running instance's own sampler rather than being
    measured here, so polling this endpoint costs nothing and several viewers
    cannot each trigger their own psutil walk. A stopped server returns its
    limits with an empty usage object.
    """
    config = server_manager.get_server_config(server_id)
    if not config:
        return api_error('Server not found', 404)

    instance = server_manager.servers.get(server_id)
    if instance is not None and instance.is_running():
        payload = instance.get_resource_usage()
        payload['running'] = True
    else:
        payload = {
            'usage': {},
            'limits': {
                'memoryLimitMb': config.get('memoryLimitMb', 0),
                'cpuLimitPercent': config.get('cpuLimitPercent', 0),
                'limitAction': config.get('limitAction', 'warn'),
                'cpuAffinity': None,
                'hostCores': os.cpu_count() or 0,
            },
            'autoRestart': config.get('autoRestart', False),
            'restartAttempts': config.get('restartAttempts', 3),
            'running': False,
        }
    payload['restartsUsed'] = crash_supervisor.used(server_id)
    payload['crashWindowSeconds'] = CRASH_WINDOW_SECONDS
    return api_success(payload)


# ==================== Server Templates (issue #40) ====================

def _template_or_404(template_id):
    """Fetch a template the caller may at least see, or an error response.

    Returns (template, error_response, is_admin). Exactly one of template and
    error_response is None.
    """
    user_id, user = get_current_user()
    is_admin = group_manager.is_admin_group(user.get('groupId'))
    template = template_manager.get(template_id)
    if not template:
        return None, api_error('Template not found', 404), is_admin
    if not (is_admin or template['shared'] or template['owner'] == user_id):
        # Same response as a genuine miss: whether a private template exists is
        # itself information the caller is not entitled to.
        return None, api_error('Template not found', 404), is_admin
    return template, None, is_admin


@app.route('/api/templates', methods=['GET'])
@login_required
def list_templates():
    """List the templates this user may deploy: their own plus shared ones."""
    user_id, user = get_current_user()
    is_admin = group_manager.is_admin_group(user.get('groupId'))
    templates = template_manager.list_visible(user_id, is_admin)
    for template in templates:
        template['canManage'] = template_manager.can_manage(template, user_id, is_admin)
    return api_success({'templates': templates})


@app.route('/api/templates', methods=['POST'])
@permission_required('servers.create')
def create_template():
    """Create a template, either from scratch or by capturing an existing server.

    Pass 'fromServerId' to snapshot a server's configuration and
    server.properties; otherwise the body is taken as the template itself.
    Capturing requires access to that server, checked here rather than by a
    decorator because the server id arrives in the body, not the path.
    """
    user_id, user = get_current_user()
    data = request.get_json() or {}

    source_id = data.get('fromServerId')
    if source_id:
        if not can_access_server(source_id):
            return api_error('You do not have access to that server', 403)
        template = template_manager.create_from_server(source_id, data, user_id)
        if not template:
            return api_error('Server not found', 404)
    else:
        template = template_manager.create(data, user_id)

    template['canManage'] = True
    return api_success({'template': template}, status=201)


@app.route('/api/templates/<template_id>', methods=['GET'])
@login_required
def get_template(template_id):
    """Return one template."""
    template, error, is_admin = _template_or_404(template_id)
    if error:
        return error
    user_id, _user = get_current_user()
    template['canManage'] = template_manager.can_manage(template, user_id, is_admin)
    return api_success({'template': template})


@app.route('/api/templates/<template_id>', methods=['PUT'])
@login_required
def update_template(template_id):
    """Update a template. Owner or admin only."""
    template, error, is_admin = _template_or_404(template_id)
    if error:
        return error
    user_id, _user = get_current_user()
    if not template_manager.can_manage(template, user_id, is_admin):
        return api_error('You can only edit your own templates', 403)

    data = request.get_json() or {}
    data.pop('id', None)
    data.pop('owner', None)
    data.pop('useCount', None)
    updated = template_manager.update(template_id, data)
    updated['canManage'] = True
    return api_success({'template': updated})


@app.route('/api/templates/<template_id>', methods=['DELETE'])
@login_required
def delete_template(template_id):
    """Delete a template. Owner or admin only; deployed servers are unaffected."""
    template, error, is_admin = _template_or_404(template_id)
    if error:
        return error
    user_id, _user = get_current_user()
    if not template_manager.can_manage(template, user_id, is_admin):
        return api_error('You can only delete your own templates', 403)
    template_manager.delete(template_id)
    return api_success({'deleted': template_id})


@app.route('/api/templates/<template_id>/export', methods=['GET'])
@login_required
def export_template(template_id):
    """Download a template as a portable JSON file — the share format.

    Stripped of ids, owner and usage counts, so importing it anywhere (including
    back into this panel) creates a clean new template rather than colliding
    with the original.
    """
    template, error, _is_admin = _template_or_404(template_id)
    if error:
        return error
    payload = template_manager.to_export(template)
    safe_name = re.sub(r'[^A-Za-z0-9._-]+', '-', template['name']).strip('-') or 'template'
    response = make_response(json.dumps(payload, indent=2))
    response.headers['Content-Type'] = 'application/json'
    response.headers['Content-Disposition'] = (
        f'attachment; filename="mserver-template-{safe_name}.json"')
    return response


@app.route('/api/templates/import', methods=['POST'])
@permission_required('servers.create')
def import_template():
    """Import a template from an exported JSON payload.

    Accepts the JSON body directly or an uploaded file field named 'file'. The
    payload is run through the same sanitiser as any other template write, so a
    hand-edited or hostile file cannot introduce fields the deploy path would
    trip over — an import is untrusted input, not a trusted restore.
    """
    user_id, _user = get_current_user()

    payload = None
    upload = request.files.get('file')
    if upload is not None:
        try:
            payload = json.loads(upload.read().decode('utf-8', errors='replace'))
        except (ValueError, UnicodeDecodeError):
            return api_error('That file is not valid JSON', 400)
    else:
        payload = request.get_json(silent=True)

    if not isinstance(payload, dict):
        return api_error('No template payload provided', 400)
    if not payload.get('name'):
        return api_error('The template payload has no name', 400)

    payload = dict(payload)
    payload.pop('id', None)
    payload.pop('owner', None)
    payload['shared'] = bool(payload.get('shared'))
    template = template_manager.create(payload, user_id)
    template['canManage'] = True
    return api_success({'template': template}, status=201)


@app.route('/api/templates/<template_id>/deploy', methods=['POST'])
@permission_required('servers.create')
def deploy_template(template_id):
    """Create a new server from a template.

    Runs the template's settings through _provision_server(), the same helper
    POST /api/servers uses, so a deployed server is subject to the identical
    approval policy, port-conflict check, JAR copy and EULA stub. Bedrock
    templates can only get as far as the server row — the Bedrock Dedicated
    Server archive is fetched by the separate /setup-bedrock call — so the
    response flags that with 'needsBedrockSetup'.
    """
    template, error, _is_admin = _template_or_404(template_id)
    if error:
        return error

    user_id, user = get_current_user()
    data = request.get_json() or {}
    name = str(data.get('name') or template['name']).strip()[:100]
    if not name:
        return api_error('A server name is required', 400)

    # A 'latest' template is resolved here, unless the caller pins the version
    # /prepare already resolved and downloaded — a release landing between the
    # two calls would otherwise deploy a version whose JAR was never fetched.
    # The pin is only honoured for 'latest' templates and only for a version
    # the engine actually lists, so it cannot be used to pick something else.
    is_bedrock = template['category'] == 'bedrock'
    tracks_latest = str(template['version'] or '').lower() == 'latest'
    version = None
    requested = str(data.get('version') or '').strip()
    if requested and tracks_latest and not is_bedrock:
        if requested not in _upstream_versions(template['serverType']):
            return api_error(f'Unknown version: {requested}', 400)
        version = requested
    else:
        version = _resolve_template_version(template['serverType'], template['version'])
        if tracks_latest and not version:
            return api_error('Could not look up the latest version — try again later', 502)

    payload = template_manager.deploy_payload(
        template, name, data.get('serverProperties'), version=version)
    if data.get('serverPort'):
        payload['serverProperties']['server-port'] = str(data['serverPort'])

    # Bedrock binds an IPv4 port and IPv4 + 1 for IPv6, and _provision_server
    # does not allocate one for it. Pick the first free pair so a one-click
    # deploy does not collide with an existing Bedrock server on 19132. Both
    # _provision_server and setup-bedrock re-check the port under the port
    # lock, so a concurrent deploy grabbing the same pair fails cleanly.
    bedrock_port = None
    if is_bedrock:
        bedrock_port = payload['serverProperties'].get('server-port')
        if not bedrock_port:
            used = server_manager.get_all_used_ports()
            bedrock_port = next((str(p) for p in range(19132, 65535)
                                 if str(p) not in used and str(p + 1) not in used), None)
            if bedrock_port is None:
                return api_error('No free port is available for this server', 400)
            payload['serverProperties']['server-port'] = bedrock_port

    response = _provision_server(payload, user_id, user)

    # _provision_server hands back whatever the create route would: a Response,
    # or a (Response, status) pair. Only count the deploy when a server actually
    # came out of it, so a rejected or approval-held request leaves the counter
    # alone.
    body = response[0] if isinstance(response, tuple) else response
    try:
        created = body.get_json() or {}
    except Exception:
        created = {}
    if created.get('serverId'):
        template_manager.record_use(template_id)
        created['templateId'] = template_id
        created['version'] = version
        created['needsBedrockSetup'] = is_bedrock
        if is_bedrock:
            # setup-bedrock writes server.properties after extraction, so the
            # client forwards these to it.
            created['bedrockPort'] = bedrock_port
            created['bedrockProperties'] = payload['serverProperties']
        return jsonify(created)
    return response


@app.route('/api/templates/<template_id>/prepare', methods=['POST'])
@permission_required('servers.create')
def prepare_template(template_id):
    """Make sure a template's server JAR is in the bucket before deploying it.

    Resolves a 'latest' template to a concrete version and, if that JAR is not
    cached yet, starts downloading it — returning a progressId to poll at
    /api/jar-bucket/progress — so Quick Deploy never creates a server whose
    JAR copy then fails. Only ever fetches the template's own engine and
    version, which is why servers.create suffices here while the free-form
    /api/jar-bucket/download needs panel.jars.manage.

    Bedrock is always ready: setup-bedrock with source='auto' already uses a
    cached build or downloads one. A template with no engine or version (a
    capture of an imported server, say) is ready too — there is nothing to
    fetch, and deploy creates it without a JAR exactly as before.
    """
    template, error, _is_admin = _template_or_404(template_id)
    if error:
        return error

    server_type = template['serverType']
    if template['category'] == 'bedrock':
        return api_success(ready=True, version='latest')

    version = _resolve_template_version(server_type, template['version'])
    if not server_type or not version:
        if str(template['version'] or '').lower() == 'latest':
            return api_error('Could not look up the latest version — try again later', 502)
        return api_success(ready=True, version=version)

    if jar_manager.get_local_jar_info(server_type, version):
        return api_success(ready=True, version=version)

    progress_id = str(uuid.uuid4())
    jar_bucket.set_progress(progress_id, {
        'status': 'initializing',
        'message': 'Starting download...',
        'kind': 'download',
        'type': server_type,
        'version': version,
    })

    def do_download():
        result = jar_bucket.download_jar(server_type, version, progress_id)
        jar_bucket.update_progress(
            progress_id,
            status='complete' if result.get('success') else 'error',
            **result
        )

    threading.Thread(target=do_download, daemon=True).start()
    return api_success(ready=False, version=version, progressId=progress_id)



# ==================== Task Scheduler API ====================

TASK_ACTIONS = ('START', 'STOP', 'REBOOT', 'COMMAND')


def _validate_task(data, existing=None):
    """
    Check a task create/update body and return only the fields it carries.

    Args:
        data: The request's JSON body.
        existing: The stored task for a partial update, else None.

    Returns:
        A dict for TaskScheduler.create_task()/update_task(). Raises
        ValueError with a message for the user when a field is not usable.
    """
    if not isinstance(data, dict):
        raise ValueError('Expected a JSON object')
    fields = ('name', 'action', 'interval', 'command', 'runs', 'enabled',
              'deleteAfterExecution', 'deleteAfterRunsCount')
    task = {k: data[k] for k in fields if data.get(k) is not None}
    merged = {**(existing or {}), **task}

    if not str(merged.get('name') or '').strip():
        raise ValueError('Task name is required')
    if merged.get('action') not in TASK_ACTIONS:
        raise ValueError('Task action must be one of: ' + ', '.join(TASK_ACTIONS))
    if merged['action'] == 'COMMAND':
        command = merged.get('command')
        if not isinstance(command, str) or not command.strip():
            raise ValueError('Command is required for COMMAND action')
        if '\n' in command or '\r' in command:
            raise ValueError('A console command must be a single line')
    if 'interval' in task or existing is None:
        cron_trigger(task.setdefault('interval', '0 3 * * *'))
    if 'runs' in task:
        task['runs'] = _int_in_range(task['runs'], 0, 1_000_000, 'Run limit')
    return task


def _task_gate(server_id, task):
    """Policy check for a scheduled task. One that starts, stops or restarts
    the server falls under serverLifecycle, like the buttons that do so; a
    console command is as free as the console itself."""
    if task['action'] == 'COMMAND':
        return None
    return _policy_gate(server_id, 'serverLifecycle',
                        {'action': f'schedule {task["action"]}', 'taskName': task['name'],
                         'interval': task.get('interval', '')},
                        f'scheduled a {task["action"]} task on')


@app.route('/api/servers/<server_id>/tasks', methods=['GET'])
@server_access_required
def get_server_tasks(server_id):
    """Get all tasks for a server"""
    tasks = task_scheduler.get_tasks(server_id)
    return api_success({'tasks': tasks})

@app.route('/api/servers/<server_id>/tasks', methods=['POST'])
@server_access_required
def create_server_task(server_id):
    """Create a new task for a server"""
    data = request.get_json()

    # Validate server exists
    server_config = server_manager.get_server_config(server_id)
    if not server_config:
        return api_error('Server not found', 404)

    try:
        fields = _validate_task(data)
        held = _task_gate(server_id, fields)
        if held:
            return held
        task = task_scheduler.create_task(server_id, fields)
    except ValueError as e:
        return api_error(str(e), 400)

    return api_success({'task': task})

@app.route('/api/servers/<server_id>/tasks/<task_id>', methods=['GET'])
@server_access_required
def get_server_task(server_id, task_id):
    """Get a specific task"""
    task = task_scheduler.get_task(server_id, task_id)
    if task:
        return api_success({'task': task})
    return api_error('Task not found', 404)

@app.route('/api/servers/<server_id>/tasks/<task_id>', methods=['PUT'])
@server_access_required
def update_server_task(server_id, task_id):
    """Update an existing task"""
    data = request.get_json()
    existing = task_scheduler.get_task(server_id, task_id)
    if not existing:
        return api_error('Task not found', 404)

    try:
        fields = _validate_task(data, existing)
        held = _task_gate(server_id, {**existing, **fields})
        if held:
            return held
        task = task_scheduler.update_task(server_id, task_id, fields)
    except ValueError as e:
        return api_error(str(e), 400)

    if task:
        return api_success({'task': task})
    return api_error('Task not found', 404)

@app.route('/api/servers/<server_id>/tasks/<task_id>', methods=['DELETE'])
@server_access_required
def delete_server_task(server_id, task_id):
    """Delete a task"""
    if task_scheduler.delete_task(server_id, task_id):
        return api_success()
    return api_error('Task not found', 404)


# ==================== Settings API ====================

@app.route('/api/settings/branding', methods=['GET'])
@limiter.limit(POLLED_READ_LIMIT)
def get_branding():
    """Get branding settings (public)"""
    return api_success(settings_manager.get_branding())

@app.route('/api/settings/branding', methods=['PUT'])
@permission_required('panel.settings.manage')
def update_branding():
    """Update branding settings (admin only)"""
    site_title = request.form.get('siteTitle', '')
    footer_addition = request.form.get('footerAddition', '')
    base_url = request.form.get('baseUrl', '')
    game_hostname = request.form.get('gameHostname', '')
    favicon_file = request.files.get('favicon')

    branding_data = {
        'siteTitle': site_title,
        'footerAddition': footer_addition,
        'baseUrl': base_url,
        'gameHostname': game_hostname,
    }
    
    # Handle favicon file upload
    if favicon_file and favicon_file.filename != '':
        # Validate file type
        allowed_extensions = {'png', 'jpg', 'jpeg', 'gif', 'ico'}
        file_ext = favicon_file.filename.rsplit('.', 1)[1].lower() if '.' in favicon_file.filename else ''
        
        if file_ext not in allowed_extensions:
            return api_error('Invalid file type. Allowed: PNG, JPEG, GIF, ICO', 400)

        rejected = reject_if_not_image(favicon_file, file_ext)
        if rejected:
            return rejected

        # Create favicons directory if it doesn't exist
        favicons_dir = str(BASE_DIR / 'public' / 'favicons')
        os.makedirs(favicons_dir, exist_ok=True)
        
        # Generate a unique filename to prevent overwriting
        filename = f"{uuid.uuid4().hex}.{file_ext}"
        filepath = os.path.join(favicons_dir, filename)
        
        try:
            favicon_file.save(filepath)
            branding_data['siteIcon'] = filename
        except Exception as e:
            return api_error(f'Failed to save favicon: {str(e)}', 500)

    # Update branding
    try:
        branding = settings_manager.update_branding(branding_data)
        return api_success({'branding': branding})
    except Exception as e:
        return api_error(f'Failed to update branding: {str(e)}', 500)

@app.route('/api/settings/app', methods=['GET'])
@permission_required('panel.settings.view')
def get_app_settings():
    """Get app settings (admin only)"""
    return api_success(settings_manager.get_app_settings())

@app.route('/api/settings/app', methods=['PUT'])
@permission_required('panel.settings.manage')
def update_app_settings():
    """Update app settings (admin only)"""
    data = request.get_json()
    app_settings = settings_manager.update_app_settings(data)
    return api_success({'settings': app_settings})

@app.route('/api/settings/mfa', methods=['GET'])
@permission_required('panel.settings.view')
def get_mfa_settings():
    """Get MFA settings (admin only)"""
    settings = settings_manager.get_settings().get('mfa', {})
    return api_success(settings)

@app.route('/api/settings/mfa', methods=['PUT'])
@permission_required('panel.settings.manage')
def update_mfa_settings():
    """Update MFA settings (admin only)"""
    data = request.get_json()

    mfa_settings = {
        'requireMfaForAdmins': data.get('requireMfaForAdmins', False),
        'requireMfaForAllUsers': data.get('requireMfaForAllUsers', False)
    }

    settings_manager.update_mfa_settings(mfa_settings)
    return api_success({'settings': mfa_settings})

@app.route('/api/settings/smtp', methods=['GET'])
@permission_required('panel.settings.view')
def get_smtp_settings():
    """Get SMTP settings (admin only)"""
    return api_success(settings_manager.get_smtp_settings())

@app.route('/api/settings/smtp', methods=['PUT'])
@permission_required('panel.settings.manage')
def update_smtp_settings():
    """Update SMTP settings (admin only)"""
    data = request.get_json()
    smtp_settings = settings_manager.update_smtp_settings(data)
    return api_success({'settings': smtp_settings})

@app.route('/api/settings/smtp/test', methods=['POST'])
@permission_required('panel.settings.manage')
def test_smtp_settings():
    """Send a test email to verify SMTP configuration"""
    data = request.get_json()
    to_email = data.get('email')

    if not to_email:
        return api_error('Email address required', 400)

    success, message = email_service.send_test_email(to_email)

    if success:
        return api_success({'message': message})
    return api_error(message, 400)


# ==================== Webhook Settings API ====================

@app.route('/api/settings/webhook', methods=['GET'])
@permission_required('panel.settings.view')
def get_webhook_settings_api():
    """Get webhook settings (admin only; secret is masked)"""
    return api_success(settings_manager.get_webhook_settings())

@app.route('/api/settings/webhook', methods=['PUT'])
@permission_required('panel.settings.manage')
def update_webhook_settings_api():
    """Update webhook settings (admin only)"""
    data = request.get_json()
    url = data.get('url', '').strip()
    if url and not url.startswith(('http://', 'https://')):
        return api_error('Webhook URL must start with http:// or https://', 400)
    updated = settings_manager.update_webhook_settings(data)
    return api_success({'settings': updated})

@app.route('/api/settings/webhook/test', methods=['POST'])
@permission_required('panel.settings.manage')
def test_webhook_api():
    """Send a test webhook event"""
    success, message = webhook_service.dispatch('test', {
        'message': 'This is a test webhook from MServer'
    })
    if success:
        return api_success({'message': message})
    return api_error(message, 400)


# ==================== Email Templates API ====================

@app.route('/api/settings/email-templates', methods=['GET'])
@permission_required('panel.settings.view')
def get_email_templates_api():
    """Get all email templates (admin only)"""
    return api_success(settings_manager.get_email_templates())

@app.route('/api/settings/email-template/<name>', methods=['PUT'])
@permission_required('panel.settings.manage')
def update_email_template_api(name):
    """Override an email template (admin only)"""
    data = request.get_json()
    success, message = settings_manager.update_email_template(name, data)
    if success:
        return api_success()
    return api_error(message, 400)

@app.route('/api/settings/email-template/<name>/reset', methods=['POST'])
@permission_required('panel.settings.manage')
def reset_email_template_api(name):
    """Reset an email template to its built-in default (admin only)"""
    settings_manager.reset_email_template(name)
    return api_success()


# ==================== Network & Environment Settings API ====================

def _read_env_file():
    """Read the .env file and return a dict of key=value pairs."""
    env_path = BASE_DIR / '.env'
    data = {}
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            if '=' in line:
                k, v = line.split('=', 1)
                data[k.strip()] = v.strip()
    return data

def _write_env_value(key, value):
    """Update a single key in the .env file, preserving comments and order.
    If the key doesn't exist, append it."""
    # Guard against .env injection: a newline in the value (e.g. a crafted
    # corsOrigins/sessionCookieDomain) could otherwise smuggle extra env lines
    # such as FLASK_ENV or SECRET_KEY past the intended settings surface.
    if not re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', str(key)):
        raise ValueError(f'Invalid .env key: {key!r}')
    value = str(value).replace('\r', '').replace('\n', '')
    env_path = BASE_DIR / '.env'
    if not env_path.exists():
        env_path.write_text(f'{key}={value}\n')
        return
    lines = env_path.read_text().splitlines()
    found = False
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith('#') and '=' in stripped:
            k = stripped.split('=', 1)[0].strip()
            if k == key:
                new_lines.append(f'{key}={value}')
                found = True
                continue
        new_lines.append(line)
    if not found:
        new_lines.append(f'{key}={value}')
    env_path.write_text('\n'.join(new_lines) + '\n')

def _cookie_secure_mode(raw):
    """Normalize a SESSION_COOKIE_SECURE value to 'true', 'false' or 'auto'."""
    raw = (raw or '').strip().lower()
    if raw == 'auto':
        return 'auto'
    return 'true' if raw in ('1', 'true', 'yes', 'on') else 'false'

def _int_or(value, default):
    """value as an int, or default if it is blank or not a number."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default

@app.route('/api/settings/network', methods=['GET'])
@permission_required('panel.settings.view')
def get_network_settings():
    """Get network/environment settings (admin only)."""
    env = _read_env_file()
    return api_success({
        'corsOrigins':             env.get('CORS_ORIGINS', ''),
        'sessionCookieSecure':     _cookie_secure_mode(env.get('SESSION_COOKIE_SECURE', 'false')),
        'sessionCookieDomain':     env.get('SESSION_COOKIE_DOMAIN', ''),
        'permanentSessionLifetime': _int_or(env.get('PERMANENT_SESSION_LIFETIME'), 604800),
        'port':                    _int_or(env.get('PORT'), 3000),
    })

@app.route('/api/settings/network', methods=['PUT'])
@permission_required('panel.settings.manage')
def update_network_settings():
    """Update network/environment settings (admin only).
    Changes are written to .env. A service restart is required for most to take effect."""
    data = request.get_json() or {}
    updated_keys = []

    if 'corsOrigins' in data:
        raw = data['corsOrigins'].strip()
        if raw and raw != '*':
            # Auto-prepend https:// to bare domains
            parts = [p.strip() for p in raw.split(',') if p.strip()]
            fixed = []
            for p in parts:
                if not p.startswith(('http://', 'https://')):
                    p = f'https://{p}'
                fixed.append(p)
            raw = ','.join(fixed)
        _write_env_value('CORS_ORIGINS', raw)
        updated_keys.append('CORS_ORIGINS')

    if 'sessionCookieSecure' in data:
        raw = data['sessionCookieSecure']
        val = raw.strip().lower() if isinstance(raw, str) else ('true' if raw else 'false')
        if val not in ('true', 'false', 'auto'):
            return api_error("sessionCookieSecure must be 'true', 'false' or 'auto'")
        _write_env_value('SESSION_COOKIE_SECURE', val)
        updated_keys.append('SESSION_COOKIE_SECURE')

    if 'sessionCookieDomain' in data:
        _write_env_value('SESSION_COOKIE_DOMAIN', data['sessionCookieDomain'].strip())
        updated_keys.append('SESSION_COOKIE_DOMAIN')

    if 'permanentSessionLifetime' in data:
        try:
            lifetime = int(data['permanentSessionLifetime'])
        except (TypeError, ValueError):
            return api_error('permanentSessionLifetime must be an integer number of seconds', 400)
        lifetime = _clamp_session_lifetime(lifetime)
        _write_env_value('PERMANENT_SESSION_LIFETIME', str(lifetime))
        updated_keys.append('PERMANENT_SESSION_LIFETIME')

    return api_success({
        'updated': updated_keys,
        'message': 'Settings saved. Restart the service for changes to take effect.'
    })


# ==================== User Notification Preferences API ====================

@app.route('/api/auth/profile/notifications', methods=['GET'])
@login_required
def get_notification_prefs_api():
    """Get current user's notification preferences"""
    user_id = session['user_id']
    prefs = user_manager.get_notification_prefs(user_id)
    if prefs is None:
        return api_error('User not found', 404)
    return api_success(prefs)

@app.route('/api/auth/profile/notifications', methods=['PUT'])
@login_required
def update_notification_prefs_api():
    """Update current user's notification preferences"""
    data = request.get_json()
    user_id = session['user_id']
    success = user_manager.update_notification_prefs(user_id, data)
    if success:
        return api_success()
    return api_error('User not found', 404)


@app.route('/api/settings/external-backup', methods=['GET'])
@permission_required('panel.settings.view')
def get_external_backup_settings_api():
    """Get external backup storage settings (admin only)"""
    return api_success(settings_manager.get_external_backup_settings())


@app.route('/api/settings/external-backup', methods=['PUT'])
@permission_required('panel.settings.manage')
def update_external_backup_settings_api():
    """Update external backup storage settings (admin only)"""
    data = request.get_json()
    updated = settings_manager.update_external_backup_settings(data)
    return api_success({'settings': updated})


@app.route('/api/settings/external-backup/test', methods=['POST'])
@permission_required('panel.settings.manage')
def test_external_backup_settings():
    """Test external backup storage connectivity by uploading a tiny probe file"""
    import tempfile

    ext = settings_manager.get_external_backup_settings_full()
    if not ext.get('enabled', False):
        return api_error('External backup is not enabled', 400)

    try:
        with tempfile.NamedTemporaryFile(suffix='.zip', delete=False) as tmp:
            tmp_path = Path(tmp.name)
            with zipfile.ZipFile(tmp_path, 'w') as zf:
                zf.writestr('test.txt', 'MServer external backup test')

        ok, msg = upload_backup_to_external(tmp_path, '_test', 'connectivity-test.zip')
        tmp_path.unlink(missing_ok=True)
        # Remove sidecar (no checksum for test file)
        sidecar = tmp_path.with_suffix('.sha256')
        if sidecar.exists():
            sidecar.unlink()

        if ok:
            return api_success({'message': msg})
        return api_error(msg, 400)
    except Exception as e:
        return api_error(str(e), 500)


# ==================== Server Backup/Restore (All Servers) ====================

@app.route('/api/tools/servers/backup-all', methods=['POST'])
@permission_required('panel.panel.backup')
def backup_all_servers():
    """Create a ZIP archive of all server directories and stream it for download.
    Running servers are NOT stopped; their files are snapshotted live.
    The archive preserves the directory structure: servers/<server_id>/...
    """
    import tempfile
    try:
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        archive_name = f'mserver_backup_all_{timestamp}.zip'

        # Build the archive on disk under UPLOADS_DIR (not /tmp, which may be
        # RAM-backed tmpfs) so multi-GB installs don't get buffered in memory.
        tmp = tempfile.NamedTemporaryFile(suffix='.zip', dir=UPLOADS_DIR, delete=False)
        tmp_path = Path(tmp.name)
        tmp.close()
        try:
            with zipfile.ZipFile(tmp_path, 'w', compression=zipfile.ZIP_DEFLATED,
                                 strict_timestamps=False) as zf:
                if SERVERS_DIR.exists():
                    for server_dir in sorted(SERVERS_DIR.iterdir()):
                        if not server_dir.is_dir():
                            continue
                        for file_path in server_dir.rglob('*'):
                            if file_path.is_file():
                                # Store as servers/<server_id>/... so it restores cleanly
                                arcname = file_path.relative_to(SERVERS_DIR.parent)
                                try:
                                    zf.write(file_path, arcname)
                                except (PermissionError, OSError):
                                    pass  # Skip locked / unreadable files

            response = send_file(tmp_path, as_attachment=True,
                                 download_name=archive_name, mimetype='application/zip')
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        # send_file already holds the file open; unlinking now still lets the
        # download stream to completion (Linux) and guarantees cleanup.
        tmp_path.unlink(missing_ok=True)
        return response

    except Exception as e:
        return api_error(str(e), 500)


@app.route('/api/tools/servers/restore-all', methods=['POST'])
@permission_required('panel.panel.backup')
def restore_all_servers():
    """Restore servers from an uploaded backup ZIP.
    Expects a multipart/form-data POST with a 'backup' file field.
    Query param ?mode=merge (default) keeps existing servers not in the archive.
    Query param ?mode=replace stops and removes ALL existing server data first.
    Running servers inside the archive are stopped before their data is replaced.
    """
    if 'backup' not in request.files:
        return api_error('No backup file provided', 400)

    backup_file = request.files['backup']
    if not backup_file.filename:
        return api_error('Empty filename', 400)

    filename = secure_filename(backup_file.filename)
    if not filename.lower().endswith('.zip'):
        return api_error('Only ZIP archives are supported', 400)

    mode = request.args.get('mode', 'merge')
    if mode not in ('merge', 'replace'):
        return api_error('Invalid mode; use "merge" or "replace"', 400)

    import tempfile
    tmp_path = None
    try:
        # Stream the upload to disk instead of read()-ing it into RAM —
        # MAX_CONTENT_LENGTH allows archives far larger than available memory.
        tmp = tempfile.NamedTemporaryFile(suffix='.zip', dir=UPLOADS_DIR, delete=False)
        tmp_path = Path(tmp.name)
        tmp.close()
        backup_file.save(tmp_path)

        if not zipfile.is_zipfile(tmp_path):
            return api_error('Uploaded file is not a valid ZIP archive', 400)

        restored = []
        skipped = []

        with zipfile.ZipFile(tmp_path, 'r') as zf:
            # Collect server IDs inside the archive (top-level dirs under servers/)
            server_ids_in_archive = set()
            for name in zf.namelist():
                parts = Path(name).parts
                # Expected layout: servers/<server_id>/...
                # The id is later used in shutil.rmtree(SERVERS_DIR / sid), so
                # '..' or any other path-like segment must never be accepted.
                if (len(parts) >= 2 and parts[0] == 'servers'
                        and re.fullmatch(r'[A-Za-z0-9_-]+', parts[1])):
                    server_ids_in_archive.add(parts[1])

            if not server_ids_in_archive:
                return api_error('No server directories found in archive (expected servers/<id>/...)', 400)

            # Everything that can be checked is checked before the first server
            # is touched: past this point the old files are gone.
            bad_member = zf.testzip()
            if bad_member:
                return api_error(f'The archive is damaged at {bad_member}. Nothing was changed.', 400)
            needed = sum(info.file_size for info in zf.infolist())
            SERVERS_DIR.mkdir(parents=True, exist_ok=True)
            free = shutil.disk_usage(SERVERS_DIR).free
            if needed > free:
                return api_error(
                    f'Not enough disk space: the archive needs {needed / 1024**3:.1f} GB, '
                    f'{free / 1024**3:.1f} GB is free. Nothing was changed.', 400)

            affected = set(server_ids_in_archive)
            if mode == 'replace':
                affected.update(server_manager.get_all_server_ids())
            with ExitStack() as held:
                # Take every server before stopping any, so that one busy
                # server refuses the restore instead of interrupting it.
                for sid in sorted(affected):
                    lock = job_manager.server_lock(sid)
                    if not lock.acquire(blocking=False):
                        raise ServerBusy(f'Another task is working on server {sid}. '
                                         'Try again when it has finished.')
                    held.callback(lock.release)
                    held.enter_context(server_manager.maintenance(sid, 'a restore of all servers'))
                for sid in sorted(affected):
                    server_manager.stop_and_wait(sid)

                if mode == 'replace':
                    # Emptied rather than removed: it can be a mount point.
                    for entry in SERVERS_DIR.iterdir():
                        if entry.is_dir() and not entry.is_symlink():
                            shutil.rmtree(entry)
                        else:
                            entry.unlink()
                    # Their directories are gone, so servers that are not coming
                    # back from the archive must lose their rows too; left behind
                    # they would be listed with nothing on disk behind them.
                    for sid in server_manager.get_all_server_ids():
                        if sid not in server_ids_in_archive:
                            server_manager.delete_server(sid)
                else:
                    for sid in server_ids_in_archive:
                        target = SERVERS_DIR / sid
                        if target.exists():
                            shutil.rmtree(target)

                # Extract (only members under a validated server id)
                for info in zf.infolist():
                    name = info.filename
                    parts = Path(name).parts
                    if (len(parts) >= 2 and parts[0] == 'servers'
                            and parts[1] in server_ids_in_archive):
                        # Security: prevent path traversal. A real containment
                        # check — the string-prefix test this replaced also passed
                        # siblings such as "<SERVERS_DIR>-old".
                        relative = Path(*parts[1:])
                        if not is_safe_path(SERVERS_DIR, relative):
                            skipped.append(name)
                            continue
                        dest = SERVERS_DIR / relative

                        dest.parent.mkdir(parents=True, exist_ok=True)
                        if info.is_dir():
                            dest.mkdir(exist_ok=True)
                        else:
                            with zf.open(info) as src, open(dest, 'wb') as dst:
                                shutil.copyfileobj(src, dst)
                            # Bedrock's launcher and binary need their execute bit.
                            if (info.external_attr >> 16) & 0o100:
                                dest.chmod(dest.stat().st_mode | 0o111)
                            restored.append(name)

        # The archive carries directories only. Without a servers row a
        # restored server is on disk but absent from the server list.
        user_id, _ = get_current_user()
        registered = [sid for sid in sorted(server_ids_in_archive)
                      if server_manager.register_restored_server(sid, owner=user_id)]

        return jsonify({
            'success': True,
            'mode': mode,
            'serversRestored': list(server_ids_in_archive),
            'serversRegistered': registered,
            'filesRestored': len(restored),
            'filesSkipped': len(skipped)
        })

    except ServerBusy:
        raise
    except zipfile.BadZipFile:
        return api_error('Corrupt or invalid ZIP archive', 400)
    except Exception as e:
        return api_error(str(e), 500)
    finally:
        if tmp_path:
            tmp_path.unlink(missing_ok=True)


# ==================== System Stats API ====================

@app.route('/api/stats/current', methods=['GET'])
@permission_required('panel.stats.view')
def get_current_stats():
    """Get current system stats"""
    return api_success(stats_manager.get_current_stats())

@app.route('/api/stats/history', methods=['GET'])
@permission_required('panel.stats.view')
def get_stats_history():
    """Get stats history"""
    hours = request.args.get('hours', 24, type=int)
    # Limit to 7 days max
    hours = min(hours, 24 * 7)
    history = stats_manager.get_history(hours)
    return api_success({'history': history})


# ==================== System Info API ====================

@app.route('/api/system/version', methods=['GET'])
@login_required
def api_get_current_version():
    """Get current version from version file"""
    try:
        # Get current version (from file or fallback to git)
        version, source = get_current_version()

        # Get commit date
        commit_date = "unknown"
        try:
            result = subprocess.run(
                ['git', 'log', '-1', '--format=%ai'],
                cwd=BASE_DIR,
                capture_output=True,
                text=True,
                timeout=5
            )
            commit_date = result.stdout.strip() if result.returncode == 0 else "unknown"
        except:
            pass

        return api_success({
            'version': version,
            'versionSource': source,
            'commitDate': commit_date,
            'installedAt': str(BASE_DIR)
        })
    except Exception as e:
        print(f"[API] Error getting version: {e}")
        return api_error(str(e), 500)


# ==================== Host / OS / App Update API ====================
# The panel runs unprivileged (www-data). Host-layer actions are delegated to the
# root-owned helper /usr/local/sbin/mserver-hostctl, which is the ONLY command the
# scoped sudoers rule permits www-data to run as root. Every mutating action needs
# the operator's root password per request (piped to `sudo -S`, never stored); the
# read-only package check is allowed without one.
#
# Long-running actions (OS updates, MServer self-update, rollback, reboot) are not
# run under this process: `mserver-hostctl start` launches them as their own
# transient systemd unit, so a service restart mid-run (an apt hook, or the app
# update restarting mserver itself) cannot kill dpkg half-way. The helper writes
# the job's output to HOSTCTL_LOG_DIR/<id>.log (group-readable by www-data) and
# its exit code to <id>.rc; the UI polls /api/system/host-job/<id>.

HOSTCTL_PATH = '/usr/local/sbin/mserver-hostctl'
HOSTCTL_LOG_DIR = Path('/var/log/mserver-hostctl')
HOSTCTL_JOB_ID_RE = re.compile(r'^[0-9]{14}-[0-9]{1,5}$')
RELEASE_TAG_RE = re.compile(r'^v\d+\.\d+\.\d+$')
# Must match RELEASE_REPO in mserver-hostctl, which is what actually downloads.
UPDATE_RELEASE_REPO = 'TwiStarSystems/MServer'
# Routes that take the root password: a stolen admin session must not be able to
# brute-force it at the default per-route budget.
HOSTCTL_AUTH_LIMIT = '10 per 15 minutes'
HOST_JOB_LOG_CHUNK = 512 * 1024

HOST_JOB_ACTIONS = {
    'os-check': 'OS update check',
    'os-update-security': 'Security update',
    'os-update-full': 'Full OS update',
    'app-update': 'MServer update',
    'app-rollback': 'MServer rollback',
    'reboot': 'Host reboot',
}
# The only action the sudoers rule allows without a password.
HOST_JOB_PASSWORDLESS = {'os-check'}

_release_cache = {'at': 0.0, 'data': None}
_release_cache_lock = threading.Lock()
RELEASE_CACHE_SECONDS = 600


def _hostctl_auth_failed(output):
    """Did sudo reject the supplied password (vs. the command failing)? Matches
    sudo's own wording only — not a bare 'sorry', which apt output can contain."""
    o = (output or '').lower()
    return ('sorry, try again' in o or 'incorrect password' in o
            or 'a password is required' in o or 'authentication failure' in o)


def _run_hostctl_sudo(args, password, timeout):
    """Run `mserver-hostctl <args>` as root via sudo. With a password: `sudo -S -k`
    (fed on stdin; -k forces re-auth every call, no cached credentials). Without:
    `sudo -n`, which succeeds only for the sudoers NOPASSWD entries. Returns
    (returncode, combined_output). The password is never logged or returned."""
    if password:
        argv = ['sudo', '-S', '-k', '-p', '', HOSTCTL_PATH, *args]
        stdin = password + '\n'
    else:
        argv = ['sudo', '-n', HOSTCTL_PATH, *args]
        stdin = ''
    proc = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout)
    return proc.returncode, ((proc.stdout or '') + (proc.stderr or ''))


def _hostctl_status():
    """Parse `mserver-hostctl status --kv` (unprivileged) into a dict."""
    result = subprocess.run([HOSTCTL_PATH, 'status', '--kv'],
                            capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or '').strip() or 'host status failed')
    data = {}
    for line in result.stdout.splitlines():
        if '=' in line:
            k, v = line.split('=', 1)
            data[k.strip()] = v.strip()
    return data


def _version_tuple(v):
    """'v4.1.0' / '4.1.0' → (4, 1, 0); None when it isn't X.Y.Z."""
    m = re.match(r'^v?(\d+)\.(\d+)\.(\d+)$', (v or '').strip())
    return tuple(int(x) for x in m.groups()) if m else None


def _read_host_job_meta(job_id):
    meta = {}
    try:
        for line in (HOSTCTL_LOG_DIR / f'{job_id}.meta').read_text().splitlines():
            if '=' in line:
                k, v = line.split('=', 1)
                meta[k] = v
    except FileNotFoundError:
        return None
    return meta


def _latest_host_job_id():
    try:
        ids = [p.stem for p in HOSTCTL_LOG_DIR.glob('*.meta') if HOSTCTL_JOB_ID_RE.match(p.stem)]
    except OSError:
        return None
    # Ids start with a YYYYmmddHHMMSS timestamp, so they sort chronologically.
    return max(ids) if ids else None


def _host_job_unit_active(job_id):
    try:
        r = subprocess.run(['systemctl', 'is-active', f'mserver-hostjob-{job_id}.service'],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() in ('active', 'activating')
    except Exception:
        return False


@app.route('/api/system/os-status', methods=['GET'])
@admin_required
def api_system_os_status():
    """Read-only host/update status (pending package counts, reboot flag, kernel,
    Java, app version, running/last host job, available rollback). Runs the
    helper unprivileged — no password required."""
    try:
        data = _hostctl_status()
    except FileNotFoundError:
        return api_error('host-control helper not installed', 503, detail=HOSTCTL_PATH)
    except subprocess.TimeoutExpired:
        return api_error('host status timed out', 504)
    except Exception as e:
        return api_error('host status failed', 500, detail=str(e))

    def _int(key):
        try:
            return int(data.get(key, '0'))
        except ValueError:
            return 0

    return api_success({
        'version': data.get('version', 'unknown'),
        'pending': _int('pending'),
        'securityPending': _int('security_pending'),
        'rebootRequired': data.get('reboot_required') == '1',
        'kernel': data.get('kernel', ''),
        'java': data.get('java', ''),
        'activeJob': data.get('active_job') or None,
        'lastJob': _latest_host_job_id(),
        'rollbackVersion': data.get('rollback_version') or None,
    })


@app.route('/api/system/host-job', methods=['POST'])
@admin_required
@limiter.limit(HOSTCTL_AUTH_LIMIT)
def api_system_host_job_start():
    """Start a detached host job. Body: {action, password, tag?}. `action` is one
    of HOST_JOB_ACTIONS; `tag` (vX.Y.Z) is required for app-update. Returns 202
    {started, jobId}; poll GET /api/system/host-job/<jobId> for output."""
    data = request.get_json(silent=True) or {}
    action = data.get('action', '')
    password = data.get('password', '') or ''
    tag = (data.get('tag') or '').strip()
    if action not in HOST_JOB_ACTIONS:
        return api_error('Unknown action', 400)
    if action == 'app-update':
        if not RELEASE_TAG_RE.match(tag):
            return api_error('A release tag like v4.2.0 is required', 400)
    else:
        tag = ''
    if not password and action not in HOST_JOB_PASSWORDLESS:
        return api_error('Root password is required', 400)

    user_id, user = get_current_user()
    username = (user or {}).get('username', user_id)
    label = HOST_JOB_ACTIONS[action] + (f' {tag}' if tag else '')
    args = ['start', action] + ([tag] if tag else [])
    try:
        rc, output = _run_hostctl_sudo(args, password, 60)
    except subprocess.TimeoutExpired:
        return api_error('starting the job timed out', 504)
    except FileNotFoundError:
        return api_error('sudo or host-control helper not found', 503)
    except Exception as e:
        return api_error(str(e), 500)
    finally:
        # Best-effort: drop our reference to the password (Python strings are
        # immutable, so this cannot truly wipe it from memory).
        password = None
        data = None

    m = re.search(r'^job=(\S+)$', output, re.M)
    job_id = m.group(1) if m and HOSTCTL_JOB_ID_RE.match(m.group(1)) else None

    if rc != 0:
        if not password and _hostctl_auth_failed(output):
            # Passwordless check refused: the sudoers rule predates it.
            return api_error('Enter the root password — this host\'s sudoers rule does not yet '
                             'allow password-less checks (run `sudo mserver-hostctl setup`).', 403)
        if _hostctl_auth_failed(output):
            print(f"[HostCtl] {label}: root password rejected (requested by {username})")
            notification_manager.notify_admins(
                'host_job', 'Host action refused',
                f'{username} tried to run "{label}" with a wrong root password.')
            return api_error('Authentication failed — check the root password. '
                             '(Requires the root account to have a password set.)', 403)
        if rc == 2 and job_id:
            return api_error('Another host job is already running', 409, jobId=job_id)
        return api_error('Could not start the job', 500, output=output.strip())
    if not job_id:
        return api_error('Helper did not return a job id', 500, output=output.strip())

    print(f"[HostCtl] {label} started as job {job_id} by {username}")
    notification_manager.notify_admins(
        'host_job', f'{label} started', f'Started by {username} (job {job_id}).')
    return api_success(status=202, started=True, jobId=job_id, action=action)


@app.route('/api/system/host-job/<job_id>', methods=['GET'])
@admin_required
@limiter.limit(POLLED_READ_LIMIT)
def api_system_host_job_status(job_id):
    """Job state + output. ?offset=<bytes> returns only output after that point;
    the response's `offset` is the value to pass next time. state is 'running',
    'succeeded', 'failed', or 'interrupted' (no exit code and no live unit —
    e.g. the host rebooted mid-job)."""
    if not HOSTCTL_JOB_ID_RE.match(job_id):
        return api_error('Invalid job id', 400)
    try:
        offset = max(0, int(request.args.get('offset', 0)))
    except ValueError:
        offset = 0
    try:
        meta = _read_host_job_meta(job_id)
        if meta is None:
            return api_error('Job not found', 404)
        rc_path = HOSTCTL_LOG_DIR / f'{job_id}.rc'
        returncode = None
        if rc_path.exists():
            try:
                returncode = int(rc_path.read_text().strip() or '1')
            except ValueError:
                returncode = 1
        with open(HOSTCTL_LOG_DIR / f'{job_id}.log', 'rb') as f:
            f.seek(offset)
            chunk = f.read(HOST_JOB_LOG_CHUNK)
    except PermissionError:
        return api_error(f'The panel user cannot read {HOSTCTL_LOG_DIR} — re-run '
                         f'`sudo mserver-hostctl setup`', 503)
    except FileNotFoundError:
        return api_error('Job log not found', 404)

    if returncode is None:
        state = 'running' if _host_job_unit_active(job_id) else 'interrupted'
    else:
        state = 'succeeded' if returncode == 0 else 'failed'
    # While the job is still writing, hand back only whole lines, so a multi-byte
    # character is never split across two polls.
    if state == 'running' and chunk and not chunk.endswith(b'\n'):
        cut = chunk.rfind(b'\n')
        chunk = chunk[:cut + 1] if cut >= 0 else b''

    return api_success(
        jobId=job_id,
        action=meta.get('action', ''),
        arg=meta.get('arg', ''),
        started=int(meta['started']) if meta.get('started', '').isdigit() else None,
        state=state,
        returncode=returncode,
        log=chunk.decode('utf-8', errors='replace'),
        offset=offset + len(chunk),
    )


@app.route('/api/system/app-update/check', methods=['GET'])
@admin_required
def api_system_app_update_check():
    """Compare the installed version with the latest GitHub release. Cached for
    RELEASE_CACHE_SECONDS (?refresh=1 bypasses) to stay well inside GitHub's
    unauthenticated 60 requests/hour."""
    current, _ = get_current_version()
    force = request.args.get('refresh') == '1'
    with _release_cache_lock:
        cached = _release_cache['data']
        fresh = cached is not None and time.time() - _release_cache['at'] < RELEASE_CACHE_SECONDS
    if force or not fresh:
        try:
            r = requests.get(
                f'https://api.github.com/repos/{UPDATE_RELEASE_REPO}/releases/latest',
                headers={'Accept': 'application/vnd.github+json',
                         'User-Agent': 'MServer-update-check'},
                timeout=10)
        except requests.RequestException as e:
            return api_error(f'Could not reach GitHub: {e}', 502)
        if r.status_code != 200:
            return api_error(f'GitHub returned HTTP {r.status_code}', 502)
        rel = r.json()
        tag = rel.get('tag_name') or ''
        asset_names = {a.get('name') for a in rel.get('assets') or []}
        cached = {
            'latest': tag,
            'name': rel.get('name') or tag,
            'url': rel.get('html_url') or '',
            'publishedAt': rel.get('published_at') or '',
            'notes': (rel.get('body') or '')[:20000],
            # Releases from before the archive was published can't be installed
            # from the panel — only via install.sh.
            'installable': bool(RELEASE_TAG_RE.match(tag))
                and f'mserver-{tag}.tar.gz' in asset_names and 'SHA256SUMS' in asset_names,
        }
        with _release_cache_lock:
            _release_cache['data'] = cached
            _release_cache['at'] = time.time()

    cur_t, new_t = _version_tuple(current), _version_tuple(cached['latest'])
    return api_success(
        current=current,
        updateAvailable=bool(cur_t and new_t and new_t > cur_t),
        **cached,
    )


@app.route('/api/system/service-restart', methods=['POST'])
@admin_required
@limiter.limit(HOSTCTL_AUTH_LIMIT)
def api_system_service_restart():
    """Restart the mserver service. Body: {password}. The restart is detached, so
    this response returns before the service is bounced; the UI then polls to
    confirm the panel came back."""
    data = request.get_json(silent=True) or {}
    password = data.get('password', '')
    if not password:
        return api_error('Root password is required', 400)
    user_id, user = get_current_user()
    username = (user or {}).get('username', user_id)
    try:
        rc, output = _run_hostctl_sudo(['restart'], password, 30)
    except subprocess.TimeoutExpired:
        return api_error('operation timed out', 504, ok=False)
    except FileNotFoundError:
        return api_error('sudo or host-control helper not found', 503, ok=False)
    except Exception as e:
        return api_error(str(e), 500, ok=False)
    finally:
        password = None
        data = None

    if rc != 0 and _hostctl_auth_failed(output):
        print(f"[HostCtl] service restart: root password rejected (requested by {username})")
        notification_manager.notify_admins(
            'host_job', 'Host action refused',
            f'{username} tried to restart the panel service with a wrong root password.')
        return api_error('Authentication failed — check the root password.', 403, ok=False)
    if rc == 0:
        print(f"[HostCtl] service restart requested by {username}")
    resp = {'ok': rc == 0, 'success': rc == 0, 'output': output, 'returncode': rc}
    return jsonify(resp)


# ==================== JAR Bucket Manager ====================

SERVER_EXECUTABLES_DIR = BASE_DIR / 'serverexecutables'
JAR_CACHE_FILE = BASE_DIR / 'jar_cache.json'
JAR_CACHE_MAX_AGE_HOURS = 6  # Refresh cache every 6 hours
JAR_URL_CACHE_MAX_AGE_HOURS = 12  # How long to keep cached download URLs (hours)
JAR_BUCKET_LINKS_FILE = BASE_DIR / 'configs' / 'jar_bucket_links.json'  # Per-type upstream link overrides

class JarBucketManager:
    """
    Manager for downloading Minecraft server JAR files from various sources.
    Inspired by Crafty Controller's Big Bucket system.
    """

    # A filename the bucket can legitimately hold: the .jar/.zip artifact names
    # download_jar() writes and list_downloaded_jars() surfaces. Deliberately
    # excludes path separators and a leading dot, so it doubles as the traversal
    # guard for delete_jar().
    JAR_FILENAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._+-]*\.(jar|zip)$')

    # The file every Bedrock server archive must contain — what tells a real
    # Bedrock zip apart from any other zip an operator drops in the bucket.
    BEDROCK_ZIP_MEMBER = 'bedrock_server.exe' if os.name == 'nt' else 'bedrock_server'

    # Server type metadata with descriptions
    SERVER_TYPES = {
        'vanilla': {
            'name': 'Vanilla',
            'description': 'Official Minecraft Java Edition server',
            'category': 'java',
            'apiUrl': 'https://launchermeta.mojang.com/mc/game/version_manifest.json',
            'icon': '🎮'
        },
        'bedrock': {
            'name': 'Bedrock',
            'description': 'Official Minecraft Bedrock Edition server',
            'category': 'bedrock',
            'apiUrl': 'https://net-secondary.web.minecraft-services.net/api/v1.0/download/links',
            'icon': '🪨'
        },
        'paper': {
            'name': 'Paper',
            'description': 'High-performance Spigot fork with optimizations',
            'category': 'modded',
            'apiUrl': 'https://fill.papermc.io/v3/',
            'icon': '📄'
        },
        'purpur': {
            'name': 'Purpur',
            'description': 'Paper fork with extra features and configuration',
            'category': 'modded',
            'apiUrl': 'https://api.purpurmc.org/v2/purpur/',
            'icon': '💜'
        },
        'folia': {
            'name': 'Folia',
            'description': 'Paper fork for multi-threaded regions',
            'category': 'modded',
            'apiUrl': 'https://fill.papermc.io/v3/',
            'icon': '🌿'
        },
        'spigot': {
            'name': 'Spigot',
            'description': 'Modified Minecraft server with Bukkit plugin support',
            'category': 'modded',
            'apiUrl': 'https://hub.spigotmc.org/versions/',
            'icon': '🔧'
        },
        'fabric': {
            'name': 'Fabric',
            'description': 'Lightweight mod loader for Minecraft',
            'category': 'modded',
            'apiUrl': 'https://meta.fabricmc.net/v2/versions/',
            'icon': '🧵'
        },
        'forge': {
            'name': 'Forge',
            'description': 'Popular mod loader for Minecraft mods',
            'category': 'modded',
            'apiUrl': 'https://maven.minecraftforge.net/net/minecraftforge/forge/',

            'icon': '⚒️'
        },
        'neoforge': {
            'name': 'NeoForge',
            'description': 'Modern community-driven Forge fork',
            'category': 'modded',
            'apiUrl': 'https://maven.neoforged.net/releases/net/neoforged/neoforge/',
            'icon': '🔨'
        }
    }

    # Editable upstream link fields per server type. Operators can override any of
    # these via /api/jar-bucket/links (persisted to configs/jar_bucket_links.json);
    # unset overrides fall back to the defaults below. Fields with 'placeholders'
    # are str.format templates and must keep every listed placeholder.
    LINK_FIELDS = {
        'vanilla': {
            'apiUrl': {'label': 'Version manifest URL', 'default': SERVER_TYPES['vanilla']['apiUrl']},
        },
        'bedrock': {
            'apiUrl': {'label': 'Download links API URL', 'default': SERVER_TYPES['bedrock']['apiUrl']},
        },
        'paper': {
            'apiUrl': {'label': 'PaperMC API base URL', 'default': SERVER_TYPES['paper']['apiUrl']},
        },
        'purpur': {
            'apiUrl': {'label': 'Purpur API base URL', 'default': SERVER_TYPES['purpur']['apiUrl']},
        },
        'folia': {
            'apiUrl': {'label': 'PaperMC API base URL', 'default': SERVER_TYPES['folia']['apiUrl']},
        },
        'spigot': {
            'apiUrl': {'label': 'Version listing URL', 'default': SERVER_TYPES['spigot']['apiUrl']},
            'buildtoolsUrl': {
                'label': 'BuildTools JAR URL',
                'default': 'https://hub.spigotmc.org/jenkins/job/BuildTools/lastSuccessfulBuild/artifact/target/BuildTools.jar'
            },
        },
        'fabric': {
            'apiUrl': {'label': 'Fabric meta API base URL', 'default': SERVER_TYPES['fabric']['apiUrl']},
            'downloadTemplate': {
                'label': 'Server JAR URL template',
                'default': 'https://meta.fabricmc.net/v2/versions/loader/{game_version}/{loader_version}/{installer_version}/server/jar',
                'placeholders': ['game_version', 'loader_version', 'installer_version'],
            },
        },
        'forge': {
            'apiUrl': {'label': 'Maven base URL', 'default': SERVER_TYPES['forge']['apiUrl']},
            'metadataUrl': {
                'label': 'Maven metadata XML URL',
                'default': 'https://maven.minecraftforge.net/net/minecraftforge/forge/maven-metadata.xml'
            },
            'installerTemplate': {
                'label': 'Installer URL template',
                'default': 'https://maven.minecraftforge.net/net/minecraftforge/forge/{mc_version}-{forge_version}/forge-{mc_version}-{forge_version}-installer.jar',
                'placeholders': ['mc_version', 'forge_version'],
            },
        },
        'neoforge': {
            'apiUrl': {'label': 'Maven base URL', 'default': SERVER_TYPES['neoforge']['apiUrl']},
            'metadataUrl': {
                'label': 'Maven metadata XML URL',
                'default': 'https://maven.neoforged.net/releases/net/neoforged/neoforge/maven-metadata.xml'
            },
            'installerTemplate': {
                'label': 'Installer URL template',
                'default': 'https://maven.neoforged.net/releases/net/neoforged/neoforge/{neoforge_version}/neoforge-{neoforge_version}-installer.jar',
                'placeholders': ['neoforge_version'],
            },
        },
    }

    # How long a finished (complete/error) progress entry is retained before it
    # is pruned, so the dict cannot grow without bound across many downloads.
    PROGRESS_RETENTION_SECONDS = 3600  # 1 hour

    def __init__(self):
        """
        Load the JAR bucket's caches from disk.

        Reads the version/URL cache and any operator link overrides. The
        download-progress map starts empty — it is per-process, not persisted, so
        a restart during a download leaves the client polling an id that no
        longer exists.
        """
        self.cache = self._load_cache()
        # Held to change self.cache or write it out: requests, refreshes and
        # jar_download jobs do so from different threads. Never held during a fetch.
        self._cache_lock = threading.RLock()
        # Download/refresh progress, keyed by a unique progress id. Written from
        # multiple background threads and read by the progress routes, so ALL
        # access goes through the locked helpers below — never touch this dict
        # directly (see issue #10).
        self.download_progress = {}
        self._progress_lock = threading.RLock()
        self.link_overrides = self._load_link_overrides()

    # --- Thread-safe progress accessors -------------------------------------
    def set_progress(self, progress_id, data):
        """Replace the progress entry for progress_id (thread-safe)."""
        with self._progress_lock:
            entry = dict(data)
            entry['updated_at'] = time.time()
            self.download_progress[progress_id] = entry
            self._prune_progress_locked()

    def update_progress(self, progress_id, **changes):
        """Merge changes into an existing progress entry (thread-safe)."""
        with self._progress_lock:
            entry = dict(self.download_progress.get(progress_id, {}))
            entry.update(changes)
            entry['updated_at'] = time.time()
            self.download_progress[progress_id] = entry

    def get_progress(self, progress_id):
        """Return a copy of one progress entry, or None (thread-safe)."""
        with self._progress_lock:
            entry = self.download_progress.get(progress_id)
            return dict(entry) if entry is not None else None

    def _prune_progress_locked(self):
        """Drop finished entries older than the retention window. Caller holds the lock."""
        cutoff = time.time() - self.PROGRESS_RETENTION_SECONDS
        stale = [
            pid for pid, entry in self.download_progress.items()
            if entry.get('status') in ('complete', 'error')
            and entry.get('updated_at', 0) < cutoff
        ]
        for pid in stale:
            del self.download_progress[pid]

    def _load_cache(self):
        """Load cached version data from file"""
        default = {'lastUpdated': None, 'versions': {}}
        if JAR_CACHE_FILE.exists():
            try:
                with open(JAR_CACHE_FILE, 'r') as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    raise ValueError(f'expected a JSON object, got {type(data).__name__}')
                return data
            except Exception as e:
                # Malformed or wrong-shaped cache file (issue #12) — rebuild it on
                # disk immediately so a corrupt file doesn't keep tripping this on
                # every restart, rather than just falling back in memory.
                print(f"[JarBucket] Cache file corrupt, rebuilding: {e}")
                try:
                    with open(JAR_CACHE_FILE, 'w') as f:
                        json.dump(default, f, indent=2)
                except Exception as write_err:
                    print(f"[JarBucket] Failed to rebuild cache file: {write_err}")
        return default
    
    def _save_cache(self):
        """Save version data to cache file"""
        try:
            with self._cache_lock:
                with replacing_file(JAR_CACHE_FILE) as tmp:
                    Path(tmp).write_text(json.dumps(self.cache, indent=2), encoding='utf-8')
        except Exception as e:
            print(f"[JarBucket] Error saving cache: {e}")

    def _load_link_overrides(self):
        """Load per-type link overrides from configs/jar_bucket_links.json (unknown keys dropped)"""
        if not JAR_BUCKET_LINKS_FILE.exists():
            return {}
        try:
            with open(JAR_BUCKET_LINKS_FILE, 'r') as f:
                data = json.load(f)
            overrides = {}
            for server_type, fields in (data or {}).items():
                if server_type not in self.LINK_FIELDS or not isinstance(fields, dict):
                    continue
                for field, value in fields.items():
                    if field in self.LINK_FIELDS[server_type] and isinstance(value, str) and value.strip():
                        overrides.setdefault(server_type, {})[field] = value.strip()
            return overrides
        except Exception as e:
            print(f"[JarBucket] Error loading link overrides: {e}")
            return {}

    def get_link(self, server_type, field='apiUrl'):
        """Effective link for a type/field: operator override if set, else built-in default"""
        override = self.link_overrides.get(server_type, {}).get(field)
        if override:
            return override
        return self.LINK_FIELDS[server_type][field]['default']

    def get_links_config(self):
        """Full link configuration for the admin UI: defaults, overrides and effective values"""
        config = {}
        for server_type, fields in self.LINK_FIELDS.items():
            type_info = self.SERVER_TYPES.get(server_type, {})
            config[server_type] = {
                'name': type_info.get('name', server_type.title()),
                'icon': type_info.get('icon', '📦'),
                'fields': {}
            }
            for field, meta in fields.items():
                override = self.link_overrides.get(server_type, {}).get(field)
                config[server_type]['fields'][field] = {
                    'label': meta['label'],
                    'default': meta['default'],
                    'override': override,
                    'effective': override or meta['default'],
                    'placeholders': meta.get('placeholders', [])
                }
        return config

    def _validate_link_value(self, server_type, field, value):
        """Validate one override value. Returns an error string or None if valid."""
        meta = self.LINK_FIELDS[server_type][field]
        if len(value) > 500:
            return f'{server_type}.{field}: URL too long (max 500 characters)'
        if not (value.startswith('http://') or value.startswith('https://')):
            return f'{server_type}.{field}: URL must start with http:// or https://'
        placeholders = meta.get('placeholders', [])
        for ph in placeholders:
            if '{' + ph + '}' not in value:
                return f'{server_type}.{field}: template must contain {{{ph}}}'
        if placeholders:
            try:
                value.format(**{ph: 'x' for ph in placeholders})
            except (KeyError, IndexError, ValueError) as e:
                return f'{server_type}.{field}: invalid template ({e})'
        return None

    def save_link_overrides(self, updates):
        """
        Validate and persist link overrides. `updates` maps server_type -> {field: url}.
        Only the provided types are touched; an empty/blank value resets that field
        to its default. Applies immediately (no restart) and clears the version/URL
        cache so stale upstream data isn't served for the new links.
        Returns {'success': bool, 'errors': [..]}.
        """
        errors = []
        validated = {}
        for server_type, fields in updates.items():
            if server_type not in self.LINK_FIELDS:
                errors.append(f'Unknown server type: {server_type}')
                continue
            if not isinstance(fields, dict):
                errors.append(f'{server_type}: expected an object of field values')
                continue
            validated[server_type] = {}
            for field, value in fields.items():
                if field not in self.LINK_FIELDS[server_type]:
                    errors.append(f'{server_type}: unknown field {field}')
                    continue
                if not isinstance(value, str):
                    errors.append(f'{server_type}.{field}: value must be a string')
                    continue
                value = value.strip()
                if not value or value == self.LINK_FIELDS[server_type][field]['default']:
                    continue  # blank or explicit default = no override
                error = self._validate_link_value(server_type, field, value)
                if error:
                    errors.append(error)
                    continue
                validated[server_type][field] = value

        if errors:
            return {'success': False, 'errors': errors}

        for server_type, fields in validated.items():
            if fields:
                self.link_overrides[server_type] = fields
            else:
                self.link_overrides.pop(server_type, None)

        try:
            JAR_BUCKET_LINKS_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(JAR_BUCKET_LINKS_FILE, 'w') as f:
                json.dump(self.link_overrides, f, indent=2)
        except Exception as e:
            return {'success': False, 'errors': [f'Failed to save overrides: {e}']}

        # Drop cached version lists and resolved download URLs — they were fetched
        # from the old links and may be stale or wrong for the new ones.
        with self._cache_lock:
            self.cache = {'lastUpdated': None, 'versions': {}, 'downloadUrls': {}}
            self._save_cache()
        return {'success': True, 'errors': []}

    def test_links(self, server_type):
        """Network-test the effective links for one server type (used by the admin UI)"""
        if server_type not in self.LINK_FIELDS:
            return {'success': False, 'error': 'Unknown server type'}
        try:
            if server_type == 'bedrock':
                url, _ = self._fetch_bedrock_download_url()
                if url:
                    return {'success': True, 'message': 'Resolved Bedrock download URL'}
                return {'success': False, 'error': 'Could not resolve a Bedrock download URL'}
            if server_type == 'spigot':
                # _fetch_spigot_versions falls back to a static list on failure,
                # so probe the listing URL directly to get an honest result.
                response = requests.get(self.get_link('spigot'), timeout=15)
                if response.status_code == 200:
                    return {'success': True, 'message': 'Version listing reachable (note: Spigot JARs still require BuildTools)'}
                return {'success': False, 'error': f'Version listing returned HTTP {response.status_code}'}
            versions = self.get_versions(server_type, force_refresh=True)
            if versions:
                return {'success': True, 'message': f'Fetched {len(versions)} versions'}
            return {'success': False, 'error': 'No versions returned — check the URLs'}
        except Exception as e:
            return {'success': False, 'error': str(e)}


    def _is_cache_valid(self, server_type=None):
        """Check if cache is still valid (not too old)"""
        if not self.cache.get('lastUpdated'):
            return False
        
        # Check specific server type cache
        if server_type:
            type_cache = self.cache.get('versions', {}).get(server_type)
            if not type_cache or not type_cache.get('lastUpdated'):
                return False
            last_updated = datetime.fromisoformat(type_cache['lastUpdated'])
        else:
            last_updated = datetime.fromisoformat(self.cache['lastUpdated'])
        
        age_hours = (datetime.now() - last_updated).total_seconds() / 3600
        return age_hours < JAR_CACHE_MAX_AGE_HOURS
    
    def get_server_types(self):
        """Get list of available server types with metadata"""
        types_by_category = {'java': [], 'bedrock': [], 'modded': []}

        for type_id, info in self.SERVER_TYPES.items():
            category = info.get('category', 'java')
            if category == 'proxies':
                continue
            entry = {'id': type_id, **info}
            if type_id in self.LINK_FIELDS:
                entry['apiUrl'] = self.get_link(type_id)  # reflect operator overrides
            types_by_category.setdefault(category, []).append(entry)

        return types_by_category
    
    def _fetch_paper_versions(self, project='paper'):
        """Fetch versions from PaperMC's Fill API (Paper, Folia). Versions are
        grouped by major release, newest-first both across and within groups."""
        try:
            url = f"{self.get_link(project)}projects/{project}"
            response = requests.get(url, timeout=15)
            if response.status_code == 200:
                data = response.json()
                versions = []
                for group in data.get('versions', {}).values():
                    versions.extend(group)
                return versions
        except Exception as e:
            print(f"[JarBucket] Error fetching {project} versions: {e}")
        return []

    def _fetch_paper_download_url(self, project, version):
        """Get download URL for Paper-based project via PaperMC's Fill API"""
        try:
            base = self.get_link(project)
            url = f"{base}projects/{project}/versions/{version}/builds"
            response = requests.get(url, timeout=10)
            if response.status_code != 200:
                print(f"[JarBucket] {project} API returned status {response.status_code} for version {version}")
                return None, None

            try:
                builds = response.json()
            except ValueError as json_err:
                print(f"[JarBucket] Invalid JSON from {project} API for version {version}: {json_err}")
                print(f"[JarBucket] Response content: {response.text[:200]}")
                return None, None
            if not builds:
                return None, None

            latest_build = max(builds, key=lambda b: b.get('id', 0))
            application = latest_build.get('downloads', {}).get('server:default', {})
            jar_name = application.get('name')
            download_url = application.get('url')
            sha256 = application.get('checksums', {}).get('sha256')

            if jar_name and download_url:
                return download_url, sha256
        except Exception as e:
            print(f"[JarBucket] Error getting {project} download URL: {e}")
        return None, None
    
    def _fetch_purpur_versions(self):
        """Fetch versions from Purpur API"""
        try:
            response = requests.get(self.get_link('purpur'), timeout=15)
            if response.status_code == 200:
                data = response.json()
                return list(reversed(data.get('versions', [])))
        except Exception as e:
            print(f"[JarBucket] Error fetching Purpur versions: {e}")
        return []
    
    def _fetch_purpur_download_url(self, version):
        """Get download URL for Purpur"""
        try:
            base = self.get_link('purpur')
            url = f"{base}{version}"
            response = requests.get(url, timeout=10)
            if response.status_code == 200:
                data = response.json()
                builds = data.get('builds', {})
                latest = builds.get('latest')
                if latest:
                    return f"{base}{version}/{latest}/download", None
        except Exception as e:
            print(f"[JarBucket] Error getting Purpur download URL: {e}")
        return None, None
    
    def _fetch_vanilla_versions(self):
        """Fetch versions from Mojang manifest"""
        try:
            response = requests.get(self.get_link('vanilla'), timeout=15)
            if response.status_code == 200:
                data = response.json()
                versions = []
                for ver in data.get('versions', []):
                    if ver.get('type') == 'release':
                        versions.append({
                            'id': ver['id'],
                            'url': ver['url']
                        })
                return versions
        except Exception as e:
            print(f"[JarBucket] Error fetching Vanilla versions: {e}")
        return []
    
    def _fetch_vanilla_download_url(self, version_url):
        """Get download URL for Vanilla server"""
        try:
            response = requests.get(version_url, timeout=10)
            if response.status_code == 200:
                data = response.json()
                server = data.get('downloads', {}).get('server', {})
                return server.get('url'), server.get('sha1')
        except Exception as e:
            print(f"[JarBucket] Error getting Vanilla download URL: {e}")
        return None, None
    
    def _fetch_fabric_versions(self):
        """Fetch Fabric loader versions and game versions"""
        try:
            # Get supported game versions
            game_url = f"{self.get_link('fabric')}game"
            response = requests.get(game_url, timeout=15)
            if response.status_code == 200:
                data = response.json()
                versions = []
                for ver in data:
                    if ver.get('stable'):
                        versions.append(ver['version'])
                return versions
        except Exception as e:
            print(f"[JarBucket] Error fetching Fabric versions: {e}")
        return []
    
    def _get_fabric_loader_version(self):
        """Get latest stable Fabric loader version"""
        try:
            url = f"{self.get_link('fabric')}loader"
            response = requests.get(url, timeout=10)
            if response.status_code == 200:
                data = response.json()
                for loader in data:
                    if loader.get('stable'):
                        return loader['version']
        except Exception as e:
            print(f"[JarBucket] Error getting Fabric loader version: {e}")
        return None

    def _get_fabric_installer_version(self):
        """Get latest stable Fabric installer version"""
        try:
            url = f"{self.get_link('fabric')}installer"
            response = requests.get(url, timeout=10)
            if response.status_code == 200:
                data = response.json()
                for installer in data:
                    if installer.get('stable'):
                        return installer['version']
        except Exception as e:
            print(f"[JarBucket] Error getting Fabric installer version: {e}")
        return None

    def _fetch_fabric_download_url(self, game_version):
        """Get download URL for Fabric server (uses latest stable loader + installer)"""
        try:
            loader_version = self._get_fabric_loader_version()
            installer_version = self._get_fabric_installer_version()
            if not loader_version or not installer_version:
                print("[JarBucket] Could not resolve Fabric loader/installer versions from API")
                return None, None
            download_url = self.get_link('fabric', 'downloadTemplate').format(
                game_version=game_version,
                loader_version=loader_version,
                installer_version=installer_version
            )
            return download_url, None
        except Exception as e:
            print(f"[JarBucket] Error getting Fabric download URL: {e}")
        return None, None
    
    def bedrock_bucket_dir(self):
        """Directory holding cached Bedrock server archives."""
        return SERVER_EXECUTABLES_DIR / 'bedrock'

    def is_bedrock_zip(self, path):
        """True if path is a zip carrying this platform's Bedrock server binary.

        The archive is platform-specific, so a Windows build sitting in the
        bucket must not be handed to a Linux host (and the reverse) — it would
        extract fine and then fail to launch.
        """
        try:
            with zipfile.ZipFile(path) as zf:
                return self.BEDROCK_ZIP_MEMBER in zf.namelist()
        except (zipfile.BadZipFile, OSError):
            return False

    def list_local_bedrock_zips(self):
        """Cached Bedrock archives in the bucket, newest first (contents unchecked)."""
        bucket_dir = self.bedrock_bucket_dir()
        if not bucket_dir.is_dir():
            return []
        dated = []
        for path in bucket_dir.iterdir():
            # The bucket's own filename rule, so a build that turns up here can
            # always be pinned by name through the API as well.
            if not self.JAR_FILENAME_RE.match(path.name) or path.suffix.lower() != '.zip':
                continue
            try:
                if not path.is_file():
                    continue
                # A file deleted from the bucket mid-scan drops out of the
                # listing instead of raising — operators manage it from the UI.
                dated.append((path.stat().st_mtime, path))
            except OSError:
                continue
        return [path for _, path in sorted(dated, key=lambda item: item[0], reverse=True)]

    def find_local_bedrock_zip(self, filename=None):
        """Newest usable cached Bedrock archive, or the named one; None if absent.

        This is the local-repo path Bedrock creation prefers over a live CDN
        download, mirroring how Java servers install from serverexecutables/
        (issue #43).
        """
        candidates = self.list_local_bedrock_zips()
        if filename:
            if not self.JAR_FILENAME_RE.match(filename):
                return None
            candidates = [p for p in candidates if p.name == filename]
        for path in candidates:
            if self.is_bedrock_zip(path):
                return path
        return None

    def _fetch_bedrock_download_url(self):
        """Get the latest Bedrock server download URL from Minecraft services API"""
        try:
            response = requests.get(
                self.get_link('bedrock'),
                headers={
                    'User-Agent': 'Mozilla/5.0 (Linux; x86_64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36'
                },
                timeout=30
            )
            response.raise_for_status()
            data = response.json()
            
            links = {}
            for link in data.get('result', {}).get('links', []):
                dtype = link.get('downloadType', '')
                url = link.get('downloadUrl', '')
                
                import re as _re
                match = _re.match(r'serverBedrock(Preview)?(Windows|Linux)', dtype)
                if match:
                    is_preview = match.group(1) is not None
                    platform = match.group(2).lower()
                    key = f"{platform}_{'preview' if is_preview else 'stable'}"
                    links[key] = url
            
            # Return Linux stable URL (since this runs on Linux)
            if os.name == 'nt':
                return links.get('windows_stable'), None
            else:
                return links.get('linux_stable'), None
                
        except Exception as e:
            print(f"[JarBucket] Error fetching Bedrock download URL: {e}")
        return None, None
    
    def _fetch_bedrock_versions(self):
        """Bedrock only has 'latest' version available"""
        return ['latest']

    def _fetch_forge_versions(self):
        """Dynamically fetch Forge versions from Maven metadata (mc_version -> forge_version map)"""
        import re
        import xml.etree.ElementTree as ET
        try:
            url = self.get_link('forge', 'metadataUrl')
            response = requests.get(url, timeout=20)
            if response.status_code == 200:
                root = ET.fromstring(response.text)
                versions_elem = root.find('.//versioning/versions')
                if versions_elem is None:
                    return {}
                forge_map = {}
                for v in versions_elem.findall('version'):
                    ver_str = v.text.strip()
                    ver_lower = ver_str.lower()
                    # Skip non-stable (rc, beta, pre, alpha)
                    if any(x in ver_lower for x in ['rc', 'beta', 'pre', 'alpha']):
                        continue
                    # Modern format: "1.21.5-55.1.6"
                    if '-' not in ver_str:
                        continue
                    mc_ver, forge_ver = ver_str.split('-', 1)
                    # Validate clean MC version format
                    if not re.match(r'^\d+\.\d+(?:\.\d+)?$', mc_ver):
                        continue
                    # Limit to MC 1.12+
                    try:
                        mc_parts = [int(x) for x in mc_ver.split('.')]
                        if mc_parts[0] == 1 and mc_parts[1] < 12:
                            continue
                    except (ValueError, IndexError):
                        continue
                    # Compared, not taken in order: Forge's listing is newest
                    # first for some Minecraft versions and last for others.
                    if self._build_key(forge_ver) > self._build_key(forge_map.get(mc_ver, '')):
                        forge_map[mc_ver] = forge_ver
                return forge_map
        except Exception as e:
            print(f'[JarBucket] Error fetching Forge versions from Maven: {e}')
        return {}

    @staticmethod
    def _build_key(version):
        """Sort key for a loader build number such as '14.23.5.2860'."""
        return tuple(int(n) for n in re.findall(r'\d+', version))

    def _loader_map(self, server_type):
        """{Minecraft version: newest loader build} for 'forge' or 'neoforge',
        from the cache while that is fresh."""
        entry = self.cache.get('versions', {}).get(server_type, {})
        cached = entry.get(f'{server_type}_map')
        if cached and self._is_cache_valid(server_type):
            return cached
        fetch = self._fetch_forge_versions if server_type == 'forge' else self._fetch_neoforge_versions
        return fetch() or cached or {}

    def _fetch_neoforge_versions(self):
        """Dynamically fetch NeoForge versions from Maven metadata (mc_version -> neoforge_version map)"""
        import xml.etree.ElementTree as ET
        try:
            url = self.get_link('neoforge', 'metadataUrl')
            response = requests.get(url, timeout=20)
            if response.status_code == 200:
                root = ET.fromstring(response.text)
                versions_elem = root.find('.//versioning/versions')
                if versions_elem is None:
                    return {}
                neo_map = {}
                for v in versions_elem.findall('version'):
                    ver_str = v.text.strip()
                    ver_lower = ver_str.lower()
                    # Skip non-stable (rc, beta, pre, alpha)
                    if any(x in ver_lower for x in ['rc', 'beta', 'pre', 'alpha']):
                        continue
                    # NeoForge drops the "1." of old Minecraft versions and pads
                    # with zeros: "21.5.96" -> MC 1.21.5, "21.0.167" -> 1.21,
                    # "26.1.2.130" -> 26.1.2, "26.2.0.57" -> 26.2.
                    parts = ver_str.split('.')
                    if len(parts) < 3 or not all(p.isdigit() for p in parts):
                        continue
                    if int(parts[0]) >= 26:
                        if len(parts) < 4:
                            continue
                        mc_parts = parts[:3]
                    else:
                        mc_parts = ['1', *parts[:2]]
                    mc_ver = '.'.join(mc_parts[:2] if mc_parts[2] == '0' else mc_parts)
                    if self._build_key(ver_str) > self._build_key(neo_map.get(mc_ver, '')):
                        neo_map[mc_ver] = ver_str
                return neo_map
        except Exception as e:
            print(f'[JarBucket] Error fetching NeoForge versions from Maven: {e}')
        return {}

    def _fetch_spigot_versions(self):
        """Fetch available Spigot build versions from hub.spigotmc.org directory listing"""
        import re
        try:
            response = requests.get(self.get_link('spigot'), timeout=15)
            if response.status_code == 200:
                # Parse HTML directory listing for version JSON file links (e.g. "1.21.5.json")
                matches = re.findall(r'href="(\d+\.\d+(?:\.\d+)?)\.json"', response.text)
                if matches:
                    # Filter to stable versions only
                    versions = [v for v in matches if not any(
                        x in v.lower() for x in ['rc', 'beta', 'pre', 'alpha', 'snapshot']
                    )]
                    # Sort newest first
                    def _ver_key(ver):
                        try:
                            return tuple(int(x) for x in ver.split('.'))
                        except Exception:
                            return (0,)
                    versions.sort(key=_ver_key, reverse=True)
                    return versions
        except Exception as e:
            print(f'[JarBucket] Error fetching Spigot versions: {e}')
        # Fallback to known stable versions
        return [
            '1.21.4', '1.21.3', '1.21.1', '1.21', '1.20.6', '1.20.4',
            '1.20.2', '1.20.1', '1.19.4', '1.19.3', '1.19.2', '1.18.2',
            '1.17.1', '1.16.5', '1.15.2', '1.14.4', '1.13.2', '1.12.2'
        ]

    def _get_cached_url(self, server_type, version):
        """Return a cached download URL entry if it is still within the max-age window"""
        cache_key = f'{server_type}::{version}'
        entry = self.cache.get('downloadUrls', {}).get(cache_key)
        if not entry or not entry.get('cachedAt'):
            return None
        try:
            cached_at = datetime.fromisoformat(entry['cachedAt'])
            age_hours = (datetime.now() - cached_at).total_seconds() / 3600
            if age_hours < JAR_URL_CACHE_MAX_AGE_HOURS:
                return entry
        except Exception:
            pass
        return None

    def _store_cached_url(self, server_type, version, url_info):
        """Persist a resolved download URL into the cache file"""
        cache_key = f'{server_type}::{version}'
        with self._cache_lock:
            self.cache.setdefault('downloadUrls', {})[cache_key] = {
                **url_info,
                'cachedAt': datetime.now().isoformat()
            }
            self._save_cache()

    def get_versions(self, server_type, force_refresh=False):
        """
        List the versions available upstream for one server engine.

        Args:
            server_type: Engine key — 'paper', 'folia', 'purpur', 'vanilla',
                'fabric', 'forge', 'neoforge', 'spigot' or 'bedrock'. An
                unknown key yields an empty list rather than an error.
            force_refresh: Skip the on-disk cache and re-query upstream.

        Returns:
            List of versions, newest first. Shape depends on the engine:
            'vanilla' returns dicts of {'version', 'manifestUrl'}; every
            other engine returns plain version strings. Empty list if the
            upstream fetch fails.

        Side effects:
            Performs network I/O on a cache miss (may block), then writes
            the result and a lastUpdated stamp into the version cache and
            persists it. For forge/neoforge it also stashes the resolved
            MC-version → loader-version map under the engine's cache entry
            so get_download_info() can build an installer URL without
            re-fetching.
        """
        # Check cache first
        if not force_refresh and self._is_cache_valid(server_type):
            cached = self.cache.get('versions', {}).get(server_type, {}).get('data', [])
            if cached:
                return cached
        
        versions = []
        loader_map = {}   # forge/neoforge: cached with the list, see below

        # Fetch based on server type
        if server_type == 'paper':
            versions = self._fetch_paper_versions('paper')
        elif server_type == 'folia':
            versions = self._fetch_paper_versions('folia')
        elif server_type == 'purpur':
            versions = self._fetch_purpur_versions()
        elif server_type == 'vanilla':
            vanilla_data = self._fetch_vanilla_versions()
            versions = [{'version': v['id'], 'manifestUrl': v['url']} for v in vanilla_data]
        elif server_type == 'fabric':
            versions = self._fetch_fabric_versions()
        elif server_type == 'forge':
            forge_map = self._fetch_forge_versions()
            def _mc_key(v):
                try:
                    return tuple(int(x) for x in v.split('.'))
                except Exception:
                    return (0,)
            if forge_map:
                versions = sorted(forge_map.keys(), key=_mc_key, reverse=True)
                # Persist the resolved map so get_download_info can use it without re-fetching
                loader_map = {'forge_map': forge_map}
        elif server_type == 'neoforge':
            neo_map = self._fetch_neoforge_versions()
            def _mc_key(v):
                try:
                    return tuple(int(x) for x in v.split('.'))
                except Exception:
                    return (0,)
            if neo_map:
                versions = sorted(neo_map.keys(), key=_mc_key, reverse=True)
                loader_map = {'neoforge_map': neo_map}
        elif server_type == 'spigot':
            versions = self._fetch_spigot_versions()
        elif server_type == 'bedrock':
            versions = self._fetch_bedrock_versions()
        
        # Update cache
        if versions:
            now = datetime.now().isoformat()
            with self._cache_lock:
                self.cache.setdefault('versions', {})[server_type] = {
                    **loader_map, 'lastUpdated': now, 'data': versions}
                self.cache['lastUpdated'] = now
                self._save_cache()
        
        return versions
    
    def get_download_info(self, server_type, version):
        """
        Resolve one version of one engine to a concrete download.

        Args:
            server_type: Engine key — 'paper', 'folia', 'purpur', 'vanilla',
                'fabric', 'forge', 'neoforge', 'bedrock' or 'spigot'.
            version: Minecraft version string as returned by get_versions().
                Ignored for 'bedrock', which only exposes the latest build.

        Returns:
            dict with 'url', 'hash' (may be None), 'filename' and 'hashType'
            ('sha256' for a 64-char hash, else 'sha1') — for forge/neoforge
            the URL points at the *installer* JAR, not a ready server JAR.
            Spigot instead returns {'requiresBuild': True, 'message',
            'buildtoolsUrl'} because it ships no binary. None when the
            version is unknown or the upstream lookup fails.

        Side effects:
            Hits the upstream API for the engine on a cache miss (network
            I/O; may block), and writes the resolved URL back into the URL
            cache so the next call for the same version answers locally.
            forge/neoforge fall back to re-fetching the whole version map if
            get_versions() has not populated it in this process yet.
        """
        # Spigot has no downloadable JAR — short-circuit before cache check
        if server_type == 'spigot':
            return {
                'requiresBuild': True,
                'message': 'Spigot requires BuildTools to compile. Download BuildTools and run: java -jar BuildTools.jar --rev ' + version,
                'buildtoolsUrl': self.get_link('spigot', 'buildtoolsUrl')
            }

        # Return cached URL if still fresh
        cached = self._get_cached_url(server_type, version)
        if cached:
            return {
                'url': cached['url'],
                'hash': cached.get('hash'),
                'filename': cached['filename'],
                'hashType': cached.get('hashType', 'sha256')
            }

        download_url = None
        file_hash = None
        filename = None

        if server_type in ['paper', 'folia']:
            download_url, file_hash = self._fetch_paper_download_url(server_type, version)
            filename = f"{server_type}-{version}.jar"
        elif server_type == 'purpur':
            download_url, file_hash = self._fetch_purpur_download_url(version)
            filename = f"purpur-{version}.jar"
        elif server_type == 'vanilla':
            # Need to look up manifest URL
            vanilla_versions = self.get_versions('vanilla')
            for v in vanilla_versions:
                if isinstance(v, dict) and v.get('version') == version:
                    download_url, file_hash = self._fetch_vanilla_download_url(v['manifestUrl'])
                    break
            filename = f"vanilla-{version}.jar"
        elif server_type == 'fabric':
            download_url, file_hash = self._fetch_fabric_download_url(version)
            filename = f"fabric-{version}.jar"
        elif server_type == 'forge':
            forge_ver = self._loader_map('forge').get(version)
            if forge_ver:
                download_url = self.get_link('forge', 'installerTemplate').format(
                    mc_version=version, forge_version=forge_ver)
                filename = f"forge-{version}-{forge_ver}-installer.jar"
        elif server_type == 'neoforge':
            neo_ver = self._loader_map('neoforge').get(version)
            if neo_ver:
                download_url = self.get_link('neoforge', 'installerTemplate').format(
                    neoforge_version=neo_ver)
                filename = f"neoforge-{neo_ver}-installer.jar"
        elif server_type == 'bedrock':
            download_url, file_hash = self._fetch_bedrock_download_url()
            filename = 'bedrock_server.zip'

        if download_url:
            result = {
                'url': download_url,
                'hash': file_hash,
                'filename': filename,
                'hashType': 'sha256' if file_hash and len(file_hash) == 64 else 'sha1'
            }
            # Cache the resolved URL so the next request doesn't need to poll the API
            self._store_cached_url(server_type, version, result)
            return result

        return None
    
    def download_jar(self, server_type, version, progress_id=None,
                     progress_cb=None, cancel=None):
        """Download a JAR file to serverexecutables folder.

        Progress is reported through whichever channels are supplied:
        - progress_id: legacy in-memory download_progress dict (poll route).
        - progress_cb: callable(pct, message) for the JobManager task queue.
        - cancel: threading.Event; when set, aborts and raises JobCancelled
          (used by the queued-download job so the user can cancel it).
        """
        def failed(message):
            if progress_id:
                self.update_progress(progress_id, status='error', error=message)
            return {'success': False, 'error': message}

        # Both end up in a path and a file name.
        if (server_type not in self.SERVER_TYPES
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._+-]*', str(version or ''))):
            return failed('Unknown server type or version')
        try:
            download_info = self.get_download_info(server_type, version)
        except Exception as e:
            return failed(f'Could not look up this version: {e}')

        if not download_info:
            return failed('Could not find download URL for this version')

        if download_info.get('requiresBuild'):
            return {'success': False, 'error': download_info.get('message'), 'requiresBuild': True}

        url = download_info['url']
        filename = download_info['filename']

        # Create directory
        type_dir = SERVER_EXECUTABLES_DIR / server_type
        type_dir.mkdir(parents=True, exist_ok=True)
        filepath = type_dir / filename
        # Hidden name until complete and verified, so that no server is given a
        # half-written JAR and a failed refresh keeps the one there was.
        temp_path = type_dir / f'.{uuid.uuid4().hex}.part'

        try:
            # Download with progress tracking. Send a browser User-Agent: the
            # Bedrock CDN (www.minecraft.net) blocks the default python-requests
            # UA, and it is harmless for the other (Maven/PaperMC/etc.) hosts.
            # (connect, read) timeout — read applies per chunk, so a stalled
            # connection fails in seconds instead of holding the worker for
            # the full download budget (issue #13).
            response = requests.get(url, stream=True, timeout=(10, 30), headers={
                'User-Agent': 'Mozilla/5.0 (Linux; x86_64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36'
            })
            response.raise_for_status()

            total_size = int(response.headers.get('content-length', 0))
            downloaded = 0

            if progress_id:
                self.update_progress(
                    progress_id,
                    status='downloading',
                    total=total_size,
                    downloaded=0,
                    progress=0,
                )
            if progress_cb:
                progress_cb(0, f'Downloading {filename}…')

            with open(temp_path, 'wb') as f:
                for chunk in response.iter_content(chunk_size=8192):
                    if cancel is not None and cancel.is_set():
                        raise JobCancelled()
                    if chunk:
                        f.write(chunk)
                        downloaded += len(chunk)
                        if total_size:
                            pct = int((downloaded / total_size) * 100)
                            if progress_id:
                                self.update_progress(
                                    progress_id,
                                    status='downloading',
                                    total=total_size,
                                    downloaded=downloaded,
                                    progress=pct,
                                )
                            if progress_cb:
                                progress_cb(pct, f'Downloading {filename}… ({pct}%)')

            # Verify hash if available
            if download_info.get('hash'):
                file_hash = self._calculate_hash(temp_path, download_info.get('hashType', 'sha256'))
                if file_hash != download_info['hash']:
                    return failed('Hash verification failed')
            os.replace(temp_path, filepath)

            if progress_id:
                self.update_progress(
                    progress_id,
                    status='complete',
                    total=total_size,
                    downloaded=downloaded,
                    progress=100,
                )
            if progress_cb:
                progress_cb(100, f'Downloaded {filename}')

            return {
                'success': True,
                'message': f'Downloaded {filename} successfully',
                'path': str(filepath.relative_to(BASE_DIR)),
                'filename': filename,
                'size': downloaded
            }

        except JobCancelled:
            # Let the job manager mark the task cancelled (never swallowed by
            # the generic handler below).
            raise
        except requests.exceptions.RequestException as e:
            return failed(f'Download failed: {str(e)}')
        except Exception as e:
            return failed(f'Error: {str(e)}')
        finally:
            temp_path.unlink(missing_ok=True)

    def _calculate_hash(self, filepath, hash_type='sha256'):
        """Calculate file hash"""
        if hash_type == 'sha1':
            hasher = hashlib.sha1()
        else:
            hasher = hashlib.sha256()
        
        with open(filepath, 'rb') as f:
            while True:
                data = f.read(65536)
                if not data:
                    break
                hasher.update(data)
        
        return hasher.hexdigest()
    
    def list_downloaded_jars(self):
        """List all downloaded JAR files organized by type"""
        jars = {}
        
        if SERVER_EXECUTABLES_DIR.exists():
            for type_dir in SERVER_EXECUTABLES_DIR.iterdir():
                if type_dir.is_dir():
                    server_type = type_dir.name
                    type_info = self.SERVER_TYPES.get(server_type, {})
                    jars[server_type] = {
                        'name': type_info.get('name', server_type.title()),
                        'icon': type_info.get('icon', '📦'),
                        'files': []
                    }
                    
                    for jar_file in sorted(type_dir.iterdir(), reverse=True):
                        if jar_file.is_file() and jar_file.suffix in ['.jar', '.zip']:
                            # Extract version from filename
                            version = self._extract_version_from_filename(jar_file.name, server_type)
                            jars[server_type]['files'].append({
                                'filename': jar_file.name,
                                'version': version,
                                'size': jar_file.stat().st_size,
                                'path': str(jar_file.relative_to(BASE_DIR)),
                                'modified': datetime.fromtimestamp(jar_file.stat().st_mtime).isoformat()
                            })
        
        return jars
    
    def _extract_version_from_filename(self, filename, server_type):
        """Extract version from filename"""
        import re
        name = filename.replace('.jar', '').replace('.zip', '').replace('-installer', '')
        
        # Try to extract version pattern
        match = re.search(rf'{server_type}-([\d.]+(?:-[\d.]+)?(?:-beta)?)', name, re.IGNORECASE)
        if match:
            return match.group(1)
        
        # Generic version pattern
        match = re.search(r'(\d+\.\d+(?:\.\d+)?(?:-[\d.]+)?)', name)
        if match:
            return match.group(1)
        
        return 'unknown'
    
    def delete_jar(self, server_type, filename):
        """Delete a downloaded JAR file.

        Both arguments come straight from the client, so they are validated as
        simple names before being joined. This used to guard with
        filepath.relative_to(SERVER_EXECUTABLES_DIR), which treats '..' as a
        literal segment rather than resolving it — so type=".." filename="msc.db"
        passed the check and unlink() removed the panel database (issue #83).
        is_safe_path() resolves both sides first, which also rejects a symlink
        inside the bucket that points out of it.
        """
        if not re.match(r'^[a-z0-9-]+$', server_type or ''):
            return {'success': False, 'error': 'Invalid server type'}
        if not self.JAR_FILENAME_RE.match(filename or ''):
            return {'success': False, 'error': 'Invalid filename'}

        if not is_safe_path(SERVER_EXECUTABLES_DIR, f'{server_type}/{filename}'):
            return {'success': False, 'error': 'Invalid path'}

        filepath = SERVER_EXECUTABLES_DIR / server_type / filename

        if not filepath.is_file():
            return {'success': False, 'error': 'File not found'}

        try:
            filepath.unlink()
            return {'success': True, 'message': f'Deleted {filename}'}
        except Exception as e:
            return {'success': False, 'error': f'Failed to delete: {str(e)}'}

    def create_backup_zip(self, dest_path):
        """Zip up every downloaded JAR/executable into dest_path (a file on disk,
        not memory — the bucket can hold many GB), preserving the <type>/<filename> layout."""
        with zipfile.ZipFile(dest_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            if SERVER_EXECUTABLES_DIR.exists():
                for file_path in sorted(SERVER_EXECUTABLES_DIR.rglob('*')):
                    if file_path.is_file():
                        arcname = file_path.relative_to(SERVER_EXECUTABLES_DIR)
                        try:
                            zf.write(file_path, arcname)
                        except (PermissionError, OSError):
                            pass  # Skip locked / unreadable files

    def restore_from_zip(self, zip_path):
        """Restore JARs from a backup ZIP file on disk into serverexecutables/, merging with what's there."""
        if not zipfile.is_zipfile(zip_path):
            return {'success': False, 'error': 'Uploaded file is not a valid ZIP archive'}

        SERVER_EXECUTABLES_DIR.mkdir(parents=True, exist_ok=True)
        try:
            with zipfile.ZipFile(zip_path, 'r') as zf:
                safe_extractall(zf, SERVER_EXECUTABLES_DIR)
                restored = sum(1 for info in zf.infolist() if not info.is_dir())
        except ValueError as e:
            return {'success': False, 'error': str(e)}
        except Exception as e:
            return {'success': False, 'error': f'Failed to extract archive: {str(e)}'}

        return {'success': True, 'restored': restored}


# Initialize JAR Bucket Manager
jar_bucket = JarBucketManager()


# ==================== JAR Bucket API Endpoints ====================

@app.route('/api/jar-bucket/types', methods=['GET'])
@permission_required('panel.jars.manage')
def api_jar_bucket_types():
    """Get available server types organized by category"""
    return api_success(jar_bucket.get_server_types())

def is_stable_version(version_string):
    """Check if a version is a stable release (not snapshot, RC, pre-release, or beta)"""
    version_lower = str(version_string).lower()

    # Substring-based exclusions for clearly unstable labels
    excluded_substrings = [
        'snapshot', '-pre', 'pre-', '-rc', 'rc-', 'release candidate',
        'beta', 'alpha', 'experimental',
    ]
    for pattern in excluded_substrings:
        if pattern in version_lower:
            return False

    # Weekly snapshot pattern like "24w14a" or "1.21-rc1"
    import re
    if re.match(r'^\d{2}w\d{2}[a-z]$', version_lower):
        return False
    # RC suffix attached to a version number, e.g. "1.21-rc1", "1.21.1-pre3"
    if re.search(r'-(rc|pre)\d+$', version_lower):
        return False

    return True

@app.route('/api/jar-bucket/versions/<server_type>', methods=['GET'])
@permission_required('panel.jars.manage')
def api_jar_bucket_versions(server_type):
    """Get available versions for a server type"""
    force_refresh = request.args.get('refresh', 'false').lower() == 'true'
    versions = jar_bucket.get_versions(server_type, force_refresh)
    
    # Normalize version format
    normalized = []
    for v in versions:
        if isinstance(v, dict):
            version_str = v.get('version', str(v))
        else:
            version_str = str(v)
        
        # Filter out non-stable versions (snapshots, RC, etc.)
        if is_stable_version(version_str):
            normalized.append(version_str)

    return api_success({
        'serverType': server_type,
        'versions': normalized,
        'count': len(normalized)
    })

@app.route('/api/jar-bucket/download', methods=['POST'])
@permission_required('panel.jars.manage')
def api_jar_bucket_download():
    """Download a specific server JAR"""
    data = request.get_json()
    server_type = data.get('type', '').strip().lower()
    version = data.get('version', '').strip()

    if not server_type or not version:
        return api_error('Missing server type or version', 400)

    # Validate server type
    import re
    if not re.match(r'^[a-z0-9-]+$', server_type):
        return api_error('Invalid server type', 400)
    
    # Generate progress ID
    progress_id = str(uuid.uuid4())

    # Initialize progress immediately to avoid race condition
    jar_bucket.set_progress(progress_id, {
        'status': 'initializing',
        'message': 'Starting download...',
        'kind': 'download',
        'type': server_type,
        'version': version,
    })

    # Start download in background thread
    def do_download():
        result = jar_bucket.download_jar(server_type, version, progress_id)
        jar_bucket.update_progress(
            progress_id,
            status='complete' if result.get('success') else 'error',
            **result
        )
    
    thread = threading.Thread(target=do_download, daemon=True)
    thread.start()

    return api_success(progressId=progress_id,
                        message=f'Starting download of {server_type} {version}')

@app.route('/api/jar-bucket/queue-download', methods=['POST'])
@permission_required('panel.jars.manage')
def api_jar_bucket_queue_download():
    """Queue a JAR download as a background task (JobManager).

    Unlike /download (a fire-and-forget thread whose progress lives only in the
    browser), this creates a persisted 'jar_download' job: it survives leaving
    the page or restarting the panel, runs in the shared job pool, and can be
    cancelled. The Server JAR Manager uses this so batches of downloads keep
    going in the background."""
    data = request.get_json() or {}
    server_type = data.get('type', '').strip().lower()
    version = data.get('version', '').strip()

    if not server_type or not version:
        return api_error('Missing server type or version', 400)

    import re
    if not re.match(r'^[a-z0-9-]+$', server_type):
        return api_error('Invalid server type', 400)

    user_id, user = get_current_user()
    is_admin = group_manager.is_admin_group(user.get('groupId'))

    # De-duplicate: if this exact type+version is already queued/running for the
    # user, return that job instead of starting a second identical download.
    existing = [
        j for j in job_manager.list_jobs(is_admin=is_admin, user_id=user_id, limit=200)
        if j['type'] == 'jar_download'
        and j['status'] in JobManager.ACTIVE_STATUSES
        and (j.get('params') or {}).get('type') == server_type
        and (j.get('params') or {}).get('version') == version
    ]
    if existing:
        return api_success(jobId=existing[0]['id'], duplicate=True,
                            message=f'{server_type} {version} is already downloading')

    job_id = job_manager.submit(
        'jar_download',
        title=f'Download {server_type} {version}',
        params={'type': server_type, 'version': version},
        created_by=user_id,
    )
    return api_success(jobId=job_id,
                        message=f'Queued download of {server_type} {version}')

@app.route('/api/jar-bucket/progress/<progress_id>', methods=['GET'])
@limiter.exempt
@login_required
def api_jar_bucket_progress(progress_id):
    """Get download progress.

    Login only, not panel.jars.manage: progress ids are random handles given
    to whoever started the work, and setup-bedrock and Quick Deploy's
    /prepare hand them to users who may create servers but not manage JARs.
    """
    progress = jar_bucket.get_progress(progress_id)
    if progress:
        return api_success(progress)
    return api_error('Unknown progress ID', 404)

@app.route('/api/jar-bucket/list', methods=['GET'])
@permission_required('panel.jars.manage')
def api_jar_bucket_list():
    """List all downloaded JAR files"""
    return api_success(jars=jar_bucket.list_downloaded_jars())

@app.route('/api/jar-bucket/local-bedrock', methods=['GET'])
@permission_required('servers.create')
def api_jar_bucket_local_bedrock():
    """Cached Bedrock archives the creation wizard can install without a download.

    Guarded by servers.create rather than panel.jars.manage: it feeds the
    Bedrock source picker in the server-creation wizard, whose users don't
    necessarily manage the bucket itself.
    """
    builds = []
    for path in jar_bucket.list_local_bedrock_zips():
        if not jar_bucket.is_bedrock_zip(path):
            continue
        stat = path.stat()
        builds.append({
            'filename': path.name,
            'size': stat.st_size,
            'modified': datetime.fromtimestamp(stat.st_mtime).isoformat()
        })
    return api_success(builds=builds)

@app.route('/api/jar-bucket/delete', methods=['DELETE'])
@permission_required('panel.jars.manage')
def api_jar_bucket_delete():
    """Delete a downloaded JAR file"""
    data = request.get_json()
    server_type = data.get('type', '').strip().lower()
    filename = data.get('filename', '').strip()

    if not server_type or not filename:
        return api_error('Missing type or filename', 400)

    # Same guard the /download and /queue-download routes apply. delete_jar()
    # re-validates both names at the sink; this just fails early and keeps the
    # error shape consistent across the jar-bucket routes.
    if not re.match(r'^[a-z0-9-]+$', server_type):
        return api_error('Invalid server type', 400)
    if not JarBucketManager.JAR_FILENAME_RE.match(filename):
        return api_error('Invalid filename', 400)

    result = jar_bucket.delete_jar(server_type, filename)
    if result.get('success'):
        return jsonify(result)
    return jsonify(result), 400

@app.route('/api/jar-bucket/backup-all', methods=['GET'])
@permission_required('panel.jars.manage')
def api_jar_bucket_backup_all():
    """Zip up every downloaded server JAR/executable and stream it for download."""
    import tempfile
    try:
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        archive_name = f'mserver_jars_backup_{timestamp}.zip'
        # Build the archive on disk under UPLOADS_DIR (not /tmp, which may be
        # RAM-backed tmpfs) so a multi-GB bucket doesn't get buffered in memory.
        tmp = tempfile.NamedTemporaryFile(suffix='.zip', dir=UPLOADS_DIR, delete=False)
        tmp_path = Path(tmp.name)
        tmp.close()
        try:
            jar_bucket.create_backup_zip(tmp_path)
            response = send_file(tmp_path, as_attachment=True,
                                 download_name=archive_name, mimetype='application/zip')
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        # send_file already holds the file open; unlinking now still lets the
        # download stream to completion (Linux) and guarantees cleanup.
        tmp_path.unlink(missing_ok=True)
        return response
    except Exception as e:
        return api_error(str(e), 500)

@app.route('/api/jar-bucket/restore-all', methods=['POST'])
@permission_required('panel.jars.manage')
def api_jar_bucket_restore_all():
    """Restore server JARs from an uploaded backup ZIP (merges with existing files)."""
    if 'backup' not in request.files:
        return api_error('No backup file provided', 400)

    backup_file = request.files['backup']
    if not backup_file.filename:
        return api_error('Empty filename', 400)
    if not backup_file.filename.lower().endswith('.zip'):
        return api_error('Only ZIP archives are supported', 400)

    import tempfile
    tmp_path = None
    try:
        # Stream the upload to disk instead of read()-ing it into RAM.
        tmp = tempfile.NamedTemporaryFile(suffix='.zip', dir=UPLOADS_DIR, delete=False)
        tmp_path = Path(tmp.name)
        tmp.close()
        backup_file.save(tmp_path)

        rejected = reject_if_not_zip(tmp_path)
        if rejected:
            return rejected

        result = jar_bucket.restore_from_zip(tmp_path)
    except Exception as e:
        return api_error(str(e), 500)
    finally:
        if tmp_path:
            tmp_path.unlink(missing_ok=True)
    if result.get('success'):
        return jsonify(result)
    return jsonify(result), 400

@app.route('/api/jar-bucket/links', methods=['GET'])
@admin_required
def api_jar_bucket_links_get():
    """Get the per-type download link configuration (defaults, overrides, effective)"""
    return api_success(types=jar_bucket.get_links_config())

@app.route('/api/jar-bucket/links', methods=['PUT'])
@admin_required
def api_jar_bucket_links_update():
    """
    Update per-type download link overrides.
    Body: {"overrides": {"<type>": {"<field>": "<url or '' to reset>"}}}
    Only the provided types are touched; blank values reset that field to default.
    """
    data = request.get_json(silent=True) or {}
    overrides = data.get('overrides')
    if not isinstance(overrides, dict):
        return api_error('Missing or invalid "overrides" object', 400)

    result = jar_bucket.save_link_overrides(overrides)
    if not result['success']:
        return api_error('Validation failed', 400, errors=result['errors'])
    return api_success(message='Download links updated',
                        types=jar_bucket.get_links_config())

@app.route('/api/jar-bucket/links/test/<server_type>', methods=['POST'])
@admin_required
def api_jar_bucket_links_test(server_type):
    """Network-test the effective links for one server type"""
    result = jar_bucket.test_links(server_type)
    status = 200 if result.get('success') else 400
    return jsonify(result), status

@app.route('/api/jar-bucket/all-types', methods=['GET'])
@login_required
def api_jar_bucket_all_types():
    """Get all JAR Bucket server types (regardless of local availability)"""
    types = []
    for type_id, info in jar_bucket.SERVER_TYPES.items():
        types.append({
            'id': type_id,
            'name': info['name'],
            'description': info['description'],
            'category': info['category'],
            'icon': info.get('icon', '📦')
        })
    types.sort(key=lambda x: x['name'])
    return api_success(types=types)

@app.route('/api/jar-bucket/all-versions/<server_type>', methods=['GET'])
@login_required
def api_jar_bucket_all_versions(server_type):
    """Get all available versions for a server type from JAR Bucket API (not just local)"""
    versions = jar_bucket.get_versions(server_type, force_refresh=False)
    
    # Also get list of locally downloaded versions
    downloaded = set()
    jars = jar_bucket.list_downloaded_jars()
    if server_type in jars:
        for jar in jars[server_type].get('files', []):
            downloaded.add(jar.get('version'))
    
    # Normalize version format and add download status - filter out non-stable versions
    result = []
    for v in versions:
        version_str = v.get('version', str(v)) if isinstance(v, dict) else str(v)
        
        # Filter out non-stable versions (snapshots, RC, etc.)
        if is_stable_version(version_str):
            result.append({
                'version': version_str,
                'downloaded': version_str in downloaded
            })

    return api_success({
        'serverType': server_type,
        'versions': result,
        'count': len(result)
    })


# ==================== Tools API ====================

@app.route('/api/tools', methods=['GET'])
@permission_required('panel.tools.manage')
def list_tools():
    """List available tools in the tools directory"""
    tools = []
    try:
        if TOOLS_DIR.exists():
            for item in TOOLS_DIR.iterdir():
                if item.suffix == '.py' and item.is_file():
                    # Read first line for description
                    description = ''
                    try:
                        with open(item, 'r') as f:
                            first_lines = f.readlines()[:5]
                            for line in first_lines:
                                if line.startswith('#') and not line.startswith('#!'):
                                    description = line[1:].strip()
                                    break
                                elif line.startswith('"""') or line.startswith("'''"):
                                    description = line.strip().strip('"\'')
                                    break
                    except Exception:
                        pass
                    
                    tools.append({
                        'name': item.stem,
                        'filename': item.name,
                        'description': description or 'No description'
                    })
        
        # Sort tools alphabetically
        tools.sort(key=lambda x: x['name'].lower())
        
    except Exception as e:
        return api_error(str(e), 500, tools=[])

    return api_success({'tools': tools})

@app.route('/api/tools/upload', methods=['POST'])
@permission_required('panel.tools.manage')
def upload_tool():
    """Upload a Python tool file"""
    if 'file' not in request.files:
        return api_error('No file provided', 400)

    file = request.files['file']

    if file.filename == '':
        return api_error('No file selected', 400)

    # Validate file extension - only allow .py files
    if not file.filename.lower().endswith('.py'):
        return api_error('Only Python (.py) files are allowed', 400)

    # Secure the filename
    filename = secure_filename(file.filename)

    # Ensure it still has .py extension after securing
    if not filename.lower().endswith('.py'):
        filename = filename + '.py'

    # Validate the file content is valid Python (basic check)
    try:
        content = file.read().decode('utf-8')
        file.seek(0)  # Reset file pointer

        # Check if file starts with shebang or comments (typical Python file)
        # Also compile to check for syntax errors
        compile(content, filename, 'exec')
    except SyntaxError as e:
        return api_error(f'Invalid Python syntax: {str(e)}', 400)
    except UnicodeDecodeError:
        return api_error('File must be valid UTF-8 text', 400)
    except Exception as e:
        return api_error(f'Invalid file: {str(e)}', 400)

    # Ensure tools directory exists
    TOOLS_DIR.mkdir(parents=True, exist_ok=True)

    # Save the file
    tool_path = TOOLS_DIR / filename

    try:
        file.save(str(tool_path))
        return jsonify({
            'success': True,
            'message': f'Tool "{filename}" uploaded successfully',
            'filename': filename
        })
    except Exception as e:
        return api_error(f'Failed to save file: {str(e)}', 500)


@app.route('/api/tools/<tool_name>/delete', methods=['DELETE'])
@permission_required('panel.tools.manage')
def delete_tool(tool_name):
    """Delete a tool from the tools directory"""
    tool_path = TOOLS_DIR / f'{tool_name}.py'

    if not tool_path.exists():
        return api_error('Tool not found', 404)

    # Security: ensure path is within tools directory
    try:
        tool_path = tool_path.resolve()
        if not str(tool_path).startswith(str(TOOLS_DIR.resolve())):
            return api_error('Invalid tool path', 400)
    except Exception:
        return api_error('Invalid tool', 400)

    try:
        tool_path.unlink()
        return jsonify({
            'success': True,
            'message': f'Tool "{tool_name}" deleted successfully'
        })
    except Exception as e:
        return api_error(f'Failed to delete tool: {str(e)}', 500)


@app.route('/api/tools/<tool_name>/run', methods=['POST'])
@permission_required('panel.tools.manage')
def run_tool(tool_name):
    """Run a tool from the tools directory with optional arguments"""
    tool_path = TOOLS_DIR / f'{tool_name}.py'

    if not tool_path.exists():
        return api_error('Tool not found', 404)

    # Security: ensure path is within tools directory
    try:
        tool_path = tool_path.resolve()
        if not str(tool_path).startswith(str(TOOLS_DIR.resolve())):
            return api_error('Invalid tool path', 400)
    except Exception:
        return api_error('Invalid tool', 400)

    # Get optional arguments from request body
    data = request.get_json() or {}
    args_string = data.get('args', '').strip()
    try:
        timeout_seconds = max(1, min(int(data.get('timeout', 300)), 600))  # Max 10 minutes
    except (TypeError, ValueError):
        return api_error('timeout must be a number of seconds', 400)

    # Parse arguments (split by whitespace, respecting quotes)
    import shlex
    try:
        args_list = shlex.split(args_string) if args_string else []
    except ValueError as e:
        return api_error(f'Invalid arguments: {str(e)}', 400)

    # Build command
    command = ['python3', str(tool_path)] + args_list

    try:
        # Run the tool and capture output
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            cwd=str(BASE_DIR)
        )

        # NOTE: `success` here reflects the tool process's own exit code, not
        # whether this API call succeeded — deliberately NOT api_success(),
        # since that would always force success:true regardless of returncode.
        return jsonify({
            'success': result.returncode == 0,
            'output': result.stdout,
            'error': result.stderr,
            'returnCode': result.returncode,
            'command': ' '.join(command)
        })
    except subprocess.TimeoutExpired:
        return api_error(f'Tool execution timed out ({timeout_seconds}s limit)', 408)
    except Exception as e:
        return api_error(str(e), 500)


# ==================== Database Connection Cleanup ====================

@app.teardown_request
def _cleanup_db_transaction(exc=None):
    """Roll back a stray open transaction on this thread's DB connection at
    the end of every request. Without this, a write that hits an expected,
    internally-handled error (e.g. a UNIQUE constraint on a duplicate
    username) leaves its implicit transaction open — and the write lock it
    holds — for the lifetime of the thread, silently blocking every future
    write across the whole app. Runs regardless of whether the request itself
    raised, since the vulnerable case is exactly one where it didn't."""
    rollback_stray_transaction()


# ==================== Security Headers Middleware ====================

@app.after_request
def add_security_headers(response):
    """Add security headers to all responses for production hardening"""
    # Prevent clickjacking attacks.
    response.headers['X-Frame-Options'] = 'DENY'
    
    # Prevent MIME-sniffing vulnerabilities
    response.headers['X-Content-Type-Options'] = 'nosniff'
    
    # Enable XSS protection for legacy browsers
    response.headers['X-XSS-Protection'] = '1; mode=block'
    
    # Strict Transport Security (HSTS) - enforce HTTPS in production
    if os.environ.get('FLASK_ENV') != 'development' and request.is_secure:
        response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    
    # Content Security Policy - restrictive default, adjust for your needs
    response.headers['Content-Security-Policy'] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdn.socket.io https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob: https:; "
        "connect-src 'self' ws: wss:; "
        "font-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self';"
    )
    
    # Referrer Policy - prevent sensitive URL leakage
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    
    # Permissions Policy - disable unnecessary features
    response.headers['Permissions-Policy'] = 'geolocation=(), microphone=(), camera=()'
    
    return response


# ==================== WebSocket Events ====================

# ==================== Background Job Queue API ====================

def can_access_job(job):
    """A user may see a job if they are admin, created it, or own its server."""
    user_id, user = get_current_user()
    if not user:
        return False
    if user_manager.user_has_permission(user, 'servers.access.all'):
        return True
    if job.get('createdBy') == user_id:
        return True
    sid = job.get('serverId')
    if sid and can_access_server(sid):
        return True
    return False


@app.route('/api/jobs', methods=['GET'])
@limiter.limit(POLLED_READ_LIMIT)
@login_required
def list_jobs_route():
    """List background jobs visible to the current user (admins see all)."""
    user_id, user = get_current_user()
    is_admin = group_manager.is_admin_group(user.get('groupId'))
    owned_server_ids = []
    if not is_admin:
        owned_server_ids = [
            r['id'] for r in get_db().execute(
                'SELECT id FROM servers WHERE owner=?', (user_id,)
            ).fetchall()
        ]
    jobs = job_manager.list_jobs(is_admin=is_admin, user_id=user_id,
                                 owned_server_ids=owned_server_ids)
    return api_success(jobs=jobs)


@app.route('/api/jobs/<job_id>', methods=['GET'])
@limiter.limit(POLLED_READ_LIMIT)
@login_required
def get_job_route(job_id):
    """Poll a single job's status (Socket.IO is the primary push channel)."""
    job = job_manager.get_job(job_id)
    if not job:
        return api_error('Job not found', 404)
    if not can_access_job(job):
        return api_error('Access denied', 403)
    return api_success(job=job)


@app.route('/api/jobs/<job_id>/cancel', methods=['POST'])
@login_required
def cancel_job_route(job_id):
    """Request cooperative cancellation of an active job."""
    job = job_manager.get_job(job_id)
    if not job:
        return api_error('Job not found', 404)
    if not can_access_job(job):
        return api_error('Access denied', 403)
    cancelled = job_manager.cancel(job_id)
    if not cancelled:
        return api_error('Job is not active', 400)
    return api_success()


@app.route('/api/jobs/<job_id>', methods=['DELETE'])
@login_required
def dismiss_job_route(job_id):
    """Remove a finished job from the list (and delete its temp artifact)."""
    job = job_manager.get_job(job_id)
    if not job:
        return api_error('Job not found', 404)
    if not can_access_job(job):
        return api_error('Access denied', 403)
    if job['status'] in JobManager.ACTIVE_STATUSES:
        return api_error('Cannot dismiss an active job; cancel it first', 400)
    # Clean up any prepared zip artifact.
    tmp = JOBS_TMP_DIR / f'{job_id}.zip'
    try:
        if tmp.exists():
            tmp.unlink()
    except Exception:
        pass
    conn = get_db()
    conn.execute('DELETE FROM jobs WHERE id=?', (job_id,))
    conn.commit()
    return api_success()


@app.route('/api/jobs/<job_id>/download', methods=['GET'])
@login_required
def download_job_route(job_id):
    """Download the artifact produced by a completed zip_download job."""
    job = job_manager.get_job(job_id)
    if not job:
        return api_error('Job not found', 404)
    if not can_access_job(job):
        return api_error('Access denied', 403)
    if job['type'] != 'zip_download' or job['status'] != 'completed':
        return api_error('No downloadable artifact for this job', 400)
    tmp = JOBS_TMP_DIR / f'{job_id}.zip'
    if not tmp.exists():
        return api_error('Artifact no longer available', 404)
    download_name = (job.get('result') or {}).get('filename', 'download.zip')
    return send_file(tmp, as_attachment=True, download_name=download_name,
                     mimetype='application/zip')


def _accessible_server_ids(user, user_id):
    """Return the server ids the user may access (admin-all ∨ owner ∨ group-share).

    Mirrors can_access_server() but in bulk, for deciding which 'server_<id>'
    realtime rooms a socket client should join."""
    if user_manager.user_has_permission(user, 'servers.access.all'):
        return [s.get('id') for s in server_manager.get_servers_list()]
    gid = user.get('groupId')
    ids = []
    for s in server_manager.get_servers_list():
        sid = s.get('id')
        if s.get('owner') == user_id:
            ids.append(sid)
        elif gid and gid in group_manager.get_server_group_ids(sid):
            ids.append(sid)
    return ids


def _resync_user_rooms(user_id):
    """Re-validate a connected user's realtime room memberships against their
    current permissions, dropping any server/admin/stats room they're no
    longer entitled to. Room membership is otherwise only set at connect
    time, so without this an admin revoking a user's access (unsharing a
    server, editing group permissions, reassigning a user's group) would
    leave that live socket receiving console/status output until it happens
    to reconnect. Call after any admin action that can shrink access."""
    with _user_sockets_lock:
        sids = list(_user_sockets.get(user_id, ()))
    if not sids:
        return
    user = user_manager.get_user(user_id)
    allowed_servers = set(_accessible_server_ids(user, user_id)) if user else set()
    is_admin = bool(user) and group_manager.is_admin_group(user.get('groupId'))
    can_view_stats = bool(user) and user_manager.user_has_permission(user, 'panel.stats.view')
    for sid in sids:
        for server_id in server_manager.get_all_server_ids():
            if server_id not in allowed_servers:
                leave_room(f'server_{server_id}', sid=sid, namespace='/')
        if not is_admin:
            leave_room('admins', sid=sid, namespace='/')
        if not can_view_stats:
            leave_room('stats_viewers', sid=sid, namespace='/')


def _resync_all_connected_rooms():
    """Resync every currently-connected user's rooms. Use after a change
    whose blast radius isn't limited to a single user (group permission
    edits, group deletion, server re-sharing)."""
    with _user_sockets_lock:
        user_ids = list(_user_sockets.keys())
    for uid in user_ids:
        _resync_user_rooms(uid)


@socketio.on('connect')
def handle_connect():
    """Handle client connection"""
    # Check if user is authenticated — through get_current_user(), so a
    # revoked or stale session is refused here exactly as it is over HTTP.
    if get_current_user()[1] is None:
        return False  # Reject connection
    # Join per-user (and, for admins, an 'admins') room so background job events
    # can be pushed only to the relevant clients.
    user_id = session['user_id']
    join_room(f'user_{user_id}')
    user = user_manager.get_user(user_id)
    if user and group_manager.is_admin_group(user.get('groupId')):
        join_room('admins')
    # Join a room for host-level stats (CPU/RAM/disk) so stats_update only
    # reaches clients permitted to view them — same permission that gates the
    # HTTP /api/stats/* routes — instead of broadcasting to every connection.
    if user and user_manager.user_has_permission(user, 'panel.stats.view'):
        join_room('stats_viewers')
    # Join a room per accessible server so live console/status (emitted via
    # ServerInstance._broadcast to 'server_<id>') reaches this client for every
    # server it may access — including the dashboard's multi-server status list —
    # without leaking servers it cannot access.
    if user:
        for server_id in _accessible_server_ids(user, user_id):
            join_room(f'server_{server_id}')
    with _user_sockets_lock:
        _user_sockets[user_id].add(request.sid)
    print(f'Client connected to WebSocket (user: {session.get("username", "unknown")})')

@socketio.on('disconnect')
def handle_disconnect():
    """Handle client disconnection"""
    with _socket_rate_lock:
        for key in [k for k in _socket_rate_hits if k[0] == request.sid]:
            del _socket_rate_hits[key]
    user_id = session.get('user_id')
    if user_id:
        with _user_sockets_lock:
            _user_sockets[user_id].discard(request.sid)
            if not _user_sockets[user_id]:
                del _user_sockets[user_id]
    print('Client disconnected from WebSocket')

@socketio.on('command')
def handle_command(data):
    """Handle command from client"""
    # Verify user is authenticated
    if get_current_user()[1] is None:
        emit('message', {'type': 'error', 'data': 'Not authenticated\n'})
        return

    if _socket_rate_limited('command', SOCKET_COMMAND_RATE_LIMIT, SOCKET_COMMAND_RATE_WINDOW):
        emit('message', {'type': 'error', 'data': 'Rate limit exceeded — slow down.\n'})
        return

    server_id = data.get('serverId')
    command = data.get('command', '')

    if server_id:
        # Check if user has access to this server
        user = user_manager.get_user(session['user_id'])
        if not user:
            emit('message', {'type': 'error', 'data': 'User not found\n'})
            return
        
        server_config = server_manager.get_server_config(server_id)
        if not server_config:
            emit('message', {'type': 'error', 'data': 'Server not found\n'})
            return
        
        # Check access: admin can access all, users can only access owned servers
        if not user_manager.user_has_permission(user, 'servers.access.all') and server_config.get('owner') != session['user_id'] and user.get('groupId') not in group_manager.get_server_group_ids(server_id):
            emit('message', {'type': 'error', 'data': 'Access denied\n'})
            return
        
        success, message = server_manager.send_command(server_id, command)
        if not success:
            emit('message', {'type': 'error', 'data': f'{message}\n', 'serverId': server_id})

@socketio.on('subscribe')
def handle_subscribe(data):
    """Subscribe to a server's output"""
    # Verify user is authenticated
    if get_current_user()[1] is None:
        return

    if _socket_rate_limited('subscribe', SOCKET_SUBSCRIBE_RATE_LIMIT, SOCKET_SUBSCRIBE_RATE_WINDOW):
        return

    server_id = data.get('serverId')
    if server_id:
        # Check if user has access to this server
        user = user_manager.get_user(session['user_id'])
        if not user:
            return
        
        server_config = server_manager.get_server_config(server_id)
        if not server_config:
            return
        
        # Check access
        if not user_manager.user_has_permission(user, 'servers.access.all') and server_config.get('owner') != session['user_id'] and user.get('groupId') not in group_manager.get_server_group_ids(server_id):
            return

        # Join this server's realtime room so live output reaches the client.
        # (connect already joins accessible servers; this covers ones created
        # after connect, e.g. a server the user just made.)
        join_room(f'server_{server_id}')

        instance = server_manager.servers.get(server_id)
        if instance:
            # Only send recent output if server is running to avoid stale log spam
            if instance.is_running():
                for line in instance.get_recent_output():
                    emit('message', {'type': 'output', 'data': line, 'serverId': server_id})
            
            # Always send current status
            emit('message', {'type': 'status', 'running': instance.is_running(), 'serverId': server_id})


def parse_arguments():
    """Parse command line arguments"""
    parser = argparse.ArgumentParser(
        description='MServer - Minecraft Server Management System',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''
Examples:
  # Run the server (default)
  python server.py
  
  # Run on a custom port
  python server.py --port 8080
        '''
    )
    
    parser.add_argument(
        '--port',
        type=int,
        default=PORT,
        help=f'Port to run the server on (default: {PORT})'
    )
    
    parser.add_argument(
        '--host',
        type=str,
        default='0.0.0.0',
        help='Host address to bind to (default: 0.0.0.0)'
    )
    
    return parser.parse_args()


def _graceful_shutdown(signum=None, frame=None):
    """
    Gracefully stop all running Minecraft servers before the process exits.
    Called on SIGTERM (systemd stop/restart) and at Python interpreter exit.
    Sends the 'stop' command to each server and waits up to 60 seconds for
    them to save and shut down before allowing the process to end.
    """
    server_manager.shutting_down = True
    stats_manager.stop()

    running_ids = [
        sid for sid, inst in list(server_manager.servers.items())
        if inst.is_running()
    ]

    if running_ids:
        print(f"[Shutdown] Stopping {len(running_ids)} Minecraft server(s) gracefully...")
        for server_id in running_ids:
            try:
                inst = server_manager.servers.get(server_id)
                if inst and inst.is_running():
                    cfg = server_manager.get_server_config(server_id)
                    name = cfg.get('name', server_id) if cfg else server_id
                    print(f"[Shutdown] Sending stop to '{name}' ({server_id})")
                    inst._intentional_stop = True
                    inst.send_command('stop')
            except Exception as e:
                print(f"[Shutdown] Error stopping {server_id}: {e}")

        # Wait up to 60 seconds for all servers to stop
        deadline = time.time() + 60
        while time.time() < deadline:
            if not any(
                inst.is_running()
                for inst in list(server_manager.servers.values())
            ):
                break
            time.sleep(1)

        # Force-kill anything still alive
        for server_id, inst in list(server_manager.servers.items()):
            if inst.is_running():
                cfg = server_manager.get_server_config(server_id)
                name = cfg.get('name', server_id) if cfg else server_id
                print(f"[Shutdown] Force-killing '{name}' ({server_id}) after timeout")
                try:
                    inst.process.kill()
                    inst.process.wait()
                except Exception:
                    pass

        print("[Shutdown] All servers stopped.")

    if signum is not None:
        # Exit cleanly when invoked as a signal handler
        os._exit(0)


# Register graceful shutdown for normal interpreter exit (e.g. gunicorn reload)
atexit.register(_graceful_shutdown)

# Register for SIGTERM (systemd stop) and SIGINT (Ctrl-C)
signal.signal(signal.SIGTERM, _graceful_shutdown)
signal.signal(signal.SIGINT, _graceful_shutdown)


def run_server(host='0.0.0.0', port=3000):
    """Run the MServer server"""
    _is_dev = os.environ.get('FLASK_ENV', 'production') == 'development'
    _cors_display = os.environ.get('CORS_ORIGINS', '').strip()
    if _cors_display in ('', '*'):
        _cors_display = 'same-origin only'
    _cookie_secure = SESSION_COOKIE_SECURE_MODE == 'true'

    print('=' * 60)
    print('MServer')
    print('=' * 60)
    print(f'Web Interface: http{"s" if _cookie_secure else ""}://localhost:{port}')
    print(f'Listening on:  {host}:{port}')
    print(f'Environment:   {"development" if _is_dev else "production"}')
    print(f'CORS origins:  {_cors_display}')
    print(f'Secure cookie: {SESSION_COOKIE_SECURE_MODE}')
    if SESSION_COOKIE_SECURE_MODE == 'false':
        print('  ⚠️  SESSION_COOKIE_SECURE is False. Set SESSION_COOKIE_SECURE=true in .env when using HTTPS.')
    if user_manager.needs_setup():
        print('ℹ️  No admin account configured yet.')
        print('    Open the panel in a browser to create the first admin (first-run setup).')
    if not _is_dev:
        print()
        print('  ℹ️  The built-in server is suitable for production with moderate')
        print('     concurrent users. For higher loads, consider using gunicorn:')
        print('       gunicorn -w 1 --threads 100 -b 0.0.0.0:3000 "server:app"')
    print('=' * 60)

    # allow_unsafe_werkzeug=True is required when running under Werkzeug's dev
    # server (threading mode). In production we still allow it so that
    # `python server.py` works for simple deployments, but print the notice
    # above encouraging gunicorn for exposed instances.
    socketio.run(app, host=host, port=port, debug=_is_dev, allow_unsafe_werkzeug=True)


if __name__ == '__main__':
    args = parse_arguments()

    run_server(host=args.host, port=args.port)
