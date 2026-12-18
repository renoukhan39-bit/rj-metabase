"""Saved-question import and deterministic YAML/JSON contracts."""

from contextlib import redirect_stdout, redirect_stderr
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import schema_gate as gate
from test_schema_gate import REPORT


class DocumentsTest(unittest.TestCase):
    def test_normalizes_yaml_json_and_orders_card_ids(self):
        original = gate.serialize(REPORT, "json")
        reverse = dict(REPORT, cards=list(reversed(REPORT["cards"])))
        for kind in ("yaml", "json"):
            saved = gate.serialize(reverse, kind)
            restored = gate.read(saved.encode(), "." + kind)
            self.assertEqual(gate.serialize(restored, "json"), original)
            self.assertEqual(restored, REPORT)

    def test_rejects_duplicates_aliases_tags_controls_and_invalid_sizes(self):
        for data, extension in (
            (b'{"items": {"id":7, "id":99}}', ".json"),
            (b"workspace: north\nworkspace: south", ".yaml"),
            (b"list: &a [0]\nsecond: *a", ".yml"),
            (b"!!python/object/apply:os.system [invalid]", ".yml"),
            (b"0: number", ".yaml"),
            (b"\xff", ".json"),
            (b"null", ".sql"),
            (b"", ".json"),
            (b"x" * (1024 * 1024 + 1), ".yaml"),
        ):
            with self.subTest(extension=extension), self.assertRaises(gate.Invalid):
                gate.read(data, extension)

    def test_invalid_implicit_scalars_are_sanitized(self):
        for data, suffix in (
            (b"date: 2026-02-31", ".yaml"),
            (b'{"id":' + b"9" * 4500 + b"}", ".json"),
        ):
            with (
                self.subTest(suffix=suffix),
                self.assertRaisesRegex(gate.Invalid, "^invalid_document$"),
            ):
                gate.read(data, suffix)

    def test_strict_version_scope_and_allowlisted_ddl(self):
        first = REPORT["cards"][0]
        for change in (
            {"version": True},
            {"version": 2},
            {"workspace": "a/b"},
            {"workspace": "pg_catalog"},
            {"database_id": True},
            {"database_id": 0},
            {"host": "remote"},
            {"tables": {}},
            {"tables": {"t": {"x": "varchar); DROP TABLE sales"}}},
            {"tables": {"s;": {"a": "text"}}},
            {"tables": {"x": {"id": {}}}},
            {"cards": []},
            {"cards": [first] * 501},
            {"cards": [first, first]},
            *[
                {"cards": [dict(first, **bad)]}
                for bad in (
                    {"id": True},
                    {"name": " "},
                    {"sql": "\0"},
                    {"sql": " "},
                    {"sql": "X" * 32769},
                    {"password": "invalid"},
                )
            ],
        ):
            with self.subTest(fields=list(change)), self.assertRaises(gate.Invalid):
                gate.validate(dict(REPORT, **change))

    def test_cli_exports_native_and_single_stage_cards_without_private_metadata(self):
        schema = deepcopy(REPORT)
        first, second, _ = schema.pop("cards")
        answers = [
            dict(
                id=first["id"],
                name=first["name"],
                creator={"email": "private"},
                dataset_query={"type": "native", "database": 7, "native": {"query": first["sql"]}},
            ),
            dict(
                id=second["id"],
                name=second["name"],
                dataset_query={
                    "lib/type": "mbql/query",
                    "database": 7,
                    "stages": [{"lib/type": "mbql.stage/native", "native": second["sql"]}],
                },
            ),
        ]
        with TemporaryDirectory() as root:
            a, b, c = [Path(root, name) for name in ("schema.json", "cards.json", "north.yaml")]
            a.write_text(json.dumps(schema))
            b.write_text(json.dumps(answers))
            out = StringIO()
            with redirect_stdout(out):
                self.assertEqual(gate.main(["export", str(a), str(b), "--format", "yaml"]), 0)
            self.assertNotIn("private", out.getvalue())
            c.write_text(out.getvalue())
            encoded = StringIO()
            with redirect_stdout(encoded):
                self.assertEqual(gate.main(["format", str(c)]), 0)
            self.assertEqual(json.loads(encoded.getvalue()), dict(schema, cards=[first, second]))

    def test_denies_wrong_database_archives_templates_and_untranslated_queries(self):
        schema = deepcopy(REPORT)
        first = schema.pop("cards")[0]
        query = {"type": "native", "database": 7, "native": {"query": first["sql"]}}
        for bad in (
            dict(query, database=8),
            dict(query, native=None),
            dict(query, parameters=[{}]),
            dict(query, native={"query": "select 1", "template-tags": {"amount": {}}}),
            {"database": 7, "type": "query", "query": {}},
            {"database": 7, "lib/type": "mbql/query", "stages": [{}, {}]},
            {"database": 7, "lib/type": "mbql/query", "stages": [{"lib/type": "mbql.stage/mbql"}]},
        ):
            with self.assertRaises(gate.Invalid):
                gate.export(schema, [dict(first, dataset_query=bad)])
        with self.assertRaises(gate.Invalid):
            gate.export(schema, [dict(first, dataset_query=query, archived=True)])

    def test_malformed_inputs_and_links_fail_without_leaking_payload(self):
        with TemporaryDirectory() as root:
            path = Path(root, "north.json")
            path.write_text('{"secret":"sensitive"')
            link = Path(root, "south.yaml")
            link.symlink_to(path)
            for p in (path, link, Path(root, "absent")):
                out = StringIO()
                with redirect_stderr(out):
                    self.assertEqual(gate.main(["check", str(p)]), 2)
                self.assertNotIn("sensitive", out.getvalue())
