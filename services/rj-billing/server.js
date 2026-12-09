'use strict';

const http = require('node:http');
const path = require('node:path');
const { listPlans, getPlan, checkQuota } = require('./plans');
const { WorkspaceStore } = require('./store');
const { verifyStripeSignature, verifyRazorpaySignature, handleStripeEvent, handleRazorpayEvent } = require('./webhooks');

function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    req.on('data', (chunk) => {
      size += chunk.length;
      if (size > 1024 * 1024) {
        reject(new Error('Payload too large'));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')));
    req.on('error', reject);
  });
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
      return `<div class="card"><h2>${p.name}</h2><p class="price">$${p.priceUsdMonthly}/mo <span>(₹${p.priceInrMonthly}/mo)</span></p><ul><li>${users}</li><li>${dbs}</li><li>${dashes}</li><li>${ai}</li><li>White-label branding: ${p.features.whiteLabel ? 'Yes' : 'No'}</li><li>Embeddable portals: ${p.features.embedPortal ? 'Yes' : 'No'}</li></ul></div>`;
    })
    .join('\n');
  return `<!doctype html><html lang="en"><head><meta charset="utf-8" /><title>RJ Metabase Plans &amp; Pricing</title><style>body{font-family:system-ui,sans-serif;margin:2rem auto;max-width:960px;padding:0 1rem;color:#111827}h1{text-align:center}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:1.25rem;margin-top:2rem}.card{border:1px solid #d1d5db;border-radius:12px;padding:1.5rem;background:#fff}.price{font-size:1.5rem;font-weight:700;margin:.5rem 0 1rem}.price span{font-size:.9rem;font-weight:400;color:#6b7280}ul{padding-left:1.2rem;line-height:1.7}</style></head><body><h1>RJ Metabase Subscription Plans</h1><div class="grid">${cards}</div></body></html>`;
}

function createApp(options = {}) {
  const store = options.store || new WorkspaceStore(options.storePath || null);
  const stripeSecret = options.stripeSecret ?? process.env.RJ_STRIPE_WEBHOOK_SECRET ?? '';
  const razorpaySecret = options.razorpaySecret ?? process.env.RJ_RAZORPAY_WEBHOOK_SECRET ?? '';
  return http.createServer(async (req, res) => {
    try {
      const pathname = (req.url || '/').split('?')[0];
      const method = req.method || 'GET';
      if (method === 'GET' && pathname === '/health') return sendJson(res, 200, { status: 'ok', service: 'rj-billing' });
      if (method === 'GET' && pathname === '/pricing') {
        const html = renderPricingHtml();
        res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Content-Length': Buffer.byteLength(html) });
        return res.end(html);
      }
      if (method === 'GET' && pathname === '/api/plans') return sendJson(res, 200, { plans: listPlans() });
      if (method === 'GET' && pathname === '/api/workspaces') return sendJson(res, 200, { workspaces: store.listWorkspaces() });
      if (method === 'POST' && pathname === '/api/workspaces') {
        const raw = await readBody(req);
        const workspace = store.createWorkspace(raw ? JSON.parse(raw) : {});
        return sendJson(res, 201, { workspace, plan: getPlan(workspace.planId) });
      }
      const wsMatch = pathname.match(/^\/api\/workspaces\/([^/]+)$/);
      if (method === 'GET' && wsMatch) {
        const ws = store.getWorkspace(wsMatch[1]);
        return ws ? sendJson(res, 200, { workspace: ws, plan: getPlan(ws.planId) }) : sendJson(res, 404, { error: 'Workspace not found' });
      }
      const quotaMatch = pathname.match(/^\/api\/workspaces\/([^/]+)\/check-quota$/);
      if (method === 'POST' && quotaMatch) {
        const ws = store.getWorkspace(quotaMatch[1]);
        if (!ws) return sendJson(res, 404, { error: 'Workspace not found' });
        const raw = await readBody(req);
        const body = raw ? JSON.parse(raw) : {};
        const result = checkQuota(ws, body.action, body.amount ?? 1);
        return sendJson(res, result.allowed ? 200 : 402, result);
      }
      const usageMatch = pathname.match(/^\/api\/workspaces\/([^/]+)\/usage$/);
      if (method === 'POST' && usageMatch) {
        const raw = await readBody(req);
        const body = raw ? JSON.parse(raw) : {};
        return sendJson(res, 200, { workspace: store.recordUsage(usageMatch[1], body.metric, body.delta ?? 1) });
      }
      if (method === 'POST' && pathname === '/api/webhooks/stripe') {
        const raw = await readBody(req);
        if (!verifyStripeSignature(raw, req.headers['stripe-signature'], stripeSecret)) return sendJson(res, 401, { error: 'Invalid Stripe signature' });
        return sendJson(res, 200, handleStripeEvent(JSON.parse(raw), store));
      }
      if (method === 'POST' && pathname === '/api/webhooks/razorpay') {
        const raw = await readBody(req);
        if (!verifyRazorpaySignature(raw, req.headers['x-razorpay-signature'], razorpaySecret)) return sendJson(res, 401, { error: 'Invalid Razorpay signature' });
        return sendJson(res, 200, handleRazorpayEvent(JSON.parse(raw), store));
      }
      return sendJson(res, 404, { error: 'Not found' });
    } catch (err) {
      const status = err.message && err.message.includes('not found') ? 404 : 400;
      return sendJson(res, status, { error: err.message || 'Bad request' });
    }
  });
}

if (require.main === module) {
  const port = Number(process.env.RJ_BILLING_PORT || 8090);
  const storePath = process.env.RJ_BILLING_DATA_FILE || path.join('/app/data', 'billing-state.json');
  createApp({ storePath }).listen(port, '0.0.0.0', () => console.log(`rj-billing listening on port ${port}`));
}

module.exports = { createApp, renderPricingHtml };
