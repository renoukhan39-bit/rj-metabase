'use strict';
document.querySelectorAll('button[data-provider]').forEach(button => {
  button.addEventListener('click', async () => {
    const status = document.querySelector('[role="status"]');
    button.disabled = true;
    status.textContent = 'Opening secure checkout…';
    try {
      const result = await fetch('/api/checkout', { method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-RJ-Checkout': '1' },
        body: JSON.stringify({ provider: button.dataset.provider, plan: button.dataset.plan }) });
      const data = await result.json();
      if (!result.ok) status.textContent = data.error;
      else location.assign(data.url);
    } catch {
      status.textContent = 'Unable to reach checkout. Try again later.';
    } finally {
      button.disabled = false;
    }
  });
});
if (new URLSearchParams(location.search).get('result') === 'sent') {
  document.querySelector('[role="status"]').textContent = 'Checkout received. Your plan updates after provider confirmation.';
}
