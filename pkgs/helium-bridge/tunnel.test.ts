import { describe, expect, test } from "bun:test";
import { buildSshCommands, parseTunnelConfig } from "./tunnel.ts";

describe("helium-bridge tunnel", () => {
  test("parses valid config with comments and defaults localSock", () => {
    const cfg = parseTunnelConfig(
      "# local config\nTUNNEL_HOST=workbox\nREMOTE_SOCK_DIR=/home/user/.cache/helium-bridge",
      "/Users/tester",
    );
    expect(cfg).toEqual({
      tunnelHost: "workbox",
      remoteSockDir: "/home/user/.cache/helium-bridge",
      localSock: "/Users/tester/Library/Caches/helium-bridge/work.sock",
    });
  });

  test("rejects malformed or injection-attempt host/path values", () => {
    expect(() =>
      parseTunnelConfig("TUNNEL_HOST=foo;rm -rf /\nREMOTE_SOCK_DIR=/tmp/x\n", "/Users/t"),
    ).toThrow(/TUNNEL_HOST/);
    expect(() =>
      parseTunnelConfig("TUNNEL_HOST=box\nREMOTE_SOCK_DIR=/tmp/a'b\n", "/Users/t"),
    ).toThrow(/REMOTE_SOCK_DIR/);
    expect(() =>
      parseTunnelConfig("TUNNEL_HOST=box\nREMOTE_SOCK_DIR=relative/dir\n", "/Users/t"),
    ).toThrow(/REMOTE_SOCK_DIR/);
  });

  test("builds hardened non-interactive prep and -R tunnel commands", () => {
    const cfg = parseTunnelConfig(
      "TUNNEL_HOST=box\nREMOTE_SOCK_DIR=/home/u/.cache/helium-bridge\n",
      "/Users/u",
    );
    const { prepCmd, tunnelCmd } = buildSshCommands(cfg, "/nix/store/ssh/bin/ssh");
    expect(prepCmd[0]).toBe("/nix/store/ssh/bin/ssh");
    expect(prepCmd).toContain("BatchMode=yes");
    expect(prepCmd).toContain("ForwardAgent=no");
    expect(prepCmd).toContain("ConnectTimeout=10");
    expect(prepCmd[prepCmd.length - 1]).toContain("mkdir -m 700 -p '/home/u/.cache/helium-bridge'");

    expect(tunnelCmd[0]).toBe("/nix/store/ssh/bin/ssh");
    expect(tunnelCmd).toContain("-N");
    expect(tunnelCmd).toContain("-T");
    expect(tunnelCmd).toContain("ExitOnForwardFailure=yes");
    expect(tunnelCmd).toContain(
      "/home/u/.cache/helium-bridge/work.sock:/Users/u/Library/Caches/helium-bridge/work.sock",
    );
  });
});
