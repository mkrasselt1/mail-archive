# Ein Image, zwei Betriebsarten:
#  1. Standard (bare "docker run"): ALL-IN-ONE - PostgreSQL + App (web +
#     fetcher + journal) laufen in diesem einen Container, gesteuert per
#     Supervisor. Ideal fuer Synology/einfaches Self-Hosting.
#  2. In docker-compose.yml: jeder Dienst setzt einen eigenen `command`
#     (python -m mailarchive.fetcher / uvicorn ...), der dieses Standardverhalten
#     ueberschreibt - dort liegt die DB in einem separaten postgres-Container.
#
# Basis = offizielles Postgres-Image (Debian/glibc, damit die psycopg-Wheels
# passen); Python und Supervisor kommen per apt dazu.
FROM postgres:16-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH=/opt/venv/bin:$PATH

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-venv supervisor \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/venv

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY mailarchive ./mailarchive
COPY docker/supervisord.aio.conf /etc/supervisor/mailarchive-aio.conf
COPY docker/aio-entrypoint.sh /usr/local/bin/aio-entrypoint.sh
RUN chmod +x /usr/local/bin/aio-entrypoint.sh

# Default-Werte fuer den All-in-One-Betrieb. POSTGRES_PASSWORD und CONFIG_SECRET
# sollte man beim Start ueberschreiben.
ENV POSTGRES_USER=mailarchive \
    POSTGRES_DB=mailarchive \
    POSTGRES_PASSWORD=mailarchive \
    STORE_PATH=/data/store

# Angezeigte App-Version (vom CI aus dem Git-Tag gestempelt, siehe Workflow).
# Leer lassen -> die App faellt auf mailarchive.__version__ zurueck.
ARG APP_VERSION=
ENV APP_VERSION=${APP_VERSION}

EXPOSE 8000

# Postgres-Basis-ENTRYPOINT abschalten, damit sowohl das All-in-One-Skript als
# auch die compose-Commands direkt laufen.
ENTRYPOINT []
CMD ["/usr/local/bin/aio-entrypoint.sh"]
