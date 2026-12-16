#!/usr/bin/env bash
# Linux Docker only. Run against new disposable services, with no public listeners.
set -euo pipefail
cd "$(dirname "$0")"
tmp=$(mktemp -d)
containers=()
cleanup() {
    if (( ${#containers[@]} )); then
        docker stop -t 10 "${containers[@]}" >/dev/null || true
    fi
    rm -f "$tmp/clickhouse.xml"
    rmdir "$tmp"
}
trap cleanup EXIT
start() {
    local id
    id=$(docker run --rm --network host -d "$@")
    containers+=("$id")
}
export POSTGRES_DB=f42
POSTGRES_PASSWORD=$(openssl rand -hex 24)
CLICKHOUSE_PASSWORD=$(openssl rand -hex 24)
export POSTGRES_PASSWORD CLICKHOUSE_PASSWORD CLICKHOUSE_USER=f42
export RJ_PG="postgresql://postgres:$POSTGRES_PASSWORD@127.0.0.1:55442/f42?connect_timeout=10"
export RJ_CH=http://127.0.0.1:18142 RJ_CH_USER=f42 RJ_CH_PASSWORD="$CLICKHOUSE_PASSWORD"
install -m 644 clickhouse-test.xml "$tmp/clickhouse.xml"
start -e POSTGRES_PASSWORD -e POSTGRES_DB postgres:16 -c listen_addresses=127.0.0.1 -p 55442
start -e CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1 -e CLICKHOUSE_USER -e CLICKHOUSE_PASSWORD \
    -v "$tmp/clickhouse.xml:/etc/clickhouse-server/config.d/docker_related_config.xml:ro" \
    clickhouse/clickhouse-server:25.8
start -e MB_JETTY_HOST=127.0.0.1 -e MB_JETTY_PORT=8080 -e MB_DB_TYPE=h2 \
    -e MB_DB_FILE=/app/data/test -e MB_LOAD_SAMPLE_CONTENT=false \
    -e MB_ANON_TRACKING_ENABLED=false -e MB_CHECK_FOR_UPDATES=false "${RJ_TEST_IMAGE:-rj-metabase:federation}"
curl -fsS --retry 100 --retry-delay 3 --retry-all-errors --max-time 10 --retry-max-time 350 \
    http://127.0.0.1:8080/api/health
for id in "${containers[@]}"; do
    test "$(docker inspect -f '{{.State.Running}}' "$id")" = true
done
python verify.py live
