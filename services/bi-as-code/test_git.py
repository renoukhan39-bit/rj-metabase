"""Exercise the real command against committed migrations and PostgreSQL catalogs."""

from contextlib import chdir, redirect_stdout, redirect_stderr
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import schema_gate as gate
from test_schema_gate import REPORT


class GitTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(chdir(tmp.name))
        self.git("init", "-q")
        Path("bi").mkdir()
        self.file = Path("bi/north.yaml")
        self.file.write_text(gate.serialize(REPORT, "yaml"))
        self.before = self.commit()

    def git(self, *args):
        return subprocess.check_output(["git", *args], text=True, stderr=subprocess.PIPE).strip()

    def commit(self):
        self.git("add", "--all")
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "schema",
        )
        return self.git("rev-parse", "HEAD")

    def cli(self, expected, *args):
        out = StringIO()
        err = StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(gate.main(list(args)), expected)
        return json.loads((err if expected == 2 else out).getvalue())

    def test_committed_rename_fails_despite_ignored_uncommitted_fix(self):
        doc = deepcopy(REPORT)
        sales = doc["tables"]["sales"]
        sales["gross"] = sales.pop("amount")
        self.file.write_text(gate.serialize(doc, "yaml"))
        broken = self.commit()
        self.file.write_text(gate.serialize(REPORT, "yaml"))
        failed = self.cli(1, "ci", "--base", self.before)
        self.assertEqual((failed["base"], failed["revision"]), (self.before, broken))
        self.assertEqual([r["card"] for r in failed["workspaces"][0]["failed"]], [18, 32])
        self.assertNotIn("SELECT", json.dumps(failed))
        for card in doc["cards"]:
            card["sql"] = card["sql"].replace("amount", "gross")
            if card["id"] == 32:
                card["sql"] = card["sql"].replace("gross FROM", "gross AS amount FROM")
        self.file.unlink()
        Path("bi/north.json").write_text(gate.serialize(doc, "json"))
        good = self.commit()
        passed = self.cli(0, "ci", "--base", self.before)
        self.assertEqual(passed["revision"], good)
        self.assertEqual(passed["event"], "com.strataiq.r37.bi_schema_gate.v1")
        self.assertEqual(len(passed["workspaces"][0]["passed"]), 3)
        self.assertNotEqual(passed["workspaces"][0]["sha256"], failed["workspaces"][0]["sha256"])
        self.assertEqual(self.cli(0, "ci", "--base", self.before), passed)

    def test_workspace_loss_and_conflicting_inventory_are_blocking(self):
        south = Path("bi/south.json")
        south.write_text(gate.serialize(dict(REPORT, workspace="south"), "json"))
        both = self.commit()
        self.file.unlink()
        self.commit()
        self.assertEqual(self.cli(2, "ci", "--base", both)["error"], "workspace_removed")
        south.unlink()
        self.commit()
        self.assertEqual(self.cli(2, "ci", "--base", both)["error"], "empty_inventory")
        self.file.write_text(gate.serialize(REPORT, "yaml"))
        Path("bi/north.json").write_text(gate.serialize(REPORT, "json"))
        self.commit()
        self.assertEqual(self.cli(2, "ci", "--base", both)["error"], "duplicate_or_excess_workspaces")

    def test_symlink_mislabel_and_unavailable_revision_cannot_succeed(self):
        self.file.write_text(gate.serialize(dict(REPORT, workspace="east"), "yaml"))
        self.commit()
        self.assertEqual(self.cli(2, "ci", "--base", self.before)["error"], "workspace_mismatch")
        self.file.unlink()
        self.file.symlink_to("../target.yaml")
        self.commit()
        self.assertEqual(self.cli(2, "ci", "--base", self.before)["error"], "regular_file_required")
        self.assertEqual(
            self.cli(2, "ci", "--base", "absent-fixture-ref")["error"], "verification_unavailable"
        )

    def test_standalone_check_and_outage_are_distinct(self):
        out = self.cli(0, "check", str(self.file))
        self.assertEqual(len(out["workspaces"][0]["passed"]), 3)
        with patch.dict(os.environ, RJ_BI_PASSWORD="wrong-password"):
            result = self.cli(2, "check", str(self.file))
            self.assertEqual(result["error"], "verification_unavailable")
            self.assertNotIn("password", json.dumps(result))
