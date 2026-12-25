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


def reindex_attachments(conn) -> dict:
    """Extrahiert Anhangstext fuer bereits archivierte Mails nachtraeglich.

    Liest die gespeicherte .eml erneut (Store bleibt unveraendert) und schreibt
    den extrahierten Anhangstext in die DB; der Suchindex aktualisiert sich
    dadurch automatisch. Nur Mails mit Anhaengen ohne vorhandenen Anhangstext.
    """
    rows = db.messages_to_reindex(conn)
    done = failed = 0
    for row in rows:
        try:
            raw = storage.read_raw(row["raw_path"])
            meta = parsing.parse(raw)
            db.set_attachment_text(conn, row["sha256"], meta.get("attachment_text"))
            done += 1
            if done % 50 == 0:
                log.info("Anhang-Reindex: %d/%d verarbeitet", done, len(rows))
        except Exception:  # noqa: BLE001
            log.exception("Anhang-Reindex fehlgeschlagen fuer %s", row["sha256"][:12])
            failed += 1
    log.info("Anhang-Reindex fertig: %d verarbeitet, %d Fehler.", done, failed)
    return {"total": len(rows), "done": done, "failed": failed}
