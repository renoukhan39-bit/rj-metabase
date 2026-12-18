> [!IMPORTANT]
> For those employed by Metabase: if you are fixing a P0 or P1 issue, add a `backport` label to this PR. No action is needed otherwise. Refer to the [Backporting](https://app.notion.com/p/metabase/Branching-Strategy-and-Backports-6eb577d5f61142aa960a626d6bbdfeb3?source=copy_link#e71f6e7de2f945d99fbb2d6b764e6f36) section in the Metabase Branching Strategy document for more details. If you're not employed by Metabase, this section does not apply to you, and the label will be taken care of by your reviewer.

> **Warning**
>
> If that is your first contribution to Metabase, please sign the [Contributor License Agreement](https://docs.google.com/a/metabase.com/forms/d/1oV38o7b9ONFSwuzwmERRMi9SYrhYeOrkbmNaq9pOJ_E/viewform). Also, if you're attempting to fix a translation issue, please submit your changes to our [Crowdin project](https://crowdin.com/project/metabase-i18n) instead of opening a PR.

<!-- Start with https://github.com/renoukhan39-bit/rj-metabase/issues/1
     Check the claims, linked PRs, target and last tested commit. Continue existing work.
     Replace the placeholders below. Use one standalone issue link.
     Use Refs #1 for tracker work. Never close the tracker. -->
Closes #<issue_number>

### Description

<!-- What failed, why, target branch, dependencies, configuration and rollback.
     For a new feature, identify the changed regression test and where RJ quality gate runs it.
     See "Adding a feature after the first ten" in .github/scripts/rj_quality/README.md. -->

### Requirements and dependencies

| Required behavior | Code and test | Observed result |
| --- | --- | --- |
| | | |

### How to verify

<!-- Repeat the original failure, then the fixed behavior and persisted readback.
     Identify the production build, relevant CI runs and manual checks here. -->

### Test evidence

<!-- Use the current PR head (git rev-parse HEAD), not the merge commit. Refresh after each push.
     Enter one PASS line per successful test command with real counts. See .github/scripts/rj_quality/README.md.
     Keep FAIL, SKIP or Not Verified for any missing required test. These block the check until resolved.
     Put external release checks, fixtures, exclusions and explanations under Handoff. -->
- Tested `<commit>` on <environment>
- PASS `<command>` — <count> passed, 0 failed, 0 skipped

### Handoff

<!-- Record the acceptance reviewer and remaining checks. A sole owner or assigned
     agent verifies the actual behavior. External changes require current writer
     approval. Keep both automated results mandatory. -->

- Next <person or role and exact next check>
- Remaining <unverified release checks, reasons and owner, or none>

### Demo

_Upload a demo video or before/after screenshots if sensible or remove the section_

### Mandatory checklist

<!-- Follow the [Mandatory Feature Implementation, Testing & Verification Guide](https://github.com/renoukhan39-bit/rj-metabase/issues/28). Tick each line only after recording evidence. -->

<!-- RJ checklist -->
- [ ] I mapped every acceptance criterion and dependency to code, a test and an observed result.
- [ ] I recorded a failing reproduction and a passing regression, or explained why a reproduction does not apply.
- [ ] I checked successful, invalid and denied operations, persistence, recovery and affected integrations.
- [ ] I reviewed security, dependencies, compatibility, concurrency, performance and rollback risks.
- [ ] I recorded commands, counts, coverage, build and static check results for this revision.
- [ ] I verified documentation and identified simulations, exclusions, remaining checks and their owners.
<!-- /RJ checklist -->

### Additional checks

- [ ] If adding Loki tests, link the [stress test](https://github.com/metabase/metabase/actions/workflows/loki-stress-test-flake-fix.yml) result.
