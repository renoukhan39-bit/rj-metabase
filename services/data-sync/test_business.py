"""Provider response fixtures shared by the unit and disposable-warehouse tests."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

import business
import sources
from sources import Invalid
import worker

CONFIG = dict(STRIPE_READ_KEY="test-stripe", SHOPIFY_STORE="demo", SHOPIFY_VERSION="2026-10",
              SHOPIFY_READ_TOKEN="test-shop", META_ACCOUNT_ID="12", META_VERSION="v25.0",
              META_ADS_TOKEN="test-meta", GA4_PROPERTY_ID="456", GA4_CLIENT_ID="test-id",
              GA4_CLIENT_SECRET="test-secret", GA4_REFRESH_TOKEN="test-refresh")
METRICS = ["sessions", "activeUsers", "screenPageViews"]


def report(day, counts):
    return {"dimensionHeaders": [{"name": "date"}], "metricHeaders": [{"name": m} for m in METRICS],
            "rowCount": 2, "rows": [{"dimensionValues": [{"value": day.strftime("%Y%m%d")}],
                                     "metricValues": [{"value": str(v)} for v in counts]}]}


class Provider:
    """Only approved test hosts are intercepted. All other requests go through the supplied Metabase transport."""
    def __init__(self, metabase):
        self.metabase = metabase
        self.updated = False
        self.failure = None
        self.calls = []
        self.day = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=3)

    def __call__(self, url, headers, body=None, **kwargs):
        if url.startswith(os.environ["MB_URL"] + "/api/"):
            return self.metabase(url, headers, body, **kwargs)
        assert url.startswith("https://") and "X-API-Key" not in headers and "Cookie" not in headers
        host = urlparse(url).netloc
        path = urlparse(url).path
        query = parse_qs(urlparse(url).query)
        self.calls.append((host, query, body))
        if host == "oauth2.googleapis.com":
            assert path == "/token" and parse_qs(body.decode()) == {
                "client_id": ["test-id"], "client_secret": ["test-secret"],
                "refresh_token": ["test-refresh"], "grant_type": ["refresh_token"]}
            return b'{"access_token":"test-access"}', {}
        assert kwargs["expected_status"] == 200
        response_headers = {}
        if host == "api.stripe.com":
            assert path == "/v1/charges" and headers["Authorization"] == "Bearer test-stripe"
            assert int(query["created[lt]"][0]) - int(query["created[gte]"][0]) == 30 * 86400
            assert int(query["created[lt]"][0]) % 86400 == 0
            second = "starting_after" in query
            assert not second or query["starting_after"] == ["ch_1"]
            page = {"data": [{"id": "ch_2" if second else "ch_1", "created": int(self.day.timestamp()),
                              "status": "succeeded", "currency": "usd", "amount": 4500 if second else 1290,
                              "amount_refunded": 290 if self.updated and not second else 0}], "has_more": not second}
        elif host == "demo.myshopify.com":
            assert path == "/admin/api/2026-10/graphql.json" and headers["X-Shopify-Access-Token"] == "test-shop"
            request = json.loads(body)
            assert "currentTotalPriceSet" in request["query"] and "customer" not in request["query"]
            variables = request["variables"]
            assert "created_at:>='" in variables["filter"] and "created_at:<'" in variables["filter"]
            assert variables["after"] in (None, "shop-page-2")
            second = variables["after"] is not None
            price = ("25.40" if self.updated else "25") if not second else "11.00"
            node = {"id": "gid://shopify/Order/" + ("456" if second else "123"),
                    "createdAt": self.day.isoformat(), "displayFinancialStatus": None if second else "PAID",
                    "currentTotalPriceSet": {"shopMoney": {"amount": price, "currencyCode": "EUR"}}}
            page = {"data": {"orders": {"nodes": [node], "pageInfo": {
                "hasNextPage": not second, "endCursor": "shop-page-2" if not second else "last"}}}}
            response_headers["X-Shopify-API-Version"] = "2026-10"
        elif host == "graph.facebook.com":
            assert path == "/v25.0/act_12/insights" and headers["Authorization"] == "Bearer test-meta"
            assert query["level"] == ["campaign"] and query["time_increment"] == ["1"]
            assert query["date_preset"] == ["last_30d"]
            second = "after" in query
            assert not second or query["after"] == ["opaque+/="]
            page = {"data": [{"campaign_id": "120000002" if second else "120000001",
                              "campaign_name": "Summer" if second else "Winter",
                              "date_start": str(self.day.date()), "account_currency": "USD",
                              "impressions": "650", "clicks": "12" if self.updated else "0",
                              "spend": "33.75" if self.updated else "19.50"}]}
            if not second:
                page["paging"] = {"next": "https://ignored.invalid/next", "cursors": {"after": "opaque+/="}}
        elif host == "analyticsdata.googleapis.com":
            assert path == "/v1beta/properties/456:runReport" and headers["Authorization"] == "Bearer test-access"
            payload = json.loads(body)
            assert payload["dateRanges"] == [{"startDate": "30daysAgo", "endDate": "yesterday"}]
            assert payload["metrics"] == [{"name": name} for name in METRICS]
            assert payload["offset"] in ("0", "1")
            second = payload["offset"] == "1"
            page = report(self.day + timedelta(days=int(second)), [15 if self.updated else 5, 4, 13])
        else:
            raise AssertionError("Unexpected test host")
        if second and self.failure == "denied":
            raise HTTPError(url, 403, "private provider diagnostic", {}, None)
        if second and self.failure == "malformed":
            page = {}
        return json.dumps(page).encode(), response_headers


class Connectors(unittest.TestCase):
    def setUp(self):
        self.env = dict(CONFIG, STATE_PATH=":memory:", MB_URL="http://mb", MB_API_KEY="test-mb")
        self.provider = Provider(self.metabase)
        self.separator = ".,"
        self.writes = []
        for mock in (patch.dict(os.environ, self.env), patch("sources.fetch", self.provider),
                     patch("business.fetch", self.provider)):
            mock.start()
            self.addCleanup(mock.stop)
        self.db = worker.connect()
        self.addCleanup(self.db.close)

    def metabase(self, url, headers, body, *, expected_status):
        if url.endswith("/session/properties"):
            self.assertEqual(headers, {})
            self.assertEqual(expected_status, 200)
            return json.dumps({"custom-formatting": {"type/Number": {"number_separators": self.separator}}}).encode(), {}
        self.assertEqual(headers["X-API-Key"], "test-mb")
        self.writes.append((url, body))
        if url.endswith("/upload/csv"):
            self.assertEqual(expected_status, 200)
            return b"8", {"metabase-table-id": "7"}
        self.assertEqual((url, expected_status), ("http://mb/api/table/7/replace-csv-atomic", 204))
        return b"", {}

    def connect(self, kind):
        return worker.dispatch(self.db, "/data-sync/api/connect", {}, json.dumps({"kind": kind}))

    def test_stripe_connect_again_preserves_model(self):
        first = self.connect("stripe")
        self.provider.updated = True
        self.assertEqual(self.connect("stripe"), first)
        self.assertEqual(first, {"table": 7, "model": 8, "rows": 2})
        self.assertEqual(len(self.writes), 2)
        self.assertIn(b"usd,1290,00", self.writes[0][1])
        self.assertIn(b"usd,1290,290", self.writes[1][1])
        self.assertEqual(self.db.execute("SELECT count(*) FROM imports").fetchone()[0], 1)
        self.assertEqual(worker.read(self.db, 7)["interval"], 86400)

    def test_shopify_graphql_cursor_nullable_status_and_money(self):
        data = list(business.rows("shopify", self.env))
        self.assertEqual(data[1][-2:], ["EUR", "25.0"])
        self.assertEqual(data[2][2], None)
        self.separator = ",."
        self.provider.updated = True
        self.connect("shopify")
        self.assertIn(b'PAID,EUR,"25,40"', self.writes[0][1])

    def test_money_refresh_fails_closed_when_site_formatting_is_unreadable(self):
        for kind in ("shopify", "meta"):
            with self.subTest(kind=kind):
                self.db.execute("DELETE FROM imports")
                self.writes.clear()
                self.separator = ",."
                first = self.connect(kind)
                before = dict(worker.read(self.db, first["table"]))
                with patch("sources.fetch", return_value=(b'{"custom-formatting":null}', {})):
                    with self.assertRaisesRegex(Invalid, "number formatting"):
                        self.connect(kind)
                self.assertEqual(dict(worker.read(self.db, first["table"])), before)
                self.assertEqual(len(self.writes), 1)
                self.assertIn(b'"25,0"' if kind == "shopify" else b'"19,50"', self.writes[0][1])
                self.separator = ".,"
                self.assertEqual(self.connect(kind), first)
                self.assertIn(b'25.0' if kind == "shopify" else b'19.50', self.writes[1][1])

    def test_meta_uses_opaque_cursor_on_fixed_host(self):
        data = list(business.rows("meta", self.env))
        self.assertEqual(data[2][1], "120000002")
        self.assertEqual(data[1][-2:], ["00", "19.50"])
        self.assertEqual([host for host, *_ in self.provider.calls], ["graph.facebook.com"] * 2)

    def test_ga4_date_metrics_offset_and_grant(self):
        rows = list(business.rows("ga4", self.env))
        self.assertEqual(rows[1][0], self.provider.day.date())
        self.assertEqual(rows[1][1:], ["5", "4", "13"])
        self.assertEqual(len(self.provider.calls), 3)

    def test_reject_unconfigured_provider_bad_host_and_stalled_pages(self):
        for key, bad in [("SHOPIFY_STORE", "elsewhere.example.org/path"), ("SHOPIFY_VERSION", "2026-02"),
                         ("GA4_PROPERTY_ID", "x"), ("STRIPE_READ_KEY", " "), ("META_VERSION", "25")]:
            kind = next(k for k, (_, keys) in business.PROVIDERS.items() if key in keys)
            with self.subTest(key=key), self.assertRaises(Invalid):
                business.rows(kind, {**self.env, key: bad})
        with self.assertRaises(Invalid):
            self.connect("unknown")
        with self.assertRaises(Invalid):
            list(business.pages(lambda cursor: None, lambda data: ([{}], True, "same")))
        self.assertEqual(self.provider.calls, [])

    def test_meta_allows_empty_intermediate_page(self):
        records = iter([([], True, "valid"), ([{"id": "one"}], False, None)])
        self.assertEqual(list(business.pages(lambda _: next(records), lambda data: data, allow_empty=True)),
                         [{"id": "one"}])

    def test_no_partial_replace_on_provider_failure(self):
        for kind in business.PROVIDERS:
            for failure in ("denied", "malformed"):
                self.provider.failure = failure
                with self.subTest(kind=kind, failure=failure), self.assertRaises((HTTPError, Invalid)):
                    self.connect(kind)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.db.execute("SELECT count(*) FROM imports").fetchone()[0], 0)

    def test_no_partial_replace_on_graphql_error_or_version_change(self):
        for body, headers in [(b'{"data":{},"errors":[{"message":"denied"}]}', {}),
                              (b'{"data":{}}', {"X-Shopify-API-Version": "2026-07"})]:
            with patch("business.fetch", return_value=(body, headers)), self.assertRaises(Invalid):
                business.request("https://demo.myshopify.com/admin/api/2026-10/graphql.json",
                                 {"X-Shopify-Access-Token": "test"}, {"query": "fixture"})
        self.assertEqual(self.writes, [])

    def test_ga4_thresholded_page_keeps_last_complete_snapshot(self):
        self.connect("ga4")
        before = dict(worker.read(self.db, 7))
        first = report(self.provider.day, [4, 3, 10])
        second = report(self.provider.day + timedelta(days=1), [5, 4, 11])
        second["metadata"] = {"subjectToThresholding": True}
        with patch("business.request", side_effect=[first, second]), self.assertRaises(Invalid):
            self.connect("ga4")
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(dict(worker.read(self.db, 7)), before)

    def test_ga4_mismatched_counts_headers_and_missing_metrics(self):
        first = report(self.provider.day, [4, 3, 10])
        bad = report(self.provider.day + timedelta(days=1), [5, 3])
        for page in [{}, first, bad, {**first, "rowCount": 1}, {**first, "rows": []},
                     {**first, "metricHeaders": first["metricHeaders"][::-1]},
                     {**first, "metadata": {"dataLossFromOtherRow": True}},
                     {**first, "metadata": {"samplingMetadatas": [{"samplesReadCount": 2}]}}]:
            with self.subTest(page=page), patch("business.request", side_effect=[first, page]), self.assertRaises(Invalid):
                self.connect("ga4")
        self.assertEqual(self.writes, [])

    def test_reject_duplicate_and_incomplete_records(self):
        created = int(self.provider.day.timestamp())
        charge = dict(id="ch_1", created=created, status="succeeded", currency="usd", amount=1200, amount_refunded=0)
        for kind, pages in [("stripe", [{"data": [charge], "has_more": True}, {"data": [charge], "has_more": False}]),
                            ("stripe", [{"data": [charge], "has_more": True}, {"data": [], "has_more": False}]),
                            ("stripe", [{"data": [charge], "has_more": None}]),
                            ("stripe", [{"data": [dict(charge, created=0)], "has_more": False}]),
                            ("stripe", [{"data": [dict(charge, amount=False)], "has_more": False}]),
                            ("meta", [{"data": [{"campaign_id": "1"}]}]),
                            ("meta", [{"data": [], "paging": {"next": "ignored"}}]),
                            ("shopify", [{"data": {"orders": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}])]:
            with self.subTest(kind=kind), patch("business.request", side_effect=pages), self.assertRaises(Invalid):
                self.connect(kind)
        self.assertEqual(self.writes, [])

    def test_scheduled_failure_and_recovery_all_sources(self):
        for kind in business.PROVIDERS:
            with self.subTest(kind=kind), closing(worker.connect()) as db:
                self.provider.failure = None
                worker.dispatch(db, "/data-sync/api/connect", {}, json.dumps({"kind": kind}))
                before = worker.read(db, 7)
                count = len(self.writes)
                self.provider.failure = "denied"
                db.execute("UPDATE imports SET due=0")
                worker.scheduled(db)
                worker.scheduled(db)
                after = worker.read(db, 7)
                self.assertTrue(after["error"])
                self.assertNotIn("private", after["error"])
                self.assertEqual(after["updated"], before["updated"])
                self.assertEqual(len(self.writes), count)
                self.provider.failure = None
                db.execute("UPDATE imports SET due=0")
                worker.scheduled(db)
                self.assertEqual(len(self.writes), count+1)
                self.assertEqual(worker.read(db, 7)["error"], "")

    def test_no_credentials_or_account_ids_in_browser_or_persisted_source(self):
        self.connect("ga4")
        data = worker.dispatch(self.db, "/data-sync/api/list", {}, b"{}")
        self.assertEqual({c["kind"] for c in data["connectors"] if c["ready"]}, set(business.PROVIDERS))
        self.assertEqual(json.loads(worker.read(self.db, 7)["source"]), {"kind": "ga4"})
        self.assertNotIn("test-", json.dumps(data))
