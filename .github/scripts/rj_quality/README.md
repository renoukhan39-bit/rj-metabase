# RJ quality gate

Before opening a PR, read [the tracker](https://github.com/renoukhan39-bit/rj-metabase/issues/1).
Use one PR for one feature. Link the actual issue with `Closes #8`, for example.
For work that keeps an issue open, use `Refs #1` or the appropriate reference.
Leave the tracker open. Include the following section with real observations.
Replace the illustrative result, record the tested revision, and list failures,
skips and unavailable checks with reasons.

```md
### Test evidence

- PASS `python3 -B -m unittest discover -s deploy/workspaces -v` — 16 passed, 0 failed, 0 skipped
```

The check requires a local issue reference and at least one reported passing
command in that section. It never executes PR text. A reviewer must verify
that the issue is correct, the evidence is accurate and the tests are sufficient.

## Local checks

Use Python 3.12, Bash and Git. Stage new files before planning. From the
repository root, substitute the correct base and path to your PR draft.

```sh
python3 -B .github/scripts/rj_quality/checks.py python .github/scripts/rj_quality
python3 -B .github/scripts/rj_quality/plan.py --base origin/main --body /path/to/pr.md
bash -n .github/scripts/rj_quality/integration.sh
docker compose -f docker-compose.local.yml config --quiet
docker build -f Dockerfile.local -t rj-metabase:local .
```

Run the applicable feature commands from [the workflow](../../workflows/ci-rj-quality.yml)
and the feature guide. The integration script requires a fresh GitHub-hosted
runner because several suites assume dedicated loopback ports and temporary
database volumes. Never use production accounts, customer data or a shared host.

## What runs

Every PR, including drafts and edits, reports one job called **RJ quality gate**.
Merge groups and manual dispatches run the full installed set. Pushes to `ci/**`
use the distinct name **RJ gate rehearsal** so they cannot satisfy the PR check.
The gate has read-only repository access. It runs policy tests and checks
the base Compose file and shell syntax even on Markdown-only PRs. A code or
configuration change runs a production build and a two-role API smoke test.
The job reuses that image across the installed feature suites. Currently open
features enter the job when their files are present in the checkout.

| Feature | Automated coverage when installed |
| --- | --- |
| Branding | Invitation and Learn link checks, HTTPS, appearance, frontend tests and types |
| Workspaces | Per-customer data, access denial, PostgreSQL backup and recovery |
| Billing | Webhooks, permissions, concurrency, quota rollback, H2 and PostgreSQL |
| Dashboard packs | Discovery, permissions, saving and sidebar |
| Portals | Ticket and filter tests, package, Chrome and embedded dashboards |
| Money alerts | Known unsafe rollback guard, threshold editor, persistence, eligibility and delivery logic |
| Ask AI | Chrome, two roles and real billing with simulated inference |
| Briefings | Scheduling, retries, controlled delivery transports and image |
| Sync | Files, simulated Sheets, Chrome, real Metabase and PostgreSQL refresh |
| Connectors | Four provider fixtures through Chrome and a real warehouse |

The planner inspects tracked paths and deletions, including the base of a PR.
It refuses missing named files and missing prerequisites. Ask AI requires
billing in the tested tree. Connectors require sync. When billing and workspaces
are both present the real renderers run together. Add new features to
`plan.py`, the workflow, the integration script as applicable and the tests.
Keep the issue-to-suite mapping aligned with the tracker. The two checks in
`regressions.py` detect specific failures from #7 and #13. Verify replacement
links in the rendered UI and perform a populated downgrade test separately.

A nonzero command stops the job. Python service suites and Node TAP suites
also reject empty runs and skips. A passing check does not establish external
provider behavior, manual accessibility, a safe migration rollback or
independent approval. Keep those checks visible on the PR.

## Enabling merge enforcement

After this workflow is available on the target branch, an administrator can
require **RJ quality gate** from **GitHub Actions** for `main` under Settings →
Rules → Rulesets. Keep existing protections. Ensure the rule is active and
test a disposable failing change before relying on enforcement. Update older
branches so their test merge includes the workflow and add current PR evidence.
A failed Actions job only blocks merging when the relevant rule is enforced.
Review edits to this workflow and its scripts carefully. Branch protection and
review permissions are separate from the workflow.

[GitHub required-check guidance](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks)
