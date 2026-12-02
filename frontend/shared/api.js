const API_BASE = "/api/v1";

export function generateIdempotencyKey() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `da-${Date.now()}-${Math.random().toString(16).slice(2, 14)}`;
}

export function createApiClient(tokenStorageKey) {
  const refreshStorageKey = `${tokenStorageKey}_refresh`;
  let refreshInFlight = null;

  function getToken() {
    return window.localStorage.getItem(tokenStorageKey);
  }

  function getRefreshToken() {
    return window.localStorage.getItem(refreshStorageKey);
  }

  function setToken(token) {
    if (token) {
      window.localStorage.setItem(tokenStorageKey, token);
    } else {
      window.localStorage.removeItem(tokenStorageKey);
      window.localStorage.removeItem(refreshStorageKey);
    }
  }

  function setRefreshToken(token) {
    if (token) {
      window.localStorage.setItem(refreshStorageKey, token);
    } else {
      window.localStorage.removeItem(refreshStorageKey);
    }
  }

  function setTokens({ access, refresh } = {}) {
    if (access) {
      window.localStorage.setItem(tokenStorageKey, access);
    }
    if (refresh) {
      window.localStorage.setItem(refreshStorageKey, refresh);
    }
  }

  function clearTokens() {
    window.localStorage.removeItem(tokenStorageKey);
    window.localStorage.removeItem(refreshStorageKey);
  }

  async function tryRefreshAccessToken() {
    const refresh = getRefreshToken();
    if (!refresh) return false;
    if (refreshInFlight) return refreshInFlight;

    refreshInFlight = (async () => {
      try {
        const res = await fetch(`${API_BASE}/auth/refresh/`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ refresh }),
        });
        if (!res.ok) {
          clearTokens();
          return false;
        }
        const data = await res.json().catch(() => ({}));
        if (!data.access) {
          clearTokens();
          return false;
        }
        setTokens({ access: data.access, refresh: data.refresh || refresh });
        return true;
      } catch {
        clearTokens();
        return false;
      } finally {
        refreshInFlight = null;
      }
    })();

    return refreshInFlight;
  }

  async function request(
    path,
    { method = "GET", body = null, idempotencyKey = null, headers: extraHeaders = {}, _retried = false } = {}
  ) {
    const headers = { "Content-Type": "application/json", ...extraHeaders };
    const token = getToken();
    if (token) {
      headers.Authorization = `Bearer ${token}`;
    }
    if (idempotencyKey) {
      headers["Idempotency-Key"] = idempotencyKey;
    }

    const res = await fetch(`${API_BASE}${path}`, {
      method,
      headers,
      body: body !== null ? JSON.stringify(body) : null,
    });

    if (
      res.status === 401 &&
      !_retried &&
      getRefreshToken() &&
      !path.startsWith("/auth/refresh/") &&
      !path.startsWith("/auth/login/") &&
      !path.startsWith("/auth/logout/")
    ) {
      const refreshed = await tryRefreshAccessToken();
      if (refreshed) {
        return request(path, {
          method,
          body,
          idempotencyKey,
          headers: extraHeaders,
          _retried: true,
        });
      }
    }

    if (res.status === 204 || res.status === 205) {
      return null;
    }

    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const msg =
        data.detail ||
        Object.values(data)
          .flat()
          .join(" ") ||
        `Request failed (${res.status})`;
      const err = new Error(msg);
      err.status = res.status;
      err.payload = data;
      throw err;
    }
    return data;
  }

  async function logout() {
    const refresh = getRefreshToken();
    const token = getToken();
    try {
      if (refresh && token) {
        await fetch(`${API_BASE}/auth/logout/`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Authorization: `Bearer ${token}`,
          },
          body: JSON.stringify({ refresh }),
        });
      }
    } catch {
      // Best-effort server-side blacklist revocation
    } finally {
      clearTokens();
    }
  }

  async function downloadBlob(path, filename) {
    const headers = {};
    const token = getToken();
    if (token) {
      headers.Authorization = `Bearer ${token}`;
    }
    const res = await fetch(`${API_BASE}${path}`, { method: "GET", headers });
    if (!res.ok) {
      throw new Error(`Download failed (${res.status})`);
    }
    const blob = await res.blob();
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.URL.revokeObjectURL(url);
  }

  return {
    getToken,
    getRefreshToken,
    setToken,
    setRefreshToken,
    setTokens,
    clearTokens,
    request,
    logout,
    downloadBlob,
  };
}

export function formatDateTime(isoStr) {
  if (!isoStr) return "—";
  const dt = new Date(isoStr);
  return dt.toLocaleString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

export function defaultOffsetDate(daysOffset = 1) {
  const d = new Date();
  d.setUTCDate(d.getUTCDate() + daysOffset);
  return d.toISOString().slice(0, 10);
}

export function defaultTomorrowDate() {
  return defaultOffsetDate(1);
}
