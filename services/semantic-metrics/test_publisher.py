"""Exercise the CLI and both authorization modes without production credentials."""

from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import Mock, patch

from rj_metrics.cli import configure, main
from rj_metrics.compiler import MetricError
from rj_metrics.publisher import Endpoint, scalar
from rj_metrics.yaml_input import parse_metric

ENV = {
    "MB_URL": "https://bi.invalid",
    "MB_API_KEY": "test",
    "RJ_WORKSPACE": "north",
    "RJ_COLLECTION_ID": "22",
    "RJ_DATABASE_ID": "7",
    "RJ_TABLE_ID": "1",
    "RJ_METRIC_ACL": "metabase",
}
EXAMPLE = Path(__file__).with_name("arr.yaml")


class ACLTest(unittest.TestCase):
    def test_no_implicit_or_partial_permission_modes(self):
        for change in [
            {"MB_API_KEY": ""},
            {"MB_SESSION": "test"},
            {"RJ_METRIC_ACL": ""},
            {"RJ_METRIC_ACL": "spicedb"},
            {"R22_URL": "https://r22.invalid"},
        ]:
            with self.subTest(change=change), self.assertRaises(MetricError):
                configure(ENV | change)
        self.assertIsNone(configure(ENV).r22)

    def test_remote_credentials_require_explicit_https_origin(self):
        for url in (
            "http://service.invalid",
            "https://user:pw@bi.invalid",
            "https://bi.invalid/?q=1",
            "https://bi.invalid/path",
            "//bi.invalid",
            "",
        ):
            with self.assertRaises(MetricError):
                Endpoint(url, {})

    def test_metric_and_principal_scoped_to_workspace_on_every_request(self):
        events = []
        replies = [
            (200, {"permissionship": "PERMISSIONSHIP_HAS_PERMISSION"}),
            (200, {"permissionship": "PERMISSIONSHIP_NO_PERMISSION"}),
            (200, {"permissionship": "PERMISSIONSHIP_CONDITIONAL_PERMISSION"}),
            (503, {"error": "do-not-log"}),
            (302, {}),
        ]

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                events.append(
                    (
                        self.path,
                        self.headers.get("Authorization"),
                        self.headers.get("X-API-Key"),
                        json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                    )
                )
                status, reply = replies.pop(0)
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(reply).encode())

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        client = configure(
            ENV
            | {
                "RJ_METRIC_ACL": "spicedb",
                "R22_TOKEN": "local-test",
                "R22_URL": f"http://127.0.0.1:{server.server_port}",
            }
        )
        client.mb.call = Mock(return_value={"id": 42})
        self.assertEqual(client.authorize("arr", "view"), "north/arr")
        for _ in range(3):
            with self.assertRaises(MetricError) as exc:
                client.query("arr")
            self.assertNotIn("do-not-log", str(exc.exception))
        with self.assertRaisesRegex(MetricError, "HTTP 302"):
            client.plan(parse_metric(EXAMPLE.read_text()))
        self.assertEqual([e[3]["permission"] for e in events], ["view"] * 4 + ["publish"])
        for path, auth, mb_key, body in events:
            self.assertEqual((path, auth, mb_key), ("/v1/permissions/check", "Bearer local-test", None))
            self.assertEqual(body["resource"], {"objectType": "metric", "objectId": "north/arr"})
            self.assertEqual(body["subject"]["object"], {"objectType": "user", "objectId": "north/42"})
            self.assertTrue(body["consistency"]["fullyConsistent"])
        self.assertEqual(client.mb.call.call_count, 5)
        for args in client.mb.call.call_args_list:
            self.assertEqual(args.args, ("GET", "/api/user/current"))

    def test_read_only_or_invalid_caller_never_previews(self):
        client = configure(ENV)
        client.mb.call = Mock(return_value={"can_write": False})
        with self.assertRaisesRegex(MetricError, "write permission"):
            client.plan(parse_metric(EXAMPLE.read_text()))
        client.mb.call.assert_called_once_with("GET", "/api/collection/22")
        for name in ("../arr", "north/arr", "", "arr?user=2"):
            with self.assertRaises(MetricError):
                client.query(name)
        self.assertEqual(client.mb.call.call_count, 1)


class ResultTest(unittest.TestCase):
    def test_non_scalar_or_failed_result_cannot_be_approved(self):
        result = {"status": "completed", "row_count": 1, "data": {"rows": [[0]]}}
        for number in [0, -1, 0.125, None]:
            self.assertEqual(scalar(result | {"data": {"rows": [[number]]}}), number)
        for rows in [[], [[None, 2]], [[0], [1]], [[True]], [["0"]], [[float("nan")]], [[float("inf")]]]:
            with self.assertRaises(MetricError):
                scalar(result | {"data": {"rows": rows}})
        for response in [{"status": "failed"}, {"row_count": 0}, {"data": None}]:
            with self.assertRaises(MetricError):
                scalar(result | response)

    def test_missing_or_malformed_listing_is_not_an_empty_collection(self):
        client = configure(ENV)
        item = {"id": 3, "description": "RJ metric v1 north/arr rev"}
        for data, total in [([], 1), ([item, item], 2), ([], None)]:
            client.mb.call = Mock(return_value={"offset": 0, "data": data, "total": total})
            with self.assertRaises(MetricError):
                client.query("arr")
        client.mb.call = Mock(return_value={"offset": 0, "data": [], "total": 0})
        with self.assertRaisesRegex(MetricError, "No published"):
            client.query("arr")

    def test_drift_on_second_page_stops_query(self):
        client = configure(ENV)
        client.mb.call = Mock(
            side_effect=[
                {"offset": 0, "data": [{"description": None}], "total": 2},
                {
                    "offset": 1,
                    "data": [{"description": "RJ metric v1 north/arr stale", "id": 4}],
                    "total": 2,
                },
                {
                    "id": 4,
                    "name": "arr",
                    "type": "metric",
                    "description": "RJ metric v1 north/arr stale",
                    "collection_id": 22,
                    "archived": False,
                    "dataset_query": {"database": 7, "stages": [{"source-table": 1}]},
                },
            ]
        )
        with self.assertRaisesRegex(MetricError, "changed"):
            client.query("arr")
        self.assertEqual(client.mb.call.call_count, 3)

    def test_cli_commands_and_sanitized_errors(self):
        client = Mock()
        for args, method in [
            (["plan", str(EXAMPLE)], client.plan),
            (["query", "arr"], client.query),
            (["apply", str(EXAMPLE), "--approve", "reviewed"], client.apply),
        ]:
            method.return_value = {"value": 0}
            output = io.StringIO()
            with (
                patch.dict(os.environ, {"RJ_METRICS_STATE": "state"}),
                patch("sys.argv", ["rj-metric", *args]),
                patch("rj_metrics.cli.configure", return_value=client),
                redirect_stdout(output),
            ):
                main()
            self.assertEqual(json.loads(output.getvalue()), {"value": 0})
            method.assert_called_once()
        for env in [{}, ENV | {"MB_SESSION": "test-secret"}]:
            output = io.StringIO()
            with (
                patch.dict(os.environ, env, clear=True),
                patch("sys.argv", ["rj-metric", "query", "arr"]),
                redirect_stderr(output),
                self.assertRaises(SystemExit) as exc,
            ):
                main()
            self.assertEqual(exc.exception.code, 2)
            self.assertNotIn("test-secret", output.getvalue())
