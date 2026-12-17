"""Bind a completed PR workflow to current GitHub metadata on the default branch."""

import json
import os
from pathlib import Path
import re

import integrity


QUALITY = ".github/workflows/ci-rj-quality.yml"


def select_pr(run, pulls, base_id):
    """Resolve forks too, for which workflow_run.pull_requests can be empty."""
    matches = [
        pr
        for pr in pulls
        if pr["state"] == "open"
        and pr["base"]["ref"] == "main"
        and pr["base"]["repo"]["id"] == base_id
        and pr["head"]["sha"] == run["head_sha"]
        and pr["head"]["ref"] == run["head_branch"]
        and pr["head"].get("repo")
        and pr["head"]["repo"]["id"] == run["head_repository"]["id"]
    ]
    if len(matches) != 1:
        raise ValueError("Expected one open PR on main for this source, branch and revision")
    selected = matches[0]
    linked = run.get("pull_requests") or []
    if linked and {p["number"] for p in linked} != {selected["number"]}:
        raise ValueError("The workflow and repository identify different PRs")
    return selected


def verify_run(event, base_id, base_sha, head):
    run = event["workflow_run"]
    if (
        event["action"] != "completed"
        or run["event"] != "pull_request"
        or run["path"] != QUALITY
        or run["repository"]["id"] != base_id
        or not re.fullmatch("[0-9a-f]{40}", head)
        or run["head_sha"] != head
    ):
        raise ValueError("Expected a completed pull request check for this repository and head")
    pr = select_pr(run, integrity.api(f"commits/{head}/pulls?per_page=100", pages=True), base_id)
    if pr["base"]["sha"] != base_sha:
        raise ValueError("The default branch moved. Run verification again against the current base")
    # The checker loads the current PR description, patches and reviews directly
    # from GitHub. No PR code, runner output, cache or artifact enters this job.
    os.environ["PR_NUMBER"] = str(int(pr["number"]))
    integrity.main()
    latest = integrity.api(
        f"actions/workflows/ci-rj-quality.yml/runs?event=pull_request&head_sha={head}&per_page=1"
    )["workflow_runs"]
    if (
        len(latest) != 1
        or latest[0]["id"] != run["id"]
        or latest[0]["run_attempt"] != run["run_attempt"]
        or latest[0]["conclusion"] != "success"
        or run["conclusion"] != "success"
    ):
        raise ValueError("Require the latest successful PR workflow at this revision")


if __name__ == "__main__":
    if os.environ["GITHUB_EVENT_NAME"] != "workflow_run" or os.environ["GITHUB_REF"] != "refs/heads/main":
        raise SystemExit("Run the policy from the default branch")
    verify_run(
        json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()),
        int(os.environ["GITHUB_REPOSITORY_ID"]),
        os.environ["GITHUB_SHA"],
        os.environ["PR_HEAD"],
    )
