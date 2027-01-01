{ runCommand }:

runCommand "vpn" { } ''
  mkdir -p $out/bin
  cp ${./vpn.sh} $out/bin/vpn
  chmod +x $out/bin/vpn
''
