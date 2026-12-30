import { describe, expect, test } from "bun:test";
import { planDockerExec, type PlanOptions } from "./docker-podman.ts";

function baseOpts(overrides: Partial<PlanOptions> = {}): PlanOptions {
  return {
    uid: 1004,
    env: {
      PATH: "/usr/bin",
      INVOCATION_ID: "parent-unit-id",
      XDG_RUNTIME_DIR: "/run/user/1004",
    },
    podmanBin: "/nix/store/podman/bin/podman",
    envBin: "/nix/store/coreutils/bin/env",
    fallbackSystemdRunBin: "/nix/store/systemd/bin/systemd-run",
    isExecutable: (p) => p === "/usr/bin/systemd-run",
    pathExists: (p) => p === "/run/user/1004/bus",
    ...overrides,
  };
}

describe("planDockerExec", () => {
  test("wraps container-starting commands in host systemd-run scope and strips INVOCATION_ID", () => {
    const plan = planDockerExec(["-H", "unix:///tmp/p.sock", "run", "--rm", "alpine"], baseOpts());
    expect(plan.scoped).toBe(true);
    expect(plan.keepIdInjected).toBe(false);
    expect(plan.env.INVOCATION_ID).toBeUndefined();
    expect(plan.env.XDG_RUNTIME_DIR).toBe("/run/user/1004");
    expect(plan.cmd).toEqual([
      "/usr/bin/systemd-run",
      "--user",
      "--scope",
      "--quiet",
      "--collect",
      "/nix/store/coreutils/bin/env",
      "-u",
      "INVOCATION_ID",
      "/nix/store/podman/bin/podman",
      "-H",
      "unix:///tmp/p.sock",
      "run",
      "--rm",
      "alpine",
    ]);
  });

  test("injects PODMAN_USERNS=keep-id for host UID across -u / --user syntaxes", () => {
    for (const userArgs of [
      ["-u", "1004"],
      ["-u", "1004:1004"],
      ["--user", "1004"],
      ["--user=1004:100"],
      ["-u=1004"],
      ["-u1004:1004"],
    ]) {
      const plan = planDockerExec(["run", ...userArgs, "alpine"], baseOpts());
      expect(plan.keepIdInjected).toBe(true);
      expect(plan.env.PODMAN_USERNS).toBe("keep-id");
    }

    const otherUid = planDockerExec(["run", "-u", "1000", "alpine"], baseOpts());
    expect(otherUid.keepIdInjected).toBe(false);
    expect(otherUid.env.PODMAN_USERNS).toBeUndefined();
  });

  test("respects explicit --userns, PODMAN_USERNS env, and -- stop sentinel", () => {
    const withFlag = planDockerExec(["run", "-u", "1004", "--userns=host", "alpine"], baseOpts());
    expect(withFlag.keepIdInjected).toBe(false);

    const withEnv = planDockerExec(
      ["container", "create", "-u", "1004", "alpine"],
      baseOpts({ env: { PODMAN_USERNS: "auto", XDG_RUNTIME_DIR: "/run/user/1004" } }),
    );
    expect(withEnv.keepIdInjected).toBe(false);
    expect(withEnv.env.PODMAN_USERNS).toBe("auto");

    const afterDoubleDash = planDockerExec(["run", "alpine", "--", "-u", "1004"], baseOpts());
    expect(afterDoubleDash.keepIdInjected).toBe(false);
  });

  test("handles compose subcommand flags and does not scope non-starting commands", () => {
    const up = planDockerExec(["compose", "-f", "compose.yml", "-p", "proj", "up", "-d"], baseOpts());
    expect(up.scoped).toBe(true);

    const ps = planDockerExec(["compose", "-f", "compose.yml", "ps"], baseOpts());
    expect(ps.scoped).toBe(false);
    expect(ps.cmd[0]).toBe("/nix/store/podman/bin/podman");
    expect(ps.env.INVOCATION_ID).toBeUndefined();
  });

  test("falls back cleanly when user D-Bus is unavailable or host systemd-run is missing", () => {
    const noBus = planDockerExec(
      ["run", "alpine"],
      baseOpts({ pathExists: () => false }),
    );
    expect(noBus.scoped).toBe(false);
    expect(noBus.cmd[0]).toBe("/nix/store/podman/bin/podman");

    const nixSystemd = planDockerExec(
      ["start", "c1"],
      baseOpts({
        isExecutable: (p) => p === "/nix/store/systemd/bin/systemd-run",
      }),
    );
    expect(nixSystemd.scoped).toBe(true);
    expect(nixSystemd.cmd[0]).toBe("/nix/store/systemd/bin/systemd-run");
  });
});
