import io
import json
import os
import unittest
from unittest.mock import patch

import openpyxl
import sources
import worker


class Sync(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"STATE_PATH": ":memory:", "MB_URL": "http://mb", "MB_API_KEY": "private",
                                      "SYNC_ORIGIN": "https://sync.example.org"})
        env.start()
        self.addCleanup(env.stop)
        self.db = worker.connect()
        self.addCleanup(self.db.close)

    def test_csv_and_excel(self):
        book = openpyxl.Workbook()
        book.active.append(["Name", "Value"])
        book.active.append(["a,b", 3])
        content = io.BytesIO()
        book.save(content)
        expected = b'Name,Value\r\n"a,b",3\r\n'
        for ext, data in [("csv", expected), ("xlsx", content.getvalue())]:
            self.assertEqual(sources.csv_data(sources.file_rows(ext, data))[2], expected)

    @patch("sources.fetch")
    def test_upload_refresh_and_guard_header(self, fetch):
        fetch.side_effect = [(b"7", {"metabase-table-id": "9"}), (b"", {})]
        query = {"name": "Revenue", "ext": "csv"}
        path = "/data-sync/api/file"
        worker.dispatch(self.db, path, query, b"total\n12")
        worker.dispatch(self.db, path, {"id": 9, "ext": "csv"}, b"total\n24")
        self.assertEqual(fetch.call_args_list[0].args[0], "http://mb/api/upload/csv")
        self.assertIn(b'name="collection_id"', fetch.call_args_list[0].args[2])
        self.assertEqual(fetch.call_args.args[0], "http://mb/api/table/9/replace-csv")
        self.assertEqual(worker.read(self.db, 9)["model"], 7)
        for content in (b"total\n", b"changed\n1", b"name,name\na,b"):
            with self.assertRaises(sources.Invalid):
                worker.dispatch(self.db, path, {"id": 9, "ext": "csv"}, content)
        self.assertEqual(fetch.call_count, 2)

    @patch("worker.upload", return_value=(12, 20))
    @patch("sources.fetch")
    def test_sheets_token_range_and_scheduled_replacement(self, fetch, upload):
        env = {"GOOGLE_CLIENT_ID": "cid", "GOOGLE_CLIENT_SECRET": "secret", "GOOGLE_REFRESH_TOKEN": "refresh"}
        fetch.side_effect = [(b'{"access_token":"token"}', {}), (b'{"values":[["date","amount"],["Jan",42]]}', {})] * 2
        data = {"spreadsheet": "https://docs.google.com/spreadsheets/d/01234567890/edit",
                "range": "Sales!A1:B10", "name": "Sales", "interval": 3600}
        with patch.dict(os.environ, env):
            worker.dispatch(self.db, "/data-sync/api/sheets", {}, json.dumps(data))
            self.assertIn("Sales%21A1%3AB10", fetch.call_args.args[0])
            self.assertEqual(fetch.call_args.args[1]["Authorization"], "Bearer token")
            self.db.execute("UPDATE imports SET due=0")
            worker.scheduled(self.db)
            worker.scheduled(self.db)
        self.assertEqual(upload.call_count, 2)
        self.assertEqual(upload.call_args.args[2], 12)

    @patch("worker.fetch", return_value=(b'{"is_superuser":false}', {}))
    def test_access_controls(self, fetch):
        env = {"PATH_INFO": "/data-sync/api/list", "REQUEST_METHOD": "POST",
               "HTTP_X_RJ_SYNC": "1", "HTTP_ORIGIN": "https://evil.example.org", "HTTP_COOKIE": "metabase.SESSION=a"}
        status = []
        worker.app(env, lambda code, headers: status.append(code))
        fetch.assert_not_called()
        env["HTTP_ORIGIN"] = os.environ["SYNC_ORIGIN"]
        worker.app(env, lambda code, headers: status.append(code))
        self.assertEqual(status, ["403 Forbidden", "403 Forbidden"])
