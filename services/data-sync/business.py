"""Read-only, paginated 30-day snapshots. All provider hosts and scopes are operator-controlled."""
from datetime import datetime, timedelta, timezone
import json
import re
from urllib.parse import urlencode

from sources import Invalid, fetch, token

PROVIDERS = {
    "stripe": ("Stripe charges", ["STRIPE_READ_KEY"]),
    "shopify": ("Shopify orders", ["SHOPIFY_STORE", "SHOPIFY_VERSION", "SHOPIFY_READ_TOKEN"]),
    "meta": ("Meta Ads campaigns", ["META_ACCOUNT_ID", "META_VERSION", "META_ADS_TOKEN"]),
    "ga4": ("GA4 daily traffic", ["GA4_PROPERTY_ID", "GA4_CLIENT_ID", "GA4_CLIENT_SECRET", "GA4_REFRESH_TOKEN"]),
}


def ready(kind, env):
    return kind in PROVIDERS and all(env.get(key) for key in PROVIDERS[kind][1])


def checked(pattern, value):
    if not re.fullmatch(pattern, value):
        raise Invalid("Check the configured provider ID or API version.")
    return value


def request(url, headers, body=None):
    raw, _ = fetch(url, headers, json.dumps(body).encode() if body is not None else None)
    data = json.loads(raw)
    if data.get("errors") or data.get("error"):
        raise Invalid("The provider rejected the request. Check credentials and access scopes.")
    return data


def pages(query, extract):
    cursor, seen = None, set()
    for _ in range(1000):
        records, more, next_cursor = extract(query(cursor))
        yield from records
        if not more:
            return
        if not next_cursor or next_cursor in seen or not records:
            raise Invalid("Provider pagination did not advance. No data replaced.")
        seen.add(next_cursor)
        cursor = next_cursor
    raise Invalid("Provider exceeded the page limit. No data replaced.")


def stripe(env, start, end):
    yield ["charge_id", "created_utc", "status", "currency", "amount_minor", "refunded_minor"]

    def query(cursor):
        params = {"limit": 100, "created[gte]": int(start.timestamp()), "created[lt]": int(end.timestamp())}
        if cursor:
            params["starting_after"] = cursor
        return request("https://api.stripe.com/v1/charges?" + urlencode(params),
                       {"Authorization": "Bearer " + env["STRIPE_READ_KEY"]})

    def extract(data):
        items = data["data"]
        return items, data["has_more"], items[-1]["id"] if items else None

    for row in pages(query, extract):
        created = datetime.fromtimestamp(row["created"], timezone.utc).isoformat()
        yield [row["id"], created, row["status"], row["currency"], row["amount"], row["amount_refunded"]]


def shopify(env, start, end):
    store = checked("[a-z0-9][a-z0-9-]{0,62}", env["SHOPIFY_STORE"])
    version = checked(r"20\d\d-(01|04|07|10)", env["SHOPIFY_VERSION"])
    url = f"https://{store}.myshopify.com/admin/api/{version}/graphql.json"
    headers = {"Content-Type": "application/json", "X-Shopify-Access-Token": env["SHOPIFY_READ_TOKEN"]}
    graphql = """query Orders($after: String, $filter: String!) {
      orders(first: 100, after: $after, query: $filter, sortKey: CREATED_AT) {
        nodes { id createdAt displayFinancialStatus currentTotalPriceSet { shopMoney { amount currencyCode } } }
        pageInfo { hasNextPage endCursor }
      }
    }"""
    yield ["order_id", "created_utc", "payment_status", "currency", "current_total"]

    def query(cursor):
        period = f"created_at:>='{start.date()}T00:00:00Z' created_at:<'{end.date()}T00:00:00Z'"
        return request(url, headers, {"query": graphql, "variables": {"after": cursor, "filter": period}})

    def extract(data):
        orders = data["data"]["orders"]
        info = orders["pageInfo"]
        return orders["nodes"], info["hasNextPage"], info["endCursor"]

    for row in pages(query, extract):
        money = row["currentTotalPriceSet"]["shopMoney"]
        yield [row["id"], row["createdAt"], row["displayFinancialStatus"], money["currencyCode"], money["amount"]]


def meta(env):
    account = checked(r"\d+", env["META_ACCOUNT_ID"])
    version = checked(r"v\d+\.\d+", env["META_VERSION"])
    url = f"https://graph.facebook.com/{version}/act_{account}/insights?"
    fields = ["date_start", "campaign_id", "campaign_name", "account_currency", "impressions", "clicks", "spend"]
    yield fields

    def query(cursor):
        params = {"fields": ",".join(fields), "level": "campaign", "date_preset": "last_30d", "time_increment": 1, "limit": 250}
        if cursor:
            params["after"] = cursor
        return request(url + urlencode(params), {"Authorization": "Bearer " + env["META_ADS_TOKEN"]})

    def extract(data):
        info = data.get("paging", {})
        # Never forward the bearer credential to a URL supplied by the previous page.
        return data["data"], bool(info.get("next")), info.get("cursors", {}).get("after")

    for row in pages(query, extract):
        yield [row.get(field) for field in fields]


def ga4(env):
    property_id = checked(r"\d+", env["GA4_PROPERTY_ID"])
    access = token({"GOOGLE_" + k: env["GA4_" + k] for k in ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN")})
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + access}
    url = f"https://analyticsdata.googleapis.com/v1beta/properties/{property_id}:runReport"
    metrics = ["sessions", "activeUsers", "screenPageViews"]
    yield ["date", "sessions", "active_users", "page_views"]

    def query(offset):
        payload = {"dateRanges": [{"startDate": "30daysAgo", "endDate": "yesterday"}],
                   "dimensions": [{"name": "date"}], "metrics": [{"name": m} for m in metrics],
                   "orderBys": [{"dimension": {"dimensionName": "date"}}], "limit": "1000", "offset": str(offset or 0)}
        return request(url, headers, payload), offset or 0

    def extract(result):
        data, offset = result
        rows = data.get("rows", [])
        count = offset + len(rows)
        return rows, count < data.get("rowCount", 0), count

    for row in pages(query, extract):
        day = datetime.strptime(row["dimensionValues"][0]["value"], "%Y%m%d").date()
        yield [day, *(v["value"] for v in row["metricValues"])]


def rows(kind, env):
    if not ready(kind, env):
        raise Invalid("Configure the selected provider on the server.")
    end = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=30)
    if kind == "stripe":
        return stripe(env, start, end)
    if kind == "shopify":
        return shopify(env, start, end)
    return meta(env) if kind == "meta" else ga4(env)
