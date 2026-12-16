"""R37-F41 regression for the dependency-free RJ gate on every future PR."""

from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "services/semantic-metrics/src"))
from rj_metrics.compiler import Metric, MetricError, Scope
from rj_metrics.publisher import Publisher

sys.path.pop(0)


class PublishedMetricTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.metric = Metric("arr", "Annual revenue", "plans", "sum", "amount", {})
        self.card = None
        self.writes = []
        self.lose_response = False
        self.mb = Mock(origin="https://test.invalid")
        self.mb.call.side_effect = self.call
        self.client = Publisher(self.mb, Scope("north", 1, 2, 3))

    def call(self, method, path, data=None):
        if path == "/api/collection/3":
            return {"can_write": True}
        if path == "/api/table/2/query_metadata":
            field = {"active": True, "visibility_type": "normal", "table_id": 2}
            return {
                "db_id": 1,
                "id": 2,
                "name": "plans",
                "fields": [
                    {**field, "id": 10, "name": "tenant_id", "base_type": "type/Text"},
                    {**field, "id": 11, "name": "amount", "base_type": "type/Integer"},
                ],
            }
        if path.startswith("/api/collection/3/items?"):
            cards = [self.card] if self.card else []
            return {"data": cards, "total": len(cards), "offset": 0}
        if method == "GET" and path == "/api/card/4":
            return self.card
        if path == "/api/dataset":
            (stage,) = data["stages"]
            (tenant,) = stage["filters"]
            self.assertEqual((tenant[0], tenant[2][2], tenant[3]), ("=", 10, "north"))
            self.assertEqual(stage["aggregation"][0][2][2], 11)
            return {"status": "completed", "row_count": 1, "data": {"rows": [[42]]}}
        if (method, path) in {("POST", "/api/card"), ("PUT", "/api/card/4")}:
            self.writes.append(method)
            self.card = {**(self.card or {}), **data, "id": 4, "archived": False}
            if self.lose_response:
                raise TimeoutError
            return self.card
        self.fail((method, path))

    def test_rejected_replacement_retains_last_approved_metric(self):
        token = self.client.plan(self.metric)["approve"]
        self.assertEqual(self.writes, [])
        self.client.apply(self.metric, token, self.state)
        original = self.card
        with self.assertRaisesRegex(MetricError, "Missing"):
            self.client.apply(replace(self.metric, column="renamed"), token, self.state)
        self.assertIs(self.card, original)
        self.assertEqual(self.writes, ["POST"])

    def test_stale_approval_cannot_overwrite_a_concurrent_change(self):
        other = replace(self.metric, agg="max")
        stale = self.client.plan(other)["approve"]
        self.client.apply(self.metric, self.client.plan(self.metric)["approve"], self.state)
        with self.assertRaisesRegex(MetricError, "Plan changed"):
            self.client.apply(other, stale, self.state)
        self.assertEqual(self.writes, ["POST"])
        self.card["visualization_settings"] = {"scalar.prefix": "$"}
        changed = self.client.apply(other, self.client.plan(other)["approve"], self.state)
        self.assertEqual(changed["card_id"], 4)
        self.assertEqual(self.card["visualization_settings"], {"scalar.prefix": "$"})
        self.assertEqual(self.writes, ["POST", "PUT"])

    def test_lost_response_then_restart_does_not_create_a_second_card(self):
        token = self.client.plan(self.metric)["approve"]
        self.lose_response = True
        with self.assertRaises(TimeoutError):
            self.client.apply(self.metric, token, self.state)
        retry = Publisher(self.mb, self.client.scope).apply(self.metric, token, self.state)
        self.assertEqual(retry["action"], "unchanged")
        self.assertEqual(self.writes, ["POST"])
        self.card = None
        with self.assertRaisesRegex(MetricError, "unconfirmed"):
            self.client.apply(self.metric, token, self.state)
        self.assertEqual(self.writes, ["POST"])
