import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

import duckdb
import pyarrow as pa
from rj_federation.engine import execute
from rj_federation.plan import load

EXAMPLE = Path(__file__).resolve().parents[1] / "example.json"


class JoinTest(unittest.TestCase):
    def test_duplicates_nulls_and_decimals_match_reference(self):
        plan = load(EXAMPLE)
        events = [(1, 101), (1, 101), (None, 400), (2, None), (3, -13), (4, 500)]
        accounts = [(1, "a"), (1, "a"), (2, "b"), (3, "c"), (None, "d")]
        tables = {
            "events": pa.table(
                {
                    "account_id": [i for i, _ in events],
                    "amount": [Decimal(v).scaleb(-2) if v is not None else None for _, v in events],
                }
            ),
            "accounts": pa.table(dict(zip(("id", "region"), zip(*accounts)))),
        }
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE events (account_id INTEGER, cents INTEGER)")
            db.execute("CREATE TABLE accounts (id INTEGER, region TEXT)")
            db.executemany("INSERT INTO events VALUES (?, ?)", events)
            db.executemany("INSERT INTO accounts VALUES (?, ?)", accounts)
            for kind in ("inner", "left"):
                plan["joins"][0]["kind"] = kind
                expected = db.execute(
                    f"SELECT region, sum(cents), count(*) FROM events {kind} JOIN accounts ON account_id=id GROUP BY region"
                ).fetchall()
                rows = execute(plan, lambda name, *_: tables[name].to_batches()).to_pylist()
                self.assertCountEqual(
                    [
                        (r["region"], r["revenue"] * 100 if r["revenue"] is not None else None, r["events"])
                        for r in rows
                    ],
                    expected,
                )


class LimitsTest(unittest.TestCase):
    def setUp(self):
        self.plan = load(EXAMPLE)
        self.plan["select"] = {"region": "accounts.region", "amount": "events.amount"}
        self.tables = {
            "events": pa.record_batch({"account_id": [1, 1], "amount": ["-1.03", "1.11"]}),
            "accounts": pa.record_batch({"id": [1, 1], "region": ["east", "west"]}),
        }

    def read(self, name, plan):
        yield self.tables[name]

    def test_exact_boundaries_and_empty_input(self):
        self.plan["limits"].update(input_rows=2, output_rows=4)
        self.assertEqual(execute(self.plan, self.read).num_rows, 4)
        self.tables["events"] = self.tables["events"].slice(0, 0)
        self.assertEqual(execute(self.plan, self.read).num_rows, 0)

    def test_limits_fail_instead_of_truncating(self):
        self.plan["limits"].update(input_rows=1)
        with self.assertRaisesRegex(duckdb.InvalidInputException, "input row limit"):
            execute(self.plan, self.read)
        self.plan["limits"].update(input_rows=2, output_rows=3)
        with self.assertRaisesRegex(ValueError, "result row limit"):
            execute(self.plan, self.read)
        self.plan["limits"].update(output_rows=4, output_mb=1)
        self.tables["accounts"] = pa.record_batch({"id": [1], "region": ["a" * 510000]})
        with self.assertRaisesRegex(ValueError, "result byte limit"):
            execute(self.plan, self.read)

    def test_decimal_cast_rejects_approximation_truncation_and_overflow(self):
        for value in (1.1, "1.111", "99999999999999999.99"):
            with self.subTest(value=value), self.assertRaises(duckdb.InvalidInputException):
                self.tables["events"] = pa.record_batch({"account_id": [1], "amount": [value]})
                execute(self.plan, self.read)

    def test_spill_is_real_bounded_and_cleaned(self):
        self.plan["select"] = {"n": "count(*)"}
        self.plan["limits"].update(memory_mb=12, spill_mb=64)
        batch = pa.record_batch(
            {"account_id": range(65536), "amount": pa.array([1] * 65536, type=pa.decimal128(18, 2))}
        )
        with tempfile.TemporaryDirectory() as scratch:
            observed = []

            def read(name, plan):
                if name == "events":
                    yield from [batch] * 30
                else:
                    observed.append(sum(f.stat().st_size for f in Path(scratch).rglob("*.tmp")))
                    yield self.tables[name]

            self.assertEqual(execute(self.plan, read, scratch=scratch).to_pylist(), [{"n": 60}])
            self.assertGreater(observed[0], 0)
            self.assertLessEqual(observed[0], 64000000)
            self.assertFalse(list(Path(scratch).iterdir()))
            for cap in (1, 0):
                self.plan["limits"]["spill_mb"] = cap
                with self.assertRaisesRegex(duckdb.OutOfMemoryException, "max_temp_directory_size"):
                    execute(self.plan, read, scratch=scratch)
                self.assertFalse(list(Path(scratch).iterdir()))
