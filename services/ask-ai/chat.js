'use strict';

const find = selector => document.querySelector(selector);
const select = find('select');
const form = find('form');
const log = find('section');
const promptBox = find('textarea');
const submit = find('[type=submit]');
const reset = find('[type=reset]');
const refresh = find('#refresh');
const notice = find('[role=status]');
const credits = find('#credits');
const help = find('#credit-help');

let historyItems = [];
let viewerId = null;
let balance = null;
let busy = false;

function update() {
  select.disabled = busy || !select.value;
  promptBox.readOnly = busy;
  refresh.disabled = reset.disabled = busy;
  submit.disabled = busy || !select.value || !balance || balance.remaining === 0;
  credits.textContent = balance
    ? balance.remaining + ' of ' + balance.max + ' credits left'
    : 'Credit balance unavailable';
  help.hidden = balance?.remaining !== 0;
  help.textContent = help.hidden ? '' : 'No credits left. Ask an administrator to upgrade or wait for the monthly reset.';
}

function add(role, content) {
  const entry = document.createElement('article');
  entry.className = role;
  entry.setAttribute('aria-label', role === 'user' ? 'You' : 'Ask AI');
  entry.textContent = content;
  log.append(entry);
  historyItems.push({ role, content: content.slice(0, 1500) });
  historyItems = historyItems.slice(-6);
}

function clear() {
  historyItems = [];
  log.replaceChildren();
  promptBox.value = '';
  notice.textContent = '';
}

function forgetViewer() {
  clear();
  select.replaceChildren();
  viewerId = null;
  balance = null;
}

function readBalance(data) {
  if (!Number.isSafeInteger(data?.max) || data.max <= 0 ||
      !Number.isSafeInteger(data.remaining) || data.remaining < 0 || data.remaining > data.max) {
    throw new Error('Invalid credit balance.');
  }
  return { max: data.max, remaining: data.remaining };
}

async function sync({ includeCards = false } = {}) {
  const url = includeCards ? '/ask-ai/options' : '/ask-ai/credits';
  try {
    const response = await fetch(url, { signal: AbortSignal.timeout(20000) });
    const data = await response.json();
    if (!response.ok) {
      if (response.status === 401 || response.status === 403) forgetViewer();
      balance = null;
      return data?.error || 'Could not refresh credits.';
    }
    if (viewerId !== null && viewerId !== data.viewerId) {
      forgetViewer();
      if (!includeCards) return 'Your account changed. Refresh credits to load your saved questions.';
    }
    const latest = readBalance(data);
    if (includeCards) {
      const previous = select.value;
      select.replaceChildren();
      for (const card of data.cards) select.add(new Option(card.name, card.id));
      if (data.cards.some(card => String(card.id) === previous)) select.value = previous;
      else if (previous) clear();
    }
    viewerId = data.viewerId;
    balance = latest;
    return select.value ? '' : 'No approved questions available. Ask your administrator for access.';
  } catch {
    balance = null;
    return 'Unable to check workspace credits. Refresh to try again.';
  }
}

async function load() {
  if (busy) return;
  busy = true;
  update();
  credits.textContent = 'Checking credits…';
  notice.textContent = await sync({ includeCards: true });
  busy = false;
  update();
}

async function sendMessage(message) {
  const response = await fetch('/ask-ai/message', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ id: Number(select.value), message, history: historyItems, viewerId }),
    signal: AbortSignal.timeout(150000),
  });
  const data = await response.json();
  if (response.status === 401 || response.status === 403) {
    forgetViewer();
    return data.error || 'Refresh to check your access.';
  }
  if (data.charged === true || response.status === 402) {
    balance = readBalance(data);
    update();
  }
  if (!response.ok) {
    if (data.charged === null || data.charged === undefined) balance = null;
    return data.error || 'The request failed. A credit may have been used.';
  }
  if (typeof data.answer !== 'string' || !data.answer) throw new Error('Invalid response.');
  add('user', message);
  add('assistant', data.answer);
  promptBox.value = '';
  return 'Used ' + (data.partial ? 'a sample of ' : '') + data.rows + ' rows.';
}

form.onsubmit = async event => {
  event.preventDefault();
  const message = promptBox.value.trim();
  if (!message || submit.disabled || busy) return;
  busy = true;
  update();
  notice.textContent = 'Reading the saved question…';
  let outcome;
  try {
    outcome = await sendMessage(message);
  } catch {
    balance = null;
    outcome = 'The reply was lost. A credit may have been used. Check your balance before retrying.';
  }
  notice.textContent = outcome;
  update();
  // A second viewer may have spent credits while the model was responding. Never replay a prompt.
  if (viewerId !== null) {
    const warning = await sync();
    notice.textContent = [outcome, warning].filter(Boolean).join(' ');
  }
  busy = false;
  update();
};

select.onchange = clear;
form.onreset = event => { event.preventDefault(); clear(); };
refresh.onclick = load;
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) load();
});
load();
