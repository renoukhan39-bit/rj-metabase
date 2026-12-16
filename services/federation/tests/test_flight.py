import os
import secrets
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

import pyarrow as pa
import pyarrow.flight as flight
import pyarrow.parquet as pq
from rj_federation.plan import load
from rj_federation.server import JoinServer
from rj_federation.sources import clickhouse

EXAMPLE = Path(__file__).resolve().parents[1] / "example.json"


class FlightTest(unittest.TestCase):
    def setUp(self):
        self.plan = load(EXAMPLE)
        self.token = secrets.token_hex(24)
        self.options = flight.FlightCallOptions(
            headers=[(b"authorization", b"Bearer " + self.token.encode())], timeout=10
        )
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.accounts = Path(directory) / "accounts.parquet"
        pq.write_table(
            pa.table({"tenant_id": ["north", "south"], "id": [1, 1], "region": ["a", "b"]}), self.accounts
        )
        self.plan["sources"]["accounts"].update(kind="parquet", connection="RJ_ACCOUNTS")
        del self.plan["sources"]["accounts"]["table"]
        self.enterContext(patch.dict(os.environ, {"RJ_ACCOUNTS": str(self.accounts)}))

    def client(self):
        server = self.enterContext(JoinServer(self.plan, token=self.token))
        return self.enterContext(flight.connect(f"grpc://127.0.0.1:{server.port}"))

    def test_deny_before_source_access(self):
        with self.assertRaises(ValueError):
            JoinServer(self.plan)
        with self.assertRaises(ValueError):
            JoinServer(self.plan, token="short")
        client = self.client()
        bad = flight.FlightCallOptions(headers=[(b"authorization", b"Bearer invalid")])
        with patch("rj_federation.server.execute") as read:
            for option in (None, bad):
                with self.assertRaises(flight.FlightUnauthenticatedError):
                    client.do_get(flight.Ticket(b"revenue"), option)
            for ticket in [
                b"south",
                b'{"dataset":"revenue","columns":["tenant_id"]}',
                b'{"dataset":"other","columns":["region"]}',
            ]:
                with self.assertRaises(flight.FlightUnauthorizedError):
                    client.do_get(flight.Ticket(ticket), self.options)
            # PyArrow wraps GetSchema errors in ArrowException.
            with self.assertRaisesRegex(pa.ArrowException, "expected a dataset path"):
                client.get_schema(
                    flight.FlightDescriptor.for_command("SELECT * FROM accounts"), self.options
                )
            read.assert_not_called()

    def test_interrupted_clickhouse_does_not_return_partial_rows_and_can_retry(self):
        output = pa.BufferOutputStream()
        table = pa.table({"account_id": [1], "amount": [Decimal("0.03")]})
        with pa.ipc.new_stream(output, table.schema) as writer:
            writer.write_table(table)
        complete = output.getvalue().to_pybytes()
        responses = iter([complete[:-8], complete])
        queries = []

        class Source(BaseHTTPRequestHandler):
            def do_POST(self):
                queries.append(self.rfile.read(int(self.headers["Content-Length"])))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(next(responses))

            def log_message(self, *args):
                pass

        source = self.enterContext(HTTPServer(("127.0.0.1", 0), Source))
        thread = Thread(target=source.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(source.shutdown)
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "RJ_CH": f"http://127.0.0.1:{source.server_port}",
                    "RJ_CH_USER": "test",
                    "RJ_CH_PASSWORD": self.token,
                },
            )
        )
        client = self.client()
        request = flight.FlightDescriptor.for_path(b'{"dataset":"revenue","columns":["revenue","region"]}')
        info = client.get_flight_info(request, self.options)
        ticket = info.endpoints[0].ticket
        self.assertEqual(info.schema.names, ["revenue", "region"])
        with (
            self.assertLogs(level="ERROR") as logs,
            self.assertRaisesRegex(flight.FlightServerError, "join failed") as error,
        ):
            client.do_get(ticket, self.options).read_all()
        for secret in (self.token, str(self.accounts), "incomplete ClickHouse stream"):
            self.assertNotIn(secret, str(error.exception) + str(logs.output))
        self.assertEqual(
            client.do_get(ticket, self.options).read_all().to_pylist(),
            [{"region": "a", "revenue": Decimal("0.03")}],
        )
        self.assertEqual(queries[0], queries[1])
        self.assertIn(b"""WHERE "tenant_id" = 'north' LIMIT 10000001""", queries[0])

    def test_busy_server_rejects_second_request(self):
        client = self.client()
        pending = Event()
        resume = Event()

        def wait(plan):
            pending.set()
            if not resume.wait(5):
                raise TimeoutError()
            return pa.table({"region": ["west"], "revenue": [Decimal("1.00")], "events": [1]})

        def get():
            return client.do_get(flight.Ticket(b"revenue"), self.options).read_all()

        with patch("rj_federation.server.execute", wait), ThreadPoolExecutor(1) as pool:
            first = pool.submit(get)
            try:
                self.assertTrue(pending.wait(3))
                with self.assertRaises(flight.FlightUnavailableError):
                    get()
            finally:
                resume.set()
            self.assertEqual(first.result().num_rows, 1)

    def test_refuse_remote_plaintext_and_url_credentials(self):
        for url in (
            "http://db.example.com",
            "https://user:password@example.com",
            "https://example.com/?query=unsafe",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                list(clickhouse(url, "RJ_CH", "SELECT 1"))
