# Mail-Archiv

Docker-basiertes Backup/Archiv für **mehrere Mail-Konten** mit **Volltextsuche**,
**Deduplizierung** und **Thread-/Verlaufsansicht**. Rein lesend – es wird nichts
bearbeitet, nur archiviert und durchsuchbar gemacht.

Erfasst wird auf **zwei** Wegen gleichzeitig:

1. **IMAP-Polling** (`fetcher`) – holt in regelmäßigen Abständen alle Ordner
   aller konfigurierten Konten ab. Postfächer werden nur mit `EXAMINE`
   (read-only) geöffnet: es werden **keine** Flags gesetzt, nichts verschoben
   oder gelöscht.
2. **SMTP-Journal** (`journal`) – nimmt Kopien **ausgehender** Mails direkt beim
   Versand entgegen (wie bei mailpiler), falls du deinen Mailserver so
   konfigurierst. Optional.

## Konzept

- **Store = Quelle der Wahrheit.** Jede Rohmail wird unverändert als `.eml`
  unter ihrem SHA‑256 abgelegt (`/data/store/ab/cd/<sha256>.eml`). Dadurch:
  - **Dedup:** Byte-identische Kopien (z. B. dieselbe Mail aus „Alle Nachrichten“
    und „INBOX“, oder beim erneuten Polling) landen nur **einmal** im Store.
  - **Varianten bleiben erhalten:** Weicht eine Fassung derselben Message-ID
    auch nur um ein Byte ab (z. B. die *gesendete* vs. die *empfangene* Version
    mit zusätzlichen Zustell-Headern), ist der Hash anders → sie wird als
    **eigener Eintrag** gespeichert. Im Verlauf werden solche Fassungen als
    „Variante“ markiert. So sind „alle Varianten einzeln“ sichtbar.
- **Fundstellen (`occurrences`).** Zu jeder Mail wird festgehalten, **wo** sie
  gefunden wurde (Konto / Ordner / Quelle `imap`|`journal`). Im UI steht z. B.
  `eric-gmail/INBOX` und `arbeit/Gesendet` als Badge an der Nachricht.
- **Verlauf (Threads).** Nachrichten werden über `References` / `In-Reply-To`
  zu Threads gruppiert und chronologisch dargestellt.
- **PostgreSQL** hält Metadaten + Volltext-Index (deutsches Wörterbuch mit
  Stemming, gewichtet: Betreff > Adressen > Anhangsnamen > Text).

## Komponenten

| Dienst    | Aufgabe                                           | Port (lokal)        |
|-----------|---------------------------------------------------|---------------------|
| `db`      | PostgreSQL 16 (Metadaten + FTS)                   | –                   |
| `fetcher` | IMAP-Polling, read-only, inkrementell             | –                   |
| `journal` | SMTP-Empfänger für ausgehende Kopien              | `127.0.0.1:8025`    |
| `web`     | Such-UI, Thread-/Verlaufsansicht (Store read-only)| `127.0.0.1:8080`    |

Alle drei Python-Dienste laufen aus **einem** Image (`services/`), nur mit
unterschiedlichem Startbefehl.

## Schnellstart

Voraussetzung: Docker + Docker Compose.

```powershell
# 1. Konfiguration anlegen
copy .env.example .env
copy config\accounts.example.yml config\accounts.yml
```

```powershell
# 2. .env und config\accounts.yml bearbeiten (Konten, Passwörter)
notepad .env
notepad config\accounts.yml
```

```powershell
# 3. Starten
docker compose up -d --build
```

```powershell
# 4. Logs des Fetchers ansehen
docker compose logs -f fetcher
```

Danach die Oberfläche öffnen: <http://127.0.0.1:8080>

Der erste Durchlauf lädt je nach Postfachgröße eine Weile. Folgende Durchläufe
sind inkrementell (nur neue UIDs).

## Konten konfigurieren (`config/accounts.yml`)

```yaml
poll_interval: 300          # Sekunden zwischen den Durchläufen
accounts:
  - name: eric-gmail        # eindeutiger Anzeigename
    host: imap.gmail.com
    port: 993
    ssl: true
    username: adresse@googlemail.com
    password_env: IMAP_ERIC_GMAIL   # Passwort steht in .env unter diesem Namen
    folders: ["ALL"]        # ALL = alle Ordner, oder Liste wie ["INBOX","Gesendet"]
    exclude_folders: ["[Gmail]/Spam", "[Gmail]/Papierkorb"]
```

- **Passwörter** gehören in `.env` (Variablenname = `password_env`), nicht in die
  YAML. Für Gmail/Google ein **App-Passwort** erzeugen (2FA erforderlich).
- `folders: ["ALL"]` listet alle wählbaren Ordner automatisch.
- Für Gmail empfiehlt sich, `[Gmail]/Alle Nachrichten` **auszuschließen** oder nur
  diesen Ordner zu nehmen – sonst wird viel doppelt geholt (die Dedup fängt es
  zwar ab, kostet aber Zeit).

Änderungen an `accounts.yml` werden beim nächsten Durchlauf automatisch gelesen
(kein Neustart nötig).

## Ausgehende Mails: SMTP-Journal einrichten (optional)

Der `journal`-Dienst lauscht auf `127.0.0.1:8025` und archiviert jede Mail, die
er per SMTP bekommt. Du konfigurierst deinen Mailserver so, dass er eine Kopie
jeder **ausgehenden** Nachricht dorthin schickt. Beispiele:

**Postfix** – stille Blind-Kopie aller gesendeten Mails an eine Journal-Adresse,
die an diesen Dienst zugestellt wird (`main.cf`):

```
always_bcc = journal@archive.local
```

und in `transport_maps` / `master.cf` einen Transport, der `archive.local` per
SMTP an `127.0.0.1:8025` relayed. Alternativ `sender_bcc_maps`, wenn nur
bestimmte Absender archiviert werden sollen.

**Testen** (Mail von Hand einliefern):

```powershell
docker compose exec journal python -c "import smtplib; s=smtplib.SMTP('127.0.0.1',8025); s.sendmail('test@local',['a@b'],b'Subject: Test\r\n\r\nHallo'); s.quit()"
```

> **Sicherheit:** Das Journal ist **nicht authentifiziert** und im Compose
> bewusst nur an `127.0.0.1` gebunden. Niemals offen ins Internet stellen.

Wenn du das Journal nicht brauchst, kannst du den Dienst weglassen:
`docker compose up -d db fetcher web`.

## Bedienung (Web-UI)

- **Suche:** Volltext über Betreff, Absender/Empfänger, Text und Anhangsnamen
  (deutsches Stemming, `websearch`-Syntax: `rechnung -storno "exakte phrase"`).
- **Kontofilter:** oben, um auf ein Konto einzuschränken.
- **Nachricht:** alle Header, Anhänge zum Download, „Rohmail (.eml)“ und
  die Liste der Fundstellen.
- **Verlauf:** zeigt den ganzen Thread chronologisch; Varianten sind markiert.

## Datensicherung

Alles Wichtige liegt in zwei Docker-Volumes:

- `maildata` → der `.eml`-Store (die eigentlichen Mails).
- `pgdata` → der Index/die Metadaten (aus dem Store jederzeit neu aufbaubar).

Für ein Backup reicht der **Store** – der Index lässt sich daraus neu erzeugen.
Store als Tar sichern:

```powershell
docker run --rm -v mail-archive_maildata:/data -v ${PWD}:/backup alpine tar czf /backup/store-backup.tgz -C /data .
```

## Grenzen / mögliche Erweiterungen

- **Threading** ist header-basiert (References/In-Reply-To, Betreff-Fallback) und
  nicht das volle JWZ-Verfahren – in Randfällen können Threads auseinanderfallen.
- **Anhangs-Inhalte** (PDF/DOCX-Text) werden noch **nicht** indexiert, nur die
  Dateinamen. Erweiterbar über einen Extraktor (z. B. `textract`/`tika`) der
  `attachment_names`/`body_text` ergänzt.
- **Verschlüsselte Mails** (S/MIME, PGP) werden als verschlüsselte Bytes
  archiviert; der durchsuchbare Text ist dann entsprechend leer.
- Für sehr große Bestände oder Tippfehler-Toleranz könnte man die Suche auf
  **Meilisearch/Elasticsearch** umstellen; das Datenmodell (Store + occurrences)
  bleibt gleich.

## Projektstruktur

```
mail-archive/
├─ docker-compose.yml
├─ .env.example
├─ config/
│  └─ accounts.example.yml
└─ services/
   ├─ Dockerfile
   ├─ requirements.txt
   └─ mailarchive/
      ├─ schema.sql        # DB-Schema (FTS, Dedup, Fundstellen, Sync-Status)
      ├─ config.py         # ENV + accounts.yml
      ├─ storage.py        # content-addressed .eml-Store
      ├─ parsing.py        # Header/Text/Anhänge/Thread-Berechnung
      ├─ db.py             # PostgreSQL-Zugriff
      ├─ ingest.py         # gemeinsamer Einspeicher-Pfad
      ├─ fetcher.py        # IMAP-Polling (read-only)
      ├─ journal.py        # SMTP-Empfänger
      ├─ web.py            # FastAPI-UI
      ├─ templates/
      └─ static/
```
