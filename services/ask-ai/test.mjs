import { app } from './server.mjs';
import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

async function fixture(t, balance = 1) {
  const env = { RJ_BILLING_KEY: 'private', RJ_AI_CARDS: '4,5', RJ_WORKSPACE_ID: 'acme',
    RJ_METABASE_URL: 'http://mb', RJ_BILLING_URL: 'http://billing', OPENAI_API_KEY: 'private', RJ_AI_ORIGIN: 'http://local' };
  const calls = [];
  const server = app(env, async (url, opts) => {
    calls.push({ url, opts });
    if (url.startsWith('http://mb/')) {
      assert.equal(opts.headers.cookie, 'metabase.SESSION=session');
      if (url.includes('/card/5')) return new Response('', { status: 403 });
      if (url.endsWith('/query')) return Response.json({ status: 'completed', data: { cols: [{ name: 'total' }],
        rows: Array.from({ length: 51 }, (_, n) => [n]) } });
      return Response.json({ name: 'Sales' });
    }
    if (url.startsWith('http://billing/')) {
      assert.equal(opts.headers.authorization, 'Bearer private');
      if (url.endsWith('/consume')) return balance > 0 ? Response.json({ remaining: --balance }) : new Response('', { status: 402 });
      return Response.json({ plan: { limits: { maxAiQueriesPerMonth: 20 } }, workspace: { usage: { aiQueriesThisMonth: 20 - balance } } });
    }
    assert.equal(url, 'https://api.openai.com/v1/responses');
    assert.equal(opts.headers.cookie, undefined);
    const body = JSON.parse(opts.body);
    assert.equal(body.store, false);
    assert.equal(JSON.parse(body.input).sample.rows.length, 50);
    return Response.json({ output: [{ content: [{ type: 'output_text', text: 'Sales increased.' }] }] });
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => server.close());
  const origin = env.RJ_AI_ORIGIN = 'http://127.0.0.1:' + server.address().port;
  const headers = { cookie: 'other=secret; metabase.SESSION=session', origin, 'content-type': 'application/json' };
  const post = (id, extra = {}) => fetch(origin + '/ask-ai/message', { method: 'POST', headers: { ...headers, ...extra },
    body: JSON.stringify({ message: 'What changed?', id }) });
  return { origin, post, headers, calls };
}

test('permissions and selected cards are checked before consuming credits', async t => {
  const { origin, post, headers, calls } = await fixture(t);
  assert.equal((await fetch(origin + '/ask-ai/options')).status, 401);
  const state = await (await fetch(origin + '/ask-ai/options', { headers })).json();
  assert.deepEqual(state.cards, [{ id: 4, name: 'Sales' }]);
  assert.equal((await post(8)).status, 400);
  assert.equal((await post(5)).status, 403);
  assert.equal((await post(4, { origin: 'https://other.example.org' })).status, 403);
  assert.equal(calls.some(c => c.url.endsWith('/consume')), false);
});
test('only one inference is sent for one remaining credit', async t => {
  const { post, calls } = await fixture(t);
  const r = await post(4);
  assert.deepEqual(await r.json(), { answer: 'Sales increased.', remaining: 0, partial: true, rows: 50 });
  assert.equal((await post(4)).status, 402);
  assert.equal(calls.filter(c => c.url.includes('openai.com')).length, 1);
});
test('answer and exhausted credit state render in Chrome', { skip: !process.env.RJ_BROWSER_TEST }, async t => {
  const { origin } = await fixture(t);
  const { chromium } = createRequire(import.meta.url)('playwright');
  const browser = await chromium.launch(process.env.CHROME_BIN ? { executablePath: process.env.CHROME_BIN } : { channel: 'chrome' });
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.context().addCookies([{ url: origin, name: 'metabase.SESSION', value: 'session', httpOnly: true }]);
  await page.goto(origin + '/ask-ai');
  await page.fill('textarea', 'What changed?');
  await page.click('button[type=submit]', { timeout: 5000 });
  await page.getByText('Sales increased.').waitFor({ timeout: 5000 });
  assert.equal(await page.isDisabled('button[type=submit]'), true);
});
