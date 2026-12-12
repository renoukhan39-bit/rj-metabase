# Client portals

A portal lets a client switch between signed Metabase dashboards inside your application. The portal service runs on its own origin alongside RJ Metabase. Configure each client's name, accent color, allowed embedding sites, dashboards, and locked filter values in one JSON file.

## Publish dashboards

1. In Metabase, enable guest embedding. On every dashboard you want to share, add a filter for the client identifier and connect it to **every card that contains client data**. A card without a mapping can still show everyone’s rows.
2. In the embedding settings for the dashboard, mark that filter **Locked** and publish the dashboard. Record its numeric dashboard ID and filter slug. Different dashboards can use different slugs.
3. Run `node deploy/client-portals/server.mjs keygen` once per client. Give the **issuerKey** to the client's application backend through your secret manager. Put only **issuerKeyHash** in the portal configuration.
4. Copy [portals.example.json](portals.example.json) to a location outside the checkout. Replace the example IDs, filter values, issuer key digest, and parent origin. Add one entry per client with a unique ID and issuer key. Each dashboard requires at least one locked filter. Values may be a string, integer, or a nonempty list of those values.

## Run with Compose

Set the following environment variables in the shell or an external Compose environment file. For an existing installation, use the same Metabase embedding secret that signs its published dashboards. For a new installation, generate one with `openssl rand -hex 32`.

| Variable | Example or purpose |
| --- | --- |
| `MB_EMBEDDING_SECRET_KEY` | The 64-character Metabase embedding secret, supplied to both services |
| `RJ_PORTAL_CONFIG` | Absolute path to the JSON configuration, readable by the container user |
| `RJ_PORTAL_ORIGIN` | `https://portals.example.com`, the origin viewers use for the portal |
| `RJ_METABASE_ORIGIN` | `https://analytics.example.com`, the origin viewers use for Metabase |
| `RJ_PORTAL_PORT` | Optional host port, defaults to `8090` |

From the repository root run:

```sh
docker compose -f docker-compose.local.yml -f docker-compose.portals.yml up -d --build
```

Route the portal's HTTPS origin to port 8090 and the Metabase origin to its published port. For local development use distinct loopback origins such as `http://localhost:8090` and `http://localhost:8080`. Add your host application's exact origin to the portal's `allowedOrigins`. If a reverse proxy also sets framing headers, allow the intended ancestor chain at both origins. Restart the portal service after editing its configuration.

To deploy the portal separately, run `npm run build` under `deploy/client-portals` with Node 22 or later. Extract the resulting tarball and run `node package/server.mjs` with the same variables. The native service binds to `127.0.0.1:8090` by default. Set `HOST` and `PORT` for another listener.

Deploy the accompanying RJ Metabase image together with this portal release. Portal tokens carry a signed `rj_portal` flag. The RJ embed endpoints require a locked parameter with the configured slug and an explicit mapping on **every** data card and additional series. Removing a mapping blocks subsequent requests even for outstanding links. Older Metabase images do not implement this check. Review the actual query and mapping target for each card before publishing. A mapped field must genuinely constrain the client rows.

## Embed from an authenticated application

After authenticating the viewer, select their portal and issuer key **on your backend**. Send an empty POST to the session endpoint. For example, this server-side JavaScript issues a link for the authenticated Acme client:

```js
const response = await fetch("https://portals.example.com/api/acme/sessions", {
  method: "POST",
  headers: { Authorization: "Bearer " + process.env.ACME_PORTAL_ISSUER_KEY },
});
if (!response.ok) throw new Error("Could not open the client portal");
const { url, expires } = await response.json();
```

Return the URL to that viewer with `Cache-Control: no-store`. Assign it to an iframe's `src` using your application's normal HTML escaping or DOM property binding. Give the iframe a descriptive title and enough height for the dashboard. The browser needs only this URL. It contains a bearer ticket in the fragment and works with third-party cookies disabled.

Portal links last 15 minutes. The `expires` field is a Unix timestamp in seconds. To keep a signed-in viewer's portal open for longer, request a new URL from your authenticated backend before expiry. Remove the iframe when the viewer signs out. Treat launch URLs as temporary credentials and keep them out of analytics and application logs.

To rotate access, generate a fresh issuer key, update its digest, and restart all portal replicas. This invalidates existing portal tickets. Dashboard tokens already issued to a browser remain subject to Metabase's expiry and clock-skew handling.

## Verify locally

Run `npm test` in this directory to exercise issuance, tenant isolation, and expiry. The pull request workflow also tests the production package against a fresh RJ Metabase instance.
