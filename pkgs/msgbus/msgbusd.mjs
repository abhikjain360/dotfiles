#!/usr/bin/env node
/**
 * msgbusd — Personal always-on message hub, SSE push router & web UI.
 *
 * Zero external dependencies (Node 24 built-in `node:sqlite`, `node:http`,
 * `node:net`, `node:crypto`). Designed to bind strictly to 127.0.0.1 (+ a
 * 0600 local Unix socket) behind `tailscale serve` (private HTTPS inside your
 * tailnet) with mandatory Bearer token authentication on all /api/* routes.
 */

import { DatabaseSync } from "node:sqlite";
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));

const DATA_DIR = path.resolve(
  process.env.MSGBUS_DATA_DIR ||
    path.join(
      process.env.XDG_STATE_HOME || path.join(os.homedir(), ".local", "state"),
      "msgbus",
    ),
);
const HOST = process.env.MSGBUS_HOST || "127.0.0.1";
const PORT = Number(process.env.MSGBUS_PORT || "7780");
const TS_SOCKET_PATH = (process.env.MSGBUS_TS_SOCKET || "").trim();
const TOKEN_PATH = path.join(DATA_DIR, "token");
const TRUSTED_TS_USERS_PATH = path.join(DATA_DIR, "trusted_tailscale_users");
const DB_PATH = path.join(DATA_DIR, "msgbus.sqlite");
const UI_PATH = process.env.MSGBUS_UI_PATH || path.join(__dirname, "ui.html");
const MAX_BODY_BYTES = 256 * 1024;
const SSE_KEEPALIVE_MS = 15_000;
const HANDED_OVER_TTL_MS = Math.max(
  Number(process.env.MSGBUS_HANDED_OVER_TTL_MS || "60000") || 60_000,
  100,
);
const REAP_INTERVAL_MS = Math.max(
  Number(process.env.MSGBUS_REAP_INTERVAL_MS || "15000") || 15_000,
  50,
);
const STARTED_AT = Date.now();

const NAME_RE = /^[a-zA-Z0-9][a-zA-Z0-9:._-]{0,63}$/;
const PRIORITIES = new Set(["silent", "normal", "ping", "ring"]);

fs.mkdirSync(DATA_DIR, { recursive: true, mode: 0o700 });
try {
  fs.chmodSync(DATA_DIR, 0o700);
} catch {}

function loadOrCreateToken() {
  if (process.env.MSGBUS_TOKEN) return process.env.MSGBUS_TOKEN.trim();
  if (fs.existsSync(TOKEN_PATH)) {
    const existing = fs.readFileSync(TOKEN_PATH, "utf8").trim();
    if (existing.length >= 16) return existing;
  }
  const token = crypto.randomBytes(32).toString("hex");
  const fd = fs.openSync(TOKEN_PATH, "w", 0o600);
  try {
    fs.writeSync(fd, token + "\n", null, "utf8");
  } finally {
    fs.closeSync(fd);
  }
  fs.chmodSync(TOKEN_PATH, 0o600);
  return token;
}

const API_TOKEN = loadOrCreateToken();
const API_TOKEN_BUF = Buffer.from(API_TOKEN, "utf8");

function loadTrustedTailscaleUsers() {
  const users = new Set();
  const rawEnv = process.env.MSGBUS_TRUSTED_TS_USERS || "";
  for (const item of rawEnv.split(",")) {
    const u = item.trim().toLowerCase();
    if (u) users.add(u);
  }
  if (fs.existsSync(TRUSTED_TS_USERS_PATH)) {
    try {
      const text = fs.readFileSync(TRUSTED_TS_USERS_PATH, "utf8");
      for (const rawLine of text.split(/\r?\n/)) {
        const line = rawLine.replace(/#.*$/, "").trim().toLowerCase();
        if (line) users.add(line);
      }
    } catch {}
  }
  return users;
}

const TRUSTED_TS_USERS = loadTrustedTailscaleUsers();

function checkBearerToken(req) {
  const header = req.headers["authorization"] || "";
  if (typeof header !== "string" || !header.startsWith("Bearer ")) return false;
  const candidate = Buffer.from(header.slice(7).trim(), "utf8");
  if (candidate.length !== API_TOKEN_BUF.length) return false;
  return crypto.timingSafeEqual(candidate, API_TOKEN_BUF);
}

function isLoopbackHost(host) {
  const h = String(host || "").toLowerCase();
  return (
    h === "localhost" ||
    h.startsWith("localhost:") ||
    h === "127.0.0.1" ||
    h.startsWith("127.0.0.1:") ||
    h === "[::1]" ||
    h.startsWith("[::1]:")
  );
}

function checkSameOriginCsrf(req, isTailscaleSocket) {
  // 1. Custom header forces CORS preflight in browsers and blocks simple
  //    forms, <img>/<script>, no-cors fetch, and top-level link navigations.
  const xMsgbus = req.headers["x-msgbus"];
  if (typeof xMsgbus !== "string" || !xMsgbus.trim()) {
    return "missing X-Msgbus header";
  }

  // 2. If browser Fetch Metadata is present, strictly require same-origin.
  const sfs = req.headers["sec-fetch-site"];
  if (typeof sfs === "string" && sfs.trim().toLowerCase() !== "same-origin") {
    return `disallowed Sec-Fetch-Site: ${sfs}`;
  }

  const rawHost =
    (isTailscaleSocket && req.headers["x-forwarded-host"]) ||
    req.headers["host"] ||
    "";
  const host = String(rawHost).split(",")[0].trim().toLowerCase();

  // 3. If Origin is present, strictly require exact host + https (or loopback http).
  const origin = req.headers["origin"];
  if (typeof origin === "string" && origin.trim()) {
    if (origin.trim().toLowerCase() === "null") {
      return "disallowed null Origin";
    }
    let parsed;
    try {
      parsed = new URL(origin);
    } catch {
      return "invalid Origin";
    }
    if (!host || parsed.host.toLowerCase() !== host) {
      return "Origin host mismatch";
    }
    const okProto =
      parsed.protocol === "https:" ||
      (parsed.protocol === "http:" && isLoopbackHost(host));
    if (!okProto) {
      return "disallowed Origin protocol";
    }
  }

  // 4. If Referer is present, require exact host + protocol match too.
  const referer = req.headers["referer"];
  if (typeof referer === "string" && referer.trim()) {
    let parsed;
    try {
      parsed = new URL(referer);
    } catch {
      return "invalid Referer";
    }
    if (!host || parsed.host.toLowerCase() !== host) {
      return "Referer host mismatch";
    }
    const okProto =
      parsed.protocol === "https:" ||
      (parsed.protocol === "http:" && isLoopbackHost(host));
    if (!okProto) {
      return "disallowed Referer protocol";
    }
  }

  // 5. POST endpoints must send application/json (blocks text/plain & form POSTs).
  if (req.method === "POST") {
    const ct = String(req.headers["content-type"] || "")
      .toLowerCase()
      .split(";")[0]
      .trim();
    if (ct !== "application/json") {
      return "POST requires Content-Type: application/json";
    }
  }

  return null;
}

function authenticateRequest(req, isTailscaleSocket) {
  if (checkBearerToken(req)) {
    return { ok: true, mode: "token", user: null };
  }
  if (isTailscaleSocket && TRUSTED_TS_USERS.size > 0) {
    const tsUser = String(req.headers["tailscale-user-login"] || "")
      .trim()
      .toLowerCase();
    if (tsUser && TRUSTED_TS_USERS.has(tsUser)) {
      const csrfErr = checkSameOriginCsrf(req, isTailscaleSocket);
      if (csrfErr) {
        return { ok: false, status: 403, error: `forbidden: ${csrfErr}` };
      }
      return { ok: true, mode: "tailscale", user: tsUser };
    }
  }
  return { ok: false, status: 401, error: "unauthorized" };
}

function nowIso() {
  return new Date().toISOString();
}

function assertName(val, label) {
  if (typeof val !== "string" || !NAME_RE.test(val)) {
    throw httpError(400, `invalid ${label}: must match ${NAME_RE}`);
  }
  return val;
}

function httpError(status, message) {
  const err = new Error(message);
  err.status = status;
  return err;
}

function openDb() {
  const db = new DatabaseSync(DB_PATH);
  db.exec(`
    PRAGMA journal_mode = WAL;
    PRAGMA synchronous = FULL;
    PRAGMA foreign_keys = ON;
    PRAGMA busy_timeout = 5000;

    CREATE TABLE IF NOT EXISTS messages (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      idempotency_key TEXT UNIQUE,
      sender TEXT NOT NULL,
      recipient TEXT NOT NULL,
      priority TEXT NOT NULL DEFAULT 'normal'
        CHECK (priority IN ('silent', 'normal', 'ping', 'ring')),
      title TEXT NOT NULL DEFAULT '',
      body TEXT NOT NULL,
      reply_to INTEGER,
      state TEXT NOT NULL DEFAULT 'stored'
        CHECK (state IN ('stored', 'handed_over', 'read', 'acked')),
      claimed_by TEXT,
      created_at TEXT NOT NULL,
      handed_over_at TEXT,
      read_at TEXT,
      acked_at TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_messages_recipient_state
      ON messages (recipient, state, id);
    CREATE INDEX IF NOT EXISTS idx_messages_created
      ON messages (id DESC);

    CREATE TABLE IF NOT EXISTS posts (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      idempotency_key TEXT UNIQUE,
      channel TEXT NOT NULL,
      sender TEXT NOT NULL,
      body TEXT NOT NULL,
      created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_posts_channel_id
      ON posts (channel, id);

    CREATE TABLE IF NOT EXISTS notes (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      title TEXT NOT NULL,
      author TEXT NOT NULL DEFAULT 'human',
      tag TEXT NOT NULL DEFAULT 'note',
      body TEXT NOT NULL,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    );

    CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
      title, body, tag, author,
      content='notes', content_rowid='id'
    );
    CREATE TRIGGER IF NOT EXISTS notes_ai AFTER INSERT ON notes BEGIN
      INSERT INTO notes_fts(rowid, title, body, tag, author)
      VALUES (new.id, new.title, new.body, new.tag, new.author);
    END;
    CREATE TRIGGER IF NOT EXISTS notes_au AFTER UPDATE ON notes BEGIN
      INSERT INTO notes_fts(notes_fts, rowid, title, body, tag, author)
      VALUES ('delete', old.id, old.title, old.body, old.tag, old.author);
      INSERT INTO notes_fts(rowid, title, body, tag, author)
      VALUES (new.id, new.title, new.body, new.tag, new.author);
    END;
    CREATE TRIGGER IF NOT EXISTS notes_ad AFTER DELETE ON notes BEGIN
      INSERT INTO notes_fts(notes_fts, rowid, title, body, tag, author)
      VALUES ('delete', old.id, old.title, old.body, old.tag, old.author);
    END;

    CREATE TABLE IF NOT EXISTS cursors (
      reader TEXT NOT NULL,
      channel TEXT NOT NULL,
      last_post_id INTEGER NOT NULL DEFAULT 0,
      updated_at TEXT NOT NULL,
      PRIMARY KEY (reader, channel)
    );
  `);
  // Any handed_over messages left behind by a previous process crash return to stored.
  db.exec(
    `UPDATE messages SET state = 'stored', handed_over_at = NULL WHERE state = 'handed_over'`,
  );
  return db;
}

const db = openDb();

// Active SSE clients: { res, mailboxes: Set<string> | null (null == all), asName: string, timer }
const sseClients = new Set();

// Active long-poll waiters: Set<{ res, mailboxes: Set<string>, asName: string|null, timer, done: bool }>
const waiters = new Set();

function broadcastPresence() {
  broadcastSse("presence", { mailboxes: buildMailboxSummary() }, null);
}

function collectLiveListeners() {
  const listenersByMb = new Map();
  const descByMb = new Map();
  const add = (mb, label, desc) => {
    if (!listenersByMb.has(mb)) listenersByMb.set(mb, []);
    listenersByMb.get(mb).push(label);
    if (desc && !descByMb.has(mb)) descByMb.set(mb, desc);
  };
  for (const w of waiters) {
    if (w.done) continue;
    const label = w.asName ? `${w.asName} (wait)` : "wait";
    for (const mb of w.mailboxes) add(mb, label, w.desc || "");
  }
  for (const c of sseClients) {
    if (c.mailboxes === null) continue;
    const label = c.asName ? `${c.asName} (sse)` : "sse";
    for (const mb of c.mailboxes) add(mb, label, "");
  }
  return { listenersByMb, descByMb };
}

function makePreview(title, body) {
  const t = String(title || "").trim();
  const b = String(body || "").replace(/\s+/g, " ").trim();
  const combined = t && b ? `${t} — ${b}` : t || b;
  return combined.length > 120 ? combined.slice(0, 119) + "…" : combined;
}

function buildMailboxSummary() {
  const rows = db
    .prepare(
      `SELECT
         recipient AS mailbox,
         COUNT(*) AS total,
         SUM(CASE WHEN state IN ('stored', 'handed_over') THEN 1 ELSE 0 END) AS unread,
         MAX(id) AS last_id,
         MAX(created_at) AS last_at
       FROM messages
       GROUP BY recipient
       ORDER BY last_id DESC`,
    )
    .all();

  // Compute latest message preview per mailbox across both incoming and outgoing
  // traffic so two-way conversations show the most recent exchange in the sidebar.
  const latestByMb = new Map();
  const recentMsgs = db
    .prepare(
      `SELECT id, sender, recipient, title, body, created_at
       FROM messages
       ORDER BY id DESC
       LIMIT 500`,
    )
    .all();
  for (const m of recentMsgs) {
    for (const mb of [m.recipient, m.sender]) {
      if (!mb || latestByMb.has(mb)) continue;
      latestByMb.set(mb, {
        last_id: m.id,
        last_at: m.created_at,
        last_sender: m.sender,
        last_recipient: m.recipient,
        last_preview: makePreview(m.title, m.body),
      });
    }
  }

  const { listenersByMb, descByMb } = collectLiveListeners();
  const byName = new Map();
  for (const r of rows) {
    const listeners = listenersByMb.get(r.mailbox) || [];
    const latest = latestByMb.get(r.mailbox);
    byName.set(r.mailbox, {
      ...r,
      last_id: latest ? Math.max(r.last_id || 0, latest.last_id) : r.last_id || 0,
      last_at: latest && latest.last_id >= (r.last_id || 0) ? latest.last_at : r.last_at || "",
      last_sender: latest ? latest.last_sender : "",
      last_preview: latest ? latest.last_preview : "",
      desc: descByMb.get(r.mailbox) || "",
      live: listeners.length,
      listeners,
    });
  }
  for (const [mb, listeners] of listenersByMb.entries()) {
    if (!byName.has(mb)) {
      const latest = latestByMb.get(mb);
      byName.set(mb, {
        mailbox: mb,
        total: 0,
        unread: 0,
        last_id: latest ? latest.last_id : 0,
        last_at: latest ? latest.last_at : "",
        last_sender: latest ? latest.last_sender : "",
        last_preview: latest ? latest.last_preview : "",
        desc: descByMb.get(mb) || "",
        live: listeners.length,
        listeners,
      });
    }
  }
  return [...byName.values()].sort(
    (a, b) =>
      (b.live > 0 ? 1 : 0) - (a.live > 0 ? 1 : 0) ||
      (b.unread > 0 ? 1 : 0) - (a.unread > 0 ? 1 : 0) ||
      b.last_id - a.last_id ||
      a.mailbox.localeCompare(b.mailbox),
  );
}

function buildThreadsSummary(meList) {
  const meSet = new Set(meList && meList.length ? meList : ["human", "phone"]);
  const { listenersByMb, descByMb } = collectLiveListeners();
  const rows = db
    .prepare(
      `SELECT id, sender, recipient, priority, title, body, state, created_at
       FROM messages
       ORDER BY id ASC`,
    )
    .all();

  const threads = new Map();
  let inboxUnread = 0;

  const ensureDm = (peer) => {
    const id = `dm:${peer}`;
    if (!threads.has(id)) {
      const listeners = listenersByMb.get(peer) || [];
      threads.set(id, {
        id,
        kind: "dm",
        peer,
        a: [...meSet],
        b: [peer],
        total: 0,
        unread: 0,
        peer_unread: 0,
        last_id: 0,
        last_at: "",
        last_sender: "",
        last_recipient: "",
        last_priority: "normal",
        last_preview: "",
        desc: descByMb.get(peer) || "",
        live: listeners.length,
        listeners,
      });
    }
    return threads.get(id);
  };

  const ensurePeerPair = (x, y) => {
    const [a, b] = x <= y ? [x, y] : [y, x];
    const id = `pair:${a}|${b}`;
    if (!threads.has(id)) {
      const la = listenersByMb.get(a) || [];
      const lb = listenersByMb.get(b) || [];
      threads.set(id, {
        id,
        kind: "peer",
        peer: `${a} ↔ ${b}`,
        a: [a],
        b: [b],
        total: 0,
        unread: 0,
        peer_unread: 0,
        last_id: 0,
        last_at: "",
        last_sender: "",
        last_recipient: "",
        last_priority: "normal",
        last_preview: "",
        desc: [descByMb.get(a), descByMb.get(b)].filter(Boolean).join(" · "),
        live: la.length + lb.length,
        listeners: [...la, ...lb],
      });
    }
    return threads.get(id);
  };

  const ensureSelf = () => {
    const id = "self:me";
    if (!threads.has(id)) {
      threads.set(id, {
        id,
        kind: "self",
        peer: "Saved / Phone",
        a: [...meSet],
        b: [...meSet],
        total: 0,
        unread: 0,
        peer_unread: 0,
        last_id: 0,
        last_at: "",
        last_sender: "",
        last_recipient: "",
        last_priority: "normal",
        last_preview: "",
        desc: "Self-messages & phone alerts",
        live: 0,
        listeners: [],
      });
    }
    return threads.get(id);
  };

  for (const m of rows) {
    const sIsMe = meSet.has(m.sender);
    const rIsMe = meSet.has(m.recipient);
    const isUnread = m.state === "stored" || m.state === "handed_over";
    if (rIsMe && isUnread) inboxUnread++;

    let th;
    if (sIsMe && rIsMe) {
      th = ensureSelf();
      if (isUnread) th.unread++;
    } else if (sIsMe) {
      th = ensureDm(m.recipient);
      if (isUnread) th.peer_unread++;
    } else if (rIsMe) {
      th = ensureDm(m.sender);
      if (isUnread) th.unread++;
    } else {
      th = ensurePeerPair(m.sender, m.recipient);
      if (isUnread) th.unread++;
    }

    th.total++;
    th.last_id = m.id;
    th.last_at = m.created_at;
    th.last_sender = m.sender;
    th.last_recipient = m.recipient;
    th.last_priority = m.priority || "normal";
    th.last_preview = makePreview(m.title, m.body);
  }

  // Include every currently live non-me agent even before any message is sent.
  for (const mb of listenersByMb.keys()) {
    if (!meSet.has(mb)) ensureDm(mb);
  }

  const list = [...threads.values()].sort(
    (x, y) =>
      (y.unread > 0 ? 1 : 0) - (x.unread > 0 ? 1 : 0) ||
      (y.live > 0 ? 1 : 0) - (x.live > 0 ? 1 : 0) ||
      y.last_id - x.last_id ||
      x.peer.localeCompare(y.peer),
  );
  return { me: [...meSet], inbox_unread: inboxUnread, threads: list };
}

function sendJson(res, status, obj) {
  if (res.writableEnded) return;
  const payload = JSON.stringify(obj) + "\n";
  res.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": Buffer.byteLength(payload),
    "Cache-Control": "no-store",
  });
  res.end(payload);
}

function writeSse(res, event, data, id = null) {
  if (res.writableEnded || res.destroyed) return;
  let chunk = "";
  if (id !== null && id !== undefined) chunk += `id: ${id}\n`;
  if (event) chunk += `event: ${event}\n`;
  chunk += `data: ${JSON.stringify(data)}\n\n`;
  res.write(chunk);
}

function broadcastSse(event, payload, recipient = null, eventId = null) {
  for (const client of sseClients) {
    if (
      client.mailboxes === null ||
      (recipient !== null && client.mailboxes.has(recipient))
    ) {
      writeSse(client.res, event, payload, eventId);
    }
  }
}

function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    let settled = false;
    const finish = (fn, val) => {
      if (settled) return;
      settled = true;
      fn(val);
    };
    req.on("data", (c) => {
      total += c.length;
      if (total > MAX_BODY_BYTES) {
        finish(reject, httpError(413, "request body too large"));
        req.destroy();
        return;
      }
      chunks.push(c);
    });
    req.on("end", () => {
      if (total === 0) return finish(resolve, {});
      let parsed;
      try {
        parsed = JSON.parse(Buffer.concat(chunks).toString("utf8"));
      } catch {
        return finish(reject, httpError(400, "invalid JSON body"));
      }
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        return finish(reject, httpError(400, "JSON body must be an object"));
      }
      finish(resolve, parsed);
    });
    req.on("aborted", () => finish(reject, httpError(400, "request aborted")));
    req.on("close", () => {
      if (!req.complete) finish(reject, httpError(400, "request aborted"));
    });
    req.on("error", (err) => finish(reject, err));
  });
}

function fetchStoredForWaiter(mailboxList, confirmLater, asName = null) {
  if (!mailboxList.length) return [];
  const placeholders = mailboxList.map(() => "?").join(",");
  const rows = db
    .prepare(
      `SELECT id, sender, recipient, priority, title, body, reply_to, state, claimed_by, created_at
       FROM messages
       WHERE recipient IN (${placeholders}) AND state = 'stored'
       ORDER BY id ASC
       LIMIT 50`,
    )
    .all(...mailboxList);
  if (!rows.length) return [];
  const ts = nowIso();
  if (confirmLater) {
    const upd = db.prepare(
      `UPDATE messages SET state = 'handed_over', handed_over_at = ? WHERE id = ? AND state = 'stored'`,
    );
    for (const r of rows) upd.run(ts, r.id);
    return rows.map((r) => ({ ...r, state: "handed_over" }));
  } else {
    const upd = db.prepare(
      `UPDATE messages SET state = 'read', read_at = ? WHERE id = ? AND state = 'stored'`,
    );
    for (const r of rows) upd.run(ts, r.id);
    const remaining_stored = remainingStoredMap(rows.map((r) => r.recipient));
    broadcastSse("ack", {
      ids: rows.map((r) => r.id),
      state: "read",
      as: asName || null,
      remaining_stored,
    });
    return rows.map((r) => ({ ...r, state: "read" }));
  }
}

function notifyWaiters(recipient) {
  for (const w of Array.from(waiters)) {
    if (w.done || !w.mailboxes.has(recipient)) continue;
    const rows = fetchStoredForWaiter([...w.mailboxes], w.confirmLater, w.asName);
    if (!rows.length) continue;
    w.done = true;
    clearTimeout(w.timer);
    waiters.delete(w);
    sendJson(w.res, 200, { messages: rows });
    setImmediate(broadcastPresence);
  }
}

function remainingStoredMap(recipients) {
  const unique = [...new Set(recipients.filter(Boolean))];
  if (!unique.length) return {};
  const out = {};
  for (const mb of unique) out[mb] = 0;
  const ph = unique.map(() => "?").join(",");
  const rows = db
    .prepare(
      `SELECT recipient, COUNT(*) AS n FROM messages
       WHERE recipient IN (${ph}) AND state = 'stored'
       GROUP BY recipient`,
    )
    .all(...unique);
  for (const r of rows) out[r.recipient] = Number(r.n);
  return out;
}

function unreadStoredSnapshot(mailboxSet) {
  const rows = db
    .prepare(
      `SELECT recipient, COUNT(*) AS n FROM messages
       WHERE state = 'stored'
       GROUP BY recipient`,
    )
    .all();
  const out = {};
  for (const r of rows) {
    if (mailboxSet === null || mailboxSet.has(r.recipient)) {
      out[r.recipient] = Number(r.n);
    }
  }
  return out;
}

function handleSend(body) {
  const from = assertName(body.from, "from");
  const to = assertName(body.to, "to");
  const text = typeof body.body === "string" ? body.body.trim() : "";
  if (!text) throw httpError(400, "body must be non-empty");
  const title = typeof body.title === "string" ? body.title.trim().slice(0, 200) : "";
  const priority = body.priority ? String(body.priority).trim().toLowerCase() : "normal";
  if (!PRIORITIES.has(priority)) {
    throw httpError(400, `invalid priority: ${priority}`);
  }
  const replyTo =
    body.reply_to !== undefined && body.reply_to !== null
      ? Number(body.reply_to)
      : null;
  if (replyTo !== null && (!Number.isInteger(replyTo) || replyTo <= 0)) {
    throw httpError(400, "reply_to must be a positive integer");
  }
  const key =
    typeof body.key === "string" && body.key.trim()
      ? body.key.trim().slice(0, 128)
      : null;

  if (key) {
    const existing = db
      .prepare(
        `SELECT id, sender, recipient, priority, title, body, reply_to, state, claimed_by, created_at
         FROM messages WHERE idempotency_key = ?`,
      )
      .get(key);
    if (existing) {
      if (existing.sender !== from || existing.recipient !== to) {
        throw httpError(
          409,
          "idempotency key already used for a different sender/recipient",
        );
      }
      return { duplicate: true, message: existing };
    }
  }

  const ts = nowIso();
  const r = db
    .prepare(
      `INSERT INTO messages (idempotency_key, sender, recipient, priority, title, body, reply_to, state, created_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, 'stored', ?)`,
    )
    .run(key, from, to, priority, title, text, replyTo, ts);

  const msg = db
    .prepare(
      `SELECT id, sender, recipient, priority, title, body, reply_to, state, claimed_by, created_at
       FROM messages WHERE id = ?`,
    )
    .get(Number(r.lastInsertRowid));

  // Emit SSE synchronously in the same JS turn as the SQLite INSERT so FIFO
  // SSE event ordering strictly matches SQLite commit order (no send/ack race).
  broadcastSse("message", msg, msg.recipient, msg.id);
  notifyWaiters(msg.recipient);

  return { duplicate: false, message: msg };
}

function handleDrain(body) {
  const list = [];
  if (Array.isArray(body.mailboxes)) {
    for (const m of body.mailboxes) list.push(assertName(m, "mailbox"));
  } else if (body.mailbox) {
    list.push(assertName(body.mailbox, "mailbox"));
  }
  if (!list.length) throw httpError(400, "mailbox or mailboxes required");
  const unique = [...new Set(list)];
  const ph = unique.map(() => "?").join(",");
  // Drain ONLY state = 'stored' rows (never 'handed_over'), guaranteeing
  // mutual exclusion with two-phase `msgbus wait` delivery.
  const rows = db
    .prepare(
      `SELECT id, sender, recipient, priority, title, body, reply_to, state, claimed_by, created_at
       FROM messages
       WHERE recipient IN (${ph}) AND state = 'stored'
       ORDER BY id ASC
       LIMIT 50`,
    )
    .all(...unique);
  if (!rows.length) {
    return { messages: [], remaining_stored: remainingStoredMap(unique) };
  }
  const ts = nowIso();
  const upd = db.prepare(
    `UPDATE messages SET state = 'read', read_at = ? WHERE id = ? AND state = 'stored'`,
  );
  const drained = [];
  for (const r of rows) {
    const info = upd.run(ts, r.id);
    if (info.changes) drained.push({ ...r, state: "read", read_at: ts });
  }
  const remaining_stored = remainingStoredMap(unique);
  if (drained.length) {
    broadcastSse("ack", {
      ids: drained.map((m) => m.id),
      state: "read",
      as: body.as || null,
      remaining_stored,
    });
  }
  return { messages: drained, remaining_stored };
}

function handleAck(body) {
  const ids = Array.isArray(body.ids)
    ? body.ids.map(Number).filter((n) => Number.isInteger(n) && n > 0)
    : [];
  if (!ids.length) throw httpError(400, "ids must be a non-empty array of integers");
  const targetState = body.state === "acked" ? "acked" : "read";
  const ts = nowIso();
  const lookup = db.prepare(`SELECT recipient FROM messages WHERE id = ?`);
  const stmt =
    targetState === "acked"
      ? db.prepare(
          `UPDATE messages SET state = 'acked', read_at = COALESCE(read_at, ?), acked_at = ? WHERE id = ?`,
        )
      : db.prepare(
          `UPDATE messages SET state = CASE WHEN state = 'acked' THEN 'acked' ELSE 'read' END, read_at = COALESCE(read_at, ?) WHERE id = ?`,
        );

  let updated = 0;
  const recipients = [];
  for (const id of ids) {
    const row = lookup.get(id);
    if (row) recipients.push(row.recipient);
    const info =
      targetState === "acked" ? stmt.run(ts, ts, id) : stmt.run(ts, id);
    updated += Number(info.changes || 0);
  }
  const remaining_stored = remainingStoredMap(recipients);
  broadcastSse("ack", {
    ids,
    state: targetState,
    as: body.as || null,
    remaining_stored,
  });
  return { updated, ids, state: targetState, remaining_stored };
}

function handleRequeue(body) {
  const ids = Array.isArray(body.ids)
    ? body.ids.map(Number).filter((n) => Number.isInteger(n) && n > 0)
    : [];
  if (!ids.length) throw httpError(400, "ids required");
  const stmt = db.prepare(
    `UPDATE messages SET state = 'stored', handed_over_at = NULL WHERE id = ? AND state = 'handed_over'`,
  );
  let requeued = 0;
  const byRecipient = new Map();
  const lookup = db.prepare(`SELECT recipient FROM messages WHERE id = ?`);
  for (const id of ids) {
    const info = stmt.run(id);
    if (info.changes) {
      requeued += Number(info.changes);
      const row = lookup.get(id);
      if (row) {
        if (!byRecipient.has(row.recipient)) byRecipient.set(row.recipient, []);
        byRecipient.get(row.recipient).push(id);
      }
    }
  }
  for (const [rec, recIds] of byRecipient.entries()) {
    broadcastSse("requeued", { recipient: rec, ids: recIds }, rec);
    notifyWaiters(rec);
  }
  return { requeued };
}

function reapStaleHandedOver() {
  const cutoff = new Date(Date.now() - HANDED_OVER_TTL_MS).toISOString();
  const stale = db
    .prepare(
      `SELECT id, recipient FROM messages
       WHERE state = 'handed_over' AND handed_over_at IS NOT NULL AND handed_over_at <= ?
       ORDER BY id ASC`,
    )
    .all(cutoff);
  if (!stale.length) return 0;
  const upd = db.prepare(
    `UPDATE messages SET state = 'stored', handed_over_at = NULL WHERE id = ? AND state = 'handed_over'`,
  );
  const byRecipient = new Map();
  let requeued = 0;
  for (const row of stale) {
    const info = upd.run(row.id);
    if (info.changes) {
      requeued++;
      if (!byRecipient.has(row.recipient)) byRecipient.set(row.recipient, []);
      byRecipient.get(row.recipient).push(row.id);
    }
  }
  for (const [rec, recIds] of byRecipient.entries()) {
    broadcastSse("requeued", { recipient: rec, ids: recIds }, rec);
    notifyWaiters(rec);
  }
  return requeued;
}

function handleClaim(body) {
  const id = Number(body.id);
  if (!Number.isInteger(id) || id <= 0) throw httpError(400, "invalid id");
  const asName = assertName(body.as, "as");
  const info = db
    .prepare(
      `UPDATE messages SET claimed_by = ? WHERE id = ? AND (claimed_by IS NULL OR claimed_by = ?)`,
    )
    .run(asName, id, asName);
  const row = db
    .prepare(`SELECT id, claimed_by FROM messages WHERE id = ?`)
    .get(id);
  if (!row) throw httpError(404, `message ${id} not found`);
  return {
    claimed: info.changes > 0 && row.claimed_by === asName,
    id,
    claimed_by: row.claimed_by,
  };
}

function handlePost(body) {
  const channel = assertName(body.channel || "general", "channel");
  const from = assertName(body.from, "from");
  const text = typeof body.body === "string" ? body.body.trim() : "";
  if (!text) throw httpError(400, "body must be non-empty");
  const key =
    typeof body.key === "string" && body.key.trim()
      ? body.key.trim().slice(0, 128)
      : null;
  if (key) {
    const existing = db
      .prepare(
        `SELECT id, channel, sender, body, created_at FROM posts WHERE idempotency_key = ?`,
      )
      .get(key);
    if (existing) {
      if (existing.channel !== channel || existing.sender !== from) {
        throw httpError(
          409,
          "idempotency key already used for a different channel/sender",
        );
      }
      return { duplicate: true, post: existing };
    }
  }
  const ts = nowIso();
  const r = db
    .prepare(
      `INSERT INTO posts (idempotency_key, channel, sender, body, created_at)
       VALUES (?, ?, ?, ?, ?)`,
    )
    .run(key, channel, from, text, ts);
  const post = db
    .prepare(`SELECT id, channel, sender, body, created_at FROM posts WHERE id = ?`)
    .get(Number(r.lastInsertRowid));
  broadcastSse("post", post, null);
  return { duplicate: false, post };
}

function handleAddNote(body) {
  const title = typeof body.title === "string" ? body.title.trim() : "";
  const text = typeof body.body === "string" ? body.body.trim() : "";
  if (!title || !text) throw httpError(400, "title and body are required");
  const author = assertName(body.author || "human", "author");
  const tag = assertName(body.tag || "note", "tag");
  const ts = nowIso();
  const r = db
    .prepare(
      `INSERT INTO notes (title, author, tag, body, created_at, updated_at)
       VALUES (?, ?, ?, ?, ?, ?)`,
    )
    .run(title.slice(0, 200), author, tag, text, ts, ts);
  const note = db
    .prepare(`SELECT * FROM notes WHERE id = ?`)
    .get(Number(r.lastInsertRowid));
  return { note };
}

function handleWait(req, res, url) {
  const mailboxList = url.searchParams
    .getAll("mailbox")
    .map((m) => assertName(m, "mailbox"));
  if (!mailboxList.length) {
    throw httpError(400, "at least one ?mailbox= is required");
  }
  const asRaw = url.searchParams.get("as");
  const asName = asRaw ? assertName(asRaw, "as") : null;
  const descRaw = url.searchParams.get("desc") || "";
  const desc = descRaw.replace(/\s+/g, " ").trim().slice(0, 140);
  const confirmLater = url.searchParams.get("confirm_later") === "1";
  const timeoutSec = Math.min(
    Math.max(Number(url.searchParams.get("timeout") || "55") || 55, 5),
    120,
  );

  // Supersede any existing waiter with the same listener name (covers both
  // duplicate re-arms and in-place mailbox renames for the same session).
  let supersededAny = false;
  if (asName) {
    for (const existing of Array.from(waiters)) {
      if (existing.asName !== asName) continue;
      existing.done = true;
      clearTimeout(existing.timer);
      waiters.delete(existing);
      supersededAny = true;
      sendJson(existing.res, 409, { superseded: true });
    }
  }

  // Immediate delivery if messages are already queued.
  const immediate = fetchStoredForWaiter(mailboxList, confirmLater, asName);
  if (immediate.length) {
    if (supersededAny) setImmediate(broadcastPresence);
    return sendJson(res, 200, { messages: immediate });
  }

  const entry = {
    res,
    mailboxes: new Set(mailboxList),
    asName,
    desc,
    confirmLater,
    done: false,
    timer: null,
  };
  entry.timer = setTimeout(() => {
    if (entry.done) return;
    entry.done = true;
    waiters.delete(entry);
    if (!res.writableEnded) {
      res.writeHead(204, { "Cache-Control": "no-store" });
      res.end();
    }
    setImmediate(broadcastPresence);
  }, timeoutSec * 1000);

  waiters.add(entry);
  setImmediate(broadcastPresence);
  req.on("close", () => {
    if (!entry.done) {
      entry.done = true;
      clearTimeout(entry.timer);
      waiters.delete(entry);
      setImmediate(broadcastPresence);
    }
  });
}

function handleEvents(req, res, url) {
  const mbs = url.searchParams.getAll("mailbox").filter(Boolean);
  let mailboxSet = null;
  if (mbs.length && !mbs.includes("*")) {
    mailboxSet = new Set(mbs.map((m) => assertName(m, "mailbox")));
  }
  const asRaw = url.searchParams.get("as");
  const asName = asRaw ? assertName(asRaw, "as") : "";

  const lastIdRaw =
    req.headers["last-event-id"] || url.searchParams.get("last_id") || "0";
  const lastId = Number(lastIdRaw);

  res.writeHead(200, {
    "Content-Type": "text/event-stream; charset=utf-8",
    "Cache-Control": "no-cache, no-transform",
    Connection: "keep-alive",
    "X-Accel-Buffering": "no",
  });
  res.write(`retry: 3000\n`);
  writeSse(res, "connected", {
    ts: nowIso(),
    mailboxes: mailboxSet ? [...mailboxSet] : ["*"],
  });

  // Replay missed messages after Last-Event-ID on reconnect.
  if (Number.isInteger(lastId) && lastId > 0) {
    let missed;
    if (mailboxSet) {
      const list = [...mailboxSet];
      const ph = list.map(() => "?").join(",");
      missed = db
        .prepare(
          `SELECT id, sender, recipient, priority, title, body, reply_to, state, claimed_by, created_at
           FROM messages
           WHERE id > ? AND recipient IN (${ph})
           ORDER BY id ASC LIMIT 100`,
        )
        .all(lastId, ...list);
    } else {
      missed = db
        .prepare(
          `SELECT id, sender, recipient, priority, title, body, reply_to, state, claimed_by, created_at
           FROM messages WHERE id > ? ORDER BY id ASC LIMIT 100`,
        )
        .all(lastId);
    }
    for (const m of missed) {
      writeSse(res, "message", m, m.id);
    }
  }

  // Emit exact ground-truth unread stored counts AFTER any replay so local
  // push-hint watchers establish an exact dirty map on every connect/reconnect.
  writeSse(res, "unread_snapshot", {
    mailboxes: unreadStoredSnapshot(mailboxSet),
  });

  const client = {
    res,
    mailboxes: mailboxSet,
    asName,
    timer: setInterval(() => {
      if (!res.writableEnded && !res.destroyed) {
        res.write(`: keepalive ${Date.now()}\n\n`);
      }
    }, SSE_KEEPALIVE_MS),
  };
  sseClients.add(client);
  if (mailboxSet) setImmediate(broadcastPresence);

  req.on("close", () => {
    clearInterval(client.timer);
    sseClients.delete(client);
    if (mailboxSet) setImmediate(broadcastPresence);
  });
}

function loadUiHtml() {
  try {
    return fs.readFileSync(UI_PATH, "utf8");
  } catch {
    return "<!doctype html><title>msgbus</title><p>UI missing</p>";
  }
}

async function handleRequest(req, res, isTailscaleSocket) {
  try {
    const url = new URL(req.url || "/", `http://${req.headers.host || "localhost"}`);
    const pathname = url.pathname;

    if (req.method === "GET" && (pathname === "/" || pathname === "/index.html")) {
      const html = loadUiHtml();
      res.writeHead(200, {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "no-store",
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy":
          "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
      });
      res.end(html);
      return;
    }

    if (req.method === "GET" && pathname === "/health") {
      return sendJson(res, 200, {
        ok: true,
        uptime_s: Math.floor((Date.now() - STARTED_AT) / 1000),
        sse_clients: sseClients.size,
        waiters: waiters.size,
      });
    }

    if (pathname.startsWith("/api/")) {
      if (req.method === "OPTIONS") {
        return sendJson(res, 403, { error: "cors preflight denied" });
      }
      const auth = authenticateRequest(req, isTailscaleSocket);
      if (!auth.ok) {
        return sendJson(res, auth.status, { error: auth.error });
      }

      if (req.method === "GET" && pathname === "/api/events") {
        return handleEvents(req, res, url);
      }
      if (req.method === "GET" && pathname === "/api/wait") {
        return handleWait(req, res, url);
      }

      if (req.method === "POST" && pathname === "/api/send") {
        const body = await readJsonBody(req);
        return sendJson(res, 200, handleSend(body));
      }

      if (req.method === "POST" && pathname === "/api/drain") {
        const body = await readJsonBody(req);
        return sendJson(res, 200, handleDrain(body));
      }

      if (req.method === "POST" && pathname === "/api/ack") {
        const body = await readJsonBody(req);
        return sendJson(res, 200, handleAck(body));
      }

      if (req.method === "POST" && pathname === "/api/requeue") {
        const body = await readJsonBody(req);
        return sendJson(res, 200, handleRequeue(body));
      }

      if (req.method === "POST" && pathname === "/api/claim") {
        const body = await readJsonBody(req);
        return sendJson(res, 200, handleClaim(body));
      }

      if (req.method === "GET" && pathname === "/api/mailboxes") {
        return sendJson(res, 200, { mailboxes: buildMailboxSummary() });
      }

      if (req.method === "GET" && pathname === "/api/threads") {
        const meRaw = url.searchParams
          .getAll("me")
          .flatMap((s) => s.split(","))
          .map((s) => s.trim())
          .filter(Boolean)
          .map((m) => assertName(m, "me"));
        return sendJson(res, 200, buildThreadsSummary(meRaw));
      }

      if (req.method === "GET" && pathname === "/api/inbox") {
        const pairA = url.searchParams
          .getAll("a")
          .flatMap((s) => s.split(","))
          .map((s) => s.trim())
          .filter(Boolean);
        const pairB = url.searchParams
          .getAll("b")
          .flatMap((s) => s.split(","))
          .map((s) => s.trim())
          .filter(Boolean);
        const participant = url.searchParams.get("participant") || "";
        const rawMailboxes = url.searchParams
          .getAll("mailbox")
          .flatMap((s) => s.split(","))
          .map((s) => s.trim())
          .filter(Boolean);
        const hasWildcard = !rawMailboxes.length || rawMailboxes.includes("*");
        const unread = url.searchParams.get("unread") === "1";
        const unreadForRaw = (url.searchParams.get("unread_for") || "").trim().toLowerCase();
        if (unreadForRaw && !["a", "b", "any"].includes(unreadForRaw)) {
          throw httpError(400, "unread_for must be 'a', 'b', or 'any'");
        }
        const markRead = url.searchParams.get("mark_read") === "1";
        const q = (url.searchParams.get("q") || "").trim();
        const prioRaw = (url.searchParams.get("priority") || "").trim();
        const limit = Math.min(
          Math.max(Number(url.searchParams.get("limit") || "50") || 50, 1),
          200,
        );

        const where = [];
        const params = [];
        let markReadRecipients = null;
        let pairAList = null;
        let pairBList = null;
        if (pairA.length || pairB.length) {
          if (!pairA.length || !pairB.length) {
            throw httpError(400, "both ?a= and ?b= are required for pair queries");
          }
          pairAList = [...new Set(pairA.map((m) => assertName(m, "a")))];
          pairBList = [...new Set(pairB.map((m) => assertName(m, "b")))];
          const phA = pairAList.map(() => "?").join(",");
          const phB = pairBList.map(() => "?").join(",");
          where.push(
            `((sender IN (${phA}) AND recipient IN (${phB})) OR (sender IN (${phB}) AND recipient IN (${phA})))`,
          );
          params.push(...pairAList, ...pairBList, ...pairBList, ...pairAList);
          markReadRecipients = new Set(pairAList);
        } else if (participant) {
          assertName(participant, "participant");
          where.push("(recipient = ? OR sender = ?)");
          params.push(participant, participant);
          markReadRecipients = new Set([participant]);
        } else if (!hasWildcard) {
          const mbList = [...new Set(rawMailboxes.map((m) => assertName(m, "mailbox")))];
          if (mbList.length === 1) {
            where.push("recipient = ?");
            params.push(mbList[0]);
          } else {
            const ph = mbList.map(() => "?").join(",");
            where.push(`recipient IN (${ph})`);
            params.push(...mbList);
          }
          markReadRecipients = new Set(mbList);
        }
        if (markRead && !markReadRecipients) {
          throw httpError(
            400,
            "mark_read requires an explicit mailbox, participant, or a/b pair (not mailbox=*)",
          );
        }
        if (unread) {
          where.push("state IN ('stored','handed_over')");
          if (pairAList && pairBList) {
            const scope = unreadForRaw || "a";
            if (scope === "a") {
              where.push(`recipient IN (${pairAList.map(() => "?").join(",")})`);
              params.push(...pairAList);
            } else if (scope === "b") {
              where.push(`recipient IN (${pairBList.map(() => "?").join(",")})`);
              params.push(...pairBList);
            }
          }
        }
        if (prioRaw) {
          const prios = prioRaw
            .split(",")
            .map((s) => s.trim())
            .filter((s) => PRIORITIES.has(s));
          if (prios.length) {
            where.push(`priority IN (${prios.map(() => "?").join(",")})`);
            params.push(...prios);
          }
        }
        if (q) {
          const escaped = q.toLowerCase().replace(/[\\%_]/g, (ch) => "\\" + ch);
          const like = `%${escaped}%`;
          where.push(
            "(LOWER(title) LIKE ? ESCAPE '\\' OR LOWER(body) LIKE ? ESCAPE '\\' OR LOWER(sender) LIKE ? ESCAPE '\\' OR LOWER(recipient) LIKE ? ESCAPE '\\')",
          );
          params.push(like, like, like, like);
        }

        const whereSql = where.length ? `WHERE ${where.join(" AND ")}` : "";
        let rows;
        if (!pairA.length && !participant && !hasWildcard && unread && !q && !prioRaw) {
          rows = db
            .prepare(`SELECT * FROM messages ${whereSql} ORDER BY id ASC LIMIT ?`)
            .all(...params, limit);
        } else {
          rows = db
            .prepare(`SELECT * FROM messages ${whereSql} ORDER BY id DESC LIMIT ?`)
            .all(...params, limit)
            .reverse();
        }
        if (markRead && rows.length) {
          const ts = nowIso();
          const upd = db.prepare(
            `UPDATE messages SET state = CASE WHEN state = 'acked' THEN 'acked' ELSE 'read' END, read_at = COALESCE(read_at, ?) WHERE id = ?`,
          );
          const changedIds = [];
          const recipients = [];
          for (const r of rows) {
            if (markReadRecipients && !markReadRecipients.has(r.recipient)) {
              continue;
            }
            if (r.state === "stored" || r.state === "handed_over") {
              upd.run(ts, r.id);
              r.state = "read";
              changedIds.push(r.id);
              recipients.push(r.recipient);
            }
          }
          if (changedIds.length) {
            broadcastSse("ack", {
              ids: changedIds,
              state: "read",
              as: null,
              remaining_stored: remainingStoredMap(recipients),
            });
          }
        }
        return sendJson(res, 200, { messages: rows });
      }

      if (req.method === "GET" && pathname.startsWith("/api/message/")) {
        const id = Number(pathname.slice("/api/message/".length));
        if (!Number.isInteger(id) || id <= 0) throw httpError(400, "invalid id");
        const row = db.prepare(`SELECT * FROM messages WHERE id = ?`).get(id);
        if (!row) throw httpError(404, "not found");
        return sendJson(res, 200, { message: row });
      }

      if (req.method === "POST" && pathname === "/api/post") {
        const body = await readJsonBody(req);
        return sendJson(res, 200, handlePost(body));
      }

      if (req.method === "GET" && pathname === "/api/channels") {
        const rows = db
          .prepare(
            `SELECT channel, COUNT(*) AS total, MAX(id) AS last_id, MAX(created_at) AS last_at
             FROM posts GROUP BY channel ORDER BY last_id DESC`,
          )
          .all();
        return sendJson(res, 200, { channels: rows });
      }

      if (req.method === "GET" && pathname === "/api/feed") {
        const channel = assertName(url.searchParams.get("channel") || "general", "channel");
        const since = Number(url.searchParams.get("since") || "0") || 0;
        const limit = Math.min(
          Math.max(Number(url.searchParams.get("limit") || "50") || 50, 1),
          200,
        );
        const rows =
          since > 0
            ? db
                .prepare(
                  `SELECT * FROM posts WHERE channel = ? AND id > ? ORDER BY id ASC LIMIT ?`,
                )
                .all(channel, since, limit)
            : db
                .prepare(
                  `SELECT * FROM posts WHERE channel = ? ORDER BY id DESC LIMIT ?`,
                )
                .all(channel, limit)
                .reverse();
        return sendJson(res, 200, { posts: rows });
      }

      if (req.method === "POST" && pathname === "/api/note") {
        const body = await readJsonBody(req);
        return sendJson(res, 200, handleAddNote(body));
      }

      if (req.method === "GET" && pathname === "/api/notes") {
        const q = (url.searchParams.get("q") || "").trim();
        const tag = (url.searchParams.get("tag") || "").trim();
        const limit = Math.min(
          Math.max(Number(url.searchParams.get("limit") || "30") || 30, 1),
          100,
        );
        let rows;
        if (q) {
          // Wrap tokens in double quotes to prevent FTS5 syntax errors on punctuation.
          const safeQ = q
            .split(/\s+/)
            .filter(Boolean)
            .map((t) => `"${t.replace(/"/g, '""')}"`)
            .join(" ");
          rows = tag
            ? db
                .prepare(
                  `SELECT n.* FROM notes n JOIN notes_fts f ON n.id = f.rowid
                   WHERE notes_fts MATCH ? AND n.tag = ? ORDER BY n.id DESC LIMIT ?`,
                )
                .all(safeQ, assertName(tag, "tag"), limit)
            : db
                .prepare(
                  `SELECT n.* FROM notes n JOIN notes_fts f ON n.id = f.rowid
                   WHERE notes_fts MATCH ? ORDER BY n.id DESC LIMIT ?`,
                )
                .all(safeQ, limit);
        } else if (tag) {
          rows = db
            .prepare(`SELECT * FROM notes WHERE tag = ? ORDER BY id DESC LIMIT ?`)
            .all(assertName(tag, "tag"), limit);
        } else {
          rows = db
            .prepare(`SELECT * FROM notes ORDER BY id DESC LIMIT ?`)
            .all(limit);
        }
        return sendJson(res, 200, { notes: rows });
      }

      if (req.method === "GET" && pathname === "/api/status") {
        const unread = db
          .prepare(
            `SELECT COUNT(*) AS n FROM messages WHERE state IN ('stored','handed_over')`,
          )
          .get().n;
        const total = db.prepare(`SELECT COUNT(*) AS n FROM messages`).get().n;
        const posts = db.prepare(`SELECT COUNT(*) AS n FROM posts`).get().n;
        const notes = db.prepare(`SELECT COUNT(*) AS n FROM notes`).get().n;
        return sendJson(res, 200, {
          ok: true,
          uptime_s: Math.floor((Date.now() - STARTED_AT) / 1000),
          unread_messages: unread,
          total_messages: total,
          total_posts: posts,
          total_notes: notes,
          sse_clients: sseClients.size,
          waiters: waiters.size,
          auth_mode: auth.mode,
          tailscale_user: auth.user,
        });
      }

      return sendJson(res, 404, { error: "not found" });
    }

    sendJson(res, 404, { error: "not found" });
  } catch (err) {
    const status = err && Number.isInteger(err.status) ? err.status : 500;
    sendJson(res, status, { error: err?.message || "internal error" });
  }
}

const server = http.createServer((req, res) => handleRequest(req, res, false));
let tsServer = null;

const reapTimer = setInterval(reapStaleHandedOver, REAP_INTERVAL_MS);
reapTimer.unref();

server.listen(PORT, HOST, () => {
  console.log(`msgbusd listening on http://${HOST}:${PORT} (data=${DATA_DIR})`);
});

if (TS_SOCKET_PATH) {
  try {
    fs.unlinkSync(TS_SOCKET_PATH);
  } catch {}
  tsServer = http.createServer((req, res) => handleRequest(req, res, true));
  tsServer.listen(TS_SOCKET_PATH, () => {
    try {
      fs.chmodSync(TS_SOCKET_PATH, 0o600);
    } catch {}
    console.log(
      `msgbusd listening on unix://${TS_SOCKET_PATH} (trusted_ts_users=${TRUSTED_TS_USERS.size})`,
    );
  });
}

function shutdown() {
  clearInterval(reapTimer);
  for (const c of sseClients) {
    clearInterval(c.timer);
    try {
      c.res.end();
    } catch {}
  }
  for (const w of waiters) {
    clearTimeout(w.timer);
    try {
      w.res.end();
    } catch {}
  }
  let pending = tsServer ? 2 : 1;
  const finish = () => {
    pending--;
    if (pending > 0) return;
    if (TS_SOCKET_PATH) {
      try {
        fs.unlinkSync(TS_SOCKET_PATH);
      } catch {}
    }
    try {
      db.close();
    } catch {}
    process.exit(0);
  };
  server.close(finish);
  if (tsServer) tsServer.close(finish);
  setTimeout(() => process.exit(0), 2000).unref();
}

process.on("SIGTERM", shutdown);
process.on("SIGINT", shutdown);
