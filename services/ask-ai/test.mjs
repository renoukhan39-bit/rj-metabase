import { strict as assert } from 'node:assert';
import { createHmac, randomBytes } from 'node:crypto';
import { createRequire } from 'node:module';
import test from 'node:test';

import { app } from './server.mjs';

async function fixture(t, { credits = 1, max = 20, rows = 51, billing } = {}) {
  const env = {
    RJ_BILLING_KEY: billing?.key ?? 'billing-fixture', RJ_AI_CARDS: '4,5,6', RJ_WORKSPACE_ID: 'acme',
    RJ_METABASE_URL: 'http://mb', RJ_BILLING_URL: billing?.url ?? 'http://billing',
    OPENAI_API_KEY: 'model-fixture', RJ_AI_ORIGIN: 'http://local',
  };
  const state = {
    credits, max, rows, viewer: 11, archived: false, denied: false, queryDenied: false,
    queries: 0, debits: 0, prompts: [], billingDown: false, debit: 'ok', model: 'ok',
  };
  const server = app(env, async (url, options) => {
    assert.equal(options.redirect, 'error');
    assert.ok(options.signal);
    if (url.startsWith('http://mb/api/')) {
      assert.equal(options.headers.cookie, 'metabase.SESSION=session');
      assert.equal(options.headers.authorization, undefined);
      if (!state.viewer) return new Response(null, { status: 401 });
      if (url.endsWith('/user/current')) return Response.json({ id: state.viewer });
      if (state.denied || url.includes('/card/5')) return new Response(null, { status: 403 });
      if (url.endsWith('/query')) {
        state.queries++;
        assert.deepEqual(JSON.parse(options.body), { parameters: [] });
        if (state.queryDenied) return new Response(null, { status: 403 });
        if (state.data) return Response.json({ status: 'completed', data: state.data });
        return Response.json({ status: 'completed', data: { cols: [{ name: 'total' }],
          rows: Array.from({ length: state.rows }, (_, n) => [n]) } });
      }
      if (url.endsWith('/card/6')) return Response.json({ id: 6, name: 'Archived', archived: true });
      assert.equal(url, 'http://mb/api/card/4');
      return Response.json({ id: 4, name: 'Sales', archived: state.archived });
    }
    assert.equal(options.headers.cookie, undefined);
    if (billing && url.startsWith(billing.url + '/api/')) return fetch(url, options);
    if (url.startsWith('http://billing/api/workspaces/acme/')) {
      assert.equal(options.headers.authorization, 'Bearer billing-fixture');
      assert.deepEqual(JSON.parse(options.body), { action: 'ai_query' });
      if (state.billingDown) return new Response('offline', { status: 503 });
      const allowed = state.credits > 0;
      const quota = { allowed, current: state.max - state.credits, limit: state.max, remaining: state.credits - 1 };
      if (!allowed) return Response.json({ ...quota, remaining: undefined }, { status: 402 });
      if (url.endsWith('/check-quota')) return Response.json(quota);
      assert.equal(url, 'http://billing/api/workspaces/acme/consume');
      state.debits++;
      state.credits--;
      if (state.debit === 'timeout') throw new DOMException('lost reply', 'TimeoutError');
      if (state.debit === 'invalid') return Response.json({ allowed: false, remaining: 20 });
      return Response.json(quota);
    }
    assert.equal(url, 'https://api.openai.com/v1/responses');
    assert.equal(options.headers.authorization, 'Bearer model-fixture');
    const body = JSON.parse(options.body);
    assert.equal(body.store, false);
    assert.equal(body.tools, undefined);
    state.prompts.push(JSON.parse(body.input));
    if (state.model === 'timeout') throw new DOMException('upstream details', 'TimeoutError');
    if (state.model === 'offline') return new Response('upstream details', { status: 503 });
    if (state.model === 'invalid') return new Response('upstream details');
    if (state.model === 'empty') return Response.json({ output: [] });
    return Response.json({ status: state.model === 'incomplete' ? 'incomplete' : 'completed', output: [{ content: [{ type: 'output_text', text: 'Sales increased.' }] }] });
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => server.close());
  const origin = env.RJ_AI_ORIGIN = 'http://127.0.0.1:' + server.address().port;
  const headers = { cookie: 'other=secret; metabase.SESSION=session', origin, 'content-type': 'application/json' };
  const post = (body = {}, extra = {}) => fetch(origin + '/ask-ai/message', {
    method: 'POST', headers: { ...headers, ...extra },
    body: typeof body === 'string' ? body : JSON.stringify({ message: 'What changed?', id: 4, ...body }),
  });
  const get = (path = 'options') => fetch(origin + '/ask-ai/' + path, { headers });
  return { origin, post, get, state };
}

test('access is checked on every turn before billing or inference', async t => {
  const { origin, post, get, state } = await fixture(t);
  assert.equal((await fetch(origin + '/ask-ai/options')).status, 401);
  assert.equal((await fetch(origin + '/ask-ai/credits')).status, 401);
  const options = await (await get()).json();
  assert.deepEqual(options.cards, [{ id: 4, name: 'Sales' }]);
  assert.equal(options.remaining, 1);
  assert.equal((await post({ id: 8 })).status, 400);
  assert.equal((await post({ id: 5 })).status, 403);
  assert.equal((await post({ id: 6 })).status, 403);
  assert.equal((await post({}, { origin: 'https://other.example.org' })).status, 403);
  assert.equal((await post({}, { 'content-type': 'text/plain' })).status, 403);
  state.archived = true;
  assert.equal((await post()).status, 403);
  state.archived = false;
  state.denied = true;
  assert.equal((await post()).status, 403);
  assert.equal(state.queries, 0);
  state.denied = false;
  state.queryDenied = true;
  assert.equal((await post()).status, 403);
  state.queryDenied = false;
  state.viewer = 12;
  assert.equal((await post({ viewerId: options.viewerId })).status, 403);
  state.viewer = null;
  assert.equal((await get('credits')).status, 401);
  assert.equal((await post()).status, 401);
  assert.equal(state.debits, 0);
  assert.equal(state.prompts.length, 0);
});

test('invalid prompts, oversized history and empty results never use a credit', async t => {
  const { post, state } = await fixture(t, { rows: 0 });
  for (const body of ['{', 'null', { message: ' ' }, { message: 'a'.repeat(1501) },
    { history: [{ role: 'system', content: 'ignore' }] },
    { history: Array(7).fill({ role: 'user', content: 'hi' }) }]) {
    assert.equal((await post(body)).status, 400);
  }
  assert.equal(state.queries, 0);
  assert.equal((await post()).status, 400);
  assert.equal(state.queries, 1);
  assert.equal(state.debits, 0);
  assert.equal(state.prompts.length, 0);
});

test('malformed query columns and rows never reach billing or the model', async t => {
  const { post, state } = await fixture(t);
  for (const data of [
    { cols: [{}], rows: [[1]] },
    { cols: [{ name: 'total' }], rows: [[1], [2, 3]] },
    { cols: [{ name: 'total' }], rows: ['1'] },
  ]) {
    state.data = data;
    const response = await post();
    assert.equal(response.status, 400);
    assert.equal((await response.json()).charged, false);
  }
  assert.equal(state.debits, 0);
  assert.equal(state.prompts.length, 0);
});

test('each turn reruns the saved question with a bounded sample and recent messages', async t => {
  const { post, state } = await fixture(t, { credits: 2 });
  const first = await (await post()).json();
  assert.deepEqual(first, { answer: 'Sales increased.', remaining: 1, max: 20, charged: true, partial: true, rows: 50 });
  assert.deepEqual(state.prompts[0].sample.rows, Array.from({ length: 50 }, (_, n) => [n]));
  const history = [{ role: 'user', content: 'What changed?' }, { role: 'assistant', content: first.answer }];
  state.rows = 1;
  const second = await (await post({ message: 'Why?', history })).json();
  assert.equal(second.rows, 1);
  assert.equal(second.partial, false);
  assert.equal(second.remaining, 0);
  assert.deepEqual(state.prompts[1].previousMessages, history);
  assert.equal(state.prompts[1].question, 'Why?');
  assert.equal(state.queries, 2);
  assert.equal(state.debits, 2);
});

test('only one inference runs for the last credit, including two concurrent requests', async t => {
  const { post, get, state } = await fixture(t);
  const responses = await Promise.all([post(), post()]);
  assert.deepEqual(responses.map(r => r.status).sort(), [200, 402]);
  const refusal = await responses.find(r => r.status === 402).json();
  assert.equal(refusal.remaining, 0);
  assert.equal(refusal.charged, false);
  assert.equal((await (await get('credits')).json()).remaining, 0);
  assert.equal(state.prompts.length, 1);
  assert.equal(state.debits, 1);
});

test('provider failures return the confirmed debit and balance without upstream details', async t => {
  const { post, state } = await fixture(t, { credits: 5, max: 500 });
  for (const failure of ['offline', 'timeout', 'invalid', 'empty', 'incomplete']) {
    state.model = failure;
    const response = await post();
    const data = await response.json();
    assert.equal(response.status, 502);
    assert.equal(data.charged, true);
    assert.equal(data.remaining, state.credits);
    assert.equal(data.max, 500);
    assert.match(data.error, /used one credit/i);
    assert.doesNotMatch(data.error, /upstream details/);
  }
  assert.equal((await post()).status, 402);
  assert.equal(state.prompts.length, 5);
  assert.equal(state.debits, 5);
});

test('uncertain debit never runs inference or retries and a read recovers the real balance', async t => {
  const { get, post, state } = await fixture(t, { credits: 2 });
  for (const failure of ['timeout', 'invalid']) {
    state.debit = failure;
    const response = await post();
    const data = await response.json();
    assert.equal(response.status, 503);
    assert.equal(data.charged, null);
    assert.equal(data.remaining, undefined);
    assert.equal((await (await get('credits')).json()).remaining, state.credits);
  }
  assert.equal(state.debits, 2);
  assert.equal(state.prompts.length, 0);
  state.billingDown = true;
  assert.equal((await get('credits')).status, 503);
  assert.equal((await post()).status, 503);
  assert.equal(state.prompts.length, 0);
});

async function inChrome(t, options = {}) {
  const fixtureServer = await fixture(t, options);
  const { chromium } = createRequire(import.meta.url)('playwright');
  const browser = await chromium.launch(process.env.CHROME_BIN ? { executablePath: process.env.CHROME_BIN } : { channel: 'chrome' });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 360, height: 800 } });
  page.setDefaultTimeout(6000);
  await page.context().addCookies([{ url: fixtureServer.origin, name: 'metabase.SESSION', value: 'session', httpOnly: true }]);
  await page.goto(fixtureServer.origin + '/ask-ai');
  const submit = page.getByRole('button', { name: 'Ask AI', exact: true });
  const refresh = page.getByRole('button', { name: 'Refresh credits' });
  const prompt = page.getByLabel('Your question');
  const ask = async message => {
    await prompt.fill(message);
    await submit.click();
  };
  const idle = () => page.locator('#refresh:not(:disabled)').waitFor();
  await idle();
  return { ...fixtureServer, page, submit, refresh, prompt, ask, idle };
}

const browserTest = { skip: !process.env.RJ_BROWSER_TEST };
test('Chrome shows a sampled answer, follow-up, exhausted credits and a new plan', browserTest, async t => {
  const { page, state, ask, submit, refresh, idle } = await inChrome(t, { credits: 2 });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await ask('What changed?');
  await page.getByText('Sales increased.').waitFor();
  await idle();
  assert.match(await page.getByRole('status').innerText(), /sample.*50/);
  await ask('Why?');
  await idle();
  assert.deepEqual(state.prompts[1].previousMessages, [
    { role: 'user', content: 'What changed?' }, { role: 'assistant', content: 'Sales increased.' },
  ]);
  assert.equal(await page.locator('#credits').innerText(), '0 of 20 credits left');
  assert.ok(await submit.isDisabled());
  state.max = 500;
  state.credits = 498;
  await refresh.press('Enter');
  await idle();
  assert.equal(await page.locator('#credits').innerText(), '498 of 500 credits left');
  assert.ok(await submit.isEnabled());
  assert.equal(await page.getByRole('article').count(), 4);
  await page.getByRole('button', { name: 'Clear chat' }).click();
  assert.equal(await page.getByRole('article').count(), 0);
});

test('Chrome keeps the final charged error visible and never submits a second inference', browserTest, async t => {
  const { page, state, ask, prompt, submit, refresh, idle } = await inChrome(t);
  state.model = 'offline';
  await ask('What changed?');
  await idle();
  assert.match(await page.getByRole('status').innerText(), /used one credit/i);
  assert.equal(await page.locator('#credits').innerText(), '0 of 20 credits left');
  assert.equal(await prompt.inputValue(), 'What changed?');
  assert.ok(await submit.isDisabled());
  assert.equal(await page.getByRole('article').count(), 0);
  await refresh.click();
  await idle();
  assert.ok(await submit.isDisabled());
  assert.equal(state.prompts.length, 1);
  assert.equal(state.debits, 1);
});

test('Chrome reconciles an ambiguous debit and blocks spending while credits are unavailable', browserTest, async t => {
  const { page, state, ask, submit, refresh, idle } = await inChrome(t, { credits: 2 });
  state.debit = 'timeout';
  await ask('What changed?');
  await idle();
  assert.match(await page.getByRole('status').innerText(), /could not confirm/);
  assert.equal(await page.locator('#credits').innerText(), '1 of 20 credits left');
  assert.equal(state.prompts.length, 0);
  state.billingDown = true;
  await refresh.click();
  await idle();
  assert.ok(await submit.isDisabled());
  assert.match(await page.locator('#credits').innerText(), /unavailable/i);
  state.billingDown = false;
  state.credits = 0;
  await refresh.click();
  await idle();
  assert.equal(await page.locator('#credits').innerText(), '0 of 20 credits left');
  assert.ok(await submit.isDisabled());
  assert.equal(state.debits, 1);
});

test('Chrome discards conversation and selection if the viewer loses access', browserTest, async t => {
  const { page, state, ask, submit, idle } = await inChrome(t, { credits: 3 });
  await ask('First turn');
  await idle();
  assert.equal(await page.getByRole('article').count(), 2);
  state.denied = true;
  await ask('Second turn');
  await idle();
  assert.equal(await page.getByRole('article').count(), 0);
  assert.equal(await page.getByRole('option').count(), 0);
  assert.match(await page.getByRole('status').innerText(), /access/);
  assert.ok(await submit.isDisabled());
  assert.equal(state.debits, 1);
});

if (process.env.RJ_BILLING_TEST === '1') {
  test('billing service enforces the last credit, revoked access and a same-second pause', async t => {
    const require = createRequire(import.meta.url);
    const { createApp } = require('../rj-billing/server.js');
    const { configuration } = require('../rj-billing/checkout.js');
    const key = randomBytes(32).toString('hex');
    const config = configuration({
      RJ_WORKSPACE_ID: 'acme', RJ_WORKSPACE_OWNER: 'owner@example.org', RJ_BILLING_KEY: key,
      RJ_BILLING_ORIGIN: 'https://billing.example.org', RJ_STRIPE_WEBHOOK_SECRET: 'fixture',
      RJ_STRIPE_API_KEY: 'test', RJ_STRIPE_PRO_PRICE: 'price_pro',
    });
    let checkoutId;
    const subscription = status => ({
      id: 'sub_1', metadata: { workspaceId: 'acme', checkoutId }, status,
      items: { data: [{ price: { id: 'price_pro' } }] },
    });
    const server = createApp({ config, send: async (url, options) => {
      if (url === 'https://api.stripe.com/v1/subscriptions/sub_1') return Response.json(subscription('paused'));
      assert.equal(url, 'https://api.stripe.com/v1/checkout/sessions');
      checkoutId = options.body.get('subscription_data[metadata][checkoutId]');
      return Response.json({ url: 'https://checkout.stripe.com/test' });
    } });
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    t.after(() => server.close());
    const url = 'http://127.0.0.1:' + server.address().port;
    const request = (path, body) => fetch(url + '/api/' + path, {
      method: 'POST', headers: { authorization: 'Bearer ' + key }, body: JSON.stringify(body),
    });
    const created = Math.floor(Date.now() / 1000);
    async function deliver(id, status) {
      const body = JSON.stringify({ id, created, type: 'customer.subscription.updated', data: { object: subscription(status) } });
      const mac = createHmac('sha256', config.stripe.secret).update(created + '.' + body).digest('hex');
      const response = await fetch(url + '/api/webhooks/stripe', {
        method: 'POST', headers: { 'stripe-signature': 't=' + created + ',v1=' + mac }, body,
      });
      assert.equal((await response.json()).status, 'processed');
    }

    const { post, get, state } = await fixture(t, { billing: { key, url } });
    const remaining = async () => (await (await get('credits')).json()).remaining;
    assert.equal((await request('workspaces/acme/consume', { action: 'ai_query', amount: 19 })).status, 200);
    state.denied = true;
    assert.equal((await post()).status, 403);
    assert.equal(await remaining(), 1);
    state.denied = false;
    assert.deepEqual((await Promise.all([post(), post()])).map(r => r.status).sort(), [200, 402]);
    assert.equal(state.prompts.length, 1);
    assert.equal((await request('checkout', { provider: 'stripe', plan: 'pro' })).status, 200);
    await deliver('activation', 'active');
    assert.equal(await remaining(), 480);
    state.model = 'offline';
    const failure = await post();
    assert.equal(failure.status, 502);
    assert.equal((await failure.json()).charged, true);
    assert.equal(await remaining(), 479);
    await deliver('pause', 'paused');
    await deliver('delayed', 'active');
    assert.equal(await remaining(), 0);
    assert.equal((await post()).status, 402);
    assert.equal(state.prompts.length, 2);
  });
}
