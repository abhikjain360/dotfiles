{
  pkgs,
  lib,
  config,
  sofka,
  ...
}:

let
  isLinux = pkgs.stdenv.hostPlatform.isLinux;
  heliumBridge = pkgs.callPackage ./pkgs/helium-bridge/helium-bridge.nix {
    profiles = [ "work" ];
  };
  workAlert = pkgs.callPackage ./pkgs/work-alert/work-alert.nix { };
  pagesServer = pkgs.callPackage ./pkgs/pages-server/pages-server.nix { };
  dockerWrapper = pkgs.callPackage ./pkgs/docker-podman/docker-podman.nix {
    podman = config.services.podman.package;
  };
in
{
  home = {
    sessionVariables = lib.optionalAttrs isLinux {
      DOCKER_HOST = "unix://\${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/podman/podman.sock";
      TESTCONTAINERS_RYUK_DISABLED = "true";
    };

    packages = with pkgs; [
      age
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
      podman-compose
      postgresql
      python3
      sqlite-interactive
      (writeShellScriptBin "pnpm" ''
        exec ${nodejs_24}/bin/corepack pnpm "$@"
      '')
      dockerWrapper
      heliumBridge
      pagesServer
      workAlert
    ];
  };

  systemd = lib.optionalAttrs isLinux {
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

    user.services.pages-server = {
      Unit = {
        Description = "Local Unix-socket static page server";
        ConditionPathExists = "%h/.config/pages/config.env";
      };
      Service = {
        ExecStart = "${pagesServer}/bin/pages-server";
        Restart = "on-failure";
        RestartSec = 3;
      };
      Install.WantedBy = [ "default.target" ];
    };
  };

  xdg.configFile = lib.optionalAttrs isLinux {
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
      url."https://gitlab.com/".insteadOf = "git@gitlab.com:";
      credential."https://gitlab.com".helper = "!${pkgs.glab}/bin/glab auth git-credential";
    };
  };
}
