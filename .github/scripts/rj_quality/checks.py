"""Check actual runner outcomes, including suites that exit zero with no coverage."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


def test_modules(suite):
    for case in suite:
        if isinstance(case, unittest.TestSuite):
            yield from test_modules(case)
        else:
            yield type(case).__module__


def python_tests(directory):
    suite = unittest.defaultTestLoader.discover(directory)
    # integration.sh runs this executable against disposable production containers.
    live_script = Path(__file__).resolve().parents[3] / "services/data-sync/test_business_live.py"
    modules = {p.stem for p in Path(directory).resolve().glob("test_*.py") if p != live_script}
    missing = modules - set(test_modules(suite))
    if missing:
        raise SystemExit("No tests discovered in " + ", ".join(sorted(missing)))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.testsRun or result.skipped or result.expectedFailures or not result.wasSuccessful():
        raise SystemExit(f"{directory} must run at least one test, with no failures or skips")


def complete_tap(output):
    counts = {}
    for name in ("tests", "pass", "fail", "cancelled", "skipped", "todo"):
        values = re.findall(rf"^# {name} ([0-9]+)$", output, re.M)
        if len(values) != 1:
            return False
        counts[name] = int(values[0])
    return counts.pop("tests") == counts.pop("pass") > 0 and not any(counts.values())


def app_summary(output):
    """Publish numbers only, even when a test fails with private fixture data."""
    rows = re.findall(
        r"^(?:SUMMARY files=\d+ passed=\d+ failed=\d+ skipped=\d+|"
        r"Ran \d+ tests? in [\d.]+ seconds?|\d+ assertions?, \d+ failures?, \d+ errors?\.)",
        output,
        re.M,
    )
    return " ".join(rows[:3]) or "Missing test summary"


def complete_app_suite(kind, output, minimum):
    # Read the summaries from jest-agent-reporter and bin/test-agent. A missing
    # or changed reporter needs review before its results count as coverage.
    if kind == "jest":
        summaries = re.findall(
            r"^SUMMARY files=(\d+) passed=(\d+) failed=(\d+) skipped=(\d+)\b", output, re.M
        )
        if len(summaries) != 1:
            return False
        files, passed, failed, skipped = map(int, summaries[0])
        return files >= minimum and passed > 0 and failed == skipped == 0
    totals = re.findall(r"^Ran (\d+) tests? in [\d.]+ seconds?\s*$", output, re.M)
    assertions = re.findall(r"^(\d+) assertions?, (\d+) failures?, (\d+) errors?\.", output, re.M)
    if len(totals) != 1 or len(assertions) != 1:
        return False
    passed, failed, errors = map(int, assertions[0])
    return int(totals[0]) >= minimum and passed > 0 and failed == errors == 0


# TAP coverage excludes test files. Require an actual service module in the report.
NODE_FLOORS = {
    "services/rj-billing/server.test.js": ("server.js", 95, 85),
    "services/ask-ai/test.mjs": ("server.mjs", 83, 65),
    "deploy/client-portals/test/portal.test.mjs": ("server.mjs", 87, 92),
}


def check_coverage(output, module, lines, branches):
    totals = re.findall(r"^# all files\s*\|\s*([0-9.]+)\s*\|\s*([0-9.]+)\s*\|", output, re.M)
    if len(totals) != 1 or not re.search(rf"^#\s+{re.escape(module)}\s*\|", output, re.M):
        raise SystemExit(f"Missing or ambiguous coverage for {module}")
    measured_lines, measured_branches = map(float, totals[0])
    if measured_lines < lines or measured_branches < branches:
        raise SystemExit(f"Coverage below {lines}% lines or {branches}% branches for {module}")


def node_tests(paths):
    # Node's --test discovery counts a file with no registered cases as one pass.
    # Run each module directly so only node:test creates a report. Keep ordinary
    # console output separate and require a complete result for every file.
    for path in paths:
        with TemporaryDirectory() as directory:
            report = Path(directory, "results.tap")
            floor = NODE_FLOORS.get(str(Path(path)))
            flags = (
                [
                    "--experimental-test-coverage",
                    "--test-coverage-exclude=**/test/**",
                    "--test-coverage-exclude=**/*.test.js",
                    "--test-coverage-exclude=**/test.mjs",
                ]
                if floor
                else []
            )
            run = subprocess.run(
                [
                    "node",
                    *flags,
                    "--test-reporter=tap",
                    f"--test-reporter-destination={report}",
                    "--",
                    path,
                ],
                stdout=subprocess.PIPE,
                text=True,
            )
            output = report.read_text() if report.is_file() else ""
            print(run.stdout, end="")
            print(output, end="")
            if run.returncode or not complete_tap(output):
                raise SystemExit(
                    f"{path} must register passing Node tests with no failures, skips or pending cases"
                )
            if floor:
                check_coverage(output, *floor)


def overlay():
    """Exercise the real workspace renderer with the billing and optional service overlay."""
    sys.path[:0] = ["deploy/workspaces", "services/rj-billing"]
    from compose import render
    from workspaces import attach

    def project(mode, restored):
        inv = {"domain": "example.invalid", "workspaces": {"acme": mode, "northwind": "live"}}
        if restored:
            inv["restored_databases"] = {"acme": "metabase_restore_0123456789abcdef"}
        return attach(render(inv), ("ask", "sync", "brief", "portals"))

    baseline = project("live", False)["services"]
    for mode in ("setup", "live"):
        for restored in (False, True):
            config = project(mode, restored)
            services = config["services"]
            gateway = services["gateway"]
            routes = config["configs"][gateway["configs"][0]["source"]]["content"]
            for key, service in baseline.items():
                if key.endswith("-northwind"):
                    assert service == services[key], f"Changed unrelated service {key}"
            assert ("acme.example.invalid" in routes) == (mode == "live")
            assert "northwind.example.invalid" in routes
            assert "/api/workspaces" not in routes
            for tenant in ("acme", "northwind"):
                live = tenant == "northwind" or mode == "live"
                assert ("web-" + tenant in gateway["networks"]) == live
                assert "private-" + tenant not in gateway["networks"]
                for prefix in ("pay", "view", "ask", "job", "sync"):
                    name = prefix + "-" + tenant
                    assert (name in services) == (live or prefix == "pay")
                    if name in services:
                        assert services[name]["networks"] == ["web-" + tenant]
                        assert "ports" not in services[name]
            for field in ("MB_DB_PASS", "MB_ENCRYPTION_SECRET_KEY", "RJ_BILLING_KEY"):
                assert (
                    services["app-acme"]["environment"][field]
                    != services["app-northwind"]["environment"][field]
                )
    print("Verified separate routes, secrets and networks across four workspace states")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=["python", "node", "overlay", "jest", "clojure"])
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args()
    if not __debug__:
        sys.exit("Run with assertions enabled")
    if args.kind == "python" and len(args.paths) == 1:
        python_tests(args.paths[0])
    elif args.kind == "node" and args.paths:
        node_tests(args.paths)
    elif args.kind == "overlay" and not args.paths:
        overlay()
    elif args.kind in ("jest", "clojure") and len(args.paths) == 1:
        output = sys.stdin.read()
        print(output, end="")
        passed = complete_app_suite(args.kind, output, int(args.paths[0]))
        if os.getenv("GITHUB_ACTIONS") == "true":
            severity = "notice" if passed else "error"
            print(f"::{severity}::{args.kind} required {args.paths[0]} or more. {app_summary(output)}")
        if not passed:
            sys.exit(
                f"Incomplete or failing {args.kind} test summary. Verify the test selection and reporter."
            )
    else:
        parser.error("Supply a Python suite directory or explicit Node test files")
