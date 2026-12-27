#!/usr/bin/env bash
# Startpunkt des All-in-One-Containers: leitet DATABASE_URL aus den POSTGRES_*-
# Variablen ab (falls nicht explizit gesetzt) und uebergibt an Supervisor, der
# Postgres + web + fetcher + journal startet.
set -e

: "${POSTGRES_USER:=mailarchive}"
: "${POSTGRES_DB:=mailarchive}"
: "${POSTGRES_PASSWORD:=mailarchive}"

# App spricht die lokale DB ueber 127.0.0.1 an.
export DATABASE_URL="${DATABASE_URL:-postgresql://${POSTGRES_USER}:${POSTGRES_PASSWORD}@127.0.0.1:5432/${POSTGRES_DB}}"
export FORWARDED_ALLOW_IPS="${FORWARDED_ALLOW_IPS:-127.0.0.1}"
export STORE_PATH="${STORE_PATH:-/data/store}"
export JOURNAL_PORT="${JOURNAL_PORT:-8025}"

mkdir -p "$STORE_PATH"

exec supervisord -c /etc/supervisor/mailarchive-aio.conf
