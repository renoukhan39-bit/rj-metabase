"""Read bounded, complete 30-day snapshots from the four configured providers."""
from datetime import date, datetime, timedelta, timezone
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
FORMATS = {
    "SHOPIFY_STORE": r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",
    "SHOPIFY_VERSION": r"20[0-9]{2}-(01|04|07|10)",
    "META_ACCOUNT_ID": r"[0-9]+",
    "META_VERSION": r"v[0-9]+\.[0-9]+",
    "GA4_PROPERTY_ID": r"[0-9]+",
}
INCOMPLETE = "Incomplete or inconsistent provider data. The existing snapshot was left unchanged."


def ready(kind, env):
    if not isinstance(kind, str) or kind not in PROVIDERS:
        return False
    for key in PROVIDERS[kind][1]:
        value = env.get(key, "")
        if not value.strip() or (key in FORMATS and not re.fullmatch(FORMATS[key], value)):
            return False
    return True


def require(condition):
    if not condition:
        raise Invalid(INCOMPLETE)


def text(value):
    require(isinstance(value, str) and value.strip())
    return value


def whole(value):
    # A CSV column containing only "0" and "1" is inferred as Boolean by Metabase.
    # Leading zeroes preserve integer inference even before a first refund or click.
    require(isinstance(value, (str, int)) and re.fullmatch(r"[0-9]+", str(value)))
    digits = str(value)
    return "0" + digits if digits in {"0", "1"} else digits


def currency(value):
    require(re.fullmatch("[a-zA-Z]{3}", text(value)))
    return value


def decimal_separator(env):
    # The upload parser uses the site's number formatting. A dot can be a thousands separator.
    # The settings editor omits defaults and environment overrides. Session properties include both.
    raw, _ = fetch(env["MB_URL"].rstrip("/") + "/api/session/properties", {}, expected_status=200)
    formatting = json.loads(raw)["custom-formatting"]
    separators = formatting.get("type/Number", {}).get("number_separators", ".,")
    if separators not in (".", ".,", ",.", ", ", ".’"):
        raise Invalid("Check the Metabase number formatting settings.")
    return separators[0]


def money(value, separator):
    require(re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", text(value)))
    # Preserve the fractional type when the first snapshot has only whole prices.
    return (value if "." in value else value + ".0").replace(".", separator)


def request(url, headers, body=None):
    raw, meta = fetch(url, headers, json.dumps(body).encode() if body is not None else None, expected_status=200)
    data = json.loads(raw)
    require(isinstance(data, dict))
    if data.get("errors") or data.get("error"):
        raise Invalid("The provider rejected the request. Check credentials and access scopes.")
    version = meta.get("X-Shopify-API-Version")
    if "X-Shopify-Access-Token" in headers and version and version != url.split("/")[-2]:
        raise Invalid("Shopify used a different API version. Configure a supported version.")
    return data


def pages(query, extract, *, allow_empty=False):
    cursor, seen = None, set()
    for _ in range(1000):
        records, more, next_cursor = extract(query(cursor))
        require(isinstance(records, list) and isinstance(more, bool))
        require(allow_empty or records)
        if more:
            if not next_cursor or next_cursor in seen:
                raise Invalid("Provider pagination did not advance. No data replaced.")
            seen.add(next_cursor)
        for record in records:
            require(isinstance(record, dict))
            yield record
        if not more:
            return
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
        return items, data["has_more"], text(items[-1]["id"]) if items else None

    for row in pages(query, extract):
        require(type(row["created"]) is int)
        created = datetime.fromtimestamp(row["created"], timezone.utc)
        require(start <= created < end)
        yield [text(row["id"]), created.isoformat(), text(row["status"]), currency(row["currency"]),
               whole(row["amount"]), whole(row["amount_refunded"])]


def shopify(env, start, end):
    store, version = env["SHOPIFY_STORE"], env["SHOPIFY_VERSION"]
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
        more = info["hasNextPage"]
        return orders["nodes"], more, text(info["endCursor"]) if more else None

    separator = decimal_separator(env)
    for row in pages(query, extract):
        price = row["currentTotalPriceSet"]["shopMoney"]
        created = datetime.fromisoformat(row["createdAt"])
        require(created.tzinfo and start <= created < end)
        status = row["displayFinancialStatus"]  # Nullable in the Admin GraphQL schema.
        yield [text(row["id"]), created.astimezone(timezone.utc).isoformat(),
               text(status) if status is not None else None, currency(price["currencyCode"]),
               money(price["amount"], separator)]


def meta(env):
    account, version = env["META_ACCOUNT_ID"], env["META_VERSION"]
    url = f"https://graph.facebook.com/{version}/act_{account}/insights?"
    fields = ["date_start", "campaign_id", "campaign_name", "account_currency", "impressions", "clicks", "spend"]
    yield fields

    def query(cursor):
        params = {"fields": ",".join(fields), "level": "campaign", "date_preset": "last_30d",
                  "time_increment": 1, "limit": 250}
        if cursor:
            params["after"] = cursor
        return request(url + urlencode(params), {"Authorization": "Bearer " + env["META_ADS_TOKEN"]})

    def extract(data):
        info = data.get("paging", {})
        require(isinstance(info, dict))
        # Meta may send empty intermediate pages. Follow only the opaque cursor on our original host.
        if "next" in info:
            text(info["next"])
            return data["data"], True, text(info["cursors"]["after"])
        return data["data"], False, None

    separator = decimal_separator(env)
    for row in pages(query, extract, allow_empty=True):
        require(re.fullmatch(r"[0-9]+", text(row["campaign_id"])))
        yield [date.fromisoformat(row["date_start"]), row["campaign_id"], text(row["campaign_name"]),
               currency(row["account_currency"]), whole(row["impressions"]), whole(row["clicks"]),
               money(row["spend"], separator)]


def ga4(env):
    property_id = env["GA4_PROPERTY_ID"]
    access = token({"GOOGLE_" + k: env["GA4_" + k] for k in ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN")})
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + access}
    url = f"https://analyticsdata.googleapis.com/v1beta/properties/{property_id}:runReport"
    metrics = ["sessions", "activeUsers", "screenPageViews"]
    yield ["date", "sessions", "active_users", "page_views"]

    # A single date dimension over 30 days permits at most 30 unique rows.
    total, offset = None, 0
    while True:
        payload = {"dateRanges": [{"startDate": "30daysAgo", "endDate": "yesterday"}],
                   "dimensions": [{"name": "date"}], "metrics": [{"name": m} for m in metrics],
                   "orderBys": [{"dimension": {"dimensionName": "date"}}], "limit": "1000", "offset": str(offset)}
        data = request(url, headers, payload)
        require([h["name"] for h in data["dimensionHeaders"]] == ["date"])
        require([h["name"] for h in data["metricHeaders"]] == metrics)
        count = data["rowCount"]
        require(type(count) is int and 0 <= count <= 30 and (total is None or count == total))
        total = count
        report = data.get("metadata", {})
        require(not report.get("samplingMetadatas") and not report.get("dataLossFromOtherRow"))
        records = data.get("rows", [])
        require(isinstance(records, list) and offset + len(records) <= count and (records or count == 0))
        for row in records:
            dimensions, values = row["dimensionValues"], row["metricValues"]
            require(len(dimensions) == 1 and len(values) == len(metrics))
            day = text(dimensions[0]["value"])
            require(re.fullmatch(r"[0-9]{8}", day))
            yield [datetime.strptime(day, "%Y%m%d").date(), *(whole(v["value"]) for v in values)]
        offset += len(records)
        if offset == total:
            return


def rows(kind, env):
    if not ready(kind, env):
        raise Invalid("Configure the selected provider on the server.")
    end = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=30)
    if kind == "stripe":
        stream = stripe(env, start, end)
    elif kind == "shopify":
        stream = shopify(env, start, end)
    else:
        stream = meta(env) if kind == "meta" else ga4(env)
    return validated(stream, kind)


def validated(stream, kind):
    # The worker consumes the entire CSV before calling upload. A late failure must abort the whole snapshot.
    seen = set()
    try:
        yield next(stream)
        for row in stream:
            key = (row[0], row[1]) if kind == "meta" else row[0]
            require(key not in seen)
            seen.add(key)
            yield row
        require(seen)
    except Invalid:
        raise
    except (KeyError, TypeError, AttributeError, IndexError, ValueError, OverflowError) as error:
        raise Invalid(INCOMPLETE) from error
