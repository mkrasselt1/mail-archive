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


def reindex_headers(conn, status: dict | None = None) -> dict:
    """Fuellt headers_text fuer bereits archivierte Mails nach (leichtgewichtig).

    Liest nur die Rohheader aus der gespeicherten .eml (keine Anhang-Extraktion)
    und schreibt den flachen Header-Text; der Suchindex aktualisiert sich dadurch
    automatisch.
    """
    rows = db.messages_to_reindex_headers(conn)
    if status is not None:
        status["total"] = len(rows)
    done = failed = 0
    for row in rows:
        try:
            raw = storage.read_raw(row["raw_path"])
            db.set_headers_text(conn, row["sha256"], parsing.extract_headers_text(raw))
            done += 1
        except Exception:  # noqa: BLE001
            failed += 1
            log.exception("Header-Reindex fehlgeschlagen fuer %s", row["sha256"][:12])
        if status is not None:
            status["done"] = done
            status["failed"] = failed
    log.info("Header-Reindex fertig: %d verarbeitet, %d Fehler.", done, failed)
    return {"total": len(rows), "done": done, "failed": failed}


def build_account_matchers(conn) -> dict:
    """is_own-Matcher je Kontoname (feste Adressen + Aliasse/Wildcards)."""
    matchers = {}
    for a in db.list_accounts(conn):
        matchers[a["name"]] = parsing.compile_own_matcher(
            [a.get("address"), a.get("username")], a.get("aliases"),
        )
    return matchers


def recompute_directions(conn, status: dict | None = None) -> dict:
    """Berechnet die Richtung (ein-/ausgehend) aller Fundstellen neu.

    Nutzt die aktuellen Konto-Adressen inkl. Aliasse/Wildcards. Sinnvoll nach
    dem Aendern der Aliasse, damit auch der Bestand (und die Zeitachse) stimmt.
    """
    matchers = build_account_matchers(conn)
    rows = db.occurrences_for_direction(conn)
    if status is not None:
        status["total"] = len(rows)
    done = changed = 0
    for row in rows:
        is_own = matchers.get(row["account"])
        new_dir = parsing.classify_direction(
            row["from_addr"], row["folder"], is_own, row["source"]
        )
        if new_dir != row["direction"]:
            db.set_direction(conn, row["id"], new_dir)
            changed += 1
        done += 1
        if status is not None:
            status["done"] = done
    log.info("Richtungs-Neuberechnung: %d geprueft, %d geaendert.", done, changed)
    return {"total": len(rows), "done": done, "changed": changed}
