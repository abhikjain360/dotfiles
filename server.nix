{ pkgs, lib, ... }:

let
  msgbus = pkgs.callPackage ./pkgs/msgbus/msgbus.nix { };
  koodoSync = pkgs.callPackage ./pkgs/koodo-sync/koodo-sync.nix { };
in
{
  # Server-specific Home Manager additions layered on top of common.nix.
  home.packages = [
    pkgs.rsync # fast file sync for deploying configs/artifacts to this box
    pkgs.cloudflared # Cloudflare Tunnel daemon (collab-only listener)
    msgbus.daemon
    koodoSync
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

    user.services.koodo-sync = {
      Unit = {
        Description = "Koodo Reader sync server";
        After = [ "network-online.target" ];
      };
      Service = {
        ExecStart = "${koodoSync}/bin/koodo-sync";
        StateDirectory = "koodo-sync";
        WorkingDirectory = "%S/koodo-sync";
        Environment = [
          "ENABLE_HTTP_SERVER=true"
          "PORT=8090"
          "SERVER_USERNAME=abhik"
        ];
        EnvironmentFile = "%h/.config/koodo-sync/env";
        Restart = "always";
        RestartSec = 3;
      };
      Install.WantedBy = [ "default.target" ];
    };
  };
}
