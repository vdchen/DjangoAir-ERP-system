(function () {
  "use strict";

  const countEl = document.getElementById("count");
  const container = document.getElementById("events-container");
  const tokenInput = document.getElementById("token-input");

  function getAuthHeaders() {
    let token = (tokenInput && tokenInput.value || "").trim();
    if (!token) {
      try {
        token = window.localStorage.getItem("djangoair_staff_token") || "";
      } catch (_err) {
        token = "";
      }
    }
    return token ? { Authorization: "Bearer " + token } : {};
  }

  function renderNotice(text) {
    container.textContent = "";
    const div = document.createElement("div");
    div.className = "event-item muted";
    div.textContent = text;
    container.appendChild(div);
  }

  function renderEvents(events) {
    container.textContent = "";
    if (!events || !events.length) {
      renderNotice("No webhook events received yet. Book a flight, check in, or board a passenger to see live deliveries.");
      return;
    }

    events.forEach(function (ev) {
      const item = document.createElement("div");
      item.className = "event-item";

      const meta = document.createElement("div");
      meta.className = "event-meta";

      const badge = document.createElement("span");
      badge.className = "badge badge-success";
      badge.textContent = "HMAC Verified";

      const title = document.createElement("strong");
      title.textContent = String(ev.event || "unknown");

      const ts = document.createElement("small");
      ts.className = "muted";
      ts.textContent = String(ev.received_at || "");

      meta.appendChild(badge);
      meta.appendChild(title);
      meta.appendChild(ts);

      const pre = document.createElement("pre");
      pre.className = "event-payload";
      pre.textContent = JSON.stringify(ev.payload, null, 2);

      item.appendChild(meta);
      item.appendChild(pre);
      container.appendChild(item);
    });
  }

  async function loadEvents() {
    try {
      const res = await fetch("/mock-webhook/events", { headers: getAuthHeaders() });
      const data = await res.json();
      if (!res.ok) {
        countEl.textContent = "0";
        renderNotice("Authentication required (" + res.status + "): " + (data.error || "Sign in as staff."));
        return;
      }
      countEl.textContent = String(data.count || 0);
      renderEvents(data.events || []);
    } catch (err) {
      renderNotice("Failed to load webhook deliveries: " + String(err));
    }
  }

  async function clearEvents() {
    try {
      await fetch("/mock-webhook/events", {
        method: "DELETE",
        headers: getAuthHeaders(),
      });
    } finally {
      loadEvents();
    }
  }

  document.getElementById("refresh-btn").addEventListener("click", loadEvents);
  document.getElementById("clear-btn").addEventListener("click", clearEvents);
  loadEvents();
  window.setInterval(loadEvents, 5000);
})();
