#!/usr/bin/env python3
"""Run pytest and emit a deterministic JSON test report compatible with verify-pr-evidence.mjs."""

from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

import pytest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True, help="Output JSON report path")
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()

    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    junit_path = report_path.with_suffix(".junit.xml")

    pytest_args = [a for a in args.pytest_args if a != "--"]
    rc = pytest.main([*pytest_args, f"--junitxml={junit_path}"])

    total = passed = failed = errors = skipped = 0
    if junit_path.exists():
        tree = ET.parse(junit_path)
        root = tree.getroot()
        suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
        for suite in suites:
            t = int(suite.attrib.get("tests", 0))
            f = int(suite.attrib.get("failures", 0))
            e = int(suite.attrib.get("errors", 0))
            s = int(suite.attrib.get("skipped", 0))
            total += t
            failed += f
            errors += e
            skipped += s
        passed = max(0, total - failed - errors - skipped)
        junit_path.unlink(missing_ok=True)

    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "exit_code": rc,
        "total": total,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
        "numTotalTests": total,
        "numPassedTests": passed,
        "numFailedTests": failed + errors,
        "numPendingTests": skipped,
    }
    report_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(
        f"[pytest-json] total={total} passed={passed} failed={failed} errors={errors} skipped={skipped}"
    )
    return int(rc)


if __name__ == "__main__":
    sys.exit(main())
