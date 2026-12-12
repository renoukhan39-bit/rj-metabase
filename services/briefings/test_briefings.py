import datetime as dt
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import briefings as app


class Briefings(unittest.TestCase):
    def setUp(self):
        self.env = dict(MB_URL="http://app", MB_API_KEY="read", SMTP_HOST="mail", SMTP_PASSWORD="pw",
                        SMTP_FROM="from@example.org", SMTP_USER="test", WA_PHONE_ID="123", WA_TOKEN="key",
                        WA_VERSION="v23.0", SALES_WEBHOOK="https://hooks.slack.com/services/A/B/C")
        self.job = dict(id="revenue", title="Revenue", card=4, time="09:00", days=[1], zone="Asia/Kolkata",
                        destinations=[dict(kind="email", to="to@example.org"),
                                      dict(kind="slack", webhookEnv="SALES_WEBHOOK"),
                                      dict(kind="whatsapp", to="919999999999", template="report", language="en_US")])
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.now = dt.datetime(2026, 1, 5, 3, 30, tzinfo=dt.timezone.utc)
        self.data = json.dumps(dict(status="completed", data=dict(cols=[{"name": "Sales"}], rows=[[42]]))).encode()

    def tick(self, seconds=0):
        return app.run(self.db, [self.job], self.now + dt.timedelta(seconds=seconds), self.env)

    @patch("briefings.smtplib.SMTP_SSL")
    @patch("briefings.post")
    def test_due_once_in_local_time_and_real_channel_formats(self, post, smtp):
        app.validate([self.job], self.env)
        smtp.return_value.__enter__.return_value.send_message.return_value = {}
        post.side_effect = [self.data, b"ok", b'{"messages":[{"id":"m"}]}']
        for offset in [-60, 0, 30, 3600, 86400]:
            self.assertEqual(self.tick(offset), 0)
        self.assertEqual(post.call_count, 3)
        self.assertEqual(post.call_args_list[0].args[2]["X-API-Key"], "read")
        self.assertIn("Sales = 42", post.call_args_list[1].args[1]["blocks"][0]["text"]["text"])
        self.assertEqual(post.call_args.args[1]["template"]["components"][0]["parameters"][0]["text"], "Revenue Sales = 42")
        smtp.return_value.__enter__.return_value.send_message.assert_called_once()

    @patch("briefings.summary", return_value="data")
    @patch("briefings.deliver")
    def test_retry_only_failed_destination(self, deliver, summary):
        deliver.side_effect = [None, RuntimeError(), None, None]
        self.assertEqual(self.tick(), 1)
        self.tick(30)
        self.assertEqual(deliver.call_count, 3)
        self.tick(61)
        self.assertEqual(deliver.call_args.args[1]["kind"], "slack")
        self.assertEqual(deliver.call_count, 4)

    @patch("briefings.summary", return_value="briefing")
    @patch("briefings.post")
    @patch("briefings.smtplib.SMTP_SSL")
    def test_unaccepted_deliveries_are_not_marked_sent(self, smtp, post, summary):
        mail = smtp.return_value.__enter__.return_value
        mail.send_message.side_effect = [{"to@example.org": (550, b"refused")}, {}]
        post.side_effect = [b"not ok", b'{"messages":[{}]}', b"ok", b'{"messages":[{"id":"m"}]}']
        self.assertEqual(self.tick(), 3)
        self.assertEqual(self.db.execute("SELECT sum(sent) FROM delivery").fetchone()[0], 0)
        self.assertEqual(self.tick(60), 0)
        self.assertEqual(self.db.execute("SELECT sum(sent) FROM delivery").fetchone()[0], 3)
        self.assertEqual(summary.call_count, 2)

    @patch("briefings.post", return_value=b'{"status":"failed"}')
    @patch("briefings.deliver")
    def test_query_failure_sends_nothing(self, deliver, post):
        with patch("sys.stdout", new_callable=io.StringIO) as log:
            self.assertEqual(self.tick(), 3)
        self.assertIn("query failed", log.getvalue())
        self.assertNotIn("delivery failed", log.getvalue())
        post.assert_called_once()
        deliver.assert_not_called()
        self.assertEqual(self.tick(59), 0)
        post.return_value = self.data
        self.assertEqual(self.tick(60), 0)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(deliver.call_count, 3)

    @patch("briefings.summary", return_value="data")
    @patch("briefings.deliver", side_effect=RuntimeError("private provider detail"))
    def test_retry_budget_resets_on_next_scheduled_day(self, deliver, summary):
        self.job["days"] = [1, 2]
        self.job["destinations"] = self.job["destinations"][:1]
        with patch("sys.stdout", new_callable=io.StringIO) as log:
            for minute in (0, 1, 3, 7, 15):
                self.assertEqual(self.tick(60 * minute), 1)
            self.assertEqual(self.tick(60 * 31), 0)
            self.assertEqual(deliver.call_count, 5)
            self.assertEqual(self.tick(86400), 1)
        self.assertEqual(summary.call_count, 6)
        self.assertNotIn("private provider detail", log.getvalue())

    @patch("briefings.post")
    def test_empty_and_truncated_results(self, post):
        result = json.loads(self.data)
        result["data"]["rows"] = []
        post.return_value = json.dumps(result).encode()
        self.assertIn("No rows", app.summary(self.job, self.env))
        result["data"]["rows"] = [[None], [2], [3], [4], [5], [6]]
        post.return_value = json.dumps(result).encode()
        text = app.summary(self.job, self.env)
        self.assertIn("Sales = —", text)
        self.assertIn("Sales = 5", text)
        self.assertNotIn("Sales = 6", text)
        self.assertIn("First five rows only", text)

    def test_invalid_config_never_opens_ledger_or_contacts_a_provider(self):
        for option in ([], ["--check"], ["--once"]):
            with (
                self.subTest(option=option),
                patch.dict(os.environ, self.env, clear=True),
                patch("sys.argv", ["briefings.py", *option]),
                patch("briefings.sqlite3.connect") as db,
                patch("briefings.post") as post,
                patch("briefings.deliver") as deliver,
                patch("sys.stderr", new_callable=io.StringIO) as errors,
            ):
                os.environ["BRIEFINGS_FILE"] = str(Path(__file__).with_name("jobs.example.json"))
                del os.environ["MB_API_KEY"]
                with self.assertRaises(SystemExit) as exit_code:
                    app.main()
                self.assertEqual(exit_code.exception.code, 2)
                self.assertIn("MB_API_KEY", errors.getvalue())
                db.assert_not_called()
                post.assert_not_called()
                deliver.assert_not_called()

    def test_check_cli_rejects_bad_url_and_allows_valid_offline_configuration(self):
        script = Path(app.__file__)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp, "ledger.sqlite")
            env = dict(self.env, BRIEFINGS_FILE=str(script.with_name("jobs.example.json")),
                       BRIEFINGS_DB=str(ledger))

            def check():
                return subprocess.run([sys.executable, "-B", str(script), "--check"], env=env,
                                      capture_output=True, text=True, timeout=10)

            env["MB_URL"] = "https://user:private-value@host/reports"
            result = check()
            self.assertEqual(result.returncode, 2)
            self.assertIn("MB_URL", result.stderr)
            self.assertNotIn("private-value", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            env["MB_URL"] = "https://example.invalid/reports/"
            result = check()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("No queries or deliveries", result.stdout)
            self.assertFalse(ledger.exists())

    def test_reject_invalid_metabase_and_channel_settings(self):
        for key in self.env:
            with self.subTest(missing=key), self.assertRaises(app.ConfigurationError):
                app.validate([self.job], {k: v for k, v in self.env.items() if k != key})
        for key, values in {
            "MB_URL": ["", " ", "app", "file:///tmp", "https://", "http://host:0", "https://host:65536",
                       "http://foo:abc", "http://bad host", "http://host?x=1", "https://host/#frag", "http://["],
            "MB_API_KEY": ["", "  ", "key\n", "a b"],
            "SMTP_PORT": ["", "0", "-1", "65536", "smtp"],
            "WA_TOKEN": ["", "  "],
        }.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(app.ConfigurationError):
                    app.validate([self.job], {**self.env, key: value})

    def test_only_configured_channels_need_credentials(self):
        env = {key: self.env[key] for key in ("MB_URL", "MB_API_KEY", "SALES_WEBHOOK")}
        self.job["destinations"] = self.job["destinations"][1:2]
        app.validate([self.job], env)

    def test_reject_invalid_schedules_and_duplicate_recipients(self):
        for jobs in ([], [self.job, self.job], [dict(self.job, days=[True])], [dict(self.job, time="24:00")],
                     [dict(self.job, zone="Invalid/Zone")], [dict(self.job, card=0)],
                     [dict(self.job, destinations=self.job["destinations"] * 2)]):
            with self.subTest(jobs=jobs), self.assertRaises(app.ConfigurationError):
                app.validate(jobs, self.env)

    def test_invalid_destination_rejected(self):
        self.env["SALES_WEBHOOK"] = "https://example.org"
        with self.assertRaises(ValueError):
            app.validate([self.job], self.env)
