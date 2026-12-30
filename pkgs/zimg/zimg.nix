{
  bun,
  openssh,
  runCommand,
  zellij,
}:

runCommand "zimg" { } ''
  mkdir -p $out/bin $out/share/zimg
  cp ${./zimg.ts} $out/share/zimg/zimg.ts
  cat > $out/bin/zimg <<EOF
#!/bin/sh
export ZIMG_SSH_BIN="${openssh}/bin/ssh"
export ZIMG_ZELLIJ_BIN="${zellij}/bin/zellij"
exec ${bun}/bin/bun "$out/share/zimg/zimg.ts" "\$@"
EOF
  chmod +x $out/bin/zimg
''
