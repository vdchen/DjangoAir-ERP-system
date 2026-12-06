const GIS_SCRIPT_SRC = "https://accounts.google.com/gsi/client";

let gsiScriptPromise = null;
let activeCredentialHandler = null;

export function loadGoogleIdentityScript() {
  if (typeof window === "undefined") {
    return Promise.reject(new Error("Browser window is unavailable."));
  }
  if (window.google?.accounts?.id) {
    return Promise.resolve(window.google.accounts.id);
  }
  if (gsiScriptPromise) {
    return gsiScriptPromise;
  }

  gsiScriptPromise = new Promise((resolve, reject) => {
    const existing = document.querySelector(`script[src="${GIS_SCRIPT_SRC}"]`);
    const onLoad = () => {
      if (window.google?.accounts?.id) {
        resolve(window.google.accounts.id);
      } else {
        gsiScriptPromise = null;
        reject(new Error("Google Identity Services loaded without accounts.id."));
      }
    };
    const onError = () => {
      gsiScriptPromise = null;
      reject(new Error("Unable to load Google Sign-In script."));
    };

    if (existing) {
      existing.addEventListener("load", onLoad, { once: true });
      existing.addEventListener("error", onError, { once: true });
      return;
    }

    const script = document.createElement("script");
    script.src = GIS_SCRIPT_SRC;
    script.async = true;
    script.defer = true;
    script.addEventListener("load", onLoad, { once: true });
    script.addEventListener("error", onError, { once: true });
    document.head.appendChild(script);
  });

  return gsiScriptPromise;
}

export async function renderGoogleSignInButton(
  containerEl,
  { clientId, onCredential, text = "continue_with", size = "large" } = {}
) {
  if (!containerEl || !clientId) {
    return false;
  }
  const googleId = await loadGoogleIdentityScript();
  activeCredentialHandler = typeof onCredential === "function" ? onCredential : null;

  googleId.initialize({
    client_id: clientId,
    ux_mode: "popup",
    callback: (response) => {
      if (response?.credential && activeCredentialHandler) {
        activeCredentialHandler(response.credential);
      }
    },
  });

  containerEl.innerHTML = "";
  const measuredWidth = containerEl.offsetWidth || 320;
  googleId.renderButton(containerEl, {
    theme: "outline",
    size,
    shape: "rectangular",
    text,
    width: Math.max(220, Math.min(measuredWidth, 400)),
  });
  return true;
}
