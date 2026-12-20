(() => {
  const FEATURES = {};
  let activeTab = null;
  const el = (id) => document.getElementById(id);

  function setBanner(kind, message) {
    const banner = el("statusBanner");
    if (!message) {
      banner.className = "banner hidden";
      banner.textContent = "";
      return;
    }
    banner.className = `banner ${kind}`;
    banner.textContent = message;
  }

  function setInspector(data) {
    el("inspectorOut").textContent = JSON.stringify(data, null, 2);
  }

  function authHeaders(extra = {}) {
    const key = el("apiKeyInput").value.trim();
    const headers = { "Content-Type": "application/json", ...extra };
    if (key) headers["X-API-Key"] = key;
    return headers;
  }

  function renderForm() {
    const cfg = FEATURES[activeTab];
    if (!cfg) return;
    el("formTitle").textContent = cfg.title;
    el("endpointPill").textContent = cfg.endpoint;
    const container = el("formFields");
    container.innerHTML = "";
    for (const field of cfg.fields || []) {
      const wrap = document.createElement("div");
      wrap.className = "field";
      const label = document.createElement("label");
      label.setAttribute("for", `field-${field.name}`);
      label.textContent = field.label;
      wrap.appendChild(label);
      const input = document.createElement("input");
      input.type = field.type === "number" ? "number" : "text";
      input.id = `field-${field.name}`;
      input.name = field.name;
      input.value = field.default ?? "";
      wrap.appendChild(input);
      container.appendChild(wrap);
    }
  }

  async function refreshList() {
    const cfg = FEATURES[activeTab];
    if (!cfg) return;
    setBanner("loading", `Loading ${cfg.endpoint}...`);
    try {
      const res = await fetch(cfg.endpoint, { headers: authHeaders() });
      const data = await res.json();
      setInspector(data);
      if (!res.ok) {
        setBanner("error", `Error ${res.status}: ${data.error || "Request failed"}`);
        return;
      }
      const items = data.items || [];
      el("recordCount").textContent = `${items.length} records`;
      const tbody = el("recordsBody");
      tbody.innerHTML = "";
      if (items.length === 0) {
        el("recordsTableWrap").classList.add("hidden");
        el("stateView").classList.remove("hidden");
        el("stateView").textContent = "No records persisted for this tenant yet.";
      } else {
        el("stateView").classList.add("hidden");
        el("recordsTableWrap").classList.remove("hidden");
        for (const item of items) {
          const tr = document.createElement("tr");
          tr.innerHTML = `<td>${item.id}</td><td>${item.status || "ACTIVE"}</td><td>v${item.version ?? 1}</td><td><button class="btn ghost" data-del="${item.id}">Delete</button></td>`;
          tbody.appendChild(tr);
        }
      }
      setBanner("success", `Loaded ${items.length} record(s).`);
    } catch (err) {
      setBanner("error", `Network error: ${err.message}`);
    }
  }

  async function boot() {
    try {
      const h = await fetch("/api/health");
      el("healthBadge").textContent = h.ok ? "Healthy" : "Degraded";
      el("healthBadge").className = `badge ${h.ok ? "ok" : "error"}`;
      const f = await fetch("/api/studio/features");
      const data = await f.json();
      for (const m of data.features || []) {
        FEATURES[m.tab_id] = m;
      }
      const keys = Object.keys(FEATURES);
      if (keys.length > 0) {
        activeTab = keys[0];
        renderForm();
      }
    } catch (err) {
      setBanner("error", `Boot failed: ${err.message}`);
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    el("refreshBtn").addEventListener("click", refreshList);
    el("clearInspectorBtn").addEventListener("click", () => setInspector({}));
    el("featureTabs").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-tab]");
      if (!btn) return;
      activeTab = btn.dataset.tab;
      renderForm();
    });
    boot();
  });
})();
