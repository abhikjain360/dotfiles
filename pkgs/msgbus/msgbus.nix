{
  lib,
  nodejs_24,
  runCommand,
  writers,
}:

let
  cli = writers.writePython3Bin "msgbus" {
    flakeIgnore = [
      "E501"
      "W503"
    ];
  } (lib.removePrefix "#!/usr/bin/env python3\n" (builtins.readFile ./msgbus.py));

  daemon = runCommand "msgbusd" { } ''
    mkdir -p $out/bin $out/share/msgbus
    cp ${./msgbusd.mjs} $out/share/msgbus/msgbusd.mjs
    cp ${./ui.html} $out/share/msgbus/ui.html
    cat > $out/bin/msgbusd <<EOF
    #!/bin/sh
    export MSGBUS_UI_PATH="$out/share/msgbus/ui.html"
    exec ${nodejs_24}/bin/node "$out/share/msgbus/msgbusd.mjs" "\$@"
    EOF
    chmod +x $out/bin/msgbusd
  '';
in
{
  inherit cli daemon;
}
