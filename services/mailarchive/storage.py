"""Content-addressed Store: jede Rohmail liegt als <sha256>.eml im Dateisystem.

Layout:  <STORE_PATH>/ab/cd/<sha256>.eml
Identische Rohbytes ergeben denselben Pfad -> werden nur einmal gespeichert.
"""
import hashlib
import os
import secrets

from . import config


def sha256_hex(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def rel_path(sha: str) -> str:
    return os.path.join(sha[0:2], sha[2:4], sha + ".eml")


def store_raw(raw: bytes) -> tuple[str, str]:
    """Speichert Rohbytes (falls noch nicht vorhanden). Liefert (sha, rel_path)."""
    sha = sha256_hex(raw)
    rel = rel_path(sha)
    full = os.path.join(config.STORE_PATH, rel)
    if not os.path.exists(full):
        os.makedirs(os.path.dirname(full), exist_ok=True)
        # Eindeutiger Temp-Name: so clobbern sich parallele Schreiber derselben
        # Datei nicht gegenseitig (paralleler Abruf mehrerer Konten).
        tmp = f"{full}.{secrets.token_hex(8)}.tmp"
        try:
            with open(tmp, "wb") as fh:
                fh.write(raw)
            os.replace(tmp, full)  # atomar
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    return sha, rel


def full_path(rel: str) -> str:
    return os.path.join(config.STORE_PATH, rel)


def read_raw(rel: str) -> bytes:
    with open(full_path(rel), "rb") as fh:
        return fh.read()


def delete_raw(rel: str) -> bool:
    """Loescht die Rohdatei aus dem Store (fuer die Archiv-Retention). Fehlt sie
    schon, ist das kein Fehler. Liefert True, wenn tatsaechlich geloescht wurde."""
    try:
        os.remove(full_path(rel))
        return True
    except FileNotFoundError:
        return False
