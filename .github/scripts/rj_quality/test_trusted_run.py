"""Exercise the privileged review using only metadata and the real policy."""

from copy import deepcopy
import os
import re
import subprocess
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from test_evidence import BODY, HEAD
from test_standards import edit
from trusted_run import QUALITY, select_pr, verify_jobs, verify_run


BASE = "b" * 40


class TrustedRunTest(unittest.TestCase):
    def setUp(self):
        self.pr = {
            "number": 54,
            "user": {"login": "author"},
            "state": "open",
            "head": {"sha": HEAD, "repo": {"id": 11}, "ref": "feature"},
            "base": {"ref": "main", "repo": {"id": 7}, "sha": BASE},
            "changed_files": 1,
            "body": BODY,
        }
        self.run = {
            "path": QUALITY,
            "event": "pull_request",
            "id": 83,
            "run_attempt": 2,
            "repository": {"id": 7},
            "head_sha": HEAD,
            "head_branch": "feature",
            "head_repository": {"id": 11},
            "pull_requests": [{"number": 54}],
            "conclusion": "success",
        }
        self.event = {"action": "completed", "workflow_run": self.run}
        self.doc = edit("README.md", "See the contributor guide.")

    def jobs(self, adapters=(), markdown=False):
        # Take step names from the real workflows so a rename cannot quietly
        # invalidate the independently specified contract on the default branch.
        jobs = []
        workflow = Path(QUALITY).read_text()
        for name, key in (
            ("Policy, evidence and security", "preflight"),
            ("Production build and installed features", "linux"),
            ("Portal contracts on macOS and Node 24", "portable"),
            ("RJ quality gate", "gate"),
            ("metrics", "semantic-metrics"),
            ("federation", "federated-joins"),
        ):
            result = "success"
            if name in adapters:
                name += " / verify"
                block = Path(f".github/workflows/ci-{key}.yml").read_text()
            elif name in {"metrics", "federation"}:
                result, block = "skipped", ""
            else:
                block = re.split(r"\n  [a-z]+:\n", workflow.split(f"\n  {key}:\n")[1])[0]
            steps = []
            for kind, text in re.findall(r"^      - (name|run): (.+)$", block, re.M):
                if kind == "run":
                    text = "Run " + text
                skipped = markdown and key == "linux" and not text.startswith("Report each")
                steps.append({"name": text, "conclusion": "skipped" if skipped else "success"})
            jobs.append(
                dict(
                    name=name,
                    id=len(jobs) + 1,
                    run_id=83,
                    run_attempt=2,
                    head_sha=HEAD,
                    status="completed",
                    conclusion=result,
                    steps=steps,
                )
            )
        return dict(total_count=len(jobs), jobs=jobs)

    def verify(self, responses):
        with patch.dict(os.environ, PR_HEAD=HEAD), patch("integrity.api", side_effect=responses) as api:
            verify_run(self.event, 7, BASE, HEAD)
            return [call.args[0] for call in api.call_args_list]

    def trial(self, **latest):
        return self.verify(
            [
                [self.pr],
                self.pr,
                [self.doc],
                self.pr,
                {"workflow_runs": [dict(self.run, **latest)]},
                self.jobs(),
            ]
        )

    def test_normal_and_fork_events_use_current_reviews_and_latest_attempt(self):
        for links in ([], [{"number": 54}]):
            self.run["pull_requests"] = links
            paths = self.trial()
            self.assertEqual(paths[0], f"commits/{HEAD}/pulls?per_page=100")
            self.assertEqual(paths[1:4], ["pulls/54", "pulls/54/files?per_page=100", "pulls/54"])
            self.assertEqual(
                paths[4],
                f"actions/workflows/ci-rj-quality.yml/runs?event=pull_request&head_sha={HEAD}&per_page=1",
            )
            self.assertEqual(paths[5], "actions/runs/83/jobs?filter=latest&per_page=100")

    def test_job_selection_uses_actual_changes_and_previous_filenames(self):
        light = self.jobs(markdown=True)
        verify_jobs(self.run, light, {"README.md"}, False)
        for paths, closes in (({"README.md"}, True), ({"src/app.py"}, False), (set(), False)):
            with self.assertRaisesRegex(ValueError, "required step"):
                verify_jobs(self.run, light, paths, closes)
        for selected, name in (
            (("metrics", "federation"), "Dockerfile.local"),
            (("metrics",), "src/metabase/metrics/core.clj"),
            (("federation",), "modules/drivers/clickhouse/src/driver.clj"),
        ):
            verify_jobs(self.run, self.jobs(selected), {name}, False)
            with self.assertRaisesRegex(ValueError, "trusted verification plan"):
                verify_jobs(self.run, self.jobs(), {name}, False)
        renamed = dict(self.doc, status="renamed", previous_filename="src/metabase/metrics/README.md")
        with self.assertRaisesRegex(ValueError, "trusted verification plan"):
            self.verify([[self.pr], self.pr, [renamed], self.pr, {"workflow_runs": [self.run]}, light])

    def test_overall_success_cannot_hide_missing_duplicate_or_truncated_jobs(self):
        data = self.jobs()
        for jobs in (data["jobs"][1:], data["jobs"] + data["jobs"][:1], data["jobs"][:-1]):
            with self.assertRaises(ValueError):
                verify_jobs(self.run, dict(total_count=len(jobs), jobs=jobs), {"app.js"}, False)
        for field, wrong in (("total_count", 7), ("total_count", 0)):
            with self.assertRaisesRegex(ValueError, "inventory"):
                verify_jobs(self.run, dict(data, **{field: wrong}), {"app.js"}, False)

    def test_unfinished_or_other_revision_results_and_skipped_checks_are_rejected(self):
        data = self.jobs()
        for field, wrong in (
            ("run_attempt", 1),
            ("id", 2),
            ("run_id", 82),
            ("head_sha", BASE),
            ("status", "in_progress"),
            ("conclusion", "skipped"),
            ("conclusion", "cancelled"),
        ):
            with (
                self.subTest(field=field),
                patch.dict(data["jobs"][0], {field: wrong}),
                self.assertRaises(ValueError),
            ):
                verify_jobs(self.run, data, {"app.js"}, False)

    def test_omitted_repeated_and_skipped_steps_cannot_hide_behind_success(self):
        selected = ("metrics", "federation")
        for step in (
            "Verify formatting, static analysis, secrets, links and dependency advisories",
            "Check issue link, test evidence, dependencies and required suites",
            "Build from source and run the selected integration suites",
            "Validate saved questions against versioned PostgreSQL schemas",
            "Run python3 -B .github/scripts/rj_quality/checks.py node deploy/client-portals/test/*.test.mjs",
            "Require every expected job, including selected adapter checks",
            "Compare saved charts and metrics on PostgreSQL and SQLite",
            "Check the 10M join, saved question, permissions and S3-compatible Parquet",
        ):
            for outcomes in ([], ["success", "success"], ["skipped"], ["failure"]):
                data = self.jobs(selected)
                (job,) = [job for job in data["jobs"] if any(s["name"] == step for s in job["steps"])]
                job["steps"] = [s for s in job["steps"] if s["name"] != step]
                job["steps"].extend({"name": step, "conclusion": result} for result in outcomes)
                with (
                    self.subTest(step=step, outcomes=outcomes),
                    self.assertRaisesRegex(ValueError, "required step"),
                ):
                    verify_jobs(self.run, data, {"Dockerfile.local"}, False)

    def test_solo_policy_still_requires_all_jobs_and_the_original_owner_actor(self):
        owner = dict(login="owner", id=37, type="User")
        self.pr["user"] = owner
        self.pr["base"]["repo"]["owner"] = owner
        self.pr["head"]["repo"]["id"] = self.run["head_repository"]["id"] = 7
        self.run["actor"] = owner
        self.doc = edit("test/portal.py", "self.assertEqual(result, expected)")
        writers = [dict(owner, permissions={"admin": True, "push": True})]
        with patch.dict(os.environ, GITHUB_REPOSITORY_ID="7", GITHUB_REPOSITORY_OWNER_ID="37"):
            args = [[self.pr], self.pr, [self.doc], [], writers, self.pr, {"workflow_runs": [self.run]}]
            paths = self.verify(args + [self.jobs()])
            self.assertIn("collaborators?permission=push&per_page=100", paths)
            with self.assertRaisesRegex(ValueError, "required step"):
                self.verify(args + [self.jobs(markdown=True)])
            for source in (None, {"id": 76}):
                self.run["actor"] = source
                with self.assertRaisesRegex(ValueError, "independent"):
                    self.verify(args[:4])

    def test_external_code_requires_a_current_writer_approval(self):
        self.pr["base"]["repo"]["owner"] = dict(login="keeper", type="User", id=1)
        self.pr["user"]["id"] = 81
        args = [[self.pr], self.pr, [edit("src/app.py", "return count")]]
        with self.assertRaisesRegex(ValueError, "independent"):
            self.verify(args + [[]])
        approval = {"state": "APPROVED", "commit_id": HEAD, "user": {"login": "keeper", "type": "User"}}
        self.verify(
            args
            + [[approval], {"permission": "admin"}, self.pr, {"workflow_runs": [self.run]}, self.jobs()]
        )

    def test_changed_base_rejected_even_with_matching_head(self):
        self.run["pull_requests"][0]["base"] = {"sha": "d" * 40}
        with self.assertRaisesRegex(ValueError, "older target"):
            self.verify([[self.pr]])
        self.run["pull_requests"] = []
        changed = deepcopy(self.pr)
        changed["base"]["sha"] = "e" * 40
        with self.assertRaisesRegex(ValueError, "base changed"):
            self.verify([[self.pr], changed])

    def test_wrong_parent_event_workflow_repository_or_revision_never_reads_a_pr(self):
        for key, val in (
            ("path", ".github/workflows/other.yml"),
            ("event", "push"),
            ("repository", {"id": 33}),
            ("head_sha", "a" * 40),
        ):
            with (
                self.subTest(key=key),
                patch.dict(self.run, {key: val}),
                self.assertRaisesRegex(ValueError, "completed pull request"),
            ):
                self.verify([])
        self.event["action"] = "in_progress"
        with self.assertRaises(ValueError):
            self.verify([])

    def test_closed_wrong_fork_branch_changed_base_and_ambiguous_pr_are_rejected(self):
        for section, field, value in (
            ("head", "ref", "another"),
            ("head", "repo", None),
            ("head", "repo", {"id": 8}),
            ("head", "sha", "e" * 40),
            ("base", "ref", "dev"),
            ("base", "repo", {"id": 11}),
            ("base", "sha", "f" * 40),
        ):
            changed = deepcopy(self.pr)
            changed[section][field] = value
            with self.subTest(section=section, field=field, value=value), self.assertRaises(ValueError):
                self.verify([[changed]])
        for pulls in ([], [self.pr, self.pr], [dict(self.pr, state="closed")], [dict(self.pr, number=55)]):
            with self.assertRaises(ValueError):
                select_pr(self.run, pulls, 7)

    def test_stale_failed_and_cancelled_results_never_publish_success(self):
        for change in (
            {"id": 84},
            {"run_attempt": 3},
            {"conclusion": None},
            {"conclusion": "cancelled"},
            {"conclusion": "failure"},
        ):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "latest successful"):
                self.trial(**change)
        self.run["conclusion"] = "cancelled"
        with self.assertRaisesRegex(ValueError, "latest successful"):
            self.trial(conclusion="success")

    def test_failed_evidence_or_missing_independent_approval_still_blocks(self):
        with self.assertRaises(ValueError):
            self.verify([[self.pr], dict(self.pr, body="Refs #1")])
        modified = edit("services/ask-ai/test.mjs", "assert.ok(result)", "assert.equal(result, 88)")
        with self.assertRaisesRegex(ValueError, "independent"):
            self.verify([[self.pr], self.pr, [modified], []])

    def test_only_default_branch_code_can_publish(self):
        workflow = Path(".github/workflows/ci-rj-integrity.yml").read_text()
        self.assertIn('workflows: ["RJ pull request checks"]', workflow)
        self.assertIn("ref: ${{ github.sha }}", workflow)
        self.assertIn("if: always() && github.event.action == 'completed'", workflow)
        self.assertIn("RESULT: ${{ steps.inspect.outcome }}", workflow)
        self.assertIn("state=failure", workflow)
        self.assertIn('if [[ "$RESULT" == success ]]; then state=success; fi', workflow)
        self.assertNotIn("pull_request_target:", workflow)
        self.assertNotIn("actions/download-artifact", workflow)
        self.assertNotIn("actions/cache", workflow)
        self.assertNotIn("ref: ${{ github.event", workflow)

    def test_status_publisher_records_pending_and_fails_closed(self):
        workflow = Path(".github/workflows/ci-rj-integrity.yml").read_text()
        commands = [block.split("\n      - ", 1)[0] for block in workflow.split("        run: |\n")[1:]]
        self.assertEqual(len(commands), 2)
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp, "status")
            gh = Path(tmp, "gh")
            gh.write_text('#!/bin/bash\nprintf "%s" "$*" > "$RECORD"\n')
            gh.chmod(0o700)
            env = dict(
                os.environ,
                PATH=tmp + os.pathsep + os.environ["PATH"],
                RECORD=str(log),
                PR_HEAD=HEAD,
                GITHUB_REPOSITORY="owner/repo",
                GITHUB_SERVER_URL="https://github.com",
                GITHUB_RUN_ID="257",
            )
            for outcome in ("success", "failure", "skipped", "cancelled", ""):
                for command, state in zip(
                    commands, ["pending", "success" if outcome == "success" else "failure"], strict=True
                ):
                    subprocess.run(
                        ["bash", "-eu", "-c", command], env=dict(env, RESULT=outcome), check=True
                    )
                    args = log.read_text()
                    self.assertIn(f"repos/owner/repo/statuses/{HEAD} ", args)
                    self.assertIn(f"-f state={state} -f context=RJ policy integrity", args)
                    self.assertIn("https://github.com/owner/repo/actions/runs/257", args)
            log.unlink()
            for command in commands:
                process = subprocess.run(["bash", "-eu", "-c", command], env=dict(env, PR_HEAD="wrong"))
                self.assertNotEqual(process.returncode, 0)
                self.assertFalse(log.exists())
