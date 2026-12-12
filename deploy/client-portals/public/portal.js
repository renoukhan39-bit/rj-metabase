const header = document.querySelector("header");
const navigation = document.querySelector("nav");
const frame = document.querySelector("iframe");
const status = document.getElementById("status");

function showMessage(message) {
  frame.removeAttribute("src");
  frame.hidden = true;
  header.hidden = true;
  status.textContent = message;
  status.hidden = false;
}

const expired = "This portal link is invalid or has expired. Reopen the portal in your client application.";

async function openPortal() {
  const ticket = location.hash.slice(1);
  if (!ticket) return showMessage(expired);

  const slug = location.pathname.split("/").pop();
  const response = await fetch(`/api/${slug}/dashboards`, {
    headers: { Authorization: `Bearer ${ticket}` },
    credentials: "omit",
    redirect: "error",
  });
  if (response.status === 401) return showMessage(expired);
  if (!response.ok) throw new Error("Portal unavailable");
  const { name, accent, dashboards, expires } = await response.json();
  const remaining = expires * 1000 - Date.now();
  if (remaining <= 0) return showMessage(expired);

  document.documentElement.style.setProperty("--accent", accent);
  document.getElementById("client").textContent = name;
  document.title = name;
  const buttons = dashboards.map((dashboard) => {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = dashboard.name;
    button.addEventListener("click", () => {
      if (Date.now() >= expires * 1000) return showMessage(expired);
      if (button.getAttribute("aria-current") === "page") return;
      for (const other of buttons) other.removeAttribute("aria-current");
      button.setAttribute("aria-current", "page");
      frame.title = dashboard.name;
      frame.src = dashboard.url;
    });
    return button;
  });
  navigation.replaceChildren(...buttons);
  header.hidden = false;
  status.hidden = true;
  frame.hidden = false;
  buttons[0].click();
  setTimeout(() => showMessage(expired), remaining);
}

openPortal().catch(() => showMessage("Unable to load the portal. Reload this page to try again."));
