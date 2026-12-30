{
  config,
  pkgs,
  lib,
  isArchLinux,
  # Headless boxes (server, workserver, runpod): skip interactive-host extras
  # like podman.
  isServer,
  isWork,
  # GPG commit/tag signing; true only where the key is reachable (Mac: native
  # key; laptop: agent forwarded over SSH from the Mac).
  gpgSign,
  ...
}:

let
  # This repo — the base for the out-of-store config symlinks below.
  dotfiles = "${config.home.homeDirectory}/.config/home-manager";

  # Platform checks; stdenv.isDarwin/isLinux are deprecated on modern nixpkgs.
  isDarwin = pkgs.stdenv.hostPlatform.isDarwin;
  isLinux = pkgs.stdenv.hostPlatform.isLinux;
  msgbus = pkgs.callPackage ./pkgs/msgbus/msgbus.nix { };

  # Dedicated post-quantum hybrid SSH signing key (ML-DSA-44 + Ed25519) used for
  # Git & Jujutsu commit/tag signing (never added to any authorized_keys).
  # Mac signs directly from the key file; Linux boxes (netcup/laptop) sign via
  # the forwarded personal SSH agent so the private key never leaves the Mac.
  sshSigningPubKey = "ssh-mldsa44-ed25519 AAAAE3NzaC1tbGRzYTQ0LWVkMjU1MTkAAAVA3nZpd4Na70ZUdaVxp7ntfWvXw/R0dCEfAK9kz2e1YRYThJ0+9uzafOqZ531nPJSMPQHmz0yUUOcFaWxzGx1mYX/oF68nY7H0ZBKqipPcxdmmztNbbOJ6pNbDwBaWfBbDTMtBHF6u3064WNQGqbgXX8jhvH0TnZAIN6cHzZ6cQ1L+/VJL6L4eexqvfPxlcs2J8xj0TFfP1B0xYJ5JYgW4kIn8cArAN1hNYSM3E5TtbbORoBlLtKgkuxr6/eh39urB7h8MvjHBNTRQ5akrn6+CQt5vjFBroa/EtDZnyEvZ+NIzDmgntLiB+OR0hbmugYiVMn0wtdVetTvJTNAoPS/Si3iO+eNZy7WtZCt7XtxGfyJK53FczrXlxqwt0hcHiysXyjHZrdqOblO1Y6CliO7abEeQfGtMg6g+Pj0kHPVcix8IGvWlQzbFZnI3mW7yOellPmPR55OaSvJDW3omD7yY/2o3WHaH+/XTOKdWkWoqZMKffe09sUHs/tOSkId8oE0EzWPEojSIdejJwC4GTcNcAveYqmc9RvnurF6pT6U3+9ywlrjq3ed/yACnv6FwpgvmVxbg0q5Yv6fR9hW4X7PhV/rOPTzG24Tr9Ivw1StbSaOABcdOLmaR4HLIYxqp1D5L46gPPcX4326fvM/ty2p0bHz7TCNIp+nJtLEuXSpdORpvLKShcIXUVs9S/qBB4oPvbB7KuHpKF606BTWaLGGGD654Ielj2xECpiA/zrS7KjsgUK+rjOb1OFMPZPyhj7ZnTr8Q9Q6I/HOkgNzz0d7sQ8jHL3qbta+LkyYhJlNrLl4fV/18KG+SzMv1KZYxh6532rP1K/4+vakkXXCGU3s10xIoUUwZQ6uM2Jl8w2kVOFpaVnEgbRwCopgYO1NupWvRfRliCE8jMVZw09fDcSekrsYdkU9ftQIN2j1l4QKuTya9zFElrq9UdO/874oA3Ud2RiyMY3it+oEDqaZtGZ39J87ExhE2H+efGBhfIInGq5hhiOngAM83fOcJDD2Pn2mjlqSuCsSNnJIDKKUJMpFOBKNXMzcYepYUbvpmJa8FWPIe4vLFLqWaK+PR9nLSMqqTHhgbUR1I4arq8+cnixPeoRbF6IN12NMRSC2nR6VEoulX16qYGZE2iEnhbC8jBVttjCyI1jUvf7lzfcUUUsfnlDFNJbWPq69n4qQdTy758h6/uSQJb9h4JovTWf2B67s5Ezz19A8vfDKUTXCww0v39tivL7o3V6eqAE7KH3VksSwb7ki9JKlG+8tT/wGJFrbAYhLxubL1g7B0Mqq8m9+5Lb2gqHJkmcC6uudxXGNqYby/J8dcsk0KNxaWpUfWdnbofUdylFBBsQEwY4s7w5H9e5Pq29QWRf1q0NXNk18HpZufKaDMkgCrzjk07YWq5T+Eb0o7CmibYAv5HtkIGLdR333FvL72yZUeUxjYY159bUlGHio7MJMy3FyS02CyCBv74XQVeg8cfz2ZQJeIhZ38Evi/8v38igMIgFsQKZEYBTztZsRYh4gNnwb6itfLvxRFBL0g0+2+SAHUppm1kAz5VbhnHwHGBeFD6w+ku4Ba1AF9DKWLfqAMe99s/3Q+yrQ95DXMBvmLmv4hBYxQsHWbvy9wL/BCNXlY36q+GH2KTLLPwsOiRdzh2Gqm71RZIgs2z+iFAdNyZBaZwtMeLzguLevLSrdo230xXo0rT7YgCqaQmXQECgM8UwhHafb55yRRNLZBQzU44LCgocYj0cPbGUmorauXhA/ajxAPRhYYK81Qwka4EtaaK+Zxcah320mA abhik@abhikjain.xyz git-signing";
  sshSigningKey =
    if isDarwin then
      "${config.home.homeDirectory}/.ssh/id_mldsa44_ed25519_signing"
    else
      "key::${sshSigningPubKey}";
  jjSigningKey =
    if isDarwin then
      "${config.home.homeDirectory}/.ssh/id_mldsa44_ed25519_signing"
    else
      sshSigningPubKey;
  allowedSignersFile = "${config.xdg.configHome}/git/allowed_signers";

  # A clang/cc/clang++/c++ that link with mold by default, so *every* C/C++ build
  # on this user's Linux hosts uses mold — not just Rust (which the cargo config
  # below also covers). Each driver execs the real nixpkgs clang wrapper (so all
  # the include/libc/startfile setup is untouched), only adding the linker:
  #   --ld-path=<mold>  pin mold by absolute path (PATH-independent, unambiguous)
  #   -Wno-unused-...   keep compile-only (-c) runs quiet, since the linker flag
  #                     is unused when not linking.
  # Nix builds and their sandboxed stdenv are deliberately NOT touched (they pin
  # their own toolchains); this only affects compilers *you* invoke. CUDA/nvcc
  # linking is pinned per-project instead.
  moldClang = pkgs.runCommand "clang-mold-${pkgs.clang.version}" { } ''
        mkdir -p $out/bin
        for f in ${pkgs.clang}/bin/*; do
          ln -s "$f" "$out/bin/$(basename "$f")"
        done
        rm -f $out/bin/clang $out/bin/cc $out/bin/clang++ $out/bin/c++
        for c in clang cc; do
          cat > "$out/bin/$c" <<'EOF'
    #!${pkgs.runtimeShell}
    exec ${pkgs.clang}/bin/clang --ld-path=${pkgs.mold}/bin/ld.mold -Wno-unused-command-line-argument "$@"
    EOF
          chmod +x "$out/bin/$c"
        done
        for cxx in clang++ c++; do
          cat > "$out/bin/$cxx" <<'EOF'
    #!${pkgs.runtimeShell}
    exec ${pkgs.clang}/bin/clang++ --ld-path=${pkgs.mold}/bin/ld.mold -Wno-unused-command-line-argument "$@"
    EOF
          chmod +x "$out/bin/$cxx"
        done
  '';
in
{
  home = {
    username = "abhik";
    homeDirectory = if isDarwin then "/Users/abhik" else "/home/abhik";
    stateVersion = "26.05";

    # nixpkgs is nixos-unstable, Home Manager is master. After each release
    # branch-off HM bumps its release string a few weeks before unstable does,
    # and the check only warns about that skew. Permanent, not a workaround.
    enableNixpkgsReleaseCheck = false;

    sessionVariables = {
      EDITOR = "nvim";
      # Restrict zmx socket dirs & logs to owner-only (upstream defaults are 0750/0640),
      # and disable Ctrl+\ detach so Neovim terminal mode (<C-\> -> <C-\><C-n>) works.
      ZMX_DIR_MODE = "0700";
      ZMX_LOG_MODE = "0600";
      ZMX_NO_DETACH_KEY = "1";
    }
    // lib.optionalAttrs isDarwin {
      HOMEBREW_PREFIX = "/opt/homebrew";
      HOMEBREW_CELLAR = "/opt/homebrew/Cellar";
      HOMEBREW_REPOSITORY = "/opt/homebrew";
      INFOPATH = "/opt/homebrew/share/info:\${INFOPATH:-}";
    };

    sessionPath = [
      "$HOME/.local/bin"
      "$HOME/.opencode/bin"
      "$HOME/.cargo/bin"
    ]
    ++ lib.optionals isLinux [
      # Standalone Home Manager installs land in ~/.nix-profile, but Nix's own
      # profile script only adds it to PATH for *login* shells. A non-interactive
      # SSH command (`ssh host cmd`) runs a non-login shell — which is exactly how
      # rsync/git/etc. invoke their remote helper (`ssh host rsync --server …`).
      # Without this entry the remote tool isn't found ("command not found", child
      # exits 127), so `rsync laptop:… host:…` dies with io_read/EOF errors even
      # though `rsync` works in an interactive shell. Threading it through
      # sessionPath puts it in hm-session-vars.sh, which the HM-managed .zshenv
      # sources for non-login shells. No-op on NixOS (useUserPackages has no
      # ~/.nix-profile, and the system already sets a full non-login PATH).
      "$HOME/.nix-profile/bin"
    ]
    ++ lib.optionals isDarwin [
      # Prefer Home Manager packages when Homebrew provides the same command.
      "${config.home.profileDirectory}/bin"
      "/opt/homebrew/bin"
      "/opt/homebrew/sbin"
      "$HOME/.ghcup/bin"
    ];

    packages =
      with pkgs;
      [
        bat
        (pkgs.callPackage ./pkgs/bgjob/bgjob.nix { })
        bun
        (pkgs.callPackage ./pkgs/cl/cl.nix { })
        curl
        difftastic
        dprint
        eza
        fd
        git-lfs
        go
        gnupg
        htop
        jq
        lazyjj
        neovim
        nixfmt
        nodejs_24
        openssh
        pkgconf
        ripgrep
        rustup
        sd
        statix
        uv
        zmx
        (pkgs.callPackage ./pkgs/zm/zm.nix { })
      ]
      ++ lib.optionals isDarwin [
        coreutils
        gh
        runpodctl
      ]
      ++ lib.optionals isLinux [
        moldClang # clang/cc/clang++/c++ that default to linking with mold (see `let` above)
        clang-tools # clangd language server (+ clang-format/clang-tidy) for C/C++ editing
        flamegraph
        mold # the fast linker itself + CLI; used by moldClang and by the cargo config below
        valgrind
      ]
      # Personal message bus & security-sweep CLIs (never installed on Linux workserver).
      ++ lib.optionals (!isWork || isDarwin) [
        msgbus.cli
        (pkgs.callPackage ./pkgs/security-sweep/security-sweep.nix { })
      ]
      # Container tooling for interactive hosts; headless boxes skip it.
      ++ lib.optionals (!isServer) [
        podman
        podman-compose
      ]
      ++ lib.optionals isWork [
        (pkgs.callPackage ./pkgs/cswap/cswap-work.nix { })
      ];

    # Build Rust with clang as the link driver and mold as the actual linker
    # (Linux only — macOS ships its own toolchain and mold isn't for Darwin).
    # Scoped to this host's own target triple so cross-compiles are untouched;
    # the triple is taken from nixpkgs so it's correct on x86_64 and aarch64
    # alike. The moldClang from home.packages already defaults to mold, so the
    # -fuse-ld below is redundant — kept so Rust's linker choice is explicit and
    # self-documenting in cargo's own config.
    file = lib.mkIf isLinux {
      ".cargo/config.toml".text = ''
        [target.${pkgs.stdenv.hostPlatform.config}]
        linker = "clang"
        rustflags = ["-C", "link-arg=-fuse-ld=mold"]
      '';
    };
  };

  programs = {
    git = {
      enable = true;
      lfs.enable = true;
      settings = {
        user = {
          name = "Abhik Jain";
          email = "abhik@abhikjain.xyz";
        }
        // lib.optionalAttrs gpgSign {
          signingkey = sshSigningKey;
        };
        init.defaultBranch = "main";
        core.compression = 0;
        merge.conflictstyle = "diff3";
        diff.colorMoved = "default";
        pack.windowsMemory = "256m";
        http.postBuffer = 524288000;
        gpg = {
          ssh = {
            allowedSignersFile = allowedSignersFile;
          }
          // lib.optionalAttrs gpgSign {
            program = "${pkgs.openssh}/bin/ssh-keygen";
          };
        }
        // lib.optionalAttrs gpgSign {
          format = "ssh";
        };
      }
      // lib.optionalAttrs gpgSign {
        commit.gpgsign = true;
        tag.gpgSign = true;
      };
    };

    delta = {
      enable = true;
      enableGitIntegration = true;
      options = {
        navigate = true;
        light = false;
      };
    };

    zoxide = {
      enable = true;
      enableZshIntegration = true;
    };

    starship = {
      enable = true;
      enableZshIntegration = true;
      settings = {
        time.disabled = false;
      };
    };

    zsh = {
      enable = true;
      autocd = true;
      defaultKeymap = "viins";

      initContent = lib.mkMerge [
        (lib.mkOrder 525 (
          lib.optionalString isDarwin ''
            if [[ -d /opt/homebrew/share/zsh/site-functions ]]; then
              fpath=(/opt/homebrew/share/zsh/site-functions $fpath)
            fi
          ''
        ))
        ''
          # Refresh forwarded SSH_AUTH_SOCK inside zmx sessions on reconnect (no eval).
          if [[ -n "''${ZMX_SESSION:-}" ]] && command -v zmx >/dev/null 2>&1; then
            _zmx_sync_ssh_auth_sock() {
              local sock
              sock=$(zmx print-env . SSH_AUTH_SOCK 2>/dev/null) || return 0
              if [[ -n "$sock" && -S "$sock" ]]; then
                export SSH_AUTH_SOCK="$sock"
              fi
            }
            autoload -Uz add-zsh-hook
            add-zsh-hook precmd _zmx_sync_ssh_auth_sock
          fi
        ''
      ];

      history = {
        path = "$HOME/.zsh_history";
        size = 10000;
        save = 100000;
        extended = true;
      };

      setOptions = [
        "extendedglob"
        "notify"
      ];

      syntaxHighlighting.enable = true;
      autosuggestion.enable = true;
      historySubstringSearch.enable = true;

      shellAliases = {
        v = "nvim";
        la = "eza -la --group-directories-first";

        # cargo
        cb = "cargo build";
        cbr = "cargo build --release";
        cr = "cargo run";
        crr = "cargo run --release";
        ct = "cargo test";
        ctr = "cargo test --release";

        # git
        gc = "git checkout";
        gcm = "git checkout main";
        gcb = "git checkout -b";
        gs = "git stash";
        gb = "git branch";
        gbd = "git branch -D";
        gpl = "git pull";
        gp = "git push";
        lg = "lazygit";

        dks = "docker start";
        dkq = "docker stop";
        dki = "docker images";
        dkp = "docker ps -a";

        # podman
        spd = "podman machine start";
        pc = "podman-compose";

        # update
        drc = lib.mkIf isDarwin "bash -euo pipefail \"$HOME/.config/home-manager/pkgs/cache-check.sh\" \"$HOME/.config/home-manager#darwinConfigurations.Luminerds-Laptop.system\"";
        dr = lib.mkIf isDarwin "drc && sudo darwin-rebuild switch --flake \"$HOME/.config/home-manager#Luminerds-Laptop\"";
        update_all =
          if isDarwin then
            "sudo determinate-nixd upgrade && dr && rustup update && cargo install-update --all"
          else
            lib.optionalString (
              !isServer
            ) "bash \"$HOME/.config/home-manager/pkgs/helium/update-helium.sh\" && "
            + "{ ! command -v determinate-nixd >/dev/null || sudo determinate-nixd upgrade; } && rustup update && cargo install-update --all";
      }
      # docker daemon control — only meaningful where systemd runs (no
      # systemctl on macOS or inside the runpod container)
      // lib.optionalAttrs (isLinux && !isServer) {
        sdk = "sudo systemctl start docker.service";
        qdk = "sudo systemctl stop docker.service";
      }
      // lib.optionalAttrs isArchLinux {
        # paru (arch)
        psu = "paru -S --needed --noconfirm";
        psy = "paru -Syu --needed --noconfirm";
        pss = "paru -Ss";
      };
    };

    yazi = {
      enable = true;
      enableZshIntegration = true;

      plugins = {
        bookmarks = pkgs.yaziPlugins.bookmarks;
      };

      keymap = {
        mgr.prepend_keymap = [
          {
            on = [ "m" ];
            run = "plugin bookmarks save";
            desc = "Save current position as a bookmark";
          }
          {
            on = [ "'" ];
            run = "plugin bookmarks jump";
            desc = "Jump to a bookmark";
          }
          {
            on = [
              "b"
              "d"
            ];
            run = "plugin bookmarks delete";
            desc = "Delete a bookmark";
          }
          {
            on = [
              "b"
              "D"
            ];
            run = "plugin bookmarks delete_all";
            desc = "Delete all bookmarks";
          }
        ];
      };
    };

    fzf = {
      enable = true;
      enableZshIntegration = true;
      # Atuin owns Ctrl-R. An empty command is HM's supported way to yield it;
      # without this HM warns about the conflict on every eval (checked
      # 2026-09). fzf keeps Ctrl-T (files) and Alt-C (cd).
      historyWidget.command = "";
    };

    atuin = {
      enable = true;
      enableZshIntegration = true;
    };

    home-manager.enable = true;

    direnv = {
      enable = true;
      enableZshIntegration = true;
      nix-direnv.enable = true;
    };

    lazygit = {
      enable = true;
      settings = {
        git = {
          diffRenderers = [
            {
              colorArg = "always";
              command = "delta --dark --paging=never";
            }
            {
              type = "extDiff";
              command = "difft --color=always";
            }
          ];
        };
        os = {
          edit = ''[ -z "$NVIM" ] && nvim -- {{filename}} || nvim --server "$NVIM" --remote-send "q" && nvim --server "$NVIM" --remote {{filename}}'';
          editAtLine = ''[ -z "$NVIM" ] && nvim +{{line}} -- {{filename}} || nvim --server "$NVIM" --remote-send "q" && nvim --server "$NVIM" --remote {{filename}} && nvim --server "$NVIM" --remote-send ":{{line}}<CR>"'';
        };
      };
    };

    jujutsu = {
      enable = true;
      settings = {
        user = {
          name = "Abhik Jain";
          email = "abhik@abhikjain.xyz";
        };
        ui = {
          pager = "delta";
          default-command = "log";
          diff-formatter = ":git";
        };
      }
      // lib.optionalAttrs gpgSign {
        signing = {
          behavior = "own"; # sign commits I author; "force" = all, "drop" = off
          backend = "ssh";
          key = jjSigningKey;
          backends.ssh = {
            program = "${pkgs.openssh}/bin/ssh-keygen";
            allowed-signers = allowedSignersFile;
          };
        };
      };
    };
  };

  # The manpages build forces HM's options.json derivation, which makes Nix
  # warn "references the store path ... without a proper context" on every
  # eval. Still the case with Nix 2.35 + HM 26.11 (checked 2026-09). Docs are
  # online; delete this line to restore `man home-configuration.nix`.
  manual.manpages.enable = false;

  xdg.configFile = {
    beets.source = config.lib.file.mkOutOfStoreSymlink "${dotfiles}/beets";
    nvim.source = config.lib.file.mkOutOfStoreSymlink "${dotfiles}/nvim";
    "git/allowed_signers".text = "abhik@abhikjain.xyz ${sshSigningPubKey}\n";
  };

  # Local push-hint SSE watcher for personal msgbus (never enabled on workserver).
  launchd.agents.msgbus-watch = lib.mkIf isDarwin {
    enable = true;
    config = {
      ProgramArguments = [
        "${msgbus.cli}/bin/msgbus"
        "watch-daemon"
      ];
      RunAtLoad = true;
      KeepAlive = {
        SuccessfulExit = false;
      };
      ProcessType = "Background";
      StandardOutPath = "${config.home.homeDirectory}/Library/Logs/msgbus-watch.log";
      StandardErrorPath = "${config.home.homeDirectory}/Library/Logs/msgbus-watch.log";
    };
  };

  systemd = lib.optionalAttrs (isLinux && !isWork) {
    user.services.msgbus-watch = {
      Unit = {
        Description = "Local push-hint SSE watcher for personal msgbus";
        After = [
          "network-online.target"
          "msgbusd.service"
        ];
      };
      Service = {
        ExecStart = "${msgbus.cli}/bin/msgbus watch-daemon";
        Restart = "on-failure";
        RestartSec = 3;
      };
      Install.WantedBy = [ "default.target" ];
    };
  };
}
