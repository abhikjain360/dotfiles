#!/usr/bin/env bun
// deps: none (Bun stdlib)
//
// Strictly write-only phone alert bridge for remote work hosts.
// - `work-alert relay` (Mac LaunchAgent): listens on a 0600 Unix socket, accepts
//   only {op:"status"} or {priority:"ping"|"ring", title, body}, enforces length
//   and rate limits, and forwards strictly to `msgbus send --to phone --from work-alert`.
//   Never returns msgbus inbox data, tokens, or message IDs to callers.
// - `work-alert ping|ring|status` (remote host CLI): sends one request over the
//   forwarded Unix socket.

import { chmodSync, existsSync, mkdirSync, unlinkSync } from "node:fs";
import { createConnection, createServer, type Socket } from "node:net";
import { dirname, join } from "node:path";

const MAX_REQ_BYTES = 2048;
const MAX_TITLE_CHARS = 80;
const MAX_BODY_CHARS = 240;
const RATE_WINDOW_MS = 60_000;
const RATE_MAX_PER_WINDOW = 6;
const ALLOWED_PRIORITIES = new Set(["ping", "ring"]);

function defaultSocketPath(): string {
  const override = (process.env.WORK_ALERT_SOCK || "").trim();
  if (override) return override;
  const home = process.env.HOME || "";
  if (process.platform === "darwin") {
    return join(home, "Library", "Caches", "work-alert", "alert.sock");
  }
  const xdgCache = process.env.XDG_CACHE_HOME || join(home, ".cache");
  return join(xdgCache, "work-alert", "alert.sock");
}

function sanitizeText(raw: unknown, maxLen: number): string {
  if (typeof raw !== "string") return "";
  // Strip ANSI escapes and C0/C1 control chars (keep single spaces/newlines collapsed).
  const cleaned = raw
    .replace(/\x1b\[[0-9;?]*[ -/]*[@-~]/g, "")
    .replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f]/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  return cleaned.slice(0, maxLen);
}

async function runRelay(): Promise<number> {
  const msgbusBin = (process.env.WORK_ALERT_MSGBUS_BIN || "").trim();
  if (!msgbusBin) {
    console.error("work-alert relay: WORK_ALERT_MSGBUS_BIN not configured");
    return 1;
  }

  const sockPath = defaultSocketPath();
  const sockDir = dirname(sockPath);
  mkdirSync(sockDir, { recursive: true, mode: 0o700 });
  chmodSync(sockDir, 0o700);
  if (existsSync(sockPath)) {
    try {
      unlinkSync(sockPath);
    } catch {}
  }

  const sentTimestamps: number[] = [];

  async function dispatch(req: Record<string, unknown>): Promise<{ ok: boolean; ready?: boolean; error?: string }> {
    if (req.op === "status") {
      return { ok: true, ready: true };
    }

    const priority = typeof req.priority === "string" ? req.priority.trim().toLowerCase() : "";
    if (!ALLOWED_PRIORITIES.has(priority)) {
      return { ok: false, error: "priority must be 'ping' or 'ring'" };
    }

    const title = sanitizeText(req.title, MAX_TITLE_CHARS) || "Work alert";
    const body = sanitizeText(req.body, MAX_BODY_CHARS);
    if (!body) {
      return { ok: false, error: "body must be non-empty" };
    }

    const now = Date.now();
    while (sentTimestamps.length > 0 && now - sentTimestamps[0]! > RATE_WINDOW_MS) {
      sentTimestamps.shift();
    }
    if (sentTimestamps.length >= RATE_MAX_PER_WINDOW) {
      return { ok: false, error: "rate limit exceeded (max 6 alerts/min)" };
    }
    sentTimestamps.push(now);

    const proc = Bun.spawn(
      [
        msgbusBin,
        "send",
        "--to",
        "phone",
        "--from",
        "work-alert",
        "--priority",
        priority,
        `--title=${title}`,
      ],
      {
        stdin: new Response(body),
        stdout: "ignore",
        stderr: "pipe",
      },
    );

    const code = await proc.exited;
    if (code !== 0) {
      const errText = (await new Response(proc.stderr).text()).trim();
      console.error(`work-alert relay: msgbus send failed (${code}): ${errText}`);
      return { ok: false, error: "failed to deliver phone alert" };
    }
    return { ok: true };
  }

  const server = createServer((conn: Socket) => {
    conn.setTimeout(5000);
    let buf = "";
    let handled = false;

    const replyAndClose = (obj: Record<string, unknown>) => {
      if (handled) return;
      handled = true;
      try {
        conn.end(JSON.stringify(obj) + "\n");
      } catch {}
    };

    conn.on("timeout", () => replyAndClose({ ok: false, error: "timeout" }));
    conn.on("error", () => {});
    conn.on("data", (chunk: Buffer) => {
      if (handled) return;
      buf += chunk.toString("utf8");
      if (Buffer.byteLength(buf, "utf8") > MAX_REQ_BYTES) {
        replyAndClose({ ok: false, error: "request too large" });
        return;
      }
      const nl = buf.indexOf("\n");
      if (nl === -1) return;
      const line = buf.slice(0, nl).trim();
      let parsed: unknown;
      try {
        parsed = JSON.parse(line);
      } catch {
        replyAndClose({ ok: false, error: "invalid JSON" });
        return;
      }
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        replyAndClose({ ok: false, error: "request must be a JSON object" });
        return;
      }
      void dispatch(parsed as Record<string, unknown>).then(replyAndClose, () =>
        replyAndClose({ ok: false, error: "internal relay error" }),
      );
    });
  });

  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(sockPath, () => {
      try {
        chmodSync(sockPath, 0o600);
      } catch {}
      resolve();
    });
  });

  const cleanup = () => {
    server.close();
    try {
      unlinkSync(sockPath);
    } catch {}
    process.exit(0);
  };
  process.on("SIGTERM", cleanup);
  process.on("SIGINT", cleanup);

  await new Promise<void>(() => {});
  return 0;
}

function sendSocketRequest(
  sockPath: string,
  payload: Record<string, unknown>,
  timeoutMs = 10_000,
): Promise<Record<string, unknown>> {
  return new Promise((resolve, reject) => {
    if (!existsSync(sockPath)) {
      reject(
        new Error(
          `alert socket not found at ${sockPath} (is the Mac SSH tunnel running?)`,
        ),
      );
      return;
    }
    const conn = createConnection(sockPath);
    let buf = "";
    let settled = false;
    const finish = (fn: () => void) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      try {
        conn.destroy();
      } catch {}
      fn();
    };
    const timer = setTimeout(() => {
      finish(() => reject(new Error("timed out waiting for work-alert relay")));
    }, timeoutMs);

    conn.on("connect", () => {
      conn.write(JSON.stringify(payload) + "\n");
    });
    conn.on("data", (chunk: Buffer) => {
      buf += chunk.toString("utf8");
      const nl = buf.indexOf("\n");
      if (nl === -1) return;
      try {
        const parsed = JSON.parse(buf.slice(0, nl)) as Record<string, unknown>;
        finish(() => resolve(parsed));
      } catch {
        finish(() => reject(new Error("invalid response from work-alert relay")));
      }
    });
    conn.on("end", () => {
      finish(() =>
        reject(
          new Error(
            "work-alert relay closed connection (is work-alert-relay running on Mac?)",
          ),
        ),
      );
    });
    conn.on("error", (err: Error) => {
      finish(() =>
        reject(
          new Error(`cannot connect to work-alert relay at ${sockPath}: ${err.message}`),
        ),
      );
    });
  });
}

function printUsage(): void {
  console.log(
    [
      "Usage:",
      "  work-alert ping [--title TITLE] [MESSAGE...]   Send a phone notification",
      "  work-alert ring [--title TITLE] [MESSAGE...]   Trigger a full-screen phone alarm",
      "  work-alert status                              Check relay connectivity (no buzz)",
      "",
      "Keep titles/messages generic (no secrets or confidential work data).",
    ].join("\n"),
  );
}

async function runClient(args: string[]): Promise<number> {
  const sub = args[0] || "";
  if (!sub || sub === "-h" || sub === "--help") {
    printUsage();
    return 0;
  }

  const sockPath = defaultSocketPath();

  if (sub === "status") {
    try {
      const resp = await sendSocketRequest(sockPath, { op: "status" }, 5000);
      if (resp.ok && resp.ready) {
        console.log(`work-alert: connected (${sockPath})`);
        return 0;
      }
      console.error(`work-alert: unhealthy (${String(resp.error || "unknown")})`);
      return 1;
    } catch (err) {
      console.error(`work-alert: ${err instanceof Error ? err.message : String(err)}`);
      return 1;
    }
  }

  if (sub !== "ping" && sub !== "ring") {
    console.error(`work-alert: unknown command ${JSON.stringify(sub)}`);
    printUsage();
    return 2;
  }

  let title = "";
  const words: string[] = [];
  for (let i = 1; i < args.length; i += 1) {
    const a = args[i]!;
    if (a === "--") {
      words.push(...args.slice(i + 1));
      break;
    }
    if (a === "--title" || a === "-t") {
      if (i + 1 >= args.length) {
        console.error("work-alert: --title requires a value");
        return 2;
      }
      title = args[++i]!;
    } else if (a.startsWith("--title=")) {
      title = a.slice(8);
    } else if (a === "-h" || a === "--help") {
      printUsage();
      return 0;
    } else {
      words.push(a);
    }
  }

  let body = words.join(" ").trim();
  if (!body && !process.stdin.isTTY) {
    body = (await new Response(Bun.stdin.stream()).text()).trim();
  }
  if (!body) {
    console.error("work-alert: message text required (pass as args or pipe on stdin)");
    return 2;
  }

  try {
    const resp = await sendSocketRequest(sockPath, { priority: sub, title, body });
    if (!resp.ok) {
      console.error(`work-alert: ${String(resp.error || "delivery failed")}`);
      return 1;
    }
    console.log(`sent ${sub} to phone`);
    return 0;
  } catch (err) {
    console.error(`work-alert: ${err instanceof Error ? err.message : String(err)}`);
    return 1;
  }
}

async function main(): Promise<number> {
  const args = process.argv.slice(2);
  if (args[0] === "relay") {
    return await runRelay();
  }
  return await runClient(args);
}

if (import.meta.main) {
  process.exit(await main());
}
