'use strict';

const PLANS = Object.freeze({
  free: {
    id: 'free',
    name: 'Free',
    priceUsdMonthly: 0,
    priceInrMonthly: 0,
    limits: { maxUsers: 3, maxDatabases: 1, maxDashboards: 5, maxAiQueriesPerMonth: 20 },
    features: { whiteLabel: false, customDomain: false, embedPortal: false, whatsappReports: false, smartAlerts: false },
  },
  pro: {
    id: 'pro',
    name: 'Pro',
    priceUsdMonthly: 29,
    priceInrMonthly: 2499,
    limits: { maxUsers: 15, maxDatabases: 5, maxDashboards: 50, maxAiQueriesPerMonth: 500 },
    features: { whiteLabel: true, customDomain: false, embedPortal: true, whatsappReports: true, smartAlerts: true },
  },
  business: {
    id: 'business',
    name: 'Business',
    priceUsdMonthly: 99,
    priceInrMonthly: 8499,
    limits: { maxUsers: -1, maxDatabases: -1, maxDashboards: -1, maxAiQueriesPerMonth: 5000 },
    features: { whiteLabel: true, customDomain: true, embedPortal: true, whatsappReports: true, smartAlerts: true },
  },
});

const METRIC_TO_LIMIT_KEY = Object.freeze({
  users: 'maxUsers',
  databases: 'maxDatabases',
  dashboards: 'maxDashboards',
  aiQueriesThisMonth: 'maxAiQueriesPerMonth',
});

const ACTION_TO_CHECK = Object.freeze({
  add_user: { type: 'limit', metric: 'users', limitKey: 'maxUsers' },
  add_database: { type: 'limit', metric: 'databases', limitKey: 'maxDatabases' },
  create_dashboard: { type: 'limit', metric: 'dashboards', limitKey: 'maxDashboards' },
  ai_query: { type: 'limit', metric: 'aiQueriesThisMonth', limitKey: 'maxAiQueriesPerMonth' },
  white_label: { type: 'feature', featureKey: 'whiteLabel' },
  custom_domain: { type: 'feature', featureKey: 'customDomain' },
  embed_portal: { type: 'feature', featureKey: 'embedPortal' },
  whatsapp_reports: { type: 'feature', featureKey: 'whatsappReports' },
  smart_alerts: { type: 'feature', featureKey: 'smartAlerts' },
});

function getPlan(planId) {
  return Object.hasOwn(PLANS, planId) ? PLANS[planId] : null;
}

function listPlans() {
  return Object.values(PLANS);
}

function checkQuota(workspace, action, amount = 1) {
  const plan = getPlan(workspace.planId);
  if (!plan) return { allowed: false, upgradeRequired: true, reason: `Unknown plan: ${workspace.planId}` };
  if (workspace.status !== 'active') return { allowed: false, upgradeRequired: true, reason: `Workspace subscription status is ${workspace.status}` };
  const rule = Object.hasOwn(ACTION_TO_CHECK, action) ? ACTION_TO_CHECK[action] : null;
  if (!rule) return { allowed: false, upgradeRequired: false, reason: `Unknown action: ${action}` };
  if (rule.type === 'feature') {
    const enabled = Boolean(plan.features[rule.featureKey]);
    if (!enabled) return { allowed: false, upgradeRequired: true, planId: plan.id, reason: `Feature "${action}" is not included in the ${plan.name} plan.` };
    return { allowed: true, upgradeRequired: false, planId: plan.id };
  }
  const limit = plan.limits[rule.limitKey];
  const current = Number(workspace.usage?.[rule.metric] || 0);
  const delta = Number(amount);
  if (!Number.isSafeInteger(delta) || delta < 0) return { allowed: false, upgradeRequired: false, reason: 'Invalid usage amount' };
  if (limit !== -1 && current + delta > limit) {
    return { allowed: false, upgradeRequired: true, planId: plan.id, current, limit, reason: `${plan.name} plan limit reached for ${rule.metric} (${current}/${limit}).` };
  }
  return { allowed: true, upgradeRequired: false, planId: plan.id, current, limit, remaining: limit === -1 ? -1 : limit - (current + delta) };
}

module.exports = { PLANS, METRIC_TO_LIMIT_KEY, ACTION_TO_CHECK, getPlan, listPlans, checkQuota };
