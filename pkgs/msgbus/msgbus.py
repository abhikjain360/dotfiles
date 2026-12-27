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
import json
import os
import shlex
import socket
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


def load_config() -> Dict[str, Any]:
    cfg: Dict[str, Any] = {}
    p = config_path()
    if p.exists():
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
    if not url and local_token_path().exists():
        port = os.environ.get("MSGBUS_PORT", "7780")
        url = f"http://127.0.0.1:{port}"
    if not token and local_token_path().exists():
        try:
            token = local_token_path().read_text(encoding="utf-8").strip()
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
    full_url = url + path
    headers = {"Accept": "application/json"}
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
        lines.append(f"Title: {m['title']}")
    lines.append(m.get("body", ""))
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
    print(f"{'MAILBOX':<24} {'LIVE':<22} {'UNREAD':<8} {'TOTAL':<8} LAST")
    for r in rows:
        listeners = r.get("listeners") or []
        live_s = ", ".join(listeners) if listeners else "-"
        if len(live_s) > 20:
            live_s = live_s[:17] + "..."
        print(
            f"{r['mailbox']:<24} {live_s:<22} {r['unread']:<8} {r['total']:<8} {r.get('last_at', '')}"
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


def cmd_wait(args: argparse.Namespace, cfg: Dict[str, Any], raw_argv: List[str]) -> int:
    # Two-phase push-wait matching wm wait semantics:
    #   exit 0: printed new messages and confirmed read
    #   exit 2: lost connection beyond reconnect window
    #   exit 3: superseded by a newer listener with the same --as name
    pairs: List[Tuple[str, str]] = [("mailbox", m) for m in args.mailbox]
    pairs.append(("confirm_later", "1"))
    pairs.append(("timeout", str(args.poll_timeout)))
    if args.as_name:
        pairs.append(("as", args.as_name))
    qs = urllib.parse.urlencode(pairs)

    deadline = time.monotonic() + args.reconnect_timeout
    first_err_at: Optional[float] = None

    while True:
        try:
            status, res = http_json(
                cfg,
                "GET",
                f"/api/wait?{qs}",
                timeout=args.poll_timeout + 15.0,
            )
            first_err_at = None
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
            raise SystemExit(f"msgbus wait: {exc}")
        except TransportError:
            now = time.monotonic()
            if first_err_at is None:
                first_err_at = now
                deadline = now + args.reconnect_timeout
            if now >= deadline:
                print(
                    "msgbus wait: connection to hub lost; restart listener",
                    file=sys.stderr,
                )
                return 2
            time.sleep(3.0)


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
        print(f"#{p['id']} [{p['sender']} @ {p['created_at']}]\n{p['body']}\n")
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
            f"{n['title']}\n{n['body']}\n"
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

    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cur, f, indent=2)
        f.write("\n")
    os.chmod(p, 0o600)
    redacted = dict(cur)
    if "token" in redacted and redacted["token"]:
        redacted["token"] = redacted["token"][:6] + "..."
    print(f"wrote {p} (0600): {json.dumps(redacted)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="msgbus", description="Personal message bus CLI.")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("send", help="Send a message to a mailbox")
    sp.add_argument("--to", required=True)
    sp.add_argument("--from", dest="sender")
    sp.add_argument("--priority", choices=("silent", "normal", "ping", "ring"), default="normal")
    sp.add_argument("--title", default="")
    sp.add_argument("--reply-to", type=int, default=None)
    sp.add_argument("--key", default=None)
    sp.add_argument("--json", action="store_true")
    sp.add_argument("text", nargs="*")
    sp.set_defaults(func=cmd_send)

    for pname, help_txt in (
        ("ping", "Send a push-notification ping to phone"),
        ("ring", "Send a full-screen alarm ring to phone"),
    ):
        sp = sub.add_parser(pname, help=help_txt)
        sp.add_argument("--to", default="phone")
        sp.add_argument("--from", dest="sender")
        sp.add_argument("--title", default="")
        sp.add_argument("--key", default=None)
        sp.add_argument("--json", action="store_true")
        sp.add_argument("text", nargs="*")
        sp.set_defaults(func=lambda a, c, r, pr=pname: cmd_quick_phone(pr, a, c, r))

    sp = sub.add_parser("inbox", help="Read messages in a mailbox")
    sp.add_argument("mailbox", nargs="?", default="*")
    sp.add_argument("--unread", action="store_true")
    sp.add_argument("--mark-read", action="store_true")
    sp.add_argument("--limit", type=int, default=30)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_inbox)

    sp = sub.add_parser("mailboxes", help="List mailboxes and unread counts")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_mailboxes)

    sp = sub.add_parser("show", help="Show a single message by id")
    sp.add_argument("id", type=int)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_show)

    sp = sub.add_parser("ack", help="Acknowledge or mark messages read")
    sp.add_argument("ids", type=int, nargs="+")
    sp.add_argument("--read-only", action="store_true")
    sp.add_argument("--as", dest="as_name")
    sp.set_defaults(func=cmd_ack)

    sp = sub.add_parser("claim", help="Atomically claim a message in a shared mailbox")
    sp.add_argument("id", type=int)
    sp.add_argument("--as", dest="as_name", required=True)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_claim)

    sp = sub.add_parser("wait", help="Block until a message arrives in mailbox(es)")
    sp.add_argument("--mailbox", action="append", required=True)
    sp.add_argument("--as", dest="as_name")
    sp.add_argument("--poll-timeout", type=int, default=55)
    sp.add_argument("--reconnect-timeout", type=int, default=300)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_wait)

    sp = sub.add_parser("post", help="Post to a pub/sub channel")
    sp.add_argument("--channel", default="general")
    sp.add_argument("--from", dest="sender")
    sp.add_argument("--key", default=None)
    sp.add_argument("text", nargs="*")
    sp.set_defaults(func=cmd_post)

    sp = sub.add_parser("feed", help="Read posts from a channel")
    sp.add_argument("channel", nargs="?", default="general")
    sp.add_argument("--since", type=int, default=0)
    sp.add_argument("--limit", type=int, default=30)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_feed)

    sp = sub.add_parser("note", help="Shared searchable notes")
    nsub = sp.add_subparsers(dest="note_cmd", required=True)
    na = nsub.add_parser("add", help="Add a note")
    na.add_argument("--title", required=True)
    na.add_argument("--tag", default="note")
    na.add_argument("--from", dest="sender")
    na.add_argument("text", nargs="*")
    na.set_defaults(func=cmd_note_add)

    ns = nsub.add_parser("search", help="Full-text search notes")
    ns.add_argument("--tag", default="")
    ns.add_argument("--limit", type=int, default=20)
    ns.add_argument("--json", action="store_true")
    ns.add_argument("query", nargs="*")
    ns.set_defaults(func=cmd_note_search)

    sp = sub.add_parser("status", help="Show hub status")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("config", help="Write local 0600 msgbus client config")
    sp.add_argument("--url")
    sp.add_argument("--token")
    sp.add_argument("--ssh-host")
    sp.add_argument("--default-from")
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
