{
  bun,
  lib,
  msgbus ? null,
  runCommand,
}:

runCommand "work-alert" { } ''
  mkdir -p $out/bin $out/share/work-alert
  cp ${./work-alert.ts} $out/share/work-alert/work-alert.ts
  cat > $out/bin/work-alert <<EOF
#!/bin/sh
${lib.optionalString (msgbus != null) ''export WORK_ALERT_MSGBUS_BIN="${msgbus}/bin/msgbus"''}
exec ${bun}/bin/bun "$out/share/work-alert/work-alert.ts" "\$@"
EOF
  chmod +x $out/bin/work-alert
''
