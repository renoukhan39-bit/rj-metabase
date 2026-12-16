"""Deliver over real TLS sockets to disposable loopback receivers. No provider accounts."""
import base64
from contextlib import closing
import datetime as dt
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import socketserver
import sqlite3
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import briefings as app


class Receiver(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, self.headers, payload))
        if self.path == "/analytics/api/card/42/query":
            body = b'{"status":"completed","data":{"cols":[{"name":"Sales"}],"rows":[[42]]}}'
        elif self.path == "/services/A/B/C":
            if self.server.refuse_slack:
                self.server.refuse_slack = False
                self.send_error(503)
                return
            body = b"ok"
        elif self.path == "/v23.0/123/messages":
            body = b'{"messages":[{"id":"accepted"}]}'
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)


class Mailbox(socketserver.StreamRequestHandler):
    def handle(self):
        self.wfile.write(b"220 localhost ready\r\n")
        for line in self.rfile:
            command = line.split()[0].upper()
            if command == b"EHLO":
                self.wfile.write(b"250-localhost\r\n250 AUTH PLAIN\r\n")
            elif command == b"AUTH":
                self.server.auth = base64.b64decode(line.split()[2])
                self.wfile.write(b"235 Accepted\r\n")
            elif command in (b"MAIL", b"RCPT"):
                self.wfile.write(b"250 OK\r\n")
            elif command == b"DATA":
                self.wfile.write(b"354 Send message\r\n")
                parts = []
                for part in self.rfile:
                    if part == b".\r\n":
                        break
                    parts.append(part)
                self.server.mail.append(BytesParser(policy=policy.default).parsebytes(b"".join(parts)))
                self.wfile.write(b"250 Queued\r\n")
            elif command == b"QUIT":
                self.wfile.write(b"221 Bye\r\n")
                return
            else:
                self.wfile.write(b"500 Unexpected command\r\n")


class Delivery(unittest.TestCase):
    def listen(self, server, tls):
        self.addCleanup(server.server_close)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def test_tls_delivery_and_retry_after_restart(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cert, key = tmp / "cert.pem", tmp / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-keyout", str(key), "-out", str(cert), "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=IP:127.0.0.1"], check=True, capture_output=True)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        web = HTTPServer(("127.0.0.1", 0), Receiver)
        web.requests, web.refuse_slack = [], True
        origin = f"https://127.0.0.1:{self.listen(web, tls)}"
        smtp = socketserver.TCPServer(("127.0.0.1", 0), Mailbox)
        smtp.mail = []
        env = dict(MB_URL=origin + "/analytics/", MB_API_KEY="question-key",
                   SMTP_HOST="127.0.0.1", SMTP_PORT=str(self.listen(smtp, tls)), SMTP_USER="operator",
                   SMTP_PASSWORD="demo", SMTP_FROM="from@example.org",
                   SALES_WEBHOOK="https://hooks.slack.com/services/A/B/C",
                   WA_PHONE_ID="123", WA_TOKEN="message-key", WA_VERSION="v23.0")
        jobs = json.loads(Path(__file__).with_name("jobs.example.json").read_text())
        app.validate(jobs, env)
        self.enterContext(patch.dict(os.environ, {"SSL_CERT_FILE": str(cert), "no_proxy": "*"}, clear=True))

        # Redirect only the two fixed provider addresses. Keep the production HTTP client.
        post = app.post
        routes = {env["SALES_WEBHOOK"]: origin + "/services/A/B/C",
                  "https://graph.facebook.com/v23.0/123/messages": origin + "/v23.0/123/messages"}

        def local_post(url, payload, headers=None):
            endpoint = routes.get(url, url)
            self.assertTrue(endpoint.startswith(origin + "/"))
            return post(endpoint, payload, headers)

        self.enterContext(patch.object(app, "post", local_post))
        due = dt.datetime(2026, 1, 5, 3, 30, tzinfo=dt.timezone.utc)

        def tick(seconds):
            with closing(sqlite3.connect(tmp / "ledger.db")) as db:
                return app.run(db, jobs, due + dt.timedelta(seconds=seconds), env)

        self.assertEqual(tick(-1), 0)
        self.assertEqual(web.requests, [])
        self.assertEqual(tick(0), 1)  # Slack temporarily unavailable
        self.assertEqual(tick(59), 0)
        self.assertEqual(len(web.requests), 3)
        self.assertEqual(tick(60), 0)
        self.assertEqual(tick(3600), 0)
        query, slack, whatsapp, repeated_query, retry = web.requests
        self.assertEqual(query[0], "/analytics/api/card/42/query")
        self.assertEqual(query[1]["X-API-Key"], "question-key")
        self.assertEqual(query[2], {"parameters": []})
        self.assertEqual(repeated_query[0], query[0])
        self.assertEqual(slack[0], "/services/A/B/C")
        self.assertEqual(retry[2], slack[2])
        self.assertNotIn("Authorization", slack[1])
        self.assertIn("Sales = 42", retry[2]["blocks"][0]["text"]["text"])
        self.assertEqual(whatsapp[0], "/v23.0/123/messages")
        self.assertEqual(whatsapp[1]["Authorization"], "Bearer message-key")
        self.assertEqual(whatsapp[2]["to"], "12025550123")
        body = whatsapp[2]["template"]["components"][0]["parameters"][0]["text"]
        self.assertEqual(body, "Daily sales Sales = 42")
        for _, headers, _ in (slack, whatsapp, retry):
            self.assertNotIn("X-API-Key", headers)
        self.assertEqual(smtp.auth, b"\0operator\0demo")
        self.assertEqual(len(smtp.mail), 1)
        self.assertEqual(smtp.mail[0]["To"], "sales@example.org")
        self.assertEqual(smtp.mail[0]["Subject"], "Daily sales")
        self.assertIn("Sales = 42", smtp.mail[0].get_content())
