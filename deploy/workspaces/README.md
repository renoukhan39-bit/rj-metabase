# Customer workspaces

One Docker Compose project runs the same RJ Metabase image for every customer.
Each workspace has its own Metabase process, PostgreSQL service, persistent
volume, database password and encryption key. A shared Caddy gateway routes
published hostnames to their respective workspaces. Budget memory for one JVM
and one PostgreSQL service per workspace.

## Create a deployment

Run these commands from the repository root on the Docker host. Use Python 3.8+
and Docker Compose v2.23.1+ with a current Docker Engine (28+ for loopback-only
port publishing). Point the workspace DNS names, such as
`acme.analytics.example.com`, at the host. Allow inbound TCP ports 80 and 443
for HTTPS certificate issuance and web access.

```sh
docker build -f Dockerfile.local -t rj-metabase:local .
umask 077
state="$HOME/rj-workspaces"
mkdir -p "$state"
cp deploy/workspaces/example.json "$state/inventory.json"
```

Edit the domain and workspace IDs in the inventory. Start each customer in
`setup` mode. Store secrets outside the checkout. For the example inventory,
run the following **once** to create a new secrets file. The subshell refuses
to overwrite an existing file.

```sh
(
  set -Ce
  for id in ACME NORTHWIND; do
    printf 'RJ_%s_DB_PASSWORD=%s\n' "$id" "$(openssl rand -hex 32)"
    printf 'RJ_%s_ENCRYPTION_KEY=%s\n' "$id" "$(openssl rand -hex 32)"
  done > "$state/secrets.env"
)
```

Workspace IDs map to environment variable names in uppercase, with hyphens
replaced by underscores. Set `RJ_METABASE_IMAGE` in the same file to deploy a
specific RJ image tag or digest. Render and apply the inventory with these
shell functions. Compose requires both secrets for every listed workspace.

```sh
dc() { docker compose --env-file "$state/secrets.env" -f "$state/compose.json" "$@"; }
apply_workspaces() {
  python3 deploy/workspaces/compose.py "$state/inventory.json" > "$state/compose.next" &&
    mv "$state/compose.next" "$state/compose.json" &&
    dc up -d --remove-orphans
}
apply_workspaces
dc port app-acme 8080
```

Open `http://` followed by the returned loopback address on the Docker host and
complete first-admin setup. For a remote host, forward the reported port over
SSH first. For example, if the reported port is 49152, run
`ssh -L 18081:127.0.0.1:49152 user@docker-host` and open
`http://localhost:18081`. Use a separate browser profile when bootstrapping
multiple customers on localhost so their cookies stay separate.

Change that customer's mode to `live`, run `apply_workspaces` again, and sign in
at `https://acme.analytics.example.com`. Publishing removes the loopback port.
The gateway connects only to published workspace networks and blocks the public
setup API. Add the customer's warehouse connections through its own Admin
settings using database credentials scoped to that customer.

## Add, restore or retire a workspace

Keep workspace IDs and the Compose project name stable. They identify the
volumes that hold users, dashboard definitions and connection details. To add a
customer, append its two new secrets, add the ID in `setup` mode, and repeat the
setup and publish steps. Back up each workspace's PostgreSQL database and its
encryption key together. Keep the gateway's certificate volume across upgrades.

For a restore, switch the workspace to `setup` before replacing its database.
Verify the restored admin account and content privately, then publish it again.
To retire a customer, remove its ID from the inventory and apply. Compose
removes the orphaned containers and retains the named data volume. Use
`dc down` to stop the deployment and preserve its data.

## Verify

```sh
python3 -m unittest discover -s deploy/workspaces -v
bash deploy/workspaces/smoke.sh
```

The smoke test uses the built RJ image, Docker Compose, Bash 4+, OpenSSL, curl
8+ and jq. It starts a disposable project on loopback ports, provisions two
admins, connects a warehouse and creates a dashboard in each workspace, then
publishes both. It signs in at each hostname, opens the saved dashboard, queries
customer-specific rows and checks that the other customer's session is rejected.
It removes its test volumes on exit.
