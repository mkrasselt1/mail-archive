"""Aufbewahrung (Retention): entfernt pro Konto alte Mails.

Zwei getrennte, pro Konto einstellbare Fristen (als Dauer "2y"/"18m"/"90d";
leer/0 = aus):

- retention_archive: loescht alte Mails AUS DEM ARCHIV (DB-Fundstellen des
  Kontos + ggf. die Rohdatei im Store). Dedup-sicher: die .eml wird erst
  entfernt, wenn keine Fundstelle mehr auf den Hash zeigt. Die Quelle bleibt
  voellig unberuehrt.
- retention_source: loescht alte Mails AUF DEM QUELL-IMAP-Server, aber nur
  solche, die sicher im Archiv liegen (passende Fundstelle vorhanden). Das
  Archiv behaelt sie. Dies ist – neben dem manuellen Wiederherstellen – der
  einzige schreibende Zugriff auf die Quelle, deshalb streng abgesichert.

Ausgefuehrt wird dies automatisch vom Fetcher nach jedem Abruf eines Kontos.
Ist fuer ein Konto keine Frist gesetzt, passiert nichts.

Hinweis Gmail/Google: Dort haengt das Loeschen per IMAP (\\Deleted + EXPUNGE)
von den IMAP-Einstellungen des Postfachs ab; ggf. wird nur das Label entfernt.
"""
import datetime
import imaplib
import logging
import re

from . import db, storage

log = logging.getLogger("mailarchive.retention")

_DUR_RE = re.compile(r"^\s*(\d+)\s*([dwmy])\s*$", re.IGNORECASE)
_UNIT_DAYS = {"d": 1, "w": 7, "m": 30, "y": 365}
_MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
        "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_STORE_CHUNK = 400  # UIDs je STORE-Befehl


def parse_duration(value) -> datetime.timedelta | None:
    """'2y' / '18m' / '90d' / '4w' -> timedelta; leer/0/ungueltig -> None."""
    if not value:
        return None
    m = _DUR_RE.match(str(value))
    if not m:
        return None
    n = int(m.group(1))
    if n <= 0:
        return None
    return datetime.timedelta(days=n * _UNIT_DAYS[m.group(2).lower()])


def _cutoff(dur: datetime.timedelta) -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc) - dur


def _imap_date(dt: datetime.datetime) -> str:
    # IMAP erwartet englische Monatsnamen, unabhaengig vom Locale.
    return f"{dt.day:02d}-{_MON[dt.month - 1]}-{dt.year}"


def run_archive_retention(conn, account_name: str,
                          dur: datetime.timedelta) -> dict:
    cutoff = _cutoff(dur)
    res = db.delete_archive_expired(conn, account_name, cutoff)
    removed_files = 0
    for rel in res["raw_paths"]:
        if storage.delete_raw(rel):
            removed_files += 1
    if res["occurrences"] or res["messages"]:
        log.info(
            "Archiv-Retention %s: %d Fundstelle(n) entfernt, %d Mail(s) ganz "
            "geloescht, %d Rohdatei(en) entfernt (aelter als %s)",
            account_name, res["occurrences"], res["messages"],
            removed_files, cutoff.date(),
        )
    res["raw_removed"] = removed_files
    return res


def _prune_source_folder(conn, imap, account_name: str, folder: str,
                         before: str) -> int:
    typ, _ = imap.select(f'"{folder}"', readonly=False)
    if typ != "OK":
        log.warning("Quell-Retention: Ordner %s/%s nicht schreibbar waehlbar",
                    account_name, folder)
        return 0
    typ, data = imap.uid("SEARCH", None, "BEFORE", before)
    if typ != "OK" or not data or not data[0]:
        return 0
    old_uids = data[0].split()
    # Nur loeschen, was wir sicher archiviert haben.
    archived = db.archived_uids(conn, account_name, folder,
                                [u.decode() for u in old_uids])
    if not archived:
        return 0
    ordered = sorted(archived, key=int)
    for i in range(0, len(ordered), _STORE_CHUNK):
        chunk = ordered[i:i + _STORE_CHUNK]
        imap.uid("STORE", ",".join(chunk), "+FLAGS", r"(\Deleted)")
    imap.expunge()
    return len(ordered)


def run_source_retention(conn, account: dict,
                         dur: datetime.timedelta) -> int:
    from . import fetcher  # lazy: vermeidet Zirkelimport fetcher<->retention
    cutoff = _cutoff(dur)
    before = _imap_date(cutoff)
    host = account["host"]
    port = int(account.get("port", 993))
    imap = (imaplib.IMAP4_SSL(host, port) if account.get("ssl", True)
            else imaplib.IMAP4(host, port))
    deleted = 0
    try:
        imap.login(account["username"], account["password"])
        for folder in fetcher.list_folders(imap, account):
            try:
                deleted += _prune_source_folder(
                    conn, imap, account["name"], folder, before)
            except Exception:  # noqa: BLE001
                log.exception("Quell-Retention %s/%s fehlgeschlagen",
                              account["name"], folder)
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass
    if deleted:
        log.info("Quell-Retention %s: %d Mail(s) auf dem Server geloescht "
                 "(aelter als %s)", account["name"], deleted, cutoff.date())
    return deleted


def run_for_account(conn, account: dict) -> None:
    """Fuehrt beide Retention-Arten fuer ein Konto aus, soweit gesetzt.
    Fehler werden geloggt, aber nie weitergereicht (Retention darf den Abruf
    nicht stoeren)."""
    arch = parse_duration(account.get("retention_archive"))
    src = parse_duration(account.get("retention_source"))
    if arch:
        try:
            run_archive_retention(conn, account["name"], arch)
        except Exception:  # noqa: BLE001
            log.exception("Archiv-Retention %s fehlgeschlagen", account["name"])
    if src:
        try:
            run_source_retention(conn, account, src)
        except Exception:  # noqa: BLE001
            log.exception("Quell-Retention %s fehlgeschlagen", account["name"])
