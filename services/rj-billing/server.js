'use strict';

const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const { listPlans, getPlan, ACTION_TO_CHECK } = require('./plans');
const { WorkspaceStore } = require('./store');
const { equal, verifyStripeSignature, verifyRazorpaySignature, handleEvent } = require('./webhooks');
const { configuration, checkout, isAdmin } = require('./checkout');
const script = fs.readFileSync(path.join(__dirname, 'pricing.js'));

async function readBody(req) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > 1024 * 1024) throw Object.assign(new Error('Payload too large'), { status: 413 });
    chunks.push(chunk);
  }
  return Buffer.concat(chunks);
}

function sendJson(res, statusCode, payload) {
  const body = JSON.stringify(payload);
  res.writeHead(statusCode, { 'Content-Type': 'application/json; charset=utf-8', 'Content-Length': Buffer.byteLength(body) });
  res.end(body);
}

function renderPricingHtml() {
  const cards = listPlans()
    .map((p) => {
      const users = p.limits.maxUsers === -1 ? 'Unlimited users' : `Up to ${p.limits.maxUsers} users`;
      const dbs = p.limits.maxDatabases === -1 ? 'Unlimited databases' : `Up to ${p.limits.maxDatabases} databases`;
      const dashes = p.limits.maxDashboards === -1 ? 'Unlimited dashboards' : `Up to ${p.limits.maxDashboards} dashboards`;
      const ai = `${p.limits.maxAiQueriesPerMonth} AI queries/month`;
      return `<div class="card"><h2>${p.name}</h2><p class="price">$${p.priceUsdMonthly}/mo <span>(₹${p.priceInrMonthly}/mo)</span></p><ul><li>${users}</li><li>${dbs}</li><li>${dashes}</li><li>${ai}</li></ul>${p.id === 'free' ? '' : ['stripe', 'razorpay'].map(provider => `<button data-plan="${p.id}" data-provider="${provider}">Subscribe via ${provider === 'stripe' ? 'Stripe' : 'Razorpay'}</button>`).join(' ')}</div>`;
    })
    .join('\n');
  return `<!doctype html><html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" /><title>RJ Metabase Plans &amp; Pricing</title><style>button{cursor:pointer;padding:.6rem;border:0;color:white;background:#245564;border-radius:.4rem;margin-top:.4rem}body{font-family:system-ui,sans-serif;margin:2rem auto;max-width:960px;padding:0 1rem;color:#111827}h1{text-align:center}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:1.25rem;margin-top:2rem}.card{border:1px solid #d1d5db;border-radius:12px;padding:1.5rem;background:#fff}.price{font-size:1.5rem;font-weight:700;margin:.5rem 0 1rem}.price span{font-size:.9rem;font-weight:400;color:#6b7280}ul{padding-left:1.2rem;line-height:1.7}</style></head><body><h1>RJ Metabase Subscription Plans</h1><div class="grid">${cards}</div><p role="status">Sign in as a workspace administrator to subscribe.</p><script src="/pricing.js"></script></body></html>`;
}

function createApp({ storePath, store = new WorkspaceStore(storePath), config = configuration(process.env), send = fetch } = {}) {
  const { workspace, owner, serviceKey } = config;
  if (workspace && !store.getWorkspace(workspace))
    store.createWorkspace({ id: workspace, name: workspace, ownerEmail: owner });

  const isLive = id => Boolean(config.metabase && id === workspace);

  async function readCapacity(id) {
    if (!isLive(id)) return;
    try {
      const response = await send(config.metabase + '/api/rj-billing/usage', {
        headers: { Authorization: 'Bearer ' + serviceKey }, redirect: 'error', signal: AbortSignal.timeout(5000),
      });
      if (response.ok) {
        const data = await response.json();
        const { users, databases, dashboards } = data.usage;
        if (data.workspaceId === id && [users, databases, dashboards].every(n => Number.isSafeInteger(n) && n >= 0))
          return { users, databases, dashboards };
      }
    } catch {
      // Never substitute stale capacity for a failed or malformed response.
    }
    throw Object.assign(new Error('Workspace usage unavailable'), { status: 503 });
  }

  async function readWorkspace(id) {
    const capacity = await readCapacity(id);
    // Another request can debit AI or update the subscription while the application responds.
    const ws = store.getWorkspace(id);
    return capacity ? { ...ws, usage: { ...ws.usage, ...capacity } } : ws;
  }

  return http.createServer(async (req, res) => {
    res.setHeader('Cache-Control', 'no-store');
    res.setHeader('Content-Security-Policy', "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'");
    res.setHeader('X-Content-Type-Options', 'nosniff');
    const json = (code, body) => sendJson(res, code, body);
    try {
      const pathname = req.url.split('?')[0];
      const post = req.method === 'POST';
      if (req.method === 'GET') {
        if (pathname === '/health') return json(200, { status: 'ok' });
        if (pathname === '/api/plans') return json(200, { plans: listPlans() });
        if (pathname === '/pricing' || pathname === '/pricing.js') {
          const js = pathname.endsWith('.js');
          res.setHeader('Content-Type', js ? 'text/javascript' : 'text/html; charset=utf-8');
          return res.end(js ? script : renderPricingHtml());
        }
      }
      const hook = /^\/api\/webhooks\/(stripe|razorpay)$/.exec(pathname);
      if (post && hook) {
        const raw = await readBody(req);
        const verified = hook[1] === 'stripe'
          ? verifyStripeSignature(raw, req.headers['stripe-signature'], config.stripe.secret)
          : verifyRazorpaySignature(raw, req.headers['x-razorpay-signature'], config.razorpay.secret);
        if (!verified) return json(401, { error: 'Invalid signature' });
        const status = await handleEvent(store, hook[1], JSON.parse(raw), req.headers['x-razorpay-event-id'], config, send);
        return json(200, { status });
      }
      const trusted = serviceKey?.length >= 32 && equal(req.headers.authorization || '', 'Bearer ' + serviceKey);
      if (post && pathname === '/api/checkout') {
        if (!trusted && !await isAdmin(req, config, send))
          return json(403, { error: 'Sign in to Metabase as a workspace administrator.' });
        return json(200, await checkout(store, config, workspace, JSON.parse(await readBody(req)), send));
      }
      if (!trusted) return json(401, { error: 'Service authentication required' });
      if (pathname === '/api/workspaces') {
        if (post) return json(201, { workspace: store.createWorkspace(JSON.parse(await readBody(req))) });
        if (req.method === 'GET') return json(200, { workspaces: await Promise.all(Object.keys(store.state.workspaces).map(readWorkspace)) });
      }
      const match = /^\/api\/workspaces\/([\w-]+)(?:\/(observe|consume|check-quota|checkout))?$/.exec(pathname);
      if (match) {
        const [, id, operation] = match;
        if (!store.getWorkspace(id)) return json(404, { error: 'Workspace not found' });
        if (!operation && req.method === 'GET') {
          const ws = await readWorkspace(id);
          return json(200, { workspace: ws, plan: getPlan(ws.planId) });
        }
        if (post && operation) {
          const body = JSON.parse(await readBody(req));
          if (operation === 'checkout') return json(200, await checkout(store, config, id, body, send));
          // Never call back into Metabase from observe. It holds the transaction's DB lock.
          const rule = ACTION_TO_CHECK[body.action];
          const capacity = operation === 'check-quota' && rule?.type === 'limit' && rule.metric !== 'aiQueriesThisMonth'
            ? await readCapacity(id) : undefined;
          const result = store.apply(id, operation, body, { live: isLive(id), capacity });
          return json(result.allowed ? 200 : 402, result);
        }
      }
      return json(404, { error: 'Not found' });
    } catch (err) {
      if (err.status) return json(err.status, { error: err.message });
      if (err instanceof SyntaxError || err instanceof TypeError) return json(400, { error: 'Invalid request' });
      return json(503, { error: 'Billing unavailable' });
    }
  });
}

if (require.main === module) {
  if (!(process.env.RJ_BILLING_KEY?.length >= 32)) throw new Error('Configure a strong RJ_BILLING_KEY');
  createApp({ storePath: process.env.RJ_BILLING_DATA_FILE || '/app/data/billing-state.json' })
    .listen(Number(process.env.RJ_BILLING_PORT || 8090), '0.0.0.0');
}
module.exports = { createApp, renderPricingHtml };
