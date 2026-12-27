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
        if c == "-" and i + 1 < n and s[i + 1] == "-":
            # Inline-Kommentar (-- ...): bis Zeilenende ueberspringen, damit ein
            # Semikolon im Kommentar kein Statement zerschneidet.
            nl = s.find("\n", i)
            if nl == -1:
                i = n
            else:
                buf.append("\n")
                i = nl + 1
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
# Fetch-Historie: Laeufe, Praesenz-Abgleich, Ereignislog
# --------------------------------------------------------------------------

def start_fetch_run(conn, account: str) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO fetch_runs (account) VALUES (%s) RETURNING id",
            (account,),
        )
        return cur.fetchone()["id"]


def finish_fetch_run(conn, run_id: int, status: str, folders: int,
                     new_messages: int, vanished: int, reappeared: int,
                     error: str | None = None) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE fetch_runs SET
                finished_at = now(), status = %s, folders = %s,
                new_messages = %s, vanished = %s, reappeared = %s, error = %s
            WHERE id = %s
            """,
            (status, folders, new_messages, vanished, reappeared, error, run_id),
        )


def _add_fetch_event(cur, run_id, account, folder, uid, sha, kind) -> None:
    cur.execute(
        """
        INSERT INTO fetch_events (run_id, account, folder, uid, sha256, kind)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (run_id, account, folder, uid, sha, kind),
    )


def reconcile_presence(conn, run_id, account, folder, present_uids) -> dict:
    """Gleicht die archivierten IMAP-Fundstellen eines Ordners mit den aktuell
    auf der Quelle vorhandenen UIDs ab.

    - Fundstellen, deren UID nicht mehr auf der Quelle liegt, werden als
      verschwunden markiert (vanished_at gesetzt) und ein 'vanished'-Ereignis
      geschrieben.
    - Fundstellen, die zuvor verschwunden waren und wieder da sind, werden
      zurueckgesetzt und als 'reappeared' protokolliert.

    Schreibt nur bei Zustandswechseln (kein Churn bei unveraenderten Mails).
    Rueckgabe: {"vanished": n, "reappeared": n}.
    """
    uids = [str(u) for u in present_uids]
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE occurrences SET vanished_at = now(), vanished_run_id = %s
            WHERE account = %s AND folder = %s AND source = 'imap' AND uid <> ''
              AND vanished_at IS NULL AND NOT (uid = ANY(%s))
            RETURNING uid, sha256
            """,
            (run_id, account, folder, uids),
        )
        vanished_rows = cur.fetchall()
        cur.execute(
            """
            UPDATE occurrences SET vanished_at = NULL, vanished_run_id = NULL
            WHERE account = %s AND folder = %s AND source = 'imap' AND uid <> ''
              AND vanished_at IS NOT NULL AND uid = ANY(%s)
            RETURNING uid, sha256
            """,
            (account, folder, uids),
        )
        reappeared_rows = cur.fetchall()
        for r in vanished_rows:
            _add_fetch_event(cur, run_id, account, folder, r["uid"], r["sha256"],
                             "vanished")
        for r in reappeared_rows:
            _add_fetch_event(cur, run_id, account, folder, r["uid"], r["sha256"],
                             "reappeared")
    return {"vanished": len(vanished_rows), "reappeared": len(reappeared_rows)}


def mark_restored(conn, sha, account, folder, uid, run_id=None) -> bool:
    """Markiert eine verschwundene Fundstelle als wiederhergestellt (nach IMAP
    APPEND) und protokolliert ein 'restored'-Ereignis. Die alte UID bleibt weg;
    die neu angehaengte Kopie bekommt beim naechsten Abruf eine eigene Fundstelle.
    """
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE occurrences SET restored_at = now() "
            "WHERE sha256 = %s AND account = %s AND folder = %s AND uid = %s",
            (sha, account, folder, uid),
        )
        changed = cur.rowcount > 0
        if changed:
            _add_fetch_event(cur, run_id, account, folder, uid, sha, "restored")
    return changed


def list_fetch_runs(conn, limit: int = 20) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM fetch_runs ORDER BY started_at DESC LIMIT %s", (limit,)
        )
        return cur.fetchall()


def last_fetch_finished(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT max(finished_at) AS t FROM fetch_runs")
        row = cur.fetchone()
        return row["t"] if row else None


def source_changes(conn, account: str = "", kind: str = "",
                   limit: int = 50, offset: int = 0,
                   allowed: list[str] | None = None) -> list[dict]:
    """Verschwundene IMAP-Fundstellen mit Move-/Delete-Einordnung.

    moved = die gleiche Mail (sha) liegt im selben Konto noch in einem anderen
    Ordner auf der Quelle -> verschoben; sonst an der Quelle geloescht.
    Bereits wiederhergestellte Fundstellen (restored_at) werden ausgeblendet.
    `allowed` schraenkt (fuer eingeschraenkte Benutzer) auf erlaubte Konten ein.
    """
    where = ["o.vanished_at IS NOT NULL", "o.restored_at IS NULL",
             "o.source = 'imap'"]
    params: dict = {"limit": limit, "offset": offset}
    if allowed is not None:
        where.append("o.account = ANY(%(allowed)s)")
        params["allowed"] = list(allowed)
    if account:
        where.append("o.account = %(account)s")
        params["account"] = account
    if kind == "moved":
        where.append("EXISTS (SELECT 1 FROM occurrences o2 WHERE o2.sha256 = o.sha256 "
                     "AND o2.account = o.account AND o2.source='imap' "
                     "AND o2.vanished_at IS NULL)")
    elif kind == "deleted":
        where.append("NOT EXISTS (SELECT 1 FROM occurrences o2 WHERE o2.sha256 = o.sha256 "
                     "AND o2.account = o.account AND o2.source='imap' "
                     "AND o2.vanished_at IS NULL)")
    where_sql = " AND ".join(where)
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT o.sha256, o.account, o.folder, o.uid, o.seen_at, o.vanished_at,
                   m.subject, m.from_addr, m.from_name, m.date_sent,
                   (SELECT string_agg(DISTINCT o2.folder, ', ' ORDER BY o2.folder)
                      FROM occurrences o2
                     WHERE o2.sha256 = o.sha256 AND o2.account = o.account
                       AND o2.source = 'imap' AND o2.vanished_at IS NULL) AS now_in
            FROM occurrences o JOIN messages m ON m.sha256 = o.sha256
            WHERE {where_sql}
            ORDER BY o.vanished_at DESC, o.sha256
            LIMIT %(limit)s OFFSET %(offset)s
            """,
            params,
        )
        return cur.fetchall()


def count_source_changes(conn, account: str = "",
                         allowed: list[str] | None = None) -> dict:
    """Anzahl verschwundener Fundstellen, getrennt nach verschoben/geloescht."""
    where = ["o.vanished_at IS NOT NULL", "o.restored_at IS NULL",
             "o.source = 'imap'"]
    params: dict = {}
    if allowed is not None:
        where.append("o.account = ANY(%(allowed)s)")
        params["allowed"] = list(allowed)
    if account:
        where.append("o.account = %(account)s")
        params["account"] = account
    where_sql = " AND ".join(where)
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT
              count(*) FILTER (WHERE EXISTS (
                  SELECT 1 FROM occurrences o2 WHERE o2.sha256 = o.sha256
                   AND o2.account = o.account AND o2.source='imap'
                   AND o2.vanished_at IS NULL)) AS moved,
              count(*) FILTER (WHERE NOT EXISTS (
                  SELECT 1 FROM occurrences o2 WHERE o2.sha256 = o.sha256
                   AND o2.account = o.account AND o2.source='imap'
                   AND o2.vanished_at IS NULL)) AS deleted
            FROM occurrences o
            WHERE {where_sql}
            """,
            params,
        )
        row = cur.fetchone()
        moved = row["moved"] or 0
        deleted = row["deleted"] or 0
        return {"moved": moved, "deleted": deleted, "total": moved + deleted}


def message_history(conn, sha: str,
                    allowed: list[str] | None = None) -> list[dict]:
    """Chronologischer Verlauf einer Mail ueber die Abrufe hinweg:
    Archivierung je Fundstelle plus vanished/reappeared-Ereignisse.
    `allowed` beschraenkt (fuer eingeschraenkte Benutzer) auf erlaubte Konten.
    """
    acc_sql = ""
    acc_params: list = []
    if allowed is not None:
        acc_sql = " AND account = ANY(%s)"
        acc_params = [list(allowed)]
    events: list[dict] = []
    with conn.cursor() as cur:
        cur.execute(
            "SELECT account, folder, uid, source, seen_at, vanished_at "
            "FROM occurrences WHERE sha256 = %s" + acc_sql + " ORDER BY seen_at",
            (sha, *acc_params),
        )
        for o in cur.fetchall():
            events.append({
                "at": o["seen_at"], "kind": "archived",
                "account": o["account"], "folder": o["folder"],
                "uid": o["uid"], "source": o["source"],
            })
        cur.execute(
            "SELECT account, folder, uid, kind, at FROM fetch_events "
            "WHERE sha256 = %s" + acc_sql + " ORDER BY at",
            (sha, *acc_params),
        )
        for e in cur.fetchall():
            events.append({
                "at": e["at"], "kind": e["kind"], "account": e["account"],
                "folder": e["folder"], "uid": e["uid"], "source": "imap",
            })
    events.sort(key=lambda e: (e["at"] is None, e["at"]))
    return events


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


def get_account_by_name(conn, name: str) -> dict | None:
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM accounts WHERE name = %s", (name,))
        return cur.fetchone()


def insert_account(conn, data: dict) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO accounts
                (name, host, port, ssl, username, address, password_enc,
                 folders, exclude_folders, aliases, enabled,
                 retention_source, retention_archive)
            VALUES
                (%(name)s, %(host)s, %(port)s, %(ssl)s, %(username)s, %(address)s,
                 %(password_enc)s, %(folders)s, %(exclude_folders)s, %(aliases)s,
                 %(enabled)s, %(retention_source)s, %(retention_archive)s)
            RETURNING id
            """,
            {
                **data,
                "folders": Json(data.get("folders", "ALL")),
                "exclude_folders": Json(data.get("exclude_folders", [])),
                "aliases": Json(data.get("aliases", [])),
                "retention_source": data.get("retention_source") or None,
                "retention_archive": data.get("retention_archive") or None,
            },
        )
        return cur.fetchone()["id"]


def update_account(conn, account_id: int, data: dict, set_password: bool) -> None:
    fields = [
        "name = %(name)s", "host = %(host)s", "port = %(port)s", "ssl = %(ssl)s",
        "username = %(username)s", "address = %(address)s",
        "folders = %(folders)s", "exclude_folders = %(exclude_folders)s",
        "aliases = %(aliases)s",
        "retention_source = %(retention_source)s",
        "retention_archive = %(retention_archive)s",
        "enabled = %(enabled)s", "updated_at = now()",
    ]
    params = {
        **data,
        "id": account_id,
        "folders": Json(data.get("folders", "ALL")),
        "exclude_folders": Json(data.get("exclude_folders", [])),
        "aliases": Json(data.get("aliases", [])),
        "retention_source": data.get("retention_source") or None,
        "retention_archive": data.get("retention_archive") or None,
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


# --------------------------------------------------------------------------
# Benutzer (Mandantenfaehigkeit)
# --------------------------------------------------------------------------

def count_users(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) AS c FROM users")
        return cur.fetchone()["c"]


def count_admins(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) AS c FROM users WHERE role = 'admin'")
        return cur.fetchone()["c"]


def get_user(conn, username: str) -> dict | None:
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM users WHERE username = %s", (username,))
        return cur.fetchone()


def get_user_by_id(conn, user_id: int) -> dict | None:
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM users WHERE id = %s", (user_id,))
        return cur.fetchone()


def list_users(conn) -> list[dict]:
    """Alle Benutzer mit ihrer Kontenliste (accounts = [] bei Admins ueblich)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT u.id, u.username, u.role, u.created_at,
                   coalesce(array_agg(ua.account ORDER BY ua.account)
                            FILTER (WHERE ua.account IS NOT NULL), '{}') AS accounts
            FROM users u
            LEFT JOIN user_accounts ua ON ua.user_id = u.id
            GROUP BY u.id ORDER BY u.username
            """
        )
        return cur.fetchall()


def create_user(conn, username: str, password_hash: str, role: str = "user") -> int:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (username, password_hash, role) "
            "VALUES (%s, %s, %s) RETURNING id",
            (username.strip(), password_hash, role),
        )
        return cur.fetchone()["id"]


def set_user_password(conn, user_id: int, password_hash: str) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE users SET password_hash = %s WHERE id = %s",
                    (password_hash, user_id))


def set_user_role(conn, user_id: int, role: str) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE users SET role = %s WHERE id = %s", (role, user_id))


def delete_user(conn, user_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM users WHERE id = %s", (user_id,))


def user_account_names(conn, user_id: int) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT account FROM user_accounts WHERE user_id = %s ORDER BY account",
            (user_id,),
        )
        return [r["account"] for r in cur.fetchall()]


def set_user_accounts(conn, user_id: int, accounts: list[str]) -> None:
    """Ersetzt die Kontenzuordnung eines Benutzers komplett."""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM user_accounts WHERE user_id = %s", (user_id,))
        for acc in dict.fromkeys(a.strip() for a in accounts if a.strip()):
            cur.execute(
                "INSERT INTO user_accounts (user_id, account) VALUES (%s, %s) "
                "ON CONFLICT DO NOTHING",
                (user_id, acc),
            )


def sha_in_accounts(conn, sha: str, accounts: list[str]) -> bool:
    """True, wenn die Mail (sha) in mindestens einem der Konten eine Fundstelle
    hat – fuer die Zugriffspruefung auf Einzelnachrichten/Rohmail/Anhaenge."""
    if not accounts:
        return False
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM occurrences WHERE sha256 = %s AND account = ANY(%s) LIMIT 1",
            (sha, list(accounts)),
        )
        return cur.fetchone() is not None


# --------------------------------------------------------------------------
# Aufbewahrung (Retention)
# --------------------------------------------------------------------------

def delete_archive_expired(conn, account: str, cutoff) -> dict:
    """Entfernt die Fundstellen dieses Kontos, deren Mail aelter als `cutoff`
    ist, aus dem Archiv. Eine Mail (sha) wird erst dann ganz aus `messages`
    geloescht – und ihre Rohdatei zum Loeschen zurueckgegeben –, wenn danach
    KEINE Fundstelle mehr auf sie zeigt (dedup-sicher, konten-uebergreifend).
    Rueckgabe: {occurrences, messages, raw_paths}.
    """
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM occurrences o
            USING messages m
            WHERE o.sha256 = m.sha256 AND o.account = %(a)s
              AND coalesce(m.date_sent, o.internaldate, o.seen_at) < %(c)s
            RETURNING o.sha256
            """,
            {"a": account, "c": cutoff},
        )
        touched = {r["sha256"] for r in cur.fetchall()}
        occ_deleted = len(touched)
        raw_paths: list[str] = []
        if touched:
            cur.execute(
                """
                DELETE FROM messages m
                WHERE m.sha256 = ANY(%(shas)s)
                  AND NOT EXISTS (SELECT 1 FROM occurrences o WHERE o.sha256 = m.sha256)
                RETURNING raw_path
                """,
                {"shas": list(touched)},
            )
            raw_paths = [r["raw_path"] for r in cur.fetchall()]
    return {"occurrences": occ_deleted, "messages": len(raw_paths),
            "raw_paths": raw_paths}


def archived_uids(conn, account: str, folder: str, uids) -> set[str]:
    """Von `uids` (Strings) diejenigen, die in diesem Konto/Ordner als IMAP-
    Fundstelle archiviert und noch praesent sind – nur diese darf die Quell-
    Retention auf dem Server loeschen (nie etwas Unarchiviertes)."""
    uids = [str(u) for u in uids]
    if not uids:
        return set()
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT uid FROM occurrences
            WHERE account = %s AND folder = %s AND source = 'imap'
              AND vanished_at IS NULL AND uid = ANY(%s)
            """,
            (account, folder, uids),
        )
        return {r["uid"] for r in cur.fetchall()}
