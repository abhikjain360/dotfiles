#!/usr/bin/env bun
// deps: none (Bun stdlib)
//
// Docker CLI shim backed by rootless Podman for Linux workservers:
// - Parses global flags so container-starting subcommands are matched accurately.
// - Wraps container-starting actions in a transient systemd user scope (preferring
//   host /usr/bin/systemd-run on non-NixOS distros, falling back cleanly when no
//   user D-Bus is available) so conmon/cgroups aren't tied to an SSH/zmx scope.
// - Maps `-u <host-uid>` on `run`/`create` to PODMAN_USERNS=keep-id so bind mounts
//   keep host UID ownership without overriding explicit `--userns` or `PODMAN_USERNS`.

import { accessSync, constants, existsSync } from "node:fs";

const GLOBAL_VALUE_FLAGS = new Set([
  "--config",
  "-c",
  "--context",
  "-H",
  "--host",
  "-l",
  "--log-level",
  "--tlscacert",
  "--tlscert",
  "--tlskey",
]);

const COMPOSE_VALUE_FLAGS = new Set([
  "-f",
  "--file",
  "-p",
  "--project-name",
  "--profile",
  "--env-file",
  "--project-directory",
  "--ansi",
  "--progress",
  "--parallel",
]);

const SCOPED_SUBCOMMANDS = new Set([
  "run",
  "start",
  "restart",
]);

const SCOPED_CONTAINER_SUBCMDS = new Set([
  "run",
  "start",
  "restart",
]);

const SCOPED_COMPOSE_SUBCMDS = new Set([
  "up",
  "run",
  "start",
  "restart",
]);

export interface PlanOptions {
  uid: number;
  env: Record<string, string | undefined>;
  podmanBin: string;
  envBin: string;
  fallbackSystemdRunBin?: string;
  isExecutable?: (p: string) => boolean;
  pathExists?: (p: string) => boolean;
}

export interface ExecPlan {
  cmd: string[];
  env: Record<string, string>;
  scoped: boolean;
  keepIdInjected: boolean;
}

function defaultIsExecutable(p: string): boolean {
  try {
    accessSync(p, constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

function matchesHostUid(val: string, uidStr: string): boolean {
  return val === uidStr || val.startsWith(`${uidStr}:`);
}

export function planDockerExec(args: string[], opts: PlanOptions): ExecPlan {
  const uidStr = String(opts.uid);
  const isExec = opts.isExecutable ?? defaultIsExecutable;
  const exists = opts.pathExists ?? existsSync;

  let i = 0;
  let subcmd = "";
  while (i < args.length) {
    const arg = args[i]!;
    if (GLOBAL_VALUE_FLAGS.has(arg)) {
      i += 2;
    } else if (arg.startsWith("-")) {
      i += 1;
    } else {
      subcmd = arg;
      i += 1;
      break;
    }
  }

  let subsubcmd = "";
  if (subcmd === "container") {
    while (i < args.length) {
      const arg = args[i]!;
      if (arg.startsWith("-")) {
        i += 1;
      } else {
        subsubcmd = arg;
        i += 1;
        break;
      }
    }
  } else if (subcmd === "compose") {
    while (i < args.length) {
      const arg = args[i]!;
      if (COMPOSE_VALUE_FLAGS.has(arg)) {
        i += 2;
      } else if (arg.startsWith("-")) {
        i += 1;
      } else {
        subsubcmd = arg;
        i += 1;
        break;
      }
    }
  }

  const nextEnv: Record<string, string> = {};
  for (const [k, v] of Object.entries(opts.env)) {
    if (v !== undefined && k !== "INVOCATION_ID") {
      nextEnv[k] = v;
    }
  }

  let keepIdInjected = false;
  const isCreateOrRun =
    subcmd === "run" ||
    subcmd === "create" ||
    (subcmd === "container" && (subsubcmd === "run" || subsubcmd === "create"));

  if (isCreateOrRun) {
    let hasUserns = false;
    let needKeepId = false;
    for (let j = i; j < args.length; j += 1) {
      const arg = args[j]!;
      if (arg === "--") break;
      if (arg === "--userns") {
        hasUserns = true;
        j += 1;
      } else if (arg.startsWith("--userns=")) {
        hasUserns = true;
      } else if (arg === "-u" || arg === "--user") {
        if (j + 1 < args.length) {
          if (matchesHostUid(args[j + 1]!, uidStr)) needKeepId = true;
          j += 1;
        }
      } else if (arg.startsWith("-u=")) {
        if (matchesHostUid(arg.slice(3), uidStr)) needKeepId = true;
      } else if (arg.startsWith("--user=")) {
        if (matchesHostUid(arg.slice(7), uidStr)) needKeepId = true;
      } else if (arg.startsWith("-u") && arg.length > 2) {
        if (matchesHostUid(arg.slice(2), uidStr)) needKeepId = true;
      }
    }
    if (needKeepId && !hasUserns && !nextEnv.PODMAN_USERNS) {
      nextEnv.PODMAN_USERNS = "keep-id";
      keepIdInjected = true;
    }
  }

  const needScope =
    SCOPED_SUBCOMMANDS.has(subcmd) ||
    (subcmd === "container" && SCOPED_CONTAINER_SUBCMDS.has(subsubcmd)) ||
    (subcmd === "compose" && SCOPED_COMPOSE_SUBCMDS.has(subsubcmd));

  if (needScope) {
    const runtimeDir = nextEnv.XDG_RUNTIME_DIR || `/run/user/${uidStr}`;
    const systemdRun = isExec("/usr/bin/systemd-run")
      ? "/usr/bin/systemd-run"
      : opts.fallbackSystemdRunBin && isExec(opts.fallbackSystemdRunBin)
        ? opts.fallbackSystemdRunBin
        : "";
    const hasUserBus =
      exists(`${runtimeDir}/bus`) || Boolean(nextEnv.DBUS_SESSION_BUS_ADDRESS);

    if (systemdRun && hasUserBus) {
      nextEnv.XDG_RUNTIME_DIR = runtimeDir;
      return {
        cmd: [
          systemdRun,
          "--user",
          "--scope",
          "--quiet",
          "--collect",
          opts.envBin,
          "-u",
          "INVOCATION_ID",
          opts.podmanBin,
          ...args,
        ],
        env: nextEnv,
        scoped: true,
        keepIdInjected,
      };
    }
  }

  return {
    cmd: [opts.podmanBin, ...args],
    env: nextEnv,
    scoped: false,
    keepIdInjected,
  };
}

async function main(): Promise<number> {
  const podmanBin = process.env.DOCKER_PODMAN_BIN || "podman";
  const envBin = process.env.DOCKER_ENV_BIN || "/usr/bin/env";
  const fallbackSystemdRunBin = process.env.DOCKER_SYSTEMD_RUN_BIN;
  const uid = typeof process.getuid === "function" ? process.getuid() : 1000;

  const plan = planDockerExec(process.argv.slice(2), {
    uid,
    env: process.env,
    podmanBin,
    envBin,
    fallbackSystemdRunBin,
  });

  const proc = Bun.spawn(plan.cmd, {
    stdin: "inherit",
    stdout: "inherit",
    stderr: "inherit",
    env: plan.env,
  });

  // On interactive Ctrl-C the terminal delivers SIGINT to the whole foreground
  // process group (including podman); ignore it here so podman exits cleanly.
  // Forward directed termination signals (SIGTERM/SIGHUP) to the child.
  process.on("SIGINT", () => {});
  for (const sig of ["SIGTERM", "SIGHUP"] as const) {
    process.on(sig, () => {
      try {
        proc.kill(sig);
      } catch {}
    });
  }

  const exitCode = await proc.exited;
  return exitCode;
}

if (import.meta.main) {
  process.exit(await main());
}
