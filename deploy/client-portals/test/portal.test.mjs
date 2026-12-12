import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { test } from "node:test";
import { loadConfig } from "../config.mjs";
import { portalServer } from "../server.mjs";

const key = "a".repeat(64);
const digest = value => createHash("sha256").update(value).digest("hex");
const acme = { id: "acme", name: "Acme", accent: "#123456", issuerKeyHash: digest(key),
  allowedOrigins: ["https://customer.example"],
  dashboards: [
    { id: 12, name: "Sales", lockedParams: { customer_id: "acme" } },
    { id: 27, name: "Activity", lockedParams: { customer_id: [14, 21] } },
  ] };
const betaKey = "b".repeat(64);
const beta = { ...acme, id: "beta", name: "Beta", issuerKeyHash: digest(betaKey),
  dashboards: [{ id: 12, name: "Sales", lockedParams: { customer_id: "beta" } }] };
const env = { RJ_PORTAL_ORIGIN: "https://portals.example", RJ_METABASE_ORIGIN: "https://analytics.example",
  MB_EMBEDDING_SECRET_KEY: "c".repeat(64) };
const start = 1_800_000_000;

async function fixture(t, portals = [acme, beta]) {
  let now = start;
  const server = portalServer(loadConfig({ portals }, env), () => now);
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => new Promise(resolve => { server.close(resolve); server.closeAllConnections(); }));
  const base = `http://127.0.0.1:${server.address().port}`;
  const request = (path, token, method = "GET") => fetch(base + path, {
    method, headers: token ? { Authorization: "Bearer " + token } : {},
  });
  async function issue(id, credential) {
    const response = await request(`/api/${id}/sessions`, credential, "POST");
    assert.equal(response.status, 201);
    return response.json();
  }
  return { request, issue, advance: seconds => { now += seconds; } };
}

async function claims(url, secret) {
  const target = new URL(url);
  assert.equal(target.origin, env.RJ_METABASE_ORIGIN);
  const [, , resource, jwt] = target.pathname.split("/");
  assert.equal(resource, "dashboard");
  const [header, payload, signature] = jwt.split(".");
  const decode = part => JSON.parse(Buffer.from(part, "base64url"));
  assert.deepEqual(decode(header), { alg: "HS256", typ: "JWT" });
  const verifyKey = await crypto.subtle.importKey("raw", Buffer.from(secret),
    { name: "HMAC", hash: "SHA-256" }, false, ["verify"]);
  assert.equal(await crypto.subtle.verify("HMAC", verifyKey, Buffer.from(signature, "base64url"),
    Buffer.from(header + "." + payload)), true);
  return decode(payload);
}

test("issuer gets an embeddable portal, then the viewer sees exactly the assigned dashboards and filters", async t => {
  const { request, issue } = await fixture(t);
  for (const [portal, credential] of [[acme, key], [beta, betaKey]]) {
    const session = await issue(portal.id, credential);
    const launch = new URL(session.url);
    assert.equal(launch.origin, env.RJ_PORTAL_ORIGIN);
    assert.equal(launch.pathname, "/p/" + portal.id);
    assert.equal(launch.search, "");
    const shell = await request(launch.pathname);
    assert.equal(shell.status, 200);
    assert.match(shell.headers.get("content-security-policy"), /frame-ancestors https:\/\/customer\.example(?:;|$)/);
    assert.match(await shell.text(), /<iframe hidden/);
    const view = await request(`/api/${portal.id}/dashboards`, launch.hash.slice(1));
    assert.equal(view.status, 200);
    assert.equal(view.headers.get("cache-control"), "no-store");
    assert.equal(view.headers.get("referrer-policy"), "no-referrer");
    const manifest = await view.json();
    assert.equal(manifest.name, portal.name);
    assert.equal(manifest.accent, portal.accent);
    assert.equal(manifest.expires, start + 900);
    assert.equal(manifest.dashboards.length, portal.dashboards.length);
    for (const [i, dashboard] of manifest.dashboards.entries()) {
      assert.equal(dashboard.name, portal.dashboards[i].name);
      assert.deepEqual(await claims(dashboard.url, env.MB_EMBEDDING_SECRET_KEY), {
        rj_portal: true, resource: { dashboard: portal.dashboards[i].id }, params: portal.dashboards[i].lockedParams, exp: session.expires,
      });
    }
  }
});

test("credentials and sessions are scoped to one client, capability and expiration", async t => {
  const { request, issue, advance } = await fixture(t);
  const { url } = await issue("acme", key);
  const ticket = new URL(url).hash.slice(1);
  for (const [path, token, method] of [
    ["/api/acme/dashboards", null, "GET"], ["/api/beta/sessions", key, "POST"],
    ["/api/beta/dashboards", ticket, "GET"], ["/api/acme/sessions", ticket, "POST"],
    ["/api/acme/dashboards", key, "GET"], ["/api/acme/dashboards", ticket + "x", "GET"],
  ]) assert.equal((await request(path, token, method)).status, 401);
  advance(899);
  assert.equal((await request("/api/acme/dashboards", ticket)).status, 200);
  advance(1);
  assert.equal((await request("/api/acme/dashboards", ticket)).status, 401);
  const rotated = await fixture(t, [{ ...acme, issuerKeyHash: digest(betaKey) }]);
  assert.equal((await rotated.request("/api/acme/dashboards", ticket)).status, 401);
});

test("browser input cannot change signed destinations or locked values", async t => {
  const { request, issue } = await fixture(t);
  const { url } = await issue("acme", key);
  const token = new URL(url).hash.slice(1);
  assert.equal((await request("/api/acme/dashboards?customer_id=beta", token)).status, 404);
  assert.equal((await request("/api/acme/dashboards", token, "POST")).status, 405);
  assert.equal((await request("/api/unknown/sessions", key, "POST")).status, 404);
  assert.equal((await request("/api/acme/sessions", key, "GET")).status, 405);
  for (const path of ["/portal.js", "/portal.css"]) assert.equal((await request(path)).status, 200);
});

test("rejects empty restrictions, invalid credentials, origins and ambiguous assignments at startup", () => {
  for (const lockedParams of [{}, { tenant: null }, { tenant: [] }, { tenant: [""] }, { tenant: " " }]) {
    assert.throws(() => loadConfig({ portals: [{ ...acme, dashboards: [{ ...acme.dashboards[0], lockedParams }] }] }, env));
  }
  for (const override of [
    { id: "AC ME" }, { accent: "red" }, { issuerKeyHash: digest(env.MB_EMBEDDING_SECRET_KEY) },
    { allowedOrigins: [] }, { allowedOrigins: ["https://*.example.org"] },
    { allowedOrigins: ["https://site.test/path"] }, { allowedOrigins: ["https://site;invalid"] },
    { dashboards: [acme.dashboards[0], acme.dashboards[0]] },
  ]) assert.throws(() => loadConfig({ portals: [{ ...acme, ...override }] }, env));
  assert.throws(() => loadConfig({ portals: [acme, acme] }, env));
  assert.throws(() => loadConfig({ portals: [acme, { ...beta, issuerKeyHash: acme.issuerKeyHash }] }, env));
  for (const override of [{ MB_EMBEDDING_SECRET_KEY: "missing" }, { RJ_PORTAL_ORIGIN: env.RJ_METABASE_ORIGIN },
    { RJ_METABASE_ORIGIN: "http://analytics.example.com" }]) {
    assert.throws(() => loadConfig({ portals: [acme] }, { ...env, ...override }));
  }
});
