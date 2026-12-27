-- Mail-Archive Schema
-- Alle Statements sind idempotent (IF NOT EXISTS) und werden beim Start der
-- Dienste ausgefuehrt. Statements werden per Semikolon getrennt.

CREATE TABLE IF NOT EXISTS messages (
    id               BIGSERIAL PRIMARY KEY,
    sha256           TEXT UNIQUE NOT NULL,          -- Inhalts-Hash der Rohbytes = echte Dedup
    message_id       TEXT,                          -- RFC Message-ID (kann bei Varianten mehrfach vorkommen)
    thread_id        TEXT NOT NULL,                 -- berechneter Thread-/Verlaufsschluessel
    subject          TEXT,
    from_addr        TEXT,
    from_name        TEXT,
    to_addrs         TEXT,
    cc_addrs         TEXT,
    date_sent        TIMESTAMPTZ,
    size_bytes       INTEGER,
    has_attachments  BOOLEAN NOT NULL DEFAULT FALSE,
    attachment_names TEXT,
    body_text        TEXT,
    attachment_text  TEXT,                          -- aus Anhaengen extrahierter Volltext
    headers_text     TEXT,                          -- alle Rohheader flach (Message-ID, Received, X-*)
    headers          JSONB,
    raw_path         TEXT NOT NULL,                 -- Pfad der .eml im Store (relativ)
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    fts tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('german', coalesce(subject, '')), 'A') ||
        setweight(to_tsvector('german',
            coalesce(from_addr, '') || ' ' || coalesce(from_name, '') || ' ' ||
            coalesce(to_addrs, '') || ' ' || coalesce(cc_addrs, '')), 'B') ||
        setweight(to_tsvector('german', coalesce(attachment_names, '')), 'C') ||
        setweight(to_tsvector('german',
            coalesce(body_text, '') || ' ' || coalesce(attachment_text, '') || ' ' ||
            coalesce(headers_text, '')), 'D')
    ) STORED
);

CREATE INDEX IF NOT EXISTS idx_messages_fts        ON messages USING GIN (fts);

-- Migration fuer Bestands-DBs: Anhang-Volltext ergaenzen und fts neu aufbauen,
-- falls die vorhandene fts-Definition attachment_text noch nicht enthaelt.
-- Idempotent: laeuft bei jedem Start, baut fts aber nur einmal um.
DO $migrate_attach$
BEGIN
    ALTER TABLE messages ADD COLUMN IF NOT EXISTS attachment_text TEXT;
    ALTER TABLE messages ADD COLUMN IF NOT EXISTS headers_text TEXT;
    IF NOT EXISTS (
        SELECT 1 FROM pg_attrdef d
        JOIN pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum
        WHERE a.attrelid = 'messages'::regclass
          AND a.attname = 'fts'
          AND pg_get_expr(d.adbin, d.adrelid) LIKE '%headers_text%'
    ) THEN
        ALTER TABLE messages DROP COLUMN IF EXISTS fts;
        ALTER TABLE messages ADD COLUMN fts tsvector GENERATED ALWAYS AS (
            setweight(to_tsvector('german', coalesce(subject, '')), 'A') ||
            setweight(to_tsvector('german',
                coalesce(from_addr, '') || ' ' || coalesce(from_name, '') || ' ' ||
                coalesce(to_addrs, '') || ' ' || coalesce(cc_addrs, '')), 'B') ||
            setweight(to_tsvector('german', coalesce(attachment_names, '')), 'C') ||
            setweight(to_tsvector('german',
                coalesce(body_text, '') || ' ' || coalesce(attachment_text, '') || ' ' ||
                coalesce(headers_text, '')), 'D')
        ) STORED;
        CREATE INDEX IF NOT EXISTS idx_messages_fts ON messages USING GIN (fts);
    END IF;
END
$migrate_attach$;

CREATE INDEX IF NOT EXISTS idx_messages_thread     ON messages (thread_id);
CREATE INDEX IF NOT EXISTS idx_messages_message_id ON messages (message_id);
CREATE INDEX IF NOT EXISTS idx_messages_date       ON messages (date_sent DESC);

-- Fundstellen: jede Mail kann in mehreren Konten/Ordnern auftauchen.
-- Identische Bytes werden nur einmal in messages gespeichert, aber jede
-- Fundstelle hier vermerkt -> "in welchen Konten/Ordnern gefunden".
CREATE TABLE IF NOT EXISTS occurrences (
    id           BIGSERIAL PRIMARY KEY,
    sha256       TEXT NOT NULL REFERENCES messages(sha256) ON DELETE CASCADE,
    account      TEXT NOT NULL,
    folder       TEXT NOT NULL,
    source       TEXT NOT NULL,                     -- 'imap' | 'journal'
    uid          TEXT NOT NULL DEFAULT '',
    internaldate TIMESTAMPTZ,
    seen_at      TIMESTAMPTZ NOT NULL DEFAULT now(),   -- erstmals archiviert
    vanished_at    TIMESTAMPTZ,                         -- NULL = noch auf der Quelle, sonst dort weg seit
    vanished_run_id BIGINT,                             -- Abruf, der das Verschwinden erkannt hat
    restored_at    TIMESTAMPTZ,                         -- per IMAP APPEND zurueck an die Quelle gelegt
    UNIQUE (sha256, account, folder, uid)
);

CREATE INDEX IF NOT EXISTS idx_occurrences_sha     ON occurrences (sha256);
CREATE INDEX IF NOT EXISTS idx_occurrences_account ON occurrences (account, folder);

-- Richtung je Fundstelle: 'in' (eingehend) | 'out' (ausgehend). Fuer Zeitachse.
ALTER TABLE occurrences ADD COLUMN IF NOT EXISTS direction TEXT;

-- Praesenz-Lebenszyklus je Fundstelle (Bestands-Migration): erkennt an der
-- Quelle geloeschte/verschobene Mails. Nur IMAP-Fundstellen werden abgeglichen.
ALTER TABLE occurrences ADD COLUMN IF NOT EXISTS vanished_at TIMESTAMPTZ;
ALTER TABLE occurrences ADD COLUMN IF NOT EXISTS vanished_run_id BIGINT;
ALTER TABLE occurrences ADD COLUMN IF NOT EXISTS restored_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS idx_occurrences_vanished
    ON occurrences (vanished_at) WHERE vanished_at IS NOT NULL;

-- Konten werden in der DB verwaltet (Web-UI). accounts.yml wird beim ersten
-- Start einmalig importiert, falls diese Tabelle noch leer ist.
CREATE TABLE IF NOT EXISTS accounts (
    id              BIGSERIAL PRIMARY KEY,
    name            TEXT UNIQUE NOT NULL,
    host            TEXT NOT NULL,
    port            INTEGER NOT NULL DEFAULT 993,
    ssl             BOOLEAN NOT NULL DEFAULT TRUE,
    username        TEXT NOT NULL,
    address         TEXT,                          -- eigene Mailadresse (Richtungserkennung)
    password_enc    TEXT,                          -- 'enc:...' oder 'plain:...'
    folders         JSONB NOT NULL DEFAULT '"ALL"'::jsonb,
    exclude_folders JSONB NOT NULL DEFAULT '[]'::jsonb,
    aliases         JSONB NOT NULL DEFAULT '[]'::jsonb,  -- eigene Adressen/Wildcards (Richtung)
    enabled         BOOLEAN NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Eigene Adressen/Aliasse (Wildcards) pro Konto (Bestands-Migration).
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS aliases JSONB NOT NULL DEFAULT '[]'::jsonb;

-- Aufbewahrung (Retention) pro Konto, als Dauer "2y"/"18m"/"90d" (leer = aus):
--   retention_source  = so alt darf eine Mail auf dem QUELL-IMAP hoechstens sein,
--                       danach wird sie dort geloescht (nur wenn im Archiv).
--   retention_archive = so lange bleibt eine Mail im ARCHIV (DB + Store), danach
--                       wird sie dort entfernt. Die Quelle bleibt unberuehrt.
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS retention_source TEXT;
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS retention_archive TEXT;

-- Globale Einstellungen (poll_interval, Such-Standard ...).
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Benutzer des Web-UI (Mandantenfaehigkeit). role: 'admin' sieht/verwaltet
-- alles; 'user' sieht nur die ihm zugewiesenen Konten (user_accounts).
-- Gibt es keinen Benutzer, ist das UI ungeschuetzt (kein Aussperren).
CREATE TABLE IF NOT EXISTS users (
    id            BIGSERIAL PRIMARY KEY,
    username      TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'user',   -- 'admin' | 'user'
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Welche Konten (nach Name, wie occurrences.account) ein Benutzer sehen darf.
-- Fuer Admins irrelevant (die sehen alles).
CREATE TABLE IF NOT EXISTS user_accounts (
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    account TEXT NOT NULL,
    PRIMARY KEY (user_id, account)
);

CREATE INDEX IF NOT EXISTS idx_user_accounts_user ON user_accounts (user_id);

-- Inkrementeller IMAP-Sync-Zustand pro Konto/Ordner.
CREATE TABLE IF NOT EXISTS sync_state (
    account     TEXT NOT NULL,
    folder      TEXT NOT NULL,
    uidvalidity BIGINT,
    last_uid    BIGINT NOT NULL DEFAULT 0,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (account, folder)
);

-- Fetch-Historie: ein Lauf je Konto-Abruf (Zusammenfassung).
CREATE TABLE IF NOT EXISTS fetch_runs (
    id           BIGSERIAL PRIMARY KEY,
    account      TEXT NOT NULL,
    started_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at  TIMESTAMPTZ,
    status       TEXT NOT NULL DEFAULT 'running',   -- running | ok | error
    folders      INTEGER NOT NULL DEFAULT 0,        -- geprueft
    new_messages INTEGER NOT NULL DEFAULT 0,        -- neu archiviert
    vanished     INTEGER NOT NULL DEFAULT 0,        -- an der Quelle verschwunden
    reappeared   INTEGER NOT NULL DEFAULT 0,        -- wieder aufgetaucht
    error        TEXT
);

CREATE INDEX IF NOT EXISTS idx_fetch_runs_account
    ON fetch_runs (account, started_at DESC);

-- Append-only-Ereignislog je Fundstelle ueber die Abrufe hinweg.
-- kind: 'vanished' (an der Quelle weg) | 'reappeared' (wieder da).
CREATE TABLE IF NOT EXISTS fetch_events (
    id       BIGSERIAL PRIMARY KEY,
    run_id   BIGINT,
    account  TEXT NOT NULL,
    folder   TEXT NOT NULL,
    uid      TEXT NOT NULL DEFAULT '',
    sha256   TEXT,
    kind     TEXT NOT NULL,
    at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_fetch_events_sha ON fetch_events (sha256);
CREATE INDEX IF NOT EXISTS idx_fetch_events_at  ON fetch_events (at DESC);
