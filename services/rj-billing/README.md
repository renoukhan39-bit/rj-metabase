# Workspace billing

Use one billing service and its own persistent volume per RJ Metabase instance. The unmodified local stack runs without metering. The billing overlay enables checks for the entire instance, including API requests. Set a stable workspace slug, the billing contact and a service key in the operator environment.

```sh
export RJ_WORKSPACE_ID=acme RJ_WORKSPACE_OWNER=operator@example.org
export RJ_BILLING_KEY="$(openssl rand -hex 32)"
docker compose -f docker-compose.local.yml -f docker-compose.billing.yml up -d --build
```

Store the generated key in the deployment secret store. Use a fresh volume or review existing workspace records before turning on billing. Set RJ_BILLING_ORIGIN to the browser-visible HTTPS origin without a trailing slash. On loopback sign in as an administrator at http://127.0.0.1:8080 and open http://127.0.0.1:8091/pricing. In production use a single hostname so the session cookie reaches checkout. Route /pricing, /pricing.js, /api/checkout and the two POST webhook endpoints to the billing service. Keep /api/workspaces private. Terminate TLS at the proxy and keep the internal network private.

## Providers

Use monthly prices matching the amounts in plans.js. Configure either or both providers. Use separate secrets for API calls and webhook signing.

* Stripe uses RJ_STRIPE_API_KEY, RJ_STRIPE_WEBHOOK_SECRET, RJ_STRIPE_PRO_PRICE and RJ_STRIPE_BUSINESS_PRICE. Subscribe /api/webhooks/stripe to customer.subscription.created, updated, deleted, paused and resumed events.
* Razorpay uses RJ_RAZORPAY_KEY_ID, RJ_RAZORPAY_KEY_SECRET, RJ_RAZORPAY_WEBHOOK_SECRET, RJ_RAZORPAY_PRO_PLAN and RJ_RAZORPAY_BUSINESS_PLAN. Configure /api/webhooks/razorpay for subscription.activated, charged, updated, resumed, pending, paused, halted, cancelled, completed and expired. Preserve the X-Razorpay-Event-Id header. Plans use 120 monthly cycles.

Checkout creates a provider-hosted payment link. The link expires in one hour. The service grants a paid plan only for a verified subscription with a known price and matching workspace and checkout reference. Manage existing subscriptions, cancellations and plan switches in the provider console. Inactive accounts revert to Free limits. The provider remains responsible for collection and tax settings.

## Enforcement and operations

Active users (excluding the internal account), non-sample non-audit databases and non-archived dashboards outside sample collections count toward capacity. A write checks actual counts inside its transaction. Going over the limit returns 402 and rolls back. Shrinking usage is allowed after downgrade. Metering fails closed on service errors. Dashboard creation, copy and restore use the same database checks. Only writes that change capacity update the service snapshot. Existing records and any outer transaction rollback are reconciled on the next count change. The live application database is authoritative.

The Metabot streaming route consumes a credit before starting inference. A provider failure after dispatch still counts. Credits reset at the UTC month boundary. POST /api/workspaces/{id}/check-quota with a JSON action for a read-only check or GET /api/workspaces/{id} to see usage. Send the service key as a Bearer credential only from a trusted backend. Feature flags returned by check-quota are for integrations. They do not disable standalone deployments of sibling products.

The single writer atomically replaces /app/data/billing-state.json. Back up this volume with the application DB. Never share it between replicas. Run `node --test services/rj-billing/server.test.js` for local checks. CI runs live.py against a disposable instance, with no real payments.
