"""Run each required suite explicitly so an absent, empty or skipped module fails CI."""

import argparse
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
SERVICE = ROOT / "services/semantic-metrics"
UNITS = [
    SERVICE / "test_metrics.py",
    SERVICE / "test_publisher.py",
    ROOT / ".github/scripts/rj_quality/test_semantic_metrics.py",
]


def verify(path):
    suite = unittest.TestLoader().discover(str(path.parent), pattern=path.name)
    count = suite.countTestCases()
    if not count:
        raise SystemExit(f"No tests discovered in {path.name}")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful() or result.skipped or result.expectedFailures or result.testsRun != count:
        raise SystemExit(f"Incomplete or failed tests in {path.name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=["unit", "live"])
    for module in UNITS if parser.parse_args().suite == "unit" else [SERVICE / "live.py"]:
        verify(module)
