# Business app connections

Use the [Data sync deployment instructions](README.md) with the Metabase build that includes the atomic upload endpoint from PR #20. Configure PostgreSQL uploads and a restricted destination collection. Use one worker, private credentials file and SQLite volume per workspace. Only signed-in Metabase administrators can connect or refresh. Anyone with read access to the resulting collection can see its data.

## Configure one or more sources

Add only the providers you need to the private file referenced by SYNC_ENV. Keep it outside the checkout and restrict its permissions. Never paste provider secrets into the browser or commit them. Recreate the worker when credentials change.

| Provider | Secrets and identifiers | Access and setup |
| --- | --- | --- |
| [Stripe](https://docs.stripe.com/api/charges/list) | STRIPE_READ_KEY | Create a restricted server key with read access to Charges on the intended account. Start in test mode. |
| [Shopify](https://shopify.dev/docs/api/admin-graphql/latest/queries/orders) | SHOPIFY_STORE, SHOPIFY_VERSION, SHOPIFY_READ_TOKEN | Install the store app with read_orders. Use the store slug alone, a supported quarterly Admin GraphQL version such as 2026-10 and a server access token. Check the version before each retirement. |
| [Meta Ads](https://developers.facebook.com/docs/marketing-api/insights/) | META_VERSION, META_ACCOUNT_ID, META_ADS_TOKEN | Grant ads_read and access to the intended ad account. Use a supported Graph API version with the v prefix, a numeric account ID without act_ and a server token. |
| [Google Analytics 4](https://developers.google.com/analytics/devguides/reporting/data/v1/rest/v1beta/properties/runReport) | GA4_PROPERTY_ID, GA4_CLIENT_ID, GA4_CLIENT_SECRET, GA4_REFRESH_TOKEN | Enable the Analytics Data API. Give the Google identity read access to the property. Authorize an offline OAuth grant for https://www.googleapis.com/auth/analytics.readonly and use the numeric property ID. |

The operator manages consent, token renewal and provider access. Each provider has one configured account per workspace. Replacing the credentials with another account's credentials can replace the existing table with that account's data. Keep customer accounts separate. Pause refreshes before changing credentials or revoking access.

## Connect and refresh

After deploying both images, open /data-sync and choose **Connect** for a configured provider. One click reads the pages, validates the snapshot and creates one uploaded table and model. A successful import starts a daily schedule. The same button changes to **Refresh** and reuses the table and model. In Imported tables, choose hourly, daily or manual. Manual pauses the scheduler. After a scheduled failure the worker retries in 15 minutes.

| Model | Rolling window and fields |
| --- | --- |
| Stripe charges | Previous 30 complete UTC days. Charge ID, UTC creation time, status, currency, gross and refunded amounts in minor units. |
| Shopify orders | Previous 30 complete UTC days. Order ID, UTC creation time, payment status when available, shop currency and current total in major units. |
| Meta Ads campaigns | Ad account last_30d preset, one row per day and campaign. Date, campaign ID and name, account currency, impressions, clicks and spend. |
| GA4 daily traffic | Property-local 30daysAgo through yesterday. Date, sessions, active users and screen/page views. Days without a reported row are absent. |

No payment methods, buyer names or contact fields are imported. Compare amounts within each currency. The worker reads the site's number formatting before encoding decimal amounts. Counts and minor units stay numeric even if the original values are all zero or one. If an older import inferred a Boolean instead, preserve the existing model, pause its schedule and have the administrator correct the destination schema or provision a fresh import before retrying.

## Failures and verification

The worker collects the full CSV before writing. Provider errors, missing fields, duplicate records, invalid pagination, empty snapshots and the limits in README.md stop a refresh. A changed Shopify API version, a sampled GA4 report or an inconsistent GA4 total also stops it. A GA4 report can still reflect provider privacy thresholds. Check the source's reporting settings before using the counts. If the provider changes records during retrieval, the APIs do not guarantee a point-in-time view across pages.

Refreshes require POST /api/table/:id/replace-csv-atomic. An unsupported driver, missing endpoint or failed PostgreSQL write leaves the previous data in place. If the service loses a response after the database commits, query the model and retry the same import. Follow the recovery instructions in README.md before retrying an uncertain first creation.

Run the following from the repository root using Python 3.12 and Google Chrome.

```sh
python -m pip install -r services/data-sync/requirements.txt playwright==1.55.0 xlwt==1.3.0
python -B -m unittest discover -s services/data-sync -v
node --check services/data-sync/app.js
python -B services/data-sync/browser.py
```

The Business connectors workflow uses the combined branch with #20. It tests the actual browser, worker, Metabase sessions, model queries and PostgreSQL transactions. Only the four external providers and Google token exchange use synthetic responses. Shopify and Meta Ads use the same number formatting lookup as spreadsheets. A missing or invalid setting response stops the refresh before any write. Before rollout, use approved test accounts to compare IDs, dates, amounts and totals with the provider dashboards. Refresh after an edit, revoke access, verify unchanged data, renew access and confirm recovery.
