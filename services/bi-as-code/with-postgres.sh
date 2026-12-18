#!/usr/bin/env bash
# Launch a fresh empty cluster. No application databases or operator DSNs.
set -euo pipefail
export POSTGRES_PASSWORD RJ_BI_PASSWORD RJ_BI_PORT
POSTGRES_PASSWORD=$(openssl rand -hex 32)
RJ_BI_PASSWORD=$(openssl rand -hex 32)
container=$(docker run -d --rm --cpus=2 --memory=512m --pids-limit=128 \
  -e POSTGRES_PASSWORD -p 127.0.0.1::5432 postgres:16)
trap 'docker stop -t 2 "$container" >/dev/null' EXIT
unset POSTGRES_PASSWORD
RJ_BI_PORT=$(docker port "$container" 5432/tcp | cut -d: -f2)
for _ in {1..50}; do
  if docker exec "$container" pg_isready -h 127.0.0.1 -U postgres >/dev/null; then break; fi
  sleep 1
done
printf "CREATE ROLE bi_planner LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '%s';\n" "$RJ_BI_PASSWORD" |
  docker exec -i "$container" psql -U postgres -v ON_ERROR_STOP=1 -q
"$@"
