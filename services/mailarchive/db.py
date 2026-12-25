"""Datenbankzugriff (PostgreSQL via psycopg 3)."""
import logging
import re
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


# Konstanter Schluessel fuer den Schema-Advisory-Lock. Stellt sicher, dass
# beim gleichzeitigen Start von web/fetcher/journal immer nur ein Dienst das
# Schema anlegt (sonst Race: "type messages already exists").
_SCHEMA_LOCK_KEY = 48213571


def _split_statements(sql: str) -> list[str]:
    """Teilt ein SQL-Skript an Semikolons auf Top-Ebene.

    Beruecksichtigt Zeilenkommentare (-- ...), einfache Strings ('...', ''
    als Escape) und Dollar-Quoting ($$ ... $$ / $tag$ ... $tag$), damit auch
    DO-Bloecke mit inneren Semikolons korrekt erhalten bleiben.
    """
    s = "\n".join(
        line for line in sql.splitlines() if not line.lstrip().startswith("--")
    )
    stmts, buf = [], []
    i, n = 0, len(s)
    in_squote = False
    dollar_tag = None
    while i < n:
        c = s[i]
        if dollar_tag:
            if s.startswith(dollar_tag, i):
                buf.append(dollar_tag)
                i += len(dollar_tag)
                dollar_tag = None
                continue
            buf.append(c)
            i += 1
            continue
        if in_squote:
            buf.append(c)
            if c == "'":
                if i + 1 < n and s[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_squote = False
            i += 1
            continue
        if c == "'":
            in_squote = True
            buf.append(c)
            i += 1
            continue
        if c == "$":
            m = re.match(r"\$[A-Za-z0-9_]*\$", s[i:])
            if m:
                dollar_tag = m.group(0)
                buf.append(dollar_tag)
                i += len(dollar_tag)
                continue
        if c == ";":
            stmt = "".join(buf).strip()
            if stmt:
                stmts.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(c)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


def init_schema(conn: psycopg.Connection) -> None:
    sql = resources.files("mailarchive").joinpath("schema.sql").read_text(
        encoding="utf-8"
    )
    statements = _split_statements(sql)
    with conn.cursor() as cur:
        # Nur ein Dienst darf das Schema gleichzeitig initialisieren.
        cur.execute("SELECT pg_advisory_lock(%s)", (_SCHEMA_LOCK_KEY,))
        try:
            for stmt in statements:
                try:
                    cur.execute(stmt)
                except (
                    psycopg.errors.DuplicateTable,
                    psycopg.errors.DuplicateObject,
                    psycopg.errors.DuplicateColumn,
                    psycopg.errors.UniqueViolation,
                ):
                    # Sicherheitsnetz: ein anderer Dienst war schneller.
                    pass
        finally:
            cur.execute("SELECT pg_advisory_unlock(%s)", (_SCHEMA_LOCK_KEY,))


# Postgres LISTEN/NOTIFY-Kanal fuer Sofort-Abruf (Web-Button weckt den Fetcher).
FETCH_CHANNEL = "fetch_now"


def request_fetch(conn) -> None:
    """Fordert einen sofortigen Abruf an (weckt den Fetcher per NOTIFY)."""
    with conn.cursor() as cur:
        cur.execute(f"NOTIFY {FETCH_CHANNEL}")


def listen_fetch(conn) -> None:
    """Abonniert den Sofort-Abruf-Kanal auf dieser Verbindung."""
    with conn.cursor() as cur:
        cur.execute(f"LISTEN {FETCH_CHANNEL}")


def wait_for_fetch(conn, timeout: float) -> bool:
    """Wartet bis zu timeout Sekunden oder bis ein Sofort-Abruf angefordert wird.

    Rueckgabe True, wenn durch NOTIFY geweckt, sonst False (Timeout abgelaufen).
    """
    woke = False
    for _ in conn.notifies(timeout=timeout, stop_after=1):
        woke = True
    return woke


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
                attachment_names, body_text, attachment_text, headers_text,
                headers, raw_path
            ) VALUES (
                %(sha)s, %(message_id)s, %(thread_id)s, %(subject)s,
                %(from_addr)s, %(from_name)s, %(to_addrs)s, %(cc_addrs)s,
                %(date_sent)s, %(size)s, %(has_attachments)s,
                %(attachment_names)s, %(body_text)s, %(attachment_text)s,
                %(headers_text)s, %(headers)s, %(raw_path)s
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
                "attachment_text": meta.get("attachment_text"),
                "headers_text": meta.get("headers_text"),
                "headers": Json(meta.get("headers")),
                "raw_path": rel_path,
            },
        )
        return cur.rowcount > 0


def messages_to_reindex(conn, limit: int | None = None) -> list[dict]:
    """Nachrichten mit Anhaengen, deren Anhangstext noch fehlt (fuer Reindex)."""
    sql = (
        "SELECT sha256, raw_path FROM messages "
        "WHERE has_attachments AND attachment_text IS NULL ORDER BY id"
    )
    params: tuple = ()
    if limit:
        sql += " LIMIT %s"
        params = (limit,)
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def count_messages_to_reindex(conn) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) AS c FROM messages "
            "WHERE has_attachments AND attachment_text IS NULL"
        )
        return cur.fetchone()["c"]


def set_attachment_text(conn, sha: str, text: str | None) -> None:
    """Setzt den Anhangstext einer Nachricht (fts aktualisiert sich automatisch).

    Leerer Text wird als Leerstring gespeichert, damit die Nachricht nicht
    erneut fuer den Reindex aufgesammelt wird.
    """
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE messages SET attachment_text = %s WHERE sha256 = %s",
            (text if text else "", sha),
        )


def messages_to_reindex_headers(conn) -> list[dict]:
    """Nachrichten ohne flachgeklopften Header-Text (fuer den Header-Reindex)."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT sha256, raw_path FROM messages WHERE headers_text IS NULL ORDER BY id"
        )
        return cur.fetchall()


def count_messages_to_reindex_headers(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) AS c FROM messages WHERE headers_text IS NULL")
        return cur.fetchone()["c"]


def set_headers_text(conn, sha: str, text: str | None) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE messages SET headers_text = %s WHERE sha256 = %s",
            (text if text else "", sha),
        )


def occurrences_for_direction(conn) -> list[dict]:
    """Alle Fundstellen mit Absender/Ordner/Quelle fuer die Richtungs-Neuberechnung."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT o.id, o.account, o.folder, o.source, o.direction, "
            "m.from_addr FROM occurrences o JOIN messages m ON m.sha256 = o.sha256"
        )
        return cur.fetchall()


def set_direction(conn, occ_id: int, direction: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE occurrences SET direction = %s WHERE id = %s",
            (direction, occ_id),
        )


def count_occurrences(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) AS c FROM occurrences")
        return cur.fetchone()["c"]


def add_occurrence(conn, sha, account, folder, source, uid="",
                   internaldate=None, direction=None):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO occurrences
                (sha256, account, folder, source, uid, internaldate, direction)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (sha256, account, folder, uid)
            DO UPDATE SET direction = COALESCE(occurrences.direction, EXCLUDED.direction)
            """,
            (sha, account, folder, source, uid or "", internaldate, direction),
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


# --------------------------------------------------------------------------
# Konten (werden in der DB verwaltet, Web-UI)
# --------------------------------------------------------------------------

def list_accounts(conn, only_enabled: bool = False) -> list[dict]:
    sql = "SELECT * FROM accounts"
    if only_enabled:
        sql += " WHERE enabled = TRUE"
    sql += " ORDER BY name"
    with conn.cursor() as cur:
        cur.execute(sql)
        return cur.fetchall()


def get_account(conn, account_id: int) -> dict | None:
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM accounts WHERE id = %s", (account_id,))
        return cur.fetchone()


def insert_account(conn, data: dict) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO accounts
                (name, host, port, ssl, username, address, password_enc,
                 folders, exclude_folders, aliases, enabled)
            VALUES
                (%(name)s, %(host)s, %(port)s, %(ssl)s, %(username)s, %(address)s,
                 %(password_enc)s, %(folders)s, %(exclude_folders)s, %(aliases)s,
                 %(enabled)s)
            RETURNING id
            """,
            {
                **data,
                "folders": Json(data.get("folders", "ALL")),
                "exclude_folders": Json(data.get("exclude_folders", [])),
                "aliases": Json(data.get("aliases", [])),
            },
        )
        return cur.fetchone()["id"]


def update_account(conn, account_id: int, data: dict, set_password: bool) -> None:
    fields = [
        "name = %(name)s", "host = %(host)s", "port = %(port)s", "ssl = %(ssl)s",
        "username = %(username)s", "address = %(address)s",
        "folders = %(folders)s", "exclude_folders = %(exclude_folders)s",
        "aliases = %(aliases)s",
        "enabled = %(enabled)s", "updated_at = now()",
    ]
    params = {
        **data,
        "id": account_id,
        "folders": Json(data.get("folders", "ALL")),
        "exclude_folders": Json(data.get("exclude_folders", [])),
        "aliases": Json(data.get("aliases", [])),
    }
    if set_password:
        fields.append("password_enc = %(password_enc)s")
    with conn.cursor() as cur:
        cur.execute(
            f"UPDATE accounts SET {', '.join(fields)} WHERE id = %(id)s", params
        )


def delete_account(conn, account_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM accounts WHERE id = %s", (account_id,))


def count_accounts(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) AS c FROM accounts")
        return cur.fetchone()["c"]


def own_addresses(conn) -> set[str]:
    """Alle eigenen Adressen (fuer Richtungserkennung), klein geschrieben."""
    with conn.cursor() as cur:
        cur.execute("SELECT username, address FROM accounts")
        out: set[str] = set()
        for row in cur.fetchall():
            for val in (row["address"], row["username"]):
                if val:
                    out.add(val.strip().lower())
        return out


def address_to_account(conn) -> dict[str, str]:
    """Mappt eigene Adresse -> Kontoname (fuer Journal-Zuordnung)."""
    with conn.cursor() as cur:
        cur.execute("SELECT name, username, address FROM accounts")
        out: dict[str, str] = {}
        for row in cur.fetchall():
            for val in (row["address"], row["username"]):
                if val:
                    out[val.strip().lower()] = row["name"]
        return out


# --------------------------------------------------------------------------
# Einstellungen (Key/Value)
# --------------------------------------------------------------------------

def get_setting(conn, key: str, default=None):
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM settings WHERE key = %s", (key,))
        row = cur.fetchone()
        return row["value"] if row else default


def set_setting(conn, key: str, value: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO settings (key, value) VALUES (%s, %s)
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """,
            (key, str(value)),
        )
