'use strict';

const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const { checkQuota, ACTION_TO_CHECK } = require('./plans');

const metrics = { users: 'add_user', databases: 'add_database', dashboards: 'create_dashboard' };
const month = () => new Date().toISOString().slice(0, 7);
const invalid = message => Object.assign(new Error(message), { status: 400 });

class WorkspaceStore {
  constructor(filePath) {
    this.filePath = filePath;
    this.state = filePath && fs.existsSync(filePath)
      ? JSON.parse(fs.readFileSync(filePath, 'utf8'))
      : { workspaces: {}, processedEvents: {} };
  }

  // One writer per volume. Publish a subscription change and its deduplication key together.
  save(next) {
    if (this.filePath) {
      fs.mkdirSync(path.dirname(this.filePath), { recursive: true });
      const tmp = this.filePath + '.' + crypto.randomUUID() + '.tmp';
      fs.writeFileSync(tmp, JSON.stringify(next), { mode: 0o600, flush: true });
      fs.renameSync(tmp, this.filePath);
    }
    this.state = next;
  }

  commit(ws, eventKey) {
    const next = { ...this.state, workspaces: { ...this.state.workspaces, [ws.id]: ws } };
    if (eventKey) next.processedEvents = { ...next.processedEvents, [eventKey]: true };
    this.save(next);
    return ws;
  }

  createWorkspace({ id = 'ws_' + crypto.randomUUID(), name, ownerEmail, planId = 'free' }) {
    if (typeof id !== 'string' || !/^[a-z0-9][a-z0-9_-]{0,63}$/i.test(id) || id in this.state.workspaces ||
        typeof name !== 'string' || !name.trim() || typeof ownerEmail !== 'string' || !ownerEmail.includes('@') ||
        planId !== 'free') throw invalid('Invalid workspace or initial plan');
    return this.commit({
      id, name: name.trim(), ownerEmail: ownerEmail.trim(), planId, status: 'active',
      usage: { users: 0, databases: 0, dashboards: 0, aiQueriesThisMonth: 0 }, period: month(),
    });
  }

  getWorkspace(id) {
    if (!Object.hasOwn(this.state.workspaces, id)) return null;
    const ws = this.state.workspaces[id];
    if (ws.period === month()) return ws;
    return this.commit({ ...ws, period: month(), usage: { ...ws.usage, aiQueriesThisMonth: 0 } });
  }

  // Synchronous read/check/commit, with no await between the check and the debit.
  apply(id, operation, { action, metric, amount = 1, before, after }, { live = false, capacity } = {}) {
    const ws = this.getWorkspace(id);
    if (!ws) throw Object.assign(new Error('Workspace not found'), { status: 404 });
    if (operation === 'observe') {
      if (!Object.hasOwn(metrics, metric) || ![before, after].every(n => Number.isSafeInteger(n) && n >= 0))
        throw invalid('Invalid observed usage');
      const result = checkQuota({ ...ws, usage: { ...ws.usage, [metric]: before } }, metrics[metric], Math.max(0, after - before));
      if (after <= before) result.allowed = true; // A downgrade must never prevent deletion.
      // An app DB transaction may still roll back. Only standalone workspaces own these counters.
      if (!live) this.commit({ ...ws, usage: { ...ws.usage, [metric]: result.allowed ? after : before } });
      return { allowed: result.allowed };
    }
    if (!Object.hasOwn(ACTION_TO_CHECK, action) || !Number.isSafeInteger(amount) || amount < 1)
      throw invalid('Invalid quota request');
    const result = checkQuota(capacity ? { ...ws, usage: { ...ws.usage, ...capacity } } : ws, action, amount);
    if (operation === 'consume') {
      if (action !== 'ai_query') throw invalid('Resource counters come from the application database');
      if (result.allowed) {
        this.commit({ ...ws, usage: { ...ws.usage, aiQueriesThisMonth: ws.usage.aiQueriesThisMonth + amount } });
      }
    }
    return result;
  }
}

module.exports = { WorkspaceStore };
