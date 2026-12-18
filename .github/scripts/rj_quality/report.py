"""Compare actual Actions step outcomes and integration completions with the test plan."""

import json
import os
import sys

from plan import REQUIRED


def outcomes(steps, is_pr):
    def status(key):
        return steps.get(key, {}).get("outcome", "missing")

    yield "Gate tests and Compose configuration", status("policy")
    yield "Security, lint, formatting and dependencies", status("standards")
    yield "Issue, evidence and test selection", status("plan")
    yield "BI schema compatibility", status("bi")
    if is_pr:
        yield "GitHub issue verification", status("issue")
    outputs = steps.get("plan", {}).get("outputs", {})
    if "suites" not in outputs:
        yield "Test plan", "missing"
        return
    suites = set(outputs["suites"].split())
    if not suites:
        if not is_pr or outputs.get("markdown") != "1":
            yield "Runtime checks", "missing"
        return
    if "app" not in suites or suites - {"app", *REQUIRED}:
        yield "Unexpected test plan", "failure"
        return
    if suites & {"branding", "alerts"}:
        yield "Help links or alert rollback", status("regressions")
    for key in sorted(suites & {"workspaces", "billing", "ask", "briefings", "portals", "sync"}):
        yield f"Focused tests for {key}", status(key)
    if {"workspaces", "billing"} <= suites:
        yield "Workspace and billing configuration", status("overlay")
    yield "Production build and integration script", status("integration")
    completed = steps.get("integration", {}).get("outputs", {})
    yield "Changed native test selection", completed.get("native", "missing")
    for key in sorted(suites - {"briefings"}):
        yield f"Integration completed for {key}", completed.get(key, "missing")


def completion_notice(steps):
    # GitHub limits annotations per step. Publish one list, using known keys only.
    outputs = steps.get("integration", {}).get("outputs", {})
    completed = [key for key in sorted({"app", "native", *REQUIRED}) if outputs.get(key) == "success"]
    if completed:
        return "::notice::Completed integration suites " + " ".join(completed)


def main():
    steps = json.loads(os.environ["STEP_RESULTS"]) | json.loads(os.environ["PREFLIGHT_RESULTS"])
    rows = list(outcomes(steps, os.environ["GITHUB_EVENT_NAME"] == "pull_request"))
    failed = [name for name, outcome in rows if outcome != "success"]
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print("### Required checks\n\n| Check | Outcome |\n| --- | --- |", file=summary)
        for name, outcome in rows:
            result = outcome if outcome in {"success", "failure", "skipped", "cancelled"} else "missing"
            print(f"| {name} | {result} |", file=summary)
        if failed:
            print("\n**Hold.** Check the first failing step. Later checks may not have run.", file=summary)
        else:
            print(
                "\nAutomated checks passed. Review manual evidence, dependencies and approvals.",
                file=summary,
            )
    if notice := completion_notice(steps):
        print(notice)
    if failed:
        print("::error::Required checks did not finish successfully — " + ", ".join(failed))
        sys.exit(1)


if __name__ == "__main__":
    main()
