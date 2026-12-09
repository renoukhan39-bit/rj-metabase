'use strict';

const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const { getPlan, METRIC_TO_LIMIT_KEY } = require('./plans');

class WorkspaceStore {
  constructor(filePath) {
    this.filePath = filePath;
    this.state = { workspaces: {}, processedEvents: {} };
    this._load();
  }
  _load() {
    if (!this.filePath || !fs.existsSync(this.filePath)) return;
    const raw = fs.readFileSync(this.filePath, 'utf8');
    if (raw.trim()) {
      const parsed = JSON.parse(raw);
      this.state = { workspaces: parsed.workspaces || {}, processedEvents: parsed.processedEvents || {} };
    }
  }
  _save() {
    if (!this.filePath) return;
    fs.mkdirSync(path.dirname(this.filePath), { recursive: true });
    const tmpPath = `${this.filePath}.${process.pid}.${Date.now()}.tmp`;
    fs.writeFileSync(tmpPath, JSON.stringify(this.state, null, 2), 'utf8');
    fs.renameSync(tmpPath, this.filePath);
  }
  createWorkspace({ name, ownerEmail, planId = 'free' }) {
    if (!name || typeof name !== 'string' || !name.trim()) throw new Error('Workspace name is required');
    if (!ownerEmail || typeof ownerEmail !== 'string' || !ownerEmail.includes('@')) throw new Error('Valid ownerEmail is required');
    if (!getPlan(planId)) throw new Error(`Invalid planId: ${planId}`);
    const id = `ws_${crypto.randomBytes(6).toString('hex')}`;
    const now = new Date().toISOString();
    const workspace = {
      id,
      name: name.trim(),
      ownerEmail: ownerEmail.trim().toLowerCase(),
      planId,
      status: 'active',
      billingProvider: null,
      externalSubscriptionId: null,
      usage: { users: 1, databases: 0, dashboards: 0, aiQueriesThisMonth: 0 },
      createdAt: now,
      updatedAt: now,
    };
    this.state.workspaces[id] = workspace;
    this._save();
    return workspace;
  }
  getWorkspace(id) { return this.state.workspaces[id] || null; }
  listWorkspaces() { return Object.values(this.state.workspaces); }
  recordUsage(id, metric, delta = 1) {
    const ws = this.getWorkspace(id);
    if (!ws) throw new Error(`Workspace not found: ${id}`);
    if (!METRIC_TO_LIMIT_KEY[metric]) throw new Error(`Unsupported usage metric: ${metric}`);
    const numDelta = Number(delta);
    if (!Number.isFinite(numDelta)) throw new Error('Usage delta must be a finite number');
    ws.usage[metric] = Math.max(0, (ws.usage[metric] || 0) + numDelta);
    ws.updatedAt = new Date().toISOString();
    this._save();
    return ws;
  }
  updateSubscription(id, { planId, status, billingProvider, externalSubscriptionId }) {
    const ws = this.getWorkspace(id);
    if (!ws) throw new Error(`Workspace not found: ${id}`);
    if (planId !== undefined) {
      if (!getPlan(planId)) throw new Error(`Invalid planId: ${planId}`);
      ws.planId = planId;
    }
    if (status !== undefined) ws.status = status;
    if (billingProvider !== undefined) ws.billingProvider = billingProvider;
    if (externalSubscriptionId !== undefined) ws.externalSubscriptionId = externalSubscriptionId;
    ws.updatedAt = new Date().toISOString();
    this._save();
    return ws;
  }
  hasProcessedEvent(eventId) { return Boolean(eventId && this.state.processedEvents[eventId]); }
  markEventProcessed(eventId) {
    if (!eventId) return;
    this.state.processedEvents[eventId] = new Date().toISOString();
    this._save();
  }
}

module.exports = { WorkspaceStore };
