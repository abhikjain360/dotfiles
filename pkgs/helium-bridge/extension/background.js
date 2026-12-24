// Helium Bridge MV3 Service Worker
// Connects a single Helium profile ("personal" or "work") over Native Messaging
// to the local helium-bridge host and executes tab + CDP (chrome.debugger) commands.

const NATIVE_HOST = "com.abhik.helium_bridge";
const ALLOWED_PROFILES = new Set(["personal", "work"]);
const KEEPALIVE_ALARM = "helium-bridge-keepalive";
const IDLE_DETACH_MS = 5 * 60 * 1000; // auto-detach debugger after 5 min idle
const MAX_CONSOLE = 200;
const MAX_NETWORK = 200;
const CHUNK_CHARS = 384 * 1024; // stays safely under Chrome's 1 MB Native Messaging limit

let nativePort = null;
let currentProfile = null;
let bridgeEnabled = true;
let connected = false;
let lastError = null;
let reconnectTimer = null;
let reconnectAttempt = 0;

// Incoming chunk reassembly: chunkId -> { total, parts: [] }
const incomingChunks = new Map();
let outChunkSeq = 0;

// Per-tab debugger state: tabId -> { lastUsedAt, console: [], consoleSeq, network: Map, networkOrder: [], pendingDialog, refs: Map }
const attachedTabs = new Map();

// ---------------------------------------------------------------------------
// Badge & state persistence
// ---------------------------------------------------------------------------

function updateBadge() {
  if (!currentProfile || !ALLOWED_PROFILES.has(currentProfile)) {
    chrome.action.setBadgeText({ text: "?" });
    chrome.action.setBadgeBackgroundColor({ color: "#d97706" });
    chrome.action.setTitle({ title: "Helium Bridge: click to choose profile (1 Abhik / 2 Work)" });
    return;
  }
  if (!bridgeEnabled) {
    chrome.action.setBadgeText({ text: "OFF" });
    chrome.action.setBadgeBackgroundColor({ color: "#6b7280" });
    chrome.action.setTitle({ title: `Helium Bridge (${currentProfile}): paused` });
    return;
  }
  if (connected) {
    const label = currentProfile === "personal" ? "P" : "W";
    const color = currentProfile === "personal" ? "#16a34a" : "#2563eb";
    chrome.action.setBadgeText({ text: label });
    chrome.action.setBadgeBackgroundColor({ color });
    chrome.action.setTitle({ title: `Helium Bridge (${currentProfile}): connected` });
    return;
  }
  chrome.action.setBadgeText({ text: "!" });
  chrome.action.setBadgeBackgroundColor({ color: "#dc2626" });
  chrome.action.setTitle({
    title: `Helium Bridge (${currentProfile}): disconnected${lastError ? ` (${lastError})` : ""}`,
  });
}

async function loadConfig() {
  const data = await chrome.storage.local.get({ profile: null, enabled: true });
  currentProfile = ALLOWED_PROFILES.has(data.profile) ? data.profile : null;
  bridgeEnabled = Boolean(data.enabled);
  updateBadge();
}

// ---------------------------------------------------------------------------
// Native Messaging transport with transparent chunking
// ---------------------------------------------------------------------------

function postNative(obj) {
  if (!nativePort) return;
  const serialized = JSON.stringify(obj);
  if (serialized.length <= CHUNK_CHARS) {
    nativePort.postMessage(obj);
    return;
  }
  const chunkId = `ext-${++outChunkSeq}-${Date.now()}`;
  const total = Math.ceil(serialized.length / CHUNK_CHARS);
  for (let seq = 0; seq < total; seq++) {
    nativePort.postMessage({
      type: "chunk",
      chunkId,
      seq,
      total,
      data: serialized.slice(seq * CHUNK_CHARS, (seq + 1) * CHUNK_CHARS),
    });
  }
}

function disconnectNative() {
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  if (nativePort) {
    const p = nativePort;
    nativePort = null;
    try {
      p.disconnect();
    } catch (_) {}
  }
  connected = false;
  updateBadge();
}

function scheduleReconnect() {
  if (reconnectTimer || !bridgeEnabled || !ALLOWED_PROFILES.has(currentProfile)) {
    return;
  }
  const delays = [1000, 2000, 5000, 10000];
  const delay = delays[Math.min(reconnectAttempt, delays.length - 1)];
  reconnectAttempt++;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectNative();
  }, delay);
}

function connectNative() {
  if (!bridgeEnabled || !ALLOWED_PROFILES.has(currentProfile)) {
    disconnectNative();
    return;
  }
  if (nativePort) return;

  try {
    const port = chrome.runtime.connectNative(NATIVE_HOST);
    nativePort = port;
    lastError = null;

    port.onMessage.addListener((msg) => {
      handleNativeFrame(msg);
    });

    port.onDisconnect.addListener(() => {
      const err = chrome.runtime.lastError?.message || "native host disconnected";
      if (nativePort === port) {
        nativePort = null;
        connected = false;
        lastError = err;
        updateBadge();
        scheduleReconnect();
      }
    });

    postNative({
      type: "hello",
      profile: currentProfile,
      version: chrome.runtime.getManifest().version,
      extensionId: chrome.runtime.id,
    });
  } catch (err) {
    lastError = String(err?.message || err);
    connected = false;
    updateBadge();
    scheduleReconnect();
  }
}

function handleNativeFrame(msg) {
  if (!msg || typeof msg !== "object") return;
  if (msg.type === "chunk") {
    const { chunkId, seq, total, data } = msg;
    if (!chunkId || typeof seq !== "number" || typeof total !== "number") return;
    let entry = incomingChunks.get(chunkId);
    if (!entry) {
      entry = { total, received: 0, parts: new Array(total) };
      incomingChunks.set(chunkId, entry);
    }
    if (entry.parts[seq] === undefined) {
      entry.parts[seq] = data;
      entry.received++;
    }
    if (entry.received >= entry.total) {
      incomingChunks.delete(chunkId);
      try {
        handleNativeMessage(JSON.parse(entry.parts.join("")));
      } catch (err) {
        lastError = `Chunk parse error: ${err.message}`;
      }
    }
    return;
  }
  handleNativeMessage(msg);
}

async function handleNativeMessage(msg) {
  if (!msg || typeof msg !== "object") return;
  if (msg.type === "hello_ack") {
    connected = true;
    reconnectAttempt = 0;
    lastError = null;
    updateBadge();
    return;
  }
  if (msg.type === "ping") {
    postNative({ type: "pong", ts: msg.ts });
    return;
  }
  if (msg.type === "request") {
    const { id, tool, params } = msg;
    try {
      const result = await dispatchTool(tool, params || {});
      postNative({ type: "response", id, ok: true, result });
    } catch (err) {
      postNative({
        type: "response",
        id,
        ok: false,
        error: String(err?.message || err),
      });
    }
  }
}

// ---------------------------------------------------------------------------
// Debugger lifecycle & CDP event collection
// ---------------------------------------------------------------------------

function isRestrictedUrl(url) {
  if (!url) return false;
  return (
    url.startsWith("chrome://") ||
    url.startsWith("chrome-extension://") ||
    url.startsWith("devtools://") ||
    url.startsWith("edge://") ||
    url.startsWith("https://chromewebstore.google.com/") ||
    url.startsWith("https://chrome.google.com/webstore")
  );
}

async function resolveTabId(tabId) {
  if (typeof tabId === "number") {
    return tabId;
  }
  const active = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (active.length > 0 && typeof active[0].id === "number") {
    return active[0].id;
  }
  const all = await chrome.tabs.query({});
  if (all.length > 0 && typeof all[0].id === "number") {
    return all[0].id;
  }
  throw new Error("No open tabs in this Helium profile. Call new_page first.");
}

async function sendCDP(tabId, method, params = {}) {
  return await chrome.debugger.sendCommand({ tabId }, method, params);
}

async function ensureAttached(tabId) {
  const tab = await chrome.tabs.get(tabId);
  if (isRestrictedUrl(tab.url || "")) {
    throw new Error(
      `Cannot attach debugger to restricted URL: ${tab.url}. Navigate to an http(s) page first.`
    );
  }
  let state = attachedTabs.get(tabId);
  if (state) {
    state.lastUsedAt = Date.now();
    return state;
  }
  await chrome.debugger.attach({ tabId }, "1.3");
  state = {
    lastUsedAt: Date.now(),
    console: [],
    consoleSeq: 0,
    network: new Map(),
    networkOrder: [],
    pendingDialog: null,
    refs: new Map(),
  };
  attachedTabs.set(tabId, state);

  // Enable core CDP domains (best-effort per domain)
  for (const domain of [
    "Page.enable",
    "Runtime.enable",
    "DOM.enable",
    "Network.enable",
    "Accessibility.enable",
    "Log.enable",
  ]) {
    try {
      await sendCDP(tabId, domain);
    } catch (_) {}
  }
  return state;
}

async function detachTab(tabId) {
  if (!attachedTabs.has(tabId)) return false;
  attachedTabs.delete(tabId);
  try {
    await chrome.debugger.detach({ tabId });
  } catch (_) {}
  return true;
}

async function detachAllTabs() {
  const ids = [...attachedTabs.keys()];
  for (const id of ids) {
    await detachTab(id);
  }
  return ids.length;
}

chrome.debugger.onDetach.addListener((source) => {
  if (source?.tabId !== undefined) {
    attachedTabs.delete(source.tabId);
  }
});

chrome.tabs.onRemoved.addListener((tabId) => {
  attachedTabs.delete(tabId);
});

function formatRemoteObject(arg) {
  if (!arg) return "";
  if (arg.type === "string") return arg.value ?? "";
  if (arg.value !== undefined) {
    return typeof arg.value === "object" ? JSON.stringify(arg.value) : String(arg.value);
  }
  if (arg.unserializableValue) return arg.unserializableValue;
  if (arg.description) return arg.description;
  return `[${arg.type || "unknown"}]`;
}

chrome.debugger.onEvent.addListener((source, method, params) => {
  const tabId = source?.tabId;
  const state = attachedTabs.get(tabId);
  if (!state) return;

  if (method === "Runtime.consoleAPICalled") {
    const text = (params.args || []).map(formatRemoteObject).join(" ");
    const frame = params.stackTrace?.callFrames?.[0];
    state.console.push({
      id: ++state.consoleSeq,
      type: params.type || "log",
      text: text.slice(0, 4000),
      url: frame?.url || "",
      line: frame?.lineNumber ?? null,
      ts: Date.now(),
    });
    if (state.console.length > MAX_CONSOLE) state.console.shift();
    return;
  }

  if (method === "Runtime.exceptionThrown") {
    const det = params.exceptionDetails || {};
    const msg = det.exception?.description || det.text || "Uncaught exception";
    state.console.push({
      id: ++state.consoleSeq,
      type: "exception",
      text: String(msg).slice(0, 4000),
      url: det.url || "",
      line: det.lineNumber ?? null,
      ts: Date.now(),
    });
    if (state.console.length > MAX_CONSOLE) state.console.shift();
    return;
  }

  if (method === "Log.entryAdded") {
    const e = params.entry || {};
    state.console.push({
      id: ++state.consoleSeq,
      type: e.level || "info",
      text: `[${e.source || "browser"}] ${e.text || ""}`.slice(0, 4000),
      url: e.url || "",
      line: e.lineNumber ?? null,
      ts: Date.now(),
    });
    if (state.console.length > MAX_CONSOLE) state.console.shift();
    return;
  }

  if (method === "Network.requestWillBeSent") {
    const reqId = params.requestId;
    if (!reqId) return;
    if (!state.network.has(reqId)) {
      state.networkOrder.push(reqId);
      while (state.networkOrder.length > MAX_NETWORK) {
        const oldest = state.networkOrder.shift();
        state.network.delete(oldest);
      }
    }
    state.network.set(reqId, {
      reqId,
      url: params.request?.url || "",
      method: params.request?.method || "GET",
      resourceType: params.type || "Other",
      requestHeaders: params.request?.headers || {},
      postData: params.request?.postData ? String(params.request.postData).slice(0, 4000) : null,
      status: null,
      statusText: "",
      mimeType: "",
      responseHeaders: null,
      failed: false,
      errorText: "",
      ts: Date.now(),
    });
    return;
  }

  if (method === "Network.responseReceived") {
    const rec = state.network.get(params.requestId);
    if (rec && params.response) {
      rec.status = params.response.status;
      rec.statusText = params.response.statusText || "";
      rec.mimeType = params.response.mimeType || "";
      rec.responseHeaders = params.response.headers || {};
      if (params.type) rec.resourceType = params.type;
    }
    return;
  }

  if (method === "Network.loadingFailed") {
    const rec = state.network.get(params.requestId);
    if (rec) {
      rec.failed = true;
      rec.errorText = params.errorText || "failed";
    }
    return;
  }

  if (method === "Page.javascriptDialogOpening") {
    state.pendingDialog = {
      type: params.type || "alert",
      message: params.message || "",
      defaultPrompt: params.defaultPrompt || "",
      url: params.url || "",
    };
    return;
  }

  if (method === "Page.javascriptDialogClosed") {
    state.pendingDialog = null;
    return;
  }

  if (method === "Page.frameNavigated" && params.frame && !params.frame.parentId) {
    state.refs.clear();
  }
});

// ---------------------------------------------------------------------------
// Wait / Navigation helpers
// ---------------------------------------------------------------------------

function runAndWaitForNavigation(tabId, actionFn, timeoutMs = 15000) {
  return new Promise(async (resolve, reject) => {
    let settled = false;
    let seenLoading = false;
    let idleTimer = null;

    const cleanup = () => {
      clearTimeout(hardTimer);
      if (idleTimer) clearTimeout(idleTimer);
      chrome.tabs.onUpdated.removeListener(onUpdated);
    };

    const finish = async () => {
      if (settled) return;
      settled = true;
      cleanup();
      try {
        resolve(await chrome.tabs.get(tabId));
      } catch (_) {
        resolve(null);
      }
    };

    const onUpdated = (updatedId, changeInfo) => {
      if (updatedId !== tabId) return;
      if (changeInfo.status === "loading") {
        seenLoading = true;
        if (idleTimer) {
          clearTimeout(idleTimer);
          idleTimer = null;
        }
      } else if (changeInfo.status === "complete") {
        finish();
      }
    };

    chrome.tabs.onUpdated.addListener(onUpdated);
    const hardTimer = setTimeout(finish, timeoutMs);

    try {
      await actionFn();
    } catch (err) {
      if (!settled) {
        settled = true;
        cleanup();
        reject(err);
      }
      return;
    }

    // If navigation was instant, cached, or hash-only (status never flipped to loading), settle quickly.
    idleTimer = setTimeout(async () => {
      if (settled || seenLoading) return;
      try {
        const t = await chrome.tabs.get(tabId);
        if (t && t.status === "complete") finish();
      } catch (_) {
        finish();
      }
    }, 450);
  });
}

function waitForNewTabComplete(tabId, timeoutMs = 15000) {
  return runAndWaitForNavigation(tabId, async () => {}, timeoutMs);
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

// ---------------------------------------------------------------------------
// Accessibility snapshot builder
// ---------------------------------------------------------------------------

const SKIP_ROLES = new Set([
  "none",
  "presentation",
  "InlineTextBox",
  "LineBreak",
]);

const STRUCTURAL_ROLES = new Set([
  "generic",
  "group",
  "Section",
  "Paragraph",
  "Div",
  "Span",
  "LayoutTable",
  "LayoutTableRow",
  "LayoutTableCell",
]);

function axPropValue(node, name) {
  if (!Array.isArray(node.properties)) return undefined;
  const p = node.properties.find((x) => x.name === name);
  return p?.value?.value;
}

async function takeSnapshot(tabId, { verbose = false, maxChars = 60000 } = {}) {
  const state = await ensureAttached(tabId);
  const { nodes } = await sendCDP(tabId, "Accessibility.getFullAXTree");
  const byId = new Map();
  for (const n of nodes || []) {
    byId.set(n.nodeId, n);
  }
  state.refs.clear();
  let refCounter = 0;

  const lines = [];
  let totalChars = 0;
  let truncated = false;

  const root = (nodes || [])[0];
  function visit(nodeId, depth) {
    if (truncated) return;
    const node = byId.get(nodeId);
    if (!node) return;

    const role = node.role?.value || "";
    const name = typeof node.name?.value === "string" ? node.name.value.replace(/\s+/g, " ").trim() : "";
    const val = node.value?.value;
    const valStr = val !== undefined && val !== null && String(val) !== "" ? String(val).replace(/\s+/g, " ") : "";
    const ignored = Boolean(node.ignored);
    const hasBackend = typeof node.backendDOMNodeId === "number";

    const skipSelf =
      !verbose &&
      (ignored ||
        SKIP_ROLES.has(role) ||
        (STRUCTURAL_ROLES.has(role) && !name && !valStr));

    if (!skipSelf) {
      let uidPrefix = "";
      if (hasBackend) {
        const uid = `e${++refCounter}`;
        state.refs.set(uid, {
          backendDOMNodeId: node.backendDOMNodeId,
          role,
          name,
        });
        uidPrefix = `[${uid}] `;
      }
      const attrs = [];
      if (name) attrs.push(JSON.stringify(name.slice(0, 240)));
      if (valStr && valStr !== name) attrs.push(`value=${JSON.stringify(valStr.slice(0, 200))}`);
      const url = axPropValue(node, "url");
      if (url && typeof url === "string") attrs.push(`url=${JSON.stringify(url.slice(0, 200))}`);
      for (const flag of ["focused", "disabled", "checked", "selected", "expanded", "required", "readonly"]) {
        const v = axPropValue(node, flag);
        if (v === true) attrs.push(flag);
        else if (v === "mixed") attrs.push(`${flag}=mixed`);
      }
      const line = `${"  ".repeat(Math.min(depth, 16))}${uidPrefix}${role}${attrs.length ? " " + attrs.join(" ") : ""}`;
      if (totalChars + line.length + 1 > maxChars) {
        truncated = true;
        return;
      }
      lines.push(line);
      totalChars += line.length + 1;
    }

    const nextDepth = skipSelf ? depth : depth + 1;
    for (const childId of node.childIds || []) {
      visit(childId, nextDepth);
    }
  }

  if (root) visit(root.nodeId, 0);
  const tab = await chrome.tabs.get(tabId);
  const header = [
    `# Page: ${tab.title || "(untitled)"}`,
    `# URL: ${tab.url || ""}`,
    `# Tab ID: ${tabId} | Profile: ${currentProfile} | Nodes: ${refCounter}${truncated ? " (truncated)" : ""}`,
  ];
  if (state.pendingDialog) {
    header.push(
      `# OPEN DIALOG (${state.pendingDialog.type}): ${JSON.stringify(state.pendingDialog.message)} — call handle_dialog to respond.`
    );
  }
  return header.join("\n") + "\n\n" + lines.join("\n");
}

// ---------------------------------------------------------------------------
// DOM / Input helpers
// ---------------------------------------------------------------------------

async function resolveNodeByUid(tabId, uid) {
  const state = await ensureAttached(tabId);
  const ref = state.refs.get(uid);
  if (!ref) {
    throw new Error(`Unknown uid "${uid}". Run take_snapshot on tab ${tabId} first.`);
  }
  return ref;
}

async function getElementCenter(tabId, backendDOMNodeId) {
  try {
    await sendCDP(tabId, "DOM.scrollIntoViewIfNeeded", { backendNodeId: backendDOMNodeId });
  } catch (_) {}

  try {
    const { model } = await sendCDP(tabId, "DOM.getBoxModel", { backendNodeId: backendDOMNodeId });
    const quad = model?.content || model?.border;
    if (Array.isArray(quad) && quad.length >= 8) {
      const x = (quad[0] + quad[2] + quad[4] + quad[6]) / 4;
      const y = (quad[1] + quad[3] + quad[5] + quad[7]) / 4;
      if (Number.isFinite(x) && Number.isFinite(y) && (x !== 0 || y !== 0)) {
        return { x, y };
      }
    }
  } catch (_) {}

  const { object } = await sendCDP(tabId, "DOM.resolveNode", { backendNodeId: backendDOMNodeId });
  if (!object?.objectId) {
    throw new Error("Element is no longer attached to the DOM. Run take_snapshot again.");
  }
  const res = await sendCDP(tabId, "Runtime.callFunctionOn", {
    objectId: object.objectId,
    functionDeclaration: `function() {
      if (this.scrollIntoView) this.scrollIntoView({ block: "center", inline: "center" });
      const r = this.getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2, w: r.width, h: r.height };
    }`,
    returnByValue: true,
  });
  const rect = res?.result?.value;
  if (!rect || (rect.w === 0 && rect.h === 0)) {
    throw new Error("Element has zero bounding box (hidden or off-screen).");
  }
  return { x: rect.x, y: rect.y };
}

const KEY_DEFS = {
  Enter: { key: "Enter", code: "Enter", keyCode: 13, text: "\r" },
  Tab: { key: "Tab", code: "Tab", keyCode: 9 },
  Escape: { key: "Escape", code: "Escape", keyCode: 27 },
  Esc: { key: "Escape", code: "Escape", keyCode: 27 },
  Backspace: { key: "Backspace", code: "Backspace", keyCode: 8 },
  Delete: { key: "Delete", code: "Delete", keyCode: 46 },
  Space: { key: " ", code: "Space", keyCode: 32, text: " " },
  " ": { key: " ", code: "Space", keyCode: 32, text: " " },
  ArrowUp: { key: "ArrowUp", code: "ArrowUp", keyCode: 38 },
  ArrowDown: { key: "ArrowDown", code: "ArrowDown", keyCode: 40 },
  ArrowLeft: { key: "ArrowLeft", code: "ArrowLeft", keyCode: 37 },
  ArrowRight: { key: "ArrowRight", code: "ArrowRight", keyCode: 39 },
  Home: { key: "Home", code: "Home", keyCode: 36 },
  End: { key: "End", code: "End", keyCode: 35 },
  PageUp: { key: "PageUp", code: "PageUp", keyCode: 33 },
  PageDown: { key: "PageDown", code: "PageDown", keyCode: 34 },
};

async function dispatchKeyCombo(tabId, combo) {
  const parts = String(combo).split("+").map((p) => p.trim()).filter(Boolean);
  let modifiers = 0;
  let mainKey = parts[parts.length - 1] || "";
  for (let i = 0; i < parts.length - 1; i++) {
    const m = parts[i].toLowerCase();
    if (m === "alt" || m === "option") modifiers |= 1;
    else if (m === "control" || m === "ctrl") modifiers |= 2;
    else if (m === "meta" || m === "cmd" || m === "command") modifiers |= 4;
    else if (m === "shift") modifiers |= 8;
  }

  let def = KEY_DEFS[mainKey];
  if (!def) {
    if (mainKey.length === 1) {
      const ch = mainKey;
      const upper = ch.toUpperCase();
      const code =
        upper >= "A" && upper <= "Z"
          ? `Key${upper}`
          : upper >= "0" && upper <= "9"
            ? `Digit${upper}`
            : "";
      def = {
        key: ch,
        code,
        keyCode: upper.charCodeAt(0),
        text: modifiers & (2 | 4) ? undefined : ch,
      };
    } else if (/^F([1-9]|1[0-2])$/.test(mainKey)) {
      const n = parseInt(mainKey.slice(1), 10);
      def = { key: mainKey, code: mainKey, keyCode: 111 + n };
    } else {
      def = { key: mainKey, code: mainKey, keyCode: 0 };
    }
  }

  const base = {
    modifiers,
    key: def.key,
    code: def.code || undefined,
    windowsVirtualKeyCode: def.keyCode || undefined,
    nativeVirtualKeyCode: def.keyCode || undefined,
  };

  if (def.text && !(modifiers & (2 | 4))) {
    await sendCDP(tabId, "Input.dispatchKeyEvent", {
      ...base,
      type: "keyDown",
      text: def.text,
      unmodifiedText: def.text,
    });
  } else {
    await sendCDP(tabId, "Input.dispatchKeyEvent", { ...base, type: "rawKeyDown" });
  }
  await sendCDP(tabId, "Input.dispatchKeyEvent", { ...base, type: "keyUp" });
}

async function doClick(tabId, { uid, dblClick = false, button = "left" }) {
  const ref = await resolveNodeByUid(tabId, uid);
  const state = attachedTabs.get(tabId);
  const { x, y } = await getElementCenter(tabId, ref.backendDOMNodeId);
  const btn = button === "right" ? "right" : button === "middle" ? "middle" : "left";
  const buttonsMask = btn === "right" ? 2 : btn === "middle" ? 4 : 1;

  await sendCDP(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x, y });
  const clicks = dblClick ? 2 : 1;
  for (let c = 1; c <= clicks; c++) {
    await sendCDP(tabId, "Input.dispatchMouseEvent", {
      type: "mousePressed",
      x,
      y,
      button: btn,
      buttons: buttonsMask,
      clickCount: c,
    });
    // Race mouseReleased against a short timeout if a JS alert/confirm dialog blocks CDP
    const releasePromise = sendCDP(tabId, "Input.dispatchMouseEvent", {
      type: "mouseReleased",
      x,
      y,
      button: btn,
      buttons: 0,
      clickCount: c,
    });
    await Promise.race([releasePromise, sleep(2500)]);
    if (state?.pendingDialog) break;
  }
  await sleep(50);
  const out = { clicked: uid, role: ref.role, name: ref.name, x: Math.round(x), y: Math.round(y) };
  if (state?.pendingDialog) {
    out.dialogOpened = state.pendingDialog;
  }
  return out;
}

async function doFill(tabId, { uid, value, submit = false }) {
  const ref = await resolveNodeByUid(tabId, uid);
  const strVal = String(value ?? "");

  const { object } = await sendCDP(tabId, "DOM.resolveNode", {
    backendNodeId: ref.backendDOMNodeId,
  });
  if (!object?.objectId) {
    throw new Error(`Element "${uid}" is no longer in the DOM.`);
  }

  // Handle <select> directly
  const selectRes = await sendCDP(tabId, "Runtime.callFunctionOn", {
    objectId: object.objectId,
    arguments: [{ value: strVal }],
    functionDeclaration: `function(val) {
      if (this.tagName !== "SELECT") return { isSelect: false };
      let matched = false;
      for (const opt of this.options) {
        if (opt.value === val || opt.textContent.trim() === val) {
          this.value = opt.value;
          matched = true;
          break;
        }
      }
      if (!matched) return { isSelect: true, error: "No option matches " + val };
      this.dispatchEvent(new Event("input", { bubbles: true }));
      this.dispatchEvent(new Event("change", { bubbles: true }));
      return { isSelect: true, value: this.value };
    }`,
    returnByValue: true,
  });
  const sel = selectRes?.result?.value;
  if (sel?.isSelect) {
    if (sel.error) throw new Error(sel.error);
    return { filled: uid, value: sel.value };
  }

  // Focus + click + select-all + delete + insertText (works with React/Vue controlled inputs & contenteditable)
  try {
    const { x, y } = await getElementCenter(tabId, ref.backendDOMNodeId);
    await sendCDP(tabId, "Input.dispatchMouseEvent", {
      type: "mousePressed",
      x,
      y,
      button: "left",
      buttons: 1,
      clickCount: 1,
    });
    await sendCDP(tabId, "Input.dispatchMouseEvent", {
      type: "mouseReleased",
      x,
      y,
      button: "left",
      buttons: 0,
      clickCount: 1,
    });
  } catch (_) {}

  try {
    await sendCDP(tabId, "DOM.focus", { backendNodeId: ref.backendDOMNodeId });
  } catch (_) {}

  await sendCDP(tabId, "Runtime.callFunctionOn", {
    objectId: object.objectId,
    functionDeclaration: `function() {
      if (this.focus) this.focus();
      if (typeof this.select === "function") {
        this.select();
      } else if (this.isContentEditable) {
        const range = document.createRange();
        range.selectNodeContents(this);
        const sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
      }
    }`,
    returnByValue: true,
  });

  await dispatchKeyCombo(tabId, "Backspace");
  if (strVal.length > 0) {
    await sendCDP(tabId, "Input.insertText", { text: strVal });
  }
  if (submit) {
    await dispatchKeyCombo(tabId, "Enter");
  }
  await sleep(40);
  return { filled: uid, length: strVal.length, submitted: Boolean(submit) };
}

// ---------------------------------------------------------------------------
// Main tool dispatcher
// ---------------------------------------------------------------------------

async function dispatchTool(tool, params) {
  switch (tool) {
    case "list_pages": {
      const tabs = await chrome.tabs.query({});
      return {
        profile: currentProfile,
        pages: tabs.map((t) => ({
          tabId: t.id,
          windowId: t.windowId,
          index: t.index,
          title: t.title || "",
          url: t.url || "",
          active: Boolean(t.active),
          pinned: Boolean(t.pinned),
          attached: attachedTabs.has(t.id),
        })),
      };
    }

    case "new_page": {
      const url = params.url || "about:blank";
      const background = Boolean(params.background);
      const tab = await chrome.tabs.create({ url, active: !background });
      let finalTab = tab;
      if (url && url !== "about:blank") {
        const waited = await waitForNewTabComplete(tab.id, params.timeout || 15000);
        if (waited) finalTab = waited;
      }
      return {
        tabId: finalTab.id,
        windowId: finalTab.windowId,
        title: finalTab.title || "",
        url: finalTab.url || url,
        active: Boolean(finalTab.active),
      };
    }

    case "select_page": {
      const tabId = await resolveTabId(params.tabId);
      const tab = await chrome.tabs.update(tabId, { active: true });
      if (tab.windowId !== undefined) {
        try {
          await chrome.windows.update(tab.windowId, { focused: true });
        } catch (_) {}
      }
      return { tabId: tab.id, title: tab.title || "", url: tab.url || "" };
    }

    case "close_page": {
      const tabId = await resolveTabId(params.tabId);
      await detachTab(tabId);
      await chrome.tabs.remove(tabId);
      return { closed: tabId };
    }

    case "detach_page": {
      if (typeof params.tabId === "number") {
        const ok = await detachTab(params.tabId);
        return { detached: ok ? [params.tabId] : [] };
      }
      const count = await detachAllTabs();
      return { detachedCount: count };
    }

    case "navigate_page": {
      const tabId = await resolveTabId(params.tabId);
      const navType = params.type || (params.url ? "url" : "reload");
      const timeout = params.timeout || 15000;
      const state = attachedTabs.get(tabId);
      if (state) state.refs.clear();

      if (navType === "url") {
        if (!params.url) throw new Error("navigate_page with type='url' requires url.");
        const t = await runAndWaitForNavigation(
          tabId,
          () => chrome.tabs.update(tabId, { url: params.url }),
          timeout
        );
        return { tabId, title: t?.title || "", url: t?.url || params.url };
      }
      if (navType === "back") {
        const t = await runAndWaitForNavigation(
          tabId,
          () => chrome.tabs.goBack(tabId),
          Math.min(timeout, 8000)
        );
        return { tabId, title: t?.title || "", url: t?.url || "" };
      }
      if (navType === "forward") {
        const t = await runAndWaitForNavigation(
          tabId,
          () => chrome.tabs.goForward(tabId),
          Math.min(timeout, 8000)
        );
        return { tabId, title: t?.title || "", url: t?.url || "" };
      }
      if (navType === "reload") {
        const t = await runAndWaitForNavigation(
          tabId,
          () => chrome.tabs.reload(tabId, { bypassCache: Boolean(params.ignoreCache) }),
          timeout
        );
        return { tabId, title: t?.title || "", url: t?.url || "" };
      }
      throw new Error(`Unsupported navigate_page type: ${navType}`);
    }

    case "take_snapshot": {
      const tabId = await resolveTabId(params.tabId);
      const text = await takeSnapshot(tabId, {
        verbose: Boolean(params.verbose),
        maxChars: params.maxChars || 60000,
      });
      return { tabId, snapshot: text };
    }

    case "click": {
      const tabId = await resolveTabId(params.tabId);
      return await doClick(tabId, params);
    }

    case "hover": {
      const tabId = await resolveTabId(params.tabId);
      const ref = await resolveNodeByUid(tabId, params.uid);
      const { x, y } = await getElementCenter(tabId, ref.backendDOMNodeId);
      await sendCDP(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x, y });
      return { hovered: params.uid, x: Math.round(x), y: Math.round(y) };
    }

    case "fill": {
      const tabId = await resolveTabId(params.tabId);
      return await doFill(tabId, params);
    }

    case "fill_form": {
      const tabId = await resolveTabId(params.tabId);
      const elements = Array.isArray(params.elements) ? params.elements : [];
      const results = [];
      for (const el of elements) {
        results.push(await doFill(tabId, el));
      }
      return { filled: results };
    }

    case "type_text": {
      const tabId = await resolveTabId(params.tabId);
      await ensureAttached(tabId);
      const text = String(params.text ?? "");
      if (text.length > 0) {
        await sendCDP(tabId, "Input.insertText", { text });
      }
      if (params.submitKey) {
        await dispatchKeyCombo(tabId, params.submitKey);
      }
      return { typed: text.length, submitKey: params.submitKey || null };
    }

    case "press_key": {
      const tabId = await resolveTabId(params.tabId);
      await ensureAttached(tabId);
      await dispatchKeyCombo(tabId, params.key);
      return { pressed: params.key };
    }

    case "scroll": {
      const tabId = await resolveTabId(params.tabId);
      await ensureAttached(tabId);
      const dir = params.direction || "down";
      const amount = typeof params.amount === "number" ? params.amount : 600;
      if (params.uid) {
        const ref = await resolveNodeByUid(tabId, params.uid);
        const { object } = await sendCDP(tabId, "DOM.resolveNode", {
          backendNodeId: ref.backendDOMNodeId,
        });
        await sendCDP(tabId, "Runtime.callFunctionOn", {
          objectId: object.objectId,
          arguments: [{ value: dir }, { value: amount }],
          functionDeclaration: `function(d, a) {
            if (d === "top") this.scrollTop = 0;
            else if (d === "bottom") this.scrollTop = this.scrollHeight;
            else if (d === "down") this.scrollBy(0, a);
            else if (d === "up") this.scrollBy(0, -a);
            else if (d === "right") this.scrollBy(a, 0);
            else if (d === "left") this.scrollBy(-a, 0);
          }`,
          returnByValue: true,
        });
      } else {
        await sendCDP(tabId, "Runtime.evaluate", {
          expression: `(() => {
            const d = ${JSON.stringify(dir)}, a = ${Number(amount)};
            if (d === "top") window.scrollTo(0, 0);
            else if (d === "bottom") window.scrollTo(0, document.documentElement.scrollHeight);
            else if (d === "down") window.scrollBy(0, a);
            else if (d === "up") window.scrollBy(0, -a);
            else if (d === "right") window.scrollBy(a, 0);
            else if (d === "left") window.scrollBy(-a, 0);
            return { x: Math.round(window.scrollX), y: Math.round(window.scrollY) };
          })()`,
          returnByValue: true,
        });
      }
      return { scrolled: dir, amount };
    }

    case "wait_for": {
      const tabId = await resolveTabId(params.tabId);
      await ensureAttached(tabId);
      const targets = Array.isArray(params.text) ? params.text : [String(params.text || "")];
      const timeout = params.timeout || 10000;
      const deadline = Date.now() + timeout;
      while (Date.now() < deadline) {
        const res = await sendCDP(tabId, "Runtime.evaluate", {
          expression: "document.body ? document.body.innerText : ''",
          returnByValue: true,
        });
        const body = String(res?.result?.value || "");
        for (const t of targets) {
          if (t && body.includes(t)) {
            return { found: t, tabId };
          }
        }
        await sleep(250);
      }
      throw new Error(`Timed out after ${timeout}ms waiting for text: ${JSON.stringify(targets)}`);
    }

    case "handle_dialog": {
      const tabId = await resolveTabId(params.tabId);
      const state = await ensureAttached(tabId);
      const accept = params.action === "accept";
      await sendCDP(tabId, "Page.handleJavaScriptDialog", {
        accept,
        promptText: params.promptText !== undefined ? String(params.promptText) : undefined,
      });
      state.pendingDialog = null;
      return { handled: accept ? "accepted" : "dismissed" };
    }

    case "take_screenshot": {
      const tabId = await resolveTabId(params.tabId);
      await ensureAttached(tabId);
      const format = ["png", "jpeg", "webp"].includes(params.format) ? params.format : "png";
      const opts = { format };
      if (format !== "png" && typeof params.quality === "number") {
        opts.quality = Math.max(0, Math.min(100, Math.round(params.quality)));
      }
      if (params.uid) {
        const ref = await resolveNodeByUid(tabId, params.uid);
        const { object } = await sendCDP(tabId, "DOM.resolveNode", {
          backendNodeId: ref.backendDOMNodeId,
        });
        const res = await sendCDP(tabId, "Runtime.callFunctionOn", {
          objectId: object.objectId,
          functionDeclaration: `function() {
            if (this.scrollIntoView) this.scrollIntoView({ block: "center", inline: "center" });
            const r = this.getBoundingClientRect();
            return { x: r.left + window.scrollX, y: r.top + window.scrollY, width: r.width, height: r.height };
          }`,
          returnByValue: true,
        });
        const r = res?.result?.value;
        if (!r || r.width <= 0 || r.height <= 0) {
          throw new Error(`Element "${params.uid}" has zero size.`);
        }
        opts.clip = { x: r.x, y: r.y, width: r.width, height: r.height, scale: 1 };
        opts.captureBeyondViewport = true;
      } else if (params.fullPage) {
        const metrics = await sendCDP(tabId, "Page.getLayoutMetrics");
        const size = metrics.cssContentSize || metrics.contentSize;
        if (size) {
          opts.clip = { x: 0, y: 0, width: size.width, height: size.height, scale: 1 };
          opts.captureBeyondViewport = true;
        }
      }
      const { data } = await sendCDP(tabId, "Page.captureScreenshot", opts);
      return { tabId, mimeType: `image/${format}`, data };
    }

    case "evaluate_script": {
      const tabId = await resolveTabId(params.tabId);
      await ensureAttached(tabId);
      const fnStr = String(params.function || "");
      if (!fnStr.trim()) throw new Error("evaluate_script requires a function string.");
      const callArgs = [];
      for (const a of Array.isArray(params.args) ? params.args : []) {
        if (a && typeof a === "object" && typeof a.uid === "string") {
          const ref = await resolveNodeByUid(tabId, a.uid);
          const { object } = await sendCDP(tabId, "DOM.resolveNode", {
            backendNodeId: ref.backendDOMNodeId,
          });
          if (!object?.objectId) throw new Error(`Element "${a.uid}" not in DOM.`);
          callArgs.push({ objectId: object.objectId });
        } else {
          callArgs.push({ value: a });
        }
      }
      const win = await sendCDP(tabId, "Runtime.evaluate", { expression: "window" });
      const res = await sendCDP(tabId, "Runtime.callFunctionOn", {
        objectId: win.result.objectId,
        functionDeclaration: `async function(...args) {
          const fn = (${fnStr});
          return typeof fn === "function" ? await fn(...args) : fn;
        }`,
        arguments: callArgs,
        awaitPromise: true,
        returnByValue: true,
      });
      if (res.exceptionDetails) {
        const msg =
          res.exceptionDetails.exception?.description ||
          res.exceptionDetails.text ||
          "Script threw an exception";
        throw new Error(msg);
      }
      return { tabId, value: res.result?.value ?? null };
    }

    case "list_console_messages": {
      const tabId = await resolveTabId(params.tabId);
      const state = await ensureAttached(tabId);
      const limit = Math.max(1, Math.min(MAX_CONSOLE, params.limit || 50));
      return { tabId, messages: state.console.slice(-limit) };
    }

    case "list_network_requests": {
      const tabId = await resolveTabId(params.tabId);
      const state = await ensureAttached(tabId);
      const limit = Math.max(1, Math.min(MAX_NETWORK, params.limit || 50));
      const types = Array.isArray(params.resourceTypes) && params.resourceTypes.length > 0
        ? new Set(params.resourceTypes.map((t) => String(t).toLowerCase()))
        : null;
      const items = [];
      for (const reqId of state.networkOrder) {
        const r = state.network.get(reqId);
        if (!r) continue;
        if (types && !types.has(String(r.resourceType).toLowerCase())) continue;
        items.push({
          reqId: r.reqId,
          method: r.method,
          url: r.url,
          resourceType: r.resourceType,
          status: r.status,
          statusText: r.statusText,
          mimeType: r.mimeType,
          failed: r.failed,
          errorText: r.errorText,
        });
      }
      return { tabId, requests: items.slice(-limit) };
    }

    case "get_network_request": {
      const tabId = await resolveTabId(params.tabId);
      const state = await ensureAttached(tabId);
      const rec = state.network.get(params.reqId);
      if (!rec) throw new Error(`Unknown network reqId: ${params.reqId}`);
      const out = { ...rec };
      if (params.includeBody !== false) {
        try {
          const body = await sendCDP(tabId, "Network.getResponseBody", {
            requestId: params.reqId,
          });
          out.responseBody = body.base64Encoded
            ? `[base64 ${body.body.length} chars]`
            : String(body.body || "").slice(0, 32000);
        } catch (err) {
          out.responseBodyError = String(err?.message || err);
        }
      }
      return { tabId, request: out };
    }

    default:
      throw new Error(`Unknown tool: ${tool}`);
  }
}

// ---------------------------------------------------------------------------
// Popup messaging & lifecycle hooks
// ---------------------------------------------------------------------------

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  (async () => {
    if (msg?.action === "getStatus") {
      sendResponse({
        profile: currentProfile,
        enabled: bridgeEnabled,
        connected,
        lastError,
        attachedCount: attachedTabs.size,
      });
      return;
    }
    if (msg?.action === "setProfile") {
      const next = ALLOWED_PROFILES.has(msg.profile) ? msg.profile : null;
      await chrome.storage.local.set({ profile: next, enabled: true });
      currentProfile = next;
      bridgeEnabled = true;
      disconnectNative();
      connectNative();
      sendResponse({ ok: true, profile: currentProfile });
      return;
    }
    if (msg?.action === "setEnabled") {
      bridgeEnabled = Boolean(msg.enabled);
      await chrome.storage.local.set({ enabled: bridgeEnabled });
      if (bridgeEnabled) {
        connectNative();
      } else {
        await detachAllTabs();
        disconnectNative();
      }
      sendResponse({ ok: true, enabled: bridgeEnabled });
      return;
    }
    if (msg?.action === "detachAll") {
      const count = await detachAllTabs();
      sendResponse({ ok: true, detached: count });
      return;
    }
    sendResponse({ ok: false, error: "unknown action" });
  })();
  return true;
});

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name !== KEEPALIVE_ALARM) return;
  await loadConfig();
  if (bridgeEnabled && ALLOWED_PROFILES.has(currentProfile)) {
    if (!nativePort) {
      connectNative();
    } else {
      try {
        postNative({ type: "ping", ts: Date.now() });
      } catch (_) {
        disconnectNative();
        connectNative();
      }
    }
  }
  const now = Date.now();
  for (const [tabId, state] of [...attachedTabs.entries()]) {
    if (now - state.lastUsedAt > IDLE_DETACH_MS) {
      await detachTab(tabId);
    }
  }
});

async function init() {
  await loadConfig();
  chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 0.5 });
  connectNative();
}

chrome.runtime.onInstalled.addListener(() => {
  init();
});

chrome.runtime.onStartup.addListener(() => {
  init();
});

init();
