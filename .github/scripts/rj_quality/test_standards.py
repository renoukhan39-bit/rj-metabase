"""Exercise actual policy decisions with small positive and defective inputs."""

import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from checks import check_coverage
from dependencies import changed, coordinates, scan
import integrity
from plan import adapters, verify_scope
from test_evidence import BODY, HEAD


def edit(name, line, old=None):
    return {
        "filename": name,
        "status": "modified",
        "additions": 1,
        "deletions": int(old is not None),
        "patch": ("@@ -1 +1 @@\n" + ("-" + old + "\n" if old is not None else "") + "+" + line),
    }


class GuardTest(unittest.TestCase):
    def test_disabled_or_vacuous_cases_and_suppressed_failures(self):
        cases = {
            "services/app/test_api.py": [
                "@unittest.skip('slow')",
                "self.assertTrue(True)",
                "assert True",
                "raise NotImplementedError",
                "x = operation()  # pragma: no cover",
            ],
            "frontend/query.spec.ts": [
                "test.skip('persist', check)",
                "it.only('one', check)",
                "expect(true).toBe(true)",
                "// @ts-ignore",
            ],
            "test/example_test.clj": ["(is true)", "(deftest ^:disabled login-test)"],
            ".github/workflows/test.yml": ["continue-on-error: true", "run: make test || true"],
        }
        for name, lines in cases.items():
            for line in lines:
                with self.subTest(line=line), self.assertRaises(ValueError):
                    integrity.inspect_files([edit(name, line)], 1)

    def test_policy_examples_are_data_but_directives_are_executable(self):
        name = ".github/scripts/rj_quality/test_example.py"
        examples = [
            '"test.skip()",',
            'r"pragma: no cover"',
        ]
        for line in examples:
            self.assertTrue(integrity.inspect_file(edit(name, line)))
        bad = [
            'self.skipTest("disabled")',
            '"literal"; self.skipTest("disabled")',
            '"data" # noqa',
        ]
        for line in bad:
            with self.assertRaises(ValueError):
                integrity.inspect_file(edit(name, line))

    def test_coverage_reductions_and_disabled_workflows_fail_even_before_review(self):
        for name, old in (
            (".github/scripts/rj_quality/coverage.sh", "  services/briefings) minimum=87 ;;"),
            (".github/scripts/rj_quality/checks.py", '   "test.mjs": ("server.mjs", 90, 87),'),
            (".github/workflows/billing.yml", "coverage report --fail-under=87"),
        ):
            for replacement in ("", old.replace("87", "86")):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "coverage floor"):
                    integrity.inspect_file(edit(name, replacement, old))
            self.assertTrue(integrity.inspect_file(edit(name, old.replace("87", "88"), old)))
        with self.assertRaisesRegex(ValueError, "suppress"):
            integrity.inspect_file(edit(".github/workflows/test.yml", "  if: false"))

    def test_removing_registered_cases_inside_a_surviving_module_fails(self):
        for file, case in (
            ("services/test_sync.py", "    async def test_denied(self):"),
            ("tests/access.spec.ts", 'it("denies", checkAccess)'),
            ("services/ask-ai/test.mjs", 'test("denies", checkAccess)'),
            ("test/api_test.clj", "(deftest denied-test"),
        ):
            with self.subTest(file=file), self.assertRaisesRegex(ValueError, "test definitions"):
                integrity.inspect_file(edit(file, "  ", case))
            self.assertTrue(integrity.inspect_file(edit(file, case.replace("den", "reject"), case)))

    def test_reducing_execution_floors_is_prohibited(self):
        file = ".github/scripts/rj_quality/checks.py"
        for old, new in (
            ('"services/data-sync": 28,', '"services/data-sync": 27,'),
            ('"services/ask-ai/test.mjs": 12,', ""),
            ('"jest:alerts": (2, 48),', '"jest:alerts": (2, 47),'),
            ('"clojure:branding": (20, 129),', '"clojure:branding": (19, 129),'),
        ):
            with self.subTest(old=old), self.assertRaisesRegex(ValueError, "execution count"):
                integrity.inspect_file(edit(file, new, old))

    def test_inventory_and_removed_tests_fail_closed(self):
        file = edit("test/session_test.clj", "(is (= 403 status))")
        for files, count in [
            ([], 1),
            ([file, file], 2),
            ([dict(file, status="removed")], 1),
            ([dict(file, additions=2)], 1),
            ([dict(file, patch="")], 1),
        ]:
            with self.assertRaises(ValueError):
                integrity.inspect_files(files, count)
        self.assertTrue(
            integrity.inspect_file(
                dict(
                    edit("src/query.py", "value = 42"), previous_filename="tests/query.py", status="renamed"
                )
            )
        )

    def test_bi_gate_requires_its_discovered_regressions_and_protected_manifests(self):
        implementation = "services/bi-as-code/schema_gate.py"
        regression = "services/bi-as-code/test_git.py"
        for change in ({implementation}, {implementation, "services/bi-as-code/unregistered.py"}):
            with self.assertRaisesRegex(ValueError, "executed regression"):
                verify_scope(25, False, set(), change, change)
        changes = {implementation, regression}
        verify_scope(25, False, set(), changes, changes)
        for name in (implementation, "bi/north.yaml", "bi/south.json"):
            self.assertTrue(integrity.inspect_file(edit(name, "version: 1")))

    def test_approval_bound_to_current_human_and_latest_decision(self):
        approved = {"state": "APPROVED", "user": {"login": "keeper", "type": "User"}, "commit_id": HEAD}
        self.assertEqual(integrity.reviewers([approved], "author", HEAD), ["keeper"])
        for reviews in (
            [dict(approved, commit_id="f" * 40)],
            [dict(approved, user={"login": "keeper", "type": "Bot"})],
            [dict(approved, user={"login": "author", "type": "User"})],
            [approved, dict(approved, state="DISMISSED")],
            [approved, dict(approved, state="CHANGES_REQUESTED")],
        ):
            self.assertEqual(integrity.reviewers(reviews, "author", HEAD), [])

    def test_proposed_assertion_change_requires_an_independent_writer(self):
        pr = {
            "base": {"ref": "main", "sha": "b" * 40},
            "head": {"sha": HEAD},
            "body": BODY,
            "changed_files": 1,
            "user": {"login": "author"},
        }
        approval = {"state": "APPROVED", "user": {"login": "keeper", "type": "User"}, "commit_id": HEAD}
        test = edit(
            "services/test_sync.py", "self.assertIsNotNone(rows)", "self.assertEqual(rows, expected)"
        )
        with patch.dict(os.environ, PR_NUMBER="17", PR_HEAD=HEAD):
            for permission in ("read", "write"):
                replies = [pr, [test], [approval], {"permission": permission}, pr]
                with patch("integrity.api", side_effect=replies):
                    if permission == "read":
                        with self.assertRaisesRegex(ValueError, "independent"):
                            integrity.main()
                    else:
                        integrity.main()
            normal = edit("src/total.py", "return sum(rows)")
            with patch("integrity.api", side_effect=[pr, [normal], dict(pr, body="changed")]):
                with self.assertRaisesRegex(ValueError, "changed"):
                    integrity.main()
            with patch("integrity.api", side_effect=[pr, [normal], pr]):
                integrity.main()

    def test_protect_execution_and_discovery_settings(self):
        for name in (
            ".github/workflows/ci-rj-quality.yml",
            ".github/scripts/rj_quality/coverage.sh",
            ".github/CODEOWNERS",
            "test_config/test.edn",
            "services/app/pyproject.toml",
            ".coveragerc",
            "frontend/Component.unit.spec.tsx",
            "services/data-sync/browser.py",
        ):
            with self.subTest(name=name):
                self.assertTrue(integrity.inspect_file(edit(name, "options = {}")))

    def test_real_coverage_summary_requires_thresholds_and_module(self):
        report = "#   server.mjs | 92.31 | 83.15 | 100.00 |\n# all files | 91.25 | 81.00 | 90.00 |"
        check_coverage(report, "server.mjs", 91, 81)
        for data in (
            "",
            report + "\n" + report,
            report.replace("91.25", "90.99"),
            report.replace("81.00", "80.99"),
            report.replace("server.mjs", "sample.mjs"),
        ):
            with self.assertRaises(SystemExit):
                check_coverage(data, "server.mjs", 91, 81)

    def test_mandatory_jobs_and_conditional_adapters(self):
        # Execute the workflow's real final decision, including missing and skipped jobs.
        workflow = Path(".github/workflows/ci-rj-quality.yml").read_text()
        decision = workflow.split("  gate:\n", 1)[1].split("jq -e '", 1)[1].split("' <<<", 1)[0]

        def accepted(jobs):
            result = subprocess.run(
                ["jq", "-e", decision], input=json.dumps(jobs), capture_output=True, text=True
            )
            self.assertIn(result.returncode, (0, 1), result.stderr)
            return result.returncode == 0

        jobs = {
            name: {"result": "success"}
            for name in ("preflight", "linux", "portable", "metrics", "federation")
        }
        jobs["preflight"]["outputs"] = {"adapters": "metrics federation"}
        self.assertTrue(accepted(jobs))
        for job in jobs:
            self.assertFalse(accepted({k: v for k, v in jobs.items() if k != job}))
            for bad in ("failure", "cancelled", "skipped"):
                self.assertFalse(accepted({**jobs, job: {"result": bad}}))
        jobs["preflight"]["outputs"] = {"adapters": ""}
        for job in ("metrics", "federation"):
            jobs[job]["result"] = "skipped"
        self.assertTrue(accepted(jobs))

    def test_adapters_run_for_shared_and_component_changes(self):
        self.assertEqual(adapters({"modules/drivers/clickhouse/src/core.clj"}), ["federation"])
        self.assertEqual(adapters({"src/metabase/queries_rest/api/card.clj"}), ["metrics"])
        self.assertEqual(adapters({"README.md"}), [])
        self.assertEqual(adapters({"Dockerfile.local"}), adapters(set(), full=True))
        for project, regression in (
            ("federation", "tests/test_join.py"),
            ("semantic-metrics", "test_metrics.py"),
        ):
            code = {f"services/{project}/src/code.py"}
            with self.assertRaisesRegex(ValueError, "regression"):
                verify_scope(25, False, set(), code, code)
            unregistered = code | {f"services/{project}/test_ignored.py"}
            with self.assertRaisesRegex(ValueError, "regression"):
                verify_scope(25, False, set(), unregistered, unregistered)
            files = code | {f"services/{project}/{regression}"}
            verify_scope(25, False, set(), files, files)


class AdvisoryTest(unittest.TestCase):
    def test_resolved_packages_including_transitives(self):
        self.assertEqual(
            coordinates("bun.lock", '{"packages":{"x":["@scope/x@1.1.0", "", {}, "sha"],},}'),
            {("npm", "@scope/x@1.1.0")},
        )
        self.assertEqual(
            coordinates(
                "package-lock.json", '{"packages":{"node_modules/x/node_modules/y":{"version":"1.1.0"}}}'
            ),
            {("npm", "y@1.1.0")},
        )
        self.assertEqual(
            coordinates("requirements-test.txt", "moto[server]==5.1.17"), {("pip", "moto@5.1.17")}
        )
        self.assertEqual(
            coordinates(
                "uv.lock",
                '[[package]]\nname="sqlglot"\nversion="30.20.0"\nsource={registry="https://pypi.org/simple"}',
            ),
            {("pip", "sqlglot@30.20.0")},
        )
        self.assertEqual(
            coordinates("pyproject.toml", '[project]\ndependencies=["requests==2.19.1"]'),
            {("pip", "requests@2.19.1")},
        )
        old = '{a/b {:mvn/version "1.0"} c/d {:mvn/version "2.0"}}'
        self.assertEqual(changed("deps.edn", old, old.replace("1.0", "1.1"), set()), {("maven", "a:b@1.1")})

    def test_unresolved_dependencies_or_invalid_service_are_errors(self):
        with self.assertRaises(ValueError):
            changed("package.json", "{}", '{"dependencies":{"pkg":"^2.0"}}', set())
        with self.assertRaises(ValueError):
            coordinates("requirements.txt", "requests>=2")
        packages = {("npm", "lodash@4.17.20")}
        with patch(
            "dependencies.subprocess.check_output", return_value=b'[{"ghsa_id":"GHSA-test"}]'
        ) as call:
            with self.assertRaisesRegex(ValueError, "GHSA-test"):
                scan(packages)
            self.assertIn("affects=lodash@4.17.20", call.call_args.args[0])
        with (
            patch("dependencies.subprocess.check_output", return_value=b"{}"),
            self.assertRaises(ValueError),
        ):
            scan(packages)
        with patch("dependencies.subprocess.check_output", return_value=b"[]"):
            scan({("pip", "defusedxml@0.7.1")})
