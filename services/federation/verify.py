"""Fail CI on missing or skipped regression tests."""

import sys
import unittest


def load_tests(mode):
    loader = unittest.TestLoader()
    if mode == ["unit"]:
        yield loader.discover("tests")
        root = "../../.github/scripts/rj_quality"
        yield loader.discover(root, pattern="test_federation.py", top_level_dir=root)
    elif mode == ["live"]:
        yield loader.loadTestsFromName("live")
    else:
        raise SystemExit("expected unit or live")


if __name__ == "__main__":
    suites = list(load_tests(sys.argv[1:]))
    if any(not suite.countTestCases() for suite in suites):
        raise SystemExit("missing federation tests")
    result = unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite(suites))
    if not result.wasSuccessful() or result.skipped or result.expectedFailures:
        raise SystemExit(1)
