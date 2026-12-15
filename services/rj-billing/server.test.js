'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createApp } = require('./server');
const { WorkspaceStore } = require('./store');
const { configuration } = require('./checkout');

const config = configuration({
  RJ_WORKSPACE_ID: 'acme', RJ_WORKSPACE_OWNER: 'owner@example.org', RJ_BILLING_KEY: crypto.randomBytes(32).toString('hex'),
  RJ_STRIPE_WEBHOOK_SECRET: 'stripe-test', RJ_STRIPE_API_KEY: 'test', RJ_STRIPE_PRO_PRICE: 'price_pro',
  RJ_RAZORPAY_WEBHOOK_SECRET: 'razor-test', RJ_RAZORPAY_KEY_ID: 'test', RJ_RAZORPAY_KEY_SECRET: 'key',
  RJ_RAZORPAY_BUSINESS_PLAN: 'plan_b', RJ_BILLING_ORIGIN: 'https://billing.example.org', RJ_METABASE_INTERNAL_URL: 'http://app:8080',
});
const key = { Authorization: 'Bearer ' + config.serviceKey };
const url = '/api/workspaces/acme';
const now = Math.floor(Date.now() / 1000);
const sign = (secret, value) => crypto.createHmac('sha256', secret).update(value).digest('hex');

async function server(t, { live = true, usage, lookup, restart } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'billing-'));
  const file = restart || path.join(dir, 'state.json');
  const store = new WorkspaceStore(file);
  const calls = [];
  const send = async (url, options) => {
    if (url === 'http://app:8080/api/rj-billing/usage') {
      assert.deepEqual(options.headers, key);
      assert.equal(options.redirect, 'error');
      assert.ok(options.signal);
      return usage();
    }
    if (url === 'http://app:8080/api/user/current')
      return Response.json({ is_superuser: options.headers.cookie === 'admin=yes' });
    if (options.method === 'GET') return lookup(url, options);
    calls.push({ url, ...options });
    return Response.json({ url: 'https://checkout.stripe.com/x', short_url: 'https://rzp.io/y' });
  };
  const srv = createApp({ store, config: live ? config : { ...config, metabase: undefined }, send });
  await new Promise(resolve => srv.listen(0, '127.0.0.1', resolve));
  t.after(() => { srv.close(); fs.rmSync(dir, { recursive: true, force: true }); });
  async function call(endpoint, body, headers = key) {
    const r = await fetch('http://127.0.0.1:' + srv.address().port + endpoint,
      { headers, method: body === undefined ? 'GET' : 'POST', body: JSON.stringify(body) });
    return { status: r.status, data: r.headers.get('content-type').includes('json') ? await r.json() : await r.text() };
  }
  return { store, file, call, calls };
}

test('public plans, protected management, no self-upgrade or usage reset', async t => {
  const { call } = await server(t);
  assert.equal((await call('/health')).status, 200);
  assert.equal((await call('/api/plans')).data.plans.length, 3);
  assert.match((await call('/pricing')).data, /Subscribe via Stripe/);
  assert.equal((await call(url, undefined, {})).status, 401);
  assert.equal((await call('/api/workspaces', { name: 'b', ownerEmail: 'b@c', planId: 'pro' })).status, 400);
  assert.equal((await call(url + '/usage', { delta: -1 })).status, 404);
  assert.equal((await call(url + '/consume', { action: 'ai_query', amount: -1 })).status, 400);
  assert.equal((await call(url + '/check-quota', { action: 'constructor' })).status, 400);
  assert.equal((await call('/api/workspaces/__proto__')).status, 404);
});

test('an observed batch over the limit is rejected, deletion restores capacity', async t => {
  const { call } = await server(t, { live: false });
  for (const [metric, max] of [['databases', 1], ['users', 3], ['dashboards', 5]]) {
    const observe = (before, after) => call(url + '/observe', { metric, before, after });
    assert.equal((await observe(0, max)).status, 200);
    assert.equal((await observe(max, max + 2)).status, 402);
    assert.equal((await call(url)).data.workspace.usage[metric], max);
    assert.equal((await observe(max, max - 1)).status, 200);
    assert.equal((await observe(max - 1, max)).status, 200);
  }
});

test('existing data, committed writes and outer rollbacks always use the application counts', async t => {
  const usage = { users: 3, databases: 1, dashboards: 4, aiQueriesThisMonth: 999 };
  const { call, store } = await server(t, { usage: () => Response.json({ workspaceId: 'acme', usage }) });
  const quota = action => call(url + '/check-quota', { action });
  assert.equal((await quota('add_user')).status, 402);
  assert.equal((await quota('add_database')).status, 402);
  assert.equal((await quota('create_dashboard')).status, 200);
  assert.equal((await call(url + '/observe', { metric: 'dashboards', before: 4, after: 5 })).status, 200);
  assert.equal((await call(url + '/consume', { action: 'ai_query' })).status, 200);
  // A successful authorization followed by an outer rollback must leave four dashboards.
  assert.deepEqual((await call(url)).data.workspace.usage, { ...usage, aiQueriesThisMonth: 1 });
  assert.equal(store.getWorkspace('acme').usage.dashboards, 0);
  usage.dashboards = 5;
  assert.equal((await quota('create_dashboard')).status, 402);
  assert.equal((await call('/api/workspaces')).data.workspaces[0].usage.dashboards, 5);
  usage.dashboards = 3;
  assert.equal((await quota('create_dashboard')).data.current, 3);
});

test('unavailable, invalid and mismatched usage cannot grant capacity or affect other workspaces', async t => {
  let response;
  const { call } = await server(t, { usage: () => response() });
  await call('/api/workspaces', { id: 'other', name: 'Other', ownerEmail: 'admin@example.org' });
  const usage = { users: 1, databases: 1, dashboards: 1 };
  for (response of [() => Response.json({ workspaceId: 'other', usage }),
    () => Response.json({ workspaceId: 'acme', usage: { ...usage, users: -1 } }),
    () => new Response('not json'), () => new Response('', { status: 401 }),
    () => { throw new Error('timeout'); }]) {
    assert.equal((await call(url)).status, 503);
    assert.equal((await call(url + '/check-quota', { action: 'add_user' })).status, 503);
  }
  assert.equal((await call('/api/workspaces/other')).data.workspace.usage.users, 0);
  assert.equal((await call(url + '/check-quota', { action: 'ai_query' })).status, 200);
  assert.equal((await call(url + '/observe', { metric: 'users', before: 3, after: 4 })).status, 402);
});

test('a concurrent credit debit cannot be lost while reading live capacity', async t => {
  const started = Promise.withResolvers();
  const pending = Promise.withResolvers();
  const { call } = await server(t, { usage: () => { started.resolve(); return pending.promise; } });
  const read = call(url);
  await started.promise;
  assert.equal((await call(url + '/consume', { action: 'ai_query' })).status, 200);
  pending.resolve(Response.json({ workspaceId: 'acme', usage: { users: 2, dashboards: 1, databases: 0 } }));
  assert.equal((await read).data.workspace.usage.aiQueriesThisMonth, 1);
});

test('only one concurrent final prompt succeeds, credits survive restart and reset at UTC month change', async t => {
  const { call, store, file } = await server(t);
  const consume = amount => call(url + '/consume', { action: 'ai_query', amount });
  assert.equal((await consume(19)).status, 200);
  assert.deepEqual((await Promise.all([consume(1), consume(1)])).map(r => r.status).sort(), [200, 402]);
  assert.equal(new WorkspaceStore(file).getWorkspace('acme').usage.aiQueriesThisMonth, 20);
  store.commit({ ...store.getWorkspace('acme'), period: '2000-01' });
  assert.equal((await consume(1)).status, 200);
  assert.equal(store.getWorkspace('acme').usage.aiQueriesThisMonth, 1);
});

test('browser checkout requires exact origin and a Metabase administrator', async t => {
  const { call, calls } = await server(t);
  const checkout = headers => call('/api/checkout', { plan: 'pro', provider: 'stripe' },
    { 'x-rj-checkout': '1', origin: config.origin, ...headers });
  assert.equal((await checkout({ cookie: 'admin=no' })).status, 403);
  assert.equal((await checkout({ cookie: 'admin=yes', origin: 'https://other.example.org' })).status, 403);
  assert.equal((await checkout({ cookie: 'admin=yes' })).status, 200);
  assert.equal((await checkout({ cookie: 'admin=yes' })).status, 200);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].body.get('line_items[0][price]'), 'price_pro');
});

test('Stripe checks signature freshness, checkout binding, price, duplicates, order and cancellation', async t => {
  const { call, calls, store, file } = await server(t);
  const dashboards = (before, after) => call(url + '/observe', { metric: 'dashboards', before, after });
  assert.equal((await dashboards(5, 6)).status, 402);
  await call('/api/checkout', { provider: 'stripe', plan: 'pro' });
  const checkoutId = calls[0].body.get('subscription_data[metadata][checkoutId]');
  const sub = { id: 'sub_1', status: 'active', metadata: { workspaceId: 'acme', checkoutId }, items: { data: [{ price: { id: 'price_pro' } }] } };
  const event = { id: 'e1', created: now, type: 'customer.subscription.created', data: { object: sub } };
  function deliver(body, ts = now, secret = config.stripe.secret) {
    const mac = sign(secret, ts + '.' + JSON.stringify(body));
    return call('/api/webhooks/stripe', body, { 'stripe-signature': 't=' + ts + ',v1=' + mac + ',v1=invalid' });
  }
  assert.equal((await deliver(event, now, 'wrong')).status, 401);
  assert.equal((await deliver(event, now - 1000)).status, 401);
  for (const metadata of [{ workspaceId: 'other', checkoutId }, { workspaceId: 'acme', checkoutId: 'other' }]) {
    assert.equal((await deliver({ ...event, data: { object: { ...sub, metadata } } })).data.status, 'unrelated');
  }
  assert.equal((await deliver({ ...event, data: { object: { ...sub, items: {} } } })).status, 422);
  assert.equal((await dashboards(5, 6)).status, 402);
  assert.equal((await deliver(event)).data.status, 'processed');
  assert.equal((await deliver(event)).data.status, 'duplicate');
  assert.equal(new WorkspaceStore(file).getWorkspace('acme').planId, 'pro');
  assert.equal((await dashboards(5, 50)).status, 200);
  assert.equal((await dashboards(50, 51)).status, 402);
  assert.equal((await call(url + '/consume', { action: 'ai_query', amount: 500 })).status, 200);
  assert.equal((await call(url + '/consume', { action: 'ai_query' })).status, 402);
  assert.equal((await deliver({ ...event, id: 'e2', type: 'customer.subscription.deleted', created: now - 1 })).data.status, 'stale');
  await deliver({ ...event, id: 'e3', type: 'customer.subscription.deleted' });
  assert.equal((await deliver({ ...event, id: 'e4' })).data.status, 'unrelated');
  assert.equal(store.getWorkspace('acme').planId, 'free');
  assert.equal((await dashboards(40, 39)).status, 200);
  assert.equal((await dashboards(39, 40)).status, 402);
  assert.equal((await call(url + '/consume', { action: 'ai_query' })).status, 402);
});

test('Razorpay uses signed raw bytes, subscription notes and the event ID header', async t => {
  const { call, calls, store } = await server(t);
  const checkout = await call('/api/checkout', { provider: 'razorpay', plan: 'business' });
  assert.equal(checkout.data.url, 'https://rzp.io/y');
  const { notes, plan_id } = JSON.parse(calls[0].body);
  const entity = { notes, plan_id, id: 'sub_2', status: 'active' };
  function deliver(id, type, secret = config.razorpay.secret) {
    const event = { event: type, created_at: now, payload: { subscription: { entity } } };
    return call('/api/webhooks/razorpay', event, { 'x-razorpay-event-id': id, 'x-razorpay-signature': sign(secret, JSON.stringify(event)) });
  }
  assert.equal((await deliver('a', 'subscription.activated', 'wrong')).status, 401);
  assert.equal((await deliver('a', 'subscription.activated')).data.status, 'processed');
  assert.equal((await deliver('a', 'subscription.activated')).data.status, 'duplicate');
  assert.equal(store.getWorkspace('acme').planId, 'business');
  for (const metric of ['users', 'databases', 'dashboards'])
    assert.equal((await call(url + '/observe', { metric, before: 500, after: 600 })).status, 200);
  assert.equal((await call(url + '/consume', { action: 'ai_query', amount: 5000 })).status, 200);
  assert.equal((await call(url + '/consume', { action: 'ai_query' })).status, 402);
  assert.equal((await deliver('b', 'subscription.cancelled')).data.status, 'processed');
  assert.equal(store.getWorkspace('acme').planId, 'free');
  assert.equal((await deliver('c', 'subscription.activated')).data.status, 'unrelated');
});

async function tiedEvents(t, provider, lookup) {
  const stripe = provider === 'stripe';
  const app = await server(t, { lookup });
  const plan = stripe ? 'pro' : 'business';
  await app.call('/api/checkout', { provider, plan });
  const { checkout } = app.store.getWorkspace('acme');
  const meta = { workspaceId: 'acme', checkoutId: checkout.id };
  const sub = stripe
    ? { id: 'sub_1', metadata: meta, items: { data: [{ price: { id: 'price_pro' } }] } }
    : { id: 'sub_1', notes: meta, plan_id: 'plan_b' };
  function deliver(id, status, call = app.call, created = now) {
    const entity = { ...sub, status };
    if (stripe) {
      const event = { id, created, type: 'customer.subscription.updated', data: { object: entity } };
      const mac = sign(config.stripe.secret, now + '.' + JSON.stringify(event));
      return call('/api/webhooks/stripe', event, { 'stripe-signature': 't=' + now + ',v1=' + mac });
    }
    const event = { event: 'subscription.updated', created_at: created, payload: { subscription: { entity } } };
    return call('/api/webhooks/razorpay', event, {
      'x-razorpay-event-id': id, 'x-razorpay-signature': sign(config.razorpay.secret, JSON.stringify(event)),
    });
  }
  return { ...app, sub, deliver, plan };
}

const sixthDashboard = call => call(url + '/observe', { metric: 'dashboards', before: 5, after: 6 });

for (const provider of ['stripe', 'razorpay']) {
  for (const first of ['active', 'paused']) {
    test(provider + ' reconciles tied events starting with ' + first + ' across restart and replay', async t => {
      let current = 'paused';
      const requests = [];
      const lookup = (target, options) => {
        requests.push({ target, ...options });
        return Response.json({ ...sub, status: current });
      };
      const { sub, deliver, file, plan } = await tiedEvents(t, provider, lookup);
      assert.equal((await deliver('first', first)).data.status, 'processed');
      const { call, store } = await server(t, { restart: file, lookup });
      const second = first === 'paused' ? 'active' : 'paused';
      assert.equal((await deliver('second', second, call)).data.status, 'processed');
      assert.equal((await deliver('second', second, call)).data.status, 'duplicate');
      assert.equal(requests.length, 1);
      assert.equal(requests[0].target, 'https://api.' + provider + '.com/v1/subscriptions/sub_1');
      assert.equal(requests[0].headers.Authorization, provider === 'stripe' ? 'Bearer test'
        : 'Basic ' + Buffer.from('test:key').toString('base64'));
      assert.equal(requests[0].redirect, 'error');
      assert.equal(new WorkspaceStore(file).getWorkspace('acme').planId, 'free');
      assert.equal((await sixthDashboard(call)).status, 402);
      current = 'active';
      assert.equal((await deliver('resumed', 'active', call)).status, 200);
      assert.equal(store.getWorkspace('acme').planId, plan);
      assert.equal((await sixthDashboard(call)).status, 200);
    });
  }
}

test('unavailable or unrelated provider data leaves Free limits and a retryable event', async t => {
  let response;
  const { sub, call, deliver } = await tiedEvents(t, 'stripe', () => response());
  await deliver('start', 'active');
  const active = { ...sub, status: 'active' };
  for (response of [() => new Response('', { status: 503 }), () => new Response('invalid'),
    () => Response.json({ ...active, metadata: { ...sub.metadata, workspaceId: 'other' } }),
    () => Response.json({ ...active, id: 'wrong' }), () => Response.json({ ...active, items: {} })]) {
    assert.equal((await deliver('pause', 'paused')).status, 503);
    assert.equal((await sixthDashboard(call)).status, 402);
  }
  response = () => Response.json(active);
  assert.equal((await deliver('pause', 'paused')).data.status, 'processed');
  assert.equal((await sixthDashboard(call)).status, 200);
});

test('a lookup cannot overwrite a concurrent debit or a newer cancellation', async t => {
  let pending, started;
  const { sub, deliver, call, store } = await tiedEvents(t, 'stripe', () => {
    started.resolve();
    return pending.promise;
  });
  await deliver('start', 'paused');
  for (const cancel of [false, true]) {
    started = Promise.withResolvers();
    pending = Promise.withResolvers();
    const result = deliver('resume-' + cancel, 'active');
    await started.promise;
    assert.equal((await sixthDashboard(call)).status, 402);
    if (cancel) await deliver('cancel', 'canceled', call, now + 1);
    else assert.equal((await call(url + '/consume', { action: 'ai_query' })).status, 200);
    pending.resolve(Response.json({ ...sub, status: 'active' }));
    assert.equal((await result).data.status, cancel ? 'stale' : 'processed');
    assert.equal(store.getWorkspace('acme').usage.aiQueriesThisMonth, 1);
    assert.equal((await sixthDashboard(call)).status, cancel ? 402 : 200);
  }
});
