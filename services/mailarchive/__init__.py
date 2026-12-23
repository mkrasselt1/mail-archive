"""mailarchive - Docker-basiertes Multi-Account Mail-Backup/Archiv.

Dienste (jeweils eigener Entry-Point, siehe docker-compose.yml):
  - mailarchive.fetcher : IMAP-Polling (read-only) mehrerer Konten
  - mailarchive.journal : SMTP-Empfaenger fuer ausgehende Mail-Kopien
  - mailarchive.web     : Web-UI mit Volltextsuche und Thread-/Verlaufsansicht
"""

__version__ = "1.0.0"
