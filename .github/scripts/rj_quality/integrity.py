"""Inspect PR metadata using trusted base code. Never checkout, import or run the head."""

import json
import os
from pathlib import PurePosixPath
import re
import subprocess

from evidence import evidence

PROTECTED = (
    ".github/workflows/",
    ".github/actions/",
    ".github/scripts/",
    ".github/CODEOWNERS",
    ".github/PULL_REQUEST_TEMPLATE",
    "AGENTS.md",
    "CONTRIBUTING.md",
    "docs/CONTRIBUTING.md",
    "bin/",
    ".husky/",
    "Dockerfile",
    ".dockerignore",
    ".gitattributes",
    "package.json",
)
TEST = re.compile(r"(^|[/._-])(tests?|spec|smoke|browser|live|e2e|verify|fixtures?|snapshots?)([/._-]|$)")
CODE = {".clj", ".cljc", ".cljs", ".js", ".jsx", ".ts", ".tsx", ".cjs", ".mjs", ".py", ".sh"}
DISABLE = re.compile(
    r"\b(?:describe|it|test|suite)\.(?:only|skip|todo|fixme)\b|\b(?:xit|xdescribe|fit|fdescribe)\s*\("
    r"|@(?:unittest\.)?(?:skip\w*|expectedFailure)\b|\b(?:skipTest|pytest\.(?:mark\.)?(?:skip\w*|xfail))\b"
    r"|\^:(?:disabled|skip)\b|\b(?:skip|todo|only)\s*:\s*true\b"
    r"|\b(?:istanbul|c8|v8) ignore|pragma: no cover|coverage: ignore|gitleaks:allow"
    r"|@ts-(?:ignore|nocheck)|(?:eslint|oxlint)-disable|#\s*(?:noqa|nosec|type: ignore)\b",
    re.I,
)
FAKE = re.compile(
    r"^\s*(?:assert\s+(?:True|1)\s*$|(?:self\.)?assertTrue\(\s*True\s*\)|assert(?:\.ok)?\(\s*true\s*\)"
    r"|expect\(\s*true\s*\)\.toBe\(\s*true\s*\)|\(is\s+true\)|(?:raise|throw)\s+(?:new\s+)?NotImplemented"
    r"|throw new Error\(['\"](?:TODO|not implemented)|(?://|#|;)+\s*(?:TODO|FIXME).*implement)",
    re.I,
)
SUPPRESS = re.compile(
    r"continue-on-error\s*:\s*(?:true|\$\{)|\|\|\s*(?:true|:|exit 0)(?:\s|$)|--passWithNoTests|--no-fail\b"
)


def sensitive(name):
    return (
        name.startswith(PROTECTED)
        or TEST.search(name)
        or re.search(
            r"(?:jest|cypress|playwright|coverage|gitleaks|actionlint|ruff|clj-kondo|oxlint|oxfmt|tsconfig|pytest|kaocha|test_config|test_modules|test_resources|pyproject\.toml)",
            name,
        )
    )


def inspect_file(file):
    name = file["filename"]
    old = file.get("previous_filename", name)
    kind = file["status"]
    test = TEST.search(name) or TEST.search(old)
    patch = file.get("patch", "")
    source = PurePosixPath(name).suffix in CODE
    workflow = name.startswith((".github/workflows/", ".github/actions/"))
    if kind == "removed" and (test or workflow or name.startswith(".github/scripts/rj_quality/")):
        raise ValueError("Restore the removed verification file or migrate it with a Git rename")
    if (source or workflow or sensitive(name)) and kind != "removed":
        if (
            not patch
            or sum(line.startswith("+") for line in patch.splitlines()) != file["additions"]
            or sum(line.startswith("-") for line in patch.splitlines()) != file["deletions"]
        ):
            raise ValueError("Missing or truncated verification diff. Split large PRs")
    for row in patch.splitlines():
        if not row.startswith("+"):
            continue
        line = row[1:]
        if (source or workflow) and (DISABLE.search(line) or FAKE.search(line)):
            raise ValueError("Disabled check, placeholder or vacuous assertion")
        if (workflow or (name.endswith(".sh") and sensitive(name))) and SUPPRESS.search(line):
            raise ValueError("Do not suppress a verification failure")
    # Edits that could change the test oracle, discovery or execution require a
    # second person even when they contain no recognizable suppression pattern.
    return bool(sensitive(old) or sensitive(name))


def inspect_files(files, count):
    if count < 1 or len(files) != count or len({f["filename"] for f in files}) != count:
        raise ValueError("Incomplete or duplicate PR file inventory")
    review = False
    for index, file in enumerate(files, 1):
        try:
            if inspect_file(file):
                review = True
        except ValueError as error:
            raise ValueError(f"File {index} in the PR diff: {error}") from error
    return review


def reviewers(reviews, author, sha):
    latest = {}
    for review in reviews:
        if review["state"] in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            latest[review["user"]["login"]] = review
    return [
        name
        for name, review in latest.items()
        if name != author
        and review["state"] == "APPROVED"
        and review["commit_id"] == sha
        and review["user"]["type"] == "User"
    ]


def api(path, pages=False):
    args = ["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}"]
    if pages:
        args += ["--paginate", "--slurp"]
    data = json.loads(subprocess.check_output(args))
    return [item for page in data for item in page] if pages else data


def main():
    path = f"pulls/{int(os.environ['PR_NUMBER'])}"
    pr = api(path)
    sha = os.environ["PR_HEAD"]
    if pr["head"]["sha"] != sha or pr["base"]["ref"] != "main":
        raise ValueError("Stale PR or unexpected target")
    evidence(pr["body"], sha)
    files = api(path + "/files?per_page=100", pages=True)
    if inspect_files(files, pr["changed_files"]):
        candidates = reviewers(api(path + "/reviews?per_page=100", pages=True), pr["user"]["login"], sha)
        if not any(
            api(f"collaborators/{user}/permission")["permission"] in ("write", "admin", "maintain")
            for user in candidates
        ):
            raise ValueError(
                "An independent maintainer must review verification changes at this SHA. "
                "After approval, edit the PR evidence or rerun this job."
            )
    latest = api(path)
    if (
        latest["body"] != pr["body"]
        or latest["head"]["sha"] != sha
        or latest["base"]["sha"] != pr["base"]["sha"]
    ):
        raise ValueError("PR changed during inspection. Review again.")
    print(f"Verified {len(files)} files and the evidence for {sha}")


if __name__ == "__main__":
    main()
