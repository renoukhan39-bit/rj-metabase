> [!IMPORTANT]
> For those employed by Metabase: if you are fixing a P0 or P1 issue, add a `backport` label to this PR. No action is needed otherwise. Refer to the [Backporting](https://app.notion.com/p/metabase/Branching-Strategy-and-Backports-6eb577d5f61142aa960a626d6bbdfeb3?source=copy_link#e71f6e7de2f945d99fbb2d6b764e6f36) section in the Metabase Branching Strategy document for more details. If you're not employed by Metabase, this section does not apply to you, and the label will be taken care of by your reviewer.

> **Warning**
>
> If that is your first contribution to Metabase, please sign the [Contributor License Agreement](https://docs.google.com/a/metabase.com/forms/d/1oV38o7b9ONFSwuzwmERRMi9SYrhYeOrkbmNaq9pOJ_E/viewform). Also, if you're attempting to fix a translation issue, please submit your changes to our [Crowdin project](https://crowdin.com/project/metabase-i18n) instead of opening a PR.

<!-- Read https://github.com/renoukhan39-bit/rj-metabase/issues/1 and check for an existing PR first.
     Replace the line below with the real issue, e.g. Closes #8. Use Refs #1 for tracker maintenance.
     Never close the master tracker. -->
Closes #<issue_number>

### Description

Describe the overall approach and the problem being solved.

### Requirements and dependencies

| Required behavior | Code and test | Observed result |
| --- | --- | --- |
| | | |

<!-- Note the target branch, related PRs, merge order, configuration and rollback. -->

### How to verify

<!-- Give a reviewer enough information to repeat both the original failure and the successful flow. -->

### Test evidence

<!-- Give the revision, environment and exact commands. Include at least one genuine passing result.
     Example format only
     - PASS `python3 -B -m unittest discover -s deploy/workspaces -v` — 16 passed, 0 failed, 0 skipped
     Include failures, skips and Not Verified with the reason. Distinguish fixtures from real providers.
     Do not include secrets or private customer data. -->

### Demo

_Upload a demo video or before/after screenshots if sensible or remove the section_

### Checklist

- [ ] Ran the relevant [tracker regression checks](https://github.com/renoukhan39-bit/rj-metabase/issues/1) and verified the production build.
- [ ] Verified allowed and denied actions, invalid input, failures, persisted data and recovery where applicable.
- [ ] Checked cross-PR behavior, API compatibility, migrations and rollback, or explained exclusions.
- [ ] Listed all unverified work and the person or role responsible for the next check.

- [ ] Tests have been added/updated to cover changes in this PR
- [ ] If adding new Loki tests: they pass [stress testing](https://github.com/metabase/metabase/actions/workflows/loki-stress-test-flake-fix.yml)
