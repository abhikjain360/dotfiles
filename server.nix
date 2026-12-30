{ pkgs, lib, ... }:

let
  msgbus = pkgs.callPackage ./pkgs/msgbus/msgbus.nix { };
in
{
  # Server-specific Home Manager additions layered on top of common.nix.
  home.packages = [
    pkgs.rsync # fast file sync for deploying configs/artifacts to this box
    pkgs.cloudflared # Cloudflare Tunnel daemon (collab-only listener)
    msgbus.daemon
  ];

  systemd = lib.optionalAttrs pkgs.stdenv.hostPlatform.isLinux {
    user.services.msgbusd = {
      Unit = {
        Description = "Personal msgbusd message hub and web UI";
        After = [ "network-online.target" ];
      };
      Service = {
        ExecStart = "${msgbus.daemon}/bin/msgbusd";
        Environment = [
          "MSGBUS_HOST=127.0.0.1"
          "MSGBUS_PORT=7780"
          "MSGBUS_TS_SOCKET=%h/.local/state/msgbus/tailscale.sock"
        ];
        Restart = "always";
        RestartSec = 3;
      };
      Install.WantedBy = [ "default.target" ];
    };
  };
}
