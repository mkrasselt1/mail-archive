"""Konfiguration: Umgebungsvariablen und accounts.yml laden."""
import logging
import os

import yaml

DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql://mailarchive:mailarchive@db:5432/mailarchive",
)
STORE_PATH = os.environ.get("STORE_PATH", "/data/store")
CONFIG_PATH = os.environ.get("CONFIG_PATH", "/config/accounts.yml")

# Groesste body_text-Laenge, die indexiert/gespeichert wird (Schutz vor Extremfaellen).
MAX_BODY_CHARS = int(os.environ.get("MAX_BODY_CHARS", "2000000"))

# Anhang-Volltext: groesster zu verarbeitender Anhang (Rohbytes) und maximale
# Gesamtlaenge des aus allen Anhaengen extrahierten Textes pro Mail.
MAX_ATTACH_BYTES = int(os.environ.get("MAX_ATTACH_BYTES", str(30 * 1024 * 1024)))
MAX_ATTACH_CHARS = int(os.environ.get("MAX_ATTACH_CHARS", "1000000"))

# Groesste Laenge des flachgeklopften Header-Texts (Received-Ketten etc.).
MAX_HEADER_CHARS = int(os.environ.get("MAX_HEADER_CHARS", "100000"))


def resolve_log_level(value=None) -> int:
    """LOG_LEVEL robust aufloesen.

    Gross/Kleinschreibung egal ("info" == "INFO"), reine Zahlen erlaubt
    ("20"), und bei einem ungueltigen Wert gibt es INFO (mit einer Warnung)
    statt eines Absturzes der Dienste.
    """
    raw = os.environ.get("LOG_LEVEL", "INFO") if value is None else value
    raw = str(raw).strip()
    if not raw:
        return logging.INFO
    if raw.isdigit():
        return int(raw)
    lvl = logging.getLevelName(raw.upper())
    if isinstance(lvl, int):
        return lvl
    logging.getLogger("mailarchive").warning(
        "Ungueltiger LOG_LEVEL %r - nutze INFO. "
        "Gueltig: DEBUG, INFO, WARNING, ERROR, CRITICAL.",
        raw,
    )
    return logging.INFO


def load_config() -> dict:
    """Liest accounts.yml. Fehlt die Datei, wird eine leere Konfig geliefert."""
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}
    except FileNotFoundError:
        return {}


def resolve_password(account: dict) -> str:
    """Passwort eines Kontos ermitteln.

    Bevorzugt `password_env` (Name einer Umgebungsvariable), damit keine
    Klartext-Passwoerter in der YAML stehen muessen. Alternativ `password`.
    """
    env_name = account.get("password_env")
    if env_name:
        val = os.environ.get(env_name)
        if not val:
            raise RuntimeError(
                f"Umgebungsvariable {env_name} fuer Konto "
                f"'{account.get('name')}' ist nicht gesetzt."
            )
        return val
    if account.get("password"):
        return account["password"]
    raise RuntimeError(
        f"Kein Passwort fuer Konto '{account.get('name')}' "
        f"(weder password_env noch password)."
    )
