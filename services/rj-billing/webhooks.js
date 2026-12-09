'use strict';

const crypto = require('node:crypto');

function safeEqualHex(a, b) {
  if (typeof a !== 'string' || typeof b !== 'string') return false;
  const bufA = Buffer.from(a, 'utf8');
  const bufB = Buffer.from(b, 'utf8');
  if (bufA.length !== bufB.length) return false;
  return crypto.timingSafeEqual(bufA, bufB);
}

function verifyStripeSignature(rawBody, signatureHeader, secret) {
  if (!secret || !signatureHeader) return false;
  const parts = Object.fromEntries(
    signatureHeader.split(',').map((kv) => {
      const idx = kv.indexOf('=');
      return idx === -1 ? [kv.trim(), ''] : [kv.slice(0, idx).trim(), kv.slice(idx + 1).trim()];
    })
  );
  if (!parts.t || !parts.v1) return false;
  const expected = crypto.createHmac('sha256', secret).update(`${parts.t}.${rawBody}`).digest('hex');
  return safeEqualHex(expected, parts.v1);
}

function verifyRazorpaySignature(rawBody, signatureHeader, secret) {
  if (!secret || !signatureHeader) return false;
  const expected = crypto.createHmac('sha256', secret).update(rawBody).digest('hex');
  return safeEqualHex(expected, signatureHeader.trim());
}

function handleStripeEvent(event, store) {
  if (!event || !event.type) throw new Error('Invalid Stripe event payload');
  if (event.id && store.hasProcessedEvent(`stripe:${event.id}`)) return { status: 'ignored_duplicate', eventId: event.id };
  const obj = event.data?.object || {};
  const workspaceId = obj.metadata?.workspaceId || obj.client_reference_id;
  const planId = obj.metadata?.planId;
  const subscriptionId = obj.subscription || obj.id || null;
  if (!workspaceId) return { status: 'ignored_no_workspace', eventType: event.type };
  let updated = null;
  if (event.type === 'checkout.session.completed' || event.type === 'customer.subscription.updated') {
    const nextStatus = obj.status === 'past_due' || obj.status === 'unpaid' ? 'past_due' : 'active';
    updated = store.updateSubscription(workspaceId, { planId: planId || 'pro', status: nextStatus, billingProvider: 'stripe', externalSubscriptionId: subscriptionId });
  } else if (event.type === 'customer.subscription.deleted') {
    updated = store.updateSubscription(workspaceId, { planId: 'free', status: 'active', billingProvider: 'stripe', externalSubscriptionId: null });
  } else {
    return { status: 'ignored_event_type', eventType: event.type };
  }
  if (event.id) store.markEventProcessed(`stripe:${event.id}`);
  return { status: 'processed', workspace: updated };
}

function handleRazorpayEvent(event, store) {
  if (!event || !event.event) throw new Error('Invalid Razorpay event payload');
  const eventId = event.payload?.subscription?.entity?.id
    ? `${event.event}:${event.payload.subscription.entity.id}:${event.created_at || ''}`
    : null;
  if (eventId && store.hasProcessedEvent(`razorpay:${eventId}`)) return { status: 'ignored_duplicate', eventId };
  const sub = event.payload?.subscription?.entity || {};
  const workspaceId = sub.notes?.workspaceId;
  const planId = sub.notes?.planId;
  if (!workspaceId) return { status: 'ignored_no_workspace', eventType: event.event };
  let updated = null;
  if (event.event === 'subscription.activated' || event.event === 'subscription.charged') {
    updated = store.updateSubscription(workspaceId, { planId: planId || 'pro', status: 'active', billingProvider: 'razorpay', externalSubscriptionId: sub.id || null });
  } else if (event.event === 'subscription.cancelled' || event.event === 'subscription.halted') {
    updated = store.updateSubscription(workspaceId, { planId: 'free', status: 'active', billingProvider: 'razorpay', externalSubscriptionId: null });
  } else {
    return { status: 'ignored_event_type', eventType: event.event };
  }
  if (eventId) store.markEventProcessed(`razorpay:${eventId}`);
  return { status: 'processed', workspace: updated };
}

module.exports = { verifyStripeSignature, verifyRazorpaySignature, handleStripeEvent, handleRazorpayEvent };
