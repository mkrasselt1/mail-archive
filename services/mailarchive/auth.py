"""Zugriffsschutz & Mandanten fuer das Web-UI: Login mit Benutzername + Passwort.

Benutzer liegen in der users-Tabelle (Rolle admin/user), ihre Kontenzuordnung in
user_accounts. Passwort-Hashes im Format
  pbkdf2_sha256$<iterationen>$<salt_hex>$<hash_hex>.
Das Session-Cookie wird mit HMAC-SHA256 signiert; der Schluessel kommt aus
CONFIG_SECRET (Rueckfallebene: settings.session_secret), damit Logins ueber
Neustarts/Deploys hinweg gueltig bleiben.

Gibt es noch keinen Benutzer, ist der Zugriffsschutz AUS (offenes UI) – so sperrt
ein frisches Deployment niemanden aus. bootstrap() legt beim Start den ersten
Admin an: bevorzugt aus ADMIN_USER/ADMIN_PASSWORD (ENV), sonst wird ein evtl.
vorhandener alter Einzel-Login (settings) uebernommen.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time

from . import db

log = logging.getLogger("mailarchive.auth")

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
# Benutzer / Anmeldung (Mandantenfaehigkeit)
# --------------------------------------------------------------------------

_dummy = None


def _dummy_hash() -> str:
    """Fester Hash, gegen den bei unbekanntem Benutzer geprueft wird, damit die
    Antwortzeit nicht verraet, ob der Benutzername existiert."""
    global _dummy
    if _dummy is None:
        _dummy = hash_password("x")
    return _dummy


def protection_on(conn) -> bool:
    """Zugriffsschutz aktiv, sobald mindestens ein Benutzer existiert."""
    return db.count_users(conn) > 0


def check_login(conn, username: str, password: str) -> dict | None:
    """Prueft Benutzer + Passwort und liefert den Benutzer-Datensatz oder None.
    Das Passwort wird auch bei unbekanntem Benutzer verifiziert (gegen einen
    Dummy-Hash), damit die Laufzeit den Benutzernamen nicht verraet."""
    user = db.get_user(conn, (username or "").strip())
    stored = user["password_hash"] if user else _dummy_hash()
    ok = verify_password(password or "", stored)
    return user if (user and ok) else None


def allowed_accounts(conn, user: dict | None) -> list[str] | None:
    """Erlaubte Kontonamen fuer einen Benutzer. None = alle (Admin oder – wenn
    kein Benutzer angemeldet, weil Schutz aus – uneingeschraenkt)."""
    if user is None or user.get("role") == "admin":
        return None
    return db.user_account_names(conn, user["id"])


def is_admin(user: dict | None) -> bool:
    return bool(user and user.get("role") == "admin")


def bootstrap(conn) -> None:
    """Legt beim Start den ersten Admin an, falls noch kein Benutzer existiert:
    bevorzugt aus ADMIN_USER/ADMIN_PASSWORD (ENV), sonst wird ein evtl. noch
    vorhandener alter Einzel-Login (settings) zum Admin migriert. Gibt es
    danach immer noch keinen Benutzer, bleibt das UI offen (kein Aussperren)."""
    if db.count_users(conn) > 0:
        return
    env_user = os.environ.get("ADMIN_USER", "").strip()
    env_pw = os.environ.get("ADMIN_PASSWORD", "")
    if env_user and env_pw:
        db.create_user(conn, env_user, hash_password(env_pw), "admin")
        log.info("Erst-Admin aus ADMIN_USER/ADMIN_PASSWORD angelegt: %s", env_user)
        return
    legacy_user = db.get_setting(conn, "auth_username")
    legacy_hash = db.get_setting(conn, "auth_password_hash")
    if legacy_user and legacy_hash:
        db.create_user(conn, legacy_user, legacy_hash, "admin")
        db.set_setting(conn, "auth_username", "")
        db.set_setting(conn, "auth_password_hash", "")
        log.info("Alter Einzel-Login zu Admin migriert: %s", legacy_user)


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


# --------------------------------------------------------------------------
# Brute-Force-Schutz beim Login (In-Memory, pro Client-IP)
# --------------------------------------------------------------------------

class LoginGuard:
    """Einfacher Schutz gegen Passwort-Raten: Nach `max_fails` Fehlversuchen
    innerhalb von `window` Sekunden wird die IP fuer `lock` Sekunden gesperrt.
    Ein erfolgreicher Login setzt den Zaehler zurueck. In-Memory (reicht fuer
    den Ein-Prozess-Betrieb hier); ein Neustart leert den Zustand.
    """

    def __init__(self, max_fails: int = 8, window: int = 300, lock: int = 900):
        self.max_fails = max_fails
        self.window = window
        self.lock = lock
        self._fails: dict[str, list[float]] = {}
        self._locked: dict[str, float] = {}
        self._mx = threading.Lock()

    def retry_after(self, ip: str) -> int:
        """0 = Login erlaubt; >0 = IP noch so viele Sekunden gesperrt."""
        now = time.time()
        with self._mx:
            until = self._locked.get(ip, 0.0)
            if until > now:
                return int(until - now) + 1
            if until:
                self._locked.pop(ip, None)
            return 0

    def record_fail(self, ip: str) -> None:
        now = time.time()
        with self._mx:
            q = [t for t in self._fails.get(ip, []) if t > now - self.window]
            q.append(now)
            if len(q) >= self.max_fails:
                self._locked[ip] = now + self.lock
                self._fails.pop(ip, None)
            else:
                self._fails[ip] = q
            if len(self._fails) > 4096:  # gelegentliches Aufraeumen
                for k in list(self._fails):
                    self._fails[k] = [t for t in self._fails[k]
                                      if t > now - self.window]
                    if not self._fails[k]:
                        self._fails.pop(k, None)

    def record_success(self, ip: str) -> None:
        with self._mx:
            self._fails.pop(ip, None)
            self._locked.pop(ip, None)
