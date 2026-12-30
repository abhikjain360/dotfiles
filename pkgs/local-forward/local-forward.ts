#!/usr/bin/env bun
// deps: none (Bun stdlib)
//
// Dedicated Mac -> remote SSH local port forwarder (`ssh -L`), separated from
// helium-bridge-tunnel so busy local ports never disrupt browser/alert tunnels.
// Reads an unmanaged 0600 file (~/.config/local-forward/forwards.env) with:
//   TUNNEL_HOST=<ssh-host-alias>
//   PAGES_FORWARD=127.0.0.1:<port>:<remote-unix-socket-or-host:port>
//   EXTRA_FORWARD=127.0.0.1:<port>:<remote-unix-socket-or-host:port>  (repeatable)
//
// Modes:
//   local-forward pages  -> dedicated ssh -L for PAGES_FORWARD with ExitOnForwardFailure=yes
//   local-forward extra  -> separate ssh -L for EXTRA_FORWARD(s) with ExitOnForwardFailure=no
//
// Always invokes Nix OpenSSH 10.6+ via LOCAL_FORWARD_SSH_BIN (Apple's /usr/bin/ssh
// 10.5p1 rejects finalized ssh-mldsa44-ed25519 keys).

import { existsSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

const HOST_RE = /^[A-Za-z0-9._-]+$/;
// Loopback bind only: 127.0.0.1:<port>:<abs-unix-socket | localhost:<port> | 127.0.0.1:<port>>
const UNIX_FWD_RE = /^127\.0\.0\.1:(\d+):(\/[A-Za-z0-9._/-]+)$/;
const TCP_FWD_RE = /^127\.0\.0\.1:(\d+):(127\.0\.0\.1|localhost):(\d+)$/;

function validPort(raw: string): boolean {
  const n = Number(raw);
  return Number.isInteger(n) && n >= 1 && n <= 65535;
}

function validateForwardSpec(spec: string): string {
  const um = UNIX_FWD_RE.exec(spec);
  if (um && validPort(um[1]!)) return spec;
  const tm = TCP_FWD_RE.exec(spec);
  if (tm && validPort(tm[1]!) && validPort(tm[3]!)) return spec;
  throw new Error(`invalid loopback forward spec: ${JSON.stringify(spec)}`);
}

interface ForwardConfig {
  tunnelHost: string;
  pagesForward: string;
  extraForwards: string[];
}

function loadConfig(confPath: string): ForwardConfig {
  let tunnelHost = "";
  let pagesForward = "";
  const extraForwards: string[] = [];

  for (const rawLine of readFileSync(confPath, "utf8").split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const eq = line.indexOf("=");
    if (eq <= 0) continue;
    const key = line.slice(0, eq).trim();
    const val = line.slice(eq + 1).trim();
    if (key === "TUNNEL_HOST") tunnelHost = val;
    else if (key === "PAGES_FORWARD") pagesForward = val;
    else if (key === "EXTRA_FORWARD") extraForwards.push(val);
  }

  if (!HOST_RE.test(tunnelHost)) {
    throw new Error(`invalid TUNNEL_HOST: ${JSON.stringify(tunnelHost)}`);
  }
  if (pagesForward) validateForwardSpec(pagesForward);
  for (const f of extraForwards) validateForwardSpec(f);

  return { tunnelHost, pagesForward, extraForwards };
}

async function main(): Promise<number> {
  const mode = process.argv[2] || "";
  if (mode !== "pages" && mode !== "extra") {
    console.error("Usage: local-forward <pages|extra>");
    return 2;
  }

  const home = process.env.HOME || homedir();
  const confPath =
    (process.env.LOCAL_FORWARD_CONF || "").trim() ||
    join(home, ".config", "local-forward", "forwards.env");
  if (!existsSync(confPath)) return 0;

  let cfg: ForwardConfig;
  try {
    cfg = loadConfig(confPath);
  } catch (err) {
    console.error(`local-forward (${mode}): ${err instanceof Error ? err.message : String(err)}`);
    return 1;
  }

  const forwards =
    mode === "pages"
      ? cfg.pagesForward
        ? [cfg.pagesForward]
        : []
      : cfg.extraForwards;

  if (!forwards.length) {
    // Nothing configured for this mode — sleep quietly until launchd stops/reloads.
    await new Promise<void>(() => {});
    return 0;
  }

  const sshBin = (process.env.LOCAL_FORWARD_SSH_BIN || "").trim() || "ssh";
  const cmd = [
    sshBin,
    "-N",
    "-T",
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=10",
    "-o", "ControlMaster=no",
    "-o", "ControlPath=none",
    "-o", `ExitOnForwardFailure=${mode === "pages" ? "yes" : "no"}`,
    "-o", "ServerAliveInterval=15",
    "-o", "ServerAliveCountMax=3",
    "-o", "ForwardAgent=no",
    "-o", "ForwardX11=no",
    "-o", "RequestTTY=no",
    "-o", "LogLevel=ERROR",
    ...forwards.flatMap((f) => ["-L", f]),
    cfg.tunnelHost,
  ];

  const proc = Bun.spawn(cmd, {
    stdin: "ignore",
    stdout: "inherit",
    stderr: "inherit",
  });

  for (const sig of ["SIGTERM", "SIGINT", "SIGHUP"] as const) {
    process.on(sig, () => {
      try {
        proc.kill(sig);
      } catch {}
    });
  }

  return await proc.exited;
}

if (import.meta.main) {
  process.exit(await main());
}
