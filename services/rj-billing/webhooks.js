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

function handleEvent(store, provider, event, headerId, config) {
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
  const ws = store.getWorkspace(meta?.workspaceId);
  if (!ws || !sub.id || !ws.checkout || ws.checkout.provider !== provider ||
      !meta.checkoutId || meta.checkoutId !== ws.checkout.id ||
      (ws.externalSubscriptionId && ws.externalSubscriptionId !== sub.id)) return 'unrelated';
  if (created < (ws.lastEvent || 0)) return 'stale';
  const stopped = stripe ? type.endsWith('.deleted') || ['canceled', 'incomplete_expired'].includes(sub.status)
    : /\.(cancelled|completed|expired)$/.test(type);
  const active = !stopped && (stripe ? ['active', 'trialing'].includes(sub.status) : sub.status === 'active');
  const product = stripe ? sub.items?.data?.[0]?.price?.id : sub.plan_id;
  const plan = ['pro', 'business'].find(p => product && config[provider].prices[p] === product);
  if (active && !plan) throw Object.assign(new Error('Unrecognized provider price'), { status: 422 });
  // A terminal event also revokes the checkout nonce. Delayed activation cannot resurrect it.
  store.commit({
    ...ws, planId: active ? plan : 'free', status: 'active', lastEvent: created,
    billingProvider: stopped ? null : provider, externalSubscriptionId: stopped ? null : sub.id,
    checkout: stopped ? null : ws.checkout, subscriptionStatus: stopped ? 'ended' : sub.status,
  }, key);
  return 'processed';
}

module.exports = { equal, verifyStripeSignature, verifyRazorpaySignature, handleEvent };
