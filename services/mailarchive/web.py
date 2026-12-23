"""Web-UI: Volltextsuche, Thread-/Verlaufsansicht, Nachrichtendetail.

Der Store wird read-only gemountet; dieses UI aendert niemals etwas am Archiv.
"""
import email
import logging
import os
from contextlib import asynccontextmanager
from email import policy
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import config, db, parsing, storage

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger("mailarchive.web")

_BASE = Path(__file__).parent
PAGE_SIZE = 25

pool: ConnectionPool | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool
    # Schema sicherstellen (falls web zuerst startet)
    boot = db.connect()
    db.init_schema(boot)
    boot.close()
    pool = ConnectionPool(
        config.DATABASE_URL,
        kwargs={"row_factory": dict_row, "autocommit": True},
        min_size=1,
        max_size=8,
        open=True,
    )
    yield
    pool.close()


app = FastAPI(title="Mail-Archiv", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=_BASE / "static"), name="static")
templates = Jinja2Templates(directory=str(_BASE / "templates"))


def _fmt_dt(value):
    if not value:
        return ""
    return value.strftime("%Y-%m-%d %H:%M")


templates.env.filters["dt"] = _fmt_dt


def _occurrences(conn, sha_list: list[str]) -> dict[str, list[dict]]:
    if not sha_list:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT sha256, account, folder, source, uid, internaldate
            FROM occurrences WHERE sha256 = ANY(%s)
            ORDER BY account, folder
            """,
            (sha_list,),
        )
        out: dict[str, list[dict]] = {}
        for row in cur.fetchall():
            out.setdefault(row["sha256"], []).append(row)
        return out


@app.get("/", response_class=HTMLResponse)
def home(
    request: Request,
    q: str = Query("", description="Suchbegriff"),
    account: str = Query(""),
    page: int = Query(1, ge=1),
):
    assert pool is not None
    offset = (page - 1) * PAGE_SIZE
    params: dict = {"limit": PAGE_SIZE, "offset": offset}
    where = []
    if account:
        where.append(
            "EXISTS (SELECT 1 FROM occurrences o "
            "WHERE o.sha256 = m.sha256 AND o.account = %(account)s)"
        )
        params["account"] = account

    with pool.connection() as conn:
        if q.strip():
            params["q"] = q
            where.insert(0, "m.fts @@ websearch_to_tsquery('german', %(q)s)")
            where_sql = " AND ".join(where)
            sql = f"""
                SELECT m.sha256, m.message_id, m.thread_id, m.subject,
                       m.from_addr, m.from_name, m.to_addrs, m.date_sent,
                       m.has_attachments,
                       ts_rank(m.fts, websearch_to_tsquery('german', %(q)s)) AS rank,
                       ts_headline('german', coalesce(m.body_text, ''),
                           websearch_to_tsquery('german', %(q)s),
                           'MaxFragments=2, MinWords=5, MaxWords=20, StartSel=<mark>, StopSel=</mark>'
                       ) AS snippet
                FROM messages m
                WHERE {where_sql}
                ORDER BY rank DESC, m.date_sent DESC NULLS LAST
                LIMIT %(limit)s OFFSET %(offset)s
            """
            count_sql = f"SELECT count(*) AS c FROM messages m WHERE {where_sql}"
        else:
            where_sql = (" WHERE " + " AND ".join(where)) if where else ""
            sql = f"""
                SELECT m.sha256, m.message_id, m.thread_id, m.subject,
                       m.from_addr, m.from_name, m.to_addrs, m.date_sent,
                       m.has_attachments,
                       left(coalesce(m.body_text, ''), 200) AS snippet
                FROM messages m{where_sql}
                ORDER BY m.date_sent DESC NULLS LAST
                LIMIT %(limit)s OFFSET %(offset)s
            """
            count_sql = f"SELECT count(*) AS c FROM messages m{where_sql}"

        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
            cur.execute(count_sql, params)
            total = cur.fetchone()["c"]

        occ = _occurrences(conn, [r["sha256"] for r in rows])

        # Statistik + Kontoliste fuer Filter
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) AS c FROM messages")
            stat_messages = cur.fetchone()["c"]
            cur.execute("SELECT count(*) AS c FROM occurrences")
            stat_occ = cur.fetchone()["c"]
            cur.execute("SELECT DISTINCT account FROM occurrences ORDER BY account")
            accounts = [r["account"] for r in cur.fetchall()]

    for r in rows:
        r["occurrences"] = occ.get(r["sha256"], [])

    return templates.TemplateResponse(
        "search.html",
        {
            "request": request,
            "q": q,
            "account": account,
            "accounts": accounts,
            "rows": rows,
            "page": page,
            "total": total,
            "page_size": PAGE_SIZE,
            "has_next": offset + len(rows) < total,
            "stat_messages": stat_messages,
            "stat_occ": stat_occ,
        },
    )


@app.get("/thread", response_class=HTMLResponse)
def thread(request: Request, id: str = Query(...)):
    assert pool is not None
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT sha256, message_id, thread_id, subject, from_addr,
                       from_name, to_addrs, cc_addrs, date_sent, has_attachments,
                       size_bytes, body_text
                FROM messages WHERE thread_id = %s
                ORDER BY date_sent ASC NULLS FIRST, created_at ASC
                """,
                (id,),
            )
            rows = cur.fetchall()
        if not rows:
            raise HTTPException(status_code=404, detail="Thread nicht gefunden")
        occ = _occurrences(conn, [r["sha256"] for r in rows])

    # Varianten derselben Message-ID markieren
    mid_counts: dict[str, int] = {}
    for r in rows:
        if r["message_id"]:
            mid_counts[r["message_id"]] = mid_counts.get(r["message_id"], 0) + 1
    for r in rows:
        r["occurrences"] = occ.get(r["sha256"], [])
        r["is_variant"] = bool(r["message_id"]) and mid_counts.get(r["message_id"], 0) > 1

    return templates.TemplateResponse(
        "thread.html",
        {
            "request": request,
            "rows": rows,
            "subject": rows[0]["subject"],
            "thread_id": id,
        },
    )


@app.get("/message/{sha}", response_class=HTMLResponse)
def message(request: Request, sha: str):
    assert pool is not None
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM messages WHERE sha256 = %s", (sha,))
            msg = cur.fetchone()
        if not msg:
            raise HTTPException(status_code=404, detail="Nachricht nicht gefunden")
        occ = _occurrences(conn, [sha]).get(sha, [])

    attachments = []
    try:
        raw = storage.read_raw(msg["raw_path"])
        parsed = email.message_from_bytes(raw, policy=policy.default)
        for idx, _part, filename, ctype in parsing.iter_attachments(parsed):
            attachments.append({"index": idx, "filename": filename or f"anhang-{idx}",
                                "content_type": ctype})
    except FileNotFoundError:
        pass

    return templates.TemplateResponse(
        "message.html",
        {
            "request": request,
            "m": msg,
            "occurrences": occ,
            "attachments": attachments,
            "headers": msg.get("headers") or [],
        },
    )


@app.get("/raw/{sha}")
def raw(sha: str):
    assert pool is not None
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT raw_path FROM messages WHERE sha256 = %s", (sha,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Nicht gefunden")
    try:
        data = storage.read_raw(row["raw_path"])
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Rohdatei fehlt")
    return Response(
        content=data,
        media_type="message/rfc822",
        headers={"Content-Disposition": f'attachment; filename="{sha}.eml"'},
    )


@app.get("/attachment/{sha}/{idx}")
def attachment(sha: str, idx: int):
    assert pool is not None
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT raw_path FROM messages WHERE sha256 = %s", (sha,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Nicht gefunden")
    try:
        raw_bytes = storage.read_raw(row["raw_path"])
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Rohdatei fehlt")
    parsed = email.message_from_bytes(raw_bytes, policy=policy.default)
    for a_idx, part, filename, ctype in parsing.iter_attachments(parsed):
        if a_idx == idx:
            payload = part.get_payload(decode=True) or b""
            safe = (filename or f"anhang-{idx}").replace('"', "")
            return Response(
                content=payload,
                media_type=ctype or "application/octet-stream",
                headers={"Content-Disposition": f'attachment; filename="{safe}"'},
            )
    raise HTTPException(status_code=404, detail="Anhang nicht gefunden")


@app.get("/healthz")
def healthz():
    try:
        assert pool is not None
        with pool.connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
        return {"status": "ok"}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=str(exc))
