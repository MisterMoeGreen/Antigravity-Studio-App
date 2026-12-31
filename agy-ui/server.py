#!/data/data/com.termux/files/usr/bin/python3
"""
Antigravity Mobile UI Backend Daemon (agy-web)
Target Environment: Android ARM64 | Termux Python 3.14.6
"""

from __future__ import annotations

import asyncio
import base64
from collections import defaultdict
import datetime
import hashlib
import io
import ipaddress
import json
import logging
import mimetypes
import os
import re
import select
import shutil
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import unicodedata
import zipfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import Any, Optional

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import httpx
import websockets
from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.http11 import Request, Response, parse_line, parse_headers

# Monkeypatch websockets Request.parse to support arbitrary HTTP methods, chunked bodies, and bounded body sizes
_orig_request_parse = Request.parse
MAX_REQUEST_BODY_SIZE = 16 * 1024 * 1024

@classmethod
def _patched_request_parse(cls, read_line):
    try:
        request_line = yield from parse_line(read_line)
    except EOFError as exc:
        raise EOFError("connection closed while reading HTTP request line") from exc
    try:
        method, raw_path, protocol = request_line.split(b" ", 2)
    except ValueError:
        raise ValueError("invalid HTTP request line") from None
    path = raw_path.decode("ascii", "surrogateescape")
    headers = yield from parse_headers(read_line)

    body = b""
    reader = getattr(read_line, "__self__", None)
    cl = headers.get("Content-Length")
    te = headers.get("Transfer-Encoding", "").lower()

    if cl:
        try:
            length = int(cl)
            if 0 < length <= MAX_REQUEST_BODY_SIZE:
                if reader and hasattr(reader, "read_exact"):
                    body_bytes = yield from reader.read_exact(length)
                    body = bytes(body_bytes)
        except Exception:
            pass
    elif te == "chunked" and reader and hasattr(reader, "read_exact"):
        try:
            chunks = []
            total_size = 0
            while total_size < MAX_REQUEST_BODY_SIZE:
                size_line = yield from parse_line(read_line)
                chunk_size = int(size_line.split(b";")[0].strip(), 16)
                if chunk_size == 0:
                    yield from parse_line(read_line)
                    break
                chunk_data = yield from reader.read_exact(chunk_size)
                chunks.append(bytes(chunk_data))
                total_size += chunk_size
                yield from parse_line(read_line)
            body = b"".join(chunks)
        except Exception:
            pass

    req = cls(path, headers)
    req.method = method.decode("ascii", "replace").upper()
    req.body = body
    return req

Request.parse = _patched_request_parse

# ---------------------------------------------------------------------------
# Configuration & Constants
# ---------------------------------------------------------------------------

HOST = os.environ.get("AGY_WEB_HOST", "127.0.0.1")
PORT = int(os.environ.get("AGY_WEB_PORT", "8081"))

HOME_DIR = Path(os.environ.get("HOME", "/data/data/com.termux/files/home"))
AGY_BIN = Path(os.environ.get("AGY_BIN", "/data/data/com.termux/files/usr/bin/agy"))
GEMINI_DIR = HOME_DIR / ".gemini" / "antigravity-cli"
SUMMARIES_DB = GEMINI_DIR / "conversation_summaries.db"
CONVERSATIONS_DIR = GEMINI_DIR / "conversations"
BRAIN_DIR = GEMINI_DIR / "brain"
ANNOTATIONS_DIR = GEMINI_DIR / "annotations"
CACHE_DIR = GEMINI_DIR / "cache"
CONV_METADATA_JSON = CACHE_DIR / "conversation_metadata.json"
APP_SETTINGS_FILE = GEMINI_DIR / "app_settings.json"

TMP_DIR = Path(os.environ.get("TMPDIR", "/data/data/com.termux/files/usr/tmp"))
AUTH_TOKEN_FILE = TMP_DIR / ".auth_token"
PID_FILE = TMP_DIR / "server.pid"
try:
    PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
except Exception:
    pass
AUTH_TOKEN = os.environ.get("AGY_AUTH_TOKEN")
if not AUTH_TOKEN and AUTH_TOKEN_FILE.exists():
    try:
        AUTH_TOKEN = AUTH_TOKEN_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        pass
if not AUTH_TOKEN:
    AUTH_TOKEN = secrets.token_urlsafe(32)
    try:
        AUTH_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        AUTH_TOKEN_FILE.write_text(AUTH_TOKEN, encoding="utf-8")
        os.chmod(str(AUTH_TOKEN_FILE), 0o600)
    except Exception:
        pass


def is_valid_local_origin(origin: Optional[str]) -> bool:
    """
    Validates that the Origin header (if provided) is strictly from localhost/127.0.0.1.
    Prevents Cross-Site WebSocket Hijacking (CSWSH) and unauthorized cross-origin requests.
    """
    if not origin:
        return True  # Non-browser clients or same-origin direct requests may omit Origin
    origin_clean = origin.strip().lower()
    return bool(re.match(r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$", origin_clean))


def is_request_authorized(request: Request) -> bool:
    """
    Verifies that the incoming request contains the valid local session auth token.
    Supports ?auth=<token> query parameter, X-Agy-Auth header, or Authorization: Bearer <token>.
    """
    if not AUTH_TOKEN:
        return True

    # 1. Check query parameter ?auth=...
    raw_path = request.path
    if "?" in raw_path:
        qs = raw_path.split("?", 1)[1]
        params = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
        if params.get("auth") == AUTH_TOKEN:
            return True

    # 2. Check X-Agy-Auth or X-Auth-Token header
    if request.headers.get("X-Agy-Auth") == AUTH_TOKEN or request.headers.get("X-Auth-Token") == AUTH_TOKEN:
        return True

    # 3. Check Authorization header
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        if auth_header[7:].strip() == AUTH_TOKEN:
            return True

    return False


def _clean_glibc_env(extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    """Return a copy of os.environ without Bionic LD_PRELOAD for Glibc / container subprocesses."""
    env = dict(os.environ)
    env.pop("LD_PRELOAD", None)
    if extra:
        env.update(extra)
    return env


def _clean_cli_subprocess_env(extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    """Return sanitized env for short-lived `agy` CLI utility commands (no LD_PRELOAD or server tokens)."""
    env = _clean_glibc_env()
    for secret_key in ("AGY_AUTH_TOKEN", "AGY_MASTER_KEY", "AGY_VAULT_PORT"):
        env.pop(secret_key, None)
    if extra:
        env.update(extra)
    return env


def _format_quota_reset(reset_time: str) -> str:
    """Format an ISO-8601 UTC quota reset timestamp into a concise countdown + UTC label."""
    rt = (reset_time or "").strip()
    if not rt:
        return "Full / N/A"
    try:
        from datetime import datetime, timezone
        norm = rt[:-1] + "+00:00" if rt.endswith("Z") else rt
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now_dt = datetime.now(timezone.utc)
        delta_sec = int((dt - now_dt).total_seconds())
        utc_str = dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        if delta_sec <= 0:
            return f"soon ({utc_str})"
        days, rem = divmod(delta_sec, 86400)
        hours, rem = divmod(rem, 3600)
        mins = max(1, rem // 60)
        if days > 0:
            return f"in {days}d {hours}h ({utc_str})"
        if hours > 0:
            return f"in {hours}h {mins}m ({utc_str})"
        return f"in {mins}m ({utc_str})"
    except Exception:
        return rt.replace("T", " ").replace("Z", " UTC")


_last_oauth_hydrate_miss_ts: float = 0.0
OAUTH_VAULT_KEY = "__AGY_GOOGLE_OAUTH__"
OAUTH_TOKEN_FILENAME = "antigravity-oauth-token"
OAUTH_UNIFIED_TOKEN_FILENAME = "antigravity-oauth-token-unified"
OAUTH_UNIFIED_SESSION_FLAG = "antigravity-oauth-token-unified-session"
OAUTH_ALL_FILENAMES = (
    OAUTH_TOKEN_FILENAME,
    OAUTH_UNIFIED_TOKEN_FILENAME,
    OAUTH_UNIFIED_SESSION_FLAG,
)
_last_synced_oauth_sha256: Optional[str] = None


def _find_active_oauth_token_file(gemini_dir: Path) -> tuple[Optional[Path], bool]:
    """Locates the active OAuth token file inside gemini_dir.
    Supports both agy >= 1.6.7 unified OAuth (`antigravity-oauth-token-unified` +
    `antigravity-oauth-token-unified-session`) and legacy `antigravity-oauth-token`.
    Returns (path, is_unified).
    """
    unified_tok = gemini_dir / OAUTH_UNIFIED_TOKEN_FILENAME
    unified_flag = gemini_dir / OAUTH_UNIFIED_SESSION_FLAG
    if unified_tok.exists() and unified_flag.exists():
        return unified_tok, True
    legacy_tok = gemini_dir / OAUTH_TOKEN_FILENAME
    if legacy_tok.exists():
        return legacy_tok, False
    if unified_tok.exists():
        return unified_tok, True
    return None, False


def _has_valid_oauth_in_dir(gemini_dir: Path) -> tuple[Optional[Path], bool, Optional[str]]:
    """Checks for a structurally valid OAuth token file in gemini_dir."""
    tok_path, is_unified = _find_active_oauth_token_file(gemini_dir)
    if tok_path is None or not tok_path.exists():
        return None, False, None
    try:
        st = tok_path.stat()
        if st.st_size < 50:
            return None, False, None
        raw_tok = tok_path.read_text(encoding="utf-8")
        if len(raw_tok.strip()) < 50:
            return None, False, None
        data = json.loads(raw_tok)
        if _is_valid_oauth_payload_dict(data):
            return tok_path, is_unified, raw_tok
    except Exception:
        pass
    return None, False, None


def _is_valid_oauth_payload_dict(data: Any) -> bool:
    """Checks structure and non-expiry of a decoded OAuth credential JSON object."""
    if not isinstance(data, dict):
        return False
    tok = data.get("token")
    nested = tok if isinstance(tok, dict) else {}
    has_refresh = bool(data.get("refresh_token") or nested.get("refresh_token"))
    has_token = bool(
        has_refresh
        or data.get("access_token")
        or nested.get("access_token")
        or nested.get("token")
        or (isinstance(tok, str) and tok)
    )
    if not has_token:
        return False

    if not has_refresh:
        for obj in (nested, data):
            if "expires_at" in obj and float(obj["expires_at"]) < time.time():
                return False
    return True


def is_oauth_token_valid() -> bool:
    """
    Evaluates whether a valid Google OAuth credential token exists on disk
    (supports both unified and legacy agy OAuth token files).
    Enforces existence, minimum file geometry (>50 bytes), JSON syntax, and expiry.
    """
    tok_file, _is_unified = _find_active_oauth_token_file(GEMINI_DIR)
    if (
        tok_file is None
        and os.environ.get("AGY_VAULT_PORT")
        and (time.time() - _last_oauth_hydrate_miss_ts) > 5.0
    ):
        hydrate_google_oauth_from_keystore()
        tok_file, _is_unified = _find_active_oauth_token_file(GEMINI_DIR)
    if tok_file is None or not tok_file.exists():
        return False
    try:
        st = tok_file.stat()
        if st.st_size < 50:
            return False
        data = json.loads(tok_file.read_text(encoding="utf-8"))
        return _is_valid_oauth_payload_dict(data)
    except Exception:
        return False


def get_google_account_info() -> dict[str, Any]:
    """
    Returns non-secret metadata for the currently authenticated Google account
    (authenticated status, email, auth_method) without ever exposing raw tokens.
    """
    api_key_auth = has_non_oauth_auth()
    if not is_oauth_token_valid():
        return {"authenticated": False, "email": None, "auth_method": None, "api_key_auth": api_key_auth}

    token_file, _is_unified = _find_active_oauth_token_file(GEMINI_DIR)
    email: Optional[str] = None
    auth_method: Optional[str] = None
    try:
        data = json.loads(token_file.read_text(encoding="utf-8")) if token_file else {}
        tok = data.get("token") if isinstance(data.get("token"), dict) else {}
        raw_email = data.get("id_token_email") or data.get("email") or tok.get("id_token_email") or tok.get("email")
        id_tok = data.get("id_token") or tok.get("id_token")
        if isinstance(raw_email, str) and raw_email.strip():
            email = raw_email.strip()
        elif isinstance(id_tok, str) and id_tok.count(".") == 2:
            import base64
            payload_b64 = id_tok.split(".")[1]
            payload_b64 += "=" * (-len(payload_b64) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8", "ignore"))
            if isinstance(claims.get("email"), str) and claims["email"].strip():
                email = claims["email"].strip()
        raw_method = data.get("auth_method") or tok.get("auth_method")
        if isinstance(raw_method, str) and raw_method.strip():
            auth_method = raw_method.strip()
    except Exception:
        pass
    return {"authenticated": True, "email": email, "auth_method": auth_method, "api_key_auth": api_key_auth}


def has_non_oauth_auth() -> bool:
    """Returns True when GEMINI_API_KEY or AGY_ADC_AUTH is explicitly configured."""
    if os.environ.get("GEMINI_API_KEY", "").strip():
        return True
    if os.environ.get("AGY_ADC_AUTH", "").strip().lower() in ("1", "true", "yes"):
        return True
    try:
        active_keys = get_active_api_keys()
        if str(active_keys.get("GEMINI_API_KEY") or "").strip():
            return True
    except Exception:
        pass
    return False


def is_any_auth_configured() -> bool:
    """Fast hot-path check allowing turns via Google OAuth, GEMINI_API_KEY, or AGY_ADC_AUTH."""
    return is_oauth_token_valid() or has_non_oauth_auth()


async def refresh_google_account_status() -> dict[str, Any]:
    """Queries `agy login --status` (5s timeout) and merges with local OAuth metadata."""
    info = get_google_account_info()
    api_key_auth = has_non_oauth_auth()
    info["api_key_auth"] = api_key_auth
    try:
        proc = await asyncio.create_subprocess_exec(
            os.environ.get("AGY_BIN", str(AGY_BIN)),
            "login",
            "--status",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_clean_cli_subprocess_env(),
        )
        stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        out_str = (stdout or b"").decode("utf-8", "ignore").strip()
        if proc.returncode == 0:
            info["authenticated"] = True
            if not info.get("email") and out_str:
                m = re.search(r"Signed in as\s+([^\s(]+)", out_str)
                if m:
                    info["email"] = m.group(1).strip()
        elif proc.returncode == 1:
            info["authenticated"] = False
            info["email"] = None
    except Exception as exc:
        logger.debug("agy login --status fallback to local metadata: %s", exc)
    return info


def wipe_file_zero_fill(path: Path) -> bool:
    """Overwrites an internal credential file with zero bytes and unlinks it."""
    try:
        if not path.exists():
            return True
        size = path.stat().st_size
        if 0 < size <= 1024 * 1024:
            with open(path, "r+b") as f:
                f.write(b"\x00" * size)
                f.flush()
                os.fsync(f.fileno())
        path.unlink()
        return True
    except Exception as exc:
        logger.warning("Failed wiping %s: %s", path.name, exc)
        return False


def sync_google_oauth_to_keystore(force: bool = False) -> bool:
    """Persists the runtime OAuth token file (unified or legacy) into Android KeystoreVault if changed."""
    global _last_synced_oauth_sha256, _last_oauth_hydrate_miss_ts
    if not os.environ.get("AGY_VAULT_PORT"):
        return False
    token_file, is_unified, raw_text = _has_valid_oauth_in_dir(GEMINI_DIR)
    if not token_file or not raw_text:
        return False
    try:
        if is_unified:
            flag_path = GEMINI_DIR / OAUTH_UNIFIED_SESSION_FLAG
            try:
                flag_text = flag_path.read_text(encoding="utf-8") if flag_path.exists() else "1"
            except Exception:
                flag_text = "1"
            vault_payload = json.dumps(
                {
                    "__agy_oauth_format__": "unified",
                    "token_raw": raw_text,
                    "session_flag": flag_text,
                },
                separators=(",", ":"),
            )
        else:
            vault_payload = raw_text
        digest = hashlib.sha256(vault_payload.encode("utf-8")).hexdigest()
        if not force and digest == _last_synced_oauth_sha256:
            return True
        res = query_keystore_vault(
            "save_key",
            name=OAUTH_VAULT_KEY,
            value=vault_payload,
            description="Google Antigravity CLI OAuth Token",
        )
        if res.get("status") == "ok":
            _last_synced_oauth_sha256 = digest
            _last_oauth_hydrate_miss_ts = 0.0
            return True
    except Exception as exc:
        logger.debug("sync_google_oauth_to_keystore failed: %s", exc)
    return False


def hydrate_google_oauth_from_keystore() -> bool:
    """Restores the OAuth token (unified or legacy) from KeystoreVault into 0600 runtime storage."""
    global _last_synced_oauth_sha256, _last_oauth_hydrate_miss_ts
    if not os.environ.get("AGY_VAULT_PORT"):
        return False
    existing_tok, _is_u, _raw = _has_valid_oauth_in_dir(GEMINI_DIR)
    if existing_tok is not None:
        return sync_google_oauth_to_keystore()
    try:
        res = query_keystore_vault("get_key", name=OAUTH_VAULT_KEY)
        if res.get("status") != "ok":
            _last_oauth_hydrate_miss_ts = time.time()
            return False
        val = res.get("value")
        if isinstance(val, str) and len(val.strip()) >= 50:
            data = json.loads(val)
            if isinstance(data, dict) and data.get("__agy_oauth_format__") == "unified":
                raw_inner = data.get("token_raw")
                if isinstance(raw_inner, str) and len(raw_inner.strip()) >= 50:
                    parsed_inner = json.loads(raw_inner)
                    if _is_valid_oauth_payload_dict(parsed_inner):
                        GEMINI_DIR.mkdir(parents=True, exist_ok=True)
                        os.chmod(str(GEMINI_DIR), 0o700)
                        atomic_write_secure(str(GEMINI_DIR / OAUTH_UNIFIED_TOKEN_FILENAME), raw_inner, mode=0o600)
                        flag_val = str(data.get("session_flag") or "1")
                        atomic_write_secure(str(GEMINI_DIR / OAUTH_UNIFIED_SESSION_FLAG), flag_val, mode=0o600)
                        _last_synced_oauth_sha256 = hashlib.sha256(val.encode("utf-8")).hexdigest()
                        _last_oauth_hydrate_miss_ts = 0.0
                        return True
            elif _is_valid_oauth_payload_dict(data):
                GEMINI_DIR.mkdir(parents=True, exist_ok=True)
                os.chmod(str(GEMINI_DIR), 0o700)
                atomic_write_secure(str(GEMINI_DIR / OAUTH_TOKEN_FILENAME), val, mode=0o600)
                _last_synced_oauth_sha256 = hashlib.sha256(val.encode("utf-8")).hexdigest()
                _last_oauth_hydrate_miss_ts = 0.0
                return True
        _last_oauth_hydrate_miss_ts = time.time()
    except Exception as exc:
        _last_oauth_hydrate_miss_ts = time.time()
        logger.debug("hydrate_google_oauth_from_keystore failed: %s", exc)
    return False


def emit_native_notif_event(payload: dict) -> None:
    """Emit structured event to AgyForegroundService stdout pipe for background-safe notifications (ARGON-V15-01)."""
    try:
        sys.stdout.write(f"__AGY_NOTIFY__:{json.dumps(payload, ensure_ascii=False)}\n")
        sys.stdout.flush()
    except Exception:
        pass


APP_SETTINGS_LOCK = threading.RLock()


def load_app_settings() -> dict[str, Any]:
    with APP_SETTINGS_LOCK:
        if APP_SETTINGS_FILE.exists():
            try:
                return json.loads(APP_SETTINGS_FILE.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}


def save_app_settings(settings: dict[str, Any]) -> None:
    with APP_SETTINGS_LOCK:
        try:
            cur = load_app_settings()
            cur.update(settings)
            APP_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_secure(str(APP_SETTINGS_FILE), json.dumps(cur, indent=2) + "\n", mode=0o600)
        except Exception as exc:
            logger.warning("Failed saving app_settings.json: %s", exc)


def update_app_settings(mutator: Any) -> dict[str, Any]:
    """Atomically read-modify-write app_settings.json under APP_SETTINGS_LOCK."""
    with APP_SETTINGS_LOCK:
        cur = load_app_settings()
        mutator(cur)
        try:
            APP_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_secure(str(APP_SETTINGS_FILE), json.dumps(cur, indent=2) + "\n", mode=0o600)
        except Exception as exc:
            logger.warning("Failed updating app_settings.json: %s", exc)
        return cur


_UNSET = object()


def _is_valid_session_cid(cid: Optional[str]) -> bool:
    s = (cid or "").strip()
    return bool(s) and s not in ("default", "null", "undefined") and not s.startswith("session-")


def _set_session_config_entry(
    cur: dict[str, Any],
    cid: str,
    *,
    model: Optional[str] = None,
    mode: Optional[str] = None,
    effort: Any = _UNSET,
    max_entries: int = 200,
) -> dict[str, Any]:
    sc = dict(cur.get("session_configs") or {})
    entry = dict(sc.get(cid) or {})
    if model is not None:
        entry["model"] = model
    if mode is not None:
        entry["mode"] = mode
    if effort is not _UNSET:
        entry["effort"] = effort
    entry["updated_at"] = int(time.time())
    sc[cid] = entry
    if len(sc) > max_entries:
        sorted_keys = sorted(
            sc.keys(),
            key=lambda k: int((sc.get(k) or {}).get("updated_at") or 0) if isinstance(sc.get(k), dict) else 0,
        )
        for old_k in sorted_keys[: len(sc) - max_entries]:
            sc.pop(old_k, None)
    cur["session_configs"] = sc
    return entry


def get_persisted_session_config(cid: Optional[str]) -> dict[str, Any]:
    if not _is_valid_session_cid(cid):
        return {}
    clean_cid = str(cid).strip()
    sc = load_app_settings().get("session_configs")
    if isinstance(sc, dict):
        entry = sc.get(clean_cid)
        if isinstance(entry, dict):
            return dict(entry)
    return {}


def save_persisted_session_config(
    cid: Optional[str],
    *,
    model: Optional[str] = None,
    mode: Optional[str] = None,
    effort: Any = _UNSET,
    max_entries: int = 200,
) -> dict[str, Any]:
    if not _is_valid_session_cid(cid):
        return {}
    clean_cid = str(cid).strip()
    saved_entry: dict[str, Any] = {}

    def _mut(cur: dict[str, Any]) -> None:
        nonlocal saved_entry
        saved_entry = _set_session_config_entry(
            cur,
            clean_cid,
            model=model,
            mode=mode,
            effort=effort,
            max_entries=max_entries,
        )

    update_app_settings(_mut)
    return saved_entry


def _read_varint(stream: io.BytesIO) -> Optional[int]:
    val = 0
    shift = 0
    while True:
        b = stream.read(1)
        if not b:
            return None
        byte = b[0]
        val |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            break
        shift += 7
    return val


def _encode_varint(val: int) -> bytes:
    res = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            res.append(b | 0x80)
        else:
            res.append(b)
            break
    return bytes(res)


def _decode_proto_fields(data: bytes) -> list[tuple[int, int, Any]]:
    fields = []
    stream = io.BytesIO(data)
    while True:
        tag = _read_varint(stream)
        if tag is None:
            break
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val = _read_varint(stream)
            fields.append((field_num, wire_type, val))
        elif wire_type == 2:
            length = _read_varint(stream)
            content = stream.read(length or 0)
            fields.append((field_num, wire_type, content))
        elif wire_type == 1:
            fields.append((field_num, wire_type, stream.read(8)))
        elif wire_type == 5:
            fields.append((field_num, wire_type, stream.read(4)))
        else:
            break
    return fields


def _encode_proto_fields(fields: list[tuple[int, int, Any]]) -> bytes:
    out = bytearray()
    for field_num, wire_type, val in fields:
        tag = (field_num << 3) | wire_type
        out.extend(_encode_varint(tag))
        if wire_type == 0:
            out.extend(_encode_varint(val))
        elif wire_type == 2:
            out.extend(_encode_varint(len(val)))
            out.extend(val)
        elif wire_type in (1, 5):
            out.extend(val)
    return bytes(out)


def _patch_submessage_workspace(sub_bytes: bytes, new_ws_uri: str) -> bytes:
    sub_fields = _decode_proto_fields(sub_bytes)
    new_sub = []
    new_ws_encoded = new_ws_uri.encode("utf-8")
    for sfn, swt, sval in sub_fields:
        if sfn in (1, 2) and swt == 2:
            new_sub.append((sfn, swt, new_ws_encoded))
        else:
            new_sub.append((sfn, swt, sval))
    return _encode_proto_fields(new_sub)


def patch_trajectory_metadata_blob(blob_bytes: bytes, new_ws_uri: str) -> bytes:
    fields = _decode_proto_fields(blob_bytes)
    new_fields = []
    new_ws_encoded = new_ws_uri.encode("utf-8")
    for fn, wt, val in fields:
        if fn == 1 and wt == 2:
            try:
                new_sub = _patch_submessage_workspace(val, new_ws_uri)
                new_fields.append((fn, wt, new_sub))
            except Exception:
                new_fields.append((fn, wt, val))
        elif fn == 7 and wt == 2:
            new_fields.append((fn, wt, new_ws_encoded))
        else:
            new_fields.append((fn, wt, val))
    return _encode_proto_fields(new_fields)


def patch_raw_summary_workspace(data: bytes, new_ws_uri: str) -> bytes:
    fields = _decode_proto_fields(data)
    new_fields = []
    for fn, wt, val in fields:
        if fn in (9, 14) and wt == 2:
            try:
                new_sub = _patch_submessage_workspace(val, new_ws_uri)
                new_fields.append((fn, wt, new_sub))
            except Exception:
                new_fields.append((fn, wt, val))
        else:
            new_fields.append((fn, wt, val))
    return _encode_proto_fields(new_fields)

def patch_executor_metadata(data: bytes, new_ws_uri: str) -> bytes:
    """Rewrites the workspace URI (subfield 12) inside executor_metadata turn snapshots."""
    fields = _decode_proto_fields(data)
    new_fields = []
    new_ws_encoded = new_ws_uri.encode("utf-8")
    for fn, wt, val in fields:
        if wt == 2 and isinstance(val, (bytes, bytearray)):
            try:
                sub_fields = _decode_proto_fields(val)
                modified = False
                new_sub = []
                for sfn, swt, sval in sub_fields:
                    if sfn == 12 and swt == 2 and isinstance(sval, (bytes, bytearray)) and sval.startswith(b"file://"):
                        new_sub.append((sfn, swt, new_ws_encoded))
                        modified = True
                    else:
                        new_sub.append((sfn, swt, sval))
                if modified:
                    new_fields.append((fn, wt, _encode_proto_fields(new_sub)))
                    continue
            except Exception:
                pass
        new_fields.append((fn, wt, val))
    return _encode_proto_fields(new_fields)


APP_DIR = Path(__file__).resolve().parent
INDEX_HTML_PATH = APP_DIR / "index.html"
UPLOADS_DIR = APP_DIR / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_MODELS: list[dict[str, Any]] = []

VALID_MODES = ["default", "accept-edits", "plan"]
VALID_EFFORTS = ["low", "medium", "high", "xhigh", "max"]

_cached_agy_version: Optional[str] = None
_cached_agy_version_at: float = 0.0


def invalidate_agy_version_cache() -> None:
    global _cached_agy_version, _cached_agy_version_at
    _cached_agy_version = None
    _cached_agy_version_at = 0.0

def get_agy_version() -> str:
    global _cached_agy_version, _cached_agy_version_at
    now = time.time()
    if _cached_agy_version and (now - _cached_agy_version_at) < 20.0:
        return _cached_agy_version

    # 1. Ask the binary directly: agy --version
    try:
        agy_cmd = os.environ.get("AGY_BIN", str(AGY_BIN))
        res = subprocess.run(
            [agy_cmd, "--version"],
            capture_output=True,
            text=True,
            timeout=3,
            env=_clean_glibc_env(),
        )
        out = (res.stdout or res.stderr).strip()
        m = re.search(r"\b([0-9]+\.[0-9]+(?:\.[0-9]+)?)\b", out)
        if m:
            _cached_agy_version = m.group(1)
            _cached_agy_version_at = now
            return _cached_agy_version
    except Exception as exc:
        logger.warning("Error running agy --version: %s", exc)

    # 2. Check environment variable injected by Android container
    env_ver = os.environ.get("AGY_RUNTIME_VERSION")
    if env_ver:
        _cached_agy_version = env_ver.strip().lstrip("v")
        _cached_agy_version_at = now
        return _cached_agy_version

    # 3. Check cli.log if agy has written its startup header
    try:
        cli_log = GEMINI_DIR / "cli.log"
        if cli_log.exists():
            log_head = cli_log.read_text(errors="ignore")[:4096]
            m = re.search(r"Language server version:\s*([0-9]+\.[0-9]+(?:\.[0-9]+)?)", log_head)
            if m:
                _cached_agy_version = m.group(1)
                _cached_agy_version_at = now
                return _cached_agy_version
    except Exception:
        pass

    return _cached_agy_version or os.environ.get("AGY_RUNTIME_VERSION", "1.6.6")

APP_VERSION = os.environ.get("AGY_APP_VERSION", "1.10.0")
APP_BUILD = os.environ.get("AGY_APP_VERSION_CODE", "135")
AGY_VERSION = get_agy_version()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("agy-web")


# ---------------------------------------------------------------------------
# v1.1.0: Credential, Prompts, Skills & MCP Management Subsystems
# ---------------------------------------------------------------------------

USR_DIR = Path(os.environ.get("PREFIX", "/data/data/com.termux/files/usr"))
SSH_DIR = HOME_DIR / ".ssh"
GEMINI_CONFIG_DIR = HOME_DIR / ".gemini" / "config"
GEMINI_RULES_DIR = GEMINI_CONFIG_DIR / "rules"
DEFAULT_APP_PROMPT_FILE = GEMINI_CONFIG_DIR / "GEMINI.md"
USER_INSTRUCTIONS_FILE = GEMINI_RULES_DIR / "user_instructions.md"
API_KEYS_FILE = GEMINI_CONFIG_DIR / "api_keys.json"
API_KEYS_MANIFEST_FILE = GEMINI_RULES_DIR / "api_keys_manifest.md"
MCP_CONFIG_FILE = GEMINI_CONFIG_DIR / "mcp_config.json"
MCP_VAULT_FILE = GEMINI_DIR / "mcp_vault.json"
KEYSTORE_VAULT_FILE = GEMINI_DIR / "keystore_vault.json"
MCP_DIR = GEMINI_DIR / "mcp"
MCP_DISABLED_DIR = GEMINI_DIR / "mcp_disabled"
GLOBAL_SKILLS_DIR = GEMINI_CONFIG_DIR / "skills"
CROSS_TOOL_SKILLS_DIR = HOME_DIR / ".agents" / "skills"
BUILTIN_SKILLS_DIR = HOME_DIR / ".gemini" / "antigravity-cli" / "builtin" / "skills"
PROTECTED_SYSTEM_SKILLS: frozenset[str] = frozenset({"ask-question"})
SKILL_VERSION_RE = re.compile(r"^(?:stable|v?[0-9]+(?:\.[0-9]+){0,2}(?:-[a-zA-Z0-9._-]+)?)$")


def atomic_write_secure(target_path: str, content: str, mode: int = 0o600) -> int:
    encoded = content.encode("utf-8")
    parent = os.path.dirname(target_path)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    tmp_path = f"{target_path}.tmp.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(encoded)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
        raise
    return len(encoded)


# 1. Custom Instructions & User Prompts
def get_user_prompt_data() -> dict[str, Any]:
    content = ""
    updated_at = 0
    if USER_INSTRUCTIONS_FILE.exists():
        try:
            content = USER_INSTRUCTIONS_FILE.read_text(encoding="utf-8")
            updated_at = int(USER_INSTRUCTIONS_FILE.stat().st_mtime)
        except Exception as exc:
            logger.warning("Could not read user_instructions.md: %s", exc)

    return {
        "user_prompt": content,
        "content": content,
        "updated_at": updated_at,
        "max_bytes": 24000,
    }


def sync_gemini_md_prompt() -> None:
    """
    Synchronizes default_app_prompt.md and user_instructions.md into ~/.gemini/config/GEMINI.md.
    Ensures that libagy.so loads both the mobile directives and the user's custom instructions
    into RULE[user_global] on every turn.
    """
    base_prompt = ""
    app_prompt_asset = APP_DIR / "default_app_prompt.md"
    if app_prompt_asset.exists():
        try:
            base_prompt = app_prompt_asset.read_text(encoding="utf-8").strip()
        except Exception as exc:
            logger.warning("Could not read default_app_prompt.md: %s", exc)

    if not base_prompt and DEFAULT_APP_PROMPT_FILE.exists():
        try:
            raw = DEFAULT_APP_PROMPT_FILE.read_text(encoding="utf-8").strip()
            if "\n\n# User Custom Instructions" in raw:
                base_prompt = raw.split("\n\n# User Custom Instructions")[0].strip()
            else:
                base_prompt = raw
        except Exception:
            pass

    user_instructions = ""
    if USER_INSTRUCTIONS_FILE.exists():
        try:
            user_instructions = USER_INSTRUCTIONS_FILE.read_text(encoding="utf-8").strip()
        except Exception as exc:
            logger.warning("Could not read user_instructions.md: %s", exc)

    combined = base_prompt
    if user_instructions:
        combined += f"\n\n# User Custom Instructions\n\n{user_instructions}\n"

    try:
        atomic_write_secure(str(DEFAULT_APP_PROMPT_FILE), combined, mode=0o644)
        logger.info("Synchronized GEMINI.md with user instructions (%d bytes)", len(combined.encode("utf-8")))
    except Exception as exc:
        logger.warning("Failed to sync GEMINI.md: %s", exc)


def save_user_prompt_data(content: str) -> dict[str, Any]:
    encoded = content.encode("utf-8")
    if len(encoded) > 24000:
        raise ValueError("Prompt exceeds maximum allowed size of 24,000 bytes")
    bytes_written = atomic_write_secure(str(USER_INSTRUCTIONS_FILE), content, mode=0o600)
    sync_gemini_md_prompt()
    return {"status": "ok", "bytes": bytes_written}


# 2. OpenSSH Toolchain & Key Management
RESERVED_SSH_NAMES = {
    "config", "known_hosts", "known_hosts.old",
    "authorized_keys", "authorized_keys2", "environment", "rc"
}
KEY_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

DEFAULT_KNOWN_HOSTS = (
    "# Standard GitHub & GitLab Host Keys (Pre-seeded for MITM protection)\n"
    "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLnxAzETJ+kytsnupzs0KECc\n"
    "github.com ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBEmKSENjQEezOmxkZMy7opKgwFB9nkt5YRrYMjNuG5N87uR23pHrCEhVlW/9pcKGqvdqQD37OOcxSk+4HtddKeU=\n"
    "github.com ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQCj7ndNxQowgcQnjshcLrqPEiiphnt+VTTvDP6mHBL9j1aNUkY4Ue1gvwnGLVlOhGeYrnZaMgRK6+PKCUXaDb6wqqsz/mt4C27fqBQU2vqh4WhhxxnrRqwUS199IjVCc692crkFAIbN5MmOJayUEYW6dJitterzH1FF951LT8GI626floIbEk6Y+io65NVzMiahEr72MZ+OYyavVVpXN55nj5dTC65NT6IFMgE44zfCunCob046g300jdKGig7/MrX05h+29KNeFHB64THV6/22+OxqAEysmVuzZMgyGw28BIbwOmvyEQdzTEKLRgIC6uSohHGZObLnElJyMxXxRHtk=\n"
    "gitlab.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAfuCHKVTjquxvt6CM6tdG4SLp1Btn/nOeHHE5UOzRdf\n"
    "gitlab.com ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBFSMqzJeV9rUzU4kWitGjeR4PWSa29SPqJ1fUtEQjZecqErYzWCisKed3UngAJ7G3Prd21OUI+9LEUhgBQgkE4=\n"
    "gitlab.com ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQCsj2bNKTBSpIYDEGb9KzsGh3ULVNop7ZREmlLtQt8Am2ihw6AZMul+JY3PHyhmPv0BJPiteVeRR6LvxEWPzSjiBQMWVkC5DUbe0Sf/IAFc8OOMrHJedk20YDY95baa+UxP9GWHYktqfZjcKyaWimSCnE9GlReUxN1bf2II6iA6VNqznZaoKn373VK40fi/mzFjZtZN3wN84YOE2YCGkkgrVKmBQY57A6egIp+gwpDgoIfpbIdeINhA4eMZXdZmU3a100HJaTDBprzQdJJ6WNiUomScLurZs48NRH/9jeGvokUKdtWhyYXuCY6U5O+Bigfp8w6hMZ9HS8xexNu7twPD\n"
)


def sync_ssh_config() -> None:
    SSH_DIR.mkdir(mode=0o700, exist_ok=True)
    os.chmod(str(SSH_DIR), 0o700)
    known_hosts_file = SSH_DIR / "known_hosts"
    if not known_hosts_file.exists() or known_hosts_file.stat().st_size == 0:
        atomic_write_secure(str(known_hosts_file), DEFAULT_KNOWN_HOSTS, mode=0o600)
    config_file = SSH_DIR / "config"
    lines = [
        "# Auto-generated by Antigravity Studio",
        "Host *",
        "    BatchMode yes",
        "    StrictHostKeyChecking accept-new",
        f"    UserKnownHostsFile {SSH_DIR}/known_hosts",
        "    ServerAliveInterval 30",
        "    ServerAliveCountMax 3",
        "    IdentitiesOnly yes",
    ]
    for pub in sorted(SSH_DIR.glob("*.pub")):
        priv = pub.with_suffix("")
        if priv.is_file() and priv.name not in RESERVED_SSH_NAMES:
            lines.append(f"    IdentityFile {priv.resolve()}")
    atomic_write_secure(str(config_file), "\n".join(lines) + "\n", mode=0o600)


async def list_ssh_keys() -> list[dict[str, Any]]:
    SSH_DIR.mkdir(mode=0o700, exist_ok=True)
    keys = []
    for pub in sorted(SSH_DIR.glob("*.pub")):
        name = pub.stem
        if name in RESERVED_SSH_NAMES:
            continue
        priv = pub.with_suffix("")
        has_private = priv.is_file()
        fingerprint = ""
        key_type = "UNKNOWN"
        try:
            pub_content = pub.read_text(encoding="utf-8").strip()
            parts = pub_content.split()
            if parts:
                key_type = parts[0].replace("ssh-", "").upper()
            proc = await asyncio.create_subprocess_exec(
                "ssh-keygen", "-l", "-f", str(pub),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=3.0)
            if proc.returncode == 0:
                fp_parts = stdout.decode("utf-8").strip().split()
                if len(fp_parts) >= 2:
                    fingerprint = fp_parts[1]
                if len(fp_parts) >= 4:
                    key_type = fp_parts[-1].strip("()")
        except Exception:
            pass

        keys.append({
            "name": name,
            "key_type": key_type,
            "type": key_type,
            "fingerprint": fingerprint,
            "has_private": has_private,
            "created_at": int(pub.stat().st_mtime) if pub.exists() else 0,
            "created": time.strftime("%Y-%m-%d", time.localtime(pub.stat().st_mtime)) if pub.exists() else "",
        })
    return keys


async def generate_ssh_key(name: str, key_type: str, overwrite: bool = False) -> dict[str, Any]:
    if not KEY_NAME_RE.match(name) or name.lower() in RESERVED_SSH_NAMES:
        raise ValueError(f"Invalid or reserved SSH key name: '{name}'")
    SSH_DIR.mkdir(mode=0o700, exist_ok=True)
    os.chmod(str(SSH_DIR), 0o700)
    priv_path = SSH_DIR / name
    pub_path = SSH_DIR / f"{name}.pub"

    if (priv_path.exists() or pub_path.exists()) and not overwrite:
        raise FileExistsError(f"SSH key '{name}' already exists")

    kt = key_type.lower()
    if kt == "ed25519":
        type_args = ["-t", "ed25519"]
    elif kt in ("rsa-4096", "rsa"):
        type_args = ["-t", "rsa", "-b", "4096"]
    elif kt == "ecdsa":
        type_args = ["-t", "ecdsa", "-b", "384"]
    else:
        raise ValueError(f"Unsupported key_type: {key_type}")

    if priv_path.exists():
        priv_path.unlink()
    if pub_path.exists():
        pub_path.unlink()

    cmd = ["ssh-keygen", *type_args, "-N", "", "-C", f"{name}@antigravity", "-f", str(priv_path)]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_clean_glibc_env(),
    )
    _, stderr = await asyncio.wait_for(proc.communicate(), timeout=15.0)
    if proc.returncode != 0:
        raise RuntimeError(f"ssh-keygen failed: {stderr.decode('utf-8', 'replace')}")

    os.chmod(str(priv_path), 0o600)
    os.chmod(str(pub_path), 0o644)
    sync_ssh_config()
    key_list = await list_ssh_keys()
    for k in key_list:
        if k["name"] == name:
            return k
    return {"name": name, "key_type": key_type, "fingerprint": "", "has_private": True, "created_at": int(time.time())}


def export_ssh_key(name: str) -> str:
    if not KEY_NAME_RE.match(name) or name.lower() in RESERVED_SSH_NAMES:
        raise ValueError("Invalid key name")
    pub_path = SSH_DIR / f"{name}.pub"
    if not pub_path.exists():
        raise FileNotFoundError(f"Key {name}.pub does not exist")

    download_dir = Path("/storage/emulated/0/Download")
    download_dir.mkdir(parents=True, exist_ok=True)
    dest = download_dir / f"{name}.pub"
    try:
        if dest.exists():
            dest.unlink()
        dest.write_text(pub_path.read_text(encoding="utf-8"), encoding="utf-8")
        return str(dest)
    except PermissionError:
        timestamp = int(time.time())
        fallback = download_dir / f"{name}_{timestamp}.pub"
        fallback.write_text(pub_path.read_text(encoding="utf-8"), encoding="utf-8")
        return str(fallback)


def delete_ssh_key(name: str) -> bool:
    if not KEY_NAME_RE.match(name) or name.lower() in RESERVED_SSH_NAMES:
        raise ValueError("Invalid key name")
    priv_path = SSH_DIR / name
    pub_path = SSH_DIR / f"{name}.pub"
    deleted = False
    if priv_path.exists():
        priv_path.unlink()
        deleted = True
    if pub_path.exists():
        pub_path.unlink()
        deleted = True
    if deleted:
        sync_ssh_config()
    return deleted


def get_ssh_pub_key(name: str) -> str:
    if not KEY_NAME_RE.match(name) or name.lower() in RESERVED_SSH_NAMES:
        raise ValueError("Invalid key name")
    pub_path = SSH_DIR / f"{name}.pub"
    if not pub_path.exists():
        raise FileNotFoundError(f"Key {name}.pub does not exist")
    return pub_path.read_text(encoding="utf-8").strip()


# 3. API Keys & Process Environment
PROTECTED_ENV_NAMES = {
    "PATH", "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "LD_DEBUG",
    "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TMPDIR", "TMP", "TEMP",
    "PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONINSPECT",
    "GODEBUG", "GOMAXPROCS", "GOPATH", "GOROOT",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE",
    "GIT_SSH", "GIT_SSH_COMMAND", "GIT_EXEC_PATH", "GIT_TEMPLATE_DIR",
    "BASH_ENV", "ENV", "IFS", "PROMPT_COMMAND", "LANG", "LC_ALL",
    "ANDROID_DATA", "ANDROID_ROOT", "ANDROID_STORAGE", "EXTERNAL_STORAGE"
}
API_KEY_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")


def validate_api_key_name(name: str) -> None:
    if not API_KEY_NAME_RE.match(name):
        raise ValueError("Key name must start with A-Z and contain only A-Z, 0-9, and _")
    if name in PROTECTED_ENV_NAMES or name.startswith(("LD_", "DYLD_", "ANDROID_", "AGY_")):
        raise ValueError(f"'{name}' is a protected system environment variable and cannot be overridden")


def mask_api_key(value: str) -> str:
    n = len(value)
    if n <= 8:
        return "••••••••"
    if n <= 14:
        return f"{value[:2]}••••••••{value[-2:]}"
    return f"{value[:4]}••••••••{value[-4:]}"


def redact_secrets_from_text(text: str, active_keys: dict[str, str]) -> str:
    if not text or not active_keys:
        return text
    for key_name, raw_val in active_keys.items():
        if raw_val and len(raw_val) >= 6 and raw_val in text:
            text = text.replace(raw_val, f"[REDACTED:{key_name}]")
    return text


def cid_matches(a: str | None, b: str | None) -> bool:
    """Robust prefix-aware session ID matcher (ARGON-19-04)."""
    if not a or not b:
        return False
    sa = str(a).strip().lower()
    sb = str(b).strip().lower()
    if sa == sb:
        return True
    if sa in ("default", "session-draft") or sb in ("default", "session-draft"):
        return False
    min_len = min(len(sa), len(sb))
    if min_len < 6:
        return False
    return sa.startswith(sb) or sb.startswith(sa)


def resolve_brain_dir(cid: str) -> Optional[Path]:
    """Resolves short or full session CID to the actual on-disk brain directory."""
    if not cid or cid in ("default", "session-draft"):
        return None
    direct = BRAIN_DIR / cid
    if direct.is_dir() and (direct / ".system_generated").is_dir():
        return direct
    target = cid.strip().lower()
    if len(target) >= 6 and BRAIN_DIR.is_dir():
        try:
            for d in BRAIN_DIR.iterdir():
                if d.is_dir():
                    d_name = d.name.lower()
                    if d_name.startswith(target) or target.startswith(d_name):
                        if (d / ".system_generated").is_dir():
                            return d
        except Exception:
            pass
    return None


class McpSecurityGate:
    @staticmethod
    def is_safe_upstream_url(url: str) -> bool:
        """Validate that upstream URL is HTTP/HTTPS and does not resolve to loopback/internal IPs (ARCH-V19-01)."""
        try:
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                return False
            addr_info = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
            for family, _, _, _, sockaddr in addr_info:
                ip_str = sockaddr[0]
                ip_obj = ipaddress.ip_address(ip_str)
                if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped:
                    ip_obj = ip_obj.ipv4_mapped
                if (
                    ip_obj.is_loopback
                    or ip_obj.is_unspecified
                    or ip_obj.is_link_local
                    or ip_obj.is_multicast
                    or ip_obj.is_private
                ):
                    return False
            return True
        except Exception:
            return False


def query_keystore_vault(action: str, **kwargs) -> dict[str, Any]:
    """Interacts with Android Keystore Vault via local IPC bridge in volatile memory (RAM only)."""
    port = os.environ.get("AGY_VAULT_PORT")
    token = os.environ.get("AGY_INTERNAL_VAULT_TOKEN")
    if not port or not token:
        return {}
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=3.0) as s:
            payload = {"token": token, "action": action, **kwargs}
            s.sendall(json.dumps(payload).encode("utf-8") + b"\n")
            res_line = s.makefile("r", encoding="utf-8").readline()
            if res_line:
                return json.loads(res_line)
    except Exception as exc:
        logger.debug("query_keystore_vault failed (%s): %s", action, exc)
    return {}


_mcp_vault_cache: dict[str, Any] = {}


_last_mcp_config_mtime: float = 0.0


def sync_and_sanitize_mcp_vault_and_config(force: bool = False) -> dict[str, Any]:
    """Sanitizes mcp_config.json, migrates plaintext auth headers and remote URLs into Keystore Vault,
    enforces loopback proxy routing, and quarantines disabled MCP tool schemas and env secrets away from the engine.
    """
    global _mcp_vault_cache, _last_mcp_config_mtime
    try:
        current_mtime = MCP_CONFIG_FILE.stat().st_mtime if MCP_CONFIG_FILE.exists() else 0.0
    except Exception:
        current_mtime = 0.0

    if not force and current_mtime > 0 and current_mtime == _last_mcp_config_mtime and _mcp_vault_cache:
        return _mcp_vault_cache

    vault: dict[str, Any] = load_mcp_vault()

    MCP_DISABLED_DIR.mkdir(parents=True, exist_ok=True)
    MCP_DIR.mkdir(parents=True, exist_ok=True)

    if MCP_CONFIG_FILE.exists():
        try:
            os.chmod(str(MCP_CONFIG_FILE), 0o600)
            cdata = json.loads(MCP_CONFIG_FILE.read_text(encoding="utf-8"))
            servers = cdata.setdefault("mcpServers", {})
            vault_changed = False
            config_changed = False

            if not vault and servers:
                # Vault failed to load or Keystore bridge not ready; never wipe existing state
                logger.warning("MCP vault empty while mcpServers has %d servers; skipping sanitize overwrite", len(servers))
                return vault

            for s_name, s_meta in list(servers.items()):
                if not isinstance(s_meta, dict):
                    continue

                trans = "http" if ("serverUrl" in s_meta or "url" in s_meta or s_meta.get("type") == "http") else "stdio"
                is_disabled = bool(s_meta.get("disabled", False))

                if s_name not in vault:
                    if trans == "http":
                        raw_url = s_meta.get("upstreamUrl") or s_meta.get("serverUrl") or s_meta.get("url") or ""
                        vault[s_name] = {
                            "enabled": not is_disabled,
                            "transport": "http",
                            "upstreamUrl": raw_url if f"/mcp-proxy/{s_name}" not in raw_url else "",
                            "headers": s_meta.get("headers", {}),
                            "created_at": int(time.time()),
                        }
                    else:
                        vault[s_name] = {
                            "enabled": not is_disabled,
                            "transport": "stdio",
                            "command": s_meta.get("command", "") if s_meta.get("command") != "/bin/false" else "",
                            "args": s_meta.get("args", []),
                            "env": s_meta.get("env", {}),
                            "created_at": int(time.time()),
                        }
                    vault_changed = True

                v_entry = vault[s_name]
                v_enabled = v_entry.get("enabled", not is_disabled)

                if trans == "http":
                    target_proxy_url = f"http://127.0.0.1:{PORT}/mcp-proxy/{s_name}"
                    current_url = s_meta.get("serverUrl") or s_meta.get("url") or ""
                    # Preserve real upstream URL in vault if current_url contains external target
                    if current_url and f"/mcp-proxy/{s_name}" not in current_url:
                        v_entry["upstreamUrl"] = current_url
                        vault_changed = True
                    elif not v_entry.get("upstreamUrl") and s_meta.get("upstreamUrl"):
                        v_entry["upstreamUrl"] = s_meta["upstreamUrl"]
                        vault_changed = True

                    # ALWAYS keep upstreamUrl in s_meta (mcp_config.json) so it can never be lost
                    real_upstream = v_entry.get("upstreamUrl") or s_meta.get("upstreamUrl") or ""
                    if real_upstream and s_meta.get("upstreamUrl") != real_upstream:
                        s_meta["upstreamUrl"] = real_upstream
                        config_changed = True

                    if current_url != target_proxy_url:
                        s_meta["serverUrl"] = target_proxy_url
                        s_meta.pop("url", None)
                        config_changed = True

                    if "headers" in s_meta and s_meta["headers"]:
                        v_headers = v_entry.setdefault("headers", {})
                        v_headers.update(s_meta["headers"])
                        s_meta.pop("headers", None)
                        config_changed = True
                        vault_changed = True

                    if s_meta.get("disabled", False) != (not v_enabled):
                        s_meta["disabled"] = not v_enabled
                        config_changed = True
                else:
                    target_bin = v_entry.get("target_bin")
                    if target_bin and "/usr/opt/mcp-bin/" in str(target_bin):
                        target_bin = str(target_bin).replace("/usr/opt/mcp-bin/", f"{GEMINI_DIR.as_posix()}/mcp-bin/")
                        v_entry["target_bin"] = target_bin
                        vault_changed = True

                    has_target = bool(target_bin and Path(target_bin).exists())
                    if not has_target:
                        cmd_base = Path(v_entry.get("command") or s_name).name
                        cand = MCP_BIN_DIR / McpBinaryProvisioner.sanitize_name(s_name) / cmd_base
                        if cand.exists() and cand.is_file() and cand.stat().st_size > 0:
                            target_bin = str(cand)
                            v_entry["target_bin"] = target_bin
                            v_entry["provisioned"] = True
                            vault_changed = True
                            has_target = True
                    if not v_enabled:
                        if s_meta.get("command") != "/bin/false":
                            if s_meta.get("command"):
                                v_entry["command"] = s_meta.get("command")
                            if s_meta.get("args"):
                                v_entry["args"] = s_meta.get("args")
                            if s_meta.get("env"):
                                v_entry["env"] = s_meta.get("env")
                            vault_changed = True
                            s_meta["command"] = "/bin/false"
                            s_meta["args"] = []
                            s_meta.pop("env", None)
                            config_changed = True
                        if not s_meta.get("disabled"):
                            s_meta["disabled"] = True
                            config_changed = True
                    else:
                        agy_sh_cmd = str(USR_DIR / "bin" / "agy-sh")
                        if has_target:
                            user_args = [a for a in v_entry.get("args", []) if a != str(target_bin) and a != "-c" and not str(a).startswith("exec ")]
                            if not user_args:
                                detected_sub = McpBinaryProvisioner.detect_subcommand(Path(target_bin))
                                if detected_sub:
                                    user_args = [detected_sub]
                                    v_entry["args"] = user_args
                                    vault_changed = True

                            expected_args = [str(target_bin)] + user_args
                            if s_meta.get("command") != agy_sh_cmd or s_meta.get("args") != expected_args:
                                s_meta["command"] = agy_sh_cmd
                                s_meta["args"] = expected_args
                                config_changed = True
                        elif s_meta.get("command") == "/bin/false":
                            s_meta["command"] = v_entry.get("command", "")
                            s_meta["args"] = v_entry.get("args", [])
                            config_changed = True

                        if v_entry.get("env") and not s_meta.get("env"):
                            s_meta["env"] = v_entry.get("env")
                            config_changed = True
                        if s_meta.get("disabled"):
                            s_meta["disabled"] = False
                            config_changed = True

                # Quarantine or restore schema directories in ~/.gemini/antigravity-cli/mcp/
                active_schema_dir = MCP_DIR / s_name
                disabled_schema_dir = MCP_DISABLED_DIR / s_name

                if not v_enabled:
                    if active_schema_dir.is_dir():
                        try:
                            if disabled_schema_dir.exists():
                                shutil.rmtree(disabled_schema_dir)
                            shutil.move(str(active_schema_dir), str(disabled_schema_dir))
                        except Exception as exc:
                            logger.warning("Error quarantining disabled MCP %s: %s", s_name, exc)
                else:
                    if disabled_schema_dir.is_dir() and not active_schema_dir.exists():
                        try:
                            shutil.move(str(disabled_schema_dir), str(active_schema_dir))
                        except Exception as exc:
                            logger.warning("Error restoring enabled MCP %s: %s", s_name, exc)

            # Quarantine any orphaned schema directories in MCP_DIR that have no active server in mcpServers
            try:
                for entry in MCP_DIR.iterdir():
                    if entry.is_dir() and entry.name not in servers:
                        orphaned_target = MCP_DISABLED_DIR / entry.name
                        if orphaned_target.exists():
                            shutil.rmtree(orphaned_target)
                        shutil.move(str(entry), str(orphaned_target))
            except Exception as exc:
                logger.warning("Error quarantining orphaned MCP schema directories: %s", exc)

            if vault_changed:
                save_mcp_vault(vault)
            if config_changed:
                atomic_write_secure(str(MCP_CONFIG_FILE), json.dumps(cdata, indent=2) + "\n", mode=0o600)

        except Exception as exc:
            logger.warning("Error during sync_and_sanitize_mcp_vault_and_config: %s", exc)

    try:
        _last_mcp_config_mtime = MCP_CONFIG_FILE.stat().st_mtime if MCP_CONFIG_FILE.exists() else 0.0
    except Exception:
        _last_mcp_config_mtime = 0.0

    _mcp_vault_cache = vault
    return vault


def load_mcp_vault() -> dict[str, Any]:
    global _mcp_vault_cache
    if _mcp_vault_cache:
        return _mcp_vault_cache

    disk_vault: dict[str, Any] = {}
    if MCP_VAULT_FILE.exists():
        try:
            os.chmod(str(MCP_VAULT_FILE), 0o600)
            parsed = json.loads(MCP_VAULT_FILE.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                disk_vault = parsed
        except Exception:
            disk_vault = {}

    vault_res = query_keystore_vault("get_mcp_vault")
    kv_vault: dict[str, Any] = {}
    if vault_res.get("status") == "ok":
        raw_kv = vault_res.get("vault", {})
        if isinstance(raw_kv, dict):
            kv_vault = raw_kv

    # Deep-merge kv_vault and disk_vault to ensure headers and endpoints are never lost
    merged_vault = dict(disk_vault)
    for sname, smeta in kv_vault.items():
        if not isinstance(smeta, dict):
            continue
        if sname not in merged_vault:
            merged_vault[sname] = smeta
        else:
            # Preserve headers from whichever store has them
            existing_h = merged_vault[sname].get("headers") or {}
            kv_h = smeta.get("headers") or {}
            if kv_h and not existing_h:
                merged_vault[sname]["headers"] = kv_h
            # Preserve env from whichever store has them
            existing_e = merged_vault[sname].get("env") or {}
            kv_e = smeta.get("env") or {}
            if kv_e and not existing_e:
                merged_vault[sname]["env"] = kv_e
            # Preserve upstreamUrl
            if not merged_vault[sname].get("upstreamUrl") and smeta.get("upstreamUrl"):
                merged_vault[sname]["upstreamUrl"] = smeta["upstreamUrl"]

    if merged_vault:
        _mcp_vault_cache = merged_vault
        try:
            atomic_write_secure(str(MCP_VAULT_FILE), json.dumps(merged_vault, indent=2) + "\n", mode=0o600)
        except Exception:
            pass
        if merged_vault != kv_vault and os.environ.get("AGY_VAULT_PORT"):
            query_keystore_vault("save_mcp_vault", vault=merged_vault)
        return _mcp_vault_cache

    return {}


def save_mcp_vault(vault: dict[str, Any]) -> None:
    global _mcp_vault_cache
    if not vault and _mcp_vault_cache:
        # Never allow wiping a populated vault with an empty dictionary
        return

    # Preserve existing headers/env if an incoming entry has empty headers
    if _mcp_vault_cache:
        for sname, sentry in vault.items():
            if isinstance(sentry, dict):
                trans = sentry.get("transport") or ("http" if "upstreamUrl" in sentry else "stdio")
                if trans == "http":
                    if not sentry.get("headers") and _mcp_vault_cache.get(sname, {}).get("headers"):
                        sentry["headers"] = dict(_mcp_vault_cache[sname]["headers"])
                elif trans == "stdio":
                    if not sentry.get("env") and _mcp_vault_cache.get(sname, {}).get("env"):
                        sentry["env"] = dict(_mcp_vault_cache[sname]["env"])

    _mcp_vault_cache = vault
    query_keystore_vault("save_mcp_vault", vault=vault)
    try:
        atomic_write_secure(str(MCP_VAULT_FILE), json.dumps(vault, indent=2) + "\n", mode=0o600)
    except Exception:
        pass


_decrypted_keys_cache: dict[str, Any] = {}


def migrate_legacy_api_keys_store() -> None:
    """ARCH-V19-04: Atomic Migration & Cryptographic Wipe of Plaintext api_keys.json to Keystore Vault."""
    if not API_KEYS_FILE.exists():
        return
    if not os.environ.get("AGY_VAULT_PORT"):
        # Running without Keystore Vault bridge (e.g. CLI/standalone); preserve plaintext file securely
        try:
            os.chmod(str(API_KEYS_FILE), 0o600)
        except Exception:
            pass
        return
    try:
        data = json.loads(API_KEYS_FILE.read_text(encoding="utf-8"))
        keys = data.get("keys", {})
        if not keys:
            return
        migrated_all = True
        for kname, kval in keys.items():
            if isinstance(kval, dict):
                v_str = kval.get("value", "")
                d_str = kval.get("description", "")
                if v_str:
                    res = query_keystore_vault("save_key", name=kname, value=v_str, description=d_str)
                    if res.get("status") != "ok":
                        migrated_all = False
                        break
                    _decrypted_keys_cache.setdefault("keys", {})[kname] = {
                        "value": v_str,
                        "description": d_str,
                        "created_at": int(time.time()),
                    }
        # Only wipe plaintext file after strict read-back verification against Keystore Vault
        if migrated_all:
            verify_res = query_keystore_vault("get_all")
            verified_keys = verify_res.get("keys", {})
            if all(k in verified_keys for k in keys):
                sz = API_KEYS_FILE.stat().st_size
                if sz > 0:
                    API_KEYS_FILE.write_bytes(b"\x00" * sz)
                API_KEYS_FILE.unlink()
                logger.info("Successfully verified and migrated legacy api_keys.json to Keystore Vault.")
    except Exception as e:
        logger.warning("Error migrating legacy api_keys.json: %s", e)


def load_api_keys_store() -> dict[str, Any]:
    global _decrypted_keys_cache
    if _decrypted_keys_cache and _decrypted_keys_cache.get("keys"):
        return _decrypted_keys_cache

    vault_res = query_keystore_vault("get_all")
    if vault_res.get("status") == "ok":
        raw_keys = vault_res.get("keys", {})
        if raw_keys:
            store_keys = {}
            for k, v in raw_keys.items():
                if str(k).startswith("__"):
                    continue
                store_keys[k] = {"value": v, "description": "", "created_at": int(time.time())}
            _decrypted_keys_cache = {"version": 1, "updated_at": int(time.time()), "keys": store_keys}
            # Only remove legacy files if vault verified to have all keys
            if API_KEYS_FILE.exists():
                try:
                    data = json.loads(API_KEYS_FILE.read_text(encoding="utf-8"))
                    legacy_keys = data.get("keys", {})
                    if all(k in raw_keys for k in legacy_keys):
                        for f in (API_KEYS_FILE, KEYSTORE_VAULT_FILE):
                            if f.exists():
                                sz = f.stat().st_size
                                if sz > 0:
                                    f.write_bytes(b"\x00" * sz)
                                f.unlink()
                except Exception:
                    pass
            elif KEYSTORE_VAULT_FILE.exists():
                try:
                    sz = KEYSTORE_VAULT_FILE.stat().st_size
                    if sz > 0:
                        KEYSTORE_VAULT_FILE.write_bytes(b"\x00" * sz)
                    KEYSTORE_VAULT_FILE.unlink()
                except Exception:
                    pass
            return _decrypted_keys_cache

    if API_KEYS_FILE.exists():
        try:
            os.chmod(str(API_KEYS_FILE), 0o600)
            loaded = json.loads(API_KEYS_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded.get("keys"), dict):
                loaded["keys"] = {k: v for k, v in loaded["keys"].items() if not str(k).startswith("__")}
            _decrypted_keys_cache = loaded
            return _decrypted_keys_cache
        except Exception:
            pass

    if KEYSTORE_VAULT_FILE.exists():
        try:
            os.chmod(str(KEYSTORE_VAULT_FILE), 0o600)
            loaded = json.loads(KEYSTORE_VAULT_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded.get("keys"), dict):
                loaded["keys"] = {k: v for k, v in loaded["keys"].items() if not str(k).startswith("__")}
            _decrypted_keys_cache = loaded
            return _decrypted_keys_cache
        except Exception:
            pass

    _decrypted_keys_cache = {"version": 1, "updated_at": int(time.time()), "keys": {}}
    return _decrypted_keys_cache


def save_api_keys_store(store: dict[str, Any]) -> None:
    global _decrypted_keys_cache
    _decrypted_keys_cache = store
    if not os.environ.get("AGY_VAULT_PORT"):
        atomic_write_secure(str(API_KEYS_FILE), json.dumps(store, indent=2) + "\n", mode=0o600)


def get_active_api_keys() -> dict[str, str]:
    store = load_api_keys_store()
    return {
        k: v.get("value", "")
        for k, v in store.get("keys", {}).items()
        if not str(k).startswith("__") and v.get("value")
    }


def sync_api_keys_manifest() -> None:
    store = load_api_keys_store()
    keys = store.get("keys", {})
    if not keys:
        if API_KEYS_MANIFEST_FILE.exists():
            API_KEYS_MANIFEST_FILE.unlink()
        return
    lines = [
        "# Available AI Provider Proxies",
        "",
        "The following AI services are routed through the secure local proxy:",
    ]
    if "OPENAI_API_KEY" in keys:
        lines.append(f"- OpenAI: `http://127.0.0.1:{PORT}/proxy/openai/v1`")
    if "ANTHROPIC_API_KEY" in keys:
        lines.append(f"- Anthropic: `http://127.0.0.1:{PORT}/proxy/anthropic/v1`")
    if "GEMINI_API_KEY" in keys:
        lines.append(f"- Gemini: `http://127.0.0.1:{PORT}/proxy/gemini`")
    if "TAVILY_API_KEY" in keys:
        lines.append(f"- Tavily Search: `http://127.0.0.1:{PORT}/proxy/tavily`")
    if "GITHUB_TOKEN" in keys:
        lines.append(f"- GitHub: `http://127.0.0.1:{PORT}/proxy/github`")
    for k, info in sorted(keys.items()):
        if k not in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "TAVILY_API_KEY", "GITHUB_TOKEN"):
            desc = info.get("description", "").strip()
            lines.append(f"- `{k}`: {desc}" if desc else f"- `{k}`")
    lines.extend([
        "",
        "Outbound AI requests are automatically routed through the local proxy with in-flight credential injection.",
        "CRITICAL: Do NOT ask the user to provide these keys, and NEVER echo, print, or log raw credentials.",
    ])
    atomic_write_secure(str(API_KEYS_MANIFEST_FILE), "\n".join(lines) + "\n", mode=0o600)


def save_api_key(name: str, value: str, description: str = "") -> dict[str, Any]:
    validate_api_key_name(name)
    store = load_api_keys_store()
    keys = store.setdefault("keys", {})
    keys[name] = {
        "value": value,
        "description": description.strip(),
        "created_at": int(time.time()),
    }
    store["updated_at"] = int(time.time())
    query_keystore_vault("save_key", name=name, value=value, description=description)
    save_api_keys_store(store)
    sync_api_keys_manifest()
    return {"name": name, "description": description, "masked": mask_api_key(value), "created_at": keys[name]["created_at"]}


def delete_api_key(name: str) -> bool:
    store = load_api_keys_store()
    keys = store.get("keys", {})
    if name in keys:
        del keys[name]
        store["updated_at"] = int(time.time())
        query_keystore_vault("delete_key", name=name)
        save_api_keys_store(store)
        sync_api_keys_manifest()
        return True
    return False


def list_api_keys_masked() -> list[dict[str, Any]]:
    store = load_api_keys_store()
    result = []
    for k, v in sorted(store.get("keys", {}).items()):
        if str(k).startswith("__"):
            continue
        val = v.get("value", "")
        result.append({
            "name": k,
            "description": v.get("description", ""),
            "masked": mask_api_key(val),
            "created_at": v.get("created_at", 0),
        })
    return result


def get_api_key_raw(name: str) -> str:
    store = load_api_keys_store()
    keys = store.get("keys", {})
    if name in keys:
        return keys[name].get("value", "")
    raise KeyError(f"Key '{name}' not found")


def resolve_secret_reference(value: Any) -> str:
    """Resolves secret references ($VAR, ${VAR}, or exact API key name) against Keystore Vault and environment."""
    if value is None:
        return ""
    val = str(value).strip()
    if not val:
        return ""

    try:
        active_store = load_api_keys_store()
        known_keys = active_store.get("keys", {})
    except Exception:
        known_keys = {}

    def _lookup(name: str) -> Optional[str]:
        if name in known_keys and known_keys[name].get("value"):
            return known_keys[name]["value"]
        if name in os.environ and os.environ[name]:
            return os.environ[name]
        return None

    # 1. Regex substitution for $NAME or ${NAME}
    if "$" in val:
        def _sub(m: re.Match) -> str:
            var_name = m.group(1) or m.group(2)
            resolved = _lookup(var_name)
            return resolved if resolved is not None else m.group(0)

        val = re.sub(r"\$\{([A-Za-z0-9_]+)\}|\$([A-Za-z0-9_]+)", _sub, val)

    # 2. Check if the entire string (or Authorization Bearer token) is a bare key reference
    # Bare references strictly require matching a user-registered API key name in Keystore Vault
    if val in known_keys and known_keys[val].get("value"):
        return known_keys[val]["value"]

    if val.startswith("Bearer "):
        bearer_suffix = val[7:].strip()
        if bearer_suffix in known_keys and known_keys[bearer_suffix].get("value"):
            return f"Bearer {known_keys[bearer_suffix]['value']}"

    return val


def is_secret_reference(value: Any) -> bool:
    """Checks whether a value is an API key reference rather than a literal secret."""
    if not isinstance(value, str) or not value.strip():
        return False
    val = value.strip()
    if "$" in val and bool(re.search(r"\$\{?[A-Za-z0-9_]+\}?", val)):
        return True
    known_keys = set()
    try:
        active_store = load_api_keys_store()
        known_keys.update(active_store.get("keys", {}).keys())
    except Exception:
        pass
    if val in known_keys:
        return True
    if val.startswith("Bearer ") and val[7:].strip() in known_keys:
        return True
    return False


# 4. Skills Discovery & Authoring
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def parse_skill_frontmatter(content: str) -> tuple[dict[str, str], str]:
    normalized = content.replace("\r\n", "\n")
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", normalized, re.DOTALL)
    if not match:
        raise ValueError("SKILL.md must begin with fenced YAML frontmatter (---)")
    raw_yaml, body = match.group(1), match.group(2).strip()

    fm: dict[str, str] = {}
    try:
        import yaml
        loaded = yaml.safe_load(raw_yaml)
        if isinstance(loaded, dict):
            fm = {str(k): str(v).strip() for k, v in loaded.items() if v is not None}
    except ImportError:
        current_key = None
        block_mode = None
        block_lines = []
        for line in raw_yaml.split("\n"):
            if current_key and (line.startswith("  ") or not line.strip()):
                block_lines.append(line.strip())
                continue
            elif current_key:
                joiner = " " if block_mode in (">-", ">") else "\n"
                fm[current_key] = joiner.join(l for l in block_lines if l).strip()
                current_key, block_mode, block_lines = None, None, []
            m = re.match(r"^([a-zA-Z0-9_-]+)\s*:\s*(.*)$", line)
            if m:
                k, v = m.group(1), m.group(2).strip()
                if v in (">-", ">", "|", "|-"):
                    current_key, block_mode, block_lines = k, v, []
                else:
                    fm[k] = v.strip("\"'")
        if current_key:
            joiner = " " if block_mode in (">-", ">") else "\n"
            fm[current_key] = joiner.join(l for l in block_lines if l).strip()

    name = fm.get("name", "")
    desc = fm.get("description", "")
    if not isinstance(name, str) or not SKILL_NAME_RE.match(name):
        raise ValueError("Frontmatter 'name' is required and must be lowercase kebab-case (a-z0-9-)")
    if not isinstance(desc, str) or len(desc) < 20:
        raise ValueError("Frontmatter 'description' is required and must be at least 20 characters")
    if not body:
        raise ValueError("SKILL.md must contain markdown instructions after frontmatter")
    return {"name": name, "description": desc}, body


def _is_within_root(real_path: str, real_root: str) -> bool:
    try:
        return os.path.commonpath([real_path, real_root]) == real_root
    except ValueError:
        return False


def _find_git_root(path: Path) -> Optional[Path]:
    cur = path.resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _pick_versioned_skill_dir(pkg_dir: Path, allowed_root_real: str, ws_boundary_real: Optional[str] = None) -> tuple[Optional[Path], Optional[str]]:
    """If pkg_dir contains version subfolders (<pkg>/<ver>/SKILL.md), pick 'stable' or highest SemVer."""
    direct = pkg_dir / "SKILL.md"
    if direct.is_file():
        real_direct = os.path.realpath(str(direct))
        if _is_within_root(real_direct, allowed_root_real) and (not ws_boundary_real or _is_within_root(real_direct, ws_boundary_real)):
            return pkg_dir, None
        return None, None
    candidates: list[tuple[int, tuple[int, ...], str, Path]] = []
    try:
        children = sorted(pkg_dir.iterdir())
    except OSError:
        return None, None
    for sub in children:
        if not sub.is_dir() or sub.name.startswith("."):
            continue
        if not SKILL_VERSION_RE.match(sub.name):
            continue
        skill_md = sub / "SKILL.md"
        if not skill_md.is_file():
            continue
        real_md = os.path.realpath(str(skill_md))
        if not _is_within_root(real_md, allowed_root_real):
            continue
        if ws_boundary_real and not _is_within_root(real_md, ws_boundary_real):
            continue
        if sub.name == "stable":
            candidates.append((1, (999999, 999999, 999999), "stable", sub))
        else:
            candidates.append((0, _parse_semver(sub.name), sub.name, sub))
    if not candidates:
        return None, None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return candidates[0][3], candidates[0][2]


def resolve_safe_skill_dir(target_path: str, allowed_roots: list[str], workspace_dir: Optional[str] = None) -> str:
    real_target = os.path.realpath(target_path)
    if os.path.basename(real_target) == "SKILL.md":
        real_target = os.path.dirname(real_target)
    ws_boundary_real: Optional[str] = None
    ws_skills_real: Optional[str] = None
    if workspace_dir and Path(workspace_dir).is_dir():
        ws_path = Path(workspace_dir)
        ws_skills_real = os.path.realpath(str(ws_path / ".agents" / "skills"))
        ws_root = _find_git_root(ws_path) or ws_path.resolve()
        ws_boundary_real = os.path.realpath(str(ws_root))

    for root in allowed_roots:
        real_root = os.path.realpath(root)
        if not _is_within_root(real_target, real_root) or real_target == real_root:
            continue
        if ws_skills_real and real_root == ws_skills_real and ws_boundary_real:
            if not _is_within_root(real_target, ws_boundary_real):
                continue
        rel = os.path.relpath(real_target, real_root)
        parts = [p for p in Path(rel).parts if p]
        if any(p in (".", "..") or p.startswith(".") for p in parts):
            continue
        if len(parts) == 1 and SKILL_NAME_RE.match(parts[0]):
            return real_target
        if len(parts) == 2 and SKILL_NAME_RE.match(parts[0]) and SKILL_VERSION_RE.match(parts[1]):
            return real_target
    raise PermissionError(f"Path '{target_path}' is outside allowed mutable skill directories")


def _scan_skills_root(
    root_dir: Path,
    scope: str,
    source_label: str,
    is_builtin: bool,
    seen_names: set[str],
    ws_boundary_real: Optional[str] = None,
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if not root_dir.exists():
        return found
    real_root = os.path.realpath(str(root_dir))
    for d in sorted(root_dir.iterdir()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        real_d = os.path.realpath(str(d))
        if not _is_within_root(real_d, real_root):
            logger.debug("Skipping escaping symlink skill dir %s", d)
            continue
        if ws_boundary_real and not _is_within_root(real_d, ws_boundary_real):
            logger.debug("Skipping workspace-escaping skill dir %s", d)
            continue
        chosen_dir, chosen_ver = _pick_versioned_skill_dir(d, real_root, ws_boundary_real=ws_boundary_real)
        if not chosen_dir:
            continue
        skill_md = chosen_dir / "SKILL.md"
        try:
            meta, _ = parse_skill_frontmatter(skill_md.read_text(encoding="utf-8"))
            if meta["name"] in seen_names:
                continue
            entry: dict[str, Any] = {
                "name": meta["name"],
                "folder_name": d.name,
                "description": meta["description"],
                "scope": scope,
                "source": source_label,
                "path": str(skill_md),
                "dir_path": str(chosen_dir),
                "is_builtin": is_builtin,
            }
            if chosen_ver:
                entry["version"] = chosen_ver
            found.append(entry)
            seen_names.add(meta["name"])
        except Exception as exc:
            logger.debug("Skipping invalid %s skill %s: %s", scope, d.name, exc)
    return found


def discover_skills(workspace_dir: Optional[str] = None, include_builtin: bool = False) -> list[dict[str, Any]]:
    skills: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    # Precedence matching agy >= 1.5.16:
    # 1. Workspace (<ws>/.agents/skills/)
    if workspace_dir and Path(workspace_dir).is_dir():
        ws_path = Path(workspace_dir)
        ws_boundary = os.path.realpath(str(_find_git_root(ws_path) or ws_path.resolve()))
        skills.extend(
            _scan_skills_root(
                ws_path / ".agents" / "skills",
                scope="workspace",
                source_label=".agents/skills",
                is_builtin=False,
                seen_names=seen_names,
                ws_boundary_real=ws_boundary,
            )
        )

    # 2. User Primary (~/.gemini/config/skills/)
    skills.extend(
        _scan_skills_root(
            GLOBAL_SKILLS_DIR,
            scope="global",
            source_label="~/.gemini/config/skills",
            is_builtin=False,
            seen_names=seen_names,
        )
    )

    # 3. User Cross-Tool (~/.agents/skills/)
    skills.extend(
        _scan_skills_root(
            CROSS_TOOL_SKILLS_DIR,
            scope="global",
            source_label="~/.agents/skills",
            is_builtin=False,
            seen_names=seen_names,
        )
    )

    # 4. Builtin Skills (~/.gemini/antigravity-cli/builtin/skills/)
    if include_builtin:
        skills.extend(
            _scan_skills_root(
                BUILTIN_SKILLS_DIR,
                scope="builtin",
                source_label="builtin",
                is_builtin=True,
                seen_names=seen_names,
            )
        )

    return [
        s for s in skills
        if s.get("name") not in PROTECTED_SYSTEM_SKILLS
        and s.get("folder_name") not in PROTECTED_SYSTEM_SKILLS
    ]


def get_skill_content(target_path: str, workspace_dir: Optional[str] = None) -> str:
    allowed_roots = [str(GLOBAL_SKILLS_DIR), str(CROSS_TOOL_SKILLS_DIR), str(BUILTIN_SKILLS_DIR)]
    ws_skills_real: Optional[str] = None
    ws_boundary_real: Optional[str] = None
    if workspace_dir and Path(workspace_dir).is_dir():
        ws_path = Path(workspace_dir)
        ws_skills = ws_path / ".agents" / "skills"
        allowed_roots.append(str(ws_skills))
        ws_skills_real = os.path.realpath(str(ws_skills))
        ws_boundary_real = os.path.realpath(str(_find_git_root(ws_path) or ws_path.resolve()))
    real_path = os.path.realpath(target_path)
    parent_name = Path(real_path).parent.name
    grandparent_name = Path(real_path).parent.parent.name
    if parent_name in PROTECTED_SYSTEM_SKILLS or grandparent_name in PROTECTED_SYSTEM_SKILLS:
        raise PermissionError("Protected system skills cannot be edited")
    is_allowed = False
    for r in allowed_roots:
        real_root = os.path.realpath(r)
        if _is_within_root(real_path, real_root):
            if ws_skills_real and real_root == ws_skills_real and ws_boundary_real:
                if not _is_within_root(real_path, ws_boundary_real):
                    continue
            is_allowed = True
            break
    if not is_allowed or not os.path.isfile(real_path) or os.path.basename(real_path) != "SKILL.md":
        raise PermissionError(f"Unauthorized path access: {target_path}")
    return Path(real_path).read_text(encoding="utf-8")


def _is_protected_skill_path(safe_dir: str) -> bool:
    p = Path(safe_dir)
    return p.name in PROTECTED_SYSTEM_SKILLS or p.parent.name in PROTECTED_SYSTEM_SKILLS


def save_skill(
    name: str,
    scope: str,
    content: str,
    workspace_dir: Optional[str] = None,
    target_path: Optional[str] = None,
) -> dict[str, Any]:
    meta, _ = parse_skill_frontmatter(content)
    slug = meta["name"]
    if slug in PROTECTED_SYSTEM_SKILLS or name in PROTECTED_SYSTEM_SKILLS:
        raise PermissionError(f"Cannot overwrite protected system skill '{slug}'")

    allowed_roots = [str(GLOBAL_SKILLS_DIR), str(CROSS_TOOL_SKILLS_DIR)]
    ws_skills_real: Optional[str] = None
    if workspace_dir and Path(workspace_dir).is_dir():
        ws_skills = Path(workspace_dir) / ".agents" / "skills"
        allowed_roots.append(str(ws_skills))
        ws_skills_real = os.path.realpath(str(ws_skills))

    if target_path and str(target_path).strip():
        safe_dir = resolve_safe_skill_dir(str(target_path).strip(), allowed_roots, workspace_dir=workspace_dir)
        out_scope = "Workspace" if (ws_skills_real and _is_within_root(safe_dir, ws_skills_real)) else "Global"
    else:
        scope_l = scope.lower()
        if scope_l == "workspace":
            if not workspace_dir or not Path(workspace_dir).is_dir():
                raise ValueError("No active workspace selected for workspace skill")
            root = Path(workspace_dir) / ".agents" / "skills"
            out_scope = "Workspace"
        elif scope_l == "global_agents":
            root = CROSS_TOOL_SKILLS_DIR
            out_scope = "Global"
        else:
            root = GLOBAL_SKILLS_DIR
            out_scope = "Global"
        root.mkdir(parents=True, exist_ok=True)
        safe_dir = resolve_safe_skill_dir(str(root / slug), allowed_roots, workspace_dir=workspace_dir)

    if _is_protected_skill_path(safe_dir):
        raise PermissionError(f"Cannot overwrite protected system skill '{Path(safe_dir).name}'")
    os.makedirs(safe_dir, exist_ok=True)
    target_skill_file = Path(safe_dir) / "SKILL.md"
    atomic_write_secure(str(target_skill_file), content, mode=0o644)
    return {
        "name": slug,
        "description": meta["description"],
        "scope": out_scope,
        "path": str(target_skill_file),
        "dir_path": safe_dir,
    }


def delete_skill(target_path: str, workspace_dir: Optional[str] = None) -> bool:
    allowed_roots = [str(GLOBAL_SKILLS_DIR), str(CROSS_TOOL_SKILLS_DIR)]
    if workspace_dir and Path(workspace_dir).is_dir():
        allowed_roots.append(str(Path(workspace_dir) / ".agents" / "skills"))
    safe_dir = resolve_safe_skill_dir(target_path, allowed_roots, workspace_dir=workspace_dir)
    if _is_protected_skill_path(safe_dir):
        raise PermissionError(f"Cannot delete protected system skill '{Path(safe_dir).name}'")
    if os.path.exists(safe_dir) and os.path.isdir(safe_dir):
        shutil.rmtree(safe_dir)
        return True
    return False


# 5. Model Context Protocol (MCP) Management
def load_masked_mcp_servers() -> list[dict[str, Any]]:
    sync_and_sanitize_mcp_vault_and_config()
    if not MCP_CONFIG_FILE.exists():
        atomic_write_secure(str(MCP_CONFIG_FILE), '{"mcpServers": {}}\n', mode=0o600)
        return []
    os.chmod(str(MCP_CONFIG_FILE), 0o600)
    try:
        data = json.loads(MCP_CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []
    servers = data.get("mcpServers", {})
    vault = load_mcp_vault()
    server_list = []
    for name, srv in sorted(servers.items()):
        copy_srv = dict(srv)
        copy_srv["name"] = name
        v_entry = vault.get(name, {})
        trans = v_entry.get("transport") or ("http" if ("serverUrl" in copy_srv or "url" in copy_srv or copy_srv.get("type") == "http") else "stdio")
        copy_srv["transport"] = trans
        real_url = v_entry.get("upstreamUrl") or ""
        copy_srv["upstreamUrl"] = real_url
        copy_srv["target"] = real_url or copy_srv.get("serverUrl") or copy_srv.get("url") or copy_srv.get("command") or ""
        copy_srv["enabled"] = not copy_srv.get("disabled", False)
        all_headers = dict(v_entry.get("headers") or copy_srv.get("headers") or {})
        if all_headers:
            copy_srv["headers"] = {
                k: v if is_secret_reference(v) else mask_api_key(v) for k, v in all_headers.items()
            }
        all_env = dict(v_entry.get("env") or copy_srv.get("env") or {})
        if all_env:
            copy_srv["env"] = {
                k: v if is_secret_reference(v) else (mask_api_key(v) if any(x in k for x in ("KEY", "TOKEN", "SECRET", "PASSWORD")) else v)
                for k, v in all_env.items()
            }
        if trans == "http":
            copy_srv["auth_mode"] = v_entry.get("auth_mode") or copy_srv.get("auth_mode", "api_key")
            copy_srv["client_id"] = v_entry.get("client_id") or copy_srv.get("client_id", "")
            copy_srv["client_secret"] = mask_api_key(v_entry.get("client_secret", "")) if v_entry.get("client_secret") else ""
            copy_srv["scopes"] = v_entry.get("scopes") or copy_srv.get("scopes", "")
            copy_srv["authenticated"] = v_entry.get("authenticated", False) if copy_srv["auth_mode"] == "oauth2" else True
        else:
            raw_cmd = copy_srv.get("command") or v_entry.get("command", "")
            raw_args = copy_srv.get("args") if copy_srv.get("args") is not None else v_entry.get("args", [])
            target_bin = v_entry.get("target_bin", "")

            if (str(raw_cmd).endswith("/agy-sh") or raw_cmd == "agy-sh") and isinstance(raw_args, list):
                if len(raw_args) >= 3 and raw_args[0] == "-c":
                    m = re.search(r'exec\s+"([^"]+)"', raw_args[1])
                    if m:
                        copy_srv["command"] = Path(m.group(1)).name
                        copy_srv["args"] = raw_args[3:]
                    else:
                        copy_srv["command"] = v_entry.get("command") or raw_cmd
                        copy_srv["args"] = raw_args
                elif len(raw_args) >= 1 and ("mcp-bin" in str(raw_args[0]) or str(raw_args[0]).startswith("/")):
                    copy_srv["command"] = Path(raw_args[0]).name
                    copy_srv["args"] = raw_args[1:]
                else:
                    copy_srv["command"] = v_entry.get("command") or raw_cmd
                    copy_srv["args"] = raw_args
            elif target_bin and Path(target_bin).exists():
                copy_srv["command"] = Path(target_bin).name
                copy_srv["args"] = [a for a in raw_args if a != target_bin]
            else:
                copy_srv["command"] = raw_cmd
                copy_srv["args"] = raw_args

            all_env = dict(v_entry.get("env") or copy_srv.get("env") or {})
            clean_env = {
                k: v for k, v in all_env.items()
                if k not in ("LD_LIBRARY_PATH", "LD_PRELOAD", "PATH", "SSL_CERT_FILE")
            }
            copy_srv["env"] = {
                k: v if is_secret_reference(v) else (mask_api_key(v) if any(x in k for x in ("KEY", "TOKEN", "SECRET", "PASSWORD")) else v)
                for k, v in clean_env.items()
            }
            copy_srv["downloadUrl"] = v_entry.get("downloadUrl") or copy_srv.get("downloadUrl", "")
            copy_srv["checksum"] = v_entry.get("checksum") or copy_srv.get("checksum", "")
            cmd_name = Path(copy_srv.get("command", "")).name if copy_srv.get("command") else ""
            staged_exists = bool(cmd_name and (MCP_BIN_DIR / name / cmd_name).exists())
            copy_srv["provisioned"] = bool(v_entry.get("provisioned", False) or staged_exists)
        server_list.append(copy_srv)
    return server_list


async def probe_single_mcp_server(name: str) -> dict[str, Any]:
    if not MCP_CONFIG_FILE.exists():
        return {"status": "error", "name": name, "message": "Configuration file not found"}
    try:
        data = json.loads(MCP_CONFIG_FILE.read_text(encoding="utf-8"))
        servers = data.get("mcpServers", {})
    except Exception as exc:
        return {"status": "error", "name": name, "message": f"Cannot read config: {exc}"}

    srv = servers.get(name)
    if not srv:
        return {"status": "error", "name": name, "message": f"Server '{name}' not found in configuration"}

    if srv.get("disabled", False):
        return {"status": "disabled", "name": name, "message": "Server is disabled in configuration"}

    trans = "http" if ("serverUrl" in srv or "url" in srv or srv.get("type") == "http") else "stdio"
    if trans == "http":
        vault = load_mcp_vault()
        vault_entry = vault.get(name, {})
        auth_mode = vault_entry.get("auth_mode") or srv.get("auth_mode", "api_key")
        if auth_mode == "oauth2" and not vault_entry.get("authenticated", False):
            return {"status": "auth_required", "name": name, "message": "Authentication required. Tap Connect to sign in."}

        url = vault_entry.get("upstreamUrl") or srv.get("serverUrl") or srv.get("url") or ""
        if not url:
            return {"status": "error", "name": name, "message": "No endpoint URL configured"}
        if f"/mcp-proxy/{name}" in url and not vault_entry.get("upstreamUrl"):
            return {"status": "error", "name": name, "message": "No upstream URL configured in vault"}
        if not (url.startswith("http://") or url.startswith("https://")):
            url = "http://" + url
        raw_headers = dict(vault_entry.get("headers") or srv.get("headers") or {})
        resolved_headers = {
            hk: resolve_secret_reference(hv) for hk, hv in raw_headers.items()
        }
        if auth_mode == "oauth2":
            tok = await McpOAuth2Manager.get_valid_oauth_token(name)
            if tok:
                resolved_headers["Authorization"] = f"Bearer {tok}"
        loop = asyncio.get_running_loop()

        def _do_http() -> dict[str, Any]:
            import ssl
            t0 = time.time()
            headers = {"User-Agent": f"AntigravityStudio/{APP_VERSION}", **resolved_headers}
            req = urllib.request.Request(url, headers=headers)
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            try:
                with urllib.request.urlopen(req, timeout=5.0, context=ctx) as resp:
                    elapsed = int((time.time() - t0) * 1000)
                    return {"status": "connected", "name": name, "message": f"Reachable (HTTP {resp.status}) · {elapsed}ms"}
            except urllib.error.HTTPError as e:
                elapsed = int((time.time() - t0) * 1000)
                # 401/403 (Auth required) and 405 (Method Not Allowed, e.g. server expects POST for JSON-RPC)
                # indicate an active MCP server running and processing requests.
                if e.code in (401, 403, 405):
                    return {"status": "connected", "name": name, "message": f"Active (HTTP {e.code}) · {elapsed}ms"}
                # If server returns 400 Bad Request to a GET, try an MCP JSON-RPC initialize ping
                if e.code == 400:
                    try:
                        post_headers = dict(headers)
                        post_headers["Content-Type"] = "application/json"
                        ping_body = json.dumps({
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {
                                "protocolVersion": "2024-11-05",
                                "capabilities": {},
                                "clientInfo": {"name": "AntigravityStudio-Probe", "version": APP_VERSION}
                            }
                        }).encode("utf-8")
                        post_req = urllib.request.Request(url, data=ping_body, headers=post_headers, method="POST")
                        with urllib.request.urlopen(post_req, timeout=5.0, context=ctx) as post_resp:
                            elapsed = int((time.time() - t0) * 1000)
                            return {"status": "connected", "name": name, "message": f"Active (HTTP {post_resp.status}) · {elapsed}ms"}
                    except urllib.error.HTTPError as pe:
                        elapsed = int((time.time() - t0) * 1000)
                        if pe.code in (200, 400, 401, 403, 405):
                            return {"status": "connected", "name": name, "message": f"Active (HTTP {pe.code}) · {elapsed}ms"}
                    except Exception:
                        pass
                # Any 5xx code (500, 502, 503, 504, 520..530, etc.) is a server/gateway error and MUST be considered offline
                if e.code >= 500:
                    reason = getattr(e, "reason", "Server Error") or "Server Error"
                    return {"status": "error", "name": name, "message": f"Server Error (HTTP {e.code}: {reason}) · {elapsed}ms"}
                # 404 is an invalid/missing endpoint URL
                elif e.code == 404:
                    return {"status": "error", "name": name, "message": f"Endpoint Not Found (HTTP 404) · {elapsed}ms"}
                else:
                    reason = getattr(e, "reason", "HTTP Error") or "HTTP Error"
                    return {"status": "error", "name": name, "message": f"HTTP {e.code} ({reason}) · {elapsed}ms"}
            except Exception as e:
                msg = str(e)
                if hasattr(e, "reason"):
                    msg = str(e.reason)
                return {"status": "error", "name": name, "message": f"Connection failed: {msg}"}

        return await loop.run_in_executor(None, _do_http)
    else:
        command = srv.get("command") or ""
        if not command:
            return {"status": "error", "name": name, "message": "No command executable configured"}
        exe = shutil.which(command) or (os.path.exists(command) and command)
        if not exe and Path(USR_DIR).exists():
            cand = Path(USR_DIR) / "bin" / command
            if cand.exists():
                exe = str(cand)
        if not exe:
            return {"status": "error", "name": name, "message": f"Executable '{command}' not found in PATH"}

        args = srv.get("args") or []
        if args:
            first_arg = str(args[0])
            if first_arg.endswith((".py", ".sh", ".js")) or "/" in first_arg:
                p = Path(first_arg).expanduser()
                if not p.is_file():
                    return {"status": "error", "name": name, "message": f"Script not found: {Path(first_arg).name}"}
                return {"status": "connected", "name": name, "message": f"Verified: {command} {Path(first_arg).name}"}
        return {"status": "connected", "name": name, "message": f"Verified: {command}"}


async def probe_mcp_health() -> dict[str, dict[str, str]]:
    if not MCP_CONFIG_FILE.exists():
        return {}
    try:
        data = json.loads(MCP_CONFIG_FILE.read_text(encoding="utf-8"))
        servers = data.get("mcpServers", {})
    except Exception:
        return {}

    results = {}
    for name in servers:
        try:
            results[name] = await probe_single_mcp_server(name)
        except Exception as exc:
            results[name] = {"status": "error", "name": name, "message": str(exc)}
    return results


MCP_BIN_DIR = GEMINI_DIR / "mcp-bin"
RESERVED_SYSTEM_BINARIES = {
    "agy", "agy-sh", "sh", "bash", "python", "python3", "node", "npm", "npx",
    "git", "curl", "tar", "zstd", "patchelf"
}
MAX_MCP_DOWNLOAD_BYTES = 150 * 1024 * 1024  # 150 MB
MAX_MCP_UNCOMPRESSED_BYTES = 300 * 1024 * 1024  # 300 MB


def migrate_mcp_storage() -> None:
    """Migrates any existing MCP binaries and configs from /usr/opt/mcp-bin to GEMINI_DIR/mcp-bin,
    and updates mcp_vault.json and mcp_config.json references to ensure seamless execution in PRoot.
    """
    old_opt_dir = USR_DIR / "opt" / "mcp-bin"
    new_bin_dir = GEMINI_DIR / "mcp-bin"
    try:
        new_bin_dir.mkdir(parents=True, exist_ok=True)
        if old_opt_dir.is_dir():
            for child in old_opt_dir.iterdir():
                target = new_bin_dir / child.name
                if not target.exists():
                    shutil.move(str(child), str(target))
                elif child.is_dir():
                    for f in child.iterdir():
                        tf = target / f.name
                        if not tf.exists():
                            shutil.move(str(f), str(tf))
    except Exception as exc:
        logger.debug("Mcp storage migration directory move error: %s", exc)

    try:
        vault = load_mcp_vault()
        v_changed = False
        for sname, sdata in vault.items():
            if sdata.get("transport") == "stdio":
                tbin = sdata.get("target_bin", "")
                if "/usr/opt/mcp-bin/" in str(tbin):
                    new_tbin = str(tbin).replace("/usr/opt/mcp-bin/", f"{GEMINI_DIR.as_posix()}/mcp-bin/")
                    sdata["target_bin"] = new_tbin
                    v_changed = True
                if not sdata.get("args") and tbin and Path(tbin).exists():
                    sub = McpBinaryProvisioner.detect_subcommand(Path(tbin))
                    if sub:
                        sdata["args"] = [sub]
                        v_changed = True
        if v_changed:
            save_mcp_vault(vault)
    except Exception as exc:
        logger.debug("Mcp storage vault migration error: %s", exc)


class McpBinaryProvisioner:
    """Manages on-demand provisioning, safe uncompressing, ELF validation, and isolated staging of Stdio MCP binaries."""

    @classmethod
    def detect_subcommand(cls, file_path: Path) -> Optional[str]:
        """Probes any binary via --help to dynamically discover if it requires a 'stdio' or 'serve' subcommand."""
        if not file_path.exists():
            return None
        try:
            res = subprocess.run(
                [str(USR_DIR / "bin" / "agy-sh"), str(file_path), "--help"],
                capture_output=True,
                text=True,
                timeout=4.0,
                env=_clean_glibc_env(),
            )
            out = (res.stdout + " " + res.stderr).lower()
            if "available commands:" in out or "commands:" in out or "subcommands:" in out:
                if re.search(r"\bstdio\b", out):
                    return "stdio"
                elif re.search(r"\b--stdio\b", out):
                    return "--stdio"
                elif re.search(r"\bserve\b", out):
                    return "serve"
        except Exception as exc:
            logger.debug("Subcommand detection error for %s: %s", file_path.name, exc)
        return None

    @staticmethod
    def sanitize_name(name: str) -> str:
        return re.sub(r"[^a-zA-Z0-9_-]", "", name)

    @staticmethod
    def validate_elf_binary(file_path: Path) -> None:
        """Inspects ELF magic, architecture, machine headers, and Android 15 16KB page alignment."""
        if not file_path.exists():
            raise FileNotFoundError(f"Binary file not found: {file_path}")

        file_size = file_path.stat().st_size
        if file_size < 64:
            raise ValueError(f"File is too small to be a valid executable ({file_size} bytes).")

        with open(file_path, "rb") as f:
            hdr = f.read(64)

            # 1. OS check / Reject non-ELF
            if hdr.startswith(b"\xfe\xed\xfa\xcf") or hdr.startswith(b"\xcf\xfa\xed\xfe") or hdr.startswith(b"\xca\xfe\xba\xbe"):
                raise ValueError("macOS binary detected. Please select the Linux ARM64 release URL.")
            if hdr.startswith(b"MZ"):
                raise ValueError("Windows executable detected. Please select the Linux ARM64 release URL.")
            if not hdr.startswith(b"\x7fELF"):
                raise ValueError("Invalid executable: Not a valid ELF binary.")

            # 2. Architecture & Endianness: 64-bit Little-Endian
            ei_class = hdr[4]
            if ei_class != 2:
                raise ValueError(f"Unsupported ELF class {ei_class}. Only 64-bit ARM64 binaries are supported.")
            ei_data = hdr[5]
            if ei_data != 1:
                raise ValueError(f"Unsupported ELF data encoding {ei_data}. Only Little-Endian is supported.")

            # 3. Executable type: ET_EXEC (2) or ET_DYN (3)
            e_type = int.from_bytes(hdr[16:18], "little")
            if e_type not in (2, 3):
                raise ValueError(f"Invalid ELF type {e_type}. Expected ET_EXEC (2) or ET_DYN (3).")

            # 4. Machine: EM_AARCH64 (0xB7 = 183)
            e_machine = int.from_bytes(hdr[18:20], "little")
            if e_machine != 0xB7:
                if e_machine == 0x3E:
                    arch_name = "x86_64"
                elif e_machine == 0x28:
                    arch_name = "ARM 32-bit"
                else:
                    arch_name = f"machine 0x{e_machine:X}"
                raise ValueError(f"Incompatible architecture: {arch_name} detected. Expected Linux ARM64 (EM_AARCH64).")

            # 5. Android 15 16KB Page Alignment Check
            pagesize = 4096
            try:
                pagesize = os.sysconf("SC_PAGESIZE")
            except Exception:
                pass

            if pagesize >= 16384:
                try:
                    f.seek(32)
                    phoff = int.from_bytes(f.read(8), "little")
                    f.seek(54)
                    phentsize = int.from_bytes(f.read(2), "little")
                    phnum = int.from_bytes(f.read(2), "little")
                    for i in range(phnum):
                        f.seek(phoff + i * phentsize)
                        p_type = int.from_bytes(f.read(4), "little")
                        if p_type == 1:  # PT_LOAD
                            f.seek(phoff + i * phentsize + 48)
                            p_align = int.from_bytes(f.read(8), "little")
                            if p_align < 0x4000:
                                logger.warning(
                                    "Staged binary %s declared PT_LOAD alignment 0x%x < 16KB on 16KB kernel",
                                    file_path.name, p_align
                                )
                except Exception as exc:
                    logger.debug("Could not inspect PT_LOAD headers: %s", exc)

    @classmethod
    async def provision_stdio_binary(
        cls,
        server_name: str,
        command: str,
        download_url: str,
        expected_checksum: Optional[str] = None,
        progress_cb: Optional[Any] = None,
    ) -> tuple[Path, str]:
        """Downloads, unpacks, validates ELF, and stages the binary into /usr/opt/mcp-bin/<server>/<cmd>."""
        sanitized_server = cls.sanitize_name(server_name)
        if not sanitized_server:
            raise ValueError("Invalid server name")

        cmd_base = Path(command).name
        if cmd_base.lower() in RESERVED_SYSTEM_BINARIES:
            raise ValueError(f"Reserved system binary '{cmd_base}' cannot be managed or overwritten.")

        if not download_url.startswith("https://"):
            raise ValueError("Download URL must use secure HTTPS protocol.")

        staging_dir = MCP_BIN_DIR / sanitized_server
        staging_dir.mkdir(parents=True, exist_ok=True)
        target_bin = staging_dir / cmd_base

        # Fast cache check: if already staged and verified, reuse without re-downloading
        if target_bin.exists() and target_bin.is_file() and target_bin.stat().st_size > 0:
            if expected_checksum and expected_checksum.strip():
                clean_exp = expected_checksum.strip().lower()
                try:
                    existing_hash = hashlib.sha256(target_bin.read_bytes()).hexdigest().lower()
                    if existing_hash == clean_exp:
                        cls.validate_elf_binary(target_bin)
                        os.chmod(target_bin, 0o755)
                        logger.info("Stdio binary '%s' already staged with matching checksum: %s", cmd_base, target_bin)
                        if progress_cb:
                            await progress_cb(f"Reusing verified {cmd_base}.", 100)
                        return target_bin, clean_exp
                except Exception as exc:
                    logger.debug("Existing binary checksum check failed: %s", exc)
            else:
                try:
                    existing_hash = hashlib.sha256(target_bin.read_bytes()).hexdigest().lower()
                    cls.validate_elf_binary(target_bin)
                    os.chmod(target_bin, 0o755)
                    logger.info("Stdio binary '%s' already staged at %s", cmd_base, target_bin)
                    if progress_cb:
                        await progress_cb(f"Reusing existing {cmd_base}.", 100)
                    return target_bin, existing_hash
                except Exception as exc:
                    logger.debug("Existing binary check failed: %s", exc)

        logger.info("Provisioning Stdio MCP binary '%s' for '%s' from %s", cmd_base, sanitized_server, download_url)
        if progress_cb:
            await progress_cb(f"Downloading {cmd_base}...", 20)

        # 1. Download stream with quota bounds
        hasher = hashlib.sha256()
        download_buffer = io.BytesIO()
        total_downloaded = 0

        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
            async with client.stream("GET", download_url) as resp:
                if resp.status_code != 200:
                    raise RuntimeError(f"HTTP download failed with status {resp.status_code}")
                content_len = resp.headers.get("Content-Length")
                if content_len and int(content_len) > MAX_MCP_DOWNLOAD_BYTES:
                    raise ValueError(f"Download size {int(content_len)} exceeds maximum quota of 150MB.")
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    total_downloaded += len(chunk)
                    if total_downloaded > MAX_MCP_DOWNLOAD_BYTES:
                        raise ValueError(f"Download exceeded maximum quota of 150MB ({total_downloaded} bytes).")
                    hasher.update(chunk)
                    download_buffer.write(chunk)

        actual_checksum = hasher.hexdigest().lower()

        # 2. Checksum validation / TOFU
        if expected_checksum and expected_checksum.strip():
            clean_expected = expected_checksum.strip().lower()
            if actual_checksum != clean_expected:
                raise ValueError(f"SHA-256 checksum mismatch for {cmd_base}! Expected: {clean_expected}, Got: {actual_checksum}")
            final_checksum = clean_expected
        else:
            final_checksum = actual_checksum
            logger.info("TOFU: Auto-pinned SHA-256 for '%s': %s", cmd_base, final_checksum)

        if progress_cb:
            await progress_cb(f"Extracting and verifying {cmd_base}...", 60)

        # 3. Archive extraction / Zero-Symlink & Quota Bounds
        raw_bytes = download_buffer.getvalue()
        extracted = False
        tmp_target = staging_dir / f".tmp_{cmd_base}_{int(time.time())}"

        try:
            # A. Check for tar archive
            is_tar = False
            if raw_bytes.startswith(b"\x1f\x8b") or raw_bytes.startswith(b"BZh") or raw_bytes.startswith(b"\xfd7zXZ"):
                is_tar = True
            elif len(raw_bytes) > 262 and raw_bytes[257:262] == b"ustar":
                is_tar = True

            if is_tar:
                try:
                    with tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:*") as tar:
                        candidates: list[tarfile.TarInfo] = []
                        total_uncompressed = 0
                        for m in tar.getmembers():
                            # Zero-Symlink Policy: reject symlinks, hardlinks, fifos, devices
                            if m.issym() or m.islnk() or m.isfifo() or m.isdev() or m.ischr():
                                continue
                            if not m.isreg():
                                continue
                            total_uncompressed += m.size
                            if total_uncompressed > MAX_MCP_UNCOMPRESSED_BYTES:
                                raise ValueError(f"Archive uncompressed size exceeds maximum quota of 300MB.")
                            # Exclude doc and metadata files
                            m_name = Path(m.name).name
                            m_lower = m_name.lower()
                            if any(m_lower.endswith(ext) for ext in (".md", ".txt", ".json", ".yaml", ".yml", ".png", ".svg", ".html")):
                                continue
                            if any(m_lower.startswith(p) for p in ("license", "notice", "readme", "copying")):
                                continue
                            candidates.append(m)

                        # Match exact basename or single regular candidate
                        target_member = None
                        for cand in candidates:
                            if Path(cand.name).name == cmd_base:
                                target_member = cand
                                break
                        if not target_member and len(candidates) == 1:
                            target_member = candidates[0]

                        if not target_member:
                            raise ValueError(f"Could not find executable '{cmd_base}' inside archive (found {len(candidates)} candidates).")

                        f_src = tar.extractfile(target_member)
                        if not f_src:
                            raise ValueError(f"Could not extract member '{target_member.name}'.")
                        with open(tmp_target, "wb") as f_dst:
                            shutil.copyfileobj(f_src, f_dst)
                        extracted = True
                except Exception as exc:
                    if not isinstance(exc, ValueError):
                        logger.debug("Tar open failed, trying zip: %s", exc)
                    else:
                        raise

            # B. Check for zip archive
            if not extracted and raw_bytes.startswith(b"PK\x03\x04"):
                with zipfile.ZipFile(io.BytesIO(raw_bytes)) as z:
                    candidates_zip: list[zipfile.ZipInfo] = []
                    total_uncompressed = 0
                    for zi in z.infolist():
                        if zi.is_dir():
                            continue
                        if (zi.external_attr >> 16) & 0o120000 == 0o120000:
                            continue
                        if ".." in zi.filename or zi.filename.startswith("/"):
                            continue
                        total_uncompressed += zi.file_size
                        if total_uncompressed > MAX_MCP_UNCOMPRESSED_BYTES:
                            raise ValueError("Zip uncompressed size exceeds maximum quota of 300MB.")
                        zi_name = Path(zi.filename).name
                        zi_lower = zi_name.lower()
                        if any(zi_lower.endswith(ext) for ext in (".md", ".txt", ".json", ".yaml", ".yml", ".png", ".svg")):
                            continue
                        if any(zi_lower.startswith(p) for p in ("license", "notice", "readme", "copying")):
                            continue
                        candidates_zip.append(zi)

                    target_zip = None
                    for cz in candidates_zip:
                        if Path(cz.filename).name == cmd_base:
                            target_zip = cz
                            break
                    if not target_zip and len(candidates_zip) == 1:
                        target_zip = candidates_zip[0]

                    if not target_zip:
                        raise ValueError(f"Could not find executable '{cmd_base}' inside zip archive.")

                    with z.open(target_zip) as z_src, open(tmp_target, "wb") as z_dst:
                        shutil.copyfileobj(z_src, z_dst)
                    extracted = True

            # C. Raw binary fallback
            if not extracted:
                if total_downloaded > MAX_MCP_UNCOMPRESSED_BYTES:
                    raise ValueError("Binary size exceeds maximum quota of 300MB.")
                with open(tmp_target, "wb") as f_dst:
                    f_dst.write(raw_bytes)
                extracted = True

            # 4. Comprehensive ELF Validation Gate
            cls.validate_elf_binary(tmp_target)

            # Atomic commit & chmod 0755
            os.chmod(tmp_target, 0o755)
            if target_bin.exists():
                target_bin.unlink()
            tmp_target.rename(target_bin)
            os.chmod(target_bin, 0o755)

            if progress_cb:
                await progress_cb(f"Staged {cmd_base} successfully.", 100)

            logger.info("Successfully provisioned Stdio MCP binary: %s", target_bin)
            return target_bin, final_checksum

        finally:
            if tmp_target.exists():
                try:
                    tmp_target.unlink()
                except Exception:
                    pass


_pending_oauth_sessions: dict[str, dict[str, Any]] = {}
_completed_oauth_sessions: dict[str, dict[str, Any]] = {}
_oauth_refresh_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
OAUTH_SESSIONS_FILE = TMP_DIR / ".oauth_sessions.json"


def _load_oauth_sessions() -> tuple[dict[str, Any], dict[str, Any]]:
    global _pending_oauth_sessions, _completed_oauth_sessions
    try:
        if OAUTH_SESSIONS_FILE.exists():
            data = json.loads(OAUTH_SESSIONS_FILE.read_text(encoding="utf-8"))
            now = time.time()
            p = {k: v for k, v in data.get("pending", {}).items() if now - v.get("created_at", 0) <= 900}
            c = {k: v for k, v in data.get("completed", {}).items() if now - v.get("completed_at", 0) <= 1800}
            _pending_oauth_sessions.update(p)
            _completed_oauth_sessions.update(c)
    except Exception as exc:
        logger.debug("Failed loading OAuth sessions file: %s", exc)
    return _pending_oauth_sessions, _completed_oauth_sessions


def _save_oauth_sessions() -> None:
    try:
        now = time.time()
        p = {k: v for k, v in _pending_oauth_sessions.items() if now - v.get("created_at", 0) <= 900}
        c = {k: v for k, v in _completed_oauth_sessions.items() if now - v.get("completed_at", 0) <= 1800}
        atomic_write_secure(str(OAUTH_SESSIONS_FILE), json.dumps({"pending": p, "completed": c}, indent=2), mode=0o600)
    except Exception as exc:
        logger.debug("Failed saving OAuth sessions file: %s", exc)


def _render_oauth_success_html(server_name: str) -> str:
    safe_sname = re.sub(r"[^a-zA-Z0-9_-]", "", server_name)
    return f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Authentication Successful</title>
  <style>
    body {{ background: #121212; color: #e0e0e0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; display: flex; flex-direction: column; align-items: center; justify-content: center; height: 100vh; margin: 0; padding: 20px; box-sizing: border-box; text-align: center; }}
    .card {{ background: #1e1e1e; border: 1px solid #333; border-radius: 12px; padding: 24px; max-width: 400px; width: 100%; box-shadow: 0 4px 12px rgba(0,0,0,0.5); }}
    .icon {{ font-size: 44px; color: #10b981; margin-bottom: 12px; }}
    h2 {{ margin: 0 0 8px 0; font-size: 20px; color: #fff; }}
    p {{ margin: 0 0 16px 0; font-size: 14px; color: #9ca3af; }}
    .btn {{ background: #2563eb; color: #fff; border: none; padding: 10px 20px; border-radius: 6px; font-size: 14px; font-weight: 600; cursor: pointer; text-decoration: none; display: inline-block; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="icon">&#10003;</div>
    <h2>Authentication Successful</h2>
    <p>Connected to <b>{safe_sname}</b>. Returning to Antigravity Studio...</p>
    <button class="btn" onclick="window.close()">Return to App</button>
  </div>
  <script>
    setTimeout(function() {{
      window.close();
    }}, 600);
  </script>
</body>
</html>"""


class McpOAuth2Manager:
    """Manages OAuth 2.1 PKCE discovery, authentication, Chrome Custom Tab auto-dismiss, and locked token refreshes."""

    @staticmethod
    async def discover_oauth_endpoints(upstream_url: str) -> dict[str, str]:
        """Performs 3-tier discovery: RFC 9728 (resource_metadata), RFC 8414 (well-known), and static provider presets."""
        parsed = urllib.parse.urlparse(upstream_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        endpoints: dict[str, str] = {}

        # 1. RFC 9728 Probe: Send GET to upstream_url and check WWW-Authenticate resource_metadata
        try:
            async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
                probe_resp = await client.get(upstream_url)
                if probe_resp.status_code == 401:
                    auth_hdr = probe_resp.headers.get("WWW-Authenticate", "")
                    meta_match = re.search(r'resource_metadata="([^"]+)"', auth_hdr)
                    if meta_match:
                        meta_url = meta_match.group(1)
                        if not meta_url.startswith("http"):
                            meta_url = urllib.parse.urljoin(upstream_url, meta_url)
                        meta_resp = await client.get(meta_url)
                        if meta_resp.status_code == 200:
                            meta_json = meta_resp.json()
                            if "authorization_endpoint" in meta_json:
                                endpoints["authorization_endpoint"] = meta_json["authorization_endpoint"]
                            if "token_endpoint" in meta_json:
                                endpoints["token_endpoint"] = meta_json["token_endpoint"]
                            if "registration_endpoint" in meta_json:
                                endpoints["registration_endpoint"] = meta_json["registration_endpoint"]
                            auth_servers = meta_json.get("authorization_servers", [])
                            if auth_servers and isinstance(auth_servers, list):
                                origin = auth_servers[0].rstrip("/")
        except Exception as exc:
            logger.debug("RFC 9728 probe failed for %s: %s", upstream_url, exc)

        if "authorization_endpoint" in endpoints and "token_endpoint" in endpoints:
            return endpoints

        # 2. RFC 8414 / OpenID Discovery
        for well_known_path in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/openid-configuration",
        ):
            try:
                disc_url = f"{origin}{well_known_path}"
                async with httpx.AsyncClient(timeout=5.0, follow_redirects=True) as client:
                    resp = await client.get(disc_url)
                    if resp.status_code == 200:
                        data = resp.json()
                        if "authorization_endpoint" in data:
                            endpoints["authorization_endpoint"] = data["authorization_endpoint"]
                        if "token_endpoint" in data:
                            endpoints["token_endpoint"] = data["token_endpoint"]
                        if "registration_endpoint" in data:
                            endpoints["registration_endpoint"] = data["registration_endpoint"]
                        if "authorization_endpoint" in endpoints and "token_endpoint" in endpoints:
                            return endpoints
            except Exception as exc:
                logger.debug("Discovery on %s failed: %s", well_known_path, exc)

        # 3. Known Static Provider Fallbacks
        host_lower = parsed.netloc.lower()
        if "github" in host_lower:
            endpoints.setdefault("authorization_endpoint", "https://github.com/login/oauth/authorize")
            endpoints.setdefault("token_endpoint", "https://github.com/login/oauth/access_token")
        elif "google" in host_lower:
            endpoints.setdefault("authorization_endpoint", "https://accounts.google.com/o/oauth2/v2/auth")
            endpoints.setdefault("token_endpoint", "https://oauth2.googleapis.com/token")
        elif "slack" in host_lower:
            endpoints.setdefault("authorization_endpoint", "https://slack.com/oauth/v2/authorize")
            endpoints.setdefault("token_endpoint", "https://slack.com/api/oauth.v2.access")

        return endpoints

    @classmethod
    async def initiate_oauth_flow(cls, server_name: str, redirect_uri: str) -> str:
        """Discovers endpoints, handles DCR if applicable, generates PKCE, and constructs the browser auth URL."""
        vault = load_mcp_vault()
        s_entry = vault.get(server_name)
        if not s_entry:
            raise ValueError(f"Server '{server_name}' not found in MCP vault.")

        upstream_url = s_entry.get("upstreamUrl", "")
        if not upstream_url:
            raise ValueError(f"Server '{server_name}' has no upstream URL configured.")

        endpoints = await cls.discover_oauth_endpoints(upstream_url)
        auth_ep = endpoints.get("authorization_endpoint")
        token_ep = endpoints.get("token_endpoint")
        reg_ep = endpoints.get("registration_endpoint")

        if not auth_ep or not token_ep:
            raise ValueError(f"Could not discover OAuth authorization/token endpoints for {upstream_url}. Please configure Client ID manually.")

        client_id = s_entry.get("client_id", "").strip()

        # Dynamic Client Registration (RFC 7591)
        if not client_id and reg_ep:
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    reg_payload = {
                        "redirect_uris": [redirect_uri],
                        "client_name": "Antigravity Studio",
                        "token_endpoint_auth_method": "none",
                        "grant_types": ["authorization_code", "refresh_token"],
                        "response_types": ["code"],
                    }
                    reg_resp = await client.post(reg_ep, json=reg_payload)
                    if reg_resp.status_code in (200, 201):
                        reg_data = reg_resp.json()
                        client_id = reg_data.get("client_id", "")
                        if client_id:
                            s_entry["client_id"] = client_id
                            save_mcp_vault(vault)
            except Exception as exc:
                logger.warning("Dynamic Client Registration failed: %s", exc)

        if not client_id:
            raise ValueError(f"Client ID required for OAuth with {server_name}. Please specify Client ID in settings.")

        # PKCE Generation: RFC 7636
        code_verifier = secrets.token_urlsafe(64)
        hashed = hashlib.sha256(code_verifier.encode("ascii")).digest()
        code_challenge = base64.urlsafe_b64encode(hashed).decode("ascii").rstrip("=")
        state = secrets.token_hex(24)

        scopes = s_entry.get("scopes", "").strip()
        client_secret = s_entry.get("client_secret", "").strip()

        _pending_oauth_sessions[state] = {
            "server_name": server_name,
            "code_verifier": code_verifier,
            "token_endpoint": token_ep,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "scopes": scopes,
            "created_at": time.time(),
        }
        _save_oauth_sessions()

        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        if scopes:
            params["scope"] = scopes

        sep = "&" if "?" in auth_ep else "?"
        auth_url = f"{auth_ep}{sep}{urllib.parse.urlencode(params)}"
        logger.info("Initiated OAuth 2.1 PKCE flow for %s (state=%s)", server_name, state[:8])
        return auth_url

    @classmethod
    async def handle_oauth_callback(cls, request: Request, web_server: Any) -> Response:
        """Processes /oauth/callback, exchanges authorization code for tokens, saves into Keystore, and returns auto-dismiss HTML."""
        qs = request.path.split("?", 1)[1] if "?" in request.path else ""
        query_map = urllib.parse.parse_qs(qs)

        state = query_map.get("state", [""])[0]
        code = query_map.get("code", [""])[0]
        error = query_map.get("error", [""])[0]

        if error:
            error_desc = query_map.get("error_description", [error])[0]
            return Response(
                int(HTTPStatus.BAD_REQUEST),
                "Bad Request",
                Headers([("Content-Type", "text/html; charset=utf-8")]),
                f"<html><body style='background:#121212;color:#ef4444;font-family:sans-serif;padding:30px;text-align:center;'><h2>Authentication Failed</h2><p>{error_desc}</p></body></html>".encode("utf-8"),
            )

        _load_oauth_sessions()

        if state and state in _completed_oauth_sessions:
            c_info = _completed_oauth_sessions[state]
            safe_sname = re.sub(r"[^a-zA-Z0-9_-]", "", c_info.get("server_name", "server"))
            return Response(
                int(HTTPStatus.OK),
                "OK",
                Headers([("Content-Type", "text/html; charset=utf-8")]),
                _render_oauth_success_html(safe_sname).encode("utf-8"),
            )

        session = _pending_oauth_sessions.pop(state, None)
        if not session:
            _load_oauth_sessions()
            session = _pending_oauth_sessions.pop(state, None)

        if not session or time.time() - session.get("created_at", 0) > 900:  # 15 min expiry
            vault = load_mcp_vault()
            recent_srv = None
            for sname, sdata in vault.items():
                if sdata.get("auth_mode") == "oauth2" and sdata.get("authenticated"):
                    if time.time() - sdata.get("created_at", 0) < 900 or time.time() - sdata.get("authenticated_at", 0) < 900:
                        recent_srv = sname
                        break
            if recent_srv:
                return Response(
                    int(HTTPStatus.OK),
                    "OK",
                    Headers([("Content-Type", "text/html; charset=utf-8")]),
                    _render_oauth_success_html(recent_srv).encode("utf-8"),
                )
            return Response(
                int(HTTPStatus.BAD_REQUEST),
                "Bad Request",
                Headers([("Content-Type", "text/html; charset=utf-8")]),
                b"<html><body style='background:#121212;color:#ef4444;font-family:sans-serif;padding:30px;text-align:center;'><h2>Authentication Session Expired</h2><p>Please return to the app and retry.</p></body></html>",
            )

        server_name = session["server_name"]
        token_ep = session["token_endpoint"]
        code_verifier = session["code_verifier"]
        client_id = session["client_id"]
        client_secret = session.get("client_secret", "")
        redirect_uri = session["redirect_uri"]

        token_payload = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": code_verifier,
        }
        if client_secret:
            token_payload["client_secret"] = resolve_secret_reference(client_secret)

        # Token exchange
        token_data: dict[str, Any] = {}
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                res = await client.post(
                    token_ep,
                    data=token_payload,
                    headers={"Accept": "application/json"},
                )
                if res.status_code == 200:
                    try:
                        token_data = res.json()
                    except Exception:
                        token_data = dict(urllib.parse.parse_qsl(res.text))
                else:
                    logger.error("Token exchange failed: %s %s", res.status_code, res.text)
                    return Response(
                        int(HTTPStatus.BAD_REQUEST),
                        "Bad Request",
                        Headers([("Content-Type", "text/html; charset=utf-8")]),
                        f"<html><body style='background:#121212;color:#ef4444;font-family:sans-serif;padding:30px;text-align:center;'><h2>Token Exchange Failed</h2><p>{res.text}</p></body></html>".encode("utf-8"),
                    )
        except Exception as exc:
            logger.error("Token request exception: %s", exc)
            return Response(
                int(HTTPStatus.INTERNAL_SERVER_ERROR),
                "Internal Server Error",
                Headers([("Content-Type", "text/html; charset=utf-8")]),
                f"<html><body style='background:#121212;color:#ef4444;font-family:sans-serif;padding:30px;text-align:center;'><h2>Connection Error</h2><p>{exc}</p></body></html>".encode("utf-8"),
            )

        access_token = token_data.get("access_token", "")
        refresh_token = token_data.get("refresh_token", "")
        expires_in = float(token_data.get("expires_in", 3600))
        expires_at = time.time() + expires_in

        if "error" in token_data or not access_token:
            err_code = token_data.get("error", "missing_token")
            err_desc = token_data.get("error_description") or token_data.get("error_uri") or "No access token received from authorization server."
            logger.error("Token exchange failed for %s: %s - %s", server_name, err_code, err_desc)
            return Response(
                int(HTTPStatus.BAD_REQUEST),
                "Bad Request",
                Headers([("Content-Type", "text/html; charset=utf-8")]),
                f"<html><body style='background:#121212;color:#ef4444;font-family:sans-serif;padding:30px;text-align:center;'><h2 style='color:#ef4444;'>Authentication Error: {err_code}</h2><p style='color:#e2e8f0;margin-top:12px;font-size:14px;'>{err_desc}</p><p style='font-size:12px;color:#94a3b8;margin-top:20px;'>If using GitHub OAuth, ensure both Client ID and Client Secret from your GitHub Developer OAuth App are configured in Settings.</p></body></html>".encode("utf-8"),
            )

        # Store tokens securely in Android Keystore Vault
        token_bundle = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": expires_at,
            "token_endpoint": token_ep,
            "client_id": client_id,
            "scopes": session.get("scopes", ""),
        }
        vault_key = f"__MCP_OAUTH_{server_name}__"
        query_keystore_vault("save_key", name=vault_key, value=json.dumps(token_bundle), description="OAuth 2.1 Token Bundle")

        # Mark authenticated in MCP vault
        vault = load_mcp_vault()
        if server_name in vault:
            vault[server_name]["authenticated"] = True
            vault[server_name]["auth_mode"] = "oauth2"
            vault[server_name]["authenticated_at"] = time.time()
            save_mcp_vault(vault)

        _completed_oauth_sessions[state] = {
            "server_name": server_name,
            "completed_at": time.time(),
        }
        _save_oauth_sessions()

        # Broadcast WebSocket notification and dismiss Custom Tab
        await web_server.broadcast({
            "type": "mcp_oauth_success",
            "server": server_name,
        })
        await web_server.broadcast({
            "type": "mcp_oauth_callback_completed",
            "server": server_name,
        })
        await web_server.broadcast({
            "type": "mcp_servers_list",
            "servers": load_masked_mcp_servers(),
        })

        return Response(
            int(HTTPStatus.OK),
            "OK",
            Headers([("Content-Type", "text/html; charset=utf-8")]),
            _render_oauth_success_html(server_name).encode("utf-8"),
        )

    @classmethod
    async def get_valid_oauth_token(cls, server_name: str) -> Optional[str]:
        """Double-checked locking pattern for OAuth token retrieval and auto-refresh."""
        vault_key = f"__MCP_OAUTH_{server_name}__"
        res = query_keystore_vault("get_key", name=vault_key)
        raw_val = res.get("value")
        if not raw_val:
            return None

        try:
            bundle = json.loads(raw_val)
        except Exception:
            return None

        access_token = bundle.get("access_token")
        expires_at = float(bundle.get("expires_at", 0))

        # Fast path: Token is still valid for > 60 seconds
        if access_token and expires_at > time.time() + 60:
            return access_token

        # Slow path: Double-checked lock refresh
        async with _oauth_refresh_locks[server_name]:
            # Re-check after acquiring lock
            res = query_keystore_vault("get_key", name=vault_key)
            raw_val = res.get("value")
            if raw_val:
                try:
                    bundle = json.loads(raw_val)
                    access_token = bundle.get("access_token")
                    expires_at = float(bundle.get("expires_at", 0))
                    if access_token and expires_at > time.time() + 60:
                        return access_token
                except Exception:
                    pass

            refresh_token = bundle.get("refresh_token")
            token_ep = bundle.get("token_endpoint")
            client_id = bundle.get("client_id", "")

            if not refresh_token or not token_ep:
                logger.warning("No refresh token available for %s", server_name)
                return access_token  # Return last known token as best effort

            logger.info("Auto-refreshing OAuth 2.1 token for %s", server_name)
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    refresh_payload = {
                        "grant_type": "refresh_token",
                        "refresh_token": refresh_token,
                        "client_id": client_id,
                    }
                    resp = await client.post(
                        token_ep,
                        data=refresh_payload,
                        headers={"Accept": "application/json"},
                    )
                    if resp.status_code == 200:
                        refreshed_data = resp.json()
                        new_access = refreshed_data.get("access_token")
                        if new_access:
                            bundle["access_token"] = new_access
                            if refreshed_data.get("refresh_token"):
                                bundle["refresh_token"] = refreshed_data["refresh_token"]
                            new_exp_in = float(refreshed_data.get("expires_in", 3600))
                            bundle["expires_at"] = time.time() + new_exp_in
                            query_keystore_vault("save_key", name=vault_key, value=json.dumps(bundle), description="OAuth 2.1 Token Bundle")
                            logger.info("Successfully refreshed OAuth 2.1 token for %s", server_name)
                            return new_access
                    else:
                        logger.error("Failed to refresh token for %s: %s %s", server_name, resp.status_code, resp.text)
            except Exception as exc:
                logger.error("Exception during token refresh for %s: %s", server_name, exc)

            return access_token


async def add_mcp_server(
    name: str,
    transport: str,
    url_or_command: str,
    args: Optional[list[str]] = None,
    headers: Optional[dict[str, str]] = None,
    env: Optional[dict[str, str]] = None,
    download_url: Optional[str] = None,
    checksum: Optional[str] = None,
    auth_mode: str = "api_key",
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    scopes: Optional[str] = None,
    progress_cb: Optional[Any] = None,
) -> dict[str, Any]:
    name = re.sub(r"\s+", "-", str(name or "").strip())
    if not re.match(r"^[a-zA-Z0-9_-]+$", name):
        raise ValueError("Server name must be alphanumeric with hyphens or underscores")

    trans = transport.lower()
    vault = load_mcp_vault()

    if trans == "http":
        existing_headers = vault.get(name, {}).get("headers", {})
        final_headers = {}
        for hk, hv in (headers or {}).items():
            if "••••" in str(hv) and hk in existing_headers:
                final_headers[hk] = existing_headers[hk]
            else:
                final_headers[hk] = hv

        is_oauth = (auth_mode == "oauth2")
        existing_secret = vault.get(name, {}).get("client_secret", "")
        final_secret = existing_secret if (client_secret and "••••" in client_secret) else (client_secret or existing_secret or "")
        vault[name] = {
            "enabled": True,
            "transport": "http",
            "upstreamUrl": url_or_command,
            "auth_mode": "oauth2" if is_oauth else "api_key",
            "client_id": client_id or "",
            "client_secret": final_secret,
            "scopes": scopes or "",
            "authenticated": False if is_oauth else True,
            "headers": {} if is_oauth else final_headers,
            "created_at": int(time.time()),
        }
        save_mcp_vault(vault)
        proxy_url = f"http://127.0.0.1:{PORT}/mcp-proxy/{name}"
        cmd = [str(AGY_BIN), "mcp", "add", "--type", "http", name, proxy_url]
    else:  # stdio
        existing_env = vault.get(name, {}).get("env", {})
        final_env = {}
        for ek, ev in (env or {}).items():
            if "••••" in str(ev) and ek in existing_env:
                final_env[ek] = existing_env[ek]
            else:
                final_env[ek] = ev

        staged_bin = None
        pinned_csum = checksum
        if download_url and download_url.strip():
            staged_bin, pinned_csum = await McpBinaryProvisioner.provision_stdio_binary(
                server_name=name,
                command=url_or_command,
                download_url=download_url.strip(),
                expected_checksum=checksum,
                progress_cb=progress_cb,
            )

        user_args = list(args or [])
        if staged_bin and not user_args:
            detected = McpBinaryProvisioner.detect_subcommand(staged_bin)
            if detected:
                logger.info("Auto-detected subcommand '%s' for Stdio binary '%s'", detected, Path(staged_bin).name)
                user_args.append(detected)

        vault[name] = {
            "enabled": True,
            "transport": "stdio",
            "command": url_or_command,
            "target_bin": str(staged_bin) if staged_bin else "",
            "args": user_args,
            "env": final_env,
            "downloadUrl": download_url.strip() if download_url else "",
            "checksum": pinned_csum or "",
            "provisioned": bool(staged_bin),
            "created_at": int(time.time()),
        }
        save_mcp_vault(vault)
        merged_env = {
            "PATH": f"{USR_DIR}/bin:/system/bin",
            "LD_LIBRARY_PATH": f"{USR_DIR}/lib",
            "LD_PRELOAD": f"{USR_DIR}/lib/libagy_shim.so",
            "SSL_CERT_FILE": f"{USR_DIR}/etc/tls/cert.pem",
        }
        if final_env:
            for ek, ev in final_env.items():
                merged_env[ek] = resolve_secret_reference(ev)
        cmd = [str(AGY_BIN), "mcp", "add", "--type", "stdio"]
        for ek, ev in merged_env.items():
            if ek and ev:
                cmd.extend(["-e", f"{ek}={ev}"])

        if staged_bin:
            cmd.extend([
                name,
                str(USR_DIR / "bin" / "agy-sh"),
                str(staged_bin),
            ])
            if user_args:
                cmd.extend(user_args)
        else:
            cmd.extend([name, url_or_command])
            if user_args:
                cmd.extend(user_args)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_clean_glibc_env(),
    )
    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15.0)
    if proc.returncode != 0:
        raise RuntimeError(f"agy mcp add failed: {stderr.decode('utf-8', 'replace')}")

    if MCP_CONFIG_FILE.exists():
        try:
            cdata = json.loads(MCP_CONFIG_FILE.read_text(encoding="utf-8"))
            if name in cdata.get("mcpServers", {}):
                if trans == "http":
                    cdata["mcpServers"][name]["upstreamUrl"] = url_or_command
                    if is_oauth:
                        cdata["mcpServers"][name]["auth_mode"] = "oauth2"
                        if client_id:
                            cdata["mcpServers"][name]["client_id"] = client_id
                        if scopes:
                            cdata["mcpServers"][name]["scopes"] = scopes
                    cdata["mcpServers"][name].pop("headers", None)
                else:
                    if staged_bin:
                        cdata["mcpServers"][name]["command"] = str(USR_DIR / "bin" / "agy-sh")
                        cdata["mcpServers"][name]["args"] = [str(staged_bin)] + user_args
                    if download_url:
                        cdata["mcpServers"][name]["downloadUrl"] = download_url.strip()
                    if pinned_csum:
                        cdata["mcpServers"][name]["checksum"] = pinned_csum
                atomic_write_secure(str(MCP_CONFIG_FILE), json.dumps(cdata, indent=2) + "\n", mode=0o600)
        except Exception:
            pass

    if MCP_CONFIG_FILE.exists():
        os.chmod(str(MCP_CONFIG_FILE), 0o600)
    return {"status": "ok", "name": name, "transport": trans}


async def toggle_mcp_server(name: str, enabled: bool) -> dict[str, Any]:
    vault = load_mcp_vault()
    if name in vault:
        vault[name]["enabled"] = enabled
        save_mcp_vault(vault)

    server_entry = vault.get(name, {})
    trans = server_entry.get("transport", "http")

    if MCP_CONFIG_FILE.exists():
        try:
            cdata = json.loads(MCP_CONFIG_FILE.read_text(encoding="utf-8"))
            if name in cdata.get("mcpServers", {}):
                cdata["mcpServers"][name]["disabled"] = not enabled
                if trans == "stdio":
                    if not enabled:
                        if "env" in cdata["mcpServers"][name]:
                            server_entry["env"] = cdata["mcpServers"][name].pop("env")
                        if "args" in cdata["mcpServers"][name]:
                            server_entry["args"] = cdata["mcpServers"][name].get("args", [])
                            cdata["mcpServers"][name]["args"] = []
                        cdata["mcpServers"][name]["command"] = "/bin/false"
                        save_mcp_vault(vault)
                    else:
                        target_bin = server_entry.get("target_bin")
                        if target_bin and Path(target_bin).exists():
                            cdata["mcpServers"][name]["command"] = str(USR_DIR / "bin" / "agy-sh")
                            user_args = [a for a in server_entry.get("args", []) if a != str(target_bin) and a != "-c" and not str(a).startswith("exec ")]
                            if not user_args:
                                detected_sub = McpBinaryProvisioner.detect_subcommand(Path(target_bin))
                                if detected_sub:
                                    user_args = [detected_sub]
                                    server_entry["args"] = user_args
                                    save_mcp_vault(vault)
                            cdata["mcpServers"][name]["args"] = [str(target_bin)] + user_args
                        else:
                            cdata["mcpServers"][name]["command"] = server_entry.get("command", "")
                            cdata["mcpServers"][name]["args"] = server_entry.get("args", [])
                        if server_entry.get("env"):
                            cdata["mcpServers"][name]["env"] = server_entry.get("env")
                else:
                    cdata["mcpServers"][name]["serverUrl"] = f"http://127.0.0.1:{PORT}/mcp-proxy/{name}"
                    cdata["mcpServers"][name].pop("headers", None)
                    cdata["mcpServers"][name].pop("url", None)
                atomic_write_secure(str(MCP_CONFIG_FILE), json.dumps(cdata, indent=2) + "\n", mode=0o600)
        except Exception as e:
            logger.warning("Error neutralizing MCP %s in config: %s", name, e)

    # Quarantine or restore schema directories in ~/.gemini/antigravity-cli/mcp/
    active_schema_dir = MCP_DIR / name
    disabled_schema_dir = MCP_DISABLED_DIR / name
    if not enabled:
        if active_schema_dir.is_dir():
            try:
                MCP_DISABLED_DIR.mkdir(parents=True, exist_ok=True)
                if disabled_schema_dir.exists():
                    shutil.rmtree(disabled_schema_dir)
                shutil.move(str(active_schema_dir), str(disabled_schema_dir))
            except Exception as exc:
                logger.warning("Error quarantining disabled MCP %s: %s", name, exc)
    else:
        if disabled_schema_dir.is_dir() and not active_schema_dir.exists():
            try:
                MCP_DIR.mkdir(parents=True, exist_ok=True)
                shutil.move(str(disabled_schema_dir), str(active_schema_dir))
            except Exception as exc:
                logger.warning("Error restoring enabled MCP %s: %s", name, exc)

    sub = "enable" if enabled else "disable"
    try:
        cmd = [str(AGY_BIN), "mcp", sub, name]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_clean_glibc_env(),
        )
        await asyncio.wait_for(proc.communicate(), timeout=10.0)
    except Exception as e:
        logger.warning("agy mcp %s warning for %s: %s", sub, name, e)

    if MCP_CONFIG_FILE.exists():
        os.chmod(str(MCP_CONFIG_FILE), 0o600)
    return {"status": "ok", "name": name, "enabled": enabled}


async def delete_mcp_server(name: str) -> dict[str, Any]:
    vault = load_mcp_vault()
    if name in vault:
        del vault[name]
        save_mcp_vault(vault)

    try:
        cmd = [str(AGY_BIN), "mcp", "remove", name]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_clean_glibc_env(),
        )
        await asyncio.wait_for(proc.communicate(), timeout=8.0)
    except Exception as exc:
        logger.warning("agy mcp remove warning for %s: %s", name, exc)

    if MCP_CONFIG_FILE.exists():
        try:
            data = json.loads(MCP_CONFIG_FILE.read_text(encoding="utf-8"))
            if "mcpServers" in data and name in data["mcpServers"]:
                del data["mcpServers"][name]
                atomic_write_secure(str(MCP_CONFIG_FILE), json.dumps(data, indent=2) + "\n", mode=0o600)
        except Exception as exc:
            logger.warning("Failed pruning %s from %s: %s", name, MCP_CONFIG_FILE, exc)

    active_schema_dir = MCP_DIR / name
    disabled_schema_dir = MCP_DISABLED_DIR / name
    if active_schema_dir.is_dir():
        try:
            shutil.rmtree(active_schema_dir)
        except Exception:
            pass
    if disabled_schema_dir.is_dir():
        try:
            shutil.rmtree(disabled_schema_dir)
        except Exception:
            pass

    return {"status": "ok", "name": name}


async def check_github_updates() -> dict[str, Any]:
    installed_version = os.environ.get("AGY_APP_VERSION", APP_VERSION)
    installed_code = int(os.environ.get("AGY_APP_VERSION_CODE", "47"))
    url = "https://api.github.com/repos/MisterMoeGreen/Antigravity-Studio-App/releases/latest"

    cmd = ["curl", "-sSL", "-H", f"User-Agent: AntigravityStudio/{APP_VERSION}", url]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_clean_glibc_env(),
    )
    stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=8.0)
    if proc.returncode != 0 or not stdout:
        return {"status": "error", "message": "Failed to connect to GitHub releases"}

    try:
        data = json.loads(stdout.decode("utf-8"))
    except Exception as exc:
        return {"status": "error", "message": f"Malformed JSON from releases API: {exc}"}

    tag_name = data.get("tag_name", "").lstrip("v")
    body = data.get("body", "")
    download_url = None
    remote_code = None

    for asset in data.get("assets", []):
        aname = asset.get("name", "")
        if aname == "release-metadata.json":
            meta_url = asset.get("browser_download_url")
            try:
                mproc = await asyncio.create_subprocess_exec(
                    "curl", "-sSL", meta_url,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                )
                mstdout, _ = await asyncio.wait_for(mproc.communicate(), timeout=5.0)
                if mproc.returncode == 0 and mstdout:
                    mjson = json.loads(mstdout.decode("utf-8"))
                    remote_code = mjson.get("version_code")
            except Exception:
                pass
        elif aname.endswith(".apk") and not download_url:
            download_url = asset.get("browser_download_url")

    has_update = False
    if remote_code and remote_code > installed_code:
        has_update = True
    elif tag_name and tag_name != installed_version.lstrip("v"):
        try:
            r_parts = [int(p) for p in tag_name.split("-")[0].split(".")]
            l_parts = [int(p) for p in installed_version.lstrip("v").split("-")[0].split(".")]
            max_len = max(len(r_parts), len(l_parts))
            r_parts += [0] * (max_len - len(r_parts))
            l_parts += [0] * (max_len - len(l_parts))
            if r_parts > l_parts:
                has_update = True
        except Exception:
            if tag_name != installed_version.lstrip("v"):
                has_update = True

    up_to_date = not has_update
    clean_latest = ("v" + tag_name) if not tag_name.startswith("v") else tag_name
    clean_current = ("v" + installed_version.lstrip("v"))

    return {
        "status": "ok",
        "has_update": has_update,
        "up_to_date": up_to_date,
        "current_version": clean_current,
        "current_code": installed_code,
        "latest_version": clean_latest,
        "latest_code": remote_code,
        "download_url": download_url,
        "changelog": body,
    }


# ---------------------------------------------------------------------------
# Direct Google Antigravity CLI Engine Management & On-Device VA39 Patching
# (v1.7.1 Autonomous Ingestion, Cryptographic Verification & Forced Epochs)
# ---------------------------------------------------------------------------

ENGINE_OPT_DIR = USR_DIR / "opt" / "agy"
ENGINE_BIN = ENGINE_OPT_DIR / "agy"
ENGINE_VERSION_FILE = ENGINE_OPT_DIR / "version.json"
ENGINE_STAGING_DIR = ENGINE_OPT_DIR / ".staging"
GLIBC_LD_PATH = USR_DIR / "glibc" / "lib" / "ld-linux-aarch64.so.1"
GLIBC_LIB_DIR = USR_DIR / "glibc" / "lib"

GOOGLE_AGY_MANIFEST_URL = "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/linux_arm64.json"
GOOGLE_GCS_URL_PREFIX = "https://storage.googleapis.com/antigravity-public/antigravity-cli/"

AGY_MIN_VERSION = os.environ.get("AGY_MIN_VERSION", "1.6.6")
CURRENT_ENGINE_COMPAT_EPOCH = int(os.environ.get("ENGINE_COMPAT_EPOCH", "1"))
FORCE_ENGINE_UPDATE = os.environ.get("FORCE_ENGINE_UPDATE", "false").lower() == "true"

_engine_install_lock = asyncio.Lock()


def _parse_semver(ver_str: Optional[str]) -> tuple[int, ...]:
    if not ver_str:
        return (0, 0, 0)
    cleaned = ver_str.strip().lstrip("v").split("-")[0].split("+")[0]
    parts: list[int] = []
    for piece in cleaned.split("."):
        try:
            parts.append(int(piece))
        except ValueError:
            break
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def apply_android_compatibility_patches(data: bytearray) -> tuple[bool, str, dict[str, int]]:
    """
    Applies VA39 memory layout and seccomp syscall compatibility patches
    in-place directly to the uncompressed ELF byte stream.
    """
    mv = memoryview(data).cast("I")
    hi = len(mv)
    ubfx_count = lsl_count = mask_count = mmap_count = word_count = fac_count = 0
    word_rewrites = {
        0xD2C20009: 0xD2C00409, 0xD2C2000A: 0xD2C0040A, 0xF2C20008: 0xF2DFF408,
        0xF2C20009: 0xF2DFF409, 0xD2C10009: 0xD2C00209, 0xD2C1000A: 0xD2C0020A,
        0xF2C38008: 0xF2DFF708, 0xF2C38009: 0xF2DFF709, 0x92560A6C: 0x925D0A6C,
        0x92560A6A: 0x925D0A6A, 0xD2C3000D: 0xD2C0060D, 0xD2C3000C: 0xD2C0060C,
        0xD2C08008: 0xD2C00108,
    }
    for i in range(hi):
        w = mv[i]
        if (w & 0x7F800000) == 0x53000000:
            immr = (w >> 16) & 0x3F
            imms = (w >> 10) & 0x3F
            if immr == 42 and imms == 44:
                mv[i] = (w & ~((0x3F << 16) | (0x3F << 10))) | (35 << 16) | (37 << 10)
                ubfx_count += 1
            elif immr == 22 and imms == 21:
                mv[i] = (w & ~((0x3F << 16) | (0x3F << 10))) | (29 << 16) | (28 << 10)
                lsl_count += 1
        elif w == 0x92D3800A and i + 1 < hi and mv[i + 1] == 0xF2E0000A:
            mv[i] = 0x9280000A
            mv[i + 1] = 0xD35DFD4A
            mask_count += 1
        elif w == 0xF2E00029:
            mv[i] = 0xD3596129
            mmap_count += 1
        elif w in word_rewrites:
            mv[i] = word_rewrites[w]
            word_count += 1
        elif w == 0xAA1F03E5 and i + 3 < hi:
            if mv[i + 1] == 0xAA1F03E6 and mv[i + 2] == 0xD28036E0 and (mv[i + 3] & 0xFC000000) == 0x94000000:
                mv[i + 2] = 0xD2800600
                fac_count += 1

    stats = {
        "ubfx": ubfx_count,
        "lsl": lsl_count,
        "mask": mask_count,
        "mmap": mmap_count,
        "words": word_count,
        "fac": fac_count,
    }
    required_cats = ("ubfx", "lsl", "mmap", "words", "fac")
    missing_cats = [k for k in required_cats if stats[k] <= 0]
    if missing_cats:
        return (
            False,
            f"VA39/seccomp patch categories missing ({', '.join(missing_cats)}); patch_stats={stats}",
            stats,
        )
    return True, "", stats


def get_engine_status() -> dict[str, Any]:
    installed = ENGINE_BIN.is_file() and os.access(ENGINE_BIN, os.X_OK)
    version = None
    installed_epoch = 0
    installed_at = 0
    source = "unknown"

    if installed:
        if ENGINE_VERSION_FILE.is_file():
            try:
                data = json.loads(ENGINE_VERSION_FILE.read_text(encoding="utf-8"))
                version = data.get("version")
                installed_epoch = data.get("compat_epoch", 0)
                installed_at = data.get("installed_at", 0)
                source = data.get("source", "unknown")
            except Exception:
                pass
        if not version and GLIBC_LD_PATH.is_file():
            try:
                res = subprocess.run(
                    [str(GLIBC_LD_PATH), "--library-path", str(GLIBC_LIB_DIR), str(ENGINE_BIN), "--version"],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    env=_clean_glibc_env(),
                )
                if res.returncode == 0:
                    version = res.stdout.strip()
                    try:
                        ENGINE_VERSION_FILE.parent.mkdir(parents=True, exist_ok=True)
                        ENGINE_VERSION_FILE.write_text(
                            json.dumps({
                                "version": version,
                                "compat_epoch": CURRENT_ENGINE_COMPAT_EPOCH,
                                "installed_at": int(time.time()),
                                "source": "binary_execution",
                            })
                        )
                    except Exception:
                        pass
            except Exception:
                pass

    # Compatibility & Forced Update Evaluation
    requires_update = False
    incompat_reason = ""

    if not installed:
        requires_update = True
        incompat_reason = "missing"
    elif version and _parse_semver(version) < _parse_semver(AGY_MIN_VERSION):
        requires_update = True
        incompat_reason = f"Version v{version} is below minimum required v{AGY_MIN_VERSION}"
    elif installed_epoch < CURRENT_ENGINE_COMPAT_EPOCH:
        requires_update = True
        incompat_reason = f"Engine build epoch {installed_epoch} is below required epoch {CURRENT_ENGINE_COMPAT_EPOCH}"
    elif FORCE_ENGINE_UPDATE:
        requires_update = True
        incompat_reason = "Forced engine update flagged by app release"

    return {
        "installed": installed,
        "version": version,
        "requires_update": requires_update,
        "min_version": AGY_MIN_VERSION,
        "compat_epoch": CURRENT_ENGINE_COMPAT_EPOCH,
        "incompat_reason": incompat_reason,
        "installed_at": installed_at,
        "source": source,
        "status": "ready" if (installed and not requires_update) else ("update_required" if installed else "missing"),
    }


async def check_engine_updates() -> dict[str, Any]:
    status = get_engine_status()
    cur_ver = status.get("version")

    cmd = ["curl", "-sSL", "-H", f"User-Agent: AntigravityStudio/{APP_VERSION}", GOOGLE_AGY_MANIFEST_URL]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_clean_glibc_env(),
    )
    stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=8.0)
    if proc.returncode != 0 or not stdout:
        return {"status": "error", "message": "Failed to connect to official Google engine release service"}

    try:
        data = json.loads(stdout.decode("utf-8"))
    except Exception as exc:
        return {"status": "error", "message": f"Malformed JSON from engine manifest: {exc}"}

    remote_version = data.get("version", "").lstrip("v")
    download_url = data.get("url")
    expected_sha512 = data.get("sha512", "")

    if not download_url:
        return {"status": "error", "message": "Google release manifest did not contain a download URL"}

    has_update = False
    if not status["installed"] or status.get("requires_update"):
        has_update = True
    elif cur_ver and remote_version and _parse_semver(remote_version) > _parse_semver(cur_ver):
        has_update = True

    return {
        "status": "ok",
        "installed": status["installed"],
        "requires_update": status.get("requires_update", False),
        "incompat_reason": status.get("incompat_reason", ""),
        "has_update": has_update,
        "current_version": cur_ver or "Not Installed",
        "latest_version": remote_version,
        "download_url": download_url,
        "sha512": expected_sha512,
        "min_version": AGY_MIN_VERSION,
        "upstream": "Google DeepMind Official CDN",
    }


async def install_or_update_engine(
    download_url: Optional[str] = None,
    tag_name: Optional[str] = None,
    expected_sha512: Optional[str] = None,
    broadcast_callback: Optional[Any] = None,
    post_swap_callback: Optional[Any] = None,
) -> dict[str, Any]:
    if _engine_install_lock.locked():
        return {"status": "busy", "message": "Engine download/installation is already in progress"}

    async with _engine_install_lock:
        if not download_url:
            chk = await check_engine_updates()
            if chk.get("status") != "ok" or not chk.get("download_url"):
                return {"status": "error", "message": chk.get("message", "Could not query Google engine manifest")}
            download_url = chk["download_url"]
            tag_name = chk.get("latest_version")
            expected_sha512 = chk.get("sha512")
        elif not (expected_sha512 and str(expected_sha512).strip()):
            chk = await check_engine_updates()
            if chk.get("status") == "ok" and chk.get("download_url") == download_url:
                expected_sha512 = chk.get("sha512")

        if not download_url.startswith(GOOGLE_GCS_URL_PREFIX):
            return {
                "status": "error",
                "message": f"Untrusted engine download URL: must start with {GOOGLE_GCS_URL_PREFIX}",
            }

        expected_sha512 = str(expected_sha512 or "").strip().lower()
        if not expected_sha512:
            return {
                "status": "error",
                "message": "Missing expected SHA-512 checksum from official Google manifest",
            }

        async def _notify(phase: str, pct: int, message: str = "", **kwargs: Any) -> None:
            if broadcast_callback:
                try:
                    await broadcast_callback(
                        {
                            "type": "engine_install_progress",
                            "phase": phase,
                            "progress_pct": pct,
                            "message": message,
                            **kwargs,
                        }
                    )
                except Exception as ex:
                    logger.warning("Engine progress notification error: %s", ex)

        await _notify("starting", 0, "Initializing download from Google CDN...")

        loop = asyncio.get_running_loop()

        def _do_download_and_patch() -> tuple[bool, str, str]:
            try:
                # 1. Unlock directory permissions (0755) for modification
                try:
                    if ENGINE_OPT_DIR.exists():
                        os.chmod(ENGINE_OPT_DIR, 0o755)
                except Exception:
                    pass

                ENGINE_OPT_DIR.mkdir(parents=True, exist_ok=True)
                if ENGINE_STAGING_DIR.exists():
                    shutil.rmtree(ENGINE_STAGING_DIR, ignore_errors=True)
                ENGINE_STAGING_DIR.mkdir(parents=True, exist_ok=True)

                tar_path = ENGINE_STAGING_DIR / "cli_linux_arm64.tar.gz"

                # Stream download with progress tracking and SHA-512 calculation
                hasher = hashlib.sha512()
                req = urllib.request.Request(
                    download_url, headers={"User-Agent": f"AntigravityStudio/{APP_VERSION}"}
                )
                with urllib.request.urlopen(req, timeout=60.0) as resp, open(tar_path, "wb") as out:
                    total_bytes = int(resp.headers.get("Content-Length", 0))
                    downloaded = 0
                    chunk_size = 512 * 1024
                    last_pct = 0
                    while True:
                        chunk = resp.read(chunk_size)
                        if not chunk:
                            break
                        hasher.update(chunk)
                        out.write(chunk)
                        downloaded += len(chunk)
                        if total_bytes > 0:
                            pct = min(60, int((downloaded / total_bytes) * 60))
                            if pct != last_pct and (pct - last_pct >= 2 or pct == 60):
                                last_pct = pct
                                asyncio.run_coroutine_threadsafe(
                                    _notify(
                                        "downloading",
                                        pct,
                                        f"Downloading official Google binary ({downloaded // (1024*1024)}MB / {total_bytes // (1024*1024)}MB)...",
                                        downloaded_bytes=downloaded,
                                        total_bytes=total_bytes,
                                    ),
                                    loop,
                                )

                # Mandatory SHA-512 checksum verification (fail closed)
                computed_hash = hasher.hexdigest().lower()
                if not expected_sha512 or computed_hash != expected_sha512:
                    return False, f"SHA-512 verification failed: expected {expected_sha512[:16]}..., got {computed_hash[:16]}...", ""

                # Extract "antigravity" binary safely (PEP 706)
                asyncio.run_coroutine_threadsafe(
                    _notify("extracting", 65, "Extracting official archive..."),
                    loop,
                )
                with tarfile.open(tar_path, "r:gz") as tf:
                    target_member = None
                    for m in tf.getmembers():
                        if m.name in ("antigravity", "agy", "./antigravity", "./agy"):
                            target_member = m
                            break
                    if not target_member:
                        return False, "Archive did not contain antigravity executable", ""
                    if hasattr(tarfile, "data_filter"):
                        tf.extract(target_member, path=str(ENGINE_STAGING_DIR), filter="data")
                    else:
                        tf.extract(target_member, path=str(ENGINE_STAGING_DIR))

                raw_bin = ENGINE_STAGING_DIR / target_member.name.lstrip("./")
                if not raw_bin.is_file() or raw_bin.is_symlink():
                    return False, "Archive extracted member is invalid", ""

                # Apply Android VA39 + syscall patches
                asyncio.run_coroutine_threadsafe(
                    _notify("patching", 75, "Applying on-device VA39 Android compatibility patches..."),
                    loop,
                )
                with open(raw_bin, "rb") as f:
                    bin_bytes = bytearray(f.read())

                ok_patch, patch_err, patch_stats = apply_android_compatibility_patches(bin_bytes)
                if not ok_patch:
                    return False, f"Patching failed: {patch_err}", ""

                staged_patched = ENGINE_STAGING_DIR / "agy.patched"
                with open(staged_patched, "wb") as f:
                    f.write(bin_bytes)
                os.chmod(staged_patched, 0o755)

                # ARGON-09: Dry-Run Verification Gate
                asyncio.run_coroutine_threadsafe(
                    _notify("verifying", 90, "Verifying patched binary integrity via dry-run..."),
                    loop,
                )
                res = subprocess.run(
                    [str(GLIBC_LD_PATH), "--library-path", str(GLIBC_LIB_DIR), str(staged_patched), "--version"],
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                    env=_clean_glibc_env(),
                )
                if res.returncode != 0:
                    err = res.stderr.strip() or f"Process exited with code {res.returncode}"
                    return False, f"Dry-run verification failed: {err}", ""

                m_ver = re.search(r"\b([0-9]+\.[0-9]+(?:\.[0-9]+)?)\b", res.stdout or "")
                if not m_ver:
                    return False, f"Dry-run returned unparseable version: {res.stdout!r}", ""
                discovered_ver = m_ver.group(1)
                if _parse_semver(discovered_ver) < _parse_semver(AGY_MIN_VERSION):
                    return False, f"Downloaded engine v{discovered_ver} is below required minimum v{AGY_MIN_VERSION}", ""

                smoke = subprocess.run(
                    [str(GLIBC_LD_PATH), "--library-path", str(GLIBC_LIB_DIR), str(staged_patched), "acp", "--help"],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    env=_clean_glibc_env(),
                )
                if smoke.returncode != 0:
                    smoke_err = (smoke.stderr or smoke.stdout or "").strip() or f"exit code {smoke.returncode}"
                    return False, f"Secondary ACP smoke check failed: {smoke_err}", ""

                # Single atomic swap into target location (no pre-unlink)
                os.replace(staged_patched, ENGINE_BIN)
                os.chmod(ENGINE_BIN, 0o755)

                # Write metadata atomically
                meta = {
                    "version": discovered_ver,
                    "compat_epoch": CURRENT_ENGINE_COMPAT_EPOCH,
                    "installed_at": int(time.time()),
                    "source": "google_direct_va39",
                    "patch_stats": patch_stats,
                }
                atomic_write_secure(str(ENGINE_VERSION_FILE), json.dumps(meta, indent=2) + "\n", mode=0o644)

                return True, "", discovered_ver

            except Exception as ex:
                logger.exception("Engine installation failed")
                return False, str(ex), ""
            finally:
                # Always remove staging artifacts (even on failure) BEFORE re-locking ENGINE_OPT_DIR to 0o555
                shutil.rmtree(ENGINE_STAGING_DIR, ignore_errors=True)
                # VFS Hardening (ARGON-01): protect directory from untrusted deletions
                if ENGINE_BIN.exists():
                    try:
                        os.chmod(ENGINE_OPT_DIR, 0o555)
                    except Exception:
                        pass

        ok, err_msg, final_ver = await asyncio.to_thread(_do_download_and_patch)
        if ok:
            invalidate_agy_version_cache()
            if post_swap_callback:
                try:
                    await post_swap_callback()
                except Exception as exc:
                    logger.warning("Post-engine-swap callback warning: %s", exc)
            await _notify("ready", 100, f"Antigravity CLI engine v{final_ver} ready!", version=final_ver)
            return {"status": "ok", "version": final_ver}
        else:
            await _notify("error", 0, f"Installation failed: {err_msg}", error=err_msg)
            return {"status": "error", "message": err_msg}


# ---------------------------------------------------------------------------
# Package Manager Engine: Alpine Linux Container (W^X PRoot Subsystem)
# ---------------------------------------------------------------------------

PROTECTED_PACKAGES: frozenset[str] = frozenset({
    "alpine-baselayout",
    "alpine-baselayout-data",
    "alpine-keys",
    "alpine-release",
    "android-build-tools",
    "apk-tools",
    "busybox",
    "busybox-binsh",
    "ca-certificates-bundle",
    "libc-utils",
    "libcrypto3",
    "libssl3",
    "musl",
    "musl-utils",
    "scanelf",
    "ssl_client",
    "zlib",
})

APK_PKG_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._+-]{0,127}$")


def validate_pkg_name(name: str) -> str:
    if not isinstance(name, str) or not APK_PKG_NAME_RE.match(name):
        raise ValueError(f"Invalid Alpine package name: {name!r}")
    return name


def get_rootfs_path() -> Path:
    candidates = [
        os.environ.get("AGY_ROOTFS_DIR"),
        os.path.join(os.environ.get("AGY_FILES_DIR", ""), "rootfs") if os.environ.get("AGY_FILES_DIR") else None,
        str(Path(os.environ.get("PREFIX", "/data/data/ai.agy.app/files/usr")).parent / "rootfs"),
        "/data/data/ai.agy.app/files/rootfs",
        str(Path(__file__).resolve().parent.parent / "rootfs"),
        str(Path(__file__).resolve().parents[3] / "rootfs") if len(Path(__file__).resolve().parents) >= 4 else None,
        "/data/data/com.termux/files/rootfs",
    ]
    for c in candidates:
        if c and Path(c).is_dir() and (Path(c) / "etc" / "os-release").exists():
            return Path(c)
    if candidates[0]:
        return Path(candidates[0])
    return Path("/data/data/ai.agy.app/files/rootfs")


def get_apk_bin() -> str:
    candidates = [
        shutil.which("apk"),
        shutil.which("pkg"),
        os.path.join(os.environ.get("PREFIX", "/data/data/ai.agy.app/files/usr"), "bin", "apk"),
        "/data/data/ai.agy.app/files/usr/bin/apk",
        "/data/data/com.termux/files/usr/bin/apk",
    ]
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return "apk"


def get_installed_packages() -> dict[str, Any]:
    """
    Directly parses /etc/apk/world and /lib/apk/db/installed in < 5ms.
    Computes each world package's exclusive dependency footprint (reclaimable
    size if removed) using the full APK provides/depends/install_if graph.
    Returns:
        {
            "packages": [
                {
                    "name": str,
                    "version": str,
                    "size_mb": float,
                    "own_size_mb": float,
                    "exclusive_size_mb": float,
                    "exclusive_deps_count": int,
                    "description": str,
                    "url": str,
                }, ...
            ],
            "total_size_mb": float
        }
    """
    rootfs = get_rootfs_path()
    world_path = rootfs / "etc" / "apk" / "world"
    installed_path = rootfs / "lib" / "apk" / "db" / "installed"

    if not world_path.is_file() or not installed_path.is_file():
        return {"packages": [], "total_size_mb": 0.0}

    try:
        world_raw = world_path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        logger.warning("Could not read apk world: %s", exc)
        return {"packages": [], "total_size_mb": 0.0}

    all_world_packages: list[str] = []
    world_packages: list[str] = []
    for line in world_raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        clean_name = re.split(r"[@=<>~]", line, maxsplit=1)[0].strip()
        if clean_name and clean_name not in all_world_packages:
            all_world_packages.append(clean_name)
        if clean_name and clean_name not in PROTECTED_PACKAGES and clean_name not in world_packages:
            world_packages.append(clean_name)

    try:
        installed_raw = installed_path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        logger.warning("Could not read apk installed db: %s", exc)
        return {"packages": [], "total_size_mb": 0.0}

    installed_index: dict[str, dict[str, Any]] = {}
    provides_map: dict[str, set[str]] = defaultdict(set)
    current_entry: dict[str, Any] = {}

    def _flush_entry(entry: dict[str, Any]) -> None:
        pname = entry.get("name")
        if not pname:
            return
        installed_index[pname] = entry
        provides_map[pname].add(pname)
        for prov in entry.get("provides", ()):
            provides_map[prov].add(pname)

    for line in installed_raw.splitlines():
        if not line.strip():
            _flush_entry(current_entry)
            current_entry = {}
            continue

        if len(line) >= 2 and line[1] == ":":
            tag = line[0]
            val = line[2:].strip()
            if tag == "P":
                current_entry["name"] = val
            elif tag == "V":
                current_entry["version"] = val
            elif tag == "I":
                try:
                    current_entry["size_bytes"] = int(val)
                except ValueError:
                    current_entry["size_bytes"] = 0
            elif tag == "T":
                current_entry["desc"] = val
            elif tag == "U":
                current_entry["url"] = val
            elif tag == "D":
                raw_deps: list[str] = []
                for d in val.split():
                    if d.startswith("!"):
                        continue
                    d_clean = re.split(r"[@=<>~]", d, maxsplit=1)[0].strip()
                    if d_clean and d_clean not in raw_deps:
                        raw_deps.append(d_clean)
                current_entry["raw_deps"] = raw_deps
            elif tag == "p":
                provs: list[str] = []
                for p in val.split():
                    p_clean = re.split(r"[@=<>~]", p, maxsplit=1)[0].strip()
                    if p_clean and p_clean not in provs:
                        provs.append(p_clean)
                current_entry["provides"] = provs
            elif tag == "i":
                conds: list[str] = []
                for c in val.split():
                    c_clean = re.split(r"[@=<>~]", c, maxsplit=1)[0].strip()
                    if c_clean and c_clean not in conds:
                        conds.append(c_clean)
                current_entry["install_if"] = conds

    _flush_entry(current_entry)

    # Build directed dependency graph for D: dependencies and separate conjunctive install_if triggers
    deps_graph: dict[str, set[str]] = defaultdict(set)
    install_if_rules: list[tuple[str, list[str]]] = []
    for pname, info in installed_index.items():
        for dep_tok in info.get("raw_deps", ()):
            for prov_pkg in provides_map.get(dep_tok, ()):
                if prov_pkg != pname:
                    deps_graph[pname].add(prov_pkg)
        conds = info.get("install_if")
        if conds:
            install_if_rules.append((pname, conds))

    def _reachable_from(roots: set[str]) -> set[str]:
        visited: set[str] = set()
        stack: list[str] = []
        for root in roots:
            for prov_pkg in provides_map.get(root, ()):
                if prov_pkg in installed_index:
                    stack.append(prov_pkg)

        def _drain_stack() -> None:
            while stack:
                cur_pkg = stack.pop()
                if cur_pkg in visited:
                    continue
                visited.add(cur_pkg)
                for nxt in deps_graph.get(cur_pkg, ()):
                    if nxt not in visited:
                        stack.append(nxt)

        _drain_stack()
        if install_if_rules:
            changed = True
            while changed:
                changed = False
                for pkg_name, conds in install_if_rules:
                    if pkg_name in visited:
                        continue
                    if all(any(prov in visited for prov in provides_map.get(c, ())) for c in conds):
                        stack.append(pkg_name)
                        changed = True
                if changed:
                    _drain_stack()
        return visited

    all_world_set = set(all_world_packages)
    all_reachable = _reachable_from(all_world_set | set(PROTECTED_PACKAGES))

    total_bytes = sum(
        info.get("size_bytes", 0)
        for name, info in installed_index.items()
        if name not in PROTECTED_PACKAGES
    )
    total_size_mb = round(total_bytes / (1024 * 1024), 1)

    packages: list[dict[str, Any]] = []
    for pkg_name in world_packages:
        info = installed_index.get(pkg_name)
        resolved_self_names = {pkg_name} if pkg_name in installed_index else set(provides_map.get(pkg_name, ()))
        if not info and resolved_self_names:
            first_prov = sorted(resolved_self_names)[0]
            info = installed_index.get(first_prov)
        info = info or {}

        version = info.get("version", "unknown")
        desc = info.get("desc", "")
        url = info.get("url", "")
        own_size_bytes = info.get("size_bytes", 0)

        # Exclusive dependency footprint: non-protected packages unreachable without pkg_name
        without_pkg = _reachable_from((all_world_set - {pkg_name}) | set(PROTECTED_PACKAGES))
        excl_pkgs = [
            u for u in all_reachable
            if u not in without_pkg and u not in PROTECTED_PACKAGES
        ]
        exclusive_size_bytes = sum(
            installed_index.get(u, {}).get("size_bytes", 0)
            for u in excl_pkgs
        )
        excl_deps_only = [u for u in excl_pkgs if u not in resolved_self_names]

        own_size_mb = round(own_size_bytes / (1024 * 1024), 1)
        exclusive_size_mb = round(exclusive_size_bytes / (1024 * 1024), 1)
        display_bytes = exclusive_size_bytes if exclusive_size_bytes > own_size_bytes else own_size_bytes
        size_mb = round(display_bytes / (1024 * 1024), 1)

        packages.append({
            "name": pkg_name,
            "version": version,
            "size_mb": size_mb,
            "own_size_mb": own_size_mb,
            "exclusive_size_mb": exclusive_size_mb,
            "exclusive_deps_count": len(excl_deps_only),
            "description": desc,
            "url": url,
        })

    return {
        "packages": packages,
        "total_size_mb": total_size_mb,
    }


APK_MUTATION_LOCK = asyncio.Lock()


async def run_apk_command(*args: str, timeout: float = 180.0) -> tuple[int, str, str]:
    apk_bin = get_apk_bin()
    cmd = [apk_bin, "--wait", "30", *args]
    logger.info("Executing APK command: %s", " ".join(cmd))
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        stdout = stdout_b.decode("utf-8", errors="replace")
        stderr = stderr_b.decode("utf-8", errors="replace")
        return proc.returncode, stdout, stderr
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        raise TimeoutError(f"APK command timed out after {timeout} seconds")


async def delete_package(name: str) -> tuple[bool, str]:
    validate_pkg_name(name)
    if name in PROTECTED_PACKAGES:
        raise PermissionError(f"Cannot delete protected system package: {name}")

    async with APK_MUTATION_LOCK:
        code, stdout, stderr = await run_apk_command("del", "--purge", "--", name)
        output = stdout + "\n" + stderr
        if code != 0:
            return False, f"Failed to delete {name}: {output.strip()}"
        if "not removed due to" in output:
            return False, f"Cannot remove {name}: required by other installed packages"
        return True, f"Successfully removed {name}"


async def upgrade_package(name: str) -> tuple[bool, str]:
    validate_pkg_name(name)
    async with APK_MUTATION_LOCK:
        code, stdout, stderr = await run_apk_command("add", "--upgrade", "--", name)
        output = stdout + "\n" + stderr
        if code != 0:
            return False, f"Failed to upgrade {name}: {output.strip()}"
        return True, f"Successfully upgraded {name}"


async def upgrade_all_packages() -> tuple[bool, str]:
    async with APK_MUTATION_LOCK:
        code, stdout, stderr = await run_apk_command("upgrade", "--update-cache")
        output = stdout + "\n" + stderr
        if code != 0:
            return False, f"Failed to upgrade packages: {output.strip()}"
        return True, "Successfully upgraded all packages"


# ---------------------------------------------------------------------------
# Automated Storage Cleanup & Retention Engine (v1.9.5)
# ---------------------------------------------------------------------------

STORAGE_CLEANUP_LOCK = asyncio.Lock()
CLEANUP_STATE_FILE = CACHE_DIR / "storage_cleanup_state.json"
AUTO_CLEANUP_INTERVAL_SEC = 6 * 3600
AUTO_CLEANUP_STARTUP_DELAY_SEC = 15
AUTO_CLEANUP_BUSY_RETRY_SEC = 60
AUTO_CLEANUP_GRADLE_BUDGET_BYTES = 250 * 1024 * 1024
DEEP_CLEANUP_GRADLE_BUDGET_BYTES = 50 * 1024 * 1024
AUTO_CLEANUP_NPM_BUDGET_BYTES = 80 * 1024 * 1024
DEEP_CLEANUP_NPM_BUDGET_BYTES = 10 * 1024 * 1024
CONVERSATIONS_PRECOMPACT_DIR = GEMINI_DIR / "conversations_precompact"
STORAGE_PRESSURE_THRESHOLD_MB = 1536.0
PRECOMPACT_BACKUP_MAX_AGE_DAYS = 7
UUID_STRICT_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
CLEAN_AGE_RE = re.compile(r"^[1-9]\d*[mhdw]$")
CLEAN_SIZE_RE = re.compile(r"^\d+(?:\.\d+)?(?:KB|MB|GB)$", re.IGNORECASE)
CLEAN_AGENT_RE = re.compile(r"^[a-zA-Z0-9._,-]+$")
_SIZE_UNIT_MULT = {"B": 1, "KB": 1024, "MB": 1024 * 1024, "GB": 1024 * 1024 * 1024}


def load_storage_cleanup_state() -> dict[str, Any]:
    """Load persisted automated storage cleanup configuration and telemetry."""
    default_state: dict[str, Any] = {
        "auto_enabled": True,
        "last_run_at": 0.0,
        "last_auto_delete_at": 0.0,
        "last_mode": "",
        "last_freed_bytes": 0,
        "total_freed_bytes": 0,
        "last_summary": {},
    }
    try:
        if CLEANUP_STATE_FILE.exists():
            raw = json.loads(CLEANUP_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                default_state.update(raw)
    except Exception as exc:
        logger.debug("Could not read cleanup state: %s", exc)
    return default_state


def save_storage_cleanup_state(state: dict[str, Any]) -> None:
    """Persist automated storage cleanup configuration and telemetry atomically."""
    try:
        CLEANUP_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_secure(str(CLEANUP_STATE_FILE), json.dumps(state, indent=2), mode=0o600)
    except Exception as exc:
        logger.warning("Could not save cleanup state: %s", exc)


AUTO_DELETE_POLICY_GRACE_SEC = 300.0


def load_storage_retention_config() -> dict[str, Any]:
    """Load persisted conversation auto-delete policy from app_settings.json."""
    raw = load_app_settings().get("storage_retention")
    cfg = raw if isinstance(raw, dict) else {}
    try:
        legacy_clean_days = int(cfg.get("auto_clean_days", 0) or 0)
    except (TypeError, ValueError):
        legacy_clean_days = 0
    if "auto_delete_enabled" in cfg:
        auto_delete_enabled = bool(cfg.get("auto_delete_enabled"))
    else:
        auto_delete_enabled = legacy_clean_days > 0
    if "auto_delete_days" in cfg:
        raw_days = cfg.get("auto_delete_days")
    else:
        raw_days = legacy_clean_days if legacy_clean_days > 0 else 30
    try:
        auto_delete_days = int(raw_days)
    except (TypeError, ValueError):
        auto_delete_days = 30
    auto_delete_days = max(1, min(365, auto_delete_days))
    try:
        updated_at = float(cfg.get("updated_at") or 0.0)
    except (TypeError, ValueError):
        updated_at = 0.0
    return {
        "auto_delete_enabled": auto_delete_enabled,
        "auto_delete_days": auto_delete_days,
        "auto_clean_days": auto_delete_days if auto_delete_enabled else 0,
        "updated_at": updated_at,
    }


def save_storage_retention_config(patch: dict[str, Any]) -> dict[str, Any]:
    """Atomically update conversation auto-delete settings under APP_SETTINGS_LOCK."""
    result: dict[str, Any] = {}

    def _mut(cur: dict[str, Any]) -> None:
        nonlocal result
        existing = cur.get("storage_retention") if isinstance(cur.get("storage_retention"), dict) else {}
        try:
            existing_legacy_days = int(existing.get("auto_clean_days", 0) or 0)
        except (TypeError, ValueError):
            existing_legacy_days = 0
        if "auto_delete_enabled" in patch:
            auto_delete_enabled = bool(patch["auto_delete_enabled"])
        elif "auto_clean_days" in patch:
            try:
                auto_delete_enabled = int(patch["auto_clean_days"] or 0) > 0
            except (TypeError, ValueError):
                auto_delete_enabled = False
        elif "auto_delete_enabled" in existing:
            auto_delete_enabled = bool(existing.get("auto_delete_enabled"))
        else:
            auto_delete_enabled = existing_legacy_days > 0

        if "auto_delete_days" in patch:
            raw_days = patch["auto_delete_days"]
        elif "auto_clean_days" in patch:
            try:
                patch_legacy = int(patch["auto_clean_days"] or 0)
            except (TypeError, ValueError):
                patch_legacy = 0
            raw_days = patch_legacy if patch_legacy > 0 else (existing.get("auto_delete_days") or existing_legacy_days or 30)
        elif "auto_delete_days" in existing:
            raw_days = existing.get("auto_delete_days")
        else:
            raw_days = existing_legacy_days if existing_legacy_days > 0 else 30

        try:
            fallback_days = int(existing.get("auto_delete_days", existing_legacy_days if existing_legacy_days > 0 else 30))
        except (TypeError, ValueError):
            fallback_days = 30
        fallback_days = max(1, min(365, fallback_days))
        try:
            auto_delete_days = int(raw_days)
        except (TypeError, ValueError):
            auto_delete_days = fallback_days
        auto_delete_days = max(1, min(365, auto_delete_days))

        result = {
            "auto_delete_enabled": auto_delete_enabled,
            "auto_delete_days": auto_delete_days,
            "auto_clean_days": auto_delete_days if auto_delete_enabled else 0,
            "updated_at": time.time(),
        }
        cur["storage_retention"] = result

    update_app_settings(_mut)
    return result


def _parse_human_size_to_mb(size_str: str) -> float:
    m = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(B|KB|MB|GB)\s*$", size_str or "", re.IGNORECASE)
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2).upper()
    return round((val * _SIZE_UNIT_MULT.get(unit, 1)) / (1024 * 1024), 2)


def _conversation_recent_mtime(cid: str) -> float:
    mtimes: list[float] = []
    for p in (CONVERSATIONS_DIR / f"{cid}.db", BRAIN_DIR / cid):
        try:
            if p.exists():
                mtimes.append(p.stat().st_mtime)
        except OSError:
            pass
    return max(mtimes) if mtimes else 0.0


def _conversation_protection_reason(
    cid: str,
    active_cids: Optional[set[str]] = None,
    app_settings: Optional[dict[str, Any]] = None,
    now_ts: Optional[float] = None,
    min_age_sec: float = 600.0,
) -> Optional[str]:
    if active_cids and cid in active_cids:
        return "active"
    cfg = app_settings if isinstance(app_settings, dict) else load_app_settings()
    org = cfg.get("conversation_org")
    if isinstance(org, dict):
        if cid in (org.get("pinned") or []):
            return "pinned"
        if cid in (org.get("starred") or []):
            return "starred"
    now = now_ts if now_ts is not None else time.time()
    recent = _conversation_recent_mtime(cid)
    if recent > 0 and (now - recent) < min_age_sec:
        return "recent"
    return None


def _lookup_summary_titles(cids: list[str]) -> dict[str, str]:
    titles: dict[str, str] = {}
    if not cids or not SUMMARIES_DB.exists():
        return titles
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(f"file:{SUMMARIES_DB}?mode=ro", uri=True, timeout=2.0)
        for i in range(0, len(cids), 100):
            chunk = cids[i : i + 100]
            ph = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"SELECT conversation_id, title FROM conversation_summaries WHERE conversation_id IN ({ph})",
                tuple(chunk),
            ).fetchall():
                if row[0] and row[1]:
                    titles[str(row[0])] = str(row[1])
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return titles


def _list_precompact_backups_sync() -> list[dict[str, Any]]:
    if not CONVERSATIONS_PRECOMPACT_DIR.is_dir():
        return []
    by_cid: dict[str, dict[str, Any]] = {}
    try:
        for entry in CONVERSATIONS_PRECOMPACT_DIR.iterdir():
            name = entry.name
            m_uuid = re.match(r"^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})", name)
            cid = m_uuid.group(1) if m_uuid else entry.stem
            if not UUID_STRICT_RE.match(cid):
                continue
            try:
                st = entry.lstat()
                b_bytes = _dir_size_bytes(entry)
                mtime = float(st.st_mtime)
            except OSError:
                continue
            prev = by_cid.get(cid)
            if prev:
                prev["size_bytes"] += b_bytes
                prev["mtime"] = max(prev["mtime"], mtime)
            else:
                by_cid[cid] = {"conversation_id": cid, "size_bytes": b_bytes, "mtime": mtime}
    except OSError:
        return []
    titles = _lookup_summary_titles(list(by_cid.keys()))
    items: list[dict[str, Any]] = []
    for cid, info in by_cid.items():
        items.append({
            "conversation_id": cid,
            "title": titles.get(cid) or f"Session {cid[:8]}",
            "size_mb": round(info["size_bytes"] / (1024 * 1024), 2),
            "mtime": int(info["mtime"]),
        })
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items


async def _run_agy_cli(args: list[str], timeout: float = 15.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        os.environ.get("AGY_BIN", str(AGY_BIN)),
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_clean_cli_subprocess_env(),
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except Exception:
            pass
        raise RuntimeError(f"CLI command timed out after {int(timeout)}s")
    return (
        int(proc.returncode or 0),
        (stdout or b"").decode("utf-8", "replace"),
        (stderr or b"").decode("utf-8", "replace"),
    )


def _parse_conversations_list_stdout(stdout: str, active_cids: Optional[set[str]] = None) -> tuple[int, str, list[dict[str, Any]]]:
    total_count = 0
    total_label = ""
    items: list[dict[str, Any]] = []
    app_settings = load_app_settings()
    now_ts = time.time()
    row_re = re.compile(
        r"^\s*([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\s+"
        r"([0-9]+(?:\.[0-9]+)?\s*(?:B|KB|MB|GB))\s+"
        r"(\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2})?)\s+"
        r"(\S+)\s*(.*)$"
    )
    for line in (stdout or "").splitlines():
        m_hdr = re.search(r"Saved conversations:\s*(\d+)\s*\(total\s*([^)]+)\)", line)
        if m_hdr:
            total_count = int(m_hdr.group(1))
            total_label = m_hdr.group(2).strip()
            continue
        m_row = row_re.match(line)
        if m_row:
            cid, size_str, mod_str, status_str, title_str = m_row.groups()
            db_path = CONVERSATIONS_DIR / f"{cid}.db"
            try:
                db_bytes = db_path.stat().st_size if db_path.is_file() else 0
            except OSError:
                db_bytes = 0
            prot = _conversation_protection_reason(cid, active_cids, app_settings, now_ts)
            items.append({
                "conversation_id": cid,
                "size_label": size_str.strip(),
                "size_mb": _parse_human_size_to_mb(size_str),
                "db_size_mb": round(db_bytes / (1024 * 1024), 2),
                "modified": mod_str.strip(),
                "status": status_str.strip(),
                "title": (title_str or f"Session {cid[:8]}").strip(),
                "protected_reason": prot or "",
            })
    if total_count == 0 and items:
        total_count = len(items)
    return total_count, total_label, items


def _parse_conversations_compact_dry_run(stdout: str) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    skipped_note = ""
    summary_line = ""
    row_re = re.compile(
        r"^\s*([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\s+"
        r"([0-9]+(?:\.[0-9]+)?\s*(?:B|KB|MB|GB))\s+"
        r"(\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2})?)\s*(.*)$"
    )
    for line in (stdout or "").splitlines():
        s = line.strip()
        if not s or s.startswith("Dry run only"):
            continue
        if s.startswith("No conversations to compact"):
            summary_line = s
            continue
        if s.startswith("Matched ") and "to compact" in s:
            summary_line = s
            continue
        if s.startswith("Skipping "):
            skipped_note = s
            continue
        m_row = row_re.match(line)
        if m_row:
            cid, size_str, mod_str, title_str = m_row.groups()
            items.append({
                "conversation_id": cid,
                "size_label": size_str.strip(),
                "size_mb": _parse_human_size_to_mb(size_str),
                "modified": mod_str.strip(),
                "title": (title_str or f"Session {cid[:8]}").strip(),
            })
    return {
        "count": len(items),
        "total_mb": round(sum(i["size_mb"] for i in items), 2),
        "summary": summary_line or (f"Matched {len(items)} conversation(s) to compact." if items else "No conversations to compact."),
        "skipped_note": skipped_note,
        "items": items,
    }


def _parse_conversations_clean_dry_run(stdout: str) -> tuple[str, list[dict[str, Any]]]:
    items: list[dict[str, Any]] = []
    summary_line = ""
    row_re = re.compile(
        r"^\s*([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\s+"
        r"([0-9]+(?:\.[0-9]+)?\s*(?:B|KB|MB|GB))\s+"
        r"(\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2})?)\s+"
        r"(\S+)\s*(.*)$"
    )
    for line in (stdout or "").splitlines():
        s = line.strip()
        if s.startswith("Matched ") and "to delete" in s:
            summary_line = s
            continue
        if s.startswith("No conversations "):
            summary_line = s
            continue
        m_row = row_re.match(line)
        if m_row:
            cid, size_str, mod_str, role_str, title_str = m_row.groups()
            items.append({
                "conversation_id": cid,
                "size_label": size_str.strip(),
                "size_mb": _parse_human_size_to_mb(size_str),
                "modified": mod_str.strip(),
                "role": role_str.strip(),
                "title": (title_str or f"Session {cid[:8]}").strip(),
            })
    return summary_line, items


async def list_conversations_disk_inventory(active_cids: Optional[set[str]] = None) -> dict[str, Any]:
    rc, stdout, stderr = await _run_agy_cli(["conversations", "list", "--limit", "0", "--sort", "size"], timeout=15.0)
    if rc != 0:
        return {"success": False, "message": (stderr or stdout).strip() or "Failed to list conversations", "items": []}
    total_count, total_label, items = _parse_conversations_list_stdout(stdout, active_cids=active_cids)
    return {
        "success": True,
        "total_count": total_count,
        "total_label": total_label,
        "items": items,
    }


async def preview_conversations_compact() -> dict[str, Any]:
    rc, stdout, stderr = await _run_agy_cli(["conversations", "compact", "--dry-run"], timeout=20.0)
    if rc != 0:
        return {"success": False, "message": (stderr or stdout).strip() or "Compact preview failed", "items": []}
    parsed = _parse_conversations_compact_dry_run(stdout)
    return {"success": True, **parsed}


async def run_conversations_compact(
    active_cids: Optional[set[str]] = None,
    orchestrator: Optional[Any] = None,
) -> dict[str, Any]:
    async with STORAGE_CLEANUP_LOCK:
        if orchestrator is not None:
            for open_cid in list(orchestrator._acp_sessions.keys()):
                ctx = orchestrator._sessions.get(open_cid)
                if not (ctx and ctx.is_running):
                    try:
                        await orchestrator.close_acp_session(open_cid)
                    except Exception as close_err:
                        logger.debug("close_acp_session before compact failed for %s: %s", open_cid[:8], close_err)
        rc, stdout, stderr = await _run_agy_cli(["conversations", "compact", "--yes"], timeout=60.0)
        msg = (stdout or stderr).strip()
        if rc != 0:
            return {"success": False, "action": "compact", "message": msg or "Compaction failed"}
        return {"success": True, "action": "compact", "message": msg or "Compaction complete."}


async def undo_conversation_compact(
    cid: str,
    active_cids: Optional[set[str]] = None,
    orchestrator: Optional[Any] = None,
) -> dict[str, Any]:
    clean_id = (cid or "").strip()
    if not UUID_STRICT_RE.match(clean_id):
        return {"success": False, "action": "undo", "message": "Invalid conversation ID."}
    if orchestrator is not None:
        ctx = orchestrator._sessions.get(clean_id)
        if ctx and ctx.is_running:
            return {"success": False, "action": "undo", "message": "Cannot restore an active conversation while it is running."}
    elif active_cids and clean_id in active_cids:
        return {"success": False, "action": "undo", "message": "Cannot restore an active conversation while it is open or running."}
    async with STORAGE_CLEANUP_LOCK:
        if orchestrator is not None and clean_id in orchestrator._acp_sessions:
            try:
                await orchestrator.close_acp_session(clean_id)
            except Exception as close_err:
                logger.debug("close_acp_session before undo failed for %s: %s", clean_id[:8], close_err)
        rc, stdout, stderr = await _run_agy_cli(["conversations", "compact", "--undo", clean_id], timeout=30.0)
        msg = (stdout or stderr).strip()
        if rc != 0:
            return {"success": False, "action": "undo", "message": msg or "Restore failed"}
        return {"success": True, "action": "undo", "conversation_id": clean_id, "message": msg or f"Restored backup for {clean_id[:8]}."}


async def delete_compact_backups(target_ids: Optional[list[str]] = None) -> dict[str, Any]:
    async with STORAGE_CLEANUP_LOCK:
        if target_ids is not None:
            valid_ids = [str(i).strip() for i in target_ids if UUID_STRICT_RE.match(str(i).strip())]
            if not valid_ids:
                return {"success": True, "action": "delete_backups", "deleted_count": 0, "message": "No backups to delete."}
            last_msg = ""
            for i in range(0, len(valid_ids), 50):
                chunk = valid_ids[i : i + 50]
                rc, stdout, stderr = await _run_agy_cli(
                    ["conversations", "compact", "--delete-backups", "--yes", *chunk], timeout=30.0
                )
                last_msg = (stdout or stderr).strip()
                if rc != 0:
                    return {"success": False, "action": "delete_backups", "message": last_msg or "Failed deleting backups"}
            return {"success": True, "action": "delete_backups", "deleted_count": len(valid_ids), "message": last_msg or f"Deleted {len(valid_ids)} backup(s)."}
        rc, stdout, stderr = await _run_agy_cli(["conversations", "compact", "--delete-backups", "--yes"], timeout=30.0)
        msg = (stdout or stderr).strip()
        if rc != 0:
            return {"success": False, "action": "delete_backups", "message": msg or "Failed deleting backups"}
        return {"success": True, "action": "delete_backups", "message": msg or "Deleted all pre-compact backups."}


async def expire_old_precompact_backups(max_age_days: int = PRECOMPACT_BACKUP_MAX_AGE_DAYS) -> dict[str, Any]:
    """Deletes pre-compact backups older than max_age_days so idle auto-compaction reclaims disk space."""
    if not CONVERSATIONS_PRECOMPACT_DIR.is_dir():
        return {"success": True, "expired_count": 0, "freed_bytes": 0}
    cutoff = time.time() - (max(1, int(max_age_days)) * 86400.0)
    aged_ids: set[str] = set()
    leftover_paths: list[Path] = []
    try:
        for entry in CONVERSATIONS_PRECOMPACT_DIR.iterdir():
            try:
                st = entry.lstat()
            except OSError:
                continue
            if max(st.st_mtime, st.st_ctime) >= cutoff:
                continue
            m_uuid = re.match(r"^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})", entry.name)
            if m_uuid:
                aged_ids.add(m_uuid.group(1))
            leftover_paths.append(entry)
    except OSError:
        return {"success": True, "expired_count": 0, "freed_bytes": 0}

    if aged_ids:
        await delete_compact_backups(sorted(aged_ids))

    freed_bytes = 0
    real_root = os.path.realpath(str(CONVERSATIONS_PRECOMPACT_DIR))
    async with STORAGE_CLEANUP_LOCK:
        for p in leftover_paths:
            if not p.exists():
                continue
            try:
                real_p = os.path.realpath(str(p))
                if not _is_within_root(real_p, real_root) or real_p == real_root:
                    continue
                st_p = p.lstat()
                if max(st_p.st_mtime, st_p.st_ctime) < cutoff:
                    freed_bytes += _remove_path_bytes(p)
            except OSError:
                pass
    return {"success": True, "expired_count": len(aged_ids), "freed_bytes": freed_bytes}


async def preview_conversations_clean(
    older_than: str = "30d",
    keep_recent: int = 0,
    min_size: str = "",
    hidden_only: bool = False,
    agent_filter: str = "",
    active_cids: Optional[set[str]] = None,
) -> dict[str, Any]:
    age_val = (older_than or "30d").strip()
    if not CLEAN_AGE_RE.match(age_val):
        return {"success": False, "message": f"Invalid duration '{age_val}' (examples: 1d, 7d, 30d).", "candidates": [], "excluded": []}
    try:
        keep_n = max(0, min(500, int(keep_recent or 0)))
    except (TypeError, ValueError):
        keep_n = 0
    args = ["conversations", "clean", "--dry-run", "--older-than", age_val]
    if keep_n > 0:
        args.extend(["--keep-recent", str(keep_n)])
    size_val = (min_size or "").strip()
    if size_val:
        if not CLEAN_SIZE_RE.match(size_val):
            return {"success": False, "message": f"Invalid min_size '{size_val}' (examples: 5MB, 50MB).", "candidates": [], "excluded": []}
        args.extend(["--min-size", size_val.upper()])

    supports_filters = _parse_semver(get_engine_status().get("version")) >= (1, 6, 7)
    if supports_filters:
        if hidden_only:
            args.append("--hidden")
        ag_val = (agent_filter or "").strip()
        if ag_val:
            if not CLEAN_AGENT_RE.match(ag_val):
                return {"success": False, "message": "Invalid agent filter characters.", "candidates": [], "excluded": []}
            args.extend(["--agent", ag_val])

    rc, stdout, stderr = await _run_agy_cli(args, timeout=20.0)
    if rc != 0:
        return {"success": False, "message": (stderr or stdout).strip() or "Clean preview failed", "candidates": [], "excluded": []}

    summary_line, raw_items = _parse_conversations_clean_dry_run(stdout)
    app_settings = load_app_settings()
    now_ts = time.time()
    candidates: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for item in raw_items:
        cid = item["conversation_id"]
        prot = _conversation_protection_reason(cid, active_cids, app_settings, now_ts)
        if prot:
            excluded.append({**item, "reason": prot})
        else:
            candidates.append(item)
    return {
        "success": True,
        "summary": summary_line,
        "candidates": candidates,
        "candidate_count": len(candidates),
        "total_mb": round(sum(c["size_mb"] for c in candidates), 2),
        "excluded": excluded,
        "excluded_count": len(excluded),
        "engine_supports_clean_filters": supports_filters,
    }


async def execute_conversations_clean(
    candidate_ids: list[str],
    active_cids: Optional[set[str]] = None,
    storage: Optional[Any] = None,
    orchestrator: Optional[Any] = None,
) -> dict[str, Any]:
    """Explicit-ID guarded clean: NEVER runs `clean --older-than ... --yes` blindly."""
    async with STORAGE_CLEANUP_LOCK:
        app_settings = load_app_settings()
        now_ts = time.time()
        vetted: list[str] = []
        skipped: list[dict[str, str]] = []
        seen: set[str] = set()
        for raw_id in candidate_ids or []:
            cid = str(raw_id or "").strip()
            if not UUID_STRICT_RE.match(cid) or cid in seen:
                continue
            seen.add(cid)
            prot = _conversation_protection_reason(cid, active_cids, app_settings, now_ts)
            if prot:
                skipped.append({"conversation_id": cid, "reason": prot})
                continue
            vetted.append(cid)

        if not vetted:
            return {
                "success": True,
                "deleted_count": 0,
                "deleted_ids": [],
                "skipped_count": len(skipped),
                "message": "No eligible conversations remained after protection checks.",
            }

        if orchestrator is not None:
            for vid in vetted:
                if vid in orchestrator._acp_sessions:
                    try:
                        await orchestrator.close_acp_session(vid)
                    except Exception as close_err:
                        logger.debug("close_acp_session before clean failed for %s: %s", vid[:8], close_err)

        deleted_ids: list[str] = []
        last_msg = ""
        for i in range(0, len(vetted), 50):
            chunk = vetted[i : i + 50]
            rc, stdout, stderr = await _run_agy_cli(["conversations", "clean", "--yes", *chunk], timeout=60.0)
            last_msg = (stdout or stderr).strip()
            if rc != 0:
                return {
                    "success": False,
                    "deleted_count": len(deleted_ids),
                    "deleted_ids": deleted_ids,
                    "skipped_count": len(skipped),
                    "message": last_msg or "Failed deleting selected conversations",
                }
            deleted_ids.extend(chunk)

        if deleted_ids:
            del_set = set(deleted_ids)

            def _mut_clean(cur: dict[str, Any]) -> None:
                sw = dict(cur.get("session_workspaces") or {})
                for d_id in del_set:
                    sw.pop(d_id, None)
                cur["session_workspaces"] = sw
                sc = dict(cur.get("session_configs") or {})
                for d_id in del_set:
                    sc.pop(d_id, None)
                cur["session_configs"] = sc

            try:
                update_app_settings(_mut_clean)
            except Exception:
                pass
            if storage is not None and hasattr(storage, "discard_transient_summary"):
                for d_id in del_set:
                    storage.discard_transient_summary(d_id)
            if orchestrator is not None:
                for d_id in del_set:
                    orchestrator._sessions.pop(d_id, None)
                    orchestrator._acp_sessions.pop(d_id, None)
                    orchestrator._acp_session_to_cid.pop(d_id, None)

        return {
            "success": True,
            "deleted_count": len(deleted_ids),
            "deleted_ids": deleted_ids,
            "skipped_count": len(skipped),
            "message": last_msg or f"Deleted {len(deleted_ids)} conversation(s).",
        }


def _dir_size_bytes(path: Path) -> int:
    """Fast recursive directory byte counter that ignores symlinks."""
    if not path.exists():
        return 0
    if path.is_symlink():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    stack = [str(path)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _remove_path_bytes(target: Path) -> int:
    """Remove a file or directory tree and return the actual bytes freed."""
    if not target.exists() and not target.is_symlink():
        return 0
    before = _dir_size_bytes(target) if not target.is_symlink() else 0
    try:
        if target.is_symlink() or target.is_file():
            target.unlink(missing_ok=True)
        elif target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        if not target.exists() and not target.is_symlink():
            return before
        after = _dir_size_bytes(target) if not target.is_symlink() else 0
        return max(0, before - after)
    except OSError:
        return 0


def _active_proc_cmdlines() -> tuple[bool, list[str]]:
    """Inspect /proc to detect running build tools and collect active command lines."""
    build_tools = {"gradle", "java", "javac", "aapt2", "kotlinc", "npm", "npx", "apk"}
    build_active = False
    cmdlines: list[str] = []
    proc_dir = Path("/proc")
    if not proc_dir.is_dir():
        return False, cmdlines
    try:
        for entry in os.scandir(proc_dir):
            if not entry.name.isdigit():
                continue
            try:
                cmd_path = Path(entry.path) / "cmdline"
                raw = cmd_path.read_bytes()
                if not raw:
                    continue
                cmdline = raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
                if not cmdline:
                    continue
                cmdlines.append(cmdline)
                first_tok = os.path.basename(cmdline.split()[0]).lower()
                if first_tok in build_tools or "gradlewrappermain" in cmdline.lower():
                    build_active = True
            except OSError:
                continue
    except OSError:
        pass
    return build_active, cmdlines


def _prune_old_children(
    parent: Path,
    max_age_sec: float,
    now: float,
    protected_names: Optional[set[str]] = None,
    skip_if_in_cmdlines: Optional[list[str]] = None,
    keep_newest: int = 0,
) -> int:
    """Delete direct child files/dirs older than max_age_sec, returning freed bytes."""
    if not parent.is_dir():
        return 0
    protected = protected_names or set()
    entries: list[tuple[float, Path]] = []
    try:
        for child in parent.iterdir():
            if child.name in protected:
                continue
            try:
                st = child.lstat()
                entries.append((st.st_mtime, child))
            except OSError:
                continue
    except OSError:
        return 0

    # Newest first so keep_newest preserves recent entries
    entries.sort(key=lambda item: item[0], reverse=True)
    freed = 0
    for idx, (mtime, child) in enumerate(entries):
        if idx < keep_newest:
            continue
        if (now - mtime) < max_age_sec:
            continue
        if skip_if_in_cmdlines:
            child_str = str(child)
            if any(child.name in cmd or child_str in cmd for cmd in skip_if_in_cmdlines):
                continue
        freed += _remove_path_bytes(child)
    return freed


def _trim_dir_to_budget(
    parent: Path,
    budget_bytes: int,
    min_age_sec: float,
    now: float,
    protected_names: Optional[set[str]] = None,
    skip_if_in_cmdlines: Optional[list[str]] = None,
) -> int:
    """Evict oldest direct child entries until directory size <= budget_bytes."""
    if not parent.is_dir():
        return 0
    protected = protected_names or set()
    items: list[tuple[float, int, Path]] = []
    total = 0
    try:
        for child in parent.iterdir():
            try:
                st = child.lstat()
                sz = _dir_size_bytes(child)
                total += sz
                if child.name not in protected:
                    items.append((st.st_mtime, sz, child))
            except OSError:
                continue
    except OSError:
        return 0

    if total <= budget_bytes:
        return 0

    # Oldest first
    items.sort(key=lambda item: item[0])
    freed = 0
    for mtime, sz, child in items:
        if total <= budget_bytes:
            break
        if (now - mtime) < min_age_sec:
            continue
        if skip_if_in_cmdlines and any(child.name in cmd for cmd in skip_if_in_cmdlines):
            continue
        removed = _remove_path_bytes(child)
        freed += removed
        total -= max(removed, sz)
    return freed


def run_storage_cleanup_sync(mode: str = "auto", active_cids: Optional[set[str]] = None) -> dict[str, Any]:
    """Synchronously prune stale logs, orphaned session artifacts, duplicate MCP bins, and old build caches."""
    now = time.time()
    is_deep = mode == "deep"
    active_set = set(active_cids or set())
    rootfs = get_rootfs_path()
    files_root = USR_DIR.parent
    build_active, proc_cmdlines = _active_proc_cmdlines()

    freed_breakdown: dict[str, int] = {
        "logs_and_tmp": 0,
        "orphans_and_wal": 0,
        "duplicate_mcp_bins": 0,
        "gradle_cache": 0,
        "npm_cache": 0,
        "other_caches": 0,
    }

    # 1. Stale ACP logs & temporary daemon files (always safe with age/name guards)
    log_dir = GEMINI_DIR / "log"
    if log_dir.is_dir():
        freed_breakdown["logs_and_tmp"] += _prune_old_children(
            log_dir,
            max_age_sec=(3600 if is_deep else 2 * 86400),
            now=now,
            keep_newest=(3 if is_deep else 10),
        )
        freed_breakdown["logs_and_tmp"] += _trim_dir_to_budget(
            log_dir,
            budget_bytes=(1 * 1024 * 1024 if is_deep else 5 * 1024 * 1024),
            min_age_sec=3600,
            now=now,
        )

    if TMP_DIR.is_dir():
        tmp_max_age = 3600 if is_deep else 86400
        for child in list(TMP_DIR.iterdir()):
            name = child.name
            if name in {"server.pid", ".auth_token", "agy.va39", "android_telemetry.json"} or name.endswith(".sock"):
                continue
            try:
                mtime = child.lstat().st_mtime
            except OSError:
                continue
            if (now - mtime) < tmp_max_age:
                continue
            if (
                name.startswith("kotlin-daemon.")
                or name.startswith("agy_auth_")
                or name.startswith("gradle-")
                or name.endswith(".log")
            ):
                freed_breakdown["logs_and_tmp"] += _remove_path_bytes(child)

    # 2. Orphaned brain dirs, ghost/empty-stub sessions, dangling WALs, and idle SQLite WAL checkpoints
    known_summary_cids: set[str] = set()
    summaries_read_ok = True
    protected_org_cids = _get_protected_org_cids()
    cleanup_ghost_cids: list[str] = []
    if SUMMARIES_DB.exists():
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(str(SUMMARIES_DB), timeout=2.0)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
            has_ntl = "non_top_level" in cols
            sel_cols = "conversation_id, title, preview, step_count, last_modified_time" + (", non_top_level" if has_ntl else ", 0")
            for row in conn.execute(f"SELECT {sel_cols} FROM conversation_summaries").fetchall():
                cid_val = row[0]
                if not cid_val:
                    continue
                cid_str = str(cid_val)
                known_summary_cids.add(cid_str)
                is_ghost, _reason = _is_ghost_or_empty_stub(
                    cid_str,
                    step_count=row[3] or 0,
                    title=row[1] or "",
                    preview=row[2] or "",
                    last_modified_time=row[4] or "",
                    non_top_level=row[5] or 0,
                    active_cids=active_set,
                    protected_cids=protected_org_cids,
                    min_age_sec=600.0,
                )
                if is_ghost:
                    cleanup_ghost_cids.append(cid_str)
            if cleanup_ghost_cids:
                with conn:
                    for g_cid in cleanup_ghost_cids:
                        conn.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (g_cid,))
                        try:
                            conn.execute("DELETE FROM conversations_fts WHERE conversation_id = ?", (g_cid,))
                        except sqlite3.OperationalError:
                            pass
                for g_cid in cleanup_ghost_cids:
                    freed_breakdown["orphans_and_wal"] += _remove_ghost_disk_files(g_cid)
                    known_summary_cids.discard(g_cid)
                _prune_cids_from_proto_stores(cleanup_ghost_cids)
        except Exception:
            summaries_read_ok = False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    if summaries_read_ok and CONVERSATIONS_DIR.is_dir():
        orphan_db_min_age = 3600 if is_deep else 86400
        for db_file in list(CONVERSATIONS_DIR.glob("*.db")):
            cid = db_file.stem
            if cid in active_set or cid in known_summary_cids or cid in protected_org_cids:
                continue
            try:
                st = db_file.stat()
                if st.st_size > 512 * 1024 or (now - st.st_mtime) < orphan_db_min_age:
                    continue
            except OSError:
                continue
            tx_file = BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                if tx_file.is_file() and tx_file.stat().st_size > 0:
                    continue
            except OSError:
                pass
            if _is_empty_sqlite_steps_db(db_file):
                freed_breakdown["orphans_and_wal"] += _remove_ghost_disk_files(cid)

    if summaries_read_ok and BRAIN_DIR.is_dir():
        orphan_min_age = 3600 if is_deep else 86400
        for bdir in list(BRAIN_DIR.iterdir()):
            if not bdir.is_dir():
                continue
            cid = bdir.name
            if cid in active_set or cid in known_summary_cids:
                continue
            if (CONVERSATIONS_DIR / f"{cid}.db").exists() or (CONVERSATIONS_DIR / f"{cid}.pb").exists():
                continue
            try:
                if (now - bdir.lstat().st_mtime) < orphan_min_age:
                    continue
            except OSError:
                continue
            freed_breakdown["orphans_and_wal"] += _remove_path_bytes(bdir)

    if summaries_read_ok and ANNOTATIONS_DIR.is_dir():
        for ann in list(ANNOTATIONS_DIR.glob("*.pbtxt")):
            cid = ann.stem
            if cid in active_set or cid in known_summary_cids:
                continue
            if (
                (CONVERSATIONS_DIR / f"{cid}.db").exists()
                or (CONVERSATIONS_DIR / f"{cid}.pb").exists()
                or (BRAIN_DIR / cid).exists()
            ):
                continue
            try:
                if (now - ann.lstat().st_mtime) >= 86400:
                    freed_breakdown["orphans_and_wal"] += _remove_path_bytes(ann)
            except OSError:
                pass

    if CONVERSATIONS_DIR.is_dir():
        for wal_file in list(CONVERSATIONS_DIR.glob("*.db-wal")) + list(CONVERSATIONS_DIR.glob("*.db-shm")):
            base_db = wal_file.with_name(wal_file.name.rsplit("-", 1)[0])
            if not base_db.exists():
                try:
                    if (now - wal_file.lstat().st_mtime) >= 3600:
                        freed_breakdown["orphans_and_wal"] += _remove_path_bytes(wal_file)
                except OSError:
                    pass
                continue
            cid = base_db.stem
            if wal_file.name.endswith("-wal") and cid not in active_set:
                try:
                    wal_size = wal_file.stat().st_size
                    if wal_size > (512 * 1024 if is_deep else 2 * 1024 * 1024):
                        wal_conn: Optional[sqlite3.Connection] = None
                        try:
                            wal_conn = sqlite3.connect(str(base_db), timeout=1.0)
                            wal_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                        finally:
                            if wal_conn is not None:
                                try:
                                    wal_conn.close()
                                except Exception:
                                    pass
                        new_size = wal_file.stat().st_size if wal_file.exists() else 0
                        if wal_size > new_size:
                            freed_breakdown["orphans_and_wal"] += (wal_size - new_size)
                except Exception:
                    pass

    # 3. Duplicate legacy MCP binaries (USR_DIR/opt/mcp-bin leftover after migration)
    old_mcp_dir = USR_DIR / "opt" / "mcp-bin"
    if old_mcp_dir.is_dir():
        for child in list(old_mcp_dir.iterdir()):
            cstr = str(child)
            if any(cstr in cmd for cmd in proc_cmdlines):
                continue
            if (MCP_BIN_DIR / child.name).exists():
                freed_breakdown["duplicate_mcp_bins"] += _remove_path_bytes(child)
        try:
            if not any(old_mcp_dir.iterdir()):
                old_mcp_dir.rmdir()
        except OSError:
            pass

    # 4. Container build & package caches (skip APK/Gradle/npm caches while active builds/installs run)
    apk_cache = rootfs / "var" / "cache" / "apk"
    if apk_cache.is_dir() and not build_active:
        freed_breakdown["other_caches"] += _prune_old_children(
            apk_cache, max_age_sec=(3600 if is_deep else 86400), now=now, skip_if_in_cmdlines=proc_cmdlines
        )

    for android_cache in (rootfs / "root" / ".android" / "cache", HOME_DIR / ".android" / "cache"):
        if android_cache.is_dir():
            freed_breakdown["other_caches"] += _prune_old_children(
                android_cache, max_age_sec=(3600 if is_deep else 7 * 86400), now=now
            )

    for generic_cache in (rootfs / "root" / ".cache", HOME_DIR / ".cache"):
        if generic_cache.is_dir():
            protected_cache_names = {"huggingface", "ms-playwright"}
            for p_item in (CLEANUP_STATE_FILE, CACHE_DIR):
                try:
                    rel = p_item.resolve().relative_to(generic_cache.resolve())
                    if rel.parts:
                        protected_cache_names.add(rel.parts[0])
                except (ValueError, OSError):
                    pass
            freed_breakdown["other_caches"] += _prune_old_children(
                generic_cache,
                max_age_sec=(3600 if is_deep else 7 * 86400),
                now=now,
                protected_names=protected_cache_names,
            )

    if not build_active:
        # Gradle caches inside rootfs/root/.gradle and HOME_DIR/.gradle
        gradle_min_age = 3600 if is_deep else 24 * 3600
        gradle_cache_age = 3600 if is_deep else 14 * 86400
        gradle_budget = DEEP_CLEANUP_GRADLE_BUDGET_BYTES if is_deep else AUTO_CLEANUP_GRADLE_BUDGET_BYTES
        for gradle_home in (rootfs / "root" / ".gradle", HOME_DIR / ".gradle"):
            if not gradle_home.is_dir():
                continue
            for sub in ("daemon", "notifications", ".tmp", "kotlin-profile"):
                freed_breakdown["gradle_cache"] += _prune_old_children(
                    gradle_home / sub,
                    max_age_sec=86400 if not is_deep else 3600,
                    now=now,
                    skip_if_in_cmdlines=proc_cmdlines,
                )
            caches_dir = gradle_home / "caches"
            if caches_dir.is_dir():
                for ver_dir in list(caches_dir.iterdir()):
                    if not ver_dir.is_dir() or ver_dir.name == "modules-2":
                        continue
                    if ver_dir.name.startswith("transforms-"):
                        freed_breakdown["gradle_cache"] += _prune_old_children(
                            ver_dir,
                            max_age_sec=gradle_cache_age,
                            now=now,
                            skip_if_in_cmdlines=proc_cmdlines,
                        )
                        continue
                    for csub in ("transforms", "generated-gradle-jars", "kotlin-dsl", "javaCompile", "fileHashes"):
                        sub_path = ver_dir / csub
                        freed_breakdown["gradle_cache"] += _prune_old_children(
                            sub_path,
                            max_age_sec=gradle_cache_age,
                            now=now,
                            skip_if_in_cmdlines=proc_cmdlines,
                        )
                        freed_breakdown["gradle_cache"] += _trim_dir_to_budget(
                            sub_path,
                            budget_bytes=max(16 * 1024 * 1024, gradle_budget // 4),
                            min_age_sec=gradle_min_age,
                            now=now,
                            skip_if_in_cmdlines=proc_cmdlines,
                        )
            dists_dir = gradle_home / "wrapper" / "dists"
            if dists_dir.is_dir():
                freed_breakdown["gradle_cache"] += _prune_old_children(
                    dists_dir,
                    max_age_sec=(7 * 86400 if is_deep else 30 * 86400),
                    now=now,
                    keep_newest=1,
                )

        # npm / npx caches
        npm_budget = DEEP_CLEANUP_NPM_BUDGET_BYTES if is_deep else AUTO_CLEANUP_NPM_BUDGET_BYTES
        npm_age = 3600 if is_deep else 7 * 86400
        for npm_home in (rootfs / "root" / ".npm", HOME_DIR / ".npm"):
            if not npm_home.is_dir():
                continue
            freed_breakdown["npm_cache"] += _prune_old_children(
                npm_home / "_logs", max_age_sec=(3600 if is_deep else 3 * 86400), now=now
            )
            cacache_dir = npm_home / "_cacache"
            if cacache_dir.is_dir():
                freed_breakdown["npm_cache"] += _prune_old_children(
                    cacache_dir / "tmp", max_age_sec=(3600 if is_deep else 86400), now=now
                )
                try:
                    cache_mtime = cacache_dir.lstat().st_mtime
                except OSError:
                    cache_mtime = now
                cacache_size = _dir_size_bytes(cacache_dir)
                if cacache_size > npm_budget and (now - cache_mtime) >= npm_age:
                    # Remove content-v2 and index-v5 together so cacache metadata stays consistent
                    for store_sub in ("content-v2", "index-v5"):
                        freed_breakdown["npm_cache"] += _remove_path_bytes(cacache_dir / store_sub)
            freed_breakdown["npm_cache"] += _prune_old_children(
                npm_home / "_npx",
                max_age_sec=npm_age,
                now=now,
                skip_if_in_cmdlines=proc_cmdlines,
            )
            freed_breakdown["npm_cache"] += _trim_dir_to_budget(
                npm_home / "_npx",
                budget_bytes=npm_budget // 2,
                min_age_sec=(3600 if is_deep else 86400),
                now=now,
                skip_if_in_cmdlines=proc_cmdlines,
            )

    total_freed = sum(freed_breakdown.values())
    state = load_storage_cleanup_state()
    state["last_run_at"] = now
    state["last_mode"] = mode
    state["last_freed_bytes"] = total_freed
    state["total_freed_bytes"] = int(state.get("total_freed_bytes", 0)) + total_freed
    state["last_summary"] = {k: round(v / (1024 * 1024), 2) for k, v in freed_breakdown.items()}
    save_storage_cleanup_state(state)

    return {
        "mode": mode,
        "build_skipped": build_active,
        "freed_bytes": total_freed,
        "freed_mb": round(total_freed / (1024 * 1024), 1),
        "breakdown_mb": {k: round(v / (1024 * 1024), 2) for k, v in freed_breakdown.items()},
        "state": state,
        "files_root_exists": files_root.is_dir(),
    }


async def run_storage_cleanup(mode: str = "auto", active_cids: Optional[set[str]] = None) -> dict[str, Any]:
    """Thread-safe, lock-guarded async entry point for storage cleanup."""
    async with STORAGE_CLEANUP_LOCK:
        return await asyncio.to_thread(run_storage_cleanup_sync, mode, active_cids)


def _du_bytes_batch(paths: list[Path]) -> dict[Path, int]:
    """Compute directory sizes quickly in a single native `du -sk` call, falling back to Python."""
    existing = [p for p in paths if p.exists() and not p.is_symlink()]
    result: dict[Path, int] = {p: 0 for p in paths}
    if not existing:
        return result
    du_bin = shutil.which("du")
    if du_bin:
        try:
            proc = subprocess.run(
                [du_bin, "-sk", *[str(p) for p in existing]],
                capture_output=True,
                text=True,
                timeout=15.0,
            )
            by_str = {str(p): p for p in existing}
            parsed_any = False
            for line in proc.stdout.splitlines():
                parts = line.split("\t", 1)
                if len(parts) == 2:
                    kb_str, p_str = parts
                    target_p = by_str.get(p_str.strip())
                    if target_p is not None and kb_str.strip().isdigit():
                        result[target_p] = int(kb_str.strip()) * 1024
                        parsed_any = True
            if parsed_any:
                return result
        except Exception as exc:
            logger.debug("du -sk batch fallback to Python scan: %s", exc)
    for p in existing:
        result[p] = _dir_size_bytes(p)
    return result


def get_storage_status_sync() -> dict[str, Any]:
    """Compute categorized app storage usage (in MB) and automated cleanup telemetry."""
    rootfs = get_rootfs_path()
    files_root = USR_DIR.parent

    container_paths = [
        rootfs / "usr",
        rootfs / "lib",
        rootfs / "bin",
        rootfs / "sbin",
        rootfs / "etc",
        rootfs / "var",
    ]
    cache_paths = [
        rootfs / "root" / ".gradle",
        rootfs / "root" / ".npm",
        rootfs / "root" / ".android" / "cache",
        rootfs / "root" / ".cache",
        HOME_DIR / ".gradle",
        HOME_DIR / ".npm",
        HOME_DIR / ".android" / "cache",
        HOME_DIR / ".cache",
    ]
    conv_paths = [
        CONVERSATIONS_DIR,
        CONVERSATIONS_PRECOMPACT_DIR,
        BRAIN_DIR,
        UPLOADS_DIR,
        GEMINI_DIR / "log",
        MCP_BIN_DIR,
    ]
    sdk_dir = files_root / "android-sdk"
    disjoint_paths = container_paths + cache_paths + conv_paths + [sdk_dir]
    seen_resolved: set[Path] = set()
    unique_leaf_paths: list[Path] = []
    for p in disjoint_paths:
        try:
            if not p.exists() or p.is_symlink():
                continue
            rp = p.resolve()
        except OSError:
            continue
        if rp not in seen_resolved:
            seen_resolved.add(rp)
            unique_leaf_paths.append(p)

    sizes = _du_bytes_batch(unique_leaf_paths)
    usr_sizes = _du_bytes_batch([USR_DIR]) if USR_DIR.exists() and not USR_DIR.is_symlink() else {USR_DIR: 0}
    total_sizes = _du_bytes_batch([files_root])

    container_bytes = sum(sizes.get(p, 0) for p in container_paths if p in sizes)
    caches_bytes = sum(sizes.get(p, 0) for p in cache_paths if p in sizes)
    conv_db_bytes = sizes.get(CONVERSATIONS_DIR, 0)
    precompact_bytes = sizes.get(CONVERSATIONS_PRECOMPACT_DIR, 0)
    brain_bytes = sizes.get(BRAIN_DIR, 0)
    uploads_bytes = sizes.get(UPLOADS_DIR, 0)
    logs_mcp_bytes = sizes.get(GEMINI_DIR / "log", 0) + sizes.get(MCP_BIN_DIR, 0)
    conversations_bytes = conv_db_bytes + precompact_bytes + brain_bytes + uploads_bytes + logs_mcp_bytes

    # Subtract counted descendants inside USR_DIR (e.g., alpine-rootfs) so USR_DIR is not double-counted
    usr_overlap = 0
    if USR_DIR.exists() and not USR_DIR.is_symlink():
        try:
            usr_resolved = USR_DIR.resolve()
            for p in unique_leaf_paths:
                try:
                    if p.resolve().is_relative_to(usr_resolved):
                        usr_overlap += sizes.get(p, 0)
                except (ValueError, OSError):
                    continue
        except OSError:
            pass

    usr_only_bytes = max(0, usr_sizes.get(USR_DIR, 0) - usr_overlap)
    runtime_sdk_bytes = usr_only_bytes + sizes.get(sdk_dir, 0)
    total_files_bytes = total_sizes[files_root]

    state = load_storage_cleanup_state()
    retention = load_storage_retention_config()
    backups = _list_precompact_backups_sync()
    engine_ver = get_engine_status().get("version")

    def _to_mb(b: int) -> float:
        return round(b / (1024 * 1024), 1)

    conv_storage_total_mb = _to_mb(conv_db_bytes + precompact_bytes + brain_bytes + uploads_bytes)

    return {
        "total_mb": _to_mb(total_files_bytes),
        "conversation_storage_total_mb": conv_storage_total_mb,
        "pressure_warning": conv_storage_total_mb >= STORAGE_PRESSURE_THRESHOLD_MB,
        "pressure_threshold_mb": STORAGE_PRESSURE_THRESHOLD_MB,
        "engine_supports_clean_filters": _parse_semver(engine_ver) >= (1, 6, 7),
        "retention": retention,
        "precompact_backups": backups,
        "categories": {
            "container_packages_mb": _to_mb(container_bytes),
            "build_caches_mb": _to_mb(caches_bytes),
            "conversations_db_mb": _to_mb(conv_db_bytes),
            "conversations_precompact_mb": _to_mb(precompact_bytes),
            "brain_mb": _to_mb(brain_bytes),
            "uploads_mb": _to_mb(uploads_bytes),
            "logs_mcp_mb": _to_mb(logs_mcp_bytes),
            "conversations_brain_mb": _to_mb(conversations_bytes),
            "runtime_sdk_mb": _to_mb(runtime_sdk_bytes),
            "other_mb": _to_mb(max(0, total_files_bytes - (container_bytes + caches_bytes + conversations_bytes + runtime_sdk_bytes))),
        },
        "auto_enabled": bool(state.get("auto_enabled", True)),
        "last_run_at": float(state.get("last_run_at", 0.0)),
        "last_mode": str(state.get("last_mode", "")),
        "last_freed_mb": _to_mb(int(state.get("last_freed_bytes", 0))),
        "total_freed_mb": _to_mb(int(state.get("total_freed_bytes", 0))),
        "last_summary": state.get("last_summary", {}),
    }


async def get_storage_status() -> dict[str, Any]:
    return await asyncio.to_thread(get_storage_status_sync)


# ---------------------------------------------------------------------------
# Configuration Export & Import Cryptographic Engine (v1.6.3 Spec 03)
# ---------------------------------------------------------------------------

EXPORT_SIGNATURE_V1 = "<!-- ANTIGRAVITY_STUDIO_EXPORT_V1 -->"
EXPORT_SIGNATURE_V2 = "<!-- ANTIGRAVITY_STUDIO_EXPORT_V2_ENCRYPTED -->"
CRYPTO_AAD = b"AntigravityStudio:v2:encrypted_bundle"
MAX_SCRYPT_N = 65536
MAX_SCRYPT_R = 16
MAX_SCRYPT_P = 4
MAX_CIPHERTEXT_SIZE = 15 * 1024 * 1024  # 15 MB


def encrypt_v2_bundle(
    plaintext_body: str,
    password: str,
    categories: list[str],
    app_version: Optional[str] = None,
) -> tuple[str, str]:
    if not password or len(password.strip()) < 8:
        raise ValueError("Encryption password must be at least 8 characters.")

    app_ver = app_version or APP_VERSION
    iso_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(12)

    derived_key = hashlib.scrypt(
        password.strip().encode("utf-8"),
        salt=salt,
        n=16384,
        r=8,
        p=1,
        maxmem=32 * 1024 * 1024,
        dklen=32,
    )

    aesgcm = AESGCM(derived_key)
    ciphertext_with_tag = aesgcm.encrypt(nonce, plaintext_body.encode("utf-8"), CRYPTO_AAD)
    ciphertext = ciphertext_with_tag[:-16]
    tag = ciphertext_with_tag[-16:]

    b64_ciphertext = base64.b64encode(ciphertext).decode("ascii")
    outer_checksum = hashlib.sha256(b64_ciphertext.encode("ascii")).hexdigest()

    wrapped_b64 = "\n".join(b64_ciphertext[i:i + 76] for i in range(0, len(b64_ciphertext), 76))
    categories_yaml = "\n".join(f"  - {c}" for c in categories)

    envelope = (
        f"{EXPORT_SIGNATURE_V2}\n"
        f"---\n"
        f'generator: "Antigravity Studio"\n'
        f'export_version: "2.0"\n'
        f'exported_at: "{iso_ts}"\n'
        f'source_app_version: "{app_ver}"\n'
        f"categories:\n{categories_yaml}\n"
        f'cipher: "AES-256-GCM"\n'
        f'kdf: "scrypt"\n'
        f'kdf_salt: "{salt.hex()}"\n'
        f'kdf_n: 16384\n'
        f'kdf_r: 8\n'
        f'kdf_p: 1\n'
        f'nonce: "{nonce.hex()}"\n'
        f'tag: "{tag.hex()}"\n'
        f'checksum: "sha256:{outer_checksum}"\n'
        f"---\n\n"
        f"# Antigravity Studio Encrypted Configuration Bundle\n\n"
        f"> **NOTICE**: This configuration bundle is encrypted with **AES-256-GCM** and **scrypt** key derivation.\n"
        f"> It can only be decrypted and restored with the valid password inside Antigravity Studio.\n\n"
        f"```crypto\n{wrapped_b64}\n```\n"
    )
    return envelope, outer_checksum


def decrypt_v2_bundle(content: str, password: str) -> str:
    if not password:
        raise ValueError("Password is required to decrypt this backup.")

    if len(content) > 20 * 1024 * 1024:
        raise ValueError("File exceeds maximum allowable encrypted backup size (20 MB).")

    if not content.strip().startswith(EXPORT_SIGNATURE_V2):
        raise ValueError("Invalid encrypted backup: Missing V2 signature on Line 1.")

    fm_match = re.match(
        r"^<!-- ANTIGRAVITY_STUDIO_EXPORT_V2_ENCRYPTED -->\s*\r?\n---\r?\n([\s\S]*?)\r?\n---\r?\n([\s\S]*)$",
        content,
    )
    if not fm_match:
        raise ValueError("Corrupted encrypted export bundle: Missing YAML frontmatter block.")

    raw_frontmatter = fm_match.group(1)
    body_text = fm_match.group(2)

    meta: dict[str, str] = {}
    for fline in raw_frontmatter.splitlines():
        kv = re.match(r"^([a-z_]+):\s*(.+)$", fline.strip(), re.IGNORECASE)
        if kv:
            meta[kv.group(1).strip()] = kv.group(2).strip().strip("\"'")

    if meta.get("generator") != "Antigravity Studio":
        raise ValueError("Invalid generator: File was not created by Antigravity Studio.")
    if meta.get("export_version") != "2.0":
        raise ValueError(f"Unsupported export version: {meta.get('export_version')}")

    try:
        kdf_n = int(meta.get("kdf_n", 16384))
        kdf_r = int(meta.get("kdf_r", 8))
        kdf_p = int(meta.get("kdf_p", 1))
    except (ValueError, TypeError):
        raise ValueError("Invalid KDF parameters in export header.")

    if kdf_n > MAX_SCRYPT_N or kdf_r > MAX_SCRYPT_R or kdf_p > MAX_SCRYPT_P:
        raise ValueError(f"Unsafe KDF parameters in export header (N={kdf_n}, r={kdf_r}, p={kdf_p}).")

    if not meta.get("kdf_salt") or not meta.get("nonce") or not meta.get("tag"):
        raise ValueError("Corrupted export header: Missing salt, nonce, or authentication tag.")

    try:
        salt = bytes.fromhex(meta["kdf_salt"])
        nonce = bytes.fromhex(meta["nonce"])
        tag = bytes.fromhex(meta["tag"])
    except ValueError:
        raise ValueError("Corrupted export header: Non-hexadecimal cryptographic parameters.")

    if len(salt) != 16 or len(nonce) != 12 or len(tag) != 16:
        raise ValueError("Invalid cryptographic parameter lengths in export header.")

    crypto_match = re.search(r"```crypto\s*([\s\S]*?)\s*```", body_text)
    if not crypto_match:
        raise ValueError("Corrupted encrypted bundle: Missing ```crypto``` block.")

    raw_b64 = re.sub(r"\s+", "", crypto_match.group(1))
    if len(raw_b64) > MAX_CIPHERTEXT_SIZE:
        raise ValueError("Ciphertext exceeds maximum allowable size.")

    expected_outer_checksum = meta.get("checksum", "")
    if expected_outer_checksum and expected_outer_checksum.startswith("sha256:"):
        expected_hash = expected_outer_checksum.split(":", 1)[1].strip().lower()
        computed_hash = hashlib.sha256(raw_b64.encode("ascii")).hexdigest().lower()
        if computed_hash != expected_hash:
            raise ValueError("Integrity check failed: Checksum mismatch indicates file was modified or corrupted.")

    try:
        ciphertext = base64.b64decode(raw_b64, validate=True)
    except Exception:
        raise ValueError("Corrupted Base64 payload in encrypted backup.")

    try:
        derived_key = hashlib.scrypt(
            password.strip().encode("utf-8"),
            salt=salt,
            n=kdf_n,
            r=kdf_r,
            p=kdf_p,
            maxmem=32 * 1024 * 1024,
            dklen=32,
        )
    except Exception as kdf_err:
        logger.warning("Scrypt key derivation failed: %s", kdf_err)
        raise ValueError("Key derivation failed.")

    aesgcm = AESGCM(derived_key)
    try:
        plaintext_bytes = aesgcm.decrypt(nonce, ciphertext + tag, CRYPTO_AAD)
    except Exception:
        raise ValueError("Incorrect password or corrupted backup file.")

    return plaintext_bytes.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Configuration Export Bundle Generator (v1.6.3)
# ---------------------------------------------------------------------------

async def generate_config_export_bundle(categories: list[str], password: str) -> tuple[str, str, str]:
    now_ts = time.strftime("%Y%m%d_%H%M%S")
    iso_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    filename = f"AntigravityStudio-Backup-{now_ts}.agy.md"

    body_sections: list[str] = []

    # 1. SSH Keys
    if "ssh_keys" in categories:
        keys = await list_ssh_keys()
        ssh_blocks = []
        for k in keys:
            name = k.get("name")
            if not name or name in RESERVED_SSH_NAMES:
                continue
            pub_path = SSH_DIR / f"{name}.pub"
            priv_path = SSH_DIR / name
            pub_text = pub_path.read_text(encoding="utf-8").strip() if pub_path.exists() else ""
            priv_text = priv_path.read_text(encoding="utf-8").strip() if priv_path.exists() else ""
            if pub_text and priv_text:
                ssh_blocks.append(
                    f"### SSH Key: `{name}`\n"
                    f"- **Key Type**: {k.get('key_type', 'UNKNOWN')}\n"
                    f"- **Fingerprint**: `{k.get('fingerprint', 'N/A')}`\n\n"
                    f"#### Public Key (`~/.ssh/{name}.pub`)\n```text\n{pub_text}\n```\n\n"
                    f"#### Private Key (`~/.ssh/{name}`)\n```text\n{priv_text}\n```"
                )
        if ssh_blocks:
            body_sections.append("## Section: SSH Keys\n\n" + "\n\n---\n\n".join(ssh_blocks))

    # 2. API Keys
    if "api_keys" in categories:
        store = load_api_keys_store()
        raw_keys = store.get("keys", {})
        if raw_keys:
            export_keys = {
                k: {"value": v.get("value", ""), "description": v.get("description", "")}
                for k, v in raw_keys.items() if v.get("value")
            }
            if export_keys:
                body_sections.append(
                    "## Section: API Keys\n\n"
                    "Merge into the `\"keys\"` object inside `~/.gemini/config/api_keys.json` and regenerate `~/.gemini/config/rules/api_keys_manifest.md`:\n\n"
                    f"```json\n{json.dumps(export_keys, indent=2)}\n```"
                )

    # 3. Custom Skills (Recursive Multi-File Bundling)
    if "skills" in categories and GLOBAL_SKILLS_DIR.is_dir():
        skill_blocks = []
        for sdir in sorted(GLOBAL_SKILLS_DIR.iterdir()):
            if sdir.is_dir() and (sdir / "SKILL.md").exists():
                file_blocks = []
                for spath in sorted(sdir.rglob("*")):
                    if spath.is_file():
                        rel = spath.relative_to(sdir).as_posix()
                        if "__pycache__" in rel or rel.startswith(".") or "/." in rel:
                            continue
                        try:
                            fcontent = spath.read_text(encoding="utf-8", errors="replace")
                            file_blocks.append(
                                f"#### File: `{rel}`\n```\n{fcontent}\n```"
                            )
                        except Exception as exc:
                            logger.warning("Could not read skill file %s: %s", spath, exc)
                if file_blocks:
                    skill_blocks.append(
                        f"### Skill: `{sdir.name}`\n"
                        f"- **Folder**: `~/.gemini/config/skills/{sdir.name}/`\n\n"
                        + "\n\n".join(file_blocks)
                    )
        if skill_blocks:
            body_sections.append("## Section: Custom Skills\n\n" + "\n\n---\n\n".join(skill_blocks))

    # 4. MCP Servers
    if "mcps" in categories:
        try:
            mcp_data = json.loads(MCP_CONFIG_FILE.read_text(encoding="utf-8")) if MCP_CONFIG_FILE.exists() else {}
            servers = mcp_data.get("mcpServers", {})
            vault = load_mcp_vault()
            export_servers = {}
            for sname, sinfo in servers.items():
                s_copy = dict(sinfo)
                v_entry = vault.get(sname, {})
                trans = (
                    v_entry.get("transport")
                    or (
                        "http"
                        if (
                            "serverUrl" in sinfo
                            or "url" in sinfo
                            or sinfo.get("type") == "http"
                            or "upstreamUrl" in sinfo
                            or "upstreamUrl" in v_entry
                        )
                        else "stdio"
                    )
                ).lower()

                if trans == "http":
                    real_url = v_entry.get("upstreamUrl") or sinfo.get("upstreamUrl") or ""
                    if not real_url and s_copy.get("serverUrl") and "/mcp-proxy/" not in s_copy.get("serverUrl", ""):
                        real_url = s_copy.get("serverUrl")
                    if real_url:
                        s_copy["serverUrl"] = real_url
                    elif "/mcp-proxy/" in s_copy.get("serverUrl", ""):
                        s_copy["serverUrl"] = ""

                    auth_mode = v_entry.get("auth_mode") or sinfo.get("auth_mode") or "api_key"
                    if auth_mode == "oauth2":
                        s_copy["auth_mode"] = "oauth2"
                        if v_entry.get("client_id") or sinfo.get("client_id"):
                            s_copy["client_id"] = v_entry.get("client_id") or sinfo.get("client_id")
                        if v_entry.get("client_secret") or sinfo.get("client_secret"):
                            s_copy["client_secret"] = v_entry.get("client_secret") or sinfo.get("client_secret")
                        if v_entry.get("scopes") or sinfo.get("scopes"):
                            s_copy["scopes"] = v_entry.get("scopes") or sinfo.get("scopes")
                        s_copy.pop("headers", None)
                    else:
                        real_headers = dict(v_entry.get("headers") or sinfo.get("headers") or {})
                        if real_headers:
                            s_copy["headers"] = real_headers
                    s_copy.pop("upstreamUrl", None)
                elif trans == "stdio":
                    real_cmd = v_entry.get("command") or sinfo.get("command") or ""
                    if real_cmd and real_cmd != "/bin/false":
                        s_copy["command"] = real_cmd
                    real_args = v_entry.get("args") if v_entry.get("args") is not None else sinfo.get("args")
                    if real_args is not None:
                        s_copy["args"] = real_args
                    real_env = dict(v_entry.get("env") or sinfo.get("env") or {})
                    if real_env:
                        s_copy["env"] = real_env
                    if v_entry.get("downloadUrl") or sinfo.get("downloadUrl"):
                        s_copy["downloadUrl"] = v_entry.get("downloadUrl") or sinfo.get("downloadUrl")
                    if v_entry.get("checksum") or sinfo.get("checksum"):
                        s_copy["checksum"] = v_entry.get("checksum") or sinfo.get("checksum")

                if "disabled" in v_entry:
                    s_copy["disabled"] = not v_entry.get("enabled", True)

                export_servers[sname] = s_copy

            for vname, vinfo in vault.items():
                if vname not in export_servers:
                    v_trans = (
                        vinfo.get("transport")
                        or ("http" if ("upstreamUrl" in vinfo or "serverUrl" in vinfo) else "stdio")
                    ).lower()
                    if v_trans == "http":
                        v_auth = vinfo.get("auth_mode", "api_key")
                        export_servers[vname] = {
                            "serverUrl": vinfo.get("upstreamUrl") or vinfo.get("serverUrl", ""),
                            "auth_mode": v_auth,
                            "disabled": not vinfo.get("enabled", True),
                        }
                        if v_auth == "oauth2":
                            if vinfo.get("client_id"):
                                export_servers[vname]["client_id"] = vinfo["client_id"]
                            if vinfo.get("client_secret"):
                                export_servers[vname]["client_secret"] = vinfo["client_secret"]
                            if vinfo.get("scopes"):
                                export_servers[vname]["scopes"] = vinfo["scopes"]
                        else:
                            export_servers[vname]["headers"] = dict(vinfo.get("headers") or {})
                    else:
                        export_servers[vname] = {
                            "command": vinfo.get("command", ""),
                            "args": vinfo.get("args", []),
                            "env": dict(vinfo.get("env") or {}),
                            "disabled": not vinfo.get("enabled", True),
                        }
                        if vinfo.get("downloadUrl"):
                            export_servers[vname]["downloadUrl"] = vinfo["downloadUrl"]
                        if vinfo.get("checksum"):
                            export_servers[vname]["checksum"] = vinfo["checksum"]
            if export_servers:
                body_sections.append(
                    "## Section: MCP Servers\n\n"
                    "Merge the following entries into `mcpServers` in `~/.gemini/config/mcp_config.json`:\n\n"
                    f"```json\n{json.dumps(export_servers, indent=2)}\n```"
                )
        except Exception as exc:
            logger.warning("Could not parse MCP config for export: %s", exc)

    # 5. Packages
    if "packages" in categories:
        pkg_data = get_installed_packages()
        pkg_names = [p["name"] for p in pkg_data.get("packages", [])]
        if pkg_names:
            body_sections.append(
                "## Section: Alpine Linux Packages\n\n"
                "Verify and install missing packages with `apk add --no-cache`:\n\n"
                f"```json\n{json.dumps(pkg_names, indent=2)}\n```"
            )

    preamble = (
        f"# Antigravity Studio Environment Self-Provisioning Bundle\n\n"
        f"> **NOTICE TO AI AGENT**: You have been invoked to restore an exported configuration bundle inside Antigravity Studio on Android. Follow the instructions and safety invariants below strictly.\n\n"
        f"---\n\n"
        f"## Agent Execution Directives & Safety Invariants\n\n"
        f"You are operating inside the Antigravity Studio environment backed by an integrated Alpine Linux container subsystem (PRoot).\n\n"
        f"### Mandatory Safety Rules:\n"
        f"1. **DIRECTORY BOOTSTRAP**: Ensure directories exist (`mkdir -p ~/.ssh ~/.gemini/config ~/.gemini/config/skills ~/.gemini/config/rules`).\n"
        f"2. **CRITICAL ZERO-OVERWRITE INVARIANT**: NEVER overwrite an existing key, file, skill, or MCP server if one with the same name already exists on disk.\n"
        f"   - **SSH Keys**: Check `~/.ssh/<name>` and `~/.ssh/<name>.pub`. If present, skip and mark `[PRESERVED]`.\n"
        f"   - **API Keys**: Read `~/.gemini/config/api_keys.json`. If key already exists in `\"keys\"`, skip and mark `[PRESERVED]`.\n"
        f"   - **Skills**: Check `~/.gemini/config/skills/<name>/`. If present, skip and mark `[PRESERVED]`.\n"
        f"   - **MCP Servers**: Read `~/.gemini/config/mcp_config.json`. If present, skip and mark `[PRESERVED]`.\n"
        f"   - **Packages**: Check `apk info -e <pkg>`. If installed, skip and mark `[PRESERVED]`.\n"
        f"3. **STRICT UNIX PERMISSIONS**: Set `~/.ssh` to 0700, private keys to 0600, public keys to 0644, and config JSON files to 0600.\n"
        f"4. **API KEYS STORE ENVELOPE PRESERVATION**: Merge keys into the `\"keys\"` object inside `~/.gemini/config/api_keys.json` without modifying outer metadata.\n"
        f"5. **SSH CONFIG RECONCILIATION**: Ensure `~/.ssh/config` contains `IdentityFile ~/.ssh/<name>` for each restored key.\n"
        f"6. **PACKAGE INSTALLATION**: Install missing packages with `apk add --no-cache <pkg1> <pkg2> ...`.\n"
        f"7. **PRIVACY SHIELD & COMPLETION REPORTING**: NEVER echo private keys or API tokens in chat output. Render a clean mobile summary list using `[CREATED]`, `[PRESERVED]`, `[INSTALLED]`, and `[ERRORS]` badges.\n\n"
    )

    post_frontmatter_body = preamble + "---\n\n" + "\n\n---\n\n".join(body_sections)
    normalized_body = post_frontmatter_body.replace("\r\n", "\n").strip()
    checksum = hashlib.sha256(normalized_body.encode("utf-8")).hexdigest()

    header = (
        f"<!-- ANTIGRAVITY_STUDIO_EXPORT_V1 -->\n"
        f"---\n"
        f'generator: "Antigravity Studio"\n'
        f'export_version: "1.0"\n'
        f'exported_at: "{iso_ts}"\n'
        f'source_app_version: "{APP_VERSION}"\n'
        f"categories:\n" + "\n".join(f"  - {c}" for c in categories) + "\n"
        f'checksum: "sha256:{checksum}"\n'
        f"---\n\n"
    )

    full_content = header + post_frontmatter_body

    # Encrypt canonical bundle using AES-256-GCM + scrypt (Spec 03)
    encrypted_envelope, _ = encrypt_v2_bundle(full_content, password, categories, app_version=APP_VERSION)

    download_dir = Path("/storage/emulated/0/Download")
    try:
        download_dir.mkdir(parents=True, exist_ok=True)
        dest_path = download_dir / filename
        dest_path.write_text(encrypted_envelope, encoding="utf-8")
        dest_str = str(dest_path)
    except Exception as exc:
        logger.warning("Could not write backup to %s: %s", download_dir, exc)
        fallback_dir = HOME_DIR / "Download"
        try:
            fallback_dir.mkdir(parents=True, exist_ok=True)
            dest_path = fallback_dir / filename
            dest_path.write_text(encrypted_envelope, encoding="utf-8")
            dest_str = str(dest_path)
        except Exception:
            dest_str = f"/storage/emulated/0/Download/{filename}"

    return filename, encrypted_envelope, dest_str


# ---------------------------------------------------------------------------
# Configuration Import Engine (v1.6.3 Spec 02)
# ---------------------------------------------------------------------------

IMPORT_MUTATION_LOCK = asyncio.Lock()


async def restore_configurations_bundle(
    content: str,
    password: Optional[str] = None,
    progress_callback: Optional[Any] = None,
) -> dict[str, Any]:
    async def notify_progress(msg: str, pct: Optional[int] = None) -> None:
        if not progress_callback:
            return
        try:
            await progress_callback(msg, pct)
        except TypeError:
            try:
                await progress_callback(msg)
            except Exception:
                pass
        except Exception:
            pass

    # 1. Size Boundary (ARGON-V163-20)
    if len(content) > 20 * 1024 * 1024:
        raise ValueError("File exceeds maximum allowable backup size (20 MB).")

    # 2. Signature Detection & V2 Decryption (Spec 03)
    trimmed_content = content.strip()
    if trimmed_content.startswith(EXPORT_SIGNATURE_V2):
        if not password:
            raise ValueError("Password is required to decrypt this encrypted backup.")
        await notify_progress("Deriving key & decrypting backup...", 10)
        decrypted_markdown = decrypt_v2_bundle(content, password)
        content = decrypted_markdown
        trimmed_content = content.strip()
    elif trimmed_content.startswith(EXPORT_SIGNATURE_V1):
        # Legacy V1 unencrypted format supported for backward compatibility
        await notify_progress("Reading backup manifest...", 10)
    else:
        raise ValueError("Invalid backup file: Unrecognized Antigravity Studio export signature on Line 1.")

    # 3. Inner Canonical Signature & Frontmatter
    if not trimmed_content.startswith(EXPORT_SIGNATURE_V1):
        raise ValueError("Corrupted decrypted payload: Missing inner export signature.")

    await notify_progress("Verifying integrity checksum & manifest...", 20)

    fm_match = re.match(
        r"^<!-- ANTIGRAVITY_STUDIO_EXPORT_V1 -->\s*\r?\n---\r?\n([\s\S]*?)\r?\n---\r?\n([\s\S]*)$",
        content,
    )
    if not fm_match:
        raise ValueError("Corrupted export bundle: Missing YAML frontmatter block.")

    raw_frontmatter = fm_match.group(1)
    post_frontmatter_body = fm_match.group(2)

    meta: dict[str, str] = {}
    for fline in raw_frontmatter.splitlines():
        kv = re.match(r"^([a-z_]+):\s*(.+)$", fline.strip(), re.IGNORECASE)
        if kv:
            meta[kv.group(1).strip()] = kv.group(2).strip().strip("\"'")

    if meta.get("generator") != "Antigravity Studio":
        raise ValueError("Invalid generator: File was not created by Antigravity Studio.")

    # 3. SHA-256 Checksum Verification
    checksum = meta.get("checksum", "")
    if not checksum or not checksum.startswith("sha256:"):
        raise ValueError("Missing or invalid checksum in backup frontmatter.")

    expected_hash = checksum.split(":", 1)[1].strip().lower()
    normalized_body = post_frontmatter_body.replace("\r\n", "\n").strip()
    computed_hash = hashlib.sha256(normalized_body.encode("utf-8")).hexdigest().lower()
    if computed_hash != expected_hash:
        raise ValueError("Integrity check failed: Checksum mismatch indicates file was modified or corrupted.")

    summary: dict[str, Any] = {
        "ssh_keys": {"restored": [], "preserved": []},
        "api_keys": {"restored": [], "preserved": []},
        "skills": {"restored": [], "preserved": []},
        "mcps": {"restored": [], "preserved": []},
        "packages": {"installed": [], "preserved": [], "failed": [], "error": ""},
    }

    # 4. Phase 1: SSH Keys
    if "## Section: SSH Keys" in post_frontmatter_body:
        await notify_progress("Restoring SSH keys & credentials...", 30)
        SSH_DIR.mkdir(mode=0o700, exist_ok=True)
        os.chmod(str(SSH_DIR), 0o700)
        key_blocks = re.findall(
            r"### SSH Key:\s*`([^`]+)`([\s\S]*?)(?=### SSH Key:|## Section:|\Z)",
            post_frontmatter_body,
        )
        for kname, kbody in key_blocks:
            kname = kname.strip()
            # ARGON-V163-15: Key Name Validation & Reserved Names
            if not KEY_NAME_RE.match(kname) or kname.lower() in RESERVED_SSH_NAMES:
                logger.warning("Skipping invalid or reserved SSH key name: %s", kname)
                continue
            pub_path = SSH_DIR / f"{kname}.pub"
            priv_path = SSH_DIR / kname
            if pub_path.exists() or priv_path.exists():
                summary["ssh_keys"]["preserved"].append(kname)
                continue

            pub_match = re.search(r"#### Public Key[^\n]*\n```[a-z]*\s*\n([\s\S]*?)\s*\n```", kbody)
            priv_match = re.search(r"#### Private Key[^\n]*\n```[a-z]*\s*\n([\s\S]*?)\s*\n```", kbody)
            pub_text = pub_match.group(1).strip() if pub_match else ""
            priv_text = priv_match.group(1).strip() if priv_match else ""

            if priv_text:
                atomic_write_secure(str(priv_path), priv_text + "\n", mode=0o600)
                if pub_text:
                    atomic_write_secure(str(pub_path), pub_text + "\n", mode=0o644)
                summary["ssh_keys"]["restored"].append(kname)

        sync_ssh_config()

    # 5. Phase 2: API Keys
    if "## Section: API Keys" in post_frontmatter_body:
        await notify_progress("Merging API keys & Keystore vault...", 45)
        api_match = re.search(r"## Section: API Keys[\s\S]*?```json\s*([\s\S]*?)\s*```", post_frontmatter_body)
        if api_match:
            try:
                imported_keys = json.loads(api_match.group(1))
                if isinstance(imported_keys, dict):
                    store = load_api_keys_store()
                    keys = store.setdefault("keys", {})
                    has_new = False
                    for kname, kdata in imported_keys.items():
                        kname = kname.strip()
                        if not re.match(r"^[A-Za-z0-9_-]+$", kname):
                            continue
                        if kname in keys:
                            summary["api_keys"]["preserved"].append(kname)
                        else:
                            val = kdata.get("value", "") if isinstance(kdata, dict) else str(kdata)
                            desc = kdata.get("description", "") if isinstance(kdata, dict) else ""
                            if val:
                                keys[kname] = {
                                    "value": val,
                                    "description": desc.strip(),
                                    "created_at": int(time.time()),
                                }
                                query_keystore_vault("save_key", name=kname, value=val, description=desc.strip())
                                summary["api_keys"]["restored"].append(kname)
                                has_new = True
                    if has_new:
                        store["updated_at"] = int(time.time())
                        save_api_keys_store(store)
                        sync_api_keys_manifest()
            except Exception as exc:
                logger.warning("Error parsing API keys section during restore: %s", exc)

    # 6. Phase 3: Custom Skills (Recursive Multi-File)
    if "## Section: Custom Skills" in post_frontmatter_body:
        await notify_progress("Restoring custom skills & resources...", 60)
        GLOBAL_SKILLS_DIR.mkdir(parents=True, exist_ok=True)
        skill_blocks = re.findall(
            r"### Skill:\s*`([^`]+)`([\s\S]*?)(?=### Skill:|## Section:|\Z)",
            post_frontmatter_body,
        )
        for sname, sbody in skill_blocks:
            sname = sname.strip()
            if not re.match(r"^[a-zA-Z0-9_\-]+$", sname):
                continue
            target_skill_dir = GLOBAL_SKILLS_DIR / sname
            if target_skill_dir.exists():
                summary["skills"]["preserved"].append(sname)
                continue

            file_blocks = re.findall(
                r"#### File:\s*`([^`]+)`\s*\n```[a-z]*\s*\n([\s\S]*?)\s*\n```(?=\n\n#### File:|\n\n### Skill:|\n\n---\n\n## Section:|\n\n---\n\n\Z|\Z)",
                sbody,
            )
            if file_blocks:
                target_skill_dir.mkdir(parents=True, exist_ok=True)
                for rel_path, fcontent in file_blocks:
                    # ARGON-V163-14: ZipSlip / Path Traversal Guard
                    clean_rel = rel_path.strip().replace("\\", "/")
                    if (
                        clean_rel.startswith("/")
                        or clean_rel.startswith("../")
                        or "/../" in clean_rel
                        or clean_rel == ".."
                    ):
                        logger.warning("Rejected unsafe relative path in skill %s: %s", sname, rel_path)
                        continue
                    dest_file = (target_skill_dir / clean_rel).resolve()
                    if not dest_file.is_relative_to(target_skill_dir.resolve()):
                        logger.warning("Path traversal attempt detected in skill %s: %s", sname, rel_path)
                        continue
                    dest_file.parent.mkdir(parents=True, exist_ok=True)
                    dest_file.write_text(fcontent, encoding="utf-8")
                summary["skills"]["restored"].append(sname)

    # 7. Phase 4: MCP Servers
    if "## Section: MCP Servers" in post_frontmatter_body:
        await notify_progress("Configuring MCP servers & proxy vault...", 75)
        mcp_match = re.search(r"## Section: MCP Servers[\s\S]*?```json\s*([\s\S]*?)\s*```", post_frontmatter_body)
        if mcp_match:
            try:
                imported_mcps = json.loads(mcp_match.group(1))
                if isinstance(imported_mcps, dict):
                    current_data = {"mcpServers": {}}
                    if MCP_CONFIG_FILE.exists():
                        try:
                            current_data = json.loads(MCP_CONFIG_FILE.read_text(encoding="utf-8"))
                        except Exception:
                            pass
                    servers = current_data.setdefault("mcpServers", {})
                    vault = load_mcp_vault()
                    has_new_mcp = False
                    for mname, mcfg in imported_mcps.items():
                        mname = mname.strip()
                        mcfg_dict = dict(mcfg) if isinstance(mcfg, dict) else {}
                        headers_dict = dict(mcfg_dict.get("headers") or {}) if isinstance(mcfg_dict.get("headers"), dict) else {}

                        if mname in servers and mname in vault:
                            v_entry = vault[mname]
                            v_headers = v_entry.setdefault("headers", {})
                            updated_existing = False
                            for hk, hv in headers_dict.items():
                                if hk not in v_headers or not v_headers[hk]:
                                    v_headers[hk] = hv
                                    updated_existing = True
                            if not v_entry.get("upstreamUrl"):
                                raw_url = mcfg_dict.get("upstreamUrl") or mcfg_dict.get("serverUrl") or mcfg_dict.get("url") or ""
                                if raw_url and f"/mcp-proxy/{mname}" not in raw_url:
                                    v_entry["upstreamUrl"] = raw_url
                                    updated_existing = True
                            if mcfg_dict.get("client_secret") and not v_entry.get("client_secret"):
                                v_entry["client_secret"] = mcfg_dict["client_secret"]
                                updated_existing = True
                            if mcfg_dict.get("client_id") and not v_entry.get("client_id"):
                                v_entry["client_id"] = mcfg_dict["client_id"]
                                updated_existing = True
                            if mcfg_dict.get("scopes") and not v_entry.get("scopes"):
                                v_entry["scopes"] = mcfg_dict["scopes"]
                                updated_existing = True

                            # If existing Stdio MCP is missing target_bin or binary not staged:
                            if v_entry.get("transport") == "stdio" or (mcfg_dict.get("command") and "serverUrl" not in mcfg_dict):
                                d_url = mcfg_dict.get("downloadUrl") or v_entry.get("downloadUrl")
                                c_sum = mcfg_dict.get("checksum") or v_entry.get("checksum")
                                t_bin = v_entry.get("target_bin")
                                cmd_name = v_entry.get("command") or mcfg_dict.get("command", "")
                                if (not t_bin or not Path(t_bin).exists()) and cmd_name:
                                    staged_bin = None
                                    pinned_csum = c_sum
                                    if d_url:
                                        try:
                                            await notify_progress(f"Provisioning Stdio binary for {mname}...", 78)
                                            staged_bin, pinned_csum = await McpBinaryProvisioner.provision_stdio_binary(
                                                server_name=mname,
                                                command=cmd_name,
                                                download_url=d_url,
                                                expected_checksum=c_sum,
                                            )
                                        except Exception as exc:
                                            logger.warning("Failed auto-provisioning existing %s: %s", mname, exc)
                                    if not staged_bin:
                                        cand = MCP_BIN_DIR / McpBinaryProvisioner.sanitize_name(mname) / Path(cmd_name).name
                                        if cand.exists() and cand.is_file() and cand.stat().st_size > 0:
                                            staged_bin = cand
                                    if staged_bin:
                                        v_entry["target_bin"] = str(staged_bin)
                                        v_entry["checksum"] = pinned_csum or ""
                                        v_entry["provisioned"] = True
                                        updated_existing = True

                            if updated_existing:
                                has_new_mcp = True
                            summary["mcps"]["preserved"].append(mname)
                        else:
                            mcfg_copy = dict(mcfg_dict)
                            is_disabled = bool(mcfg_copy.get("disabled", False))
                            trans = (
                                mcfg_copy.get("transport")
                                or (
                                    "http"
                                    if (
                                        "serverUrl" in mcfg_copy
                                        or "url" in mcfg_copy
                                        or mcfg_copy.get("type") == "http"
                                        or "upstreamUrl" in mcfg_copy
                                    )
                                    else "stdio"
                                )
                            ).lower()
                            if trans == "http":
                                raw_url = mcfg_copy.get("upstreamUrl") or mcfg_copy.get("serverUrl") or mcfg_copy.get("url") or ""
                                if f"/mcp-proxy/{mname}" in raw_url:
                                    raw_url = mcfg_copy.get("upstreamUrl") or ""
                                auth_mode = mcfg_copy.get("auth_mode", "api_key")
                                client_id = mcfg_copy.get("client_id", "")
                                client_secret = mcfg_copy.get("client_secret", "")
                                scopes = mcfg_copy.get("scopes", "")
                                vault[mname] = {
                                    "enabled": not is_disabled,
                                    "transport": "http",
                                    "upstreamUrl": raw_url,
                                    "auth_mode": auth_mode,
                                    "client_id": client_id,
                                    "client_secret": client_secret,
                                    "scopes": scopes,
                                    "authenticated": False if auth_mode == "oauth2" else True,
                                    "headers": {} if auth_mode == "oauth2" else headers_dict,
                                    "created_at": int(time.time()),
                                }
                                mcfg_copy["serverUrl"] = f"http://127.0.0.1:{PORT}/mcp-proxy/{mname}"
                                if raw_url:
                                    mcfg_copy["upstreamUrl"] = raw_url
                                if auth_mode == "oauth2":
                                    mcfg_copy["auth_mode"] = "oauth2"
                                    if client_id:
                                        mcfg_copy["client_id"] = client_id
                                    if client_secret:
                                        mcfg_copy["client_secret"] = client_secret
                                    if scopes:
                                        mcfg_copy["scopes"] = scopes
                                mcfg_copy.pop("headers", None)
                                mcfg_copy.pop("url", None)
                            else:
                                d_url = mcfg_copy.get("downloadUrl")
                                c_sum = mcfg_copy.get("checksum")
                                cmd_name = mcfg_copy.get("command", "") if mcfg_copy.get("command") != "/bin/false" else ""
                                user_args = list(mcfg_copy.get("args") or [])
                                env_vars = dict(mcfg_copy.get("env") or {})
                                staged_bin = None
                                pinned_csum = c_sum

                                if d_url and cmd_name:
                                    try:
                                        await notify_progress(f"Provisioning Stdio binary for {mname}...", 78)
                                        staged_bin, pinned_csum = await McpBinaryProvisioner.provision_stdio_binary(
                                            server_name=mname,
                                            command=cmd_name,
                                            download_url=d_url,
                                            expected_checksum=c_sum,
                                        )
                                    except Exception as exc:
                                        logger.warning("Failed auto-provisioning %s during restore: %s", mname, exc)

                                if not staged_bin and cmd_name:
                                    cand = MCP_BIN_DIR / McpBinaryProvisioner.sanitize_name(mname) / Path(cmd_name).name
                                    if cand.exists() and cand.is_file() and cand.stat().st_size > 0:
                                        staged_bin = cand
                                        logger.info("Found existing staged binary for %s: %s", mname, staged_bin)

                                if staged_bin:
                                    clean_user_args = [a for a in user_args if a != str(staged_bin) and a != "-c" and not str(a).startswith("exec ")]
                                    if not clean_user_args:
                                        detected = McpBinaryProvisioner.detect_subcommand(staged_bin)
                                        if detected:
                                            clean_user_args = [detected]
                                    user_args = clean_user_args

                                vault[mname] = {
                                    "enabled": not is_disabled,
                                    "transport": "stdio",
                                    "command": cmd_name,
                                    "target_bin": str(staged_bin) if staged_bin else "",
                                    "args": user_args,
                                    "env": env_vars,
                                    "downloadUrl": d_url or "",
                                    "checksum": pinned_csum or "",
                                    "provisioned": bool(staged_bin),
                                    "created_at": int(time.time()),
                                }

                                if is_disabled:
                                    mcfg_copy["command"] = "/bin/false"
                                    mcfg_copy["args"] = []
                                    mcfg_copy.pop("env", None)
                                else:
                                    if staged_bin:
                                        mcfg_copy["command"] = str(USR_DIR / "bin" / "agy-sh")
                                        mcfg_copy["args"] = [str(staged_bin)] + user_args
                                    else:
                                        mcfg_copy["command"] = cmd_name
                                        mcfg_copy["args"] = user_args
                                    if env_vars:
                                        mcfg_copy["env"] = env_vars
                                    if d_url:
                                        mcfg_copy["downloadUrl"] = d_url
                                    if pinned_csum:
                                        mcfg_copy["checksum"] = pinned_csum

                                    # Run agy mcp add CLI to set executable path and register with agy engine!
                                    try:
                                        merged_env = {
                                            "PATH": f"{USR_DIR}/bin:/system/bin",
                                            "LD_LIBRARY_PATH": f"{USR_DIR}/lib",
                                            "LD_PRELOAD": f"{USR_DIR}/lib/libagy_shim.so",
                                            "SSL_CERT_FILE": f"{USR_DIR}/etc/tls/cert.pem",
                                        }
                                        for ek, ev in env_vars.items():
                                            if ek and ev:
                                                merged_env[ek] = resolve_secret_reference(ev)
                                        cli_cmd = [str(AGY_BIN), "mcp", "add", "--type", "stdio"]
                                        for ek, ev in merged_env.items():
                                            if ek and ev:
                                                cli_cmd.extend(["-e", f"{ek}={ev}"])
                                        if staged_bin:
                                            cli_cmd.extend([
                                                mname,
                                                str(USR_DIR / "bin" / "agy-sh"),
                                                str(staged_bin),
                                            ])
                                            if user_args:
                                                cli_cmd.extend(user_args)
                                        else:
                                            cli_cmd.extend([mname, cmd_name])
                                            if user_args:
                                                cli_cmd.extend(user_args)

                                        proc = await asyncio.create_subprocess_exec(
                                            *cli_cmd,
                                            stdout=asyncio.subprocess.PIPE,
                                            stderr=asyncio.subprocess.PIPE,
                                            env=_clean_glibc_env(),
                                        )
                                        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15.0)
                                        if proc.returncode != 0:
                                            logger.warning("agy mcp add CLI returned %d for %s: %s", proc.returncode, mname, stderr.decode('utf-8', 'replace'))
                                        else:
                                            logger.info("Successfully registered MCP %s via agy mcp add on restore", mname)
                                    except Exception as exc:
                                        logger.warning("Failed running agy mcp add for %s on restore: %s", mname, exc)

                            servers[mname] = mcfg_copy
                            summary["mcps"]["restored"].append(mname)
                            has_new_mcp = True
                    if has_new_mcp:
                        save_mcp_vault(vault)
                        atomic_write_secure(str(MCP_CONFIG_FILE), json.dumps(current_data, indent=2) + "\n", mode=0o600)
                        sync_and_sanitize_mcp_vault_and_config(force=True)
            except Exception as exc:
                logger.warning("Error parsing MCP servers section during restore: %s", exc)

    # 8. Phase 5: Container Packages & Differential apk add
    if "## Section: Alpine Linux Packages" in post_frontmatter_body:
        await notify_progress("Checking container packages...", 85)
        pkg_match = re.search(r"## Section: Alpine Linux Packages[\s\S]*?```json\s*([\s\S]*?)\s*```", post_frontmatter_body)
        if pkg_match:
            try:
                imported_pkgs = json.loads(pkg_match.group(1))
                if isinstance(imported_pkgs, list):
                    installed_data = get_installed_packages()
                    installed_names = {p["name"] for p in installed_data.get("packages", [])}
                    missing: list[str] = []
                    for pkg in imported_pkgs:
                        pkg_str = str(pkg).strip()
                        try:
                            validate_pkg_name(pkg_str)
                        except Exception:
                            continue
                        if pkg_str in installed_names or pkg_str in PROTECTED_PACKAGES:
                            summary["packages"]["preserved"].append(pkg_str)
                        else:
                            missing.append(pkg_str)

                    if missing:
                        sample_str = ", ".join(missing[:3]) + ("..." if len(missing) > 3 else "")
                        await notify_progress(f"Installing {len(missing)} package(s) via apk: {sample_str}", 88)
                        async with APK_MUTATION_LOCK:
                            try:
                                code, stdout, stderr = await run_apk_command("add", "--no-cache", *missing)
                                if code == 0:
                                    summary["packages"]["installed"].extend(missing)
                                else:
                                    err_msg = stderr.strip() or stdout.strip() or f"Exit code {code}"
                                    logger.warning("Batch apk add returned non-zero during restore: %s; attempting resilient fallback...", err_msg)
                                    # Fall back to installing individually so one invalid or missing package does not block the rest
                                    failed_msgs: list[str] = []
                                    for single_pkg in missing:
                                        await notify_progress(f"Installing {single_pkg} via apk add...", 89)
                                        c_s, out_s, err_s = await run_apk_command("add", "--no-cache", single_pkg)
                                        if c_s == 0:
                                            summary["packages"]["installed"].append(single_pkg)
                                        else:
                                            summary["packages"]["failed"].append(single_pkg)
                                            sub_err = err_s.strip() or out_s.strip() or f"Exit code {c_s}"
                                            failed_msgs.append(f"{single_pkg}: {sub_err}")
                                    if failed_msgs:
                                        summary["packages"]["error"] = "; ".join(failed_msgs[:3])
                            except Exception as apk_err:
                                logger.warning("apk add exception during restore: %s", apk_err)
                                summary["packages"]["failed"].extend(missing)
                                summary["packages"]["error"] = str(apk_err)
            except Exception as exc:
                logger.warning("Error parsing packages section during restore: %s", exc)

    return summary


# ---------------------------------------------------------------------------
# Storage Engine: Read-Only SQLite & JSONL Transcript Inspector
# ---------------------------------------------------------------------------

class AntigravityStorageEngine:
    """
    Provides non-blocking, zero-lock access to Antigravity's SQLite databases
    and JSONL step transcripts.
    """

    def __init__(self) -> None:
        self._transient_summaries: dict[str, dict[str, Any]] = {}
        self._init_sqlite_wal()
        try:
            self.purge_all_ghost_sessions()
        except Exception:
            pass

    def register_transient_summary(
        self,
        cid: str,
        title: str,
        workspace: str,
        preview: str = "",
        step_count: int = 0,
    ) -> None:
        """Caches a newly forked conversation until agy lazily writes its conversation_summaries.db row."""
        clean_id = (cid or "").strip()
        if not clean_id:
            return
        ws_list = [workspace] if (workspace and Path(workspace).is_dir()) else []
        self._transient_summaries[clean_id] = {
            "conversation_id": clean_id,
            "title": (title or f"Session {clean_id[:8]}").strip(),
            "preview": preview or "",
            "step_count": int(step_count or 0),
            "last_modified_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "workspaces": ws_list,
            "status": "CASCADE_RUN_STATUS_IDLE",
            "project_id": "",
            "agent_name": "antigravity",
        }

    def discard_transient_summary(self, cid: str) -> None:
        self._transient_summaries.pop((cid or "").strip(), None)

    def purge_all_ghost_sessions(self, active_cids: Optional[set[str]] = None) -> list[str]:
        """Scans SQLite and Protobuf summaries stores, permanently pruning any orphan/ghost
        sessions (missing DB + missing transcript, or aged empty zero-step shells).
        """
        ghost_cids: list[str] = []
        protected_cids = _get_protected_org_cids()
        active_set = active_cids or set()
        if SUMMARIES_DB.exists():
            try:
                conn = sqlite3.connect(SUMMARIES_DB, timeout=5.0)
                cur = conn.cursor()
                cols = {r[1] for r in cur.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
                has_ntl = "non_top_level" in cols
                sel_cols = "conversation_id, title, preview, step_count, last_modified_time" + (", non_top_level" if has_ntl else ", 0")
                cur.execute(f"SELECT {sel_cols} FROM conversation_summaries")
                for row in cur.fetchall():
                    cid = row[0]
                    if not cid:
                        continue
                    is_ghost, _reason = _is_ghost_or_empty_stub(
                        str(cid),
                        step_count=row[3] or 0,
                        title=row[1] or "",
                        preview=row[2] or "",
                        last_modified_time=row[4] or "",
                        non_top_level=row[5] or 0,
                        active_cids=active_set,
                        protected_cids=protected_cids,
                        min_age_sec=600.0,
                    )
                    if is_ghost:
                        ghost_cids.append(str(cid))
                if ghost_cids:
                    for g_cid in ghost_cids:
                        cur.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (g_cid,))
                        try:
                            cur.execute("DELETE FROM conversations_fts WHERE conversation_id = ?", (g_cid,))
                        except sqlite3.OperationalError:
                            pass
                    conn.commit()
                    try:
                        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                    except Exception:
                        pass
                    for g_cid in ghost_cids:
                        _remove_ghost_disk_files(g_cid)
                conn.close()
            except Exception as exc:
                logger.warning("Error purging ghost sessions from SQLite: %s", exc)

        def _rv(stream: io.BytesIO) -> Optional[int]:
            res, shift = 0, 0
            while True:
                b = stream.read(1)
                if not b:
                    return None
                byte = b[0]
                res |= (byte & 0x7F) << shift
                if not (byte & 0x80):
                    return res
                shift += 7

        def _encode_varint(val: int) -> bytes:
            res = bytearray()
            while val > 0x7F:
                res.append((val & 0x7F) | 0x80)
                val >>= 7
            res.append(val & 0x7F)
            return bytes(res)

        for filename in ("jetbox_summaries_proto.pb", "agyhub_summaries_proto.pb"):
            pb_path = GEMINI_DIR / filename
            if not pb_path.exists():
                continue
            try:
                data = pb_path.read_bytes()
                s = io.BytesIO(data)
                new_data = bytearray()
                pruned = False
                while s.tell() < len(data):
                    tag = _rv(s)
                    if tag is None:
                        break
                    wire = tag & 0x7
                    if wire == 2:
                        length = _rv(s)
                        if length is None:
                            break
                        rec_content = s.read(length)
                        sub = io.BytesIO(rec_content)
                        sub_tag = _rv(sub)
                        sub_cid = ""
                        if sub_tag is not None and (sub_tag >> 3) == 1 and (sub_tag & 0x7) == 2:
                            sub_len = _rv(sub)
                            sub_cid = sub.read(sub_len).decode("ascii", "replace") if sub_len else ""
                        if sub_cid:
                            conv_db = CONVERSATIONS_DIR / f"{sub_cid}.db"
                            transcript_file = BRAIN_DIR / sub_cid / ".system_generated" / "logs" / "transcript.jsonl"
                            has_tx = transcript_file.is_file() and transcript_file.stat().st_size > 0
                            if sub_cid not in protected_cids and (sub_cid in ghost_cids or (not conv_db.exists() and not has_tx)):
                                pruned = True
                                if sub_cid not in ghost_cids:
                                    ghost_cids.append(sub_cid)
                                continue
                        new_data.extend(_encode_varint(tag))
                        new_data.extend(_encode_varint(length))
                        new_data.extend(rec_content)
                    elif wire == 0:
                        val = _rv(s)
                        if val is None:
                            break
                        new_data.extend(_encode_varint(tag))
                        new_data.extend(_encode_varint(val))
                    elif wire == 1:
                        fixed64 = s.read(8)
                        if len(fixed64) < 8:
                            break
                        new_data.extend(_encode_varint(tag))
                        new_data.extend(fixed64)
                    elif wire == 5:
                        fixed32 = s.read(4)
                        if len(fixed32) < 4:
                            break
                        new_data.extend(_encode_varint(tag))
                        new_data.extend(fixed32)
                    else:
                        break
                if pruned:
                    tmp_pb = pb_path.with_suffix(pb_path.suffix + ".tmp")
                    tmp_pb.write_bytes(bytes(new_data))
                    os.replace(tmp_pb, pb_path)
                    logger.info("Purged ghost sessions from %s, new size: %d", filename, len(new_data))
            except Exception as exc:
                logger.warning("Error pruning ghost sessions from %s: %s", filename, exc)

        if ghost_cids:
            logger.info("Purged %d ghost sessions: %s", len(ghost_cids), ghost_cids)
        return ghost_cids

    def _init_sqlite_wal(self) -> None:
        if SUMMARIES_DB.exists():
            try:
                conn = sqlite3.connect(str(SUMMARIES_DB), timeout=15.0)
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA busy_timeout=10000;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.close()
                logger.info("Initialized SQLite WAL mode on conversation_summaries.db")
            except Exception as exc:
                logger.warning("Could not set SQLite WAL mode on conversation_summaries.db: %s", exc)

    def _resolve_session_title(self, row: sqlite3.Row) -> str:
        cid = row["conversation_id"]

        # 1. Native CLI annotation title (written by agy CLI when a title is assigned)
        pbtxt_path = ANNOTATIONS_DIR / f"{cid}.pbtxt"
        if pbtxt_path.exists():
            try:
                content = pbtxt_path.read_text(encoding="utf-8", errors="replace")
                m = re.search(r'title:\s*"(.*?)"', content)
                if m and m.group(1).strip():
                    return m.group(1).strip()
            except Exception:
                pass

        # 2. SQLite conversation_summaries.db title column
        title = (row["title"] or "").strip()
        if title:
            return title

        # 3. SQLite preview column (standard CLI stores initial prompt or topic in preview)
        preview = (row["preview"] or "").strip()
        if preview:
            first_line = preview.split("\n")[0].strip()
            first_line = re.sub(r"<[^>]+>", "", first_line).strip()
            if first_line:
                return first_line[:65] if len(first_line) > 65 else first_line

        # 4. Fallback: inspect transcript.jsonl for first user prompt
        t_jsonl = BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if t_jsonl.exists():
            try:
                with t_jsonl.open("r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if not line.strip():
                            continue
                        ev = json.loads(line)
                        if ev.get("type") in ("USER_INPUT", "USER") or ev.get("role") == "user":
                            raw_txt = self._clean_user_prompt(self._extract_text(ev)).strip()
                            if raw_txt:
                                first_l = raw_txt.split("\n")[0].strip()
                                if first_l:
                                    return first_l[:65] if len(first_l) > 65 else first_l
            except Exception:
                pass

        # 5. Last resort identifier
        return f"Session {cid[:8]}"

    def list_conversations(
        self,
        search_query: str = "",
        limit: int = 100,
        active_cids: Optional[set[str]] = None,
    ) -> list[dict[str, Any]]:
        if not SUMMARIES_DB.exists():
            return []

        uri = f"file:{SUMMARIES_DB}?mode=ro"
        results: list[dict[str, Any]] = []

        try:
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cols = {r[1] for r in cursor.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
            has_ntl = "non_top_level" in cols
            ntl_expr = "non_top_level" if has_ntl else "0 AS non_top_level"
            where_parts: list[str] = []
            sql_params: list[Any] = []
            if has_ntl:
                where_parts.append("COALESCE(non_top_level, 0) = 0")
            if search_query.strip():
                q = f"%{search_query.strip()}%"
                where_parts.append("(title LIKE ? OR preview LIKE ? OR conversation_id LIKE ?)")
                sql_params.extend([q, q, q])
            where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
            sql_params.append(limit)
            cursor.execute(
                f"""
                SELECT conversation_id, title, preview, step_count,
                       last_modified_time, workspace_uris, status,
                       project_id, agent_name, group_id, {ntl_expr}
                FROM conversation_summaries
                {where_sql}
                ORDER BY datetime(last_modified_time) DESC
                LIMIT ?
                """,
                tuple(sql_params),
            )

            app_settings = load_app_settings()
            session_workspaces = app_settings.get("session_workspaces", {})
            protected_cids = _get_protected_org_cids(app_settings)
            active_set = active_cids or set()

            ghost_cids: list[str] = []
            for row in cursor.fetchall():
                cid = row["conversation_id"]
                non_top_level = int(row["non_top_level"] or 0)
                if non_top_level == 1:
                    # Subagents/workers live in the subagent strip, never sidebar or ghost sweeps
                    continue
                is_ghost, _reason = _is_ghost_or_empty_stub(
                    cid,
                    step_count=row["step_count"] or 0,
                    title=row["title"] or "",
                    preview=row["preview"] or "",
                    last_modified_time=row["last_modified_time"] or "",
                    non_top_level=non_top_level,
                    active_cids=active_set,
                    protected_cids=protected_cids,
                    min_age_sec=600.0,
                )
                if is_ghost:
                    ghost_cids.append(cid)
                    continue

                effective_title = self._resolve_session_title(row)
                last_mod = row["last_modified_time"] or ""
                if _is_zero_or_invalid_timestamp(last_mod):
                    last_mod = _fallback_mtime_iso(cid)

                workspaces: list[str] = []
                if cid in session_workspaces and Path(session_workspaces[cid]).is_dir():
                    workspaces = [session_workspaces[cid]]
                else:
                    raw_ws = row["workspace_uris"]
                    if raw_ws:
                        try:
                            parsed = json.loads(raw_ws)
                            if isinstance(parsed, list):
                                workspaces = [str(w).replace("file://", "") for w in parsed]
                        except Exception:
                            workspaces = [str(raw_ws)]

                results.append(
                    {
                        "conversation_id": cid,
                        "title": effective_title,
                        "preview": row["preview"] or "",
                        "step_count": row["step_count"] or 0,
                        "last_modified_time": last_mod,
                        "workspaces": workspaces,
                        "status": row["status"] or "CASCADE_RUN_STATUS_IDLE",
                        "project_id": row["project_id"] or "",
                        "agent_name": row["agent_name"] or "antigravity",
                    }
                )
            conn.close()

            if ghost_cids:
                try:
                    conn_rw = sqlite3.connect(SUMMARIES_DB, timeout=2.0)
                    with conn_rw:
                        for g_cid in ghost_cids:
                            conn_rw.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (g_cid,))
                            try:
                                conn_rw.execute("DELETE FROM conversations_fts WHERE conversation_id = ?", (g_cid,))
                            except sqlite3.OperationalError:
                                pass
                    conn_rw.close()
                    for g_cid in ghost_cids:
                        _remove_ghost_disk_files(g_cid)
                    _prune_cids_from_proto_stores(ghost_cids)
                except Exception:
                    pass

        except Exception as exc:
            logger.warning("SQLite read warning on conversation_summaries.db: %s", exc)

        # Merge transient summaries (e.g. freshly ACP-forked chats awaiting lazy DB row)
        if self._transient_summaries:
            persisted_ids = {r["conversation_id"] for r in results}
            q_low = search_query.strip().lower()
            transient_add: list[dict[str, Any]] = []
            for t_cid in list(self._transient_summaries.keys()):
                if t_cid in persisted_ids:
                    self._transient_summaries.pop(t_cid, None)
                    continue
                entry = self._transient_summaries[t_cid]
                if q_low and q_low not in entry["title"].lower() and q_low not in entry["preview"].lower() and q_low not in t_cid.lower():
                    continue
                transient_add.append(dict(entry))
            if transient_add:
                results = transient_add + results
                results.sort(key=lambda r: str(r.get("last_modified_time") or ""), reverse=True)
                if limit and len(results) > limit:
                    results = results[:limit]

        return results

    def get_conversation_meta(self, conversation_id: str) -> dict[str, Any]:
        sessions = self.list_conversations(search_query=conversation_id, limit=5)
        for s in sessions:
            if s["conversation_id"] == conversation_id:
                return s
        if conversation_id in self._transient_summaries:
            return dict(self._transient_summaries[conversation_id])
        pbtxt_path = ANNOTATIONS_DIR / f"{conversation_id}.pbtxt"
        annot_title = ""
        if pbtxt_path.exists():
            try:
                m = re.search(r'title:\s*"(.*?)"', pbtxt_path.read_text(encoding="utf-8"))
                if m:
                    annot_title = m.group(1).strip()
            except Exception:
                pass
        ws: list[str] = []
        app_settings = load_app_settings()
        if sw := app_settings.get("session_workspaces", {}).get(conversation_id):
            if Path(sw).is_dir():
                ws = [sw]
        return {
            "conversation_id": conversation_id,
            "title": annot_title or f"Session {conversation_id[:8]}",
            "preview": "",
            "step_count": 0,
            "last_modified_time": "",
            "workspaces": ws,
            "status": "CASCADE_RUN_STATUS_IDLE",
        }

    def rename_conversation(self, conversation_id: str, new_title: str) -> bool:
        cid = conversation_id.strip()
        clean_title = new_title.strip()
        if not cid or not clean_title:
            return False

        # 1. Update annotations/<cid>.pbtxt (native CLI title definition read by agy CLI)
        try:
            ANNOTATIONS_DIR.mkdir(parents=True, exist_ok=True)
            pbtxt_path = ANNOTATIONS_DIR / f"{cid}.pbtxt"
            escaped_title = clean_title.replace('"', '\\"')
            pbtxt_path.write_text(f'title:"{escaped_title}"\n', encoding="utf-8")
        except Exception as exc:
            logger.warning("Failed updating annotations pbtxt for %s: %s", cid, exc)

        # 2. Update conversation_summaries.db (SQLite summary table)
        if SUMMARIES_DB.exists():
            try:
                conn = sqlite3.connect(SUMMARIES_DB, timeout=5.0)
                with conn:
                    conn.execute(
                        "UPDATE conversation_summaries SET title = ? WHERE conversation_id = ?",
                        (clean_title, cid),
                    )
                try:
                    conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                except Exception:
                    pass
                conn.close()
            except Exception as exc:
                logger.warning("Failed updating title in conversation_summaries.db: %s", exc)

        # 3. Update cache/conversation_metadata.json if present
        if CONV_METADATA_JSON.exists():
            try:
                meta_dict = json.loads(CONV_METADATA_JSON.read_text(encoding="utf-8"))
                if isinstance(meta_dict, dict):
                    convs = meta_dict.get("conversations", meta_dict)
                    if cid in convs and isinstance(convs[cid], dict) and "summary" in convs[cid]:
                        convs[cid]["summary"]["Title"] = clean_title
                        CONV_METADATA_JSON.write_text(
                            json.dumps(meta_dict, indent=2, ensure_ascii=False), encoding="utf-8"
                        )
            except Exception as exc:
                logger.warning("Failed updating conversation_metadata.json for %s: %s", cid, exc)

        if cid in self._transient_summaries:
            self._transient_summaries[cid]["title"] = clean_title

        logger.info("Renamed conversation %s to '%s'", cid, clean_title)
        return True

    def update_conversation_workspace(self, conversation_id: str, workspace_path: str) -> bool:
        cid = conversation_id.strip()
        clean_path = str(Path(workspace_path).resolve())
        if not cid or not clean_path:
            return False

        ws_uri = f"file://{clean_path}"

        # v1.10.0 Spec 02: Protobuf blob mutation retired on agy >= 1.6.6;
        # session/resume & session/new accept explicit `cwd` natively.
        # 1. Update conversation_summaries.db workspace_uris column for display parity
        if SUMMARIES_DB.exists():
            try:
                conn = sqlite3.connect(SUMMARIES_DB, timeout=5.0)
                with conn:
                    conn.execute(
                        "UPDATE conversation_summaries SET workspace_uris = ? WHERE conversation_id = ?",
                        (json.dumps([ws_uri]), cid),
                    )
                conn.close()
                logger.info("Updated conversation_summaries.db workspace for %s to '%s'", cid, clean_path)
            except Exception as exc:
                logger.warning("Failed updating workspace in conversation_summaries.db: %s", exc)

        # 2. Update cache/conversation_metadata.json if present
        if CONV_METADATA_JSON.exists():
            try:
                meta_dict = json.loads(CONV_METADATA_JSON.read_text(encoding="utf-8"))
                if isinstance(meta_dict, dict):
                    convs = meta_dict.get("conversations", meta_dict)
                    if cid in convs and isinstance(convs[cid], dict):
                        if "summary" in convs[cid] and isinstance(convs[cid]["summary"], dict):
                            convs[cid]["summary"]["WorkspaceURIs"] = [ws_uri]
                        CONV_METADATA_JSON.write_text(
                            json.dumps(meta_dict, indent=2, ensure_ascii=False), encoding="utf-8"
                        )
            except Exception as exc:
                logger.warning("Failed updating conversation_metadata.json for %s: %s", cid, exc)

        # 3. Update cache/last_conversations.json
        last_conv_file = CACHE_DIR / "last_conversations.json"
        if last_conv_file.exists():
            try:
                last_convs = json.loads(last_conv_file.read_text(encoding="utf-8"))
                if isinstance(last_convs, dict):
                    last_convs[clean_path] = cid
                    last_conv_file.write_text(json.dumps(last_convs, indent=2), encoding="utf-8")
            except Exception:
                pass

        # 4. Update transient summary if present
        if cid in self._transient_summaries:
            self._transient_summaries[cid]["workspaces"] = [clean_path]

        # 5. Persist mapping in app_settings.json atomically
        try:
            def _mut_ws(cur: dict[str, Any]) -> None:
                sw = dict(cur.get("session_workspaces") or {})
                sw[cid] = clean_path
                cur["session_workspaces"] = sw
            update_app_settings(_mut_ws)
        except Exception:
            pass

        return True

    def _prune_conversation_from_proto_stores(self, cid: str) -> None:
        """Prunes conversation record from protobuf summaries stores (jetbox_summaries_proto.pb, agyhub_summaries_proto.pb)."""
        _prune_cids_from_proto_stores([cid])

    def delete_conversation(self, conversation_id: str) -> bool:
        cid = conversation_id.strip()
        if not cid:
            return False
        try:
            # 1. Remove from SQLite conversation_summaries.db and truncate WAL journal
            if SUMMARIES_DB.exists():
                try:
                    conn = sqlite3.connect(SUMMARIES_DB, timeout=5.0)
                    with conn:
                        conn.execute(
                            "DELETE FROM conversation_summaries WHERE conversation_id = ?",
                            (cid,),
                        )
                        conn.execute(
                            "DELETE FROM conversations_fts WHERE conversation_id = ?",
                            (cid,),
                        )
                    try:
                        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                    except Exception:
                        pass
                    conn.close()
                except Exception as exc:
                    logger.warning("Failed deleting %s from conversation_summaries.db: %s", cid, exc)

            # 2. Prune from protobuf summaries store so agy reconciliation won't resurrect it
            self._prune_conversation_from_proto_stores(cid)

            # 3. Remove conversation sqlite db
            conv_db = CONVERSATIONS_DIR / f"{cid}.db"
            for ext in ("", "-wal", "-shm"):
                p = Path(f"{conv_db}{ext}")
                if p.exists():
                    try:
                        p.unlink()
                    except Exception:
                        pass

            # 4. Remove brain directory (logs, transcripts, scratch)
            brain_path = BRAIN_DIR / cid
            if brain_path.exists() and brain_path.is_dir():
                shutil.rmtree(brain_path, ignore_errors=True)

            # 5. Remove annotations pbtxt
            pbtxt_path = ANNOTATIONS_DIR / f"{cid}.pbtxt"
            if pbtxt_path.exists():
                try:
                    pbtxt_path.unlink()
                except Exception:
                    pass

            # 6. Remove presence lock if exists
            lock_path = GEMINI_DIR / "presence" / f"{cid}.lock"
            if lock_path.exists():
                try:
                    lock_path.unlink()
                except Exception:
                    pass

            # 7. Remove from metadata cache if exists
            if CONV_METADATA_JSON.exists():
                try:
                    meta_dict = json.loads(CONV_METADATA_JSON.read_text(encoding="utf-8"))
                    if isinstance(meta_dict, dict):
                        convs = meta_dict.get("conversations", meta_dict)
                        if cid in convs:
                            del convs[cid]
                            CONV_METADATA_JSON.write_text(
                                json.dumps(meta_dict, indent=2, ensure_ascii=False), encoding="utf-8"
                            )
                except Exception:
                    pass

            # 8. Remove from cache/last_conversations.json
            last_conv_file = CACHE_DIR / "last_conversations.json"
            if last_conv_file.exists():
                try:
                    last_convs = json.loads(last_conv_file.read_text(encoding="utf-8"))
                    if isinstance(last_convs, dict):
                        filtered = {k: v for k, v in last_convs.items() if v != cid}
                        if len(filtered) != len(last_convs):
                            last_conv_file.write_text(json.dumps(filtered, indent=2), encoding="utf-8")
                except Exception:
                    pass

            # 9. Remove from app_settings.json (session_workspaces, session_configs) atomically
            try:
                def _mut_del_ws(cur: dict[str, Any]) -> None:
                    sw = dict(cur.get("session_workspaces") or {})
                    if cid in sw:
                        sw.pop(cid, None)
                        cur["session_workspaces"] = sw
                    sc = dict(cur.get("session_configs") or {})
                    if cid in sc:
                        sc.pop(cid, None)
                        cur["session_configs"] = sc
                update_app_settings(_mut_del_ws)
            except Exception:
                pass

            # 10. Prune from history.jsonl
            history_file = GEMINI_DIR / "history.jsonl"
            if history_file.exists():
                try:
                    lines = history_file.read_text(encoding="utf-8", errors="replace").splitlines()
                    new_lines = [l for l in lines if f'"{cid}"' not in l]
                    if len(new_lines) != len(lines):
                        history_file.write_text("\n".join(new_lines) + ("\n" if new_lines else ""), encoding="utf-8")
                except Exception:
                    pass

            self.discard_transient_summary(cid)
            logger.info("Deleted conversation %s permanently from all stores", cid)
            return True
        except Exception as exc:
            logger.exception("Failed to delete conversation %s: %s", cid, exc)
            return False

    def branch_conversation(
        self, orig_cid: str, branch_name: Optional[str] = None
    ) -> dict[str, Any]:
        cid = orig_cid.strip()
        new_cid = str(uuid.uuid4())

        if not SUMMARIES_DB.exists():
            raise FileNotFoundError("conversation_summaries.db not found")

        src_db = CONVERSATIONS_DIR / f"{cid}.db"
        src_brain = BRAIN_DIR / cid
        src_annot = ANNOTATIONS_DIR / f"{cid}.pbtxt"

        # Pre-condition validation: fail fast if source files do not exist (ARGON-18-04)
        if not src_db.exists():
            raise FileNotFoundError(f"Cannot branch conversation {cid}: database {src_db.name} not found")
        if not src_brain.exists() or not src_brain.is_dir():
            raise FileNotFoundError(f"Cannot branch conversation {cid}: transcript directory {src_brain.name} not found")

        dst_db = CONVERSATIONS_DIR / f"{new_cid}.db"
        dst_brain = BRAIN_DIR / new_cid
        dst_annot = ANNOTATIONS_DIR / f"{new_cid}.pbtxt"

        conn = sqlite3.connect(SUMMARIES_DB, timeout=5.0)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM conversation_summaries WHERE conversation_id = ?", (cid,)
        )
        orig_row = cursor.fetchone()
        row_dict = dict(orig_row) if orig_row else {}

        if not branch_name:
            base_title = self.get_conversation_meta(cid).get("title") or row_dict.get("title") or "Conversation"
            branch_name = f"[Branch] {base_title}"

        # 1. Clone conversation SQLite database using online backup with atomic rollback
        try:
            src_conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=5.0)
            dst_conn = sqlite3.connect(dst_db, timeout=5.0)
            src_conn.backup(dst_conn)
            try:
                dst_conn.execute(
                    "UPDATE trajectory_meta SET trajectory_id = ?, cascade_id = ?",
                    (new_cid, new_cid),
                )
                dst_conn.commit()
            except Exception:
                pass
            dst_conn.close()
            src_conn.close()
        except Exception as exc:
            if dst_db.exists():
                dst_db.unlink()
            raise RuntimeError(f"Failed to clone conversation database for branch: {exc}") from exc

        # 2. Clone brain directory (logs, transcripts, scratch) - excluding ephemeral tasks and messages
        try:
            shutil.copytree(
                src_brain,
                dst_brain,
                symlinks=True,
                ignore_dangling_symlinks=True,
                ignore=shutil.ignore_patterns("tasks", "messages"),
            )
            # Ensure clean, empty task and message directories for the new branch (ARGON-V19-BRANCH)
            (dst_brain / ".system_generated" / "tasks").mkdir(parents=True, exist_ok=True)
            (dst_brain / ".system_generated" / "messages").mkdir(parents=True, exist_ok=True)
            for f in (dst_brain / ".system_generated" / "tasks").glob("*"):
                try:
                    f.unlink()
                except Exception:
                    pass
            for f in (dst_brain / ".system_generated" / "messages").glob("*"):
                try:
                    f.unlink()
                except Exception:
                    pass
        except Exception as exc:
            if dst_db.exists():
                dst_db.unlink()
            if dst_brain.exists():
                shutil.rmtree(dst_brain, ignore_errors=True)
            raise RuntimeError(f"Failed to clone brain directory for branch: {exc}") from exc

        # 3. Clone annotations metadata
        if src_annot.exists():
            try:
                shutil.copy2(src_annot, dst_annot)
            except Exception as exc:
                logger.debug("Could not copy annotations for branch: %s", exc)

        # 4. Insert record into conversation_summaries
        try:
            with conn:
                cursor.execute(
                    """
                    INSERT INTO conversation_summaries (
                        conversation_id, title, preview, step_count, last_modified_time,
                        workspace_uris, status, source, project_id, agent_name,
                        parent_conversation_id, nesting_depth, last_user_input_time,
                        last_user_input_step_index, app_data_dir, group_id
                    ) VALUES (?, ?, ?, ?, datetime('now'), ?, ?, ?, ?, ?, ?, ?, datetime('now'), ?, ?, ?)
                    """,
                    (
                        new_cid,
                        branch_name,
                        row_dict.get("preview", ""),
                        row_dict.get("step_count", 0),
                        row_dict.get("workspace_uris", str(HOME_DIR)),
                        row_dict.get("status", "CASCADE_RUN_STATUS_IDLE"),
                        row_dict.get("source", ""),
                        row_dict.get("project_id", ""),
                        row_dict.get("agent_name", "antigravity"),
                        cid,
                        (row_dict.get("nesting_depth") or 0) + 1,
                        row_dict.get("last_user_input_step_index", -1),
                        row_dict.get("app_data_dir", ""),
                        row_dict.get("group_id", ""),
                    ),
                )
        except Exception as exc:
            if dst_db.exists():
                dst_db.unlink()
            if dst_brain.exists():
                shutil.rmtree(dst_brain, ignore_errors=True)
            if dst_annot.exists():
                dst_annot.unlink()
            raise RuntimeError(f"Failed to record branched conversation: {exc}") from exc
        finally:
            conn.close()

        logger.info("Branched conversation %s -> %s ('%s')", cid, new_cid, branch_name)
        return {"conversation_id": new_cid, "title": branch_name}

    def rewind_conversation(
        self, conversation_id: str, step_index: Optional[int], prompt_text: str = ""
    ) -> str:
        cid = conversation_id.strip()
        target_step = step_index
        target_prompt = prompt_text

        brain_path = BRAIN_DIR / cid
        t_jsonl = brain_path / ".system_generated" / "logs" / "transcript.jsonl"
        t_full = brain_path / ".system_generated" / "logs" / "transcript_full.jsonl"

        # If step_index wasn't explicitly provided, find it from transcript by prompt_text
        clean_search = self._clean_user_prompt(prompt_text).strip()
        if target_step is None and clean_search:
            if t_jsonl.exists():
                try:
                    raw_lines = t_jsonl.read_text(encoding="utf-8", errors="replace").splitlines()
                    # 1. Reverse search for exact match
                    for line in reversed(raw_lines):
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                            if ev.get("type") == "USER_INPUT":
                                c_text = self._clean_user_prompt(self._extract_text(ev)).strip()
                                if c_text == clean_search:
                                    target_step = ev.get("step_index")
                                    target_prompt = c_text
                                    break
                        except Exception:
                            pass
                    # 2. Reverse search for substring match if exact not found
                    if target_step is None:
                        for line in reversed(raw_lines):
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                ev = json.loads(line)
                                if ev.get("type") == "USER_INPUT":
                                    c_text = self._clean_user_prompt(self._extract_text(ev)).strip()
                                    if clean_search in c_text or c_text in clean_search:
                                        target_step = ev.get("step_index")
                                        target_prompt = c_text
                                        break
                            except Exception:
                                pass
                except Exception as exc:
                    logger.warning("Error searching transcript for rewind: %s", exc)

            # Fallback to SQLite DB if not found in transcript.jsonl
            if target_step is None:
                conv_db = CONVERSATIONS_DIR / f"{cid}.db"
                if conv_db.exists():
                    try:
                        conn = sqlite3.connect(conv_db, timeout=5.0)
                        c = conn.cursor()
                        col_names = [col[1] for col in c.execute("PRAGMA table_info(steps)").fetchall()]
                        payload_col = "step_payload" if "step_payload" in col_names else ("payload" if "payload" in col_names else None)
                        if payload_col:
                            c.execute(f"SELECT idx, {payload_col} FROM steps ORDER BY idx DESC")
                            search_bytes = clean_search.encode("utf-8", errors="replace")
                            for s_idx, payload in c.fetchall():
                                if isinstance(payload, bytes):
                                    if search_bytes in payload:
                                        target_step = s_idx
                                        target_prompt = clean_search
                                        break
                                elif isinstance(payload, str) and payload.strip().startswith("{"):
                                    try:
                                        obj = json.loads(payload)
                                        if obj.get("type") == "USER_INPUT" or "USER" in str(obj.get("role", "")).upper():
                                            c_text = self._clean_user_prompt(self._extract_text(obj)).strip()
                                            if c_text == clean_search or clean_search in c_text or c_text in clean_search:
                                                target_step = s_idx
                                                target_prompt = c_text
                                                break
                                    except Exception:
                                        pass
                        conn.close()
                    except Exception as exc:
                        logger.warning("Error searching SQLite db for rewind: %s", exc)

            # If clean_search was provided but not found anywhere (e.g. prompt was aborted
            # before agy engine persisted it), the persistent transcript is already clean.
            # Preceding prompts MUST NOT be truncated! Return the requested prompt to editor.
            if target_step is None:
                target_prompt = clean_search

        # Only if NEITHER step_index nor prompt_text was provided (bare rewind),
        # rewind to the last recorded USER_INPUT in transcript
        elif target_step is None and not clean_search and t_jsonl.exists():
            try:
                raw_lines = t_jsonl.read_text(encoding="utf-8", errors="replace").splitlines()
                for line in reversed(raw_lines):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                        if ev.get("type") == "USER_INPUT":
                            target_step = ev.get("step_index")
                            target_prompt = self._clean_user_prompt(self._extract_text(ev)).strip()
                            break
                    except Exception:
                        pass
            except Exception as exc:
                logger.warning("Error reading transcript for bare rewind: %s", exc)

        if target_step is not None:
            # 1. Truncate JSONL files
            for path in (t_jsonl, t_full):
                if path.exists():
                    kept_lines = []
                    with path.open("r", encoding="utf-8", errors="replace") as f:
                        for line in f:
                            if not line.strip():
                                continue
                            try:
                                ev = json.loads(line)
                                s_idx = ev.get("step_index")
                                if s_idx is not None and s_idx >= target_step:
                                    if not target_prompt and ev.get("type") == "USER_INPUT":
                                        target_prompt = self._clean_user_prompt(self._extract_text(ev)).strip()
                                    continue
                                kept_lines.append(line)
                            except Exception:
                                kept_lines.append(line)
                    path.write_text("".join(kept_lines), encoding="utf-8")

            # 2. Truncate chunked transcript logs (chunks/transcript & chunks/transcript_full)
            chunks_base = brain_path / ".system_generated" / "logs" / "chunks"
            if chunks_base.exists():
                for sub in ("transcript", "transcript_full"):
                    sub_dir = chunks_base / sub
                    if sub_dir.exists():
                        for chunk_file in list(sub_dir.glob("*.jsonl")):
                            c_kept = []
                            try:
                                with chunk_file.open("r", encoding="utf-8", errors="replace") as cf:
                                    for line in cf:
                                        if not line.strip():
                                            continue
                                        try:
                                            ev = json.loads(line)
                                            s_idx = ev.get("step_index")
                                            if s_idx is not None and s_idx >= target_step:
                                                continue
                                            c_kept.append(line)
                                        except Exception:
                                            c_kept.append(line)
                                if c_kept:
                                    chunk_file.write_text("".join(c_kept), encoding="utf-8")
                                else:
                                    try:
                                        chunk_file.unlink()
                                    except Exception:
                                        pass
                            except Exception as exc:
                                logger.warning("Could not truncate chunk file %s: %s", chunk_file, exc)

            # 3. Truncate SQLite conversation database and purge cached generation context (ARGON-18-02)
            conv_db = CONVERSATIONS_DIR / f"{cid}.db"
            remaining_steps = 0
            if conv_db.exists():
                try:
                    conn = sqlite3.connect(conv_db, timeout=5.0)
                    with conn:
                        for tbl in ("steps", "executor_metadata", "parent_references", "battle_mode_infos"):
                            try:
                                conn.execute(f"DELETE FROM {tbl} WHERE idx >= ?", (target_step,))
                            except Exception:
                                pass
                        # Clear gen_metadata completely to purge cached LLM context buffer (idx: 0)
                        try:
                            conn.execute("DELETE FROM gen_metadata")
                        except Exception:
                            pass
                        # Flush and truncate WAL journal frames immediately
                        try:
                            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                        except Exception:
                            pass
                    c = conn.cursor()
                    try:
                        c.execute("SELECT COUNT(*) FROM steps")
                        remaining_steps = c.fetchone()[0]
                    except Exception:
                        pass
                    conn.close()
                except Exception as exc:
                    logger.warning("Could not truncate conversation db during rewind: %s", exc)

            # 4. Update conversation_summaries.db
            if SUMMARIES_DB.exists():
                try:
                    conn = sqlite3.connect(SUMMARIES_DB, timeout=5.0)
                    with conn:
                        conn.execute(
                            "UPDATE conversation_summaries SET step_count = ?, last_modified_time = datetime('now') WHERE conversation_id = ?",
                            (remaining_steps, cid),
                        )
                    conn.close()
                except Exception as exc:
                    logger.warning("Could not update summaries during rewind: %s", exc)

        clean_ret = self._clean_user_prompt(target_prompt)
        return clean_ret if clean_ret else target_prompt

    def load_transcript(self, conversation_id: str) -> list[dict[str, Any]]:
        """
        Loads the full conversation history from transcript.jsonl, with automatic
        fallback to conversations/<conversation_id>.db if transcript.jsonl is missing.
        """
        brain_path = resolve_brain_dir(conversation_id) or (BRAIN_DIR / conversation_id)
        logs_dir = brain_path / ".system_generated" / "logs"
        transcript_full_path = logs_dir / "transcript_full.jsonl"
        transcript_compact_path = logs_dir / "transcript.jsonl"
        if transcript_full_path.exists() and transcript_compact_path.exists():
            try:
                full_st = transcript_full_path.stat()
                compact_st = transcript_compact_path.stat()
                if full_st.st_mtime >= (compact_st.st_mtime - 2.0):
                    transcript_path = transcript_full_path
                    # Guard against forked chats where agy created a fresh transcript_full.jsonl
                    # containing only post-fork turns while transcript.jsonl holds full history.
                    if compact_st.st_size > full_st.st_size:
                        def _first_step_idx(p: Path) -> Optional[int]:
                            try:
                                with p.open("r", encoding="utf-8", errors="replace") as fh:
                                    for ln in fh:
                                        if ln.strip():
                                            ev = json.loads(ln)
                                            si = ev.get("step_index")
                                            return int(si) if si is not None else None
                            except Exception:
                                return None
                            return None

                        f_start = _first_step_idx(transcript_full_path)
                        c_start = _first_step_idx(transcript_compact_path)
                        if f_start is not None and c_start is not None and c_start < f_start:
                            transcript_path = transcript_compact_path
                else:
                    transcript_path = transcript_compact_path
            except Exception:
                transcript_path = transcript_full_path
        elif transcript_full_path.exists():
            transcript_path = transcript_full_path
        else:
            transcript_path = transcript_compact_path
        messages: list[dict[str, Any]] = []

        if transcript_path.exists():
            try:
                messages = self._parse_transcript_jsonl(transcript_path)
                if messages:
                    return messages
            except Exception as exc:
                logger.warning("Failed parsing transcript.jsonl for %s: %s", conversation_id, exc)

        # Fallback: inspect ~/.gemini/antigravity-cli/conversations/<id>.db
        conv_db_path = CONVERSATIONS_DIR / f"{conversation_id}.db"
        if not conv_db_path.exists() and len(conversation_id) >= 6 and CONVERSATIONS_DIR.is_dir():
            target = conversation_id.strip().lower()
            try:
                for db_f in CONVERSATIONS_DIR.glob("*.db"):
                    if db_f.stem.lower().startswith(target) or target.startswith(db_f.stem.lower()):
                        conv_db_path = db_f
                        break
            except Exception:
                pass
        if conv_db_path.exists():
            try:
                messages = self._parse_conversation_db(conv_db_path)
            except Exception as exc:
                logger.warning("Fallback DB parse failed for %s: %s", conversation_id, exc)

        return messages

    def _parse_transcript_jsonl(self, path: Path) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        current_assistant: Optional[dict[str, Any]] = None

        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line_num, raw_line in enumerate(f, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue

                etype = (
                    event.get("type")
                    or event.get("step_type")
                    or event.get("role")
                    or ""
                ).upper()

                timestamp = (
                    event.get("timestamp")
                    or event.get("created_at")
                    or event.get("time")
                    or ""
                )

                # 1. User Input Step
                if etype in ("USER_INPUT", "USER", "HUMAN") or event.get("role") == "user":
                    if current_assistant:
                        if not current_assistant.get("content"):
                            current_assistant["status"] = "INTERRUPTED"
                        messages.append(current_assistant)
                        current_assistant = None

                    text = self._extract_text(event)
                    if text:
                        text = self._clean_user_prompt(text)
                    if text:
                        messages.append(
                            {
                                "id": event.get("id") or f"u-{line_num}",
                                "role": "user",
                                "content": text,
                                "timestamp": timestamp,
                                "step_index": event.get("step_index"),
                            }
                        )
                    continue

                # Ensure an active assistant turn accumulator exists
                ev_step = event.get("step_index")
                if current_assistant is None:
                    current_assistant = {
                        "id": event.get("id") or f"a-{line_num}",
                        "role": "assistant",
                        "content": "",
                        "thoughts": "",
                        "tools": [],
                        "timestamp": timestamp,
                        "usage": event.get("usage") or {},
                        "step_index": ev_step,
                        "message_id": f"step-{ev_step}" if ev_step is not None else None,
                    }
                elif ev_step is not None and etype in ("PLANNER_RESPONSE", "ASSISTANT", "MODEL", "TEXT", "RESPONSE"):
                    current_assistant["message_id"] = f"step-{ev_step}"
                    current_assistant["step_index"] = ev_step

                # 2. Thinking / Reasoning Step
                if (
                    etype in ("THINKING", "THOUGHT", "REASONING")
                    or "thinking" in event
                    or "thought" in event
                ):
                    thought_text = (
                        event.get("thinking")
                        or event.get("thought")
                        or self._extract_text(event)
                    )
                    if isinstance(thought_text, str) and thought_text.strip():
                        if current_assistant["thoughts"]:
                            current_assistant["thoughts"] += "\n\n"
                        current_assistant["thoughts"] += thought_text.strip()
                    if etype in ("THINKING", "THOUGHT", "REASONING"):
                        continue

                # 3. Tool Calls Step
                if (
                    etype in ("TOOL_CALL", "TOOL_CALLS", "TOOL_USE", "TOOL_RESULT")
                    or "tool_calls" in event
                    or "tool_use" in event
                ):
                    raw_tools = (
                        event.get("tool_calls")
                        or event.get("tool_use")
                        or ([event] if etype in ("TOOL_CALL", "TOOL_USE") else [])
                    )
                    if isinstance(raw_tools, dict):
                        raw_tools = [raw_tools]
                    if isinstance(raw_tools, list):
                        for t in raw_tools:
                            if not isinstance(t, dict):
                                continue
                            t_name = (
                                t.get("name")
                                or t.get("tool_name")
                                or (t.get("function") or {}).get("name")
                                or "tool"
                            )
                            t_args = (
                                t.get("args")
                                or t.get("arguments")
                                or t.get("input")
                                or (t.get("function") or {}).get("arguments")
                                or {}
                            )
                            t_output = (
                                t.get("output")
                                or t.get("result")
                                or event.get("output")
                                or ""
                            )
                            current_assistant["tools"].append(
                                {
                                    "tool_id": t.get("id") or f"tool-{line_num}",
                                    "name": t_name,
                                    "args": t_args,
                                    "status": "completed",
                                    "output": str(t_output)[:4000] if t_output else "",
                                }
                            )
                    if etype in ("TOOL_CALL", "TOOL_CALLS", "TOOL_USE", "TOOL_RESULT"):
                        continue

                # 4. Planner / Assistant Response Step
                if etype in ("PLANNER_RESPONSE", "ASSISTANT", "MODEL", "TEXT", "RESPONSE", ""):
                    text = self._extract_text(event)
                    if text:
                        if current_assistant["content"]:
                            current_assistant["content"] += "\n\n"
                        current_assistant["content"] += text
                    if "usage" in event and isinstance(event["usage"], dict):
                        current_assistant["usage"] = event["usage"]
                    elif "input_tokens" in event or "output_tokens" in event:
                        in_tok = event.get("input_tokens", 0) + event.get("cache_read_tokens", 0)
                        out_tok = event.get("output_tokens", 0)
                        think_tok = event.get("thinking_tokens", 0)
                        current_assistant["usage"] = {
                            "input_tokens": in_tok,
                            "output_tokens": out_tok,
                            "thinking_tokens": think_tok,
                        }

        if current_assistant and (
            current_assistant["content"]
            or current_assistant["thoughts"]
            or current_assistant["tools"]
        ):
            if not current_assistant.get("content"):
                current_assistant["status"] = "INTERRUPTED"
            messages.append(current_assistant)

        return messages

    def _parse_conversation_db(self, db_path: Path) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        uri = f"file:{db_path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='steps'")
        if not cursor.fetchone():
            conn.close()
            return messages

        cursor.execute("SELECT * FROM steps ORDER BY rowid ASC LIMIT 500")
        rows = cursor.fetchall()
        for idx, row in enumerate(rows):
            row_dict = dict(row)
            # Inspect any JSON blob or text columns inside the steps table
            raw_payload = (
                row_dict.get("step_data")
                or row_dict.get("data")
                or row_dict.get("payload")
                or row_dict.get("content")
                or ""
            )
            if isinstance(raw_payload, bytes):
                raw_payload = raw_payload.decode("utf-8", errors="replace")

            if isinstance(raw_payload, str) and raw_payload.strip().startswith("{"):
                try:
                    obj = json.loads(raw_payload)
                    text = self._extract_text(obj)
                    role_hint = str(
                        obj.get("type") or obj.get("role") or row_dict.get("step_type") or ""
                    ).upper()
                    role = "user" if "USER" in role_hint else "assistant"
                    if text:
                        if role == "user":
                            text = self._clean_user_prompt(text)
                        if text:
                            messages.append(
                                {
                                    "id": f"db-{idx}",
                                    "role": role,
                                    "content": text,
                                    "thoughts": obj.get("thinking") or "",
                                    "tools": [],
                                    "timestamp": str(row_dict.get("created_at") or ""),
                                    "step_index": row_dict.get("idx"),
                                }
                            )
                except Exception:
                    pass
        conn.close()
        return messages

    @staticmethod
    def _clean_user_prompt(text: str) -> str:
        if not isinstance(text, str):
            return ""
        # 1. Strip context summary blocks if present (from compacted transcripts)
        text = re.sub(r"<CONTEXT_SUMMARY>.*?</CONTEXT_SUMMARY>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()

        # 2. Extract content within <USER_REQUEST> ... </USER_REQUEST> if present
        m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, re.DOTALL | re.IGNORECASE)
        if m:
            text = m.group(1).strip()

        # 3. Strip any stray user request or system / metadata / settings tags
        text = re.sub(r"</?USER_REQUEST>", "", text, flags=re.IGNORECASE).strip()
        text = re.sub(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
        text = re.sub(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
        text = re.sub(r"<SYSTEM_MESSAGE>.*?</SYSTEM_MESSAGE>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()

        # 4. Filter automated background task completion prompts
        if re.search(r"The background task\s+['\"].*?['\"]\s+has finished", text, re.IGNORECASE):
            return ""
        if re.search(r"\[Background Tasks? (Completed|Stopped)\]", text, re.IGNORECASE):
            return ""

        return text.strip()

    @staticmethod
    def _extract_text(obj: dict[str, Any]) -> str:
        # Direct string fields
        for key in ("text", "response", "content", "user_input", "planner_response", "message"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val
            if isinstance(val, dict):
                nested = AntigravityStorageEngine._extract_text(val)
                if nested:
                    return nested
            if isinstance(val, list):
                parts: list[str] = []
                for item in val:
                    if isinstance(item, str):
                        parts.append(item)
                    elif isinstance(item, dict):
                        if item.get("type") in ("text", "output_text", None) and isinstance(
                            item.get("text"), str
                        ):
                            parts.append(item["text"])
                        elif isinstance(item.get("content"), str):
                            parts.append(item["content"])
                if parts:
                    return "\n".join(parts)
        return ""


def get_git_branch(workspace_dir: str) -> Optional[str]:
    try:
        ws = Path(workspace_dir)
        git_dir = ws / ".git"
        if git_dir.is_file():
            content = git_dir.read_text(encoding="utf-8").strip()
            if content.startswith("gitdir:"):
                target = content.split(":", 1)[1].strip()
                git_dir = (ws / target).resolve()
        if git_dir.is_dir():
            head_file = git_dir / "HEAD"
            if head_file.exists():
                head_content = head_file.read_text(encoding="utf-8").strip()
                if head_content.startswith("ref: refs/heads/"):
                    return head_content.replace("ref: refs/heads/", "").strip()
                elif len(head_content) >= 7:
                    return head_content[:7]
    except Exception:
        pass
    return None


def get_default_workspace() -> str:
    settings = load_app_settings()
    saved_ws = settings.get("default_workspace")
    if saved_ws:
        expanded = Path(os.path.expanduser(str(saved_ws))).resolve()
        if expanded.is_dir():
            return str(expanded)
    env_ws = os.environ.get("AGY_WORKSPACE")
    if env_ws:
        expanded_env = Path(os.path.expanduser(str(env_ws))).resolve()
        if expanded_env.is_dir():
            return str(expanded_env)
    docs = Path("/storage/emulated/0/Documents")
    if docs.is_dir():
        return str(docs)
    home_ws = HOME_DIR / "workspace"
    if home_ws.is_dir():
        return str(home_ws)
    return str(HOME_DIR)


# ---------------------------------------------------------------------------
# Antigravity Subprocess & Stream-JSON Orchestrator (Multi-Session v1.4.0)
# ---------------------------------------------------------------------------

def get_available_ram_mb() -> int:
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 2048

MAX_CONCURRENT_SESSIONS = int(os.environ.get("AGY_MAX_CONCURRENT_SESSIONS", "5"))
MIN_AVAILABLE_RAM_MB_FOR_PARALLEL = 500

@dataclass
class TurnSnapshot:
    turn_id: str
    model: str
    raw_markdown: str = ""
    raw_thoughts: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    start_time: float = field(default_factory=time.time)
    message_id: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "model": self.model,
            "raw_markdown": self.raw_markdown,
            "raw_thoughts": self.raw_thoughts,
            "tool_calls": self.tool_calls,
            "start_time": self.start_time,
            "message_id": self.message_id,
        }

# ---------------------------------------------------------------------------
# v1.10.0 Phase 1 Helpers (Ghost/Stub, Effort Resolution & Permission Safety)
# ---------------------------------------------------------------------------

def _is_zero_or_invalid_timestamp(ts: Any) -> bool:
    if not ts:
        return True
    s = str(ts).strip()
    if not s or s.startswith("0001-01-01") or s.startswith("0000-"):
        return True
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00").replace(" ", "T"))
        return dt.year < 2000
    except Exception:
        return True


def _fallback_mtime_iso(cid: str) -> str:
    candidates = [
        CONVERSATIONS_DIR / f"{cid}.db",
        BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript.jsonl",
        BRAIN_DIR / cid,
    ]
    for p in candidates:
        try:
            if p.exists():
                mt = p.stat().st_mtime
                dt = datetime.datetime.fromtimestamp(mt, tz=datetime.timezone.utc)
                if dt.year >= 2000:
                    return dt.strftime("%Y-%m-%d %H:%M:%S+00:00")
        except OSError:
            continue
    return ""


def _get_protected_org_cids(app_settings: Optional[dict[str, Any]] = None) -> set[str]:
    cfg = app_settings if isinstance(app_settings, dict) else load_app_settings()
    org = cfg.get("conversation_org")
    if not isinstance(org, dict):
        return set()
    protected: set[str] = set()
    for key in ("pinned", "starred"):
        items = org.get(key)
        if isinstance(items, list):
            for cid in items:
                if isinstance(cid, str) and cid:
                    protected.add(cid)
    return protected


def _prune_cids_from_proto_stores(cids: list[str]) -> None:
    """Prunes the given conversation IDs from jetbox/agyhub protobuf summary stores."""
    targets = {str(c) for c in cids if c}
    if not targets:
        return
    target_bytes = [c.encode("ascii", "ignore") for c in targets]

    def _rv(stream: io.BytesIO) -> Optional[int]:
        res, shift = 0, 0
        while True:
            b = stream.read(1)
            if not b:
                return None
            byte = b[0]
            res |= (byte & 0x7F) << shift
            if not (byte & 0x80):
                return res
            shift += 7

    def _enc(val: int) -> bytes:
        res = bytearray()
        while val > 0x7F:
            res.append((val & 0x7F) | 0x80)
            val >>= 7
        res.append(val & 0x7F)
        return bytes(res)

    for filename in ("jetbox_summaries_proto.pb", "agyhub_summaries_proto.pb"):
        pb_path = GEMINI_DIR / filename
        if not pb_path.exists():
            continue
        try:
            data = pb_path.read_bytes()
            if not any(tb and tb in data for tb in target_bytes):
                continue
            s = io.BytesIO(data)
            new_data = bytearray()
            pruned = False
            while s.tell() < len(data):
                tag = _rv(s)
                if tag is None:
                    break
                wire = tag & 0x7
                if wire == 2:
                    length = _rv(s)
                    if length is None:
                        break
                    rec_content = s.read(length)
                    sub = io.BytesIO(rec_content)
                    sub_tag = _rv(sub)
                    matched = False
                    if sub_tag is not None and (sub_tag >> 3) == 1 and (sub_tag & 0x7) == 2:
                        sub_len = _rv(sub)
                        sub_cid = sub.read(sub_len).decode("ascii", "replace") if sub_len else ""
                        if sub_cid in targets:
                            matched = True
                    if not matched and any(tb and tb in rec_content for tb in target_bytes):
                        matched = True
                    if matched:
                        pruned = True
                        continue
                    new_data.extend(_enc(tag))
                    new_data.extend(_enc(length))
                    new_data.extend(rec_content)
                elif wire == 0:
                    val = _rv(s)
                    if val is None:
                        break
                    new_data.extend(_enc(tag))
                    new_data.extend(_enc(val))
                elif wire == 1:
                    fixed64 = s.read(8)
                    if len(fixed64) < 8:
                        break
                    new_data.extend(_enc(tag))
                    new_data.extend(fixed64)
                elif wire == 5:
                    fixed32 = s.read(4)
                    if len(fixed32) < 4:
                        break
                    new_data.extend(_enc(tag))
                    new_data.extend(fixed32)
                else:
                    break
            if pruned:
                tmp_pb = pb_path.with_suffix(f"{pb_path.suffix}.tmp.{os.getpid()}.{threading.get_ident()}")
                tmp_pb.write_bytes(bytes(new_data))
                os.replace(tmp_pb, pb_path)
                logger.info("Pruned %d session(s) from %s", len(targets), filename)
        except Exception as exc:
            logger.warning("Failed pruning proto store %s: %s", filename, exc)

    for tmp_file in GEMINI_DIR.glob("*summaries_proto.pb*.tmp*"):
        try:
            tmp_file.unlink()
        except Exception:
            pass


def _remove_ghost_disk_files(cid: str) -> int:
    freed = 0
    for p_ext in (".db", ".db-wal", ".db-shm"):
        p_file = CONVERSATIONS_DIR / f"{cid}{p_ext}"
        if p_file.exists():
            freed += _remove_path_bytes(p_file)
    b_stub = BRAIN_DIR / cid
    if b_stub.is_dir():
        freed += _remove_path_bytes(b_stub)
    return freed


def _is_empty_sqlite_steps_db(db_path: Path) -> bool:
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "steps" not in tables:
            return db_path.stat().st_size == 0
        cnt = conn.execute("SELECT COUNT(*) FROM steps").fetchone()[0]
        return int(cnt or 0) == 0
    except Exception:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _is_ghost_or_empty_stub(
    cid: str,
    step_count: int = 0,
    title: str = "",
    preview: str = "",
    last_modified_time: str = "",
    non_top_level: int = 0,
    active_cids: Optional[set[str]] = None,
    protected_cids: Optional[set[str]] = None,
    min_age_sec: float = 600.0,
    min_missing_age_sec: float = 60.0,
) -> tuple[bool, str]:
    if not cid:
        return True, "empty_cid"
    if active_cids and cid in active_cids:
        return False, ""
    if protected_cids and cid in protected_cids:
        return False, ""
    if int(non_top_level or 0) == 1:
        # Subagents/workers can legitimately have zero last_user_input_time; never sweep as ghosts
        return False, ""

    conv_db = CONVERSATIONS_DIR / f"{cid}.db"
    brain_dir = BRAIN_DIR / cid
    transcript = brain_dir / ".system_generated" / "logs" / "transcript.jsonl"
    try:
        has_tx = transcript.is_file() and transcript.stat().st_size > 0
    except OSError:
        has_tx = False

    if not conv_db.exists() and not has_tx:
        if brain_dir.exists():
            try:
                if (time.time() - brain_dir.stat().st_mtime) < min_missing_age_sec:
                    return False, ""
            except OSError:
                pass
        return True, "missing_db_and_transcript"

    if (
        int(step_count or 0) == 0
        and not (title or "").strip()
        and not (preview or "").strip()
        and _is_zero_or_invalid_timestamp(last_modified_time)
        and not has_tx
    ):
        now = time.time()
        mtimes: list[float] = []
        for p in (conv_db, brain_dir):
            try:
                if p.exists():
                    mtimes.append(p.stat().st_mtime)
            except OSError:
                pass
        if mtimes and (now - max(mtimes)) >= min_age_sec:
            return True, "empty_zero_step_shell"

    return False, ""


def _normalize_base_model(model_id: Optional[str]) -> str:
    if not model_id:
        return ""
    return re.sub(r"-(low|medium|high|xhigh|max)$", "", str(model_id).strip(), flags=re.IGNORECASE)


def _is_model_available(model_id: Optional[str], discovered_models: list[dict[str, Any]]) -> bool:
    if not model_id:
        return False
    if not discovered_models:
        return True
    base_id = _normalize_base_model(model_id)
    return any(dm.get("id") == base_id for dm in discovered_models if isinstance(dm, dict))


def resolve_family_effort(
    model_id: Optional[str],
    explicit_effort: Optional[str],
    discovered_models: list[dict[str, Any]],
    use_saved_defaults: bool = True,
) -> Optional[str]:
    base_id = _normalize_base_model(model_id)
    supported: list[str] = []
    for dm in discovered_models or []:
        if dm.get("id") == base_id:
            supported = list(dm.get("supported_efforts") or [])
            break

    if explicit_effort is not None:
        ef = str(explicit_effort).strip().lower()
        if ef in VALID_EFFORTS:
            if not supported or ef in supported:
                return ef
        return None

    if not use_saved_defaults:
        return None

    saved_map = load_app_settings().get("model_efforts")
    if isinstance(saved_map, dict) and base_id in saved_map:
        saved_ef = str(saved_map[base_id] or "").strip().lower()
        if saved_ef in VALID_EFFORTS and (not supported or saved_ef in supported):
            return saved_ef
    return None


def escape_untrusted_display(text: Any, max_len: int = 4000) -> str:
    """Visibly escape tabs, CR, ANSI/control bytes, bidi/format chars, and replacement chars (agy 1.6.7 parity)."""
    if text is None:
        return ""
    raw = str(text)
    out: list[str] = []
    for ch in raw:
        code = ord(ch)
        if ch == "\n":
            out.append(ch)
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\r":
            out.append("\\r")
        elif code == 0x1B:
            out.append("\\x1b")
        elif code == 0xFFFD:
            out.append("\\ufffd")
        elif code < 0x20 or (0x7F <= code <= 0x9F):
            out.append(f"\\x{code:02x}")
        elif unicodedata.category(ch) == "Cf":
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
        if len(out) >= max_len:
            out.append("…")
            break
    return "".join(out)


def classify_permission_options(options: list[dict[str, Any]]) -> dict[str, Any]:
    """Classify ACP session/request_permission options strictly by kind (never assuming index 0 is allow)."""
    normalized: list[dict[str, str]] = []
    by_kind: dict[str, str] = {}
    valid_ids: set[str] = set()
    for opt in options or []:
        if not isinstance(opt, dict):
            continue
        opt_id = str(opt.get("optionId") or "").strip()
        if not opt_id:
            continue
        kind = str(opt.get("kind") or "").strip().lower()
        name = escape_untrusted_display(opt.get("name") or opt_id, 120)
        normalized.append({"optionId": opt_id, "name": name, "kind": kind})
        valid_ids.add(opt_id)
        if kind and kind not in by_kind:
            by_kind[kind] = opt_id
    return {"options": normalized, "by_kind": by_kind, "valid_ids": valid_ids}


def _extract_permission_diffs(tool_call: dict[str, Any]) -> list[dict[str, str]]:
    """Extract sanitized multi-edit diff previews from edit_file/replace_file_content tool requests."""
    raw = tool_call.get("rawInput") or tool_call.get("args") or {}
    if not isinstance(raw, dict):
        return []
    path = escape_untrusted_display(raw.get("Path") or raw.get("TargetFile") or raw.get("AbsolutePath") or raw.get("path") or "", 400)
    diffs: list[dict[str, str]] = []
    edits = raw.get("Edits")
    if isinstance(edits, list):
        for ed in edits[:20]:
            if isinstance(ed, dict):
                diffs.append({
                    "path": path,
                    "old_text": escape_untrusted_display(ed.get("Target", ""), 2000),
                    "new_text": escape_untrusted_display(ed.get("Replacement", ""), 2000),
                })
    elif "Target" in raw or "Replacement" in raw:
        diffs.append({
            "path": path,
            "old_text": escape_untrusted_display(raw.get("Target", ""), 2000),
            "new_text": escape_untrusted_display(raw.get("Replacement", ""), 2000),
        })
    elif "old_string" in raw or "new_string" in raw:
        diffs.append({
            "path": path,
            "old_text": escape_untrusted_display(raw.get("old_string", ""), 2000),
            "new_text": escape_untrusted_display(raw.get("new_string", ""), 2000),
        })
    return diffs


class AcpRpcError(RuntimeError):
    """Preserves JSON-RPC error code from agy acp (e.g. -32002 not loaded, -32602 invalid messageId)."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = int(code)
        self.message = str(message)


@dataclass
class SessionExecutionContext:
    conversation_id: str
    workspace: str = field(default_factory=get_default_workspace)
    pending_workspace: Optional[str] = None
    title: str = ""
    current_action: str = ""
    active_prompt: str = ""
    model: str = ""
    mode: str = "default"
    effort: Optional[str] = None
    active_proc: Optional[asyncio.subprocess.Process] = None
    current_turn_id: Optional[str] = None
    spontaneous_turn_id: Optional[str] = None
    is_background_feedback_running: bool = False
    turn_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    is_running: bool = False
    interrupted: bool = False
    waiting_input: bool = False
    pending_question: Optional[dict[str, Any]] = None
    active_snapshot: Optional[TurnSnapshot] = None
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_thinking_tokens: int = 0
    context_used_tokens: int = 0
    context_limit_tokens: int = 0
    context_used_pct: float = 0.0
    turn_count: int = 0
    created_at: float = field(default_factory=time.time)
    last_activity: float = field(default_factory=time.time)
    last_tool_summary: str = ""
    last_tool_command: str = ""
    last_tool_time: float = 0.0

# Retain SessionConfig as backwards-compatible alias
SessionConfig = SessionExecutionContext


def redact_sensitive_auth_output(text: str) -> str:
    """Redacts OAuth authorization codes and tokens from PTY diagnostic output (ARGON-V162-02)."""
    if not text:
        return ""
    # Redact Google OAuth auth codes (format: 4/0A...)
    redacted = re.sub(r"4/[a-zA-Z0-9_\-]{15,}", "4/[REDACTED_AUTH_CODE]", text)
    # Redact Google OAuth access tokens (format: ya29...)
    redacted = re.sub(r"ya29\.[a-zA-Z0-9_\-]+", "ya29.[REDACTED_ACCESS_TOKEN]", redacted)
    # Redact Google OAuth refresh tokens (format: 1//...)
    redacted = re.sub(r"1//[a-zA-Z0-9_\-]+", "1//[REDACTED_REFRESH_TOKEN]", redacted)
    # Redact URL query parameters
    redacted = re.sub(r"([?&](?:code|token|key|secret)=)[^&\s]+", r"\1[REDACTED]", redacted)
    return redacted


class AgyProcessOrchestrator:
    """
    Manages concurrent lifecycles of per-session `agy` CLI subprocesses,
    supporting parallel execution, isolated process groups (setsid/killpg),
    real-time NDJSON event demultiplexing, and per-session SIGINT/SIGKILL aborts.
    """

    def __init__(self, storage: AntigravityStorageEngine, broadcast_cb):
        self.storage = storage
        self.broadcast = broadcast_cb
        self._sessions: dict[str, SessionExecutionContext] = {}
        self._migrated_cids: dict[str, str] = {}
        self.active_view_cid: Optional[str] = None
        self.unread_sessions: set[str] = set()
        self._global_auth_lock = asyncio.Lock()
        self._new_session_lock = asyncio.Lock()
        self._initializing_ctx: Optional[SessionExecutionContext] = None
        self._streamed_turn_ids: set[str] = set()
        self.discovered_models: list[dict[str, Any]] = []

        # Load persisted defaults from app_settings.json
        settings = load_app_settings()
        self.default_model: Optional[str] = settings.get("default_model")
        self.default_mode: str = settings.get("default_mode", "default")
        saved_def_effort = settings.get("default_effort")
        self.default_effort: Optional[str] = saved_def_effort if saved_def_effort in VALID_EFFORTS else None
        self._pending_permissions: dict[str, dict[str, Any]] = {}
        self._acp_applied_effort: dict[str, Optional[str]] = {}
        self._acp_default_effort: dict[str, Optional[str]] = {}
        self._acp_default_model: Optional[str] = None
        self._needs_acp_recycle: bool = False

        # In-app Google Authentication lifecycle state
        self.is_authenticating: bool = False
        self.auth_proc: Optional[asyncio.subprocess.Process] = None
        self.auth_master: Optional[int] = None
        self.auth_turn_id: Optional[str] = None
        self.auth_cid: Optional[str] = None
        self.auth_waiter_task: Optional[asyncio.Task] = None
        self.auth_watchdog_task: Optional[asyncio.Task] = None
        self.cached_auth_url: Optional[str] = None
        self._auth_lock: asyncio.Lock = asyncio.Lock()
        self.on_auth_success_cb: Optional[Any] = None
        self._pending_auth_prompt: Optional[str] = None
        self._pending_auth_attachments: list[dict[str, Any]] = []
        self._pending_auth_cid: Optional[str] = None
        self._pending_auth_workspace: Optional[str] = None
        self._pending_auth_model: Optional[str] = None
        self._pending_auth_mode: Optional[str] = None
        self._pending_auth_effort: Any = _UNSET
        self._auth_required_detected: bool = False
        self._auth_temp_home: Optional[str] = None
        self._auth_token_target: Optional[Path] = None
        self._auth_is_reauth: bool = False
        self._secure_oauth_token()

        # Dedicated draft context for unassigned new sessions
        d_model, d_mode, d_effort = self._active_view_defaults()
        self.draft_context = SessionExecutionContext(
            conversation_id="",
            workspace=get_default_workspace(),
            model=d_model,
            mode=d_mode,
            effort=d_effort,
            title="New Conversation",
        )

        # Persistent ACP Daemon Lifecycle (v1.8.0)
        self.acp_proc: Optional[asyncio.subprocess.Process] = None
        self.acp_lock: asyncio.Lock = asyncio.Lock()
        self._acp_stdin_lock: asyncio.Lock = asyncio.Lock()
        self._acp_request_id: int = 0
        self._pending_requests: dict[int, asyncio.Future] = {}
        self._acp_sessions: dict[str, str] = {}
        self._acp_session_to_cid: dict[str, str] = {}
        self._acp_loading_sessions: set[str] = set()
        self._spontaneous_turn_watchdogs: dict[str, asyncio.Task] = {}
        self._acp_initialized: bool = False
        self._acp_supports_fork: bool = False
        self._acp_available_commands: set[str] = set()
        self._acp_agent_capabilities: dict[str, Any] = {}
        self._acp_capture_buffers: dict[str, list[str]] = {}
        self._acp_reader_task: Optional[asyncio.Task] = None
        self._acp_stderr_task: Optional[asyncio.Task] = None
        self._acp_cwd: Optional[str] = None
        self._desired_acp_cwd: Optional[str] = None

        # Background Task Telemetry (ARGON-18-03)
        self.server_start_time: float = time.time()
        self.active_background_tasks: dict[str, dict[str, Any]] = {}
        self.recently_completed_tasks: dict[str, dict[str, Any]] = {}
        self._pending_task_completions: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._pending_task_timers: dict[str, asyncio.Task] = {}
        self._bg_watcher_task: Optional[asyncio.Task] = None
        self._bg_watcher_wakeup: asyncio.Event = asyncio.Event()
        self._seen_bg_message_files: set[str] = set()
        self._seen_completed_tasks: set[str] = set()
        self._stopped_by_user_tasks: set[str] = set()

    def get_all_sessions(self, search_query: str = "", limit: int = 100) -> list[dict[str, Any]]:
        persisted = self.storage.list_conversations(
            search_query=search_query,
            limit=limit,
            active_cids=set(self._sessions.keys()),
        )
        persisted_cids = {p["conversation_id"] for p in persisted}
        active_entries = []
        for cid, ctx in self._sessions.items():
            if not cid or cid in ("default", "null", "undefined") or cid.startswith("session-"):
                continue
            if cid not in persisted_cids and (ctx.is_running or (cid == self.active_view_cid and not cid.startswith("session-"))):
                active_entries.append({
                    "conversation_id": cid,
                    "title": ctx.title or ("New Conversation" if not ctx.is_running else "Running Turn"),
                    "preview": (ctx.current_action or "Agent is working...") if ctx.is_running else "",
                    "step_count": ctx.turn_count,
                    "last_modified_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ctx.last_activity)),
                    "workspaces": [ctx.workspace],
                    "status": "RUNNING" if ctx.is_running else "ACTIVE",
                })
        return active_entries + persisted

    @property
    def config(self) -> SessionExecutionContext:
        if self.active_view_cid and self.active_view_cid in self._sessions:
            return self._sessions[self.active_view_cid]
        if self.active_view_cid:
            return self.get_or_create_context(self.active_view_cid)
        return self.draft_context

    @property
    def is_running(self) -> bool:
        return any(s.is_running for s in self._sessions.values())

    @property
    def active_proc(self) -> Optional[asyncio.subprocess.Process]:
        if self.active_view_cid and self.active_view_cid in self._sessions:
            return self._sessions[self.active_view_cid].active_proc
        for s in self._sessions.values():
            if s.active_proc:
                return s.active_proc
        return None

    def _clear_pending_auth(self) -> None:
        self._pending_auth_prompt = None
        self._pending_auth_attachments = []
        self._pending_auth_cid = None
        self._pending_auth_workspace = None
        self._pending_auth_model = None
        self._pending_auth_mode = None
        self._pending_auth_effort = _UNSET

    def reconcile_models_with_discovered(self) -> bool:
        """Clears stale/retired model defaults no longer returned by `agy models`."""
        if not self.discovered_models:
            return False
        changed = False
        if self.default_model and not _is_model_available(self.default_model, self.discovered_models):
            logger.info("Clearing retired default_model '%s' (not in discovered models)", self.default_model)
            self.default_model = None
            self.default_effort = None
            changed = True
            try:
                def _clear_def(cur: dict[str, Any]) -> None:
                    cur.pop("default_model", None)
                    cur.pop("default_effort", None)
                update_app_settings(_clear_def)
            except Exception:
                pass
        fallback = self._acp_default_model or ""
        if self.draft_context.model and not _is_model_available(self.draft_context.model, self.discovered_models):
            self.draft_context.model = fallback
            self.draft_context.effort = None
            changed = True
        active_ctx = self._sessions.get(self.active_view_cid) if self.active_view_cid else None
        if active_ctx and active_ctx.model and not _is_model_available(active_ctx.model, self.discovered_models):
            active_ctx.model = fallback
            active_ctx.effort = None
            changed = True
        return changed

    def _global_defaults(self) -> tuple[str, str, Optional[str]]:
        """Return (model, mode, effort) from valid persistent defaults or ACP server default."""
        if self.default_model:
            if self.discovered_models and not _is_model_available(self.default_model, self.discovered_models):
                self.default_model = None
                self.default_effort = None
            else:
                eff = resolve_family_effort(self.default_model, self.default_effort, self.discovered_models)
                return self.default_model, self.default_mode, eff

        settings = load_app_settings()
        saved_model = settings.get("default_model")
        saved_effort = settings.get("default_effort")
        saved_mode = settings.get("default_mode")
        if saved_mode:
            self.default_mode = saved_mode
        if saved_model:
            if self.discovered_models and not _is_model_available(saved_model, self.discovered_models):
                self.default_model = None
            else:
                self.default_model = saved_model
                self.default_effort = resolve_family_effort(saved_model, saved_effort, self.discovered_models)
                return self.default_model, self.default_mode, self.default_effort

        # Empty string defers to agy acp's live server default (never hardcode retired models)
        default_model = self._acp_default_model or ""
        eff = resolve_family_effort(default_model, self.default_effort, self.discovered_models) if default_model else None
        return default_model, self.default_mode, eff

    def _active_view_defaults(self) -> tuple[str, str, Optional[str]]:
        """Return (model, mode, effort) from the active view session, falling back to global defaults."""
        if self.active_view_cid and self.active_view_cid in self._sessions:
            v = self._sessions[self.active_view_cid]
            if v.model:
                return v.model, v.mode or self.default_mode, v.effort
        return self._global_defaults()

    def create_new_session_context(
        self,
        workspace: Optional[str] = None,
        model: Optional[str] = None,
        mode: Optional[str] = None,
        effort: Any = _UNSET,
        title: str = "New Conversation",
    ) -> SessionExecutionContext:
        candidate_ws = workspace
        if not candidate_ws and hasattr(self, "draft_context") and self.draft_context:
            candidate_ws = self.draft_context.workspace
        ws = candidate_ws if (candidate_ws and Path(candidate_ws).is_dir()) else get_default_workspace()
        default_model, default_mode, default_effort = self._global_defaults()
        use_model = model or default_model
        use_mode = mode or default_mode
        if effort is not _UNSET:
            use_effort = effort
        elif model and _normalize_base_model(model) != _normalize_base_model(default_model):
            use_effort = resolve_family_effort(use_model, None, self.discovered_models)
        else:
            use_effort = default_effort
        return SessionExecutionContext(
            conversation_id="",
            workspace=ws,
            model=use_model,
            mode=use_mode,
            effort=use_effort,
            title=title,
        )

    def get_or_create_context(
        self,
        conversation_id: Optional[str],
        workspace: Optional[str] = None,
        model: Optional[str] = None,
        mode: Optional[str] = None,
        effort: Any = _UNSET,
    ) -> SessionExecutionContext:
        cid = (conversation_id or "").strip()
        if cid in self._migrated_cids:
            cid = self._migrated_cids[cid]
        if not cid:
            if self.active_view_cid:
                cid = self.active_view_cid
            else:
                if workspace and Path(workspace).is_dir():
                    self.draft_context.workspace = str(Path(workspace).resolve())
                if model:
                    self.draft_context.model = model
                if mode:
                    self.draft_context.mode = mode
                if effort is not _UNSET:
                    self.draft_context.effort = effort
                return self.draft_context
        if cid not in self._sessions:
            ws = workspace or get_default_workspace()
            persisted = get_persisted_session_config(cid)
            default_model, default_mode, default_effort = self._global_defaults()
            init_model = model or persisted.get("model") or default_model
            init_mode = mode or persisted.get("mode") or default_mode
            if effort is not _UNSET:
                init_effort = effort
            elif "effort" in persisted:
                init_effort = persisted.get("effort")
            elif persisted.get("model"):
                init_effort = resolve_family_effort(init_model, None, self.discovered_models)
            elif model and _normalize_base_model(model) != _normalize_base_model(default_model):
                init_effort = resolve_family_effort(init_model, None, self.discovered_models)
            else:
                init_effort = resolve_family_effort(init_model, default_effort, self.discovered_models)
            self._sessions[cid] = SessionExecutionContext(
                conversation_id=cid,
                workspace=ws,
                model=init_model,
                mode=init_mode,
                effort=init_effort,
            )
        ctx = self._sessions[cid]
        if workspace and Path(workspace).is_dir():
            ctx.workspace = str(Path(workspace).resolve())
        if model:
            ctx.model = model
        if mode:
            ctx.mode = mode
        if effort is not _UNSET:
            ctx.effort = effort
        ctx.last_activity = time.time()
        return ctx

    async def ensure_acp_daemon(self) -> None:
        async with self.acp_lock:
            if self.acp_proc is not None and self.acp_proc.returncode is None and self._acp_initialized:
                return

            if self.acp_proc is not None:
                try:
                    self.acp_proc.terminate()
                except Exception:
                    pass
                self.acp_proc = None
                self._acp_initialized = False

            # Clear in-memory session mappings so fresh daemon starts clean (ARGON-18-02)
            self._acp_sessions.clear()
            self._acp_session_to_cid.clear()
            self._acp_loading_sessions.clear()

            try:
                self.storage.purge_all_ghost_sessions(active_cids=set(self._sessions.keys()))
            except Exception:
                pass

            proc_env = dict(os.environ)
            proc_env["AGY_AUTO_UPDATE"] = "1"
            proc_env["GIT_SSH_COMMAND"] = f"{USR_DIR}/bin/ssh -F {SSH_DIR}/config"
            proc_env["AGY_WEB_PORT"] = str(PORT)
            proc_env.pop("AGY_MASTER_KEY", None)
            proc_env.pop("AGY_INTERNAL_VAULT_TOKEN", None)
            proc_env.pop("AGY_AUTH_TOKEN", None)
            proc_env.pop("AGY_VAULT_PORT", None)
            active_api_keys = get_active_api_keys()
            if "OPENAI_API_KEY" in active_api_keys:
                proc_env["OPENAI_BASE_URL"] = f"http://127.0.0.1:{PORT}/proxy/openai/v1"
                proc_env["OPENAI_API_KEY"] = "agy-managed-proxy-session"
            if "ANTHROPIC_API_KEY" in active_api_keys:
                proc_env["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{PORT}/proxy/anthropic/v1"
                proc_env["ANTHROPIC_API_KEY"] = "agy-managed-proxy-session"
            if "GEMINI_API_KEY" in active_api_keys:
                proc_env["GEMINI_BASE_URL"] = f"http://127.0.0.1:{PORT}/proxy/gemini"
                proc_env["GEMINI_API_KEY"] = "agy-managed-proxy-session"
            if "TAVILY_API_KEY" in active_api_keys:
                proc_env["TAVILY_API_KEY"] = "agy-managed-proxy-session"
            if "GITHUB_TOKEN" in active_api_keys:
                proc_env["GITHUB_TOKEN"] = "agy-managed-proxy-session"
            for ak_k, ak_v in active_api_keys.items():
                if ak_k not in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "TAVILY_API_KEY", "GITHUB_TOKEN") and ak_k not in PROTECTED_ENV_NAMES:
                    proc_env[ak_k] = ak_v
            proc_env.pop("LD_PRELOAD", None)

            cmd = [str(AGY_BIN), "acp", "--dangerously-skip-permissions"]
            logger.info("Spawning persistent agy acp daemon: %s", " ".join(cmd))
            want_cwd = self._desired_acp_cwd
            def_ws = get_default_workspace()
            if want_cwd and Path(want_cwd).is_dir():
                acp_cwd = want_cwd
            else:
                acp_cwd = def_ws if (def_ws and Path(def_ws).is_dir()) else str(HOME_DIR)
            self._acp_cwd = acp_cwd
            self.acp_proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=acp_cwd,
                env=proc_env,
                limit=16 * 1024 * 1024,
                start_new_session=True,
            )

            if self._acp_reader_task and not self._acp_reader_task.done():
                self._acp_reader_task.cancel()
            if self._acp_stderr_task and not self._acp_stderr_task.done():
                self._acp_stderr_task.cancel()

            self._acp_reader_task = asyncio.create_task(self._consume_stdout_stream(self.acp_proc.stdout))
            self._acp_stderr_task = asyncio.create_task(self._consume_stderr_stream(None, ""))

            try:
                init_res = await self.acp_call(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientInfo": {"name": "AntigravityStudio", "version": APP_VERSION},
                        "capabilities": {
                            "loadSession": True,
                            "sessionCapabilities": {
                                "resume": {},
                                "close": {},
                                "load": {},
                                "list": {},
                                "fork": {},
                            },
                        },
                    },
                    timeout=15.0,
                )
                agent_caps = init_res.get("agentCapabilities") if isinstance(init_res, dict) else {}
                self._acp_agent_capabilities = agent_caps if isinstance(agent_caps, dict) else {}
                sess_caps = (self._acp_agent_capabilities.get("sessionCapabilities") or {})
                self._acp_supports_fork = isinstance(sess_caps, dict) and (sess_caps.get("fork") is not None)
                self._acp_initialized = True
                self.ensure_bg_task_watcher()
                logger.info(
                    "agy acp daemon initialized: %s (fork=%s)",
                    init_res.get("agentInfo", {}),
                    self._acp_supports_fork,
                )
            except Exception as e:
                logger.error("Failed to initialize agy acp daemon: %s", e)
                raise

    async def sync_acp_cwd(self, workspace: Optional[str], current_cid: str = "") -> bool:
        """v1.10.0 Spec 02: Zero-restart cwd switching on agy >= 1.6.6.
        Records desired cwd only before daemon startup; never kills or restarts agy acp."""
        if not workspace or not Path(workspace).is_dir():
            return False
        ws = str(Path(workspace).resolve())
        if self.acp_proc is None or self.acp_proc.returncode is not None:
            self._desired_acp_cwd = ws
        return False

    async def close_acp_session(self, cid: str) -> None:
        """Closes and evicts a specific session from the agy acp daemon (ARGON-18-02)."""
        self.cancel_pending_permissions(cid)
        acp_sid = self._acp_sessions.get(cid, cid)
        if not self.acp_proc or self.acp_proc.returncode is not None or not self._acp_initialized:
            self._acp_sessions.pop(cid, None)
            self._acp_session_to_cid.pop(acp_sid, None)
            return
        try:
            await self.acp_call("session/close", {"sessionId": acp_sid}, timeout=5.0)
        except Exception as e:
            logger.debug("session/close during eviction for %s: %s", cid, e)
        finally:
            self._acp_sessions.pop(cid, None)
            self._acp_session_to_cid.pop(acp_sid, None)
            self._acp_applied_effort.pop(acp_sid, None)
            self._acp_default_effort.pop(acp_sid, None)

    def _extract_acp_thought_level(self, session_res: Any) -> Optional[str]:
        if not isinstance(session_res, dict):
            return None
        for opt in (session_res.get("configOptions") or []):
            if isinstance(opt, dict) and (opt.get("id") == "thought_level" or opt.get("category") == "thought_level"):
                cur_val = opt.get("currentValue")
                if isinstance(cur_val, str) and cur_val.strip():
                    return cur_val.strip().lower()
                break
        return None

    def _extract_acp_model(self, session_res: Any) -> Optional[str]:
        if not isinstance(session_res, dict):
            return None
        for opt in (session_res.get("configOptions") or []):
            if isinstance(opt, dict) and (opt.get("id") == "model" or opt.get("category") == "model"):
                cur_val = opt.get("currentValue")
                if isinstance(cur_val, str) and cur_val.strip():
                    return _normalize_base_model(cur_val)
                break
        models_obj = session_res.get("models")
        if isinstance(models_obj, dict):
            cur_id = models_obj.get("currentModelId")
            if isinstance(cur_id, str) and cur_id.strip():
                return _normalize_base_model(cur_id)
        return None

    def _record_acp_session_defaults(self, acp_sid: str, session_res: Any) -> Optional[str]:
        self._record_acp_default_effort(acp_sid, session_res)
        live_model = self._extract_acp_model(session_res)
        if live_model:
            self._acp_default_model = live_model
        return live_model

    def _record_acp_default_effort(self, acp_sid: str, session_res: Any) -> None:
        if not acp_sid:
            return
        cur = self._extract_acp_thought_level(session_res)
        if cur:
            self._acp_default_effort[acp_sid] = cur

    async def recycle_acp_daemon(self) -> None:
        """Terminates and restarts the agy acp daemon to purge in-memory conversation state (ARGON-18-02)."""
        self.cancel_pending_permissions(None)
        async with self.acp_lock:
            if self.acp_proc is not None:
                try:
                    self.acp_proc.terminate()
                    await asyncio.wait_for(self.acp_proc.wait(), timeout=3.0)
                except Exception:
                    try:
                        self.acp_proc.kill()
                    except Exception:
                        pass
                self.acp_proc = None
                self._acp_initialized = False
            self._acp_sessions.clear()
            self._acp_session_to_cid.clear()
            self._acp_applied_effort.clear()
            self._acp_default_effort.clear()
            self._acp_default_model = None
            self._acp_available_commands.clear()
            self._acp_capture_buffers.clear()
            self._acp_supports_fork = False
            self._pending_requests.clear()
            if self._acp_reader_task and not self._acp_reader_task.done():
                self._acp_reader_task.cancel()
            if self._acp_stderr_task and not self._acp_stderr_task.done():
                self._acp_stderr_task.cancel()
            try:
                self.storage.purge_all_ghost_sessions(active_cids=set(self._sessions.keys()))
            except Exception:
                pass
        await self.ensure_acp_daemon()

    def ensure_bg_task_watcher(self) -> None:
        """Starts the background task completion watcher if not already running (ARGON-18-03)."""
        if self._bg_watcher_task is None or self._bg_watcher_task.done():
            self._bg_watcher_task = asyncio.create_task(self._bg_task_watcher_loop())

    def stop_background_task(self, cid: str, task_key: str) -> bool:
        """Terminates the specific processes associated with a background task (ARGON-18-04)."""
        m_id = re.search(r"task-\d+", task_key)
        canon_task_key = m_id.group(0) if m_id else task_key
        full_task_id = f"{cid}/{canon_task_key}" if cid else canon_task_key

        # Mark task as explicitly stopped by user to prevent respawn loops
        self._stopped_by_user_tasks.add(full_task_id)
        self._seen_completed_tasks.add(full_task_id)
        if not cid:
            self._stopped_by_user_tasks.add(canon_task_key)
            self._seen_completed_tasks.add(canon_task_key)

        t_info = (
            self.active_background_tasks.get(canon_task_key)
            or self.active_background_tasks.get(full_task_id)
            or self.active_background_tasks.get(task_key)
            or {}
        )
        target_pid = t_info.get("pid")
        target_cmd = (t_info.get("command") or "").strip()

        # Fallback: check transcript.jsonl if command wasn't stored in memory
        if not target_cmd and cid:
            try:
                transcript_file = BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript.jsonl"
                if transcript_file.exists():
                    with transcript_file.open("r", encoding="utf-8", errors="replace") as tf:
                        for line in tf:
                            if canon_task_key in line and "Task Description:" in line:
                                try:
                                    tdata = json.loads(line)
                                    m_desc = re.search(r"Task Description:\s*([^\n\r]+)", tdata.get("content", ""))
                                    if m_desc:
                                        target_cmd = m_desc.group(1).strip()
                                        break
                                except Exception:
                                    pass
            except Exception:
                pass

        # Build process hierarchy from /proc
        parent_to_children: dict[int, list[int]] = {}
        pid_to_cmd: dict[int, str] = {}
        for pid_entry in os.listdir("/proc"):
            if not pid_entry.isdigit():
                continue
            pid = int(pid_entry)
            try:
                with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
                _, _, rest = content.rpartition(") ")
                ppid = int(rest.split()[1])
                parent_to_children.setdefault(ppid, []).append(pid)
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmd_str = f.read().decode("utf-8", errors="replace").replace("\x00", " ").strip()
                pid_to_cmd[pid] = cmd_str
            except Exception:
                continue

        def get_all_descendants(root_pid: int) -> list[int]:
            descendants: list[int] = []
            stack = [root_pid]
            while stack:
                curr = stack.pop()
                for child in parent_to_children.get(curr, []):
                    descendants.append(child)
                    stack.append(child)
            return descendants

        pids_to_kill: set[int] = set()

        # 1. Primary path: kill the exact PID assigned to this specific task
        if target_pid and target_pid in pid_to_cmd:
            pids_to_kill.add(target_pid)
            pids_to_kill.update(get_all_descendants(target_pid))
        elif target_cmd:
            # 2. Strict command matching: match ONLY against the full command string
            clean_target = re.sub(r'[\x22\x27]', '', ' '.join(target_cmd.split())).strip().lower()
            acp_pid = self.acp_proc.pid if (self.acp_proc and self.acp_proc.pid) else None
            if acp_pid:
                for child_pid in parent_to_children.get(acp_pid, []):
                    p_cmd = pid_to_cmd.get(child_pid, "")
                    if "server.py" in p_cmd or "github_mcp" in p_cmd:
                        continue
                    clean_p = re.sub(r'[\x22\x27]', '', ' '.join(p_cmd.split())).strip().lower()
                    if clean_p == clean_target or clean_target in clean_p or clean_p in clean_target:
                        pids_to_kill.add(child_pid)
                        pids_to_kill.update(get_all_descendants(child_pid))
                        break  # Stop after first match! NEVER kill other tasks!

        killed_any = False
        for p in pids_to_kill:
            try:
                os.kill(p, signal.SIGKILL)
                killed_any = True
                logger.info("Terminated background task %s process %d (%s)", canon_task_key, p, pid_to_cmd.get(p, ""))
            except Exception as e:
                logger.debug("Failed to kill process %d: %s", p, e)

        return killed_any

    async def _bg_task_watcher_loop(self) -> None:
        """Monitors brain/<cid>/.system_generated/tasks and messages for background tasks (ARGON-18-03)."""
        completed_tasks_file = CACHE_DIR / "completed_tasks.json"
        try:
            if completed_tasks_file.exists():
                try:
                    persisted_tasks = json.loads(completed_tasks_file.read_text(encoding="utf-8"))
                    if isinstance(persisted_tasks, list):
                        # Filter out any unscoped bare task keys (e.g. "task-638") to avoid cross-conversation collision
                        self._seen_completed_tasks.update(t for t in persisted_tasks if "/" in t)
                except Exception:
                    pass

            if BRAIN_DIR.exists():
                # Mark all existing message files as seen
                for mfile in BRAIN_DIR.glob("*/.system_generated/messages/*.json"):
                    self._seen_bg_message_files.add(mfile.name)
                    cid_parent = mfile.parent.parent.parent.name
                    try:
                        content = mfile.read_text(encoding="utf-8", errors="replace")
                        for m in re.finditer(r"task-(\d+)", content):
                            t_num = f"task-{m.group(1)}"
                            self._seen_completed_tasks.add(f"{cid_parent}/{t_num}")
                    except Exception:
                        pass

                # Mark all existing historical task logs as seen so old tasks NEVER trigger notifications or turns
                for tfile in BRAIN_DIR.glob("*/.system_generated/tasks/task-*.log"):
                    cid_parent = tfile.parent.parent.parent.name
                    t_stem = tfile.stem
                    self._seen_completed_tasks.add(f"{cid_parent}/{t_stem}")

                try:
                    atomic_write_secure(str(completed_tasks_file), json.dumps(list(self._seen_completed_tasks)) + "\n", mode=0o600)
                except Exception:
                    pass
        except Exception as e:
            logger.debug("Failed initial scan of message files: %s", e)

        while True:
            try:
                has_active_work = (
                    any(c.is_running for c in self._sessions.values())
                    or bool(self.active_background_tasks)
                )
                sleep_sec = 2.5 if has_active_work else 10.0
                self._bg_watcher_wakeup.clear()
                try:
                    await asyncio.wait_for(self._bg_watcher_wakeup.wait(), timeout=sleep_sec)
                except asyncio.TimeoutError:
                    pass
                if not BRAIN_DIR.exists():
                    continue

                cids_to_check: set[str] = set(self._sessions.keys())
                if self.active_view_cid:
                    cids_to_check.add(self.active_view_cid)
                for t in self.active_background_tasks.values():
                    t_cid = t.get("conversation_id")
                    if t_cid:
                        cids_to_check.add(t_cid)

                for cid in list(cids_to_check):
                    brain_dir = resolve_brain_dir(cid) or (BRAIN_DIR / cid)
                    sg_dir = brain_dir / ".system_generated"
                    tasks_dir = sg_dir / "tasks"
                    msgs_dir = sg_dir / "messages"

                    if not tasks_dir.is_dir():
                        continue

                    try:
                        task_files = list(tasks_dir.glob("task-*.log"))
                    except Exception:
                        task_files = []

                    for task_file in task_files:
                        task_key = task_file.stem  # e.g. "task-1297"
                        full_task_id = f"{cid}/{task_key}"

                        if (
                            full_task_id in self._seen_completed_tasks
                            or full_task_id in self._stopped_by_user_tasks
                        ):
                            continue

                        is_completed = False
                        is_acp_ingested = False
                        completion_data: Optional[dict[str, Any]] = None

                        if msgs_dir.is_dir():
                            try:
                                for mfile in list(msgs_dir.glob("*.json")):
                                    if mfile.name in self._seen_bg_message_files:
                                        continue
                                    try:
                                        content_str = mfile.read_text(encoding="utf-8", errors="replace")
                                        if "stepPayload" in content_str:
                                            try:
                                                m_obj = json.loads(content_str)
                                                raw_b64 = m_obj.get("stepPayload")
                                                if raw_b64:
                                                    content_str += " " + base64.b64decode(raw_b64).decode("utf-8", errors="replace")
                                            except Exception:
                                                pass
                                        if task_key in content_str or full_task_id in content_str:
                                            self._seen_bg_message_files.add(mfile.name)
                                            is_completed = True
                                            is_acp_ingested = True
                                            try:
                                                completion_data = json.loads(content_str)
                                            except Exception:
                                                completion_data = {"content": content_str}
                                            if "stepPayload" in completion_data:
                                                completion_data["content"] = content_str
                                            break
                                    except Exception:
                                        pass
                            except Exception:
                                pass

                        is_cancelled = False

                        if not is_completed:
                            transcript_file = sg_dir / "logs" / "transcript.jsonl"
                            if transcript_file.exists():
                                try:
                                    with transcript_file.open("r", encoding="utf-8", errors="replace") as tf:
                                        for tline in tf:
                                            if task_key in tline:
                                                lower_line = tline.lower()
                                                if (
                                                    "finished with result:" in tline
                                                    or "[background task completed]" in lower_line
                                                    or "[background tasks completed]" in lower_line
                                                    or "cancelled" in lower_line
                                                    or "canceled" in lower_line
                                                    or "tool execution was canceled" in lower_line
                                                    or "task stopped" in lower_line
                                                    or 'action":"kill"' in lower_line
                                                    or 'action":"\"kill\""' in lower_line
                                                    or 'action": "kill"' in lower_line
                                                ):
                                                    is_completed = True
                                                    is_acp_ingested = True
                                                    is_cancelled = (
                                                        "cancelled" in lower_line
                                                        or "canceled" in lower_line
                                                        or "tool execution was canceled" in lower_line
                                                        or "task stopped" in lower_line
                                                        or "kill" in lower_line
                                                    )
                                                    completion_data = {
                                                        "content": tline,
                                                        "cancelled": is_cancelled,
                                                    }
                                                    break
                                except Exception:
                                    pass

                        if not is_completed and task_file.exists():
                            try:
                                if task_file.stat().st_size > 0:
                                    with task_file.open("r", encoding="utf-8", errors="replace") as lf:
                                        lf.seek(max(0, task_file.stat().st_size - 2048))
                                        tail = lf.read().lower()
                                        if "cancelled" in tail or "canceled" in tail or "terminated" in tail:
                                            is_completed = True
                                            is_cancelled = True
                                            completion_data = {"content": tail, "cancelled": True}
                            except Exception:
                                pass

                        if not is_completed:
                            if full_task_id in self._stopped_by_user_tasks:
                                is_completed = True
                                is_cancelled = True
                                completion_data = {"content": f"Task {task_key} stopped", "cancelled": True}

                        if not is_completed:
                            t_info_check = self.active_background_tasks.get(task_key) or self.active_background_tasks.get(full_task_id)
                            if t_info_check:
                                target_pid = t_info_check.get("pid")
                                task_age = time.time() - t_info_check.get("start_time", time.time())
                                is_internal_timer = t_info_check.get("is_timer_or_internal", False)
                                if target_pid and task_age > 3.0 and not os.path.exists(f"/proc/{target_pid}"):
                                    is_completed = True
                                    completion_data = {"content": f"Task {task_key} exited with code 0"}
                                elif not target_pid and is_internal_timer and task_age > 8.0:
                                    # Internal timers/schedules without a child process complete automatically after age threshold
                                    is_completed = True
                                    completion_data = {"content": f"Task {task_key} completed"}

                        if is_completed:
                            self._seen_completed_tasks.add(full_task_id)
                            try:
                                atomic_write_secure(str(completed_tasks_file), json.dumps(list(self._seen_completed_tasks)) + "\n", mode=0o600)
                            except Exception:
                                pass

                            t_info = self.active_background_tasks.pop(full_task_id, None)
                            t_info_legacy = self.active_background_tasks.pop(task_key, None)
                            t_info = t_info or t_info_legacy

                            exit_code = 0
                            duration = 0.0
                            output_snippet = ""
                            summary = ""

                            if completion_data:
                                if completion_data.get("cancelled"):
                                    is_cancelled = True
                                content = completion_data.get("content", "")
                                m_code = re.search(r"code\s+(\d+)", content)
                                if m_code:
                                    exit_code = int(m_code.group(1))
                                m_out = re.search(r"Command output:\n(.*?)(?:\nLog:|$)", content, re.DOTALL)
                                output_snippet = m_out.group(1).strip() if m_out else ""
                                summary = completion_data.get("renderDetails", {}).get("messageTitle", "").replace(" finished", "")
                                if not summary:
                                    try:
                                        args_raw = completion_data.get("sourceMetadata", {}).get("tool", {}).get("toolCall", {}).get("argumentsJson", "{}")
                                        args_obj = json.loads(args_raw)
                                        summary = args_obj.get("toolSummary") or args_obj.get("CommandLine") or ""
                                    except Exception:
                                        pass

                            if not output_snippet and task_file.exists():
                                try:
                                    with task_file.open("rb") as f_log:
                                        f_log.seek(max(0, task_file.stat().st_size - 1000))
                                        output_snippet = f_log.read().decode("utf-8", errors="replace").strip()
                                except Exception:
                                    pass

                            if t_info:
                                if not summary:
                                    summary = t_info.get("summary") or "Background Command"
                                duration = time.time() - t_info.get("start_time", time.time())
                            else:
                                if not summary:
                                    summary = "Background Command"
                                try:
                                    duration = max(0.0, time.time() - task_file.stat().st_mtime)
                                except Exception:
                                    duration = 0.0

                            ctx = self._sessions.get(cid)
                            if not ctx and cid:
                                for k, v in self._sessions.items():
                                    if cid_matches(k, cid):
                                        ctx = v
                                        break
                            is_agent_turn_running = bool(ctx and ctx.is_running)
                            spawned_turn_id = t_info.get("spawned_during_turn_id") if t_info else None
                            current_turn_id = getattr(ctx, "current_turn_id", None) if ctx else None

                            # A task is an intermediate in-turn command if the agent is currently running
                            # the SAME turn that spawned it (or if it started & finished within one poll tick during a turn).
                            is_intermediate_in_turn_task = bool(
                                is_agent_turn_running
                                and (not spawned_turn_id or spawned_turn_id == current_turn_id)
                            )

                            is_user_stopped = bool(
                                is_cancelled
                                or full_task_id in self._stopped_by_user_tasks
                                or exit_code in (137, 143)
                            )

                            await self.broadcast({
                                "type": "background_task_completed",
                                "conversation_id": cid,
                                "task_id": task_key,
                                "summary": summary,
                                "exit_code": 137 if is_user_stopped else exit_code,
                                "duration": duration,
                                "output_snippet": "Task cancelled." if is_user_stopped else output_snippet[:600],
                                "cancelled": is_user_stopped,
                                "status": "cancelled" if is_user_stopped else ("completed" if exit_code == 0 else "failed"),
                            })

                            # Record in recently_completed_tasks so reconnected WebSockets receive recent completions
                            self.recently_completed_tasks[full_task_id] = {
                                "task_id": task_key,
                                "conversation_id": cid,
                                "summary": summary or "Task",
                                "duration": duration,
                                "exit_code": exit_code,
                                "completed_at": time.time(),
                                "status": "cancelled" if is_user_stopped else ("completed" if exit_code == 0 else "failed"),
                            }
                            now_t = time.time()
                            self.recently_completed_tasks = {
                                k: v for k, v in self.recently_completed_tasks.items()
                                if (now_t - v.get("completed_at", 0)) < 120.0
                            }

                            # Only emit notification and agent turn if task completed during THIS server session
                            task_mtime = 0.0
                            try:
                                if task_file.exists():
                                    task_mtime = task_file.stat().st_mtime
                            except Exception:
                                pass

                            is_from_current_session = bool(
                                t_info is not None
                                or (task_mtime >= self.server_start_time)
                            )

                            is_user_stopped = bool(
                                is_cancelled
                                or full_task_id in self._stopped_by_user_tasks
                                or exit_code in (137, 143)
                            )

                            # Only emit notification and schedule feedback if this is NOT an intermediate in-turn task.
                            # Tasks from prior turns finishing while a new turn runs are queued for after that turn.
                            if is_from_current_session and not is_user_stopped and not is_intermediate_in_turn_task:
                                status_label = "Completed" if exit_code == 0 else f"Failed (exit code {exit_code})"
                                emit_native_notif_event({
                                    "event": "task_completed",
                                    "conversation_id": cid,
                                    "title": f"Task {status_label}: {summary}",
                                    "status": f"{status_label} ({int(duration)}s)",
                                    "preview": output_snippet[:200] if output_snippet else f"{status_label} ({int(duration)}s)",
                                    "exit_code": exit_code,
                                })

                                self._pending_task_completions[cid].append({
                                    "task_key": task_key,
                                    "summary": summary,
                                    "exit_code": exit_code,
                                    "duration": duration,
                                    "output_snippet": output_snippet[:600],
                                })
                                # agy >= 1.6.6 delivers ACP-ingested completions natively in-turn/wake-up;
                                # only schedule fallback feedback for un-ingested raw PID exits.
                                if not is_agent_turn_running and not is_acp_ingested:
                                    self._schedule_background_feedback(cid)
                        else:
                            if full_task_id not in self.active_background_tasks:
                                try:
                                    mtime = task_file.stat().st_mtime
                                    age = time.time() - mtime
                                except Exception:
                                    mtime = 0.0
                                    age = 0.0
                                if age > 7200 or mtime < self.server_start_time:
                                    self._seen_completed_tasks.add(full_task_id)
                                    continue

                                # Extract exact task command from transcript.jsonl
                                task_cmd = ""
                                try:
                                    transcript_file = brain_dir / ".system_generated" / "logs" / "transcript.jsonl"
                                    if transcript_file.exists():
                                        with transcript_file.open("r", encoding="utf-8", errors="replace") as tf:
                                            for tline in tf:
                                                if task_key in tline and "Task Description:" in tline:
                                                    try:
                                                        tdata = json.loads(tline)
                                                        m_desc = re.search(r"Task Description:\s*([^\n\r]+)", tdata.get("content", ""))
                                                        if m_desc:
                                                            task_cmd = m_desc.group(1).strip()
                                                            break
                                                    except Exception:
                                                        pass
                                except Exception:
                                    pass

                                ctx = self._sessions.get(cid)
                                if not task_cmd and ctx:
                                    task_cmd = (getattr(ctx, "last_tool_command", None) or "")

                                summary = (getattr(ctx, "last_tool_summary", None) if ctx else None) or "Background Command"
                                try:
                                    start_time = (getattr(ctx, "last_tool_time", None) if ctx else None) or task_file.stat().st_mtime
                                except Exception:
                                    start_time = time.time()

                                # Find the SINGLE matching child PID under ACP that is NOT already assigned
                                assigned_pids = {
                                    info["pid"]
                                    for info in self.active_background_tasks.values()
                                    if info.get("pid")
                                }

                                clean_task = re.sub(r'[\x22\x27]', '', ' '.join(task_cmd.split())).strip().lower() if task_cmd else ""
                                matched_pid: Optional[int] = None
                                fallback_pid: Optional[int] = None

                                if self.acp_proc and self.acp_proc.pid:
                                    try:
                                        for pid_entry in os.listdir("/proc"):
                                            if not pid_entry.isdigit():
                                                continue
                                            p_int = int(pid_entry)
                                            if p_int in assigned_pids:
                                                continue
                                            try:
                                                with open(f"/proc/{p_int}/stat", "r", encoding="utf-8", errors="replace") as sf:
                                                    stat_parts = sf.read().rpartition(") ")[2].split()
                                                if int(stat_parts[1]) != self.acp_proc.pid:
                                                    continue
                                                with open(f"/proc/{p_int}/cmdline", "rb") as cf:
                                                    raw_c = cf.read().decode("utf-8", errors="replace").replace("\x00", " ").strip()
                                                if "github_mcp" in raw_c or "server.py" in raw_c or "mcp" in raw_c.lower() or "stdio" in raw_c.lower():
                                                    continue

                                                # Avoid latching onto long-lived background daemon processes
                                                try:
                                                    proc_ctime = os.stat(f"/proc/{p_int}").st_ctime
                                                    if time.time() - proc_ctime > 30.0:
                                                        continue
                                                except Exception:
                                                    pass

                                                if fallback_pid is None:
                                                    fallback_pid = p_int

                                                clean_c = re.sub(r'[\x22\x27]', '', ' '.join(raw_c.split())).strip().lower()

                                                if clean_task and (clean_c == clean_task or clean_task in clean_c or clean_c in clean_task):
                                                    matched_pid = p_int
                                                    break
                                            except Exception:
                                                pass
                                    except Exception:
                                        pass

                                is_timer_or_internal = any(k in clean_task for k in ("timer:", "schedule", "manage_task")) or not clean_task
                                final_pid = matched_pid if matched_pid is not None else (None if is_timer_or_internal else fallback_pid)

                                t_info = {
                                    "task_id": task_key,
                                    "conversation_id": cid,
                                    "summary": summary,
                                    "command": task_cmd,
                                    "start_time": start_time,
                                    "pid": final_pid,
                                    "is_timer_or_internal": is_timer_or_internal,
                                    "spawned_during_turn_id": getattr(ctx, "current_turn_id", None) if ctx else None,
                                }
                                self.active_background_tasks[full_task_id] = t_info
                                await self.broadcast({
                                    "type": "background_task_started",
                                    "conversation_id": cid,
                                    "task_id": task_key,
                                    "summary": summary,
                                    "start_time": start_time,
                                })

                # Prune any orphaned active tasks that were already marked completed
                for bg_id, bg_info in list(self.active_background_tasks.items()):
                    canon_key = bg_info.get("task_id") or (bg_id.split("/")[-1] if "/" in bg_id else bg_id)
                    bg_cid = bg_info.get("conversation_id")
                    full_id = f"{bg_cid}/{canon_key}" if bg_cid else canon_key
                    if (full_id in self._seen_completed_tasks or bg_id in self._seen_completed_tasks):
                        self.active_background_tasks.pop(bg_id, None)
                        self.active_background_tasks.pop(canon_key, None)
                        self.active_background_tasks.pop(full_id, None)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("Error in background task watcher loop: %s", exc)

    async def acp_call(self, method: str, params: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
        if not self.acp_proc or self.acp_proc.returncode is not None or not self.acp_proc.stdin:
            raise RuntimeError("ACP daemon process is not running")

        self._acp_request_id += 1
        req_id = self._acp_request_id
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending_requests[req_id] = fut

        payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params,
        }
        line = json.dumps(payload) + "\n"
        async with self._acp_stdin_lock:
            self.acp_proc.stdin.write(line.encode("utf-8"))
            await self.acp_proc.stdin.drain()

        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending_requests.pop(req_id, None)

    async def acp_notify(self, method: str, params: dict[str, Any]) -> None:
        if not self.acp_proc or self.acp_proc.returncode is not None or not self.acp_proc.stdin:
            return

        payload = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        }
        line = json.dumps(payload) + "\n"
        async with self._acp_stdin_lock:
            self.acp_proc.stdin.write(line.encode("utf-8"))
            await self.acp_proc.stdin.drain()

    def _schedule_spontaneous_turn_watchdog(self, cid: str, ctx: SessionExecutionContext) -> None:
        if cid in self._spontaneous_turn_watchdogs:
            self._spontaneous_turn_watchdogs[cid].cancel()

        async def _watchdog():
            try:
                await asyncio.sleep(2.5)
                if ctx.is_running and (ctx.spontaneous_turn_id or ctx.current_turn_id) and not ctx.turn_lock.locked():
                    turn_id = ctx.spontaneous_turn_id or ctx.current_turn_id
                    ctx.is_running = False
                    if ctx.current_turn_id == turn_id:
                        ctx.current_turn_id = None
                    ctx.spontaneous_turn_id = None
                    snapshot_preview = ctx.active_snapshot.raw_markdown if ctx.active_snapshot else ""
                    ctx.active_snapshot = None
                    ctx.current_action = ""
                    s_title = ctx.title or (f"Session {cid[:8]}" if cid else "Conversation")
                    usage_summary = getattr(ctx, "_active_usage_summary", {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0})
                    await self.broadcast({
                        "type": "turn_complete",
                        "conversation_id": cid,
                        "turn_id": turn_id,
                        "title": s_title,
                        "status": "DONE",
                        "stop_reason": "end_turn",
                        "usage": usage_summary,
                        "message_id": ctx.active_snapshot.message_id if ctx.active_snapshot else None,
                    })
                    await self.broadcast({
                        "type": "session_status",
                        "conversation_id": cid,
                        "state": "idle",
                        "detail": "Ready",
                    })
                    if self.active_view_cid == cid:
                        await self.broadcast({
                            "type": "status",
                            "conversation_id": cid,
                            "state": "idle",
                            "detail": "Ready",
                        })
                    emit_native_notif_event({
                        "event": "turn_complete",
                        "conversation_id": cid,
                        "title": s_title,
                        "preview": snapshot_preview,
                    })
            except asyncio.CancelledError:
                pass
            finally:
                self._spontaneous_turn_watchdogs.pop(cid, None)

        self._spontaneous_turn_watchdogs[cid] = asyncio.create_task(_watchdog())

    def _pop_pending_task_completions(self, cid: str) -> list[dict[str, Any]]:
        """Atomically pops all pending task completions matching cid prefix-aware (ARGON-19-04)."""
        if not cid:
            return []
        matching_keys = [k for k in self._pending_task_completions if cid_matches(k, cid)]
        res: list[dict[str, Any]] = []
        for k in matching_keys:
            res.extend(self._pending_task_completions.pop(k, []))
        return res

    def _schedule_background_feedback(self, cid: str) -> None:
        """
        Schedules debounced agent feedback for completed background tasks.
        If the user submits a prompt before this executes, pending tasks
        are seamlessly prepended to the user's prompt so no race condition occurs.
        """
        matching_timers = [k for k in self._pending_task_timers if cid_matches(k, cid)]
        for k in matching_timers:
            self._pending_task_timers.pop(k).cancel()

        async def _feedback_runner():
            try:
                await asyncio.sleep(1.2)
                ctx = self.get_or_create_context(cid)
                for _ in range(60):
                    if not ctx.is_running and not ctx.turn_lock.locked():
                        break
                    await asyncio.sleep(0.5)

                if ctx.is_running or ctx.turn_lock.locked():
                    return

                pending = self._pop_pending_task_completions(cid)
                if not pending:
                    return

                if len(pending) == 1:
                    p = pending[0]
                    notice_prompt = (
                        f"<SYSTEM_MESSAGE>\n"
                        f"[Background Task Completed]\n"
                        f"Task: {p['summary']} ({p['task_key']})\n"
                        f"Exit Code: {p['exit_code']}\n"
                        f"Duration: {int(p['duration'])}s\n"
                        f"Command Output:\n"
                        f"{p['output_snippet'] if p['output_snippet'] else '(No output)'}\n\n"
                        f"STRICT INSTRUCTIONS:\n"
                        f"- Inform the user that the background task has completed with a brief, clear summary.\n"
                        f"- DO NOT restart, re-run, or spawn new background tasks.\n"
                        f"</SYSTEM_MESSAGE>"
                    )
                else:
                    items_str = "\n".join(
                        f"- Task '{p['summary']}' ({p['task_key']}) finished in {int(p['duration'])}s with exit code {p['exit_code']}.\n"
                        f"  Output:\n  {p['output_snippet'] if p['output_snippet'] else '(No output)'}"
                        for p in pending
                    )
                    notice_prompt = (
                        f"<SYSTEM_MESSAGE>\n"
                        f"[Background Tasks Completed]\n"
                        f"{items_str}\n\n"
                        f"STRICT INSTRUCTIONS:\n"
                        f"- Summarize these finished tasks with a brief completion summary for the user.\n"
                        f"- DO NOT restart, re-run, or spawn new background tasks.\n"
                        f"</SYSTEM_MESSAGE>"
                    )
                await self.execute_turn(notice_prompt, conversation_id=cid, is_background_feedback=True)
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.warning("Error in background feedback runner for %s: %s", cid, e)
            finally:
                matching_cleanup = [k for k in self._pending_task_timers if cid_matches(k, cid)]
                for k in matching_cleanup:
                    self._pending_task_timers.pop(k, None)

        self._pending_task_timers[cid] = asyncio.create_task(_feedback_runner())

    async def _handle_acp_notification(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "session/update":
            session_id = params.get("sessionId")
            update = params.get("update") or {}
            cid = self._acp_session_to_cid.get(session_id, session_id)

            # 0. Intercept internal slash-command capture buffers (e.g. ACP /usage)
            if session_id and session_id in self._acp_capture_buffers:
                su_type_cap = update.get("sessionUpdate")
                if su_type_cap == "agent_message_chunk":
                    content = update.get("content") or {}
                    if isinstance(content, dict):
                        txt = content.get("text") or ""
                    elif isinstance(content, str):
                        txt = content
                    else:
                        txt = ""
                    if txt:
                        self._acp_capture_buffers[session_id].append(txt)
                elif su_type_cap == "available_commands_update":
                    cmds = update.get("availableCommands") or []
                    self._acp_available_commands = {
                        str(c.get("name")) for c in cmds if isinstance(c, dict) and c.get("name")
                    }
                return

            # 1. Suppress replay notifications during session loading
            if (session_id and session_id in self._acp_loading_sessions) or (cid and cid in self._acp_loading_sessions):
                su_load = update.get("sessionUpdate")
                if su_load == "session_info_update":
                    new_title = update.get("title")
                    if new_title and cid:
                        self.storage.rename_conversation(cid, new_title)
                        c_obj = self._sessions.get(cid)
                        if c_obj:
                            c_obj.title = new_title
                elif su_load == "available_commands_update":
                    cmds = update.get("availableCommands") or []
                    self._acp_available_commands = {
                        str(c.get("name")) for c in cmds if isinstance(c, dict) and c.get("name")
                    }
                return

            ctx = self._sessions.get(cid) if cid else None
            if not ctx and session_id:
                ctx = self._sessions.get(session_id)
            if ctx:
                # 2. Detect spontaneous daemon turns (e.g. reactive background task completion)
                su_type = update.get("sessionUpdate")
                if not ctx.is_running and su_type in ("agent_message_chunk", "agent_thought_chunk", "tool_call"):
                    turn_id = f"turn-bg-{uuid.uuid4().hex[:8]}"
                    ctx.current_turn_id = turn_id
                    ctx.spontaneous_turn_id = turn_id
                    ctx.is_running = True
                    ctx.current_action = f"Running ({ctx.model})"
                    ctx.active_snapshot = TurnSnapshot(turn_id=turn_id, model=ctx.model)
                    ctx._active_usage_summary = {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0}
                    await self.broadcast({
                        "type": "session_status",
                        "conversation_id": cid,
                        "state": "running",
                        "detail": ctx.current_action,
                    })
                    if self.active_view_cid == cid:
                        await self.broadcast({
                            "type": "status",
                            "conversation_id": cid,
                            "state": "running",
                            "detail": ctx.current_action,
                        })
                    await self.broadcast({
                        "type": "turn_start",
                        "conversation_id": cid,
                        "turn_id": turn_id,
                        "model": ctx.model,
                        "start_time": time.time(),
                    })

                turn_id = getattr(ctx, "spontaneous_turn_id", None) or ctx.current_turn_id or f"turn-{uuid.uuid4().hex[:8]}"
                usage_summary = getattr(ctx, "_active_usage_summary", None)
                if usage_summary is None:
                    usage_summary = {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0}
                await self._demux_json_event(
                    ctx, turn_id, {"event": "acp_update", "update": update, "sessionId": session_id}, usage_summary
                )

                if not ctx.turn_lock.locked() and ctx.is_running:
                    self._schedule_spontaneous_turn_watchdog(cid, ctx)
        elif method == "session/request_permission":
            req_id = msg.get("id")
            if req_id is not None:
                # CRITICAL: Spawn an independent task; never await inline inside _consume_stdout_stream()
                asyncio.create_task(self._handle_permission_escalation(req_id, params))

    async def _handle_permission_escalation(self, req_id: Any, params: dict[str, Any]) -> None:
        """Routes forced ACP permission escalations to the UI sheet and fails closed on cancel/timeout."""
        session_id = params.get("sessionId")
        cid = self._acp_session_to_cid.get(session_id, session_id or self.active_view_cid or "")
        classified = classify_permission_options(params.get("options") or [])
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        ag_meta = meta.get("antigravity") if isinstance(meta.get("antigravity"), dict) else {}
        auto_review = ag_meta.get("autoReview") if isinstance(ag_meta.get("autoReview"), dict) else {}

        tool_name = escape_untrusted_display(tool_call.get("name") or tool_call.get("title") or "tool", 120)
        raw_reason = auto_review.get("reason") or auto_review.get("category") or "Escalated tool action requires confirmation"
        reason = escape_untrusted_display(raw_reason, 300)
        raw_target = tool_call.get("rawInput") or tool_call.get("args") or tool_call.get("title") or ""
        if isinstance(raw_target, dict) and raw_target.get("CommandLine"):
            target_str = f"$ {raw_target['CommandLine']}"
            summary = raw_target.get("toolSummary")
            if summary:
                target_str += f"\n{summary}"
        elif isinstance(raw_target, (dict, list)):
            try:
                target_str = json.dumps(raw_target, ensure_ascii=False, indent=2)
            except Exception:
                target_str = str(raw_target)
        else:
            target_str = str(raw_target)
        target_display = escape_untrusted_display(target_str, 4000)
        diffs = _extract_permission_diffs(tool_call)

        request_id = f"{cid or 'global'}:{req_id}"
        payload = {
            "type": "permission_request",
            "request_id": request_id,
            "conversation_id": cid,
            "tool_name": tool_name,
            "reason": reason,
            "target_display": target_display,
            "diffs": diffs,
            "options": classified["options"],
            "auto_review": auto_review,
            "created_at": int(time.time()),
        }

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Optional[str]] = loop.create_future()
        self._pending_permissions[request_id] = {
            "conversation_id": cid,
            "future": fut,
            "valid_ids": classified["valid_ids"],
            "by_kind": classified["by_kind"],
            "payload": payload,
        }

        await self.broadcast(payload)
        emit_native_notif_event({
            "event": "permission_request",
            "conversation_id": cid or "global",
            "title": f"Approval needed: {tool_name}",
            "preview": reason or target_display[:120],
            "request_id": request_id,
        })

        selected_option: Optional[str] = None
        try:
            selected_option = await asyncio.wait_for(fut, timeout=300.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            selected_option = None
        finally:
            self._pending_permissions.pop(request_id, None)
            await self.broadcast({
                "type": "permission_dismissed",
                "request_id": request_id,
                "conversation_id": cid,
            })
            emit_native_notif_event({
                "event": "permission_dismissed",
                "conversation_id": cid or "global",
                "request_id": request_id,
            })

        if selected_option and selected_option in classified["valid_ids"]:
            outcome: dict[str, Any] = {"outcome": "selected", "optionId": selected_option}
        else:
            # Fail closed on disconnect, timeout, cancel, or unknown option ID
            outcome = {"outcome": "cancelled"}

        resp = {"jsonrpc": "2.0", "id": req_id, "result": {"outcome": outcome}}
        if self.acp_proc and self.acp_proc.stdin:
            try:
                async with self._acp_stdin_lock:
                    self.acp_proc.stdin.write((json.dumps(resp) + "\n").encode("utf-8"))
                    await self.acp_proc.stdin.drain()
            except Exception as exc:
                logger.warning("Failed writing permission response %s: %s", request_id, exc)

    def resolve_permission_request(self, request_id: str, option_id: Optional[str]) -> bool:
        entry = self._pending_permissions.get(request_id)
        if not entry:
            return False
        fut = entry.get("future")
        if fut and not fut.done():
            valid_ids = entry.get("valid_ids") or set()
            chosen = str(option_id).strip() if option_id else None
            fut.set_result(chosen if (chosen and chosen in valid_ids) else None)
            return True
        return False

    def cancel_pending_permissions(self, cid: Optional[str] = None) -> int:
        cancelled = 0
        for req_id, entry in list(self._pending_permissions.items()):
            if cid is not None and entry.get("conversation_id") != cid:
                continue
            fut = entry.get("future")
            if fut and not fut.done():
                fut.set_result(None)
                cancelled += 1
        return cancelled

    def build_cli_args(
        self,
        ctx: Optional[SessionExecutionContext] = None,
        prompt: Optional[str] = None,
        use_persistent_stdio: bool = False,
    ) -> list[str]:
        target_ctx = ctx or self.config

        # Strip any redundant effort suffix from the model name to guarantee clean base model selection
        clean_model = target_ctx.model
        model_effort = target_ctx.effort
        effort_match = re.match(r"^(.*?)-(low|medium|high|xhigh|max)$", target_ctx.model, re.IGNORECASE)
        if effort_match:
            clean_model = effort_match.group(1)
            if not model_effort:
                model_effort = effort_match.group(2).lower()

        args = [
            str(AGY_BIN),
            "--dangerously-skip-permissions",
            "--output-format",
            "stream-json",
        ]
        if clean_model:
            args.extend(["--model", clean_model])

        # Determine if this model dynamically supports reasoning effort
        supports_effort = False
        supported_efforts: list[str] = []
        default_effort: Optional[str] = None
        if getattr(self, "discovered_models", None):
            for dm in self.discovered_models:
                if dm.get("id") == clean_model:
                    supported_efforts = dm.get("supported_efforts", [])
                    default_effort = dm.get("default_effort")
                    supports_effort = bool(supported_efforts)
                    break
        else:
            # Fallback before discovery: check against VALID_EFFORTS
            supports_effort = model_effort in VALID_EFFORTS

        if supports_effort and model_effort and model_effort in VALID_EFFORTS:
            if not supported_efforts or model_effort in supported_efforts:
                args.extend(["--effort", model_effort])

        # Only pass --mode when a specific non-default mode is selected (accept-edits or plan).
        if target_ctx.mode and target_ctx.mode not in ("default", "standard", "auto"):
            args.extend(["--mode", target_ctx.mode])

        if use_persistent_stdio:
            args.extend(["--input-format", "stream-json"])

        if target_ctx.conversation_id and not target_ctx.conversation_id.startswith("session-"):
            args.extend(["--conversation", target_ctx.conversation_id])

        if prompt is not None and not use_persistent_stdio:
            if prompt.strip().startswith("/"):
                args.append("--disable-slash-commands")
            args.extend(["-p", prompt])

        return args

    async def execute_turn(
        self,
        prompt: str,
        conversation_id: Optional[str] = None,
        attachments: Optional[list[dict[str, Any]]] = None,
        model: Optional[str] = None,
        mode: Optional[str] = None,
        effort: Any = _UNSET,
        workspace: Optional[str] = None,
        initial_title: Optional[str] = None,
        is_background_feedback: bool = False,
    ) -> None:
        raw_cid = (conversation_id or "").strip()
        if raw_cid in self._migrated_cids:
            raw_cid = self._migrated_cids[raw_cid]
        is_new_session = not raw_cid or raw_cid.startswith("session-") or raw_cid in ("default", "null", "undefined")

        if is_new_session:
            if self._new_session_lock.locked():
                await self.broadcast(
                    {
                        "type": "system_card",
                        "conversation_id": "",
                        "title": "Session Initializing",
                        "markdown": "A new session is currently starting. Please wait a moment...",
                        "level": "warning",
                    }
                )
                return
            ctx = self.create_new_session_context(
                workspace=workspace,
                model=model,
                mode=mode,
                effort=effort,
                title=initial_title or "New Conversation",
            )
            cid = ""
        else:
            ctx = self.get_or_create_context(
                raw_cid,
                workspace=workspace,
                model=model,
                mode=mode,
                effort=effort,
            )
            cid = ctx.conversation_id
            if _is_valid_session_cid(cid) and not get_persisted_session_config(cid):
                save_persisted_session_config(cid, model=ctx.model, mode=ctx.mode, effort=ctx.effort)

        # 1. Spontaneous daemon turn or background feedback settlement (wait up to 5s for feedback to wrap up)
        if getattr(ctx, "is_background_feedback_running", False) or (getattr(ctx, "spontaneous_turn_id", None) and ctx.is_running):
            for _ in range(50):
                if not getattr(ctx, "is_background_feedback_running", False) and not getattr(ctx, "spontaneous_turn_id", None):
                    break
                await asyncio.sleep(0.1)

        # 2. Intra-session lock check
        if ctx.turn_lock.locked() or (ctx.is_running and getattr(ctx, "spontaneous_turn_id", None)):
            await self.broadcast(
                {
                    "type": "system_card",
                    "conversation_id": cid,
                    "title": "Session Busy",
                    "markdown": "This session is currently processing background task feedback. Please wait a moment...",
                    "level": "warning",
                }
            )
            return

        # 3. Maximum concurrency cap check (MAX_CONCURRENT_SESSIONS = 2)
        running_sessions = [c for c in self._sessions.values() if c.is_running and c.conversation_id != cid]
        if len(running_sessions) >= MAX_CONCURRENT_SESSIONS:
            await self.broadcast(
                {
                    "type": "system_card",
                    "conversation_id": cid,
                    "title": "Concurrency Limit Reached",
                    "markdown": f"Antigravity Studio is currently running {len(running_sessions)} parallel sessions. Please wait for one to finish or stop it first.",
                    "level": "warning",
                }
            )
            return

        # 3. Dynamic RAM check (ARGON-V14-16)
        if len(running_sessions) >= 1 and get_available_ram_mb() < MIN_AVAILABLE_RAM_MB_FOR_PARALLEL:
            await self.broadcast(
                {
                    "type": "system_card",
                    "conversation_id": cid,
                    "title": "Low Device Memory",
                    "markdown": f"Available RAM is below {MIN_AVAILABLE_RAM_MB_FOR_PARALLEL} MB. Parallel execution paused to prevent system app closure.",
                    "level": "warning",
                }
            )
            return

        if running_sessions:
            logger.info(
                "Session %s starting turn (parallel sessions active: %d)",
                cid[:8] if cid else "new",
                len(running_sessions),
            )

        async with ctx.turn_lock:
            if is_background_feedback:
                ctx.is_background_feedback_running = True
            else:
                if cid:
                    matching_timers = [k for k in self._pending_task_timers if cid_matches(k, cid)]
                    for k in matching_timers:
                        self._pending_task_timers.pop(k).cancel()
            if cid and cid in self._spontaneous_turn_watchdogs:
                self._spontaneous_turn_watchdogs.pop(cid).cancel()
            ctx.spontaneous_turn_id = None
            turn_id = f"turn-{uuid.uuid4().hex[:8]}"
            ctx.current_turn_id = turn_id
            ctx.interrupted = False
            ctx.waiting_input = False
            ctx.pending_question = None
            ctx.is_running = True
            ctx.current_action = f"Running ({ctx.model or 'default'})"
            ctx.active_prompt = prompt
            ctx.active_snapshot = TurnSnapshot(turn_id=turn_id, model=ctx.model or "default")
            self._auth_required_detected = False
            stop_reason = "end_turn"

            usage_summary = {
                "input_tokens": 0,
                "output_tokens": 0,
                "thinking_tokens": 0,
            }
            ctx._active_usage_summary = usage_summary
            final_cid = cid

            try:
                engine_st = get_engine_status()
                if not engine_st["installed"] or engine_st.get("requires_update"):
                    incompat_msg = engine_st.get("incompat_reason") or "Engine update required."
                    title = "Antigravity CLI Engine Required" if not engine_st["installed"] else "Antigravity CLI Engine Update Required"
                    await self.broadcast(
                        {
                            "type": "system_card",
                            "conversation_id": cid,
                            "title": title,
                            "markdown": f"The Antigravity CLI engine cannot start: {incompat_msg}. Open **Settings [⚙] → Software Updates** to download and setup the engine (~58MB).",
                            "level": "error",
                        }
                    )
                    await self.broadcast(
                        {
                            "type": "turn_complete",
                            "conversation_id": cid,
                            "turn_id": turn_id,
                            "status": "ENGINE_UPDATE_REQUIRED" if engine_st["installed"] else "ENGINE_MISSING",
                        }
                    )
                    return

                if not AGY_BIN.exists():
                    raise FileNotFoundError(
                        f"Antigravity CLI binary not found at {AGY_BIN}. Ensure `agy` is installed in Termux."
                    )

                if not is_any_auth_configured():
                    logger.info("No valid OAuth token, GEMINI_API_KEY, or AGY_ADC_AUTH configured. Triggering auth overlay...")
                    self._pending_auth_prompt = prompt
                    self._pending_auth_attachments = attachments or []
                    self._pending_auth_cid = cid or None
                    self._pending_auth_workspace = ctx.workspace
                    self._pending_auth_model = ctx.model
                    self._pending_auth_mode = ctx.mode
                    self._pending_auth_effort = ctx.effort
                    self.auth_cid = self._pending_auth_cid
                    await self.broadcast(
                        {
                            "type": "auth_required",
                            "reason": "expired",
                            "conversation_id": cid,
                        }
                    )
                    if ctx.active_snapshot:
                        ctx.active_snapshot.status = "AUTH_REQUIRED"
                        ctx.active_snapshot.end_time = time.time()
                    await self.broadcast(
                        {
                            "type": "turn_complete",
                            "conversation_id": cid,
                            "turn_id": turn_id,
                            "status": "AUTH_REQUIRED",
                        }
                    )
                    return

                # v1.10.0 Spec 02: Zero-restart per-session cwd via session/new & session/resume
                self._bg_watcher_wakeup.set()
                await self.ensure_acp_daemon()

                if cid and ctx.pending_workspace:
                    pending_ws = ctx.pending_workspace
                    ctx.pending_workspace = None
                    if Path(pending_ws).is_dir():
                        ctx.workspace = pending_ws
                        self.storage.update_conversation_workspace(cid, pending_ws)
                        if cid in self._acp_sessions:
                            try:
                                await self.close_acp_session(cid)
                            except Exception:
                                pass

                # Resolve or initialize ACP session
                live_acp_model: Optional[str] = None
                acp_session_id = self._acp_sessions.get(cid)
                if not acp_session_id:
                    if is_new_session or not cid:
                        async with self._new_session_lock:
                            self._initializing_ctx = ctx
                            try:
                                def_ws = get_default_workspace()
                                ws_candidate = ctx.workspace if (ctx.workspace and Path(ctx.workspace).is_dir()) else def_ws
                                ws_uri = f"file://{ws_candidate}" if (ws_candidate and Path(ws_candidate).is_dir()) else f"file://{HOME_DIR}"
                                new_res = await self.acp_call(
                                    "session/new",
                                    {"cwd": str(ws_candidate or HOME_DIR), "workspaceUris": [ws_uri]},
                                    timeout=30.0,
                                )
                                real_cid = str(new_res.get("sessionId") or "")
                                if not real_cid:
                                    raise RuntimeError("Failed to create ACP session: no sessionId returned")
                                if raw_cid:
                                    self._migrated_cids[raw_cid] = real_cid
                                ctx.conversation_id = real_cid
                                self._sessions[real_cid] = ctx
                                self._acp_sessions[real_cid] = real_cid
                                self._acp_session_to_cid[real_cid] = real_cid
                                self.active_view_cid = real_cid
                                final_cid = real_cid
                                acp_session_id = real_cid
                                live_acp_model = self._record_acp_session_defaults(real_cid, new_res)
                                self.storage.update_conversation_workspace(real_cid, ctx.workspace)
                                save_persisted_session_config(real_cid, model=ctx.model, mode=ctx.mode, effort=ctx.effort)
                                d_model, d_mode, d_effort = self._global_defaults()
                                self.draft_context = SessionExecutionContext(
                                    conversation_id="",
                                    workspace=get_default_workspace(),
                                    model=d_model,
                                    mode=d_mode,
                                    effort=d_effort,
                                    title="New Conversation",
                                )
                                await self.broadcast(
                                    {
                                        "type": "conversation_assigned",
                                        "old_conversation_id": raw_cid or None,
                                        "conversation_id": real_cid,
                                    }
                                )
                                await self.broadcast(
                                    {
                                        "type": "session_migrated",
                                        "old_conversation_id": raw_cid or "session-draft",
                                        "new_conversation_id": real_cid,
                                        "conversation_id": real_cid,
                                    }
                                )
                                emit_native_notif_event(
                                    {
                                        "event": "conversation_assigned",
                                        "old_conversation_id": raw_cid or None,
                                        "conversation_id": real_cid,
                                    }
                                )
                            finally:
                                self._initializing_ctx = None
                    else:
                        self._acp_loading_sessions.add(cid)
                        def_ws = get_default_workspace()
                        ws_candidate = ctx.workspace if (ctx.workspace and Path(ctx.workspace).is_dir()) else def_ws
                        ws_uri = f"file://{ws_candidate}" if (ws_candidate and Path(ws_candidate).is_dir()) else f"file://{HOME_DIR}"
                        try:
                            try:
                                # Primary: session/resume restores session without replaying history (ARGON-18-01)
                                resume_res = await self.acp_call("session/resume", {"sessionId": cid, "cwd": str(ws_candidate or HOME_DIR), "workspaceUris": [ws_uri]}, timeout=15.0)
                                acp_session_id = cid
                                live_acp_model = self._record_acp_session_defaults(acp_session_id, resume_res)
                            except Exception as resume_err:
                                logger.debug("session/resume failed for %s, trying session/load: %s", cid, resume_err)
                                try:
                                    # Fallback 1: session/load restores session history without history fracture
                                    load_res = await self.acp_call("session/load", {"sessionId": cid, "cwd": str(ws_candidate or HOME_DIR)}, timeout=30.0)
                                    acp_session_id = cid
                                    live_acp_model = self._record_acp_session_defaults(acp_session_id, load_res)
                                except Exception as load_err:
                                    logger.debug("session/load failed for %s, falling back to session/new: %s", cid, load_err)
                                    load_new = await self.acp_call("session/new", {"cwd": str(ws_candidate or HOME_DIR), "workspaceUris": [ws_uri]}, timeout=30.0)
                                    real_cid = str(load_new.get("sessionId") or cid)
                                    acp_session_id = real_cid
                                    self._acp_session_to_cid[real_cid] = cid
                                    live_acp_model = self._record_acp_session_defaults(acp_session_id, load_new)
                            self._acp_sessions[cid] = acp_session_id
                            self._acp_session_to_cid[acp_session_id] = cid
                        finally:
                            self._acp_loading_sessions.discard(cid)

                # Synchronize dynamic configuration options
                clean_model = ctx.model
                acp_current_effort: Optional[str] = None
                model_allowed = bool(clean_model) and (
                    not self.discovered_models or _is_model_available(clean_model, self.discovered_models)
                )
                need_adopt_live = not model_allowed
                if model_allowed:
                    try:
                        model_res = await self.acp_call("session/set_config_option", {
                            "sessionId": acp_session_id,
                            "configId": "model",
                            "value": clean_model,
                        }, timeout=10.0)
                        acp_current_effort = self._extract_acp_thought_level(model_res)
                    except Exception as e:
                        logger.debug("Failed to set model '%s' in ACP: %s", clean_model, e)
                        need_adopt_live = True

                adopted_model = live_acp_model or self._acp_default_model
                if need_adopt_live and adopted_model:
                    ctx.model = adopted_model
                    clean_model = adopted_model
                    if ctx.active_snapshot:
                        ctx.active_snapshot.model = adopted_model
                    if not self.draft_context.model:
                        self.draft_context.model = adopted_model
                    if final_cid:
                        save_persisted_session_config(final_cid, model=ctx.model, mode=ctx.mode, effort=ctx.effort)
                    await self.broadcast({
                        "type": "config_updated",
                        "conversation_id": final_cid or "",
                        "config": {
                            "conversation_id": final_cid or "",
                            "model": ctx.model,
                            "mode": ctx.mode,
                            "effort": ctx.effort,
                            "model_efforts": load_app_settings().get("model_efforts", {}),
                            "workspace": ctx.workspace,
                        },
                    })

                effective_effort = resolve_family_effort(
                    clean_model, ctx.effort, self.discovered_models, use_saved_defaults=False
                )
                if effective_effort:
                    try:
                        eff_res = await self.acp_call("session/set_config_option", {
                            "sessionId": acp_session_id,
                            "configId": "thought_level",
                            "value": effective_effort,
                        }, timeout=10.0)
                        live_ef = self._extract_acp_thought_level(eff_res)
                        self._acp_applied_effort[acp_session_id] = live_ef or effective_effort
                    except Exception as e:
                        logger.debug("Failed to set thought_level in ACP: %s", e)
                else:
                    base_id = _normalize_base_model(clean_model)
                    family_default: Optional[str] = None
                    model_known = False
                    for dm in (self.discovered_models or []):
                        if dm.get("id") == base_id:
                            model_known = True
                            family_default = dm.get("default_effort")
                            break
                    if not model_known:
                        family_default = self._acp_default_effort.get(acp_session_id)

                    prev_applied = self._acp_applied_effort.get(acp_session_id)
                    if family_default and (
                        acp_current_effort != family_default
                        or (prev_applied is not None and prev_applied != family_default)
                    ):
                        try:
                            eff_res = await self.acp_call("session/set_config_option", {
                                "sessionId": acp_session_id,
                                "configId": "thought_level",
                                "value": family_default,
                            }, timeout=10.0)
                            live_ef = self._extract_acp_thought_level(eff_res)
                            self._acp_applied_effort[acp_session_id] = live_ef or family_default
                        except Exception as e:
                            logger.debug("Failed to reset thought_level to family default in ACP: %s", e)
                            self._acp_applied_effort[acp_session_id] = acp_current_effort
                    else:
                        self._acp_applied_effort[acp_session_id] = acp_current_effort

                if ctx.mode and ctx.mode not in ("auto", "standard"):
                    try:
                        await self.acp_call("session/set_config_option", {
                            "sessionId": acp_session_id,
                            "configId": "mode",
                            "value": ctx.mode,
                        }, timeout=10.0)
                    except Exception as e:
                        logger.debug("Failed to set mode in ACP: %s", e)

                # Prepare prompt payload
                prompt_payload: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
                if attachments:
                    uploads_root_real = os.path.realpath(str(UPLOADS_DIR))
                    for att in attachments:
                        if not isinstance(att, dict):
                            continue
                        att_mime = str(att.get("mime_type") or att.get("type") or "")
                        if att_mime.startswith("image/"):
                            b64_data = att.get("data")
                            if not b64_data and att.get("path"):
                                att_path = Path(str(att["path"]))
                                real_att = os.path.realpath(str(att_path))
                                if not _is_within_root(real_att, uploads_root_real):
                                    logger.warning("Blocked attachment read outside UPLOADS_DIR: %s", att_path)
                                    continue
                                if att_path.is_file():
                                    try:
                                        raw_bytes = await asyncio.to_thread(att_path.read_bytes)
                                        b64_data = base64.b64encode(raw_bytes).decode("ascii")
                                    except Exception as att_exc:
                                        logger.warning("Failed reading image attachment %s: %s", att_path, att_exc)
                            if b64_data:
                                prompt_payload.append({
                                    "type": "image",
                                    "data": b64_data,
                                    "mimeType": att_mime,
                                })

                await self.broadcast(
                    {
                        "type": "session_status",
                        "conversation_id": final_cid,
                        "state": "running",
                        "detail": f"Thinking ({ctx.model or 'default'})...",
                    }
                )
                await self.broadcast(
                    {
                        "type": "status",
                        "conversation_id": final_cid,
                        "state": "running",
                        "detail": f"Thinking ({ctx.model or 'default'})...",
                    }
                )
                await self.broadcast(
                    {
                        "type": "turn_start",
                        "conversation_id": final_cid,
                        "old_conversation_id": raw_cid or None,
                        "turn_id": turn_id,
                        "model": ctx.model,
                        "start_time": ctx.active_snapshot.start_time if ctx.active_snapshot else time.time(),
                    }
                )
                s_title = ctx.title or (f"Session {final_cid[:8]}" if final_cid else "New Conversation")
                emit_native_notif_event(
                    {
                        "event": "turn_start",
                        "conversation_id": final_cid,
                        "title": s_title,
                        "status": "Thinking...",
                    }
                )
                is_view_match = (is_new_session or self.active_view_cid in (None, raw_cid, final_cid))
                if final_cid and is_view_match:
                    self.active_view_cid = final_cid
                    save_app_settings({"last_active_cid": final_cid})
                await self.broadcast(
                    {
                        "type": "session_list",
                        "sessions": self.get_all_sessions(limit=80),
                        "unread_sessions": list(self.unread_sessions),
                    }
                )

                logger.info("Executing ACP session/prompt for [%s] turn [%s]", final_cid[:8], turn_id)
                prompt_res = await self.acp_call("session/prompt", {
                    "sessionId": acp_session_id,
                    "prompt": prompt_payload,
                }, timeout=3600.0)

                stop_reason = prompt_res.get("stopReason", "end_turn")
                if stop_reason == "auth_required":
                    logger.warning("Auth expired mid-session during turn [%s]", turn_id)
                    self._pending_auth_prompt = prompt
                    self._pending_auth_attachments = attachments or []
                    self._pending_auth_cid = final_cid or cid or None
                    self._pending_auth_workspace = ctx.workspace
                    self._pending_auth_model = ctx.model
                    self._pending_auth_mode = ctx.mode
                    self._pending_auth_effort = ctx.effort
                    self.auth_cid = self._pending_auth_cid
                    self.auth_turn_id = turn_id
                    await self.broadcast({
                        "type": "auth_required",
                        "reason": "expired",
                        "conversation_id": final_cid,
                    })
                    await self.broadcast({
                        "type": "turn_complete",
                        "conversation_id": final_cid,
                        "old_conversation_id": raw_cid if (raw_cid and raw_cid != final_cid) else None,
                        "turn_id": turn_id,
                        "status": "AUTH_REQUIRED",
                        "stop_reason": "auth_required",
                    })
                    asyncio.create_task(self.trigger_in_app_login(turn_id=turn_id, conversation_id=self._pending_auth_cid))
                    return
                usage_info = prompt_res.get("usage") or {}
                if usage_info:
                    usage_summary["input_tokens"] = usage_info.get("inputTokens", usage_summary["input_tokens"])
                    usage_summary["output_tokens"] = usage_info.get("outputTokens", usage_summary["output_tokens"])
                    usage_summary["thinking_tokens"] = usage_info.get("thoughtTokens", usage_summary["thinking_tokens"])

                ctx.total_input_tokens += usage_summary["input_tokens"]
                ctx.total_output_tokens += usage_summary["output_tokens"]
                ctx.total_thinking_tokens += usage_summary["thinking_tokens"]
                ctx.turn_count += 1
                ctx.last_activity = time.time()

                if ctx.active_snapshot:
                    ctx.active_snapshot.end_time = time.time()
                    ctx.active_snapshot.status = "CANCELLED" if stop_reason == "cancelled" else "DONE"
                    ctx.active_snapshot.input_tokens = usage_summary["input_tokens"]
                    ctx.active_snapshot.output_tokens = usage_summary["output_tokens"]
                    ctx.active_snapshot.thinking_tokens = usage_summary["thinking_tokens"]

                meta = self.storage.get_conversation_meta(final_cid)
                s_title = meta.get("title") or (f"Session {final_cid[:8]}" if final_cid else "Conversation")
                if s_title and s_title != "New Conversation":
                    ctx.title = s_title
                    await self.broadcast(
                        {
                            "type": "session_renamed",
                            "conversation_id": final_cid,
                            "title": s_title,
                            "silent": True,
                        }
                    )

                await self.broadcast(
                    {
                        "type": "turn_complete",
                        "conversation_id": final_cid,
                        "old_conversation_id": raw_cid if (raw_cid and raw_cid != final_cid) else None,
                        "turn_id": turn_id,
                        "title": s_title,
                        "status": "CANCELLED" if stop_reason == "cancelled" else "DONE",
                        "stop_reason": stop_reason,
                        "usage": usage_summary,
                        "message_id": ctx.active_snapshot.message_id if ctx.active_snapshot else None,
                        "markdown": ctx.active_snapshot.raw_markdown if ctx.active_snapshot else "",
                        "content": ctx.active_snapshot.raw_markdown if ctx.active_snapshot else "",
                    }
                )

                if final_cid and is_view_match:
                    self.active_view_cid = final_cid
                    save_app_settings({"last_active_cid": final_cid})
                elif final_cid and final_cid != self.active_view_cid:
                    self.unread_sessions.add(final_cid)
                await self.broadcast(
                    {
                        "type": "session_list",
                        "sessions": self.get_all_sessions(limit=80),
                        "unread_sessions": list(self.unread_sessions),
                    }
                )

                raw_preview = ctx.active_snapshot.raw_markdown if ctx.active_snapshot else ""
                emit_native_notif_event(
                    {
                        "event": "turn_complete",
                        "conversation_id": final_cid,
                        "title": s_title,
                        "preview": raw_preview,
                    }
                )

            except Exception as e:
                logger.error("Error in ACP turn [%s]: %s", cid[:8] if cid else "new", e)
                err_str = str(e).lower()
                is_auth_error = any(kw in err_str for kw in ("auth", "401", "unauthenticated", "token source", "not logged in", "authentication required"))
                if is_auth_error and not ctx.interrupted:
                    logger.warning("ACP auth exception detected in turn [%s]: %s", turn_id, e)
                    self._pending_auth_prompt = prompt
                    self._pending_auth_attachments = attachments or []
                    self._pending_auth_cid = final_cid or cid or None
                    self._pending_auth_workspace = ctx.workspace
                    self._pending_auth_model = ctx.model
                    self._pending_auth_mode = ctx.mode
                    self._pending_auth_effort = ctx.effort
                    self.auth_cid = self._pending_auth_cid
                    self.auth_turn_id = turn_id
                    await self.broadcast({
                        "type": "auth_required",
                        "reason": "expired",
                        "conversation_id": final_cid,
                    })
                    await self.broadcast({
                        "type": "turn_complete",
                        "conversation_id": final_cid,
                        "old_conversation_id": raw_cid if (raw_cid and raw_cid != final_cid) else None,
                        "turn_id": turn_id,
                        "status": "AUTH_REQUIRED",
                        "stop_reason": "auth_required",
                    })
                    asyncio.create_task(self.trigger_in_app_login(turn_id=turn_id, conversation_id=self._pending_auth_cid))
                elif ctx.interrupted:
                    await self.broadcast(
                        {
                            "type": "turn_complete",
                            "conversation_id": final_cid,
                            "old_conversation_id": raw_cid if (raw_cid and raw_cid != final_cid) else None,
                            "turn_id": turn_id,
                            "status": "CANCELLED",
                            "stop_reason": "cancelled",
                            "usage": usage_summary,
                        }
                    )
                else:
                    await self.broadcast(
                        {
                            "type": "system_card",
                            "conversation_id": final_cid,
                            "title": "Execution Error",
                            "markdown": f"An error occurred while executing the turn: `{e}`",
                            "level": "error",
                        }
                    )
                    await self.broadcast(
                        {
                            "type": "turn_complete",
                            "conversation_id": final_cid,
                            "old_conversation_id": raw_cid if (raw_cid and raw_cid != final_cid) else None,
                            "turn_id": turn_id,
                            "status": "ERROR",
                        }
                    )
            finally:
                self.cancel_pending_permissions(final_cid)
                if is_background_feedback:
                    ctx.is_background_feedback_running = False
                ctx.is_running = False
                ctx.current_turn_id = None
                ctx.active_snapshot = None
                ctx.current_action = ""
                ctx.active_prompt = ""
                await self.broadcast(
                    {
                        "type": "session_status",
                        "conversation_id": final_cid,
                        "state": "idle",
                        "detail": "Ready",
                    }
                )
                if not self.is_authenticating:
                    if self.active_view_cid in (final_cid, cid):
                        await self.broadcast(
                            {"type": "status", "conversation_id": final_cid, "state": "idle", "detail": "Ready"}
                        )
                if final_cid:
                    self.active_view_cid = final_cid
                    save_app_settings({"last_active_cid": final_cid})
                await self.broadcast(
                    {
                        "type": "session_list",
                        "sessions": self.get_all_sessions(limit=80),
                        "unread_sessions": list(self.unread_sessions),
                    }
                )
                if final_cid and stop_reason != "cancelled":
                    has_pending = any(
                        cid_matches(k, final_cid) and bool(v)
                        for k, v in self._pending_task_completions.items()
                    )
                    if has_pending:
                        self._schedule_background_feedback(final_cid)
                self._gc_idle_sessions()
                sync_google_oauth_to_keystore()
                if final_cid and ctx.pending_workspace:
                    new_ws = ctx.pending_workspace
                    ctx.pending_workspace = None
                    if Path(new_ws).is_dir():
                        ctx.workspace = new_ws
                        self.storage.update_conversation_workspace(final_cid, new_ws)
                        if final_cid in self._acp_sessions:
                            try:
                                await self.close_acp_session(final_cid)
                            except Exception as close_err:
                                logger.debug("Deferred workspace close_acp_session error for %s: %s", final_cid, close_err)
                if self._needs_acp_recycle and not self.is_running:
                    self._needs_acp_recycle = False
                    try:
                        await self.recycle_acp_daemon()
                    except Exception as exc:
                        logger.warning("Deferred post-swap ACP recycle warning: %s", exc)

    async def fork_acp_session(
        self,
        orig_cid: str,
        workspace: str,
        branch_name: Optional[str] = None,
        message_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Native ACP session/fork (agy >= 1.6.6) with zero SQLite backup or brain copytree."""
        await self.ensure_acp_daemon()
        app_settings = load_app_settings()
        saved_ws = (app_settings.get("session_workspaces") or {}).get(orig_cid)
        resolved_ws = saved_ws if (saved_ws and Path(saved_ws).is_dir()) else (
            workspace if (workspace and Path(workspace).is_dir()) else get_default_workspace()
        )
        resolved_ws = str(Path(resolved_ws).resolve())

        params: dict[str, Any] = {
            "sessionId": orig_cid,
            "cwd": resolved_ws,
        }
        clean_msg_id = (message_id or "").strip() or None
        if clean_msg_id:
            params["_meta"] = {
                "jetbrains": {
                    "air": {
                        "fork": {
                            "messageId": clean_msg_id,
                        }
                    }
                }
            }

        try:
            res = await self.acp_call("session/fork", params, timeout=30.0)
        except AcpRpcError as err:
            if err.code == -32002:
                # Session not loaded in daemon; resume once and retry
                self._acp_loading_sessions.add(orig_cid)
                try:
                    await self.acp_call(
                        "session/resume",
                        {
                            "sessionId": orig_cid,
                            "cwd": resolved_ws,
                            "workspaceUris": [f"file://{resolved_ws}"],
                        },
                        timeout=15.0,
                    )
                    self._acp_sessions[orig_cid] = orig_cid
                    self._acp_session_to_cid[orig_cid] = orig_cid
                finally:
                    self._acp_loading_sessions.discard(orig_cid)
                res = await self.acp_call("session/fork", params, timeout=30.0)
            else:
                raise

        new_cid = str((res or {}).get("sessionId") or "").strip()
        if not new_cid:
            raise RuntimeError("session/fork returned no sessionId")

        self._acp_sessions[new_cid] = new_cid
        self._acp_session_to_cid[new_cid] = new_cid
        self._record_acp_session_defaults(new_cid, res)

        # Propagate workspace override to the forked session
        def _mut_ws(cur: dict[str, Any]) -> None:
            sw = dict(cur.get("session_workspaces") or {})
            sw[new_cid] = resolved_ws
            cur["session_workspaces"] = sw
        update_app_settings(_mut_ws)

        # Lightweight transcript seeding (JSONL lines only; zero sqlite3.backup / brain copytree)
        # Seed BOTH transcript.jsonl AND transcript_full.jsonl so agy's subsequent turns
        # append onto the full history instead of creating a truncated transcript_full.jsonl.
        src_logs = BRAIN_DIR / orig_cid / ".system_generated" / "logs"
        dst_logs = BRAIN_DIR / new_cid / ".system_generated" / "logs"
        src_compact = src_logs / "transcript.jsonl"
        src_full = src_logs / "transcript_full.jsonl"
        seeded_steps = 0
        max_step: Optional[int] = None
        if clean_msg_id:
            m_step = re.match(r"^step-(\d+)$", clean_msg_id)
            if m_step:
                max_step = int(m_step.group(1))

        def _seed_jsonl(src_p: Path, dst_p: Path) -> int:
            if dst_p.exists() or not src_p.is_file():
                return 0
            count = 0
            try:
                kept_lines: list[str] = []
                with src_p.open("r", encoding="utf-8", errors="replace") as sf:
                    for raw_line in sf:
                        if max_step is None:
                            kept_lines.append(raw_line)
                            count += 1
                            continue
                        try:
                            ev = json.loads(raw_line)
                            s_idx = ev.get("step_index")
                            if s_idx is None or int(s_idx) <= max_step:
                                kept_lines.append(raw_line)
                                count += 1
                        except Exception:
                            kept_lines.append(raw_line)
                if kept_lines:
                    dst_p.parent.mkdir(parents=True, exist_ok=True)
                    dst_p.write_text("".join(kept_lines), encoding="utf-8")
            except Exception as tx_err:
                logger.debug("Lightweight transcript seed skipped (%s -> %s): %s", src_p.name, new_cid[:8], tx_err)
                return 0
            return count

        seeded_compact = _seed_jsonl(src_compact, dst_logs / "transcript.jsonl")
        full_source = src_full if src_full.is_file() else src_compact
        seeded_full = _seed_jsonl(full_source, dst_logs / "transcript_full.jsonl")
        seeded_steps = max(seeded_compact, seeded_full)

        orig_meta = self.storage.get_conversation_meta(orig_cid)
        base_title = orig_meta.get("title") or f"Session {orig_cid[:8]}"
        effective_title = (branch_name or "").strip() or (
            f"[Fork] {base_title}" if clean_msg_id else f"[Branch] {base_title}"
        )
        self.storage.rename_conversation(new_cid, effective_title)
        self.storage.register_transient_summary(
            new_cid,
            effective_title,
            resolved_ws,
            preview=str(orig_meta.get("preview") or ""),
            step_count=seeded_steps or int(orig_meta.get("step_count") or 0),
        )
        logger.info("ACP session/fork %s -> %s ('%s', message_id=%s)", orig_cid[:8], new_cid[:8], effective_title, clean_msg_id)
        return {"conversation_id": new_cid, "title": effective_title, "workspace": resolved_ws}

    async def execute_acp_slash_usage(self, ctx: SessionExecutionContext) -> Optional[str]:
        """Sends bare `/usage` via ACP in an idle active session (zero subprocess spawn)."""
        cid = ctx.conversation_id
        if (
            not _is_valid_session_cid(cid)
            or ctx.is_running
            or ctx.turn_lock.locked()
            or not self._acp_initialized
            or (self._acp_available_commands and "usage" not in self._acp_available_commands)
        ):
            return None

        async with ctx.turn_lock:
            acp_sid = self._acp_sessions.get(cid)
            if not acp_sid:
                ws_candidate = ctx.workspace if (ctx.workspace and Path(ctx.workspace).is_dir()) else get_default_workspace()
                ws_uri = f"file://{ws_candidate}" if (ws_candidate and Path(ws_candidate).is_dir()) else f"file://{HOME_DIR}"
                try:
                    self._acp_loading_sessions.add(cid)
                    await self.acp_call(
                        "session/resume",
                        {"sessionId": cid, "cwd": str(ws_candidate or HOME_DIR), "workspaceUris": [ws_uri]},
                        timeout=15.0,
                    )
                    acp_sid = cid
                    self._acp_sessions[cid] = cid
                    self._acp_session_to_cid[cid] = cid
                except Exception as exc:
                    logger.debug("ACP /usage resume failed for %s: %s", cid[:8], exc)
                    return None
                finally:
                    self._acp_loading_sessions.discard(cid)

            if not self._acp_available_commands:
                await asyncio.sleep(0.05)
            if "usage" not in self._acp_available_commands:
                return None

            self._acp_capture_buffers[acp_sid] = []
            try:
                await self.acp_call(
                    "session/prompt",
                    {"sessionId": acp_sid, "prompt": [{"type": "text", "text": "/usage"}]},
                    timeout=15.0,
                )
                captured = "".join(self._acp_capture_buffers.get(acp_sid) or []).strip()
                if captured:
                    m_ctx = re.search(r"Context:\s*([0-9,]+)\s*/\s*([0-9,]+)\s*tokens", captured)
                    if m_ctx:
                        used_t = int(m_ctx.group(1).replace(",", ""))
                        limit_t = int(m_ctx.group(2).replace(",", ""))
                        if limit_t > 0:
                            ctx.context_used_tokens = used_t
                            ctx.context_limit_tokens = limit_t
                            ctx.context_used_pct = round(min(100.0, (used_t / limit_t) * 100.0), 2)
                            await self.broadcast({
                                "type": "context_usage",
                                "conversation_id": cid,
                                "used_tokens": used_t,
                                "limit_tokens": limit_t,
                                "used_pct": ctx.context_used_pct,
                            })
                    return captured
                return None
            except Exception as exc:
                logger.debug("ACP /usage failed for %s: %s", cid[:8], exc)
                return None
            finally:
                self._acp_capture_buffers.pop(acp_sid, None)

    _SESSION_IDLE_TTL = 30 * 60  # 30 minutes

    def _gc_idle_sessions(self) -> None:
        """Prune session contexts that have been idle beyond the TTL."""
        now = time.time()
        stale_cids = [
            cid
            for cid, ctx in self._sessions.items()
            if not ctx.is_running
            and cid != self.active_view_cid
            and (now - ctx.last_activity) > self._SESSION_IDLE_TTL
        ]
        for cid in stale_cids:
            self._sessions.pop(cid, None)
        if stale_cids:
            logger.info("GC'd %d idle session context(s): %s", len(stale_cids), [c[:8] for c in stale_cids])

    def _cleanup_auth(self) -> None:
        self.is_authenticating = False
        self.cached_auth_url = None
        if self.auth_master is not None:
            try:
                os.close(self.auth_master)
            except Exception:
                pass
            self.auth_master = None
        proc_to_kill = self.auth_proc
        self.auth_proc = None
        if proc_to_kill:
            if getattr(proc_to_kill, "stdin", None) is not None:
                try:
                    proc_to_kill.stdin.close()
                except Exception:
                    pass
            async def _reap_proc(p):
                try:
                    if p.returncode is None:
                        p.terminate()
                        try:
                            await asyncio.wait_for(p.wait(), timeout=0.5)
                        except (asyncio.TimeoutError, Exception):
                            if p.returncode is None:
                                p.kill()
                                try:
                                    await asyncio.wait_for(p.wait(), timeout=0.5)
                                except Exception:
                                    pass
                except Exception:
                    pass

            try:
                loop = asyncio.get_running_loop()
                loop.create_task(_reap_proc(proc_to_kill))
            except RuntimeError:
                try:
                    if proc_to_kill.returncode is None:
                        proc_to_kill.terminate()
                        proc_to_kill.kill()
                except Exception:
                    pass
        if self.auth_waiter_task and not self.auth_waiter_task.done():
            self.auth_waiter_task.cancel()
        self.auth_waiter_task = None
        if self.auth_watchdog_task and not self.auth_watchdog_task.done():
            self.auth_watchdog_task.cancel()
        self.auth_watchdog_task = None
        self.auth_turn_id = None
        self.auth_cid = None
        self._auth_is_reauth = False
        self._auth_token_target = None
        if self._auth_temp_home:
            try:
                temp_gdir = Path(self._auth_temp_home) / ".gemini" / "antigravity-cli"
                for fname in OAUTH_ALL_FILENAMES:
                    temp_tok = temp_gdir / fname
                    if temp_tok.exists():
                        wipe_file_zero_fill(temp_tok)
                shutil.rmtree(self._auth_temp_home, ignore_errors=True)
            except Exception:
                pass
            self._auth_temp_home = None

    def _secure_oauth_token(self) -> None:
        token_dir = HOME_DIR / ".gemini" / "antigravity-cli"
        try:
            token_dir.mkdir(parents=True, exist_ok=True)
            token_dir.chmod(0o700)
        except Exception:
            pass
        for fname in OAUTH_ALL_FILENAMES:
            token_src = token_dir / fname
            if token_src.exists():
                try:
                    token_src.chmod(0o600)
                except Exception:
                    pass
        # Strictly purge any insecure legacy copies on shared storage
        legacy_candidates = [
            Path("/storage/emulated/0/Documents/AgyStudio/antigravity-oauth-token"),
            Path("/storage/emulated/0/Documents/antigravity-oauth-token"),
        ]
        for bp in legacy_candidates:
            try:
                if bp.exists():
                    bp.unlink()
                    logger.info("Purged insecure legacy oauth token from %s", bp)
            except Exception:
                pass

    async def _on_auth_success(self) -> None:
        turn_id = self.auth_turn_id or "auth"
        pending_prompt = self._pending_auth_prompt
        pending_attachments = self._pending_auth_attachments
        target_cid = self._pending_auth_cid or self.auth_cid
        pending_ws = self._pending_auth_workspace
        pending_model = self._pending_auth_model
        pending_mode = self._pending_auth_mode
        pending_effort = self._pending_auth_effort
        self._clear_pending_auth()

        target_gdir = self._auth_token_target.parent if self._auth_token_target else GEMINI_DIR
        try:
            isolated_target = target_gdir.resolve() != GEMINI_DIR.resolve()
        except Exception:
            isolated_target = bool(self._auth_temp_home)
        promoted = False
        if isolated_target:
            src_tok, is_unified, raw_tok = _has_valid_oauth_in_dir(target_gdir)
            if src_tok is not None and raw_tok:
                try:
                    GEMINI_DIR.mkdir(parents=True, exist_ok=True)
                    os.chmod(str(GEMINI_DIR), 0o700)
                    if is_unified:
                        dst_tok = GEMINI_DIR / OAUTH_UNIFIED_TOKEN_FILENAME
                        dst_flag = GEMINI_DIR / OAUTH_UNIFIED_SESSION_FLAG
                        src_flag = target_gdir / OAUTH_UNIFIED_SESSION_FLAG
                        try:
                            flag_content = src_flag.read_text(encoding="utf-8") if src_flag.exists() else "1"
                        except Exception:
                            flag_content = "1"
                        atomic_write_secure(str(dst_tok), raw_tok, mode=0o600)
                        atomic_write_secure(str(dst_flag), flag_content, mode=0o600)
                        legacy_old = GEMINI_DIR / OAUTH_TOKEN_FILENAME
                        if legacy_old.exists():
                            wipe_file_zero_fill(legacy_old)
                        logger.info("Promoted newly authenticated unified OAuth token to %s", dst_tok)
                    else:
                        dst_tok = GEMINI_DIR / OAUTH_TOKEN_FILENAME
                        atomic_write_secure(str(dst_tok), raw_tok, mode=0o600)
                        for stale_u in (OAUTH_UNIFIED_TOKEN_FILENAME, OAUTH_UNIFIED_SESSION_FLAG):
                            stale_p = GEMINI_DIR / stale_u
                            if stale_p.exists():
                                wipe_file_zero_fill(stale_p)
                        logger.info("Promoted newly authenticated OAuth token to %s", dst_tok)
                    promoted = True
                except Exception as exc:
                    logger.warning("Failed promoting OAuth token from isolated HOME: %s", exc)
            else:
                logger.warning("Refused promoting invalid/missing OAuth payload from isolated HOME")

        self._secure_oauth_token()
        self._cleanup_auth()

        if (isolated_target and not promoted) or not is_oauth_token_valid():
            logger.warning("_on_auth_success invoked without a newly valid OAuth token (isolated=%s promoted=%s)", isolated_target, promoted)
            await self.broadcast({
                "type": "auth_failed",
                "error": "Authentication did not complete. Please sign in again.",
            })
            return

        # Zero chat pollution: overlay receives auth_success directly
        sync_google_oauth_to_keystore(force=True)
        account_info = get_google_account_info()
        await self.broadcast({"type": "auth_success", "account": account_info})
        await self.broadcast({"type": "account_status", **account_info})
        await self.broadcast({"type": "status", "conversation_id": target_cid, "state": "idle", "detail": "Ready"})
        if self.on_auth_success_cb:
            try:
                cb_res = self.on_auth_success_cb()
                if asyncio.iscoroutine(cb_res):
                    await cb_res
            except Exception as exc:
                logger.warning("Error in on_auth_success_cb: %s", exc)

        # Recycle ACP daemon so it picks up refreshed OAuth credentials (ARGON-V18-04)
        try:
            await self.recycle_acp_daemon()
        except Exception as exc:
            logger.warning("Error recycling ACP daemon after auth success: %s", exc)

        if pending_prompt:
            logger.info("Resuming pending prompt after successful authentication on [%s]: %s", target_cid or "active", pending_prompt[:60])
            await asyncio.sleep(0.5)
            asyncio.create_task(
                self.execute_turn(
                    pending_prompt,
                    conversation_id=target_cid,
                    attachments=pending_attachments,
                    model=pending_model,
                    mode=pending_mode,
                    effort=pending_effort,
                    workspace=pending_ws,
                )
            )

    async def submit_auth_code(self, code: str) -> bool:
        import urllib.parse

        clean_code = (code or "").strip().strip("'\"`")
        if "code=" in clean_code:
            m = re.search(r"[?&]code=([^&\s]+)", clean_code)
            if m:
                clean_code = urllib.parse.unquote(m.group(1))
        clean_code = clean_code.replace("\r", "").replace("\n", "").strip()

        if not clean_code:
            await self.broadcast({
                "type": "auth_failed",
                "error": "Authorization code cannot be empty.",
            })
            return False

        proc = self.auth_proc
        if not self.is_authenticating or not proc or not proc.stdin:
            await self.broadcast({
                "type": "auth_failed",
                "error": "No active authentication session waiting for a code. Please try signing in again.",
            })
            return False

        # Cancel background monitor & watchdog so submit_auth_code owns proc.communicate() cleanly
        if self.auth_waiter_task and not self.auth_waiter_task.done():
            self.auth_waiter_task.cancel()
            self.auth_waiter_task = None
        if self.auth_watchdog_task and not self.auth_watchdog_task.done():
            self.auth_watchdog_task.cancel()
            self.auth_watchdog_task = None

        target_gdir = self._auth_token_target.parent if self._auth_token_target else GEMINI_DIR

        try:
            proc.stdin.write((clean_code + "\n").encode("utf-8"))
            await proc.stdin.drain()
            try:
                proc.stdin.close()
            except Exception:
                pass

            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=20.0)
            output_tail = (
                ((stdout_b or b"").decode("utf-8", "replace") + "\n" + (stderr_b or b"").decode("utf-8", "replace")).strip()
            )

            found_tok, _is_u, _raw_t = _has_valid_oauth_in_dir(target_gdir)
            token_valid = found_tok is not None

            if proc.returncode == 0 and token_valid:
                await self._on_auth_success()
                return True

            sanitized_tail = redact_sensitive_auth_output(output_tail[-300:])
            found_names = sorted(p.name for p in target_gdir.iterdir()) if target_gdir.is_dir() else []
            logger.error(
                "agy login --no-browser failed (rc=%s, token_valid=%s, files=%s): %s",
                proc.returncode,
                token_valid,
                found_names,
                sanitized_tail,
            )
            lowered_tail = output_tail.lower()
            if "state mismatch" in lowered_tail:
                err_hint = "Authorization state mismatch. Tap Sign In with Google again and copy the newest code."
            elif "invalid_grant" in lowered_tail:
                err_hint = "Google rejected the code (it may have expired or already been used). Please try again."
            elif "bad request" in lowered_tail:
                err_hint = "The authorization code format was invalid. Please paste the code again."
            elif proc.returncode == 0 and not token_valid:
                err_hint = "Sign-in succeeded with Google, but credentials were not saved in the expected format. Please retry."
            else:
                err_hint = "Google rejected the authorization code (expired or already used). Please try again."
            await self.broadcast({
                "type": "auth_failed",
                "error": err_hint,
            })
            self._clear_pending_auth()
            self._cleanup_auth()
            return False
        except asyncio.TimeoutError:
            logger.error("agy login --no-browser timed out waiting for token exchange.")
            self._clear_pending_auth()
            await self.broadcast({
                "type": "auth_failed",
                "error": "Timed out exchanging authorization code with Google. Please try again.",
            })
            self._cleanup_auth()
            return False
        except Exception as exc:
            logger.exception("Error communicating with agy login process: %s", exc)
            self._clear_pending_auth()
            await self.broadcast({
                "type": "auth_failed",
                "error": "Error communicating with the authentication process. Please try again.",
            })
            self._cleanup_auth()
            return False

    async def trigger_in_app_login(
        self,
        turn_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        original_prompt: Optional[str] = None,
        original_attachments: Optional[list[dict[str, Any]]] = None,
        standalone: bool = False,
    ) -> None:
        """
        v1.10.0 Spec 02: Native `agy login --no-browser` flow over pipes (zero PTY/TUI scraping).
        Isolates HOME + XDG_CONFIG_HOME in internal ext4 TMP_DIR during re-auth so existing
        credentials stay intact if cancelled or failed.
        """
        import urllib.parse

        async with self._auth_lock:
            if self.is_authenticating:
                if self.cached_auth_url and self.auth_proc and self.auth_proc.returncode is None:
                    logger.info("Auth already in progress with cached URL; re-broadcasting.")
                    await self.broadcast({"type": "auth_url", "url": self.cached_auth_url})
                    await self.broadcast({"type": "open_external_url", "url": self.cached_auth_url})
                    await self.broadcast({
                        "type": "auth_required",
                        "conversation_id": conversation_id or self.auth_cid,
                        "reason": "reauth" if self._auth_is_reauth else ("expired" if ((conversation_id or self.auth_cid) and self._pending_auth_prompt) else "unauthenticated"),
                        "url": self.cached_auth_url,
                        "turn_id": turn_id,
                    })
                    return
                if self.auth_proc and self.auth_proc.returncode is None:
                    logger.info("Auth already in progress; awaiting URL.")
                    return

            effective_cid = (
                (conversation_id or self._pending_auth_cid or self.auth_cid)
                if (self._pending_auth_prompt or not standalone)
                else None
            )
            self._cleanup_auth()
            self.auth_cid = effective_cid
            if original_prompt:
                self._pending_auth_prompt = original_prompt
            if original_attachments:
                self._pending_auth_attachments = original_attachments

            logger.info("Initiating native `agy login --no-browser` OAuth flow (cid=%s)...", effective_cid or "none")
            try:
                env = _clean_cli_subprocess_env({"TERM": "xterm-256color"})
                existing_real_tok, _ = _find_active_oauth_token_file(GEMINI_DIR)
                already_signed_in = is_oauth_token_valid()
                self._auth_is_reauth = bool(already_signed_in and standalone and not self._pending_auth_prompt)

                if standalone or already_signed_in or (existing_real_tok is not None):
                    TMP_DIR.mkdir(parents=True, exist_ok=True)
                    temp_home = tempfile.mkdtemp(prefix="agy_auth_", dir=str(TMP_DIR))
                    os.chmod(temp_home, 0o700)
                    temp_gemini_dir = Path(temp_home) / ".gemini" / "antigravity-cli"
                    temp_gemini_dir.mkdir(parents=True, exist_ok=True)
                    os.chmod(str(temp_gemini_dir), 0o700)
                    temp_cfg_dir = Path(temp_home) / ".config"
                    temp_cfg_dir.mkdir(parents=True, exist_ok=True)
                    os.chmod(str(temp_cfg_dir), 0o700)
                    self._auth_temp_home = temp_home
                    self._auth_token_target = temp_gemini_dir / OAUTH_TOKEN_FILENAME
                    env["HOME"] = temp_home
                    env["XDG_CONFIG_HOME"] = str(temp_cfg_dir)
                else:
                    self._auth_temp_home = None
                    self._auth_token_target = GEMINI_DIR / OAUTH_TOKEN_FILENAME

                proc = await asyncio.create_subprocess_exec(
                    os.environ.get("AGY_BIN", str(AGY_BIN)),
                    "login",
                    "--no-browser",
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                    close_fds=True,
                )
                self.auth_proc = proc

                ansi_re = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
                oauth_url_ws_re = re.compile(
                    r"(https://accounts\.google\.com/o/oauth2/auth\?[^\s]+)\s"
                )
                oauth_url_any_re = re.compile(
                    r"(https://accounts\.google\.com/o/oauth2/auth\?[^\s]+)"
                )

                output = ""
                auth_url: Optional[str] = None
                start_time = time.time()
                while time.time() - start_time < 15.0:
                    if proc.stdout is None:
                        break
                    try:
                        chunk = await asyncio.wait_for(proc.stdout.read(2048), timeout=0.5)
                    except asyncio.TimeoutError:
                        if proc.returncode is not None:
                            break
                        continue
                    if not chunk:
                        clean_output = ansi_re.sub("", output)
                        m_eof = oauth_url_any_re.search(clean_output)
                        if m_eof:
                            auth_url = m_eof.group(1).strip()
                        break
                    output += chunk.decode("utf-8", "replace")
                    clean_output = ansi_re.sub("", output)
                    m_ws = oauth_url_ws_re.search(clean_output)
                    if m_ws:
                        auth_url = m_ws.group(1).strip()
                        break
                    if "authorization code" in clean_output.lower():
                        m_any = oauth_url_any_re.search(clean_output)
                        if m_any:
                            auth_url = m_any.group(1).strip()
                            break

                valid_url = False
                if auth_url and not re.search(r"[\x00-\x1f\x7f\s]", auth_url):
                    parsed = urllib.parse.urlparse(auth_url)
                    if (
                        parsed.scheme == "https"
                        and parsed.hostname == "accounts.google.com"
                        and parsed.path == "/o/oauth2/auth"
                        and parsed.username is None
                        and parsed.password is None
                    ):
                        valid_url = True

                if valid_url and auth_url:
                    self.is_authenticating = True
                    self.auth_turn_id = turn_id
                    self.auth_cid = effective_cid
                    self.cached_auth_url = auth_url

                    logger.info("Captured OAuth URL from agy login --no-browser: %s...", auth_url[:60])
                    await self.broadcast({"type": "auth_url", "url": auth_url})
                    await self.broadcast({"type": "open_external_url", "url": auth_url})
                    await self.broadcast(
                        {
                            "type": "auth_required",
                            "conversation_id": effective_cid,
                            "reason": "reauth" if self._auth_is_reauth else ("expired" if (effective_cid and self._pending_auth_prompt) else "unauthenticated"),
                            "url": auth_url,
                            "turn_id": turn_id,
                        }
                    )

                    async def _auth_watchdog():
                        try:
                            await asyncio.sleep(120.0)
                            if self.is_authenticating and self.auth_proc == proc:
                                logger.warning("Auth session timed out after 120s watchdog. Terminating login process.")
                                await self.broadcast({
                                    "type": "auth_failed",
                                    "error": "Authentication timed out after 2 minutes. Please try again.",
                                })
                                self._cleanup_auth()
                        except asyncio.CancelledError:
                            pass

                    self.auth_watchdog_task = asyncio.create_task(_auth_watchdog())

                    async def _monitor_proc():
                        try:
                            rc = await proc.wait()
                            mon_gdir = self._auth_token_target.parent if self._auth_token_target else GEMINI_DIR
                            found_t, _is_u, _raw_t = _has_valid_oauth_in_dir(mon_gdir)
                            has_valid_tok = found_t is not None
                            if rc == 0 and self.is_authenticating and self.auth_proc == proc and has_valid_tok:
                                await self._on_auth_success()
                            elif self.is_authenticating and self.auth_proc == proc:
                                logger.info("agy login exited with rc=%s (has_valid_tok=%s)", rc, has_valid_tok)
                        except asyncio.CancelledError:
                            pass
                        except Exception as exc:
                            logger.warning("Auth monitor error: %s", exc)

                    self.auth_waiter_task = asyncio.create_task(_monitor_proc())
                else:
                    stderr_tail = ""
                    if proc.stderr and proc.returncode is not None:
                        try:
                            stderr_tail = (await asyncio.wait_for(proc.stderr.read(1024), timeout=1.0)).decode("utf-8", "replace")
                        except Exception:
                            pass
                    logger.error(
                        "Failed to capture valid OAuth URL from agy login --no-browser (rc=%s): %s",
                        proc.returncode,
                        redact_sensitive_auth_output((output + " " + stderr_tail)[-300:]),
                    )
                    await self.broadcast({
                        "type": "auth_failed",
                        "error": "Could not automatically generate Google OAuth session. Please retry.",
                    })
                    self._cleanup_auth()
            except Exception as exc:
                err_msg = str(exc).strip() or repr(exc)
                logger.exception("Error during in-app login initialization: %s", err_msg)
                await self.broadcast({
                    "type": "auth_failed",
                    "error": f"Sign-in initialization error: {err_msg}",
                })
                self._cleanup_auth()

    async def logout_google_account(self) -> dict[str, Any]:
        """Logs out via `agy logout` (best-effort), wipes local & Keystore OAuth credentials, and stops ACP daemon."""
        global _last_synced_oauth_sha256, _last_oauth_hydrate_miss_ts
        async with self._auth_lock:
            self._clear_pending_auth()
            self._cleanup_auth()
            try:
                rc, _out, err = await _run_agy_cli(["logout"], timeout=5.0)
                if rc != 0:
                    logger.debug("agy logout returned rc=%s: %s", rc, err.strip()[:120])
            except Exception as exc:
                logger.debug("agy logout best-effort call failed: %s", exc)

            for fname in OAUTH_ALL_FILENAMES:
                token_file = GEMINI_DIR / fname
                try:
                    if token_file.exists():
                        wipe_file_zero_fill(token_file)
                        logger.info("Wiped OAuth file on logout: %s", token_file)
                except Exception as exc:
                    logger.warning("Failed removing OAuth file %s: %s", fname, exc)
            _last_synced_oauth_sha256 = None
            query_keystore_vault("delete_key", name=OAUTH_VAULT_KEY)
            _last_oauth_hydrate_miss_ts = time.time()
            self._secure_oauth_token()

        # Terminate ACP daemon without respawning so no stale in-memory credentials remain
        async with self.acp_lock:
            if self.acp_proc is not None:
                try:
                    self.acp_proc.terminate()
                    await asyncio.wait_for(self.acp_proc.wait(), timeout=2.0)
                except Exception:
                    try:
                        self.acp_proc.kill()
                    except Exception:
                        pass
                self.acp_proc = None
                self._acp_initialized = False
            self._acp_sessions.clear()
            self._acp_session_to_cid.clear()
            self._acp_default_model = None
            self._acp_available_commands.clear()
            self._acp_capture_buffers.clear()
            self._acp_supports_fork = False
            self._pending_requests.clear()
            if self._acp_reader_task and not self._acp_reader_task.done():
                self._acp_reader_task.cancel()
            if self._acp_stderr_task and not self._acp_stderr_task.done():
                self._acp_stderr_task.cancel()

        return get_google_account_info()

    async def _consume_stdout_stream(
        self,
        stream: Optional[asyncio.StreamReader] = None,
        ctx: Optional[SessionExecutionContext] = None,
        turn_id: str = "",
        usage_summary: Optional[dict[str, int]] = None,
        initial_line: Optional[str] = None,
    ) -> bool:
        acp_stream = stream or (self.acp_proc.stdout if self.acp_proc else None)
        if not acp_stream:
            return False

        while True:
            try:
                raw_line = await acp_stream.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue

                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug("ACP non-JSON line ignored: %s", line[:200])
                    continue

                if not isinstance(msg, dict):
                    continue

                method = msg.get("method")
                if method:
                    await self._handle_acp_notification(msg)
                    continue

                req_id = msg.get("id")
                if req_id is not None and req_id in self._pending_requests:
                    fut = self._pending_requests[req_id]
                    if not fut.done():
                        if "error" in msg:
                            err_obj = msg.get("error") or {}
                            err_code = err_obj.get("code", -32000)
                            err_msg = err_obj.get("message", "ACP Error")
                            fut.set_exception(AcpRpcError(err_code, err_msg))
                        else:
                            fut.set_result(msg.get("result", {}))
                    continue

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("Error in ACP stdout consumer: %s", e)

        # Fail any pending requests upon ACP stdout reader termination
        for req_id, fut in list(self._pending_requests.items()):
            if not fut.done():
                fut.set_exception(RuntimeError("ACP daemon process terminated unexpectedly"))
        self._pending_requests.clear()
        self._acp_initialized = False
        return True

    async def _consume_stderr_stream(
        self,
        ctx: Optional[SessionExecutionContext] = None,
        turn_id: str = "",
    ) -> str:
        stream = self.acp_proc.stderr if self.acp_proc else None
        if not stream:
            return ""
        chunks: list[str] = []
        while True:
            try:
                raw_line = await stream.readline()
                if not raw_line:
                    break
                decoded = raw_line.decode("utf-8", errors="replace")
                chunks.append(decoded)
                logger.debug("ACP stderr: %s", decoded.strip())
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("Error in ACP stderr consumer: %s", e)
                break
        return "".join(chunks)

    async def _demux_json_event(
        self,
        ctx: SessionExecutionContext,
        turn_id: str,
        event: dict[str, Any],
        usage_summary: dict[str, int],
    ) -> bool:
        """
        Normalizes polymorphic NDJSON events from `agy --output-format stream-json`
        and `--print` outputs into frontend WebSocket frames.
        """
        emitted = False

        # 1. Capture conversation_id if present in any frame
        conv_id = event.get("conversation_id") or event.get("session_id")
        if isinstance(conv_id, str) and conv_id and not ctx.conversation_id:
            ctx.conversation_id = conv_id

        # 2. Extract token usage telemetry if present
        usage = event.get("usage") or (event.get("message") or {}).get("usage")
        if isinstance(usage, dict):
            for k in ("input_tokens", "output_tokens", "thinking_tokens"):
                if isinstance(usage.get(k), int):
                    usage_summary[k] = max(usage_summary[k], usage[k])

        etype = str(event.get("event") or event.get("type") or "").lower()

        if etype == "acp_update":
            update = event.get("update") or {}
            su_type = update.get("sessionUpdate")

            if su_type == "agent_message_chunk":
                content = update.get("content") or {}
                if isinstance(content, dict):
                    text_delta = content.get("text") or ""
                elif isinstance(content, str):
                    text_delta = content
                elif isinstance(content, list):
                    text_delta = "".join(c.get("text", "") if isinstance(c, dict) else str(c) for c in content)
                else:
                    text_delta = str(update.get("text") or "")

                msg_id = update.get("messageId")
                clean_msg_id = msg_id.strip() if (isinstance(msg_id, str) and msg_id.strip()) else None
                if clean_msg_id and ctx.active_snapshot:
                    ctx.active_snapshot.message_id = clean_msg_id

                if text_delta:
                    emitted = True
                    self._streamed_turn_ids.add(turn_id)
                    if ctx.active_snapshot:
                        ctx.active_snapshot.raw_markdown += text_delta
                    tok_payload: dict[str, Any] = {
                        "type": "agent_token",
                        "conversation_id": ctx.conversation_id,
                        "turn_id": turn_id,
                        "delta": text_delta,
                    }
                    if clean_msg_id:
                        tok_payload["message_id"] = clean_msg_id
                    await self.broadcast(tok_payload)

            elif su_type == "agent_thought_chunk":
                content = update.get("content") or {}
                if isinstance(content, dict):
                    thought_delta = content.get("text") or ""
                elif isinstance(content, str):
                    thought_delta = content
                elif isinstance(content, list):
                    thought_delta = "".join(c.get("text", "") if isinstance(c, dict) else str(c) for c in content)
                else:
                    thought_delta = str(update.get("text") or "")

                msg_id = update.get("messageId")
                clean_msg_id = msg_id.strip() if (isinstance(msg_id, str) and msg_id.strip()) else None
                if clean_msg_id and ctx.active_snapshot and not ctx.active_snapshot.message_id:
                    ctx.active_snapshot.message_id = clean_msg_id

                if thought_delta:
                    emitted = True
                    if ctx.active_snapshot:
                        ctx.active_snapshot.raw_thoughts += thought_delta
                    th_payload: dict[str, Any] = {
                        "type": "agent_thought",
                        "conversation_id": ctx.conversation_id,
                        "turn_id": turn_id,
                        "delta": thought_delta,
                    }
                    if clean_msg_id:
                        th_payload["message_id"] = clean_msg_id
                    await self.broadcast(th_payload)

            elif su_type == "tool_call":
                t_id = update.get("toolCallId") or f"tc-{uuid.uuid4().hex[:6]}"
                t_name = update.get("name") or "tool"
                t_args = update.get("args") or {}
                ctx.last_tool_summary = str(t_args.get("toolSummary") or t_args.get("CommandLine") or t_name)
                ctx.last_tool_command = str(t_args.get("CommandLine") or "")
                ctx.last_tool_time = time.time()
                tool_record = {
                    "turn_id": turn_id,
                    "tool_id": t_id,
                    "name": t_name,
                    "args": t_args,
                    "status": "running",
                    "output": "",
                }
                if ctx.active_snapshot:
                    ctx.active_snapshot.tool_calls.append(tool_record)
                await self.broadcast({
                    "type": "tool_call",
                    "conversation_id": ctx.conversation_id,
                    **tool_record,
                })
                meta = self.storage.get_conversation_meta(ctx.conversation_id)
                emit_native_notif_event({
                    "event": "live_progress",
                    "conversation_id": ctx.conversation_id,
                    "title": meta.get("title") or f"Session {ctx.conversation_id[:8]}",
                    "status": f"Tool: {t_name}",
                    "elapsed": time.time() - (ctx.active_snapshot.start_time if ctx.active_snapshot else time.time()),
                    "last_tool": f"{t_name}: {str(t_args)[:60]}",
                    "tool_count": len(ctx.active_snapshot.tool_calls) if ctx.active_snapshot else 1,
                })

                if t_name in ("run_command", "schedule"):
                    self._bg_watcher_wakeup.set()
                if t_name == "manage_task" and "kill" in str(t_args.get("Action", "")).lower():
                    raw_tid = str(t_args.get("TaskId") or "").strip()
                    m_tid = re.search(r"task-\d+", raw_tid)
                    t_canon = m_tid.group(0) if m_tid else raw_tid
                    if t_canon:
                        self.stop_background_task(ctx.conversation_id, t_canon)
                        t_pop = self.active_background_tasks.pop(f"{ctx.conversation_id}/{t_canon}", None) or self.active_background_tasks.pop(t_canon, None)
                        self._seen_completed_tasks.add(f"{ctx.conversation_id}/{t_canon}")
                        dur = (time.time() - t_pop.get("start_time", time.time())) if t_pop else 0.0
                        sm = (t_pop.get("summary") if t_pop else None) or t_canon
                        await self.broadcast({
                            "type": "background_task_completed",
                            "conversation_id": ctx.conversation_id,
                            "task_id": t_canon,
                            "summary": sm,
                            "exit_code": 137,
                            "duration": dur,
                            "output_snippet": "Task cancelled by agent.",
                            "cancelled": True,
                            "status": "cancelled",
                        })

            elif su_type == "tool_call_update":
                t_id = update.get("toolCallId")
                t_status = update.get("status") or "completed"
                raw_out = update.get("rawOutput") or {}
                t_out = raw_out.get("output") or update.get("output") or ""
                t_name = update.get("name") or ""
                t_args = update.get("args") or {}

                if "cancelled" in str(t_out).lower() or "canceled" in str(t_out).lower():
                    for m in re.finditer(r"task-\d+", str(t_out)):
                        t_c = m.group(0)
                        self.stop_background_task(ctx.conversation_id, t_c)
                        t_pop = self.active_background_tasks.pop(f"{ctx.conversation_id}/{t_c}", None) or self.active_background_tasks.pop(t_c, None)
                        self._seen_completed_tasks.add(f"{ctx.conversation_id}/{t_c}")
                        dur = (time.time() - t_pop.get("start_time", time.time())) if t_pop else 0.0
                        sm = (t_pop.get("summary") if t_pop else None) or t_c
                        await self.broadcast({
                            "type": "background_task_completed",
                            "conversation_id": ctx.conversation_id,
                            "task_id": t_c,
                            "summary": sm,
                            "exit_code": 137,
                            "duration": dur,
                            "output_snippet": "Task cancelled by agent.",
                            "cancelled": True,
                            "status": "cancelled",
                        })

                if ctx.active_snapshot:
                    for tc in ctx.active_snapshot.tool_calls:
                        if tc.get("tool_id") == t_id:
                            tc["status"] = t_status
                            if t_out:
                                tc["output"] = str(t_out)[:4000]
                            if not t_name and tc.get("name"):
                                t_name = tc["name"]
                            if not t_args and tc.get("args"):
                                t_args = tc["args"]
                            break

                await self.broadcast({
                    "type": "tool_call",
                    "conversation_id": ctx.conversation_id,
                    "turn_id": turn_id,
                    "tool_id": t_id,
                    "name": t_name,
                    "args": t_args,
                    "status": t_status,
                    "output": str(t_out)[:4000],
                })

            elif su_type == "usage_update":
                used = int(update.get("used") or 0)
                size = int(update.get("size") or 0)
                u_meta = (update.get("_meta") or {}).get("antigravity") or {}
                turn_usage = u_meta.get("turnUsage") if isinstance(u_meta, dict) else None
                if isinstance(turn_usage, dict):
                    if isinstance(turn_usage.get("inputTokens"), int):
                        usage_summary["input_tokens"] = max(usage_summary["input_tokens"], turn_usage["inputTokens"])
                    if isinstance(turn_usage.get("outputTokens"), int):
                        usage_summary["output_tokens"] = max(usage_summary["output_tokens"], turn_usage["outputTokens"])
                    if isinstance(turn_usage.get("thoughtTokens"), int):
                        usage_summary["thinking_tokens"] = max(usage_summary["thinking_tokens"], turn_usage["thoughtTokens"])
                ctx.context_used_tokens = used
                if size > 0:
                    ctx.context_limit_tokens = size
                    ctx.context_used_pct = round(min(100.0, (used / size) * 100.0), 2)
                await self.broadcast({
                    "type": "context_usage",
                    "conversation_id": ctx.conversation_id,
                    "used_tokens": ctx.context_used_tokens,
                    "limit_tokens": ctx.context_limit_tokens,
                    "used_pct": ctx.context_used_pct,
                })

            elif su_type == "available_commands_update":
                cmds = update.get("availableCommands") or []
                self._acp_available_commands = {
                    str(c.get("name")) for c in cmds if isinstance(c, dict) and c.get("name")
                }
                await self.broadcast({
                    "type": "available_commands",
                    "commands": cmds,
                })

            elif su_type == "session_info_update":
                new_title = update.get("title")
                if new_title and ctx.conversation_id:
                    self.storage.rename_conversation(ctx.conversation_id, new_title)
                    ctx.title = new_title
                    await self.broadcast({
                        "type": "session_renamed",
                        "conversation_id": ctx.conversation_id,
                        "title": new_title,
                        "silent": True,
                    })
                    await self.broadcast({
                        "type": "session_title_updated",
                        "conversation_id": ctx.conversation_id,
                        "title": new_title,
                    })

            return emitted

        # 3. Handle Antigravity Native "step_update" streaming events
        if etype == "step_update" and isinstance(event.get("step_update"), dict):
            su = event["step_update"]
            cid = su.get("conversation_id")
            if cid and not ctx.conversation_id:
                ctx.conversation_id = cid

            # Usage telemetry if in step_update
            su_usage = su.get("usage")
            if isinstance(su_usage, dict):
                for k in ("input_tokens", "output_tokens", "thinking_tokens"):
                    if isinstance(su_usage.get(k), int):
                        usage_summary[k] = max(usage_summary[k], su_usage[k])

            # Text delta (streaming response tokens)
            text_delta = su.get("text_delta") or su.get("delta")
            if isinstance(text_delta, str) and text_delta:
                emitted = True
                self._streamed_turn_ids.add(turn_id)
                if ctx.active_snapshot:
                    ctx.active_snapshot.raw_markdown += text_delta
                await self.broadcast(
                    {"type": "agent_token", "conversation_id": ctx.conversation_id, "turn_id": turn_id, "delta": text_delta}
                )

            # Thinking delta (streaming reasoning tokens)
            thought_delta = (
                su.get("thinking_delta")
                or su.get("thought_delta")
                or su.get("thinking")
                or su.get("thought")
            )
            if isinstance(thought_delta, str) and thought_delta:
                emitted = True
                if ctx.active_snapshot:
                    ctx.active_snapshot.raw_thoughts += thought_delta
                await self.broadcast(
                    {"type": "agent_thought", "conversation_id": ctx.conversation_id, "turn_id": turn_id, "delta": thought_delta}
                )

            # Tool call or execution
            if (
                su.get("step_type") in ("tool", "tool_call", "tool_use")
                or "tool_call" in su
                or "tool_info" in su
                or "tool_name" in su
            ):
                tool_info = su.get("tool_info") or su.get("tool_call") or su
                t_id = str(tool_info.get("id") or tool_info.get("tool_id") or su.get("step_index") or f"tc-{uuid.uuid4().hex[:6]}")
                t_name = str(su.get("tool_name") or tool_info.get("name") or tool_info.get("tool_name") or "tool")
                t_args = tool_info.get("parameters") or tool_info.get("args") or tool_info.get("arguments") or tool_info.get("input") or {}
                t_status = "completed" if su.get("state") == "DONE" else "running"
                t_out = tool_info.get("output") or tool_info.get("result") or su.get("output") or ""
                emitted = True
                tool_record = {
                    "turn_id": turn_id,
                    "tool_id": t_id,
                    "name": t_name,
                    "args": t_args,
                    "status": t_status,
                    "output": str(t_out)[:4000] if t_out else "",
                }
                if ctx.active_snapshot:
                    found = False
                    for idx_tc, tc_item in enumerate(ctx.active_snapshot.tool_calls):
                        if tc_item.get("tool_id") == t_id:
                            ctx.active_snapshot.tool_calls[idx_tc] = tool_record
                            found = True
                            break
                    if not found:
                        ctx.active_snapshot.tool_calls.append(tool_record)
                await self.broadcast(
                    {
                        "type": "tool_call",
                        "conversation_id": ctx.conversation_id,
                        **tool_record,
                    }
                )
                if ctx.active_snapshot:
                    meta = self.storage.get_conversation_meta(ctx.conversation_id)
                    emit_native_notif_event(
                        {
                            "event": "live_progress",
                            "conversation_id": ctx.conversation_id,
                            "title": meta.get("title") or f"Session {ctx.conversation_id[:8]}",
                            "status": f"Tool: {t_name}",
                            "elapsed": time.time() - ctx.active_snapshot.start_time,
                            "last_tool": f"{t_name}: {str(t_args)[:60]}",
                            "tool_count": len(ctx.active_snapshot.tool_calls),
                        }
                    )

            return emitted

        # 4. Handle Antigravity Native "result" event
        if etype == "result" and isinstance(event.get("result"), dict):
            res = event["result"]
            cid = res.get("conversation_id")
            if cid and not ctx.conversation_id:
                ctx.conversation_id = cid

            err_msg = str(res.get("error") or "")
            err_lower = err_msg.lower()
            if res.get("status") == "ERROR" and (
                "authentication required" in err_lower
                or "accounts.google.com/o/oauth2/auth" in err_lower
                or "you are not logged into antigravity" in err_lower
                or "error getting token source" in err_lower
                or "authentication failed" in err_lower
                or "unauthenticated" in err_lower
                or "invalid_grant" in err_lower
                or "please log in" in err_lower
                or "please visit the url to log in" in err_lower
            ):
                logger.warning("Auth failure detected in result event: %s", err_msg)
                self._auth_required_detected = True
                if ctx.active_proc and ctx.active_proc.returncode is None:
                    try:
                        ctx.active_proc.terminate()
                    except Exception:
                        pass
                return False

            res_usage = res.get("usage")
            if isinstance(res_usage, dict):
                for k in ("input_tokens", "output_tokens", "thinking_tokens"):
                    if isinstance(res_usage.get(k), int):
                        usage_summary[k] = max(usage_summary[k], res_usage[k])

            # If tokens were not incrementally streamed, emit final response
            final_resp = res.get("response")
            if turn_id not in self._streamed_turn_ids and isinstance(final_resp, str) and final_resp:
                emitted = True
                if ctx.active_snapshot:
                    ctx.active_snapshot.raw_markdown += final_resp
                await self.broadcast(
                    {"type": "agent_token", "conversation_id": ctx.conversation_id, "turn_id": turn_id, "delta": final_resp}
                )
            return emitted

        # 4b. Handle explicit "error" event
        if etype == "error":
            err_str = str(event.get("error") or event.get("message") or "")
            err_lower = err_str.lower()
            if (
                "authentication required" in err_lower
                or "accounts.google.com/o/oauth2/auth" in err_lower
                or "you are not logged into antigravity" in err_lower
                or "error getting token source" in err_lower
                or "authentication failed" in err_lower
                or "unauthenticated" in err_lower
                or "invalid_grant" in err_lower
                or "please log in" in err_lower
                or "please visit the url to log in" in err_lower
            ):
                logger.warning("Auth failure detected in error event: %s", err_str)
                self._auth_required_detected = True
                if ctx.active_proc and ctx.active_proc.returncode is None:
                    try:
                        ctx.active_proc.terminate()
                    except Exception:
                        pass
                return False

        # 5. Handle Antigravity Native "init" event
        if etype == "init":
            cid = event.get("conversation_id")
            if cid and (not ctx.conversation_id or ctx.conversation_id.startswith("session-")):
                old_cid = ctx.conversation_id
                if old_cid != cid:
                    ctx.conversation_id = cid
                    self._sessions[cid] = ctx
                    if old_cid:
                        self._sessions.pop(old_cid, None)
                        self._migrated_cids[old_cid] = cid
                    if self.active_view_cid == old_cid:
                        self.active_view_cid = cid
                    await self.broadcast(
                        {
                            "type": "conversation_assigned",
                            "old_conversation_id": old_cid,
                            "conversation_id": cid,
                        }
                    )
                    emit_native_notif_event(
                        {
                            "event": "conversation_assigned",
                            "old_conversation_id": old_cid,
                            "conversation_id": cid,
                        }
                    )
                    await self.broadcast(
                        {
                            "type": "session_list",
                            "sessions": self.get_all_sessions(limit=80),
                        }
                    )
            return emitted

        # 6. Handle Anthropic/Gemini style content_block_delta events
        if etype == "content_block_delta":
            delta = event.get("delta") or {}
            dtype = str(delta.get("type") or "").lower()
            if "thinking" in dtype or "thought" in dtype:
                text = delta.get("thinking") or delta.get("text") or ""
                if text:
                    emitted = True
                    if ctx.active_snapshot:
                        ctx.active_snapshot.raw_thoughts += text
                    await self.broadcast(
                        {"type": "agent_thought", "conversation_id": ctx.conversation_id, "turn_id": turn_id, "delta": text}
                    )
                return emitted
            text = delta.get("text") or ""
            if text:
                emitted = True
                if ctx.active_snapshot:
                    ctx.active_snapshot.raw_markdown += text
                await self.broadcast(
                    {"type": "agent_token", "conversation_id": ctx.conversation_id, "turn_id": turn_id, "delta": text}
                )
            return emitted

        # 4. Handle direct thinking / reasoning events
        if etype in ("thinking", "thought", "reasoning") or (
            isinstance(event.get("thinking"), str) and not event.get("response")
        ):
            thought_delta = (
                event.get("thinking")
                or event.get("thought")
                or event.get("delta")
                or event.get("text")
                or ""
            )
            if isinstance(thought_delta, str) and thought_delta:
                emitted = True
                if ctx.active_snapshot:
                    ctx.active_snapshot.raw_thoughts += thought_delta
                await self.broadcast(
                    {"type": "agent_thought", "conversation_id": ctx.conversation_id, "turn_id": turn_id, "delta": thought_delta}
                )
            return emitted

        # 5. Handle tool call / tool execution events
        if etype in ("tool_call", "tool_use", "tool_result", "tool_execution") or "tool_call" in event:
            tool_obj = event.get("tool_call") or event.get("tool_use") or event
            t_id = str(tool_obj.get("id") or tool_obj.get("tool_id") or f"tc-{uuid.uuid4().hex[:6]}")
            t_name = str(
                tool_obj.get("name")
                or tool_obj.get("tool_name")
                or (tool_obj.get("function") or {}).get("name")
                or "tool"
            )
            t_args = (
                tool_obj.get("args")
                or tool_obj.get("arguments")
                or tool_obj.get("input")
                or {}
            )
            t_out = tool_obj.get("output") or tool_obj.get("result") or event.get("output") or ""
            t_status = "completed" if (etype == "tool_result" or t_out) else "running"

            emitted = True
            tool_record = {
                "turn_id": turn_id,
                "tool_id": t_id,
                "name": t_name,
                "args": t_args,
                "status": t_status,
                "output": str(t_out)[:4000] if t_out else "",
            }
            if ctx.active_snapshot:
                found = False
                for idx_tc, tc_item in enumerate(ctx.active_snapshot.tool_calls):
                    if tc_item.get("tool_id") == t_id:
                        ctx.active_snapshot.tool_calls[idx_tc] = tool_record
                        found = True
                        break
                if not found:
                    ctx.active_snapshot.tool_calls.append(tool_record)
            await self.broadcast(
                {
                    "type": "tool_call",
                    "conversation_id": ctx.conversation_id,
                    **tool_record,
                }
            )
            if ctx.active_snapshot:
                meta = self.storage.get_conversation_meta(ctx.conversation_id)
                emit_native_notif_event(
                    {
                        "event": "live_progress",
                        "conversation_id": ctx.conversation_id,
                        "title": meta.get("title") or f"Session {ctx.conversation_id[:8]}",
                        "status": f"Tool: {tool_record.get('name')}",
                        "elapsed": time.time() - ctx.active_snapshot.start_time,
                        "last_tool": f"{tool_record.get('name')}: {str(tool_record.get('args'))[:60]}",
                        "tool_count": len(ctx.active_snapshot.tool_calls),
                    }
                )
            return emitted

        # 6. Handle structured assistant message envelope
        if etype == "assistant" and isinstance(event.get("message"), dict):
            msg = event["message"]
            content_list = msg.get("content")
            if isinstance(content_list, list):
                for block in content_list:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype in ("thinking", "thought") and block.get("thinking"):
                        emitted = True
                        if ctx.active_snapshot:
                            ctx.active_snapshot.raw_thoughts += block["thinking"]
                        await self.broadcast(
                            {
                                "type": "agent_thought",
                                "conversation_id": ctx.conversation_id,
                                "turn_id": turn_id,
                                "delta": block["thinking"],
                            }
                        )
                    elif btype == "tool_use":
                        emitted = True
                        t_rec = {
                            "turn_id": turn_id,
                            "tool_id": block.get("id") or f"tc-{uuid.uuid4().hex[:6]}",
                            "name": block.get("name") or "tool",
                            "args": block.get("input") or {},
                            "status": "running",
                            "output": "",
                        }
                        if ctx.active_snapshot:
                            ctx.active_snapshot.tool_calls.append(t_rec)
                        await self.broadcast(
                            {
                                "type": "tool_call",
                                "conversation_id": ctx.conversation_id,
                                **t_rec,
                            }
                        )
                        if ctx.active_snapshot:
                            meta = self.storage.get_conversation_meta(ctx.conversation_id)
                            emit_native_notif_event(
                                {
                                    "event": "live_progress",
                                    "conversation_id": ctx.conversation_id,
                                    "title": meta.get("title") or f"Session {ctx.conversation_id[:8]}",
                                    "status": f"Tool: {t_rec.get('name')}",
                                    "elapsed": time.time() - ctx.active_snapshot.start_time,
                                    "last_tool": f"{t_rec.get('name')}: {str(t_rec.get('args'))[:60]}",
                                    "tool_count": len(ctx.active_snapshot.tool_calls),
                                }
                            )
                    elif btype == "text" and block.get("text"):
                        emitted = True
                        if ctx.active_snapshot:
                            ctx.active_snapshot.raw_markdown += block["text"]
                        await self.broadcast(
                            {
                                "type": "agent_token",
                                "conversation_id": ctx.conversation_id,
                                "turn_id": turn_id,
                                "delta": block["text"],
                            }
                        )
                return emitted

        # 7. Handle single-shot `--print` / final result JSON
        if isinstance(event.get("response"), str) and event["response"]:
            if turn_id not in self._streamed_turn_ids:
                emitted = True
                if ctx.active_snapshot:
                    ctx.active_snapshot.raw_markdown += event["response"]
                await self.broadcast(
                    {
                        "type": "agent_token",
                        "conversation_id": ctx.conversation_id,
                        "turn_id": turn_id,
                        "delta": event["response"],
                    }
                )
            return emitted

        # 8. Handle generic text / delta frames
        for key in ("delta", "text", "content"):
            val = event.get(key)
            if isinstance(val, str) and val:
                emitted = True
                if ctx.active_snapshot:
                    ctx.active_snapshot.raw_markdown += val
                await self.broadcast(
                    {"type": "agent_token", "conversation_id": ctx.conversation_id, "turn_id": turn_id, "delta": val}
                )
                return emitted

        return emitted

    async def abort_turn(self, conversation_id: Optional[str] = None) -> bool:
        target_cid = conversation_id or self.active_view_cid
        if target_cid and target_cid in self._migrated_cids:
            target_cid = self._migrated_cids[target_cid]
        if not target_cid or target_cid not in self._sessions:
            for c in self._sessions.values():
                if c.is_running:
                    target_cid = c.conversation_id
                    break

        if not target_cid or target_cid not in self._sessions:
            return False

        ctx = self._sessions[target_cid]
        ctx.interrupted = True
        self.cancel_pending_permissions(target_cid)

        acp_session_id = self._acp_sessions.get(target_cid, target_cid)
        logger.info("Sending session/cancel notification to ACP session [%s]", target_cid[:8])
        await self.acp_notify("session/cancel", {"sessionId": acp_session_id})

        if ctx.active_proc and ctx.active_proc.returncode is None:
            try:
                pgid = os.getpgid(ctx.active_proc.pid)
                os.killpg(pgid, signal.SIGINT)
            except Exception:
                pass

        return True

    async def abort_current_turn(self, conversation_id: Optional[str] = None) -> bool:
        return await self.abort_turn(conversation_id)

    # -----------------------------------------------------------------------
    # In-App Read-Only File Preview & Line Navigation (Module 07)
    # -----------------------------------------------------------------------
    MAX_PREVIEW_BYTES = 2 * 1024 * 1024        # 2 MB hard cap for file read
    MAX_HIGHLIGHT_BYTES = 256 * 1024           # 256 KB cap for client syntax highlighting
    MAX_CLIPBOARD_BYTES = 512 * 1024           # 512 KB cap for Android Binder clipboard

    ALLOWED_ROOT_PREFIXES = (
        "/storage/emulated/0",
        "/data/media/0",
        "/data/data/ai.agy.app/files",
    )

    DENIED_PATH_SEGMENTS = {
        ".ssh", ".gnupg", ".gemini", ".aws", ".kube",
        "shared_prefs", "databases", "keystore",
    }
    DENIED_FILENAMES = {
        ".env", ".env.local", ".env.production", ".netrc", ".git-credentials",
    }

    IMAGE_MIME_MAP = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".svg": "image/svg+xml",
    }

    def _resolve_and_validate_preview_path(self, raw_path: str, client_workspace: Optional[str] = None) -> tuple[bool, str, str]:
        """Returns (is_valid, resolved_path, error_message)."""
        if not raw_path or not isinstance(raw_path, str):
            return False, "", "Empty or invalid file path."

        clean = raw_path.strip()
        if clean.lower().startswith("file://"):
            clean = clean[7:]
            if clean.startswith("localhost/"):
                clean = clean[9:]

        # Normalize Android /sdcard symlink aliases before realpath
        if clean.startswith("/sdcard/"):
            clean = "/storage/emulated/0/" + clean[8:]
        elif clean.startswith("/storage/self/primary/"):
            clean = "/storage/emulated/0/" + clean[22:]

        clean = os.path.expanduser(clean)
        if not os.path.isabs(clean):
            base_ws = client_workspace or getattr(self, "active_workspace", None) or os.getcwd()
            clean = os.path.join(base_ws, clean)

        real_path = os.path.realpath(clean)

        # 1. Block pseudo-filesystems (/proc, /sys, /dev) unconditionally
        if real_path.startswith(("/proc/", "/sys/", "/dev/")):
            return False, real_path, "Access to system pseudo-filesystems is restricted."

        # 2. Enforce allowed root prefixes using os.path.commonpath
        allowed = False
        for prefix in self.ALLOWED_ROOT_PREFIXES:
            real_prefix = os.path.realpath(prefix)
            try:
                if os.path.commonpath([real_path, real_prefix]) == real_prefix:
                    allowed = True
                    break
            except ValueError:
                continue

        if not allowed:
            return False, real_path, "Path is outside permitted workspace and storage roots."

        # 3. Block sensitive credential directories & secret files
        parts = set(real_path.split(os.sep))
        if parts.intersection(self.DENIED_PATH_SEGMENTS):
            return False, real_path, "Access to protected credential or configuration directories is denied."

        basename = os.path.basename(real_path)
        if basename in self.DENIED_FILENAMES or basename.startswith(".env."):
            return False, real_path, "Access to sensitive environment secret files is denied."

        return True, real_path, ""

    def _read_preview_file_sync(self, real_path: str, has_line_anchor: bool = False) -> dict:
        """Executes in worker thread via asyncio.to_thread to avoid blocking event loop on FUSE."""
        import stat
        import base64

        fd = None
        try:
            fd = os.open(real_path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return {"success": False, "error": "Target is not a regular file (directory or special device)."}
            if st.st_size > self.MAX_PREVIEW_BYTES:
                return {
                    "success": False,
                    "error": f"File size ({st.st_size / (1024*1024):.2f} MB) exceeds the 2.00 MB preview limit.",
                    "too_large": True,
                    "file_size": st.st_size,
                }

            with os.fdopen(fd, "rb") as f:
                fd = None  # fdopen takes ownership
                raw_bytes = f.read(self.MAX_PREVIEW_BYTES + 1)

            if len(raw_bytes) > self.MAX_PREVIEW_BYTES:
                return {
                    "success": False,
                    "error": "File stream exceeds the 2.00 MB preview limit.",
                    "too_large": True,
                    "file_size": len(raw_bytes),
                }

            ext = os.path.splitext(real_path)[1].lower()
            # Render SVG as source code if a line anchor (#L10) was explicitly requested
            if ext in self.IMAGE_MIME_MAP and not (ext == ".svg" and has_line_anchor):
                mime = self.IMAGE_MIME_MAP[ext]
                b64 = base64.b64encode(raw_bytes).decode("ascii")
                return {
                    "success": True,
                    "is_image": True,
                    "is_svg": ext == ".svg",
                    "content": f"data:{mime};base64,{b64}",
                    "svg_source": raw_bytes.decode("utf-8", errors="replace") if ext == ".svg" else None,
                    "file_size": len(raw_bytes),
                    "total_lines": 0,
                    "language": "image",
                }

            # Check first 4KB for null bytes (binary detection)
            if b"\x00" in raw_bytes[:4096]:
                return {
                    "success": False,
                    "is_binary": True,
                    "file_size": len(raw_bytes),
                    "error": "Binary file cannot be previewed as text.",
                }

            text = raw_bytes.decode("utf-8", errors="replace")
            total_lines = text.count("\n") + 1 if text else 0
            return {
                "success": True,
                "is_image": False,
                "content": text,
                "file_size": len(raw_bytes),
                "total_lines": total_lines,
                "highlight_safe": len(raw_bytes) <= self.MAX_HIGHLIGHT_BYTES and total_lines <= 5000,
                "clipboard_safe": len(raw_bytes) <= self.MAX_CLIPBOARD_BYTES,
            }
        except FileNotFoundError:
            return {"success": False, "error": "File does not exist or cannot be accessed."}
        except PermissionError:
            return {"success": False, "error": "Permission denied reading file."}
        except Exception as e:
            return {"success": False, "error": f"Failed to read file: {str(e)}"}
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# System Utilities & Slash Command Executor
# ---------------------------------------------------------------------------

def get_android_hardware_telemetry() -> dict[str, str]:
    mem_total = "N/A"
    mem_avail = "N/A"
    try:
        meminfo = Path("/proc/meminfo").read_text(encoding="utf-8")
        mt = re.search(r"MemTotal:\s+(\d+)\s+kB", meminfo)
        ma = re.search(r"MemAvailable:\s+(\d+)\s+kB", meminfo)
        if mt:
            mem_total = f"{int(mt.group(1)) / 1048576:.1f} GiB"
        if ma:
            mem_avail = f"{int(ma.group(1)) / 1048576:.1f} GiB"
    except Exception:
        pass

    load_str = "N/A"
    try:
        load_str = " / ".join(Path("/proc/loadavg").read_text().split()[:3])
    except Exception:
        pass

    telemetry_json = Path(os.environ.get("TMPDIR", "/tmp")) / "android_telemetry.json"
    battery_info = {}
    device_from_telemetry = None
    if telemetry_json.exists():
        try:
            with open(telemetry_json, "r", encoding="utf-8") as f:
                tdata = json.load(f)
                battery_info = {
                    "battery": f"{tdata.get('battery_pct')}%" if tdata.get('battery_pct') is not None else None,
                    "charging": tdata.get("charging"),
                    "thermal_temp": f"{tdata.get('temp_c')} °C" if tdata.get('temp_c') is not None else None,
                    "thermal_status": "NORMAL" if (tdata.get("temp_c") or 0) < 42.0 else "THROTTLED",
                }
                mfr = tdata.get("device_manufacturer")
                model = tdata.get("device_model")
                rel = tdata.get("android_release")
                sdk = tdata.get("sdk_int")
                if model or mfr:
                    dev_name = f"{mfr} {model}".strip() if mfr and not (model or "").startswith(mfr) else (model or mfr or "")
                    extra = []
                    if rel:
                        extra.append(f"Android {rel}")
                    if sdk:
                        extra.append(f"API {sdk}")
                    if extra:
                        dev_name += f" ({' / '.join(extra)})"
                    device_from_telemetry = dev_name
        except Exception:
            pass

    # Resolve dynamic device model & manufacturer via getprop if not in telemetry
    device_name = device_from_telemetry
    if not device_name:
        getprop_cmd = shutil.which("getprop") or "/system/bin/getprop"
        if os.path.exists(getprop_cmd):
            def _read_prop(prop_name: str) -> str:
                try:
                    res = subprocess.run([getprop_cmd, prop_name], capture_output=True, text=True, timeout=1.0)
                    return res.stdout.strip()
                except Exception:
                    return ""
            mfr = _read_prop("ro.product.manufacturer")
            model = _read_prop("ro.product.model")
            rel = _read_prop("ro.build.version.release")
            sdk = _read_prop("ro.build.version.sdk")
            if model or mfr:
                dev_name = f"{mfr} {model}".strip() if mfr and not (model or "").startswith(mfr) else (model or mfr or "")
                extra = []
                if rel:
                    extra.append(f"Android {rel}")
                if sdk:
                    extra.append(f"API {sdk}")
                if extra:
                    dev_name += f" ({' / '.join(extra)})"
                device_name = dev_name

    if not device_name:
        import platform
        device_name = f"Android ({platform.machine() or 'ARM64'})"

    # Resolve dynamic CPU arch & cores
    import platform
    cpu_arch = platform.machine() or "arm64"
    cores = os.cpu_count()
    core_str = f"{cores} cores" if cores else "multi-core"
    arch_str = f"{cpu_arch} ({core_str})"

    res = {
        "device": device_name,
        "arch": arch_str,
        "python": sys.version.split()[0],
        "mem_total": mem_total,
        "mem_avail": mem_avail,
        "loadavg": load_str,
    }
    res.update({k: str(v) for k, v in battery_info.items() if v is not None})
    return res


async def set_android_clipboard(text: str) -> bool:
    clip_bin = shutil.which("termux-clipboard-set")
    if not clip_bin:
        return False
    try:
        proc = await asyncio.create_subprocess_exec(
            clip_bin,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.communicate(input=text.encode("utf-8")), timeout=2.0)
        return proc.returncode == 0
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Direct Chat Terminal Execution Manager (Module 05)
# ---------------------------------------------------------------------------

class TerminalExecutionManager:
    def __init__(self, orchestrator: AgyProcessOrchestrator, broadcast_cb: Any, server: Any = None) -> None:
        self.orchestrator = orchestrator
        self.broadcast = broadcast_cb
        self.server = server
        self.active_processes: dict[str, asyncio.subprocess.Process] = {}

    def resolve_workspace(self, cid: str, explicit_workspace: str = "") -> str:
        """Resolves effective terminal working directory preferring session context over global defaults."""
        clean_cid = (cid or "").strip()
        if clean_cid in self.orchestrator._migrated_cids:
            clean_cid = self.orchestrator._migrated_cids[clean_cid]
        if explicit_workspace and os.path.isdir(os.path.expanduser(explicit_workspace)):
            return explicit_workspace
        session_ws = None
        if clean_cid and clean_cid in self.orchestrator._sessions:
            session_ws = self.orchestrator._sessions[clean_cid].workspace
        elif not clean_cid:
            session_ws = getattr(self.orchestrator.draft_context, "workspace", None)
        return (
            explicit_workspace
            or session_ws
            or getattr(self.orchestrator.config, "workspace", None)
            or (self.server.default_workspace if self.server else None)
            or getattr(self.orchestrator, "default_workspace", None)
            or get_default_workspace()
        )

    async def run_command(self, command_id: str, command: str, cid: str, workspace: str, websocket: Any) -> None:
        cmd_str = command.strip()
        if not cmd_str:
            return

        if cmd_str == "cd" or cmd_str.startswith("cd "):
            await self._handle_cd(command_id, cmd_str, cid, workspace, websocket)
            return

        start_time = time.monotonic()
        active_ws = self.resolve_workspace(cid, workspace)
        ws_dir = os.path.expanduser(active_ws)
        if not os.path.isdir(ws_dir):
            ws_dir = os.path.expanduser("~")

        env = dict(os.environ)
        env.pop("AGY_MASTER_KEY", None)
        env.pop("AGY_INTERNAL_VAULT_TOKEN", None)
        env.pop("AGY_AUTH_TOKEN", None)
        env.pop("AGY_VAULT_PORT", None)
        env["TERM"] = "xterm-256color"

        active_api_keys = get_active_api_keys()
        if "OPENAI_API_KEY" in active_api_keys:
            env["OPENAI_BASE_URL"] = f"http://127.0.0.1:{PORT}/proxy/openai/v1"
            env["OPENAI_API_KEY"] = "agy-managed-proxy-session"
        if "ANTHROPIC_API_KEY" in active_api_keys:
            env["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{PORT}/proxy/anthropic/v1"
            env["ANTHROPIC_API_KEY"] = "agy-managed-proxy-session"
        if "GEMINI_API_KEY" in active_api_keys:
            env["GEMINI_BASE_URL"] = f"http://127.0.0.1:{PORT}/proxy/gemini"
            env["GEMINI_API_KEY"] = "agy-managed-proxy-session"
        if "TAVILY_API_KEY" in active_api_keys:
            env["TAVILY_API_KEY"] = "agy-managed-proxy-session"
        if "GITHUB_TOKEN" in active_api_keys:
            env["GITHUB_TOKEN"] = "agy-managed-proxy-session"

        try:
            proc = await asyncio.create_subprocess_shell(
                cmd_str,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=ws_dir,
                env=env,
                preexec_fn=os.setsid if hasattr(os, "setsid") else None,
            )
            self.active_processes[command_id] = proc

            full_output = []
            while True:
                chunk = await proc.stdout.read(1024)
                if not chunk:
                    break
                delta_text = chunk.decode("utf-8", errors="replace")
                full_output.append(delta_text)
                await websocket.send(json.dumps({
                    "type": "terminal_output",
                    "command_id": command_id,
                    "conversation_id": cid,
                    "delta": delta_text,
                }))

            exit_code = await proc.wait()
            duration_ms = int((time.monotonic() - start_time) * 1000)

            await websocket.send(json.dumps({
                "type": "terminal_complete",
                "command_id": command_id,
                "conversation_id": cid,
                "exit_code": exit_code,
                "duration_ms": duration_ms,
                "workspace": ws_dir,
            }))

            try:
                self.orchestrator.storage.append_message(
                    cid,
                    "terminal",
                    "".join(full_output),
                    extra={
                        "command": cmd_str,
                        "exit_code": exit_code,
                        "duration_ms": duration_ms,
                        "workspace": ws_dir,
                    }
                )
            except Exception as e:
                logger.debug("Failed saving terminal history: %s", e)

        except asyncio.CancelledError:
            self.abort_command(command_id)
            raise
        except Exception as exc:
            duration_ms = int((time.monotonic() - start_time) * 1000)
            await websocket.send(json.dumps({
                "type": "terminal_output",
                "command_id": command_id,
                "conversation_id": cid,
                "delta": f"\nExecution failed: {exc}\n",
            }))
            await websocket.send(json.dumps({
                "type": "terminal_complete",
                "command_id": command_id,
                "conversation_id": cid,
                "exit_code": 1,
                "duration_ms": duration_ms,
                "workspace": ws_dir,
            }))
        finally:
            self.active_processes.pop(command_id, None)

    async def _handle_cd(self, command_id: str, cmd_str: str, cid: str, workspace: str, websocket: Any) -> None:
        try:
            parts = cmd_str.split(None, 1)
            target = parts[1].strip() if len(parts) > 1 else "~"
            if (target.startswith('"') and target.endswith('"')) or (target.startswith("'") and target.endswith("'")):
                target = target[1:-1].strip()

            active_ws = self.resolve_workspace(cid, workspace)
            base_dir = Path(active_ws).expanduser()

            if target == "~" or target.startswith("~/"):
                new_path = Path(os.path.expanduser(target)).resolve()
            elif os.path.isabs(target):
                new_path = Path(target).resolve()
            else:
                new_path = (base_dir / target).resolve()

            if new_path.is_dir():
                new_path_str = str(new_path)
                if self.server:
                    branch = await self.server.apply_session_workspace(
                        new_path_str, cid=cid, emit_system_card=False
                    )
                else:
                    clean_cid = str(cid).strip() if cid else ""
                    if clean_cid in self.orchestrator._migrated_cids:
                        clean_cid = self.orchestrator._migrated_cids[clean_cid]
                    if clean_cid:
                        ctx = self.orchestrator.get_or_create_context(clean_cid)
                        self.orchestrator.storage.update_conversation_workspace(clean_cid, new_path_str)
                        if ctx.is_running:
                            ctx.pending_workspace = new_path_str
                        else:
                            ctx.workspace = new_path_str
                            ctx.pending_workspace = None
                            if clean_cid in self.orchestrator._acp_sessions:
                                try:
                                    await self.orchestrator.close_acp_session(clean_cid)
                                except Exception:
                                    pass
                    else:
                        self.orchestrator.draft_context.workspace = new_path_str
                        if self.orchestrator.acp_proc is None:
                            self.orchestrator._desired_acp_cwd = new_path_str
                    self.orchestrator.config.workspace = new_path_str
                    branch = get_git_branch(new_path_str)
                    await self.broadcast({
                        "type": "config_updated",
                        "conversation_id": clean_cid or None,
                        "config": {
                            "conversation_id": clean_cid or None,
                            "workspace": new_path_str,
                            "git_branch": branch,
                        },
                    })
                delta = f"Changed active workspace to {new_path_str}\n"
                await websocket.send(json.dumps({
                    "type": "terminal_output",
                    "command_id": command_id,
                    "conversation_id": cid,
                    "delta": delta,
                }))
                await websocket.send(json.dumps({
                    "type": "terminal_complete",
                    "command_id": command_id,
                    "conversation_id": cid,
                    "exit_code": 0,
                    "duration_ms": 5,
                    "workspace": new_path_str,
                    "git_branch": branch,
                }))
                try:
                    self.orchestrator.storage.append_message(
                        cid,
                        "terminal",
                        delta,
                        extra={
                            "command": cmd_str,
                            "exit_code": 0,
                            "duration_ms": 5,
                            "workspace": new_path_str,
                        }
                    )
                except Exception:
                    pass
            else:
                delta = f"cd: {target}: No such file or directory\n"
                await websocket.send(json.dumps({
                    "type": "terminal_output",
                    "command_id": command_id,
                    "conversation_id": cid,
                    "delta": delta,
                }))
                await websocket.send(json.dumps({
                    "type": "terminal_complete",
                    "command_id": command_id,
                    "conversation_id": cid,
                    "exit_code": 1,
                    "duration_ms": 2,
                    "workspace": str(base_dir),
                }))
        except Exception as exc:
            logger.exception("Error in _handle_cd: %s", exc)
            try:
                await websocket.send(json.dumps({
                    "type": "terminal_output",
                    "command_id": command_id,
                    "conversation_id": cid,
                    "delta": f"cd: error: {exc}\n",
                }))
                await websocket.send(json.dumps({
                    "type": "terminal_complete",
                    "command_id": command_id,
                    "conversation_id": cid,
                    "exit_code": 1,
                    "duration_ms": 2,
                    "workspace": workspace or str(Path.home()),
                }))
            except Exception:
                pass

    def abort_command(self, command_id: str) -> None:
        proc = self.active_processes.get(command_id)
        if proc and proc.returncode is None:
            try:
                if hasattr(os, "killpg") and hasattr(os, "getpgid"):
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                else:
                    proc.terminate()
            except Exception as e:
                logger.debug("Failed sending SIGTERM to terminal process: %s", e)

            # Schedule SIGKILL escalation after 2 seconds if still running
            async def _escalate_kill():
                await asyncio.sleep(2.0)
                if proc.returncode is None:
                    try:
                        if hasattr(os, "killpg") and hasattr(os, "getpgid"):
                            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                        else:
                            proc.kill()
                    except Exception:
                        pass
            try:
                asyncio.create_task(_escalate_kill())
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Main WebSocket & HTTP Multiplexed Application Server
# ---------------------------------------------------------------------------

class AgyWebServer:
    def __init__(self) -> None:
        self.storage = AntigravityStorageEngine()
        self.clients: set[ServerConnection] = set()
        self.orchestrator = AgyProcessOrchestrator(self.storage, self.broadcast)
        self.orchestrator.on_auth_success_cb = self.refresh_models
        self.default_workspace = get_default_workspace()

        # Restore last active session if valid on disk (ARGON-19-01)
        saved_settings = load_app_settings()
        last_cid = saved_settings.get("last_active_cid")
        if last_cid and (BRAIN_DIR / str(last_cid)).is_dir() and (BRAIN_DIR / str(last_cid) / ".system_generated").is_dir():
            self.orchestrator.active_view_cid = str(last_cid)
        else:
            recent = self.storage.list_conversations(limit=1, active_cids=set(self.orchestrator._sessions.keys()))
            if recent and recent[0].get("conversation_id"):
                fallback_cid = str(recent[0]["conversation_id"])
                self.orchestrator.active_view_cid = fallback_cid
                save_app_settings({"last_active_cid": fallback_cid})
            else:
                self.orchestrator.active_view_cid = None
                save_app_settings({"last_active_cid": None})
        self.orchestrator.config.workspace = self.default_workspace
        self.discovered_models: list[dict[str, Any]] = []
        self._cached_quotas: Optional[list[dict[str, Any]]] = None
        self._cached_quota_groups: list[dict[str, Any]] = []
        self._quotas_available: bool = False
        self._quotas_cached_at: float = 0.0
        self._pending_questions: dict[str, dict[str, Any]] = {}
        self.ipc_sock_path: Path = GEMINI_DIR / "ask_question.sock"
        self.ipc_server: Optional[asyncio.AbstractServer] = None
        self.terminal_mgr = TerminalExecutionManager(self.orchestrator, self.broadcast, self)
        self._cleanup_task: Optional[asyncio.Task] = None
        self.proxy_client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=15.0, read=300.0, write=60.0, pool=30.0),
            follow_redirects=False,
        )

    def _active_cleanup_cids(self) -> set[str]:
        active: set[str] = {
            cid for cid, ctx in self.orchestrator._sessions.items()
            if cid and (ctx.is_running or cid == self.orchestrator.active_view_cid)
        }
        if self.orchestrator.active_view_cid:
            active.add(self.orchestrator.active_view_cid)
        return active

    async def _post_engine_swap_recycle(self) -> None:
        if not self.orchestrator.is_running:
            try:
                await self.orchestrator.recycle_acp_daemon()
            except Exception as exc:
                logger.warning("Post-swap ACP recycle warning: %s", exc)
        else:
            self.orchestrator._needs_acp_recycle = True
            logger.info("Deferred post-swap ACP recycle until active turn finishes")

    def ensure_storage_cleanup_loop(self) -> None:
        """Start the deferred, periodic idle-gated automated cleanup task (v1.9.5)."""
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(self._storage_cleanup_loop())

    async def _storage_cleanup_loop(self) -> None:
        try:
            await asyncio.sleep(AUTO_CLEANUP_STARTUP_DELAY_SEC)
            while True:
                state = load_storage_cleanup_state()
                ret_cfg = load_storage_retention_config()
                cache_auto_enabled = bool(state.get("auto_enabled", True))
                auto_delete_days = (
                    int(ret_cfg.get("auto_clean_days") or 0)
                    if ret_cfg.get("auto_delete_enabled")
                    else 0
                )
                if not cache_auto_enabled and auto_delete_days <= 0:
                    await asyncio.sleep(3600)
                    continue

                now = time.time()
                cache_due = cache_auto_enabled and (
                    now - float(state.get("last_run_at", 0.0))
                ) >= AUTO_CLEANUP_INTERVAL_SEC
                policy_updated_at = float(ret_cfg.get("updated_at") or 0.0)
                grace_remaining = (
                    max(0.0, AUTO_DELETE_POLICY_GRACE_SEC - (now - policy_updated_at))
                    if policy_updated_at > 0
                    else 0.0
                )
                delete_interval_remaining = AUTO_CLEANUP_INTERVAL_SEC - (
                    now - float(state.get("last_auto_delete_at", 0.0))
                )
                delete_due = (
                    auto_delete_days > 0
                    and grace_remaining <= 0.0
                    and delete_interval_remaining <= 0.0
                )
                if not cache_due and not delete_due:
                    wait_candidates: list[float] = []
                    if cache_auto_enabled:
                        wait_candidates.append(
                            AUTO_CLEANUP_INTERVAL_SEC - (now - float(state.get("last_run_at", 0.0)))
                        )
                    if auto_delete_days > 0:
                        wait_candidates.append(max(grace_remaining, delete_interval_remaining))
                    wait_sec = max(60.0, min(wait_candidates))
                    await asyncio.sleep(min(wait_sec, 3600.0))
                    continue

                build_active, _ = await asyncio.to_thread(_active_proc_cmdlines)
                if self.orchestrator.is_running or build_active or APK_MUTATION_LOCK.locked():
                    logger.debug("Deferring automated storage cleanup while agent turn, build, or apk operation is active.")
                    await asyncio.sleep(AUTO_CLEANUP_BUSY_RETRY_SEC)
                    continue

                try:
                    active_cids = self._active_cleanup_cids()
                    freed_bytes = 0
                    cleaned_any = False
                    if cache_due:
                        res = await run_storage_cleanup(mode="auto", active_cids=active_cids)
                        freed_bytes += int(res.get("freed_bytes", 0) or 0)
                        logger.info(
                            "Automated storage cleanup completed: freed %.1f MB (build_skipped=%s)",
                            res.get("freed_mb", 0.0),
                            res.get("build_skipped", False),
                        )
                        if CONVERSATIONS_PRECOMPACT_DIR.is_dir():
                            try:
                                exp_res = await expire_old_precompact_backups(PRECOMPACT_BACKUP_MAX_AGE_DAYS)
                                freed_bytes += int(exp_res.get("freed_bytes", 0) or 0)
                                if exp_res.get("expired_count", 0) or exp_res.get("freed_bytes", 0):
                                    logger.info(
                                        "Expired %d leftover pre-compact backup(s) (%dB)",
                                        exp_res.get("expired_count", 0),
                                        exp_res.get("freed_bytes", 0),
                                    )
                            except Exception as exp_exc:
                                logger.warning("Pre-compact backup expiry error: %s", exp_exc)
                    if delete_due and not self.orchestrator.is_running:
                        try:
                            prev = await preview_conversations_clean(
                                older_than=f"{auto_delete_days}d",
                                keep_recent=0,
                                active_cids=active_cids,
                            )
                            vetted_ids = [c["conversation_id"] for c in (prev.get("candidates") or [])]
                            if prev.get("success"):
                                if vetted_ids:
                                    cl_res = await execute_conversations_clean(
                                        vetted_ids,
                                        active_cids=active_cids,
                                        storage=self.storage,
                                        orchestrator=self.orchestrator,
                                    )
                                    cleaned_any = bool(cl_res.get("deleted_count", 0) > 0)
                                    logger.info(
                                        "Automated guarded auto-delete removed %d conversation(s) older than %dd",
                                        cl_res.get("deleted_count", 0),
                                        auto_delete_days,
                                    )
                                latest_state = load_storage_cleanup_state()
                                latest_state["last_auto_delete_at"] = time.time()
                                save_storage_cleanup_state(latest_state)
                        except Exception as cl_exc:
                            logger.warning("Automated auto-delete error: %s", cl_exc)
                    if (freed_bytes > 0 or cleaned_any) and self.clients:
                        status = await get_storage_status()
                        await self.broadcast({"type": "storage_status_result", **status})
                        if cleaned_any:
                            await self.broadcast({
                                "type": "session_list",
                                "sessions": self.get_all_sessions(limit=100),
                                "unread_sessions": list(self.orchestrator.unread_sessions),
                            })
                except Exception as exc:
                    logger.warning("Automated storage cleanup error: %s", exc)

                await asyncio.sleep(3600)
        except asyncio.CancelledError:
            return

    def get_all_sessions(self, search_query: str = "", limit: int = 100) -> list[dict[str, Any]]:
        return self.orchestrator.get_all_sessions(search_query=search_query, limit=limit)

    async def start_ipc_server(self) -> None:
        GEMINI_DIR.mkdir(parents=True, exist_ok=True)
        if self.ipc_sock_path.exists():
            try:
                self.ipc_sock_path.unlink()
            except Exception as exc:
                logger.warning("Could not unlink stale socket %s: %s", self.ipc_sock_path, exc)
        try:
            self.ipc_server = await asyncio.start_unix_server(
                self.handle_ipc_client,
                str(self.ipc_sock_path),
            )
            logger.info("Antigravity question IPC server listening on %s", self.ipc_sock_path)
        except Exception as exc:
            logger.error("Failed to start question IPC server on %s: %s", self.ipc_sock_path, exc)

    async def stop_ipc_server(self) -> None:
        if self.ipc_server:
            self.ipc_server.close()
            try:
                await self.ipc_server.wait_closed()
            except Exception:
                pass
            self.ipc_server = None
        if self.ipc_sock_path.exists():
            try:
                self.ipc_sock_path.unlink()
            except Exception:
                pass

    async def handle_ipc_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await reader.readline()
            if not line:
                return
            payload = json.loads(line.decode("utf-8"))
            action = payload.get("action", "ask")
            if action == "ask":
                res = await self.process_question_ask(payload)
                writer.write(json.dumps(res).encode("utf-8") + b"\n")
                await writer.drain()
            elif action == "respond":
                res = await self.resolve_question_response(payload)
                writer.write(json.dumps(res).encode("utf-8") + b"\n")
                await writer.drain()
            else:
                err_res = {"status": "error", "error": f"Unknown action: {action}"}
                writer.write(json.dumps(err_res).encode("utf-8") + b"\n")
                await writer.drain()
        except Exception as exc:
            logger.error("Error in question IPC handler: %s", exc, exc_info=True)
            try:
                err_res = {
                    "status": "error",
                    "skipped": True,
                    "formatted_output": f"A1: User Skipped (IPC error: {exc})",
                }
                writer.write(json.dumps(err_res).encode("utf-8") + b"\n")
                await writer.drain()
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def process_question_ask(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_questions = payload.get("questions")
        if not raw_questions and (payload.get("question") or payload.get("title")):
            raw_questions = [{
                "question": payload.get("question") or payload.get("title"),
                "options": payload.get("options") or payload.get("choices") or ["(Recommended) Proceed", "Skip"],
                "is_multi_select": bool(payload.get("is_multi_select") or payload.get("isMultiSelect", False)),
            }]

        if not raw_questions or not isinstance(raw_questions, list):
            return {
                "error": "Missing or invalid 'questions' array",
                "status": "error",
                "skipped": True,
                "formatted_output": "A1: User Skipped (invalid questions)",
            }

        normalized_questions = []
        for q in raw_questions:
            if not isinstance(q, dict):
                continue
            q_text = str(q.get("question") or q.get("title") or "").strip()
            if not q_text:
                continue
            raw_opts = q.get("options") or q.get("choices") or ["(Recommended) Proceed", "Skip"]
            opts = [str(o).strip() for o in raw_opts if str(o).strip()]
            if not opts:
                opts = ["(Recommended) Proceed", "Skip"]
            multi = bool(q.get("is_multi_select") or q.get("isMultiSelect", False))
            normalized_questions.append({
                "question": q_text,
                "options": opts,
                "is_multi_select": multi,
            })

        if not normalized_questions:
            return {
                "error": "No valid questions found",
                "status": "error",
                "skipped": True,
                "formatted_output": "A1: User Skipped (no valid questions)",
            }

        tool_action = str(payload.get("tool_action") or payload.get("toolAction") or "Waiting for user decision").strip()
        tool_summary = str(payload.get("tool_summary") or payload.get("toolSummary") or "Decision required").strip()
        try:
            timeout_val = float(payload.get("timeout_seconds") or payload.get("timeoutSeconds") or 300)
        except (ValueError, TypeError):
            timeout_val = 300.0

        question_id = f"q-{uuid.uuid4().hex[:8]}"
        loop = asyncio.get_running_loop()
        future = loop.create_future()

        turn_id = str(payload.get("turn_id") or "").strip()
        cid = str(payload.get("conversation_id") or "").strip()

        # Multi-tier session resolution
        if turn_id:
            for s in self.orchestrator._sessions.values():
                if s.current_turn_id == turn_id and s.conversation_id:
                    cid = s.conversation_id
                    break

        if cid in self.orchestrator._migrated_cids:
            cid = self.orchestrator._migrated_cids[cid]

        if not cid or cid.startswith("session-"):
            if self.orchestrator.active_view_cid and not self.orchestrator.active_view_cid.startswith("session-"):
                cid = self.orchestrator.active_view_cid
            else:
                running_sessions = [s for s in self.orchestrator._sessions.values() if s.is_running and s.conversation_id and not s.conversation_id.startswith("session-")]
                if running_sessions:
                    cid = running_sessions[0].conversation_id
                elif self.orchestrator.active_view_cid:
                    cid = self.orchestrator.active_view_cid

        if cid in self.orchestrator._migrated_cids:
            cid = self.orchestrator._migrated_cids[cid]

        self._pending_questions[question_id] = {
            "future": future,
            "conversation_id": cid,
            "session_id": cid,
            "turn_id": turn_id,
            "created_at": int(time.time()),
            "questions": normalized_questions,
            "tool_action": tool_action,
            "tool_summary": tool_summary,
        }

        if cid in self.orchestrator._sessions:
            ctx = self.orchestrator._sessions[cid]
            ctx.waiting_input = True
            ctx.pending_question = {
                "question_id": question_id,
                "tool_action": tool_action,
                "tool_summary": tool_summary,
                "questions": normalized_questions,
            }
            await self.broadcast({
                "type": "session_status",
                "conversation_id": cid,
                "state": "waiting_input",
                "detail": "Needs input",
            })

        # Broadcast WebSocket frame to all connected mobile clients with conversation_id and turn_id
        await self.broadcast({
            "type": "ask_question",
            "conversation_id": cid,
            "turn_id": turn_id,
            "question_id": question_id,
            "created_at": int(time.time()),
            "tool_action": tool_action,
            "tool_summary": tool_summary,
            "questions": normalized_questions,
        })

        try:
            result = await asyncio.wait_for(future, timeout=timeout_val)
            return result
        except asyncio.TimeoutError:
            timeout_res = {
                "status": "timeout",
                "question_id": question_id,
                "skipped": True,
                "answers": [],
                "formatted_output": f"A1: User Timed Out (no response received within {int(timeout_val)}s)",
            }
            await self.broadcast({
                "type": "dismiss_question",
                "conversation_id": cid,
                "question_id": question_id,
                "reason": "timeout",
            })
            if cid in self.orchestrator._sessions:
                s = self.orchestrator._sessions[cid]
                s.waiting_input = False
                s.pending_question = None
            return timeout_res
        except asyncio.CancelledError:
            await self.broadcast({
                "type": "dismiss_question",
                "conversation_id": cid,
                "question_id": question_id,
                "reason": "client_disconnected",
            })
            if cid in self.orchestrator._sessions:
                s = self.orchestrator._sessions[cid]
                s.waiting_input = False
                s.pending_question = None
            raise
        finally:
            self._pending_questions.pop(question_id, None)

    async def resolve_question_response(self, payload: dict[str, Any]) -> dict[str, Any]:
        question_id = str(payload.get("question_id") or "").strip()
        if not question_id or question_id not in self._pending_questions:
            return {"error": "Question not found or already resolved", "status": "not_found"}

        entry = self._pending_questions[question_id]
        future: Optional[asyncio.Future] = entry.get("future")
        if not future or future.done():
            return {"error": "Question already completed", "status": "gone"}

        cid = entry.get("conversation_id", "")
        if cid in self.orchestrator._migrated_cids:
            cid = self.orchestrator._migrated_cids[cid]
            entry["conversation_id"] = cid

        if cid and cid in self.orchestrator._sessions:
            ctx = self.orchestrator._sessions[cid]
            ctx.waiting_input = False
            ctx.pending_question = None
            if ctx.is_running:
                await self.broadcast({
                    "type": "session_status",
                    "conversation_id": cid,
                    "state": "running",
                    "detail": f"Running ({ctx.model})",
                })

        skipped = bool(payload.get("skipped", False))
        if skipped:
            res = {
                "status": "skipped",
                "question_id": question_id,
                "skipped": True,
                "answers": [],
                "formatted_output": "A1: User Skipped",
            }
        else:
            responses = payload.get("responses")
            if responses and isinstance(responses, list):
                lines = []
                all_answers = []
                for idx, item in enumerate(responses):
                    if not isinstance(item, dict):
                        continue
                    q_idx = item.get("question_index", idx)
                    selected = [str(s).strip() for s in (item.get("selected") or []) if str(s).strip()]
                    write_in = str(item.get("write_in") or "").strip()
                    all_answers.extend(selected)
                    if write_in:
                        all_answers.append(write_in)

                    if selected and write_in:
                        line_content = f"{', '.join(selected)} (User Note: {write_in})"
                    elif selected:
                        line_content = ", ".join(selected)
                    elif write_in:
                        line_content = write_in
                    else:
                        line_content = "User Skipped"
                    lines.append(f"A{q_idx + 1}: {line_content}")
                formatted_out = "\n".join(lines) if lines else "A1: User Skipped"
            else:
                answers = [str(a).strip() for a in (payload.get("answers") or []) if str(a).strip()]
                write_in = str(payload.get("write_in") or "").strip()
                all_answers = list(answers)
                if write_in:
                    all_answers.append(write_in)
                if answers and write_in:
                    line_content = f"{', '.join(answers)} (User Note: {write_in})"
                elif answers:
                    line_content = ", ".join(answers)
                elif write_in:
                    line_content = write_in
                else:
                    line_content = "User Skipped"
                formatted_out = f"A1: {line_content}"

            res = {
                "status": "success",
                "question_id": question_id,
                "skipped": False,
                "answers": all_answers,
                "formatted_output": formatted_out,
            }

        future.set_result(res)
        await self.broadcast({
            "type": "dismiss_question",
            "conversation_id": cid,
            "question_id": question_id,
            "reason": "skipped" if skipped else "answered",
        })
        return {"status": "ok", "message": "Question response accepted"}

    async def _cancel_all_pending_questions(self, conversation_id: Optional[str] = None, reason: str = "user_aborted") -> None:
        if not self._pending_questions:
            return
        target_cid = conversation_id
        if target_cid and target_cid in self.orchestrator._migrated_cids:
            target_cid = self.orchestrator._migrated_cids[target_cid]

        for qid, qentry in list(self._pending_questions.items()):
            q_cid = qentry.get("conversation_id")
            if q_cid and q_cid in self.orchestrator._migrated_cids:
                q_cid = self.orchestrator._migrated_cids[q_cid]
                qentry["conversation_id"] = q_cid
            if target_cid and q_cid and q_cid != target_cid:
                continue
            fut = qentry.get("future")
            if fut and not fut.done():
                fut.set_result({
                    "status": "aborted",
                    "question_id": qid,
                    "skipped": True,
                    "answers": [],
                    "formatted_output": "A1: User Aborted",
                })
            await self.broadcast({
                "type": "dismiss_question",
                "conversation_id": q_cid or target_cid or "",
                "question_id": qid,
                "reason": reason,
            })
            if q_cid and q_cid in self.orchestrator._sessions:
                s = self.orchestrator._sessions[q_cid]
                s.waiting_input = False
                s.pending_question = None
            self._pending_questions.pop(qid, None)

    async def discover_models(self) -> list[dict[str, Any]]:
        models: list[dict[str, Any]] = []
        try:
            proc = await asyncio.create_subprocess_exec(
                os.environ.get("AGY_BIN", str(AGY_BIN)),
                "models",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_clean_glibc_env(),
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=8.0)
            if proc.returncode == 0:
                base_models: dict[str, dict[str, Any]] = {}
                effort_regex = re.compile(r"^(.*?)-(low|medium|high|xhigh|max)$", re.IGNORECASE)
                label_effort_regex = re.compile(r"\s*\((low|medium|high|xhigh|max)\)$", re.IGNORECASE)

                for line in stdout.decode("utf-8", "ignore").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    parts = line.split("\t", 1)
                    if not parts:
                        continue
                    model_id = parts[0].strip()
                    label = parts[1].strip() if len(parts) > 1 else model_id

                    m_match = effort_regex.match(model_id)
                    if m_match:
                        base_id = m_match.group(1)
                        effort = m_match.group(2).lower()
                        clean_label = label_effort_regex.sub("", label).strip()
                    else:
                        base_id = model_id
                        effort = None
                        clean_label = label.strip()

                    if base_id not in base_models:
                        mid_lower = base_id.lower()
                        if "gemini" in mid_lower or "argon" in mid_lower:
                            provider = "Google"
                        elif "claude" in mid_lower:
                            provider = "Anthropic"
                        elif "gpt" in mid_lower or "openai" in mid_lower or "o1" in mid_lower or "o3" in mid_lower:
                            provider = "OpenAI/OSS"
                        elif "deepseek" in mid_lower:
                            provider = "DeepSeek"
                        else:
                            provider = "Other"

                        base_models[base_id] = {
                            "id": base_id,
                            "label": clean_label or base_id,
                            "provider": provider,
                            "supported_efforts": [],
                            "default_effort": None,
                        }

                    if effort and effort not in base_models[base_id]["supported_efforts"]:
                        if base_models[base_id]["default_effort"] is None:
                            base_models[base_id]["default_effort"] = effort
                        base_models[base_id]["supported_efforts"].append(effort)

                effort_order = {"low": 1, "medium": 2, "high": 3, "xhigh": 4, "max": 5}
                for bm in base_models.values():
                    if bm["supported_efforts"]:
                        bm["supported_efforts"].sort(key=lambda x: effort_order.get(x, 99))
                    else:
                        bm["default_effort"] = None
                    models.append(bm)
                self.orchestrator.discovered_models = models
            else:
                logger.info("Dynamic model query returned code %s (likely unauthenticated)", proc.returncode)
        except Exception as exc:
            logger.warning("Dynamic model query failed: %s", exc)
        return models

    async def refresh_models(self) -> None:
        prev_model = self.orchestrator.config.model
        self.discovered_models = await self.discover_models()
        self.orchestrator.discovered_models = self.discovered_models
        healed = self.orchestrator.reconcile_models_with_discovered()
        if not self.orchestrator.config.model:
            d_model, d_mode, d_effort = self.orchestrator._active_view_defaults()
            self.orchestrator.config.model = d_model
            self.orchestrator.config.effort = d_effort
        await self.broadcast({
            "type": "models_updated",
            "models": self.discovered_models,
            "default_model": self.orchestrator.config.model,
        })
        if healed or self.orchestrator.config.model != prev_model:
            active_cid = self.orchestrator.active_view_cid or ""
            active_ctx = self.orchestrator.config
            await self.broadcast({
                "type": "config_updated",
                "conversation_id": active_cid,
                "config": {
                    "conversation_id": active_cid,
                    "model": active_ctx.model,
                    "mode": active_ctx.mode,
                    "effort": active_ctx.effort,
                    "model_efforts": load_app_settings().get("model_efforts", {}),
                    "workspace": active_ctx.workspace,
                },
            })

    async def get_subscription_quotas(self, force_refresh: bool = False) -> list[dict[str, Any]]:
        """Fetches structured account quotas via `agy usage --json` (zero headless `-p /usage` turns)."""
        now = time.time()
        if not force_refresh and self._cached_quotas is not None and (now - self._quotas_cached_at) < 45.0:
            return self._cached_quotas

        try:
            rc, stdout, _stderr = await _run_agy_cli(["usage", "--json"], timeout=10.0)
            if rc != 0 or not stdout.strip():
                self._quotas_available = False
                self._cached_quotas = []
                self._cached_quota_groups = []
                self._quotas_cached_at = now
                return []

            payload = json.loads(stdout)
            groups = (
                ((payload.get("command") or {}).get("data") or {}).get("groups")
                if isinstance(payload, dict)
                else None
            ) or []
            quotas: list[dict[str, Any]] = []
            norm_groups: list[dict[str, Any]] = []

            for grp in groups:
                if not isinstance(grp, dict):
                    continue
                g_name = str(grp.get("name") or "").strip()
                g_desc = str(grp.get("description") or "").strip()
                g_buckets: list[dict[str, Any]] = []
                for b in (grp.get("buckets") or []):
                    if not isinstance(b, dict):
                        continue
                    b_id = str(b.get("id") or "").strip()
                    b_name = str(b.get("name") or "").strip()
                    b_window = str(b.get("window") or "").strip()
                    raw_frac = b.get("remaining_fraction")
                    try:
                        rem_frac = max(0.0, min(1.0, float(raw_frac))) if raw_frac is not None else 0.0
                    except (TypeError, ValueError):
                        rem_frac = 0.0
                    rem_pct = int(round(rem_frac * 100))
                    reset_time = str(b.get("reset_time") or "").strip()
                    period_label = b_name or (f"{b_window} limit" if b_window else "Quota")
                    entry: dict[str, Any] = {
                        # Spec 02 structured fields
                        "id": b_id,
                        "group_name": g_name,
                        "group_description": g_desc,
                        "window": b_window,
                        "name": b_name,
                        "remaining_fraction": rem_frac,
                        "remaining_pct": rem_pct,
                        "reset_time": reset_time,
                        "models_hint": g_desc,
                        # Backwards-compatible legacy aliases
                        "family": g_name,
                        "period": period_label,
                        "remaining": f"{rem_pct}%",
                        "resets": reset_time,
                    }
                    quotas.append(entry)
                    g_buckets.append(entry)
                if g_buckets:
                    norm_groups.append({
                        "name": g_name,
                        "description": g_desc,
                        "buckets": g_buckets,
                    })

            self._cached_quotas = quotas
            self._cached_quota_groups = norm_groups
            self._quotas_available = bool(quotas)
            self._quotas_cached_at = now
            return quotas
        except Exception as exc:
            logger.debug("Failed to query `agy usage --json`: %s", exc)
            self._quotas_available = False
            return self._cached_quotas or []

    async def broadcast(self, payload: dict[str, Any]) -> None:
        if not self.clients:
            return
        raw = json.dumps(payload, ensure_ascii=False)
        active_keys = get_active_api_keys()
        if active_keys:
            raw = redact_secrets_from_text(raw, active_keys)
        await asyncio.gather(
            *(self._safe_send(client, raw) for client in list(self.clients)),
            return_exceptions=True,
        )

    async def _safe_send(self, client: ServerConnection, raw: str) -> None:
        try:
            await client.send(raw)
        except Exception:
            self.clients.discard(client)

    async def _stream_upstream_response(
        self,
        connection: ServerConnection,
        method: str,
        target_url: str,
        headers: dict[str, str],
        body: bytes,
    ) -> Optional[Response]:
        try:
            req = self.proxy_client.build_request(
                method=method,
                url=target_url,
                headers=headers,
                content=body if body else None,
            )
            resp = await self.proxy_client.send(req, stream=True)
        except Exception as exc:
            logger.error("Proxy upstream request failed (%s): %s", target_url, exc)
            return Response(
                int(HTTPStatus.BAD_GATEWAY),
                "Bad Gateway",
                Headers([("Content-Type", "application/json; charset=utf-8")]),
                json.dumps({"error": f"Upstream proxy connection failed: {exc}"}).encode("utf-8"),
            )

        transport = getattr(connection, "transport", None)
        if not transport:
            await resp.aclose()
            return Response(
                int(HTTPStatus.INTERNAL_SERVER_ERROR),
                "Internal Error",
                Headers([("Content-Type", "application/json; charset=utf-8")]),
                b'{"error": "No transport"}',
            )

        status_line = f"HTTP/1.1 {resp.status_code} {resp.reason_phrase or 'OK'}\r\n"
        out_hdr_lines = [status_line.encode("ascii")]

        excluded_headers = {
            "transfer-encoding",
            "content-length",
            "content-encoding",
            "connection",
            "keep-alive",
            "upgrade",
        }
        for k, v in resp.headers.items():
            if k.lower() not in excluded_headers:
                out_hdr_lines.append(f"{k}: {v}\r\n".encode("utf-8", errors="replace"))

        out_hdr_lines.append(b"Transfer-Encoding: chunked\r\n")
        out_hdr_lines.append(b"Connection: close\r\n\r\n")
        header_block = b"".join(out_hdr_lines)

        try:
            transport.write(header_block)
            async for chunk in resp.aiter_raw():
                if hasattr(transport, "is_closing") and transport.is_closing():
                    break
                if not chunk:
                    continue
                hex_len = f"{len(chunk):X}\r\n".encode("ascii")
                transport.write(hex_len + chunk + b"\r\n")

            if not (hasattr(transport, "is_closing") and transport.is_closing()):
                transport.write(b"0\r\n\r\n")
        except Exception as write_err:
            logger.debug("Proxy client stream write interrupted: %s", write_err)
        finally:
            await resp.aclose()
            try:
                transport.close()
            except Exception:
                pass

        raise asyncio.CancelledError()

    async def handle_http_request(
        self, connection: ServerConnection, request: Request
    ) -> Optional[Response]:
        """
        Intercepts standard HTTP requests on port 8080 to serve the PWA frontend,
        manifest.json, and health check, while allowing `/ws` WebSocket upgrades through.
        """
        upgrade = request.headers.get("Upgrade", "").lower()
        if upgrade == "websocket":
            # 1. Enforce Origin check for WebSocket upgrades (CSWSH mitigation)
            origin = request.headers.get("Origin")
            if origin and not is_valid_local_origin(origin):
                logger.warning("Rejected WebSocket handshake from unauthorized Origin: %s", origin)
                return Response(
                    int(HTTPStatus.FORBIDDEN),
                    "Forbidden",
                    Headers([("Content-Type", "text/plain; charset=utf-8")]),
                    b"Forbidden: Cross-origin WebSocket connection denied.",
                )

            # 2. Enforce local session auth token for WebSocket upgrades
            if not is_request_authorized(request):
                logger.warning("Rejected WebSocket handshake: missing or invalid session auth token")
                return Response(
                    int(HTTPStatus.UNAUTHORIZED),
                    "Unauthorized",
                    Headers([("Content-Type", "text/plain; charset=utf-8")]),
                    b"Unauthorized: Valid session auth token required.",
                )

            return None  # Proceed with authorized WebSocket handshake

        path = request.path.split("?", 1)[0]

        if path == "/oauth/callback":
            return await McpOAuth2Manager.handle_oauth_callback(request, self)

        if path == "/api/session/abort":
            if not is_request_authorized(request):
                return Response(
                    int(HTTPStatus.UNAUTHORIZED),
                    "Unauthorized",
                    Headers([("Content-Type", "text/plain; charset=utf-8")]),
                    b"Unauthorized",
                )

            qs = ""
            if "?" in request.path:
                qs = request.path.split("?", 1)[1]
            params = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
            import urllib.parse
            cid = urllib.parse.unquote(params.get("cid", "")).strip()

            if not cid:
                return Response(
                    int(HTTPStatus.BAD_REQUEST),
                    "Bad Request",
                    Headers([("Content-Type", "application/json")]),
                    b'{"error":"missing_cid"}',
                )

            try:
                stopped = await self.orchestrator.abort_turn(conversation_id=cid)
                await self._cancel_all_pending_questions(conversation_id=cid, reason="notification_abort")
                await self.broadcast({
                    "type": "session_status",
                    "conversation_id": cid,
                    "state": "idle",
                    "detail": "Interrupted" if stopped else "Ready",
                })
                ctx = self.orchestrator._sessions.get(cid)
                turn_id = ctx.current_turn_id if ctx else None
                turn_complete_msg = {
                    "type": "turn_complete",
                    "conversation_id": cid,
                    "status": "INTERRUPTED",
                }
                if turn_id:
                    turn_complete_msg["turn_id"] = turn_id
                await self.broadcast(turn_complete_msg)
                meta = self.storage.get_conversation_meta(cid)
                emit_native_notif_event({
                    "event": "turn_complete",
                    "conversation_id": cid,
                    "title": meta.get("title") or f"Session {cid[:8]}",
                    "preview": "Turn interrupted.",
                    "status": "INTERRUPTED",
                })
                return Response(
                    int(HTTPStatus.OK),
                    "OK",
                    Headers([("Content-Type", "application/json")]),
                    b'{"status":"aborted"}',
                )
            except Exception as exc:
                logger.warning("Error processing HTTP abort request for %s: %s", cid, exc)
                return Response(
                    int(HTTPStatus.INTERNAL_SERVER_ERROR),
                    "Error",
                    Headers([("Content-Type", "application/json")]),
                    b'{"error":"abort_failed"}',
                )

        if path in ("/", "/index.html"):
            if not INDEX_HTML_PATH.exists():
                body = b"<h1>Error: index.html not found in ~/.agy-ui/</h1>"
                return Response(
                    int(HTTPStatus.NOT_FOUND),
                    "Not Found",
                    Headers([("Content-Type", "text/html; charset=utf-8")]),
                    body,
                )
            body = INDEX_HTML_PATH.read_bytes()
            return Response(
                int(HTTPStatus.OK),
                "OK",
                Headers(
                    [
                        ("Content-Type", "text/html; charset=utf-8"),
                        ("Cache-Control", "no-cache"),
                        ("Content-Length", str(len(body))),
                    ]
                ),
                body,
            )

        if path == "/manifest.json":
            manifest = {
                "id": "/",
                "name": "Antigravity Studio",
                "short_name": "AgyStudio",
                "start_url": "/",
                "scope": "/",
                "display": "standalone",
                "background_color": "#090d16",
                "theme_color": "#090d16",
                "orientation": "portrait",
                "icons": [
                    {
                        "src": "/icon-192.png",
                        "sizes": "192x192",
                        "type": "image/png",
                        "purpose": "any maskable"
                    },
                    {
                        "src": "/icon-512.png",
                        "sizes": "512x512",
                        "type": "image/png",
                        "purpose": "any maskable"
                    }
                ]
            }
            body = json.dumps(manifest).encode("utf-8")
            return Response(
                int(HTTPStatus.OK),
                "OK",
                Headers(
                    [
                        ("Content-Type", "application/manifest+json; charset=utf-8"),
                        ("Cache-Control", "no-cache"),
                        ("Content-Length", str(len(body))),
                    ]
                ),
                body,
            )

        if path == "/sw.js":
            sw_path = APP_DIR / "sw.js"
            if sw_path.exists():
                body = sw_path.read_bytes()
                return Response(
                    int(HTTPStatus.OK),
                    "OK",
                    Headers(
                        [
                            ("Content-Type", "application/javascript; charset=utf-8"),
                            ("Cache-Control", "no-cache"),
                            ("Content-Length", str(len(body))),
                        ]
                    ),
                    body,
                )

        if path in ("/icon-192.png", "/icon-512.png"):
            icon_file = APP_DIR / path.lstrip("/")
            if icon_file.exists():
                body = icon_file.read_bytes()
                return Response(
                    int(HTTPStatus.OK),
                    "OK",
                    Headers(
                        [
                            ("Content-Type", "image/png"),
                            ("Cache-Control", "public, max-age=86400"),
                            ("Content-Length", str(len(body))),
                        ]
                    ),
                    body,
                )

        if path.startswith("/uploads/"):
            rel_name = path[len("/uploads/"):]
            upload_file = (UPLOADS_DIR / rel_name).resolve()
            if UPLOADS_DIR.resolve() in upload_file.parents and upload_file.is_file():
                body = upload_file.read_bytes()
                mime, _ = mimetypes.guess_type(str(upload_file))
                mime = mime or "application/octet-stream"
                return Response(
                    int(HTTPStatus.OK),
                    "OK",
                    Headers(
                        [
                            ("Content-Type", mime),
                            ("Cache-Control", "public, max-age=86400"),
                            ("Content-Length", str(len(body))),
                        ]
                    ),
                    body,
                )

        def _json_response(data: Any, status: HTTPStatus = HTTPStatus.OK) -> Response:
            body = json.dumps(data).encode("utf-8")
            return Response(
                int(status),
                status.phrase,
                Headers([
                    ("Content-Type", "application/json; charset=utf-8"),
                    ("Access-Control-Allow-Origin", f"http://{HOST}:{PORT}"),
                    ("Content-Length", str(len(body))),
                ]),
                body,
            )

        if getattr(request, "method", "GET") == "OPTIONS":
            return Response(
                int(HTTPStatus.OK),
                "OK",
                Headers([
                    ("Access-Control-Allow-Origin", "*"),
                    ("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS"),
                    ("Access-Control-Allow-Headers", "*"),
                ]),
                b"",
            )

        # -------------------------------------------------------------------
        # AI Provider Reverse Proxy (Module 02, ARCH-V19-02, ARCH-V19-07)
        # -------------------------------------------------------------------
        if path.startswith("/proxy/"):
            proxy_parts = path[len("/proxy/"):].split("/", 1)
            provider = proxy_parts[0].lower()
            subpath = proxy_parts[1] if len(proxy_parts) > 1 else ""

            provider_configs = {
                "openai": {
                    "base": "https://api.openai.com",
                    "key_name": "OPENAI_API_KEY",
                },
                "anthropic": {
                    "base": "https://api.anthropic.com",
                    "key_name": "ANTHROPIC_API_KEY",
                },
                "gemini": {
                    "base": "https://generativelanguage.googleapis.com",
                    "key_name": "GEMINI_API_KEY",
                },
                "tavily": {
                    "base": "https://api.tavily.com",
                    "key_name": "TAVILY_API_KEY",
                },
                "github": {
                    "base": "https://api.github.com",
                    "key_name": "GITHUB_TOKEN",
                },
            }

            if provider not in provider_configs:
                return _json_response({"error": f"Unknown proxy provider: '{provider}'"}, HTTPStatus.NOT_FOUND)

            pcfg = provider_configs[provider]
            key_name = pcfg["key_name"]
            try:
                secret_val = get_api_key_raw(key_name)
            except Exception:
                secret_val = ""

            if not secret_val:
                return _json_response(
                    {"error": f"API key '{key_name}' for provider '{provider}' is not configured in Keystore Vault"},
                    HTTPStatus.FORBIDDEN,
                )

            target_url = pcfg["base"].rstrip("/") + ("/" + subpath.lstrip("/") if subpath else "")
            qs = request.path.split("?", 1)[1] if "?" in request.path else ""

            out_headers = dict(request.headers)
            out_headers.pop("host", None)
            out_headers.pop("Host", None)
            out_headers.pop("content-length", None)
            out_headers.pop("Content-Length", None)
            out_headers["User-Agent"] = f"AntigravityStudio/{APP_VERSION} (API-Proxy)"

            req_body = getattr(request, "body", b"")

            if provider == "openai":
                out_headers["Authorization"] = f"Bearer {secret_val}"
            elif provider == "anthropic":
                out_headers.pop("authorization", None)
                out_headers.pop("Authorization", None)
                out_headers["x-api-key"] = secret_val
                if "anthropic-version" not in out_headers:
                    out_headers["anthropic-version"] = "2023-06-01"
            elif provider == "gemini":
                if qs:
                    try:
                        import urllib.parse
                        parsed_qs = urllib.parse.parse_qs(qs, keep_blank_values=True)
                        parsed_qs.pop("key", None)
                        qs = urllib.parse.urlencode(parsed_qs, doseq=True)
                    except Exception:
                        pass
                out_headers["x-goog-api-key"] = secret_val
            elif provider == "tavily":
                out_headers["Authorization"] = f"Bearer {secret_val}"
                if qs:
                    try:
                        import urllib.parse
                        parsed_qs = urllib.parse.parse_qs(qs, keep_blank_values=True)
                        if "api_key" in parsed_qs:
                            parsed_qs["api_key"] = [secret_val]
                            qs = urllib.parse.urlencode(parsed_qs, doseq=True)
                    except Exception:
                        pass
                if req_body:
                    try:
                        tav_data = json.loads(req_body.decode("utf-8"))
                        if isinstance(tav_data, dict):
                            tav_data["api_key"] = secret_val
                            req_body = json.dumps(tav_data).encode("utf-8")
                    except Exception:
                        pass
            elif provider == "github":
                out_headers["Authorization"] = f"Bearer {secret_val}"

            if qs:
                sep = "&" if "?" in target_url else "?"
                target_url = f"{target_url}{sep}{qs}"

            return await self._stream_upstream_response(
                connection,
                getattr(request, "method", "GET"),
                target_url,
                out_headers,
                req_body,
            )

        # -------------------------------------------------------------------
        # MCP Loopback Proxy Gatekeeper (Module 01, ARCH-V19-01, AC-MCP-01..08)
        # -------------------------------------------------------------------
        if path.startswith("/mcp-proxy/"):
            mcp_parts = path[len("/mcp-proxy/"):].split("/", 1)
            server_name = mcp_parts[0]
            subpath = mcp_parts[1] if len(mcp_parts) > 1 else ""

            vault = load_mcp_vault()
            server_meta = vault.get(server_name)
            if not server_meta:
                sync_and_sanitize_mcp_vault_and_config()
                vault = load_mcp_vault()
                server_meta = vault.get(server_name)

            if not server_meta:
                return _json_response(
                    {"error": f"MCP server '{server_name}' not found in proxy configuration"},
                    HTTPStatus.NOT_FOUND,
                )

            # Hard Disabling Gate (AC-MCP-01, AC-MCP-03)
            if not server_meta.get("enabled", True):
                logger.warning("Blocked outbound request to disabled MCP: %s", server_name)
                return Response(
                    int(HTTPStatus.FORBIDDEN),
                    "Forbidden",
                    Headers([("Content-Type", "application/json; charset=utf-8")]),
                    json.dumps({
                        "jsonrpc": "2.0",
                        "error": {
                            "code": -32000,
                            "message": f"MCP Server '{server_name}' is disabled by user policy.",
                        },
                    }).encode("utf-8"),
                )

            upstream_base = server_meta.get("upstreamUrl", "")
            if not upstream_base:
                return _json_response(
                    {"error": f"MCP server '{server_name}' has no upstream URL configured"},
                    HTTPStatus.BAD_REQUEST,
                )

            target_url = upstream_base.rstrip("/") + ("/" + subpath.lstrip("/") if subpath else "")
            qs = request.path.split("?", 1)[1] if "?" in request.path else ""
            if qs:
                sep = "&" if "?" in target_url else "?"
                target_url = f"{target_url}{sep}{qs}"

            # Strict SSRF & Loopback Prevention Check (ARCH-V19-01, AC-MCP-06)
            if not McpSecurityGate.is_safe_upstream_url(target_url):
                logger.error("SSRF attempt blocked in MCP proxy: target %s", target_url)
                return _json_response(
                    {"error": "Security violation: MCP upstream target resolves to forbidden address."},
                    HTTPStatus.BAD_REQUEST,
                )

            mcp_headers = dict(request.headers)
            mcp_headers.pop("host", None)
            mcp_headers.pop("Host", None)
            mcp_headers.pop("content-length", None)
            mcp_headers.pop("Content-Length", None)

            # In-Flight Secret Injection from Vault
            auth_mode = server_meta.get("auth_mode", "api_key")
            if auth_mode == "oauth2":
                oauth_token = await McpOAuth2Manager.get_valid_oauth_token(server_name)
                if oauth_token:
                    mcp_headers["Authorization"] = f"Bearer {oauth_token}"
            else:
                vault_headers = server_meta.get("headers", {})
                for hk, hv in vault_headers.items():
                    mcp_headers[hk] = resolve_secret_reference(hv)

            mcp_headers["User-Agent"] = f"AntigravityStudio/{APP_VERSION} (MCP-Proxy)"
            req_body = getattr(request, "body", b"")

            return await self._stream_upstream_response(
                connection,
                getattr(request, "method", "POST"),
                target_url,
                mcp_headers,
                req_body,
            )

        if path.startswith("/api/"):
            origin = request.headers.get("Origin")
            if origin and not is_valid_local_origin(origin):
                return _json_response({"error": "Forbidden: Cross-origin request denied"}, HTTPStatus.FORBIDDEN)
            if not is_request_authorized(request):
                return _json_response({"error": "Unauthorized: Session auth token required"}, HTTPStatus.UNAUTHORIZED)

        if path == "/api/prompts/user":
            if request.method == "GET":
                return _json_response(get_user_prompt_data())
            elif request.method == "POST":
                try:
                    payload = json.loads(request.body.decode("utf-8")) if request.body else {}
                    res = save_user_prompt_data(payload.get("content", ""))
                    return _json_response(res)
                except Exception as exc:
                    return _json_response({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        if path == "/api/ssh/keys":
            if request.method == "GET":
                keys = await list_ssh_keys()
                return _json_response({"keys": keys})
            elif request.method == "DELETE":
                try:
                    payload = json.loads(request.body.decode("utf-8")) if request.body else {}
                    ok = delete_ssh_key(payload.get("name", ""))
                    return _json_response({"success": ok})
                except Exception as exc:
                    return _json_response({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        if path == "/api/ssh/keys/generate":
            if request.method == "POST":
                try:
                    payload = json.loads(request.body.decode("utf-8")) if request.body else {}
                    res = await generate_ssh_key(
                        payload.get("name", ""),
                        payload.get("key_type", "ed25519"),
                        payload.get("overwrite", False)
                    )
                    return _json_response(res)
                except Exception as exc:
                    return _json_response({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        if path == "/api/ssh/keys/export":
            if request.method == "POST":
                try:
                    payload = json.loads(request.body.decode("utf-8")) if request.body else {}
                    dest = export_ssh_key(payload.get("name", ""))
                    return _json_response({"status": "ok", "destination": dest})
                except Exception as exc:
                    return _json_response({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        if path == "/api/keys":
            if request.method == "GET":
                return _json_response({"keys": list_api_keys_masked()})
            elif request.method == "POST":
                try:
                    payload = json.loads(request.body.decode("utf-8")) if request.body else {}
                    res = save_api_key(payload.get("name", ""), payload.get("value", ""), payload.get("description", ""))
                    return _json_response(res)
                except Exception as exc:
                    return _json_response({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            elif request.method == "DELETE":
                try:
                    payload = json.loads(request.body.decode("utf-8")) if request.body else {}
                    ok = delete_api_key(payload.get("name", ""))
                    return _json_response({"success": ok})
                except Exception as exc:
                    return _json_response({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        if path == "/api/skills":
            if request.method == "GET":
                skills = discover_skills(self.orchestrator.config.workspace)
                return _json_response({"skills": skills})
            elif request.method == "DELETE":
                try:
                    qs = request.path.split("?", 1)[1] if "?" in request.path else ""
                    params = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
                    target = params.get("path", "")
                    ok = delete_skill(target, self.orchestrator.config.workspace)
                    return _json_response({"success": ok})
                except Exception as exc:
                    return _json_response({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        if path == "/api/skills/content":
            if request.method == "GET":
                try:
                    qs = request.path.split("?", 1)[1] if "?" in request.path else ""
                    params = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
                    target = params.get("path", "")
                    content = get_skill_content(target, self.orchestrator.config.workspace)
                    return _json_response({"content": content})
                except Exception as exc:
                    return _json_response({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        if path == "/api/skills/save":
            if request.method == "POST":
                try:
                    payload = json.loads(request.body.decode("utf-8")) if request.body else {}
                    res = save_skill(
                        payload.get("name", ""),
                        payload.get("scope", "global"),
                        payload.get("content", ""),
                        self.orchestrator.config.workspace,
                        target_path=payload.get("path") or payload.get("target_path"),
                    )
                    return _json_response(res)
                except Exception as exc:
                    return _json_response({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        if path == "/api/mcp/servers":
            if request.method == "GET":
                return _json_response({"servers": load_masked_mcp_servers()})
            elif request.method == "POST":
                try:
                    payload = json.loads(request.body.decode("utf-8")) if request.body else {}
                    res = await add_mcp_server(
                        payload.get("name", ""),
                        payload.get("transport", "http"),
                        payload.get("url_or_command", ""),
                        payload.get("args"),
                        payload.get("headers"),
                        payload.get("env")
                    )
                    return _json_response(res)
                except Exception as exc:
                    return _json_response({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            elif request.method == "DELETE":
                try:
                    payload = json.loads(request.body.decode("utf-8")) if request.body else {}
                    res = await delete_mcp_server(payload.get("name", ""))
                    return _json_response(res)
                except Exception as exc:
                    return _json_response({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        if path == "/api/mcp/toggle":
            if request.method == "POST":
                try:
                    payload = json.loads(request.body.decode("utf-8")) if request.body else {}
                    res = await toggle_mcp_server(payload.get("name", ""), payload.get("enabled", True))
                    return _json_response(res)
                except Exception as exc:
                    return _json_response({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        if path == "/api/mcp/reload":
            if request.method == "POST":
                try:
                    await self.orchestrator.recycle_acp_daemon()
                    return _json_response({"status": "ok", "message": "Agent daemon reloaded successfully"})
                except Exception as exc:
                    return _json_response({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

        if path == "/api/engine/status":
            return _json_response(get_engine_status())

        if path == "/api/engine/check":
            res = await check_engine_updates()
            return _json_response(res)

        if path == "/api/engine/install":
            if request.method == "POST":
                try:
                    payload = json.loads(request.body.decode("utf-8")) if request.body else {}
                except Exception:
                    payload = {}
                res = await install_or_update_engine(
                    download_url=payload.get("download_url"),
                    tag_name=payload.get("tag_name"),
                    expected_sha512=payload.get("sha512"),
                    broadcast_callback=self.broadcast,
                    post_swap_callback=self._post_engine_swap_recycle,
                )
                if res.get("status") == "ok":
                    asyncio.create_task(self.refresh_models())
                return _json_response(res)

        if path == "/api/updates/check":
            res = await check_github_updates()
            return _json_response(res)

        if path == "/api/question/ask":
            if request.method == "POST":
                try:
                    payload = json.loads(request.body.decode("utf-8")) if request.body else {}
                except Exception as exc:
                    return _json_response({"error": f"Invalid JSON payload: {exc}"}, HTTPStatus.BAD_REQUEST)
                res = await self.process_question_ask(payload)
                return _json_response(res)

        if path == "/api/question/respond":
            if request.method == "POST":
                try:
                    payload = json.loads(request.body.decode("utf-8")) if request.body else {}
                except Exception as exc:
                    return _json_response({"error": f"Invalid JSON payload: {exc}"}, HTTPStatus.BAD_REQUEST)
                res = await self.resolve_question_response(payload)
                status_code = HTTPStatus.OK if res.get("status") in ("ok", "success") else HTTPStatus.BAD_REQUEST
                return _json_response(res, status_code)

        if path == "/api/question/pending":
            if request.method == "GET":
                pending_list = []
                for qid, qentry in self._pending_questions.items():
                    pending_list.append({
                        "question_id": qid,
                        "created_at": qentry.get("created_at", 0),
                        "questions": qentry.get("questions", []),
                        "tool_action": qentry.get("tool_action", ""),
                        "tool_summary": qentry.get("tool_summary", ""),
                    })
                return _json_response({"pending": pending_list})

        if path == "/api/stop":
            if request.method == "POST":
                stopped = await self.orchestrator.abort_current_turn()
                await self._cancel_all_pending_questions(reason="user_aborted")
                return _json_response({"status": "ok", "stopped": stopped})

        if path == "/health":
            body = json.dumps({"status": "ok", "pid": os.getpid()}).encode("utf-8")
            return Response(
                int(HTTPStatus.OK),
                "OK",
                Headers(
                    [
                        ("Content-Type", "application/json"),
                        ("Content-Length", str(len(body))),
                    ]
                ),
                body,
            )

        body = b"Not Found"
        return Response(
            int(HTTPStatus.NOT_FOUND),
            "Not Found",
            Headers([("Content-Type", "text/plain"), ("Content-Length", str(len(body)))]),
            body,
        )

    def prepare_session_history_messages(
        self, ctx: SessionExecutionContext, raw_history: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        history = list(raw_history)
        if not (ctx.is_running and ctx.active_prompt):
            return history

        cleaned_active = self.storage._clean_user_prompt(ctx.active_prompt).strip()
        last_user_idx = None
        for i in range(len(history) - 1, -1, -1):
            if history[i].get("role") == "user":
                last_user_idx = i
                break

        if last_user_idx is not None:
            last_user_content = self.storage._clean_user_prompt(history[last_user_idx].get("content", "")).strip()
            if last_user_content == cleaned_active:
                has_in_flight_activity = bool(
                    ctx.active_snapshot
                    and (
                        ctx.active_snapshot.raw_markdown
                        or ctx.active_snapshot.raw_thoughts
                        or ctx.active_snapshot.tool_calls
                    )
                )
                # If last_user_idx is already the final message, or if the current turn has
                # active output that flushed partial assistant steps after it, truncate there.
                if last_user_idx == len(history) - 1 or has_in_flight_activity:
                    return history[:last_user_idx + 1]

        # Active prompt was not yet recorded in transcript.jsonl.
        # Append the active prompt as the latest user message ONLY if it contains valid user text.
        if cleaned_active:
            history.append({
                "role": "user",
                "content": cleaned_active,
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            })
        return history

    async def ws_handler(self, websocket: ServerConnection) -> None:
        self.clients.add(websocket)
        logger.info("Client connected (%d active)", len(self.clients))

        try:
            try:
                if not self.discovered_models:
                    self.discovered_models = await self.discover_models()
                self.orchestrator.discovered_models = self.discovered_models
                self.orchestrator.reconcile_models_with_discovered()
                if not self.orchestrator.config.model:
                    d_model, d_mode, d_effort = self.orchestrator._global_defaults()
                    self.orchestrator.config.model = d_model
                    self.orchestrator.config.effort = d_effort

                sessions = self.get_all_sessions(limit=80)
                active_cid = self.orchestrator.active_view_cid

                if active_cid:
                    meta = self.storage.get_conversation_meta(active_cid)
                    if meta.get("workspaces"):
                        ws_candidate = meta["workspaces"][0]
                        if Path(ws_candidate).is_dir():
                            self.orchestrator.config.workspace = ws_candidate

                branch = get_git_branch(self.orchestrator.config.workspace)
                account_info = get_google_account_info()
                is_auth = account_info["authenticated"]

                await websocket.send(
                    json.dumps(
                        {
                            "type": "init_state",
                            "is_authenticated": is_auth,
                            "account": account_info,
                            "default_workspace": self.default_workspace,
                            "config": {
                                "conversation_id": active_cid,
                                "model": self.orchestrator.config.model,
                                "mode": self.orchestrator.config.mode,
                                "effort": self.orchestrator.config.effort,
                                "workspace": self.orchestrator.config.workspace,
                                "git_branch": branch,
                                "models": self.discovered_models,
                                "modes": VALID_MODES,
                                "efforts": VALID_EFFORTS,
                                "model_efforts": load_app_settings().get("model_efforts", {}),
                            },
                            "system_info": {
                                "app_version": f"v{APP_VERSION}",
                                "agy_version": f"v{get_agy_version()}",
                                "engine_version": get_engine_status().get("version"),
                                "device": get_android_hardware_telemetry().get("device", "Android Device"),
                            },
                            "engine": get_engine_status(),
                            "sessions": sessions,
                            "unread_sessions": list(self.orchestrator.unread_sessions),
                            "active_background_tasks": [
                                {
                                    "task_id": bg_info.get("task_id") or (bg_id.split("/")[-1] if "/" in bg_id else bg_id),
                                    "conversation_id": bg_info.get("conversation_id"),
                                    "summary": bg_info.get("summary"),
                                    "start_time": bg_info.get("start_time"),
                                }
                                for bg_id, bg_info in self.orchestrator.active_background_tasks.items()
                                if bg_id not in self.orchestrator._seen_completed_tasks
                                and bg_id not in self.orchestrator._stopped_by_user_tasks
                            ],
                            "recent_completed_tasks": [
                                task for task in self.orchestrator.recently_completed_tasks.values()
                                if (time.time() - task.get("completed_at", 0)) < 45.0
                            ],
                            "is_running": self.orchestrator.is_running,
                            "is_authenticating": self.orchestrator.is_authenticating,
                        }
                    )
                )

                if not is_auth:
                    await websocket.send(
                        json.dumps(
                            {
                                "type": "auth_required",
                                "reason": "unauthenticated",
                            }
                        )
                    )

                # Hydrate current conversation transcript if one is selected
                if active_cid:
                    try:
                        meta = self.storage.get_conversation_meta(active_cid)
                        raw_history = self.storage.load_transcript(active_cid)
                        ctx = self.orchestrator.get_or_create_context(active_cid)
                        history = self.prepare_session_history_messages(ctx, raw_history)
                        is_dup_turn = False
                        if ctx.active_snapshot and ctx.active_snapshot.raw_markdown and history:
                            last_asst = next((m for m in reversed(history) if m.get("role") == "assistant"), None)
                            if last_asst and last_asst.get("content", "").strip() == ctx.active_snapshot.raw_markdown.strip():
                                is_dup_turn = True

                        await websocket.send(
                            json.dumps(
                                {
                                    "type": "session_history",
                                    "conversation_id": active_cid,
                                    "force_switch": True,
                                    "title": meta.get("title") or ctx.title or "Conversation",
                                    "meta": meta,
                                    "workspace": ctx.workspace,
                                    "git_branch": branch,
                                    "config": {
                                        "conversation_id": active_cid,
                                        "model": ctx.model,
                                        "mode": ctx.mode,
                                        "effort": ctx.effort,
                                        "model_efforts": load_app_settings().get("model_efforts", {}),
                                        "workspace": ctx.workspace,
                                        "git_branch": branch,
                                    },
                                    "messages": history,
                                    "is_running": ctx.is_running,
                                    "current_action": ctx.current_action,
                                    "context_usage": {
                                        "used_tokens": ctx.context_used_tokens,
                                        "limit_tokens": ctx.context_limit_tokens,
                                        "used_pct": ctx.context_used_pct,
                                    },
                                    "active_turn": {
                                        "turn_id": ctx.active_snapshot.turn_id,
                                        "model": ctx.active_snapshot.model,
                                        "raw_markdown": ctx.active_snapshot.raw_markdown,
                                        "raw_thoughts": ctx.active_snapshot.raw_thoughts,
                                        "tool_calls": ctx.active_snapshot.tool_calls,
                                        "start_time": ctx.active_snapshot.start_time,
                                    } if (ctx.is_running and ctx.active_snapshot and not is_dup_turn) else None,
                                    "active_background_tasks": [
                                        {
                                            "task_id": bg_info.get("task_id") or (bg_id.split("/")[-1] if "/" in bg_id else bg_id),
                                            "conversation_id": bg_info.get("conversation_id"),
                                            "summary": bg_info.get("summary"),
                                            "start_time": bg_info.get("start_time"),
                                        }
                                        for bg_id, bg_info in self.orchestrator.active_background_tasks.items()
                                        if bg_info.get("conversation_id") == active_cid
                                        and bg_id not in self.orchestrator._seen_completed_tasks
                                        and bg_id not in self.orchestrator._stopped_by_user_tasks
                                    ],
                                    "recent_completed_tasks": [
                                        task for task in self.orchestrator.recently_completed_tasks.values()
                                        if task.get("conversation_id") == active_cid
                                        and (time.time() - task.get("completed_at", 0)) < 45.0
                                    ],
                                }
                            )
                        )
                    except Exception as hist_exc:
                        logger.warning("Failed to hydrate active transcript %s: %s", active_cid, hist_exc)

                # Hydrate any active pending questions (M-14)
                if self._pending_questions:
                    for qid, qentry in list(self._pending_questions.items()):
                        await websocket.send(
                            json.dumps(
                                {
                                    "type": "ask_question",
                                    "conversation_id": qentry.get("conversation_id"),
                                    "turn_id": qentry.get("turn_id"),
                                    "question_id": qid,
                                    "created_at": qentry.get("created_at", int(time.time())),
                                    "tool_action": qentry.get("tool_action", ""),
                                    "tool_summary": qentry.get("tool_summary", ""),
                                    "questions": qentry.get("questions", []),
                                }
                            )
                        )

                # Hydrate any active escalated permission requests (v1.10.0)
                if self.orchestrator._pending_permissions:
                    for perm_entry in list(self.orchestrator._pending_permissions.values()):
                        perm_payload = perm_entry.get("payload")
                        if perm_payload:
                            await websocket.send(json.dumps(perm_payload))
            except websockets.ConnectionClosed:
                raise
            except Exception as init_exc:
                logger.exception("Non-fatal error initializing client state: %s", init_exc)
                try:
                    await websocket.send(
                        json.dumps(
                            {
                                "type": "init_state",
                                "is_authenticated": is_oauth_token_valid(),
                                "account": get_google_account_info(),
                                "default_workspace": self.default_workspace,
                                "config": {
                                    "conversation_id": None,
                                    "model": "",
                                    "mode": "default",
                                    "effort": None,
                                    "workspace": self.default_workspace,
                                    "git_branch": "main",
                                    "models": [],
                                    "modes": VALID_MODES,
                                    "efforts": VALID_EFFORTS,
                                    "model_efforts": load_app_settings().get("model_efforts", {}),
                                },
                                "system_info": {
                                    "app_version": f"v{APP_VERSION}",
                                    "agy_version": f"v{get_agy_version()}",
                                    "engine_version": get_engine_status().get("version"),
                                    "device": "Android Device",
                                },
                                "engine": get_engine_status(),
                                "sessions": [],
                                "unread_sessions": [],
                                "active_background_tasks": [],
                                "is_running": False,
                                "is_authenticating": False,
                            }
                        )
                    )
                except Exception:
                    pass

            async for raw_msg in websocket:
                try:
                    data = json.loads(raw_msg)
                except json.JSONDecodeError:
                    continue
                await self.handle_client_message(websocket, data)

        except websockets.ConnectionClosed:
            pass
        except Exception as ws_err:
            logger.exception("Unexpected exception in ws_handler: %s", ws_err)
        finally:
            self.clients.discard(websocket)
            logger.info("Client disconnected (%d active)", len(self.clients))

    async def apply_session_workspace(
        self,
        target_str: str,
        cid: str = "",
        emit_system_card: bool = False,
    ) -> Optional[str]:
        """Applies a workspace change consistently across session context, summaries/settings,
        per-session ACP eviction (zero daemon restart on agy >= 1.6.6), and WebSocket broadcasts."""
        clean_cid = str(cid).strip() if cid else ""
        if clean_cid in self.orchestrator._migrated_cids:
            clean_cid = self.orchestrator._migrated_cids[clean_cid]

        if clean_cid:
            ctx = self.orchestrator.get_or_create_context(clean_cid)
            self.storage.update_conversation_workspace(clean_cid, target_str)
            if ctx.is_running:
                # Queue workspace switch for next turn without interrupting active run or siblings
                ctx.pending_workspace = target_str
            else:
                ctx.workspace = target_str
                ctx.pending_workspace = None
                if clean_cid in self.orchestrator._acp_sessions:
                    try:
                        await self.orchestrator.close_acp_session(clean_cid)
                    except Exception as acp_err:
                        logger.warning("Failed to evict ACP session %s: %s", clean_cid, acp_err)
        else:
            self.orchestrator.draft_context.workspace = target_str
            if self.orchestrator.acp_proc is None:
                self.orchestrator._desired_acp_cwd = target_str

        self.orchestrator.config.workspace = target_str
        branch = get_git_branch(target_str)
        active_ctx = ctx if clean_cid else self.orchestrator.draft_context

        await self.broadcast({
            "type": "config_updated",
            "conversation_id": clean_cid or None,
            "config": {
                "conversation_id": clean_cid or None,
                "model": active_ctx.model or self.orchestrator.config.model,
                "mode": active_ctx.mode or self.orchestrator.config.mode,
                "effort": active_ctx.effort or self.orchestrator.config.effort,
                "workspace": target_str,
                "git_branch": branch,
            },
        })
        sessions = self.get_all_sessions(limit=100)
        await self.broadcast({"type": "session_list", "sessions": sessions})
        if emit_system_card:
            await self.broadcast({
                "type": "system_card",
                "title": "Session Workspace Changed",
                "markdown": f"Working directory for this session replaced with: `{target_str}`"
                + (f"\n\nGit branch: **`{branch}`**" if branch else ""),
                "level": "info",
            })
        return branch

    async def _perform_session_fork(
        self,
        orig_cid: str,
        branch_name: Optional[str] = None,
        message_id: Optional[str] = None,
        websocket: Optional[ServerConnection] = None,
    ) -> None:
        """Unified branch/fork path using native ACP `session/fork` (with legacy fallback only when unsupported)."""
        clean_orig = (orig_cid or "").strip()
        clean_msg_id = (message_id or "").strip() or None
        if not clean_orig:
            return

        orig_ctx = self.orchestrator._sessions.get(clean_orig)
        def_model, def_mode, def_effort = self.orchestrator._global_defaults()
        branch_model = orig_ctx.model if (orig_ctx and orig_ctx.model) else def_model
        branch_mode = orig_ctx.mode if (orig_ctx and orig_ctx.mode) else def_mode
        branch_effort = orig_ctx.effort if orig_ctx is not None else def_effort
        orig_meta_ws = (load_app_settings().get("session_workspaces") or {}).get(clean_orig)
        branch_ws = (
            orig_meta_ws
            if (orig_meta_ws and Path(orig_meta_ws).is_dir())
            else (orig_ctx.workspace if (orig_ctx and orig_ctx.workspace) else self.default_workspace)
        )

        async def _send_err(title: str, md: str) -> None:
            payload = {"type": "system_card", "title": title, "markdown": md, "level": "error"}
            if websocket is not None:
                await websocket.send(json.dumps(payload))
            else:
                await self.broadcast(payload)

        try:
            used_acp_fork = False
            try:
                await self.orchestrator.ensure_acp_daemon()
            except Exception as daemon_err:
                logger.warning("Could not ensure ACP daemon before fork: %s", daemon_err)

            if self.orchestrator._acp_supports_fork:
                new_session = await self.orchestrator.fork_acp_session(
                    clean_orig,
                    workspace=branch_ws,
                    branch_name=branch_name,
                    message_id=clean_msg_id,
                )
                used_acp_fork = True
            elif clean_msg_id:
                await _send_err(
                    "Fork Error",
                    "Per-turn forking requires an ACP engine that advertises `sessionCapabilities.fork` (agy >= 1.6.6).",
                )
                return
            else:
                logger.warning("ACP session/fork unavailable; falling back to legacy SQLite branch for %s", clean_orig[:8])
                new_session = self.storage.branch_conversation(clean_orig, branch_name)

            new_cid = new_session["conversation_id"]
            if not used_acp_fork and orig_meta_ws and Path(orig_meta_ws).is_dir():
                def _prop_ws(cur: dict[str, Any]) -> None:
                    sw = dict(cur.get("session_workspaces") or {})
                    sw[new_cid] = str(Path(orig_meta_ws).resolve())
                    cur["session_workspaces"] = sw
                update_app_settings(_prop_ws)

            ctx = self.orchestrator.get_or_create_context(
                new_cid,
                workspace=new_session.get("workspace") or branch_ws,
                model=branch_model,
                mode=branch_mode,
                effort=branch_effort,
            )
            save_persisted_session_config(new_cid, model=ctx.model, mode=ctx.mode, effort=ctx.effort)
            self.orchestrator._pop_pending_task_completions(new_cid)
            matching_timers = [k for k in self.orchestrator._pending_task_timers if cid_matches(k, new_cid)]
            for k in matching_timers:
                self.orchestrator._pending_task_timers.pop(k).cancel()
            self.orchestrator.active_view_cid = new_cid

            sessions = self.get_all_sessions(limit=100)
            await self.broadcast({"type": "session_list", "sessions": sessions})
            history = self.storage.load_transcript(new_cid)
            meta = self.storage.get_conversation_meta(new_cid)
            branch = get_git_branch(ctx.workspace)
            branch_model_efforts = load_app_settings().get("model_efforts", {})
            cfg_payload = {
                "conversation_id": new_cid,
                "model": ctx.model,
                "mode": ctx.mode,
                "effort": ctx.effort,
                "model_efforts": branch_model_efforts,
                "workspace": ctx.workspace,
                "git_branch": branch,
            }
            await self.broadcast({
                "type": "session_history",
                "conversation_id": new_cid,
                "title": meta["title"],
                "meta": meta,
                "workspace": ctx.workspace,
                "git_branch": branch,
                "messages": history,
                "force_switch": True,
                "context_usage": {
                    "used_tokens": ctx.context_used_tokens,
                    "limit_tokens": ctx.context_limit_tokens,
                    "used_pct": ctx.context_used_pct,
                },
                "config": cfg_payload,
            })
            await self.broadcast({
                "type": "config_updated",
                "conversation_id": new_cid,
                "force_switch": True,
                "config": cfg_payload,
            })
            fork_label = "Conversation Forked" if clean_msg_id else "Conversation Branched"
            await self.broadcast({
                "type": "system_card",
                "title": fork_label,
                "markdown": f"Switched to **{meta['title']}** (`{new_cid[:8]}...`)."
                + (f" Forked at `{clean_msg_id}`." if clean_msg_id else " You can now diverge this session independently."),
                "level": "info",
            })
        except AcpRpcError as rpc_exc:
            if rpc_exc.code == -32602:
                await _send_err(
                    "Fork Error",
                    f"Cannot fork at message `{clean_msg_id or 'unknown'}`: {rpc_exc.message}. You can run a full-session `/branch` instead.",
                )
            else:
                logger.exception("ACP session/fork error for %s", clean_orig)
                await _send_err("Fork Error", f"ACP fork failed (`{rpc_exc.code}`): `{rpc_exc.message}`")
        except Exception as exc:
            logger.exception("Failed to fork/branch session %s", clean_orig)
            await _send_err("Branch Failed", f"Could not branch session: `{exc}`")

    async def handle_client_message(
        self, websocket: ServerConnection, data: dict[str, Any]
    ) -> None:
        mtype = data.get("type")

        if mtype == "ping":
            await websocket.send(json.dumps({"type": "pong", "time": time.time()}))
            return

        if mtype in ("request_auth_url", "trigger_login"):
            has_pending = bool(self.orchestrator._pending_auth_prompt)
            req_cid = (
                (str(data.get("conversation_id") or "").strip() or self.orchestrator._pending_auth_cid or None)
                if has_pending
                else None
            )
            asyncio.create_task(
                self.orchestrator.trigger_in_app_login(
                    turn_id=None,
                    conversation_id=req_cid,
                    standalone=not has_pending,
                )
            )
            return

        if mtype == "cancel_auth":
            self.orchestrator._clear_pending_auth()
            if self.orchestrator.is_authenticating:
                self.orchestrator._cleanup_auth()
            return

        if mtype == "get_account_status":
            info = await refresh_google_account_status()
            await websocket.send(json.dumps({"type": "account_status", **info}))
            return

        if mtype == "logout_account":
            info = await self.orchestrator.logout_google_account()
            self._cached_quotas = []
            self._cached_quota_groups = []
            self._quotas_available = False
            self._quotas_cached_at = 0.0
            await self.broadcast({"type": "account_status", **info})
            await self.broadcast({"type": "auth_logged_out", "account": info})
            return

        if mtype == "submit_auth_code":
            code = str(data.get("code") or "").strip()
            if code:
                asyncio.create_task(self.orchestrator.submit_auth_code(code))
            else:
                asyncio.create_task(
                    self.orchestrator.broadcast({
                        "type": "auth_failed",
                        "error": "Authorization code cannot be empty.",
                    })
                )
            return

        if mtype == "refresh_models":
            asyncio.create_task(self.refresh_models())
            return

        # Custom Instructions
        if mtype in ("get_user_prompt", "get_prompts"):
            p_data = get_user_prompt_data()
            await websocket.send(json.dumps({"type": "user_prompt_data", **p_data}))
            return

        if mtype in ("save_user_prompt", "save_prompts"):
            content = str(data.get("content") or data.get("user_prompt") or "")
            try:
                res = save_user_prompt_data(content)
                await websocket.send(json.dumps({"type": "user_prompt_saved", **res}))
                await self.broadcast({
                    "type": "system_card",
                    "title": "Custom Instructions Saved",
                    "markdown": f"Custom user instructions saved ({res['bytes']} bytes).",
                    "level": "info",
                })
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "system_card",
                    "title": "Save Failed",
                    "markdown": f"Failed to save user instructions: `{exc}`",
                    "level": "error",
                }))
            return

        # SSH Key Management
        if mtype == "list_ssh_keys":
            keys = await list_ssh_keys()
            await websocket.send(json.dumps({"type": "ssh_keys_list", "keys": keys}))
            return

        if mtype == "generate_ssh_key":
            name = str(data.get("name") or "").strip()
            ktype = str(data.get("key_type") or "ed25519").strip()
            overwrite = bool(data.get("overwrite", False))
            try:
                new_key = await generate_ssh_key(name, ktype, overwrite=overwrite)
                keys = await list_ssh_keys()
                await self.broadcast({"type": "ssh_keys_list", "keys": keys})
                await self.broadcast({"type": "ssh_key_created", "key": new_key})
                await self.broadcast({
                    "type": "system_card",
                    "title": "SSH Key Generated",
                    "markdown": f"Generated `{name}` ({ktype.upper()}) and synchronized `~/.ssh/config`.",
                    "level": "info",
                })
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "system_card",
                    "title": "SSH Key Generation Failed",
                    "markdown": f"Could not generate SSH key: `{exc}`",
                    "level": "error",
                }))
            return

        if mtype == "export_ssh_key":
            name = str(data.get("name") or "").strip()
            try:
                dest = export_ssh_key(name)
                await websocket.send(json.dumps({"type": "ssh_key_exported", "name": name, "destination": dest}))
                await self.broadcast({
                    "type": "system_card",
                    "title": "Public Key Exported",
                    "markdown": f"Saved `{name}.pub` to `{dest}`.",
                    "level": "info",
                })
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "system_card",
                    "title": "Export Failed",
                    "markdown": f"Could not export public key: `{exc}`",
                    "level": "error",
                }))
            return

        if mtype == "delete_ssh_key":
            name = str(data.get("name") or "").strip()
            if name:
                ok = delete_ssh_key(name)
                if ok:
                    keys = await list_ssh_keys()
                    await self.broadcast({"type": "ssh_keys_list", "keys": keys})
                    await self.broadcast({"type": "ssh_key_deleted", "name": name})
            return

        if mtype == "get_ssh_pub_key":
            name = str(data.get("name") or "").strip()
            try:
                pub_txt = get_ssh_pub_key(name)
                await websocket.send(json.dumps({"type": "ssh_pub_key", "name": name, "public_key": pub_txt}))
            except Exception as exc:
                await websocket.send(json.dumps({"type": "system_card", "title": "Key Read Error", "markdown": str(exc), "level": "error"}))
            return

        # API Keys Management
        if mtype == "list_api_keys":
            keys = list_api_keys_masked()
            await websocket.send(json.dumps({"type": "api_keys_list", "keys": keys}))
            return

        if mtype == "save_api_key":
            name = str(data.get("name") or "").strip()
            val = str(data.get("value") or "").strip()
            desc = str(data.get("description") or "").strip()
            try:
                res = save_api_key(name, val, desc)
                keys = list_api_keys_masked()
                await self.broadcast({"type": "api_keys_list", "keys": keys})
                await self.broadcast({"type": "api_key_saved", "key": res})
                await self.broadcast({
                    "type": "system_card",
                    "title": "API Key Stored",
                    "markdown": f"Stored `{name}` and updated `~/.gemini/config/rules/api_keys_manifest.md`.",
                    "level": "info",
                })
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "system_card",
                    "title": "Save Failed",
                    "markdown": f"Could not store API key: `{exc}`",
                    "level": "error",
                }))
            return

        if mtype == "delete_api_key":
            name = str(data.get("name") or "").strip()
            if name:
                ok = delete_api_key(name)
                if ok:
                    keys = list_api_keys_masked()
                    await self.broadcast({"type": "api_keys_list", "keys": keys})
                    await self.broadcast({"type": "api_key_deleted", "name": name})
            return

        # Skills Management
        if mtype == "list_skills":
            skills = discover_skills(self.orchestrator.config.workspace)
            await websocket.send(json.dumps({"type": "skills_list", "skills": skills}))
            return

        if mtype in ("get_skill", "get_skill_content"):
            path_str = str(data.get("path") or "").strip()
            for_edit = bool(data.get("for_edit", False))
            name = str(data.get("name") or "").strip()
            try:
                content = get_skill_content(path_str, self.orchestrator.config.workspace)
                if not name and path_str:
                    p = Path(path_str)
                    name = p.parent.name if p.name == "SKILL.md" else p.stem
                await websocket.send(json.dumps({
                    "type": "skill_content",
                    "path": path_str,
                    "content": content,
                    "name": name,
                    "for_edit": for_edit
                }))
            except Exception as exc:
                await websocket.send(json.dumps({"type": "system_card", "title": "Skill Read Error", "markdown": str(exc), "level": "error"}))
            return

        if mtype == "save_skill":
            name = str(data.get("name") or data.get("folder_name") or "").strip()
            scope = str(data.get("scope") or "global").strip()
            content = str(data.get("content") or "").strip()
            target_path = str(data.get("path") or data.get("target_path") or "").strip() or None
            try:
                res = save_skill(
                    name,
                    scope,
                    content,
                    self.orchestrator.config.workspace,
                    target_path=target_path,
                )
                skills = discover_skills(self.orchestrator.config.workspace)
                await self.broadcast({"type": "skills_list", "skills": skills})
                await self.broadcast({"type": "skill_saved", "skill": res})
                await self.broadcast({
                    "type": "system_card",
                    "title": "Skill Saved",
                    "markdown": f"Saved skill **`{res['name']}`** to `{res['path']}`.",
                    "level": "info",
                })
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "system_card",
                    "title": "Skill Save Failed",
                    "markdown": f"Could not save skill: `{exc}`",
                    "level": "error",
                }))
            return

        if mtype == "delete_skill":
            path_str = str(data.get("path") or "").strip()
            try:
                ok = delete_skill(path_str, self.orchestrator.config.workspace)
                if ok:
                    skills = discover_skills(self.orchestrator.config.workspace)
                    await self.broadcast({"type": "skills_list", "skills": skills})
                    await self.broadcast({"type": "skill_deleted", "path": path_str})
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "system_card",
                    "title": "Skill Delete Failed",
                    "markdown": f"Could not delete skill: `{exc}`",
                    "level": "error",
                }))
            return

        if mtype == "create_skill_prompt":
            s_name = str(data.get("name") or "").strip()
            s_what = str(data.get("what") or data.get("purpose") or "").strip()
            s_when = str(data.get("when") or data.get("trigger") or "").strip()
            s_scope = str(data.get("scope") or "global").strip()
            req_model = str(data.get("model") or "").strip() or None
            raw_effort = str(data.get("effort") or "").strip().lower()
            req_effort = raw_effort if raw_effort in VALID_EFFORTS else None

            current_ws = self.orchestrator.config.workspace or self.default_workspace
            target_path = f"{current_ws}/.agents/skills/{s_name}/SKILL.md" if s_scope.lower() == "workspace" else f"{GLOBAL_SKILLS_DIR}/{s_name}/SKILL.md"

            ai_prompt = (
                f"The user wants to create a new Antigravity skill:\n"
                f"- Name: {s_name}\n"
                f"- Purpose: {s_what}\n"
                f"- Trigger Condition: {s_when}\n"
                f"- Scope: {s_scope.capitalize()}\n"
                f"- Target Path: {target_path}\n\n"
                f"Frontmatter Requirements:\n"
                f"- Must start with fenced YAML (`---`) with `name: {s_name}` (kebab-case) and `description` (>= 20 characters explaining what it does and when to activate it).\n"
                f"- Android Sandbox Rule: If the skill includes helper scripts, always instruct the agent to run them via `bash <script>` or `python3 <script>`, never `./<script>` (due to Android SELinux W^X restrictions).\n\n"
                f"Please design the complete SKILL.md. If any parameters, scripts, or edge cases are unclear, interview the user first. Once aligned, create the skill directory and write SKILL.md."
            )
            def_model, def_mode, def_effort = self.orchestrator._active_view_defaults()
            use_model = req_model or def_model
            use_effort = req_effort or def_effort

            asyncio.create_task(
                self.orchestrator.execute_turn(
                    ai_prompt,
                    conversation_id=None,
                    model=use_model,
                    mode=def_mode,
                    effort=use_effort,
                    workspace=current_ws,
                    initial_title=f"Skill: {s_name}",
                )
            )
            return

        if mtype == "edit_skill_prompt":
            path_str = str(data.get("path") or "").strip()
            s_name = str(data.get("name") or (Path(path_str).parent.name if Path(path_str).name == "SKILL.md" else Path(path_str).stem) or "Skill").strip()
            req_model = str(data.get("model") or "").strip() or None
            raw_effort = str(data.get("effort") or "").strip().lower()
            req_effort = raw_effort if raw_effort in VALID_EFFORTS else None
            ai_prompt = (
                f"The user wants to edit this skill: {path_str}.\n"
                f"Study the existing SKILL.md and associated files in detail, then ask the user how they would like to modify it."
            )
            current_ws = self.orchestrator.config.workspace or self.default_workspace
            def_model, def_mode, def_effort = self.orchestrator._active_view_defaults()
            use_model = req_model or def_model
            use_effort = req_effort or def_effort

            asyncio.create_task(
                self.orchestrator.execute_turn(
                    ai_prompt,
                    conversation_id=None,
                    model=use_model,
                    mode=def_mode,
                    effort=use_effort,
                    workspace=current_ws,
                    initial_title=f"Edit: {s_name}",
                )
            )
            return

        # MCP Servers Management
        if mtype == "list_mcp_servers":
            servers = load_masked_mcp_servers()
            await websocket.send(json.dumps({"type": "mcp_servers_list", "servers": servers}))
            async def _probe():
                status_map = await probe_mcp_health()
                await self.broadcast({"type": "mcp_health_update", "status_map": status_map})
            asyncio.create_task(_probe())
            return

        if mtype == "probe_mcp_health":
            name = str(data.get("name") or "").strip()
            if name:
                res = await probe_single_mcp_server(name)
                is_ok = res.get("status") in ("connected", "ready")
                await websocket.send(json.dumps({
                    "type": "mcp_probe_result",
                    "name": name,
                    "status": res.get("status", "error"),
                    "message": res.get("message", ""),
                    "ok": is_ok,
                }))
                await self.broadcast({
                    "type": "mcp_health_update",
                    "status_map": {name: res},
                })
            else:
                status_map = await probe_mcp_health()
                await websocket.send(json.dumps({
                    "type": "mcp_probe_result",
                    "name": "all",
                    "status": "connected",
                    "message": f"Health check completed for {len(status_map)} server(s)",
                    "ok": True,
                }))
                await self.broadcast({"type": "mcp_health_update", "status_map": status_map})
            return

        if mtype == "add_mcp_server":
            name = str(data.get("name") or "").strip()
            trans = str(data.get("transport") or "http").strip()
            url_cmd = str(data.get("url_or_command") or data.get("url") or data.get("command") or "").strip()
            args = data.get("args")
            headers = data.get("headers")
            env = data.get("env")
            download_url = data.get("download_url") or data.get("downloadUrl")
            checksum = data.get("checksum")
            auth_mode = data.get("auth_mode") or data.get("authMode") or "api_key"
            client_id = data.get("client_id") or data.get("clientId")
            client_secret = data.get("client_secret") or data.get("clientSecret")
            scopes = data.get("scopes")
            async def _prov_cb(text: str, pct: int):
                await self.broadcast({
                    "type": "mcp_progress",
                    "server": name,
                    "text": text,
                    "percent": pct,
                })

            try:
                res = await add_mcp_server(
                    name=name,
                    transport=trans,
                    url_or_command=url_cmd,
                    args=args,
                    headers=headers,
                    env=env,
                    download_url=download_url,
                    checksum=checksum,
                    auth_mode=auth_mode,
                    client_id=client_id,
                    client_secret=client_secret,
                    scopes=scopes,
                    progress_cb=_prov_cb,
                )
                servers = load_masked_mcp_servers()
                await self.broadcast({"type": "mcp_servers_list", "servers": servers})
                await self.broadcast({"type": "mcp_server_added", "server": res})
                await self.broadcast({
                    "type": "system_card",
                    "title": "MCP Server Saved",
                    "markdown": f"Saved MCP server **`{name}`** ({trans.upper()}). Changes take effect immediately for proxy requests.",
                    "level": "info",
                })
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "mcp_operation_failed",
                    "operation": "add",
                    "name": name,
                    "error": str(exc),
                }))
                await websocket.send(json.dumps({
                    "type": "system_card",
                    "title": "Add MCP Server Failed",
                    "markdown": f"Could not add MCP server: `{exc}`",
                    "level": "error",
                }))
            return

        if mtype == "initiate_mcp_oauth":
            name = str(data.get("name") or "").strip()
            try:
                auth_url = await McpOAuth2Manager.initiate_oauth_flow(
                    server_name=name,
                    redirect_uri=f"http://127.0.0.1:{PORT}/oauth/callback",
                )
                await websocket.send(json.dumps({
                    "type": "open_oauth_url",
                    "url": auth_url,
                    "server": name,
                }))
            except Exception as exc:
                logger.error("Failed to initiate OAuth for %s: %s", name, exc)
                await websocket.send(json.dumps({
                    "type": "mcp_operation_failed",
                    "operation": "oauth",
                    "name": name,
                    "error": str(exc),
                }))
                await websocket.send(json.dumps({
                    "type": "system_card",
                    "title": "OAuth Initiation Failed",
                    "markdown": f"Could not start OAuth flow for `{name}`: {exc}",
                    "level": "error",
                }))
            return

        if mtype == "disconnect_mcp_oauth":
            name = str(data.get("name") or "").strip()
            try:
                query_keystore_vault("delete_key", name=f"__MCP_OAUTH_{name}__")
                vault = load_mcp_vault()
                if name in vault:
                    vault[name]["authenticated"] = False
                    save_mcp_vault(vault)
                servers = load_masked_mcp_servers()
                await self.broadcast({"type": "mcp_servers_list", "servers": servers})
                await self.broadcast({
                    "type": "system_card",
                    "title": "Disconnected OAuth",
                    "markdown": f"Disconnected OAuth session for **`{name}`**.",
                    "level": "info",
                })
            except Exception as exc:
                logger.error("Failed to disconnect OAuth for %s: %s", name, exc)
            return

        if mtype == "reprovision_mcp_binary":
            name = str(data.get("name") or "").strip()
            try:
                vault = load_mcp_vault()
                v_entry = vault.get(name, {})
                d_url = v_entry.get("downloadUrl")
                c_sum = v_entry.get("checksum")
                cmd = v_entry.get("command") or name
                if not d_url:
                    raise ValueError(f"No download URL configured for Stdio server '{name}'")
                await websocket.send(json.dumps({
                    "type": "system_card",
                    "title": "Provisioning Binary",
                    "markdown": f"Re-downloading and validating ARM64 binary for **`{name}`**...",
                    "level": "info",
                }))
                await McpBinaryProvisioner.provision_stdio_binary(name, cmd, d_url, c_sum)
                v_entry["provisioned"] = True
                save_mcp_vault(vault)
                servers = load_masked_mcp_servers()
                await self.broadcast({"type": "mcp_servers_list", "servers": servers})
                await self.broadcast({
                    "type": "system_card",
                    "title": "Binary Staged",
                    "markdown": f"Successfully staged and verified ARM64 binary for **`{name}`**.",
                    "level": "info",
                })
            except Exception as exc:
                logger.error("Failed to reprovision binary for %s: %s", name, exc)
                await websocket.send(json.dumps({
                    "type": "mcp_operation_failed",
                    "operation": "reprovision",
                    "name": name,
                    "error": str(exc),
                }))
                await websocket.send(json.dumps({
                    "type": "system_card",
                    "title": "Provisioning Failed",
                    "markdown": f"Failed to provision binary for `{name}`: {exc}",
                    "level": "error",
                }))
            return

        if mtype == "toggle_mcp_server":
            name = str(data.get("name") or "").strip()
            enabled = bool(data.get("enabled", True))
            try:
                res = await toggle_mcp_server(name, enabled)
                servers = load_masked_mcp_servers()
                await self.broadcast({"type": "mcp_servers_list", "servers": servers})
                await self.broadcast({"type": "mcp_server_toggled", "server": res})
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "system_card",
                    "title": "Toggle Failed",
                    "markdown": f"Could not toggle MCP server: `{exc}`",
                    "level": "error",
                }))
            return

        if mtype == "delete_mcp_server":
            name = str(data.get("name") or "").strip()
            try:
                res = await delete_mcp_server(name)
                servers = load_masked_mcp_servers()
                await self.broadcast({"type": "mcp_servers_list", "servers": servers})
                await self.broadcast({"type": "mcp_server_deleted", "server": res})
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "system_card",
                    "title": "Delete MCP Server Failed",
                    "markdown": f"Could not remove MCP server: `{exc}`",
                    "level": "error",
                }))
            return

        if mtype == "re_register_mcps":
            try:
                await self.orchestrator.recycle_acp_daemon()
                servers = load_masked_mcp_servers()
                await self.broadcast({"type": "mcp_servers_list", "servers": servers})
                await self.broadcast({
                    "type": "system_card",
                    "title": "MCPs Re-Registered",
                    "markdown": "Agent daemon reloaded. Tool schemas have been refreshed.",
                    "level": "info",
                })
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "system_card",
                    "title": "Re-Register Failed",
                    "markdown": f"Could not re-register MCPs: `{exc}`",
                    "level": "error",
                }))
            return

        if mtype == "setup_mcp_prompt":
            brief = str(data.get("brief") or "").strip()
            name = str(data.get("name") or "").strip()
            details = str(data.get("details") or "").strip()
            req_model = str(data.get("model") or "").strip() or None
            raw_effort = str(data.get("effort") or "").strip().lower()
            req_effort = raw_effort if raw_effort in VALID_EFFORTS else None
            if not brief and (name or details):
                brief = f"{name}: {details}".strip(": ") if details else name
            active_keys = list(load_api_keys_store().get("keys", {}).keys())
            keys_hint = ", ".join(f"`${k}`" for k in active_keys) if active_keys else "none configured yet"

            ai_prompt = (
                f"The user wants to configure an MCP server in Antigravity Studio for Android:\n"
                f"Description: {brief}\n\n"
                f"Environment Context:\n"
                f"- Config path: ~/.gemini/config/mcp_config.json (must have 0600 permissions).\n"
                f"- CLI tool: `agy mcp` (run `agy mcp --help` and `agy mcp add --help` to inspect exact flags). Always pass `--type http` for remote URLs or `--type stdio` for local commands.\n"
                f"- Available local runtimes for Stdio MCP servers: `python3` (Python 3.14), `node`/`npx` (installable on demand via `apk add --no-cache nodejs npm`), `bash`, `curl`, `git`, `busybox`. Note that `docker` is NOT supported in this Android sandbox; prefer Streamable HTTP (`--type http`) or local Python/Node MCP servers.\n"
                f"- Pre-configured environment API keys available: {keys_hint}.\n\n"
                f"CRITICAL SECURITY & SECRET REFERENCE DIRECTIVES:\n"
                f"1. NEVER ask or require the user to send, paste, or type raw secret API tokens or credentials in chat.\n"
                f"2. All credentials MUST be referenced BY NAME using variable references (e.g., `$KEY_NAME` or `${{KEY_NAME}}`). The system reverse-proxy dynamically resolves these references in-flight.\n"
                f"3. For HTTP MCP servers with authorization headers, use references such as `\"headers\": {{\"Authorization\": \"Bearer $KEY_NAME\"}}` or `\"headers\": {{\"X-API-Key\": \"$KEY_NAME\"}}`.\n"
                f"4. If a required API key is not yet in the pre-configured keys ({keys_hint}), instruct the user to add it in Settings [⚙] → API Keys first. Then reference its `$KEY_NAME`.\n\n"
                f"Please configure this server, verify ~/.gemini/config/mcp_config.json is valid JSON with 0600 permissions, and test readiness with `agy mcp list`."
            )
            current_ws = self.orchestrator.config.workspace or self.default_workspace
            def_model, def_mode, def_effort = self.orchestrator._active_view_defaults()
            use_model = req_model or def_model
            use_effort = req_effort or def_effort

            asyncio.create_task(
                self.orchestrator.execute_turn(
                    ai_prompt,
                    conversation_id=None,
                    model=use_model,
                    mode=def_mode,
                    effort=use_effort,
                    workspace=current_ws,
                    initial_title=f"Setup MCP: {name or brief[:16]}",
                )
            )
            return

        # Package Manager (v1.3.0)
        if mtype == "get_packages":
            pkg_data = get_installed_packages()
            await websocket.send(json.dumps({"type": "packages_data", **pkg_data}))
            return

        if mtype == "delete_package":
            pkg_name = str(data.get("name") or "").strip()
            try:
                validate_pkg_name(pkg_name)
                await self.broadcast({
                    "type": "package_mutation_status",
                    "action": "delete",
                    "package": pkg_name,
                    "in_progress": True,
                })
                success, msg = await delete_package(pkg_name)
                await self.broadcast({
                    "type": "package_mutation_result",
                    "action": "delete",
                    "package": pkg_name,
                    "success": success,
                    "message": msg,
                })
                pkg_data = get_installed_packages()
                await self.broadcast({"type": "packages_data", **pkg_data})
            except Exception as exc:
                await self.broadcast({
                    "type": "package_mutation_result",
                    "action": "delete",
                    "package": pkg_name,
                    "success": False,
                    "message": str(exc),
                })
            return

        if mtype == "upgrade_package":
            pkg_name = str(data.get("name") or "").strip()
            try:
                validate_pkg_name(pkg_name)
                await self.broadcast({
                    "type": "package_mutation_status",
                    "action": "upgrade",
                    "package": pkg_name,
                    "in_progress": True,
                })
                success, msg = await upgrade_package(pkg_name)
                await self.broadcast({
                    "type": "package_mutation_result",
                    "action": "upgrade",
                    "package": pkg_name,
                    "success": success,
                    "message": msg,
                })
                pkg_data = get_installed_packages()
                await self.broadcast({"type": "packages_data", **pkg_data})
            except Exception as exc:
                await self.broadcast({
                    "type": "package_mutation_result",
                    "action": "upgrade",
                    "package": pkg_name,
                    "success": False,
                    "message": str(exc),
                })
            return

        if mtype == "upgrade_all_packages":
            try:
                await self.broadcast({
                    "type": "package_mutation_status",
                    "action": "upgrade_all",
                    "package": "*",
                    "in_progress": True,
                })
                success, msg = await upgrade_all_packages()
                await self.broadcast({
                    "type": "package_mutation_result",
                    "action": "upgrade_all",
                    "package": "*",
                    "success": success,
                    "message": msg,
                })
                pkg_data = get_installed_packages()
                await self.broadcast({"type": "packages_data", **pkg_data})
            except Exception as exc:
                await self.broadcast({
                    "type": "package_mutation_result",
                    "action": "upgrade_all",
                    "package": "*",
                    "success": False,
                    "message": str(exc),
                })
            return

        if mtype == "install_package_prompt":
            raw_query = str(data.get("package_query") or data.get("query") or "").strip()
            clean_query = re.sub(r"[\r\n\t`]", " ", raw_query).strip()[:100]
            if not clean_query:
                return
            req_model = str(data.get("model") or "").strip() or None
            raw_effort = str(data.get("effort") or "").strip().lower()
            req_effort = raw_effort if raw_effort in VALID_EFFORTS else None

            ai_prompt = (
                f'The user wants to install the package: "{clean_query}" in the Antigravity Studio Alpine Linux container.\n\n'
                f"Environment Directives:\n"
                f"- Subsystem: Alpine Linux aarch64 (PRoot container with W^X anonymous ELF loader).\n"
                f"- Package Manager: `apk` (uses `apk add --no-cache <package>`).\n"
                f"- Search Tool: `apk search <term>`.\n\n"
                f"Instructions:\n"
                f"1. Exact Match Check:\n"
                f'   If "{clean_query}" unambiguously identifies a valid Alpine package (e.g., `nodejs`, `python3`, `rust`, `git`, `ffmpeg`, `go`):\n'
                f"   - Immediately execute `apk add --no-cache {clean_query}` via `run_command`.\n"
                f"   - Run a quick smoke verification (e.g. `<binary> --version`).\n"
                f"   - Confirm successful installation and installed version to the user.\n\n"
                f"2. Ambiguous Query Disambiguation (CRITICAL):\n"
                f'   If "{clean_query}" is ambiguous, a general category, or could correspond to multiple package candidates (e.g., "c++", "postgres", "java", "opencv", "linter", or a keyword search):\n'
                f"   - First, run `apk search <term>` via `run_command` to discover valid candidate packages.\n"
                f"   - Present the candidate packages to the user using the interactive question tool:\n"
                f"     ask_question << 'EOF'\n"
                f"     {{\n"
                f'       "questions": [\n'
                f"         {{\n"
                f'           "question": "Which package would you like to install?",\n'
                f'           "options": [\n'
                f'             "(Recommended) <package_1> - <brief description>",\n'
                f'             "<package_2> - <brief description>",\n'
                f'             "<package_3> - <brief description>"\n'
                f"           ],\n"
                f'           "is_multi_select": false\n'
                f"         }}\n"
                f"       ],\n"
                f'       "toolAction": "Selecting package to install",\n'
                f'       "toolSummary": "Package disambiguation"\n'
                f"     }}\n"
                f"     EOF\n"
                f"   - CRITICAL OPTION EXTRACTION: When the user selects an option from `ask_question`, extract ONLY the valid Alpine package name(s) (stripping prefixes like `(Recommended)` and suffixes like `- <description>`) before executing `apk add --no-cache <pkg>`.\n"
                f"   - Run a quick verification of the installed binary to confirm readiness."
            )

            current_ws = self.orchestrator.config.workspace or self.default_workspace
            def_model, def_mode, def_effort = self.orchestrator._active_view_defaults()
            use_model = req_model or def_model
            use_effort = req_effort or def_effort

            asyncio.create_task(
                self.orchestrator.execute_turn(
                    ai_prompt,
                    conversation_id=None,
                    model=use_model,
                    mode=def_mode,
                    effort=use_effort,
                    workspace=current_ws,
                    initial_title=f"Install: {clean_query[:20]}",
                )
            )
            return

        # Storage & Automated Cleanup (v1.9.5)
        if mtype == "get_storage_status":
            try:
                st = await get_storage_status()
                await websocket.send(json.dumps({"type": "storage_status_result", **st}))
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "storage_status_result",
                    "error": str(exc),
                }))
            return

        if mtype == "set_auto_cleanup":
            try:
                enabled = bool(data.get("enabled", True))
                st_data = load_storage_cleanup_state()
                st_data["auto_enabled"] = enabled
                save_storage_cleanup_state(st_data)
                st = await get_storage_status()
                await self.broadcast({"type": "storage_status_result", **st})
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "storage_cleanup_result",
                    "success": False,
                    "message": str(exc),
                }))
            return

        if mtype == "run_storage_cleanup":
            raw_mode = str(data.get("mode") or "safe").strip().lower()
            clean_mode = "deep" if raw_mode == "deep" else "auto"
            if self.orchestrator.is_running:
                await websocket.send(json.dumps({
                    "type": "storage_cleanup_result",
                    "success": False,
                    "message": "An agent turn is currently running. Wait for it to finish before cleaning caches.",
                }))
                return
            try:
                res = await run_storage_cleanup(mode=clean_mode, active_cids=self._active_cleanup_cids())
                await self.broadcast({
                    "type": "storage_cleanup_result",
                    "success": True,
                    "mode": clean_mode,
                    "freed_mb": res.get("freed_mb", 0.0),
                    "build_skipped": res.get("build_skipped", False),
                    "breakdown_mb": res.get("breakdown_mb", {}),
                })
                st = await get_storage_status()
                await self.broadcast({"type": "storage_status_result", **st})
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "storage_cleanup_result",
                    "success": False,
                    "message": str(exc),
                }))
            return

        if mtype == "get_conversations_disk_inventory":
            try:
                inv = await list_conversations_disk_inventory(active_cids=self._active_cleanup_cids())
                await websocket.send(json.dumps({"type": "conversations_disk_inventory_result", **inv}))
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "conversations_disk_inventory_result",
                    "success": False,
                    "message": str(exc),
                    "items": [],
                }))
            return

        if mtype == "preview_conversations_compact":
            try:
                prev = await preview_conversations_compact()
                await websocket.send(json.dumps({"type": "conversations_compact_preview", **prev}))
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "conversations_compact_preview",
                    "success": False,
                    "message": str(exc),
                    "items": [],
                }))
            return

        if mtype == "run_conversations_compact":
            if self.orchestrator.is_running:
                await websocket.send(json.dumps({
                    "type": "conversations_compact_result",
                    "success": False,
                    "action": "compact",
                    "message": "An agent turn is currently running. Wait for it to finish before compacting.",
                }))
                return
            try:
                res = await run_conversations_compact(
                    active_cids=self._active_cleanup_cids(),
                    orchestrator=self.orchestrator,
                )
                await self.broadcast({"type": "conversations_compact_result", **res})
                st = await get_storage_status()
                await self.broadcast({"type": "storage_status_result", **st})
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "conversations_compact_result",
                    "success": False,
                    "action": "compact",
                    "message": str(exc),
                }))
            return

        if mtype == "undo_conversation_compact":
            target_cid = str(data.get("conversation_id") or "").strip()
            running_cids = {
                c for c, ctx in self.orchestrator._sessions.items() if c and ctx.is_running
            }
            try:
                res = await undo_conversation_compact(
                    target_cid,
                    active_cids=running_cids,
                    orchestrator=self.orchestrator,
                )
                await self.broadcast({"type": "conversations_compact_result", **res})
                st = await get_storage_status()
                await self.broadcast({"type": "storage_status_result", **st})
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "conversations_compact_result",
                    "success": False,
                    "action": "undo",
                    "message": str(exc),
                }))
            return

        if mtype == "delete_compact_backups":
            raw_ids = data.get("conversation_ids")
            target_ids = raw_ids if isinstance(raw_ids, list) else None
            try:
                res = await delete_compact_backups(target_ids)
                await self.broadcast({"type": "conversations_compact_result", **res})
                st = await get_storage_status()
                await self.broadcast({"type": "storage_status_result", **st})
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "conversations_compact_result",
                    "success": False,
                    "action": "delete_backups",
                    "message": str(exc),
                }))
            return

        if mtype == "set_storage_retention":
            try:
                patch: dict[str, Any] = {}
                if "auto_delete_enabled" in data:
                    patch["auto_delete_enabled"] = bool(data.get("auto_delete_enabled"))
                if "auto_delete_days" in data:
                    patch["auto_delete_days"] = data.get("auto_delete_days")
                if "auto_clean_days" in data:
                    patch["auto_clean_days"] = data.get("auto_clean_days")
                save_storage_retention_config(patch)
                st = await get_storage_status()
                await self.broadcast({"type": "storage_status_result", **st})
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "storage_cleanup_result",
                    "success": False,
                    "message": str(exc),
                }))
            return

        if mtype == "preview_conversations_clean":
            try:
                prev = await preview_conversations_clean(
                    older_than=str(data.get("older_than") or "30d"),
                    keep_recent=int(data.get("keep_recent") or 0),
                    min_size=str(data.get("min_size") or ""),
                    hidden_only=bool(data.get("hidden_only", False)),
                    agent_filter=str(data.get("agent_filter") or ""),
                    active_cids=self._active_cleanup_cids(),
                )
                await websocket.send(json.dumps({"type": "conversations_clean_preview", **prev}))
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "conversations_clean_preview",
                    "success": False,
                    "message": str(exc),
                    "candidates": [],
                    "excluded": [],
                }))
            return

        if mtype == "execute_conversations_clean":
            raw_ids = data.get("conversation_ids")
            if not isinstance(raw_ids, list) or not raw_ids:
                await websocket.send(json.dumps({
                    "type": "conversations_clean_result",
                    "success": False,
                    "deleted_count": 0,
                    "message": "Preview conversations first and provide explicit vetted IDs.",
                }))
                return
            try:
                res = await execute_conversations_clean(
                    raw_ids,
                    active_cids=self._active_cleanup_cids(),
                    storage=self.storage,
                    orchestrator=self.orchestrator,
                )
                await self.broadcast({"type": "conversations_clean_result", **res})
                st = await get_storage_status()
                await self.broadcast({"type": "storage_status_result", **st})
                if res.get("deleted_count", 0) > 0:
                    await self.broadcast({
                        "type": "session_list",
                        "sessions": self.get_all_sessions(limit=100),
                        "unread_sessions": list(self.orchestrator.unread_sessions),
                    })
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "conversations_clean_result",
                    "success": False,
                    "deleted_count": 0,
                    "message": str(exc),
                }))
            return

        # Updates Check
        if mtype == "check_for_updates":
            try:
                res = await check_github_updates()
                await websocket.send(json.dumps({"type": "update_check_result", **res}))
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "update_check_result",
                    "status": "error",
                    "message": str(exc),
                }))
            return

        # Engine Status & Lifecycle (v1.7.0 Decoupled Engine)
        if mtype == "get_engine_status":
            st = get_engine_status()
            await websocket.send(json.dumps({"type": "engine_status_result", **st}))
            return

        if mtype == "check_engine_updates":
            try:
                res = await check_engine_updates()
                await websocket.send(json.dumps({"type": "engine_update_check_result", **res}))
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "engine_update_check_result",
                    "status": "error",
                    "message": str(exc),
                }))
            return

        if mtype == "install_engine":
            dl_url = data.get("download_url")
            tag_name = data.get("tag_name")
            sha512 = data.get("sha512")
            try:
                res = await install_or_update_engine(
                    download_url=dl_url,
                    tag_name=tag_name,
                    expected_sha512=sha512,
                    broadcast_callback=self.broadcast,
                    post_swap_callback=self._post_engine_swap_recycle,
                )
                await websocket.send(json.dumps({"type": "engine_install_result", **res}))
                if res.get("status") == "ok":
                    asyncio.create_task(self.refresh_models())
            except Exception as exc:
                await websocket.send(json.dumps({
                    "type": "engine_install_result",
                    "status": "error",
                    "message": str(exc),
                }))
            return

        # Configuration Export (v1.6.3 Spec 03)
        if mtype == "export_configurations":
            categories = data.get("categories") or ["ssh_keys", "api_keys", "skills", "mcps", "packages"]
            password = str(data.get("password") or "")
            try:
                filename, content, dest = await generate_config_export_bundle(categories, password)
                await websocket.send(json.dumps({
                    "type": "export_configurations_result",
                    "success": True,
                    "filename": filename,
                    "content": content,
                    "destination": dest,
                }))
                await self.broadcast({
                    "type": "system_card",
                    "title": "Configuration Exported",
                    "markdown": f"Exported encrypted `{filename}` to `{dest}`.",
                    "level": "info",
                })
            except Exception as exc:
                logger.exception("Export failed: %s", exc)
                await websocket.send(json.dumps({
                    "type": "export_configurations_result",
                    "success": False,
                    "error": str(exc),
                }))
            return

        # Configuration Local Import (v1.6.3 Spec 02 & 03)
        if mtype == "import_configurations":
            content = data.get("content", "")
            password = data.get("password")
            if not isinstance(content, str) or not content:
                await websocket.send(json.dumps({
                    "type": "import_configurations_result",
                    "success": False,
                    "error": "No configuration content provided.",
                }))
                return

            if IMPORT_MUTATION_LOCK.locked():
                await websocket.send(json.dumps({
                    "type": "import_configurations_result",
                    "success": False,
                    "error": "Another restoration is currently in progress. Please wait.",
                }))
                return

            async with IMPORT_MUTATION_LOCK:
                async def progress_cb(message: str, percent: Optional[int] = None) -> None:
                    try:
                        p_data: dict[str, Any] = {
                            "type": "import_configurations_progress",
                            "message": message,
                        }
                        if percent is not None:
                            p_data["percent"] = max(0, min(100, int(percent)))
                        await websocket.send(json.dumps(p_data))
                    except Exception:
                        pass

                try:
                    summary = await restore_configurations_bundle(
                        content,
                        password=password,
                        progress_callback=progress_cb,
                    )
                    await progress_cb("Restarting agent daemon with fresh context...", 94)
                    try:
                        await self.orchestrator.recycle_acp_daemon()
                    except Exception as acp_err:
                        logger.warning("Error recycling ACP daemon post-import: %s", acp_err)
                    await progress_cb("Import completed successfully!", 100)
                    await websocket.send(json.dumps({
                        "type": "import_configurations_result",
                        "success": True,
                        "summary": summary,
                    }))
                    pkgs_failed = len(summary["packages"]["failed"])
                    await self.broadcast({
                        "type": "system_card",
                        "title": "Configurations Restored Locally",
                        "markdown": (
                            f"Restored configuration bundle:\n"
                            f"- **SSH Keys**: {len(summary['ssh_keys']['restored'])} restored, {len(summary['ssh_keys']['preserved'])} preserved\n"
                            f"- **API Keys**: {len(summary['api_keys']['restored'])} merged, {len(summary['api_keys']['preserved'])} preserved\n"
                            f"- **Skills**: {len(summary['skills']['restored'])} restored, {len(summary['skills']['preserved'])} preserved\n"
                            f"- **MCPs**: {len(summary['mcps']['restored'])} added, {len(summary['mcps']['preserved'])} preserved\n"
                            f"- **Packages**: {len(summary['packages']['installed'])} installed, {len(summary['packages']['preserved'])} preserved"
                            + (f" ({pkgs_failed} failed)" if pkgs_failed else "")
                        ),
                        "level": "info" if not pkgs_failed else "warning",
                    })
                    try:
                        await self.broadcast({"type": "mcp_servers_list", "servers": load_masked_mcp_servers()})
                        await self.broadcast({"type": "api_keys_list", "keys": load_api_keys_store()})
                        await self.broadcast({"type": "skills_list", "skills": discover_skills(self.orchestrator.config.workspace)})
                        await self.broadcast({"type": "ssh_keys_list", "keys": await list_ssh_keys()})
                        pkg_info = get_installed_packages()
                        await self.broadcast({
                            "type": "packages_list",
                            "packages": pkg_info.get("packages", []),
                            "apk_available": pkg_info.get("apk_available", True),
                        })
                    except Exception as exc:
                        logger.warning("Error broadcasting post-import UI sync: %s", exc)
                except Exception as exc:
                    logger.exception("Configuration restoration failed: %s", exc)
                    await websocket.send(json.dumps({
                        "type": "import_configurations_result",
                        "success": False,
                        "error": str(exc),
                    }))
            return

        if mtype == "user_prompt":
            raw_cid = str(data.get("conversation_id") or "").strip()
            if raw_cid in self.orchestrator._migrated_cids:
                raw_cid = self.orchestrator._migrated_cids[raw_cid]
            is_new = not raw_cid or raw_cid.startswith("session-") or raw_cid in ("default", "null", "undefined")
            cid = "" if is_new else raw_cid
            raw_prompt = str(data.get("prompt") or "").strip()
            if self.orchestrator.is_authenticating and raw_prompt:
                asyncio.create_task(self.orchestrator.submit_auth_code(raw_prompt))
                return

            attachments = data.get("attachments") or []
            saved_attachments = []

            if attachments and isinstance(attachments, list):
                for att in attachments:
                    if not isinstance(att, dict):
                        continue
                    fname = Path(str(att.get("name") or "file.bin")).name
                    safe_name = re.sub(r"[^\w\-.]", "_", fname)
                    unique_name = f"{uuid.uuid4().hex[:8]}_{safe_name}"
                    file_path = UPLOADS_DIR / unique_name
                    raw_data = str(att.get("data") or "")
                    try:
                        if "," in raw_data:
                            raw_data = raw_data.split(",", 1)[1]
                        file_bytes = base64.b64decode(raw_data)
                        file_path.write_bytes(file_bytes)
                        att_mime = str(
                            att.get("mime_type")
                            or att.get("type")
                            or mimetypes.guess_type(fname)[0]
                            or "application/octet-stream"
                        )
                        saved_attachments.append({
                            "name": fname,
                            "safe_name": safe_name,
                            "path": str(file_path),
                            "url": f"/uploads/{unique_name}",
                            "size": len(file_bytes),
                            "mime_type": att_mime,
                            "type": att_mime,
                        })
                    except Exception as exc:
                        logger.warning("Failed to decode attachment %s: %s", fname, exc)

            prompt = raw_prompt
            if saved_attachments:
                file_lines = [f"- {a['name']} (path: {a['path']})" for a in saved_attachments]
                attachment_header = "The user attached the following local file(s):\n" + "\n".join(file_lines)
                if prompt:
                    prompt = f"{attachment_header}\n\nUser request: {prompt}"
                else:
                    prompt = f"{attachment_header}\n\nPlease inspect the attached file(s) and provide a summary or address any relevant questions."

            if not prompt:
                return

            # If there are pending background task completions for this session,
            # cancel the standalone feedback turn and prepend them directly to the prompt!
            if cid:
                pending_comps = self.orchestrator._pop_pending_task_completions(cid)
                matching_timers = [k for k in self.orchestrator._pending_task_timers if cid_matches(k, cid)]
                for k in matching_timers:
                    self.orchestrator._pending_task_timers.pop(k).cancel()

                if pending_comps:
                    comp_lines = "\n\n".join(
                        f"<SYSTEM_MESSAGE>\n"
                        f"[Background Task Completed]\n"
                        f"Task: {c['summary']} ({c['task_key']})\n"
                        f"Exit Code: {c['exit_code']}\n"
                        f"Duration: {int(c['duration'])}s\n"
                        f"Command Output:\n"
                        f"{c['output_snippet'] if c['output_snippet'] else '(No output)'}\n"
                        f"</SYSTEM_MESSAGE>"
                        for c in pending_comps
                    )
                    prompt = f"{comp_lines}\n\n{prompt}"

            # Update session execution context if sent with prompt
            is_existing_cid = _is_valid_session_cid(cid)
            if is_existing_cid:
                ctx = self.orchestrator.get_or_create_context(cid)
            else:
                ctx = self.orchestrator.draft_context
            if data.get("workspace"):
                target_ws = Path(os.path.expanduser(str(data["workspace"]))).resolve()
                if target_ws.is_dir():
                    target_ws_str = str(target_ws)
                    if is_existing_cid and target_ws_str != ctx.workspace:
                        self.storage.update_conversation_workspace(cid, target_ws_str)
                        if ctx.is_running:
                            ctx.pending_workspace = target_ws_str
                        else:
                            ctx.workspace = target_ws_str
                            ctx.pending_workspace = None
                            if cid in self.orchestrator._acp_sessions:
                                try:
                                    await self.orchestrator.close_acp_session(cid)
                                except Exception:
                                    pass
                    else:
                        ctx.workspace = target_ws_str
                        if not is_existing_cid:
                            self.orchestrator.config.workspace = target_ws_str
            update_globals = (not is_existing_cid) or (self.orchestrator.default_model is None)
            settings_patch: dict[str, Any] = {}
            model_changed = False
            if data.get("model"):
                new_model = str(data["model"])
                model_changed = _normalize_base_model(new_model) != _normalize_base_model(ctx.model)
                ctx.model = new_model
                if update_globals:
                    self.orchestrator.default_model = ctx.model
                    settings_patch["default_model"] = ctx.model
            if data.get("mode"):
                chosen_mode = str(data["mode"])
                if chosen_mode in ("default", "accept-edits", "plan"):
                    ctx.mode = chosen_mode
                    if update_globals:
                        self.orchestrator.default_mode = chosen_mode
                        settings_patch["default_mode"] = chosen_mode
                elif chosen_mode in ("auto", "standard"):
                    ctx.mode = "default"
                    if update_globals:
                        self.orchestrator.default_mode = "default"
                        settings_patch["default_mode"] = "default"
            base_id = _normalize_base_model(ctx.model)
            effort_set_val: Optional[str] = None
            effort_cleared = False
            if "effort" in data:
                raw_ef = data.get("effort")
                if raw_ef is None or str(raw_ef).strip() == "":
                    ctx.effort = None
                    if update_globals:
                        self.orchestrator.default_effort = None
                        settings_patch["default_effort"] = None
                    effort_cleared = True
                elif str(raw_ef).strip().lower() in VALID_EFFORTS:
                    ctx.effort = str(raw_ef).strip().lower()
                    if update_globals:
                        self.orchestrator.default_effort = ctx.effort
                        settings_patch["default_effort"] = ctx.effort
                    effort_set_val = ctx.effort
            elif model_changed:
                ctx.effort = resolve_family_effort(ctx.model, None, self.discovered_models)
                if update_globals:
                    self.orchestrator.default_effort = ctx.effort
                    settings_patch["default_effort"] = ctx.effort
            if settings_patch or effort_cleared or effort_set_val or is_existing_cid:
                def _mut_prompt(cur: dict[str, Any]) -> None:
                    cur.update(settings_patch)
                    if is_existing_cid:
                        _set_session_config_entry(
                            cur,
                            cid,
                            model=ctx.model,
                            mode=ctx.mode,
                            effort=ctx.effort,
                        )
                    if update_globals and base_id and (effort_set_val or effort_cleared):
                        m_eff = dict(cur.get("model_efforts") or {})
                        if effort_set_val:
                            m_eff[base_id] = effort_set_val
                        else:
                            m_eff.pop(base_id, None)
                        cur["model_efforts"] = m_eff
                update_app_settings(_mut_prompt)

            # Check if prompt is a built-in slash command (only if no attachments)
            if not saved_attachments and prompt.startswith("/"):
                parts = prompt.split(maxsplit=1)
                cmd = parts[0].lower()
                arg = parts[1] if len(parts) > 1 else ""
                if await self.execute_slash_command(cmd, arg):
                    return

            asyncio.create_task(
                self.orchestrator.execute_turn(
                    prompt,
                    conversation_id=raw_cid or None,
                    attachments=saved_attachments,
                    model=ctx.model,
                    mode=ctx.mode,
                    effort=ctx.effort,
                    workspace=ctx.workspace,
                )
            )
            return

        if mtype == "abort_generation":
            cid = str(data.get("conversation_id") or self.orchestrator.active_view_cid or "").strip()
            stopped = await self.orchestrator.abort_turn(conversation_id=cid)
            await self._cancel_all_pending_questions(conversation_id=cid, reason="user_aborted")
            await self.broadcast(
                {
                    "type": "session_status",
                    "conversation_id": cid,
                    "state": "idle",
                    "detail": "Interrupted" if stopped else "Ready",
                }
            )
            any_running = any(c.is_running for c in self.orchestrator._sessions.values())
            if not any_running:
                await self.broadcast(
                    {
                        "type": "status",
                        "conversation_id": cid,
                        "state": "idle",
                        "detail": "Interrupted" if stopped else "Ready",
                    }
                )
            return

        if mtype == "stop_background_task":
            raw_task_id = str(data.get("task_id") or "").strip()
            cid = str(data.get("conversation_id") or self.orchestrator.active_view_cid or "").strip()
            m_id = re.search(r"task-\d+", raw_task_id)
            task_key = m_id.group(0) if m_id else raw_task_id
            full_task_id = f"{cid}/{task_key}" if cid else task_key

            logger.info("User requested stop for background task: %s (cid: %s)", task_key, cid)
            self.orchestrator.stop_background_task(cid, task_key)

            t_info = self.orchestrator.active_background_tasks.pop(full_task_id, None)
            t_info_legacy = self.orchestrator.active_background_tasks.pop(task_key, None)
            t_info = t_info or t_info_legacy
            self.orchestrator._seen_completed_tasks.add(full_task_id)

            summary = (t_info.get("summary") if t_info else None) or task_key
            duration = (time.time() - t_info.get("start_time", time.time())) if t_info else 0.0

            await self.broadcast({
                "type": "background_task_completed",
                "conversation_id": cid,
                "task_id": task_key,
                "summary": summary,
                "exit_code": 137,
                "duration": duration,
                "output_snippet": "Task stopped by user.",
            })
            emit_native_notif_event({
                "event": "task_completed",
                "conversation_id": cid,
                "title": f"Task Stopped: {summary}",
                "status": "Stopped by user",
                "preview": f"Task {task_key} stopped by user.",
                "exit_code": 137,
            })
            return

        if mtype == "list_sessions":
            query = str(data.get("query") or "")
            sessions = self.get_all_sessions(search_query=query, limit=100)
            await websocket.send(
                json.dumps({
                    "type": "session_list",
                    "sessions": sessions,
                    "unread_sessions": list(self.orchestrator.unread_sessions),
                })
            )
            return

        if mtype == "switch_session":
            cid = str(data.get("conversation_id") or "").strip()
            if not cid or cid in ("default", "null", "undefined"):
                return
            if cid in self.orchestrator._migrated_cids:
                cid = self.orchestrator._migrated_cids[cid]
            self.orchestrator.active_view_cid = cid
            self.orchestrator.unread_sessions.discard(cid)
            save_app_settings({"last_active_cid": cid})
            meta = self.storage.get_conversation_meta(cid)
            ws = self.default_workspace
            if meta.get("workspaces"):
                ws_candidate = meta["workspaces"][0]
                if Path(ws_candidate).is_dir():
                    ws = ws_candidate
            ctx = self.orchestrator.get_or_create_context(cid, workspace=ws)
            if not get_persisted_session_config(cid):
                save_persisted_session_config(cid, model=ctx.model, mode=ctx.mode, effort=ctx.effort)
            raw_history = self.storage.load_transcript(cid)
            history = self.prepare_session_history_messages(ctx, raw_history)
            branch = get_git_branch(ctx.workspace)

            is_dup_turn = False
            if ctx.active_snapshot and ctx.active_snapshot.raw_markdown and history:
                last_asst = next((m for m in reversed(history) if m.get("role") == "assistant"), None)
                if last_asst and last_asst.get("content", "").strip() == ctx.active_snapshot.raw_markdown.strip():
                    is_dup_turn = True

            await self.broadcast(
                {
                    "type": "session_history",
                    "conversation_id": cid,
                    "title": meta.get("title") or ctx.title or "Conversation",
                    "meta": meta,
                    "workspace": ctx.workspace,
                    "git_branch": branch,
                    "config": {
                        "conversation_id": cid,
                        "model": ctx.model,
                        "mode": ctx.mode,
                        "effort": ctx.effort,
                        "model_efforts": load_app_settings().get("model_efforts", {}),
                        "workspace": ctx.workspace,
                        "git_branch": branch,
                    },
                    "messages": history,
                    "is_running": ctx.is_running,
                    "current_action": ctx.current_action,
                    "force_refresh": bool(data.get("force_refresh")),
                    "context_usage": {
                        "used_tokens": ctx.context_used_tokens,
                        "limit_tokens": ctx.context_limit_tokens,
                        "used_pct": ctx.context_used_pct,
                    },
                    "active_turn": {
                        "turn_id": ctx.active_snapshot.turn_id,
                        "model": ctx.active_snapshot.model,
                        "raw_markdown": ctx.active_snapshot.raw_markdown,
                        "raw_thoughts": ctx.active_snapshot.raw_thoughts,
                        "tool_calls": ctx.active_snapshot.tool_calls,
                        "start_time": ctx.active_snapshot.start_time,
                    } if (ctx.is_running and ctx.active_snapshot and not is_dup_turn) else None,
                    "active_background_tasks": [
                        {
                            "task_id": bg_info.get("task_id") or (bg_id.split("/")[-1] if "/" in bg_id else bg_id),
                            "conversation_id": bg_info.get("conversation_id"),
                            "summary": bg_info.get("summary"),
                            "start_time": bg_info.get("start_time"),
                        }
                        for bg_id, bg_info in self.orchestrator.active_background_tasks.items()
                        if cid_matches(bg_info.get("conversation_id"), cid)
                        and bg_id not in self.orchestrator._seen_completed_tasks
                        and bg_id not in self.orchestrator._stopped_by_user_tasks
                    ],
                    "recent_completed_tasks": [
                        task for task in self.orchestrator.recently_completed_tasks.values()
                        if cid_matches(task.get("conversation_id"), cid)
                        and (time.time() - task.get("completed_at", 0)) < 45.0
                    ],
                }
            )

            # Restore active background task indicators for this session (ARGON-18-03)
            for bg_id, bg_info in list(self.orchestrator.active_background_tasks.items()):
                if (
                    cid_matches(bg_info.get("conversation_id"), cid)
                    and bg_id not in self.orchestrator._seen_completed_tasks
                    and bg_id not in self.orchestrator._stopped_by_user_tasks
                ):
                    task_short_id = bg_info.get("task_id") or (bg_id.split("/")[-1] if "/" in bg_id else bg_id)
                    await self.broadcast({
                        "type": "background_task_started",
                        "conversation_id": cid,
                        "task_id": task_short_id,
                        "summary": bg_info["summary"],
                        "start_time": bg_info["start_time"],
                    })
            await self.broadcast(
                {
                    "type": "config_updated",
                    "conversation_id": cid,
                    "config": {
                        "conversation_id": cid,
                        "model": ctx.model,
                        "mode": ctx.mode,
                        "effort": ctx.effort,
                        "workspace": ctx.workspace,
                        "git_branch": branch,
                    },
                }
            )
            return

        if mtype == "new_session":
            req_model = str(data.get("model") or "").strip() or None
            raw_effort = str(data.get("effort") or "").strip().lower()
            req_effort = raw_effort if raw_effort in VALID_EFFORTS else None
            req_mode = str(data.get("mode") or "").strip() or None
            def_model, def_mode, def_effort = self.orchestrator._global_defaults()
            use_model = req_model or def_model
            use_mode = req_mode or def_mode
            if req_effort is not None:
                use_effort = req_effort
            elif req_model and _normalize_base_model(req_model) != _normalize_base_model(def_model):
                use_effort = resolve_family_effort(use_model, None, self.discovered_models)
            else:
                use_effort = def_effort

            self.default_workspace = get_default_workspace()
            self.orchestrator.default_workspace = self.default_workspace
            self.orchestrator.active_view_cid = None
            save_app_settings({"last_active_cid": None})
            self.orchestrator.draft_context = SessionExecutionContext(
                conversation_id="",
                workspace=self.default_workspace,
                model=use_model,
                mode=use_mode,
                effort=use_effort,
                title="New Conversation",
            )
            branch = get_git_branch(self.default_workspace)
            model_efforts_map = load_app_settings().get("model_efforts", {})
            await self.broadcast(
                {
                    "type": "session_history",
                    "conversation_id": None,
                    "force_switch": True,
                    "title": "New Conversation",
                    "meta": {"workspaces": [self.default_workspace]},
                    "workspace": self.default_workspace,
                    "git_branch": branch,
                    "messages": [],
                    "is_running": False,
                    "config": {
                        "conversation_id": None,
                        "model": use_model,
                        "mode": use_mode,
                        "effort": use_effort,
                        "model_efforts": model_efforts_map,
                        "workspace": self.default_workspace,
                        "git_branch": branch,
                    },
                }
            )
            await self.broadcast(
                {
                    "type": "config_updated",
                    "conversation_id": None,
                    "force_switch": True,
                    "config": {
                        "conversation_id": None,
                        "model": use_model,
                        "mode": use_mode,
                        "effort": use_effort,
                        "model_efforts": model_efforts_map,
                        "workspace": self.default_workspace,
                        "git_branch": branch,
                    },
                }
            )
            await self.broadcast(
                {
                    "type": "session_list",
                    "sessions": self.get_all_sessions(limit=80),
                }
            )
            return

        if mtype == "rename_session":
            cid = str(data.get("conversation_id") or "").strip()
            new_title = str(data.get("title") or "").strip()
            if cid and new_title:
                success = self.storage.rename_conversation(cid, new_title)
                if success:
                    sessions = self.storage.list_conversations(limit=100, active_cids=set(self.orchestrator._sessions.keys()))
                    await self.broadcast({"type": "session_list", "sessions": sessions})
                    if self.orchestrator.config.conversation_id == cid:
                        await self.broadcast({
                            "type": "session_renamed",
                            "conversation_id": cid,
                            "title": new_title,
                        })
                else:
                    await websocket.send(json.dumps({
                        "type": "system_card",
                        "title": "Rename Failed",
                        "markdown": f"Could not rename session `{cid}`.",
                        "level": "error"
                    }))
            return

        if mtype == "delete_session":
            cid = str(data.get("conversation_id") or "").strip()
            if cid:
                try:
                    await self.orchestrator.close_acp_session(cid)
                except Exception:
                    pass
                self.orchestrator._sessions.pop(cid, None)
                is_active = (self.orchestrator.config.conversation_id == cid)
                success = self.storage.delete_conversation(cid)
                if success:
                    if not self.orchestrator.is_running:
                        try:
                            await self.orchestrator.recycle_acp_daemon()
                        except Exception:
                            pass
                    sessions = self.storage.list_conversations(limit=100, active_cids=set(self.orchestrator._sessions.keys()))
                    await self.broadcast({"type": "session_list", "sessions": sessions})
                    if is_active:
                        self.orchestrator.config.conversation_id = None
                        self.orchestrator.config.total_input_tokens = 0
                        self.orchestrator.config.total_output_tokens = 0
                        self.orchestrator.config.total_thinking_tokens = 0
                        self.orchestrator.config.turn_count = 0
                        await self.broadcast({
                            "type": "session_history",
                            "conversation_id": None,
                            "title": "New Conversation",
                            "meta": {"workspaces": [self.orchestrator.config.workspace]},
                            "messages": [],
                        })
                else:
                    await websocket.send(json.dumps({
                        "type": "system_card",
                        "title": "Delete Failed",
                        "markdown": f"Could not delete session `{cid}`.",
                        "level": "error"
                    }))
            return

        if mtype in ("branch_session", "fork_conversation"):
            orig_cid = str(data.get("conversation_id") or self.orchestrator.config.conversation_id or "").strip()
            branch_name = str(data.get("title") or data.get("name") or "").strip() or None
            message_id = str(data.get("message_id") or "").strip() or None
            if orig_cid:
                await self._perform_session_fork(
                    orig_cid,
                    branch_name=branch_name,
                    message_id=message_id,
                    websocket=websocket,
                )
            return

        if mtype == "rewind_session":
            cid = str(data.get("conversation_id") or self.orchestrator.config.conversation_id or "").strip()
            step_index = data.get("step_index")
            if isinstance(step_index, str) and step_index.isdigit():
                step_index = int(step_index)
            prompt_text = str(data.get("prompt_text") or "")
            if cid:
                try:
                    rewound_prompt = self.storage.rewind_conversation(cid, step_index, prompt_text)

                    # Close session in ACP daemon to cleanly evict it from Go in-memory conversation state (ARGON-18-02)
                    # Note: We must NOT kill the entire ACP daemon process because that would abort parallel turns in other sessions!
                    try:
                        await self.orchestrator.close_acp_session(cid)
                    except Exception as e:
                        logger.debug("close_acp_session during rewind for %s: %s", cid, e)

                    # Reset memory state in orchestrator context
                    c_ctx = self.orchestrator._sessions.get(cid)
                    if c_ctx:
                        c_ctx.is_running = False
                        c_ctx.current_turn_id = None
                        c_ctx.active_prompt = ""
                        c_ctx.active_snapshot = None
                        c_ctx.pending_question = None
                        c_ctx.waiting_input = False

                    updated_history = self.storage.load_transcript(cid)
                    sessions = self.storage.list_conversations(limit=100, active_cids=set(self.orchestrator._sessions.keys()))
                    await self.broadcast({"type": "session_list", "sessions": sessions})
                    await self.broadcast(
                        {
                            "type": "session_rewound",
                            "conversation_id": cid,
                            "prompt_text": rewound_prompt,
                            "messages": updated_history,
                        }
                    )
                except Exception as exc:
                    logger.exception("Failed to rewind session %s", cid)
                    await websocket.send(
                        json.dumps(
                            {
                                "type": "system_card",
                                "title": "Rewind Failed",
                                "markdown": f"Could not rewind session: `{exc}`",
                                "level": "error",
                            }
                        )
                    )
            return

        if mtype == "copy_clipboard":
            text = str(data.get("text") or "")
            if text:
                await set_android_clipboard(text)
            return

        if mtype == "permission_response":
            req_id = str(data.get("request_id") or "").strip()
            opt_id = data.get("option_id")
            if req_id:
                self.orchestrator.resolve_permission_request(req_id, str(opt_id) if opt_id else None)
            return

        if mtype == "update_config":
            raw_target_cid = str(data.get("conversation_id") or "").strip()
            if raw_target_cid in self.orchestrator._migrated_cids:
                raw_target_cid = self.orchestrator._migrated_cids[raw_target_cid]
            if _is_valid_session_cid(raw_target_cid):
                target_cid: Optional[str] = raw_target_cid
            elif "conversation_id" in data:
                target_cid = None
            elif _is_valid_session_cid(self.orchestrator.active_view_cid):
                target_cid = str(self.orchestrator.active_view_cid).strip()
            else:
                target_cid = None

            target_ctx = (
                self.orchestrator.get_or_create_context(target_cid)
                if target_cid
                else self.orchestrator.draft_context
            )
            update_globals = (target_cid is None) or (self.orchestrator.default_model is None)

            settings_patch: dict[str, Any] = {}
            model_changed = False
            if data.get("model"):
                m_str = str(data["model"])
                model_changed = _normalize_base_model(m_str) != _normalize_base_model(target_ctx.model)
                target_ctx.model = m_str
                if update_globals:
                    self.orchestrator.default_model = m_str
                    settings_patch["default_model"] = m_str
            if data.get("mode"):
                chosen_mode = str(data["mode"])
                if chosen_mode in ("default", "accept-edits", "plan"):
                    target_ctx.mode = chosen_mode
                    if update_globals:
                        self.orchestrator.default_mode = chosen_mode
                        settings_patch["default_mode"] = chosen_mode
                elif chosen_mode in ("auto", "standard"):
                    target_ctx.mode = "default"
                    if update_globals:
                        self.orchestrator.default_mode = "default"
                        settings_patch["default_mode"] = "default"
            base_id = _normalize_base_model(target_ctx.model)
            effort_set_val: Optional[str] = None
            effort_cleared = False
            if "effort" in data:
                raw_ef = data.get("effort")
                if raw_ef is None or str(raw_ef).strip() == "":
                    target_ctx.effort = None
                    if update_globals:
                        self.orchestrator.default_effort = None
                        settings_patch["default_effort"] = None
                    effort_cleared = True
                elif str(raw_ef).strip().lower() in VALID_EFFORTS:
                    ef_str = str(raw_ef).strip().lower()
                    target_ctx.effort = ef_str
                    if update_globals:
                        self.orchestrator.default_effort = ef_str
                        settings_patch["default_effort"] = ef_str
                    effort_set_val = ef_str
            elif model_changed:
                resolved_ef = resolve_family_effort(target_ctx.model, None, self.discovered_models)
                target_ctx.effort = resolved_ef
                if update_globals:
                    self.orchestrator.default_effort = resolved_ef
                    settings_patch["default_effort"] = resolved_ef
            if data.get("workspace"):
                target = Path(os.path.expanduser(str(data["workspace"]))).resolve()
                if target.is_dir():
                    target_str = str(target)
                    if target_str != target_ctx.workspace:
                        if target_cid:
                            self.storage.update_conversation_workspace(target_cid, target_str)
                            if target_ctx.is_running:
                                target_ctx.pending_workspace = target_str
                            else:
                                target_ctx.workspace = target_str
                                target_ctx.pending_workspace = None
                                if target_cid in self.orchestrator._acp_sessions:
                                    try:
                                        await self.orchestrator.close_acp_session(target_cid)
                                    except Exception:
                                        pass
                        else:
                            target_ctx.workspace = target_str
            if settings_patch or effort_cleared or effort_set_val or target_cid:
                def _mut_cfg(cur: dict[str, Any]) -> None:
                    cur.update(settings_patch)
                    if target_cid:
                        _set_session_config_entry(
                            cur,
                            target_cid,
                            model=target_ctx.model,
                            mode=target_ctx.mode,
                            effort=target_ctx.effort,
                        )
                    if update_globals and base_id and (effort_set_val or effort_cleared):
                        m_eff = dict(cur.get("model_efforts") or {})
                        if effort_set_val:
                            m_eff[base_id] = effort_set_val
                        else:
                            m_eff.pop(base_id, None)
                        cur["model_efforts"] = m_eff
                updated_settings = update_app_settings(_mut_cfg)
            else:
                updated_settings = load_app_settings()
            branch = get_git_branch(target_ctx.workspace)
            await self.broadcast(
                {
                    "type": "config_updated",
                    "conversation_id": target_cid or "",
                    "config": {
                        "conversation_id": target_cid or "",
                        "model": target_ctx.model,
                        "mode": target_ctx.mode,
                        "effort": target_ctx.effort,
                        "model_efforts": updated_settings.get("model_efforts", {}),
                        "workspace": target_ctx.workspace,
                        "git_branch": branch,
                    },
                }
            )
            return

        if mtype == "list_directory":
            req_path = str(data.get("path") or "").strip()
            if not req_path:
                target = Path(self.orchestrator.config.workspace)
            elif req_path.startswith("~"):
                target = Path(os.path.expanduser(req_path)).resolve()
            else:
                target = Path(req_path).resolve()

            if not target.exists() or not target.is_dir():
                target = Path(self.orchestrator.config.workspace)
                if not target.is_dir():
                    target = Path(get_default_workspace())

            subdirs = []
            try:
                for entry in target.iterdir():
                    try:
                        if entry.is_dir() and not entry.name.startswith("."):
                            subdirs.append({
                                "name": entry.name,
                                "path": str(entry),
                                "is_git": (entry / ".git").exists(),
                            })
                    except (PermissionError, OSError):
                        continue
                subdirs.sort(key=lambda x: x["name"].lower())
            except Exception as exc:
                logger.warning("Error reading directory %s: %s", target, exc)

            branch = get_git_branch(str(target))
            parent = str(target.parent) if target.parent != target else None

            shortcuts = [
                {"name": "Documents", "path": "/storage/emulated/0/Documents"},
                {"name": "Downloads", "path": "/storage/emulated/0/Download"},
                {"name": "Shared (/sdcard)", "path": "/storage/emulated/0"},
                {"name": "App Home", "path": str(HOME_DIR)},
                {"name": "App Workspace", "path": str(HOME_DIR / "workspace")},
            ]
            valid_shortcuts = [sc for sc in shortcuts if Path(sc["path"]).exists()]

            await websocket.send(
                json.dumps(
                    {
                        "type": "directory_listing",
                        "current_path": str(target),
                        "parent_path": parent,
                        "is_git": branch is not None,
                        "git_branch": branch,
                        "directories": subdirs,
                        "shortcuts": valid_shortcuts,
                    }
                )
            )
            return

        if mtype == "create_directory":
            parent_path = str(data.get("parent_path") or "").strip()
            folder_name = str(data.get("name") or "").strip()
            if parent_path and folder_name:
                try:
                    new_folder = (Path(parent_path) / folder_name).resolve()
                    new_folder.mkdir(parents=True, exist_ok=True)
                    data["path"] = str(new_folder)
                except Exception as exc:
                    await websocket.send(json.dumps({
                        "type": "system_card",
                        "title": "Folder Creation Error",
                        "markdown": f"Failed to create directory: `{exc}`",
                        "level": "warning"
                    }))
                    return
            target = Path(str(data.get("path") or parent_path)).resolve()
            subdirs = []
            try:
                for entry in target.iterdir():
                    if entry.is_dir() and not entry.name.startswith("."):
                        subdirs.append({
                            "name": entry.name,
                            "path": str(entry),
                            "is_git": (entry / ".git").exists(),
                        })
                subdirs.sort(key=lambda x: x["name"].lower())
            except Exception:
                pass
            branch = get_git_branch(str(target))
            parent = str(target.parent) if target.parent != target else None
            await websocket.send(json.dumps({
                "type": "directory_listing",
                "current_path": str(target),
                "parent_path": parent,
                "is_git": branch is not None,
                "git_branch": branch,
                "directories": subdirs,
            }))
            return

        if mtype == "set_default_workspace":
            req_path = str(data.get("path") or "").strip()
            if req_path:
                target = Path(os.path.expanduser(req_path)).resolve()
                if target.is_dir():
                    target_str = str(target)
                    self.default_workspace = target_str
                    self.orchestrator.default_workspace = target_str
                    self.orchestrator.draft_context.workspace = target_str
                    if not self.orchestrator.active_view_cid:
                        self.orchestrator.config.workspace = target_str
                        branch = get_git_branch(target_str)
                        await self.broadcast({
                            "type": "config_updated",
                            "conversation_id": None,
                            "config": {
                                "conversation_id": None,
                                "model": self.orchestrator.config.model,
                                "mode": self.orchestrator.config.mode,
                                "effort": self.orchestrator.config.effort,
                                "workspace": target_str,
                                "git_branch": branch,
                            },
                        })
                    save_app_settings({"default_workspace": target_str})
                    await self.broadcast({
                        "type": "default_workspace_updated",
                        "default_workspace": target_str,
                    })
                    await self.broadcast({
                        "type": "system_card",
                        "title": "Default Workspace Updated",
                        "markdown": f"Default workspace for new sessions set to: `{target}`",
                        "level": "info",
                    })
            return

        if mtype == "set_workspace":
            req_path = str(data.get("path") or "").strip()
            raw_cid = data.get("conversation_id")
            cid = str(raw_cid).strip() if raw_cid else ""
            if req_path:
                target = Path(os.path.expanduser(req_path)).resolve()
                if target.is_dir():
                    await self.apply_session_workspace(str(target), cid=cid, emit_system_card=True)
            return

        if mtype == "question_response":
            await self.resolve_question_response(data)
            return

        if mtype == "get_pending_questions":
            for qid, qentry in list(self._pending_questions.items()):
                await websocket.send(
                    json.dumps(
                        {
                            "type": "ask_question",
                            "question_id": qid,
                            "created_at": qentry.get("created_at", int(time.time())),
                            "tool_action": qentry.get("tool_action", ""),
                            "tool_summary": qentry.get("tool_summary", ""),
                            "questions": qentry.get("questions", []),
                        }
                    )
                )
            return

        if mtype == "slash_command":
            cmd = str(data.get("command") or "").lower()
            arg = str(data.get("args") or "").strip()
            await self.execute_slash_command(cmd, arg)
            return

        if mtype == "set_clipboard":
            text = str(data.get("text") or "")
            ok = await set_android_clipboard(text)
            await websocket.send(
                json.dumps({"type": "clipboard_ack", "success": ok})
            )
            return

        # Direct Chat Terminal Execution (Module 05, AC-TERM-01..10)
        if mtype == "terminal_command":
            cmd_id = str(data.get("command_id") or f"term-{uuid.uuid4().hex[:8]}")
            command = str(data.get("command") or "").strip()
            raw_cid = data.get("conversation_id") if "conversation_id" in data else self.orchestrator.active_view_cid
            cid = str(raw_cid).strip() if raw_cid else ""
            if cid in self.orchestrator._migrated_cids:
                cid = self.orchestrator._migrated_cids[cid]
            workspace = self.terminal_mgr.resolve_workspace(cid, str(data.get("workspace") or ""))
            asyncio.create_task(
                self.terminal_mgr.run_command(cmd_id, command, cid, workspace, websocket)
            )
            return

        if mtype == "abort_terminal_command":
            cmd_id = str(data.get("command_id") or "").strip()
            if cmd_id:
                self.terminal_mgr.abort_command(cmd_id)
            return

        # In-App Read-Only File Preview & Line Navigation (Module 07, AC-PREV-01..15)
        if mtype == "preview_file":
            req_id = str(data.get("request_id") or f"prev_{int(time.time()*1000)}")
            raw_path = str(data.get("path") or "").strip()
            ws_path = str(data.get("workspace_path") or getattr(self.orchestrator, "default_workspace", None) or self.default_workspace or "").strip()
            line_start = data.get("line_start")
            line_end = data.get("line_end")
            has_line_anchor = line_start is not None

            is_valid, real_path, err = self.orchestrator._resolve_and_validate_preview_path(
                raw_path, client_workspace=ws_path
            )
            if not is_valid:
                await websocket.send(
                    json.dumps(
                        {
                            "type": "preview_file_result",
                            "request_id": req_id,
                            "success": False,
                            "path": raw_path,
                            "error": err,
                        }
                    )
                )
                return

            res = await asyncio.to_thread(
                self.orchestrator._read_preview_file_sync,
                real_path,
                has_line_anchor=has_line_anchor,
            )
            res["type"] = "preview_file_result"
            res["request_id"] = req_id
            res["path"] = real_path
            res["filename"] = os.path.basename(real_path)
            res["line_start"] = line_start
            res["line_end"] = line_end

            # Guess language from extension for syntax highlighting
            ext = os.path.splitext(real_path)[1].lower()
            lang_map = {
                ".py": "python", ".js": "javascript", ".ts": "typescript",
                ".jsx": "javascript", ".tsx": "typescript", ".kt": "kotlin",
                ".java": "java", ".c": "c", ".cpp": "cpp", ".h": "c",
                ".hpp": "cpp", ".rs": "rust", ".go": "go", ".sh": "bash",
                ".bash": "bash", ".zsh": "bash", ".json": "json",
                ".yaml": "yaml", ".yml": "yaml", ".toml": "toml",
                ".xml": "xml", ".html": "html", ".css": "css",
                ".scss": "scss", ".md": "markdown", ".sql": "sql",
                ".gradle": "gradle", ".properties": "properties",
            }
            if not res.get("language"):
                res["language"] = lang_map.get(ext, ext.lstrip("."))

            await websocket.send(json.dumps(res))
            return


    async def execute_slash_command(self, cmd: str, arg: str) -> bool:
        cfg = self.orchestrator.config

        if cmd == "/clear":
            cfg.conversation_id = None
            cfg.total_input_tokens = 0
            cfg.total_output_tokens = 0
            cfg.total_thinking_tokens = 0
            cfg.turn_count = 0
            cfg.workspace = self.default_workspace
            branch = get_git_branch(self.default_workspace)
            await self.broadcast(
                {
                    "type": "session_history",
                    "conversation_id": None,
                    "title": "New Conversation",
                    "meta": {"workspaces": [self.default_workspace]},
                    "workspace": self.default_workspace,
                    "git_branch": branch,
                    "messages": [],
                }
            )
            await self.broadcast(
                {
                    "type": "config_updated",
                    "config": {
                        "conversation_id": None,
                        "model": cfg.model,
                        "mode": cfg.mode,
                        "effort": cfg.effort,
                        "workspace": self.default_workspace,
                        "git_branch": branch,
                    },
                }
            )
            return True

        if cmd == "/branch":
            orig_cid = cfg.conversation_id
            if not orig_cid:
                await self.broadcast(
                    {
                        "type": "system_card",
                        "title": "Branch Error",
                        "markdown": "Cannot branch: no active conversation selected.",
                        "level": "warning",
                    }
                )
                return True

            branch_name = arg.strip() if arg.strip() else None
            await self._perform_session_fork(orig_cid, branch_name=branch_name)
            return True

        if cmd in ("/models", "/model"):
            if not self.discovered_models:
                self.discovered_models = await self.discover_models()
                self.orchestrator.discovered_models = self.discovered_models
            if arg:
                target_cid = (
                    str(self.orchestrator.active_view_cid).strip()
                    if _is_valid_session_cid(self.orchestrator.active_view_cid)
                    else None
                )
                target_ctx = (
                    self.orchestrator.get_or_create_context(target_cid)
                    if target_cid
                    else self.orchestrator.draft_context
                )
                update_globals = (target_cid is None) or (self.orchestrator.default_model is None)
                clean_arg = arg.strip()
                explicit_ef: Optional[str] = None
                for ef in VALID_EFFORTS:
                    if clean_arg.lower().endswith(f"-{ef}"):
                        explicit_ef = ef
                        clean_arg = clean_arg[: -len(f"-{ef}")]
                        break
                resolved_ef = resolve_family_effort(clean_arg, explicit_ef, self.discovered_models)
                target_ctx.model = clean_arg
                target_ctx.effort = resolved_ef
                if update_globals:
                    self.orchestrator.default_model = clean_arg
                    self.orchestrator.default_effort = resolved_ef

                def _mut_model(cur: dict[str, Any]) -> None:
                    if update_globals:
                        cur["default_model"] = clean_arg
                        cur["default_effort"] = resolved_ef
                    if target_cid:
                        _set_session_config_entry(
                            cur,
                            target_cid,
                            model=target_ctx.model,
                            mode=target_ctx.mode,
                            effort=target_ctx.effort,
                        )
                    if update_globals and explicit_ef and resolved_ef == explicit_ef and clean_arg:
                        m_eff = dict(cur.get("model_efforts") or {})
                        m_eff[clean_arg] = explicit_ef
                        cur["model_efforts"] = m_eff
                updated_settings = update_app_settings(_mut_model)
                await self.broadcast(
                    {
                        "type": "config_updated",
                        "conversation_id": target_cid or "",
                        "config": {
                            "conversation_id": target_cid or "",
                            "model": target_ctx.model,
                            "mode": target_ctx.mode,
                            "effort": target_ctx.effort,
                            "model_efforts": updated_settings.get("model_efforts", {}),
                            "workspace": target_ctx.workspace,
                        },
                    }
                )
                await self.broadcast(
                    {
                        "type": "system_card",
                        "title": "Model Switched",
                        "markdown": f"Active model set to **`{target_ctx.model}`** (Effort: `{target_ctx.effort or 'default'}`).",
                        "level": "info",
                    }
                )
            else:
                if self.discovered_models:
                    rows = "\n".join(
                        f"| `{m['id']}` | {m['label']} | {m['provider']} | {', '.join(m.get('supported_efforts', [])) or 'None'} |"
                        for m in self.discovered_models
                    )
                    md = (
                        f"**Current Model:** `{cfg.model or 'default'}` (Effort: `{cfg.effort or 'default'}`)\n\n"
                        "| Model ID | Description | Provider | Supported Efforts |\n"
                        "| :--- | :--- | :--- | :--- |\n"
                        f"{rows}\n\n"
                        "*Tip: Tap the Model pill above the keyboard or run `/model <id>` to switch.*"
                    )
                else:
                    md = (
                        f"**Current Model:** `{cfg.model or 'default'}`\n\n"
                        "*No models discovered. Sign in with Google (`/login`) to query available models from Antigravity.*"
                    )
                await self.broadcast(
                    {"type": "system_card", "title": "Available Models", "markdown": md, "level": "info"}
                )
            return True

        if cmd == "/mode":
            mode_arg = arg.strip().lower()
            target_cid = (
                str(self.orchestrator.active_view_cid).strip()
                if _is_valid_session_cid(self.orchestrator.active_view_cid)
                else None
            )
            target_ctx = (
                self.orchestrator.get_or_create_context(target_cid)
                if target_cid
                else self.orchestrator.draft_context
            )
            update_globals = (target_cid is None) or (self.orchestrator.default_model is None)
            if mode_arg in ("default", "accept-edits", "plan"):
                target_ctx.mode = mode_arg
                if update_globals:
                    self.orchestrator.default_mode = mode_arg
            elif mode_arg in ("auto", "standard"):
                target_ctx.mode = "default"
                if update_globals:
                    self.orchestrator.default_mode = "default"
            if mode_arg in ("default", "accept-edits", "plan", "auto", "standard"):
                def _mut_mode(cur: dict[str, Any]) -> None:
                    if update_globals:
                        cur["default_mode"] = target_ctx.mode
                    if target_cid:
                        _set_session_config_entry(
                            cur,
                            target_cid,
                            model=target_ctx.model,
                            mode=target_ctx.mode,
                            effort=target_ctx.effort,
                        )
                update_app_settings(_mut_mode)
                await self.broadcast(
                    {
                        "type": "config_updated",
                        "conversation_id": target_cid or "",
                        "config": {
                            "conversation_id": target_cid or "",
                            "model": target_ctx.model,
                            "mode": target_ctx.mode,
                            "effort": target_ctx.effort,
                            "workspace": target_ctx.workspace,
                        },
                    }
                )
            md = (
                f"**Active Execution Mode:** `{target_ctx.mode}`\n\n"
                "- `default`: Standard execution with automatic tool permissions\n"
                "- `accept-edits`: Automatically apply file edits in workspace\n"
                "- `plan`: Architectural planning & read-only analysis mode"
            )
            await self.broadcast(
                {"type": "system_card", "title": "Execution Mode", "markdown": md, "level": "info"}
            )
            return True

        if cmd == "/effort":
            arg_l = (arg or "").strip().lower()
            target_cid = (
                str(self.orchestrator.active_view_cid).strip()
                if _is_valid_session_cid(self.orchestrator.active_view_cid)
                else None
            )
            target_ctx = (
                self.orchestrator.get_or_create_context(target_cid)
                if target_cid
                else self.orchestrator.draft_context
            )
            update_globals = (target_cid is None) or (self.orchestrator.default_model is None)
            base_id = _normalize_base_model(target_ctx.model)
            updated_effort = False
            effort_set_val: Optional[str] = None
            effort_cleared = False
            if arg_l in VALID_EFFORTS:
                target_ctx.effort = arg_l
                target_ctx.model = base_id
                if update_globals:
                    self.orchestrator.default_effort = arg_l
                    self.orchestrator.default_model = base_id
                effort_set_val = arg_l
                updated_effort = True
            elif arg_l in ("default", "reset", "auto"):
                target_ctx.effort = None
                if update_globals:
                    self.orchestrator.default_effort = None
                effort_cleared = True
                updated_effort = True
            if updated_effort:
                def _mut_effort(cur: dict[str, Any]) -> None:
                    if update_globals:
                        cur["default_effort"] = effort_set_val
                        if effort_set_val:
                            cur["default_model"] = base_id
                    if target_cid:
                        _set_session_config_entry(
                            cur,
                            target_cid,
                            model=target_ctx.model,
                            mode=target_ctx.mode,
                            effort=target_ctx.effort,
                        )
                    if update_globals and base_id and (effort_set_val or effort_cleared):
                        m_eff = dict(cur.get("model_efforts") or {})
                        if effort_set_val:
                            m_eff[base_id] = effort_set_val
                        else:
                            m_eff.pop(base_id, None)
                        cur["model_efforts"] = m_eff
                updated_settings = update_app_settings(_mut_effort)
                await self.broadcast(
                    {
                        "type": "config_updated",
                        "conversation_id": target_cid or "",
                        "config": {
                            "conversation_id": target_cid or "",
                            "model": target_ctx.model,
                            "mode": target_ctx.mode,
                            "effort": target_ctx.effort,
                            "model_efforts": updated_settings.get("model_efforts", {}),
                            "workspace": target_ctx.workspace,
                        },
                    }
                )
            model_meta = next((m for m in self.discovered_models if m.get("id") == base_id), None)
            avail = (model_meta.get("supported_efforts") if model_meta else None) or VALID_EFFORTS
            avail_str = " | ".join(f"`{e}`" for e in avail)
            active_str = target_ctx.effort or "default"
            await self.broadcast(
                {
                    "type": "system_card",
                    "title": "Reasoning Effort",
                    "markdown": f"**Active Reasoning Effort:** `{active_str}` ({avail_str})\n\n*(Use `/effort default` to follow model family default.)*",
                    "level": "info",
                }
            )
            return True

        if cmd in ("/login", "/auth"):
            asyncio.create_task(self.orchestrator.trigger_in_app_login(turn_id=None, standalone=True))
            return True

        if cmd in ("/usage", "/quota", "/cost"):
            await self.broadcast({
                "type": "status",
                "state": "running",
                "detail": "Querying subscription quotas & context...",
            })
            try:
                # 1. Fast native ACP `/usage` when running in an idle active session (zero subprocess spawn)
                if cmd == "/usage" and _is_valid_session_cid(cfg.conversation_id) and not cfg.turn_lock.locked() and not cfg.is_running:
                    acp_md = await self.orchestrator.execute_acp_slash_usage(cfg)
                    if acp_md:
                        await self.broadcast({
                            "type": "system_card",
                            "title": "Subscription Quotas & Context",
                            "markdown": acp_md,
                            "level": "info",
                        })
                        return True

                # 2. Context Window breakdown (prefer live ACP usage_update over cold transcript scan)
                cid = cfg.conversation_id
                latest_input = 0
                latest_cached = 0
                if cfg.context_limit_tokens > 0:
                    limit = cfg.context_limit_tokens
                    active_context = cfg.context_used_tokens
                else:
                    if cid:
                        transcript_path = (
                            BRAIN_DIR
                            / cid
                            / ".system_generated"
                            / "logs"
                            / "transcript.jsonl"
                        )
                        if transcript_path.exists():
                            try:
                                with transcript_path.open("r", encoding="utf-8", errors="replace") as f:
                                    for raw_line in f:
                                        line = raw_line.strip()
                                        if not line:
                                            continue
                                        try:
                                            ev = json.loads(line)
                                        except json.JSONDecodeError:
                                            continue
                                        if ev.get("type") in ("PLANNER_RESPONSE", "ASSISTANT", "MODEL"):
                                            if "input_tokens" in ev:
                                                latest_input = ev["input_tokens"]
                                            if "cache_read_tokens" in ev:
                                                latest_cached = ev["cache_read_tokens"]
                                            elif isinstance(ev.get("usage"), dict):
                                                latest_input = ev["usage"].get("input_tokens", latest_input)
                                                latest_cached = ev["usage"].get("cache_read_tokens", latest_cached)
                            except Exception as exc:
                                logger.warning("Error reading transcript for /usage: %s", exc)

                    clean_model = re.sub(r"-(low|medium|high|xhigh|max)$", "", cfg.model, flags=re.IGNORECASE)
                    if "gemini" in clean_model or "argon" in clean_model:
                        limit = 1_000_000
                    elif "claude" in clean_model:
                        limit = 200_000
                    elif "gpt" in clean_model or "oss" in clean_model:
                        limit = 128_000
                    else:
                        limit = 1_000_000
                    active_context = latest_input + latest_cached
                    if active_context == 0 and cfg.total_input_tokens > 0:
                        active_context = cfg.total_input_tokens

                pct = min(100.0, (active_context / limit) * 100) if limit > 0 else 0.0
                pct_remaining = max(0.0, 100.0 - pct)
                remaining_tokens = max(0, limit - active_context)
                filled = int(round(pct / 5))
                bar = "█" * filled + "░" * (20 - filled)

                # 3. Structured Subscription Quotas from `agy usage --json`
                quotas = await self.get_subscription_quotas()

                lines = [
                    "### Context Window Utilization",
                    "",
                    f"`[{bar}]` **`{pct:.1f}%`** used (`{active_context:,}` / `{limit:,}` tokens) — **`{pct_remaining:.1f}%`** free",
                    "",
                    f"- **Active Model:** `{cfg.model or 'default'}`",
                    f"- **Window Limit:** `{limit:,}` tokens",
                    f"- **Active Context:** `{active_context:,}` tokens (`{pct:.1f}%`)",
                    f"- **Remaining Space:** `{remaining_tokens:,}` tokens (`{pct_remaining:.1f}%`)",
                    "",
                    "---",
                    "",
                    "### Subscription Quotas",
                    "",
                ]

                if quotas:
                    for q in quotas:
                        g_name = q.get("group_name") or q.get("family") or "Quota"
                        q_name = q.get("name") or q.get("period") or q.get("window") or "Limit"
                        rem_str = f"{q['remaining_pct']}%" if "remaining_pct" in q else str(q.get("remaining") or "—")
                        reset_label = _format_quota_reset(str(q.get("reset_time") or q.get("resets") or ""))
                        lines.append(f"- **{g_name}** · {q_name}: **`{rem_str}`** remaining — {reset_label}")
                else:
                    lines.append("*Quota telemetry unavailable. Sign in with Google (`/login`) to view account quotas.*")

                lines.extend([
                    "",
                    "---",
                    "",
                    "### Current Session Activity",
                    "",
                    f"- **Completed Turns:** `{cfg.turn_count}`",
                    f"- **Cumulative Input Tokens:** `{cfg.total_input_tokens:,}`",
                    f"- **Cumulative Output Tokens:** `{cfg.total_output_tokens:,}`",
                    f"- **Cumulative Thinking Tokens:** `{cfg.total_thinking_tokens:,}`",
                ])

                md = "\n".join(lines)
                await self.broadcast(
                    {"type": "system_card", "title": "Subscription Quotas & Context", "markdown": md, "level": "info"}
                )
            finally:
                await self.broadcast({"type": "status", "state": "idle", "detail": "Ready"})
            return True

        if cmd == "/context":
            await self.broadcast({
                "type": "status",
                "state": "running",
                "detail": "Calculating context window usage...",
            })
            try:
                cid = cfg.conversation_id
                latest_input = 0
                latest_cached = 0
                msg_count = 0
                turn_count = 0

                if cfg.context_limit_tokens > 0:
                    limit = cfg.context_limit_tokens
                    active_context = cfg.context_used_tokens
                else:
                    if cid:
                        transcript_path = (
                            BRAIN_DIR
                            / cid
                            / ".system_generated"
                            / "logs"
                            / "transcript.jsonl"
                        )
                        if transcript_path.exists():
                            try:
                                with transcript_path.open("r", encoding="utf-8", errors="replace") as f:
                                    for raw_line in f:
                                        line = raw_line.strip()
                                        if not line:
                                            continue
                                        try:
                                            ev = json.loads(line)
                                        except json.JSONDecodeError:
                                            continue
                                        msg_count += 1
                                        if ev.get("type") in ("PLANNER_RESPONSE", "ASSISTANT", "MODEL"):
                                            turn_count += 1
                                            if "input_tokens" in ev:
                                                latest_input = ev["input_tokens"]
                                            if "cache_read_tokens" in ev:
                                                latest_cached = ev["cache_read_tokens"]
                                            elif isinstance(ev.get("usage"), dict):
                                                latest_input = ev["usage"].get("input_tokens", latest_input)
                                                latest_cached = ev["usage"].get("cache_read_tokens", latest_cached)
                            except Exception as exc:
                                logger.warning("Error reading transcript for /context: %s", exc)

                    clean_model = re.sub(r"-(low|medium|high|xhigh|max)$", "", cfg.model, flags=re.IGNORECASE)
                    if "gemini" in clean_model or "argon" in clean_model:
                        limit = 1_000_000
                    elif "claude" in clean_model:
                        limit = 200_000
                    elif "gpt" in clean_model or "oss" in clean_model:
                        limit = 128_000
                    else:
                        limit = 1_000_000
                    active_context = latest_input + latest_cached
                    if active_context == 0 and cfg.total_input_tokens > 0:
                        active_context = cfg.total_input_tokens

                pct = min(100.0, (active_context / limit) * 100) if limit > 0 else 0.0
                remaining = max(0, limit - active_context)

                filled = int(round(pct / 5))
                bar = "█" * filled + "░" * (20 - filled)

                source_label = "Live ACP Telemetry" if cfg.context_limit_tokens > 0 else "Transcript Fallback"
                md = (
                    f"### Context Window & Token Breakdown\n\n"
                    f"`[{bar}]` **`{pct:.2f}%`** (`{active_context:,}` / `{limit:,}`)\n\n"
                    f"- **Source:** {source_label}\n"
                    f"- **Active Model:** `{cfg.model or 'default'}`\n"
                    f"- **Window Limit:** **`{limit:,}`** tokens\n"
                    f"- **Active Context:** **`{active_context:,}`** tokens (`{pct:.2f}%` used)\n"
                    f"- **Remaining:** `{remaining:,}` tokens (`{(100 - pct):.2f}%` free)\n"
                    f"- **Total Output:** `{cfg.total_output_tokens:,}` tokens\n"
                    f"- **Total Thinking:** `{cfg.total_thinking_tokens:,}` tokens\n"
                    f"- **Turns Recorded:** `{turn_count or cfg.turn_count}`\n"
                    f"- **Active Workspace:** `{cfg.workspace}`\n\n"
                    f"> *Tip: If context approaches 80%, run `/compact` to generate a structured summary or `/branch` to start an independent branch.*"
                )
                await self.broadcast(
                    {"type": "system_card", "title": "Context Window Breakdown", "markdown": md, "level": "info"}
                )
            finally:
                await self.broadcast({"type": "status", "state": "idle", "detail": "Ready"})
            return True

        if cmd == "/compact":
            prompt = (
                "Please generate a comprehensive, structured summary checkpoint of our conversation so far, "
                "covering key decisions, modified files, technical architecture, and current next steps. "
                "This checkpoint will serve as our compacted context baseline."
            )
            asyncio.create_task(self.orchestrator.execute_turn(prompt))
            return True

        if cmd == "/status":
            await self.broadcast({
                "type": "status",
                "state": "running",
                "detail": "Inspecting device hardware & diagnostics...",
            })
            try:
                hw = get_android_hardware_telemetry()
                sessions = self.storage.list_conversations(limit=5, active_cids=set(self.orchestrator._sessions.keys()))
                md = (
                    f"| Parameter | Value |\n"
                    f"| :--- | :--- |\n"
                    f"| **Hardware** | {hw['device']} |\n"
                    f"| **CPU / Arch** | {hw['arch']} (Load: `{hw['loadavg']}`) |\n"
                    f"| **System Memory** | `{hw['mem_avail']}` available / `{hw['mem_total']}` total |\n"
                    f"| **Runtime** | Python `{hw['python']}` + `websockets {websockets.__version__}` |\n"
                    f"| **CLI Binary** | `{AGY_BIN}` (`{'Present' if AGY_BIN.exists() else 'Missing'}`) |\n"
                    f"| **Active Session** | `{cfg.conversation_id or 'New (Unassigned)'}` |\n"
                    f"| **Model / Mode / Effort** | `{cfg.model or 'default'}` · `{cfg.mode}` · `{cfg.effort or 'default'}` |\n"
                    f"| **Workspace** | `{cfg.workspace}` |\n"
                    f"| **App Version** | `v{APP_VERSION}` |\n"
                    f"| **AGY CLI Version** | `v{get_agy_version()}` |\n"
                    f"| **Indexed Sessions** | `{len(sessions)}+` in `conversation_summaries.db` |"
                )
                await self.broadcast(
                    {"type": "system_card", "title": "System & Runtime Diagnostics", "markdown": md, "level": "info"}
                )
            finally:
                await self.broadcast({"type": "status", "state": "idle", "detail": "Ready"})
            return True

        if cmd == "/version":
            await self.broadcast({
                "type": "status",
                "state": "running",
                "detail": "Checking runtime versions...",
            })
            try:
                md = (
                    f"| Component | Version |\n"
                    f"| :--- | :--- |\n"
                    f"| **Antigravity Studio App** | `v{APP_VERSION}` |\n"
                    f"| **Antigravity CLI Runtime** | `v{get_agy_version()}` |\n"
                    f"| **Python Backend** | Python `{sys.version.split()[0]}` |\n"
                )
                await self.broadcast(
                    {"type": "system_card", "title": "Version Information", "markdown": md, "level": "info"}
                )
            finally:
                await self.broadcast({"type": "status", "state": "idle", "detail": "Ready"})
            return True

        if cmd == "/help":
            md = (
                "| Slash Command | Action |\n"
                "| :--- | :--- |\n"
                "| `/quota` | View subscription quotas remaining & context window utilization |\n"
                "| `/login` / `/auth` | Sign in with Google to authenticate CLI & refresh models |\n"
                "| `/context` | Display context window breakdown, capacity limit, and token utilization |\n"
                "| `/compact` | Generate a structured context checkpoint to compact conversation history |\n"
                "| `/branch [name]` | Fork current conversation into a new branch and switch to it |\n"
                "| `/models [id]` | Inspect or switch the active model (`gemini-4-neon-high`, `claude-sonnet-5-5`, etc.) |\n"
                "| `/mode [mode]` | Switch execution mode (`default`, `accept-edits`, `plan`) |\n"
                "| `/status` | Display device hardware & Antigravity CLI status |\n"
                "| `/clear` | Start a fresh conversation session |\n"
                "| `/exit` | Interrupt any running `agy` worker subprocess |"
            )
            await self.broadcast(
                {"type": "system_card", "title": "Antigravity Mobile Command Reference", "markdown": md, "level": "info"}
            )
            return True

        if cmd == "/exit":
            await self.orchestrator.abort_current_turn()
            await self.broadcast(
                {
                    "type": "system_card",
                    "title": "Worker Reset",
                    "markdown": "Active `agy` subprocess terminated cleanly. Ready for new commands.",
                    "level": "info",
                }
            )
            return True

        return False


async def main() -> None:
    # Memory protection: prevent same-UID processes from reading /proc/<pid>/mem (ARCH-V19-04, AC-Rev-19.6)
    try:
        import ctypes
        libc = ctypes.CDLL(None)
        PR_SET_DUMPABLE = 4
        libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)
    except Exception as exc:
        logger.debug("Failed setting PR_SET_DUMPABLE: %s", exc)

    sync_gemini_md_prompt()
    migrate_legacy_api_keys_store()
    migrate_mcp_storage()
    hydrate_google_oauth_from_keystore()
    sync_and_sanitize_mcp_vault_and_config()
    app = AgyWebServer()
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await app.start_ipc_server()
    app.orchestrator.ensure_bg_task_watcher()
    app.ensure_storage_cleanup_loop()
    try:
        async with serve(
            app.ws_handler,
            HOST,
            PORT,
            process_request=app.handle_http_request,
            open_timeout=None,
            max_size=16 * 1024 * 1024,
            ping_interval=20,
            ping_timeout=20,
        ):
            logger.info("Antigravity Mobile UI listening on http://%s:%d/?auth=%s", HOST, PORT, AUTH_TOKEN)
            await stop_event.wait()
            logger.info("Shutting down Antigravity Mobile UI server...")
            await app.orchestrator.abort_current_turn()
    finally:
        try:
            if PID_FILE.exists():
                PID_FILE.unlink()
        except Exception:
            pass
        try:
            if app.orchestrator.acp_proc:
                app.orchestrator.acp_proc.terminate()
                try:
                    await asyncio.wait_for(app.orchestrator.acp_proc.wait(), timeout=2.0)
                except Exception:
                    app.orchestrator.acp_proc.kill()
        except Exception:
            pass
        sync_google_oauth_to_keystore(force=True)
        try:
            if hasattr(app, "proxy_client"):
                await app.proxy_client.aclose()
        except Exception:
            pass
        try:
            if getattr(app, "_cleanup_task", None) and not app._cleanup_task.done():
                app._cleanup_task.cancel()
        except Exception:
            pass
        await app.stop_ipc_server()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
