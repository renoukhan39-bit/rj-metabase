"""Regression tests for R37-F41. No production endpoints or credentials."""

import unittest
from pathlib import Path

from rj_metrics.compiler import MetricError, Scope, compile_metric
from rj_metrics.yaml_input import parse_metric

EXAMPLE = Path(__file__).with_name("arr.yaml")
SCOPE = Scope("north", 5, 20, 7)
TABLE = {
    "id": 20,
    "db_id": 5,
    "name": "subscriptions",
    "fields": [
        {
            "table_id": 20,
            "visibility_type": "normal",
            "active": True,
            "id": 1,
            "name": "tenant_id",
            "base_type": "type/Text",
        },
        {
            "table_id": 20,
            "visibility_type": "normal",
            "active": True,
            "id": 2,
            "name": "annual_cents",
            "base_type": "type/Integer",
        },
        {
            "table_id": 20,
            "visibility_type": "normal",
            "active": True,
            "id": 3,
            "name": "status",
            "base_type": "type/Text",
        },
    ],
}


class CompilerTest(unittest.TestCase):
    def test_arr_uses_one_sum_and_both_filters(self):
        metric = compile_metric(parse_metric(EXAMPLE.read_text()), SCOPE, TABLE)
        query = metric["dataset_query"]
        self.assertEqual(query["database"], 5)
        (stage,) = query["stages"]
        self.assertEqual(stage["source-table"], 20)
        (total,) = stage["aggregation"]
        self.assertEqual((total[0], total[2][0], total[2][2]), ("sum", "field", 2))
        self.assertEqual(
            [(f[0], f[2][2], f[3]) for f in stage["filters"]],
            [("=", 1, "north"), ("=", 3, "active")],
        )

    def test_aggregates_and_explicit_row_count(self):
        for op, expected in (
            ("sum", "sum"),
            ("count", "count"),
            ("min", "min"),
            ("max", "max"),
            ("average", "avg"),
            ("count_distinct", "distinct"),
        ):
            with self.subTest(op=op):
                doc = EXAMPLE.read_text().replace("agg: sum", "agg: " + op)
                query = compile_metric(parse_metric(doc), SCOPE, TABLE)["dataset_query"]
                self.assertEqual(query["stages"][0]["aggregation"][0][0], expected)
        rows = EXAMPLE.read_text().replace("agg: sum", "agg: count").replace("expr: annual_cents", "")
        query = compile_metric(parse_metric(rows), SCOPE, TABLE)["dataset_query"]
        self.assertEqual(len(query["stages"][0]["aggregation"][0]), 2)

    def test_filter_is_a_literal_not_an_expression(self):
        for literal in ["yes", "0001", "a' + b"]:
            metric = parse_metric(EXAMPLE.read_text().replace("active", literal))
            compiled = compile_metric(metric, SCOPE, TABLE)
            self.assertEqual(compiled["dataset_query"]["stages"][0]["filters"][1][-1], literal)

    def test_unsupported_definition_cannot_drop_a_filter_or_select_another_source(self):
        source = EXAMPLE.read_text()
        for old, new in [
            ("version: 1", "version: 2"),
            ("filter:", "filters:"),
            ("active", "[]"),
            ("status:", "tenant_id:"),
            ("active", "active\n      status: other"),
            ("active", "!custom tag"),
            ("active", "&anchor hello"),
            ("active", "*missing"),
            ("simple", "cumulative"),
            ("recurring_cents\n    filter", "other\n    filter"),
            ("annual_cents", "amount * 12"),
            ("annual_cents", "{{ raw }}"),
            ("expr: annual_cents", ""),
            ("sum", "median"),
            ("label: Annual recurring revenue (cents)", "label: ''"),
            ("version: 1", "version: 1\nnative: select"),
            ("metrics:", "metrics: []\nunused:"),
        ]:
            with self.subTest(new=new), self.assertRaises(MetricError):
                parse_metric(source.replace(old, new))
        for invalid in [
            "",
            "[]",
            "v: [",
            source + "---\n{}",
            "x" * 32769,
            "[" * 30 + "]" * 30,
            source + "".join(f"      name_{n}: one\n" for n in range(8)),
        ]:
            with self.assertRaises(MetricError):
                parse_metric(invalid)

    def test_rejects_inaccessible_or_mismatched_metadata(self):
        metric = parse_metric(EXAMPLE.read_text())
        first, amount, last = TABLE["fields"]
        for invalid in [
            {"id": 21},
            {"db_id": 6},
            {"name": "other"},
            {"fields": [amount, last]},
            {"fields": [first, amount, amount, last]},
            *(
                {"fields": [first, amount | change, last]}
                for change in (
                    {"visibility_type": "sensitive"},
                    {"active": False},
                    {"base_type": "type/Text"},
                    {"table_id": 21},
                    {"id": -1},
                )
            ),
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(MetricError):
                compile_metric(metric, SCOPE, TABLE | invalid)
        for args in (("other/north", 5, 20, 7), ("north", 0, 20, 7), ("north", 5, True, 7)):
            with self.assertRaises(MetricError):
                Scope(*args)
