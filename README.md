# Mail-Archiv

Docker-basiertes Backup/Archiv für **mehrere Mail-Konten** mit **Volltextsuche**,
**Deduplizierung** und **Thread-/Verlaufsansicht**. Es wird nur archiviert und
durchsuchbar gemacht; das Archiv selbst wird nie verändert. Der Mailserver wird
ausschließlich gelesen – mit **einer** bewussten Ausnahme: dem
*Wiederherstellen*-Knopf (IMAP `APPEND`, nur auf Klick mit Rückfrage, siehe unten).

Konten und Einstellungen werden **im Browser** verwaltet (`/settings`) und in der
Datenbank gespeichert; eine vorhandene `config/accounts.yml` wird beim ersten
Start einmalig importiert.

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
  Stemming, gewichtet: Betreff > Adressen > Anhangsnamen > Nachrichtentext &
  Anhang-Inhalt).
- **Fetch-Historie.** Jeder Abruf wird protokolliert (`fetch_runs`). Dabei
  gleicht der Fetcher je Ordner die komplette aktuelle IMAP-UID-Liste gegen die
  bereits archivierten Fundstellen ab. Fehlt eine Mail plötzlich an der Quelle,
  wird die Fundstelle als **verschwunden** markiert (`occurrences.vanished_at`)
  und ein Ereignis geschrieben (`fetch_events`). Das Archiv selbst bleibt
  unverändert – die Rohmail ist weiterhin da. Geschrieben wird nur bei
  Zustandswechseln, nicht bei jeder unveränderten Mail.
- **Robuster Start.** Die Schema-Initialisierung ist über einen Postgres-
  Advisory-Lock serialisiert, sodass die drei Dienste beim gleichzeitigen Start
  nicht kollidieren.

## Komponenten

| Dienst    | Aufgabe                                           | Port (lokal)        |
|-----------|---------------------------------------------------|---------------------|
| `db`      | PostgreSQL 16 (Metadaten + FTS)                   | –                   |
| `fetcher` | IMAP-Polling, read-only, inkrementell             | –                   |
| `journal` | SMTP-Empfänger für ausgehende Kopien              | `127.0.0.1:8025`    |
| `web`     | UI: Suche, Postfach, Zeitachse, Konten (Store read-only) | `127.0.0.1:8080` |

Alle drei Python-Dienste laufen aus **einem** Image (`services/`), nur mit
unterschiedlichem Startbefehl. Dieses Image gibt es auch fertig auf Docker Hub
als [`mkrasselt1/mail-archive`](https://hub.docker.com/r/mkrasselt1/mail-archive):
`docker compose up -d --build` baut es lokal, `docker compose pull` zieht die
fertige Variante (z. B. auf einer NAS ohne Build). Es wird per **GitHub Actions**
automatisch gebaut und gepusht (multi-arch `amd64`+`arm64`) – bei jedem Push auf
`master` als `:latest` und bei einem Versions-Tag `vX.Y.Z` zusätzlich als
`:X.Y.Z` (Workflow: `.github/workflows/docker-image.yml`; benötigt die Secrets
`DOCKERHUB_USERNAME` und `DOCKERHUB_TOKEN` im Repo).

## Schnellstart

Voraussetzung: Docker + Docker Compose.

```powershell
# 1. Umgebung anlegen und ein Secret fuer die Passwort-Verschluesselung setzen
copy .env.example .env
notepad .env
```

```powershell
# 2. Starten
docker compose up -d --build
```

```powershell
# 3. Logs des Fetchers ansehen
docker compose logs -f fetcher
```

Danach die Oberfläche öffnen und unter **Einstellungen** die Konten anlegen:
<http://127.0.0.1:8080/settings>

> Optional: Statt die Konten im Browser anzulegen, kannst du vorab
> `config\accounts.yml` (aus `config\accounts.example.yml`) befüllen – sie wird
> beim ersten Start einmalig in die DB importiert.

Der erste Durchlauf lädt je nach Postfachgröße eine Weile. Folgende Durchläufe
sind inkrementell (nur neue UIDs).

## All-in-One (ein Container)

Für einfaches Self-Hosting (z. B. **Synology**) gibt es das Image auch als
**All-in-One**: PostgreSQL **und** die App (web + fetcher + journal) laufen in
**einem** Container, per Supervisor gestartet. Kein separater DB-Container nötig,
nichts zu bauen – das fertige Image `mkrasselt1/mail-archive:latest` von Docker
Hub genügt.

```powershell
docker run -d --name mail-archive -p 8080:8000 `
  -e CONFIG_SECRET=<langer-zufallswert> `
  -e POSTGRES_PASSWORD=<db-passwort> `
  -e ADMIN_USER=admin -e ADMIN_PASSWORD=<admin-passwort> `
  -v mailarchive_db:/var/lib/postgresql/data `
  -v mailarchive_store:/data/store `
  mkrasselt1/mail-archive:latest
```

Danach: <http://localhost:8080> → mit `ADMIN_USER`/`ADMIN_PASSWORD` anmelden,
Konten unter *Einstellungen* anlegen.

**Volumes** (nur zwei):

| Zweck | Container-Pfad |
|-------|----------------|
| Datenbank | `/var/lib/postgresql/data` |
| Archiv (`.eml`) | `/data/store` |

**Umgebungsvariablen:** `CONFIG_SECRET` (Pflicht, verschlüsselt die IMAP-
Passwörter – lang & zufällig, danach nicht mehr ändern), `POSTGRES_PASSWORD`
(DB-Passwort), `ADMIN_USER` / `ADMIN_PASSWORD` (erster Login), optional
`COOKIE_SECURE=1` hinter HTTPS-Reverse-Proxy und `LOG_LEVEL`.

Abruf-Tempo (optional): `FETCH_BATCH` (Standard `100`) holt so viele Mails pro
IMAP-Befehl statt einzeln – der größte Hebel bei hoher Latenz; `FETCH_CONCURRENCY`
(Standard `3`) ruft so viele Konten gleichzeitig ab. Werte ggf. senken, wenn der
Mailserver die Verbindungen begrenzt.

### Auf Synology (Container Manager)

Am einfachsten als **Projekt** mit [`docker-compose.synology-aio.yml`](docker-compose.synology-aio.yml).
Container Manager liest **keine `.env`-Datei** – die Werte (`CONFIG_SECRET`,
`POSTGRES_PASSWORD`, `ADMIN_USER`, `ADMIN_PASSWORD`) stehen deshalb direkt im
`environment`-Block der YAML; dort die mit `BITTE-…` markierten Platzhalter
ersetzen. Vorher den Shared Folder `/volume1/docker/mail-archive/store` anlegen,
dann **Container Manager → Projekt → Erstellen** mit dieser YAML. Die Datenbank
liegt in einem benannten Volume, das Archiv unter dem Shared Folder.

> Vorteil gegenüber einem von Hand per GUI angelegten Container: Updates sind nur
> noch **Projekt → Beenden → Erstellen**; die ENV-Werte stehen in der YAML und
> müssen nie neu eingetippt werden.

> Wer lieber **getrennte** Container (App + eigener Postgres) betreibt, nimmt
> stattdessen [`docker-compose.synology.yml`](docker-compose.synology.yml).

## Konten verwalten

**Empfohlen: im Browser** unter <http://127.0.0.1:8080/settings>.

- Konto **anlegen/bearbeiten/löschen**, einzelne Konten **aktiv/inaktiv** schalten.
- **„Verbindung testen"** prüft Host/Login direkt per IMAP.
- **Eigene Adresse** pro Konto eintragen – daraus wird für die Zeitachse
  erkannt, ob eine Mail ein- oder ausgehend ist.
- **Eigene Adressen / Aliasse (Wildcards):** zusätzliche Adressen, unter denen du
  Mail empfängst/sendest (Aliasse, weitergeleitete Adressen, ganze Domains).
  `*` steht für beliebig viele Zeichen, `?` für eins – z. B. `*@meinefirma.de`
  (ganze Domain), `info@firma.de`, `michael+*@gmail.com`. Plus-Adressierung
  (`name+tag@dom`) wird zusätzlich automatisch als `name@dom` erkannt. Stammt
  eine Mail von einer dieser Adressen, gilt sie als **ausgehend**.
- **„↔ Richtungen neu berechnen"** rechnet die ein-/ausgehend-Zuordnung des
  gesamten Bestands mit den aktuellen Aliassen neu – nach dem Ändern der
  Aliasse ausführen, damit auch die Zeitachse stimmt.
- **Ordner:** `ALL` (alle) oder eine Liste wie `INBOX, Gesendet`; dazu optional
  auszuschließende Ordner (z. B. `[Gmail]/Spam`).
- Passwörter werden mit `CONFIG_SECRET` verschlüsselt in der DB abgelegt.
  Für Gmail/Google ein **App-Passwort** erzeugen (2FA erforderlich).
- Das **Abruf-Intervall** und der Standard **„Suche über alle Konten"** stehen
  ebenfalls unter *Einstellungen → Allgemein*.
- **„⟳ Jetzt sichern"** stößt sofort einen Abruf aller aktiven Konten an, ohne
  auf das Intervall zu warten (weckt den Fetcher per `LISTEN/NOTIFY`).
- **„🔎 Anhänge neu indizieren"** extrahiert den Textinhalt der Anhänge bereits
  archivierter Mails nachträglich (läuft im Hintergrund mit Fortschrittsanzeige).
  Neu eingehende Mails werden automatisch mit Anhang-Inhalt indexiert.
- **„🧾 Header neu indizieren"** nimmt die kompletten Rohheader bereits
  archivierter Mails in den Suchindex auf (für neue Mails automatisch).

Änderungen greifen beim nächsten Fetcher-Durchlauf automatisch (kein Neustart).

**Alternativ / für den Erststart:** eine `config/accounts.yml` (siehe
`config/accounts.example.yml`). Sie wird **einmalig** in die DB importiert, wenn
dort noch keine Konten stehen – danach ist die Web-UI maßgeblich.

> Für Gmail empfiehlt sich, `[Gmail]/Alle Nachrichten` **auszuschließen** oder nur
> diesen Ordner zu nehmen – sonst wird viel doppelt geholt (die Dedup fängt es
> zwar ab, kostet aber Zeit).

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

- **Suche** (`/`): Volltext über Betreff, Absender/Empfänger, Nachrichtentext,
  Anhangsnamen, den **Textinhalt von Anhängen** (PDF, Office, Text) und – nach
  dem Indizieren – die **kompletten Rohheader** (Message-ID, Received, X-Header)
  (deutsches Stemming, `websearch`-Syntax:
  `rechnung -storno "exakte phrase"`). Filter für **Konto**, **Richtung**
  (ein-/ausgehend) und **Datumsbereich**. Der Schalter **„Alle Konten
  durchsuchen"** wechselt zwischen kontoübergreifender Suche und Einschränkung
  auf ein Konto (Standard einstellbar).
- **Postfach** (`/mailbox`): stellt das Postfach eines Kontos nach – die Ordner
  werden am Trennzeichen (`.` wie bei Dovecot, `/` wie bei Gmail) aufgeteilt und
  als eingerückter **Ordnerbaum** mit Zählern dargestellt, dazu die
  Nachrichtenliste. Entweder **komplett** oder mit **„Stand zum
  Datum"** (nur Nachrichten bis zu diesem Tag; angenähert über das Sendedatum,
  da keine historischen Ordnerbewegungen gespeichert werden).
- **Zeitachse** (`/timeline`): alle Nachrichten im zeitlichen Verlauf, farbkodiert
  nach eingehend (grün) und ausgehend (orange) sowie – mit **eigenen Farben** – nach
  an der Quelle **verschobenen** (blau) und **gelöschten** (rot) Mails. Je Mail und
  Konto zählt genau eine Kategorie (Vorrang gelöscht > verschoben > Richtung), damit
  nichts doppelt zählt. Raster Tag/Woche/Monat, nach Konto filterbar. Ein Klick auf
  eine Spalte öffnet die Suche für diesen Zeitraum.
- **Änderungen** (`/changes`): zeigt Mails, die seit der Archivierung **an der
  Quelle gelöscht oder verschoben** wurden. **Verschoben** = dieselbe Mail
  (Inhalts-Hash) liegt im selben Konto noch in einem anderen Ordner (es wird
  angezeigt, wo); **gelöscht** = ganz vom Server verschwunden. Nach Konto und
  Art filterbar, mit einer Tabelle der letzten Abrufe. Das Archiv bleibt
  unberührt – die Rohmail ist über die Nachricht weiter abrufbar. Je Eintrag gibt
  es **„↩ Wiederherstellen"**: legt die Mail nach Rückfrage per IMAP `APPEND`
  zurück in ihren Ordner (siehe unten). Danach fällt sie aus der Liste und
  erscheint beim nächsten Abruf wieder im Postfach.
- **Nachricht:** alle Header, Anhänge zum Download, „Rohmail (.eml)", die Liste
  der Fundstellen und – unter **„Verlauf an der Quelle"** – die Historie je
  Fundstelle über die Abrufe hinweg (archiviert / an der Quelle verschwunden /
  wieder aufgetaucht).
- **Verlauf:** zeigt den ganzen Thread chronologisch; Varianten sind markiert.
- **Export:** Such- und Postfach-Ansicht haben je einen **Export**-Knopf, der den
  **kompletten Treffersatz** (nicht nur die Seite) als **mbox** oder **ZIP**
  herunterlädt (siehe *Export*).
- **Konto/Abmelden:** ist der Zugriffsschutz aktiv, steht oben rechts der
  angemeldete Benutzer (**„⎋ Name"** → eigenes Konto/Passwort) und daneben
  **Abmelden** (siehe *Zugriffsschutz & Benutzer*).

Mail-Inhalte werden im UI **HTML-escaped** ausgegeben (auch die hervorgehobenen
Such-Treffer), damit HTML/Script aus einer Mail nie im Browser ausgeführt wird;
HTML-Mails werden als extrahierter **Text** gezeigt. Das vollständige Original
gibt es über „Rohmail (.eml)" bzw. den Export.

## Zugriffsschutz & Benutzer (Mandanten)

Das Web-UI kennt **Benutzer mit Rollen** und schützt sich mit
**Benutzername + Passwort**. Ist mindestens ein Benutzer angelegt, landet jeder
Aufruf zunächst auf der **Anmeldeseite** (`/login`); nach erfolgreicher Anmeldung
wird ein **signiertes Session-Cookie** gesetzt (HMAC-SHA256, Schlüssel aus
`CONFIG_SECRET`, 14 Tage gültig, `HttpOnly` + `SameSite=Lax`). Weil der Schlüssel
aus `CONFIG_SECRET` kommt, bleiben Logins über Neustarts und Deployments hinweg
gültig.

- **Rollen:**
  - **Admin** – sieht und durchsucht **alle** Konten, verwaltet Benutzer und
    Konten in den Einstellungen und darf verschwundene Mails **wiederherstellen**.
  - **Benutzer** – sieht nur die ihm **zugeordneten Konten** (nach Kontoname) in
    Suche, Postfach, Zeitachse, Änderungen und Export; die Einstellungen sind
    gesperrt, Wiederherstellen ist nicht möglich. Einzelne Mails, Threads,
    Rohmails und Anhänge fremder Konten liefern **404**, auch per direkter URL.
- **Benutzerverwaltung:** *Einstellungen → Benutzer & Zugriff* (nur Admins).
  Dort Benutzer anlegen, Rolle und Kontenzuordnung ändern, Passwort zurücksetzen
  oder löschen. Der **letzte Admin** kann nicht herabgestuft oder gelöscht werden
  (Aussperrschutz). Passwörter werden als **pbkdf2-SHA256-Hash** in der
  `users`-Tabelle abgelegt – im Klartext sind sie nirgends gespeichert.
- **Eigenes Konto:** jeder angemeldete Benutzer erreicht über den eigenen Namen
  oben rechts die Seite `/me` und kann dort sein **eigenes Passwort** ändern.
- **Erster Admin:** am einfachsten über `ADMIN_USER` / `ADMIN_PASSWORD` in der
  `.env` – diese werden **einmalig** beim Start angelegt, solange noch kein
  Benutzer existiert. Alternativ den ersten Admin direkt in `/settings` anlegen.
  Ein evtl. noch vorhandener alter Einzel-Login (aus früheren Versionen, in der
  `settings`-Tabelle) wird beim ersten Start automatisch zum Admin migriert.
- **Offen bei leerem Zugang:** solange **kein Benutzer** angelegt ist, ist das UI
  **ohne Anmeldung** erreichbar (so sperrt ein frisches Deployment niemanden aus).
  In den Einstellungen weist dann ein Hinweis darauf hin.
- **Immer offen** bleiben nur `/healthz` (für den Container-Healthcheck) und
  `/static` (CSS).
- **Erreichbarkeit:** der Web-Port ist in `docker-compose.yml` an `127.0.0.1`
  gebunden, also **nicht** aus dem LAN erreichbar – Zugriff per SSH-Tunnel oder
  lokal auf dem Docker-Host. Der Zugriffsschutz ist damit zusätzliche
  Absicherung (Defense-in-Depth); für Zugriff über HTTPS gehört das UI hinter
  einen TLS-Reverse-Proxy.
- **Hinter einem Reverse-Proxy** (z. B. der eingebaute Proxy von Synology/UGOS,
  der die HTTPS-Verschlüsselung übernimmt): der Proxy zeigt auf den Web-Port
  (bei Proxy auf demselben Host bleibt `127.0.0.1:8080`). `uvicorn` läuft mit
  `--proxy-headers`; die vertrauenswürdige(n) Proxy-IP(s) stellt man über
  `FORWARDED_ALLOW_IPS` ein (Standard `127.0.0.1`). Zusätzlich **`COOKIE_SECURE=1`**
  in der `.env` setzen, damit das Session-Cookie nur über HTTPS übertragen wird –
  aber wirklich nur dann, wenn das UI auch per HTTPS erreichbar ist (sonst
  scheitert der Login).

Den **ersten Admin** legt man am einfachsten über `ADMIN_USER` / `ADMIN_PASSWORD`
in der `.env` an – sie greifen einmalig beim Start, solange noch kein Benutzer
existiert. Alternativ ganz ohne diese Variablen starten und den ersten Admin im
dann offenen UI unter *Einstellungen → Benutzer & Zugriff* anlegen. Weitere
Benutzer und ihre Kontenzuordnung verwaltet man anschließend dort
(siehe *Zugriffsschutz & Benutzer*).

## Wiederherstellen an der Quelle (schreibender Zugriff)

Normalerweise rührt das System die Quelle **nie** an (Abruf immer read-only).
Es gibt genau **zwei** schreibende Ausnahmen: das *Wiederherstellen* (hier) und
die optionale *Quell-Retention* (siehe *Aufbewahrung*). Das Wiederherstellen ist
der Knopf **„↩ Wiederherstellen"** auf der Seite *Änderungen*: Er lädt die
Rohmail aus dem Store und hängt sie per IMAP `APPEND` wieder in ihren
ursprünglichen Ordner ein – mit dem ursprünglichen Empfangsdatum, ohne Flags.

- Vor dem Schreiben erscheint eine **Sicherheitsabfrage** mit Konto und Ordner.
- Die alte Server-UID bleibt verschwunden; die neu eingehängte Kopie bekommt beim
  nächsten Abruf eine eigene Fundstelle. Die wiederhergestellte Fundstelle wird
  mit `restored_at` vermerkt, verschwindet aus der Liste und taucht als
  „wiederhergestellt" im **Verlauf der Nachricht** auf.
- Der Ordner muss auf dem Server noch existieren; sonst meldet der `APPEND` einen
  Fehler (es werden keine Ordner angelegt).

## Aufbewahrung (Retention)

Pro Konto lassen sich zwei **Aufbewahrungsfristen** einstellen
(*Einstellungen → Konten*). Format: eine Dauer wie `90d`, `4w`, `18m`, `2y`
(`d`=Tage, `w`=Wochen, `m`=30 Tage, `y`=365 Tage). **Leer = unbegrenzt**, dann
wird nichts gelöscht – das ist der Standard für jedes Konto.

- **Aufbewahrung Quelle** – Mails, die **älter** als die Frist sind, werden auf
  dem **Quell-IMAP-Server gelöscht** (`\Deleted` + `EXPUNGE`), damit das
  Live-Postfach schlank bleibt. Gelöscht wird **nur**, was sicher im Archiv
  liegt (passende Fundstelle vorhanden) – das Archiv behält die Mail.
- **Aufbewahrung Archiv** – Mails, die älter als die Frist sind, werden aus dem
  **Archiv** entfernt (Fundstellen des Kontos in der DB; die `.eml` im Store
  erst dann, wenn **keine** Fundstelle mehr auf sie zeigt – dedup-sicher). Die
  Quelle bleibt unberührt.

Typisches Muster wie beim Vorgänger: `Quelle = 2y`, `Archiv = 10y` → das
Postfach hält 2 Jahre vor, das Archiv 10.

- **Automatisch:** die Retention läuft im **Fetcher nach jedem Abruf** eines
  Kontos. Ohne gesetzte Frist passiert nichts.
- **Zweiter schreibender Zugriff:** neben dem *Wiederherstellen* ist die
  **Quell-Retention** der einzige Vorgang, der auf dem Mailserver löscht.
  Deshalb greift sie nur bei archivierten Mails. Mit Bedacht einschalten – das
  Löschen auf der Quelle ist endgültig.
- **Gmail/Google-Hinweis:** dort hängt das Löschen per IMAP von den
  IMAP-Einstellungen des Postfachs ab; je nach Konfiguration wird statt einer
  echten Löschung nur das Label entfernt.

## Export (mbox / ZIP)

Über `/export` lässt sich ein ganzer Treffersatz herunterladen – mit denselben
Filtern wie in der jeweiligen Ansicht:

- **Aus der Suche:** alles, was auf Suchbegriff, Konto, Richtung und Datumsbereich
  passt.
- **Aus dem Postfach:** alle Mails eines Konto/Ordners (inkl. „Stand zum Datum").

Zwei Formate:

- **mbox** – eine einzige Datei (mboxrd-Quoting), direkt importierbar z. B. in
  Thunderbird.
- **ZIP** – je Mail eine `.eml` mit sprechendem Namen
  (`JJJJ-MM-TT_Betreff_<sha8>.eml`).

Beides wird **gestreamt** (keine Temp-Dateien, geringer Speicherbedarf) und ist
rein lesend – der Store bleibt unberührt. Einzelne Mails gibt es wie bisher über
„Rohmail (.eml)" auf der Nachrichtenseite.

## Datensicherung

Alles Wichtige liegt in zwei Docker-Volumes:

- `maildata` → der `.eml`-Store (die eigentlichen Mails).
- `pgdata` → Index/Metadaten **sowie Konten + Einstellungen** (inkl. der
  verschlüsselten Passwörter).

Für ein Backup der **Mails** reicht der Store – der Suchindex lässt sich daraus
neu erzeugen. Die **Kontenkonfiguration** liegt dagegen nur in `pgdata` (bzw. in
einer `accounts.yml`), also beides sichern, wenn du sie behalten willst.
Store als Tar sichern:

```powershell
docker run --rm -v mail-archive_maildata:/data -v ${PWD}:/backup alpine tar czf /backup/store-backup.tgz -C /data .
```

## Grenzen / mögliche Erweiterungen

- **Threading** ist header-basiert (References/In-Reply-To, Betreff-Fallback) und
  nicht das volle JWZ-Verfahren – in Randfällen können Threads auseinanderfallen.
- **Anhangs-Inhalte** werden indexiert für **PDF** (`pypdf`), **Office-OOXML**
  (`docx`/`xlsx`/`pptx`) und **Text**-Anhänge. Noch **nicht** abgedeckt:
  gescannte/Bild-PDFs (bräuchten OCR), Altformate (`.doc`/`.xls`/`.ppt`) sowie
  Bilder. Für den Bestand einmalig *„Anhänge neu indizieren"* ausführen.
- **Verschlüsselte Mails** (S/MIME, PGP) werden als verschlüsselte Bytes
  archiviert; der durchsuchbare Text ist dann entsprechend leer.
- Für sehr große Bestände oder Tippfehler-Toleranz könnte man die Suche auf
  **Meilisearch/Elasticsearch** umstellen; das Datenmodell (Store + occurrences)
  bleibt gleich.
- Die Lösch-/Verschoben-Erkennung vergleicht UIDs pro Ordner; bei einem
  `UIDVALIDITY`-Wechsel (Server nummeriert neu) wird der Abgleich für den
  betroffenen Ordner in diesem Lauf übersprungen, um Fehlalarme zu vermeiden.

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
      ├─ schema.sql        # DB-Schema (FTS, Dedup, Fundstellen, Fetch-Historie, Konten, Benutzer, Settings)
      ├─ config.py         # ENV + accounts.yml
      ├─ crypto.py         # Passwort-Verschlüsselung (CONFIG_SECRET)
      ├─ auth.py           # Benutzer/Rollen, Login, pbkdf2-Hash, Session-Cookie, Erst-Admin
      ├─ export.py         # Export mehrerer Mails als mbox / ZIP (gestreamt)
      ├─ retention.py      # Aufbewahrung je Konto (Quelle + Archiv), im Fetcher
      ├─ storage.py        # content-addressed .eml-Store
      ├─ parsing.py        # Header/Text/Anhänge/Thread + Richtungserkennung
      ├─ db.py             # PostgreSQL-Zugriff (Nachrichten, Konten, Settings)
      ├─ ingest.py         # gemeinsamer Einspeicher-Pfad
      ├─ fetcher.py        # IMAP-Polling (read-only), Konten aus DB
      ├─ journal.py        # SMTP-Empfänger
      ├─ web.py            # FastAPI-UI: Login, Suche, Postfach, Zeitachse, Änderungen, Export, Einstellungen
      ├─ templates/        # base, login, search, thread, message, mailbox, timeline, changes, settings
      └─ static/
```
