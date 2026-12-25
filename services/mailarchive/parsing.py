"""E-Mail-Parsing: Header, Text, Anhaenge, Thread-Berechnung.

Es wird ausschliesslich gelesen/extrahiert - nie veraendert. Die Rohbytes
bleiben als .eml unveraendert im Store; hier entsteht nur der Suchindex.
"""
import datetime
import email
import hashlib
import re
from email import policy
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser

from . import config

# Wiederholte Betreff-Praefixe (de/en): Re, Aw, Fw, Fwd, Wg, Antw ...
_RE_PREFIX = re.compile(
    r"^\s*(?:(?:re|aw|fw|fwd|wg|antw|antwort|sv|vs)\s*(?:\[\d+\])?\s*:\s*)+",
    re.IGNORECASE,
)

# Ordnernamen, die auf "gesendet/ausgehend" hindeuten.
_SENT_FOLDER_RE = re.compile(
    r"(sent|gesendet|gesendete|outbox|postausgang|ausgang)", re.IGNORECASE
)


def _normalize_address(addr: str) -> str:
    """Adresse normalisieren: klein, Plus-Adressierung (local+tag@dom) entfernt."""
    a = (addr or "").strip().lower()
    if "@" in a and "+" in a.split("@", 1)[0]:
        local, _, domain = a.partition("@")
        a = local.split("+", 1)[0] + "@" + domain
    return a


def compile_own_matcher(addresses, aliases=None):
    """Baut eine Funktion is_own(addr)->bool fuer die Richtungserkennung.

    - `addresses`: feste eigene Adressen (Konto-Adresse, Benutzername).
    - `aliases`: zusaetzliche Adressen oder Wildcard-Muster. `*` steht fuer
      beliebig viele Zeichen, `?` fuer eins, z. B. `*@meinefirma.de` (ganze
      Domain) oder `michael+*@gmail.com`. Plus-Adressierung wird zusaetzlich
      automatisch normalisiert, sodass `name+egal@dom` zu `name@dom` zaehlt.
    """
    exact: set[str] = set()
    for a in addresses or []:
        if a and a.strip():
            exact.add(a.strip().lower())
            exact.add(_normalize_address(a))
    regexes = []
    for pat in aliases or []:
        p = (pat or "").strip().lower()
        if not p:
            continue
        if "*" in p or "?" in p:
            rx = "^" + re.escape(p).replace(r"\*", ".*").replace(r"\?", ".") + "$"
            regexes.append(re.compile(rx))
        else:
            exact.add(p)
            exact.add(_normalize_address(p))

    def is_own(addr: str) -> bool:
        raw = (addr or "").strip().lower()
        if not raw:
            return False
        norm = _normalize_address(raw)
        if raw in exact or norm in exact:
            return True
        return any(r.match(raw) or r.match(norm) for r in regexes)

    return is_own


def classify_direction(from_addr, folder, own, source) -> str:
    """'out' (ausgehend) oder 'in' (eingehend) fuer eine Fundstelle.

    - Journal-Kopien sind immer ausgehend.
    - Stammt die Mail von einer eigenen Adresse/Alias/Wildcard -> ausgehend.
    - Liegt sie in einem Gesendet-Ordner -> ausgehend.
    - Sonst eingehend.

    `own` darf eine Menge fester Adressen oder eine is_own-Funktion
    (siehe compile_own_matcher) sein.
    """
    if source == "journal":
        return "out"
    fa = (from_addr or "").strip().lower()
    if fa:
        if callable(own):
            if own(fa):
                return "out"
        elif own and fa in own:
            return "out"
    if folder and _SENT_FOLDER_RE.search(folder):
        return "out"
    return "in"


def _ids(value: str | None) -> list[str]:
    """Alle <...> Message-IDs aus einem Header extrahieren."""
    if not value:
        return []
    found = re.findall(r"<([^<>]+)>", value)
    if found:
        return [f.strip() for f in found]
    v = value.strip()
    return [v] if v else []


def _first_id(value: str | None) -> str | None:
    ids = _ids(value)
    return ids[0] if ids else None


def normalize_subject(subject: str | None) -> str:
    s = subject or ""
    prev = None
    while prev != s:
        prev = s
        s = _RE_PREFIX.sub("", s)
    return re.sub(r"\s+", " ", s).strip().lower()


class _HTMLToText(HTMLParser):
    def __init__(self):
        super().__init__()
        self._parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in ("br", "p", "div", "tr", "li", "h1", "h2", "h3"):
            self._parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self._parts.append(data)

    def text(self) -> str:
        return re.sub(r"\n{3,}", "\n\n", "".join(self._parts)).strip()


def html_to_text(html: str) -> str:
    parser = _HTMLToText()
    try:
        parser.feed(html)
    except Exception:
        return re.sub(r"<[^>]+>", " ", html)
    return parser.text()


def _part_text(part) -> str:
    try:
        return part.get_content()
    except Exception:
        payload = part.get_payload(decode=True)
        if payload is None:
            return ""
        charset = part.get_content_charset() or "utf-8"
        return payload.decode(charset, "replace")


def _is_attachment(part) -> bool:
    disp = (part.get_content_disposition() or "").lower()
    if disp == "attachment":
        return True
    if part.get_filename() and disp != "inline":
        return True
    return False


def iter_attachments(msg):
    """Liefert (index, part, filename, content_type) fuer jeden Anhang.

    Die Reihenfolge ist deterministisch (walk-Reihenfolge), damit der
    Index zwischen Anzeige und Download-Route stabil bleibt.
    """
    idx = 0
    for part in msg.walk():
        if part.is_multipart():
            continue
        if _is_attachment(part):
            yield idx, part, part.get_filename(), part.get_content_type()
            idx += 1


def extract_body_text(msg) -> str:
    texts: list[str] = []
    htmls: list[str] = []
    for part in msg.walk():
        if part.is_multipart() or _is_attachment(part):
            continue
        ctype = part.get_content_type()
        if ctype == "text/plain":
            texts.append(_part_text(part))
        elif ctype == "text/html":
            htmls.append(_part_text(part))
    if texts:
        body = "\n".join(t for t in texts if t)
    elif htmls:
        body = html_to_text("\n".join(h for h in htmls if h))
    else:
        body = ""
    body = _strip_control(body)
    if len(body) > config.MAX_BODY_CHARS:
        body = body[: config.MAX_BODY_CHARS]
    return body


# C0-Steuerzeichen ausser Tab (09), LF (0A), CR (0D). Vor allem NUL (0x00)
# muss raus: PostgreSQL erlaubt keine NUL-Bytes in text-Feldern.
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _strip_control(text: str) -> str:
    return _CTRL_RE.sub("", text) if text else text


def _collapse_ws(text: str) -> str:
    text = _strip_control(text)
    return re.sub(r"[ \t]+", " ", re.sub(r"\n{3,}", "\n\n", text)).strip()


def _pdf_to_text(data: bytes) -> str:
    try:
        import io
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        parts = []
        for page in reader.pages:
            try:
                parts.append(page.extract_text() or "")
            except Exception:  # noqa: BLE001
                continue
        return "\n".join(parts)
    except Exception:  # noqa: BLE001
        return ""


# Welche OOXML-Teile Text enthalten (Word/Excel/PowerPoint).
_OOXML_PARTS = re.compile(
    r"^(word/(document|header\d*|footer\d*|footnotes|endnotes)\.xml"
    r"|xl/sharedStrings\.xml"
    r"|ppt/(slides|notesSlides)/[^/]+\.xml)$"
)


def _ooxml_to_text(data: bytes) -> str:
    try:
        import io
        import zipfile
        out = []
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for name in z.namelist():
                if not _OOXML_PARTS.match(name):
                    continue
                try:
                    xml = z.read(name).decode("utf-8", "replace")
                except Exception:  # noqa: BLE001
                    continue
                # Absatz-/Zeilen-Tags zu Umbruechen, restliche Tags entfernen.
                xml = re.sub(r"<(w:p|a:p|w:br|a:br|w:tab)\b[^>]*>", "\n", xml)
                out.append(re.sub(r"<[^>]+>", " ", xml))
        return _collapse_ws("\n".join(out))
    except Exception:  # noqa: BLE001
        return ""


def _text_to_text(data: bytes, part) -> str:
    charset = part.get_content_charset() or "utf-8"
    try:
        return data.decode(charset, "replace")
    except Exception:  # noqa: BLE001
        return data.decode("utf-8", "replace")


def _extract_one(filename: str, ctype: str, part) -> str:
    """Text eines einzelnen Anhangs je nach Typ extrahieren (best effort)."""
    try:
        data = part.get_payload(decode=True) or b""
    except Exception:  # noqa: BLE001
        return ""
    if not data or len(data) > config.MAX_ATTACH_BYTES:
        return ""
    name = (filename or "").lower()
    ctype = (ctype or "").lower()
    if ctype == "application/pdf" or name.endswith(".pdf"):
        return _pdf_to_text(data)
    if ("openxmlformats-officedocument" in ctype
            or name.endswith((".docx", ".xlsx", ".pptx"))):
        return _ooxml_to_text(data)
    if ctype.startswith("text/") or name.endswith(
            (".txt", ".csv", ".md", ".log", ".json", ".xml", ".html", ".htm")):
        txt = _text_to_text(data, part)
        if name.endswith((".html", ".htm")) or ctype == "text/html":
            txt = html_to_text(txt)
        return txt
    return ""


def extract_attachment_text(msg) -> str:
    """Durchsuchbaren Text aus allen Anhaengen zusammenfuehren (gedeckelt).

    PDF (pypdf), Office-OOXML (docx/xlsx/pptx) und Text-Anhaenge werden
    unterstuetzt; andere Typen (Bilder, Altformate) werden uebersprungen.
    Fehler bei einem Anhang beeintraechtigen das Einspeichern nie.
    """
    chunks: list[str] = []
    total = 0
    for _idx, part, filename, ctype in iter_attachments(msg):
        text = _extract_one(filename, ctype, part)
        if not text:
            continue
        if filename:
            chunks.append(f"[{filename}]")
        chunks.append(text)
        total += len(text)
        if total >= config.MAX_ATTACH_CHARS:
            break
    combined = _collapse_ws("\n".join(chunks))
    if len(combined) > config.MAX_ATTACH_CHARS:
        combined = combined[: config.MAX_ATTACH_CHARS]
    return combined


def flatten_headers(items) -> str:
    """Header-Paare als 'Key: Value'-Zeilen zusammenfuehren (fuer den Index)."""
    lines = []
    for k, v in items or []:
        line = f"{k}: {v}"
        lines.append(line)
    text = _strip_control("\n".join(lines))
    if len(text) > config.MAX_HEADER_CHARS:
        text = text[: config.MAX_HEADER_CHARS]
    return text


def extract_headers_text(raw: bytes) -> str:
    """Nur die Rohheader einer Mail flach extrahieren (ohne Body/Anhang-Arbeit)."""
    try:
        msg = email.message_from_bytes(raw, policy=policy.default)
        return flatten_headers([(k, str(v)) for k, v in msg.items()])
    except Exception:  # noqa: BLE001
        return ""


def _parse_date(value: str | None):
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
    except Exception:
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def compute_thread_id(message_id, in_reply_to, references, subject) -> str | None:
    """Thread-Schluessel. References[0] ist i. d. R. die Wurzel-ID eines Threads;
    Antworten teilen dieselbe Wurzel wie die Ursprungsmail (deren eigene ID)."""
    if references:
        return references[0]
    if in_reply_to:
        return in_reply_to
    if message_id:
        return message_id
    ns = normalize_subject(subject)
    if ns:
        return "subj:" + hashlib.sha1(ns.encode("utf-8")).hexdigest()
    return None


def parse(raw: bytes) -> dict:
    """Rohmail parsen und Metadaten fuer Index/Anzeige liefern."""
    msg = email.message_from_bytes(raw, policy=policy.default)

    message_id = _first_id(msg.get("Message-ID"))
    in_reply_to = _first_id(msg.get("In-Reply-To"))
    references = _ids(msg.get("References"))

    from_pairs = getaddresses([str(msg.get("From", ""))])
    from_name, from_addr = (from_pairs[0] if from_pairs else ("", ""))
    to_addrs = ", ".join(
        a for _, a in getaddresses([str(msg.get("To", ""))]) if a
    )
    cc_addrs = ", ".join(
        a for _, a in getaddresses([str(msg.get("Cc", ""))]) if a
    )

    attachments = list(iter_attachments(msg))
    attachment_names = ", ".join(fn for _, _, fn, _ in attachments if fn)

    subject = str(msg.get("Subject", "")) or None

    headers = [[k, str(v)] for k, v in msg.items()]

    thread_id = compute_thread_id(message_id, in_reply_to, references, subject)

    return {
        "message_id": message_id,
        "thread_id": thread_id,
        "subject": subject,
        "from_addr": from_addr or None,
        "from_name": from_name or None,
        "to_addrs": to_addrs or None,
        "cc_addrs": cc_addrs or None,
        "date_sent": _parse_date(msg.get("Date")),
        "has_attachments": bool(attachments),
        "attachment_names": attachment_names or None,
        "body_text": extract_body_text(msg),
        "attachment_text": (extract_attachment_text(msg) or None) if attachments else None,
        "headers_text": flatten_headers(headers) or None,
        "headers": headers,
    }
