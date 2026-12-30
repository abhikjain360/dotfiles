{
  bun,
  runCommand,
}:

runCommand "security-sweep" { } ''
  mkdir -p $out/bin $out/share/security-sweep
  cp ${./security-sweep.ts} $out/share/security-sweep/security-sweep.ts
  cat > $out/bin/security-sweep <<EOF
#!/bin/sh
exec ${bun}/bin/bun "$out/share/security-sweep/security-sweep.ts" "\$@"
EOF
  chmod +x $out/bin/security-sweep
''
