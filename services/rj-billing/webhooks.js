'use strict';

const crypto = require('node:crypto');

function equal(a, b) {
  const left = Buffer.from(a);
  const right = Buffer.from(b);
  return left.length === right.length && crypto.timingSafeEqual(left, right);
}
const hmac = (body, secret) => crypto.createHmac('sha256', secret).update(body).digest('hex');

function verifyStripeSignature(raw, header, secret) {
  if (!secret || !header) return false;
  const parts = header.split(',').map(part => part.trim());
  const ts = parts.find(part => part.startsWith('t='))?.slice(2);
  if (!/^\d+$/.test(ts) || Math.abs(Date.now() / 1000 - Number(ts)) > 300) return false;
  const expected = hmac(Buffer.concat([Buffer.from(ts + '.'), raw]), secret);
  return parts.some(part => part.startsWith('v1=') && equal(expected, part.slice(3)));
}

function verifyRazorpaySignature(raw, header, secret) {
  return Boolean(secret && header && equal(hmac(raw, secret), header.trim()));
}

function subscriptionState(provider, sub, config, type = '') {
  const stripe = provider === 'stripe';
  const stopped = stripe ? type.endsWith('.deleted') || ['canceled', 'incomplete_expired'].includes(sub.status)
    : /\.(cancelled|completed|expired)$/.test(type) || ['cancelled', 'completed', 'expired'].includes(sub.status);
  const active = !stopped && (stripe ? ['active', 'trialing'].includes(sub.status) : sub.status === 'active');
  const product = stripe ? sub.items?.data?.[0]?.price?.id : sub.plan_id;
  const plan = ['pro', 'business'].find(p => product && config[provider].prices[p] === product);
  if (active && !plan) throw Object.assign(new Error('Unrecognized provider price'), { status: 422 });
  return { stopped, planId: active ? plan : 'free', subscriptionStatus: stopped ? 'ended' : sub.status };
}

async function currentState(provider, id, meta, config, send) {
  const stripe = provider === 'stripe';
  const { api, keyId } = config[provider];
  if (!api || (!stripe && !keyId)) throw new Error('Provider is not configured');
  const host = stripe ? 'https://api.stripe.com' : 'https://api.razorpay.com';
  const authorization = stripe ? 'Bearer ' + api : 'Basic ' + Buffer.from(keyId + ':' + api).toString('base64');
  const response = await send(host + '/v1/subscriptions/' + encodeURIComponent(id), {
    method: 'GET', headers: { Authorization: authorization }, redirect: 'error', signal: AbortSignal.timeout(5000),
  });
  const sub = response.ok && await response.json();
  const binding = stripe ? sub?.metadata : sub?.notes;
  if (sub?.id !== id || binding?.workspaceId !== meta.workspaceId || binding?.checkoutId !== meta.checkoutId ||
      typeof sub.status !== 'string' || !sub.status) throw new Error('Invalid subscription response');
  return subscriptionState(provider, sub, config);
}

async function handleEvent(store, provider, event, headerId, config, send) {
  const stripe = provider === 'stripe';
  const id = stripe ? event.id : headerId;
  const created = stripe ? event.created : event.created_at;
  const type = stripe ? event.type : event.event;
  if (typeof id !== 'string' || !id || !Number.isSafeInteger(created) || created <= 0)
    throw Object.assign(new Error('Missing webhook identity or timestamp'), { status: 400 });
  const key = provider + ':' + id;
  if (Object.hasOwn(store.state.processedEvents, key)) return 'duplicate';
  const recognized = stripe
    ? /^customer\.subscription\.(created|updated|deleted|paused|resumed)$/
    : /^subscription\.(activated|charged|updated|resumed|pending|paused|halted|cancelled|completed|expired)$/;
  if (!recognized.test(type)) return 'ignored';
  const sub = stripe ? event.data?.object : event.payload?.subscription?.entity;
  const meta = stripe ? sub?.metadata : sub?.notes;
  let ws = store.getWorkspace(meta?.workspaceId);
  if (!ws || !sub.id || !ws.checkout || ws.checkout.provider !== provider ||
      !meta.checkoutId || meta.checkoutId !== ws.checkout.id ||
      (ws.externalSubscriptionId && ws.externalSubscriptionId !== sub.id)) return 'unrelated';
  if (created < (ws.lastEvent || 0)) return 'stale';
  let state = subscriptionState(provider, sub, config, type);
  if (!state.stopped && created === ws.lastEvent && ws.externalSubscriptionId === sub.id) {
    // Timestamps have second precision. Withhold paid access until the provider settles the tie.
    // Do not consume the event key on failure. The provider can retry, even after a restart.
    const pending = crypto.randomUUID();
    store.commit({ ...ws, planId: 'free', subscriptionStatus: 'reconciling', pending });
    try {
      state = await currentState(provider, sub.id, meta, config, send);
    } catch {
      throw Object.assign(new Error('Cannot reconcile subscription'), { status: 503 });
    }
    // Retain concurrent usage writes and never overwrite a later webhook or changed checkout.
    ws = store.getWorkspace(meta.workspaceId);
    if (Object.hasOwn(store.state.processedEvents, key)) return 'duplicate';
    if (ws?.checkout?.id !== meta.checkoutId || ws.lastEvent > created) return 'stale';
    if (ws.pending !== pending) throw Object.assign(new Error('Reconciliation superseded'), { status: 503 });
  }
  // A terminal event also revokes the checkout nonce. Delayed activation cannot resurrect it.
  store.commit({
    ...ws, planId: state.planId, status: 'active', lastEvent: created, pending: null,
    billingProvider: state.stopped ? null : provider, externalSubscriptionId: state.stopped ? null : sub.id,
    checkout: state.stopped ? null : ws.checkout, subscriptionStatus: state.subscriptionStatus,
  }, key);
  return 'processed';
}

module.exports = { equal, verifyStripeSignature, verifyRazorpaySignature, handleEvent };
