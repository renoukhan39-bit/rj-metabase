import io
import json
import os
import tempfile
import unittest
from urllib.error import HTTPError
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
        self.assertEqual(fetch.call_args.args[0], "http://mb/api/table/9/replace-csv-atomic")
        self.assertEqual(fetch.call_args.kwargs["expected_status"], 204)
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
            self.assertIn("valueRenderOption=UNFORMATTED_VALUE", fetch.call_args.args[0])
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

    @patch("worker.fetch", return_value=(b'{"is_superuser":true}', {}))
    @patch("worker.dispatch")
    def test_incomplete_request_never_reaches_upload(self, dispatch, fetch):
        env = {"PATH_INFO": "/data-sync/api/file", "REQUEST_METHOD": "POST", "HTTP_X_RJ_SYNC": "1",
               "HTTP_ORIGIN": os.environ["SYNC_ORIGIN"], "HTTP_COOKIE": "other=x; metabase.SESSION=a; ignored=y",
               "CONTENT_LENGTH": "500", "wsgi.input": io.BytesIO(b"total\n42\n"), "QUERY_STRING": "id=9&ext=csv"}
        status = []
        worker.app(env, lambda code, headers: status.append(code))
        self.assertEqual(status, ["400 Bad Request"])
        fetch.assert_called_once_with("http://mb/api/user/current", {"Cookie": "metabase.SESSION=a"})
        dispatch.assert_not_called()

    @patch("sources.fetch")
    def test_no_legacy_fallback_or_mapping_update_on_failure(self, fetch):
        path = "/data-sync/api/file"
        fetch.return_value = b"7", {"metabase-table-id": "9"}
        worker.dispatch(self.db, path, {"name": "Sales", "ext": "csv"}, b"total\n12\n14")
        before = dict(worker.read(self.db, 9))
        for code in (403, 404, 422, 500):
            fetch.reset_mock()
            fetch.side_effect = HTTPError("http://mb", code, "refused", {}, None)
            with self.assertRaises(HTTPError):
                worker.dispatch(self.db, path, {"id": 9, "ext": "csv"}, b"total\n24")
            self.assertEqual(fetch.call_count, 1)
            self.assertTrue(fetch.call_args.args[0].endswith("/9/replace-csv-atomic"))
            self.assertEqual(dict(worker.read(self.db, 9)), before)

    @patch("sources.build_opener")
    def test_html_success_page_is_not_a_committed_refresh(self, opener):
        opener.return_value.open.return_value.__enter__.return_value.status = 200
        with self.assertRaisesRegex(sources.Invalid, "Unexpected Metabase"):
            sources.upload("Sales", b"total\n42", 9)

    @patch("worker.get_rows")
    @patch("worker.upload", return_value=(9, 7))
    def test_retry_after_restart_and_pause(self, upload, get_rows):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, STATE_PATH=os.path.join(tmp, "sync.db")):
            db = worker.connect()
            try:
                worker.save(db, "Sales", {"kind": "sheets"}, [["total"], [12], [15]], 3600)
                with db:
                    db.execute("UPDATE imports SET due=0")
                previous = worker.read(db, 9)["updated"]
            finally:
                db.close()
            db = worker.connect()
            try:
                get_rows.return_value = [["total"], [24]]
                upload.side_effect = RuntimeError("internal error containing confidential data")
                with patch("worker.time.time", return_value=previous + 3600):
                    worker.scheduled(db)
                    worker.scheduled(db)
                row = worker.read(db, 9)
                self.assertEqual((row["total"], row["updated"], row["due"]), (2, previous, previous + 4500))
                self.assertTrue(row["error"])
                self.assertNotIn("confidential", row["error"])
                upload.side_effect = None
                with patch("worker.time.time", return_value=previous + 4500):
                    worker.scheduled(db)
                row = worker.read(db, 9)
                self.assertEqual((row["model"], row["total"], row["error"], row["due"]), (7, 1, "", previous + 8100))
                worker.dispatch(db, "/data-sync/api/schedule", {}, b'{"id":9,"interval":0}')
                with patch("worker.time.time", return_value=previous + 86400):
                    worker.scheduled(db)
                self.assertEqual(upload.call_count, 3)
            finally:
                db.close()

    def test_validation_boundaries(self):
        for rows in [[["a\x00"], [1]], [["a"], ["\x00"]], [["a", "A"], [1]], [["a"], [1, 2]],
                     [[str(i) for i in range(251)], [1]], [["a"], [" "]]]:
            with self.assertRaises(sources.Invalid):
                sources.csv_data(rows)
        with patch.object(sources, "MAX_ROWS", 1):
            self.assertEqual(sources.csv_data([[0, "B"], [False]])[2], b"0,B\r\nFalse,\r\n")
            with self.assertRaises(sources.Invalid):
                sources.csv_data([["a"], [1], [2]])
        with patch.object(sources, "LIMIT", 7), self.assertRaises(sources.Invalid):
            sources.csv_data([["a"], ["€"]])

    @patch("worker.upload")
    @patch("sources.token", return_value="test")
    @patch("sources.build_opener")
    def test_incomplete_sheet_does_not_replace_last_snapshot(self, opener, token, upload):
        upload.return_value = (9, 7)
        worker.save(self.db, "Sales", {"kind": "sheets", "spreadsheet": "01234567890", "range": "Sales!A:B"},
                    [["date", "amount"], ["Jan", 42], ["Feb", 13]], 3600)
        before = dict(worker.read(self.db, 9))
        response = opener.return_value.open.return_value.__enter__.return_value
        for status, value in [(206, 10), (200, {"invalid": 10}), (200, [10])]:
            response.status = status
            response.read.return_value = json.dumps({"values": [["date", "amount"], ["Jan", value]]}).encode()
            with self.subTest(status=status, value=value), self.assertRaises(sources.Invalid):
                worker.refresh(self.db, worker.read(self.db, 9))
            self.assertEqual(dict(worker.read(self.db, 9)), before)
            self.assertEqual(upload.call_count, 1)

    @patch("sources.fetch")
    def test_incomplete_google_responses_are_rejected(self, fetch):
        env = {"GOOGLE_CLIENT_ID": "cid", "GOOGLE_CLIENT_SECRET": "secret", "GOOGLE_REFRESH_TOKEN": "refresh"}
        source = {"spreadsheet": "01234567890", "range": "Sales!A1:B10"}
        fetch.side_effect = [(b'{"access_token":""}', {}), (b'{"access_token":"token"}', {}),
                             (b'{"values":["not a row"]}', {})]
        for _ in range(2):
            with self.assertRaises(sources.Invalid):
                sources.get_rows(source, env)

    @patch("sources.fetch")
    def test_typed_spreadsheet_cells_follow_the_upload_locale(self, fetch):
        import csv
        import xlwt

        rows = [["amount", "count", "flag", "text"], [12.34, 0, True, "12.34"], [-0.05, 1, False, "1,23"]]
        book = openpyxl.Workbook()
        xls = xlwt.Workbook()
        sheet = xls.add_sheet("Sales")
        for index, row in enumerate(rows):
            book.active.append(row)
            for column, value in enumerate(row):
                sheet.write(index, column, value)
        for ext, workbook in [("xlsx", book), ("xls", xls)]:
            stream = io.BytesIO()
            workbook.save(stream)
            for separators in (".", ".,", ",.", ", ", ".’"):
                with self.subTest(ext=ext, separators=separators):
                    fetch.reset_mock()
                    number = {"number_separators": separators}
                    fetch.return_value = json.dumps({"custom-formatting": {"type/Number": number}}).encode(), {}
                    data = sources.csv_data(sources.file_rows(ext, stream.getvalue()))[2]
                    self.assertEqual(list(csv.reader(io.StringIO(data.decode()))), [
                        rows[0], ["12" + separators[0] + "34", "00", "True", "12.34"],
                        ["-0" + separators[0] + "05", "01", "False", "1,23"]])
                    fetch.assert_called_once_with("http://mb/api/session/properties", {}, expected_status=200)

    @patch("worker.upload", return_value=(12, 20))
    @patch("sources.fetch")
    def test_sheet_refresh_uses_current_format_and_never_uploads_after_bad_settings(self, fetch, upload):
        data = {"spreadsheet": "01234567890", "range": "Sales!A1:B10", "name": "Sales", "interval": 3600}
        source = [(b'{"access_token":"token"}', {}), (b'{"values":[["amount"],[12.34],[1e-7]]}', {})]
        with patch.dict(os.environ, GOOGLE_CLIENT_ID="id", GOOGLE_CLIENT_SECRET="secret", GOOGLE_REFRESH_TOKEN="offline"):
            fetch.side_effect = source + [(b'{"custom-formatting":{}}', {})]
            worker.dispatch(self.db, "/data-sync/api/sheets", {}, json.dumps(data))
            self.assertEqual(upload.call_args.args[1], b'amount\r\n12.34\r\n0.0000001\r\n')
            fetch.side_effect = source + [(b'{"custom-formatting":{"type/Number":{"number_separators":",."}}}', {})]
            worker.refresh(self.db, worker.read(self.db, 12))
            self.assertEqual(upload.call_args.args[1:], (b'amount\r\n"12,34"\r\n"0,0000001"\r\n', 12))
            before = dict(worker.read(self.db, 12))
            for raw in (b'{}', b'{"custom-formatting":null}', b'{"custom-formatting":{"type/Number":{"number_separators":"?"}}}'):
                fetch.side_effect = source + [(raw, {})]
                with self.assertRaises(sources.Invalid):
                    worker.refresh(self.db, worker.read(self.db, 12))
            self.assertEqual(upload.call_count, 2)
            self.assertEqual(dict(worker.read(self.db, 12)), before)

    @patch("sources.fetch")
    def test_csv_values_are_already_text(self, fetch):
        raw = b'amount,count\r\n12.34,1\r\n"12,34",0\r\n'
        self.assertEqual(sources.csv_data(sources.file_rows("csv", raw))[2], raw)
        fetch.assert_not_called()
