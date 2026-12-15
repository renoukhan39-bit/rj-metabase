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

Active users (excluding the internal account), non-sample non-audit databases and non-archived dashboards outside sample collections count toward capacity. Dashboard creation, copy and restore use the same checks. The app serializes capacity changes and checks each resource's net increase before the outer transaction commits. Exceeding the plan returns 402 and rolls back. A billing outage blocks increases with 503. Reductions remain possible, including after a downgrade.

For the configured workspace, the service reads committed counts from the application database via `GET /api/rj-billing/usage` on the internal Metabase URL. Keep this path private at the gateway. It requires the matching service key even for administrators. Existing data counts immediately and an authorization never publishes an uncommitted change. If the app is unavailable or reports another workspace, usage reads and capacity checks return 503. The internal `observe` request only authorizes the proposed change and never calls back into the app during a write. Standalone records without an attached app continue to store observations in the billing volume.

The Metabot streaming route consumes a credit before starting inference. A provider failure after dispatch still counts. Credits reset at the UTC month boundary. POST /api/workspaces/{id}/check-quota with a JSON action for a read-only check or GET /api/workspaces/{id} to see usage. Send the service key as a Bearer credential only from a trusted backend. Feature flags returned by check-quota are for integrations. They do not disable standalone deployments of sibling products.

The single writer atomically replaces /app/data/billing-state.json. Back up this volume with the application DB. Never share it between replicas. Recreate the app container when enabling or disabling billing so it picks up the new environment. Keep the workspace ID and billing volume across restarts to retain subscription state and credits.

Grant the configured API key read access to subscriptions. Distinct events in the same second can arrive out of order. The service checks the current subscription with the provider before granting paid access in a tie. A failed lookup keeps Free limits and returns HTTP 503 for retry. Terminal cancellations revoke the checkout immediately.

Run `node --test services/rj-billing/server.test.js` and `python3 -B -m unittest discover -s services/rj-billing -v` for local checks. The RJ Billing Tests workflow runs `live.py` against a disposable H2 installation and a separate PostgreSQL app database. The PostgreSQL test enables billing over existing data, races two writes, takes the test billing service offline and checks committed rows directly. Checkout and signed webhooks use test fixtures. No payments are made.

## Combine with isolated workspaces

Once #6 and this PR are merged, run the following from the repository root. Use the inventory and image prepared in deploy/workspaces/README.md. Keep the generated Compose file in the root so relative build contexts resolve. Use the same project when switching a customer from setup to live.

```sh
python3 deploy/workspaces/compose.py /private/inventory.json | python3 services/rj-billing/workspaces.py > workspaces.generated.json
docker compose -f workspaces.generated.json config --quiet
docker compose -f workspaces.generated.json up -d --build
```

Each instance gets a separate billing volume, service, private key and server-selected workspace ID. For acme supply RJ_ACME_BILLING_KEY and RJ_ACME_BILLING_ENV. The latter points to a private environment file with RJ_WORKSPACE_OWNER and the provider variables for Acme. Use separate account credentials and webhook delivery configuration per workspace. Use the workspace hostname for /pricing and the webhook paths. Do not add another HTTPS gateway. Setup workspaces remain off the public gateway.

After merging the corresponding services you can repeat --enable for each of the following options on the workspaces.py command. These options apply to every live workspace. Replace ACME with each uppercased workspace slug, turning hyphens into underscores. Use absolute file paths and separate credentials per workspace.

| Option | Additional settings for Acme |
| --- | --- |
| --enable ask | RJ_ACME_AI_ENV points to a file with RJ_AI_CARDS, OPENAI_API_KEY and optional RJ_AI_MODEL. |
| --enable sync | RJ_ACME_SYNC_ENV points to the data sync env file, including any configured business app keys. |
| --enable brief | RJ_ACME_BRIEFINGS_ENV points to the briefing env file. RJ_ACME_BRIEFINGS_FILE points to the schedule JSON. |
| --enable portals | RJ_ACME_EMBEDDING_KEY is a 64-character hex key. RJ_ACME_PORTAL_CONFIG points to the portal JSON. Route DNS for portal.acme and the workspace domain to the shared gateway. |

Use the URLs /ask-ai and /data-sync on the workspace hostname. The portal has its own hostname, for example portal.acme.analytics.example.com. Keep workspace credentials out of the generated file and the repository. Rotate per-workspace secrets in the private deployment environment. The service scripts and quick-start overlays can still be run individually.
