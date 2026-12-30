{
  bun,
  coreutils,
  podman,
  runCommand,
  systemd,
}:

runCommand "docker" { } ''
  mkdir -p $out/bin $out/share/docker-podman
  cp ${./docker-podman.ts} $out/share/docker-podman/docker-podman.ts
  cat > $out/bin/docker <<EOF
#!/bin/sh
export DOCKER_PODMAN_BIN="${podman}/bin/podman"
export DOCKER_ENV_BIN="${coreutils}/bin/env"
export DOCKER_SYSTEMD_RUN_BIN="${systemd}/bin/systemd-run"
exec ${bun}/bin/bun "$out/share/docker-podman/docker-podman.ts" "\$@"
EOF
  chmod +x $out/bin/docker
''
