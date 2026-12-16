# RJ quality gate

## Before opening or updating a PR

1. Read [tracker #1](https://github.com/renoukhan39-bit/rj-metabase/issues/1), its
   claims and the linked issue. Search the default branch and open PRs, including
   drafts. Continue the existing PR when authorized. Check the last reviewed head,
   target and prerequisites before repeating work.
2. Reproduce the defect. Add a regression test and map each acceptance criterion
   to code, a test and an observed result. Check successful and denied operations,
   bad inputs, failures, persisted data, recovery and affected integrations.
3. Run the relevant commands in the [workflow](../../workflows/ci-rj-quality.yml)
   and the production build below on disposable data. Commit the tested changes.
   Use [the PR template](../../PULL_REQUEST_TEMPLATE.md) and verify the draft.
   Replace the base and draft path with the actual values.

```sh
python3 -B .github/scripts/rj_quality/checks.py python .github/scripts/rj_quality
bash -n .github/scripts/rj_quality/integration.sh
docker compose -f docker-compose.local.yml config --quiet
docker build -f Dockerfile.local -t rj-metabase:local .
git rev-parse HEAD
python3 -B .github/scripts/rj_quality/plan.py --base origin/main --body /path/to/pr.md
```

Use Python 3.12, Node.js 22, Bash and Git. Run the planner from a clean checkout that includes
the current base. For a stacked PR, use the parent branch as the base. The planner
prints the suites it would run. It does not execute them. The integration script
requires a disposable GitHub-hosted runner, dedicated ports and temporary volumes.
Keep customer data, recipient addresses, credentials and tokens out of test output.

## What to put in the description

Use one standalone issue link, such as `Closes #8` or `Refs #1` for maintenance.
Use `Refs #24` or `Refs #25` for a feature tracked directly on those roadmaps.
Closing keywords are reserved for standalone issues.
Complete the three-column table under `### Requirements and dependencies`.
Describe how to reproduce and verify the result. This example illustrates the
format of the last two required sections. Replace all values with real observations.

```md
### Test evidence

- Tested `abc1234` on Debian 13 with Python 3.12
- PASS `python3 -B -m unittest discover -s deploy/workspaces -v` — 16 passed, 0 failed, 0 skipped

### Handoff

- Next independent reviewer repeats isolation and restores one workspace.
- Remaining release operator verifies replacement-host recovery on staging.
```

Use the current PR head, 7 to 40 hexadecimal digits, and one line per test command.
Refresh it after every push. Record real failures, skips or unverified required tests
in the evidence section. The job stays red until these are resolved and rerun.
Describe non-counted build results, earlier failures and fixtures outside that section.
Put release-only checks and inapplicable cases in the handoff with reasons.
The independent reviewer verifies that all mandatory behavior is actually covered.
PR text is never executed.

## What runs in Actions

Every pull request, including drafts and description edits, and every merge group
gets **RJ quality gate**. Manual dispatch uses **RJ gate rehearsal**. A PR must
link a real repository issue. A closing claim needs an open issue. CI reads the
issue using a read-only token. The gate checks shell syntax, Compose and its own
tests even for Markdown-only maintenance. Other changes run a fresh production
build, a two-role API smoke test and every feature suite installed in the test
merge. Merge groups and manual runs exercise the installed tree without PR text.

| Issue | Coverage when installed |
| --- | --- |
| #2 Branding | Invitation and Learn links, HTTPS, appearance, frontend and types |
| #3 Workspaces | Per-customer data, access denial, PostgreSQL backup and recovery |
| #4 Billing | Webhooks, permissions, concurrency, quota rollback, H2 and PostgreSQL |
| #8 Dashboard packs | Discovery, permissions, saving and sidebar |
| #10 Portals | Ticket and filter tests, packaging, Chrome and embedded dashboards |
| #12 Money alerts | Rollback guard, threshold editor, persistence, eligibility and delivery |
| #15 Ask AI | Chrome, two roles and real billing with simulated inference |
| #17 Briefings | Scheduling, retries, controlled delivery transports and image build |
| #19 Sync | Files, simulated Sheets, Chrome, real Metabase and PostgreSQL refresh |
| #21 Connectors | Four provider fixtures through Chrome and a real warehouse |

`plan.py` checks tracked files and deletions. A new roadmap feature or a PR
claiming to close one must change its mapped tests. Ask AI needs billing and
connectors need sync in the tested tree. When billing and workspaces coexist
the gate runs their deployment renderers together. `regressions.py` detects
two known unsafe patterns. Rendered links and populated migration recovery
still need independent verification.

Python and Node runs must be nonempty with no skipped or pending tests.
Every discovered `test_*.py` module must contribute a test. The standalone
`services/data-sync/test_business_live.py` runs separately in the required
connector integration step against Chrome, Metabase and PostgreSQL.
Each Node file runs in its own process and must register a passing case using
`node:test`. The gate reads the TAP reporter file separately from console
output. This prevents a file containing only comments from counting as a pass.
Jest must report the selected files, positive passes and no failures or skips.
The Clojure runner must report the selected minimum test count, positive
assertions and zero errors or failures. The job summary checks actual step
outcomes and requires each selected integration block to record completion.
A missing, skipped or failing required step fails the gate. Inspect the first
failure in the Actions log before interpreting later missing steps.

## Adding a feature after the first ten

Use the real issue number. A non-documentation closing PR, or a change under
the product directories listed in `PRODUCT_ROOTS`, needs a changed regression
test that this gate actually runs. Use one of the following routes.

- Extend a test already selected for the installed feature. Use `smoke.py`
  for behavior that needs the production application.
- For a dependency-free regression, add a `test_<feature>.py` unittest module
  in this directory. Discovery runs these before the build. Each such module
  must contribute tests. A file with no discovered cases fails.
- For a new standalone suite, add the issue and required paths in `plan.py`,
  wire the runner into the workflow and integration script as applicable,
  and check its completion in `report.py`. Include positive and failing cases
  in the policy tests. Update the tracker with the failure this test prevents.

The gate checks paths and runner outcomes. An independent reviewer must confirm
that the assertions cover the reported defect and that the release evidence is
adequate. A changed test file alone cannot establish relevance.

## Require the check on main

1. After review and adoption, confirm the workflow is on `main` and a PR run
   has reported **RJ quality gate** from GitHub Actions.
2. An administrator can import [main-ruleset.json](main-ruleset.json) under
   [Settings → Rules → Rulesets](https://github.com/renoukhan39-bit/rj-metabase/settings/rules).
   Check for existing protections first. The proposed rule applies only to `main`,
   requires up-to-date changes, has no bypass list and also affects direct pushes.
   Review these choices before activation. Committing this JSON has no settings effect.
3. Use a disposable PR to verify that a missing result produces a red check and
   that GitHub blocks merging. Restore genuine evidence and verify the current
   run. Refresh existing PRs against the adopted workflow in dependency order.
   The reviewer checks approval, conversations and external verification separately.

[GitHub ruleset management](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/managing-rulesets-for-a-repository)
· [Required check troubleshooting](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks)
