import { createHash } from "node:crypto";

const isRecord = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);

function requireValue(condition, message) {
  if (!condition) throw new Error(message);
}

function origin(value, label) {
  let url;
  try {
    url = new URL(value);
  } catch {
    throw new Error(`${label} must be an absolute origin`);
  }
  const local = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
  const hostIsLiteral = /^[a-z0-9.-]+$/i.test(url.hostname) || /^\[[0-9a-f:]+\]$/i.test(url.hostname);
  requireValue(
    (url.protocol === "https:" || (local && url.protocol === "http:")) &&
      (value === url.origin || value === url.origin + "/") &&
      hostIsLiteral,
    `${label} must be an HTTPS origin (HTTP is supported on loopback)`,
  );
  return url.origin;
}

function label(value) {
  return typeof value === "string" && value.trim().length > 0;
}

function filterValue(value) {
  return label(value) || Number.isSafeInteger(value);
}

function dashboardValid(dashboard) {
  if (!isRecord(dashboard) || !Number.isSafeInteger(dashboard.id) ||
      dashboard.id < 1 || !label(dashboard.name) || !isRecord(dashboard.lockedParams)) {
    return false;
  }
  const entries = Object.entries(dashboard.lockedParams);
  return entries.length > 0 && entries.every(([slug, value]) =>
    label(slug) && (Array.isArray(value)
      ? value.length > 0 && value.every(filterValue)
      : filterValue(value)));
}

export function loadConfig(data, env) {
  const portalOrigin = origin(env.RJ_PORTAL_ORIGIN, "RJ_PORTAL_ORIGIN");
  const metabaseOrigin = origin(env.RJ_METABASE_ORIGIN, "RJ_METABASE_ORIGIN");
  requireValue(portalOrigin !== metabaseOrigin, "Use a separate origin for the portal");
  const embeddingKey = env.MB_EMBEDDING_SECRET_KEY;
  requireValue(typeof embeddingKey === "string" && /^[a-f0-9]{64}$/i.test(embeddingKey),
    "MB_EMBEDDING_SECRET_KEY must be a 64-character hex key");
  requireValue(Array.isArray(data?.portals) && data.portals.length > 0, "Configure at least one portal");
  const portals = new Map();
  const usedKeys = new Set([createHash("sha256").update(embeddingKey).digest("hex")]);
  for (const portal of data.portals) {
    requireValue(isRecord(portal) && typeof portal.id === "string" &&
      /^[a-z0-9][a-z0-9-]{0,63}$/.test(portal.id) && !portals.has(portal.id),
      "Each portal needs a unique lowercase ID");
    const { id, name, accent, issuerKeyHash, allowedOrigins, dashboards } = portal;
    requireValue(label(name) && typeof accent === "string" && /^#[a-fA-F0-9]{6}$/.test(accent),
      `Set a name and six-digit accent color for ${id}`);
    requireValue(typeof issuerKeyHash === "string" && /^[a-f0-9]{64}$/.test(issuerKeyHash) &&
      !usedKeys.has(issuerKeyHash), `Set a distinct SHA-256 issuer key digest for ${id}`);
    requireValue(Array.isArray(allowedOrigins) && allowedOrigins.length > 0, `Set allowedOrigins for ${id}`);
    requireValue(Array.isArray(dashboards) && dashboards.length > 0 && dashboards.every(dashboardValid) &&
      new Set(dashboards.map(d => d.id)).size === dashboards.length,
      `Each dashboard in ${id} needs a unique positive ID, a name, and nonempty locked filter values`);
    usedKeys.add(issuerKeyHash);
    portals.set(id, { id, name, accent, issuerKeyHash, dashboards,
      allowedOrigins: allowedOrigins.map(value => origin(value, `Origin for ${id}`)) });
  }
  return { portalOrigin, metabaseOrigin, embeddingKey, portals };
}
