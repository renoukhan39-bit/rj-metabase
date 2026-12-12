import json
import os
import unittest
from unittest.mock import patch
import business
from sources import Invalid
import worker


class Connectors(unittest.TestCase):
    def setUp(self):
        self.env = dict(STRIPE_READ_KEY="stripe", SHOPIFY_STORE="demo", SHOPIFY_VERSION="2026-01",
                        SHOPIFY_READ_TOKEN="shop", META_ACCOUNT_ID="12", META_VERSION="v23.0",
                        META_ADS_TOKEN="meta", GA4_PROPERTY_ID="456", GA4_CLIENT_ID="id",
                        GA4_CLIENT_SECRET="key", GA4_REFRESH_TOKEN="refresh", STATE_PATH=":memory:")
        env = patch.dict(os.environ, self.env)
        env.start()
        self.addCleanup(env.stop)

    @patch("business.request")
    def test_stripe_connect_again_preserves_model(self, request):
        charge = dict(id="ch_1", created=1770000000, status="succeeded", currency="usd", amount=1290, amount_refunded=0)
        first = dict(data=[charge], has_more=True)
        last = dict(data=[dict(charge, id="ch_2")], has_more=False)
        request.side_effect = [first, last, last]
        db = worker.connect()
        self.addCleanup(db.close)
        with patch("worker.upload", return_value=(7, 8)) as upload:
            for _ in range(2):
                worker.dispatch(db, "/data-sync/api/connect", {}, b'{"kind":"stripe"}')
            self.assertIn("starting_after=ch_1", request.call_args_list[1].args[0])
            self.assertIn(b"ch_1", upload.call_args_list[0].args[1])
            self.assertEqual(upload.call_args.args[2], 7)
            self.assertEqual(db.execute("SELECT count(*) FROM imports").fetchone()[0], 1)
            self.assertEqual(worker.read(db, 7)["interval"], 86400)

    @patch("business.request")
    def test_shopify_graphql_cursor_and_money(self, request):
        node = dict(id="gid://shopify/Order/123", createdAt="2026-01-01", displayFinancialStatus="PAID",
                    currentTotalPriceSet={"shopMoney": {"amount": "25.40", "currencyCode": "EUR"}})
        request.side_effect = [{"data": {"orders": {"nodes": [node], "pageInfo": {"hasNextPage": more, "endCursor": "abc"}}}}
                               for more in [True, False]]
        result = list(business.rows("shopify", self.env))
        self.assertEqual(result[-1][-2:], ["EUR", "25.40"])
        self.assertEqual(request.call_args.args[2]["variables"]["after"], "abc")
        self.assertIn("demo.myshopify.com/", request.call_args.args[0])

    @patch("business.request")
    def test_meta_uses_opaque_cursor_on_fixed_host(self, request):
        request.side_effect = [{"data": [{"campaign_id": "1"}], "paging": {"next": "https://example.org",
                                "cursors": {"after": "page2"}}}, {"data": [{"campaign_id": "2"}]}]
        data = list(business.rows("meta", self.env))
        self.assertEqual(data[-1][1], "2")
        self.assertTrue(request.call_args.args[0].startswith("https://graph.facebook.com/"))
        self.assertIn("after=page2", request.call_args.args[0])

    @patch("business.token", return_value="oauth")
    @patch("business.request")
    def test_ga4_date_metrics_offset(self, request, token):
        request.side_effect = [{"rowCount": 2, "rows": [{"dimensionValues": [{"value": date}],
                               "metricValues": [{"value": n} for n in ["5", "4", "13"]]}]} for date in ["20260101", "20260102"]]
        data = list(business.rows("ga4", self.env))
        self.assertEqual(data[-1][0].isoformat(), "2026-01-02")
        self.assertEqual(data[-1][1:], ["5", "4", "13"])
        self.assertEqual(request.call_args.args[2]["offset"], "1")
        self.assertEqual(request.call_args.args[1]["Authorization"], "Bearer oauth")

    def test_reject_unconfigured_provider_bad_host_and_stalled_pages(self):
        with self.assertRaises(Invalid):
            business.rows("unknown", self.env)
        self.env["SHOPIFY_STORE"] = "elsewhere.example.org/path"
        with self.assertRaises(Invalid):
            list(business.rows("shopify", self.env))
        with self.assertRaises(Invalid):
            list(business.pages(lambda cursor: None, lambda data: ([1], True, "same")))

    @patch("business.fetch", return_value=(b'{"errors":[{"message":"denied"}]}', {}))
    def test_no_partial_replace_on_graphql_error(self, fetch):
        with patch("worker.upload") as upload, self.assertRaises(Invalid):
            worker.dispatch(worker.connect(), "/data-sync/api/connect", {}, json.dumps({"kind": "shopify"}))
        upload.assert_not_called()
