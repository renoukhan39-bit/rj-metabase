# Mandatory Feature Implementation, Testing & Verification Guide

These rules apply to every developer, contributor and AI agent working on RJ Metabase. The repository copy is authoritative. Keep this issue open as the permanent reference. Changes to this standard must update the issue, the PR template, agent instructions and contributor documentation together.

## Required for every feature and fix

1. **Read the entire issue.** Check edits, comments, linked trackers, claims, dependencies, open PRs, deployment instructions and the target branch. Continue the existing implementation when authorized. Turn each requirement into an observable acceptance criterion. Resolve ambiguous or contradictory requirements before claiming completion.
2. **Trace the real path.** Follow the UI or CLI through the API, authentication and tenant checks, storage, workers, caches and external services. Reuse existing abstractions. Identify all callers, old data, permissions, supported editions and upgrade constraints. Respect the core freeze and adapter boundaries for roadmap work.
3. **Demonstrate the failure.** Reproduce a bug on the base revision. For a new feature, specify a missing observable behavior. Write a regression that fails for that reason. Save the failing input, expected result and actual result without secrets. Revert a key change locally to confirm that the test detects it.
4. **Implement the full path.** Remove stubs, fake successes, sample IDs, hardcoded responses and new suppression directives. Exercise at least two different inputs or users. Check the downstream effect using an independent oracle, such as expected totals calculated from fixture rows. A screenshot, count of returned objects or mock invocation alone is insufficient.
5. **Run unit, integration and end-to-end checks.** Test the smallest decision, its real boundary and the complete user journey in a production build. Include empty, malformed, boundary, denied and failing cases. Read back persisted state from a fresh session. Prove that an error leaves the right state, retries are safe and unrelated tenants and existing behavior remain intact. Run the affected existing suites and the combined gate.
6. **Review security, dependencies and resources.** Check authorization on the server, input limits, sensitive output, secret handling, dependency changes, backward compatibility and expected time, memory and storage cost. Run applicable checks below. Record reasons and a reviewer for each inapplicable category.
7. **Build, lint and verify docs.** Run formatting, static analysis, type checks, the production build and applicable packaging checks. Verify examples, routes, configuration defaults, setup, migration and rollback instructions from a clean checkout. Follow the documentation ownership policy in AGENTS.md. Explicitly flag any outstanding writer handoff.
8. **Supply verifiable evidence.** Map each criterion to implementation, test and observed result. Include the exact head, base, environment, commands, nonzero counts, coverage, red and green observations, workflow links and any limitations. Repeat after every push. Separate provider simulations from live staging evidence. Never paste tokens, customer data or private payloads.

## Additional checks when relevant

| Change | Required proof |
| --- | --- |
| UI, branding, embedding | Production browser and HTTPS where used. Exercise navigation, keyboard access, loading, failure, refresh, saved settings, links, uploads and denied writes. Use two clients with overlapping IDs and verify each filter and series against real fields. |
| APIs and providers | Test request and response schemas, status codes, error bodies, authorization, pagination, nulls, partial success, timeouts and older clients. Verify OpenAPI or generated types where applicable. Confirm storage and billing effects after each response. |
| Billing, jobs, sync or shared state | Synchronize competing callers at the final available slot. Assert exact winners, committed rows, quota, retries, idempotency and cleanup across restart. Test duplicate, delayed and out-of-order deliveries. Repeat races against each supported database. |
| SQL, schema or migration | Start with populated old data. Test install, upgrade, reads and writes, rollback or a safe refusal, recovery and re-upgrade. Include H2 and PostgreSQL where supported. Compare preview and saved queries to independently computed values. |
| Authentication, untrusted input, new dependencies | Exercise anonymous, ordinary member, administrator and cross-tenant requests. Cover expired and revoked grants, injection and unsafe URLs or file content as applicable. Check lockfile integrity, advisories, secret scans and runtime compatibility. |
| Heavy query, import, rendering or background workload | Set a budget from the issue or a measured baseline. Record hardware, data size, elapsed distribution, memory, spill, descriptors and cleanup. Compare like for like and fail regressions. The federation suite exercises a 10M by 10K join and spill bounds. |
| Platforms, packaging or SDK | Build the shipped image, wheel or bundle. Test supported runtimes, operating systems, fresh installs and upgrades. Verify old clients, environment variables, stored settings and wire formats. |
| CI or policy | Run both accepted and deliberately defective fixtures. Test stale evidence, deleted files, skipped tests, false success, dependency errors and missing results. Verify enforcement on GitHub. No production credentials in PR jobs. |

Documentation-only maintenance still needs a real issue, checked examples, working links, synchronized guidance, static checks, gate tests and recorded evidence. It cannot be used to claim a product implementation.

## Commands from the repository root

Use Git with LFS, Bash, Python 3.12 in a virtual environment, Node 22, the pinned Bun version, Chromium or Chrome, Docker with Compose and a disposable database. Follow the [gate runbook](https://github.com/renoukhan39-bit/rj-metabase/blob/main/.github/scripts/rj_quality/README.md) for tool versions and isolation. Run the relevant commands before opening a PR. Use the actual target in place of `origin/main` for stacked changes.

```sh
git fetch origin main
git diff --check origin/main...HEAD
python3 -m pip install coverage==7.10.7 ruff==0.14.5 PyYAML==6.0.3
gate=.github/scripts/rj_quality
python3 -B "$gate/guide.py"
bash "$gate/coverage.sh" "$gate"
bash "$gate/standards.sh" origin/main
bash -n "$gate/integration.sh"
docker compose -f docker-compose.local.yml config --quiet
docker build -f Dockerfile.local -t rj-metabase:local .
git rev-parse HEAD
python3 -B "$gate/plan.py" --base origin/main --body /tmp/pr.md
```

Save your completed description outside the checkout as `/tmp/pr.md` before the last command. The planner lists required suites. Run those suites too. For the installed services use the following commands.

```sh
python3 -m pip install -r services/data-sync/requirements.txt xlwt==1.3.0 playwright==1.55.0
npm install --prefix /tmp/rj-browser --ignore-scripts playwright@1.66.0
export NODE_PATH=/tmp/rj-browser/node_modules
for suite in deploy/workspaces services/rj-billing services/briefings services/data-sync; do
  bash "$gate/coverage.sh" "$suite" || exit 1
done
python3 -B "$gate/checks.py" overlay
python3 -B "$gate/checks.py" node services/rj-billing/server.test.js
RJ_BROWSER_TEST=1 RJ_BILLING_TEST=1 python3 -B "$gate/checks.py" node services/ask-ai/test.mjs
python3 -B "$gate/checks.py" node deploy/client-portals/test/*.test.mjs
npm --prefix deploy/client-portals run build
python3 -B services/data-sync/browser.py
python3 -B "$gate/regressions.py" "branding alerts"
```

For core changes use the repository development environment and generated ClojureScript. Add tests for the changed namespaces and components. These examples cover existing risk areas.

```sh
bun install --frozen-lockfile
bun run type-check
bun run test-unit-agent --runInBand period-change.unit.spec AutomaticDashboardApp.unit.spec
./bin/test-agent --oss :only '[metabase.upload.parsing-test metabase.appearance.settings-test]'
bun bin/verify-doc-links/verify-doc-links.ts
bash docs/util/check-links.sh
```

For the adapter suites use isolated Python environments and the exact install, coverage, database and live-test commands in [semantic metrics](https://github.com/renoukhan39-bit/rj-metabase/blob/main/.github/workflows/ci-semantic-metrics.yml) and [federation](https://github.com/renoukhan39-bit/rj-metabase/blob/main/.github/workflows/ci-federated-joins.yml). The combined integration script owns fixed ports and disposable volumes on a fresh GitHub-hosted VM. Never run it against a customer stack. Record any blocked local command and verify the equivalent hosted result before merge.

## Mandatory PR checklist

<!-- RJ checklist -->
- [ ] I mapped every acceptance criterion and dependency to code, a test and an observed result.
- [ ] I recorded a failing reproduction and a passing regression, or explained why a reproduction does not apply.
- [ ] I checked successful, invalid and denied operations, persistence, recovery and affected integrations.
- [ ] I reviewed security, dependencies, compatibility, concurrency, performance and rollback risks.
- [ ] I recorded commands, counts, coverage, build and static check results for this revision.
- [ ] I verified documentation and identified simulations, exclusions, remaining checks and their owners.
<!-- /RJ checklist -->

## Merge and release

Use one standalone `Closes #N` for a completed standalone issue or `Refs #N` for ongoing work, trackers and this guide. Complete the PR template. Never remove a regression, reduce a threshold, skip a required suite, silence a failure or approve your own change. Demonstrate equivalent or stronger behavior for any replacement test by reproducing the failure and checking the correction. Every new feature needs an executable regression registered in the gate.

For a personal repository with one writer, the owner or assigned agent reviews the implementation and records the acceptance evidence. GitHub verifies the owner, PR author, originating actor, source repository and sole writer for protected changes. The owner cannot submit a self-approval. Both automated checks remain mandatory. External contributions need a current approval by an independent writer. Teams also require an independent writer to approve verification changes. Check the [solo and team settings](https://github.com/renoukhan39-bit/rj-metabase/blob/main/.github/scripts/rj_quality/README.md#require-the-checks-on-main) before changing access.

The reviewer must inspect the implementation, repeat critical acceptance scenarios, compare assertions with the issue and verify current GitHub results on the proposed merge. Hold the PR for missing, cancelled, failing or incomplete mandatory checks. Passing automation cannot establish completeness. Confirm the published merge, close only completed standalone issues and link the merged PR on the corresponding tracker item. Keep each tracker open until every requirement is verified. Before release, verify real credentials, provider behavior, delivery destinations and deployment recovery in an authorized staging environment.

Read the [defect analysis and enforcement comparison](https://github.com/renoukhan39-bit/rj-metabase/blob/main/.github/scripts/rj_quality/REVIEW.md) for the failure modes these rules address.
