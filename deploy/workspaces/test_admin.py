import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import admin
from compose import render


class WorkspaceOperationsTest(unittest.TestCase):
    def setUp(self):
        self.workspaces = {"first-co": "setup", "second": "live"}
        self.inventory = {"domain": "example.com", "workspaces": self.workspaces}
        self.project = render(self.inventory)
        for name in self.workspaces:
            app = self.project["services"]["app-" + name]["environment"]
            db = self.project["services"]["db-" + name]["environment"]
            app["MB_DB_PASS"] = db["POSTGRES_PASSWORD"] = "test-password-" + name
            app["MB_ENCRYPTION_SECRET_KEY"] = "test-encryption-" + name
        self.env = self.project["services"]["app-first-co"]["environment"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "snapshot"
        self.dump = b"PGDMP" + bytes(range(256)) * 5000
        self.calls = []
        self.compose = ["docker", "compose", "-p", "isolated-test", "-f", "compose.json"]

    def docker(self, args, **kwargs):
        self.assertEqual(args[:len(self.compose)], self.compose)
        command = args[len(self.compose):]
        self.calls.append(command)
        self.assertTrue(kwargs["check"])
        self.assertNotIn(self.env["MB_ENCRYPTION_SECRET_KEY"], str(args))
        if command == ["config", "--format", "json"]:
            self.assertEqual(kwargs["stdout"], subprocess.PIPE)
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(self.project).encode())
        self.assertEqual(command[:2], ["exec", "-T"])
        if command[2] == "app-first-co":
            self.assertEqual(command[3:5], ["sh", "-c"])
            value = self.env["MB_DB_DBNAME"] + "\n" + self.env["MB_ENCRYPTION_SECRET_KEY"]
            digest = hashlib.sha256(value.encode()).hexdigest()
            return subprocess.CompletedProcess(args, 0, stdout=digest + "  -\n")
        self.assertEqual(command[2], "db-first-co")
        if command[3] == "pg_dump":
            self.assertEqual(command[-1], self.env["MB_DB_DBNAME"])
            kwargs["stdout"].write(self.dump)
        elif command[3] == "pg_restore":
            self.assertEqual(kwargs["stdin"].read(), self.dump)
            self.assertIn("--single-transaction", command)
            self.assertNotIn("--clean", command)
            self.assertNotIn("--create", command)
        else:
            self.assertEqual(command[3], "createdb")
            self.assertIn("template0", command)
        return subprocess.CompletedProcess(args, 0)

    def run_admin(self, action, workspace="first-co"):
        with patch("admin.subprocess.run", side_effect=self.docker):
            return admin.administer(self.compose, action, workspace, self.directory)

    def test_resolved_credentials_are_distinct_and_never_echoed(self):
        self.assertEqual(self.run_admin("check"), "Checked 2 workspace(s)")
        first = self.env
        second = self.project["services"]["app-second"]["environment"]
        for value in [first["MB_DB_PASS"], second["MB_DB_PASS"], second["MB_ENCRYPTION_SECRET_KEY"], "  "]:
            first["MB_ENCRYPTION_SECRET_KEY"] = value
            with self.assertRaises(ValueError) as failure:
                self.run_admin("check")
            self.assertNotIn("test-", str(failure.exception))
        with self.assertRaisesRegex(ValueError, "unresolved"):
            admin.check(render(self.inventory))

    def test_mismatched_database_and_reused_password_are_refused(self):
        self.env["MB_DB_HOST"] = "db-second"
        with self.assertRaisesRegex(ValueError, "host and password"):
            self.run_admin("check")
        self.env["MB_DB_HOST"] = "db-first-co"
        self.env["MB_DB_PASS"] = "test-password-second"
        with self.assertRaisesRegex(ValueError, "host and password"):
            self.run_admin("check")
        self.project["services"]["db-first-co"]["environment"]["POSTGRES_PASSWORD"] = "test-password-second"
        with self.assertRaisesRegex(ValueError, "reused MB_DB_PASS"):
            self.run_admin("check")

    def test_recovery_selection_changes_only_target_application(self):
        original = render(self.inventory)
        restored = "metabase_restore_0123456789abcdef"
        selected = render({**self.inventory, "restored_databases": {"first-co": restored}})
        first = original["services"]["app-first-co"]["environment"]
        self.assertEqual(first["MB_DB_DBNAME"], "metabase")
        first["MB_DB_DBNAME"] = restored
        self.assertEqual(selected, original)
        for value in [None, [], {"other": restored}, {"first-co": "warehouse"}, {"first-co": restored + "!"}]:
            with self.assertRaisesRegex(ValueError, "database"):
                render({**self.inventory, "restored_databases": value})

    def test_native_archive_round_trip_never_overwrites_original(self):
        self.run_admin("backup")
        path = self.directory / "metabase.dump"
        self.assertEqual(path.read_bytes(), self.dump)
        if os.name == "posix":
            self.assertEqual(self.directory.stat().st_mode & 0o077, 0)
        manifest = (self.directory / "manifest.json").read_text()
        self.assertNotIn("test-encryption", manifest)
        self.assertNotIn("test-password", manifest)
        with self.assertRaises(FileExistsError):
            self.run_admin("backup")
        name = self.run_admin("restore")
        self.assertRegex(name, r"^metabase_restore_[0-9a-f]{16}$")
        self.assertEqual(self.calls[-2][-1], name)
        self.assertEqual(self.calls[-1][-1], name)
        self.assertEqual(self.env["MB_DB_DBNAME"], "metabase")
        self.assertEqual(path.read_bytes(), self.dump)

    def test_reject_live_unknown_wrong_key_and_corrupted_archive_before_sql(self):
        self.run_admin("backup")
        self.calls.clear()
        for workspace in ["unknown", "second"]:
            with self.assertRaises(ValueError):
                self.run_admin("restore", workspace)
        key = self.env["MB_ENCRYPTION_SECRET_KEY"]
        self.env["MB_ENCRYPTION_SECRET_KEY"] = key + "-changed"
        with self.assertRaisesRegex(ValueError, "verification failed"):
            self.run_admin("restore")
        self.env["MB_ENCRYPTION_SECRET_KEY"] = key
        path = self.directory / "metabase.dump"
        path.write_bytes(self.dump[:-1])
        with self.assertRaisesRegex(ValueError, "verification failed"):
            self.run_admin("restore")
        self.assertTrue(all(c[0] == "config" for c in self.calls))

    def test_same_key_cannot_relabel_another_workspaces_archive(self):
        self.run_admin("backup")
        with self.assertRaisesRegex(ValueError, "does not belong"):
            admin.restore(self.compose, "second", self.env, self.directory)
        manifest = self.directory / "manifest.json"
        manifest.write_text(manifest.read_text().replace("first-co", "second"))
        with self.assertRaisesRegex(ValueError, "verification failed"):
            admin.restore(self.compose, "second", self.env, self.directory)

    def test_unapplied_database_or_key_cannot_produce_a_backup(self):
        with patch("admin.subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout="old  -\n")):
            with self.assertRaisesRegex(ValueError, "does not match"):
                admin.backup(self.compose, "first-co", self.env, self.directory)
        self.assertFalse(self.directory.exists())

    def test_failed_or_empty_dump_has_no_completion_manifest(self):
        self.dump = b""
        with self.assertRaisesRegex(ValueError, "custom archive"):
            self.run_admin("backup")
        self.assertFalse((self.directory / "manifest.json").exists())

    def test_database_error_does_not_activate_partial_restore(self):
        self.run_admin("backup")
        failure = subprocess.CalledProcessError(1, "pg_restore")
        with patch("admin.subprocess.run", side_effect=[subprocess.CompletedProcess([], 0), failure]) as run:
            with self.assertRaisesRegex(ValueError, "Leave it unselected"):
                admin.restore(self.compose, "first-co", self.env, self.directory)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(self.env["MB_DB_DBNAME"], "metabase")

    def test_recovered_database_can_be_backed_up_again(self):
        self.env["MB_DB_DBNAME"] = "metabase_restore_abcd1234abcd1234"
        self.run_admin("backup")
        self.assertEqual(self.calls[-1][-1], self.env["MB_DB_DBNAME"])
