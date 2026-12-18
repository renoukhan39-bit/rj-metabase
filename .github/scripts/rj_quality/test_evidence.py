"""PR policy tests, including local execution of the event planner against a Git tree."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from checks import python_tests
from evidence import evidence
from guide import checked, verify, verify_issue
from plan import ISSUES, REQUIRED, verify_scope
from report import completion_notice, outcomes


HEAD = "abc1234" + "d" * 33
BODY = (
    f"""Closes #8
### Requirements and dependencies
| Required behavior | Code and test | Observed result |
| --- | --- | --- |
| Persist | save, readback_test | Reloaded the correct dashboard |
### Test evidence
- Tested `{HEAD}` on Python 3.12
- PASS `python3 -m unittest` — 8 passed, 0 failed, 0 skipped
### Handoff
- Next independent reviewer checks readback
- Remaining release operator repeats the check on staging
### Mandatory checklist
"""
    + "\n".join(checked())
    + "\n"
)


class EvidenceTest(unittest.TestCase):
    def test_live_guide_must_match_beyond_the_checklist_and_stay_pinned(self):
        text = Path("CONTRIBUTING.md").read_text()
        issue = dict(
            title=text.splitlines()[0][2:], state="OPEN", isPinned=True, body=text.replace("\n", "\r\n")
        )
        verify_issue(issue)
        for changed in (
            None,
            dict(issue, title="Retired standard"),
            dict(issue, state="CLOSED"),
            dict(issue, isPinned=False),
            dict(issue, body=text + "\nTesting is optional."),
        ):
            with self.assertRaisesRegex(ValueError, "issue #28"):
                verify_issue(changed)

    def test_local_issue_and_tracker_maintenance(self):
        self.assertEqual(evidence(BODY, HEAD), (8, True))
        self.assertEqual(
            evidence(BODY.replace("Closes #8", "Refs #1").replace("\n", "\r\n"), HEAD), (1, False)
        )
        link = "Fixes https://github.com/renoukhan39-bit/rj-metabase/issues/12"
        self.assertEqual(evidence(BODY.replace("Closes #8", link), HEAD), (12, True))

    def test_require_checked_guide_real_commands_and_complete_sha(self):
        verify()
        for body in [
            BODY.replace("[x]", "[ ]", 1),
            BODY.replace(checked()[1], ""),
            BODY.replace("python3 -m unittest", "echo done"),
            BODY.replace(HEAD, HEAD[:7]),
            BODY.replace(HEAD, HEAD[:-1] + "f"),
            BODY.replace("### Mandatory checklist", "### Optional"),
        ]:
            with self.assertRaises(ValueError):
                evidence(body, HEAD)

    def test_not_linked_or_attempts_to_close_tracker(self):
        for link in (
            "",
            "Closes #1",
            "Closes #<issue_number>",
            "Closes https://github.com/other/repo/issues/8",
            "Refs #1\nAlso closes #1.",
            "Refs #1\nFixed: renoukhan39-bit/rj-metabase#1",
            "Closes #8\nCloses #10",
            "Closes #8\nResolves https://github.com/renoukhan39-bit/rj-metabase/issues/1",
        ):
            with self.subTest(link=link), self.assertRaises(ValueError):
                evidence(BODY.replace("Closes #8", link), HEAD)

    def test_roadmap_references_cannot_close_any_tracker(self):
        for number in (1, 24, 25, 28):
            reference = BODY.replace("Closes #8", f"Refs #{number}")
            self.assertEqual(evidence(reference, HEAD), (number, False))
            for link in (
                f"Closes #{number}",
                f"Refs #8\nAlso fixes: #{number}.",
                f"Refs #8\nResolves https://github.com/renoukhan39-bit/rj-metabase/issues/{number}",
            ):
                with self.subTest(link=link), self.assertRaisesRegex(ValueError, "tracker"):
                    evidence(BODY.replace("Closes #8", link), HEAD)
        self.assertEqual(evidence(BODY.replace("#8", "#250"), HEAD), (250, True))

    def test_stale_or_missing_revision_and_environment(self):
        for text in (
            "",
            "- Tested `abc1234`",
            "- Tested `deadbee` on Linux",
            "- Tested `abc1234` on <environment>",
        ):
            with self.subTest(line=text), self.assertRaises(ValueError):
                evidence(BODY.replace(f"- Tested `{HEAD}` on Python 3.12", text), HEAD)

    def test_mixed_failed_skipped_zero_and_duplicate_results(self):
        for body in (
            BODY.replace("8 passed", "0 passed"),
            BODY.replace("0 failed", "2 failed"),
            BODY.replace("0 skipped", "4 skipped"),
            BODY.replace("PASS", "FAIL"),
            BODY.replace("PASS", "Not Verified"),
            BODY.replace("python3 -m unittest", " "),
            BODY.replace("### Handoff", "- FAIL `npm test` — error\n### Handoff"),
            BODY.replace("### Handoff", "- SKIP `npm test` — no Chrome\n### Handoff"),
            BODY + "\n### Test evidence\n- FAIL `npm test` — failed",
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                evidence(body, HEAD)

    def test_missing_mapping_or_handoff(self):
        for part in ("### Requirements and dependencies", "save, readback_test", "- Next", "- Remaining"):
            with self.subTest(part=part), self.assertRaises(ValueError):
                evidence(BODY.replace(part, ""), HEAD)

    def test_examples_cannot_satisfy_the_gate(self):
        for body in (
            "<!--" + BODY + "-->",
            "```md\n" + BODY + "```",
            "~~~~\n" + BODY + "~~~~",
            "    " + BODY.replace("\n", "\n    "),
            Path(".github/PULL_REQUEST_TEMPLATE.md").read_text(),
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                evidence(body, HEAD)

    def test_each_roadmap_feature_requires_its_issue_and_a_changed_test(self):
        for issue, name in ISSUES.items():
            files = set(REQUIRED[name])
            verify_scope(issue, True, files, files, files)
            with self.subTest(feature=name), self.assertRaisesRegex(ValueError, "link issue"):
                verify_scope(1, False, files, files, files)
            for closes in (False, True):
                with (
                    self.subTest(feature=name, closes=closes),
                    self.assertRaisesRegex(ValueError, "regression test"),
                ):
                    verify_scope(issue, closes, files, {REQUIRED[name][0]}, files)
            with self.assertRaises(ValueError):
                verify_scope(issue, True, set(), {"README.md"}, files)

    def test_future_feature_needs_executed_regression_even_with_a_reference(self):
        files = {"services/future/app.py"}
        for closes in (False, True):
            with self.assertRaisesRegex(ValueError, "regression"):
                verify_scope(24, closes, files, files, files)
            for path in ("test/unwired.py", ".github/scripts/rj_quality/test-invalid-name.py"):
                with self.assertRaisesRegex(ValueError, "regression"):
                    verify_scope(24, closes, files, files | {path}, files | {path})
            for path in (
                ".github/scripts/rj_quality/test_future.py",
                ".github/scripts/rj_quality/smoke.py",
            ):
                verify_scope(24, closes, files, files | {path}, files | {path})
        with self.assertRaisesRegex(ValueError, "implementation issue"):
            verify_scope(1, False, files, files, files)
        verify_scope(1, False, set(), {"AGENTS.md", ".github/workflows/ci-rj-quality.yml"}, set())
        verify_scope(24, False, set(), {"README.md"}, {"README.md"})
        with self.assertRaisesRegex(ValueError, "documentation-only"):
            verify_scope(24, True, set(), {"README.md"}, {"README.md"})

    def test_registered_native_test_paths_are_real_runner_arguments(self):
        from plan import native_tests

        ui = "frontend/src/metabase/home/New.unit.spec.tsx"
        clj = "test/metabase/notification/new_rules_test.clj"
        self.assertEqual(
            list(native_tests({ui, clj, *REQUIRED["branding"]})),
            [("jest", ui), ("clojure", "metabase.notification.new-rules-test")],
        )
        for test in (ui, clj):
            files = {"src/metabase/new.clj", test}
            verify_scope(24, False, set(), files, files)
        for bad in ("test/metabase/bad]/other_test.clj", "frontend/src/a\nb.unit.spec.js"):
            with self.assertRaises(ValueError):
                list(native_tests({bad}))

    def test_future_issue_can_extend_an_installed_suite_but_cannot_delete_its_only_test(self):
        files = set(REQUIRED["billing"])
        test = "services/rj-billing/server.test.js"
        verify_scope(24, True, set(), {"services/rj-billing/server.js", test}, files)
        with self.assertRaisesRegex(ValueError, "Missing implementation"):
            verify_scope(24, True, set(), {test}, files - {test})

    def test_empty_regression_module_cannot_hide_in_a_passing_directory(self):
        with patch("unittest.defaultTestLoader.discover", return_value=unittest.TestSuite([self])):
            with self.assertRaisesRegex(SystemExit, "No tests discovered in .*test_gate"):
                python_tests(".github/scripts/rj_quality")


class SummaryTest(unittest.TestCase):
    def test_proposed_main_rule_matches_the_pr_check(self):
        rule = json.loads(Path(__file__).with_name("main-ruleset.json").read_text())
        self.assertEqual(rule["conditions"]["ref_name"]["include"], ["refs/heads/main"])
        self.assertEqual(rule["rules"][0]["type"], "required_status_checks")
        checks = rule["rules"][0]["parameters"]["required_status_checks"]
        self.assertEqual(
            checks,
            [
                {"context": name, "integration_id": 15368}
                for name in ("RJ quality gate", "RJ policy integrity")
            ],
        )
        self.assertEqual(rule["bypass_actors"], [])
        self.assertEqual(rule["enforcement"], "active")
        self.assertTrue(rule["rules"][0]["parameters"]["strict_required_status_checks_policy"])
        review = next(r["parameters"] for r in rule["rules"] if r["type"] == "pull_request")
        self.assertGreaterEqual(review["required_approving_review_count"], 1)
        for key in (
            "dismiss_stale_reviews_on_push",
            "require_last_push_approval",
            "require_code_owner_review",
            "required_review_thread_resolution",
        ):
            self.assertTrue(review[key])
        workflow = Path(".github/workflows/ci-rj-quality.yml").read_text()
        self.assertIn("|| 'RJ quality gate'", workflow)
        self.assertIn("merge_group:", workflow)

    def test_every_planned_step_and_completion_is_required(self):
        ids = "policy plan issue standards bi regressions workspaces billing overlay ask briefings portals sync integration"
        steps = {key: {"outcome": "success"} for key in ids.split()}
        steps["plan"]["outputs"] = {"suites": "app " + " ".join(REQUIRED)}
        markers = steps["integration"]["outputs"] = {
            k: "success" for k in {"app", "native", *REQUIRED} - {"briefings"}
        }

        def failed():
            return [name for name, result in outcomes(steps, True) if result != "success"]

        self.assertFalse(failed())
        for step in steps.values():
            for outcome in ("cancelled", "skipped", "failure"):
                step["outcome"] = outcome
                self.assertTrue(failed())
            step["outcome"] = "success"
        for name in list(markers):
            del markers[name]
            self.assertTrue(failed())
            markers[name] = "success"
        del steps["plan"]["outputs"]
        self.assertTrue(failed())

    def test_combined_notice_only_reports_genuine_known_completions(self):
        markers = {k: "success" for k in {"app", "native", *REQUIRED} - {"briefings"}}
        steps = {"integration": {"outputs": markers}}
        self.assertIsNone(completion_notice({}))
        expected = sorted(markers)
        self.assertGreater(len(expected), 10)
        markers["untrusted"] = "success"
        self.assertEqual(
            completion_notice(steps), "::notice::Completed integration suites " + " ".join(expected)
        )
        markers["app"] = "failure"
        del markers["billing"]
        self.assertNotIn("billing", completion_notice(steps))
        self.assertNotIn("app", completion_notice(steps))

    def test_only_markdown_pr_can_have_a_lightweight_plan(self):
        steps = {k: {"outcome": "success"} for k in ("policy", "plan", "issue", "standards", "bi")}
        steps["plan"]["outputs"] = {"suites": "", "markdown": "1"}
        self.assertTrue(all(x == "success" for _, x in outcomes(steps, True)))
        self.assertFalse(all(x == "success" for _, x in outcomes(steps, False)))
        del steps["plan"]["outputs"]["markdown"]
        self.assertFalse(all(x == "success" for _, x in outcomes(steps, True)))


class PlannerEventTest(unittest.TestCase):
    def test_current_pr_edit_new_push_and_merge_group(self):
        planner = Path(".github/scripts/rj_quality/plan.py").resolve()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root, text=True).strip()

            git("init", "-q")
            base = git("write-tree")
            (root / "code.py").write_text("print(42)")
            git("add", "code.py")
            event = root / "event.json"
            output = root / "output"
            env = dict(
                os.environ,
                GITHUB_EVENT_PATH=str(event),
                GITHUB_SHA="f" * 40,
                GITHUB_OUTPUT=str(output),
                GITHUB_STEP_SUMMARY=str(root / "summary"),
            )

            def run(kind, payload, expected):
                event.write_text(json.dumps(payload))
                output.write_text("")
                result = subprocess.run(
                    [sys.executable, "-B", str(planner), "--ci"],
                    cwd=root,
                    env=dict(env, GITHUB_EVENT_NAME=kind),
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, int(not expected), result.stderr)
                self.assertEqual("suites=app\n" in output.read_text(), expected, result.stdout)

            pr = {
                "head": {"sha": HEAD},
                "base": {"sha": base},
                "body": BODY.replace("Closes #8", "Refs #1"),
            }
            run("pull_request", {"pull_request": pr}, True)
            self.assertIn("issue=1\ncloses=0", output.read_text())
            run("pull_request", {"pull_request": {**pr, "body": ""}}, False)
            run("pull_request", {"pull_request": {**pr, "head": {"sha": "e" * 40}}}, False)
            run("merge_group", {"merge_group": {"base_sha": base}}, True)
            run("workflow_dispatch", {}, True)
