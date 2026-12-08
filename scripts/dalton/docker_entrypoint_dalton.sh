#!/bin/bash
# Dalton Docker entrypoint: wait for database, run upstream + pack + Dalton migrations, then exec CMD.
# Git is pre-installed and build SHA/dirty are baked at image build time in scripts/dalton/Dockerfile.dalton.
set -e

DB_HOST="${DB_HOST:-localhost}"
DB_PORT="${DB_PORT:-5432}"
DB_USER="${DB_USER:-postgres}"

echo "Waiting for PostgreSQL at ${DB_HOST}:${DB_PORT}..."
until pg_isready -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -q; do
  sleep 1
done

echo "Running upstream and pack database migrations..."
uv run python -m src.packs.migrate upgrade

if [ -f "src/dalton/alembic.ini" ]; then
  echo "Running Dalton database migrations (alembic_version_dalton)..."
  uv run alembic -c src/dalton/alembic.ini upgrade head
fi

echo "Database ready."
exec "$@"
