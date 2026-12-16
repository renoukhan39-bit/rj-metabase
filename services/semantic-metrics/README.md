# Declarative semantic metrics

Use one reviewed YAML file per metric. The [ARR example](arr.yaml) sums annual
subscription amounts in cents for active accounts in one workspace. The publisher
sends a structured query to the existing Metabase Clojure query processor. The
installed database driver generates the SQL. The result is a native Metabase
metric that saved charts and the metric API can reference by ID.

## Set up a publishing job

1. Use a trusted Linux or WSL 2 worker with Python 3.11 or later. From the
   repository root, install the CLI in a virtual environment.

   ```sh
   python3 -m venv ~/.venvs/rj-metrics
   . ~/.venvs/rj-metrics/bin/activate
   python -m pip install ./services/semantic-metrics
   ```

2. Connect a read-only warehouse and sync its metadata. The example expects
   `subscriptions(tenant_id TEXT, status TEXT, annual_cents INTEGER)`. Use canonical
   lowercase tenant IDs and exact string equality. Use integer minor units for money.
   Keep tenant isolation in the database or use separate [workspaces](../../deploy/workspaces/README.md).
   Every generated metric also filters `tenant_id` to the configured workspace.
3. Use a dedicated collection per workspace and access group. Only the publisher
   should have **Curate** permission there. Grant the publisher query-builder
   access to the required table. Give readers **View** on approved collections
   and disable ad hoc queries on the underlying warehouse. Restrict dependent
   charts, dashboards, exports and subscriptions to the same audience.
4. Set these values in protected deployment configuration. Get the numeric IDs
   from the target instance. A YAML file cannot choose the server, credentials,
   workspace, database, table ID, collection or authorization mode.

   ```sh
   export MB_URL=https://analytics.example.com
   export RJ_WORKSPACE=north RJ_DATABASE_ID=5 RJ_TABLE_ID=20 RJ_COLLECTION_ID=7
   export RJ_METRIC_ACL=metabase
   export RJ_METRICS_STATE="$HOME/.local/state/rj-metrics"
   mkdir -p -m 700 "$RJ_METRICS_STATE"
   ```

   Inject exactly one of `MB_API_KEY` and `MB_SESSION` through a secrets manager.
   Use HTTPS outside loopback. Run all writers against the same persistent private
   state directory on a filesystem with POSIX file locking. Keep the directory
   outside the checkout. Run publisher code only from a trusted build.

## Review, publish and query

```sh
rj-metric plan services/semantic-metrics/arr.yaml
rj-metric apply services/semantic-metrics/arr.yaml --approve "$REVIEWED_SHA256"
rj-metric query arr
```

`plan` validates the file and metadata, executes a scalar preview through
`POST /api/dataset` and returns JSON with the value, proposed action, revision,
card ID and an `approve` checksum for a change. Protect output like any report.
Review the definition and known total in Git. Set `REVIEWED_SHA256` to the
approved plan's `approve` value in the release job. The checksum binds the
destination, previous card ID and revision, and proposed compiled definition.
Use a protected approval step to control who can deploy. Warehouse rows may
change between preview and release.

`apply` repeats validation under the writer lock. It creates a metric once or
updates the existing metric in place, then reads the saved definition back.
An identical release reports `unchanged`. The short metric name and workspace
form the identity within a collection. Keep them stable. The label can change.

In the question editor, select the source table and summarize by the published
metric. Save the chart. It will follow the metric ID on future releases. Existing
charts with their own formulas need to be switched to the metric once.
`query` resolves the same ID and calls `POST /api/metric/dataset` as the caller.
The command returns the metric name, card ID and value. Empty sums return JSON
`null`. Row counts return zero for empty inputs.

## Supported definitions

Version 1 supports a narrow subset of MetricFlow's simple metric structure.
The semantic model name must match the synced table. Declare one measure and
reference its name in `type_params.measure`. Use lowercase identifiers of up to
63 characters starting with a letter, followed by letters, digits or underscores.

| Measure | Meaning of `expr` |
| --- | --- |
| `sum`, `average`, `min`, `max` | One numeric column |
| `count` | Omit to count rows, or supply a column to count non-null values |
| `count_distinct` | One column whose distinct non-null values are counted |

The optional `filter` map adds up to eight exact text comparisons joined with
AND. All scalar filter values are literal strings. The 32 KiB input limit,
closed schema and metadata checks reject aliases, duplicate keys, arbitrary
expressions, joins, raw SQL, unbound fields and tenant overrides.

## Metric permissions

`RJ_METRIC_ACL=metabase` uses the caller's Metabase permissions. To require a
SpiceDB check as well, set `RJ_METRIC_ACL=spicedb`, `R22_URL` to the authorization
service origin and `R22_TOKEN` to its credential in the trusted worker. Use a
credential scoped to permission checks. The caller ID comes from
`GET /api/user/current`. The check uses fully consistent reads on
`metric:north/arr` and a subject such as `user:north/42`. An example schema follows.

```zed
definition user {}
definition metric {
  relation reader: user
  relation editor: user
  permission view = reader + editor
  permission publish = editor
}
```

The publisher requires `publish` for preview and release and `view` for queries.
A denied, conditional or unavailable check stops the request. The CLI runs in a
trusted deployment boundary. Direct Metabase clients, including saved charts,
use native Metabase permissions. Keep those grants aligned with the approved
audience. The CLI cannot revoke independent Metabase access.

## Recovery

- Invalid YAML, missing fields, preview errors or a stale approval stop publication
  before the card write. Fix the input and review a new plan.
- Each write records the expected revision locally before the API request. If the
  response is lost, retry the approved command. A matching saved card is reused.
  If the outcome is uncertain, the publisher refuses another write. Stop writers,
  check the collection, card history and pending request, then reconcile the named
  state file. Remove that one file only after confirming the write never committed
  or after restoring the prior approved card. Re-plan before continuing.
- Keep the managed description intact. A checksum mismatch or multiple matching
  cards requires checking the version history and restoring the approved card.
  To roll back a published change, restore the prior YAML from Git, plan and
  approve it again. This preserves the ID used by dependent questions.
- Removing the CLI leaves published cards in place. No app schema migration or
  background service is needed.

## Verification

Run `python -B services/semantic-metrics/verify.py unit` after installation.
The [feature workflow](../../.github/workflows/ci-semantic-metrics.yml) builds
the app and runs `verify.py live` against a fresh instance, two disposable SQL
sources, an in-memory SpiceDB server and Chrome. Never point this provisioning
test at a populated instance. It creates disposable users and changes permissions.
