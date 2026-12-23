"""Verschluesselung der IMAP-Passwoerter at-rest.

Schluessel kommt aus der Umgebungsvariable CONFIG_SECRET. Ist sie gesetzt,
werden Passwoerter mit Fernet (AES) verschluesselt als 'enc:<token>' gespeichert.
Ohne Schluessel wird als 'plain:<passwort>' gespeichert (mit Warnung im Log).
"""
import base64
import hashlib
import logging
import os

log = logging.getLogger("mailarchive.crypto")

try:
    from cryptography.fernet import Fernet
    _HAVE_CRYPTO = True
except Exception:  # noqa: BLE001
    _HAVE_CRYPTO = False


def _fernet():
    secret = os.environ.get("CONFIG_SECRET")
    if not secret or not _HAVE_CRYPTO:
        return None
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def available() -> bool:
    return _fernet() is not None


def encrypt(plaintext: str) -> str:
    fernet = _fernet()
    if fernet is None:
        log.warning("CONFIG_SECRET fehlt -> Passwort wird NICHT verschluesselt gespeichert.")
        return "plain:" + plaintext
    return "enc:" + fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt(stored: str | None) -> str | None:
    if not stored:
        return None
    if stored.startswith("plain:"):
        return stored[len("plain:"):]
    if stored.startswith("enc:"):
        fernet = _fernet()
        if fernet is None:
            raise RuntimeError(
                "CONFIG_SECRET fehlt, kann verschluesseltes Passwort nicht lesen."
            )
        return fernet.decrypt(stored[len("enc:"):].encode("ascii")).decode("utf-8")
    return stored  # Alt-Datenbestand ohne Praefix: als Klartext behandeln
