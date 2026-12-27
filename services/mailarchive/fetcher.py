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
from concurrent.futures import ThreadPoolExecutor

from . import config, crypto, db, parsing, retention
from .ingest import ingest_raw

logging.basicConfig(
    level=config.resolve_log_level(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("mailarchive.fetcher")


def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.environ.get(name, str(default)))))
    except (TypeError, ValueError):
        return default


# Wie viele Mails pro IMAP-FETCH-Befehl geholt werden (1 Roundtrip statt 1 je
# Mail) und wie viele Konten gleichzeitig abgerufen werden.
FETCH_BATCH = _int_env("FETCH_BATCH", 100, 1, 1000)
FETCH_CONCURRENCY = _int_env("FETCH_CONCURRENCY", 3, 1, 16)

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
                 own_addresses, run_id=None) -> dict:
    """Ruft einen Ordner read-only ab und gleicht die Praesenz ab.

    Holt die komplette aktuelle UID-Liste (fuer die Lösch-/Verschoben-Erkennung),
    speichert die neuen Mails inkrementell ein und markiert anschliessend die
    an der Quelle verschwundenen Fundstellen.
    Rueckgabe: {"new": n, "vanished": n, "reappeared": n}.
    """
    empty = {"new": 0, "vanished": 0, "reappeared": 0}
    typ, _ = imap.select(f'"{folder}"', readonly=True)  # EXAMINE
    if typ != "OK":
        log.warning("Ordner %s/%s nicht waehlbar", account_name, folder)
        return empty

    uidvalidity = _uidvalidity(imap, folder)
    last_uid, stored_validity = db.get_sync_state(conn, account_name, folder)
    validity_changed = stored_validity is not None and uidvalidity != stored_validity
    if validity_changed:
        log.info("UIDVALIDITY-Wechsel %s/%s -> voller Rescan", account_name, folder)
        last_uid = 0

    # Komplette aktuelle UID-Liste des Ordners (fuer den Praesenz-Abgleich).
    typ, data = imap.uid("SEARCH", "ALL")
    if typ != "OK":
        log.warning("SEARCH ALL fehlgeschlagen %s/%s", account_name, folder)
        return empty
    all_uids = sorted(int(x) for x in data[0].split()) if data and data[0] else []
    present_uids = {str(u) for u in all_uids}
    new_uids = [u for u in all_uids if u > last_uid]

    count = 0
    # Gebündelt holen: FETCH_BATCH UIDs in EINEM Befehl statt ein Roundtrip je
    # Mail. Die UID wird aus jeder Antwort gelesen (Reihenfolge egal).
    for start in range(0, len(new_uids), FETCH_BATCH):
        chunk = new_uids[start:start + FETCH_BATCH]
        uidset = ",".join(str(u) for u in chunk)
        typ, md = imap.uid("FETCH", uidset, "(UID INTERNALDATE RFC822)")
        if typ != "OK" or not md:
            log.warning("FETCH-Batch fehlgeschlagen %s/%s (UID %s..%s)",
                        account_name, folder, chunk[0], chunk[-1])
            continue
        for item in md:
            if not isinstance(item, tuple) or len(item) < 2 or not item[1]:
                continue
            header_bytes, raw = item[0], item[1]
            m = re.search(rb"UID\s+(\d+)", header_bytes or b"")
            if not m:
                log.warning("FETCH ohne UID in Antwort %s/%s", account_name, folder)
                continue
            uid = int(m.group(1))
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
            count += 1
        # Fortschritt nach jedem Batch sichern (Resume-Granularitaet = Batch).
        last_uid = max(last_uid, chunk[-1])
        db.set_sync_state(conn, account_name, folder, uidvalidity, last_uid)
    if not new_uids:
        db.set_sync_state(conn, account_name, folder, uidvalidity, last_uid)

    # Praesenz-Abgleich: bei UIDVALIDITY-Wechsel sind die alten UIDs bedeutungslos,
    # daher ueberspringen (kein falsches Massen-"verschwunden").
    rec = {"vanished": 0, "reappeared": 0}
    if not validity_changed:
        rec = db.reconcile_presence(conn, run_id, account_name, folder, present_uids)
        if rec["vanished"] or rec["reappeared"]:
            log.info("Praesenz %s/%s: %d verschwunden, %d wieder da",
                     account_name, folder, rec["vanished"], rec["reappeared"])
    return {"new": count, "vanished": rec["vanished"], "reappeared": rec["reappeared"]}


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

    run_id = db.start_fetch_run(conn, name)
    folders_done = new_total = vanished_total = reappeared_total = 0
    err_msg = None
    try:
        imap = (imaplib.IMAP4_SSL(host, port) if use_ssl
                else imaplib.IMAP4(host, port))
        try:
            imap.login(account["username"], account["password"])
            for folder in list_folders(imap, account):
                try:
                    res = fetch_folder(conn, imap, name, folder, own, run_id)
                    folders_done += 1
                    new_total += res["new"]
                    vanished_total += res["vanished"]
                    reappeared_total += res["reappeared"]
                except Exception:  # noqa: BLE001
                    log.exception("Ordner %s/%s fehlgeschlagen", name, folder)
            log.info("Konto %s: %d neu, %d verschwunden, %d wieder da (%d Ordner)",
                     name, new_total, vanished_total, reappeared_total, folders_done)
        finally:
            try:
                imap.logout()
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001
        err_msg = str(exc)
        log.exception("Konto %s: Abruf fehlgeschlagen", name)
        db.finish_fetch_run(conn, run_id, "error", folders_done, new_total,
                            vanished_total, reappeared_total, err_msg)
        raise
    db.finish_fetch_run(conn, run_id, "ok", folders_done, new_total,
                        vanished_total, reappeared_total)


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
        "retention_source": row.get("retention_source"),
        "retention_archive": row.get("retention_archive"),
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


def _process_account(row: dict) -> None:
    """Ein Konto abrufen + Retention. Eigene DB-Verbindung, damit mehrere Konten
    gefahrlos parallel laufen koennen (psycopg-Verbindungen sind nicht
    thread-sicher)."""
    acc = _account_row_to_dict(row)
    conn = db.connect()
    try:
        try:
            fetch_account(conn, acc)
        except Exception:  # noqa: BLE001
            log.exception("Konto %s fehlgeschlagen", acc.get("name"))
        # Aufbewahrung nach dem Abruf (loescht nur, wenn pro Konto gesetzt).
        retention.run_for_account(conn, acc)
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def main() -> None:
    conn = db.connect()
    db.init_schema(conn)
    import_yaml_once(conn)
    db.listen_fetch(conn)
    log.info("Fetcher gestartet (Batch=%d, parallele Konten=%d).",
             FETCH_BATCH, FETCH_CONCURRENCY)
    run_once = os.environ.get("RUN_ONCE", "").lower() in ("1", "true", "yes")
    while True:
        rows = db.list_accounts(conn, only_enabled=True)
        if not rows:
            log.warning("Keine aktiven Konten konfiguriert (Web-UI: /settings).")
        elif FETCH_CONCURRENCY <= 1 or len(rows) == 1:
            for row in rows:
                _process_account(row)
        else:
            workers = min(FETCH_CONCURRENCY, len(rows))
            with ThreadPoolExecutor(max_workers=workers,
                                    thread_name_prefix="fetch") as ex:
                list(ex.map(_process_account, rows))
        if run_once:
            break
        interval = int(db.get_setting(conn, "poll_interval",
                                      os.environ.get("POLL_INTERVAL", "300")))
        log.info("Durchlauf fertig, warte bis zu %ds (oder Sofort-Abruf).", interval)
        if db.wait_for_fetch(conn, interval):
            log.info("Sofort-Abruf angefordert, starte Durchlauf.")


if __name__ == "__main__":
    main()
