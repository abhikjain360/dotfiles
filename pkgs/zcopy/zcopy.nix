{
  lib,
  pkgs,
}:

let
  isDarwin = pkgs.stdenv.hostPlatform.isDarwin;
in
pkgs.writeShellApplication {
  name = "zcopy";
  runtimeInputs = lib.optionals (!isDarwin) [
    pkgs.wl-clipboard
    pkgs.xclip
  ];
  text =
    if isDarwin then
      ''
        exec /usr/bin/env LANG=en_US.UTF-8 LC_CTYPE=UTF-8 /usr/bin/pbcopy
      ''
    else
      ''
        if [[ -n "''${WAYLAND_DISPLAY:-}" ]]; then
          exec wl-copy
        elif [[ -n "''${DISPLAY:-}" ]]; then
          exec xclip -selection clipboard
        else
          printf 'zcopy: no WAYLAND_DISPLAY or DISPLAY set\n' >&2
          exit 1
        fi
      '';
}
