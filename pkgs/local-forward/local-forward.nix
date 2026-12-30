{
  bun,
  openssh,
  runCommand,
}:

runCommand "local-forward" { } ''
  mkdir -p $out/bin $out/share/local-forward
  cp ${./local-forward.ts} $out/share/local-forward/local-forward.ts
  cat > $out/bin/local-forward <<EOF
#!/bin/sh
export LOCAL_FORWARD_SSH_BIN="${openssh}/bin/ssh"
exec ${bun}/bin/bun "$out/share/local-forward/local-forward.ts" "\$@"
EOF
  chmod +x $out/bin/local-forward
''
