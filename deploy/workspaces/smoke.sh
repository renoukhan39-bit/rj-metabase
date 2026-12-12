#!/usr/bin/env bash
# Exercise two real Metabase instances in a disposable Compose project.
set -euo pipefail
umask 077
docker compose version >/dev/null
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d)
project="rj-workspaces-test-$(openssl rand -hex 6)"
compose=(docker compose -p "$project" -f "$tmp/compose.json")
admin=(python3 "$here/admin.py" -p "$project" -f "$tmp/compose.json")
http=(curl --noproxy '*' --silent --show-error --max-time 30)

cleanup() {
  if [[ -s "$tmp/compose.json" ]]; then
    "${compose[@]}" down --volumes --remove-orphans
  fi
  rm -rf "$tmp"
}
trap cleanup EXIT
for id in ACME NORTHWIND; do
  export "RJ_${id}_DB_PASSWORD=$(openssl rand -hex 32)"
  export "RJ_${id}_ENCRYPTION_KEY=$(openssl rand -hex 32)"
done

start_workspaces() {
  jq --arg acme "$1" --arg northwind "$2" --arg restored "${3:-}" '
    .domain = "localhost" | .workspaces = {acme:$acme, northwind:$northwind} |
    if $restored != "" then .restored_databases = {acme:$restored} else . end' \
    "$here/example.json" > "$tmp/inventory.json"
  # Use ephemeral loopback ports even if a production gateway is running on the same host.
  python3 "$here/compose.py" "$tmp/inventory.json" | jq '
    .services.gateway.ports = [
      {"target": 80, "host_ip": "127.0.0.1"},
      {"target": 443, "host_ip": "127.0.0.1"}
    ]' > "$tmp/compose.json"
  "${compose[@]}" config --quiet
  "${admin[@]}" check
  "${compose[@]}" up -d
}

start_workspaces setup setup
if RJ_NORTHWIND_DB_PASSWORD="$RJ_ACME_DB_PASSWORD" "${admin[@]}" check > "$tmp/duplicate" 2>&1; then
  echo "Expected reused database password to be refused" >&2
  exit 1
fi
grep -q 'reused MB_DB_PASS' "$tmp/duplicate"
if grep -qF "$RJ_ACME_DB_PASSWORD" "$tmp/duplicate"; then exit 1; fi
echo "Verified distinct resolved credentials and redacted refusal"
declare -A sessions passwords databases dashboards
for id in acme northwind; do
  base="http://$("${compose[@]}" port "app-$id" 8080)"
  "${http[@]}" -f --retry 120 --retry-all-errors --retry-delay 3 --retry-max-time 360 \
    "$base/api/health" > /dev/null
  token=$("${http[@]}" -f "$base/api/session/properties" | jq -er '."setup-token"')
  passwords[$id]="A1!$(openssl rand -hex 16)"
  payload=$(jq -n --arg token "$token" --arg email "$id@example.com" --arg site "$id" \
    --arg password "${passwords[$id]}" \
    '{token:$token, user:{email:$email, password:$password, first_name:"Workspace", last_name:"Admin"}, prefs:{site_name:$site}}')
  sessions[$id]=$("${http[@]}" -f --json "$payload" "$base/api/setup" | jq -er '.id')
  auth=(-H "X-Metabase-Session: ${sessions[$id]}")
  dashboards[$id]=$("${http[@]}" -f "${auth[@]}" --json "{\"name\":\"$id dashboard\"}" \
    "$base/api/dashboard" | jq -er '.id')

  # Give this disposable workspace an actual warehouse connection distinct from its application DB.
  warehouse_password=$(openssl rand -hex 32)
  "${compose[@]}" exec -T "db-$id" psql -U metabase -v ON_ERROR_STOP=1 \
    -v pw="$warehouse_password" -v workspace="$id" <<'SQL'
CREATE ROLE warehouse_user LOGIN PASSWORD :'pw';
CREATE DATABASE warehouse OWNER warehouse_user;
\connect warehouse
SET ROLE warehouse_user;
CREATE TABLE customer (workspace text NOT NULL);
INSERT INTO customer VALUES (:'workspace');
SQL
  payload=$(jq -n --arg id "$id" --arg password "$warehouse_password" '{
    name: ($id + " warehouse"), engine:"postgres",
    details:{host:("db-" + $id), port:5432, dbname:"warehouse", user:"warehouse_user", password:$password}
  }')
  databases[$id]=$("${http[@]}" -f "${auth[@]}" --json "$payload" "$base/api/database" | jq -er '.id')
done

# Take a snapshot, then make one change that must survive only in the original database.
"${admin[@]}" backup acme "$tmp/acme"
acme_private="http://$("${compose[@]}" port app-acme 8080)"
acme_auth=(-H "X-Metabase-Session: ${sessions[acme]}")
"${http[@]}" -f "${acme_auth[@]}" --json '{"name":"after backup"}' "$acme_private/api/dashboard" | jq -e '.id > 0'
if "${admin[@]}" restore northwind "$tmp/acme" > "$tmp/foreign" 2>&1; then exit 1; fi
grep -q 'does not belong' "$tmp/foreign"
if RJ_ACME_ENCRYPTION_KEY="$(openssl rand -hex 32)" "${admin[@]}" restore acme "$tmp/acme" > "$tmp/key" 2>&1; then
  exit 1
fi
grep -q 'backup verification failed' "$tmp/key"
echo "Verified foreign workspace and changed key refused before recovery"

# Publish Northwind first. Its application and database must stay in place while Acme recovers privately.
start_workspaces setup live
northwind_app=$("${compose[@]}" ps -q app-northwind)
northwind_db=$("${compose[@]}" ps -q db-northwind)
test -n "$northwind_app"
test -n "$northwind_db"
if "${admin[@]}" restore northwind "$tmp/acme" > "$tmp/live" 2>&1; then exit 1; fi
grep -q 'change to setup mode' "$tmp/live"
for attempt in {1..30}; do
  if "${compose[@]}" exec -T gateway cat /data/caddy/pki/authorities/local/root.crt > "$tmp/ca.pem" 2>/dev/null; then
    break
  fi
  sleep 1
done
test -s "$tmp/ca.pem"
verify_northwind() {
  local address
  address=$("${compose[@]}" port gateway 443)
  "${http[@]}" -f --cacert "$tmp/ca.pem" --connect-to "northwind.localhost:443:$address" \
    --retry 120 --retry-all-errors --retry-delay 3 --retry-max-time 360 \
    -H "X-Metabase-Session: ${sessions[northwind]}" \
    "https://northwind.localhost/api/dashboard/${dashboards[northwind]}" | jq -e '.name == "northwind dashboard"'
}
verify_northwind
restored=$("${admin[@]}" restore acme "$tmp/acme")
[[ "$restored" =~ ^metabase_restore_[a-f0-9]{16}$ ]]
verify_northwind
start_workspaces setup live "$restored"
acme_private="http://$("${compose[@]}" port app-acme 8080)"
"${http[@]}" -f --retry 120 --retry-all-errors --retry-delay 3 --retry-max-time 360 \
  "$acme_private/api/health" > /dev/null
"${http[@]}" -f "${acme_auth[@]}" "$acme_private/api/dashboard" | jq -e \
  '([.[].name] | index("acme dashboard") != null and index("after backup") == null)'
original=$("${compose[@]}" exec -T db-acme psql -U metabase -d metabase -At -v ON_ERROR_STOP=1 \
  -c "SELECT count(*) FROM report_dashboard WHERE name = 'after backup'")
test "$original" = 1
verify_northwind
test "$northwind_app" = "$("${compose[@]}" ps -q app-northwind)"
test "$northwind_db" = "$("${compose[@]}" ps -q db-northwind)"
echo "Verified restored and original databases, Northwind dashboard and unchanged Northwind containers"

start_workspaces live live "$restored"
tls_address=$("${compose[@]}" port gateway 443)
for id in acme northwind; do
  other=acme
  if [[ $id == acme ]]; then other=northwind; fi
  base="https://$id.localhost"
  https=("${http[@]}" --cacert "$tmp/ca.pem" --connect-to "$id.localhost:443:$tls_address")
  "${https[@]}" -f --retry 120 --retry-all-errors --retry-delay 3 --retry-max-time 360 \
    "$base/api/health" > /dev/null
  "${https[@]}" -f -H "X-Metabase-Session: ${sessions[$id]}" "$base/api/user/current" | \
    jq -e --arg email "$id@example.com" '.email == $email'
  login=$(jq -n --arg username "$id@example.com" --arg password "${passwords[$id]}" \
    '{username:$username, password:$password}')
  session=$("${https[@]}" -f --json "$login" "$base/api/session" | jq -er '.id')
  auth=(-H "X-Metabase-Session: $session")
  "${https[@]}" -f "${auth[@]}" "$base/api/user/current" | jq -e --arg email "$id@example.com" '.email == $email'
  "${https[@]}" -f "${auth[@]}" "$base/api/user" | jq -e \
    --arg own "$id@example.com" --arg other "$other@example.com" \
    '([.data[].email] | index($own) != null and index($other) == null)'
  "${https[@]}" -f "${auth[@]}" "$base/api/dashboard" | jq -e \
    --arg own "$id dashboard" --arg other "$other dashboard" \
    '([.[].name] | index($own) != null and index($other) == null)'
  "${https[@]}" -f "${auth[@]}" "$base/api/dashboard/${dashboards[$id]}" | jq -e \
    --arg own "$id dashboard" '.name == $own'
  "${https[@]}" -f "${auth[@]}" "$base/api/database" | jq -e \
    --arg own "$id warehouse" --arg other "$other warehouse" \
    '([.data[].name] | index($own) != null and index($other) == null)'
  query=$(jq -n --argjson database "${databases[$id]}" \
    '{database:$database, type:"native", native:{query:"select workspace from customer"}}')
  "${https[@]}" -f "${auth[@]}" --json "$query" "$base/api/dataset" | jq -e \
    --arg own "$id" '.status == "completed" and .data.rows == [[$own]]'
  status=$("${https[@]}" -o /dev/null -w '%{http_code}' \
    -H "X-Metabase-Session: ${sessions[$other]}" "$base/api/dashboard")
  test "$status" = 401
  status=$("${https[@]}" -o /dev/null -w '%{http_code}' -X POST "$base/api/setup")
  test "$status" = 403
  echo "$id passed HTTPS login, session isolation, dashboards, database list, warehouse query and setup denial"
done
"${admin[@]}" backup acme "$tmp/acme-recovered"
echo "Verified a fresh backup from the selected recovery database"
