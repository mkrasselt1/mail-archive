"""Web-UI: Suche, Postfach-Browser, Zeitachse, Konten-Einstellungen.

Der Store wird read-only gemountet; dieses UI aendert niemals etwas am Archiv.
Konten/Einstellungen liegen in der DB und werden hier gepflegt.
"""
import calendar
import datetime
import email
import html
import imaplib
import logging
import os
import threading
from contextlib import asynccontextmanager
from email import policy
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import (
    HTMLResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from starlette.concurrency import run_in_threadpool

from . import auth, config, crypto, db, export, parsing, storage

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger("mailarchive.web")

_BASE = Path(__file__).parent
PAGE_SIZE = 25

# Treffer-Hervorhebung: ts_headline markiert mit Steuerzeichen (STX/ETX), die in
# echten Mailtexten nicht vorkommen. Der Snippet-Text wird danach komplett
# HTML-escaped und erst dann werden die Marker durch <mark> ersetzt – so ist
# jede HTML/Script-Injektion aus dem Mailinhalt unwirksam (kein Stored-XSS).
_HL_OPTS = "MaxFragments=2, MinWords=5, MaxWords=20, StartSel=\x02, StopSel=\x03"


def _safe_snippet(text: str | None) -> str:
    return (html.escape(text or "")
            .replace("\x02", "<mark>").replace("\x03", "</mark>"))

pool: ConnectionPool | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool
    boot = db.connect()
    db.init_schema(boot)
    boot.close()
    pool = ConnectionPool(
        config.DATABASE_URL,
        kwargs={"row_factory": dict_row, "autocommit": True},
        min_size=1, max_size=8, open=True,
    )
    yield
    pool.close()


app = FastAPI(title="Mail-Archiv", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=_BASE / "static"), name="static")
templates = Jinja2Templates(directory=str(_BASE / "templates"))
templates.env.filters["dt"] = lambda v: v.strftime("%Y-%m-%d %H:%M") if v else ""
templates.env.filters["d"] = lambda v: v.strftime("%Y-%m-%d") if v else ""


# --------------------------------------------------------------------------
# Zugriffsschutz (Login)
# --------------------------------------------------------------------------

# Offen erreichbar: Login/Logout, Health-Check und statische Dateien (CSS).
_PUBLIC_PATHS = {"/login", "/logout", "/healthz"}
_PUBLIC_PREFIXES = ("/static/",)

# Secure-Flag am Session-Cookie: hinter einem HTTPS-Reverse-Proxy COOKIE_SECURE=1
# setzen, damit das Cookie nur verschluesselt uebertragen wird.
_COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "").strip().lower() in (
    "1", "true", "on", "yes", "ja")


def _safe_next(nxt: str) -> str:
    """Nur lokale Pfade als Weiterleitungsziel zulassen (kein Open-Redirect)."""
    if not nxt or not nxt.startswith("/") or nxt.startswith("//"):
        return "/"
    return nxt


def _auth_context(token: str | None) -> dict:
    """Synchron (laeuft im Threadpool): Zugriffsschutz-Status + Cookie-Benutzer."""
    assert pool is not None
    with pool.connection() as conn:
        if not auth.credentials_set(conn):
            return {"configured": False, "user": None}
        secret = auth.session_secret(conn)
    return {"configured": True, "user": auth.read_cookie(secret, token)}


@app.middleware("http")
async def require_login(request: Request, call_next):
    request.state.user = None
    request.state.auth_on = False
    path = request.url.path
    if path in _PUBLIC_PATHS or any(path.startswith(p) for p in _PUBLIC_PREFIXES):
        return await call_next(request)
    ctx = await run_in_threadpool(_auth_context, request.cookies.get(auth.COOKIE))
    request.state.auth_on = ctx["configured"]
    request.state.user = ctx["user"]
    if ctx["configured"] and not ctx["user"]:
        nxt = request.url.path + (("?" + request.url.query) if request.url.query else "")
        return RedirectResponse(f"/login?next={quote(nxt, safe='')}", status_code=303)
    return await call_next(request)


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = Query("/"), error: str = Query("")):
    assert pool is not None
    with pool.connection() as conn:
        if not auth.credentials_set(conn):
            return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse("login.html", {
        "request": request, "next": _safe_next(next), "error": bool(error), "nav": "",
    })


@app.post("/login")
def login_submit(
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form("/"),
):
    assert pool is not None
    with pool.connection() as conn:
        if not auth.credentials_set(conn):
            return RedirectResponse("/", status_code=303)
        ok = auth.check_login(conn, username, password)
        secret = auth.session_secret(conn) if ok else None
    if not ok:
        return RedirectResponse(
            f"/login?error=1&next={quote(_safe_next(next), safe='')}", status_code=303)
    resp = RedirectResponse(_safe_next(next), status_code=303)
    resp.set_cookie(
        auth.COOKIE, auth.make_cookie(secret, username.strip()),
        max_age=auth.MAX_AGE, httponly=True, samesite="lax", path="/",
        secure=_COOKIE_SECURE,
    )
    return resp


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(auth.COOKIE, path="/", samesite="lax", secure=_COOKIE_SECURE)
    return resp


# --------------------------------------------------------------------------
# Hilfsfunktionen
# --------------------------------------------------------------------------

def _occurrences(conn, sha_list):
    if not sha_list:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT sha256, account, folder, source, uid, direction, internaldate "
            "FROM occurrences WHERE sha256 = ANY(%s) ORDER BY account, folder",
            (sha_list,),
        )
        out = {}
        for row in cur.fetchall():
            out.setdefault(row["sha256"], []).append(row)
        return out


def _distinct_accounts(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT account FROM occurrences ORDER BY account")
        return [r["account"] for r in cur.fetchall()]


def _as_bool(value) -> bool:
    return str(value).lower() in ("1", "true", "on", "yes", "ja")


def _bucket_end(start: datetime.date, gran: str) -> datetime.date:
    if gran == "day":
        return start
    if gran == "week":
        return start + datetime.timedelta(days=6)
    # month
    last = calendar.monthrange(start.year, start.month)[1]
    return datetime.date(start.year, start.month, last)


# --------------------------------------------------------------------------
# Suche / Nachrichtenliste
# --------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def home(
    request: Request,
    q: str = Query(""),
    account: str = Query(""),
    cross: str = Query(""),
    direction: str = Query(""),
    date_from: str = Query("", alias="from"),
    date_to: str = Query("", alias="to"),
    page: int = Query(1, ge=1),
):
    assert pool is not None
    offset = (page - 1) * PAGE_SIZE
    with pool.connection() as conn:
        accounts = _distinct_accounts(conn)
        cross_default = _as_bool(db.get_setting(conn, "search_cross_account", "1"))
        cross_on = _as_bool(cross) if cross != "" else cross_default
        # Ohne "alle Konten" und ohne gewaehltes Konto -> auf erstes Konto einschraenken
        if not cross_on and not account and accounts:
            account = accounts[0]

        where, params = [], {"limit": PAGE_SIZE, "offset": offset}
        if q.strip():
            params["q"] = q
            params["hl"] = _HL_OPTS
            where.append("m.fts @@ websearch_to_tsquery('german', %(q)s)")
        if date_from:
            params["from"] = date_from
            where.append("m.date_sent >= %(from)s::date")
        if date_to:
            params["to"] = date_to
            where.append("m.date_sent < (%(to)s::date + 1)")
        occ = []
        if account:
            params["account"] = account
            occ.append("o.account = %(account)s")
        if direction in ("in", "out"):
            params["direction"] = direction
            occ.append("coalesce(o.direction, 'in') = %(direction)s")
        if occ:
            where.append(
                "EXISTS (SELECT 1 FROM occurrences o WHERE o.sha256 = m.sha256 AND "
                + " AND ".join(occ) + ")"
            )
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""

        if q.strip():
            sql = f"""
                SELECT m.sha256, m.thread_id, m.subject, m.from_addr, m.from_name,
                       m.to_addrs, m.date_sent, m.has_attachments,
                       ts_rank(m.fts, websearch_to_tsquery('german', %(q)s)) AS rank,
                       ts_headline('german', coalesce(m.body_text, ''),
                           websearch_to_tsquery('german', %(q)s), %(hl)s
                       ) AS snippet
                FROM messages m{where_sql}
                ORDER BY rank DESC, m.date_sent DESC NULLS LAST
                LIMIT %(limit)s OFFSET %(offset)s
            """
        else:
            sql = f"""
                SELECT m.sha256, m.thread_id, m.subject, m.from_addr, m.from_name,
                       m.to_addrs, m.date_sent, m.has_attachments,
                       left(coalesce(m.body_text, ''), 200) AS snippet
                FROM messages m{where_sql}
                ORDER BY m.date_sent DESC NULLS LAST
                LIMIT %(limit)s OFFSET %(offset)s
            """
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
            cur.execute(f"SELECT count(*) AS c FROM messages m{where_sql}", params)
            total = cur.fetchone()["c"]
            cur.execute("SELECT count(*) AS c FROM messages")
            stat_messages = cur.fetchone()["c"]
            cur.execute("SELECT count(*) AS c FROM occurrences")
            stat_occ = cur.fetchone()["c"]

        occmap = _occurrences(conn, [r["sha256"] for r in rows])
    for r in rows:
        r["occurrences"] = occmap.get(r["sha256"], [])
        r["snippet"] = _safe_snippet(r.get("snippet"))

    return templates.TemplateResponse("search.html", {
        "request": request, "q": q, "account": account, "accounts": accounts,
        "cross_on": cross_on, "direction": direction,
        "date_from": date_from, "date_to": date_to,
        "rows": rows, "page": page, "total": total,
        "has_next": offset + len(rows) < total,
        "stat_messages": stat_messages, "stat_occ": stat_occ,
        "nav": "search",
    })


@app.get("/thread", response_class=HTMLResponse)
def thread(request: Request, id: str = Query(...)):
    assert pool is not None
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT sha256, message_id, thread_id, subject, from_addr, from_name,
                       to_addrs, cc_addrs, date_sent, has_attachments, size_bytes, body_text
                FROM messages WHERE thread_id = %s
                ORDER BY date_sent ASC NULLS FIRST, created_at ASC
                """,
                (id,),
            )
            rows = cur.fetchall()
        if not rows:
            raise HTTPException(status_code=404, detail="Thread nicht gefunden")
        occmap = _occurrences(conn, [r["sha256"] for r in rows])

    mid_counts = {}
    for r in rows:
        if r["message_id"]:
            mid_counts[r["message_id"]] = mid_counts.get(r["message_id"], 0) + 1
    for r in rows:
        r["occurrences"] = occmap.get(r["sha256"], [])
        r["is_variant"] = bool(r["message_id"]) and mid_counts.get(r["message_id"], 0) > 1

    return templates.TemplateResponse("thread.html", {
        "request": request, "rows": rows,
        "subject": rows[0]["subject"], "thread_id": id, "nav": "",
    })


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
        history = db.message_history(conn, sha)

    attachments = []
    try:
        raw = storage.read_raw(msg["raw_path"])
        parsed = email.message_from_bytes(raw, policy=policy.default)
        for idx, _part, filename, ctype in parsing.iter_attachments(parsed):
            attachments.append({"index": idx, "filename": filename or f"anhang-{idx}",
                                "content_type": ctype})
    except FileNotFoundError:
        pass

    return templates.TemplateResponse("message.html", {
        "request": request, "m": msg, "occurrences": occ,
        "attachments": attachments, "headers": msg.get("headers") or [],
        "history": history, "nav": "",
    })


# --------------------------------------------------------------------------
# Postfach-Browser ("nachstellen")
# --------------------------------------------------------------------------

def _folder_tree(folder_rows):
    """Baut aus flachen IMAP-Ordnernamen einen eingerueckten Baum.

    Trennzeichen sind "." (Dovecot, z. B. INBOX.Korrespondenz.Kunde) und "/"
    (z. B. [Gmail]/Alle Nachrichten). Zwischenebenen, die selbst kein eigener
    Ordner sind, werden als nicht-waehlbare Gruppen eingefuegt.
    Rueckgabe: Liste {name, full, depth, count, selectable} in Baumreihenfolge.
    """
    import re as _re
    SEP = "\x00"  # interner Pfad-Join, kommt in Ordnernamen nicht vor
    nodes = {}

    def ensure(parts):
        key = ""
        for i, p in enumerate(parts):
            key = p if not key else key + SEP + p
            if key not in nodes:
                nodes[key] = {"name": p, "depth": i, "count": 0,
                              "selectable": False, "full": ""}

    for r in folder_rows:
        raw = r["folder"]
        parts = [seg for seg in _re.split(r"[./]", raw) if seg != ""] or [raw]
        ensure(parts)
        node = nodes[SEP.join(parts)]
        node["selectable"] = True
        node["count"] = r["c"]
        node["full"] = raw  # exakter DB-Ordnername fuer den Link

    return [nodes[k] for k in sorted(nodes)]


@app.get("/mailbox", response_class=HTMLResponse)
def mailbox(
    request: Request,
    account: str = Query(""),
    folder: str = Query(""),
    asof: str = Query(""),
    page: int = Query(1, ge=1),
):
    assert pool is not None
    offset = (page - 1) * PAGE_SIZE
    with pool.connection() as conn:
        accounts = _distinct_accounts(conn)
        folders, rows, total = [], [], 0
        asof_cond = ""
        params = {}
        if asof:
            asof_cond = " AND m.date_sent < (%(asof)s::date + 1)"
            params["asof"] = asof

        if account:
            params["account"] = account
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT o.folder, count(DISTINCT o.sha256) AS c
                    FROM occurrences o JOIN messages m ON m.sha256 = o.sha256
                    WHERE o.account = %(account)s{asof_cond}
                    GROUP BY o.folder ORDER BY o.folder
                    """, params,
                )
                folders = cur.fetchall()

        if account and folder:
            params["folder"] = folder
            params["limit"] = PAGE_SIZE
            params["offset"] = offset
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT * FROM (
                        SELECT DISTINCT ON (m.sha256)
                            m.sha256, m.thread_id, m.subject, m.from_addr, m.from_name,
                            m.to_addrs, m.date_sent, m.has_attachments,
                            coalesce(o.direction, 'in') AS direction
                        FROM occurrences o JOIN messages m ON m.sha256 = o.sha256
                        WHERE o.account = %(account)s AND o.folder = %(folder)s{asof_cond}
                        ORDER BY m.sha256
                    ) s
                    ORDER BY s.date_sent DESC NULLS LAST
                    LIMIT %(limit)s OFFSET %(offset)s
                    """, params,
                )
                rows = cur.fetchall()
                cur.execute(
                    f"""
                    SELECT count(DISTINCT m.sha256) AS c
                    FROM occurrences o JOIN messages m ON m.sha256 = o.sha256
                    WHERE o.account = %(account)s AND o.folder = %(folder)s{asof_cond}
                    """, params,
                )
                total = cur.fetchone()["c"]

    return templates.TemplateResponse("mailbox.html", {
        "request": request, "accounts": accounts, "account": account,
        "folders": folders, "folder_tree": _folder_tree(folders),
        "folder": folder, "asof": asof,
        "rows": rows, "page": page, "total": total,
        "has_next": offset + len(rows) < total, "nav": "mailbox",
    })


# --------------------------------------------------------------------------
# Zeitachse
# --------------------------------------------------------------------------

@app.get("/timeline", response_class=HTMLResponse)
def timeline(
    request: Request,
    gran: str = Query("month"),
    account: str = Query(""),
    date_from: str = Query("", alias="from"),
    date_to: str = Query("", alias="to"),
):
    assert pool is not None
    if gran not in ("day", "week", "month"):
        gran = "month"
    with pool.connection() as conn:
        accounts = _distinct_accounts(conn)
        where = ["m.date_sent IS NOT NULL"]
        params = {"gran": gran}
        if account:
            params["account"] = account
            where.append("o.account = %(account)s")
        if date_from:
            params["from"] = date_from
            where.append("m.date_sent >= %(from)s::date")
        if date_to:
            params["to"] = date_to
            where.append("m.date_sent < (%(to)s::date + 1)")
        where_sql = " AND ".join(where)
        # Status je (Konto, Mail): verschwunden (ohne Wiederherstellung) und/oder
        # noch vorhanden. Daraus wird je Mail genau eine Kategorie bestimmt –
        # Vorrang: gelöscht > verschoben > Richtung (ein/aus). So wird nichts
        # doppelt gezählt und die Balkenhöhe bleibt die Zahl der Mails.
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT date_trunc(%(gran)s, m.date_sent)::date AS bucket,
                       o.account, o.sha256,
                       bool_or(o.vanished_at IS NULL) AS has_present,
                       bool_or(o.vanished_at IS NOT NULL AND o.restored_at IS NULL)
                           AS has_vanished,
                       min(coalesce(o.direction, 'in')) AS direction
                FROM occurrences o JOIN messages m ON m.sha256 = o.sha256
                WHERE {where_sql}
                GROUP BY 1, 2, 3
                """, params,
            )
            agg = cur.fetchall()

    buckets = {}
    for row in agg:
        b = buckets.setdefault(
            row["bucket"], {"in": 0, "out": 0, "moved": 0, "deleted": 0})
        if row["has_vanished"] and not row["has_present"]:
            b["deleted"] += 1
        elif row["has_vanished"]:
            b["moved"] += 1
        else:
            b["out" if row["direction"] == "out" else "in"] += 1
    series = []
    for start in sorted(buckets):
        b = buckets[start]
        total = b["in"] + b["out"] + b["moved"] + b["deleted"]
        series.append({
            "start": start, "end": _bucket_end(start, gran),
            "in": b["in"], "out": b["out"], "moved": b["moved"],
            "deleted": b["deleted"], "total": total,
        })
    max_total = max((s["total"] for s in series), default=0)
    sums = {k: sum(s[k] for s in series) for k in ("in", "out", "moved", "deleted")}

    return templates.TemplateResponse("timeline.html", {
        "request": request, "series": series, "max_total": max_total or 1,
        "gran": gran, "account": account, "accounts": accounts,
        "date_from": date_from, "date_to": date_to,
        "sum_in": sums["in"], "sum_out": sums["out"],
        "sum_moved": sums["moved"], "sum_deleted": sums["deleted"],
        "nav": "timeline",
    })


# --------------------------------------------------------------------------
# Aenderungen an der Quelle (geloescht / verschoben)
# --------------------------------------------------------------------------

@app.get("/changes", response_class=HTMLResponse)
def changes(
    request: Request,
    account: str = Query(""),
    kind: str = Query(""),
    msg: str = Query(""),
    page: int = Query(1, ge=1),
):
    assert pool is not None
    if kind not in ("moved", "deleted"):
        kind = ""
    offset = (page - 1) * PAGE_SIZE
    with pool.connection() as conn:
        accounts = _distinct_accounts(conn)
        counts = db.count_source_changes(conn, account)
        rows = db.source_changes(conn, account, kind, PAGE_SIZE, offset)
        runs = db.list_fetch_runs(conn, 10)
        last_check = db.last_fetch_finished(conn)
    for r in rows:
        r["moved"] = bool(r.get("now_in"))
    shown = (counts["moved"] if kind == "moved"
             else counts["deleted"] if kind == "deleted"
             else counts["total"])
    return templates.TemplateResponse("changes.html", {
        "request": request, "accounts": accounts, "account": account,
        "kind": kind, "rows": rows, "counts": counts, "runs": runs,
        "last_check": last_check, "page": page, "total": shown,
        "has_next": offset + len(rows) < shown, "msg": msg, "nav": "changes",
    })


def _imap_connect(acc: dict):
    """Login-Verbindung (schreibend moeglich) fuer die Wiederherstellung."""
    pw = crypto.decrypt(acc["password_enc"])
    if acc["ssl"]:
        imap = imaplib.IMAP4_SSL(acc["host"], acc["port"], timeout=20)
    else:
        imap = imaplib.IMAP4(acc["host"], acc["port"], timeout=20)
    imap.login(acc["username"], pw)
    return imap


def _do_restore(conn, sha: str, account: str, folder: str, uid: str) -> dict:
    """Legt eine verschwundene Mail per IMAP APPEND zurueck in ihren Ordner.

    Dies ist der einzige schreibende Zugriff auf die Quelle. Das Archiv selbst
    wird nicht veraendert; die Fundstelle wird nur als wiederhergestellt vermerkt.
    """
    acc = db.get_account_by_name(conn, account)
    if not acc:
        return {"ok": False, "msg": f"Konto „{account}“ nicht gefunden."}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT internaldate, restored_at, raw_path FROM occurrences o "
            "JOIN messages m ON m.sha256 = o.sha256 "
            "WHERE o.sha256 = %s AND o.account = %s AND o.folder = %s AND o.uid = %s",
            (sha, account, folder, uid),
        )
        occ = cur.fetchone()
    if not occ:
        return {"ok": False, "msg": "Fundstelle nicht gefunden."}
    if occ["restored_at"] is not None:
        return {"ok": False, "msg": "Diese Mail wurde bereits wiederhergestellt."}
    try:
        raw = storage.read_raw(occ["raw_path"])
    except FileNotFoundError:
        return {"ok": False, "msg": "Rohmail fehlt im Store – Wiederherstellen nicht möglich."}

    when = None
    if occ["internaldate"]:
        try:
            when = imaplib.Time2Internaldate(occ["internaldate"].timestamp())
        except Exception:  # noqa: BLE001
            when = None
    try:
        imap = _imap_connect(acc)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "msg": f"IMAP-Login fehlgeschlagen: {exc}"}
    try:
        typ, data = imap.append(f'"{folder}"', "", when, raw)
    except Exception as exc:  # noqa: BLE001
        typ, data = "NO", [str(exc).encode()]
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass
    if typ != "OK":
        detail = (data[0].decode("utf-8", "replace") if data and data[0] else "")
        return {"ok": False, "msg": f"IMAP APPEND fehlgeschlagen ({typ}) {detail}".strip()}
    db.mark_restored(conn, sha, account, folder, uid)
    log.info("Wiederhergestellt: %s nach %s/%s", sha[:12], account, folder)
    return {"ok": True, "msg": f"Mail nach {account}/{folder} zurückgelegt. "
                               f"Beim nächsten Abruf erscheint sie dort wieder."}


@app.post("/changes/restore")
def changes_restore(
    sha: str = Form(...),
    account: str = Form(...),
    folder: str = Form(...),
    uid: str = Form(...),
    back_account: str = Form(""),
    back_kind: str = Form(""),
):
    assert pool is not None
    with pool.connection() as conn:
        res = _do_restore(conn, sha, account, folder, uid)
    qs = f"account={quote(back_account)}&kind={quote(back_kind)}&msg={quote(res['msg'])}"
    return RedirectResponse(f"/changes?{qs}", status_code=303)


# --------------------------------------------------------------------------
# Einstellungen / Konten
# --------------------------------------------------------------------------

def _parse_folders(text: str):
    text = (text or "").strip()
    if not text or text.upper() == "ALL":
        return "ALL"
    parts = [p.strip() for p in text.replace("\n", ",").split(",")]
    return [p for p in parts if p]


def _parse_aliases(text: str) -> list[str]:
    """Adressen/Wildcards aus Komma-/Zeilen-/Leerzeichen-Liste, klein, dedupliziert."""
    raw = (text or "").replace("\n", ",").replace(" ", ",")
    out, seen = [], set()
    for p in raw.split(","):
        p = p.strip().lower()
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


@app.get("/settings", response_class=HTMLResponse)
def settings(request: Request, msg: str = Query("")):
    assert pool is not None
    with pool.connection() as conn:
        accounts = db.list_accounts(conn)
        poll_interval = db.get_setting(conn, "poll_interval", "300")
        cross_default = _as_bool(db.get_setting(conn, "search_cross_account", "1"))
        auth_on = auth.credentials_set(conn)
        auth_user = db.get_setting(conn, "auth_username", "") or ""
    for a in accounts:
        f = a.get("folders")
        a["folders_display"] = "ALL" if (f == "ALL" or f is None) else ", ".join(f)
        a["exclude_display"] = ", ".join(a.get("exclude_folders") or [])
        a["aliases_display"] = ", ".join(a.get("aliases") or [])
    return templates.TemplateResponse("settings.html", {
        "request": request, "accounts": accounts, "poll_interval": poll_interval,
        "cross_default": cross_default, "crypto_ok": crypto.available(),
        "auth_on": auth_on, "auth_user": auth_user,
        "msg": msg, "nav": "settings",
    })


@app.post("/settings/auth")
def settings_auth(
    username: str = Form(...),
    current_password: str = Form(""),
    new_password: str = Form(""),
    new_password2: str = Form(""),
):
    """Zugangsdaten fuers Web-UI setzen oder aendern.

    Ist bereits ein Schutz aktiv, ist das aktuelle Passwort noetig. Beim
    erstmaligen Einrichten genuegen Benutzername + neues Passwort (2x).
    """
    assert pool is not None
    username = username.strip()
    with pool.connection() as conn:
        already = auth.credentials_set(conn)
        if already:
            cur_user = db.get_setting(conn, "auth_username", "") or ""
            if not auth.check_login(conn, cur_user, current_password):
                return RedirectResponse(
                    "/settings?msg=Aktuelles+Passwort+ist+falsch", status_code=303)
        if not username:
            return RedirectResponse(
                "/settings?msg=Benutzername+fehlt", status_code=303)
        want_pw = bool(new_password) or not already
        if want_pw:
            if len(new_password) < 6:
                return RedirectResponse(
                    "/settings?msg=Passwort+zu+kurz+(mind.+6+Zeichen)", status_code=303)
            if new_password != new_password2:
                return RedirectResponse(
                    "/settings?msg=Passwoerter+stimmen+nicht+ueberein", status_code=303)
            auth.set_credentials(conn, username, new_password)
            text = "Zugangsdaten+gespeichert"
        else:
            auth.set_username(conn, username)
            text = "Benutzername+geaendert"
    return RedirectResponse(f"/settings?msg={text}", status_code=303)


@app.post("/settings/auth/disable")
def settings_auth_disable(current_password: str = Form("")):
    assert pool is not None
    with pool.connection() as conn:
        if auth.credentials_set(conn):
            cur_user = db.get_setting(conn, "auth_username", "") or ""
            if not auth.check_login(conn, cur_user, current_password):
                return RedirectResponse(
                    "/settings?msg=Aktuelles+Passwort+ist+falsch", status_code=303)
            auth.clear_credentials(conn)
    return RedirectResponse("/settings?msg=Zugriffsschutz+deaktiviert", status_code=303)


@app.post("/settings/global")
def settings_global(
    poll_interval: int = Form(300),
    search_cross_account: str = Form(""),
):
    assert pool is not None
    with pool.connection() as conn:
        db.set_setting(conn, "poll_interval", max(30, int(poll_interval)))
        db.set_setting(conn, "search_cross_account",
                       "1" if _as_bool(search_cross_account) else "0")
    return RedirectResponse("/settings?msg=Einstellungen+gespeichert", status_code=303)


@app.post("/settings/account")
def settings_account(
    id: str = Form(""),
    name: str = Form(...),
    host: str = Form(...),
    port: int = Form(993),
    ssl: str = Form(""),
    username: str = Form(...),
    address: str = Form(""),
    password: str = Form(""),
    folders: str = Form("ALL"),
    exclude_folders: str = Form(""),
    aliases: str = Form(""),
    enabled: str = Form(""),
):
    assert pool is not None
    data = {
        "name": name.strip(), "host": host.strip(), "port": int(port),
        "ssl": _as_bool(ssl), "username": username.strip(),
        "address": address.strip() or None,
        "folders": _parse_folders(folders),
        "exclude_folders": _parse_folders(exclude_folders) if exclude_folders.strip() else [],
        "aliases": _parse_aliases(aliases),
        "enabled": _as_bool(enabled),
    }
    if isinstance(data["exclude_folders"], str):  # "ALL" ergibt hier keinen Sinn
        data["exclude_folders"] = []
    with pool.connection() as conn:
        if id.strip():
            set_pw = bool(password)
            if set_pw:
                data["password_enc"] = crypto.encrypt(password)
            db.update_account(conn, int(id), data, set_password=set_pw)
            text = "Konto+aktualisiert"
        else:
            if not password:
                return RedirectResponse(
                    "/settings?msg=Passwort+fehlt+beim+Anlegen", status_code=303)
            data["password_enc"] = crypto.encrypt(password)
            db.insert_account(conn, data)
            text = "Konto+angelegt"
    return RedirectResponse(f"/settings?msg={text}", status_code=303)


@app.post("/settings/account/{account_id}/delete")
def settings_account_delete(account_id: int):
    assert pool is not None
    with pool.connection() as conn:
        db.delete_account(conn, account_id)
    return RedirectResponse("/settings?msg=Konto+geloescht", status_code=303)


@app.post("/settings/account/{account_id}/test")
def settings_account_test(account_id: int):
    assert pool is not None
    with pool.connection() as conn:
        acc = db.get_account(conn, account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="Konto nicht gefunden")
    try:
        pw = crypto.decrypt(acc["password_enc"])
        if acc["ssl"]:
            imap = imaplib.IMAP4_SSL(acc["host"], acc["port"], timeout=10)
        else:
            imap = imaplib.IMAP4(acc["host"], acc["port"], timeout=10)
        try:
            imap.login(acc["username"], pw)
            typ, _ = imap.list()
            ok = typ == "OK"
        finally:
            try:
                imap.logout()
            except Exception:  # noqa: BLE001
                pass
        return {"ok": ok, "msg": "Login erfolgreich" if ok else "Login fehlgeschlagen"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "msg": str(exc)}


@app.post("/settings/fetch-now")
def settings_fetch_now():
    """Stoesst sofort einen IMAP-Abruf an (weckt den Fetcher per NOTIFY)."""
    assert pool is not None
    with pool.connection() as conn:
        active = db.list_accounts(conn, only_enabled=True)
        if not active:
            return {"ok": False,
                    "msg": "Keine aktiven Konten – erst ein Konto anlegen/aktivieren."}
        db.request_fetch(conn)
    n = len(active)
    return {"ok": True,
            "msg": f"Sofort-Abruf für {n} aktive(s) Konto(en) angestoßen. "
                   f"Der Fetcher läuft im Hintergrund – Treffer erscheinen in der Suche."}


_reindex_lock = threading.Lock()
_reindex_status = {"running": False, "done": 0, "total": 0, "failed": 0}


def _reindex_worker():
    conn = db.connect()
    try:
        rows = db.messages_to_reindex(conn)
        _reindex_status.update(total=len(rows), done=0, failed=0)
        for row in rows:
            try:
                raw = storage.read_raw(row["raw_path"])
                meta = parsing.parse(raw)
                db.set_attachment_text(conn, row["sha256"], meta.get("attachment_text"))
                _reindex_status["done"] += 1
            except Exception:  # noqa: BLE001
                _reindex_status["failed"] += 1
                log.exception("Anhang-Reindex fehlgeschlagen fuer %s",
                              row["sha256"][:12])
    finally:
        conn.close()
        _reindex_status["running"] = False


@app.post("/settings/reindex-attachments")
def settings_reindex_attachments():
    assert pool is not None
    with _reindex_lock:
        if _reindex_status["running"]:
            return {"ok": False, "running": True,
                    "msg": f"Reindex läuft bereits "
                           f"({_reindex_status['done']}/{_reindex_status['total']})."}
        with pool.connection() as conn:
            pending = db.count_messages_to_reindex(conn)
        if pending == 0:
            return {"ok": True, "running": False,
                    "msg": "Nichts zu tun – alle Anhänge sind bereits indexiert."}
        _reindex_status.update(running=True, done=0, total=pending, failed=0)
        threading.Thread(target=_reindex_worker, daemon=True).start()
    return {"ok": True, "running": True,
            "msg": f"Anhang-Reindex für {pending} Mail(s) gestartet – läuft im Hintergrund."}


@app.get("/settings/reindex-status")
def settings_reindex_status():
    return dict(_reindex_status)


_dir_lock = threading.Lock()
_dir_status = {"running": False, "done": 0, "total": 0, "changed": 0}


def _direction_worker():
    conn = db.connect()
    try:
        from . import ingest
        res = ingest.recompute_directions(conn, status=_dir_status)
        _dir_status["changed"] = res["changed"]
    except Exception:  # noqa: BLE001
        log.exception("Richtungs-Neuberechnung fehlgeschlagen")
    finally:
        conn.close()
        _dir_status["running"] = False


@app.post("/settings/recompute-directions")
def settings_recompute_directions():
    assert pool is not None
    with _dir_lock:
        if _dir_status["running"]:
            return {"ok": False, "running": True,
                    "msg": f"Läuft bereits ({_dir_status['done']}/{_dir_status['total']})."}
        with pool.connection() as conn:
            total = db.count_occurrences(conn)
        if total == 0:
            return {"ok": True, "running": False, "msg": "Keine Nachrichten vorhanden."}
        _dir_status.update(running=True, done=0, total=total, changed=0)
        threading.Thread(target=_direction_worker, daemon=True).start()
    return {"ok": True, "running": True,
            "msg": f"Richtungen für {total} Fundstelle(n) werden neu berechnet – läuft im Hintergrund."}


@app.get("/settings/recompute-directions-status")
def settings_recompute_directions_status():
    return dict(_dir_status)


_hdr_lock = threading.Lock()
_hdr_status = {"running": False, "done": 0, "total": 0, "failed": 0}


def _headers_worker():
    conn = db.connect()
    try:
        from . import ingest
        ingest.reindex_headers(conn, status=_hdr_status)
    except Exception:  # noqa: BLE001
        log.exception("Header-Reindex fehlgeschlagen")
    finally:
        conn.close()
        _hdr_status["running"] = False


@app.post("/settings/reindex-headers")
def settings_reindex_headers():
    assert pool is not None
    with _hdr_lock:
        if _hdr_status["running"]:
            return {"ok": False, "running": True,
                    "msg": f"Läuft bereits ({_hdr_status['done']}/{_hdr_status['total']})."}
        with pool.connection() as conn:
            pending = db.count_messages_to_reindex_headers(conn)
        if pending == 0:
            return {"ok": True, "running": False,
                    "msg": "Nichts zu tun – alle Header sind bereits indexiert."}
        _hdr_status.update(running=True, done=0, total=pending, failed=0)
        threading.Thread(target=_headers_worker, daemon=True).start()
    return {"ok": True, "running": True,
            "msg": f"Header-Reindex für {pending} Mail(s) gestartet – läuft im Hintergrund."}


@app.get("/settings/reindex-headers-status")
def settings_reindex_headers_status():
    return dict(_hdr_status)


# --------------------------------------------------------------------------
# Rohdaten / Anhaenge / Health
# --------------------------------------------------------------------------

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
    return Response(content=data, media_type="message/rfc822",
                    headers={"Content-Disposition": f'attachment; filename="{sha}.eml"',
                             "X-Content-Type-Options": "nosniff"})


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
            return Response(content=payload, media_type=ctype or "application/octet-stream",
                            headers={"Content-Disposition": f'attachment; filename="{safe}"',
                                     "X-Content-Type-Options": "nosniff"})
    raise HTTPException(status_code=404, detail="Anhang nicht gefunden")


@app.get("/export")
def export_messages(
    q: str = Query(""),
    account: str = Query(""),
    direction: str = Query(""),
    folder: str = Query(""),
    date_from: str = Query("", alias="from"),
    date_to: str = Query("", alias="to"),
    asof: str = Query(""),
    fmt: str = Query("mbox"),
):
    """Exportiert alle zu den Filtern passenden Mails als mbox oder ZIP.

    Dieselben Filter wie in Suche (q/Konto/Richtung/Datum) bzw. Postfach
    (Konto/Ordner/Stand) – exportiert wird der komplette Treffersatz, nicht nur
    die aktuelle Seite. Nur lesend; der Store bleibt unberührt.
    """
    assert pool is not None
    fmt = "zip" if fmt == "zip" else "mbox"
    where, params = [], {}
    if q.strip():
        params["q"] = q
        where.append("m.fts @@ websearch_to_tsquery('german', %(q)s)")
    if date_from:
        params["from"] = date_from
        where.append("m.date_sent >= %(from)s::date")
    if date_to:
        params["to"] = date_to
        where.append("m.date_sent < (%(to)s::date + 1)")
    if asof:
        params["asof"] = asof
        where.append("m.date_sent < (%(asof)s::date + 1)")
    occ = []
    if account:
        params["account"] = account
        occ.append("o.account = %(account)s")
    if direction in ("in", "out"):
        params["direction"] = direction
        occ.append("coalesce(o.direction, 'in') = %(direction)s")
    if folder:
        params["folder"] = folder
        occ.append("o.folder = %(folder)s")
    if occ:
        where.append(
            "EXISTS (SELECT 1 FROM occurrences o WHERE o.sha256 = m.sha256 AND "
            + " AND ".join(occ) + ")"
        )
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    sql = (
        "SELECT m.sha256, m.raw_path, m.subject, m.from_addr, m.date_sent "
        f"FROM messages m{where_sql} ORDER BY m.date_sent ASC NULLS FIRST"
    )
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()

    name = "mail-archiv-export"
    if account:
        name += "-" + export.slug(account, 30)
    if folder:
        name += "-" + export.slug(folder, 30)
    name += "-" + datetime.datetime.now().strftime("%Y%m%d-%H%M")

    if fmt == "zip":
        gen, media, ext = export.zip_stream(rows), "application/zip", "zip"
    else:
        gen, media, ext = export.mbox_stream(rows), "application/mbox", "mbox"
    log.info("Export: %d Mail(s) als %s (Konto=%r Ordner=%r)",
             len(rows), ext, account or "-", folder or "-")
    return StreamingResponse(
        gen, media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{name}.{ext}"'},
    )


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
