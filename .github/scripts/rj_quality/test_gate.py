from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks import (
    CASE_FLOORS,
    NATIVE_FLOORS,
    complete_app_suite,
    complete_tap,
    node_tests,
    python_tests,
    suite_path,
)
from plan import ISSUES, REQUIRED, select, WORKFLOWS
from regressions import check_branding, check_rollback


class SuiteSelectionTest(unittest.TestCase):
    def test_all_ten_features_and_shared_changes(self):
        self.assertEqual(set(ISSUES.values()), set(REQUIRED))
        self.assertEqual(set(WORKFLOWS), set(REQUIRED))
        self.assertTrue({2, 3, 4, 8, 10, 12, 15, 17, 19, 21} <= ISSUES.keys())
        files = {p for group in REQUIRED.values() for p in group}
        self.assertEqual(set(select(files, {"src/metabase/server/handler.clj"}, set())), {"app", *REQUIRED})

    def test_no_features_still_runs_production(self):
        self.assertEqual(select(set(), {"src/example.clj"}, set()), ["app"])
        self.assertEqual(select(set(), set(), set()), ["app"])

    def test_only_markdown_is_lightweight(self):
        self.assertEqual(select(set(), {"README.md"}, set()), [])
        self.assertEqual(select(set(), {"README.md"}, set(), full=True), ["app"])
        self.assertEqual(select(set(), {"README.md", "src/app.ts"}, set()), ["app"])

    def test_claimed_feature_cannot_pass_with_only_docs(self):
        for issue in ISSUES:
            with self.subTest(issue=issue), self.assertRaises(ValueError):
                select(set(), {"README.md"}, {issue})

    def test_removed_suite_or_whole_feature_is_an_error(self):
        for group in REQUIRED.values():
            with self.subTest(path=group[0]):
                with self.assertRaises(ValueError):
                    select(set(), set(group), set())
                with self.assertRaises(ValueError):
                    select(set(group[:-1]), {group[-1]}, set())

    def test_ask_needs_billing_and_connectors_need_sync(self):
        for child, parent in (("ask", "billing"), ("connectors", "sync")):
            files = set(REQUIRED[child])
            with self.assertRaises(ValueError):
                select(files, files, set())
            ready = select(files | set(REQUIRED[parent]), files, set())
            self.assertEqual(set(ready), {"app", child, parent})

    def test_incomplete_workflow_is_detected(self):
        with self.assertRaises(ValueError):
            select({".github/workflows/ci-rj-billing.yml"}, set(), set())


class KnownRegressionsTest(unittest.TestCase):
    def test_invitation_and_default_learn_links(self):
        with self.assertRaisesRegex(ValueError, "W1"):
            check_branding(
                '<a href="https://www.metabase.com/docs/latest/databases/connecting">Docs</a>', ""
            )
        with self.assertRaisesRegex(ValueError, "W1"):
            check_branding("", "https://www.metabase.com/learn/example")
        check_branding(
            '<a href="{{context.connection_help}}">Docs</a>', "https://www.metabase.com/help-premium"
        )

    def test_threshold_cannot_be_the_first_thing_discarded(self):
        drop = {"dropColumn": {"tableName": "notification_card", "columnName": "change_bps"}}
        for rollback in (None, [], drop, [drop]):
            with self.subTest(rollback=rollback), self.assertRaisesRegex(ValueError, "R1"):
                check_rollback(
                    {"databaseChangeLog": [{"changeSet": {"id": "m9t3qp", "rollback": rollback}}]}
                )


class ResultTest(unittest.TestCase):
    def test_node_suite_must_have_passes_and_no_skips(self):
        output = "# tests 4\n# pass 4\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n"
        self.assertTrue(complete_tap(output))
        self.assertFalse(complete_tap(""))
        self.assertFalse(complete_tap(output.replace("pass 4", "pass 0")))
        self.assertFalse(complete_tap(output.replace("tests 4", "tests 5")))
        self.assertFalse(complete_tap(output + "# fail 1\n"))
        for field in ("skipped", "todo", "fail", "cancelled"):
            self.assertFalse(complete_tap(output.replace(field + " 0", field + " 1")))

    def test_node_checks_every_file_for_registered_tests(self):
        with TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            real = Path(directory, "real.test.cjs")
            real.write_text("require('node:test')('real', () => {});")
            empty = Path(directory, "empty.test.mjs")
            for source in (
                "// No tests registered",
                "import 'node:test';",
                "import { describe } from 'node:test'; describe('empty', () => {});",
                r"console.log('# tests 1\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0');",
            ):
                empty.write_text(source)
                with self.subTest(source=source), self.assertRaisesRegex(SystemExit, empty.name):
                    node_tests([str(real), str(empty)])

    def test_node_accepts_registered_commonjs_and_esm_cases(self):
        with TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            common = Path(directory, "one.test.cjs")
            module = Path(directory, "two.test.mjs")
            common.write_text("require('node:test')('one', () => {});")
            module.write_text("import test from 'node:test'; test('two', async () => {});")
            node_tests([str(common), str(module)])

    def test_node_rejects_incomplete_runs_even_with_a_passing_case(self):
        with TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            module = Path(directory, "incomplete.test.cjs")
            for extra in (
                "test.skip('skipped', () => {});",
                "test.todo('pending');",
                "test('failed', () => { throw Error('failed'); });",
                "process.exit(0);",
            ):
                module.write_text("const test = require('node:test'); test('ok', () => {}); " + extra)
                with self.subTest(extra=extra), self.assertRaises(SystemExit):
                    node_tests([str(module)])

    def test_annotations_only_contain_counts(self):
        from checks import app_summary

        summary = "Ran 6 tests in 5.2 seconds\n40 assertions, 1 failure, 0 errors."
        self.assertEqual(
            app_summary(f"private details\n{summary}\nsensitive reply"), summary.replace("\n", " ")
        )
        self.assertEqual(
            app_summary("SUMMARY files=2 passed=10 failed=0 skipped=0 debug=data"),
            "SUMMARY files=2 passed=10 failed=0 skipped=0",
        )
        self.assertEqual(app_summary("no report"), "Missing test summary")

    def test_jest_requires_each_selected_file_with_no_skips(self):
        summary = "SUMMARY files=2 passed=48 failed=0 skipped=0 seconds=14"
        self.assertTrue(complete_app_suite("jest", summary, 2))
        for case in (
            "",
            summary.replace("files=2", "files=1"),
            summary.replace("passed=48", "passed=0"),
            summary.replace("skipped=0", "skipped=1"),
            summary.replace("failed=0", "failed=1"),
        ):
            self.assertFalse(complete_app_suite("jest", case, 2))

    def test_backend_requires_selected_tests_and_positive_assertions(self):
        summary = "Ran 4 tests in 68.462 seconds\n49 assertions, 0 failures, 0 errors."
        self.assertTrue(complete_app_suite("clojure", summary, 4))
        for case in (
            "",
            summary.replace("Ran 4", "Ran 3"),
            summary.replace("49 assertions", "0 assertions"),
            summary.replace("0 failures", "1 failures"),
            summary.replace("0 errors", "1 errors"),
        ):
            self.assertFalse(complete_app_suite("clojure", case, 4))

    def test_partial_native_summaries_fail_even_when_every_remaining_case_passes(self):
        for key, (selected, expected) in NATIVE_FLOORS.items():
            kind = key.split(":")[0]

            def report(count):
                if kind == "jest":
                    return f"SUMMARY files={selected} passed={count} failed=0 skipped=0"
                return f"Ran {selected} tests in 1.2 seconds\n{count} assertions, 0 failures, 0 errors."

            with self.subTest(scope=key):
                self.assertTrue(complete_app_suite(kind, report(expected), selected, expected))
                self.assertFalse(complete_app_suite(kind, report(expected - 1), selected, expected))

    def test_python_and_node_reject_a_green_subset_in_a_surviving_module(self):
        with (
            TemporaryDirectory() as directory,
            redirect_stderr(io.StringIO()),
            redirect_stdout(io.StringIO()),
        ):
            root = Path(directory)
            (root / "test_subset_floor.py").write_text(
                "import unittest\nclass Service(unittest.TestCase):\n    def test_total(self): self.assertEqual(sum([1, 2]), 3)\n"
            )
            script = root / "subset.test.cjs"
            script.write_text(
                "require('node:test')('total', () => require('node:assert/strict').equal(1 + 2, 3));"
            )
            with patch.dict(CASE_FLOORS, {suite_path(root): 2, suite_path(script): 2}):
                with self.assertRaisesRegex(SystemExit, "at least 2"):
                    python_tests(directory)
                with self.assertRaisesRegex(SystemExit, "at least 2"):
                    node_tests([str(script)])
            python_tests(directory)
            node_tests([str(script)])

    def test_feature_directory_cannot_hide_an_empty_python_module(self):
        with TemporaryDirectory() as directory, redirect_stderr(io.StringIO()):
            root = Path(directory)
            (root / "test_empty.py").write_text("# The registered tests were removed.\n")
            (root / "test_ok.py").write_text(
                "import unittest\nclass Passing(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n"
            )
            with self.assertRaisesRegex(SystemExit, "No tests discovered in test_empty"):
                python_tests(directory)

    def test_python_zero_skipped_and_failing_suites_are_errors(self):
        with (
            patch("unittest.defaultTestLoader.discover", return_value=unittest.TestSuite()),
            redirect_stderr(io.StringIO()) as empty,
            self.assertRaisesRegex(SystemExit, "must run at least one test"),
        ):
            python_tests("fixture")
        self.assertIn("Ran 0 tests", empty.getvalue())
        # Exercise actual file discovery and reporter behavior with a passing sibling.
        for name, body in {
            "skipped": 'self.skipTest("disabled")',
            "failed": 'self.fail("regression")',
        }.items():
            with (
                self.subTest(name=name),
                TemporaryDirectory() as temp,
                redirect_stderr(io.StringIO()) as log,
            ):
                directory = Path(temp)
                test = "import unittest\nclass Example(unittest.TestCase):\n    def test_probe(self): "
                (directory / f"test_{name}_sibling.py").write_text(test + "self.assertEqual(2 + 2, 4)\n")
                (directory / f"test_{name}_fixture.py").write_text(test + body + "\n")
                with self.assertRaisesRegex(SystemExit, "no failures or skips"):
                    python_tests(temp)
                self.assertIn("Ran 2 tests", log.getvalue())
                self.assertIn("skipped=1" if name == "skipped" else "failures=1", log.getvalue())
