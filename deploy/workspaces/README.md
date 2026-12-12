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
specific RJ image tag or digest. Avoid exporting overrides in the shell.
The following functions check the resolved configuration for missing or
reused passwords and encryption keys before applying it. Keep the secrets
file private. Plain `docker compose config` can print the secrets.

```sh
workspace_compose() {
  docker compose --env-file "$state/secrets.env" -f "$state/compose.json" "$@"
}
workspace_admin() {
  python3 deploy/workspaces/admin.py --env-file "$state/secrets.env" -f "$state/compose.json" "$@"
}
apply_workspaces() {
  python3 deploy/workspaces/compose.py "$state/inventory.json" > "$state/compose.next.json" &&
    python3 deploy/workspaces/admin.py --env-file "$state/secrets.env" -f "$state/compose.next.json" check &&
    mv "$state/compose.next.json" "$state/compose.json" &&
    workspace_compose up -d --remove-orphans
}
apply_workspaces
workspace_compose port app-acme 8080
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

## Add or retire a workspace

Keep workspace IDs and the Compose project name stable. They identify the
volumes that hold users, dashboard definitions and connection details. To add a
customer, append its two new secrets, add the ID in `setup` mode, and repeat the
setup and publish steps. Keep the gateway's certificate volume across upgrades.
Review the complete inventory before applying it. Compose removes orphaned
containers, including services left out by accident. If you use extra services,
render them into the same project on every apply.

To retire a customer, make a final backup, remove its ID from `workspaces` and
`restored_databases`, if present, and apply. Compose retains the named volume.
Never reuse a retired ID for another customer. Use `workspace_compose down`
to stop the whole deployment and preserve its data.

## Back up a workspace

Use a fresh directory for each snapshot. Run one operation at a time with the
applied configuration, the running application and its original encryption key.

```sh
umask 077
mkdir -p "$state/backups"
snapshot="$state/backups/acme-$(date -u +%Y%m%dT%H%M%SZ)"
workspace_admin backup acme "$snapshot"
```

The command checks the running application's database name and key. It streams a
PostgreSQL custom archive into `metabase.dump` and writes `manifest.json` last.
Keep both files. Only use completed backups from a trusted operator. The HMAC
binds the archive to this workspace ID and key. The archive contains sensitive
data in **unencrypted** form. Encrypt backups for storage off the host and
securely retain the original encryption key separately. Back up the inventory,
secrets, certificate volume, warehouse data and any extra services separately.
The application database holds the connection details, users and dashboards.

## Recover one workspace

Use the same image versions and allow disk space for another database. Schedule
a maintenance window for this customer. A change in published routes can briefly
restart the shared gateway. Pause scheduled deliveries and external writes
before recovery. A private application can still run background jobs.

1. Save the current inventory and database selection for rollback. Set only
   `acme` to `setup`, run `apply_workspaces`, and confirm its public route is
   gone. On a replacement host, provision the same ID privately with the
   original key. Set `snapshot` to the directory containing the two backup files.
2. Run `workspace_admin restore acme "$snapshot"`. The command checks the
   private configuration, workspace and archive before creating a new database
   in Acme's PostgreSQL service. It restores in one transaction and prints the
   new name on success. The original database remains selected. On failure,
   keep the previous selection and inspect any unselected database privately.
3. Add the returned name to the top-level `restored_databases` mapping in
   `inventory.json`. Keep the other IDs and any existing selections intact.
   For example, substitute the actual name for the one shown here.

   ```json
   {
     "domain": "analytics.example.com",
     "workspaces": {"acme": "setup", "northwind": "live"},
     "restored_databases": {"acme": "metabase_restore_0123456789abcdef"}
   }
   ```

4. Run `apply_workspaces` and `workspace_compose port app-acme 8080`. Sign in
   privately, open a known dashboard and run a warehouse query. Review restored
   accounts and sessions before publishing. Check Northwind independently.
5. Keep the selection, change Acme to `live`, apply and repeat the checks over
   HTTPS. Future backups use the selected database. Resume scheduled work once
   the checks pass.

To roll back, first make Acme private again and preserve any new writes. Restore
its previous selection, removing just Acme's entry if it used the original
`metabase` database. Apply and verify privately before publishing. A switch
between databases does not reconcile writes. Retain the previous database until
you have verified recovery and met your retention requirements.

## Verify

```sh
python3 -m unittest discover -s deploy/workspaces -v
bash deploy/workspaces/smoke.sh
```

The smoke test uses the built RJ image, Docker Compose, Bash 4+, OpenSSL, curl
8+ and jq. It starts a disposable project on loopback ports, provisions two
admins, connects a warehouse and creates a dashboard in each workspace. It
backs up and recovers one while checking the other over HTTPS. It checks the
original database, verifies the recovered one privately, then publishes both.
It signs in at each hostname, opens the saved dashboard, queries
customer-specific rows and checks that the other customer's session is rejected.
It removes its test volumes on exit.
