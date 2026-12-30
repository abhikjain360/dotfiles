{
  pkgs,
  lib,
  config,
  sofka,
  ...
}:

let
  isLinux = pkgs.stdenv.hostPlatform.isLinux;
  podman = "${config.services.podman.package}/bin/podman";
  heliumBridge = pkgs.callPackage ./pkgs/helium-bridge/helium-bridge.nix { };

  # Docker CLI shim backed by rootless Podman:
  # - Parses global flags so container-starting subcommands are still matched.
  # - Only wraps container-starting actions in a transient systemd user scope
  #   (preferring the host's systemd-run on non-NixOS, with a clean fallback
  #   when no user D-Bus is available) so conmon/cgroups aren't tied to an SSH
  #   or zmx scope; strips INVOCATION_ID either way.
  # - Maps `-u <host-uid>` on `run`/`create` to PODMAN_USERNS=keep-id so bind
  #   mounts keep host UID ownership, without overriding an explicit `--userns`
  #   or `PODMAN_USERNS` and without hardcoding a UID.
  dockerWrapper = pkgs.writeShellScriptBin "docker" ''
    uid="$(${pkgs.coreutils}/bin/id -u)"
    args=("$@")
    n=''${#args[@]}
    i=0

    subcmd=""
    while (( i < n )); do
      arg="''${args[i]}"
      case "$arg" in
        --config | -c | --context | -H | --host | -l | --log-level | --tlscacert | --tlscert | --tlskey)
          (( i += 2 ))
          ;;
        -*)
          (( i += 1 ))
          ;;
        *)
          subcmd="$arg"
          (( i += 1 ))
          break
          ;;
      esac
    done

    subsubcmd=""
    case "$subcmd" in
      container)
        while (( i < n )); do
          arg="''${args[i]}"
          case "$arg" in
            -*) (( i += 1 )) ;;
            *)
              subsubcmd="$arg"
              (( i += 1 ))
              break
              ;;
          esac
        done
        ;;
      compose)
        while (( i < n )); do
          arg="''${args[i]}"
          case "$arg" in
            -f | --file | -p | --project-name | --profile | --env-file | --project-directory | --ansi | --progress | --parallel)
              (( i += 2 ))
              ;;
            -*)
              (( i += 1 ))
              ;;
            *)
              subsubcmd="$arg"
              (( i += 1 ))
              break
              ;;
          esac
        done
        ;;
    esac

    if [[ "$subcmd" == "run" || "$subcmd" == "create" || ( "$subcmd" == "container" && ( "$subsubcmd" == "run" || "$subsubcmd" == "create" ) ) ]]; then
      has_userns=0
      need_keep_id=0
      j=$i
      while (( j < n )); do
        arg="''${args[j]}"
        case "$arg" in
          --)
            break
            ;;
          --userns | --userns=*)
            has_userns=1
            [[ "$arg" == "--userns" ]] && (( j += 1 ))
            ;;
          -u | --user)
            if (( j + 1 < n )); then
              val="''${args[j + 1]}"
              if [[ "$val" == "$uid" || "$val" == "$uid:"* ]]; then
                need_keep_id=1
              fi
              (( j += 1 ))
            fi
            ;;
          -u=* | --user=*)
            val="''${arg#*=}"
            if [[ "$val" == "$uid" || "$val" == "$uid:"* ]]; then
              need_keep_id=1
            fi
            ;;
          -u"$uid" | -u"$uid":*)
            need_keep_id=1
            ;;
        esac
        (( j += 1 ))
      done
      if (( need_keep_id && !has_userns )) && [[ -z "''${PODMAN_USERNS:-}" ]]; then
        export PODMAN_USERNS=keep-id
      fi
    fi

    need_scope=0
    case "$subcmd:$subsubcmd" in
      run:* | start:* | restart:* | container:run | container:start | container:restart | compose:up | compose:run | compose:start | compose:restart)
        need_scope=1
        ;;
    esac

    if (( need_scope )); then
      runtime_dir="''${XDG_RUNTIME_DIR:-/run/user/$uid}"
      if [[ -x /usr/bin/systemd-run ]]; then
        systemd_run=/usr/bin/systemd-run
      else
        systemd_run="${pkgs.systemd}/bin/systemd-run"
      fi
      if [[ -S "$runtime_dir/bus" || -n "''${DBUS_SESSION_BUS_ADDRESS:-}" ]]; then
        export XDG_RUNTIME_DIR="$runtime_dir"
        exec "$systemd_run" --user --scope --quiet --collect \
          ${pkgs.coreutils}/bin/env -u INVOCATION_ID ${podman} "$@"
      fi
    fi

    unset INVOCATION_ID
    exec ${podman} "$@"
  '';
in
{
  home = {
    sessionVariables = lib.optionalAttrs isLinux {
      DOCKER_HOST = "unix://\${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/podman/podman.sock";
      TESTCONTAINERS_RYUK_DISABLED = "true";
    };

    packages = with pkgs; [
      azure-cli
      bacon
      cargo-deny
      cargo-machete
      cargo-nextest
      clickhouse
      diesel-cli
      glab
      just
      sofka.packages.${pkgs.stdenv.hostPlatform.system}.sofka
      kubectl
      podman-compose
      postgresql
      python3
      sqlite-interactive
      (writeShellScriptBin "pnpm" ''
        exec ${nodejs_24}/bin/corepack pnpm "$@"
      '')
      dockerWrapper
      heliumBridge
    ];
  };

  systemd = lib.optionalAttrs isLinux {
    user.services.cswap-auto = {
      Unit = {
        Description = "Claude account auto-switch at 90% usage";
        After = [ "network-online.target" ];
      };
      Service = {
        ExecStart = "${pkgs.callPackage ./pkgs/cswap/cswap-work.nix { }}/bin/cswap-work auto";
        Restart = "always";
        RestartSec = 10;
      };
      Install.WantedBy = [ "default.target" ];
    };
  };

  xdg.configFile = lib.optionalAttrs isLinux {
    "systemd/user/podman.socket".source =
      "${config.services.podman.package}/share/systemd/user/podman.socket";
    "systemd/user/podman.service".source =
      "${config.services.podman.package}/share/systemd/user/podman.service";
    "systemd/user/sockets.target.wants/podman.socket".source =
      "${config.services.podman.package}/share/systemd/user/podman.socket";
  };

  services.podman = {
    enable = true;
    autoUpdate.enable = false;
    settings.containers.containers.netns = "bridge";
  };

  programs = {
    zsh = {
      shellAliases = {
        gcm = lib.mkForce "git checkout master";
        # The work's flake.nix + direnv uses it's own outdated claude package
        claude = "${config.home.homeDirectory}/.local/bin/claude";
      };
    };

    # Only the deltas from common.nix — the shared settings
    # (compression, postBuffer, name, ...) merge through untouched.
    git.settings = {
      user.email = lib.mkForce "abhik.jain@luminovo.com";
      init.defaultBranch = lib.mkForce "master";
    };
  };
}
