{
  bun,
  runCommand,
}:

runCommand "pages-server" { } ''
  mkdir -p $out/bin $out/share/pages-server
  cp ${./pages-server.ts} $out/share/pages-server/pages-server.ts
  cat > $out/bin/pages-server <<EOF
#!/bin/sh
exec ${bun}/bin/bun "$out/share/pages-server/pages-server.ts" "\$@"
EOF
  chmod +x $out/bin/pages-server
''
