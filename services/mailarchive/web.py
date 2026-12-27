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
import time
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

from . import auth, config, crypto, db, export, parsing, retention, storage

logging.basicConfig(level=config.resolve_log_level())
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
    auth.bootstrap(boot)  # Erst-Admin aus ENV/Alt-Login anlegen (einmalig)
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

# Angezeigte Version: beim Build gestempelt (APP_VERSION aus dem Git-Tag),
# sonst Fallback auf die im Paket hinterlegte Version.
from . import __version__ as _PKG_VERSION  # noqa: E402
_raw_version = (os.environ.get("APP_VERSION") or _PKG_VERSION).strip()
# Genau ein fuehrendes "v" vor einer Zahl (git-Tag liefert z.B. schon "v1.1.1",
# __version__ dagegen "1.1.1"); Werte wie "dev" bleiben unveraendert.
APP_VERSION = ("v" + _raw_version) if _raw_version[:1].isdigit() else _raw_version
templates.env.globals["app_version"] = APP_VERSION


# --------------------------------------------------------------------------
# Zugriffsschutz (Login)
# --------------------------------------------------------------------------

# Offen erreichbar: Login/Logout, Health-Check und statische Dateien (CSS).
_PUBLIC_PATHS = {"/login", "/logout", "/healthz"}
_PUBLIC_PREFIXES = ("/static/",)
# Nur fuer Admins: Konten-/Benutzerverwaltung und Wartungsjobs.
_ADMIN_PREFIXES = ("/settings",)

# Secure-Flag am Session-Cookie: hinter einem HTTPS-Reverse-Proxy COOKIE_SECURE=1
# setzen, damit das Cookie nur verschluesselt uebertragen wird.
_COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "").strip().lower() in (
    "1", "true", "on", "yes", "ja")

# Brute-Force-Schutz beim Login (pro Client-IP). Hinter einem Reverse-Proxy
# liefert uvicorn --proxy-headers die echte Client-IP (FORWARDED_ALLOW_IPS).
_login_guard = auth.LoginGuard()

# Sicherheits-Header fuer alle Antworten (Clickjacking-, Sniffing-, XSS-Schutz).
# CSP erlaubt eigene Ressourcen; 'unsafe-inline' nur, weil die Templates Inline-
# Styles/Skripte nutzen - externe Skript-Quellen bleiben blockiert.
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; "
        "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; "
        "frame-ancestors 'none'"
    ),
}


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _safe_next(nxt: str) -> str:
    """Nur lokale Pfade als Weiterleitungsziel zulassen (kein Open-Redirect)."""
    if not nxt or not nxt.startswith("/") or nxt.startswith("//"):
        return "/"
    return nxt


def _auth_context(token: str | None) -> dict:
    """Synchron (laeuft im Threadpool): Zugriffsschutz-Status + angemeldeter
    Benutzer-Datensatz (dict) oder None."""
    assert pool is not None
    with pool.connection() as conn:
        if not auth.protection_on(conn):
            return {"configured": False, "user": None}
        secret = auth.session_secret(conn)
        username = auth.read_cookie(secret, token)
        user = db.get_user(conn, username) if username else None
    return {"configured": True, "user": user}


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
    # Admin-geschuetzte Bereiche: eingeschraenkte Benutzer fliegen zurueck zur Suche.
    if (ctx["user"] and not auth.is_admin(ctx["user"])
            and any(path == p or path.startswith(p + "/") or path.startswith(p)
                    for p in _ADMIN_PREFIXES)):
        return RedirectResponse("/", status_code=303)
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Setzt Sicherheits-Header auf jede Antwort (auch Redirects/Fehler)."""
    resp = await call_next(request)
    for key, val in _SECURITY_HEADERS.items():
        resp.headers.setdefault(key, val)
    if _COOKIE_SECURE:  # nur sinnvoll, wenn das UI wirklich per HTTPS laeuft
        resp.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return resp


# -- Zugriffs-Helfer (werden in den Ansichten benutzt) --------------------

def _user(request: Request) -> dict | None:
    return getattr(request.state, "user", None)


def _is_admin(request: Request) -> bool:
    return auth.is_admin(_user(request))


def _allowed(conn, request: Request) -> list[str] | None:
    """Erlaubte Kontonamen fuer den aktuellen Request. None = alle."""
    return auth.allowed_accounts(conn, _user(request))


def _limit_accounts(accounts: list[str], allowed: list[str] | None) -> list[str]:
    if allowed is None:
        return accounts
    allow = set(allowed)
    return [a for a in accounts if a in allow]


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = Query("/"), error: str = Query(""),
               locked: str = Query("")):
    assert pool is not None
    with pool.connection() as conn:
        if not auth.protection_on(conn):
            return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse("login.html", {
        "request": request, "next": _safe_next(next), "error": bool(error),
        "locked": locked if locked.isdigit() else "", "nav": "",
    })


@app.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form("/"),
):
    assert pool is not None
    ip = _client_ip(request)
    wait = _login_guard.retry_after(ip)
    if wait:  # IP wegen zu vieler Fehlversuche gesperrt
        return RedirectResponse(
            f"/login?locked={wait}&next={quote(_safe_next(next), safe='')}",
            status_code=303)
    password = password[:1024]  # DoS-Schutz: kein pbkdf2 auf Riesen-Eingaben
    with pool.connection() as conn:
        if not auth.protection_on(conn):
            return RedirectResponse("/", status_code=303)
        user = auth.check_login(conn, username, password)
        secret = auth.session_secret(conn) if user else None
    if not user:
        _login_guard.record_fail(ip)
        time.sleep(0.4)  # Passwort-Raten zusaetzlich ausbremsen
        return RedirectResponse(
            f"/login?error=1&next={quote(_safe_next(next), safe='')}", status_code=303)
    _login_guard.record_success(ip)
    resp = RedirectResponse(_safe_next(next), status_code=303)
    resp.set_cookie(
        auth.COOKIE, auth.make_cookie(secret, user["username"]),
        max_age=auth.MAX_AGE, httponly=True, samesite="lax", path="/",
        secure=_COOKIE_SECURE,
    )
    return resp


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(auth.COOKIE, path="/", samesite="lax", secure=_COOKIE_SECURE)
    return resp


@app.get("/me", response_class=HTMLResponse)
def me_form(request: Request, msg: str = Query("")):
    """Eigenes Konto: Passwort aendern (fuer alle angemeldeten Benutzer)."""
    user = _user(request)
    if not user:  # Schutz aus -> kein eigenes Konto
        return RedirectResponse("/", status_code=303)
    with pool.connection() as conn:
        accounts = db.user_account_names(conn, user["id"]) if not auth.is_admin(user) else None
    return templates.TemplateResponse("me.html", {
        "request": request, "me": user, "my_accounts": accounts,
        "msg": msg, "nav": "",
    })


@app.post("/me/password")
def me_password(
    request: Request,
    current_password: str = Form(""),
    new_password: str = Form(""),
    new_password2: str = Form(""),
):
    user = _user(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    assert pool is not None
    with pool.connection() as conn:
        if not auth.check_login(conn, user["username"], current_password):
            return RedirectResponse("/me?msg=Aktuelles+Passwort+ist+falsch", status_code=303)
        if len(new_password) < 6:
            return RedirectResponse(
                "/me?msg=Passwort+zu+kurz+(mind.+6+Zeichen)", status_code=303)
        if new_password != new_password2:
            return RedirectResponse(
                "/me?msg=Passwoerter+stimmen+nicht+ueberein", status_code=303)
        db.set_user_password(conn, user["id"], auth.hash_password(new_password))
    return RedirectResponse("/me?msg=Passwort+geaendert", status_code=303)


# --------------------------------------------------------------------------
# Hilfsfunktionen
# --------------------------------------------------------------------------

def _occurrences(conn, sha_list, allowed: list[str] | None = None):
    if not sha_list:
        return {}
    sql = ("SELECT sha256, account, folder, source, uid, direction, internaldate "
           "FROM occurrences WHERE sha256 = ANY(%(shas)s)")
    params: dict = {"shas": sha_list}
    if allowed is not None:  # Fundstellen fremder Konten nicht anzeigen
        sql += " AND account = ANY(%(allowed)s)"
        params["allowed"] = list(allowed)
    sql += " ORDER BY account, folder"
    with conn.cursor() as cur:
        cur.execute(sql, params)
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
        allowed = _allowed(conn, request)
        accounts = _limit_accounts(_distinct_accounts(conn), allowed)
        if allowed is not None and account and account not in allowed:
            account = ""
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
        if allowed is not None:
            params["allowed"] = allowed
            occ.append("o.account = ANY(%(allowed)s)")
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
            if allowed is None:
                cur.execute("SELECT count(*) AS c FROM messages")
                stat_messages = cur.fetchone()["c"]
                cur.execute("SELECT count(*) AS c FROM occurrences")
                stat_occ = cur.fetchone()["c"]
            else:
                cur.execute(
                    "SELECT count(DISTINCT sha256) AS c FROM occurrences "
                    "WHERE account = ANY(%s)", (allowed,))
                stat_messages = cur.fetchone()["c"]
                cur.execute(
                    "SELECT count(*) AS c FROM occurrences WHERE account = ANY(%s)",
                    (allowed,))
                stat_occ = cur.fetchone()["c"]

        occmap = _occurrences(conn, [r["sha256"] for r in rows], allowed)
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
        allowed = _allowed(conn, request)
        where = ["thread_id = %(id)s"]
        params: dict = {"id": id}
        if allowed is not None:  # nur Mails sichtbar, die in erlaubten Konten liegen
            where.append(
                "EXISTS (SELECT 1 FROM occurrences o WHERE o.sha256 = messages.sha256 "
                "AND o.account = ANY(%(allowed)s))")
            params["allowed"] = allowed
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT sha256, message_id, thread_id, subject, from_addr, from_name,
                       to_addrs, cc_addrs, date_sent, has_attachments, size_bytes, body_text
                FROM messages WHERE {" AND ".join(where)}
                ORDER BY date_sent ASC NULLS FIRST, created_at ASC
                """,
                params,
            )
            rows = cur.fetchall()
        if not rows:
            raise HTTPException(status_code=404, detail="Thread nicht gefunden")
        occmap = _occurrences(conn, [r["sha256"] for r in rows], allowed)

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
        allowed = _allowed(conn, request)
        if allowed is not None and not db.sha_in_accounts(conn, sha, allowed):
            raise HTTPException(status_code=404, detail="Nachricht nicht gefunden")
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM messages WHERE sha256 = %s", (sha,))
            msg = cur.fetchone()
        if not msg:
            raise HTTPException(status_code=404, detail="Nachricht nicht gefunden")
        occ = _occurrences(conn, [sha], allowed).get(sha, [])
        history = db.message_history(conn, sha, allowed)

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
        allowed = _allowed(conn, request)
        accounts = _limit_accounts(_distinct_accounts(conn), allowed)
        if allowed is not None and account and account not in allowed:
            account = ""  # Kein Zugriff auf fremde Konten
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
        allowed = _allowed(conn, request)
        accounts = _limit_accounts(_distinct_accounts(conn), allowed)
        if allowed is not None and account and account not in allowed:
            account = ""
        where = ["m.date_sent IS NOT NULL"]
        params = {"gran": gran}
        if allowed is not None:
            params["allowed"] = allowed
            where.append("o.account = ANY(%(allowed)s)")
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
        allowed = _allowed(conn, request)
        accounts = _limit_accounts(_distinct_accounts(conn), allowed)
        if allowed is not None and account and account not in allowed:
            account = ""
        counts = db.count_source_changes(conn, account, allowed=allowed)
        rows = db.source_changes(conn, account, kind, PAGE_SIZE, offset, allowed=allowed)
        runs = db.list_fetch_runs(conn, 10) if _is_admin(request) else []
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
        "can_restore": _is_admin(request),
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
    request: Request,
    sha: str = Form(...),
    account: str = Form(...),
    folder: str = Form(...),
    uid: str = Form(...),
    back_account: str = Form(""),
    back_kind: str = Form(""),
):
    assert pool is not None
    # Wiederherstellen schreibt auf den Mailserver -> nur Admins.
    if request.state.auth_on and not _is_admin(request):
        raise HTTPException(status_code=403, detail="Nur Admins dürfen wiederherstellen.")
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
        users = db.list_users(conn)
        all_accounts = _distinct_accounts(conn)
    for a in accounts:
        f = a.get("folders")
        a["folders_display"] = "ALL" if (f == "ALL" or f is None) else ", ".join(f)
        a["exclude_display"] = ", ".join(a.get("exclude_folders") or [])
        a["aliases_display"] = ", ".join(a.get("aliases") or [])
    return templates.TemplateResponse("settings.html", {
        "request": request, "accounts": accounts, "poll_interval": poll_interval,
        "cross_default": cross_default, "crypto_ok": crypto.available(),
        "users": users, "all_accounts": all_accounts, "me": _user(request),
        "msg": msg, "nav": "settings",
    })


def _redir_users(text: str):
    return RedirectResponse(f"/settings?msg={quote(text)}#users", status_code=303)


@app.post("/settings/users")
def settings_users_create(
    username: str = Form(...),
    password: str = Form(...),
    role: str = Form("user"),
    accounts: list[str] = Form(default=[]),
):
    """Neuen Benutzer anlegen (nur Admins; per Middleware abgesichert)."""
    assert pool is not None
    username = username.strip()
    role = "admin" if role == "admin" else "user"
    if not username:
        return _redir_users("Benutzername fehlt")
    if len(password) < 6:
        return _redir_users("Passwort zu kurz (mind. 6 Zeichen)")
    with pool.connection() as conn:
        if db.get_user(conn, username):
            return _redir_users(f"Benutzer „{username}“ gibt es schon")
        uid = db.create_user(conn, username, auth.hash_password(password), role)
        if role != "admin":
            db.set_user_accounts(conn, uid, accounts)
    return _redir_users(f"Benutzer „{username}“ angelegt")


@app.post("/settings/users/{uid}")
def settings_users_update(
    uid: int,
    role: str = Form("user"),
    new_password: str = Form(""),
    accounts: list[str] = Form(default=[]),
):
    """Rolle, Kontenzuordnung und optional das Passwort eines Benutzers aendern."""
    assert pool is not None
    role = "admin" if role == "admin" else "user"
    with pool.connection() as conn:
        u = db.get_user_by_id(conn, uid)
        if not u:
            return _redir_users("Benutzer nicht gefunden")
        # Letzten Admin nicht zum normalen Benutzer herabstufen (Aussperrschutz).
        if u["role"] == "admin" and role != "admin" and db.count_admins(conn) <= 1:
            return _redir_users("Der letzte Admin kann nicht herabgestuft werden")
        if new_password:
            if len(new_password) < 6:
                return _redir_users("Passwort zu kurz (mind. 6 Zeichen)")
            db.set_user_password(conn, uid, auth.hash_password(new_password))
        db.set_user_role(conn, uid, role)
        db.set_user_accounts(conn, uid, [] if role == "admin" else accounts)
    return _redir_users(f"Benutzer „{u['username']}“ gespeichert")


@app.post("/settings/users/{uid}/delete")
def settings_users_delete(uid: int):
    assert pool is not None
    with pool.connection() as conn:
        u = db.get_user_by_id(conn, uid)
        if not u:
            return _redir_users("Benutzer nicht gefunden")
        if u["role"] == "admin" and db.count_admins(conn) <= 1:
            return _redir_users("Der letzte Admin kann nicht geloescht werden")
        db.delete_user(conn, uid)
    return _redir_users(f"Benutzer „{u['username']}“ geloescht")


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
    retention_source: str = Form(""),
    retention_archive: str = Form(""),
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
        "retention_source": retention_source.strip() or None,
        "retention_archive": retention_archive.strip() or None,
        "enabled": _as_bool(enabled),
    }
    if isinstance(data["exclude_folders"], str):  # "ALL" ergibt hier keinen Sinn
        data["exclude_folders"] = []
    # Retention-Dauern pruefen (leer = aus; sonst z. B. 2y / 18m / 90d / 4w).
    for key, label in (("retention_source", "Quelle"), ("retention_archive", "Archiv")):
        if data[key] and retention.parse_duration(data[key]) is None:
            return RedirectResponse(
                f"/settings?msg=Ung%C3%BCltige+Aufbewahrung+({label})+-+z.+B.+2y,+18m,+90d",
                status_code=303)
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
def raw(request: Request, sha: str):
    assert pool is not None
    with pool.connection() as conn:
        allowed = _allowed(conn, request)
        if allowed is not None and not db.sha_in_accounts(conn, sha, allowed):
            raise HTTPException(status_code=404, detail="Nicht gefunden")
        with conn.cursor() as cur:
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
def attachment(request: Request, sha: str, idx: int):
    assert pool is not None
    with pool.connection() as conn:
        allowed = _allowed(conn, request)
        if allowed is not None and not db.sha_in_accounts(conn, sha, allowed):
            raise HTTPException(status_code=404, detail="Nicht gefunden")
        with conn.cursor() as cur:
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
            # Dateinamen gegen Header-Injection saeubern (Anfuehrungszeichen/Zeilen).
            safe = (filename or f"anhang-{idx}").replace('"', "").replace(
                "\r", "").replace("\n", "")
            # Inline-renderbare, skriptfaehige Typen nie mit Originaltyp ausliefern
            # (zusaetzlich zu Content-Disposition: attachment + nosniff).
            served = (ctype or "application/octet-stream").lower()
            if (served.startswith("text/html") or "javascript" in served
                    or "xml" in served):
                served = "application/octet-stream"
            return Response(content=payload, media_type=served,
                            headers={"Content-Disposition": f'attachment; filename="{safe}"',
                                     "X-Content-Type-Options": "nosniff"})
    raise HTTPException(status_code=404, detail="Anhang nicht gefunden")


@app.get("/export")
def export_messages(
    request: Request,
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
    die aktuelle Seite. Nur lesend; der Store bleibt unberührt. Eingeschraenkte
    Benutzer exportieren nur ihre erlaubten Konten.
    """
    assert pool is not None
    fmt = "zip" if fmt == "zip" else "mbox"
    with pool.connection() as conn:
        allowed = _allowed(conn, request)
    if allowed is not None and account and account not in allowed:
        account = ""
    where, params = [], {}
    if allowed is not None:
        params["allowed"] = allowed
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
    if allowed is not None:
        occ.append("o.account = ANY(%(allowed)s)")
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
        return {"status": "ok", "version": APP_VERSION}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=str(exc))
