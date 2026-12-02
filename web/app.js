/* Standalone shell behaviour: settings modal, environment rail, new chat.
 * The chat itself is the shared engine (engine.js) behind a chrome-API shim. */
(function () {
  "use strict";

  const $ = (sel) => document.querySelector(sel);

  /* ---------- platform settings modal ---------- */

  const modal = $("#settings-modal");
  const setPlatform = $("#set-platform");
  const setToken = $("#set-token");

  async function openSettings() {
    const { sessionToken } = await chrome.storage.local.get("sessionToken");
    const { panelHost } = await chrome.storage.sync.get("panelHost");
    setPlatform.value = panelHost || "";
    setToken.value = sessionToken || "";
    modal.hidden = false;
    setPlatform.focus();
  }

  async function saveSettings() {
    const platform = setPlatform.value.trim().replace(/\/+$/, "");
    const token = setToken.value.trim();
    if (platform) await chrome.storage.sync.set({ panelHost: platform });
    if (token) await chrome.storage.local.set({ sessionToken: token });
    modal.hidden = true;
    refreshEnvs();
    updateHostLabel();
  }

  window.__vapOpenSettings = openSettings;
  $("#btn-rail-settings").addEventListener("click", openSettings);
  $("#set-save").addEventListener("click", saveSettings);
  $("#set-cancel").addEventListener("click", () => { modal.hidden = true; });

  /* ---------- SSO: the session comes from the browser, never by hand ---- */

  function b64url(bytes) {
    return btoa(String.fromCharCode(...new Uint8Array(bytes)))
      .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }

  async function ssoLogin() {
    const platform = (setPlatform.value.trim() ||
                      "https://app.vhc.virtuozzo.com").replace(/\/+$/, "");
    const redirectUri = window.location.origin + window.location.pathname;
    const verifier = b64url(crypto.getRandomValues(new Uint8Array(32)));
    const challenge = b64url(await crypto.subtle.digest(
      "SHA-256", new TextEncoder().encode(verifier)));
    const state = b64url(crypto.getRandomValues(new Uint8Array(16)));
    sessionStorage.setItem("vap.sso", JSON.stringify(
      { verifier, state, platform, redirectUri }));
    const auth = "https://auth.vhc.virtuozzo.com/realms/platform" +
                 "/protocol/openid-connect/auth";
    const qs = new URLSearchParams({
      client_id: "platform-public-client",
      redirect_uri: redirectUri,
      response_type: "code",
      scope: "openid",
      state: state,
      code_challenge: challenge,
      code_challenge_method: "S256",
    });
    window.location.href = auth + "?" + qs.toString();
  }

  $("#set-sso").addEventListener("click", ssoLogin);

  async function handleSsoCallback() {
    const params = new URLSearchParams(window.location.search);
    let saved = null;
    try { saved = JSON.parse(sessionStorage.getItem("vap.sso") || "null"); }
    catch (_err) { saved = null; }
    if (!params.get("code") || !saved || params.get("state") !== saved.state) {
      return false;
    }
    sessionStorage.removeItem("vap.sso");
    const base = window.location.pathname.replace(/\/ui\/?$/, "");
    try {
      const response = await fetch(base + "/api/session/exchange", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          code: params.get("code"),
          code_verifier: saved.verifier,
          redirect_uri: saved.redirectUri,
          host: saved.platform,
        }),
      });
      const data = await response.json();
      if (data.session) {
        await chrome.storage.local.set({ sessionToken: data.session });
        await chrome.storage.sync.set({ panelHost: saved.platform });
        history.replaceState(null, "", window.location.pathname);
        return true;
      }
      window.alert("Sign-in failed: " + (data.message || "unknown error"));
    } catch (_err) {
      window.alert("Sign-in failed: the assistant service is unreachable");
    }
    return false;
  }
  modal.addEventListener("click", (event) => {
    if (event.target === modal) modal.hidden = true;
  });

  /* ---------- top bar label ---------- */

  async function updateHostLabel() {
    const { panelHost } = await chrome.storage.sync.get("panelHost");
    const label = $("#host-label");
    if (panelHost) {
      try {
        label.textContent = new URL(panelHost).hostname;
        label.title = panelHost;
      } catch (_err) { /* keep default */ }
    }
  }

  /* ---------- environment rail ---------- */

  async function authHeaders() {
    const { sessionToken } = await chrome.storage.local.get("sessionToken");
    const { panelHost } = await chrome.storage.sync.get("panelHost");
    const headers = {};
    if (panelHost) headers["X-Jelastic-Host"] = panelHost;
    if (sessionToken) headers["X-Jelastic-Session"] = sessionToken;
    return headers;
  }

  function envNameOf(env) {
    return String(env.env_name || env.envName || env.name ||
                  env.shortdomain || env.domain || "").trim();
  }

  function envStatusOf(env) {
    const raw = String(env.status || env.statusName || "").toLowerCase();
    const running = raw.includes("run") || raw === "1" || raw === "normal" ||
                    raw === "true";
    return running ? "on" : "off";
  }

  function renderEnvs(payload) {
    const box = $("#rail-envs");
    const list = (payload && (payload.environments || payload.envs)) || [];
    if (!list.length) {
      box.innerHTML = '<div class="rail-empty">No environments yet</div>';
      return;
    }
    box.innerHTML = "";
    for (const env of list) {
      const name = envNameOf(env);
      if (!name) continue;
      const row = document.createElement("div");
      row.className = "env-row";
      row.title = (env.domain ? env.domain + "\n" : "") + "Click to ask about it";
      const status = envStatusOf(env);
      row.innerHTML =
        `<span class="status-dot ${status === "on" ? "" : "muted"}"></span>` +
        `<span class="env-name"></span>` +
        `<span class="env-badge ${status === "on" ? "on" : "off"}">` +
        (status === "on" ? "running" : "sleeping") + `</span>`;
      row.querySelector(".env-name").textContent = name;
      row.addEventListener("click", () => askAbout(name));
      box.appendChild(row);
    }
  }

  async function refreshEnvs() {
    const box = $("#rail-envs");
    try {
      const base = window.location.pathname.replace(/\/ui\/?$/, "");
      const response = await fetch(base + "/api/envs", { headers: await authHeaders() });
      if (!response.ok) {
        box.innerHTML = '<div class="rail-empty">Sign in to see environments</div>';
        return;
      }
      renderEnvs(await response.json());
    } catch (_err) {
      box.innerHTML = '<div class="rail-empty">Platform unreachable</div>';
    }
  }

  function askAbout(name) {
    const input = $("#input");
    input.value = `Tell me about ${name}`;
    input.dispatchEvent(new Event("input"));
    $("#send").click();
    input.focus();
  }

  /* ---------- new conversation ---------- */

  $("#btn-newchat").addEventListener("click", () => {
    try { sessionStorage.removeItem("vap.conv"); } catch (_err) { /* ignore */ }
    window.location.reload();
  });

  /* ---------- compact widget popup window ---------- */

  $("#btn-widget").addEventListener("click", () => {
    window.open("/ui/?widget=1", "vam-widget",
                "popup=yes,width=460,height=780,resizable=yes");
  });

  /* ---------- boot ---------- */

  (async function boot() {
    /* widget mode: compact popup window (opened via "Open as widget") */
    if (new URLSearchParams(window.location.search).get("widget") === "1") {
      document.body.classList.add("widget");
      document.title = "Assistant";
    }
    await updateHostLabel();
    const signedIn = await handleSsoCallback();
    const { sessionToken } = await chrome.storage.local.get("sessionToken");
    if (!sessionToken && !signedIn) {
      openSettings();
    } else {
      refreshEnvs();
      setInterval(refreshEnvs, 45000);
    }
  })();
})();
