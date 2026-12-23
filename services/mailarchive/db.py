"""Datenbankzugriff (PostgreSQL via psycopg 3)."""
import logging
import time
from importlib import resources

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Json

from . import config

log = logging.getLogger("mailarchive.db")


def connect(retries: int = 30, delay: float = 2.0) -> psycopg.Connection:
    last_err = None
    for _ in range(retries):
        try:
            conn = psycopg.connect(
                config.DATABASE_URL, row_factory=dict_row, autocommit=True
            )
            return conn
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            log.warning("DB noch nicht erreichbar, neuer Versuch: %s", exc)
            time.sleep(delay)
    raise RuntimeError(f"Keine DB-Verbindung: {last_err}")


def init_schema(conn: psycopg.Connection) -> None:
    sql = resources.files("mailarchive").joinpath("schema.sql").read_text(
        encoding="utf-8"
    )
    # Volle Kommentarzeilen (-- ...) entfernen, damit ein Semikolon in einem
    # Kommentar das Statement-Splitting nicht zerlegt.
    cleaned = "\n".join(
        line for line in sql.splitlines() if not line.lstrip().startswith("--")
    )
    with conn.cursor() as cur:
        for stmt in cleaned.split(";"):
            if stmt.strip():
                cur.execute(stmt)


def upsert_message(conn, sha, rel_path, size, meta) -> bool:
    """Legt die Nachricht an, falls der Inhalts-Hash neu ist.

    Rueckgabe: True, wenn neu eingefuegt (sonst bereits vorhanden = Dedup-Treffer).
    """
    thread_id = meta.get("thread_id") or ("sha:" + sha)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO messages (
                sha256, message_id, thread_id, subject, from_addr, from_name,
                to_addrs, cc_addrs, date_sent, size_bytes, has_attachments,
                attachment_names, body_text, headers, raw_path
            ) VALUES (
                %(sha)s, %(message_id)s, %(thread_id)s, %(subject)s,
                %(from_addr)s, %(from_name)s, %(to_addrs)s, %(cc_addrs)s,
                %(date_sent)s, %(size)s, %(has_attachments)s,
                %(attachment_names)s, %(body_text)s, %(headers)s, %(raw_path)s
            )
            ON CONFLICT (sha256) DO NOTHING
            """,
            {
                "sha": sha,
                "message_id": meta.get("message_id"),
                "thread_id": thread_id,
                "subject": meta.get("subject"),
                "from_addr": meta.get("from_addr"),
                "from_name": meta.get("from_name"),
                "to_addrs": meta.get("to_addrs"),
                "cc_addrs": meta.get("cc_addrs"),
                "date_sent": meta.get("date_sent"),
                "size": size,
                "has_attachments": meta.get("has_attachments", False),
                "attachment_names": meta.get("attachment_names"),
                "body_text": meta.get("body_text"),
                "headers": Json(meta.get("headers")),
                "raw_path": rel_path,
            },
        )
        return cur.rowcount > 0


def add_occurrence(conn, sha, account, folder, source, uid="", internaldate=None):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO occurrences (sha256, account, folder, source, uid, internaldate)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (sha256, account, folder, uid) DO NOTHING
            """,
            (sha, account, folder, source, uid or "", internaldate),
        )


def get_sync_state(conn, account, folder) -> tuple[int, int | None]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT last_uid, uidvalidity FROM sync_state WHERE account=%s AND folder=%s",
            (account, folder),
        )
        row = cur.fetchone()
        if row:
            return row["last_uid"], row["uidvalidity"]
        return 0, None


def set_sync_state(conn, account, folder, uidvalidity, last_uid):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO sync_state (account, folder, uidvalidity, last_uid, updated_at)
            VALUES (%s, %s, %s, %s, now())
            ON CONFLICT (account, folder) DO UPDATE SET
                uidvalidity = EXCLUDED.uidvalidity,
                last_uid    = EXCLUDED.last_uid,
                updated_at  = now()
            """,
            (account, folder, uidvalidity, last_uid),
        )
