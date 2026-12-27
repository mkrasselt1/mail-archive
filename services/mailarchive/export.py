"""Export mehrerer Mails als mbox-Datei oder ZIP aus einzelnen .eml.

Beides wird gestreamt, damit auch grosse Mengen ohne hohen Speicherbedarf und
ohne Temp-Dateien ausgeliefert werden koennen. Gelesen wird immer nur eine Mail
zur Zeit aus dem Store. Fehlt eine Rohdatei im Store, wird sie uebersprungen.

`rows` ist eine Liste von Dicts mit mindestens sha256, raw_path, subject,
from_addr, date_sent (so wie sie web.export_messages aus der DB holt).
"""
import re
import time
import zipfile

from . import storage

# mboxrd-Quoting: Zeilen, die mit beliebig vielen '>' und dann "From " beginnen,
# bekommen ein weiteres '>' vorangestellt.
_FROM_RE = re.compile(rb"(?m)^(>*)From ")
_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def slug(text: str, maxlen: int = 60) -> str:
    s = _SLUG_RE.sub("_", (text or "").strip()).strip("._-")
    return (s[:maxlen] or "ohne").rstrip("._-") or "ohne"


def _from_line(row: dict) -> bytes:
    addr = (row.get("from_addr") or "MAILER-DAEMON").strip().replace(" ", "_") or "MAILER-DAEMON"
    dt = row.get("date_sent")
    try:
        ts = dt.timestamp() if dt else time.time()
    except (AttributeError, OSError, OverflowError, ValueError):
        ts = time.time()
    return f"From {addr} {time.asctime(time.gmtime(ts))}\n".encode("utf-8", "replace")


def mbox_stream(rows):
    """Generator: ergibt eine mbox-Datei (mboxrd-Quoting) als Byte-Chunks."""
    for row in rows:
        try:
            raw = storage.read_raw(row["raw_path"])
        except FileNotFoundError:
            continue
        yield _from_line(row)
        esc = _FROM_RE.sub(rb">\1From ", raw)
        yield esc
        if not esc.endswith(b"\n"):
            yield b"\n"
        yield b"\n"  # Leerzeile trennt die Nachrichten


class _Sink:
    """Datei-artige Senke ohne tell()/seek(): zwingt zipfile in den
    nicht-suchbaren Modus (Data-Descriptors) und puffert die Bytes, die der
    Generator dann abfliessen laesst."""

    def __init__(self):
        self._buf = bytearray()

    def write(self, data) -> int:
        self._buf.extend(data)
        return len(data)

    def flush(self):
        pass

    def drain(self) -> bytes:
        data = bytes(self._buf)
        self._buf.clear()
        return data


def zip_stream(rows):
    """Generator: ergibt ein ZIP (je Mail eine .eml) als Byte-Chunks."""
    sink = _Sink()
    zf = zipfile.ZipFile(sink, "w", zipfile.ZIP_DEFLATED)
    seen: dict[str, int] = {}
    try:
        for row in rows:
            try:
                raw = storage.read_raw(row["raw_path"])
            except FileNotFoundError:
                continue
            sha = row.get("sha256") or ""
            dt = row.get("date_sent")
            date = dt.strftime("%Y-%m-%d") if dt else "ohne-datum"
            name = f"{date}_{slug(row.get('subject'))}_{sha[:8]}.eml"
            if name in seen:  # Sicherheitsnetz gegen Kollisionen
                seen[name] += 1
                name = f"{date}_{slug(row.get('subject'))}_{sha[:8]}-{seen[name]}.eml"
            else:
                seen[name] = 0
            zf.writestr(name, raw)
            chunk = sink.drain()
            if chunk:
                yield chunk
    finally:
        zf.close()
    chunk = sink.drain()
    if chunk:
        yield chunk
