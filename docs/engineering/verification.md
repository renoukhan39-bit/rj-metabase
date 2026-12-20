# RJ Metabase Engineering Verification Standard

Every feature PR and 5-feature production batch on `renoukhan39-bit/rj-metabase` must satisfy all 4 production layers and pass every local and CI verification command with zero errors and zero warnings.

## 4-Layer 100% Production Completion Checklist
1. **Layer 1 — Real Persistence & SQL Migrations**: Normalized SQL tables (`CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`) under `services/r37-platform/migrations/`, composite tenant-scoped unique/query indexes, optimistic `version` column, and live SQL repository classes. Zero volatile in-memory Map/dict runtime adapters in production routes.
2. **Layer 2 — Domain Logic & Real Cryptography**: `hashlib.sha256`, `hmac` SHA-256 + `hmac.compare_digest`, `AESGCM` AES-256-GCM, and `Ed25519` ONLY (zero FNV-1a, zero MD5, zero hardcoded signing secrets). Per-tenant degraded-mode sets & sliding-window circuit breakers (5 fails / 30s), per-tenant adaptive token-bucket rate limiters (429), `Idempotency-Key` deduplication (201/200/409), optimistic locking (`expected_version` -> 409), immutable `r37_usage_ledger` (DELETE never refunds), cascading deletes preventing resurrection, server-measured `time.perf_counter()` latency, Kahn's DAG cycle validation, CloudEvents 1.0 envelopes, and SSE progress streaming.
3. **Layer 3 — Centralized Fail-Closed Auth & Dedicated Validated Routes**: All routes authenticate exclusively via `R37AuthGuard` (DB `r37_api_keys` SHA-256 lookup + `r37_tenant_memberships` + validated `RJ_METABASE_SIGNING_SECRET` env secret). Zero trust in raw `x-tenant-id`, `x-actor-id`, `x-actor-roles`, or `x-actor-permissions`. Every feature ships its own dedicated Pydantic-v2-validated FastAPI router PLUS its exact roadmap slug alias route.
4. **Layer 4 — Mounted Interactive CRUD UI & Positive/Negative Tests**: Accessible CRUD UI mounted in `services/r37-platform/app.py` (`/r37-studio`) wired via authenticated `fetch()` (loading, empty, error, degraded, success states) plus full positive and negative `pytest` suites.

## Exact Local & CI Baseline Commands
```bash
ruff format --check services/r37-platform scripts/ci/run_pytest_json.py
ruff check services/r37-platform scripts/ci/run_pytest_json.py
node --test scripts/ci/verify-pr-evidence.test.mjs
RJ_METABASE_SIGNING_SECRET="ci-rj-metabase-verification-signing-secret-min-32-bytes" \
  python3 scripts/ci/run_pytest_json.py --report /tmp/r37-test-report.json -- services/r37-platform
node scripts/ci/verify-pr-evidence.mjs --test-report /tmp/r37-test-report.json
bash -n bin/verify-standalone
python3 .github/scripts/rj_quality/guide.py
```

## Tracker Safety Rule
NEVER write `Closes #1`, `Closes #24`, `Closes #25`, or `Closes #28`. Always reference `Part of #24 (<FEATURE_IDs>)` or `Part of #25 (<FEATURE_IDs>)`.
