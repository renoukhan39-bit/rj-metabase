"""Exercise the privileged review using only metadata and the real policy."""

from copy import deepcopy
import os
import subprocess
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from test_evidence import BODY, HEAD
from test_standards import edit
from trusted_run import QUALITY, select_pr, verify_run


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
