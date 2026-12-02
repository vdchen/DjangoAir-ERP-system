(function () {
  "use strict";

  const badge = document.getElementById("status-badge");
  const list = document.getElementById("events-list");
  const jwtInput = document.getElementById("jwt-input");
  const flightInput = document.getElementById("flight-input");
  const ticketInput = document.getElementById("ticket-input");
  let socket = null;

  function setStatus(label, variant) {
    badge.className = "badge badge-" + variant;
    badge.textContent = label;
  }

  function getAuthToken() {
    const manual = (jwtInput && jwtInput.value || "").trim();
    if (manual) return manual;
    try {
      return (
        window.localStorage.getItem("djangoair_staff_token") ||
        window.localStorage.getItem("djangoair_customer_token") ||
        ""
      );
    } catch (_err) {
      return "";
    }
  }

  function addEvent(title, payload) {
    const li = document.createElement("li");
    li.className = "event-item";

    const heading = document.createElement("div");
    heading.className = "event-title";
    heading.textContent = String(title);

    const pre = document.createElement("pre");
    pre.className = "event-payload";
    pre.textContent = JSON.stringify(payload, null, 2);

    li.appendChild(heading);
    li.appendChild(pre);
    list.prepend(li);
  }

  async function fetchRecentEvents() {
    const headers = {};
    const token = getAuthToken();
    if (token) {
      headers.Authorization = "Bearer " + token;
    }
    try {
      const resp = await fetch("/mobile-mock/events", { headers: headers });
      const data = await resp.json();
      if (!resp.ok) {
        setStatus("Auth Required (" + resp.status + ")", "warning");
        addEvent("HTTP " + resp.status, data);
        return;
      }
      setStatus("Synced (" + (data.events || []).length + ")", "success");
      list.textContent = "";
      if (!data.events || !data.events.length) {
        addEvent("No recent events", { info: "Trigger a booking, check-in, or boarding action to view live push events." });
        return;
      }
      data.events.forEach(function (ev) {
        addEvent("Event: " + (ev.event || "update"), ev);
      });
    } catch (err) {
      setStatus("Offline", "danger");
      addEvent("Fetch Error", { message: String(err) });
    }
  }

  function connectSocket() {
    if (typeof window.io !== "function") {
      setStatus("HTTP Poll Mode", "secondary");
      return;
    }
    const token = getAuthToken();
    socket = window.io({
      path: "/socket.io",
      auth: token ? { token: token } : {},
    });
    socket.on("connect", function () {
      setStatus("Connected", "success");
    });
    socket.on("disconnect", function () {
      setStatus("Disconnected", "danger");
    });
    socket.on("subscribed", function (data) {
      addEvent("Subscribed to Room", data);
    });
    socket.on("error", function (data) {
      addEvent("Socket Error", data);
    });
    socket.on("flight_event", function (data) {
      addEvent("Event: " + ((data && data.event) || "update"), data);
    });
  }

  document.getElementById("refresh-events-btn").addEventListener("click", fetchRecentEvents);
  document.getElementById("sub-flight-btn").addEventListener("click", function () {
    const val = (flightInput.value || "").trim();
    if (val && socket) {
      socket.emit("subscribe_flight", { flight_number: val });
    } else if (val) {
      addEvent("Flight Filter", { flight_number: val, note: "Click Fetch Recent Events or connect via Socket.IO client." });
    }
  });
  document.getElementById("sub-ticket-btn").addEventListener("click", function () {
    const val = (ticketInput.value || "").trim();
    if (val && socket) {
      socket.emit("subscribe_ticket", { ticket_code: val });
    } else if (val) {
      addEvent("Ticket Filter", { ticket_code: val, note: "Requires authenticated Socket.IO session in production." });
    }
  });

  connectSocket();
  fetchRecentEvents();
})();
