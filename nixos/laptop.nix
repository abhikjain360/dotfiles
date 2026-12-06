# Headless NixOS test box: Ryzen 7 4800U + RTX 3050 Ti laptop, run lid-closed and
# SSH-only as a disposable dry run for the desktop. No desktop environment. The
# RTX 3050 Ti has the NVIDIA driver loaded (PRIME offload over the AMD Renoir
# iGPU); Sunshine streams a headless sway session running Steam Big Picture to
# the Mac (Moonlight). CLI tooling comes from ./common.nix via the flake.
{
  config,
  pkgs,
  lib,
  ...
}:

let
  # Single-zone ASUS Aura backlight, exposed as the asus::kbd_backlight LED
  # (brightness 0–3). Writing 0 powers the LEDs off entirely — no glow, no color.
  kbdBacklightOff = pkgs.writeShellScript "kbd-backlight-off" ''
    echo 0 > /sys/class/leds/asus::kbd_backlight/brightness
  '';
in
{
  imports = [ ./laptop-hardware.nix ];

  # Boot: UEFI + systemd-boot.
  boot.loader.systemd-boot.enable = true;
  boot.loader.systemd-boot.configurationLimit = 5;
  boot.loader.efi.canTouchEfiVariables = true;

  networking.hostName = "laptop";
  networking.networkmanager.enable = true;

  # Firmware for the WiFi card (and GPUs). Without this the wireless NIC may not
  # come up — which would strand a headless box with no way back in.
  hardware.enableRedistributableFirmware = true;

  # --- GPU: AMD Renoir iGPU + NVIDIA RTX 3050 Mobile (hybrid) ---------------
  # Mesa/Vulkan/VA-API userspace for both GPUs (NVENC/CUDA use this too).
  hardware.graphics.enable = true;

  # Canonical NVIDIA switch. On a headless box this just loads the kmod +
  # userspace; it does NOT start an X server (no DM/DE is enabled).
  services.xserver.videoDrivers = [ "nvidia" ];

  hardware.nvidia = {
    modesetting.enable = true;
    # GA107 is Ampere → use the open kernel modules (recommended for Turing+).
    open = true;
    # Headless: no nvidia-settings GUI tool.
    nvidiaSettings = false;
    # Keep the GPU initialized without an X server (headless compute/stream).
    nvidiaPersistenced = true;
    powerManagement.enable = true;

    # Hybrid laptop: PRIME offload. iGPU is the nominal primary (low power);
    # the dGPU spins up on demand (nvidia-smi, or apps launched via the
    # `nvidia-offload` wrapper / __NV_PRIME_RENDER_OFFLOAD). Bus IDs are
    # per-machine, read off this box with `lspci -D` (decimal B:D:F).
    prime = {
      offload.enable = true;
      offload.enableOffloadCmd = true; # provides the `nvidia-offload` wrapper
      nvidiaBusId = "PCI:1:0:0"; # 0000:01:00.0 GA107M
      amdgpuBusId = "PCI:5:0:0"; # 0000:05:00.0 Renoir
    };
  };

  # Always-on headless box: closing the lid must not suspend it.
  services.logind.settings.Login = {
    HandleLidSwitch = "ignore";
    HandleLidSwitchExternalPower = "ignore";
  };

  # Cap battery charge at 80% (ASUS supports only the stop threshold) and use
  # ASUS Balanced thermal profile on AC (TLP's default `performance` pins ASUS
  # TUF fans to a ~3100–3200 RPM floor even at ~30°C idle).
  services.tlp = {
    enable = true;
    settings = {
      STOP_CHARGE_THRESH_BAT1 = 80;
      PLATFORM_PROFILE_ON_AC = "balanced";
    };
  };

  # --- Keyboard backlight: keep it off (no Aura RGB glow) -------------------
  # Pin the LED to 0 at boot. Ordered AFTER systemd-backlight@…, which restores
  # the saved brightness, so our 0 wins the race instead of being overwritten.
  # Also re-apply on resume in case the EC relights the keyboard after a sleep.
  systemd.services.kbd-backlight-off = {
    description = "Force ASUS keyboard backlight off";
    after = [ "systemd-backlight@leds:asus::kbd_backlight.service" ];
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${kbdBacklightOff}";
    };
  };
  powerManagement.resumeCommands = "${kbdBacklightOff}";

  time.timeZone = "Europe/Berlin"; # matches the Mac
  i18n.defaultLocale = "en_US.UTF-8";

  # Compressed RAM swap instead of a swap partition.
  zramSwap.enable = true;

  # noatime on root (merges with the generated fileSystems."/").
  fileSystems."/".options = [ "noatime" ];

  # SSH-only access, keys not passwords, post-quantum hybrid only.
  services.openssh = {
    enable = true;
    hostKeys = [
      {
        path = "/etc/ssh/ssh_host_mldsa44_ed25519_key";
        type = "mldsa44-ed25519";
      }
    ];
    settings = {
      PasswordAuthentication = false;
      KbdInteractiveAuthentication = false; # truly key-only (block the PAM password path)
      KexAlgorithms = [
        "mlkem768x25519-sha256"
        "sntrup761x25519-sha512"
        "sntrup761x25519-sha512@openssh.com"
      ];
      PubkeyAcceptedAlgorithms = "ssh-mldsa44-ed25519,ssh-mldsa44-ed25519-cert";
      StreamLocalBindUnlink = true;
    };
  };

  programs.zsh.enable = true;

  # --- Game streaming: Sunshine host, Moonlight client on the Mac ----------
  # The game runs HERE (RTX 3050 renders + NVENC-encodes); the Mac is a thin
  # client. Steam installs games onto this box's NVMe and executes them.
  #
  # Capture surface = a HEADLESS sway session (below). Sunshine needs a wlroots
  # compositor that exposes xdg_output + wlr-screencopy; gamescope can't be
  # captured (no xdg_output, and its headless backend has no KMS scanout), so
  # sway's userspace headless output is the surface. gamescope stays available
  # as an optional per-game nested layer.
  programs.steam = {
    enable = true; # pulls 32-bit graphics + the full client; games live here
    remotePlay.openFirewall = false; # streaming via Sunshine, not Steam Remote Play
  };
  programs.gamescope.enable = true; # optional per-game nesting (not the capture surface)

  programs.nix-ld.enable = true;

  # PipeWire carries the streamed game audio (Sunshine creates a virtual sink
  # and captures its monitor — no speakers needed on this headless box).
  security.rtkit.enable = true;
  services.pipewire = {
    enable = true;
    alsa.enable = true;
    pulse.enable = true;
  };

  # Seat provider so sway's libinput backend can open input devices headlessly
  # (no logind graphical session, no VT).
  services.seatd.enable = true;

  services.sunshine = {
    enable = true;
    openFirewall = true; # 47984-48010 TCP/UDP + the 47990 web UI
    # capSysAdmin is ONLY for KMS capture on non-wlroots compositors. We capture
    # sway via wlr-screencopy (no KMS), and the controller's uinput works via the
    # group, not cap_sys_admin. Crucially, setcap makes ld.so ignore library
    # paths → NVENC can't find libcuda.so.1. So keep it OFF.
    capSysAdmin = false;
    autoStart = false; # started from inside the sway session so it inherits WAYLAND_DISPLAY
  };
  systemd.user.services.sunshine.environment = {
    LD_LIBRARY_PATH = "/run/opengl-driver/lib"; # so any GPU encoder can dlopen its libs
    LIBVA_DRIVER_NAME = "radeonsi"; # AMD VCN encoder, not nvidia's decode-only VAAPI
  };
  # Hardware-encode on the Renoir VCN (same iGPU as the capture) instead of the
  # CPU. vainfo confirms H.264/HEVC VAEntrypointEncSlice on renderD129; Sunshine
  # was defaulting to the wrong adapter, so pin it explicitly.
  services.sunshine.settings.adapter_name = "/dev/dri/renderD129";

  # Resolution follows whatever you pick in Moonlight: on stream start Sunshine
  # runs this to resize the headless output to the client's request, reverting to
  # 1080p on disconnect. (Not auto-detection — it applies YOUR Moonlight choice.)
  # swaymsg needs SWAYSOCK, which the sway session imports into the Sunshine env.
  services.sunshine.settings.global_prep_cmd =
    let
      swaymsg = lib.getExe' pkgs.sway "swaymsg";
      # Find the LIVE sway IPC socket (a snapshotted SWAYSOCK goes stale if sway
      # restarts) and apply the mode to the headless output.
      setMode =
        mode:
        pkgs.writeShellScript "sunshine-setmode" ''
          for s in "$XDG_RUNTIME_DIR"/sway-ipc.*.sock; do
            ${swaymsg} -s "$s" -t get_version >/dev/null 2>&1 || continue
            exec ${swaymsg} -s "$s" output HEADLESS-1 mode "${mode}"
          done
        '';
      resize = setMode "\${SUNSHINE_CLIENT_WIDTH}x\${SUNSHINE_CLIENT_HEIGHT}@\${SUNSHINE_CLIENT_FPS}Hz";
      reset = setMode "1920x1080@60Hz";
    in
    ''[{"do":"${resize}","undo":"${reset}","elevated":"false"}]'';

  # On-demand Moonlight apps: launch Steam Big Picture on the RTX 3050 via
  # PRIME offload only when selected in Moonlight, and shut Steam down cleanly
  # on Quit App so the laptop returns to silent idle.
  services.sunshine.applications =
    let
      steam = lib.getExe config.programs.steam.package;
      startSteam = pkgs.writeShellScript "sunshine-steam-start" ''
        export __NV_PRIME_RENDER_OFFLOAD=1
        export __NV_PRIME_RENDER_OFFLOAD_PROVIDER=NVIDIA-G0
        export __GLX_VENDOR_LIBRARY_NAME=nvidia
        export __VK_LAYER_NV_optimus=NVIDIA_only
        exec ${pkgs.util-linux}/bin/setsid ${steam} -gamepadui
      '';
      stopSteam = pkgs.writeShellScript "sunshine-steam-stop" ''
        ${steam} -shutdown >/dev/null 2>&1 || true
      '';
    in
    {
      env.PATH = "$(PATH):$(HOME)/.local/bin";
      apps = [
        {
          name = "Steam Big Picture";
          image-path = "steam.png";
          detached = [ "${startSteam}" ];
          prep-cmd = [
            {
              do = "";
              undo = "${stopSteam}";
            }
          ];
          exclude-global-prep-cmd = "false";
        }
        {
          name = "Desktop";
          image-path = "desktop.png";
          exclude-global-prep-cmd = "false";
        }
      ];
    };

  # Headless capture session: sway with the userspace headless backend creates a
  # virtual 1080p output with no seat/monitor on the AMD iGPU (renderD129). Once
  # up it imports its WAYLAND_DISPLAY into the user manager and starts Sunshine.
  # Steam is intentionally NOT auto-started so the RTX 3050 stays idle until you
  # actually launch a game/stream.
  systemd.user.services.sway-stream = {
    description = "Headless sway session — Sunshine capture surface";
    wantedBy = [ "default.target" ]; # user lingers, so this comes up at boot
    path = [
      pkgs.bash
      pkgs.systemd
    ]; # sway's `exec` runs via sh -c → needs a shell + systemctl in PATH
    environment = {
      # gles2, NOT vulkan: on NVIDIA 595.x the wlroots vulkan renderer hands
      # wlr-screencopy compressed-modifier buffers that fail to capture
      # ("Couldn't scale frame: Invalid argument"). gles2 fixes capture.
      # libinput backend so sway reads Sunshine's uinput devices (without it,
      # headless has NO input → controller/kbd/mouse do nothing). libinput needs
      # a seat: seatd (below) provides one without a VT.
      WLR_BACKENDS = "libinput,headless";
      WLR_LIBINPUT_NO_DEVICES = "1"; # start the backend with no devices; hotplug uinput later
      LIBSEAT_BACKEND = "seatd"; # use seatd, not the VT-requiring builtin backend
      WLR_RENDERER = "gles2";
      WLR_DRM_NO_MODIFIERS = "1"; # linear buffers (belt-and-suspenders for clean capture)
      # Composite + capture on the AMD iGPU (renderD129). NVIDIA's wlr-screencopy
      # buffers corrupt under Sunshine (garble + NVENC scale-fail); radeonsi is
      # well-behaved and the Renoir VCN encodes via VAAPI on the SAME GPU as the
      # capture (no cross-GPU). The RTX 3050 still renders games via PRIME offload.
      WLR_RENDER_DRM_DEVICE = "/dev/dri/renderD129"; # AMD Renoir iGPU
      WLR_NO_HARDWARE_CURSORS = "1";
      XDG_CURRENT_DESKTOP = "sway";
      XDG_SESSION_TYPE = "wayland";
    };
    serviceConfig = {
      Type = "simple";
      # --unsupported-gpu: wlroots refuses the NVIDIA proprietary driver without it.
      ExecStart = "${lib.getExe pkgs.sway} --unsupported-gpu -c ${pkgs.writeText "sway-stream.conf" ''
        output HEADLESS-1 mode 1920x1080@60Hz
        exec systemctl --user import-environment WAYLAND_DISPLAY SWAYSOCK XDG_CURRENT_DESKTOP && systemctl --user start sunshine.service
      ''}";
      Restart = "on-failure";
      RestartSec = "3s";
    };
  };

  # Run the user systemd manager at boot even with nobody logged in, so the
  # sway-stream + Sunshine services come up headless.
  users.users.abhik.linger = true;

  # UEFI boot-entry management (handy for cleaning stale entries / boot order).
  environment.systemPackages = [ pkgs.efibootmgr ];

  users.users.abhik = {
    isNormalUser = true;
    description = "Abhik Jain";
    extraGroups = [
      "wheel"
      "networkmanager"
      # Streaming: Sunshine runs as this user's service. uinput = create the
      # virtual gamepad/kbd/mouse Moonlight forwards into; video/render = GPU
      # render-node access for the headless sway session (no seat means no
      # automatic device ACLs).
      "uinput"
      "video"
      "render"
      "seat" # access /run/seatd.sock (owned root:seat) so sway's libinput backend can open input devices
      # Read /dev/input/event* directly: games/Steam read gamepads from evdev (no
      # Wayland gamepad protocol), so without this the virtual Xbox pad is unreadable
      # even though kbd/mouse work (those come through sway over Wayland).
      "input"
    ];
    shell = pkgs.zsh;
    openssh.authorizedKeys.keys = [
      "ssh-mldsa44-ed25519 AAAAE3NzaC1tbGRzYTQ0LWVkMjU1MTkAAAVA1vgdNCdCKxSWw9V9rdGPyiNjEYaC05GltRMuCuKNE1nQ4ogDqvisozqEdYr9lsvvplxX4L25s40xmQpbMw5aTqGkcpfnVCHr8jAOHUUD0XONKWQi57ZU6g9apP0pK5eb+Unkrobi2zii3dQuII66KmN1ttcaHUXt9n7h+wfyTSdapeLi9Okg3Czsc4R4BdOVk3Tblwfd2erOSYcJw1lUw24emJpnJDQRG1PFGMMvGvAblwoyoSFIanIT3C3qJrpp4TQKk68O6yQA4umuxuFHX6AwSLMeT3O/gbOKy0Uq/qxumZdTYUZtfUhfl4Vdu1GC7G8WOnAueC6KHhtK69FAVicS6eqAB40y09FcmBK4KgSCztycdMCPRgUB3qGho2DT369kyFO8qWjxCE76HBpFMGVSj7Ro0iXte6DhhUggtEF06YD++zobiLff4kF7Tq/pPKFywxrEKL1gKM79N/PCYdhHMU6DeJffHH2LgaFDWIcmJjrrLXeohkSt2tYidkw7pgpwRwMQDuRoEOfgE5D9FGgiexPaYb5GjankIUqYPkKIxwNjmMEWTrTgYxn9TAY23IhkI1dgT1JKbpBDiIyJDw/ksxTvx+FrEz5dRdRuGA2tcZlB39uSsZ6tjwZ/zqHNvUSBgtKDZo4mGcFkrqnPwxPR3jmOGfRXwt1I8OWpCGocVNWHMl1E0YPPGObwzQO7W4DhjbeHLhPQ88s6G76NTnRizERMn/HkSYyyBhTuVGo/g4RzHJfYXzMI61nB59OCueR/gwolVCE7vcLKoJEBqlwaE7lPirzzPHQm5KybMVQktZ2LWfWggG00BJprotE1SLOpgEb2MWLFEwwsdqkPDUP9HEbzSShLnhJPGocfZlOzgB1DW5W4IPJudkMqftx0Mb0BSy95kC9sXkY8SyZTGlovKipZYrhOBq7SDToMlBm2JBfdSiLiHy9mccPDNN5lZXONNyPxuV5WoSMbLeUOQJ2on0qfuI6CjwZfCP1rcqD8xsoOjzHNrOYFLdZhb6OueG1BN5iAILBPxNxzZ58Uwfv4FwmKbDQkJOpGvbA2BwZ9faJgrQdeRwyf7elOCJdE0r5sVaMVLhtBV5uzWxo/keJX4ZIsSLq2QohEdk7WO47HKRBRDawmhxvrFNVd/6KaDZaiVlXOiEd9zE8c+wAF+apLu+3ZuZmTehyNamaYkpMkSzpfXzbOFmChOvKfkziiuIbA4reOcAoeEh9wfHtkAQ/qeN2/I6Ry0Rrcv1ACsw0LP2M2JBmF6/+wpr0h6v60GRn2Poma3O1p+CLs4IAUvglT8r2QrYiNQPm8biHWwcorU9YiBzuOyixLnmE9OYAgueQx9URN7BxiWZU1jx+jJxBmmkf9iEbdUMv4hKqwgnLH7++LcCk8REtcnfcIjsquom319ubYxi4K09cPnmrE9WgvKoWOwW5MU4W6S0UhNN3dkG5yPM4AMtBvvKz92eKuWltNlEceX0WMfFbJJOXlDojJbOiOrkrp2dtune5KNiwRB/sBD5WuHqygwFQDXEz3YGS/A1caiUlPRn6yTS+JZRvNDGHlXS+sUi7Mv9y+J148jZTcZFbOpEEK4XIb/76G1Dw0lIo3oOOOOQBv1Iaux6ymL10d2V1uVyRXkrisBWBdazxnJHfxt0JURe0JTY19Qzc3CzejF1nDxaPRg7IWNxYxd91wIemvNTTNA2Q1TmNvdwEQehDiwSggs6eZysd9MB27wrat4BjPvc0HLQHjAHh9uNIEs+DI0fgdnd6qP9sxAJGmPR6+S06y9gvdGKnu abhikjain360@gmail.com"
    ];
  };
  security.sudo.wheelNeedsPassword = false;

  nixpkgs.config.allowUnfree = true;

  nix.settings.experimental-features = [
    "nix-command"
    "flakes"
  ];
  nix.gc = {
    automatic = true;
    dates = "weekly";
    options = "--delete-older-than 14d";
  };
  nix.optimise.automatic = true;

  system.stateVersion = "26.05";
}
