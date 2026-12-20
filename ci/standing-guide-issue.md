# Standing Governance & Verification Guide (`renoukhan39-bit/rj-metabase`)

This repository enforces the **4-Layer 100% Production Completion Standard** (`docs/engineering/verification.md`) alongside Issue `#28`:

1. Real persistent SQL tables & migrations (zero in-memory Map/dict runtime adapters).
2. Real cryptography (`SHA-256`, `HMAC-SHA256`, `AES-256-GCM`, `Ed25519`), per-tenant circuit breakers & rate limiters, optimistic locking, immutable usage ledgers, and CloudEvents 1.0 / SSE streaming.
3. Centralized fail-closed `R37AuthGuard` (`401`/`403` + `Cache-Control: no-store`) with zero raw identity header trust and 1 dedicated Pydantic-validated REST route + roadmap slug alias per feature.
4. Mounted interactive CRUD UI (`/r37-studio`) + positive and negative `pytest` regression suites verified by `.github/workflows/rj-metabase-verification-gate.yml`.

Always reference `Part of #24` or `Part of #25` — never auto-close master tracker issues.
