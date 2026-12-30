#!/usr/bin/env bun
// deps: none (Bun stdlib)
//
// zm — local & remote zmx session picker/attacher with Zellij integration.
// Reads optional untracked host aliases (ZM_HOSTS, ZM_WORK_HOST) from
// ~/.config/dotfiles/local.env.

import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

const FZF_BIN = process.env.ZM_FZF_BIN || "fzf";
const SSH_BIN = process.env.ZM_SSH_BIN || "ssh";
const ZMX_BIN = process.env.ZM_ZMX_BIN || "zmx";
const PROBE_TIMEOUT_MS = Math.max(
  200,
  Number(process.env.ZM_PROBE_TIMEOUT_MS || "1200") || 1200,
);
const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;

type Scope = "default" | "all" | "work";
type Mode = "pick" | "list" | "kill" | "attach";

function parseEnvFile(filePath: string): Record<string, string> {
  let raw: string;
  try {
    raw = readFileSync(filePath, "utf8");
  } catch {
    return {};
  }
  const out: Record<string, string> = {};
  for (const rawLine of raw.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const stripped = line.startsWith("export ") ? line.slice(7).trim() : line;
    const eq = stripped.indexOf("=");
    if (eq <= 0) continue;
    const key = stripped.slice(0, eq).trim();
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) continue;
    let val = stripped.slice(eq + 1).trim();
    if (
      (val.startsWith('"') && val.endsWith('"') && val.length >= 2) ||
      (val.startsWith("'") && val.endsWith("'") && val.length >= 2)
    ) {
      val = val.slice(1, -1);
    } else {
      const hash = val.indexOf(" #");
      if (hash >= 0) val = val.slice(0, hash).trim();
    }
    out[key] = val;
  }
  return out;
}

function loadHostConfig(): { knownHosts: string[]; workHosts: string[] } {
  const xdgConfig = process.env.XDG_CONFIG_HOME || join(homedir(), ".config");
  const fileEnv = parseEnvFile(join(xdgConfig, "dotfiles", "local.env"));
  const splitHosts = (v: string | undefined): string[] =>
    (v ?? "").trim().split(/\s+/).filter(Boolean);
  return {
    knownHosts: splitHosts(process.env.ZM_HOSTS ?? fileEnv.ZM_HOSTS),
    workHosts: splitHosts(process.env.ZM_WORK_HOST ?? fileEnv.ZM_WORK_HOST),
  };
}

function usage(out: NodeJS.WriteStream = process.stdout): void {
  out.write(
    [
      "Usage:",
      "  zm [-a|--all | -w|--work]           Interactive picker (reads ZM_HOSTS / ZM_WORK_HOST from ~/.config/dotfiles/local.env)",
      "  zm ls|list [-a|--all | -w|--work]   List sessions without fzf",
      "  zm <name>                           Attach/create local zmx session (or <host>:main for hosts in ZM_HOSTS)",
      "  zm <host>:<name>                    Attach/create remote zmx session with auto-reconnect",
      "  zm local:<name>                     Force local zmx session",
      "  zm kill|k <target>                  Kill local or <host>:<name> session",
      "  zm -h|--help                        Show this help",
      "",
    ].join("\n"),
  );
}

function validateName(label: string, value: string): void {
  if (!NAME_RE.test(value)) {
    process.stderr.write(
      `zm: invalid ${label} ${JSON.stringify(value)} (allowed: [A-Za-z0-9][A-Za-z0-9._-]*)\n`,
    );
    process.exit(1);
  }
}

function zellijBin(): string | null {
  if (!process.env.ZELLIJ) return null;
  return Bun.which("zellij");
}

function ownZellijTabId(): string | null {
  const paneIdStr = process.env.ZELLIJ_PANE_ID || "";
  if (!/^\d+$/.test(paneIdStr)) return null;
  const bin = zellijBin();
  if (!bin) return null;
  const res = Bun.spawnSync([bin, "action", "list-panes", "--tab", "--json"], {
    stdout: "pipe",
    stderr: "ignore",
  });
  if (res.exitCode !== 0) return null;
  try {
    const panes = JSON.parse(new TextDecoder().decode(res.stdout)) as Array<{
      id?: number;
      is_plugin?: boolean;
      tab_id?: number;
    }>;
    const pid = Number(paneIdStr);
    const match = panes.find((p) => p.is_plugin === false && p.id === pid);
    return match && typeof match.tab_id === "number" ? String(match.tab_id) : null;
  } catch {
    return null;
  }
}

function runZellijQuiet(args: string[]): void {
  const bin = zellijBin();
  if (!bin) return;
  try {
    Bun.spawnSync([bin, ...args], { stdout: "ignore", stderr: "ignore" });
  } catch {
    // Ignore zellij IPC failures when detached/closing.
  }
}

function setTitle(title: string): void {
  const tabId = ownZellijTabId();
  if (tabId) runZellijQuiet(["action", "rename-tab-by-id", tabId, title]);
  if (process.stdout.isTTY) process.stdout.write(`\x1b]0;${title}\x07`);
}

function setResurrectCmd(cmd: string[]): void {
  runZellijQuiet(["action", "set-resurrect-command", "--", ...cmd]);
}

function clearResurrectCmd(): void {
  runZellijQuiet(["action", "set-resurrect-command", "--clear"]);
}

function resetTitle(): void {
  const tabId = ownZellijTabId();
  if (tabId) runZellijQuiet(["action", "undo-rename-tab", "--tab-id", tabId]);
  clearResurrectCmd();
  if (process.stdout.isTTY) process.stdout.write("\x1b]0;\x07");
}

function defaultRemoteHosts(
  scope: Scope,
  knownHosts: string[],
  workHosts: string[],
): string[] {
  if (scope === "all") return knownHosts;
  if (scope === "work") return workHosts;
  return process.platform === "darwin" ? knownHosts : [];
}

async function runCaptureLines(
  cmd: string[],
  timeoutMs: number,
  signal?: AbortSignal,
): Promise<string[]> {
  if (signal?.aborted) return [];
  let proc: ReturnType<typeof Bun.spawn>;
  try {
    proc = Bun.spawn(cmd, { stdout: "pipe", stderr: "ignore" });
  } catch {
    return [];
  }

  let aborted = false;
  const killProc = () => {
    aborted = true;
    try {
      proc.kill("SIGKILL");
    } catch {
      // Process already exited.
    }
  };

  const timer = setTimeout(killProc, timeoutMs);
  signal?.addEventListener("abort", killProc, { once: true });
  try {
    const [out] = await Promise.all([new Response(proc.stdout).text(), proc.exited]);
    if (aborted) return [];
    return out
      .split(/\r?\n/)
      .map((l) => l.trim())
      .filter(Boolean);
  } catch {
    return [];
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", killProc);
  }
}

function startSessionProbes(
  scope: Scope,
  knownHosts: string[],
  workHosts: string[],
  signal?: AbortSignal,
): Array<Promise<string[]>> {
  const hosts = defaultRemoteHosts(scope, knownHosts, workHosts);
  const localTask = runCaptureLines(
    [ZMX_BIN, "list", "--short"],
    PROBE_TIMEOUT_MS,
    signal,
  ).then((lines) => lines.map((l) => `local:${l}`));
  const remoteCmd =
    'PATH="$HOME/.nix-profile/bin:/etc/profiles/per-user/$USER/bin:$PATH" ZMX_DIR_MODE=0700 ZMX_LOG_MODE=0600 zmx list --short 2>/dev/null || true';
  const remoteTasks = hosts.map((host) =>
    // ControlMaster=no: reuse an existing ControlMaster if present, but NEVER
    // create a persistent master with ForwardAgent=no / ClearAllForwardings=yes
    // (otherwise later interactive tabs lose SSH agent forwarding until reboot).
    runCaptureLines(
      [
        SSH_BIN,
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=2",
        "-o",
        "ControlMaster=no",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "ForwardAgent=no",
        "--",
        host,
        remoteCmd,
      ],
      PROBE_TIMEOUT_MS,
      signal,
    ).then((lines) => lines.map((l) => `${host}:${l}`)),
  );
  return [localTask, ...remoteTasks];
}

async function collectSessions(
  scope: Scope,
  knownHosts: string[],
  workHosts: string[],
): Promise<string[]> {
  const groups = await Promise.all(startSessionProbes(scope, knownHosts, workHosts));
  return groups.flat();
}

async function attachLocal(session: string): Promise<number> {
  validateName("session", session);
  setTitle(session);
  setResurrectCmd(["zm", `local:${session}`]);
  const onSigint = () => {
    // Let foreground zmx receive SIGINT from the controlling TTY.
  };
  let child: ReturnType<typeof Bun.spawn> | null = null;
  const onSigterm = () => {
    child?.kill("SIGTERM");
  };
  process.on("SIGINT", onSigint);
  process.on("SIGTERM", onSigterm);
  try {
    child = Bun.spawn([ZMX_BIN, "attach", session], {
      stdin: "inherit",
      stdout: "inherit",
      stderr: "inherit",
      env: { ...process.env, ZMX_NO_DETACH_KEY: "1" },
    });
    return await child.exited;
  } finally {
    process.off("SIGINT", onSigint);
    process.off("SIGTERM", onSigterm);
    resetTitle();
  }
}

async function attachRemote(host: string, session: string): Promise<number> {
  validateName("host", host);
  validateName("session", session);

  if (process.env.ZMX_SESSION) {
    process.stderr.write(
      `zm: note: already inside local zmx session ${JSON.stringify(process.env.ZMX_SESSION)} (open a new Zellij tab to avoid nesting)\n`,
    );
  }

  // Remote PATH is single-quoted so $HOME/$USER/$PATH expand on the remote host.
  // session is strictly validated above against ^[A-Za-z0-9][A-Za-z0-9._-]*$.
  // ZMX_NO_DETACH_KEY=1 frees Ctrl+\ for Neovim terminal mode (<C-\> -> <C-\><C-n>).
  const remoteCmd =
    'PATH="$HOME/.nix-profile/bin:/etc/profiles/per-user/$USER/bin:$PATH" ' +
    `ZMX_DIR_MODE=0700 ZMX_LOG_MODE=0600 ZMX_NO_DETACH_KEY=1 exec zmx attach ${session}`;

  let stop = false;
  let cancelSleep: (() => void) | null = null;
  let child: ReturnType<typeof Bun.spawn> | null = null;
  const onSigint = () => {
    stop = true;
    cancelSleep?.();
  };
  const onSigterm = () => {
    stop = true;
    cancelSleep?.();
    child?.kill("SIGTERM");
  };
  process.on("SIGINT", onSigint);
  process.on("SIGTERM", onSigterm);
  setResurrectCmd(["zm", `${host}:${session}`]);

  try {
    while (!stop) {
      setTitle(`${host}:${session}`);
      child = Bun.spawn(
        [
          SSH_BIN,
          "-t",
          "-o",
          "ServerAliveInterval=15",
          "-o",
          "ServerAliveCountMax=3",
          "--",
          host,
          remoteCmd,
        ],
        { stdin: "inherit", stdout: "inherit", stderr: "inherit" },
      );
      const rc = await child.exited;
      child = null;
      if (rc === 0) return 0;
      if (rc === 255) {
        if (stop) return 130;
        process.stderr.write(
          `\x1b[2m[zm] connection to ${host}:${session} dropped — reconnecting in 2s (Ctrl+C to stop)...\x1b[0m\n`,
        );
        await new Promise<void>((resolve) => {
          const timer = setTimeout(() => {
            cancelSleep = null;
            resolve();
          }, 2000);
          cancelSleep = () => {
            clearTimeout(timer);
            cancelSleep = null;
            resolve();
          };
        });
        if (stop) return 130;
      } else {
        if (rc === 127) {
          process.stderr.write(
            `zm: zmx not found on ${host} (deploy dotfiles there first)\n`,
          );
        }
        return rc;
      }
    }
    return 130;
  } finally {
    process.off("SIGINT", onSigint);
    process.off("SIGTERM", onSigterm);
    resetTitle();
  }
}

async function dispatchTarget(target: string, knownHosts: string[]): Promise<number> {
  const colon = target.indexOf(":");
  if (colon >= 0) {
    const host = target.slice(0, colon);
    const session = target.slice(colon + 1) || "main";
    if (!host || host === "local") return attachLocal(session);
    return attachRemote(host, session);
  }
  if (knownHosts.includes(target)) return attachRemote(target, "main");
  return attachLocal(target);
}

async function killTarget(target: string): Promise<number> {
  const colon = target.indexOf(":");
  if (colon >= 0) {
    const host = target.slice(0, colon);
    const session = target.slice(colon + 1);
    if (!host || host === "local") {
      validateName("session", session);
      const proc = Bun.spawn([ZMX_BIN, "kill", session], {
        stdin: "inherit",
        stdout: "inherit",
        stderr: "inherit",
      });
      return await proc.exited;
    }
    validateName("host", host);
    validateName("session", session);
    const remoteCmd =
      'PATH="$HOME/.nix-profile/bin:/etc/profiles/per-user/$USER/bin:$PATH" ' +
      `ZMX_DIR_MODE=0700 ZMX_LOG_MODE=0600 zmx kill ${session}`;
    const proc = Bun.spawn(
      [
        SSH_BIN,
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "ControlMaster=no",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "ForwardAgent=no",
        "--",
        host,
        remoteCmd,
      ],
      { stdin: "inherit", stdout: "inherit", stderr: "inherit" },
    );
    return await proc.exited;
  }
  validateName("session", target);
  const proc = Bun.spawn([ZMX_BIN, "kill", target], {
    stdin: "inherit",
    stdout: "inherit",
    stderr: "inherit",
  });
  return await proc.exited;
}

async function pickSession(
  scope: Scope,
  knownHosts: string[],
  workHosts: string[],
): Promise<number> {
  const ac = new AbortController();
  const proc = Bun.spawn(
    [
      FZF_BIN,
      "--prompt=zm> ",
      "--height=40%",
      "--reverse",
      "--print-query",
      "--header=Enter: attach or create (e.g. main, host:dev)",
    ],
    {
      stdin: "pipe",
      stdout: "pipe",
      stderr: "inherit",
    },
  );

  let stdinClosed = false;
  const closeStdin = () => {
    if (stdinClosed) return;
    stdinClosed = true;
    try {
      proc.stdin.end();
    } catch {
      // fzf already closed stdin.
    }
  };

  // Stream sessions into fzf as each host responds so offline hosts never
  // block interactive search; abort remaining probes the instant fzf exits.
  const probes = startSessionProbes(scope, knownHosts, workHosts, ac.signal).map((p) =>
    p.then((lines) => {
      if (!lines.length || stdinClosed || ac.signal.aborted) return;
      try {
        proc.stdin.write(lines.join("\n") + "\n");
        proc.stdin.flush();
      } catch {
        // fzf already exited.
      }
    }),
  );
  const feeding = Promise.allSettled(probes).then(closeStdin);

  const [out, rc] = await Promise.all([new Response(proc.stdout).text(), proc.exited]);
  ac.abort();
  closeStdin();
  await feeding;

  // fzf returns 0 on match, 1 on no match (user typed a new session), 130 on Esc/Ctrl-C
  if (rc !== 0 && rc !== 1) return 0;

  const lines = out.split(/\r?\n/);
  const query = lines[0] ?? "";
  const selection = lines[1] ?? "";
  const choice = selection || query;
  if (!choice) return 0;

  return dispatchTarget(choice, knownHosts);
}

async function main(): Promise<number> {
  const { knownHosts, workHosts } = loadHostConfig();
  const argv = process.argv.slice(2);
  let scope: Scope = "default";
  let mode: Mode = "pick";
  let arg = "";

  for (let i = 0; i < argv.length; i++) {
    const a = argv[i]!;
    if (a === "-h" || a === "--help" || a === "help") {
      usage();
      return 0;
    } else if (a === "-a" || a === "--all") {
      scope = "all";
    } else if (a === "-w" || a === "--work") {
      scope = "work";
    } else if (a === "-l" || a === "--list" || a === "ls" || a === "list") {
      mode = "list";
    } else if (a === "-k" || a === "--kill" || a === "kill" || a === "k") {
      mode = "kill";
      if (i + 1 >= argv.length) {
        process.stderr.write("zm: kill requires a target (<name> or <host>:<name>)\n");
        return 2;
      }
      arg = argv[++i]!;
    } else if (a === "--") {
      if (i + 1 < argv.length) {
        mode = "attach";
        arg = argv[i + 1]!;
      }
      break;
    } else if (a.startsWith("-")) {
      process.stderr.write(`zm: unknown option ${JSON.stringify(a)}\n`);
      usage(process.stderr);
      return 2;
    } else {
      mode = "attach";
      arg = a;
      break;
    }
  }

  if (mode === "list") {
    const sessions = await collectSessions(scope, knownHosts, workHosts);
    if (sessions.length) process.stdout.write(sessions.join("\n") + "\n");
    return 0;
  }
  if (mode === "kill") return killTarget(arg);
  if (mode === "attach") return dispatchTarget(arg, knownHosts);
  return pickSession(scope, knownHosts, workHosts);
}

process.exit(await main());
