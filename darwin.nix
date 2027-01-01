{ config, lib, pkgs, ... }:

let
  user = lib.escapeShellArg config.system.primaryUser;
  home = config.users.users.abhik.home;
  msgbus = pkgs.callPackage ./pkgs/msgbus/msgbus.nix { };
  heliumBridgeTunnel = pkgs.callPackage ./pkgs/helium-bridge/helium-bridge-tunnel.nix { };
  localForward = pkgs.callPackage ./pkgs/local-forward/local-forward.nix { };
  vpn = pkgs.callPackage ./pkgs/vpn/vpn.nix { };
  workAlert = pkgs.callPackage ./pkgs/work-alert/work-alert.nix {
    msgbus = msgbus.cli;
  };

  # These preferences use CFPreferences' current-host scope. Resolve the host at
  # activation time so the same settings apply on every Mac, without UUIDs.
  currentHostPreferences = {
    NSGlobalDomain = {
      "com.apple.trackpad.enableSecondaryClick" = true;
      # Caps Lock -> Escape as System Settings stores it. This is the form that
      # survives a reboot; the hidutil mapping in system.keyboard does not.
      "com.apple.keyboard.modifiermapping.0-0-0" = [
        {
          HIDKeyboardModifierMappingDst = 30064771113;
          HIDKeyboardModifierMappingSrc = 30064771129;
        }
      ];
    };
    "com.apple.controlcenter".Display = 24; # Hide the display menu-bar control.
    "com.apple.screensaver".idleTime = 0; # Never start the screen saver on idle.
  };
in
{
  users.users.abhik.home = "/Users/abhik";

  home-manager.users.abhik =
    { config, pkgs, ... }:
    let
      dotfiles = "${config.home.homeDirectory}/.config/home-manager";
      browserpassHost = pkgs.callPackage ./pkgs/browserpass-host/browserpass-host.nix { };
      heliumBridge = pkgs.callPackage ./pkgs/helium-bridge/helium-bridge.nix { };
    in
    {
      home.packages = [ heliumBridge vpn ];

      # Browserpass native messaging host for Helium (all profiles), backed by
      # Clipper (Touch ID on fetch) and KeePassXC work.kdbx.
      home.file."Library/Application Support/net.imput.helium/NativeMessagingHosts/com.github.browserpass.native.json".text =
        builtins.toJSON {
          name = "com.github.browserpass.native";
          description = "Browserpass native host backed by Clipper and KeePassXC";
          path = "${browserpassHost}/bin/browserpass-host";
          type = "stdio";
          allowed_origins = [
            "chrome-extension://naepdomgkenhinolocfifgehidddafch/"
            "chrome-extension://pjmbgaakjkbhpopmakjoedenlfdmcdgm/"
            "chrome-extension://klfoddkbhleoaabpmiigbmpbjfljimgb/"
          ];
        };

      # Direct local Native Messaging + MCP bridge for Helium (1 Abhik & 2 Work profiles).
      home.file."Library/Application Support/net.imput.helium/NativeMessagingHosts/com.abhik.helium_bridge.json".text =
        builtins.toJSON {
          name = "com.abhik.helium_bridge";
          description = "Helium Bridge native messaging host for personal and work profiles";
          path = "${heliumBridge}/bin/helium-bridge";
          type = "stdio";
          allowed_origins = [
            "chrome-extension://nnaamhebmbgkojilhajpkejbebjapfjl/"
          ];
        };

      # Only config.toml: alauncher's secrets.toml (API keys) stays a plain local
      # file beside it, outside this repo.
      xdg.configFile."alauncher/config.toml".source =
        config.lib.file.mkOutOfStoreSymlink "${dotfiles}/alauncher/config.toml";

      xdg.configFile."wireproxy/wireproxy.conf".text = ''
        WGConfig = ${config.home.homeDirectory}/.config/surfshark/wg.conf

        [Socks5]
        BindAddress = 127.0.0.1:25344

        [http]
        BindAddress = 127.0.0.1:25345
      '';
    };

  nix.enable = false;

  nixpkgs.config.allowUnfree = true;

  nixpkgs.overlays = [
    (
      final: prev:
      let
        conceal-copy-js = prev.writeText "conceal-copy.js" ''
          ObjC.import("AppKit");
          function run() {
            var d = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;
            var s = $.NSString.alloc.initWithDataEncoding(d, $.NSUTF8StringEncoding);
            if (!s || s.isNil()) s = $("");
            var pb = $.NSPasteboard.generalPasteboard;
            var concealed = $("org.nspasteboard.ConcealedType");
            pb.clearContents;
            pb.declareTypesOwner($([concealed, $.NSPasteboardTypeString]), $());
            pb.setStringForType(s, $.NSPasteboardTypeString);
            pb.setStringForType(s, concealed);
          }
        '';
        # pass/passage's Darwin clip() calls a bare `pbcopy`; shadow it on PATH.
        conceal-pbcopy = prev.writeShellScriptBin "pbcopy" ''
          exec /usr/bin/osascript -l JavaScript ${conceal-copy-js}
        '';
      in
      {
        # Route pass's clipboard copy through a shim that tags the macOS pasteboard
        # with the nspasteboard.org "concealed" type, so Clipper (and other
        # clipboard history/sync tools) skip copied passwords. Upstream pass's
        # Darwin clip() does a plain `pbcopy`, which carries no such marker, so the
        # password otherwise looks like ordinary text and gets captured/synced.
        pass = prev.symlinkJoin {
          name = "pass-conceal";
          paths = [ prev.pass ];
          nativeBuildInputs = [ prev.makeWrapper ];
          postBuild = "wrapProgram $out/bin/pass --prefix PATH : ${conceal-pbcopy}/bin";
        };

        # Same conceal shim for passage (age-backed PQ password store), plus a
        # workaround for a nixpkgs packaging bug where .passage-wrapped sources
        # lib/passage/platform.sh while nixpkgs installs lib/password-store/platform.sh.
        passage = prev.symlinkJoin {
          name = "passage-conceal";
          paths = [ prev.passage ];
          nativeBuildInputs = [ prev.makeWrapper ];
          postBuild = ''
            # Remove colliding lib/password-store (nixpkgs installed passage's
            # platform.sh there, which conflicts with pass in buildEnv); the
            # wrapped script below sources it directly from prev.passage.
            rm -rf "$out/lib/password-store"
            rm -f "$out/bin/passage" "$out/bin/.passage-wrapped"
            cp "${prev.passage}/bin/.passage-wrapped" "$out/bin/.passage-wrapped"
            chmod u+w "$out/bin/.passage-wrapped"
            substituteInPlace "$out/bin/.passage-wrapped" \
              --replace-fail "${prev.passage}/lib/passage/platform.sh" \
                             "${prev.passage}/lib/password-store/platform.sh"
            chmod 0555 "$out/bin/.passage-wrapped"
            orig_path=$(grep -aoE '/nix/store/[A-Za-z0-9._+-]+/bin(:/nix/store/[A-Za-z0-9._+-]+/bin)+' "${prev.passage}/bin/passage" | head -n 1)
            test -n "$orig_path"
            makeWrapper "$out/bin/.passage-wrapped" "$out/bin/passage" \
              --prefix PATH : "${conceal-pbcopy}/bin:$orig_path"
          '';
        };
      }
    )
  ];

  security.pam.services.sudo_local = {
    touchIdAuth = true;
    # pam_reattach, so Touch ID for sudo also works inside zellij/tmux.
    reattach = true;
  };

  services.openssh.enable = false; # Disabled: inbound SSH to this Mac is unused (macOS default allows password auth)

  networking = {
    knownNetworkServices = [ "Wi-Fi" ];
    # Bootstrap/fallback only; encrypted PQ DoH (TLS 1.3 X25519MLKEM768) is
    # configured via the native macOS profile in ./darwin/cloudflare-doh.mobileconfig.
    dns = [ "1.1.1.1" ];

    # Live state from `socketfilterfw --getglobalstate --getblockall
    # --getstealthmode --getallowsigned`. /Library/Preferences/com.apple.alf.plist
    # no longer exists on macOS 26, so never infer the firewall state from it.
    # The Vanta compliance agent is installed and typically checks this.
    applicationFirewall = {
      enable = true;
      blockAllIncoming = false;
      allowSigned = true;
      allowSignedApp = true;
      enableStealthMode = false;
    };
  };

  power = {
    # From `sudo systemsetup -getrestartfreeze`. restartAfterPowerFailure is
    # "Not supported on this machine", so it stays unset.
    restartAfterFreeze = true;
    sleep = {
      computer = 1;
      harddisk = 10;
      allowSleepByPowerButton = true;
      # The display timeout differs between battery and AC; see
      # system.activationScripts.power below.
    };
  };

  launchd.user.agents.wireproxy = {
    command = "${pkgs.wireproxy}/bin/wireproxy -c ${home}/.config/wireproxy/wireproxy.conf";
    serviceConfig = {
      RunAtLoad = true;
      KeepAlive = true;
      ProcessType = "Background";
      ThrottleInterval = 5;
      StandardOutPath = "${home}/Library/Logs/wireproxy.log";
      StandardErrorPath = "${home}/Library/Logs/wireproxy.log";
    };
  };

  launchd.user.agents.ssh-load-keys = {
    command = "/Users/abhik/.ssh/load-keys.sh";
    serviceConfig = {
      RunAtLoad = true;
      # Keep the isolated personal and work ssh-agents alive after the script exits.
      AbandonProcessGroup = true;
      StandardOutPath = "/tmp/ssh-load-keys.log";
      StandardErrorPath = "/tmp/ssh-load-keys.log";
    };
  };

  launchd.user.agents.work-alert-relay = {
    command = "${workAlert}/bin/work-alert relay";
    serviceConfig = {
      RunAtLoad = true;
      KeepAlive = {
        PathState = {
          "/Users/abhik/.config/helium-bridge/remote-tunnel.env" = true;
        };
      };
      ThrottleInterval = 5;
      StandardOutPath = "/Users/abhik/Library/Logs/work-alert-relay.log";
      StandardErrorPath = "/Users/abhik/Library/Logs/work-alert-relay.log";
    };
  };

  launchd.user.agents.helium-bridge-tunnel = {
    command = "${heliumBridgeTunnel}/bin/helium-bridge-tunnel";
    serviceConfig = {
      RunAtLoad = true;
      KeepAlive = {
        PathState = {
          "/Users/abhik/.config/helium-bridge/remote-tunnel.env" = true;
        };
      };
      ThrottleInterval = 10;
      StandardOutPath = "/Users/abhik/Library/Logs/helium-bridge-tunnel.log";
      StandardErrorPath = "/Users/abhik/Library/Logs/helium-bridge-tunnel.log";
    };
  };

  launchd.user.agents.pages-forward = {
    command = "${localForward}/bin/local-forward pages";
    serviceConfig = {
      RunAtLoad = true;
      KeepAlive = {
        PathState = {
          "/Users/abhik/.config/local-forward/forwards.env" = true;
        };
      };
      ThrottleInterval = 10;
      StandardOutPath = "/Users/abhik/Library/Logs/pages-forward.log";
      StandardErrorPath = "/Users/abhik/Library/Logs/pages-forward.log";
    };
  };

  launchd.user.agents.extra-forwards = {
    command = "${localForward}/bin/local-forward extra";
    serviceConfig = {
      RunAtLoad = true;
      KeepAlive = {
        PathState = {
          "/Users/abhik/.config/local-forward/forwards.env" = true;
        };
      };
      ThrottleInterval = 15;
      StandardOutPath = "/Users/abhik/Library/Logs/extra-forwards.log";
      StandardErrorPath = "/Users/abhik/Library/Logs/extra-forwards.log";
    };
  };

  launchd.daemons.nix-gc = {
    command = "/nix/var/nix/profiles/default/bin/nix-collect-garbage --delete-older-than 30d";
    serviceConfig = {
      RunAtLoad = false;
      StartCalendarInterval = [
        {
          Weekday = 7;
          Hour = 3;
          Minute = 15;
        }
      ];
    };
  };

  launchd.daemons.nix-optimise = {
    command = "/nix/var/nix/profiles/default/bin/nix-store --optimise";
    serviceConfig = {
      RunAtLoad = false;
      StartCalendarInterval = [
        {
          Weekday = 7;
          Hour = 4;
          Minute = 15;
        }
      ];
    };
  };

  system = {
    primaryUser = "abhik";
    stateVersion = 6;

    # macOS settings. Audited 2026-09-22 on macOS 26.6.2 (25G83) with nix-darwin
    # 4cff07d by reading live state: defaults read (user, -currentHost and
    # /Library/Preferences domains), pmset -g custom, socketfilterfw,
    # networksetup, scutil, sysadminctl -screenLock status, launchctl
    # print-disabled system. Every value below matched the Mac at audit time.
    # Deliberately unmanaged, with reasons:
    # - Screen lock: sysadminctl reports a 60 s delay. The legacy
    #   com.apple.screensaver askForPassword* keys that screensaver.* would write
    #   are absent and are not what macOS 26 enforces, so leave screensaver.* unset.
    # - time.timeZone: automatic time zone is on (com.apple.timezone.auto
    #   Active=1, currently resolving to Europe/Berlin); pinning would fight it.
    # - smb.NetBIOSName / ServerDescription: auto-derived from the computer name.
    # - Control Center: only Display=24 is a plain key; the rest of the menu-bar
    #   layout is opaque serialized state.
    # - Wallpaper, display arrangement, TCC/privacy grants, Bluetooth pairing,
    #   Wi-Fi credentials, Focus/notification rules, FileVault, Gatekeeper, SIP
    #   (all on), and universalaccess.reduceTransparency (already enabled in
    #   Accessibility -> Display; com.apple.universalaccess is TCC-protected so
    #   defaults write fails from a Nix-store zellij terminal binary without
    #   re-granting Full Disk Access on every zellij update).
    # - Third-party launchd daemons (cloudflared, docker, podman helper, iBoysoft
    #   NTFS, Vanta) come from their own installers, not launchd.daemons.
    # - Verified with sudo: /etc/sudoers is stock macOS (no security.sudo.*
    #   needed); network time is on with the default time.euro.apple.com (no
    #   nix-darwin option).
    # - Every other system.defaults option had no stored value on this Mac, i.e.
    #   macOS default; keep unset.

    keyboard = {
      enableKeyMapping = true;
      remapCapsLockToEscape = true;
    };

    activationScripts = {
      # nix-darwin's power.sleep.display and networking.wakeOnLan options cannot
      # express separate battery/AC values. Only touch profiles the Mac provides.
      power.text = lib.mkAfter ''
        if /usr/bin/pmset -g custom | /usr/bin/grep -q '^Battery Power:'; then
          /usr/bin/pmset -b displaysleep 2 womp 0 lessbright 1
          if /usr/bin/pmset -g cap | /usr/bin/grep -q '^[[:space:]]*lowpowermode$'; then
            /usr/bin/pmset -b lowpowermode 1
          fi
        fi
        if /usr/bin/pmset -g custom | /usr/bin/grep -q '^AC Power:'; then
          /usr/bin/pmset -c displaysleep 5 womp 1
          if /usr/bin/pmset -g cap | /usr/bin/grep -q '^[[:space:]]*lowpowermode$'; then
            /usr/bin/pmset -c lowpowermode 0
          fi
        fi
      '';

      # CustomUserPreferences has no current-host variant. Use the same user
      # context as nix-darwin's defaults writer, with -currentHost.
      userDefaults.text = lib.mkAfter (
        lib.concatStringsSep "\n" (
          lib.mapAttrsToList (
            domain: preferences:
            lib.concatStringsSep "\n" (
              lib.mapAttrsToList (
                key: value:
                ''launchctl asuser "$(id -u -- ${user})" sudo --user=${user} -- defaults -currentHost write ${lib.escapeShellArg domain} ${lib.escapeShellArg key} ${
                  lib.escapeShellArg (lib.generators.toPlist { escape = true; } value)
                }''
              ) preferences
            )
          ) currentHostPreferences
        )
        + "\n"
      );
    };

    defaults = {
      # Stable preferences without dedicated nix-darwin options.
      CustomUserPreferences.NSGlobalDomain = {
        AppleLanguages = [
          "en-US"
          "de-DE"
        ];
        AppleLocale = "en_US@rg=dezzzz";
        AppleMenuBarVisibleInFullscreen = true;
        AppleMiniaturizeOnDoubleClick = false;
        NSCloseAlwaysConfirmsChanges = true;
      };
      CustomUserPreferences."com.apple.finder".ShowSidebar = true;

      CustomSystemPreferences = {
        "/Library/Preferences/.GlobalPreferences" = {
          AppleLanguages = [
            "en-US"
            "de-DE"
          ];
          AppleLocale = "en_US@rg=dezzzz";
        };
        "/Library/Preferences/com.apple.SoftwareUpdate" = {
          AutomaticDownload = true;
          ConfigDataInstall = true;
          CriticalUpdateInstall = true;
          SplatEnabled = true;
        };
        "/Library/Preferences/com.apple.commerce".AutoUpdate = false;
        # Keep automatic timezone selection instead of pinning Europe/Berlin.
        "/Library/Preferences/com.apple.timezone.auto".Active = true;
      };

      CustomUserPreferences."com.apple.symbolichotkeys".AppleSymbolicHotKeys =
        let
          off = {
            enabled = false;
          };
          on = {
            enabled = true;
          };
          # [ <key-char> <key-code> <modifier-mask> ]; all of these are disabled.
          binding = parameters: {
            enabled = false;
            value = {
              inherit parameters;
              type = "standard";
            };
          };
        in
        {
          "15" = off; # Mission Control: Application windows
          "16" = off;
          "17" = off;
          "18" = off;
          "19" = off;
          "20" = off;
          "21" = off;
          "22" = off;
          "23" = off;
          "24" = off;
          "25" = off;
          "26" = off;
          "30" = binding [
            52
            21
            1179648
          ]; # Screenshots
          "31" = binding [
            52
            21
            1441792
          ];
          "60" = binding [
            32
            49
            262144
          ]; # Select previous/next input source
          "61" = binding [
            32
            49
            786432
          ];
          "64" = binding [
            32
            49
            1048576
          ]; # Spotlight search (cmd+space) — DISABLED for alauncher
          "65" = binding [
            32
            49
            1572864
          ]; # Finder search window (cmd+opt+space) — DISABLED
          "79" = on; # Move to space left/right etc.
          "80" = on;
          "81" = on;
          "82" = on;
          "164" = binding [
            65535
            65535
            0
          ];
        };

      NSGlobalDomain = {
        AppleInterfaceStyle = "Dark";
        KeyRepeat = 1;
        InitialKeyRepeat = 15;
        AppleShowAllExtensions = true;
        NSTableViewDefaultSizeMode = 1;
        NSAutomaticCapitalizationEnabled = true;
        NSAutomaticPeriodSubstitutionEnabled = true;
        _HIHideMenuBar = false;
        "com.apple.springing.delay" = 0.5;
        "com.apple.springing.enabled" = true;
        "com.apple.swipescrolldirection" = true;
        "com.apple.trackpad.enableSecondaryClick" = true;
        "com.apple.trackpad.forceClick" = true;
      };

      dock = {
        autohide = true;
        autohide-delay = 1000.0; # Preserve the effectively hidden Dock.
        autohide-time-modifier = 0.0;
        orientation = "left";
        persistent-apps = [ ];
        persistent-others = [ ];
        wvous-br-corner = 14;
      };

      finder = {
        FXPreferredViewStyle = "clmv";
        FXRemoveOldTrashItems = true;
        ShowExternalHardDrivesOnDesktop = true;
        ShowHardDrivesOnDesktop = false;
        ShowRemovableMediaOnDesktop = true;
        FXDefaultSearchScope = "SCcf";
      };

      screencapture = {
        location = "~/Documents";
        target = "file";
      };

      loginwindow = {
        GuestEnabled = false;
        SHOWFULLNAME = false;
      };

      WindowManager = {
        AppWindowGroupingBehavior = true;
        AutoHide = false;
        EnableTiledWindowMargins = false;
        HideDesktop = true;
        StageManagerHideWidgets = false;
        StandardHideWidgets = false;
      };

      menuExtraClock = {
        ShowAMPM = true;
        ShowDate = 0;
        ShowDayOfWeek = true;
      };

      # nix-darwin writes both built-in and Bluetooth trackpad domains.
      trackpad = {
        ActuateDetents = true;
        Clicking = false;
        DragLock = false;
        Dragging = false;
        FirstClickThreshold = 1;
        ForceSuppressed = false;
        SecondClickThreshold = 1;
        TrackpadCornerSecondaryClick = 0;
        TrackpadFourFingerHorizSwipeGesture = 2;
        TrackpadFourFingerPinchGesture = 2;
        TrackpadFourFingerVertSwipeGesture = 2;
        TrackpadMomentumScroll = true;
        TrackpadPinch = true;
        TrackpadRightClick = true;
        TrackpadRotate = true;
        TrackpadThreeFingerDrag = false;
        TrackpadThreeFingerHorizSwipeGesture = 2;
        TrackpadThreeFingerTapGesture = 0;
        TrackpadThreeFingerVertSwipeGesture = 2;
        TrackpadTwoFingerDoubleTapGesture = true;
        TrackpadTwoFingerFromRightEdgeSwipeGesture = 3;
      };

      magicmouse.MouseButtonMode = "OneButton";
      SoftwareUpdate.AutomaticallyInstallMacOSUpdates = true;
      iCal.CalendarSidebarShown = true;
      ActivityMonitor = {
        OpenMainWindow = true;
        ShowCategory = 102; # My Processes.
      };
    };
  };

  homebrew = {
    enable = true;
    greedyCasks = true;
    onActivation = {
      autoUpdate = true;
      upgrade = true;
      cleanup = "zap";
    };
    taps = [
      {
        name = "macos-fuse-t/homebrew-cask";
        trusted = true;
      }
    ];
    brews = [
      "autoconf"
      "automake"
      "choose-gui"
      "chromaprint"
      "cocoapods"
      "libtool"
      "m1ddc"
      "mpv"
      "opus"
      "pinentry-mac"
      "pkg-config"
      "scrcpy"
    ];
    casks = [
      "adobe-digital-editions"
      "android-platform-tools"
      "android-studio"
      "calibre"
      "chatgpt"
      "discord"
      "firefox"
      "flameshot"
      "flutter"
      "fuse-t"
      "fuse-t-sshfs"
      "helium-browser"
      "keepassxc"
      "monitorcontrol"
      "obs"
      "scroll-reverser"
      "slack"
      "steam"
      "syncthing-app"
      "tailscale-app"
    ];
  };
}
