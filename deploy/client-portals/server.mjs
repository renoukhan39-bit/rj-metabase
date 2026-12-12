import { createHash, createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { pathToFileURL } from "node:url";
import { loadConfig } from "./config.mjs";

const ttlSeconds = 15 * 60;
const assets = new Map([
  ["/portal.js", ["text/javascript", readFileSync(new URL("./public/portal.js", import.meta.url))]],
  ["/portal.css", ["text/css", readFileSync(new URL("./public/portal.css", import.meta.url))]],
]);
const page = readFileSync(new URL("./public/portal.html", import.meta.url));
const jwtHeader = Buffer.from('{"alg":"HS256","typ":"JWT"}').toString("base64url");

function sign(key, message) {
  return createHmac("sha256", key).update(message).digest("base64url");
}

function ticketMAC(key, portal, expires) {
  return sign(key, JSON.stringify([portal.id, portal.issuerKeyHash, expires]));
}

function ticketExpiry(token, key, portal, now) {
  const match = /^([1-9][0-9]{0,11})\.([A-Za-z0-9_-]{43})$/.exec(token);
  if (!match) return null;
  const expires = Number(match[1]);
  const expected = ticketMAC(key, portal, expires);
  return expires > now && expires <= now + ttlSeconds &&
    timingSafeEqual(Buffer.from(match[2]), Buffer.from(expected)) ? expires : null;
}

function dashboardURL(config, dashboard, expires) {
  const claims = { rj_portal: true, resource: { dashboard: dashboard.id }, params: dashboard.lockedParams, exp: expires };
  const payload = Buffer.from(JSON.stringify(claims)).toString("base64url");
  const data = jwtHeader + "." + payload;
  return `${config.metabaseOrigin}/embed/dashboard/${data}.${sign(config.embeddingKey, data)}`;
}

export function portalServer(config, clock = () => Math.floor(Date.now() / 1000)) {
  const sessionKey = createHmac("sha256", config.embeddingKey).update("rj-client-portals/session/v1").digest();
  return createServer({ requestTimeout: 15000, headersTimeout: 10000 }, (req, res) => {
    res.setHeader("Cache-Control", "no-store");
    res.setHeader("Referrer-Policy", "no-referrer");
    res.setHeader("X-Content-Type-Options", "nosniff");
    function send(code, type, body) {
      res.writeHead(code, { "Content-Type": type + "; charset=utf-8" });
      res.end(body);
    }
    const asset = assets.get(req.url);
    if (asset && req.method === "GET") return send(200, ...asset);
    const match = /^\/(p|api)\/([a-z0-9-]+)(?:\/(sessions|dashboards))?$/.exec(req.url);
    const portal = match && config.portals.get(match[2]);
    if (!portal) return send(404, "text/plain", "Portal not found.");
    const [, route, , action] = match;
    if (route === "p" && !action && req.method === "GET") {
      res.setHeader("Content-Security-Policy", [
        "default-src 'none'", "script-src 'self'", "style-src 'self'", "connect-src 'self'",
        `frame-src ${config.metabaseOrigin}`, `frame-ancestors ${portal.allowedOrigins.join(" ")}`,
        "base-uri 'none'", "form-action 'none'",
      ].join("; "));
      return send(200, "text/html", page);
    }
    if (route !== "api" || !action) return send(404, "text/plain", "Not found.");
    const method = action === "sessions" ? "POST" : "GET";
    if (req.method !== method) {
      res.setHeader("Allow", method);
      return send(405, "text/plain", "Method not allowed.");
    }
    const token = /^Bearer ([A-Za-z0-9_.-]+)$/.exec(req.headers.authorization ?? "")?.[1];
    if (!token) return send(401, "text/plain", "Invalid credentials.");
    const now = clock();
    if (action === "sessions") {
      const digest = createHash("sha256").update(token).digest();
      if (!timingSafeEqual(digest, Buffer.from(portal.issuerKeyHash, "hex"))) {
        return send(401, "text/plain", "Invalid credentials.");
      }
      const expires = now + ttlSeconds;
      const ticket = `${expires}.${ticketMAC(sessionKey, portal, expires)}`;
      return send(201, "application/json", JSON.stringify({
        url: `${config.portalOrigin}/p/${portal.id}#${ticket}`, expires,
      }));
    }
    const expires = ticketExpiry(token, sessionKey, portal, now);
    if (!expires) return send(401, "text/plain", "Portal session expired or invalid.");
    return send(200, "application/json", JSON.stringify({
      name: portal.name, accent: portal.accent, expires,
      dashboards: portal.dashboards.map(d => ({ name: d.name, url: dashboardURL(config, d, expires) })),
    }));
  });
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  if (process.argv[2] === "keygen") {
    const issuerKey = randomBytes(32).toString("hex");
    console.log(JSON.stringify({ issuerKey, issuerKeyHash: createHash("sha256").update(issuerKey).digest("hex") }, null, 2));
  } else {
    try {
      const config = loadConfig(JSON.parse(readFileSync(process.env.RJ_PORTAL_CONFIG ?? "portals.json", "utf8")), process.env);
      const port = Number(process.env.PORT ?? 8090);
      if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("Invalid PORT");
      const server = portalServer(config);
      server.listen(port, process.env.HOST ?? "127.0.0.1", () => console.log(`Client portals listening on port ${port}`));
      process.on("SIGTERM", () => server.close());
    } catch (error) {
      console.error(error instanceof SyntaxError ? "Invalid portal configuration JSON" : error.message);
      process.exitCode = 1;
    }
  }
}
