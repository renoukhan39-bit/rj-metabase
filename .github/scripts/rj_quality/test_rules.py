"""Test the read-only administrator audit against GitHub's rule response shapes."""

from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from audit_rules import audit


class RulesTest(unittest.TestCase):
    def setUp(self):
        self.saved = json.loads(Path(__file__).with_name("main-ruleset.json").read_text())
        self.effective = [
            dict(rule, ruleset_id=9, ruleset_source_type="Repository")
            for rule in deepcopy(self.saved["rules"])
        ]
        self.writers = [dict(type="User", id=n, permissions={"push": True}) for n in (1, 2)]

    def inspect(self, errors=()):
        data = {
            "rules/branches/main?per_page=100": self.effective,
            "rulesets/9": self.saved,
            "codeowners/errors?ref=main": {"errors": errors},
            "collaborators?permission=push&per_page=100": self.writers,
        }
        with (
            patch("audit_rules.api", side_effect=lambda path, **kwargs: data[path]),
            patch("builtins.print"),
        ):
            return audit()

    def test_active_and_stricter_rules_must_actually_apply_to_main(self):
        self.assertEqual(self.inspect(), [])
        self.effective[1]["parameters"]["required_approving_review_count"] = 2
        self.assertEqual(self.inspect(), [])
        self.effective.clear()
        self.assertIn("active repository ruleset", self.inspect()[0])

    def test_missing_required_check_wrong_publisher_and_weaker_reviews(self):
        params = self.effective[0]["parameters"]
        checks = params["required_status_checks"]
        for target, change in [
            (params, {"required_status_checks": checks[:1]}),
            (checks[0], {"integration_id": 42}),
            (params, {"strict_required_status_checks_policy": False}),
            (self.effective[1]["parameters"], {"required_approving_review_count": 0}),
            (self.effective[1]["parameters"], {"require_last_push_approval": False}),
            (self.saved, {"enforcement": "disabled"}),
            (self.saved, {"bypass_actors": [{"actor_type": "RepositoryRole"}]}),
        ]:
            with self.subTest(change=change), patch.dict(target, change):
                self.assertIn("active repository ruleset", self.inspect()[0])
        del self.saved["bypass_actors"]
        self.assertIn("no bypass", self.inspect()[0])

    def test_invalid_owners_and_insufficient_human_reviewers(self):
        self.writers[1]["type"] = "Bot"
        problems = self.inspect([{"kind": "Unknown owner"}])
        self.assertEqual(len(problems), 2)
        self.assertIn("1 CODEOWNERS", problems[0])
        self.assertIn("independent reviewer", problems[1])
