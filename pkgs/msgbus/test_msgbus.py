#!/usr/bin/env python3
"""End-to-end tests for msgbusd + msgbus CLI (mailboxes, SSE, wait, claim, notes)."""

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DAEMON = ROOT / "msgbusd.mjs"
CLI = ROOT / "msgbus.py"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class MsgbusTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="msgbus-test-")
        self.data_dir = Path(self.td.name) / "data"
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        env = dict(os.environ)
        env["MSGBUS_DATA_DIR"] = str(self.data_dir)
        env["MSGBUS_PORT"] = str(self.port)
        env["MSGBUS_HOST"] = "127.0.0.1"
        self.proc = subprocess.Popen(
            ["node", str(DAEMON)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{self.url}/health", timeout=0.5) as r:
                    if r.status == 200:
                        break
            except OSError:
                time.sleep(0.1)
        else:
            out, err = self.proc.communicate(timeout=2)
            self.fail(f"msgbusd failed to start:\n{out}\n{err}")

        self.token_path = self.data_dir / "token"
        self.token = self.token_path.read_text(encoding="utf-8").strip()
        self.cli_env = dict(os.environ)
        self.cli_env["MSGBUS_URL"] = self.url
        self.cli_env["MSGBUS_TOKEN"] = self.token
        self.cli_env["MSGBUS_NO_SSH_FALLBACK"] = "1"
        self.cli_env["XDG_CONFIG_HOME"] = str(Path(self.td.name) / "cfg")

    def tearDown(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=2)
        if self.proc.stdout:
            self.proc.stdout.close()
        if self.proc.stderr:
            self.proc.stderr.close()
        self.td.cleanup()

    def cli(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        r = subprocess.run(
            [sys.executable, str(CLI), *args],
            env=self.cli_env,
            capture_output=True,
            text=True,
        )
        if check and r.returncode != 0:
            self.fail(f"msgbus {args} failed ({r.returncode}):\n{r.stdout}\n{r.stderr}")
        return r

    def test_auth_and_ui_and_perms(self) -> None:
        self.assertEqual(stat.S_IMODE(self.data_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.token_path.stat().st_mode), 0o600)

        # Unauthenticated /api/* must return 401.
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(f"{self.url}/api/status", timeout=2)
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        # Root UI returns HTML with security headers and never embeds token.
        with urllib.request.urlopen(f"{self.url}/", timeout=2) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("X-Frame-Options"), "DENY")
            html = r.read().decode("utf-8")
            self.assertIn("<title>msgbus</title>", html)
            self.assertNotIn(self.token, html)

    def test_send_idempotency_claim_ack_channels_notes(self) -> None:
        r1 = json.loads(
            self.cli(
                "send", "--to", "phone", "--from", "agy:sec", "--priority", "ring",
                "--title", "CVE Alert", "--key", "idem-1", "--json", "Patch macOS now",
            ).stdout
        )
        r2 = json.loads(
            self.cli(
                "send", "--to", "phone", "--from", "agy:sec", "--priority", "ring",
                "--title", "CVE Alert", "--key", "idem-1", "--json", "Patch macOS now",
            ).stdout
        )
        self.assertFalse(r1["duplicate"])
        self.assertTrue(r2["duplicate"])
        self.assertEqual(r1["message"]["id"], r2["message"]["id"])
        mid = r1["message"]["id"]

        # Claim contention: first succeeds, second fails with rc=1.
        c1 = self.cli("claim", str(mid), "--as", "session-a", check=False)
        c2 = self.cli("claim", str(mid), "--as", "session-b", check=False)
        self.assertEqual(c1.returncode, 0)
        self.assertEqual(c2.returncode, 1)

        # Ack message.
        self.cli("ack", str(mid), "--as", "phone")
        shown = json.loads(self.cli("show", str(mid), "--json").stdout)
        self.assertEqual(shown["message"]["state"], "acked")

        # Channels & FTS5 notes.
        self.cli("post", "--channel", "jobs", "--from", "bgjob", "build green")
        feed = json.loads(self.cli("feed", "jobs", "--json").stdout)
        self.assertEqual(len(feed["posts"]), 1)
        self.assertEqual(feed["posts"][0]["body"], "build green")

        self.cli("note", "add", "--title", "Podman tip", "--tag", "infra", "Use netns bridge")
        notes = json.loads(self.cli("note", "search", "bridge", "--json").stdout)
        self.assertEqual(len(notes["notes"]), 1)
        self.assertEqual(notes["notes"][0]["title"], "Podman tip")

    def test_wait_push_and_supersede(self) -> None:
        # Start waiter 1 on agy:test as listener-1.
        w1 = subprocess.Popen(
            [sys.executable, str(CLI), "wait", "--mailbox", "agy:test", "--as", "listener-1", "--json"],
            env=self.cli_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.3)

        # Start waiter 2 with same --as -> must supersede waiter 1 (exit 3).
        w2 = subprocess.Popen(
            [sys.executable, str(CLI), "wait", "--mailbox", "agy:test", "--as", "listener-1", "--json"],
            env=self.cli_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            w1.communicate(timeout=4)
            self.assertEqual(w1.returncode, 3)

            # Send a message -> waiter 2 wakes immediately with rc=0 and confirms read.
            self.cli("send", "--to", "agy:test", "--from", "human", "wake up now")
            out2, err2 = w2.communicate(timeout=4)
            self.assertEqual(w2.returncode, 0, err2)
            msgs = json.loads(out2)
            self.assertEqual(len(msgs), 1)
            self.assertEqual(msgs[0]["body"], "wake up now")

            # Verify it was confirmed read on the server.
            shown = json.loads(self.cli("show", str(msgs[0]["id"]), "--json").stdout)
            self.assertEqual(shown["message"]["state"], "read")
        finally:
            for proc in (w1, w2):
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_sse_live_and_last_event_id_replay(self) -> None:
        # Send one message before connecting SSE, one after.
        m1 = json.loads(
            self.cli("ping", "--from", "mac", "--title", "T1", "--json", "first").stdout
        )["message"]
        m2 = json.loads(
            self.cli("ring", "--from", "mac", "--title", "T2", "--json", "second").stdout
        )["message"]

        # Connect SSE with Last-Event-ID = m1.id -> should replay m2 and then receive m3 live!
        received = []
        ready = threading.Event()

        def reader() -> None:
            req = urllib.request.Request(
                f"{self.url}/api/events?mailbox=phone",
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Last-Event-ID": str(m1["id"]),
                },
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                event_name = None
                for raw_line in resp:
                    line = raw_line.decode("utf-8").rstrip("\r\n")
                    if line.startswith("event:"):
                        event_name = line.split(":", 1)[1].strip()
                    elif line.startswith("data:"):
                        data = json.loads(line.split(":", 1)[1].strip())
                        if event_name == "connected":
                            ready.set()
                        elif event_name == "message":
                            received.append(data)
                            if len(received) >= 2:
                                return

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        self.assertTrue(ready.wait(timeout=3))
        m3 = json.loads(
            self.cli("ping", "--from", "mac", "--title", "T3", "--json", "third").stdout
        )["message"]
        t.join(timeout=4)
        self.assertEqual([m["id"] for m in received], [m2["id"], m3["id"]])
        self.assertEqual(received[0]["priority"], "ring")
        self.assertEqual(received[1]["priority"], "ping")

    def test_live_mailboxes_include_active_waiters(self) -> None:
        w = subprocess.Popen(
            [sys.executable, str(CLI), "wait", "--mailbox", "agy:fresh-live", "--as", "agent-1"],
            env=self.cli_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            time.sleep(0.35)
            mbs = json.loads(self.cli("mailboxes", "--json").stdout)["mailboxes"]
            rec = [m for m in mbs if m["mailbox"] == "agy:fresh-live"]
            self.assertEqual(len(rec), 1)
            self.assertEqual(rec[0]["live"], 1)
            self.assertIn("agent-1 (wait)", rec[0]["listeners"])
        finally:
            w.terminate()
            w.wait(timeout=4)
            if w.stdout:
                w.stdout.close()
            if w.stderr:
                w.stderr.close()


if __name__ == "__main__":
    unittest.main()
