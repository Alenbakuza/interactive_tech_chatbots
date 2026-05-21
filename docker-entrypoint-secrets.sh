#!/bin/sh
set -eu

read_secret() {
  file_path="$1"
  if [ -f "$file_path" ]; then
    tr -d '\r' < "$file_path"
  fi
}

export FLASK_SECRET_KEY="${FLASK_SECRET_KEY:-$(read_secret /run/secrets/flask_secret_key)}"
export VERIFY_TOKEN="${VERIFY_TOKEN:-$(read_secret /run/secrets/verify_token)}"
export WHATSAPP_TOKEN="${WHATSAPP_TOKEN:-$(read_secret /run/secrets/whatsapp_token)}"
export APP_SECRET="${APP_SECRET:-$(read_secret /run/secrets/app_secret)}"
export SP_CLIENT_SECRET="${SP_CLIENT_SECRET:-$(read_secret /run/secrets/sp_client_secret)}"

DB_PASSWORD="${POSTGRES_PASSWORD:-$(read_secret /run/secrets/db_password)}"
export POSTGRES_PASSWORD="$DB_PASSWORD"

if [ -n "${DB_PASSWORD:-}" ]; then
  export DATABASE_URL="${DATABASE_URL:-postgresql://postgres:${DB_PASSWORD}@db:5432/municipality}"
fi

exec "$@"
