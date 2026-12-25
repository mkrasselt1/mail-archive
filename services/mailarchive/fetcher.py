"""IMAP-Fetcher: pollt mehrere Konten read-only und archiviert alle Mails.

Wichtig: Postfaecher werden mit EXAMINE (readonly) geoeffnet - es werden
niemals Flags gesetzt, Mails verschoben oder geloescht. Gelesen wird
inkrementell per UID; der Fortschritt steht in sync_state.
"""
import datetime
import imaplib
import logging
import os
import re
import time

from . import config, crypto, db, parsing
from .ingest import ingest_raw

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("mailarchive.fetcher")

_LIST_RE = re.compile(
    rb'^\((?P<flags>[^)]*)\)\s+(?P<delim>"[^"]*"|NIL)\s+(?P<name>.*)$'
)


def _decode(b) -> str:
    if isinstance(b, bytes):
        return b.decode("utf-8", "replace")
    return str(b)


def list_folders(imap, account: dict) -> list[str]:
    configured = account.get("folders")
    if configured and configured != ["ALL"]:
        folders = list(configured)
    else:
        typ, data = imap.list()
        folders = []
        if typ == "OK":
            for line in data:
                if line is None:
                    continue
                m = _LIST_RE.match(line if isinstance(line, bytes) else line.encode())
                if not m:
                    continue
                flags = _decode(m.group("flags")).lower()
                if "\\noselect" in flags:
                    continue
                name = _decode(m.group("name")).strip()
                if name.startswith('"') and name.endswith('"'):
                    name = name[1:-1]
                folders.append(name)
    exclude = set(account.get("exclude_folders", []))
    return [f for f in folders if f not in exclude]


def _uidvalidity(imap, folder: str) -> int | None:
    typ, data = imap.status(f'"{folder}"', "(UIDVALIDITY)")
    if typ != "OK" or not data:
        return None
    m = re.search(rb"UIDVALIDITY (\d+)", data[0])
    return int(m.group(1)) if m else None


def _internaldate(resp_bytes) -> datetime.datetime | None:
    try:
        tt = imaplib.Internaldate2tuple(resp_bytes)
        if tt is None:
            return None
        return datetime.datetime.fromtimestamp(
            time.mktime(tt), datetime.timezone.utc
        )
    except Exception:
        return None


def fetch_folder(conn, imap, account_name: str, folder: str,
                 own_addresses) -> int:
    typ, _ = imap.select(f'"{folder}"', readonly=True)  # EXAMINE
    if typ != "OK":
        log.warning("Ordner %s/%s nicht waehlbar", account_name, folder)
        return 0

    uidvalidity = _uidvalidity(imap, folder)
    last_uid, stored_validity = db.get_sync_state(conn, account_name, folder)
    if stored_validity is not None and uidvalidity != stored_validity:
        log.info("UIDVALIDITY-Wechsel %s/%s -> voller Rescan", account_name, folder)
        last_uid = 0

    start = last_uid + 1
    typ, data = imap.uid("SEARCH", f"UID {start}:*")
    if typ != "OK" or not data or not data[0]:
        db.set_sync_state(conn, account_name, folder, uidvalidity, last_uid)
        return 0

    uids = [int(x) for x in data[0].split() if int(x) > last_uid]
    uids.sort()
    count = 0
    for uid in uids:
        typ, md = imap.uid("FETCH", str(uid), "(RFC822 INTERNALDATE)")
        if typ != "OK" or not md or md[0] is None or not isinstance(md[0], tuple):
            log.warning("FETCH fehlgeschlagen %s/%s UID %s", account_name, folder, uid)
            continue
        header_bytes, raw = md[0][0], md[0][1]
        if not raw:
            continue
        internaldate = _internaldate(header_bytes)
        try:
            ingest_raw(
                conn, raw, account_name, folder, "imap",
                uid=str(uid), internaldate=internaldate,
                own_addresses=own_addresses,
            )
        except Exception:  # noqa: BLE001
            log.exception("Einspeichern fehlgeschlagen %s/%s UID %s",
                          account_name, folder, uid)
            continue
        last_uid = uid
        db.set_sync_state(conn, account_name, folder, uidvalidity, last_uid)
        count += 1
    return count


def fetch_account(conn, account: dict) -> None:
    name = account["name"]
    host = account["host"]
    port = int(account.get("port", 993))
    use_ssl = account.get("ssl", True)
    own = parsing.compile_own_matcher(
        [account.get("address"), account.get("username")],
        account.get("aliases"),
    )
    log.info("Konto %s: verbinde %s:%s", name, host, port)

    imap = (imaplib.IMAP4_SSL(host, port) if use_ssl
            else imaplib.IMAP4(host, port))
    try:
        imap.login(account["username"], account["password"])
        total = 0
        for folder in list_folders(imap, account):
            try:
                total += fetch_folder(conn, imap, name, folder, own)
            except Exception:  # noqa: BLE001
                log.exception("Ordner %s/%s fehlgeschlagen", name, folder)
        log.info("Konto %s: %d neue Fundstellen", name, total)
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass


def _account_row_to_dict(row: dict) -> dict:
    folders = row.get("folders")
    if folders == "ALL" or folders is None:
        folders = ["ALL"]
    elif isinstance(folders, str):
        folders = [folders]
    return {
        "name": row["name"],
        "host": row["host"],
        "port": row["port"],
        "ssl": row["ssl"],
        "username": row["username"],
        "address": row.get("address") or row["username"],
        "password": crypto.decrypt(row.get("password_enc")),
        "folders": folders,
        "exclude_folders": row.get("exclude_folders") or [],
        "aliases": row.get("aliases") or [],
    }


def import_yaml_once(conn) -> None:
    """Importiert accounts.yml einmalig in die DB, falls diese noch leer ist."""
    if db.count_accounts(conn) > 0:
        return
    cfg = config.load_config()
    accounts = cfg.get("accounts", []) or []
    if not accounts:
        return
    log.info("Importiere %d Konto(en) aus %s in die DB.", len(accounts), config.CONFIG_PATH)
    for acc in accounts:
        try:
            pw = config.resolve_password(acc)
        except Exception as exc:  # noqa: BLE001
            log.warning("Konto %s uebersprungen: %s", acc.get("name"), exc)
            continue
        folders = acc.get("folders", "ALL")
        if folders == ["ALL"] or folders == "ALL" or not folders:
            folders = "ALL"
        db.insert_account(conn, {
            "name": acc["name"],
            "host": acc["host"],
            "port": int(acc.get("port", 993)),
            "ssl": bool(acc.get("ssl", True)),
            "username": acc["username"],
            "address": acc.get("address") or acc["username"],
            "password_enc": crypto.encrypt(pw),
            "folders": folders,
            "exclude_folders": acc.get("exclude_folders", []),
            "aliases": acc.get("aliases", []),
            "enabled": True,
        })
    if cfg.get("poll_interval"):
        db.set_setting(conn, "poll_interval", int(cfg["poll_interval"]))


def main() -> None:
    conn = db.connect()
    db.init_schema(conn)
    import_yaml_once(conn)
    db.listen_fetch(conn)
    log.info("Fetcher gestartet.")
    run_once = os.environ.get("RUN_ONCE", "").lower() in ("1", "true", "yes")
    while True:
        rows = db.list_accounts(conn, only_enabled=True)
        if not rows:
            log.warning("Keine aktiven Konten konfiguriert (Web-UI: /settings).")
        for row in rows:
            try:
                fetch_account(conn, _account_row_to_dict(row))
            except Exception:  # noqa: BLE001
                log.exception("Konto %s fehlgeschlagen", row.get("name"))
        if run_once:
            break
        interval = int(db.get_setting(conn, "poll_interval",
                                      os.environ.get("POLL_INTERVAL", "300")))
        log.info("Durchlauf fertig, warte bis zu %ds (oder Sofort-Abruf).", interval)
        if db.wait_for_fetch(conn, interval):
            log.info("Sofort-Abruf angefordert, starte Durchlauf.")


if __name__ == "__main__":
    main()
