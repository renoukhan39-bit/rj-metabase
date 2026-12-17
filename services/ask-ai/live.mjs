// Disposable, loopback-only deployment test. Only the external inference request is simulated.
import { strict as assert } from 'node:assert';
import { execFileSync } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { once } from 'node:events';
import test from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';

import { app } from './server.mjs';

const metabase = 'http://127.0.0.1:8080';
const billing = 'http://127.0.0.1:8091';
const deployed = 'http://127.0.0.1:8092';
const password = () => randomBytes(20).toString('hex') + 'A1!';

async function api(path, { session, body, method = body ? 'POST' : 'GET' } = {}) {
  const headers = { 'content-type': 'application/json' };
  if (session) headers['X-Metabase-Session'] = session;
  const response = await fetch(metabase + '/api/' + path, {
    headers, method, body: JSON.stringify(body), signal: AbortSignal.timeout(60000), redirect: 'error',
  });
  assert.ok(response.ok, method + ' /api/' + path + ' returned ' + response.status);
  return response.json();
}

async function provision() {
  const token = (await api('session/properties'))['setup-token'];
  assert.ok(token, 'A fresh test instance is required');
  const admin = (await api('setup', { body: {
    token, prefs: { site_name: 'Ask AI test' }, user: {
      first_name: 'Test', last_name: 'Admin', email: 'admin@example.org', password: password(),
    },
  } })).id;
  const owner = await api('user/current', { session: admin });
  assert.ok(owner.is_superuser && owner.personal_collection_id);
  const user = { first_name: 'Test', last_name: 'Reader', email: 'reader@example.org', password: password() };
  await api('user', { session: admin, body: user });
  const viewer = (await api('session', { body: { username: user.email, password: user.password } })).id;
  assert.equal((await api('user/current', { session: viewer })).is_superuser, false);
  let database;
  for (let attempt = 0; attempt < 60; attempt++) {
    database = (await api('database', { session: admin })).data.find(db => db.is_sample);
    if (database) break;
    await delay(1000);
  }
  assert.ok(database, 'Sample database is required');
  const save = (name, collection_id) => api('card', { session: admin, body: {
    name, collection_id, display: 'table', visualization_settings: {},
    dataset_query: { database: database.id, type: 'native', native: { query: 'SELECT 123 AS units' } },
  } });
  const shared = await save('Shared units', null);
  const personal = await save('Private units', owner.personal_collection_id);
  return { admin, viewer, shared, personal, privateCollection: owner.personal_collection_id };
}

async function options(origin, session) {
  const response = await fetch(origin + '/ask-ai/options', { headers: { cookie: 'metabase.SESSION=' + session } });
  assert.equal(response.status, 200, 'Ask AI options returned ' + response.status);
  return response.json();
}

test('production Metabase sessions, saved questions and shared workspace billing', async t => {
  assert.equal(process.env.RJ_WORKSPACE_ID, 'ask-test');
  assert.ok(process.env.RJ_BILLING_KEY && process.env.GITHUB_ACTIONS === 'true');
  const { admin, viewer, shared, personal, privateCollection } = await provision();
  const cards = [shared.id, personal.id].join(',');
  execFileSync('docker', ['compose', '-p', 'ask-test', '-f', 'docker-compose.local.yml',
    '-f', 'docker-compose.billing.yml', '-f', 'docker-compose.ask-ai.yml',
    'up', '-d', '--build', '--no-deps', 'ask-ai'], {
    env: { ...process.env, RJ_AI_CARDS: cards, OPENAI_API_KEY: 'unused-test-value' }, stdio: 'inherit',
  });
  execFileSync('curl', ['-fs', '--retry', '20', '--retry-delay', '1', '--retry-all-errors', deployed + '/ask-ai']);
  const visible = await options(deployed, viewer);
  assert.deepEqual(visible.cards.map(c => c.id), [shared.id]);
  assert.equal(visible.remaining, 20);
  assert.deepEqual((await options(deployed, admin)).cards.map(c => c.id), [shared.id, personal.id]);

  const env = {
    RJ_WORKSPACE_ID: process.env.RJ_WORKSPACE_ID, RJ_BILLING_KEY: process.env.RJ_BILLING_KEY,
    RJ_AI_CARDS: cards, RJ_AI_ORIGIN: deployed, RJ_METABASE_URL: metabase, RJ_BILLING_URL: billing,
    OPENAI_API_KEY: 'fixture',
  };
  const prompts = [];
  const server = app(env, async (url, init) => {
    if (url.startsWith(metabase + '/') || url.startsWith(billing + '/')) return fetch(url, init);
    assert.equal(url, 'https://api.openai.com/v1/responses');
    const request = JSON.parse(init.body);
    prompts.push(JSON.parse(request.input));
    if (prompts.length === 3) return new Response(null, { status: 503 });
    return Response.json({ output: [{ content: [{ type: 'output_text', text: '123 units' }] }] });
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => server.close());
  const origin = env.RJ_AI_ORIGIN = 'http://127.0.0.1:' + server.address().port;
  async function ask(session, id, message, history = []) {
    const response = await fetch(origin + '/ask-ai/message', {
      method: 'POST', headers: { cookie: 'metabase.SESSION=' + session, origin, 'content-type': 'application/json' },
      body: JSON.stringify({ id, message, history }),
    });
    return { status: response.status, data: await response.json() };
  }

  assert.equal((await ask(viewer, personal.id, 'Private?')).status, 403);
  assert.equal((await options(deployed, admin)).remaining, 20);
  const first = await ask(viewer, shared.id, 'How many?');
  assert.equal(first.status, 200);
  assert.equal(first.data.remaining, 19);
  assert.deepEqual(prompts[0].sample.rows, [[123]]);
  const history = [{ role: 'user', content: 'How many?' }, { role: 'assistant', content: first.data.answer }];
  assert.equal((await ask(viewer, shared.id, 'In units?', history)).status, 200);
  assert.deepEqual(prompts[1].previousMessages, history);
  await api('card/' + shared.id, { session: admin, method: 'PUT', body: { collection_id: privateCollection } });
  assert.equal((await ask(viewer, shared.id, 'Again?', history)).status, 403);
  assert.deepEqual((await options(deployed, viewer)).cards, []);
  assert.equal((await options(deployed, admin)).remaining, 18);

  const consume = await fetch(billing + '/api/workspaces/ask-test/consume', {
    method: 'POST', headers: { authorization: 'Bearer ' + env.RJ_BILLING_KEY, 'content-type': 'application/json' },
    body: JSON.stringify({ action: 'ai_query', amount: 17 }),
  });
  assert.equal(consume.status, 200);
  const failure = await ask(admin, personal.id, 'One last prompt');
  assert.equal(failure.status, 502);
  assert.equal(failure.data.charged, true);
  assert.equal(failure.data.remaining, 0);
  assert.equal((await options(deployed, viewer)).remaining, 0);
  assert.equal((await ask(admin, personal.id, 'Over quota')).status, 402);
  assert.equal(prompts.length, 3);
});
