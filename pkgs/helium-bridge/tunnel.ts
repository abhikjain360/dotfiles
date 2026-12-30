#!/usr/bin/env bun
// deps: none (Bun stdlib)
//
// Reverse SSH Unix-socket tunnel for the Helium work-profile MCP bridge.
// Reads target host and remote socket directory from an unmanaged local 0600 file
// (~/.config/helium-bridge/remote-tunnel.env) so no work hostnames live in public
// dotfiles. Uses Nix OpenSSH 10.6+ (Apple's /usr/bin/ssh 10.5p1 rejects finalized
// ssh-mldsa44-ed25519 keys).

import { existsSync, mkdirSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";

const HOST_RE = /^[A-Za-z0-9._-]+$/;
const ABS_PATH_RE = /^\/[A-Za-z0-9._/-]+$/;

export interface TunnelConfig {
  tunnelHost: string;
  remoteSockDir: string;
  localSock: string;
}

export function parseTunnelConfig(text: string, homeDir: string): TunnelConfig {
  let tunnelHost = "";
  let remoteSockDir = "";
  let localSock = join(homeDir, "Library", "Caches", "helium-bridge", "work.sock");

  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const eq = line.indexOf("=");
    if (eq <= 0) continue;
    const key = line.slice(0, eq).trim();
    const val = line.slice(eq + 1).trim();
    if (key === "TUNNEL_HOST") tunnelHost = val;
    else if (key === "REMOTE_SOCK_DIR") remoteSockDir = val;
    else if (key === "LOCAL_SOCK") localSock = val;
  }

  if (!HOST_RE.test(tunnelHost)) {
    throw new Error(`invalid TUNNEL_HOST: ${JSON.stringify(tunnelHost)}`);
  }
  if (!ABS_PATH_RE.test(remoteSockDir)) {
    throw new Error(`invalid REMOTE_SOCK_DIR: ${JSON.stringify(remoteSockDir)}`);
  }
  if (!ABS_PATH_RE.test(localSock)) {
    throw new Error(`invalid LOCAL_SOCK: ${JSON.stringify(localSock)}`);
  }

  return { tunnelHost, remoteSockDir, localSock };
}

export function buildSshCommands(cfg: TunnelConfig, sshBin: string): {
  prepCmd: string[];
  tunnelCmd: string[];
} {
  const baseOpts = [
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=10",
    "-o", "ControlMaster=no",
    "-o", "ControlPath=none",
    "-o", "ForwardAgent=no",
    "-o", "ForwardX11=no",
    "-o", "RequestTTY=no",
    "-o", "LogLevel=ERROR",
  ];

  const remoteCleanup =
    `mkdir -m 700 -p '${cfg.remoteSockDir}' && ` +
    `chmod 700 '${cfg.remoteSockDir}' && ` +
    `rm -f '${cfg.remoteSockDir}/work.sock'`;

  const prepCmd = [sshBin, ...baseOpts, cfg.tunnelHost, remoteCleanup];

  const tunnelCmd = [
    sshBin,
    "-N",
    "-T",
    ...baseOpts,
    "-o", "ExitOnForwardFailure=yes",
    "-o", "ServerAliveInterval=15",
    "-o", "ServerAliveCountMax=3",
    "-R", `${cfg.remoteSockDir}/work.sock:${cfg.localSock}`,
    cfg.tunnelHost,
  ];

  return { prepCmd, tunnelCmd };
}

async function main(): Promise<number> {
  const homeDir = process.env.HOME || "";
  if (!homeDir) {
    console.error("helium-bridge-tunnel: HOME is not set");
    return 1;
  }

  const confPath =
    process.env.HELIUM_BRIDGE_TUNNEL_CONF ||
    join(homeDir, ".config", "helium-bridge", "remote-tunnel.env");
  if (!existsSync(confPath)) return 0;

  let cfg: TunnelConfig;
  try {
    cfg = parseTunnelConfig(readFileSync(confPath, "utf8"), homeDir);
  } catch (err) {
    console.error(`helium-bridge-tunnel: ${err instanceof Error ? err.message : String(err)}`);
    return 1;
  }

  mkdirSync(dirname(cfg.localSock), { recursive: true, mode: 0o700 });

  const sshBin = process.env.HELIUM_BRIDGE_SSH_BIN || "ssh";
  const { prepCmd, tunnelCmd } = buildSshCommands(cfg, sshBin);

  const prep = Bun.spawnSync(prepCmd, {
    stdin: "ignore",
    stdout: "inherit",
    stderr: "inherit",
  });
  if (prep.exitCode !== 0) {
    return prep.exitCode || 1;
  }

  const proc = Bun.spawn(tunnelCmd, {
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
