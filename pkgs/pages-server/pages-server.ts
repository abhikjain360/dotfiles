#!/usr/bin/env bun
// deps: none (Bun stdlib)
//
// Unix-socket-only static file server for serving local HTML pages over an SSH
// tunnel (never binds TCP).
// - Reads PAGES_DIR, PAGES_PORT (and optional PAGES_SOCK) from an unmanaged
//   0600 config file (~/.config/pages/config.env, override via PAGES_CONF).
// - Listens exclusively on a 0600 Unix domain socket inside a 0700 dir
//   (default: ~/.cache/pages/pages.sock).
// - Allows GET and HEAD only.
// - Rejects any Host header other than localhost:<port> or 127.0.0.1:<port>.
// - Resolves both root and target via realpathSync, allows only
//   target === root || target.startsWith(root + "/"), and opens the resolved
//   path directly (never the raw requested path).

import {
  chmodSync,
  existsSync,
  mkdirSync,
  readFileSync,
  realpathSync,
  statSync,
  unlinkSync,
} from "node:fs";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import { homedir } from "node:os";
import { dirname, extname, join } from "node:path";

const ABS_PATH_RE = /^\/[A-Za-z0-9._/@ -]+$/;

const MIME_TYPES: Record<string, string> = {
  ".html": "text/html; charset=utf-8",
  ".htm": "text/html; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".gif": "image/gif",
  ".ico": "image/x-icon",
  ".pdf": "application/pdf",
  ".txt": "text/plain; charset=utf-8",
  ".md": "text/markdown; charset=utf-8",
};

interface PagesConfig {
  pagesDir: string;
  port: number;
  sockPath: string;
}

function defaultSockPath(home: string): string {
  const xdgCache = process.env.XDG_CACHE_HOME || join(home, ".cache");
  return join(xdgCache, "pages", "pages.sock");
}

function loadConfig(): PagesConfig {
  const home = process.env.HOME || homedir();
  const confPath =
    (process.env.PAGES_CONF || "").trim() ||
    join(process.env.XDG_CONFIG_HOME || join(home, ".config"), "pages", "config.env");

  if (!existsSync(confPath)) {
    throw new Error(`config file not found: ${confPath}`);
  }

  let pagesDir = "";
  let portStr = "";
  let sockPath = (process.env.PAGES_SOCK || "").trim() || defaultSockPath(home);

  for (const rawLine of readFileSync(confPath, "utf8").split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const eq = line.indexOf("=");
    if (eq <= 0) continue;
    const key = line.slice(0, eq).trim();
    const val = line.slice(eq + 1).trim();
    if (key === "PAGES_DIR") pagesDir = val;
    else if (key === "PAGES_PORT") portStr = val;
    else if (key === "PAGES_SOCK" && !process.env.PAGES_SOCK) sockPath = val;
  }

  if (!pagesDir || !ABS_PATH_RE.test(pagesDir)) {
    throw new Error(`invalid PAGES_DIR in ${confPath}`);
  }
  const port = Number(portStr);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error(`invalid PAGES_PORT in ${confPath}`);
  }
  if (!sockPath || !ABS_PATH_RE.test(sockPath)) {
    throw new Error(`invalid PAGES_SOCK: ${sockPath}`);
  }
  return { pagesDir, port, sockPath };
}

function securityHeaders(extra: Record<string, string> = {}): Record<string, string> {
  return {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    ...extra,
  };
}

function isAllowedHost(hostHeader: string | null, port: number): boolean {
  if (!hostHeader) return false;
  const h = hostHeader.trim().toLowerCase();
  return h === `localhost:${port}` || h === `127.0.0.1:${port}`;
}

function resolveTargetFile(realRoot: string, rawPathname: string): { status: number; filePath?: string } {
  if (rawPathname.includes("\0") || rawPathname.includes("\\")) {
    return { status: 403 };
  }
  let decoded: string;
  try {
    decoded = decodeURIComponent(rawPathname);
  } catch {
    return { status: 400 };
  }
  if (decoded.includes("\0") || decoded.includes("\\")) {
    return { status: 403 };
  }

  const rawSegments = rawPathname.split("/");
  const decodedSegments = decoded.split("/");
  for (const seg of [...rawSegments, ...decodedSegments]) {
    if (seg === "..") return { status: 403 };
  }

  const relParts = decodedSegments.filter((s) => s.length > 0 && s !== ".");
  const candidate = relParts.length ? join(realRoot, ...relParts) : realRoot;

  let target: string;
  try {
    target = realpathSync(candidate);
  } catch (err) {
    const code = (err as NodeJS.ErrnoException)?.code;
    return { status: code === "ENOENT" || code === "ENOTDIR" ? 404 : 403 };
  }

  if (target !== realRoot && !target.startsWith(realRoot + "/")) {
    return { status: 403 };
  }

  let st;
  try {
    st = statSync(target);
  } catch {
    return { status: 404 };
  }

  if (st.isDirectory()) {
    const indexCandidate = join(target, "index.html");
    let resolvedIndex: string;
    try {
      resolvedIndex = realpathSync(indexCandidate);
    } catch {
      return { status: 404 };
    }
    if (resolvedIndex !== realRoot && !resolvedIndex.startsWith(realRoot + "/")) {
      return { status: 403 };
    }
    try {
      if (!statSync(resolvedIndex).isFile()) return { status: 404 };
    } catch {
      return { status: 404 };
    }
    return { status: 200, filePath: resolvedIndex };
  }

  if (!st.isFile()) {
    return { status: 403 };
  }
  return { status: 200, filePath: target };
}

async function main(): Promise<number> {
  const cfg = loadConfig();
  let realRoot: string;
  try {
    realRoot = realpathSync(cfg.pagesDir);
    if (!statSync(realRoot).isDirectory()) {
      throw new Error(`PAGES_DIR is not a directory: ${cfg.pagesDir}`);
    }
  } catch (err) {
    console.error(`pages-server: ${err instanceof Error ? err.message : String(err)}`);
    return 1;
  }

  const sockDir = dirname(cfg.sockPath);
  mkdirSync(sockDir, { recursive: true, mode: 0o700 });
  chmodSync(sockDir, 0o700);
  if (existsSync(cfg.sockPath)) {
    try {
      unlinkSync(cfg.sockPath);
    } catch {}
  }

  const sendText = (
    res: ServerResponse,
    status: number,
    body: string,
    extra: Record<string, string> = {},
  ) => {
    const buf = Buffer.from(body, "utf8");
    res.writeHead(
      status,
      securityHeaders({
        "Content-Type": "text/plain; charset=utf-8",
        "Content-Length": String(buf.byteLength),
        ...extra,
      }),
    );
    res.end(buf);
  };

  const server = createServer((req: IncomingMessage, res: ServerResponse) => {
    const method = req.method || "";
    if (method !== "GET" && method !== "HEAD") {
      return sendText(res, 405, "Method Not Allowed\n", { Allow: "GET, HEAD" });
    }

    const hostHeader = typeof req.headers.host === "string" ? req.headers.host : null;
    if (!isAllowedHost(hostHeader, cfg.port)) {
      return sendText(res, 403, "Forbidden\n");
    }

    const rawUrl = req.url || "/";
    const qIdx = rawUrl.indexOf("?");
    const rawPathname = qIdx >= 0 ? rawUrl.slice(0, qIdx) : rawUrl;
    if (!rawPathname.startsWith("/")) {
      return sendText(res, 400, "Bad Request\n");
    }

    const resolved = resolveTargetFile(realRoot, rawPathname);
    if (resolved.status !== 200 || !resolved.filePath) {
      const msg =
        resolved.status === 404
          ? "Not Found\n"
          : resolved.status === 400
            ? "Bad Request\n"
            : "Forbidden\n";
      return sendText(res, resolved.status, msg);
    }

    const mime = MIME_TYPES[extname(resolved.filePath).toLowerCase()] || "application/octet-stream";
    let data: Buffer;
    try {
      // Open strictly the realpath-resolved file path.
      data = readFileSync(resolved.filePath);
    } catch {
      return sendText(res, 403, "Forbidden\n");
    }

    res.writeHead(
      200,
      securityHeaders({
        "Content-Type": mime,
        "Content-Length": String(data.byteLength),
      }),
    );
    if (method === "HEAD") {
      res.end();
    } else {
      res.end(data);
    }
  });

  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(cfg.sockPath, () => {
      try {
        chmodSync(cfg.sockPath, 0o600);
      } catch {}
      resolve();
    });
  });

  console.log(
    `pages-server listening on unix://${cfg.sockPath} (root=${realRoot}, host=localhost:${cfg.port})`,
  );

  const shutdown = () => {
    server.close();
    try {
      unlinkSync(cfg.sockPath);
    } catch {}
    process.exit(0);
  };
  process.on("SIGTERM", shutdown);
  process.on("SIGINT", shutdown);

  await new Promise<void>(() => {});
  return 0;
}

if (import.meta.main) {
  process.exit(await main());
}
