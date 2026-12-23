"""Gemeinsamer Einspeicher-Pfad fuer Fetcher und Journal."""
import logging

from . import db, parsing, storage

log = logging.getLogger("mailarchive.ingest")


def ingest_raw(conn, raw, account, folder, source, uid="",
               internaldate=None, own_addresses=None) -> str:
    """Rohmail ablegen (dedupliziert), Metadaten + Fundstelle schreiben.

    Liefert den sha256. Identische Bytes landen nur einmal in Store/messages;
    die Fundstelle (account/folder/source/richtung) wird immer vermerkt.
    """
    sha, rel = storage.store_raw(raw)
    meta = parsing.parse(raw)
    is_new = db.upsert_message(conn, sha, rel, len(raw), meta)
    direction = parsing.classify_direction(
        meta.get("from_addr"), folder, own_addresses or set(), source
    )
    db.add_occurrence(conn, sha, account, folder, source, uid, internaldate, direction)
    if is_new:
        log.info("NEU  %s | %s/%s | %s | %s", sha[:12], account, folder, direction,
                 (meta.get("subject") or "")[:60])
    else:
        log.debug("dup  %s | %s/%s", sha[:12], account, folder)
    return sha
