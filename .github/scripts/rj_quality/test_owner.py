"""Only the authenticated sole owner can use the single-maintainer path."""

from copy import deepcopy
import os
import unittest
from unittest.mock import patch

import integrity
from test_evidence import BODY, HEAD
from test_standards import edit


class OwnerTest(unittest.TestCase):
    def setUp(self):
        owner = {"type": "User", "login": "maintainer", "id": 37}
        self.pr = {
            "base": {"ref": "main", "sha": "b" * 40, "repo": {"id": 17, "owner": owner}},
            "head": {"sha": HEAD, "repo": {"id": 17}},
            "body": BODY,
            "user": owner,
            "changed_files": 1,
        }
        self.writer = dict(owner, permissions={"push": True, "admin": True})
        self.file = edit("tests/cost.py", "self.assertEqual(actual, expected)")
        self.env = dict(
            PR_NUMBER="51",
            PR_HEAD=HEAD,
            GITHUB_REPOSITORY_ID="17",
            GITHUB_REPOSITORY_OWNER_ID="37",
            GITHUB_ACTOR_ID="37",
            GITHUB_EVENT_NAME="pull_request_target",
        )

    def verify(self, *, writers=None, reviews=None, final=None):
        responses = {
            "pulls/51/files?per_page=100": [self.file],
            "pulls/51/reviews?per_page=100": reviews or [],
            "collaborators?permission=push&per_page=100": [self.writer] if writers is None else writers,
        }
        versions = iter([self.pr, final or self.pr])

        def read(path, pages=False):
            if path == "pulls/51":
                return next(versions)
            self.assertTrue(pages)
            return responses[path]

        with patch.dict(os.environ, self.env), patch("integrity.api", side_effect=read):
            integrity.main()

    def test_authenticated_sole_owner_passes_without_a_review(self):
        self.verify()

    def test_unauthorized_identities_cannot_use_owner_path(self):
        for key in ("GITHUB_ACTOR_ID", "GITHUB_REPOSITORY_ID", "GITHUB_REPOSITORY_OWNER_ID"):
            for wrong in ("", "42"):
                with patch.dict(self.env, {key: wrong}), self.assertRaisesRegex(ValueError, "independent"):
                    self.verify()
        for section, field, value in (
            ("head", "repo", None),
            ("head", "repo", {"id": 18}),
            ("user", "id", 12),
            ("user", "type", "Bot"),
            ("base", "repo", {"id": 17, "owner": {"type": "Organization", "id": 37}}),
        ):
            with (
                patch.dict(self.pr[section], {field: value}),
                self.assertRaisesRegex(ValueError, "independent"),
            ):
                self.verify()

    def test_hidden_additional_or_unqualified_writers_cannot_use_owner_path(self):
        for writers in (
            [],
            [self.writer, dict(self.writer, id=61)],
            [dict(self.writer, permissions={"push": True, "admin": False})],
            [dict(self.writer, id=99)],
            [dict(self.writer, type="Bot")],
        ):
            with self.assertRaisesRegex(ValueError, "independent"):
                self.verify(writers=writers)

    def test_owner_must_pass_integrity_evidence_and_final_revision_checks(self):
        with patch.dict(self.pr, body="Refs #8"), self.assertRaisesRegex(ValueError, "Requirements"):
            self.verify()
        with patch.dict(self.file, status="removed"), self.assertRaisesRegex(ValueError, "removed"):
            self.verify()
        moved = deepcopy(self.pr)
        moved["head"]["sha"] = "a" * 40
        with self.assertRaisesRegex(ValueError, "changed"):
            self.verify(final=moved)
        with self.assertRaisesRegex(ValueError, "independent"):
            self.verify(reviews=[{"state": "CHANGES_REQUESTED", "user": {"login": "other"}}])
