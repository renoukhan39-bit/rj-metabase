'use strict';
const crypto = require('node:crypto');
const fail = (status, message) => Object.assign(new Error(message), { status });

function configuration(env) {
  return {
    workspace: env.RJ_WORKSPACE_ID, owner: env.RJ_WORKSPACE_OWNER,
    serviceKey: env.RJ_BILLING_KEY, metabase: env.RJ_METABASE_INTERNAL_URL,
    origin: env.RJ_BILLING_ORIGIN,
    stripe: {
      secret: env.RJ_STRIPE_WEBHOOK_SECRET, api: env.RJ_STRIPE_API_KEY,
      prices: { pro: env.RJ_STRIPE_PRO_PRICE, business: env.RJ_STRIPE_BUSINESS_PRICE },
    },
    razorpay: {
      secret: env.RJ_RAZORPAY_WEBHOOK_SECRET, api: env.RJ_RAZORPAY_KEY_SECRET, keyId: env.RJ_RAZORPAY_KEY_ID,
      prices: { pro: env.RJ_RAZORPAY_PRO_PLAN, business: env.RJ_RAZORPAY_BUSINESS_PLAN },
    },
  };
}

async function isAdmin(req, config, send) {
  if (!config.metabase || !config.origin || req.headers.origin !== config.origin ||
      req.headers['x-rj-checkout'] !== '1' || !req.headers.cookie) return false;
  const response = await send(config.metabase + '/api/user/current', {
    headers: { cookie: req.headers.cookie }, redirect: 'error', signal: AbortSignal.timeout(5000),
  });
  return response.ok && (await response.json()).is_superuser === true;
}

async function checkout(store, config, workspaceId, { plan, provider }, send) {
  if (!['stripe', 'razorpay'].includes(provider) || !['pro', 'business'].includes(plan))
    throw fail(400, 'Unknown provider or plan');
  const { api, secret, prices, keyId } = config[provider];
  const stripe = provider === 'stripe';
  if (!api || !secret || !prices[plan] || (!stripe && !keyId) || !config.origin)
    throw fail(503, 'Provider is not configured');
  const ws = store.getWorkspace(workspaceId);
  if (!ws) throw fail(404, 'Workspace not found');
  if (ws.externalSubscriptionId) throw fail(409, 'Manage the existing subscription with its provider');
  const pending = ws.checkout;
  if (pending && Date.now() < pending.expires) {
    if (pending.url && provider === pending.provider && plan === pending.plan) return { url: pending.url };
    throw fail(409, 'A checkout is already pending');
  }
  const id = crypto.randomUUID();
  const expires = Date.now() + 3600000;
  const meta = { workspaceId, checkoutId: id };
  const entry = { provider, plan, id, expires };
  store.commit({ ...ws, checkout: entry });
  const body = stripe ? new URLSearchParams({
    mode: 'subscription', 'line_items[0][price]': prices[plan], 'line_items[0][quantity]': '1',
    customer_email: ws.ownerEmail, 'subscription_data[metadata][workspaceId]': workspaceId,
    'subscription_data[metadata][checkoutId]': id, expires_at: String(Math.floor(expires / 1000)),
    success_url: config.origin + '/pricing?result=sent', cancel_url: config.origin + '/pricing',
  }) : JSON.stringify({ plan_id: prices[plan], total_count: 120, quantity: 1, notes: meta,
    expire_by: Math.floor(expires / 1000), customer_notify: 1 });
  const headers = stripe ? { Authorization: 'Bearer ' + api, 'Idempotency-Key': id }
    : { Authorization: 'Basic ' + Buffer.from(keyId + ':' + api).toString('base64'), 'Content-Type': 'application/json' };
  try {
    const response = await send(stripe ? 'https://api.stripe.com/v1/checkout/sessions' : 'https://api.razorpay.com/v1/subscriptions',
      { method: 'POST', body, headers, redirect: 'error', signal: AbortSignal.timeout(12000) });
    if (!response.ok) throw fail(502, 'Provider rejected checkout');
    const result = await response.json();
    const url = new URL(stripe ? result.url : result.short_url);
    if (url.protocol !== 'https:') throw fail(502, 'Invalid checkout link');
    const current = store.getWorkspace(workspaceId);
    if (current.checkout?.id !== id) throw fail(409, 'Checkout changed');
    store.commit({ ...current, checkout: { ...entry, url: url.href } });
    return { url: url.href };
  } catch (error) {
    const current = store.getWorkspace(workspaceId);
    if (current.checkout?.id === id && !current.externalSubscriptionId)
      store.commit({ ...current, checkout: null });
    throw fail(502, 'Unable to open checkout');
  }
}
module.exports = { configuration, checkout, isAdmin };
