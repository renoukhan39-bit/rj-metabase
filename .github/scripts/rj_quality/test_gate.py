from contextlib import redirect_stderr
import io
from pathlib import Path
import unittest
from unittest.mock import patch

from checks import complete_tap, python_tests
from plan import evidence, ISSUES, REQUIRED, select, WORKFLOWS
from regressions import check_branding, check_rollback


PASS = "\n### Test evidence\n\n- PASS `python3 -m unittest` — 8 passed, 0 failed\n"


class EvidenceTest(unittest.TestCase):
    def test_real_issue_and_result(self):
        self.assertEqual(evidence("Closes #8" + PASS), {8})
        self.assertEqual(evidence("Refs #1" + PASS), set())
        self.assertEqual(evidence("Fixes https://github.com/renoukhan39-bit/rj-metabase/issues/12" + PASS), {12})

    def test_empty_link_or_closing_tracker_is_rejected(self):
        for link in ("", "Closes #1", "Closes #<issue_number>", "Closes https://github.com/other/repo/issues/8"):
            with self.subTest(link=link), self.assertRaises(ValueError):
                evidence(link + PASS)

    def test_examples_and_unknown_results_are_not_evidence(self):
        for result in ("", "<!--" + PASS + "-->", "```" + PASS + "```",
                       PASS.replace("PASS", "Not Verified"), PASS.replace("PASS", "FAIL"),
                       PASS.replace("python3 -m unittest", " "), "### Test evidence\n### Demo" + PASS[18:]):
            with self.subTest(result=result), self.assertRaises(ValueError):
                evidence("Closes #8\n" + result)

    def test_blank_template_cannot_pass(self):
        template = Path(".github/PULL_REQUEST_TEMPLATE.md").read_text()
        with self.assertRaises(ValueError):
            evidence(template.replace("#<issue_number>", "#8"))


class SuiteSelectionTest(unittest.TestCase):
    def test_all_ten_features_and_shared_changes(self):
        self.assertEqual(set(ISSUES.values()), set(REQUIRED))
        self.assertEqual(set(WORKFLOWS), set(REQUIRED))
        self.assertEqual(len(ISSUES), 10)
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
            check_branding('<a href="https://www.metabase.com/docs/latest/databases/connecting">Docs</a>', "")
        with self.assertRaisesRegex(ValueError, "W1"):
            check_branding("", "https://www.metabase.com/learn/example")
        check_branding('<a href="{{context.connection_help}}">Docs</a>', "https://www.metabase.com/help-premium")

    def test_threshold_cannot_be_the_first_thing_discarded(self):
        drop = {"dropColumn": {"tableName": "notification_card", "columnName": "change_bps"}}
        for rollback in (None, [], drop, [drop]):
            with self.subTest(rollback=rollback), self.assertRaisesRegex(ValueError, "R1"):
                check_rollback({"databaseChangeLog": [{"changeSet": {"id": "m9t3qp", "rollback": rollback}}]})


class ResultTest(unittest.TestCase):
    def test_node_suite_must_have_passes_and_no_skips(self):
        output = "# pass 4\n# fail 0\n# skipped 0\n# todo 0\n"
        self.assertTrue(complete_tap(output))
        self.assertFalse(complete_tap(""))
        self.assertFalse(complete_tap(output.replace("pass 4", "pass 0")))
        for field in ("skipped", "todo", "fail"):
            self.assertFalse(complete_tap(output.replace(field + " 0", field + " 1")))

    def test_python_zero_skipped_and_failing_suites_are_errors(self):
        class Fixture(unittest.TestCase):
            def skipped(self):
                self.skipTest("disabled")

            def failing(self):
                self.fail("regression")

        for name in (None, "skipped", "failing"):
            with self.subTest(name=name), redirect_stderr(io.StringIO()):
                suite = unittest.TestSuite([Fixture(name)] if name else [])
                with patch("unittest.defaultTestLoader.discover", return_value=suite), self.assertRaises(SystemExit):
                    python_tests("fixture")
