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
      cargo-nextest
      diesel-cli
      glab
      just
      sofka.packages.${pkgs.stdenv.hostPlatform.system}.sofka
      kubectl
      kubeseal
      mirrord
      postgresql
      spicedb-zed
      yarn

      (pkgs.callPackage ./pkgs/cswap-work.nix { })
    ];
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
