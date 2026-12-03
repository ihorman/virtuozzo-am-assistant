/* Virtuozzo Application Management Assistant — content script: FAB "AI Assistant" + env context capture.
 *
 * Runs on any http(s) page but only renders on detected dashboard pages:
 *   - <meta name="vap-dashboard"> (mock dashboard / any host page opt-in)
 *   - window.jelastic global (Jelastic dashboard marker)
 *   - <body data-jelastic> or title containing "Jelastic"
 *   - hostname matches the configured panel host
 *
 * The FAB lives in an open shadow root so page CSS cannot break it.
 */
"use strict";

(() => {
  const HOST_ID = "vap-copilot-fab-root";
  if (document.getElementById(HOST_ID)) return;

  /* ---------------- detection ---------------- */

  function isDashboard() {
    if (document.querySelector('meta[name="vap-dashboard"]')) return true;
    if (document.querySelector("[data-jelastic], #jelastic-dashboard")) return true;
    if (typeof window.jelastic !== "undefined") return true;
    /* VHC / VAP family: the CMP SPA config and the dashboard's own params
     * script (global/GParams.js) — the real stands expose these instead of
     * any jelastic global (title is often just "Loading..."). */
    if (window.App && (window.App.APP_API_URL || window.App.APP_PLATFORM_URL)) {
      return true;
    }
    if (document.querySelector('script[src*="GParams.js"]')) return true;
    const hay = (document.title || "") + " " +
      (document.body && document.body.className || "") + " " +
      (document.documentElement && document.documentElement.className || "");
    if (/jelastic|virtuozzo application (manager|platform|management)|application manager/i.test(hay)) {
      return true;
    }
    return false;
  }

  function isPanelHost() {
    return new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage({ type: "get-settings" }, (reply) => {
          const host = reply && reply.settings && reply.settings.panelHost;
          resolve(Boolean(host) && location.href.startsWith(host));
        });
      } catch (_err) {
        resolve(false);
      }
    });
  }

  /* ---------------- context capture ---------------- */

  /** Sample the dashboard's ACTUALLY PAINTED background so the side panel can
   *  continue it seamlessly (DESIGN.md: the panel must not differ from the
   *  dashboard background). Many dashboards (Jelastic/VHC included) paint the
   *  background on a wrapper <div>, not on body/html — so walk the element
   *  stack at several viewport points and take the dominant non-transparent
   *  color; fall back to <meta name="theme-color">. Returns
   *  {color, image, light}. */
  function sampleTheme() {
    try {
      const points = [
        [window.innerWidth * 0.5, window.innerHeight * 0.08],
        [window.innerWidth * 0.5, window.innerHeight * 0.5],
        [window.innerWidth * 0.08, window.innerHeight * 0.85],
        [window.innerWidth * 0.9, window.innerHeight * 0.85],
      ];
      const counts = new Map();
      let image = null;
      for (const [x, y] of points) {
        let stack = [];
        if (document.elementsFromPoint) {
          stack = document.elementsFromPoint(x, y);
        }
        stack = stack.concat([document.body, document.documentElement]);
        /* The page background is the OUTERMOST (bottom-most) full-bleed
         * painted layer: cards/headers are painted too but never cover
         * >=80% of the viewport (skipped), wrapper-div backgrounds (the
         * Jelastic/VHC case) are found, and loading-splash overlays ABOVE
         * the real background are deliberately skipped. */
        for (let i = stack.length - 1; i >= 0; i--) {
          const el = stack[i];
          if (!el || el.nodeType !== 1) continue;
          const cs = getComputedStyle(el);
          const bg = cs.backgroundColor;
          if (!bg || /rgba\(0,\s*0,\s*0,\s*0\)|transparent/.test(bg)) continue;
          const rect = el.getBoundingClientRect();
          const fullBleed =
            rect.width >= window.innerWidth * 0.8 &&
            rect.height >= window.innerHeight * 0.8;
          if (!fullBleed) continue;
          counts.set(bg, (counts.get(bg) || 0) + 1);
          if (!image && cs.backgroundImage && cs.backgroundImage !== "none") {
            image = cs.backgroundImage;
          }
          break;
        }
      }
      let color = null;
      let best = 0;
      for (const [c, n] of counts) {
        if (n > best) { best = n; color = c; }
      }
      if (!color) {
        const meta = document.querySelector('meta[name="theme-color"]');
        if (meta && meta.content) color = meta.content;
      }
      const m = String(color || "").match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/);
      let light = false;
      if (m) {
        const chan = [Number(m[1]), Number(m[2]), Number(m[3])].map((v) => {
          const s = v / 255;
          return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
        });
        light = 0.2126 * chan[0] + 0.7152 * chan[1] + 0.0722 * chan[2] > 0.4;
      }
      return color ? { color, image, light } : null;
    } catch (_err) {
      return null;
    }
  }

  function captureContext() {
    const url = new URL(location.href);
    let envName =
      url.searchParams.get("env") ||
      url.searchParams.get("envName") ||
      (location.pathname.match(/\/env\/([^/]+)/) || [])[1] ||
      null;

    const domEnv = document.querySelector(
      "[data-env-name], .env-name, #env-name, .environment-name"
    );
    if (!envName && domEnv) envName = (domEnv.textContent || "").trim() || null;

    let page = "dashboard";
    if (/marketplace/i.test(location.href)) page = "marketplace";
    else if (envName) page = "env";

    return { envName, page, url: location.href, theme: sampleTheme() };
  }

  function scanPageToken() {
    /* VHC 8.x keeps the live session behind App.Auth.getSession(); older
       Jelastic mirrors it into page storage or a jcsession cookie. Try all,
       best-effort — a wrong guess just falls through to the next source. */
    try {
      const holder = window.App && window.App.Auth;
      if (holder && typeof holder.getSession === "function") {
        const session = holder.getSession();
        if (typeof session === "string" && session.length > 8) return session;
      }
    } catch (_err) {
      /* App not ready yet — fall through */
    }
    try {
      for (const storage of [window.sessionStorage, window.localStorage]) {
        for (let i = 0; i < storage.length; i++) {
          const key = storage.key(i);
          if (/session|token|jelastic/i.test(key)) {
            const value = storage.getItem(key);
            if (value && value.length > 8 && !/[{}]/.test(value.slice(0, 2))) return value;
          }
        }
      }
    } catch (_err) {
      /* cross-origin storage access denied — fine */
    }
    try {
      const match = (document.cookie || "").match(/(?:jcsession|session)=([^;]+)/i);
      if (match && match[1] && match[1].length > 8) return match[1];
    } catch (_err) {
      /* fine */
    }
    return null;
  }

  /* ---------------- FAB ---------------- */

  const ICON_SPARKLE = `
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" aria-hidden="true">
      <path d="M12 2l2.2 6.1L20 10.3l-5.8 2.2L12 18.6l-2.2-6.1L4 10.3l5.8-2.2L12 2z"
            fill="white"/>
      <circle cx="19.2" cy="18.8" r="1.7" fill="white" opacity="0.85"/>
      <circle cx="5.2" cy="18.2" r="1.1" fill="white" opacity="0.7"/>
    </svg>`;

  function injectFab() {
    if (document.getElementById(HOST_ID)) return null;   // another copy won the race
    const host = document.createElement("div");
    host.id = HOST_ID;
    const shadow = host.attachShadow({ mode: "open" });

    const style = document.createElement("style");
    style.textContent = `
      :host { all: initial; }
      .fab {
        position: fixed;
        right: 20px;
        bottom: 20px;
        z-index: 2147483646;
        display: inline-flex;
        align-items: center;
        gap: 8px;
        padding: 11px 18px 11px 14px;
        border: 1px solid rgba(255, 255, 255, 0.16);
        border-radius: 999px;
        background: linear-gradient(135deg, #234F95, #3B82F6);
        color: #fff;
        font: 600 13.5px/1 Inter, system-ui, -apple-system, sans-serif;
        letter-spacing: 0.01em;
        cursor: pointer;
        box-shadow: 0 8px 28px rgba(11, 18, 32, 0.45), 0 2px 8px rgba(35, 79, 149, 0.4);
        transition: transform 180ms ease-out, box-shadow 180ms ease-out, filter 180ms ease-out;
        user-select: none;
      }
      .fab:hover {
        transform: translateY(-2px);
        filter: brightness(1.08);
        box-shadow: 0 12px 32px rgba(11, 18, 32, 0.5), 0 4px 12px rgba(35, 79, 149, 0.5);
      }
      .fab:active { transform: translateY(0) scale(0.98); }
      .fab .dot {
        width: 8px; height: 8px; border-radius: 50%;
        background: #7FFFA8;
        box-shadow: 0 0 8px rgba(127, 255, 168, 0.9);
      }
      @media (prefers-reduced-motion: reduce) {
        .fab { transition: none; }
      }
    `;

    const button = document.createElement("button");
    button.className = "fab";
    button.id = "vap-fab";
    button.setAttribute("aria-label", "Open AI Assistant");
    button.innerHTML = `${ICON_SPARKLE}<span>AI Assistant</span><span class="dot" title="connected"></span>`;
    button.addEventListener("click", () => {
      const context = captureContext();
      button.disabled = true;
      try {
        chrome.runtime.sendMessage({ type: "page-context", context });
        const token = scanPageToken();
        if (token) chrome.runtime.sendMessage({ type: "session-token", token });
        openDock().then(() => {
          host.setAttribute("data-opened", "dock");
          setTimeout(() => (button.disabled = false), 800);
        });
      } catch (_err) {
        button.disabled = false;
      }
    });

    shadow.appendChild(style);
    shadow.appendChild(button);
    document.documentElement.appendChild(host);
    return host;
  }

  /* ---------------- right dock ---------------- */

  /* The panel docks INSIDE the page on the RIGHT. Chrome's native side panel
   * side is user-controlled (no API to move it), which opened on the left in
   * some browsers — the in-page dock guarantees placement. */
  const DOCK_ID = "vap-copilot-dock-root";
  const DOCK_MIN_W = 320;
  const DOCK_MAX_W = 720;
  const DOCK_DEFAULT_W = 420;

  /* Measure the dashboard's grid so the panel lines up with it: the top bar
   * height (one horizontal line) and the content gutter (vertical lines). */
  function measureGrid() {
    const grid = { topbarH: null, gutter: null };
    const vw = window.innerWidth;

    let barBottom = 0;
    for (const el of document.body.querySelectorAll("header, nav, div, section")) {
      const rect = el.getBoundingClientRect();
      if (rect.top >= -2 && rect.top <= 6 && rect.height >= 30 &&
          rect.height <= 220 && rect.width >= vw * 0.85) {
        const style = getComputedStyle(el);
        if (style.display !== "none" && style.visibility !== "hidden" &&
            parseFloat(style.opacity || "1") > 0.5 && rect.bottom > barBottom) {
          barBottom = rect.bottom;
        }
      }
    }
    if (barBottom > 0) grid.topbarH = Math.round(barBottom);

    let bestPad = null;
    let bestArea = 0;
    for (const el of document.body.querySelectorAll("main, div, section, table")) {
      const rect = el.getBoundingClientRect();
      if (rect.top >= barBottom - 4 && rect.height >= 40 && rect.width >= vw * 0.5) {
        const area = rect.height * rect.width;
        const style = getComputedStyle(el);
        if (area > bestArea && style.display !== "none" && style.visibility !== "hidden") {
          const pad = parseFloat(style.paddingLeft);
          if (!Number.isNaN(pad) && pad >= 4 && pad <= 64) {
            bestPad = Math.round(pad);
            bestArea = area;
          }
        }
      }
    }
    if (bestPad !== null) grid.gutter = bestPad;
    return grid;
  }

  function pushGrid() {
    const dock = document.getElementById(DOCK_ID);
    const frame = dock && dock.shadowRoot &&
      dock.shadowRoot.querySelector("iframe");
    if (!frame || !frame.contentWindow) return;
    const grid = measureGrid();
    if (grid.topbarH || grid.gutter) {
      try {
        frame.contentWindow.postMessage({ type: "vap-align", grid }, "*");
      } catch (_err) { /* frame not ready */ }
    }
  }

  async function openDock() {
    if (document.getElementById(DOCK_ID)) return null;
    const host = document.createElement("div");
    host.id = DOCK_ID;
    const shadow = host.attachShadow({ mode: "open" });

    const style = document.createElement("style");
    style.textContent = `
      :host { all: initial; }
      .dock {
        position: fixed; top: 0; right: 0; height: 100vh;
        width: var(--vap-dock-w, ${DOCK_DEFAULT_W}px);
        z-index: 2147483646;
        display: flex;
        box-shadow: -12px 0 32px rgba(0, 0, 0, 0.35);
      }
      .dock iframe { flex: 1; border: 0; background: transparent; }
      .handle {
        width: 6px; cursor: ew-resize; background: transparent;
        flex: 0 0 6px;
      }
      .handle:hover { background: rgba(120, 160, 255, 0.35); }
      .close {
        position: absolute; top: 10px; left: -36px;
        width: 28px; height: 28px; border-radius: 8px;
        border: none; cursor: pointer;
        background: rgba(20, 24, 32, 0.85); color: #fff;
        font-size: 14px; line-height: 1;
      }
      .close:hover { background: rgba(52, 72, 120, 0.95); }
    `;

    const dock = document.createElement("div");
    dock.className = "dock";

    const handle = document.createElement("div");
    handle.className = "handle";
    handle.title = "Drag to resize";

    const frame = document.createElement("iframe");
    frame.src = chrome.runtime.getURL("sidepanel/sidepanel.html");
    frame.title = "Virtuozzo Application Management Assistant";
    frame.addEventListener("load", () => {
      pushGrid();
      /* The dashboard is an SPA: its header can settle AFTER the frame
       * loads (user: "выравнивание снова слетело"). Re-measure as the page
       * finishes rendering and whenever it re-renders. */
      for (const delay of [400, 1200, 3000]) {
        setTimeout(pushGrid, delay);
      }
      if (typeof MutationObserver !== "undefined") {
        const observer = new MutationObserver(() => {
          clearTimeout(observer._timer);
          observer._timer = setTimeout(pushGrid, 300);
        });
        observer.observe(document.body, { childList: true, subtree: true });
        setTimeout(() => observer.disconnect(), 30000);
      }
    });

    const close = document.createElement("button");
    close.className = "close";
    close.setAttribute("aria-label", "Close assistant");
    close.textContent = "\u2715";

    dock.appendChild(handle);
    dock.appendChild(frame);
    dock.appendChild(close);
    shadow.appendChild(style);
    shadow.appendChild(dock);
    document.documentElement.appendChild(host);

    let dragging = false;
    handle.addEventListener("mousedown", (event) => {
      dragging = true;
      event.preventDefault();
      const startX = event.clientX;
      const startW = dock.getBoundingClientRect().width;
      const onMove = (moveEvent) => {
        if (!dragging) return;
        const width = Math.min(DOCK_MAX_W,
          Math.max(DOCK_MIN_W, startW + (startX - moveEvent.clientX)));
        dock.style.setProperty("--vap-dock-w", width + "px");
      };
      const onUp = () => {
        dragging = false;
        window.removeEventListener("mousemove", onMove);
        window.removeEventListener("mouseup", onUp);
      };
      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", onUp);
    });

    close.addEventListener("click", () => {
      host.remove();
      try { chrome.storage.local.set({ vapDockOpen: false }); } catch (_err) { /* ignore */ }
    });

    try { chrome.storage.local.set({ vapDockOpen: true }); } catch (_err) { /* ignore */ }

    let resizeTimer = null;
    window.addEventListener("resize", () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(pushGrid, 200);
    });

    return host;
  }

  /* Toolbar action routes through the content script when present so the
   * panel is always the in-page right dock. */
  try {
    chrome.runtime.onMessage.addListener((message, _sender, sendReply) => {
      if (message && message.type === "vap-open-dock") {
        const context = captureContext();
        try {
          chrome.runtime.sendMessage({ type: "page-context", context });
          const token = scanPageToken();
          if (token) chrome.runtime.sendMessage({ type: "session-token", token });
        } catch (_err) { /* extension reloading */ }
        openDock();
        sendReply({ ok: true, via: "dock" });
        return true;
      }
      if (message && message.type === "vap-close-dock") {
        const existing = document.getElementById(DOCK_ID);
        if (existing) existing.remove();
        try { chrome.storage.local.set({ vapDockOpen: false }); } catch (_err) { /* ignore */ }
        sendReply({ ok: true });
        return true;
      }
      return undefined;
    });
  } catch (_err) {
    /* extension reloading */
  }

  /* ---------------- boot ---------------- */

  /* The dock-restore decision (chrome.storage.vapDockOpen -> openDock) is
   * ASYNC and lands after first paint: probing the DOM for the dock root
   * right after load races it — a restored dock covers the FAB and whatever
   * expected none (tests, automation) gets a surprise interception. Once
   * boot has applied the decision (dock present or deliberately absent) the
   * root element carries data-vap-dock-restore="settled" so consumers can
   * wait for the lifecycle instead of guessing. */
  const DOCK_RESTORE_ATTR = "data-vap-dock-restore";

  function markDockRestoreSettled() {
    try {
      document.documentElement.setAttribute(DOCK_RESTORE_ATTR, "settled");
    } catch (_err) { /* ignore */ }
  }

  async function boot() {
    const dashboard = isDashboard();
    const onPanelHost = await isPanelHost();
    if (!dashboard && !onPanelHost) {
      /* SPAs (the VHC dashboard) may mount their markers after
       * document_idle — retry once shortly after, then give up quietly. */
      if (!boot._retried) {
        boot._retried = true;
        setTimeout(boot, 2000);
        return;
      }
      markDockRestoreSettled();   // not a dashboard: nothing will be restored
      return;
    }

    injectFab();

    try {
      const { vapDockOpen } = await chrome.storage.local.get("vapDockOpen");
      if (vapDockOpen) await openDock();
    } catch (_err) {
      /* ignore */
    }
    markDockRestoreSettled();

    const context = captureContext();
    try {
      chrome.runtime.sendMessage({ type: "page-context", context });
    } catch (_err) {
      /* extension reloading */
    }

    const token = scanPageToken();
    if (token) {
      try {
        chrome.runtime.sendMessage({ type: "session-token", token });
      } catch (_err) {
        /* ignore */
      }
    }
  }

  boot();
})();
