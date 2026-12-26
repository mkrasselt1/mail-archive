"""Zugriffsschutz fuer das Web-UI: Login mit Benutzername + Passwort.

Zugangsdaten liegen in der settings-Tabelle (wie die uebrigen Einstellungen):
  auth_username       - Benutzername (Klartext)
  auth_password_hash  - pbkdf2_sha256$<iterationen>$<salt_hex>$<hash_hex>
  session_secret      - zufaelliges Geheimnis zum Signieren der Cookies,
                        nur als Rueckfallebene falls CONFIG_SECRET fehlt

Ist kein Benutzername oder kein Hash gesetzt, ist der Zugriffsschutz AUS
(offenes UI). So sperrt ein frisches Deployment niemanden aus, bis Zugangsdaten
gesetzt werden. Das Session-Cookie wird mit HMAC-SHA256 signiert; der Schluessel
wird aus CONFIG_SECRET abgeleitet, damit Logins ueber Neustarts/Deploys hinweg
gueltig bleiben.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time

from . import db

COOKIE = "ma_session"
MAX_AGE = 14 * 24 * 3600  # 14 Tage
_ITERATIONS = 240_000


# --------------------------------------------------------------------------
# Passwort-Hashing (nur stdlib, keine zusaetzliche Abhaengigkeit)
# --------------------------------------------------------------------------

def hash_password(password: str, *, iterations: int = _ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        algo, iter_s, salt_hex, hash_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iter_s)
        )
        return hmac.compare_digest(dk.hex(), hash_hex)
    except (ValueError, TypeError):
        return False


# --------------------------------------------------------------------------
# Zugangsdaten in der DB
# --------------------------------------------------------------------------

def credentials_set(conn) -> bool:
    return bool(
        db.get_setting(conn, "auth_username")
        and db.get_setting(conn, "auth_password_hash")
    )


def get_username(conn) -> str | None:
    name = db.get_setting(conn, "auth_username")
    return name or None


def set_credentials(conn, username: str, password: str) -> None:
    db.set_setting(conn, "auth_username", username.strip())
    db.set_setting(conn, "auth_password_hash", hash_password(password))


def set_username(conn, username: str) -> None:
    db.set_setting(conn, "auth_username", username.strip())


def clear_credentials(conn) -> None:
    db.set_setting(conn, "auth_username", "")
    db.set_setting(conn, "auth_password_hash", "")


def check_login(conn, username: str, password: str) -> bool:
    """Prueft Benutzer + Passwort. Beide Teile werden immer ausgewertet,
    damit die Laufzeit nicht verraet, welcher Teil falsch war."""
    want_user = db.get_setting(conn, "auth_username") or ""
    want_hash = db.get_setting(conn, "auth_password_hash")
    user_ok = hmac.compare_digest((username or "").strip(), want_user)
    pass_ok = verify_password(password or "", want_hash)
    return user_ok and pass_ok


# --------------------------------------------------------------------------
# Signiertes Session-Cookie (HMAC-SHA256)
# --------------------------------------------------------------------------

def session_secret(conn) -> bytes:
    sec = os.environ.get("CONFIG_SECRET")
    if not sec:
        sec = db.get_setting(conn, "session_secret")
        if not sec:
            sec = secrets.token_hex(32)
            db.set_setting(conn, "session_secret", sec)
    return hashlib.sha256(("ma-session:" + sec).encode("utf-8")).digest()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(txt: str) -> bytes:
    return base64.urlsafe_b64decode(txt + "=" * (-len(txt) % 4))


def make_cookie(secret: bytes, username: str, *, max_age: int = MAX_AGE) -> str:
    payload = {"u": username, "exp": int(time.time()) + max_age}
    body = _b64e(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = _b64e(hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{sig}"


def read_cookie(secret: bytes, token: str | None) -> str | None:
    if not token or "." not in token:
        return None
    body, _, sig = token.partition(".")
    expected = _b64e(hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        payload = json.loads(_b64d(body))
    except Exception:  # noqa: BLE001
        return None
    if int(payload.get("exp", 0)) < int(time.time()):
        return None
    return payload.get("u") or None
