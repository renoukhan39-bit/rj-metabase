# Check saved Metabase questions against a proposed PostgreSQL schema

The BI schema gate checks the native questions you register in Git. It reports
the workspace and exact card IDs that would break before deploying a migration.
Use one document per workspace and database, such as [north.yaml](../../bi/north.yaml).
A document holds an explicit, empty warehouse schema and reviewed SQL. Never
commit credentials, customer rows, sensitive literals or raw API responses.

## Run locally

Use Python 3.12, Docker, Git, OpenSSL, Bash and jq on Linux or WSL 2. The runner
starts an empty, short-lived PostgreSQL 16 database bound to loopback. A new
non-superuser connection creates temporary tables for each workspace. There
is no connection to your application or production warehouse.

```sh
python3 -m venv /tmp/rj-schema-env
. /tmp/rj-schema-env/bin/activate
dir=services/bi-as-code
python3 -m pip install --only-binary=:all: -r "$dir/requirements.txt" coverage==7.10.7
python3 -m pip check
python3 "$dir/schema_gate.py" format bi/north.yaml --format json
bash "$dir/with-postgres.sh" python3 "$dir/schema_gate.py" check bi/north.yaml
bash "$dir/with-postgres.sh" bash "$dir/verify.sh" origin/main
```

`check` reads the named local document. `verify.sh` runs the tests and compares
**committed** Git objects at the given base and HEAD, including deletions.
Uncommitted edits cannot repair a broken revision. For a stacked change, use
its actual target instead of `origin/main`. Exit 0 means all registered cards
passed, 1 means a card failed, and 2 means the input or environment prevented
a valid comparison. Treat any nonzero result as a release blocker.

## Register questions

1. With an authorized Metabase session, fetch `GET /api/card/{id}` for each
   question. Collect the responses into a private JSON array outside the
   repository. Use one workspace and database per export. The application
   enforces the caller's permissions. The exporter does not connect to it.
2. Prepare a schema document containing `version: 1`, `workspace`, the numeric
   `database_id` and a `tables` map. Use the proposed migration's actual column
   names and types. For example, to use the schema in the checked-in example
   with your own authorized card responses for database 7, run these commands.

```sh
dir=services/bi-as-code
python3 "$dir/schema_gate.py" format bi/north.yaml | jq 'del(.cards)' > /tmp/rj-schema.json
python3 "$dir/schema_gate.py" export /tmp/rj-schema.json /path/to/private-cards.json --format yaml > /tmp/rj-proposed.yaml
bash "$dir/with-postgres.sh" python3 "$dir/schema_gate.py" check /tmp/rj-proposed.yaml
```

3. Review the sanitized export, then commit the proposed document under
   `bi/<workspace>.yaml`, `.yml` or `.json`. Workspace and table names use
   lowercase ASCII letters, digits and underscores, starting with a letter.
   Both original native queries and single-stage MBQL native queries are
   supported. Dynamic parameters, visual queries and other SQL dialects require
   separate checks. Never silently discard an unsupported card.
4. Commit the corresponding schema change and query repair together. If
   `annual_cents` becomes `gross_cents` in the example, card 41 fails while
   42 continues to pass. Update the source column and keep the `arr_cents`
   alias. A new unrelated column is compatible. Restore the prior manifest
   and schema together when rolling back. Removing a workspace or card is
   deliberately blocked. Arrange a separately reviewed retirement before
   decommissioning registered content.

## Verification and audit

On each PR, GitHub runs the checker against the proposed merge and its base.
The checker rejects duplicate fields and IDs, ambiguous or missing columns,
invalid types and filter literals, changed output names, types or order,
cross-schema references, writes, SELECT INTO, wildcard projections and
unapproved functions. The
[implementation](schema_gate.py) lists the supported expressions and types.
Each file is limited to 1 MiB, 100 tables and 500 cards. The inventory limit
is 50 workspaces. Split larger deployments into reviewed batches.

PostgreSQL parses and binds every allowed SELECT in a read-only session.
The checker describes the prepared statement, then uses EXPLAIN without
ANALYZE. It never executes a registered question. A planner timeout after
successful binding reports `metadata_only` with the same output signature.
Syntax, type and binding errors fail. PostgreSQL runs with a 1.5-second
statement limit, a 500 ms lock timeout and a 512 MiB container limit.

The Actions step summary lists card decisions. The command below also emits
one `com.strataiq.r37.bi_schema_gate.v1` JSON event for an R03 workflow to
consume. It carries both revisions, workspace and database IDs, the normalized
manifest digest, card IDs, output signatures and decisions. It contains no
query text or customer rows. Keep the event with the GitHub run and its PR
review history. Only a trusted downstream workflow may act on verified
revisions and approvals. This checker never deploys changes or contacts R03.

```sh
dir=services/bi-as-code
bash "$dir/with-postgres.sh" python3 "$dir/schema_gate.py" ci --base origin/main
```

The production smoke test creates a native Metabase card, verifies the result
on a disposable warehouse, checks anonymous denial, imports the saved card
and reproduces a rename against actual PostgreSQL metadata. CI cannot discover
unregistered questions, infer migrations omitted from Git, check data semantics
or authorize production access. Verify totals, tenant filtering, grants and
the live migration separately before deployment.
