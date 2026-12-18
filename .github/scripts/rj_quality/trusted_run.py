"""Bind a completed PR workflow to current GitHub metadata on the default branch."""

import json
import os
from pathlib import Path
import re

import integrity
from plan import adapters


QUALITY = ".github/workflows/ci-rj-quality.yml"


# These names are a contract with the unprivileged workflow. GitHub can report a
# successful run with whole jobs or individual steps omitted or skipped.
PREFLIGHT = "Policy, evidence and security"
LINUX = "Production build and installed features"
MAC = "Portal contracts on macOS and Node 24"
GATE = "RJ quality gate"
ALWAYS = {
    PREFLIGHT: (
        "Test the gate and verify the standalone configuration",
        "Check issue link, test evidence, dependencies and required suites",
        "Confirm the linked GitHub issue exists and can be closed if requested",
        "Verify formatting, static analysis, secrets, links and dependency advisories",
        "Validate saved questions against versioned PostgreSQL schemas",
        "Save the preflight outcomes for the final report",
    ),
    LINUX: ("Report each required outcome and fail on missing checks",),
    MAC: (
        "Run python3 -B .github/scripts/rj_quality/checks.py node deploy/client-portals/test/*.test.mjs",
    ),
    GATE: ("Require every expected job, including selected adapter checks",),
}
INSTALLED = (
    "Check invitation links and guard against destructive alert rollback",
    "Check workspace credentials and recovery",
    "Check pricing, webhooks, quota accounting and workspace configuration",
    "Combine the real workspace and billing renderers",
    "Check service permissions, credits and browser feedback",
    "Check briefing schedules, transport failures, retries and restart",
    "Check portal tickets, filters and packaging",
    "Check sync, installed connectors, malformed responses and browser flows",
    "Build from source and run the selected integration suites",
)
ADAPTER_STEPS = {
    "metrics": (
        "Verify compiler, permissions and safe retries",
        "Build the RJ Metabase production image",
        "Compare saved charts and metrics on PostgreSQL and SQLite",
    ),
    "federation": (
        "Verify isolation, correctness, failure recovery and spill limits",
        "Build the RJ Metabase production image",
        "Check the 10M join, saved question, permissions and S3-compatible Parquet",
    ),
}


def verify_jobs(run, response, changed, closes):
    """Verify GitHub's latest job inventory independently of the PR's own report."""
    jobs = response["jobs"]
    by_name = {job["name"]: job for job in jobs}
    count = len(jobs)
    if count != response["total_count"] or len(by_name) != count or len({j["id"] for j in jobs}) != count:
        raise ValueError("Incomplete or duplicate GitHub job inventory")
    required = dict(ALWAYS)
    skipped = set()
    if closes or not changed or not all(p.endswith((".md", ".mdx")) for p in changed):
        required[LINUX] += INSTALLED
    selected = set(adapters(changed))
    for adapter, steps in ADAPTER_STEPS.items():
        if adapter in selected:
            required[adapter + " / verify"] = steps
        else:
            skipped.add(adapter)
    if set(by_name) != set(required) | skipped:
        raise ValueError("GitHub jobs differ from the trusted verification plan")
    for name, job in by_name.items():
        if (
            job["run_id"] != run["id"]
            or job["run_attempt"] != run["run_attempt"]
            or job["head_sha"] != run["head_sha"]
            or job["status"] != "completed"
            or job["conclusion"] != ("skipped" if name in skipped else "success")
        ):
            raise ValueError("Missing or stale job outcome for " + name)
        for step in required.get(name, ()):
            results = [s["conclusion"] for s in job["steps"] if s["name"] == step]
            if results != ["success"]:
                raise ValueError("Missing or unsuccessful required step in " + name + ": " + step)
    print(f"Verified {len(required)} required jobs and {len(skipped)} planned skips")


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
    if any(
        p.get("base", {}).get("sha", selected["base"]["sha"]) != selected["base"]["sha"] for p in linked
    ):
        raise ValueError("The workflow checked an older target revision")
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
    # The PR workflow actor authenticated the head. An operator rerunning the
    # trusted job cannot turn a fork or another author's PR into an owner change.
    changed, closes = integrity.main(base_sha, str((run.get("actor") or {}).get("id", "")))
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
    jobs = integrity.api(f"actions/runs/{int(run['id'])}/jobs?filter=latest&per_page=100")
    verify_jobs(run, jobs, changed, closes)


if __name__ == "__main__":
    if os.environ["GITHUB_EVENT_NAME"] != "workflow_run" or os.environ["GITHUB_REF"] != "refs/heads/main":
        raise SystemExit("Run the policy from the default branch")
    verify_run(
        json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()),
        int(os.environ["GITHUB_REPOSITORY_ID"]),
        os.environ["GITHUB_SHA"],
        os.environ["PR_HEAD"],
    )
