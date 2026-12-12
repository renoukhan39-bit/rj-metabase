# Business app connections

Deploy Data sync using the instructions in README.md. Enable Metabase uploads and restrict the destination collection. Add only the providers you need to the private file named by SYNC_ENV. Recreate the worker when credentials change. Each workspace supports one account per provider. Credentials stay on the server. Website users must be signed-in Metabase administrators.

| Provider | Variables | Snapshot and access |
| --- | --- | --- |
| Stripe | STRIPE_READ_KEY | Restricted Charges read key. Charge ID, status, currency, gross and refunded amounts in minor units. Use a live key only for live data. |
| Shopify | SHOPIFY_STORE, SHOPIFY_VERSION, SHOPIFY_READ_TOKEN | Store slug without the domain, supported quarterly Admin API version and access token with read_orders. Returns order ID, creation time, payment status and current value in shop currency. |
| Meta Ads | META_VERSION, META_ACCOUNT_ID, META_ADS_TOKEN | Supported Graph API version with v prefix, numeric account ID without act_ and token with ads_read for that account. Returns daily campaign impressions, clicks, spend and currency. |
| Google Analytics 4 | GA4_PROPERTY_ID, GA4_CLIENT_ID, GA4_CLIENT_SECRET, GA4_REFRESH_TOKEN | Numeric GA4 property ID and offline OAuth grant for analytics.readonly. Enable the Analytics Data API. Returns daily sessions, active users and screen/page views. |

Go to /data-sync and select Connect under the provider. This immediately creates a Metabase model from the last 30 days. Stripe and Shopify use complete UTC days. Meta uses the ad account's last_30d preset. GA4 uses the property time zone through yesterday. Subsequent refreshes replace this rolling snapshot in the same table. Refresh manually or choose hourly, daily or manual in Imported tables. Select manual before revoking credentials. Changing the configured account replaces its table with that account's data on the next refresh. Keep different customers on separate instances.

No payment methods, buyer names or contact fields are selected for import. Provider setup, consent and token renewal are operator responsibilities. If tokens expire or access changes, update the private environment file and recreate the worker. Failed pages and empty results leave previously imported rows in place. If an account is too large for the configured import limits, the worker refuses the snapshot. Use the provider console to check permissions or rate limits.

Run `python -B -m unittest discover -s services/data-sync` with the dependencies from requirements.txt. The tests exercise all four pagination paths with provider fixtures. Validate the data and permissions with a non-production account before enabling production refreshes.
