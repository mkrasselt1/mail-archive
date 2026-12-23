"""Gemeinsamer Einspeicher-Pfad fuer Fetcher und Journal."""
import logging

from . import db, parsing, storage

log = logging.getLogger("mailarchive.ingest")


def ingest_raw(conn, raw, account, folder, source, uid="", internaldate=None) -> str:
    """Rohmail ablegen (dedupliziert), Metadaten + Fundstelle schreiben.

    Liefert den sha256. Identische Bytes landen nur einmal in Store/messages;
    die Fundstelle (account/folder/source) wird immer vermerkt.
    """
    sha, rel = storage.store_raw(raw)
    meta = parsing.parse(raw)
    is_new = db.upsert_message(conn, sha, rel, len(raw), meta)
    db.add_occurrence(conn, sha, account, folder, source, uid, internaldate)
    if is_new:
        log.info("NEU  %s | %s/%s | %s", sha[:12], account, folder,
                 (meta.get("subject") or "")[:70])
    else:
        log.debug("dup  %s | %s/%s", sha[:12], account, folder)
    return sha
