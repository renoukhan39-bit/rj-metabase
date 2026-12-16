'use strict';
const find = selector => document.querySelector(selector);
const files = find('#files'), sheets = find('#sheets'), drop = find('.drop'), picker = find('[type=file]');
const destination = find('#destination'), notice = find('[role=status]'), imports = find('#imports');

async function api(path, body = {}) {
  const response = await fetch('/data-sync/api/' + path, { method: 'POST',
    headers: { 'X-RJ-Sync': '1' }, body: body instanceof File ? body : JSON.stringify(body) });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  return result;
}
async function run(action, onFailure) {
  const controls = document.querySelectorAll('button:enabled, #imports select:enabled');
  controls.forEach(control => { control.disabled = true; });
  notice.textContent = 'Working…';
  try {
    const result = await action();
    notice.textContent = result.rows ? 'Imported ' + result.rows + ' rows.' : 'Schedule saved.';
    try { await list(); }
    catch { notice.textContent += ' Reload this page to see the updated imports.'; }
  } catch (error) {
    if (onFailure) onFailure();
    notice.textContent = error.message;
  } finally { controls.forEach(control => { control.disabled = false; }); }
}
function element(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}
async function list() {
  const { items, connectors } = await api('list');
  const apps = find('#apps');
  apps.replaceChildren();
  for (const provider of connectors) {
    const connected = items.some(item => item.kind === provider.kind);
    const box = element('article', '');
    box.append(element('strong', provider.name));
    if (provider.ready) {
      const connect = element('button', connected ? 'Refresh ' + provider.name : 'Connect ' + provider.name);
      connect.onclick = () => run(() => api('connect', { kind: provider.kind }));
      box.append(connect);
    } else {
      box.append(element('p', 'Check credentials and account settings in the workspace sync configuration.'));
    }
    apps.append(box);
  }
  destination.replaceChildren(new Option('New table', ''));
  imports.replaceChildren();
  if (!items.length) imports.append(element('p', 'No tables imported yet.'));
  for (const item of items) {
    const row = element('article', '');
    row.append(element('strong', item.name), element('p', item.kind + ' · Model #' + item.model + ' · ' +
      item.total + ' rows · Updated ' + new Date(item.updated * 1000).toLocaleString()));
    if (item.error) row.append(element('p', item.error));
    if (item.kind === 'file') destination.add(new Option('Replace ' + item.name + ' (#' + item.id + ')', item.id));
    else {
      const provider = connectors.find(entry => entry.kind === item.kind);
      if (!provider) {
        const refresh = element('button', 'Refresh now');
        refresh.onclick = () => run(() => api('refresh', { id: item.id }));
        row.append(refresh);
      }
      const schedule = sheets.elements.interval.cloneNode(true);
      schedule.setAttribute('aria-label', 'Refresh schedule for ' + item.name);
      schedule.value = String(item.interval);
      schedule.onchange = () => run(
        () => api('schedule', { id: item.id, interval: Number(schedule.value) }),
        () => { schedule.value = String(item.interval); },
      );
      row.append(schedule);
    }
    imports.append(row);
  }
}
drop.ondragover = event => { event.preventDefault(); drop.classList.add('active'); };
drop.ondragleave = () => drop.classList.remove('active');
drop.ondrop = event => {
  event.preventDefault();
  drop.classList.remove('active');
  if (event.dataTransfer.files.length !== 1) { notice.textContent = 'Choose one file at a time.'; return; }
  picker.files = event.dataTransfer.files;
};
files.onsubmit = event => {
  event.preventDefault();
  const file = picker.files[0];
  if (file.size > 12582912) { notice.textContent = 'Maximum upload size is 12 MiB.'; return; }
  if (destination.value && !confirm('Replace all rows in the selected table?')) return;
  const params = new URLSearchParams({ name: file.name.replace(/\.[^.]+$/, ''), ext: file.name.split('.').pop().toLowerCase(), id: destination.value });
  run(() => api('file?' + params, file));
};
sheets.onsubmit = event => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(sheets));
  data.interval = Number(data.interval);
  run(() => api('sheets', data));
};
list().catch(error => { notice.textContent = error.message; });
