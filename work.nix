{
  pkgs,
  lib,
  config,
  sofka,
  ...
}:

{
  home = {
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

  services.podman = {
    enable = true;
    autoUpdate.enable = false;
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
