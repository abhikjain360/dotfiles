#!/usr/bin/env python3
"""Interactive Claude Code profile/model/effort/session launcher with per-dir memory."""

import json
import os
import re
import select
import shutil
import signal
import sys
import termios
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

SUBCOMMANDS: Set[str] = {
    "agents",
    "attach",
    "auth",
    "auto-mode",
    "doctor",
    "gateway",
    "import",
    "install",
    "logs",
    "mcp",
    "plugin",
    "plugins",
    "purge",
    "respawn",
    "rm",
    "setup-token",
    "stop",
    "kill",
    "ultrareview",
    "update",
    "upgrade",
    "-v",
    "--version",
    "-h",
    "--help",
}

CSI_U_RE = re.compile(r"^\x1b\[(\d+)(?:;(\d+))?u$")


def resolve_claude(home: Path) -> Optional[str]:
    local_bin = home / ".local" / "bin" / "claude"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    return shutil.which("claude")


def load_state(
    state_path: Path, pwd: str, home_str: str
) -> Tuple[List[str], Optional[Tuple[str, str, str, str]], Optional[Tuple[str, str]], Optional[str]]:
    saved: List[str] = []
    found: Optional[Tuple[str, str, str, str]] = None
    last: Optional[Tuple[str, str]] = None
    matched_session: Optional[str] = None
    longest = -1

    if not state_path.is_file():
        return saved, found, last, matched_session

    try:
        lines = state_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return saved, found, last, matched_session

    for raw in lines:
        parts = raw.split("\t")
        while len(parts) < 6:
            parts.append("")
        d, p, c, m, e, s = parts[:6]
        last = (m, e)
        if d == pwd or (pwd.startswith(d + "/") and d.startswith(home_str + "/")):
            if len(d) > longest:
                longest = len(d)
                found = (p, c, m, e)
        if d == pwd:
            matched_session = s or "new"
        else:
            saved.append("\t".join((d, p, c, m, e, s)))

    return saved, found, last, matched_session


def save_state(state_path: Path, saved: Sequence[str], row: Tuple[str, ...]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lines = list(saved)
    lines.append("\t".join(row))
    tmp = state_path.with_name(f"{state_path.name}.{os.getpid()}")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, state_path)


def ensure_home_trust_accepted(home_str: str) -> None:
    cfg_root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home_str)
    config_path = cfg_root / ".claude.json"
    if not config_path.is_file():
        return
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(data, dict):
        return

    projects = data.get("projects")
    proj = projects.get(home_str) if isinstance(projects, dict) else None
    if isinstance(proj, dict) and proj.get("hasTrustDialogAccepted"):
        return

    if not isinstance(projects, dict):
        projects = {}
        data["projects"] = projects
    if not isinstance(proj, dict):
        proj = {}
        projects[home_str] = proj
    proj["hasTrustDialogAccepted"] = True

    mode = config_path.stat().st_mode & 0o777
    tmp = config_path.with_name(f"{config_path.name}.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    os.chmod(tmp, mode)
    os.replace(tmp, config_path)


def read_key(fd: int) -> str:
    raw = os.read(fd, 1)
    if not raw:
        return "q"
    key = raw.decode("latin-1")
    if key == "\x1b" and select.select([fd], [], [], 0.05)[0]:
        c = os.read(fd, 1).decode("latin-1")
        key += c
        if c in ("[", "O"):
            while select.select([fd], [], [], 0.05)[0]:
                nxt = os.read(fd, 1).decode("latin-1")
                key += nxt
                if nxt not in "0123456789;:":
                    break
    m = CSI_U_RE.match(key)
    if m:
        code = int(m.group(1))
        mods = ((int(m.group(2)) if m.group(2) else 1) - 1) & 7
        if mods == 0:
            if code < 127:
                key = chr(code)
        elif mods == 1:
            key = f"shift-{code}"
        elif mods == 4:
            key = f"ctrl-{code}"
    return key


def pick_interactive(
    values: Dict[str, str],
    rows: Sequence[str],
    profiles: Sequence[str],
    pwd: str,
    home_str: str,
) -> Optional[int]:
    opts_map: Dict[str, Sequence[str]] = {
        "profile": profiles,
        "chrome": ("off", "on"),
        "model": ("fable", "opus", "sonnet", "haiku"),
        "effort": ("low", "medium", "high", "xhigh", "max"),
        "session": ("new", "continue", "resume"),
    }
    cur = 0
    height = len(rows) + 2
    display_pwd = "~" + pwd[len(home_str):] if pwd.startswith(home_str) else pwd

    def draw() -> None:
        parts = [f"\r\x1b[2m  {display_pwd}\x1b[0m\x1b[K\n"]
        for i, name in enumerate(rows):
            opts = opts_map[name]
            parts.append("\x1b[36m› \x1b[0;1m" if i == cur else "  ")
            parts.append(f"{name:<8s}\x1b[0m")
            for opt in opts:
                if opt != values[name]:
                    parts.append(f"\x1b[2m {opt} \x1b[0m")
                elif i == cur:
                    parts.append(f"\x1b[7;36m {opt} \x1b[0m")
                else:
                    parts.append(f"\x1b[1m {opt} \x1b[0m")
            parts.append("\x1b[K\n")
        parts.append("\x1b[2m  ←→ tab change  ↑↓ move  ⏎ next  r resume  c continue  q quit\x1b[0m\x1b[K")
        sys.stdout.write("".join(parts))
        sys.stdout.flush()

    def clear_ui() -> None:
        sys.stdout.write(f"\x1b[{height - 1}A\r\x1b[J\x1b[?25h\x1b[?7h\x1b[<u")
        sys.stdout.flush()

    def step(delta: int) -> None:
        name = rows[cur]
        opts = opts_map[name]
        try:
            idx = opts.index(values[name])
        except ValueError:
            idx = -1
        values[name] = opts[(idx + delta) % len(opts)]

    fd = sys.stdin.fileno()
    old_attrs = termios.tcgetattr(fd)
    new_attrs = list(old_attrs)
    new_attrs[3] = new_attrs[3] & ~(termios.ICANON | termios.ECHO | termios.ISIG)
    cc = list(new_attrs[6])
    cc[termios.VMIN] = 1
    cc[termios.VTIME] = 0
    new_attrs[6] = cc

    cleaned = False

    def cleanup() -> None:
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        clear_ui()
        termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)

    prev_term = signal.getsignal(signal.SIGTERM)

    def handle_term(_signum: int, _frame: object) -> None:
        cleanup()
        raise SystemExit(130)

    signal.signal(signal.SIGTERM, handle_term)
    termios.tcsetattr(fd, termios.TCSADRAIN, new_attrs)
    sys.stdout.write("\x1b[?25l\x1b[?7l\x1b[>9u")
    sys.stdout.flush()
    draw()

    try:
        while True:
            key = read_key(fd)
            if key in ("\x1b[A", "\x1bOA", "k"):
                cur = (cur - 1) % len(rows)
            elif key in ("\x1b[B", "\x1bOB", "j"):
                cur = (cur + 1) % len(rows)
            elif key in ("\x1b[C", "\x1bOC", "l", "\t"):
                step(1)
            elif key in ("\x1b[D", "\x1bOD", "h", "\x1b[Z", "shift-9"):
                step(-1)
            elif key in ("", " ", "\r", "\n"):
                if cur == len(rows) - 1:
                    break
                cur += 1
            elif key in ("shift-13", "shift-32"):
                if cur > 0:
                    cur -= 1
            elif key == "r":
                values["session"] = "resume"
                break
            elif key == "c":
                values["session"] = "continue"
                break
            elif key in ("q", "\x1b", "\x04", "ctrl-100"):
                cleanup()
                return 0
            elif key in ("\x03", "ctrl-99"):
                cleanup()
                return 130
            sys.stdout.write(f"\x1b[{height - 1}A")
            draw()
    finally:
        cleanup()
        signal.signal(signal.SIGTERM, prev_term)

    return None


def get_pwd() -> str:
    cwd = os.getcwd()
    env_pwd = os.environ.get("PWD")
    if env_pwd:
        try:
            if os.path.samefile(env_pwd, cwd):
                return env_pwd
        except OSError:
            pass
    return cwd


def is_same_dir(a: str, b: str) -> bool:
    if a == b:
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def main(argv: Sequence[str]) -> int:
    home = Path.home()
    home_str = str(home)
    pwd = get_pwd()
    pwd_real = str(Path(pwd).resolve())
    work_dir = home / "work" / ".claude-config"
    has_work = work_dir.is_dir()
    work_root_real = str((home / "work").resolve()) if (home / "work").exists() else str(home / "work")

    state_base = Path(os.environ.get("XDG_STATE_HOME") or (home / ".local" / "state"))
    state_path = state_base / "cl" / "dirs.tsv"

    profiles = ["personal"]
    if has_work:
        profiles.append("work")

    values: Dict[str, str] = {
        "profile": "work" if (pwd_real == work_root_real or pwd_real.startswith(work_root_real + "/")) and has_work else "personal",
        "chrome": "off",
        "model": "opus",
        "effort": "xhigh",
        "session": "new",
    }

    saved, found, last, matched_session = load_state(state_path, pwd, home_str)
    if matched_session is not None:
        values["session"] = matched_session
    if found is not None:
        values["profile"], values["chrome"], values["model"], values["effort"] = found
    elif last is not None:
        values["model"], values["effort"] = last
    if not has_work:
        values["profile"] = "personal"

    ui = True
    given: Set[str] = set()
    rest: List[str] = []
    sub = False

    i = 0
    while i < len(argv):
        a = argv[i]
        i += 1
        if a in ("personal", "work"):
            values["profile"] = a
            given.add("profile")
        elif a in ("chrome", "nochrome", "no-chrome"):
            values["chrome"] = "on" if a == "chrome" else "off"
            given.add("chrome")
        elif a in ("fable", "opus", "sonnet", "haiku", "--model"):
            if a == "--model":
                if i >= len(argv):
                    print("cl: --model needs a value", file=sys.stderr)
                    return 2
                values["model"] = argv[i]
                i += 1
            else:
                values["model"] = a
            given.add("model")
        elif a in ("low", "medium", "high", "xhigh", "max", "--effort"):
            if a == "--effort":
                if i >= len(argv):
                    print("cl: --effort needs a value", file=sys.stderr)
                    return 2
                values["effort"] = argv[i]
                i += 1
            else:
                values["effort"] = a
            given.add("effort")
        elif a in ("new", "continue", "resume"):
            values["session"] = a
            given.add("session")
        elif a == "y":
            ui = False
        else:
            if not rest and a in SUBCOMMANDS:
                sub = True
                rest = [a, *argv[i:]]
                break
            rest.append(a)

    if values["profile"] == "work" and not has_work:
        print(f"cl: no work profile at {work_dir}", file=sys.stderr)
        return 1

    all_rows = [
        name
        for name in ("profile", "chrome", "model", "effort", "session")
        if not (name == "profile" and len(profiles) < 2)
    ]
    rows = [name for name in all_rows if name not in given] or all_rows

    if ui and not sub and sys.stdin.isatty() and sys.stdout.isatty():
        exit_code = pick_interactive(values, rows, profiles, pwd, home_str)
        if exit_code is not None:
            return exit_code

    real = resolve_claude(home)
    if not real:
        print("cl: claude binary not found", file=sys.stderr)
        return 127

    if values["profile"] == "work":
        os.environ["CLAUDE_CONFIG_DIR"] = str(work_dir)
    else:
        os.environ.pop("CLAUDE_CONFIG_DIR", None)

    if sub:
        os.execv(real, [real, *rest])

    save_state(
        state_path,
        saved,
        (pwd, values["profile"], values["chrome"], values["model"], values["effort"], values["session"]),
    )

    if is_same_dir(pwd, home_str):
        ensure_home_trust_accepted(home_str)

    args = [
        "--model",
        values["model"],
        "--effort",
        values["effort"],
        "--dangerously-skip-permissions",
        "--chrome" if values["chrome"] == "on" else "--no-chrome",
    ]
    if values["session"] == "continue":
        args.append("--continue")
    elif values["session"] == "resume":
        args.append("--resume")

    os.execv(real, [real, *args, *rest])
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
