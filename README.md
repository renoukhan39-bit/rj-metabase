# RJ Metabase

RJ Metabase is a standalone distribution of the Metabase analytics application.
It includes the upstream source tree and seven Clojure libraries pinned in
[the vendor manifest](vendor/MANIFEST.md).

[![Standalone Verify](https://github.com/renoukhan39-bit/rj-metabase/actions/workflows/ci-standalone-verify.yml/badge.svg?branch=main)](https://github.com/renoukhan39-bit/rj-metabase/actions/workflows/ci-standalone-verify.yml)
[![Lint](https://github.com/renoukhan39-bit/rj-metabase/actions/workflows/lint.yml/badge.svg?branch=main)](https://github.com/renoukhan39-bit/rj-metabase/actions/workflows/lint.yml)

## Run from local source

```sh
git clone https://github.com/renoukhan39-bit/rj-metabase.git
cd rj-metabase
docker compose -f docker-compose.local.yml up -d --build
```

Open http://localhost:8080. Compose uses an H2 development database stored in a
named volume. Set `RJ_METABASE_PORT` to change the published host port. To stop
the container and keep the development database, run
`docker compose -f docker-compose.local.yml down`.

On Windows, use Docker Desktop with the WSL 2 backend and enable integration
for your Linux distribution. Clone and run Compose in the distribution's Linux
filesystem, then open the same localhost address from Windows.

### Host multiple customer workspaces

Use the [workspace deployment guide](deploy/workspaces/README.md) to host several
businesses in one Compose project. Each business gets an HTTPS hostname, a
Metabase process, and a PostgreSQL application database for its users, connected
databases, dashboards, and settings.

### Check saved SQL before changing a database

The [BI schema gate](services/bi-as-code/README.md) checks versioned PostgreSQL
schemas and Metabase native questions in Git. Each PR identifies broken card
IDs and changed output columns without running those queries on live data.

### Publish metrics from Git

Use the [semantic metrics publisher](services/semantic-metrics/README.md) to preview
a YAML definition, approve it and publish a native metric. Saved charts and API
clients can then use the same metric across revisions.

### Join data across sources

[Set up a federated view](services/federation/README.md) to query PostgreSQL,
ClickHouse and Parquet data from a saved question. The optional service runs
DuckDB and Arrow Flight in the workspace.

### Native development

Use Temurin JDK 25.0.3+9, Clojure CLI 1.12.7.1681, Node.js 22.23.4, Bun 1.3.14,
Git LFS and GNU gettext. From the project root, run:

```sh
CYPRESS_INSTALL_BINARY=0 bun install --frozen-lockfile
clojure -X:deps prep
bin/i18n/build-translation-resources
bun run build
MB_JETTY_HOST=127.0.0.1 MB_JETTY_PORT=8080 MB_DB_TYPE=h2 clojure -M:run
```

```sh
curl -fsS http://localhost:8080/api/health
curl -fsS http://localhost:8080/
curl -fsS http://localhost:8080/api/session/properties
```

The build uses local source for the seven vendored libraries. Maven and npm
packages, translations and other build tooling are downloaded from their
configured registries or upstream release hosts.

### Client branding and custom domains

Open **Admin → Settings → Client branding** to change the product name, upload a
PNG logo, and choose the interface and chart colors. Removing the uploaded
logo restores the RJ mark.

For a public hostname, first finish initial admin setup at the loopback address
above. Point the hostname's DNS records at the server and allow inbound TCP
ports 80 and 443. With Docker Compose v2.23.1 or later, start the HTTPS gateway:

```sh
export RJ_PUBLIC_DOMAIN=analytics.example.com
docker compose -f docker-compose.local.yml -f docker-compose.domain.yml up -d
```

Open the new HTTPS address and set **Custom domain → Site URL** on the branding
page to that address. The application uses it to generate links and redirects.
For a later domain change, update DNS and `RJ_PUBLIC_DOMAIN`, recreate the gateway
with `docker compose -f docker-compose.local.yml -f docker-compose.domain.yml up -d --force-recreate gateway`,
verify HTTPS, then update the Site URL. Deployments with an existing reverse proxy
can configure the hostname there and use the same Site URL setting.

For the multi-workspace deployment, configure the hostname in the workspace inventory. Its gateway owns ports 80 and 443 and sets the canonical URL for each instance. Use one HTTPS gateway per host.

### Network behavior

Anonymous usage tracking and update checks default to off. Opt in using
`MB_ANON_TRACKING_ENABLED=true` or `MB_CHECK_FOR_UPDATES=true`. The update
endpoint remains `static.metabase.com` when enabled. Optional upstream features
can still contact Metabase services, including license checks, cloud and store
links, SSO examples, embedded assets and documentation.

## Smart Money Alerts

On a saved question with one date column and one numeric measure, open the alert menu and choose a percentage spike or drop. Enter the minimum change, then choose the schedule and recipients. For example, a monthly revenue alert set to a 10% drop sends when the latest completed month falls from 1,000 to 900 or lower.

Daily, weekly, monthly, quarterly, and yearly breakouts are supported. Each check compares the two most recently completed consecutive periods in the results timezone. Each period needs one value and the earlier value must be nonzero. For negative balances, the percentage uses the magnitude of the earlier balance.

Before downgrading, back up the application database and record each percentage alert, threshold, schedule and recipient. Older releases cannot represent these alerts. The downgrade stops at migration m9t3qp while any percentage alerts or thresholds remain. Remove them in the current release before retrying. Recreate them from your records after upgrading.

## Key Features

- [Set up in five minutes](https://www.metabase.com/docs/latest/getting-started/setting-up-metabase) (we're not kidding), or have us [host Metabase for you](https://www.metabase.com/cloud) so you don't even need to think about it.
- Let anyone on your team [ask questions](https://www.metabase.com/docs/latest/questions/introduction) without knowing SQL.
- Use the [SQL editor](https://www.metabase.com/docs/latest/questions/native-editor/writing-sql) for more complex queries.
- Ask AI: [Metabot](https://www.metabase.com/docs/latest/ai/metabot) gives you answers you can trust, helps you write queries, and more. Or build your own [AI agent](https://www.metabase.com/docs/latest/ai/agent-api) to query your data.
- Build handsome, interactive [dashboards](https://www.metabase.com/docs/latest/dashboards/introduction) with filters, auto-refresh, fullscreen, custom click behavior, and more.
- Use [documents](https://www.metabase.com/docs/latest/documents/introduction) for long-form data analysis, and invite people to comment.
- [Transform](https://www.metabase.com/docs/latest/data-modeling/transforms/transforms-overview) raw data into analytics-ready tables, track down broken dependencies, and define canonical metrics in Metabase's [Data Studio](https://www.metabase.com/docs/latest/data-modeling/data-studio).
- Set up [alerts on your data](https://www.metabase.com/docs/latest/questions/alerts), or schedule [dashboard subscriptions](https://www.metabase.com/docs/latest/dashboards/subscriptions) to email, Slack, or even a webhook.
- Curate content in a [Library](https://www.metabase.com/docs/latest/data-modeling/semantic-layer/library), and [version your work with Git](https://www.metabase.com/docs/latest/data-modeling/semantic-layer/remote-sync).
- [Embed Metabase in your app](https://www.metabase.com/docs/latest/embedding/introduction), with components for charts, dashboards, data browser, AI chat, and more. You can even put [an entire Metabase](https://www.metabase.com/docs/latest/embedding/full-app-embedding) in your app.
- Give each client a branded portal with assigned dashboards and locked filters. See the [client portal setup and integration guide](deploy/client-portals/README.md).
- Set granular [permissions](https://www.metabase.com/docs/latest/permissions/introduction) that work for both internal teams and embedded analytics, whether you co-locate your customer data, or give each customer their own database.
- Dark mode, content translations, and way more stuff than we can list here.

Take a [tour of Metabase](https://www.metabase.com/learn/metabase-basics/overview/tour-of-metabase).

## Dashboard packs

Open a connected table's X-ray and look for **Dashboard packs** in the sidebar.
Select a pack to preview charts on that table, then choose **Save this** to keep
the dashboard. **See it** opens the saved dashboard for editing or sharing.

Transaction tables can offer retail sales and order operations, user tables
can offer customer acquisition, and event tables can offer product engagement.
The available charts depend on the table's fields. For example, the sales pack
needs a revenue amount, and weekly active users needs an event date and a user
foreign key.

## Supported databases

- [Officially supported databases](./docs/databases/connecting.md#connecting-to-supported-databases)
- [Community drivers](./docs/developers-guide/community-drivers.md)

## Contributing

Before starting an issue, read the [mandatory implementation and testing guide](CONTRIBUTING.md)
or its [pinned copy](https://github.com/renoukhan39-bit/rj-metabase/issues/28).
Use the [PR checklist](.github/PULL_REQUEST_TEMPLATE.md) to record the tested
revision, commands and results. The [quality gate runbook](.github/scripts/rj_quality/README.md)
explains which checks run and how to add a regression. See the
[defect analysis](.github/scripts/rj_quality/REVIEW.md) for examples of how to
verify saved values, failed requests and recovery.

## Documentation

See the [upstream Metabase handbook](https://www.metabase.com/docs/latest/)
and [developer guide](./docs/developers-guide/start.md).

## Security Disclosure

See [SECURITY.md](./SECURITY.md) for details.

## License

This repository contains the source code for both the Open Source edition of Metabase, released under the AGPL, as well as the [commercial editions of Metabase](https://www.metabase.com/pricing), which are released under the Metabase Commercial Software License.

See [LICENSE.txt](./LICENSE.txt) for details.

Unless otherwise noted, all files © 2026 Metabase, Inc.

