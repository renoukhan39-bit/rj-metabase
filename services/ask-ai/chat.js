'use strict';
const find = selector => document.querySelector(selector);
const select = find('select'), form = find('form'), log = find('section'), promptBox = find('textarea');
const submit = find('[type=submit]'), notice = find('[role=status]');
let historyItems = [], remaining = 0, max = 0;

function update() {
  find('#credits').textContent = remaining + ' of ' + max + ' credits left';
  submit.disabled = !select.value || remaining <= 0;
  if (!remaining) notice.textContent = 'No credits left. Ask an administrator to upgrade or wait for the next month.';
}
function add(role, content) {
  const entry = document.createElement('article');
  entry.className = role;
  entry.textContent = content;
  log.append(entry);
  historyItems.push({ role, content: content.slice(0, 1500) });
}
function clear() {
  historyItems = [];
  log.replaceChildren();
  notice.textContent = '';
  update();
}
select.onchange = clear;
form.onreset = event => { event.preventDefault(); promptBox.value = ''; clear(); };

async function load() {
  const r = await fetch('/ask-ai/options');
  const data = await r.json();
  if (!r.ok) throw new Error(data.error);
  for (const card of data.cards) select.add(new Option(card.name, card.id));
  remaining = data.remaining;
  max = data.max;
  select.disabled = !data.cards.length;
  if (select.disabled) notice.textContent = 'No approved questions available. Ask your administrator for access.';
  update();
}
form.onsubmit = async event => {
  event.preventDefault();
  const message = promptBox.value.trim();
  if (!message || submit.disabled) return;
  select.disabled = submit.disabled = find('[type=reset]').disabled = true;
  notice.textContent = 'Reading the saved question…';
  try {
    const r = await fetch('/ask-ai/message', { method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ id: Number(select.value), message, history: historyItems.slice(-6) }) });
    const data = await r.json();
    if (r.status === 402) remaining = 0;
    if (!r.ok) throw new Error(data.error);
    remaining = data.remaining;
    add('user', message);
    add('assistant', data.answer);
    promptBox.value = '';
    notice.textContent = 'Used ' + (data.partial ? 'a sample of ' : '') + data.rows + ' rows.';
  } catch (e) { notice.textContent = e.message; }
  finally {
    select.disabled = find('[type=reset]').disabled = false;
    update();
  }
};
load().catch(e => { notice.textContent = e.message; });
