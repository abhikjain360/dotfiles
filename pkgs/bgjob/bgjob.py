#!/usr/bin/env python3
"""bgjob — OS-supervised background job runner for dev servers & long tasks.

Replaces fragile `nohup ... &` background commands with proper process-tree
supervision:
  - Linux (systemd --user): transient service with ExitType=cgroup &
    KillMode=control-group (+ optional MemoryMax/MemorySwapMax caps).
  - macOS (launchd): per-user LaunchAgent with AbandonProcessGroup=false so
    bootout kills the entire descendant tree.
  - Fallback (containers / headless without bus): detached session (setsid)
    with full process-group termination (killpg) and exit-code tracking.
"""

import argparse
import codecs
import errno
import json
import os
import plistlib
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,47}$")
LABEL_PREFIX = "com.abhik.bgjob."
UNIT_PREFIX = "bgjob-"

# Env vars from a parent systemd/launchd context that should not leak into a
# freshly supervised child job.
STRIP_ENV_VARS = frozenset({"INVOCATION_ID", "JOURNAL_STREAM", "NOTIFY_SOCKET"})


def state_dir() -> Path:
    override = os.environ.get("BGJOB_STATE_DIR")
    if override:
        base = Path(override).expanduser()
    else:
        xdg = os.environ.get("XDG_STATE_HOME")
        if xdg:
            base = Path(xdg).expanduser() / "bgjob"
        else:
            base = Path.home() / ".local" / "state" / "bgjob"
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    return base


def validate_name(name: str) -> str:
    if not NAME_RE.match(name):
        raise SystemExit(
            f"bgjob: invalid job name {name!r} "
            "(use 1-48 chars: letters, digits, '.', '_', '-')"
        )
    return name


def write_private_file(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def truncate_private_log(path: Path) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def job_paths(name: str) -> Dict[str, Path]:
    d = state_dir()
    return {
        "meta": d / f"{name}.json",
        "log": d / f"{name}.log",
        "env": d / f"{name}.env",
        "plist": d / f"{name}.plist",
        "exit": d / f"{name}.exit",
    }


def load_meta(name: str) -> Optional[Dict[str, Any]]:
    p = job_paths(name)["meta"]
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_meta(name: str, meta: Dict[str, Any]) -> None:
    p = job_paths(name)["meta"]
    write_private_file(p, (json.dumps(meta, indent=2) + "\n").encode("utf-8"))


def list_meta_names() -> List[str]:
    d = state_dir()
    names = []
    for p in sorted(d.glob("*.json")):
        if p.name.startswith("."):
            continue
        names.append(p.stem)
    return names


def find_systemd_bins() -> Tuple[Optional[str], Optional[str]]:
    # Prefer host systemd binaries on non-NixOS distros (Arch/Debian) to avoid
    # D-Bus version skew against the running host systemd --user manager.
    sd_run = (
        "/usr/bin/systemd-run"
        if os.access("/usr/bin/systemd-run", os.X_OK)
        else shutil.which("systemd-run")
    )
    sd_ctl = (
        "/usr/bin/systemctl"
        if os.access("/usr/bin/systemctl", os.X_OK)
        else shutil.which("systemctl")
    )
    return sd_run, sd_ctl


def systemd_env() -> Dict[str, str]:
    env = dict(os.environ)
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if os.path.isdir(runtime):
        env["XDG_RUNTIME_DIR"] = runtime
    return env


def has_systemd_user() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    sd_run, sd_ctl = find_systemd_bins()
    if not sd_run or not sd_ctl:
        return False
    env = systemd_env()
    runtime = env.get("XDG_RUNTIME_DIR", "")
    if not (
        os.path.exists(os.path.join(runtime, "bus"))
        or env.get("DBUS_SESSION_BUS_ADDRESS")
    ):
        return False
    try:
        r = subprocess.run(
            [sd_ctl, "--user", "is-system-running"],
            env=env,
            capture_output=True,
            text=True,
            timeout=3,
        )
        out = (r.stdout or "").strip()
        return out in ("running", "degraded", "starting")
    except (OSError, subprocess.SubprocessError):
        return False


def has_launchd_gui() -> bool:
    if sys.platform != "darwin":
        return False
    if not shutil.which("launchctl"):
        return False
    try:
        r = subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def detect_backend(requested: str = "auto") -> str:
    if requested != "auto":
        if requested == "launchd" and (
            sys.platform != "darwin" or not shutil.which("launchctl")
        ):
            raise SystemExit(
                "bgjob: launchd backend is unavailable on this host "
                "(requires macOS launchctl)"
            )
        if requested == "systemd" and not all(find_systemd_bins()):
            raise SystemExit(
                "bgjob: systemd backend is unavailable on this host "
                "(systemd-run/systemctl not found)"
            )
        return requested
    if has_systemd_user():
        return "systemd"
    if has_launchd_gui():
        return "launchd"
    return "pgid"


def parse_env_file(path: Path) -> Dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"bgjob: failed to read --env-file {path}: {exc}")
    parsed: Dict[str, str] = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            raise SystemExit(
                f"bgjob: invalid line {lineno} in {path} (expected KEY=VALUE)"
            )
        k, v = line.split("=", 1)
        k = k.strip()
        if not k or "\x00" in k or "\x00" in v:
            raise SystemExit(f"bgjob: invalid env key at {path}:{lineno}")
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            inner = v[1:-1]
            if v[0] == '"':
                inner = re.sub(r'\\([\\"])', r"\1", inner)
            v = inner
        parsed[k] = v
    return parsed


def build_job_env(
    extra_env: List[str],
    env_files: Optional[List[str]] = None,
    preset_overrides: Optional[Dict[str, str]] = None,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    env: Dict[str, str] = {}
    for k, v in os.environ.items():
        if k in STRIP_ENV_VARS:
            continue
        if "\x00" in k or "\x00" in v or "=" in k or not k:
            continue
        env[k] = v

    overrides: Dict[str, str] = {}
    if preset_overrides:
        for k, v in preset_overrides.items():
            if not k or "\x00" in k or "\x00" in v or "=" in k:
                continue
            env[k] = v
            overrides[k] = v

    for ef in env_files or []:
        p = Path(ef).expanduser()
        for k, v in parse_env_file(p).items():
            env[k] = v
            overrides[k] = v

    for item in extra_env:
        if "=" in item:
            k, v = item.split("=", 1)
        else:
            k = item
            if k not in os.environ:
                raise SystemExit(
                    f"bgjob: --env {k!r} has no '=' and is not set in current environment"
                )
            v = os.environ[k]
        if not k or "\x00" in k or "\x00" in v:
            raise SystemExit(f"bgjob: invalid --env key/value {item!r}")
        env[k] = v
        overrides[k] = v

    return env, overrides


def load_saved_env_overrides(name: str, meta: Dict[str, Any]) -> Dict[str, str]:
    keys = [str(k) for k in (meta.get("extra_env_keys") or []) if k]
    if not keys:
        # Backward compatibility for pre-existing meta.json created before this fix.
        legacy = meta.get("extra_env") or []
        out: Dict[str, str] = {}
        for item in legacy:
            if isinstance(item, str) and "=" in item:
                k, v = item.split("=", 1)
                out[k] = v
        return out

    key_set = set(keys)
    paths = job_paths(name)
    source: Dict[str, str] = {}
    backend = meta.get("backend", "pgid")
    if backend == "launchd" and paths["plist"].exists():
        try:
            with paths["plist"].open("rb") as f:
                pl = plistlib.load(f)
            raw_env = pl.get("EnvironmentVariables") or {}
            if isinstance(raw_env, dict):
                source = {str(k): str(v) for k, v in raw_env.items()}
        except (OSError, ValueError):
            source = {}
    elif paths["env"].exists():
        if backend == "pgid":
            try:
                raw_obj = json.loads(paths["env"].read_text(encoding="utf-8"))
                if isinstance(raw_obj, dict):
                    source = {str(k): str(v) for k, v in raw_obj.items()}
            except (OSError, ValueError):
                try:
                    source = parse_env_file(paths["env"])
                except SystemExit:
                    source = {}
        else:
            try:
                source = parse_env_file(paths["env"])
            except SystemExit:
                source = {}

    return {k: source[k] for k in key_set if k in source}


SYSTEMD_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def validate_systemd_overrides(overrides: Dict[str, str]) -> None:
    for k, v in overrides.items():
        if not SYSTEMD_ENV_KEY_RE.match(k):
            raise SystemExit(
                f"bgjob: systemd backend cannot represent env var name {k!r} "
                "in EnvironmentFile (must match [A-Za-z_][A-Za-z0-9_]*)"
            )
        if "\n" in v or "\r" in v:
            raise SystemExit(
                f"bgjob: systemd backend cannot represent multiline value "
                f"for env var {k!r} in EnvironmentFile"
            )


def format_systemd_env_file(env: Dict[str, str]) -> bytes:
    lines: List[str] = []
    for k in sorted(env):
        if not SYSTEMD_ENV_KEY_RE.match(k):
            continue
        v = env[k]
        # Skip ambient multi-line values (e.g. exported bash functions) that
        # systemd EnvironmentFile parsers cannot represent; explicit user
        # overrides are validated strictly in validate_systemd_overrides().
        if "\n" in v or "\r" in v:
            continue
        escaped = v.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'{k}="{escaped}"')
    return ("\n".join(lines) + "\n").encode("utf-8")


def systemd_supports_no_expand(sd_run: str) -> bool:
    try:
        r = subprocess.run(
            [sd_run, "--help"], capture_output=True, text=True, timeout=3
        )
        return "--expand-environment" in (r.stdout + r.stderr)
    except (OSError, subprocess.SubprocessError):
        return False


def systemd_unit(name: str) -> str:
    return f"{UNIT_PREFIX}{name}.service"


def launchd_label(name: str) -> str:
    return f"{LABEL_PREFIX}{name}"


def launchd_domain() -> str:
    return f"gui/{os.getuid()}"


def systemd_start(
    name: str,
    cmd: List[str],
    cwd: str,
    env: Dict[str, str],
    mem: Optional[str],
    swap: Optional[str],
) -> Dict[str, Any]:
    sd_run, sd_ctl = find_systemd_bins()
    if not sd_run or not sd_ctl:
        raise SystemExit("bgjob: systemd-run/systemctl not found")
    paths = job_paths(name)
    unit = systemd_unit(name)
    senv = systemd_env()

    # Clear any old failed/stopped unit of the same name.
    subprocess.run(
        [sd_ctl, "--user", "reset-failed", unit],
        env=senv,
        capture_output=True,
    )

    write_private_file(paths["env"], format_systemd_env_file(env))
    truncate_private_log(paths["log"])

    run_cmd = [
        sd_run,
        "--user",
        f"--unit={unit}",
        f"--description=bgjob: {name}",
        f"--working-directory={cwd}",
        "--property=ExitType=cgroup",
        "--property=KillMode=control-group",
        f"--property=EnvironmentFile={paths['env']}",
        f"--property=StandardOutput=append:{paths['log']}",
        f"--property=StandardError=append:{paths['log']}",
    ]
    if mem:
        run_cmd.append(f"--property=MemoryMax={mem}")
    if swap:
        run_cmd.append(f"--property=MemorySwapMax={swap}")
    if systemd_supports_no_expand(sd_run):
        run_cmd.append("--expand-environment=no")
        exec_args = list(cmd)
    else:
        exec_args = [a.replace("$", "$$") for a in cmd]

    # Resolve bare command name using the caller's PATH because systemd
    # resolves ExecStart against the manager's PATH, not EnvironmentFile.
    resolved = shutil.which(exec_args[0], path=env.get("PATH"))
    if resolved:
        exec_args[0] = resolved

    run_cmd.append("--")
    run_cmd.extend(exec_args)

    r = subprocess.run(run_cmd, env=senv, capture_output=True, text=True)
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip()
        raise SystemExit(f"bgjob: systemd-run failed ({r.returncode}): {err}")

    return {"unit": unit}


def systemd_status(name: str, meta: Dict[str, Any]) -> Dict[str, Any]:
    _, sd_ctl = find_systemd_bins()
    unit = meta.get("unit") or systemd_unit(name)
    if not sd_ctl:
        return {"state": "unknown", "running": False, "pid": None, "exit_code": None}
    r = subprocess.run(
        [
            sd_ctl,
            "--user",
            "show",
            unit,
            "--property=LoadState,ActiveState,SubState,MainPID,ExecMainPID,"
            "ExecMainStatus,ExecMainCode,MemoryCurrent",
        ],
        env=systemd_env(),
        capture_output=True,
        text=True,
    )
    props: Dict[str, str] = {}
    for line in r.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k] = v

    load = props.get("LoadState", "")
    active = props.get("ActiveState", "")
    sub = props.get("SubState", "")
    main_pid = int(props.get("MainPID", "0") or "0")
    exec_pid = int(props.get("ExecMainPID", "0") or "0")
    pid = main_pid or exec_pid or None
    status_str = props.get("ExecMainStatus", "")
    exit_code = int(status_str) if status_str.isdigit() else None
    exec_code = props.get("ExecMainCode", "").strip().lower()
    if (
        exit_code is not None
        and exec_code in ("2", "3", "killed", "dumped")
        and 0 < exit_code < 128
    ):
        exit_code = 128 + exit_code

    if load == "not-found":
        return {"state": "stopped", "running": False, "pid": None, "exit_code": None}
    if active in ("active", "activating", "reloading"):
        return {"state": "running", "running": True, "pid": pid, "exit_code": None}
    if active == "failed":
        return {
            "state": f"failed({exit_code})" if exit_code is not None else "failed",
            "running": False,
            "pid": None,
            "exit_code": exit_code,
        }
    if active == "inactive":
        if sub == "dead" and exit_code is not None:
            tag = "exited" if exit_code == 0 else "failed"
            return {
                "state": f"{tag}({exit_code})",
                "running": False,
                "pid": None,
                "exit_code": exit_code,
            }
        return {"state": "stopped", "running": False, "pid": None, "exit_code": exit_code}
    return {"state": active or "unknown", "running": False, "pid": pid, "exit_code": exit_code}


def systemd_stop(name: str, meta: Dict[str, Any]) -> None:
    _, sd_ctl = find_systemd_bins()
    if not sd_ctl:
        return
    unit = meta.get("unit") or systemd_unit(name)
    senv = systemd_env()
    subprocess.run([sd_ctl, "--user", "stop", unit], env=senv, capture_output=True)
    subprocess.run([sd_ctl, "--user", "reset-failed", unit], env=senv, capture_output=True)


def _launchd_loaded(dom: str, label: str) -> bool:
    if not shutil.which("launchctl"):
        return False
    r = subprocess.run(
        ["launchctl", "print", f"{dom}/{label}"],
        capture_output=True,
        text=True,
    )
    return r.returncode == 0


def launchd_start(
    name: str,
    cmd: List[str],
    cwd: str,
    env: Dict[str, str],
) -> Dict[str, Any]:
    if not shutil.which("launchctl"):
        raise SystemExit("bgjob: launchctl not found (launchd backend requires macOS)")
    paths = job_paths(name)
    label = launchd_label(name)
    dom = launchd_domain()

    # Cleanly stop and wait for any stale service with the same label first so
    # bootstrap never races against an in-progress bootout teardown.
    if _launchd_loaded(dom, label):
        launchd_stop(name, {"label": label})

    truncate_private_log(paths["log"])

    exec_args = list(cmd)
    resolved = shutil.which(exec_args[0], path=env.get("PATH"))
    if resolved:
        exec_args[0] = resolved

    plist_obj: Dict[str, Any] = {
        "Label": label,
        "ProgramArguments": exec_args,
        "WorkingDirectory": cwd,
        "EnvironmentVariables": env,
        "RunAtLoad": True,
        "KeepAlive": False,
        "AbandonProcessGroup": False,
        "StandardOutPath": str(paths["log"]),
        "StandardErrorPath": str(paths["log"]),
    }
    write_private_file(paths["plist"], plistlib.dumps(plist_obj))

    r = subprocess.run(
        ["launchctl", "bootstrap", dom, str(paths["plist"])],
        capture_output=True,
        text=True,
    )
    if r.returncode == 5:
        # Transient EIO when launchd is still finishing a prior teardown.
        time.sleep(0.25)
        r = subprocess.run(
            ["launchctl", "bootstrap", dom, str(paths["plist"])],
            capture_output=True,
            text=True,
        )
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip()
        raise SystemExit(f"bgjob: launchctl bootstrap failed ({r.returncode}): {err}")

    return {"label": label}


def launchd_status(name: str, meta: Dict[str, Any]) -> Dict[str, Any]:
    if not shutil.which("launchctl"):
        return {"state": "unknown", "running": False, "pid": None, "exit_code": None}
    label = meta.get("label") or launchd_label(name)
    dom = launchd_domain()
    r = subprocess.run(
        ["launchctl", "print", f"{dom}/{label}"],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        return {"state": "stopped", "running": False, "pid": None, "exit_code": None}

    text = r.stdout
    state_m = re.search(r"^\s*state\s*=\s*(.+)$", text, re.MULTILINE)
    pid_m = re.search(r"^\s*pid\s*=\s*(\d+)$", text, re.MULTILINE)
    exit_m = re.search(r"^\s*last exit code\s*=\s*(.+)$", text, re.MULTILINE)
    sig_m = re.search(r"^\s*last terminating signal\s*=\s*(.+)$", text, re.MULTILINE)

    raw_state = state_m.group(1).strip() if state_m else "unknown"
    pid = int(pid_m.group(1)) if pid_m else None
    exit_code: Optional[int] = None
    if exit_m:
        raw_exit = exit_m.group(1).strip()
        if re.match(r"^-?\d+$", raw_exit):
            exit_code = int(raw_exit)
        else:
            # e.g. "15: terminated" or "(never exited)"
            num_m = re.match(r"^(\d+)\s*:", raw_exit)
            if num_m:
                exit_code = int(num_m.group(1))
    if exit_code is None and sig_m:
        raw_sig = sig_m.group(1).strip()
        # e.g. "Terminated: 15", "Killed: 9", or bare "15"
        snum_m = re.search(r":\s*(\d+)\s*$", raw_sig) or re.match(r"^(\d+)$", raw_sig)
        if snum_m:
            sig_num = int(snum_m.group(1))
            exit_code = 128 + sig_num

    if raw_state in ("running", "spawning", "spawn scheduled"):
        return {"state": "running", "running": True, "pid": pid, "exit_code": None}
    if exit_code is not None:
        tag = "exited" if exit_code == 0 else "failed"
        return {
            "state": f"{tag}({exit_code})",
            "running": False,
            "pid": None,
            "exit_code": exit_code,
        }
    return {"state": raw_state, "running": False, "pid": None, "exit_code": None}


def launchd_stop(name: str, meta: Dict[str, Any]) -> None:
    if not shutil.which("launchctl"):
        return
    label = meta.get("label") or launchd_label(name)
    dom = launchd_domain()
    st = launchd_status(name, meta)
    pid = st.get("pid")

    subprocess.run(
        ["launchctl", "bootout", f"{dom}/{label}"],
        capture_output=True,
    )

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        loaded = _launchd_loaded(dom, label)
        alive = bool(pid and pid_alive(pid))
        if not loaded and not alive:
            return
        time.sleep(0.05)

    # Escalate to SIGKILL if the process ignored SIGTERM or launchd teardown stalled.
    subprocess.run(
        ["launchctl", "kill", "SIGKILL", f"{dom}/{label}"],
        capture_output=True,
    )
    if pid and pid_alive(pid):
        try:
            if os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    subprocess.run(
        ["launchctl", "bootout", f"{dom}/{label}"],
        capture_output=True,
    )
    kill_deadline = time.monotonic() + 2.0
    while time.monotonic() < kill_deadline:
        if not _launchd_loaded(dom, label) and not (pid and pid_alive(pid)):
            return
        time.sleep(0.05)


PGID_REAPER_CODE = """
import os, signal, subprocess, sys

exit_file = sys.argv[1]
cmd = sys.argv[2:]
child = None

def _forward(signum, _frame):
    if child is not None and child.poll() is None:
        try:
            child.send_signal(signum)
        except OSError:
            pass

signal.signal(signal.SIGTERM, _forward)
signal.signal(signal.SIGINT, _forward)

try:
    child = subprocess.Popen(cmd)
    rc = child.wait()
    if rc < 0:
        rc = 128 + (-rc)
except FileNotFoundError:
    sys.stderr.write(f"bgjob: command not found: {cmd[0]}\\n")
    rc = 127
except Exception as exc:
    sys.stderr.write(f"bgjob: failed to exec {cmd[0]}: {exc}\\n")
    rc = 126

fd = os.open(exit_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    f.write(str(rc) + "\\n")
sys.exit(rc)
""".strip()


_BOOT_ID_CACHE: Optional[str] = None


def current_boot_id() -> str:
    global _BOOT_ID_CACHE
    if _BOOT_ID_CACHE is not None:
        return _BOOT_ID_CACHE
    boot_path = Path("/proc/sys/kernel/random/boot_id")
    if boot_path.exists():
        try:
            _BOOT_ID_CACHE = boot_path.read_text(encoding="utf-8").strip()
            return _BOOT_ID_CACHE
        except OSError:
            pass
    if sys.platform == "darwin" and shutil.which("sysctl"):
        try:
            r = subprocess.run(
                ["sysctl", "-n", "kern.boottime"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if r.returncode == 0:
                _BOOT_ID_CACHE = r.stdout.strip()
                return _BOOT_ID_CACHE
        except (OSError, subprocess.SubprocessError):
            pass
    _BOOT_ID_CACHE = ""
    return _BOOT_ID_CACHE


def proc_identity(pid: int) -> Tuple[str, str]:
    try:
        r = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart=,args="],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if r.returncode != 0:
            return "", ""
        line = r.stdout.strip()
        if not line:
            return "", ""
        parts = line.split(None, 5)
        if len(parts) < 5:
            return "", line
        lstart = " ".join(parts[:5])
        cmd_args = parts[5] if len(parts) > 5 else ""
        return lstart, cmd_args
    except (OSError, subprocess.SubprocessError):
        return "", ""


def pgid_is_ours(meta: Dict[str, Any]) -> bool:
    recorded_boot = meta.get("boot_id")
    cur_boot = current_boot_id()
    if recorded_boot and cur_boot and recorded_boot != cur_boot:
        return False

    pid = meta.get("pid")
    pgid = meta.get("pgid") or pid
    if not pgid or not pgid_alive(pgid):
        return False

    if pid and pid_alive(pid):
        lstart, cmd_args = proc_identity(pid)
        rec_lstart = meta.get("pid_lstart")
        if rec_lstart and lstart and lstart != rec_lstart:
            return False
        marker = meta.get("reaper_marker")
        if marker and cmd_args and marker not in cmd_args:
            return False
    return True


def pgid_start(
    name: str,
    cmd: List[str],
    cwd: str,
    env: Dict[str, str],
    overrides: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    paths = job_paths(name)
    try:
        paths["exit"].unlink()
    except OSError:
        pass
    if overrides:
        write_private_file(
            paths["env"],
            (json.dumps(overrides, sort_keys=True) + "\n").encode("utf-8"),
        )
    else:
        try:
            paths["env"].unlink()
        except OSError:
            pass
    truncate_private_log(paths["log"])

    log_fd = os.open(str(paths["log"]), os.O_WRONLY | os.O_APPEND, 0o600)
    try:
        proc = subprocess.Popen(
            [sys.executable, "-c", PGID_REAPER_CODE, str(paths["exit"]), *cmd],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_fd,
            stderr=log_fd,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        os.close(log_fd)

    lstart, _ = proc_identity(proc.pid)
    return {
        "pid": proc.pid,
        "pgid": proc.pid,
        "boot_id": current_boot_id(),
        "pid_lstart": lstart,
        "reaper_marker": str(paths["exit"]),
    }


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError as exc:
        return exc.errno == errno.EPERM


def pgid_alive(pgid: int) -> bool:
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except OSError as exc:
        return exc.errno == errno.EPERM


def pgid_status(name: str, meta: Dict[str, Any]) -> Dict[str, Any]:
    paths = job_paths(name)
    pid = meta.get("pid")
    pgid = meta.get("pgid") or pid

    # Non-blocking reap in case the reaper is a direct child of this process
    # (e.g. during `start --wait-port`), so a finished reaper doesn't appear
    # alive as a zombie to kill(pid, 0).
    if pid:
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass

    # The reaper writes `<name>.exit` immediately before calling sys.exit(rc).
    if paths["exit"].exists():
        try:
            rc = int(paths["exit"].read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            rc = None
        if rc is not None:
            tag = "exited" if rc == 0 else "failed"
            return {"state": f"{tag}({rc})", "running": False, "pid": None, "exit_code": rc}
        return {"state": "stopped", "running": False, "pid": None, "exit_code": None}

    if pgid and pgid_is_ours(meta):
        return {"state": "running", "running": True, "pid": pid, "exit_code": None}
    return {"state": "stopped", "running": False, "pid": None, "exit_code": None}


def pgid_stop(name: str, meta: Dict[str, Any]) -> None:
    pgid = meta.get("pgid") or meta.get("pid")
    if not pgid or not pgid_is_ours(meta):
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if not pgid_is_ours(meta):
            return
        time.sleep(0.05)
    try:
        if pgid_is_ours(meta):
            os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def get_status(name: str, meta: Dict[str, Any]) -> Dict[str, Any]:
    backend = meta.get("backend", "pgid")
    if backend == "systemd":
        st = systemd_status(name, meta)
    elif backend == "launchd":
        st = launchd_status(name, meta)
    else:
        st = pgid_status(name, meta)
    st["backend"] = backend
    return st


def stop_job_impl(name: str, meta: Dict[str, Any]) -> None:
    backend = meta.get("backend", "pgid")
    if backend == "systemd":
        systemd_stop(name, meta)
    elif backend == "launchd":
        launchd_stop(name, meta)
    else:
        pgid_stop(name, meta)


def _read_tail_bytes(
    f: Any, end_pos: int, lines: int, max_bytes: int = 2 * 1024 * 1024
) -> bytes:
    if end_pos <= 0:
        return b""
    if lines <= 0:
        f.seek(0)
        return f.read(end_pos)
    chunk_size = 8192
    pos = end_pos
    buf = bytearray()
    newlines = 0
    read_total = 0
    # Need lines + 1 newlines when file ends with '\n' so we capture full lines.
    need = lines + 1
    while pos > 0 and newlines < need and read_total < max_bytes:
        step = min(chunk_size, pos, max_bytes - read_total)
        pos -= step
        f.seek(pos)
        chunk = f.read(step)
        if not chunk:
            break
        buf[0:0] = chunk
        newlines += chunk.count(b"\n")
        read_total += len(chunk)
    raw = bytes(buf)
    if pos > 0:
        # Drop any partial leading line cut in the middle of a chunk.
        nl = raw.find(b"\n")
        if nl != -1 and newlines >= need:
            raw = raw[nl + 1:]
    split = raw.splitlines(keepends=True)
    return b"".join(split[-lines:])


def read_tail(path: Path, lines: int = 80) -> str:
    if not path.exists():
        return ""
    try:
        with path.open("rb") as f:
            end_pos = f.seek(0, os.SEEK_END)
            raw = _read_tail_bytes(f, end_pos, lines)
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace")
    return "\n".join(text.splitlines())


def port_open(port: int) -> bool:
    for host in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((host, port), timeout=0.2):
                return True
        except OSError:
            continue
    return False


def format_age(started_at: float) -> str:
    delta = max(0, int(time.time() - started_at))
    if delta < 60:
        return f"{delta}s"
    if delta < 3600:
        return f"{delta // 60}m{delta % 60:02d}s"
    hours = delta // 3600
    mins = (delta % 3600) // 60
    return f"{hours}h{mins:02d}m"


def cmd_start(args: argparse.Namespace) -> int:
    name = validate_name(args.name)
    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        raise SystemExit("bgjob start: missing command (pass `-- <command...>`)")

    cwd = os.path.abspath(os.path.expanduser(args.cwd or os.getcwd()))
    if not os.path.isdir(cwd):
        raise SystemExit(f"bgjob: working directory does not exist: {cwd}")

    backend = detect_backend(args.backend)
    if (args.mem or args.swap) and backend != "systemd":
        print(
            f"bgjob: note: --mem/--swap ignored on backend {backend!r} "
            "(only enforced by systemd)",
            file=sys.stderr,
        )

    preset_overrides = getattr(args, "_preset_env", None)
    env_files = [
        os.path.abspath(os.path.expanduser(p))
        for p in (getattr(args, "env_file", None) or [])
    ]
    env, overrides = build_job_env(
        args.env or [], env_files=env_files, preset_overrides=preset_overrides
    )
    if backend == "systemd":
        validate_systemd_overrides(overrides)

    existing = load_meta(name)
    replaced_existing = False
    if existing:
        st = get_status(name, existing)
        if st["running"]:
            if not args.replace:
                raise SystemExit(
                    f"bgjob: {name!r} is already running (pid={st['pid']}, "
                    f"backend={st['backend']}). Pass --replace to restart it."
                )
            replaced_existing = True
            stop_job_impl(name, existing)
        else:
            stop_job_impl(name, existing)

    if args.wait_port is not None:
        if replaced_existing and port_open(args.wait_port):
            grace = time.monotonic() + 0.5
            while time.monotonic() < grace and port_open(args.wait_port):
                time.sleep(0.05)
        if port_open(args.wait_port):
            raise SystemExit(
                f"bgjob: port {args.wait_port} is already accepting connections "
                f"before starting {name!r}"
            )
    exec_cmd = list(cmd)
    if args.notify:
        # Wrap command in-process via `_notify` so systemd/launchd/pgid all
        # emit a msgbus notification with exit code, duration, and tail logs.
        notify_prio = args.notify_priority or "auto"
        exec_cmd = [
            sys.executable,
            os.path.abspath(__file__),
            "_notify",
            name,
            args.notify,
            notify_prio,
            str(job_paths(name)["log"]),
            "--",
            *cmd,
        ]

    if backend == "systemd":
        extra = systemd_start(name, exec_cmd, cwd, env, args.mem, args.swap)
    elif backend == "launchd":
        extra = launchd_start(name, exec_cmd, cwd, env)
    elif backend == "pgid":
        extra = pgid_start(name, exec_cmd, cwd, env, overrides=overrides)
    else:
        raise SystemExit(f"bgjob: unknown backend {backend!r}")

    paths = job_paths(name)
    meta: Dict[str, Any] = {
        "name": name,
        "backend": backend,
        "cmd": cmd,
        "cwd": cwd,
        "extra_env_keys": sorted(overrides.keys()),
        "env_files": env_files,
        "mem": args.mem,
        "swap": args.swap,
        "notify": args.notify,
        "notify_priority": args.notify_priority,
        "log": str(paths["log"]),
        "started_at": time.time(),
        **extra,
    }
    save_meta(name, meta)

    # Brief settle so launchd/systemd can assign PID or catch immediate exec errors.
    time.sleep(0.15)
    st = get_status(name, meta)

    if args.wait_port is not None:
        deadline = time.monotonic() + args.timeout
        while time.monotonic() < deadline:
            st = get_status(name, meta)
            if not st["running"]:
                print(
                    f"bgjob: {name!r} exited early ({st['state']}) before "
                    f"port {args.wait_port} opened.",
                    file=sys.stderr,
                )
                tail = read_tail(paths["log"], 30)
                if tail:
                    print("--- last log lines ---", file=sys.stderr)
                    print(tail, file=sys.stderr)
                return 1
            if port_open(args.wait_port):
                st = get_status(name, meta)
                if not st["running"]:
                    print(
                        f"bgjob: {name!r} exited early ({st['state']}) while "
                        f"checking port {args.wait_port}.",
                        file=sys.stderr,
                    )
                    tail = read_tail(paths["log"], 30)
                    if tail:
                        print("--- last log lines ---", file=sys.stderr)
                        print(tail, file=sys.stderr)
                    return 1
                print(
                    f"started {name} ({backend}, pid={st['pid']}, "
                    f"port={args.wait_port}, log={paths['log']})"
                )
                return 0
            time.sleep(0.15)
        print(
            f"bgjob: timed out after {args.timeout}s waiting for port "
            f"{args.wait_port} on {name!r} (state={st['state']}, "
            f"log={paths['log']})",
            file=sys.stderr,
        )
        tail = read_tail(paths["log"], 20)
        if tail:
            print("--- last log lines ---", file=sys.stderr)
            print(tail, file=sys.stderr)
        return 1

    print(
        f"started {name} ({backend}, state={st['state']}, "
        f"pid={st['pid']}, log={paths['log']})"
    )
    return 0


def cmd_ls(args: argparse.Namespace) -> int:
    names = list_meta_names()
    rows = []
    for name in names:
        meta = load_meta(name)
        if not meta:
            continue
        st = get_status(name, meta)
        rows.append(
            {
                "name": name,
                "state": st["state"],
                "running": st["running"],
                "pid": st["pid"],
                "backend": st["backend"],
                "age": format_age(meta.get("started_at", time.time())),
                "cwd": meta.get("cwd", ""),
                "cmd": meta.get("cmd", []),
                "log": meta.get("log", ""),
            }
        )
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no background jobs")
        return 0
    header = f"{'NAME':<18} {'STATE':<12} {'PID':<8} {'BACKEND':<8} {'AGE':<8} COMMAND"
    print(header)
    for r in rows:
        pid_s = str(r["pid"]) if r["pid"] is not None else "-"
        cmd_s = shlex.join(r["cmd"])
        if len(cmd_s) > 72:
            cmd_s = cmd_s[:69] + "..."
        print(
            f"{r['name']:<18} {r['state']:<12} {pid_s:<8} "
            f"{r['backend']:<8} {r['age']:<8} {cmd_s}"
        )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    name = validate_name(args.name)
    meta = load_meta(name)
    if not meta:
        raise SystemExit(f"bgjob: unknown job {name!r}")
    st = get_status(name, meta)
    out = {
        "name": name,
        "state": st["state"],
        "running": st["running"],
        "pid": st["pid"],
        "exit_code": st["exit_code"],
        "backend": st["backend"],
        "age": format_age(meta.get("started_at", time.time())),
        "cwd": meta.get("cwd", ""),
        "cmd": meta.get("cmd", []),
        "log": meta.get("log", ""),
    }
    if args.json:
        print(json.dumps(out, indent=2))
        return 0
    for k in ("name", "state", "pid", "backend", "age", "cwd", "log"):
        print(f"{k}: {out[k]}")
    print(f"cmd: {shlex.join(out['cmd'])}")
    if not out["running"] and out["exit_code"] not in (None, 0):
        tail = read_tail(Path(out["log"]), 20)
        if tail:
            print("--- last log lines ---")
            print(tail)
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    name = validate_name(args.name)
    meta = load_meta(name)
    if not meta:
        raise SystemExit(f"bgjob: unknown job {name!r}")
    log_path = Path(meta.get("log") or job_paths(name)["log"])
    if not log_path.exists():
        print(f"bgjob: no log file yet for {name!r}", file=sys.stderr)
        return 0
    if args.follow:
        f = log_path.open("rb")
        try:
            end_pos = f.seek(0, os.SEEK_END)
            initial = _read_tail_bytes(f, end_pos, args.lines)
            if initial:
                sys.stdout.write(initial.decode("utf-8", errors="replace"))
                sys.stdout.flush()
            f.seek(end_pos)
            dec = codecs.getincrementaldecoder("utf-8")("replace")
            last_status_check = 0.0
            while True:
                chunk = f.read(8192)
                if chunk:
                    sys.stdout.write(dec.decode(chunk, final=False))
                    sys.stdout.flush()
                    continue

                # Handle log truncation or file replacement (e.g. `bgjob restart`).
                try:
                    st_fd = os.fstat(f.fileno())
                    st_path = os.stat(log_path)
                    if (
                        st_path.st_ino != st_fd.st_ino
                        or st_path.st_dev != st_fd.st_dev
                    ):
                        f.close()
                        f = log_path.open("rb")
                        dec.reset()
                        meta = load_meta(name) or meta
                        continue
                    if st_fd.st_size < f.tell():
                        f.seek(0)
                        dec.reset()
                        meta = load_meta(name) or meta
                        continue
                except OSError:
                    pass

                now = time.monotonic()
                if now - last_status_check >= 1.0:
                    last_status_check = now
                    meta = load_meta(name) or meta
                    st = get_status(name, meta)
                    if not st["running"]:
                        # Drain any final bytes written right before exit.
                        rest = f.read()
                        if rest:
                            sys.stdout.write(dec.decode(rest, final=False))
                        tail_flush = dec.decode(b"", final=True)
                        if tail_flush:
                            sys.stdout.write(tail_flush)
                        sys.stdout.flush()
                        break
                time.sleep(0.2)
        except KeyboardInterrupt:
            pass
        finally:
            try:
                f.close()
            except OSError:
                pass
        return 0

    content = read_tail(log_path, args.lines)
    if content:
        print(content)
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    if args.all:
        names = list_meta_names()
        if not names:
            print("no background jobs")
            return 0
        for name in names:
            meta = load_meta(name)
            if meta:
                stop_job_impl(name, meta)
                print(f"stopped {name}")
        return 0

    if not args.name:
        raise SystemExit("bgjob stop: pass <name> or --all")
    name = validate_name(args.name)
    meta = load_meta(name)
    if not meta:
        raise SystemExit(f"bgjob: unknown job {name!r}")
    stop_job_impl(name, meta)
    print(f"stopped {name}")
    return 0


def cmd_restart(args: argparse.Namespace) -> int:
    name = validate_name(args.name)
    meta = load_meta(name)
    if not meta:
        raise SystemExit(f"bgjob: unknown job {name!r}")
    saved_overrides = load_saved_env_overrides(name, meta)
    ns = argparse.Namespace(
        name=name,
        command=meta["cmd"],
        cwd=meta.get("cwd"),
        mem=meta.get("mem"),
        swap=meta.get("swap"),
        env=[],
        env_file=[p for p in (meta.get("env_files") or []) if os.path.exists(p)],
        _preset_env=saved_overrides,
        replace=True,
        wait_port=args.wait_port,
        timeout=args.timeout,
        backend=meta.get("backend", "auto"),
        notify=meta.get("notify"),
        notify_priority=meta.get("notify_priority"),
    )
    return cmd_start(ns)


def cmd_internal_notify(args: argparse.Namespace) -> int:
    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        return 1
    t0 = time.monotonic()
    child: Optional[subprocess.Popen] = None

    def _fwd(signum: int, _frame: Any) -> None:
        if child is not None and child.poll() is None:
            try:
                child.send_signal(signum)
            except OSError:
                pass

    signal.signal(signal.SIGTERM, _fwd)
    signal.signal(signal.SIGINT, _fwd)

    try:
        child = subprocess.Popen(cmd)
        rc = child.wait()
    except FileNotFoundError:
        sys.stderr.write(f"bgjob: command not found: {cmd[0]}\n")
        rc = 127
    except Exception as exc:
        sys.stderr.write(f"bgjob: failed to exec {cmd[0]}: {exc}\n")
        rc = 126

    elapsed = int(time.monotonic() - t0)
    prio = args.priority
    if prio == "auto":
        prio = "ping" if rc != 0 else "normal"
    outcome = "finished" if rc == 0 else f"failed (exit {rc})"
    title = f"bgjob {args.name}: {outcome}"
    tail = read_tail(Path(args.log_path), 15)
    body = f"Command: {shlex.join(cmd)}\nExit: {rc} ({elapsed}s)"
    if tail:
        body += f"\n\n--- tail ---\n{tail}"

    msgbus_bin = shutil.which("msgbus")
    if msgbus_bin:
        try:
            subprocess.run(
                [
                    msgbus_bin,
                    "send",
                    "--to",
                    args.mailbox,
                    "--from",
                    "bgjob",
                    "--priority",
                    prio,
                    "--title",
                    title,
                ],
                input=body,
                text=True,
                timeout=10,
                capture_output=True,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    return rc


def cmd_wait(args: argparse.Namespace) -> int:
    name = validate_name(args.name)
    meta = load_meta(name)
    if not meta:
        raise SystemExit(f"bgjob: unknown job {name!r}")
    deadline = (
        time.monotonic() + args.timeout if args.timeout is not None else None
    )
    while True:
        st = get_status(name, meta)
        if not st["running"]:
            rc = st["exit_code"]
            print(f"{name}: {st['state']}")
            return rc if rc is not None else 1
        if deadline is not None and time.monotonic() >= deadline:
            print(
                f"bgjob: timed out waiting for {name!r} (still running, "
                f"pid={st['pid']})",
                file=sys.stderr,
            )
            return 124
        time.sleep(0.2)


def cmd_clean(_args: argparse.Namespace) -> int:
    removed = []
    for name in list_meta_names():
        meta = load_meta(name)
        if not meta:
            continue
        st = get_status(name, meta)
        if st["running"]:
            continue
        stop_job_impl(name, meta)
        for p in job_paths(name).values():
            try:
                p.unlink()
            except OSError:
                pass
        removed.append(name)
    if removed:
        print("cleaned: " + ", ".join(removed))
    else:
        print("nothing to clean")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bgjob",
        description="OS-supervised background job runner (systemd / launchd / pgid).",
    )
    sub = p.add_subparsers(dest="subcmd", required=True)

    sp = sub.add_parser("start", help="Start a supervised background job")
    sp.add_argument("name", help="Job name (e.g. api, web, nextest)")
    sp.add_argument("--cwd", help="Working directory (default: current directory)")
    sp.add_argument("--mem", help="systemd MemoryMax cap, e.g. 6G (Linux systemd only)")
    sp.add_argument("--swap", help="systemd MemorySwapMax cap, e.g. 1G (Linux systemd only)")
    sp.add_argument(
        "-e", "--env", action="append", default=[],
        help="Extra env var: KEY=VALUE, or KEY to forward from current env (repeatable)",
    )
    sp.add_argument(
        "--env-file", action="append", default=[],
        help="Read KEY=VALUE env vars from file (repeatable; avoids exposing secrets in argv)",
    )
    sp.add_argument(
        "--replace", action="store_true",
        help="Stop and replace an existing job with the same name",
    )
    sp.add_argument(
        "--wait-port", type=int, default=None,
        help="Wait until localhost:PORT accepts TCP connections (fails fast on crash)",
    )
    sp.add_argument(
        "--timeout", type=float, default=15.0,
        help="Seconds to wait for --wait-port (default: 15)",
    )
    sp.add_argument(
        "--backend", choices=("auto", "systemd", "launchd", "pgid"),
        default="auto", help="Force supervisor backend (default: auto)",
    )
    sp.add_argument(
        "--notify", default=None,
        help="Send a msgbus message to MAILBOX when the job exits",
    )
    sp.add_argument(
        "--notify-priority", choices=("silent", "normal", "ping", "ring"),
        default=None,
        help="Priority for --notify (default: normal on exit 0, ping on failure)",
    )
    sp.add_argument("command", nargs="*", help="Command (pass after `--`)")
    sp.set_defaults(func=cmd_start)

    sp = sub.add_parser("ls", help="List tracked background jobs")
    sp.add_argument("--json", action="store_true", help="Output JSON")
    sp.set_defaults(func=cmd_ls)

    sp = sub.add_parser("status", help="Show detailed status for one job")
    sp.add_argument("name")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("logs", help="Show logs for a job")
    sp.add_argument("name")
    sp.add_argument("-n", "--lines", type=int, default=80, help="Lines to show (0 = all)")
    sp.add_argument("-f", "--follow", action="store_true", help="Follow log output")
    sp.set_defaults(func=cmd_logs)

    sp = sub.add_parser("stop", help="Stop a job and its entire process tree")
    sp.add_argument("name", nargs="?")
    sp.add_argument("--all", action="store_true", help="Stop all tracked jobs")
    sp.set_defaults(func=cmd_stop)

    sp = sub.add_parser("restart", help="Restart a previously started job")
    sp.add_argument("name")
    sp.add_argument("--wait-port", type=int, default=None)
    sp.add_argument("--timeout", type=float, default=15.0)
    sp.set_defaults(func=cmd_restart)

    sp = sub.add_parser("wait", help="Wait for a job to exit and return its exit code")
    sp.add_argument("name")
    sp.add_argument("--timeout", type=float, default=None)
    sp.set_defaults(func=cmd_wait)

    sp = sub.add_parser("clean", help="Remove stopped/exited job metadata and logs")
    sp.set_defaults(func=cmd_clean)

    sp = sub.add_parser("_notify", help=argparse.SUPPRESS)
    sp.add_argument("name")
    sp.add_argument("mailbox")
    sp.add_argument("priority")
    sp.add_argument("log_path")
    sp.add_argument("command", nargs="*")
    sp.set_defaults(func=cmd_internal_notify)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    # Split `start ... -- <cmd...>` cleanly before argparse so target command
    # flags (e.g. `-h`, `--cwd`, `-f`) never collide with bgjob options.
    trailing_cmd: Optional[List[str]] = None
    if raw and raw[0] in ("start", "_notify") and "--" in raw:
        idx = raw.index("--")
        trailing_cmd = raw[idx + 1:]
        raw = raw[:idx]

    parser = build_parser()
    args = parser.parse_args(raw)
    if trailing_cmd is not None:
        args.command = list(args.command) + trailing_cmd
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
