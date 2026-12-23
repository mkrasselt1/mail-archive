"""SMTP-Journal: nimmt Kopien ausgehender Mails entgegen und archiviert sie.

Der eigene Mailserver (MTA) wird so konfiguriert, dass er eine Kopie jeder
ausgehenden Nachricht an diesen Dienst zustellt (z. B. Postfix always_bcc /
sender_bcc_maps oder eine Journal-/Transport-Regel). Dieser Dienst nimmt per
SMTP an und legt die Rohmail unveraendert ins Archiv.

Sicherheit: Der Empfaenger ist nicht authentifiziert. Er darf NUR im internen
Netz erreichbar sein (im Compose an 127.0.0.1 gebunden). Nicht ins Internet
stellen.
"""
import logging
import os
import threading
import time

from aiosmtpd.controller import Controller

from . import db
from .ingest import ingest_raw

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("mailarchive.journal")


class JournalHandler:
    def __init__(self, conn):
        self.conn = conn
        self.lock = threading.Lock()

    async def handle_DATA(self, server, session, envelope):
        raw = envelope.content
        if isinstance(raw, str):
            raw = raw.encode("utf-8", "replace")
        mail_from = (envelope.mail_from or "").strip()
        try:
            with self.lock:
                # Absenderadresse einem konfigurierten Konto zuordnen, sonst roh.
                mapping = db.address_to_account(self.conn)
                account = mapping.get(mail_from.lower(), mail_from or "journal")
                ingest_raw(self.conn, raw, account, "JOURNAL", "journal")
        except Exception:  # noqa: BLE001
            log.exception("Journal-Einspeichern fehlgeschlagen")
            return "451 Temporary failure, konnte nicht archivieren"
        return "250 Message accepted for archival"


def main() -> None:
    conn = db.connect()
    db.init_schema(conn)
    host = os.environ.get("JOURNAL_HOST", "0.0.0.0")
    port = int(os.environ.get("JOURNAL_PORT", "8025"))
    controller = Controller(
        JournalHandler(conn),
        hostname=host,
        port=port,
        # grosszuegiges Limit fuer Mails mit Anhaengen (Bytes); 0 = unbegrenzt
        data_size_limit=int(os.environ.get("JOURNAL_MAX_BYTES", str(50 * 1024 * 1024))),
    )
    controller.start()
    log.info("SMTP-Journal hoert auf %s:%s", host, port)
    try:
        while True:
            time.sleep(3600)
    finally:
        controller.stop()


if __name__ == "__main__":
    main()
