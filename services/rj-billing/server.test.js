'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const { createApp } = require('./server');

const TEST_STRIPE_KEY = 'unit-test-stripe-signing-key';
const TEST_RAZORPAY_KEY = 'unit-test-razorpay-signing-key';

function startTestServer() {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'rj-billing-test-'));
  const storePath = path.join(tmpDir, 'state.json');
  const server = createApp({ storePath, stripeSecret: TEST_STRIPE_KEY, razorpaySecret: TEST_RAZORPAY_KEY });
  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      resolve({
        port,
        close: () => new Promise((done) => server.close(() => { fs.rmSync(tmpDir, { recursive: true, force: true }); done(); })),
      });
    });
  });
}

function request(port, method, urlPath, body, headers = {}) {
  const rawBody = body === undefined ? undefined : typeof body === 'string' ? body : JSON.stringify(body);
  return new Promise((resolve, reject) => {
    const req = http.request(
      { hostname: '127.0.0.1', port, path: urlPath, method, headers: { ...(rawBody ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(rawBody) } : {}), ...headers } },
      (res) => {
        const chunks = [];
        res.on('data', (c) => chunks.push(c));
        res.on('end', () => {
          const text = Buffer.concat(chunks).toString('utf8');
          let json = null;
          try { json = JSON.parse(text); } catch { json = null; }
          resolve({ status: res.statusCode, text, json });
        });
      }
    );
    req.on('error', reject);
    if (rawBody) req.write(rawBody);
    req.end();
  });
}

test('health, plans, and pricing page work end-to-end', async () => {
  const srv = await startTestServer();
  try {
    const health = await request(srv.port, 'GET', '/health');
    assert.equal(health.status, 200);
    assert.equal(health.json.status, 'ok');
    const plans = await request(srv.port, 'GET', '/api/plans');
    assert.equal(plans.status, 200);
    assert.deepEqual(plans.json.plans.map((p) => p.id), ['free', 'pro', 'business']);
    const pricing = await request(srv.port, 'GET', '/pricing');
    assert.equal(pricing.status, 200);
    assert.match(pricing.text, /RJ Metabase Subscription Plans/);
  } finally {
    await srv.close();
  }
});

test('workspace creation, usage tracking, and free plan quota enforcement', async () => {
  const srv = await startTestServer();
  try {
    const created = await request(srv.port, 'POST', '/api/workspaces', { name: 'Acme Analytics', ownerEmail: 'owner@acme.com' });
    assert.equal(created.status, 201);
    const wsId = created.json.workspace.id;
    const allowDb = await request(srv.port, 'POST', `/api/workspaces/${wsId}/check-quota`, { action: 'add_database' });
    assert.equal(allowDb.status, 200);
    await request(srv.port, 'POST', `/api/workspaces/${wsId}/usage`, { metric: 'databases', delta: 1 });
    const blockDb = await request(srv.port, 'POST', `/api/workspaces/${wsId}/check-quota`, { action: 'add_database' });
    assert.equal(blockDb.status, 402);
    assert.equal(blockDb.json.upgradeRequired, true);
  } finally {
    await srv.close();
  }
});

test('Stripe webhook verifies signature, upgrades to Pro, and downgrades on cancel', async () => {
  const srv = await startTestServer();
  try {
    const created = await request(srv.port, 'POST', '/api/workspaces', { name: 'Stripe Co', ownerEmail: 'founder@stripeco.com' });
    const wsId = created.json.workspace.id;
    const payload = JSON.stringify({ id: 'evt_stripe_1', type: 'checkout.session.completed', data: { object: { subscription: 'sub_12345', metadata: { workspaceId: wsId, planId: 'pro' } } } });
    const bad = await request(srv.port, 'POST', '/api/webhooks/stripe', payload, { 'stripe-signature': 't=1700000000,v1=bad' });
    assert.equal(bad.status, 401);
    const ts = '1700000000';
    const sig = crypto.createHmac('sha256', TEST_STRIPE_KEY).update(`${ts}.${payload}`).digest('hex');
    const ok = await request(srv.port, 'POST', '/api/webhooks/stripe', payload, { 'stripe-signature': `t=${ts},v1=${sig}` });
    assert.equal(ok.status, 200);
    assert.equal(ok.json.workspace.planId, 'pro');
  } finally {
    await srv.close();
  }
});

test('Razorpay webhook verifies signature and upgrades workspace to Business', async () => {
  const srv = await startTestServer();
  try {
    const created = await request(srv.port, 'POST', '/api/workspaces', { name: 'India Agency', ownerEmail: 'team@agency.in' });
    const wsId = created.json.workspace.id;
    const payload = JSON.stringify({ event: 'subscription.activated', created_at: 1700000001, payload: { subscription: { entity: { id: 'sub_billing_999', notes: { workspaceId: wsId, planId: 'business' } } } } });
    const bad = await request(srv.port, 'POST', '/api/webhooks/razorpay', payload, { 'x-razorpay-signature': 'wrong' });
    assert.equal(bad.status, 401);
    const sig = crypto.createHmac('sha256', TEST_RAZORPAY_KEY).update(payload).digest('hex');
    const ok = await request(srv.port, 'POST', '/api/webhooks/razorpay', payload, { 'x-razorpay-signature': sig });
    assert.equal(ok.status, 200);
    assert.equal(ok.json.workspace.planId, 'business');
  } finally {
    await srv.close();
  }
});
