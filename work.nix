{
  pkgs,
  lib,
  config,
  sofka,
  ...
}:

let
  uid = 1004;
  podman = "${config.services.podman.package}/bin/podman";
in
{
  home = {
    inherit uid;

    file.".testcontainers.properties".text = ''
      docker.host=unix:///run/user/${toString uid}/podman/podman.sock
    '';

    packages = with pkgs; [
      azure-cli
      bacon
      cargo-deny
      cargo-machete
      cargo-nextest
      clickhouse
      diesel-cli
      glab
      just
      sofka.packages.${pkgs.stdenv.hostPlatform.system}.sofka
      kubectl
      postgresql
      python3
      sqlite-interactive
      (writeShellScriptBin "pnpm" ''
        exec ${nodejs_24}/bin/corepack pnpm "$@"
      '')
      (writeShellScriptBin "docker" ''
        case " $* " in
          *" -u ${toString uid}"[\ :]* | *" --user"[\ =]"${toString uid}"[\ :]*)
            export PODMAN_USERNS=keep-id
            ;;
        esac
        case "$1" in
          run | start | restart | container)
            exec ${pkgs.systemd}/bin/systemd-run --user --scope --quiet --collect \
              ${coreutils}/bin/env -u INVOCATION_ID ${podman} "$@"
            ;;
        esac
        unset INVOCATION_ID
        exec ${podman} "$@"
      '')
    ];
  };

  systemd = lib.optionalAttrs pkgs.stdenv.hostPlatform.isLinux {
    user.services.cswap-auto = {
      Unit = {
        Description = "Claude account auto-switch at 90% usage";
        After = [ "network-online.target" ];
      };
      Service = {
        ExecStart = "${pkgs.callPackage ./pkgs/cswap/cswap-work.nix { }}/bin/cswap-work auto";
        Restart = "always";
        RestartSec = 10;
      };
      Install.WantedBy = [ "default.target" ];
    };
  };

  xdg.configFile = {
    "systemd/user/podman.socket".source =
      "${config.services.podman.package}/share/systemd/user/podman.socket";
    "systemd/user/podman.service".source =
      "${config.services.podman.package}/share/systemd/user/podman.service";
    "systemd/user/sockets.target.wants/podman.socket".source =
      "${config.services.podman.package}/share/systemd/user/podman.socket";
  };

  services.podman = {
    enable = true;
    autoUpdate.enable = false;
    settings.containers.containers.netns = "bridge";
  };

  programs = {
    zsh = {
      shellAliases = {
        gcm = lib.mkForce "git checkout master";
        # The work's flake.nix + direnv uses it's own outdated claude package
        claude = "${config.home.homeDirectory}/.local/bin/claude";
      };
    };

    # Only the deltas from common.nix — the shared settings
    # (compression, postBuffer, name, ...) merge through untouched.
    git.settings = {
      user.email = lib.mkForce "abhik.jain@luminovo.com";
      init.defaultBranch = lib.mkForce "master";
    };
  };
}
