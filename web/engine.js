/* Virtuozzo Application Management Assistant — sidepanel chat UI.
 *
 * Streams one turn per user message from the agent (`POST /api/chat`, SSE),
 * renders every contract event (docs/API-CONTRACT.md v1.1/1.2) as a designed
 * component (docs/DESIGN.md items 1-11), and resolves ask/confirm/card
 * actions through `POST /api/answer`.
 *
 * All network traffic goes through the background fetch proxy, which owns
 * the session token and auth headers.
 */
"use strict";

(() => {
  const $ = (sel) => document.querySelector(sel);

  const el = {
    messages: $("#messages"),
    empty: $("#empty-state"),
    input: $("#input"),
    send: $("#send"),
    envPill: $("#env-pill"),
    envName: $("#env-name"),
    envStatus: $("#env-status"),
    hostLabel: $("#host-label"),
    banner: $("#status-banner"),
    envStrip: $("#env-strip"),
    envStripList: $("#env-strip-list"),
    envStripNote: $("#env-strip-note"),
    insightsFrame: $("#insights"),
    insightsList: $("#insights-list"),
    issuesFrame: $("#issues"),
    issuesList: $("#issues-list"),
  };

  const state = {
    agentUrl: VapApi.DEFAULT_SETTINGS.agentUrl,
    conversationId: null,
    busy: false,
    askCount: 0,         // wizard step tracking within a turn
  };

  /* ---------------------------------------------------------------- */
  /* settings / context                                                */
  /* ---------------------------------------------------------------- */

  function rpc(message) {
    return new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage(message, (reply) => resolve(reply || { ok: false }));
      } catch (err) {
        resolve({ ok: false, error: String(err) });
      }
    });
  }

  async function init() {
    const reply = await rpc({ type: "get-settings" });
    if (reply.ok && reply.settings) {
      state.agentUrl = String(reply.settings.agentUrl || state.agentUrl).replace(/\/+$/, "");
      /* The context bar shows the PLATFORM host (from Options/auto-detect),
       * never the internal service URL. */
      try {
        el.hostLabel.textContent = reply.settings.panelHost
          ? new URL(reply.settings.panelHost).host
          : "auto-detect";
      } catch (_err) {
        el.hostLabel.textContent = "auto-detect";
      }
    }
    const ctxReply = await rpc({ type: "get-context" });
    if (ctxReply.ok && ctxReply.context) applyContext(ctxReply.context);

    /* proactive env strip: the assistant shows the environments by itself
     * (no button, no clicks) the moment the panel opens */
    loadEnvStrip();
    loadInsights();

    chrome.runtime.onMessage.addListener((message) => {
      if (message && message.type === "page-context" && message.context) {
        applyContext(message.context);
        /* the dashboard context changed — keep the strip in sync */
        scheduleEnvStrip();
      }
    });
  }

  /** Background matching is DELIBERATELY STATIC (user decision, 2026-11-24):
   *  the panel paints the platform palette (#252D37, --bg) exactly and never
   *  re-colors itself at runtime — runtime sampling kept picking dashboard
   *  loading overlays and flipping the panel to the wrong shade. The sampled
   *  theme stays in the context payload, reserved for future per-stand
   *  theming behind an explicit option. */

  function applyContext(context) {
    if (context.envName) {
      el.envPill.hidden = false;
      el.envName.textContent = context.envName;
      const status = context.status || "running";
      el.envStatus.className = "status-dot" +
        (status === "running" ? "" : status === "sleeping" ? " warn" : " muted");
      el.envStatus.title = status;
    }
    if (context.url) {
      try {
        el.hostLabel.textContent = new URL(context.url).host;
      } catch (_err) {
        /* keep */
      }
    }
  }

  /* ---------------------------------------------------------------- */
  /* proactive env strip (GET /api/envs — no button, loads on open)     */
  /* ---------------------------------------------------------------- */

  /* status word -> [badge label, pill class]; the dot mirrors the pill */
  const ENV_STATUS_BADGES = {
    running: ["Running", "ok", ""],
    sleep: ["Sleeping", "warn", "warn"],
    sleeping: ["Sleeping", "warn", "warn"],
    stopped: ["Stopped", "muted", "muted"],
    creating: ["Creating", "muted", "muted"],
    starting: ["Starting", "muted", "muted"],
    stopping: ["Stopping", "muted", "muted"],
    deleting: ["Deleting", "muted", "muted"],
  };

  let envStripTimer = null;

  function scheduleEnvStrip() {
    /* context bursts (page mutations) coalesce into one refresh */
    if (envStripTimer) clearTimeout(envStripTimer);
    envStripTimer = setTimeout(() => {
      envStripTimer = null;
      loadEnvStrip();
      loadInsights();
    }, 600);
  }

  function hideEnvStrip() {
    if (el.envStrip) el.envStrip.hidden = true;
  }

  function showEnvStripNote(message) {
    if (!el.envStrip) return;
    el.envStripList.innerHTML = "";
    el.envStripNote.textContent = message;
    el.envStripNote.hidden = false;
    el.envStrip.hidden = false;
  }

  function renderEnvStrip(envs) {
    if (!envs.length) {
      hideEnvStrip();          // nothing to show yet — hero + chips stand alone
      return;
    }
    el.envStripNote.hidden = true;
    el.envStripList.innerHTML = "";
    for (const env of envs) {
      const status = String(env.status || "unknown").toLowerCase();
      const badge = ENV_STATUS_BADGES[status] ||
        [status ? status[0].toUpperCase() + status.slice(1) : "Unknown",
         "muted", "muted"];
      const name = env.display_name || env.env_name || "";
      const row = document.createElement("li");
      row.className = "env-strip-row";
      row.title = [env.env_name, env.domain].filter(Boolean).join(" · ");

      const dot = document.createElement("span");
      dot.className = "status-dot" + (badge[2] ? " " + badge[2] : "");
      dot.title = status;

      const label = document.createElement("code");
      label.className = "env-strip-name";
      label.textContent = name;

      const pill = document.createElement("span");
      pill.className = "pill " + badge[1];
      pill.textContent = badge[0];

      row.appendChild(dot);
      row.appendChild(label);
      row.appendChild(pill);
      el.envStripList.appendChild(row);
    }
    el.envStrip.hidden = false;
  }

  function loadEnvStrip() {
    if (!el.envStrip) return;
    const port = chrome.runtime.connect({ name: "fetch-proxy" });
    const requestId = "envs-" + Date.now();
    let text = "";
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      try { port.disconnect(); } catch (_err) { /* ignore */ }
    };
    port.onDisconnect.addListener(() => {
      if (done) return;
      done = true;
      /* error doctrine: a failed /api/envs is never silent */
      showEnvStripNote("Could not load your environments — try again in a moment.");
    });
    port.onMessage.addListener((message) => {
      if (!message || message.id !== requestId || done) return;
      if (message.type === "chunk") {
        text += message.text || "";
        return;
      }
      if (message.type === "error") {
        finish();
        showEnvStripNote("Could not load your environments — try again in a moment.");
        return;
      }
      if (message.type !== "end") return;
      finish();
      let data = null;
      try { data = JSON.parse(text); } catch (_err) { /* keep null */ }
      const code = data && data.code;
      if (message.status === 401 ||
          ["no_credentials", "session_expired", "auth_failed"].includes(code)) {
        /* graceful hide when there is no session */
        hideEnvStrip();
        return;
      }
      if (message.status >= 400 || !data || !Array.isArray(data.environments)) {
        showEnvStripNote("Could not load your environments — try again in a moment.");
        return;
      }
      renderEnvStrip(data.environments);
    });
    port.postMessage({
      id: requestId,
      url: state.agentUrl + "/api/envs",
      method: "GET",
    });
  }

  /* ------------------------------------------------------------------ */
  /* insights + errors/warnings frames (GET /api/insights)               */
  /* one thesis per line; clicking an item starts that chat (user:       */
  /* "Insights ... Errors and Warnings ... сделаем в чате")              */
  /* ------------------------------------------------------------------ */

  function insightRow(item) {
    const row = document.createElement("button");
    row.type = "button";
    row.className = "insight-row " + (item.kind || "insight");
    row.title = item.prompt || "";
    const dot = document.createElement("span");
    dot.className = "insight-dot " + (item.kind || "insight");
    const text = document.createElement("span");
    text.className = "insight-text";
    text.textContent = String(item.text || "");
    row.appendChild(dot);
    row.appendChild(text);
    row.addEventListener("click", () => {
      if (item.prompt && !state.busy) sendMessage(item.prompt);
    });
    return row;
  }

  function renderInsights(items) {
    const insightList = el.insightsList;
    const issuesList = el.issuesList;
    if (!insightList || !issuesList) return;
    insightList.innerHTML = "";
    issuesList.innerHTML = "";
    const insights = items.filter((item) => item.kind === "insight");
    const issues = items.filter((item) => item.kind !== "insight");
    for (const item of insights) insightList.appendChild(insightRow(item));
    for (const item of issues) issuesList.appendChild(insightRow(item));
    if (el.insightsFrame) el.insightsFrame.hidden = insights.length === 0;
    if (el.issuesFrame) el.issuesFrame.hidden = issues.length === 0;
  }

  function loadInsights() {
    const frame = el.insightsFrame || el.issuesFrame;
    if (!frame) return;
    const port = chrome.runtime.connect({ name: "fetch-proxy" });
    const requestId = "insights-" + Date.now();
    let text = "";
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      try { port.disconnect(); } catch (_err) { /* ignore */ }
    };
    port.onDisconnect.addListener(() => {
      if (done) return;
      done = true;
      renderInsights([]);
    });
    port.onMessage.addListener((message) => {
      if (!message || message.id !== requestId || done) return;
      if (message.type === "chunk") {
        text += message.text || "";
        return;
      }
      if (message.type === "error") {
        finish();
        renderInsights([]);
        return;
      }
      if (message.type !== "end") return;
      finish();
      let data = null;
      try { data = JSON.parse(text); } catch (_err) { /* keep null */ }
      if (message.status >= 400 || !data || !Array.isArray(data.items)) {
        renderInsights([]);
        return;
      }
      renderInsights(data.items);
    });
    port.postMessage({
      id: requestId,
      url: state.agentUrl + "/api/insights",
      method: "GET",
    });
  }

  /* ---------------------------------------------------------------- */
  /* composer                                                          */
  /* ---------------------------------------------------------------- */

  function setBusy(busy) {
    state.busy = busy;
    el.send.disabled = busy || !el.input.value.trim();
  }

  function autoGrow() {
    el.input.style.height = "auto";
    el.input.style.height = Math.min(el.input.scrollHeight, 120) + "px";
  }

  el.input.addEventListener("input", () => {
    autoGrow();
    el.send.disabled = state.busy || !el.input.value.trim();
  });

  el.input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      sendFromComposer();
      return;
    }
    /* ↑/↓ walks the sent-message history on an empty input */
    if (event.key === "ArrowUp" && !el.input.value.trim()) {
      if (history.length) {
        event.preventDefault();
        historyPos = historyPos < 0 ? history.length - 1 : Math.max(0, historyPos - 1);
        el.input.value = history[historyPos];
        autoGrow();
        el.send.disabled = state.busy || !el.input.value.trim();
      }
    } else if (event.key === "ArrowDown" && historyPos >= 0) {
      event.preventDefault();
      historyPos += 1;
      if (historyPos >= history.length) {
        historyPos = -1;
        el.input.value = "";
      } else {
        el.input.value = history[historyPos];
      }
      autoGrow();
      el.send.disabled = state.busy || !el.input.value.trim();
    }
  });

  el.send.addEventListener("click", sendFromComposer);

  const history = [];      /* sent messages: ↑/↓ recall */
  let historyPos = -1;

  function sendFromComposer() {
    const text = el.input.value.trim();
    if (!text || state.busy) return;
    el.input.value = "";
    autoGrow();
    if (history[history.length - 1] !== text) history.push(text);
    historyPos = -1;
    sendMessage(text);
  }

  $("#btn-settings").addEventListener("click", () => {
    try {
      chrome.runtime.openOptionsPage();
    } catch (_err) {
      window.open(chrome.runtime.getURL("options/options.html"));
    }
  });

  $("#btn-close").addEventListener("click", () => {
    /* Close works in every context: in-page dock, native side panel, tab.
     * The dock lives in the content script, which only receives messages via
     * the background relay (runtime.sendMessage skips content scripts). */
    try {
      chrome.runtime.sendMessage({ type: "vap-close-panel" });
    } catch (_err) { /* background restarting */ }
    try {
      chrome.windows.getCurrent((win) => {
        try { chrome.sidePanel.close({ windowId: win.id }); } catch (_err) { /* not a side panel */ }
      });
    } catch (_err) { /* ignore */ }
    try { window.close(); } catch (_err) { /* not script-opened */ }
  });

  /* If the panel lands in a full tab/window (fallback path), keep it
   * panel-shaped instead of flooding the whole window. The dock (iframe) and
   * the native side panel are narrower than the cap, so nothing changes there. */
  if (window.top === window.self) {
    try {
      document.documentElement.style.background = "#0b0e14";
      document.body.style.maxWidth = "760px";
      document.body.style.marginInline = "auto";
    } catch (_err) { /* ignore */ }
  }

  /* The dock measures the dashboard's grid (top bar height + content gutter)
   * and posts it here so the panel's lines coincide with the dashboard's. */
  window.addEventListener("message", (event) => {
    const data = event.data;
    if (!data || data.type !== "vap-align" || event.source !== window.parent) return;
    const grid = data.grid || {};
    try {
      if (grid.topbarH) {
        document.documentElement.style.setProperty("--vap-topbar-h", `${grid.topbarH}px`);
      }
      if (grid.gutter) {
        document.documentElement.style.setProperty("--gutter", `${grid.gutter}px`);
      }
    } catch (_err) { /* ignore */ }
  });

  $("#btn-audit").addEventListener("click", showAudit);

  $("#suggestions").addEventListener("click", (event) => {
    const chip = event.target.closest(".chip.suggestion");
    if (!chip || state.busy) return;
    sendMessage(chip.textContent.trim());
  });

  /* copy buttons (delegated) */
  document.addEventListener("click", (event) => {
    const copy = event.target.closest(".md-copy");
    if (!copy) return;
    const value = copy.getAttribute("data-copy") || "";
    navigator.clipboard.writeText(value).then(() => {
      copy.classList.add("copied");
      copy.textContent = "Copied";
      setTimeout(() => {
        copy.classList.remove("copied");
        copy.textContent = "Copy";
      }, 1500);
    });
  });

  /* ---------------------------------------------------------------- */
  /* turn streaming (fetch proxy + SSE parser)                         */
  /* ---------------------------------------------------------------- */

  function hideEmpty() {
    if (el.empty && !el.empty.hidden) el.empty.hidden = true;
  }

  function scrollDown() {
    el.messages.scrollTop = el.messages.scrollHeight;
  }

  function addUserMessage(text) {
    hideEmpty();
    const bubble = document.createElement("div");
    bubble.className = "msg-user";
    bubble.textContent = text;
    el.messages.appendChild(bubble);
    scrollDown();
  }

  function beginTurn() {
    hideEmpty();
    const turn = document.createElement("div");
    turn.className = "turn";
    turn.style.display = "flex";
    turn.style.flexDirection = "column";
    turn.style.gap = "10px";
    el.messages.appendChild(turn);
    state.askCount = 0;
    return turn;
  }

  function sendMessage(text) {
    addUserMessage(text);
    const turn = beginTurn();
    setBusy(true);

    const ctx = {
      turn,
      card: null,          // assistant text bubble (lazily created)
      text: "",            // accumulated narration
      raw: "",             // raw response body (JSON errors are not SSE)
      typing: null,        // typing-indicator bubble while waiting
    };

    const ensureCard = () => {
      if (ctx.card) return ctx.card;
      if (ctx.typing) {
        ctx.typing.remove();
        ctx.typing = null;
      }
      const card = document.createElement("div");
      card.className = "msg-assistant";
      card.innerHTML = `<div class="md"></div>`;
      turn.appendChild(card);
      ctx.card = card;
      return card;
    };

    const showText = () => {
      const md = ensureCard().querySelector(".md");
      md.innerHTML = VapApi.renderMarkdown(ctx.text);
      promoteMonoValues(md);
      if (!finished) {
        const caret = document.createElement("span");
        caret.className = "stream-caret";
        const last = md.lastElementChild;
        if (last && last.tagName === "P") last.appendChild(caret);
        else md.appendChild(caret);
      }
      scrollDown();
    };

    /* typing indicator until the first token arrives */
    const typing = document.createElement("div");
    typing.className = "msg-assistant";
    typing.innerHTML = `<div class="typing"><span></span><span></span><span></span></div>`;
    turn.appendChild(typing);
    ctx.typing = typing;

    const parser = new VapApi.SSEParser();
    const port = chrome.runtime.connect({ name: "fetch-proxy" });
    const requestId = "chat-" + Date.now();

    let finished = false;
    const finish = () => {
      if (finished) return;
      finished = true;
      turn.querySelectorAll(".stream-caret").forEach((node) => node.remove());
      if (ctx.typing) {
        ctx.typing.remove();
        ctx.typing = null;
      }
      settleProgress(turn);
      setBusy(false);
      el.input.focus();
    };

    /* The service may restart mid-stream (deploy, crash): without this the
     * panel stayed 'busy' forever and every chip/input went silently dead. */
    port.onDisconnect.addListener(() => {
      if (finished) return;
      if (chrome.runtime.lastError) {
        renderErrorCard(turn, "network_error", chrome.runtime.lastError.message);
      } else {
        renderErrorCard(turn, "network_error",
          "the connection dropped — the assistant service may have restarted");
      }
      finish();
    });

    port.onMessage.addListener((message) => {
      if (!message || message.id !== requestId) return;
      if (message.type === "headers") {
        const convId = message.headers && message.headers["x-conversation-id"];
        if (convId && !state.conversationId) state.conversationId = convId;
      } else if (message.type === "chunk") {
        ctx.raw += message.text || "";
        for (const event of parser.feed(message.text)) {
          handleEvent(event, ctx, showText);
        }
      } else if (message.type === "end") {
        try { port.disconnect(); } catch (_err) { /* ignore */ }
        if (message.status >= 400) {
          /* JSON error bodies (401 no_credentials, 503 llm_not_configured...)
           * are not SSE — the parser sees nothing and the turn used to end in
           * SILENCE. Surface the real reason as a translated error card. */
          let code = "platform_error";
          let msg = `HTTP ${message.status}`;
          try {
            const body = JSON.parse(ctx.raw || "");
            code = body.code || code;
            msg = body.message || msg;
          } catch (_err) { /* keep the HTTP status */ }
          renderErrorCard(turn, code, msg);
        }
        finish();
      } else if (message.type === "error") {
        try { port.disconnect(); } catch (_err) { /* ignore */ }
        if (ctx.typing) {
          ctx.typing.remove();
          ctx.typing = null;
        }
        renderErrorCard(turn, "network_error", message.message);
        finish();
      }
    });

    port.postMessage({
      id: requestId,
      url: state.agentUrl + "/api/chat",
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: text, conversation_id: state.conversationId }),
    });
  }

  /* ---------------------------------------------------------------- */
  /* event handlers (docs/API-CONTRACT.md)                             */
  /* ---------------------------------------------------------------- */

  function handleEvent(event, ctx, showText) {
    const turn = ctx.turn;
    switch (event.event) {
      case "token":
        ctx.text += (event.data.text || "");
        showText();
        break;
      case "tool_call":
        addToolRow(turn, event.data);
        break;
      case "tool_result":
        resolveToolRow(turn, event.data);
        break;
      case "ask_user":
        renderAskCard(turn, event.data);
        break;
      case "confirm_action":
        renderConfirmCard(turn, event.data);
        break;
      case "progress":
        renderProgressCard(turn, event.data);
        break;
      case "card":
        renderResultCard(turn, event.data);
        break;
      case "done":
        state.conversationId = event.data.conversation_id || state.conversationId;
        settleProgress(turn);
        break;
      case "error":
        renderErrorCard(turn, event.data.code, event.data.message);
        break;
      default:
        break;
    }
    scrollDown();
  }

  /* ---------------------------------------------------------------- */
  /* tool rows                                                         */
  /* ---------------------------------------------------------------- */

  function addToolRow(turn, data) {
    const row = document.createElement("div");
    row.className = "tool-row";
    row.dataset.callId = data.call_id || "";
    row.dataset.toolName = data.name || "tool";
    row.dataset.startedAt = String(Date.now());
    row.innerHTML =
      `<span class="typing"><span></span><span></span><span></span></span>` +
      `<span>Running</span><span class="tool-name">${VapApi.escapeHtml(data.name || "tool")}</span>`;
    turn.appendChild(row);
  }

  function resolveToolRow(turn, data) {
    const row = turn.querySelector(`.tool-row[data-call-id="${CSS.escape(data.call_id || "")}"]`);
    if (!row) return;
    const name = row.dataset.toolName || "";
    const startedAt = Number(row.dataset.startedAt || 0);
    const elapsed = startedAt ? ((Date.now() - startedAt) / 1000).toFixed(1) + "s" : "";
    row.classList.add(data.ok ? "ok" : "fail");
    row.innerHTML =
      `<span class="pill ${data.ok ? "ok" : "high"}">${data.ok ? "done" : "failed"}</span>` +
      `<span class="tool-name">${VapApi.escapeHtml(name)}</span>` +
      (data.summary ? `<span>${VapApi.escapeHtml(data.summary)}</span>` : "") +
      (elapsed ? `<span class="tool-time">${elapsed}</span>` : "");
  }

  /* ---------------------------------------------------------------- */
  /* wizard step dots (DESIGN.md item 4)                               */
  /* ---------------------------------------------------------------- */

  function stepDots() {
    state.askCount += 1;
    const step = state.askCount;
    const wrap = document.createElement("div");
    wrap.className = "steps";
    const total = Math.min(Math.max(step, 2), 5);
    for (let i = 1; i <= total; i++) {
      const dot = document.createElement("span");
      dot.className = "step " + (i < step ? "done" : i === step ? "current" : "");
      wrap.appendChild(dot);
    }
    const label = document.createElement("span");
    label.className = "step-label";
    label.textContent = `Step ${step}`;
    wrap.appendChild(label);
    return wrap;
  }

  /* ---------------------------------------------------------------- */
  /* ask_user card (DESIGN.md item 5)                                  */
  /* ---------------------------------------------------------------- */

  function renderAskCard(turn, data) {
    const card = document.createElement("div");
    card.className = "card ask";
    card.appendChild(stepDots());

    const question = document.createElement("div");
    question.className = "ask-question";
    question.textContent = data.question || "What would you like?";
    card.appendChild(question);

    const options = document.createElement("div");
    options.className = "ask-options";

    let freeInput = null;
    let freeSend = null;
    const answer = (value) => {
      if (card.dataset.answered) return;
      card.dataset.answered = value;
      options.querySelectorAll("button").forEach((b) => (b.disabled = true));
      if (freeInput) freeInput.disabled = true;
      if (freeSend) freeSend.disabled = true;
      answerRequest({ conversation_id: state.conversationId, ask_id: data.ask_id, answer: value });
      const note = document.createElement("div");
      note.className = "muted";
      note.style.marginTop = "8px";
      note.textContent = `You answered: ${value}`;
      card.appendChild(note);
    };

    for (const option of data.options || []) {
      const chip = document.createElement("button");
      chip.className = "chip";
      chip.textContent = option;
      chip.addEventListener("click", () => answer(option));
      options.appendChild(chip);
    }
    card.appendChild(options);

    if (data.allow_free !== false) {
      const free = document.createElement("div");
      free.className = "free-text";
      freeInput = document.createElement("input");
      freeInput.placeholder = "Or type your own answer…";
      freeSend = document.createElement("button");
      freeSend.className = "btn";
      freeSend.textContent = "Send";
      const doFree = () => {
        const value = freeInput.value.trim();
        if (value) answer(value);
      };
      freeSend.addEventListener("click", doFree);
      freeInput.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          doFree();
        }
      });
      free.appendChild(freeInput);
      free.appendChild(freeSend);
      card.appendChild(free);
    }

    turn.appendChild(card);
    scrollDown();
  }

  /* ---------------------------------------------------------------- */
  /* confirm_action card (DESIGN.md item 6)                            */
  /* ---------------------------------------------------------------- */

  function renderConfirmCard(turn, data) {
    const card = document.createElement("div");
    card.className = "card confirm" + (data.danger ? " danger" : "");

    const title = document.createElement("div");
    title.className = "card-title";
    if (data.danger) {
      title.innerHTML = `<span class="pill high">destructive</span>`;
    }
    title.appendChild(document.createTextNode(data.summary ? "Ready to run" : "Confirm action"));
    card.appendChild(title);

    const recap = document.createElement("div");
    recap.className = "confirm-recap";
    recap.textContent = data.summary || "";
    card.appendChild(recap);

    if (Array.isArray(data.actions) && data.actions.length) {
      const list = document.createElement("ul");
      list.className = "confirm-actions-list";
      for (const action of data.actions) {
        const li = document.createElement("li");
        li.textContent = action;
        list.appendChild(li);
      }
      card.appendChild(list);
    }

    const decide = (approved) => {
      if (card.dataset.answered) return;
      card.dataset.answered = String(approved);
      card.querySelectorAll("button, input").forEach((b) => (b.disabled = true));
      answerRequest({
        conversation_id: state.conversationId,
        confirm_id: data.confirm_id,
        approved,
      });
      const note = document.createElement("div");
      note.className = "muted";
      note.style.marginTop = "8px";
      note.textContent = approved ? "Confirmed — running." : "Cancelled.";
      card.appendChild(note);
    };

    if (data.danger) {
      const typed = document.createElement("div");
      typed.className = "typed-confirm";
      typed.innerHTML = `Type <code>confirm</code> to proceed:`;
      const row = document.createElement("div");
      row.className = "row";
      const input = document.createElement("input");
      input.placeholder = "confirm";
      const confirmBtn = document.createElement("button");
      confirmBtn.className = "btn danger";
      confirmBtn.textContent = "Confirm";
      confirmBtn.disabled = true;
      input.addEventListener("input", () => {
        confirmBtn.disabled = input.value.trim().toLowerCase() !== "confirm";
      });
      confirmBtn.addEventListener("click", () => decide(true));
      row.appendChild(input);
      row.appendChild(confirmBtn);
      typed.appendChild(row);
      card.appendChild(typed);
    } else {
      const actions = document.createElement("div");
      actions.className = "card-actions";
      const confirmBtn = document.createElement("button");
      confirmBtn.className = "btn primary";
      confirmBtn.textContent = "Confirm";
      confirmBtn.addEventListener("click", () => decide(true));
      const cancel = document.createElement("button");
      cancel.className = "btn ghost";
      cancel.textContent = "Cancel";
      cancel.addEventListener("click", () => decide(false));
      actions.appendChild(confirmBtn);
      actions.appendChild(cancel);
      card.appendChild(actions);
    }

    turn.appendChild(card);
    scrollDown();
  }

  /* ---------------------------------------------------------------- */
  /* progress card (DESIGN.md item 7 — shimmer + elapsed timer)        */
  /* ---------------------------------------------------------------- */

  function renderProgressCard(turn, data) {
    const card = document.createElement("div");
    card.className = "card progress";
    card.dataset.callId = data.call_id || "";

    const head = document.createElement("div");
    head.className = "progress-head";
    head.innerHTML =
      `<span>${VapApi.escapeHtml(data.label || "Working…")}</span>` +
      `<span class="elapsed">0s</span>`;
    card.appendChild(head);

    const bar = document.createElement("div");
    bar.className = "shimmer";
    card.appendChild(bar);

    const started = Date.now();
    const timer = setInterval(() => {
      const elapsed = card.querySelector(".elapsed");
      if (!elapsed || !card.isConnected) {
        clearInterval(timer);
        return;
      }
      const secs = Math.round((Date.now() - started) / 1000);
      elapsed.textContent = secs >= 60
        ? `${Math.floor(secs / 60)}m ${secs % 60}s`
        : `${secs}s`;
    }, 1000);
    card.addEventListener("vap-done", () => clearInterval(timer), { once: true });

    turn.appendChild(card);
    scrollDown();
  }

  /** complete any open progress cards (turn end) */
  function settleProgress(turn) {
    turn.querySelectorAll(".card.progress").forEach((card) => {
      card.dispatchEvent(new CustomEvent("vap-done"));
      const bar = card.querySelector(".shimmer");
      if (bar) {
        bar.style.animation = "none";
        bar.style.background = "var(--ok)";
        bar.style.opacity = "0.6";
      }
    });
  }

  /* ---------------------------------------------------------------- */
  /* result cards (DESIGN.md items 8-11)                               */
  /* ---------------------------------------------------------------- */

  function actionButtons(actions) {
    const wrap = document.createElement("div");
    wrap.className = "card-actions";
    for (const action of actions || []) {
      const button = document.createElement("button");
      const isPrimary = action.action === "auto_fix";
      button.className = "btn " + (isPrimary ? "primary" : action.action === "retry" ? "" : "ghost");
      button.textContent = action.label || action.action || "Run";
      button.addEventListener("click", () => {
        wrap.querySelectorAll("button").forEach((b) => (b.disabled = true));
        if (action.action === "open_url" && action.url) {
          window.open(action.url, "_blank", "noopener");
        } else if (action.action === "open_settings") {
          try { chrome.runtime.openOptionsPage(); } catch (_err) { /* ignore */ }
        } else {
          answerRequest({
            conversation_id: state.conversationId,
            action: action.action || "custom",
            payload: action.payload || {},
          });
        }
      });
      wrap.appendChild(button);
    }
    return wrap;
  }

  function renderResultCard(turn, data) {
    const kind = ["success", "info", "error", "security"].includes(data.kind)
      ? data.kind : "info";
    const card = document.createElement("div");
    card.className = "card " + kind;
    card.dataset.kind = kind;

    if (kind === "success") {
      const check = document.createElement("div");
      check.className = "big-check";
      check.innerHTML = `<svg width="20" height="20" viewBox="0 0 24 24" fill="none"
        stroke="currentColor" stroke-width="2.5" stroke-linecap="round"
        stroke-linejoin="round"><path d="M20 6L9 17l-5-5"/></svg>`;
      card.appendChild(check);
    } else if (kind === "security") {
      const shield = document.createElement("div");
      shield.className = "shield";
      shield.innerHTML = `<svg width="20" height="20" viewBox="0 0 24 24" fill="none"
        stroke="currentColor" stroke-width="2" stroke-linecap="round"
        stroke-linejoin="round"><path d="M12 2l8 4v6c0 5-3.5 8.5-8 10-4.5-1.5-8-5-8-10V6l8-4z"/></svg>`;
      card.appendChild(shield);
    }

    const title = document.createElement("div");
    title.className = "card-title";
    title.textContent = data.title || (kind === "error" ? "That did not work" : "");
    card.appendChild(title);

    const body = document.createElement("div");
    body.className = "card-body md";
    body.innerHTML = VapApi.renderMarkdown(data.body_md || "");
    promoteMonoValues(body);
    card.appendChild(body);

    if (kind === "security") decorateFindings(body);

    if (Array.isArray(data.actions) && data.actions.length) {
      card.appendChild(actionButtons(data.actions));
    }
    turn.appendChild(card);
    if (kind === "success") followUpChips(turn, data);
    scrollDown();
  }

  /* ---------------------------------------------------------------- */
  /* follow-up suggestion chips (after relevant success cards)         */
  /* ---------------------------------------------------------------- */

  /* keyed on the card's own words; renders RE-USED .chip.suggestion
   * buttons that send their text as the next message */
  const FOLLOW_UPS = [
    { match: /domain connected|domain detached|dns hint/i,
      chips: ["🔒 Check my security", "📊 Explain my bill"] },
    { match: /is live|deployed|deployment complete|app url|clone ready/i,
      chips: ["🔗 Connect my domain", "⚡ Set up auto-scaling",
              "👥 Share access"] },
    { match: /database|attached/i,
      chips: ["⏰ Schedule a task", "📊 Explain my bill"] },
  ];
  const seenFollowUps = new Set();   // each suggestion renders once

  function followUpChips(turn, data) {
    const text = `${data.title || ""} ${data.body_md || ""}`;
    const entry = FOLLOW_UPS.find((rule) => rule.match.test(text));
    const chips = (entry ? entry.chips : ["📊 Explain my bill",
                                          "🔒 Check my security"])
      .filter((label) => {
        if (seenFollowUps.has(label)) return false;
        seenFollowUps.add(label);
        return true;
      });
    if (!chips.length) return;
    const wrap = document.createElement("div");
    wrap.className = "follow-ups";
    const label = document.createElement("span");
    label.className = "muted";
    label.textContent = "What next?";
    wrap.appendChild(label);
    for (const text of chips) {
      const chip = document.createElement("button");
      chip.className = "chip suggestion followup";
      chip.dataset.label = text;
      chip.textContent = text;
      wrap.appendChild(chip);
    }
    turn.appendChild(wrap);
    scrollDown();
  }

  el.messages.addEventListener("click", (event) => {
    const chip = event.target.closest(".chip.suggestion.followup");
    if (!chip || state.busy) return;
    sendMessage(chip.textContent.trim());
  });

  /** single-line fenced blocks become mono values with copy buttons
   *  (DESIGN.md: domains, connection strings, passwords render in mono
   *  with copy buttons) */
  function promoteMonoValues(body) {
    body.querySelectorAll(".md-code").forEach((block) => {
      const code = block.querySelector("code");
      if (!code) return;
      const text = code.textContent || "";
      if (text.includes("\n") || text.length > 120) return;
      const row = document.createElement("div");
      row.className = "mono-value";
      const value = document.createElement("code");
      value.textContent = text;
      const copy = document.createElement("button");
      copy.className = "md-copy";
      copy.setAttribute("data-copy", text);
      copy.textContent = "Copy";
      row.appendChild(value);
      row.appendChild(copy);
      block.replaceWith(row);
    });
    /* multi-line code blocks keep their fence but get a Copy button too */
    body.querySelectorAll(".md-code").forEach((block) => {
      if (block.querySelector(".md-copy")) return;
      const code = block.querySelector("code");
      const copy = document.createElement("button");
      copy.className = "md-copy";
      copy.setAttribute("data-copy", (code ? code.textContent : block.textContent) || "");
      copy.textContent = "Copy";
      block.appendChild(copy);
    });
  }

  /** pull `- **high** — finding` style bullets into severity-pill rows */
  function decorateFindings(body) {
    body.querySelectorAll("li").forEach((li) => {
      const text = li.textContent;
      const match = text.match(/^\s*(high|medium|low)\s*[—:-]\s*(.*)$/i);
      if (!match) return;
      const severity = match[1].toLowerCase();
      li.innerHTML = `<span class="pill ${severity === "high" ? "high" : severity === "medium" ? "warn" : "muted"}">${severity}</span>
        <span>${VapApi.escapeHtml(match[2])}</span>`;
    });
  }

  /* ---------------------------------------------------------------- */
  /* error cards (translated — never raw codes)                        */
  /* ---------------------------------------------------------------- */

  function renderErrorCard(turn, code, message) {
    settleProgress(turn);
    const copy = VapApi.errorCopy(code);
    const actions = [];
    if (copy.fix === "open_settings") {
      actions.push({ label: "Open Settings", action: "open_settings" });
    } else if (copy.fix === "retry") {
      actions.push({ label: "Retry", action: "retry" });
    }
    renderResultCard(turn, {
      kind: "error",
      title: copy.title,
      body_md: `${copy.body}${message ? `\n\n> ${message}` : ""}`,
      actions,
    });
  }

  /* ---------------------------------------------------------------- */
  /* /api/answer + /api/audit                                          */
  /* ---------------------------------------------------------------- */

  function answerRequest(payload) {
    const port = chrome.runtime.connect({ name: "fetch-proxy" });
    const requestId = "answer-" + Date.now();
    port.onMessage.addListener((message) => {
      if (message && message.id === requestId &&
          (message.type === "end" || message.type === "error")) {
        try { port.disconnect(); } catch (_err) { /* ignore */ }
      }
    });
    port.postMessage({
      id: requestId,
      url: state.agentUrl + "/api/answer",
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  }

  async function showAudit() {
    hideEmpty();
    const turn = beginTurn();
    const card = document.createElement("div");
    card.className = "card audit";
    card.innerHTML = `<div class="card-title">What I changed</div>
      <div class="card-body"><div class="typing"><span></span><span></span><span></span></div></div>`;
    turn.appendChild(card);
    scrollDown();

    const port = chrome.runtime.connect({ name: "fetch-proxy" });
    const requestId = "audit-" + Date.now();
    let text = "";
    port.onMessage.addListener((message) => {
      if (!message || message.id !== requestId) return;
      if (message.type === "chunk") {
        text += message.text;
      } else if (message.type === "end") {
        try { port.disconnect(); } catch (_err) { /* ignore */ }
        let entries = [];
        try {
          entries = JSON.parse(text);
        } catch (_err) {
          entries = [];
        }
        renderAuditBody(card, Array.isArray(entries) ? entries : []);
      } else if (message.type === "error") {
        try { port.disconnect(); } catch (_err) { /* ignore */ }
        card.querySelector(".card-body").innerHTML =
          `<span class="muted">Could not load the audit trail.</span>`;
      }
    });
    port.postMessage({
      id: requestId,
      url: state.agentUrl + "/api/audit?conversation_id=" +
        encodeURIComponent(state.conversationId || ""),
      method: "GET",
    });
  }

  function renderAuditBody(card, entries) {
    const body = card.querySelector(".card-body");
    if (!entries.length) {
      body.innerHTML = `<div class="muted">Nothing changed yet — every mutation will
        show up here with a timestamp and result.</div>`;
      return;
    }
    const timeline = document.createElement("div");
    timeline.className = "timeline";
    for (const entry of entries) {
      const item = document.createElement("div");
      item.className = "timeline-item";
      const when = String(entry.at || "").slice(11, 19) || "—";
      item.innerHTML =
        `<span class="when">${VapApi.escapeHtml(when)}</span>` +
        `<span class="grow"><strong>${VapApi.escapeHtml(entry.tool || "")}</strong> ` +
        `<span class="muted">${VapApi.escapeHtml(entry.target || "")}</span><br>` +
        `${VapApi.escapeHtml(entry.summary || "")}</span>` +
        `<span class="pill ${entry.ok ? "ok" : "high"}">${entry.ok ? "ok" : "failed"}</span>`;
      timeline.appendChild(item);
    }
    body.innerHTML = "";
    body.appendChild(timeline);
    scrollDown();
  }

  init();
  el.input.focus();
})();
