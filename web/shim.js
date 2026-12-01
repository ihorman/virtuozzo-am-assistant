/* Standalone UI shim: emulate the extension APIs the shared engine uses,
 * backed by localStorage + direct fetch. The engine (engine.js) runs
 * unmodified in both the side panel and this app. */
(function () {
  "use strict";

  window.chrome = window.chrome || {};

  const LS = window.localStorage;

  function lsGet(key) {
    try { return JSON.parse(LS.getItem("vap." + key) || "null"); }
    catch (_err) { return null; }
  }
  function lsSet(key, value) {
    LS.setItem("vap." + key, JSON.stringify(value));
  }

  /* The app may live at /, /am-assistant/ or /am-dev/ - API paths follow. */
  const API_BASE = window.location.pathname.replace(/\/ui\/?$/, "");

  const DEFAULTS = {
    agentUrl: API_BASE,           /* e.g. "/am-dev" or "" at root */
    panelHost: "https://app.vhc.virtuozzo.com",
  };

  function normalizeQuery(keys) {
    if (keys == null) return Object.keys(DEFAULTS).concat(["sessionToken"]);
    if (typeof keys === "string") return [keys];
    return keys;
  }

  function storageArea(scope) {
    return {
      async get(keys) {
        const out = {};
        for (const k of normalizeQuery(keys)) {
          let v = lsGet(k);
          if (v == null && k in DEFAULTS) v = DEFAULTS[k];
          out[k] = v == null ? undefined : v;
        }
        return out;
      },
      async set(obj) {
        for (const [k, v] of Object.entries(obj)) lsSet(k, v);
      },
      async remove(keys) {
        for (const k of normalizeQuery(keys)) LS.removeItem("vap." + k);
      },
    };
  }

  chrome.storage = { sync: storageArea("sync"), local: storageArea("local"), session: storageArea("session"), managed: storageArea("managed") };

  /* ---- fetch-proxy port: the engine streams SSE through the background ---- */

  function connectPort() {
    const listeners = { message: [], disconnect: [] };
    const port = {
      name: "fetch-proxy",
      onMessage: { addListener(fn) { listeners.message.push(fn); } },
      onDisconnect: { addListener(fn) { listeners.disconnect.push(fn); } },
      disconnect() { /* nothing to clean up */ },
      postMessage(req) {
        runFetch(req, listeners);
      },
    };
    return port;
  }

  async function runFetch(req, listeners) {
    const emit = (msg) => listeners.message.forEach((fn) => fn(msg));
    try {
      const local = storageArea("local");
      const sync = storageArea("sync");
      const { sessionToken } = await local.get("sessionToken");
      const { panelHost } = await sync.get("panelHost");
      const headers = Object.assign({}, req.headers || {});
      if (panelHost) headers["X-Jelastic-Host"] = panelHost;
      if (sessionToken) headers["X-Jelastic-Session"] = sessionToken;

      const response = await fetch(req.url, {
        method: req.method || "GET",
        headers,
        body: req.body,
      });

      const flat = {};
      response.headers.forEach((v, k) => { flat[k] = v; });
      emit({ id: req.id, type: "headers", headers: flat, status: response.status });

      if (!response.body) {
        emit({ id: req.id, type: "chunk", text: await response.text() });
        emit({ id: req.id, type: "end", status: response.status });
        return;
      }
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        emit({ id: req.id, type: "chunk", text: decoder.decode(value, { stream: true }) });
      }
      emit({ id: req.id, type: "end", status: response.status });
    } catch (err) {
      emit({
        id: req.id,
        type: "error",
        message: String(err && err.message ? err.message : err),
      });
    }
  }

  chrome.runtime = {
    connect() { return connectPort(); },
    openOptionsPage() {
      if (typeof window.__vapOpenSettings === "function") window.__vapOpenSettings();
    },
    getURL(path) { return "/" + String(path || "").replace(/^\//, ""); },
    sendMessage(_msg, cb) { if (cb) cb({ ok: false }); },
    onMessage: { addListener() { /* engine's dock relay - not used here */ } },
  };

  chrome.windows = {
    getCurrent(cb) { if (cb) cb({ id: 0, type: "normal" }); },
  };
  chrome.sidePanel = { close() { /* nothing to close in the app */ } };
})();
