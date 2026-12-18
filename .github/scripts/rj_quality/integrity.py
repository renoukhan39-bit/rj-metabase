"""Inspect PR metadata using trusted base code. Never checkout, import or run the head."""

import json
import os
from pathlib import PurePosixPath
import re
import subprocess
import io
import tokenize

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
    "resources/openapi/",
    "services/bi-as-code/",
    "bi/",
    ".github/dependabot",
    ".lychee",
)
TEST = re.compile(r"(^|[/._-])(tests?|spec|smoke|browser|live|e2e|verify|fixtures?|snapshots?)([/._-]|$)")
CODE = {".clj", ".cljc", ".cljs", ".js", ".jsx", ".ts", ".tsx", ".cjs", ".mjs", ".py", ".sh"}
CASE = re.compile(r"^\s*(?:(?:async\s+)?def\s+test_\w+\s*\(|(?:test|it)\s*\(|\((?:[\w.-]+/)?deftest\s+)")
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
    r"^\s*(?:-\s*)?if:\s*(?:false|0|\$\{\{\s*false\s*\}\})\s*(?:#.*)?$|"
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


def literal_example(path, line):
    # Recognize quoted policy examples without executing contributor code.
    # Changing examples still requires the trusted review path.
    if not (path.startswith(".github/scripts/rj_quality/") and path.endswith(".py")):
        return False
    try:
        tokens = [
            t
            for t in tokenize.generate_tokens(io.StringIO(line.strip()).readline)
            if t.type not in (tokenize.ENDMARKER, tokenize.NEWLINE)
        ]
    except (tokenize.TokenError, IndentationError):
        return False
    return bool(tokens) and all(
        token.type == tokenize.STRING
        or (token.type == tokenize.OP and token.string in {",", ":", "[", "]"})
        for token in tokens
    )


def floors(name, rows):
    limits = {}
    for line in rows:
        if name.endswith("/coverage.sh"):
            match = re.fullmatch(r"\s*(\S+)\)\s*minimum=(\d+)\s*;;\s*", line)
            if match:
                limits[match[1]] = int(match[2])
        if name.endswith("/checks.py"):
            if match := re.fullmatch(r'\s*"([^"]+)":\s*(\d+),\s*', line):
                limits[match[1] + " tests"] = int(match[2])
            if match := re.fullmatch(r'\s*"((?:jest|clojure):[^"]+)":\s*\((\d+),\s*(\d+)\),\s*', line):
                limits[match[1] + " selections"] = int(match[2])
                limits[match[1] + " results"] = int(match[3])
            match = re.fullmatch(r'\s*"([^"]+)":\s*\("[^"]+",\s*(\d+),\s*(\d+)\),\s*', line)
            if match:
                limits[match[1] + " lines"] = int(match[2])
                limits[match[1] + " branches"] = int(match[3])
        if name.startswith(".github/workflows/") and (match := re.search(r"--fail-under[= ](\d+)", line)):
            limits["minimum"] = int(match[1])
    return limits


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
    removed = [row[1:] for row in patch.splitlines() if row.startswith("-")]
    added = [row[1:] for row in patch.splitlines() if row.startswith("+")]
    if (
        test
        and source
        and sum(bool(CASE.match(r)) for r in removed) > sum(bool(CASE.match(r)) for r in added)
    ):
        raise ValueError("Restore missing test definitions. Preserve the regression when refactoring.")
    previous = floors(old, removed)
    proposed = floors(name, added)
    if any(proposed.get(key, -1) < value for key, value in previous.items()):
        raise ValueError(
            "Restore the coverage floor or execution count. Thresholds cannot be deleted or reduced."
        )
    for line in added:
        if (source or workflow) and (DISABLE.search(line) or FAKE.search(line)):
            if not literal_example(name, line):
                raise ValueError("Disabled check, placeholder or vacuous assertion")
        if (workflow or (name.endswith(".sh") and sensitive(name))) and SUPPRESS.search(line):
            raise ValueError("Do not suppress a verification failure")
    # Edits that could change the test oracle, discovery or execution require trusted
    # review even when they contain no recognizable suppression pattern.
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


def sole_owner(pr, reviews, actor_id):
    """Trust only GitHub identities, never an assertion in a PR or a git author."""
    repo = pr["base"].get("repo") or {}
    owner = repo.get("owner") or {}
    owner_id = owner.get("id")
    if (
        not owner_id
        or owner.get("type") != "User"
        or str(owner_id) != os.getenv("GITHUB_REPOSITORY_OWNER_ID")
        or str(owner_id) != actor_id
        or pr["user"].get("type") != "User"
        or pr["user"].get("id") != owner_id
        or not repo.get("id")
        or str(repo["id"]) != os.getenv("GITHUB_REPOSITORY_ID")
        or (pr["head"].get("repo") or {}).get("id") != repo["id"]
        or any(review["state"] == "CHANGES_REQUESTED" for review in reviews)
    ):
        return False
    writers = api("collaborators?permission=push&per_page=100", pages=True)
    return (
        len(writers) == 1
        and writers[0]["type"] == "User"
        and writers[0]["id"] == owner_id
        and writers[0]["permissions"]["admin"] is True
        and writers[0]["permissions"]["push"] is True
    )


def main(expected_base=None, actor_id=None):
    path = f"pulls/{int(os.environ['PR_NUMBER'])}"
    pr = api(path)
    sha = os.environ["PR_HEAD"]
    if pr["head"]["sha"] != sha or pr["base"]["ref"] != "main":
        raise ValueError("Stale PR or unexpected target")
    if expected_base and pr["base"]["sha"] != expected_base:
        raise ValueError("The base changed while resolving this PR")
    _, closes = evidence(pr["body"], sha)
    files = api(path + "/files?per_page=100", pages=True)
    sensitive_change = inspect_files(files, pr["changed_files"])
    owner = (pr["base"].get("repo") or {}).get("owner") or {}
    external = owner and (
        pr["user"].get("id") != owner.get("id")
        or (pr["head"].get("repo") or {}).get("id") != pr["base"]["repo"].get("id")
    )
    if sensitive_change or external:
        reviews = api(path + "/reviews?per_page=100", pages=True)
        candidates = reviewers(reviews, pr["user"]["login"], sha)
        if actor_id is None and os.getenv("GITHUB_EVENT_NAME") == "pull_request_target":
            actor_id = os.getenv("GITHUB_ACTOR_ID")
        if sole_owner(pr, reviews, actor_id):
            print("Verified same-repository PR by the sole owner. All automated checks remain required.")
        elif not any(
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
    changed = {f["filename"] for f in files}
    changed.update(f["previous_filename"] for f in files if "previous_filename" in f)
    return changed, closes


if __name__ == "__main__":
    main()
