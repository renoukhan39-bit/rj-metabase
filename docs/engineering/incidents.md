# RJ Metabase Engineering Incident & Root-Cause Catalog

| ID | Root Cause Audited | Affected Scope | Permanent Prevention Control |
|---|---|---|---|
| `INC-01` | Spoofable identity/role headers (`x-actor-roles`, `x-actor-permissions`, `x-actor-id`, unverified `x-tenant-id`) could bypass server-side RBAC and tenant boundaries. | API handlers across multi-tenant services | `services/r37-platform/auth_guard.py` (`R37AuthGuard`) + `scripts/ci/verify-pr-evidence.mjs` diff scanner rejecting raw identity header reads. |
| `INC-02` | Volatile in-memory dict/Map adapters lost state across restarts and hid real SQL constraint bugs. | Prototype adapters | `services/r37-platform/db.py` (`R37Database`) + normalized SQL migrations under `services/r37-platform/migrations/`. |
| `INC-03` | Hardcoded signing secrets or non-cryptographic hashes (FNV-1a/MD5) weakened signature integrity. | Token & audit seals | `get_validated_signing_secret()` enforcing `>= 32`-char `RJ_METABASE_SIGNING_SECRET` + `AESGCM`/`HMAC-SHA256`/`Ed25519` + CI diff gate rejecting `md5`/`fnv1a`. |
| `INC-04` | Master tracker issues (`#1`, `#24`, `#25`, `#28`) risk premature closure via `Closes #N` keywords. | PR descriptions & commit messages | `verify-pr-evidence.mjs` fails closed on `Closes/Fixes/Resolves #(1|24|25|28)`. |
| `INC-05` | Pinned contributor guide synchronization (`guide.py`) breaks if `CONTRIBUTING.md` checklist diverges from Issue `#28`. | `CONTRIBUTING.md`, `AGENTS.md`, `.github/PULL_REQUEST_TEMPLATE.md` | `rj-metabase-verification-gate.yml` executes `python3 .github/scripts/rj_quality/guide.py` on every push and PR. |
| `INC-06` | `DELETE` endpoints refunding consumed usage units allowed quota gaming. | Metering & billing ledgers | Append-only `r37_usage_ledger` in `db.py`; DELETE operations soft-delete resources only and never decrement ledger rows. |
