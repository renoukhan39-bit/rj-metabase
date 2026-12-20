# RJ Metabase Security, CI & Governance Controls Inventory

## In-Repo Automated Controls
1. **Two-Job Verification Gate** (`.github/workflows/rj-metabase-verification-gate.yml`):
   - `RJ Metabase Policy`: Pinned commit-SHA actions + `step-security/harden-runner`, runs `verify-pr-evidence.test.mjs`, and validates PR body/diff on non-draft PRs.
   - `RJ Metabase Verification Gate`: Depends on `policy` (`needs.policy.result != 'success'` fails closed), runs `ruff check`, full `pytest` suite with JSON report, `verify-pr-evidence.mjs --test-report`, `bash -n bin/verify-standalone`, and `guide.py`.
2. **Fail-Closed PR Evidence & Diff Validator** (`scripts/ci/verify-pr-evidence.mjs` + `scripts/ci/verify-pr-evidence.test.mjs`): Blocks unchecked checklists, master-tracker auto-close keywords, skipped/focused tests, `continue-on-error: true`, spoofable identity headers, non-cryptographic hashes, and empty/failing/skipped test reports.
3. **Centralized Fail-Closed Auth Guard** (`services/r37-platform/auth_guard.py`): DB SHA-256 API key lookup (`r37_api_keys`) + active membership (`r37_tenant_memberships`) + HMAC-SHA256 Bearer/session verification with `Cache-Control: no-store`.
4. **Code Ownership** (`CODEOWNERS`): Protects `.github/workflows/`, `scripts/ci/`, `ci/`, `docs/engineering/`, `services/r37-platform/auth_guard.py`, `AGENTS.md`, and `CONTRIBUTING.md`.

## Host-Side Activation Commands
Run from a workstation authenticated with `gh auth login`:
```bash
bash ci/protect-main.sh renoukhan39-bit/rj-metabase
bash ci/install-standing-guide.sh renoukhan39-bit/rj-metabase
```
