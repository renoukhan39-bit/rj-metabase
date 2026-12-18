"""Keep the mandatory contributor checklist identical across entry points."""

import argparse
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[3]
SOURCE = "CONTRIBUTING.md"
COPIES = ["AGENTS.md", "docs/CONTRIBUTING.md", ".github/PULL_REQUEST_TEMPLATE.md"]
REFERENCE = "https://github.com/renoukhan39-bit/rj-metabase/issues/28"
START = "<!-- RJ checklist -->"
END = "<!-- /RJ checklist -->"


def checklist(text):
    if text.count(START) != 1 or text.count(END) != 1:
        raise ValueError("Expected exactly one mandatory checklist")
    lines = text.split(START)[1].split(END)[0].strip().splitlines()
    if (
        len(set(lines)) != len(lines)
        or len(lines) < 6
        or any(not line.startswith("- [ ] ") for line in lines)
    ):
        raise ValueError("Incomplete or duplicate checklist")
    return lines


def checked():
    return [line.replace("[ ]", "[x]", 1) for line in checklist((ROOT / SOURCE).read_text())]


def verify(root=ROOT):
    expected = checklist((root / SOURCE).read_text())
    for name in COPIES:
        text = (root / name).read_text()
        if REFERENCE not in text or checklist(text) != expected:
            raise ValueError(f"Synchronize {name} with {SOURCE} and issue #28")


def verify_issue(issue, root=ROOT):
    guide = (root / SOURCE).read_text().strip()
    if (
        not issue
        or issue["state"] != "OPEN"
        or issue["isPinned"] is not True
        or "# " + issue["title"] != guide.splitlines()[0]
        or issue["body"].replace("\r\n", "\n").strip() != guide
    ):
        raise ValueError(f"Keep issue #28 open, pinned and synchronized with {SOURCE}")


def github_issue():
    query = """query {
      repository(owner: "renoukhan39-bit", name: "rj-metabase") {
        issue(number: 28) { title state isPinned body }
      }
    }"""
    data = subprocess.check_output(["gh", "api", "graphql", "-f", "query=" + query])
    return json.loads(data)["data"]["repository"]["issue"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--verify-issue", action="store_true", help="Also compare the live pinned issue via gh"
    )
    args = parser.parse_args()
    verify()
    if args.verify_issue:
        verify_issue(github_issue())
