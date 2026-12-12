#!/bin/sh
# Run the test suite against Postgres from docker compose.
# Uses the database publicpapers_test, not the app database publicpapers.
set -eu
cd "$(dirname "$0")/.."

docker compose up -d db

ready=0
i=0
while [ "$i" -lt 15 ]; do
  if docker compose exec -T db pg_isready -U publicpapers -d publicpapers >/dev/null 2>&1; then
    ready=1
    break
  fi
  i=$((i + 1))
  sleep 2
done
if [ "$ready" -ne 1 ]; then
  echo "postgres did not become ready" >&2
  exit 1
fi

exists="$(docker compose exec -T db psql -U publicpapers -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = 'publicpapers_test'")"
if [ "$exists" != "1" ]; then
  docker compose exec -T db psql -U publicpapers -d postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE publicpapers_test"
fi

password="${POSTGRES_PASSWORD:-publicpapers}"
export PUBLICPAPERS_TEST_DATABASE_URL="postgresql+psycopg://publicpapers:${password}@127.0.0.1:5432/publicpapers_test"
if command -v python >/dev/null 2>&1; then
  py=python
else
  py=python3
fi
PYTHONPATH=. "$py" -m pytest "$@"
