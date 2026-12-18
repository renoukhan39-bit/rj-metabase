# RJ quality gate

Read the [mandatory guide](../../../CONTRIBUTING.md), [pinned issue #28](https://github.com/renoukhan39-bit/rj-metabase/issues/28)
and [defect analysis](REVIEW.md) first. When the policy changes, update the issue body from the root guide
and run `python3 -B .github/scripts/rj_quality/guide.py` to check the entry points.
With authenticated GitHub CLI access add `--verify-issue`. PR preflight also reads
the live issue and fails if it is missing, closed, unpinned or differs from the
entire guide after normalizing line endings and surrounding whitespace.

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
python3 -m pip install coverage==7.10.7 ruff==0.14.5 PyYAML==6.0.3
tools=$(mktemp -d)
bash .github/scripts/rj_quality/install-tools.sh "$tools"
export PATH="$tools:$PATH"
bash .github/scripts/rj_quality/coverage.sh .github/scripts/rj_quality
bash .github/scripts/rj_quality/standards.sh origin/main
python3 -B .github/scripts/rj_quality/guide.py --verify-issue
bash -n .github/scripts/rj_quality/integration.sh
docker compose -f docker-compose.local.yml config --quiet
docker build -f Dockerfile.local -t rj-metabase:local .
git rev-parse HEAD
python3 -B .github/scripts/rj_quality/plan.py --base origin/main --body /path/to/pr.md
```

Use Python 3.12, Node.js 22, Bash, Git LFS, jq, ShellCheck and gh. The checksum-verified installer targets Linux x86-64. It installs actionlint 1.7.12, Gitleaks 8.30.1 and lychee 0.24.2. Authenticate gh for advisory checks. Run the planner from a clean checkout that includes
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
format of the test and handoff sections. Include the checked mandatory checklist from the PR template as well. Replace all values with real observations.

```md
### Test evidence

- Tested `abc1234ddddddddddddddddddddddddddddddddd` on Debian 13 with Python 3.12
- PASS `python3 -B -m unittest discover -s deploy/workspaces -v` — 16 passed, 0 failed, 0 skipped

### Handoff

- Next maintainer repeats isolation and restores one workspace.
- Remaining release operator verifies replacement-host recovery on staging.
```

Use the current PR head, all 40 hexadecimal digits, and one line per test command.
Refresh it after every push. Record real failures, skips or unverified required tests
in the evidence section. The job stays red until these are resolved and rerun.
Describe non-counted build results, earlier failures and fixtures outside that section.
Put release-only checks and inapplicable cases in the handoff with reasons.
The maintainer verifies that all mandatory behavior is actually covered.
PR text is never executed.

## Verify the tested revision

Use the tested local commit from `git rev-parse HEAD` in the completed description.
For a new PR, include it when opening the PR. When updating an existing branch,
prepare and validate the new evidence locally. You can save it immediately before
pushing that commit. The old head will fail the comparison while they differ.
After the push, compare the published PR head and base with your local values.
Check both required results and the combined GitHub status before merging.

A push and an edit can trigger two runs. GitHub may cancel an older run and
retain its failed decision alongside the later result on the same SHA. Inspect
the runs, including their trigger, attempt and tested revision. Hold a conflicting
result for investigation. Never delete a run, ignore an error or substitute a
manual rehearsal for a required result.

If a hosted runner never picked up a job, check the job annotations and confirm
that no test steps executed. Retry that job and its dependent decision on the
same revision. For a test failure, first reproduce the failure, fix its cause and
run the affected suites. A retry alone does not resolve an intermittent defect.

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

## Saved native questions

Each PR also runs at least 21 [BI schema checks](../../../services/bi-as-code/README.md)
using PostgreSQL 16. Preflight compares the registered SQL, tables and output
signatures at the base and proposed merge. The production smoke test verifies
the export against an actual saved question and a changed column. Preserve the
audit decision with the PR and its status checks. Run locally from the root.

```sh
python3 -m pip install --only-binary=:all: -r services/bi-as-code/requirements.txt
bash services/bi-as-code/with-postgres.sh bash services/bi-as-code/verify.sh origin/main
```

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

The gate checks paths and runner outcomes. The maintainer must confirm
that the assertions cover the reported defect and that the release evidence is
adequate. A changed test file alone cannot establish relevance.

Changed Jest units under `frontend/src` and OSS namespaces matching `test/metabase/**/*_test.clj`
outside the fixed selection are passed directly to their native runners. Within the
fixed selection, put a regression into a test that the suite actually executes.
Use an explicit runner for other conventions. The application smoke test checks
the live OpenAPI contract for session creation, current user, dashboards, saved
question queries and notifications. Local contract tests exercise the stored
specification, including incompatible parameters and missing operations.
A field may be inline in the stored spec and reference a local component in the
live server response. Follow the reference and verify the resolved type. Reject
missing, cyclic and external references. Exercise required fields over HTTP as
well. The production test sends invalid dashboards, then creates, edits and
reads back a valid one through a fresh session. This is
a targeted check of critical consumers. Review other schema changes separately.

## Enforcement and limits

The gate reuses a production image for the ten roadmap suites. Their original
workflows remain available on demand. For adapter and shared query or security
changes, `plan.py` requests the relevant reusable metrics and federation workflows,
including their production tests and 85% coverage floors. Full rehearsals select
both. The final job requires a successful preflight, Linux verification, portal
contracts on macOS with Node 24 and every selected adapter. Unexpected skips,
cancellation and missing results fail the decision.

| Unit-test scope | Minimum lines | Minimum branches |
| --- | --- | --- |
| Gate Python | 76% | Review decisions separately |
| BI schema checker | 85% | Review decisions separately |
| Workspaces | 77% | Review decisions separately |
| Billing renderer | 89% | Review decisions separately |
| Briefings | 87% | Review decisions separately |
| Sync and connectors | 90% | Review decisions separately |
| Billing Node | 95% | 85% |
| Ask AI including billing | 83% | 65% |
| Portal Node | 87% | 92% |

These are measured service or runner floors. Python excludes test code and live
harnesses invoked separately. Node measures imported modules and excludes test
files. Neither measures whole-product coverage. Check changed branches and
error handling during review, including code outside these denominators.

[checks.py](checks.py) also requires at least 92 policy tests and 90 original service
tests. Each suite has its own minimum. The Python minima for workspaces, billing,
briefings and sync are 16, 2, 13 and 28 respectively. Node requires 15 billing,
12 Ask AI and four portal tests. A passing sibling cannot compensate for a missing
test in another suite. For the fixed native groups, the observed lower bounds are

| Group | Jest files / cases | Clojure tests / assertions |
| --- | --- | --- |
| Branding | 7 / 80 | 20 / 129 |
| Dashboard packs | 1 / 5 | 4 / 151 |
| Alerts | 2 / 48 | 5 / 58 |
| File parsing | Covered by sync browser tests | 2 / 15 |

Additional selected native files and namespaces must report results too. Raise
these minima when extending permanent coverage. Reviewers still need to check
that the new assertions fail for the original defect and guard the right values.
The diff guard rejects a net loss of recognizable test definitions in a test
file. Preserve the cases when refactoring. Dynamic registrations require review.

Preflight scans added lines with Gitleaks, checks changed workflows and shell
scripts, runs Ruff lint, selected security rules and formatting on changed Python,
and checks documentation links for docs changes. The build runs the standalone
classpath check, in-product link verification, Oxlint and Oxfmt for changed scripts
and clj-kondo and cljfmt for changed Clojure. Use the shipped versions.

`dependencies.py` queries GitHub's reviewed advisory database for newly resolved
versions from Bun, npm, uv, pinned Python manifests and literal tools.deps Maven
coordinates. It fails on reported advisories, scanner errors or unpinned Python
requirements. This comparison cannot clear historical dependencies, dynamically
resolved Maven transitives, container layers or downloads in scripts. Audit those
separately. Pin actions by commit and downloadable tools by checksum.

`ci-rj-integrity.yml` runs from `main` when GitHub starts and completes
**RJ pull request checks**. The `workflow_run` trigger works with GitHub's
[default public repository policy](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target#default-policy-for-pull_request_target).
Leave that policy enabled. The first event marks the PR head pending. At
completion the trusted job verifies the originating workflow path, repository,
source branch and SHA against a unique open PR. This works even when GitHub
omits the list of linked PRs on a fork run. The latest attempt must have
succeeded. A moved target or stale result needs a new verification.

The default branch recomputes the expected adapter jobs from both old and new
filenames and checks GitHub's job inventory for the latest attempt. Each job must
belong to the expected run and head. A missing, duplicate or unsuccessful
required step blocks the status. A Markdown-only reference may omit production
steps. An unselected adapter may skip. Adding or renaming a required job or
step needs a compatible transition for the verifier on `main`. Test the existing
and proposed contracts together before changing the workflow. Matching step
names cannot establish what their commands actually do.

The trusted job reads metadata and patches as data and never runs PR code.
It checks out the default branch commit associated with the trusted event. Its status is
`RJ policy integrity` on the PR head. Incomplete inventories or truncated code
diffs, deleted verification files, reduced coverage floors and known suppression patterns fail.

A sole maintainer can use the verified-owner path. GitHub must identify the same
personal account as the repository owner, PR author, originating workflow actor
and only writer, with administrator permission. Both branches must be in this
repository. Unavailable writer data or outstanding requests for changes
prevent this path. A fork or another contributor needs an independent writer
to approve the current revision. On a team, changes to verification code also
require that approval. Bots and self-approvals never count. After review, rerun
the trusted job or edit the PR evidence to refresh the status.

The owner or assigned agent must review the diff and repeat critical acceptance
tests. Review replacement assertions for equivalent or stronger behavior.
The solo process has no second human review. It retains the same evidence,
test, coverage, integrity and job checks. Resolve all review conversations.
Keep credentials, PR artifacts, untrusted executables and caches out of this job.

## Require the checks on main

1. Confirm both workflows exist on `main`. Test both publishers on a subsequent PR.
2. Under [Settings → Rules → Rulesets](https://github.com/renoukhan39-bit/rj-metabase/settings/rules),
   import **one** profile after checking existing rules. Both require a PR, the
   current base, both GitHub Actions results and resolved conversations. Both
   block deletion, force pushes and direct changes and use no bypass list.
   - **One owner** uses [solo-ruleset.json](solo-ruleset.json). Zero formal approvals
     avoids requiring a user to approve their own PR. The trusted verifier still
     requires the owner's review on outside contributions.
   - **Teams** use [main-ruleset.json](main-ruleset.json). This adds independent
     approval of the last push and applicable code owners. Resolve unknown owners
     in the fork and ensure eligible writers can review before enabling it.
3. From a trusted checkout run `python3 -B .github/scripts/rj_quality/audit_rules.py --solo`
   with an authenticated administrator CLI. Omit `--solo` for teams. This read-only
   check compares effective rules and the bypass list, then checks the corresponding
   reviewer configuration. Committing these files changes no live settings.
   After adding a writer, switch to team rules and check the reviewer roster again.
4. Read the effective rules with `gh api repos/renoukhan39-bit/rj-metabase/rules/branches/main`.
   Use a disposable PR to verify that a missing result or failed check blocks merge.
   Restore genuine evidence and verify success on the updated revision. The trusted
   status targets PR heads. Keep merge queues off until trusted status reporting
   also covers synthetic queue revisions.

[GitHub ruleset management](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/managing-rulesets-for-a-repository)
· [Required check troubleshooting](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks)
