{
  bun,
  openssh,
  runCommand,
}:

runCommand "helium-bridge-tunnel" { } ''
  mkdir -p $out/bin $out/share/helium-bridge
  cp ${./tunnel.ts} $out/share/helium-bridge/tunnel.ts
  cat > $out/bin/helium-bridge-tunnel <<EOF
#!/bin/sh
export HELIUM_BRIDGE_SSH_BIN="${openssh}/bin/ssh"
exec ${bun}/bin/bun "$out/share/helium-bridge/tunnel.ts" "\$@"
EOF
  chmod +x $out/bin/helium-bridge-tunnel
''
