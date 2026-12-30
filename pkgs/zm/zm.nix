{
  bun,
  fzf,
  openssh,
  runCommand,
  zmx,
}:

runCommand "zm" { } ''
  mkdir -p $out/bin $out/share/zm
  cp ${./zm.ts} $out/share/zm/zm.ts
  cat > $out/bin/zm <<EOF
#!/bin/sh
export ZM_FZF_BIN="${fzf}/bin/fzf"
export ZM_SSH_BIN="${openssh}/bin/ssh"
export ZM_ZMX_BIN="${zmx}/bin/zmx"
exec ${bun}/bin/bun "$out/share/zm/zm.ts" "\$@"
EOF
  chmod +x $out/bin/zm
''
