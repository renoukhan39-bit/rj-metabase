# Federated joins for RJ Metabase

Serve one approved dataset per workspace. Each read fetches Arrow batches from PostgreSQL,
ClickHouse or Parquet, joins them in an ephemeral DuckDB database and returns the result
over Arrow Flight. A ClickHouse view lets RJ Metabase use its existing driver and collection
permissions. The service requires no Metabase migration or source writes.

## Install and configure

Use Python 3.12 on Linux. From this directory, install into an isolated environment.

```sh
python3.12 -m venv /tmp/rj-join-env
. /tmp/rj-join-env/bin/activate
python -m pip install .
```

[example.json](example.json) joins ClickHouse events to a PostgreSQL account dimension
and groups revenue by region. Both tables must have a case-sensitive text `tenant_id`.
Use read-only credentials scoped to this workspace. Set the following in the service's
environment using a secret manager.

| Variable | Value |
| --- | --- |
| `RJ_PG` | PostgreSQL connection URI for `public.accounts`. Use `sslmode=verify-full` on remote connections and set `connect_timeout`. |
| `RJ_CH` | ClickHouse HTTPS origin for `default.events`. Plain HTTP is limited to literal loopback addresses. |
| `RJ_CH_USER`, `RJ_CH_PASSWORD` | ClickHouse source credentials with SELECT on the approved input only. |
| `RJ_FLIGHT_TOKEN` | Random secret for authenticated Flight, e.g. the output of `openssl rand -hex 32`. |

The plan is trusted operator configuration. Protect it from end-user edits. A connection
field names an environment variable. For ClickHouse the same prefix selects the user
and password. Each source filters by the fixed workspace before joining. The database
accounts and bucket policies should independently enforce that scope.

### Read with an authenticated client

Run `rj-join example.json`. The server only listens on `127.0.0.1`. A local client can
read the named dataset with the same secret.

```python
import os
import pyarrow.flight as flight

auth = b"Bearer " + os.environ["RJ_FLIGHT_TOKEN"].encode()
options = flight.FlightCallOptions(headers=[(b"authorization", auth)], timeout=90)
with flight.connect("grpc://127.0.0.1:8815") as client:
    table = client.do_get(flight.Ticket(b"revenue"), options).read_all()
    print(table.schema)
```

### Read from a saved question

ClickHouse 25.8's `arrowflight()` takes only an address and dataset name. Use this
mode **only in a dedicated network namespace shared by the service and one trusted
workspace's ClickHouse**. Every process with access to that loopback interface can
read the approved result. Never publish the Flight port or use this option on a shared
host network. The disposable Linux test runner is a single trusted workspace.

1. Start `rj-join example.json --port 18842 --trust-local-clickhouse`. This explicitly
   disables bearer authentication on loopback. Keep the source account separate from
   the account used by Metabase.
2. Run [example-view.sql](example-view.sql) as a dedicated view owner with permission
   to read Arrow Flight. ClickHouse 25.8 infers strings here. The view restores numeric
   types for this example's non-null columns. Use the typed Flight client for nullable
   data unless you have verified your view's null handling.
3. Grant only `SELECT ON default.north_revenue` to the Metabase ClickHouse user. Keep
   direct access to the sources and `READ ON ARROW_FLIGHT` restricted. Connect RJ
   Metabase to ClickHouse with that user and save this question in the workspace's
   restricted collection.

```sql
SELECT region, revenue, events FROM default.north_revenue ORDER BY region
```

### Edit a plan

The language accepts lowercase identifiers, qualified columns, `inner` or `left` equijoins
on like types, `sum(alias.field)` and `count(*)`. Plain projected columns become grouping
keys when aggregates are present. Every join adds a new right source. Types are
`string`, `bool`, `date`, `int64` and `decimal(18,2)`. Use exact decimal inputs for money.
The client can request a subset of the approved fields. It cannot provide SQL,
credentials, source addresses or a workspace.

For a third dimension, set `RJ_ZONES` to an absolute Parquet file path or a single
`s3://bucket/path/zones.parquet` object. The Arrow S3 client uses its normal AWS
credential chain. Grant the workspace role access only to the approved object. Add
this entry to `sources` and append the join below. Add `"zone": "zones.zone"` to `select`.
The Parquet file also needs a text `tenant_id`.

```json
{"zones": {"kind": "parquet", "connection": "RJ_ZONES", "columns": {"region": "string", "zone": "string"}}}
```

```json
{"kind": "inner", "left": "accounts.region", "right": "zones.region"}
```

### Limits and recovery

- The example allows 10 million rows per filtered input, 10,000 output rows and 16 MB
  of Arrow result data. Overflows and source failures reject the entire read. Callers
  can retry a failed read. Separate sources have independent snapshot times.
- The DuckDB buffer pool gets 256 MB and can spill up to 512 MB to a private temporary
  directory. Set `spill_mb` to zero to forbid spill. Use a private encrypted `TMPDIR`
  with a disk quota. Normal completion and handled errors remove the directory. Have
  the supervisor discard temporary storage after a hard kill.
- Arrow buffers, driver allocations and the result sit outside DuckDB's memory budget.
  Enforce a process memory limit separately. Each server admits one active read. The
  SQL sources have 60-second statement limits and a timer interrupts DuckDB at 120
  seconds. Configure network deadlines on the sources and client too.
- To roll back, revoke access to the view, remove dependent questions and the view,
  then stop the service. Source tables stay untouched.

## Reproduce the checks

From a fresh checkout with Docker on Linux, Chrome, Python 3.12 and the environment
above, run these commands in this directory. Set `CHROME_BIN` for Chromium.
Use an isolated runner with free loopback ports 8080, 18142, 18842, 19042, 19043 and
55442. The script creates disposable services and stops them on exit.

```sh
python -m pip install . -r requirements-test.txt
COVERAGE_CORE=sysmon coverage run --source=rj_federation verify.py unit
coverage report --fail-under=85
docker build -f ../../Dockerfile.local -t rj-metabase:federation ../..
bash test-live.sh
```

The performance check times three complete Flight reads from request to last batch,
including fetching 10 million ClickHouse events and 10,000 PostgreSQL accounts, the
join and aggregation into ten regions. It requires a median below 1.5 seconds on
loopback. Fixture setup, service startup and browser rendering are outside this timing.
The three-source test uses Moto for S3 and real Parquet reads through the Arrow SDK.
