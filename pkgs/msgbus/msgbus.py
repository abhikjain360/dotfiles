#!/usr/bin/env python3
"""msgbus — CLI client for the personal msgbusd hub.

Talks to msgbusd over HTTPS (e.g. Tailscale Serve) or localhost (on the hub
host itself), with optional SSH fallback when Tailscale is off.

Config file: ${XDG_CONFIG_HOME:-~/.config}/msgbus/config.json (mode 0600)
  {
    "url": "https://<host>.<tailnet>.ts.net",
    "token": "<hex>",
    "ssh_host": "<ssh-alias>",
    "default_from": "mac"
  }
"""

import argparse
import http.client
import json
import os
import re
import shlex
import signal
import socket
import ssl
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def config_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "msgbus" / "config.json"


def local_token_path() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "msgbus" / "token"


def watch_cache_dir() -> Path:
    override = os.environ.get("MSGBUS_WATCH_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / "msgbus" / "watch"


def dirty_file_name(mailbox: str) -> str:
    return urllib.parse.quote(mailbox, safe="-_.")


_ANSI_ESC_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]"
)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def sanitize_for_tty(text: str, force: bool = False) -> str:
    if not text:
        return text
    if not force and not sys.stdout.isatty():
        return text
    cleaned = _ANSI_ESC_RE.sub("", text)
    return _CTRL_RE.sub("", cleaned)


def _warn_if_loose_perms(path: Path) -> None:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return
    if mode & 0o077:
        print(
            f"msgbus: warning: {path} has loose permissions ({mode:04o}); "
            f"run `chmod 600 {path}`",
            file=sys.stderr,
        )


def _assert_safe_url(url: str, token: str) -> None:
    if not url or not token:
        return
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if (
        scheme == "http"
        and host not in _LOOPBACK_HOSTS
        and os.environ.get("MSGBUS_ALLOW_INSECURE_HTTP") != "1"
    ):
        raise SystemExit(
            f"msgbus: refusing to send bearer token over plain http:// to "
            f"non-loopback host {host!r} (use https:// or set "
            f"MSGBUS_ALLOW_INSECURE_HTTP=1)"
        )


def load_config() -> Dict[str, Any]:
    cfg: Dict[str, Any] = {}
    p = config_path()
    if p.exists():
        _warn_if_loose_perms(p)
        try:
            cfg = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SystemExit(f"msgbus: failed to parse {p}: {exc}")

    url = (os.environ.get("MSGBUS_URL") or cfg.get("url") or "").strip().rstrip("/")
    token = (os.environ.get("MSGBUS_TOKEN") or cfg.get("token") or "").strip()
    ssh_host = (os.environ.get("MSGBUS_SSH_HOST") or cfg.get("ssh_host") or "").strip()
    default_from = (
        os.environ.get("MSGBUS_FROM")
        or cfg.get("default_from")
        or socket.gethostname().split(".")[0]
        or "cli"
    ).strip()

    # On the hub host itself, auto-detect localhost + local 0600 token file.
    local_tok = local_token_path()
    if not url and local_tok.exists():
        port = os.environ.get("MSGBUS_PORT", "7780")
        url = f"http://127.0.0.1:{port}"
    if not token and local_tok.exists():
        _warn_if_loose_perms(local_tok)
        try:
            token = local_tok.read_text(encoding="utf-8").strip()
        except OSError:
            pass

    return {
        "url": url,
        "token": token,
        "ssh_host": ssh_host,
        "default_from": default_from,
    }


class HttpError(Exception):
    def __init__(self, status: int, message: str, body: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.status = status
        self.body = body or {}


class TransportError(Exception):
    pass


def http_json(
    cfg: Dict[str, Any],
    method: str,
    path: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 15.0,
) -> Tuple[int, Dict[str, Any]]:
    url = cfg["url"]
    token = cfg["token"]
    if not url:
        raise TransportError("no MSGBUS_URL configured")
    _assert_safe_url(url, token)
    full_url = url + path
    headers = {"Accept": "application/json", "X-Msgbus": "1"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(full_url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            raw = resp.read()
            if not raw:
                return status, {}
            return status, json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        parsed: Dict[str, Any] = {}
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            pass
        msg = parsed.get("error") or f"HTTP {exc.code}"
        raise HttpError(exc.code, msg, parsed) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TransportError(str(exc)) from exc


def run_via_ssh(cfg: Dict[str, Any], argv: List[str], stdin_text: Optional[str] = None) -> int:
    ssh_host = cfg.get("ssh_host")
    if not ssh_host:
        raise SystemExit(
            "msgbus: hub unreachable and no ssh_host configured in "
            f"{config_path()}"
        )
    quoted = " ".join(shlex.quote(a) for a in argv)
    remote_cmd = f"msgbus {quoted}"
    cmd = [
        "ssh",
        "-o", "ConnectTimeout=5",
        "-o", "BatchMode=yes",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        ssh_host,
        remote_cmd,
    ]
    r = subprocess.run(cmd, input=stdin_text, text=True)
    return r.returncode


def read_body_text(words: List[str]) -> str:
    if words:
        return " ".join(words).strip()
    if not sys.stdin.isatty():
        return sys.stdin.read().strip()
    raise SystemExit("msgbus: message text required (pass as args or pipe on stdin)")


def format_message(m: Dict[str, Any]) -> str:
    head = (
        f"--- message {m['id']} from {m['sender']} -> {m['recipient']} "
        f"[{m.get('priority', 'normal')}] at {m.get('created_at', '')} "
        f"({m.get('state', '')})"
    )
    if m.get("reply_to"):
        head += f" reply_to=#{m['reply_to']}"
    if m.get("claimed_by"):
        head += f" claimed_by={m['claimed_by']}"
    lines = [head]
    if m.get("title"):
        lines.append(f"Title: {sanitize_for_tty(str(m['title']))}")
    lines.append(sanitize_for_tty(str(m.get("body", ""))))
    return "\n".join(lines)


def cmd_send(args: argparse.Namespace, cfg: Dict[str, Any], raw_argv: List[str]) -> int:
    text = read_body_text(args.text)
    key = args.key or f"cli-{uuid.uuid4()}"
    payload: Dict[str, Any] = {
        "from": args.sender or cfg["default_from"],
        "to": args.to,
        "priority": args.priority,
        "title": args.title or "",
        "body": text,
        "key": key,
    }
    if args.reply_to is not None:
        payload["reply_to"] = args.reply_to

    try:
        _, res = http_json(cfg, "POST", "/api/send", payload)
    except TransportError:
        if os.environ.get("MSGBUS_NO_SSH_FALLBACK"):
            raise SystemExit("msgbus: hub unreachable")
        ssh_args = [
            "send",
            "--to", payload["to"],
            "--from", payload["from"],
            "--priority", payload["priority"],
            "--key", key,
        ]
        if payload["title"]:
            ssh_args += ["--title", payload["title"]]
        if args.reply_to is not None:
            ssh_args += ["--reply-to", str(args.reply_to)]
        if args.json:
            ssh_args.append("--json")
        return run_via_ssh(cfg, ssh_args, stdin_text=text)
    except HttpError as exc:
        raise SystemExit(f"msgbus send: {exc}")

    if args.json:
        print(json.dumps(res, indent=2))
        return 0
    m = res["message"]
    dup = " (duplicate)" if res.get("duplicate") else ""
    print(f"message {m['id']} -> {m['recipient']} [{m['priority']}]{dup}")
    return 0


def cmd_quick_phone(
    priority: str, args: argparse.Namespace, cfg: Dict[str, Any], raw_argv: List[str]
) -> int:
    ns = argparse.Namespace(
        to=args.to,
        sender=args.sender,
        priority=priority,
        title=args.title,
        reply_to=None,
        key=args.key,
        text=args.text,
        json=args.json,
    )
    return cmd_send(ns, cfg, raw_argv)


def cmd_inbox(args: argparse.Namespace, cfg: Dict[str, Any], raw_argv: List[str]) -> int:
    mb_parts = [m.strip() for m in (args.mailbox or "*").split(",") if m.strip()]
    if args.mark_read and (not mb_parts or "*" in mb_parts):
        raise SystemExit(
            "msgbus inbox: --mark-read requires an explicit mailbox (not '*')"
        )
    params = {"mailbox": args.mailbox, "limit": str(args.limit)}
    if args.unread:
        params["unread"] = "1"
    if args.mark_read:
        params["mark_read"] = "1"
    qs = urllib.parse.urlencode(params)
    try:
        _, res = http_json(cfg, "GET", f"/api/inbox?{qs}")
    except TransportError:
        if os.environ.get("MSGBUS_NO_SSH_FALLBACK"):
            raise SystemExit("msgbus: hub unreachable")
        return run_via_ssh(cfg, raw_argv)
    except HttpError as exc:
        raise SystemExit(f"msgbus inbox: {exc}")

    if args.json:
        print(json.dumps(res, indent=2))
        return 0
    msgs = res.get("messages") or []
    if not msgs:
        print(f"no messages for {args.mailbox}")
        return 0
    print("\n\n".join(format_message(m) for m in msgs))
    return 0


def cmd_mailboxes(args: argparse.Namespace, cfg: Dict[str, Any], raw_argv: List[str]) -> int:
    try:
        _, res = http_json(cfg, "GET", "/api/mailboxes")
    except TransportError:
        if os.environ.get("MSGBUS_NO_SSH_FALLBACK"):
            raise SystemExit("msgbus: hub unreachable")
        return run_via_ssh(cfg, raw_argv)
    except HttpError as exc:
        raise SystemExit(f"msgbus mailboxes: {exc}")

    if args.json:
        print(json.dumps(res, indent=2))
        return 0
    rows = res.get("mailboxes") or []
    if not rows:
        print("no mailboxes yet")
        return 0
    print(f"{'MAILBOX':<24} {'LIVE':<22} {'UNREAD':<8} {'TOTAL':<8} {'LAST':<26} DESC")
    for r in rows:
        listeners = r.get("listeners") or []
        live_s = ", ".join(listeners) if listeners else "-"
        if len(live_s) > 20:
            live_s = live_s[:17] + "..."
        desc_s = sanitize_for_tty((r.get("desc") or "").strip())
        print(
            f"{r['mailbox']:<24} {live_s:<22} {r['unread']:<8} {r['total']:<8} {r.get('last_at', ''):<26} {desc_s}".rstrip()
        )
    return 0


def cmd_show(args: argparse.Namespace, cfg: Dict[str, Any], raw_argv: List[str]) -> int:
    try:
        _, res = http_json(cfg, "GET", f"/api/message/{args.id}")
    except TransportError:
        if os.environ.get("MSGBUS_NO_SSH_FALLBACK"):
            raise SystemExit("msgbus: hub unreachable")
        return run_via_ssh(cfg, raw_argv)
    except HttpError as exc:
        raise SystemExit(f"msgbus show: {exc}")
    if args.json:
        print(json.dumps(res, indent=2))
        return 0
    print(format_message(res["message"]))
    return 0


def cmd_ack(args: argparse.Namespace, cfg: Dict[str, Any], raw_argv: List[str]) -> int:
    payload: Dict[str, Any] = {
        "ids": args.ids,
        "state": "read" if args.read_only else "acked",
        "as": args.as_name or cfg["default_from"],
    }
    try:
        _, res = http_json(cfg, "POST", "/api/ack", payload)
    except TransportError:
        if os.environ.get("MSGBUS_NO_SSH_FALLBACK"):
            raise SystemExit("msgbus: hub unreachable")
        return run_via_ssh(cfg, raw_argv)
    except HttpError as exc:
        raise SystemExit(f"msgbus ack: {exc}")
    print(f"updated {res.get('updated', 0)} message(s) -> {res.get('state')}")
    return 0


def cmd_claim(args: argparse.Namespace, cfg: Dict[str, Any], raw_argv: List[str]) -> int:
    payload = {"id": args.id, "as": args.as_name}
    try:
        _, res = http_json(cfg, "POST", "/api/claim", payload)
    except TransportError:
        if os.environ.get("MSGBUS_NO_SSH_FALLBACK"):
            raise SystemExit("msgbus: hub unreachable")
        return run_via_ssh(cfg, raw_argv)
    except HttpError as exc:
        raise SystemExit(f"msgbus claim: {exc}")
    if args.json:
        print(json.dumps(res, indent=2))
    elif res.get("claimed"):
        print(f"claimed message {args.id} as {args.as_name}")
    else:
        print(
            f"message {args.id} already claimed by {res.get('claimed_by')}",
            file=sys.stderr,
        )
    return 0 if res.get("claimed") else 1


def _record_listener_mailboxes(as_name: str, mailboxes: List[str], desc: str = "") -> None:
    """Record active mailbox list (and optional description) for `as_name` so hooks track task-named inboxes.

    Stored under `watch/listeners/` (disjoint from `watch/dirty/*`, preserving
    watch-daemon as the single writer of dirty flags).
    """
    try:
        ldir = watch_cache_dir() / "listeners"
        ldir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(ldir, 0o700)
        dedup = list(dict.fromkeys(mailboxes))
        path = ldir / f"{dirty_file_name(as_name)}.json"
        tmp = ldir / f"{dirty_file_name(as_name)}.{os.getpid()}.tmp"
        payload = json.dumps(
            {
                "as": as_name,
                "mailboxes": dedup,
                "desc": desc.strip()[:140],
                "pid": os.getpid(),
                "updated_at": time.time(),
            }
        )
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload + "\n")
        os.replace(tmp, path)
    except OSError:
        pass


def cmd_wait(args: argparse.Namespace, cfg: Dict[str, Any], raw_argv: List[str]) -> int:
    # Two-phase push-wait matching wm wait semantics:
    #   exit 0: printed new messages and confirmed read
    #   exit 2: lost connection beyond reconnect window (when --reconnect-timeout > 0)
    #   exit 3: superseded by a newer listener with the same --as name
    # When --reconnect-timeout 0, retry forever with bounded exponential backoff
    # so laptop sleep or brief hub restarts never kill the listener.
    mailboxes = list(dict.fromkeys(args.mailbox))
    desc = (args.desc or "").strip()[:140]
    if args.as_name:
        _record_listener_mailboxes(args.as_name, mailboxes, desc=desc)
    pairs: List[Tuple[str, str]] = [("mailbox", m) for m in mailboxes]
    pairs.append(("confirm_later", "1"))
    pairs.append(("timeout", str(args.poll_timeout)))
    if args.as_name:
        pairs.append(("as", args.as_name))
    if desc:
        pairs.append(("desc", desc))
    qs = urllib.parse.urlencode(pairs)

    deadline = time.monotonic() + args.reconnect_timeout
    first_err_at: Optional[float] = None
    backoff = 2.0

    while True:
        try:
            status, res = http_json(
                cfg,
                "GET",
                f"/api/wait?{qs}",
                timeout=args.poll_timeout + 15.0,
            )
            first_err_at = None
            backoff = 2.0
            if status == 204:
                continue
            msgs = res.get("messages") or []
            if not msgs:
                continue
            if args.json:
                print(json.dumps(msgs, indent=2), flush=True)
            else:
                names = ", ".join(args.mailbox)
                print(f"msgbus wait: {len(msgs)} new message(s) for {names}")
                print("\n\n".join(format_message(m) for m in msgs), flush=True)
            ids = [m["id"] for m in msgs]
            try:
                http_json(
                    cfg,
                    "POST",
                    "/api/ack",
                    {"ids": ids, "state": "read", "as": args.as_name or cfg["default_from"]},
                )
            except (TransportError, HttpError):
                print(
                    "msgbus wait: warning: could not confirm read; next wait may redeliver",
                    file=sys.stderr,
                )
            return 0
        except HttpError as exc:
            if exc.status == 409:
                return 3
            if exc.status not in (502, 503, 504):
                raise SystemExit(f"msgbus wait: {exc}")
            now = time.monotonic()
            if args.reconnect_timeout > 0:
                if first_err_at is None:
                    first_err_at = now
                    deadline = now + args.reconnect_timeout
                if now >= deadline:
                    print(
                        "msgbus wait: connection to hub lost; restart listener",
                        file=sys.stderr,
                    )
                    return 2
            time.sleep(backoff)
            backoff = min(backoff * 2.0, 30.0)
        except TransportError:
            now = time.monotonic()
            if args.reconnect_timeout > 0:
                if first_err_at is None:
                    first_err_at = now
                    deadline = now + args.reconnect_timeout
                if now >= deadline:
                    print(
                        "msgbus wait: connection to hub lost; restart listener",
                        file=sys.stderr,
                    )
                    return 2
            time.sleep(backoff)
            backoff = min(backoff * 2.0, 30.0)


def cmd_drain(args: argparse.Namespace, cfg: Dict[str, Any], raw_argv: List[str]) -> int:
    payload: Dict[str, Any] = {
        "mailboxes": args.mailbox,
        "as": args.as_name or cfg["default_from"],
    }
    try:
        _, res = http_json(cfg, "POST", "/api/drain", payload, timeout=args.timeout)
    except TransportError:
        if os.environ.get("MSGBUS_NO_SSH_FALLBACK"):
            raise SystemExit("msgbus: hub unreachable")
        return run_via_ssh(cfg, raw_argv)
    except HttpError as exc:
        raise SystemExit(f"msgbus drain: {exc}")

    msgs = res.get("messages") or []
    if args.json:
        print(json.dumps(res, indent=2))
        return 0
    if not msgs:
        return 0
    print("\n\n".join(format_message(m) for m in msgs))
    return 0


def _supersede_old_watch_daemon(pid_path: Path) -> None:
    if not pid_path.exists():
        return
    try:
        old_pid = int(pid_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return
    if old_pid <= 1 or old_pid == os.getpid():
        return
    try:
        r = subprocess.run(
            ["ps", "-o", "args=", "-p", str(old_pid)],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if "watch-daemon" not in (r.stdout or ""):
            return
        os.kill(old_pid, signal.SIGTERM)
    except (OSError, subprocess.SubprocessError):
        return
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.kill(old_pid, 0)
        except OSError:
            break
        time.sleep(0.05)


def cmd_watch_daemon(args: argparse.Namespace, cfg: Dict[str, Any], _raw: List[str]) -> int:
    """Persistent push-hint SSE watcher (single writer of local dirty/ & healthy)."""
    url = cfg["url"]
    token = cfg["token"]
    if not url:
        print("msgbus watch-daemon: no hub configured; exiting", file=sys.stderr)
        return 0
    _assert_safe_url(url, token)

    wdir = watch_cache_dir()
    dirty_dir = wdir / "dirty"
    healthy_path = wdir / "healthy"
    pid_path = wdir / "watch.pid"
    dirty_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(wdir, 0o700)
        os.chmod(dirty_dir, 0o700)
    except OSError:
        pass

    _supersede_old_watch_daemon(pid_path)
    tmp_pid = wdir / f"watch.pid.{os.getpid()}"
    tmp_pid.write_text(f"{os.getpid()}\n", encoding="utf-8")
    os.replace(tmp_pid, pid_path)

    class _StopWatch(BaseException):
        pass

    stop = [False]

    def handle_sig(_signum: int, _frame: Any) -> None:
        if stop[0]:
            return
        stop[0] = True
        raise _StopWatch()

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    last_event_id = 0

    def write_healthy() -> None:
        tmp = wdir / f"healthy.{os.getpid()}.tmp"
        payload = json.dumps(
            {
                "ts": time.time(),
                "pid": os.getpid(),
                "url": url,
                "last_event_id": last_event_id,
            }
        )
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload + "\n")
        os.replace(tmp, healthy_path)

    def clear_healthy() -> None:
        try:
            healthy_path.unlink()
        except FileNotFoundError:
            pass

    def set_dirty(mailbox: str) -> None:
        p = dirty_dir / dirty_file_name(mailbox)
        try:
            fd = os.open(str(p), os.O_WRONLY | os.O_CREAT, 0o600)
            os.close(fd)
        except OSError:
            pass

    def clear_dirty(mailbox: str) -> None:
        try:
            (dirty_dir / dirty_file_name(mailbox)).unlink()
        except FileNotFoundError:
            pass

    def reconcile_dirty(snapshot: Dict[str, Any]) -> None:
        want = {
            dirty_file_name(str(mb))
            for mb, cnt in snapshot.items()
            if mb and int(cnt) > 0
        }
        try:
            existing = {p.name for p in dirty_dir.iterdir() if p.is_file()}
        except OSError:
            existing = set()
        for name in want - existing:
            try:
                fd = os.open(str(dirty_dir / name), os.O_WRONLY | os.O_CREAT, 0o600)
                os.close(fd)
            except OSError:
                pass
        for name in existing - want:
            try:
                (dirty_dir / name).unlink()
            except FileNotFoundError:
                pass

    def dispatch_event(ev_name: str, data_str: str) -> None:
        try:
            data = json.loads(data_str) if data_str else {}
        except ValueError:
            data = {}
        if ev_name == "unread_snapshot":
            reconcile_dirty(data.get("mailboxes") or {})
        elif ev_name == "message":
            rec = data.get("recipient")
            if isinstance(rec, str) and rec:
                set_dirty(rec)
        elif ev_name == "requeued":
            rec = data.get("recipient")
            if isinstance(rec, str) and rec:
                set_dirty(rec)
        elif ev_name == "ack":
            rem = data.get("remaining_stored")
            if isinstance(rem, dict):
                for mb, cnt in rem.items():
                    if not isinstance(mb, str) or not mb:
                        continue
                    try:
                        n = int(cnt)
                    except (TypeError, ValueError):
                        continue
                    if n > 0:
                        set_dirty(mb)
                    else:
                        clear_dirty(mb)
        write_healthy()

    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if scheme == "https" else 80)
    base_path = parsed.path.rstrip("/")
    watch_as = args.as_name or f"{cfg['default_from']}-watch"
    ev_qs = urllib.parse.urlencode({"as": watch_as})
    req_path = f"{base_path}/api/events?{ev_qs}"
    ssl_ctx = ssl.create_default_context() if scheme == "https" else None

    backoff = 1.0
    last_http_err: Optional[Tuple[int, float]] = None
    try:
        while not stop[0]:
            conn: Optional[http.client.HTTPConnection] = None
            try:
                if scheme == "https":
                    conn = http.client.HTTPSConnection(
                        host, port, timeout=args.read_timeout, context=ssl_ctx
                    )
                else:
                    conn = http.client.HTTPConnection(
                        host, port, timeout=args.read_timeout
                    )
                headers = {
                    "Accept": "text/event-stream",
                    "Cache-Control": "no-cache",
                    "X-Msgbus": "1",
                }
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                conn.request("GET", req_path, headers=headers)
                resp = conn.getresponse()
                if resp.status != 200:
                    raise HttpError(resp.status, f"HTTP {resp.status}")
                last_http_err = None

                ev_name = "message"
                data_lines: List[str] = []
                while not stop[0]:
                    raw_line = resp.readline()
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                    if line == "":
                        if data_lines:
                            dispatch_event(ev_name, "\n".join(data_lines))
                            if ev_name == "unread_snapshot":
                                backoff = 1.0
                        ev_name = "message"
                        data_lines = []
                    elif line.startswith(":"):
                        write_healthy()
                    elif line.startswith("event:"):
                        ev_name = line[6:].strip() or "message"
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip(" "))
                    elif line.startswith("id:"):
                        try:
                            last_event_id = int(line[3:].strip())
                        except ValueError:
                            pass
            except HttpError as exc:
                now = time.monotonic()
                if (
                    last_http_err is None
                    or last_http_err[0] != exc.status
                    or now - last_http_err[1] >= 60.0
                ):
                    hint = " (check token/auth)" if exc.status in (401, 403) else ""
                    print(
                        f"msgbus watch-daemon: hub returned HTTP {exc.status}{hint}",
                        file=sys.stderr,
                        flush=True,
                    )
                    last_http_err = (exc.status, now)
                if exc.status in (401, 403):
                    backoff = max(backoff, 15.0)
            except (OSError, http.client.HTTPException, TransportError):
                pass
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except (OSError, http.client.HTTPException):
                        pass
                clear_healthy()

            if stop[0]:
                break
            sleep_until = time.monotonic() + backoff
            while not stop[0] and time.monotonic() < sleep_until:
                time.sleep(0.25)
            backoff = min(backoff * 2.0, 15.0)
    except _StopWatch:
        pass
    finally:
        clear_healthy()
        try:
            if pid_path.exists() and pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_path.unlink()
        except OSError:
            pass
    return 0


def cmd_post(args: argparse.Namespace, cfg: Dict[str, Any], raw_argv: List[str]) -> int:
    text = read_body_text(args.text)
    key = args.key or f"post-{uuid.uuid4()}"
    payload = {
        "channel": args.channel,
        "from": args.sender or cfg["default_from"],
        "body": text,
        "key": key,
    }
    try:
        _, res = http_json(cfg, "POST", "/api/post", payload)
    except TransportError:
        if os.environ.get("MSGBUS_NO_SSH_FALLBACK"):
            raise SystemExit("msgbus: hub unreachable")
        return run_via_ssh(
            cfg,
            ["post", "--channel", payload["channel"], "--from", payload["from"], "--key", key],
            stdin_text=text,
        )
    except HttpError as exc:
        raise SystemExit(f"msgbus post: {exc}")
    p = res["post"]
    print(f"post #{p['id']} -> #{p['channel']}")
    return 0


def cmd_feed(args: argparse.Namespace, cfg: Dict[str, Any], raw_argv: List[str]) -> int:
    qs = urllib.parse.urlencode(
        {"channel": args.channel, "since": str(args.since), "limit": str(args.limit)}
    )
    try:
        _, res = http_json(cfg, "GET", f"/api/feed?{qs}")
    except TransportError:
        if os.environ.get("MSGBUS_NO_SSH_FALLBACK"):
            raise SystemExit("msgbus: hub unreachable")
        return run_via_ssh(cfg, raw_argv)
    except HttpError as exc:
        raise SystemExit(f"msgbus feed: {exc}")
    if args.json:
        print(json.dumps(res, indent=2))
        return 0
    posts = res.get("posts") or []
    if not posts:
        print(f"no posts in #{args.channel}")
        return 0
    for p in posts:
        print(
            f"#{p['id']} [{p['sender']} @ {p['created_at']}]\n"
            f"{sanitize_for_tty(str(p['body']))}\n"
        )
    return 0


def cmd_note_add(args: argparse.Namespace, cfg: Dict[str, Any], raw_argv: List[str]) -> int:
    text = read_body_text(args.text)
    payload = {
        "title": args.title,
        "tag": args.tag,
        "author": args.sender or cfg["default_from"],
        "body": text,
    }
    try:
        _, res = http_json(cfg, "POST", "/api/note", payload)
    except TransportError:
        if os.environ.get("MSGBUS_NO_SSH_FALLBACK"):
            raise SystemExit("msgbus: hub unreachable")
        return run_via_ssh(
            cfg,
            ["note", "add", "--title", args.title, "--tag", args.tag, "--from", payload["author"]],
            stdin_text=text,
        )
    except HttpError as exc:
        raise SystemExit(f"msgbus note add: {exc}")
    n = res["note"]
    print(f"note #{n['id']} saved ({n['tag']}): {n['title']}")
    return 0


def cmd_note_search(args: argparse.Namespace, cfg: Dict[str, Any], raw_argv: List[str]) -> int:
    params: Dict[str, str] = {"limit": str(args.limit)}
    if args.query:
        params["q"] = " ".join(args.query)
    if args.tag:
        params["tag"] = args.tag
    qs = urllib.parse.urlencode(params)
    try:
        _, res = http_json(cfg, "GET", f"/api/notes?{qs}")
    except TransportError:
        if os.environ.get("MSGBUS_NO_SSH_FALLBACK"):
            raise SystemExit("msgbus: hub unreachable")
        return run_via_ssh(cfg, raw_argv)
    except HttpError as exc:
        raise SystemExit(f"msgbus note search: {exc}")
    if args.json:
        print(json.dumps(res, indent=2))
        return 0
    notes = res.get("notes") or []
    if not notes:
        print("no matching notes")
        return 0
    for n in notes:
        print(
            f"--- note #{n['id']} [{n['tag']}] by {n['author']} @ {n['created_at']}\n"
            f"{sanitize_for_tty(str(n['title']))}\n{sanitize_for_tty(str(n['body']))}\n"
        )
    return 0


def cmd_status(args: argparse.Namespace, cfg: Dict[str, Any], raw_argv: List[str]) -> int:
    try:
        _, res = http_json(cfg, "GET", "/api/status", timeout=5.0)
        via = cfg["url"]
    except TransportError:
        if os.environ.get("MSGBUS_NO_SSH_FALLBACK"):
            raise SystemExit("msgbus: hub unreachable")
        return run_via_ssh(cfg, raw_argv)
    except HttpError as exc:
        raise SystemExit(f"msgbus status: {exc}")
    if args.json:
        res["url"] = via
        print(json.dumps(res, indent=2))
        return 0
    print(
        f"ok ({via}) — uptime={res['uptime_s']}s "
        f"unread={res['unread_messages']}/{res['total_messages']} "
        f"posts={res['total_posts']} notes={res['total_notes']} "
        f"sse={res['sse_clients']} waiters={res['waiters']}"
    )
    return 0


def cmd_config(args: argparse.Namespace, _cfg: Dict[str, Any], _raw: List[str]) -> int:
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    cur: Dict[str, Any] = {}
    if p.exists():
        try:
            cur = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cur = {}
    if args.url is not None:
        cur["url"] = args.url.strip().rstrip("/")
    if args.token is not None:
        cur["token"] = args.token.strip()
    if args.ssh_host is not None:
        cur["ssh_host"] = args.ssh_host.strip()
    if args.default_from is not None:
        cur["default_from"] = args.default_from.strip()

    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cur, f, indent=2)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    redacted = dict(cur)
    if "token" in redacted and redacted["token"]:
        redacted["token"] = "<redacted>"
    print(f"wrote {p} (0600): {json.dumps(redacted)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="msgbus",
        description="Personal message bus CLI for agents, hosts, bgjob, and phone alerts.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("send", help="Send a message to a mailbox")
    sp.add_argument("--to", required=True, help="Target mailbox (e.g. agy:kitchen-2bd4, phone, human)")
    sp.add_argument("--from", dest="sender", help="Sender mailbox/name (default: host config default_from)")
    sp.add_argument(
        "--priority",
        choices=("silent", "normal", "ping", "ring"),
        default="normal",
        help="Delivery urgency: silent/normal (inbox only), ping (phone push), ring (alarm)",
    )
    sp.add_argument("--title", default="", help="Optional short subject/title")
    sp.add_argument("--reply-to", type=int, default=None, help="Optional parent message ID")
    sp.add_argument("--key", default=None, help="Optional idempotency key to deduplicate retries")
    sp.add_argument("--json", action="store_true", help="Output raw JSON response")
    sp.add_argument("text", nargs="*", help="Message body (or pipe via stdin if omitted)")
    sp.set_defaults(func=cmd_send)

    for pname, help_txt in (
        ("ping", "Send a push-notification ping to phone"),
        ("ring", "Send a full-screen alarm ring to phone"),
    ):
        sp = sub.add_parser(pname, help=help_txt)
        sp.add_argument("--to", default="phone", help="Target mailbox (default: phone)")
        sp.add_argument("--from", dest="sender", help="Sender mailbox/name")
        sp.add_argument("--title", default="", help="Notification/alarm title")
        sp.add_argument("--key", default=None, help="Optional idempotency key")
        sp.add_argument("--json", action="store_true", help="Output raw JSON response")
        sp.add_argument("text", nargs="*", help="Alert body (or pipe via stdin)")
        sp.set_defaults(func=lambda a, c, r, pr=pname: cmd_quick_phone(pr, a, c, r))

    sp = sub.add_parser("inbox", help="Read messages in a mailbox")
    sp.add_argument("mailbox", nargs="?", default="*", help="Mailbox name, or '*' for all (default: *)")
    sp.add_argument("--unread", action="store_true", help="Show only unread (stored/handed_over) messages")
    sp.add_argument("--mark-read", action="store_true", help="Mark returned messages as read")
    sp.add_argument("--limit", type=int, default=30, help="Max messages to return (default: 30)")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_inbox)

    sp = sub.add_parser("mailboxes", help="List mailboxes, live listeners, and unread counts")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_mailboxes)

    sp = sub.add_parser("show", help="Show a single message by id")
    sp.add_argument("id", type=int, help="Numeric message ID")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_show)

    sp = sub.add_parser("ack", help="Acknowledge or mark messages read")
    sp.add_argument("ids", type=int, nargs="+", help="One or more numeric message IDs")
    sp.add_argument("--read-only", action="store_true", help="Mark as 'read' instead of 'acked'")
    sp.add_argument("--as", dest="as_name", help="Identity performing the ack")
    sp.set_defaults(func=cmd_ack)

    sp = sub.add_parser("claim", help="Atomically claim a message in a shared mailbox")
    sp.add_argument("id", type=int, help="Numeric message ID")
    sp.add_argument("--as", dest="as_name", required=True, help="Claimant identity")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_claim)

    sp = sub.add_parser(
        "wait",
        help="Block until a message arrives in mailbox(es)",
        description=(
            "Wait reactively for new message(s) on one or more mailboxes, print them, "
            "confirm delivery, and exit 0. Exit codes: 0=delivered, 2=reconnect timeout "
            "exceeded, 3=superseded by a newer waiter with the same --as (do not restart)."
        ),
    )
    sp.add_argument(
        "--mailbox",
        action="append",
        required=True,
        help="Mailbox to listen on; repeatable (e.g. --mailbox agy:kitchen-2bd4 --mailbox agy:kitchen)",
    )
    sp.add_argument(
        "--as",
        dest="as_name",
        help="Unique listener ID (e.g. agy-<conv_id[:8]>); a newer waiter with the same --as supersedes older ones cleanly (even across mailbox renames)",
    )
    sp.add_argument(
        "--desc",
        default="",
        help="Short human-readable task summary shown in the mobile/web UI (e.g. 'Meal prep & Knuspr groceries')",
    )
    sp.add_argument(
        "--poll-timeout",
        type=int,
        default=55,
        help="Single long-poll HTTP timeout in seconds, 5..120 (default: 55)",
    )
    sp.add_argument(
        "--reconnect-timeout",
        type=int,
        default=300,
        help="Seconds to retry on hub disconnect/502; 0=retry forever across sleep & restarts (default: 300)",
    )
    sp.add_argument("--json", action="store_true", help="Output messages as JSON array")
    sp.set_defaults(func=cmd_wait)

    sp = sub.add_parser("drain", help="Atomically drain stored (unclaimed) messages for mailbox(es)")
    sp.add_argument("--mailbox", action="append", required=True, help="Mailbox to drain (repeatable)")
    sp.add_argument("--as", dest="as_name", help="Identity draining the mailbox")
    sp.add_argument("--timeout", type=float, default=15.0, help="HTTP timeout in seconds (default: 15)")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_drain)

    sp = sub.add_parser("watch-daemon", help="Run local push-hint SSE watcher daemon")
    sp.add_argument("--as", dest="as_name", help="Watcher identity shown in hub logs")
    sp.add_argument("--read-timeout", type=float, default=25.0, help="SSE socket read timeout in seconds (default: 25)")
    sp.set_defaults(func=cmd_watch_daemon)

    sp = sub.add_parser("post", help="Post to a pub/sub channel")
    sp.add_argument("--channel", default="general", help="Channel name (default: general)")
    sp.add_argument("--from", dest="sender", help="Sender name")
    sp.add_argument("--key", default=None, help="Optional idempotency key")
    sp.add_argument("text", nargs="*", help="Post body (or pipe via stdin)")
    sp.set_defaults(func=cmd_post)

    sp = sub.add_parser("feed", help="Read posts from a channel")
    sp.add_argument("channel", nargs="?", default="general", help="Channel name (default: general)")
    sp.add_argument("--since", type=int, default=0, help="Only return posts with id > SINCE")
    sp.add_argument("--limit", type=int, default=30, help="Max posts to return (default: 30)")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_feed)

    sp = sub.add_parser("note", help="Shared searchable notes (subcommands: add, search)")
    nsub = sp.add_subparsers(dest="note_cmd", required=True)
    na = nsub.add_parser("add", help="Add a shared note")
    na.add_argument("--title", required=True, help="Note title")
    na.add_argument("--tag", default="note", help="Short category tag (default: note)")
    na.add_argument("--from", dest="sender", help="Author name")
    na.add_argument("text", nargs="*", help="Note body (or pipe via stdin)")
    na.set_defaults(func=cmd_note_add)

    ns = nsub.add_parser("search", help="Full-text search notes (omit query to list recent notes)")
    ns.add_argument("--tag", default="", help="Optional tag filter")
    ns.add_argument("--limit", type=int, default=20, help="Max notes to return (default: 20)")
    ns.add_argument("--json", action="store_true", help="Output raw JSON")
    ns.add_argument("query", nargs="*", help="Search words (omit to list latest notes)")
    ns.set_defaults(func=cmd_note_search)

    sp = sub.add_parser("status", help="Show hub status and active listener counts")
    sp.add_argument("--json", action="store_true", help="Output raw JSON")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("config", help="Write local 0600 msgbus client config")
    sp.add_argument("--url", help="Hub base URL")
    sp.add_argument("--token", help="Bearer auth token")
    sp.add_argument("--ssh-host", help="Fallback SSH host")
    sp.add_argument("--default-from", help="Default sender name")
    sp.set_defaults(func=cmd_config)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(raw)
    cfg = load_config()
    return args.func(args, cfg, raw)


if __name__ == "__main__":
    sys.exit(main())
