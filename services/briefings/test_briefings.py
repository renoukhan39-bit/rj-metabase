import datetime as dt
import json
import sqlite3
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

    @patch("briefings.post", return_value=b'{"status":"failed"}')
    @patch("briefings.deliver")
    def test_query_failure_sends_nothing(self, deliver, post):
        self.assertEqual(self.tick(), 3)
        deliver.assert_not_called()

    def test_invalid_destination_rejected(self):
        self.env["SALES_WEBHOOK"] = "https://example.org"
        with self.assertRaises(ValueError):
            app.validate([self.job], self.env)
