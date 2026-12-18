"""Read the effective GitHub controls for main. Never create or replace a rule."""

import argparse
import json
import os
from pathlib import Path
import sys

from integrity import api


def matches(rules, expected):
    """Allow additional restrictions, but require every control in one ruleset."""
    by_type = {rule["type"]: rule.get("parameters", {}) for rule in rules}
    for rule in expected["rules"]:
        if rule["type"] not in by_type:
            return False
        actual = by_type[rule["type"]]
        for key, value in rule.get("parameters", {}).items():
            if key == "required_status_checks":
                contexts = {(item["context"], item.get("integration_id")) for item in actual.get(key, [])}
                if any((check["context"], check["integration_id"]) not in contexts for check in value):
                    return False
            elif key == "required_approving_review_count" and value == 0:
                if actual.get(key) != 0:
                    return False
            elif key == "required_approving_review_count":
                if actual.get(key, 0) < value:
                    return False
            elif actual.get(key) != value:
                return False
    return True


def audit(solo=False):
    policy = "solo-ruleset.json" if solo else "main-ruleset.json"
    expected = json.loads(Path(__file__).with_name(policy).read_text())
    effective = api("rules/branches/main?per_page=100", pages=True)
    groups = {}
    for rule in effective:
        if rule["ruleset_source_type"] == "Repository":
            groups.setdefault(int(rule["ruleset_id"]), []).append(rule)
    problems = []
    for ruleset_id, rules in groups.items():
        if not matches(rules, expected):
            continue
        saved = api(f"rulesets/{ruleset_id}")
        # GitHub may hide bypass actors for callers without write access.
        if (
            saved["target"] == "branch"
            and saved["enforcement"] == "active"
            and saved.get("bypass_actors") == []
            and matches(saved["rules"], expected)
        ):
            print(f"Verified active repository ruleset {ruleset_id} on main")
            break
    else:
        problems.append(
            "Cannot confirm an active repository ruleset with both required checks, reviews and no bypass."
        )
    writers = api("collaborators?permission=push&per_page=100", pages=True)
    if solo:
        # Check the account ID with GitHub, not the selected profile's name.
        repo = api("collaborators/" + os.environ["GITHUB_REPOSITORY"].split("/")[0] + "/permission")
        if (
            len(writers) != 1
            or writers[0]["type"] != "User"
            or writers[0]["permissions"].get("admin") is not True
            or repo["permission"] != "admin"
            or writers[0]["id"] != repo["user"]["id"]
        ):
            problems.append("Solo verification requires the repository owner as the only writer.")
        return problems
    errors = api("codeowners/errors?ref=main")["errors"]
    if errors:
        problems.append(
            f"GitHub reports {len(errors)} CODEOWNERS errors on main. Inspect the affected teams."
        )
    if len({user["id"] for user in writers if user["type"] == "User" and user["permissions"]["push"]}) < 2:
        problems.append("Fewer than two human writers. An owner-authored PR needs an independent reviewer.")
    return problems


if __name__ == "__main__":
    os.environ.setdefault("GITHUB_REPOSITORY", "renoukhan39-bit/rj-metabase")
    print("Inspecting", os.environ["GITHUB_REPOSITORY"])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--solo", action="store_true", help="Verify the single-maintainer profile")
    if problems := audit(parser.parse_args().solo):
        sys.exit("\n".join(problems))
    print("Configuration verified. Exercise both status publishers and merge blocking on a real PR.")
