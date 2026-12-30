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
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DAEMON = ROOT / "msgbusd.mjs"
CLI = ROOT / "msgbus.py"
AGY_HOOK = Path.home() / ".gemini" / "config" / "hooks" / "msgbus-hook.py"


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
        self.proc = self._start_daemon()

        self.token_path = self.data_dir / "token"
        self.token = self.token_path.read_text(encoding="utf-8").strip()
        self.cli_env = dict(os.environ)
        self.cli_env["MSGBUS_URL"] = self.url
        self.cli_env["MSGBUS_TOKEN"] = self.token
        self.cli_env["MSGBUS_NO_SSH_FALLBACK"] = "1"
        self.cli_env["XDG_CONFIG_HOME"] = str(Path(self.td.name) / "cfg")
        self.watch_dir = Path(self.td.name) / "watch"
        self.cli_env["MSGBUS_WATCH_DIR"] = str(self.watch_dir)

    def _start_daemon(self, extra_env: dict = None) -> subprocess.Popen:
        env = dict(os.environ)
        env["MSGBUS_DATA_DIR"] = str(self.data_dir)
        env["MSGBUS_PORT"] = str(self.port)
        env["MSGBUS_HOST"] = "127.0.0.1"
        env["MSGBUS_HANDED_OVER_TTL_MS"] = "400"
        env["MSGBUS_REAP_INTERVAL_MS"] = "100"
        if extra_env:
            env.update(extra_env)
        proc = subprocess.Popen(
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
                        return proc
            except OSError:
                time.sleep(0.05)
        out, err = proc.communicate(timeout=2)
        self.fail(f"msgbusd failed to start:\n{out}\n{err}")

    def _stop_proc(self, proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()

    def tearDown(self) -> None:
        self._stop_proc(self.proc)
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
            self._stop_proc(w)

    def test_drain_atomic_disjoint_from_handed_over_and_reaper(self) -> None:
        # Send m1, fetch it via confirm_later=1 (leaves it in handed_over without acking).
        m1 = json.loads(
            self.cli("send", "--to", "agy:race", "--from", "human", "--json", "first").stdout
        )["message"]
        req = urllib.request.Request(
            f"{self.url}/api/wait?mailbox=agy%3Arace&confirm_later=1&timeout=5&as=w1",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            handed = json.loads(resp.read().decode("utf-8"))["messages"]
        self.assertEqual([m["id"] for m in handed], [m1["id"]])
        self.assertEqual(handed[0]["state"], "handed_over")

        # Send m2 while m1 is handed_over. Atomic drain must ONLY take m2 (never m1!).
        m2 = json.loads(
            self.cli("send", "--to", "agy:race", "--from", "human", "--json", "second").stdout
        )["message"]
        drained = json.loads(
            self.cli("drain", "--mailbox", "agy:race", "--as", "hook", "--json").stdout
        )
        self.assertEqual([m["id"] for m in drained["messages"]], [m2["id"]])
        self.assertEqual(drained["remaining_stored"]["agy:race"], 0)

        # m1 is still unconfirmed (handed_over); reaper TTL=400ms must move it back to stored!
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            st = json.loads(self.cli("show", str(m1["id"]), "--json").stdout)["message"]["state"]
            if st == "stored":
                break
            time.sleep(0.05)
        else:
            self.fail("handed_over message was not reaped back to stored")

        # Now drain picks up the reaped m1 cleanly.
        drained2 = json.loads(
            self.cli("drain", "--mailbox", "agy:race", "--as", "hook", "--json").stdout
        )
        self.assertEqual([m["id"] for m in drained2["messages"]], [m1["id"]])

    def test_watch_daemon_push_hints_and_reconnect(self) -> None:
        mb = "agy:watch-test"
        dirty_file = self.watch_dir / "dirty" / urllib.parse.quote(mb, safe="-_.")
        healthy_file = self.watch_dir / "healthy"

        # Queue m1 BEFORE watcher connects -> unread_snapshot must mark dirty immediately.
        m1 = json.loads(
            self.cli("send", "--to", mb, "--from", "human", "--json", "before connect").stdout
        )["message"]

        wd = subprocess.Popen(
            [sys.executable, str(CLI), "watch-daemon", "--read-timeout", "3"],
            env=self.cli_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if healthy_file.exists() and dirty_file.exists():
                    break
                time.sleep(0.05)
            else:
                self.fail("watch-daemon did not create healthy + dirty from unread_snapshot")

            # Drain m1 -> SSE ack(remaining=0) clears dirty automatically!
            self.cli("drain", "--mailbox", mb, "--json")
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if not dirty_file.exists():
                    break
                time.sleep(0.05)
            else:
                self.fail("dirty flag was not cleared after drain")

            # Send m2 and m3; ack only m2 -> remaining_stored=1 keeps dirty set!
            m2 = json.loads(
                self.cli("send", "--to", mb, "--from", "human", "--json", "m2").stdout
            )["message"]
            m3 = json.loads(
                self.cli("send", "--to", mb, "--from", "human", "--json", "m3").stdout
            )["message"]
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if dirty_file.exists():
                    break
                time.sleep(0.05)
            self.assertTrue(dirty_file.exists())

            self.cli("ack", str(m2["id"]), "--as", "tester")
            time.sleep(0.25)
            self.assertTrue(dirty_file.exists(), "dirty cleared even though m3 is still stored")

            # Restart msgbusd -> watcher clears healthy, reconnects, and restores dirty for m3!
            self._stop_proc(self.proc)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if not healthy_file.exists():
                    break
                time.sleep(0.05)
            self.assertFalse(healthy_file.exists(), "healthy not cleared on hub disconnect")

            self.proc = self._start_daemon()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if healthy_file.exists() and dirty_file.exists():
                    break
                time.sleep(0.05)
            else:
                self.fail("watch-daemon failed to reconnect and restore dirty state")
            self.assertEqual(m1["recipient"], mb)
            self.assertEqual(m3["recipient"], mb)

            # SIGTERM while blocked in SSE readline() must unwind cleanly (exit 0, no traceback).
            wd.terminate()
            _out, err = wd.communicate(timeout=4)
            self.assertEqual(wd.returncode, 0, f"watch-daemon exited {wd.returncode}:\n{err}")
            self.assertEqual(err.strip(), "", f"unexpected stderr on SIGTERM:\n{err}")
            self.assertFalse(healthy_file.exists(), "healthy file left behind after SIGTERM")
            self.assertFalse((self.watch_dir / "watch.pid").exists(), "watch.pid left behind after SIGTERM")
        finally:
            self._stop_proc(wd)

    def test_agy_hooks_end_to_end(self) -> None:
        if not AGY_HOOK.exists():
            self.skipTest("agy hook not installed")

        def run_hook(event: str, payload: dict) -> dict:
            r = subprocess.run(
                [sys.executable, str(AGY_HOOK), "--event", event],
                input=json.dumps(payload),
                env=self.cli_env,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout)

        # 1. Strictly dormant inside ~/work on all events.
        work_payload = {
            "conversationId": "abcd1234-0000-0000-0000-000000000000",
            "cwd": str(Path.home() / "work" / "repo"),
            "workspacePaths": [str(Path.home() / "work" / "repo")],
            "terminationReason": "NO_TOOL_CALL",
        }
        for ev in ("SessionStart", "PreInvocation", "Stop"):
            self.assertEqual(run_hook(ev, work_payload), {})

        # Start watch-daemon so hooks run on the push-hint happy path.
        wd = subprocess.Popen(
            [sys.executable, str(CLI), "watch-daemon", "--read-timeout", "5"],
            env=self.cli_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        wait_proc = None
        try:
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if (self.watch_dir / "healthy").exists():
                    break
                time.sleep(0.05)
            self.assertTrue((self.watch_dir / "healthy").exists())

            base = {
                "conversationId": "deadbeef-1111-2222-3333-444444444444",
                "cwd": "/tmp/demo-proj",
                "workspacePaths": ["/tmp/demo-proj"],
            }
            mb = "agy:demo-proj-dead"
            task_mb = "agy:kitchen-dead"
            listener_as = "agy-deadbeef"

            # 2. SessionStart injects short id, --as, --desc, IsDaemon: false, and --reconnect-timeout 0.
            ss = run_hook("SessionStart", base)
            text = ss["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn(listener_as, text)
            self.assertIn("--reconnect-timeout 0", text)
            self.assertIn("IsDaemon: false", text)
            self.assertIn("--desc", text)

            # 3. Clean PreInvocation returns {} with zero unread.
            self.assertEqual(run_hook("PreInvocation", base), {})

            # 4. Send message while busy -> watch-daemon dirties -> PreInvocation injects!
            self.cli("send", "--to", mb, "--from", "phone", "mid-turn ping")
            dirty_file = self.watch_dir / "dirty" / urllib.parse.quote(mb, safe="-_.")
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if dirty_file.exists():
                    break
                time.sleep(0.05)
            pi = run_hook("PreInvocation", base)
            self.assertIn("mid-turn ping", pi["injectSteps"][0]["systemMessage"]["systemMessage"])
            # Second PreInvocation must NOT double-deliver.
            self.assertEqual(run_hook("PreInvocation", base), {})

            # 5. Stop with USER_CANCELED never blocks.
            self.assertEqual(
                run_hook("Stop", {**base, "terminationReason": "USER_CANCELED", "continuationActive": False}),
                {},
            )

            # 6. Stop with NO_TOOL_CALL and no listener forces continuation.
            st1 = run_hook("Stop", {**base, "terminationReason": "NO_TOOL_CALL", "continuationActive": False})
            self.assertEqual(st1.get("decision"), "continue")
            self.assertIn(listener_as, st1.get("reason", ""))

            # 7. Stop with continuationActive=True allows stop (bounded, never loops).
            st2 = run_hook("Stop", {**base, "terminationReason": "NO_TOOL_CALL", "continuationActive": True})
            self.assertEqual(st2, {})

            # 8. Stop with unread message hands it over via continue.
            self.cli("send", "--to", mb, "--from", "phone", "last second msg")
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if dirty_file.exists():
                    break
                time.sleep(0.05)
            st3 = run_hook("Stop", {**base, "terminationReason": "NO_TOOL_CALL", "continuationActive": False})
            self.assertEqual(st3.get("decision"), "continue")
            self.assertIn("last second msg", st3.get("reason", ""))

            # 9. Agent starts msgbus wait with a TASK-DESCRIPTIVE mailbox + --desc (different from cwd slug).
            wait_proc = subprocess.Popen(
                [
                    sys.executable, str(CLI), "wait",
                    "--mailbox", task_mb, "--as", listener_as,
                    "--desc", "Meal prep & groceries", "--reconnect-timeout", "0",
                ],
                env=self.cli_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            time.sleep(0.35)
            # Hub summary shows the task mailbox LIVE with its description!
            mbs = json.loads(self.cli("mailboxes", "--json").stdout)["mailboxes"]
            rec = [m for m in mbs if m["mailbox"] == task_mb]
            self.assertEqual(len(rec), 1)
            self.assertEqual(rec[0]["live"], 1)
            self.assertEqual(rec[0]["desc"], "Meal prep & groceries")

            # Clean Stop returns {} with live task-named listener.
            self.assertEqual(
                run_hook("Stop", {**base, "terminationReason": "NO_TOOL_CALL", "continuationActive": False}),
                {},
            )

            # 10. Stop listener -> Stop hook remembers task_mb & --desc in re-arm prompt,
            #     and PreInvocation catches mid-turn messages sent to task_mb!
            self._stop_proc(wait_proc)
            wait_proc = None
            st_rearm = run_hook("Stop", {**base, "terminationReason": "NO_TOOL_CALL", "continuationActive": False})
            self.assertEqual(st_rearm.get("decision"), "continue")
            self.assertIn(task_mb, st_rearm.get("reason", ""))
            self.assertIn("Meal prep & groceries", st_rearm.get("reason", ""))

            self.cli("send", "--to", task_mb, "--from", "human", "buy skyr")
            task_dirty = self.watch_dir / "dirty" / urllib.parse.quote(task_mb, safe="-_.")
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if task_dirty.exists():
                    break
                time.sleep(0.05)
            pi_task = run_hook("PreInvocation", base)
            self.assertIn("buy skyr", pi_task["injectSteps"][0]["systemMessage"]["systemMessage"])
            self.assertIn(f"--from {task_mb}", pi_task["injectSteps"][0]["systemMessage"]["systemMessage"])
        finally:
            if wait_proc is not None:
                self._stop_proc(wait_proc)
            self._stop_proc(wd)

    def test_rename_supersede_two_way_participant_and_search(self) -> None:
        # Start listener on generic name, then rename in-place using same --as.
        w1 = subprocess.Popen(
            [sys.executable, str(CLI), "wait", "--mailbox", "agy:home-1234", "--as", "agy-12345678"],
            env=self.cli_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.3)
        w2 = subprocess.Popen(
            [
                sys.executable, str(CLI), "wait",
                "--mailbox", "agy:recipes-1234", "--as", "agy-12345678",
                "--desc", "Dinner recipes",
            ],
            env=self.cli_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            w1.communicate(timeout=4)
            self.assertEqual(w1.returncode, 3, "in-place rename must supersede old waiter")
            time.sleep(0.2)
            mbs = json.loads(self.cli("mailboxes", "--json").stdout)["mailboxes"]
            by_name = {m["mailbox"]: m for m in mbs}
            self.assertNotIn("agy:home-1234", by_name)
            self.assertEqual(by_name["agy:recipes-1234"]["live"], 1)
            self.assertEqual(by_name["agy:recipes-1234"]["desc"], "Dinner recipes")
        finally:
            for p in (w1, w2):
                self._stop_proc(p)

        # Two-way ?participant= query + ?q= search + ?priority= filter + last_preview.
        self.cli("send", "--to", "agy:chef", "--from", "human", "--priority", "normal", "Make pasta")
        self.cli("send", "--to", "human", "--from", "agy:chef", "--priority", "ping", "--title", "Dinner", "Pasta is ready")
        self.cli("send", "--to", "agy:other", "--from", "human", "Unrelated note")

        def api_get(path: str) -> dict:
            req = urllib.request.Request(
                f"{self.url}{path}", headers={"Authorization": f"Bearer {self.token}"}
            )
            with urllib.request.urlopen(req, timeout=3) as r:
                return json.loads(r.read().decode("utf-8"))

        chat = api_get("/api/inbox?participant=agy%3Achef")["messages"]
        self.assertEqual([m["body"] for m in chat], ["Make pasta", "Pasta is ready"])

        searched = api_get("/api/inbox?participant=agy%3Achef&q=ready")["messages"]
        self.assertEqual([m["body"] for m in searched], ["Pasta is ready"])

        alerts = api_get("/api/inbox?mailbox=*&priority=ping,ring")["messages"]
        self.assertEqual([m["body"] for m in alerts], ["Pasta is ready"])

        summary = {m["mailbox"]: m for m in api_get("/api/mailboxes")["mailboxes"]}
        self.assertIn("Dinner", summary["agy:chef"]["last_preview"])

        # Help text must document flags cleanly so agents never need to inspect source.
        help_out = " ".join(self.cli("wait", "--help").stdout.split())
        self.assertIn("repeatable", help_out)
        self.assertIn("--desc", help_out)
        self.assertIn("retry forever", help_out)

    def test_review_fixes_and_threads_inbox_api(self) -> None:
        def api_req(method: str, path: str, raw_body: bytes = None):
            req = urllib.request.Request(
                f"{self.url}{path}",
                data=raw_body,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    **({"Content-Type": "application/json"} if raw_body is not None else {}),
                },
                method=method,
            )
            try:
                with urllib.request.urlopen(req, timeout=3) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                raw = exc.read()
                exc.close()
                return exc.code, json.loads(raw.decode("utf-8")) if raw else {}

        # 1. Item 10: readJsonBody rejects null / array / scalar with 400 (never 500).
        for bad in (b"null", b"[]", b"123", b'"str"'):
            code, _ = api_req("POST", "/api/send", bad)
            self.assertEqual(code, 400, f"expected 400 for body {bad!r}, got {code}")

        # 2. Item 11: idempotency duplicate returns identical narrow shape + rejects mismatch (409).
        c1, r1 = api_req(
            "POST", "/api/send",
            json.dumps({"from": "human", "to": "agy:idem", "body": "hi", "key": "k-shape"}).encode(),
        )
        c2, r2 = api_req(
            "POST", "/api/send",
            json.dumps({"from": "human", "to": "agy:idem", "body": "hi", "key": "k-shape"}).encode(),
        )
        self.assertEqual((c1, c2), (200, 200))
        self.assertEqual(set(r1["message"].keys()), set(r2["message"].keys()))
        self.assertNotIn("idempotency_key", r2["message"])
        c_mis, _ = api_req(
            "POST", "/api/send",
            json.dumps({"from": "human", "to": "agy:other", "body": "hi", "key": "k-shape"}).encode(),
        )
        self.assertEqual(c_mis, 409)

        # Post idempotency shape + mismatch too.
        cp1, rp1 = api_req(
            "POST", "/api/post",
            json.dumps({"channel": "ops", "from": "human", "body": "ok", "key": "p-shape"}).encode(),
        )
        cp2, rp2 = api_req(
            "POST", "/api/post",
            json.dumps({"channel": "ops", "from": "human", "body": "ok", "key": "p-shape"}).encode(),
        )
        self.assertEqual((cp1, cp2), (200, 200))
        self.assertEqual(set(rp1["post"].keys()), set(rp2["post"].keys()))
        cp_mis, _ = api_req(
            "POST", "/api/post",
            json.dumps({"channel": "other", "from": "human", "body": "ok", "key": "p-shape"}).encode(),
        )
        self.assertEqual(cp_mis, 409)

        # 3. Item 7: /api/wait WITHOUT confirm_later=1 emits SSE ack so watch-daemon clears dirty.
        mb_direct = "agy:direct-wait"
        dirty_file = self.watch_dir / "dirty" / urllib.parse.quote(mb_direct, safe="-_.")
        wd = subprocess.Popen(
            [sys.executable, str(CLI), "watch-daemon", "--read-timeout", "3"],
            env=self.cli_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and not (self.watch_dir / "healthy").exists():
                time.sleep(0.05)
            self.cli("send", "--to", mb_direct, "--from", "human", "direct read test")
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not dirty_file.exists():
                time.sleep(0.05)
            self.assertTrue(dirty_file.exists())

            code, wres = api_req("GET", f"/api/wait?mailbox={urllib.parse.quote(mb_direct)}&timeout=5")
            self.assertEqual(code, 200)
            self.assertEqual(wres["messages"][0]["state"], "read")
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and dirty_file.exists():
                time.sleep(0.05)
            self.assertFalse(dirty_file.exists(), "dirty flag stuck after direct-read /api/wait")
        finally:
            self._stop_proc(wd)

        # 4. Item 15: /api/inbox?participant=X&mark_read=1 must NOT mark outbound messages to others read.
        m_in = json.loads(
            self.cli("send", "--to", "agy:scope", "--from", "human", "--json", "to agent").stdout
        )["message"]
        m_out = json.loads(
            self.cli("send", "--to", "human", "--from", "agy:scope", "--json", "from agent").stdout
        )["message"]
        code, _ = api_req("GET", "/api/inbox?participant=agy%3Ascope&mark_read=1")
        self.assertEqual(code, 200)
        self.assertEqual(
            json.loads(self.cli("show", str(m_in["id"]), "--json").stdout)["message"]["state"],
            "read",
        )
        self.assertEqual(
            json.loads(self.cli("show", str(m_out["id"]), "--json").stdout)["message"]["state"],
            "stored",
        )

        # 5. Canonical 1:1 /api/threads + pair-scoped /api/inbox?a=...&b=... + multi-mailbox inbox.
        self.cli("send", "--to", "agy:alpha", "--from", "human", "hello alpha")
        self.cli("send", "--to", "human", "--from", "agy:alpha", "reply on human")
        self.cli("ping", "--from", "agy:alpha", "--title", "Alert", "ping on phone")
        self.cli("send", "--to", "agy:alpha", "--from", "opencode", "peer review note")

        code, th_data = api_req("GET", "/api/threads?me=human&me=phone")
        self.assertEqual(code, 200)
        by_id = {t["id"]: t for t in th_data["threads"]}
        self.assertNotIn("dm:human", by_id)
        self.assertNotIn("dm:phone", by_id)
        self.assertIn("dm:agy:alpha", by_id)
        self.assertEqual(by_id["dm:agy:alpha"]["total"], 3)
        self.assertEqual(by_id["dm:agy:alpha"]["unread"], 2)
        self.assertEqual(by_id["dm:agy:alpha"]["peer_unread"], 1)
        self.assertIn("pair:agy:alpha|opencode", by_id)
        self.assertEqual(by_id["pair:agy:alpha|opencode"]["kind"], "peer")
        self.assertEqual(by_id["pair:agy:alpha|opencode"]["total"], 1)

        # Pair query returns strictly the 3 messages between me={human,phone} and agy:alpha.
        code, pair_res = api_req("GET", "/api/inbox?a=human&a=phone&b=agy%3Aalpha&mark_read=1")
        self.assertEqual(code, 200)
        self.assertEqual(len(pair_res["messages"]), 3)
        # Mark-read on pair query only marked messages addressed to human/phone, leaving human->agy:alpha stored!
        code, th_after = api_req("GET", "/api/threads?me=human&me=phone")
        by_id2 = {t["id"]: t for t in th_after["threads"]}
        self.assertEqual(by_id2["dm:agy:alpha"]["unread"], 0)
        self.assertEqual(by_id2["dm:agy:alpha"]["peer_unread"], 1)

        # 6. Item 8: msgbus config prints no token characters and atomically writes 0600.
        cfg_file = Path(self.cli_env["XDG_CONFIG_HOME"]) / "msgbus" / "config.json"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text("{}\n", encoding="utf-8")
        os.chmod(cfg_file, 0o644)
        secret_tok = "abcdef1234567890fedcba0987654321"
        r_cfg = self.cli("config", "--url", "https://hub.example", "--token", secret_tok)
        self.assertNotIn("abcdef", r_cfg.stdout)
        self.assertIn("<redacted>", r_cfg.stdout)
        self.assertEqual(stat.S_IMODE(cfg_file.stat().st_mode), 0o600)

        # 7. Item 12: refuse non-loopback http:// with token + warn on loose config perms.
        bad_env = dict(self.cli_env)
        bad_env["MSGBUS_URL"] = "http://10.0.0.5:7780"
        bad_env["MSGBUS_TOKEN"] = secret_tok
        r_http = subprocess.run(
            [sys.executable, str(CLI), "status"],
            env=bad_env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(r_http.returncode, 0)
        self.assertIn("plain http://", r_http.stderr)

        os.chmod(cfg_file, 0o644)
        r_loose = self.cli("status")
        self.assertIn("loose permissions", r_loose.stderr)
        os.chmod(cfg_file, 0o600)

        # 8. Item 14: watch-daemon logs HTTP 401 to stderr.
        bad_tok_env = dict(self.cli_env)
        bad_tok_env["MSGBUS_TOKEN"] = "wrong-token-value-1234567890"
        wd_bad = subprocess.Popen(
            [sys.executable, str(CLI), "watch-daemon", "--read-timeout", "2"],
            env=bad_tok_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            time.sleep(0.5)
            wd_bad.terminate()
            _, err_bad = wd_bad.communicate(timeout=4)
            self.assertIn("HTTP 401", err_bad)
            self.assertIn("check token/auth", err_bad)
        finally:
            self._stop_proc(wd_bad)

        # 9. Items 9 & 13: SSH fallback forwards --json; TTY sanitizer strips ANSI/OSC escapes.
        import importlib.util
        spec = importlib.util.spec_from_file_location("msgbus_mod", CLI)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        self.assertEqual(
            mod.sanitize_for_tty("\x1b]0;pwn\x07\x1b[31mhello\x1b[0m\x00\n\tworld", force=True),
            "hello\n\tworld",
        )
        captured = {}
        orig_http = mod.http_json
        orig_ssh = mod.run_via_ssh
        orig_no_ssh = os.environ.pop("MSGBUS_NO_SSH_FALLBACK", None)
        try:
            def _fail_http(*_a, **_kw):
                raise mod.TransportError("down")
            def _fake_ssh(_cfg, argv, stdin_text=None):
                captured["argv"] = argv
                captured["stdin"] = stdin_text
                return 0
            mod.http_json = _fail_http
            mod.run_via_ssh = _fake_ssh
            ns = mod.build_parser().parse_args(["send", "--to", "phone", "--json", "hi"])
            rc = mod.cmd_send(ns, {"url": self.url, "token": self.token, "ssh_host": "hub", "default_from": "mac"}, [])
            self.assertEqual(rc, 0)
            self.assertIn("--json", captured["argv"])
        finally:
            mod.http_json = orig_http
            mod.run_via_ssh = orig_ssh
            if orig_no_ssh is not None:
                os.environ["MSGBUS_NO_SSH_FALLBACK"] = orig_no_ssh

    def test_round2_inbox_guards_and_ui_logic(self) -> None:
        def api_req(method: str, path: str):
            req = urllib.request.Request(
                f"{self.url}{path}",
                headers={"Authorization": f"Bearer {self.token}"},
                method=method,
            )
            try:
                with urllib.request.urlopen(req, timeout=3) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                raw = exc.read()
                exc.close()
                return exc.code, json.loads(raw.decode("utf-8")) if raw else {}

        # Seed outbound (human -> agy:alpha), inbound (agy:alpha -> human/phone), and peer msgs.
        m_out = json.loads(
            self.cli("send", "--to", "agy:alpha", "--from", "human", "--json", "outbound queued").stdout
        )["message"]
        m_in_h = json.loads(
            self.cli("send", "--to", "human", "--from", "agy:alpha", "--json", "inbound human").stdout
        )["message"]
        m_in_p = json.loads(
            self.cli("ping", "--from", "agy:alpha", "--json", "inbound phone").stdout
        )["message"]
        m_p1 = json.loads(
            self.cli("send", "--to", "agy:beta", "--from", "opencode", "--json", "peer 1").stdout
        )["message"]
        m_p2 = json.loads(
            self.cli("send", "--to", "opencode", "--from", "agy:beta", "--json", "peer 2").stdout
        )["message"]

        # 1. Pair unread scoping (default & unread_for=a exclude outbound queued messages).
        c, d_def = api_req("GET", "/api/inbox?a=human&a=phone&b=agy%3Aalpha&unread=1")
        self.assertEqual(c, 200)
        self.assertEqual([m["id"] for m in d_def["messages"]], [m_in_h["id"], m_in_p["id"]])

        c, d_a = api_req("GET", "/api/inbox?a=human&a=phone&b=agy%3Aalpha&unread=1&unread_for=a")
        self.assertEqual(c, 200)
        self.assertEqual([m["id"] for m in d_a["messages"]], [m_in_h["id"], m_in_p["id"]])

        c, d_b = api_req("GET", "/api/inbox?a=human&a=phone&b=agy%3Aalpha&unread=1&unread_for=b")
        self.assertEqual(c, 200)
        self.assertEqual([m["id"] for m in d_b["messages"]], [m_out["id"]])

        c, d_any = api_req("GET", "/api/inbox?a=human&a=phone&b=agy%3Aalpha&unread=1&unread_for=any")
        self.assertEqual(c, 200)
        self.assertEqual(
            [m["id"] for m in d_any["messages"]],
            [m_out["id"], m_in_h["id"], m_in_p["id"]],
        )

        c_bad, _ = api_req("GET", "/api/inbox?a=human&b=agy%3Aalpha&unread=1&unread_for=bogus")
        self.assertEqual(c_bad, 400)

        # Peer thread unread_for=any returns both directions.
        c, d_peer = api_req("GET", "/api/inbox?a=agy%3Abeta&b=opencode&unread=1&unread_for=any")
        self.assertEqual(c, 200)
        self.assertEqual([m["id"] for m in d_peer["messages"]], [m_p1["id"], m_p2["id"]])

        # Mark read on DM pair clears incoming unread; Unread filter is now empty while outbound stays stored.
        c, _ = api_req("GET", "/api/inbox?a=human&a=phone&b=agy%3Aalpha&unread=1&mark_read=1")
        self.assertEqual(c, 200)
        c, d_after = api_req("GET", "/api/inbox?a=human&a=phone&b=agy%3Aalpha&unread=1&unread_for=a")
        self.assertEqual(c, 200)
        self.assertEqual(d_after["messages"], [])
        self.assertEqual(
            json.loads(self.cli("show", str(m_out["id"]), "--json").stdout)["message"]["state"],
            "stored",
        )

        # 2. Wildcard mark_read guard (API + CLI).
        for path in (
            "/api/inbox?mailbox=*&mark_read=1",
            "/api/inbox?mark_read=1",
            "/api/inbox?mailbox=human&mailbox=*&mark_read=1",
        ):
            code, _ = api_req("GET", path)
            self.assertEqual(code, 400, f"expected 400 for {path}, got {code}")

        cli_wild = self.cli("inbox", "--mark-read", check=False)
        self.assertNotEqual(cli_wild.returncode, 0)
        self.assertIn("explicit mailbox", cli_wild.stderr)
        # Outbound message addressed to agy:alpha must still be stored!
        self.assertEqual(
            json.loads(self.cli("show", str(m_out["id"]), "--json").stdout)["message"]["state"],
            "stored",
        )

        # 3. Direct Node harness exercising ui.html's <script> logic:
        #    SSE clean EOF reconnect + refreshAll, tab hash sync/history, and unread_for scoping.
        ui_html = (ROOT / "ui.html").read_text(encoding="utf-8")
        marker_start = ui_html.rindex("<script>") + len("<script>")
        marker_end = ui_html.rindex("</script>")
        ui_script = ui_html[marker_start:marker_end]

        harness = r"""
const assert = require("node:assert/strict");
const vm = require("node:vm");

const scriptSrc = process.env.UI_SCRIPT;

function makeClassList(initial = "") {
  const set = new Set(initial.split(/\s+/).filter(Boolean));
  return {
    add: (...cs) => cs.forEach((c) => set.add(c)),
    remove: (...cs) => cs.forEach((c) => set.delete(c)),
    contains: (c) => set.has(c),
    toggle: (c, force) => {
      if (force === undefined) {
        if (set.has(c)) { set.delete(c); return false; }
        set.add(c); return true;
      }
      if (force) { set.add(c); return true; }
      set.delete(c); return false;
    },
    toString: () => [...set].join(" "),
  };
}

function makeEl(tag, id = "", cls = "", dataset = {}) {
  const el = {
    tagName: tag.toUpperCase(),
    id,
    dataset: { ...dataset },
    style: {},
    value: "",
    placeholder: "",
    disabled: false,
    title: "",
    scrollTop: 0,
    scrollHeight: 0,
    clientHeight: 100,
    children: [],
    classList: makeClassList(cls),
    get className() { return this.classList.toString(); },
    set className(v) { this.classList = makeClassList(String(v || "")); },
    _text: "",
    get textContent() { return this._text; },
    set textContent(v) { this._text = String(v); if (v === "") this.children = []; },
    appendChild(c) { this.children.push(c); return c; },
    focus() {},
    onclick: null,
    oninput: null,
    onkeydown: null,
  };
  return el;
}

const byId = new Map();
function getEl(id) {
  if (!byId.has(id)) byId.set(id, makeEl("div", id));
  return byId.get(id);
}

const navTabs = ["inbox", "threads", "channels", "notes"].map((tab) =>
  makeEl("button", "nav-" + tab, "nav-tab", { tab })
);
const segBtns = ["dms", "live", "peers", "all"].map((tf) =>
  makeEl("button", "seg-" + tf, "seg-btn", { tfilter: tf })
);
const prioBtns = ["silent", "normal", "ping", "ring"].map((pr) =>
  makeEl("button", "prio-" + pr, "prio-btn", { prio: pr })
);
const inboxFilterBtns = ["unread", "alerts", "all"].map((f) =>
  makeEl("button", "if-" + f, "chip-toggle", { ifilter: f })
);

const docListeners = new Map();
const winListeners = new Map();

const document = {
  activeElement: null,
  getElementById: (id) => getEl(id),
  createElement: (tag) => makeEl(tag),
  createTextNode: (t) => ({ nodeType: 3, textContent: String(t) }),
  querySelectorAll: (sel) => {
    if (sel === ".nav-tab") return navTabs;
    if (sel === ".seg-btn") return segBtns;
    if (sel === ".prio-btn") return prioBtns;
    if (sel === "#tab-inbox [data-ifilter]") return inboxFilterBtns;
    return [];
  },
  addEventListener: (ev, fn) => {
    if (!docListeners.has(ev)) docListeners.set(ev, []);
    docListeners.get(ev).push(fn);
  },
};

const location = { hash: "#thread/dm%3Aagy%3Aalpha" };
const pushCalls = [];
const history = {
  pushState: (_s, _t, h) => {
    pushCalls.push(h);
    location.hash = h;
  },
};

const store = new Map([["msgbus_token", "tok123"], ["msgbus_from", "human"]]);
const localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
};

const timers = [];
let nextTimerId = 1;
function fakeSetTimeout(fn, ms) {
  const id = nextTimerId++;
  timers.push({ id, fn, ms, cleared: false });
  return id;
}
function fakeClearTimeout(id) {
  for (const t of timers) if (t.id === id) t.cleared = true;
}

const fetchCalls = [];
let sseCalls = 0;
let sseResolveSecond = null;

const threadsPayload = {
  me: ["human", "phone"],
  inbox_unread: 1,
  threads: [
    {
      id: "dm:agy:alpha",
      kind: "dm",
      peer: "agy:alpha",
      a: ["human", "phone"],
      b: ["agy:alpha"],
      total: 2,
      unread: 1,
      peer_unread: 1,
      last_id: 2,
      last_at: "2026-12-30T04:00:00Z",
      last_sender: "agy:alpha",
      last_recipient: "human",
      last_preview: "hi",
      desc: "Alpha agent",
      live: 1,
      listeners: ["a1"],
    },
    {
      id: "pair:agy:alpha|opencode",
      kind: "peer",
      peer: "agy:alpha ↔ opencode",
      a: ["agy:alpha"],
      b: ["opencode"],
      total: 1,
      unread: 1,
      peer_unread: 0,
      last_id: 3,
      last_at: "2026-12-30T04:01:00Z",
      last_sender: "opencode",
      last_recipient: "agy:alpha",
      last_preview: "review",
      desc: "",
      live: 1,
      listeners: ["a1"],
    },
  ],
};

async function fakeFetch(url, opts = {}) {
  fetchCalls.push(url);
  if (url.startsWith("/api/events")) {
    sseCalls++;
    const callNo = sseCalls;
    let step = 0;
    return {
      ok: true,
      status: 200,
      body: {
        getReader() {
          return {
            read() {
              if (callNo === 1) {
                if (step === 0) {
                  step++;
                  return Promise.resolve({
                    done: false,
                    value: new TextEncoder().encode("event: connected\ndata: {}\n\n"),
                  });
                }
                // Simulate clean server shutdown (res.end() -> EOF without error).
                return Promise.resolve({ done: true, value: undefined });
              }
              // Second stream stays open until aborted.
              return new Promise((resolve) => {
                sseResolveSecond = resolve;
                if (opts.signal) {
                  opts.signal.addEventListener("abort", () =>
                    resolve({ done: true, value: undefined })
                  );
                }
              });
            },
          };
        },
      },
    };
  }
  if (url.startsWith("/api/threads")) {
    return { ok: true, status: 200, json: async () => threadsPayload };
  }
  if (url.startsWith("/api/inbox")) {
    return { ok: true, status: 200, json: async () => ({ messages: [] }) };
  }
  if (url.startsWith("/api/channels")) {
    return { ok: true, status: 200, json: async () => ({ channels: [] }) };
  }
  if (url.startsWith("/api/feed")) {
    return { ok: true, status: 200, json: async () => ({ posts: [] }) };
  }
  if (url.startsWith("/api/notes")) {
    return { ok: true, status: 200, json: async () => ({ notes: [] }) };
  }
  return { ok: true, status: 200, json: async () => ({}) };
}

const windowObj = {
  innerWidth: 1200,
  addEventListener: (ev, fn) => {
    if (!winListeners.has(ev)) winListeners.set(ev, []);
    winListeners.get(ev).push(fn);
  },
};

const ctx = vm.createContext({
  window: windowObj,
  document,
  location,
  history,
  localStorage,
  fetch: fakeFetch,
  AbortController,
  TextDecoder,
  TextEncoder,
  URLSearchParams,
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClearTimeout,
  navigator: { clipboard: { writeText: async () => {} } },
  console,
});

async function flush() {
  for (let i = 0; i < 12; i++) await new Promise((r) => setImmediate(r));
}

(async () => {
  vm.runInContext(scriptSrc, ctx);
  await flush();

  // Finding 1: clean EOF from first SSE stream must enter reconnect path + schedule timer.
  assert.equal(sseCalls, 1);
  assert.equal(getEl("connDot").className, "dot err");
  assert.equal(getEl("connLabel").textContent, "reconnecting…");
  const reconnectTimer = timers.find((t) => !t.cleared && t.ms >= 1000);
  assert.ok(reconnectTimer, "expected SSE reconnect timer after clean EOF");

  // Trigger reconnect timer -> reconnects, marks live, and triggers refreshAll (/api/threads).
  const threadsBefore = fetchCalls.filter((u) => u.startsWith("/api/threads")).length;
  reconnectTimer.fn();
  await flush();
  assert.equal(sseCalls, 2);
  assert.equal(getEl("connDot").className, "dot live");
  assert.equal(getEl("connLabel").textContent, "human");
  const threadsAfter = fetchCalls.filter((u) => u.startsWith("/api/threads")).length;
  assert.ok(threadsAfter > threadsBefore, "expected refreshAll() on SSE reconnect");

  // Finding 3: Unread filter in DM thread passes unread_for=a; in peer thread passes unread_for=any.
  fetchCalls.length = 0;
  getEl("threadUnreadBtn").onclick();
  await flush();
  const dmReq = fetchCalls.find((u) => u.startsWith("/api/inbox?"));
  assert.ok(dmReq && dmReq.includes("unread=1") && dmReq.includes("unread_for=a"), "DM unread req: " + dmReq);

  // Navigate to peer thread via hashchange -> unread filter must pass unread_for=any.
  fetchCalls.length = 0;
  location.hash = "#thread/" + encodeURIComponent("pair:agy:alpha|opencode");
  for (const fn of winListeners.get("popstate") || []) fn();
  for (const fn of winListeners.get("hashchange") || []) fn();
  await flush();
  const peerReqs = fetchCalls.filter((u) => u.startsWith("/api/inbox?"));
  assert.equal(peerReqs.length, 1, "popstate+hashchange should not double-load: " + JSON.stringify(peerReqs));
  assert.ok(peerReqs[0].includes("unread=1") && peerReqs[0].includes("unread_for=any"), "Peer unread req: " + peerReqs[0]);

  // Finding 2: top-level nav clicks update location.hash and Back restores previous tab/thread without pushing.
  pushCalls.length = 0;
  navTabs.find((b) => b.dataset.tab === "inbox").onclick();
  await flush();
  assert.equal(location.hash, "#inbox");
  assert.equal(getEl("tab-inbox").classList.contains("hidden"), false);
  assert.equal(getEl("tab-threads").classList.contains("hidden"), true);

  navTabs.find((b) => b.dataset.tab === "channels").onclick();
  await flush();
  assert.equal(location.hash, "#channels");
  assert.equal(getEl("tab-channels").classList.contains("hidden"), false);

  navTabs.find((b) => b.dataset.tab === "notes").onclick();
  await flush();
  assert.equal(location.hash, "#notes");
  assert.equal(getEl("tab-notes").classList.contains("hidden"), false);

  navTabs.find((b) => b.dataset.tab === "threads").onclick();
  await flush();
  assert.equal(location.hash, "#threads");
  assert.equal(getEl("tab-threads").classList.contains("hidden"), false);
  assert.equal(getEl("threadEmpty").classList.contains("hidden"), false);

  // Simulate Back to #inbox: must restore Inbox without pushing a new history entry.
  const pushCountBeforeBack = pushCalls.length;
  location.hash = "#inbox";
  for (const fn of winListeners.get("popstate") || []) fn();
  for (const fn of winListeners.get("hashchange") || []) fn();
  await flush();
  assert.equal(getEl("tab-inbox").classList.contains("hidden"), false);
  assert.equal(pushCalls.length, pushCountBeforeBack);

  // Cleanup open stream promise so node exits cleanly.
  if (sseResolveSecond) sseResolveSecond({ done: true, value: undefined });
  console.log("UI_HARNESS_OK");
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        env = dict(os.environ)
        env["UI_SCRIPT"] = ui_script
        r_ui = subprocess.run(
            ["node", "-e", harness],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(r_ui.returncode, 0, f"UI harness failed:\n{r_ui.stdout}\n{r_ui.stderr}")
        self.assertIn("UI_HARNESS_OK", r_ui.stdout)

    def test_tailscale_unix_socket_auth_and_csrf_guards(self) -> None:
        # Start a dedicated daemon with MSGBUS_TS_SOCKET + trusted_tailscale_users allowlist.
        ts_td = tempfile.TemporaryDirectory(prefix="msgbus-ts-")
        ts_dir = Path(ts_td.name) / "data"
        ts_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        (ts_dir / "trusted_tailscale_users").write_text(
            "# personal tailnet login\nAlice@Example.com\n", encoding="utf-8"
        )
        os.chmod(ts_dir / "trusted_tailscale_users", 0o600)
        ts_sock = Path(ts_td.name) / "tailscale.sock"
        ts_port = free_port()
        env = dict(os.environ)
        env["MSGBUS_DATA_DIR"] = str(ts_dir)
        env["MSGBUS_PORT"] = str(ts_port)
        env["MSGBUS_HOST"] = "127.0.0.1"
        env["MSGBUS_TS_SOCKET"] = str(ts_sock)
        proc = subprocess.Popen(
            ["node", str(DAEMON)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if ts_sock.exists():
                    try:
                        with urllib.request.urlopen(
                            f"http://127.0.0.1:{ts_port}/health", timeout=0.5
                        ) as r:
                            if r.status == 200:
                                break
                    except OSError:
                        pass
                time.sleep(0.05)
            else:
                self.fail("msgbusd with MSGBUS_TS_SOCKET failed to start")

            # 1. Socket permissions must be 0600 (blocks non-owner local services like clipper).
            self.assertEqual(stat.S_IMODE(ts_sock.stat().st_mode), 0o600)

            # 2. CSP header on GET / locks down framing and external origins.
            with urllib.request.urlopen(f"http://127.0.0.1:{ts_port}/", timeout=2) as r:
                csp = r.headers.get("Content-Security-Policy") or ""
                self.assertIn("default-src 'none'", csp)
                self.assertIn("frame-ancestors 'none'", csp)

            # 3. Spoofing Tailscale-User-Login on TCP 127.0.0.1 MUST fail with 401!
            spoof_req = urllib.request.Request(
                f"http://127.0.0.1:{ts_port}/api/status",
                headers={
                    "Tailscale-User-Login": "alice@example.com",
                    "X-Msgbus": "1",
                },
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(spoof_req, timeout=2)
            self.assertEqual(ctx.exception.code, 401)
            ctx.exception.close()

            # Helper for HTTP requests over the Unix domain socket.
            import http.client

            class UnixHTTPConnection(http.client.HTTPConnection):
                def connect(self_c):
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.settimeout(3.0)
                    s.connect(str(ts_sock))
                    self_c.sock = s

            def unix_req(method: str, path: str, headers: dict, body: bytes = None):
                conn = UnixHTTPConnection("localhost")
                try:
                    conn.request(method, path, body=body, headers=headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                    hdrs = dict(resp.getheaders())
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                    return resp.status, hdrs, data
                finally:
                    conn.close()

            # 4. Missing or untrusted Tailscale-User-Login (e.g. Funnel / other user) -> 401.
            st, _, _ = unix_req("GET", "/api/status", {"Host": "hub.ts.net", "X-Msgbus": "1"})
            self.assertEqual(st, 401)
            st, _, _ = unix_req(
                "GET",
                "/api/status",
                {"Host": "hub.ts.net", "Tailscale-User-Login": "mallory@example.com", "X-Msgbus": "1"},
            )
            self.assertEqual(st, 401)

            # 5. Trusted user WITHOUT X-Msgbus or with cross-site/evil Origin/Referer/non-JSON POST -> 403.
            bad_cases = [
                ("GET", "/api/status", {"Host": "hub.ts.net", "Tailscale-User-Login": "alice@example.com"}, None),
                ("GET", "/api/status", {"Host": "hub.ts.net", "Tailscale-User-Login": "alice@example.com", "X-Msgbus": "1", "Sec-Fetch-Site": "cross-site"}, None),
                ("GET", "/api/status", {"Host": "hub.ts.net", "Tailscale-User-Login": "alice@example.com", "X-Msgbus": "1", "Sec-Fetch-Site": "same-site"}, None),
                ("GET", "/api/status", {"Host": "hub.ts.net", "Tailscale-User-Login": "alice@example.com", "X-Msgbus": "1", "Sec-Fetch-Site": "none"}, None),
                ("GET", "/api/status", {"Host": "hub.ts.net", "Tailscale-User-Login": "alice@example.com", "X-Msgbus": "1", "Origin": "https://evil.example"}, None),
                ("GET", "/api/status", {"Host": "hub.ts.net", "Tailscale-User-Login": "alice@example.com", "X-Msgbus": "1", "Origin": "null"}, None),
                ("GET", "/api/status", {"Host": "hub.ts.net", "Tailscale-User-Login": "alice@example.com", "X-Msgbus": "1", "Origin": "http://hub.ts.net"}, None),
                ("GET", "/api/status", {"Host": "hub.ts.net", "Tailscale-User-Login": "alice@example.com", "X-Msgbus": "1", "Referer": "https://evil.example/x"}, None),
                ("POST", "/api/send", {"Host": "hub.ts.net", "Tailscale-User-Login": "alice@example.com", "X-Msgbus": "1", "Content-Type": "text/plain"}, b'{"from":"human","to":"phone","body":"hi"}'),
                ("OPTIONS", "/api/send", {"Host": "hub.ts.net", "Origin": "https://evil.example"}, None),
            ]
            for method, path, hdrs, body in bad_cases:
                code, resp_hdrs, _ = unix_req(method, path, hdrs, body)
                self.assertEqual(code, 403, f"expected 403 for {method} {path} {hdrs}, got {code}")
                self.assertNotIn("Access-Control-Allow-Origin", resp_hdrs)

            # 6. Trusted user with strict same-origin headers (and X-Forwarded-Host proxy case) -> 200!
            code, _, data = unix_req(
                "GET",
                "/api/status",
                {
                    "Host": "localhost",
                    "X-Forwarded-Host": "hub.ts.net",
                    "Tailscale-User-Login": "alice@example.com",
                    "X-Msgbus": "1",
                    "Sec-Fetch-Site": "same-origin",
                    "Origin": "https://hub.ts.net",
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual(data["auth_mode"], "tailscale")
            self.assertEqual(data["tailscale_user"], "alice@example.com")

            code, _, send_data = unix_req(
                "POST",
                "/api/send",
                {
                    "Host": "hub.ts.net",
                    "Tailscale-User-Login": "alice@example.com",
                    "X-Msgbus": "1",
                    "Sec-Fetch-Site": "same-origin",
                    "Origin": "https://hub.ts.net",
                    "Content-Type": "application/json",
                },
                json.dumps({"from": "human", "to": "agy:test", "body": "hello ts"}).encode(),
            )
            self.assertEqual(code, 200)
            self.assertEqual(send_data["message"]["body"], "hello ts")

            # 7. UI zero-token Tailscale boot + SSE reconnect + Back nav when token === "".
            ui_html = (ROOT / "ui.html").read_text(encoding="utf-8")
            ui_script = ui_html[ui_html.rindex("<script>") + len("<script>"):ui_html.rindex("</script>")]
            ts_harness = r"""
const assert = require("node:assert/strict");
const vm = require("node:vm");
const scriptSrc = process.env.UI_SCRIPT;

function makeClassList(initial = "") {
  const set = new Set(initial.split(/\s+/).filter(Boolean));
  return {
    add: (...cs) => cs.forEach((c) => set.add(c)),
    remove: (...cs) => cs.forEach((c) => set.delete(c)),
    contains: (c) => set.has(c),
    toggle: (c, force) => {
      if (force === undefined) { if (set.has(c)) { set.delete(c); return false; } set.add(c); return true; }
      if (force) { set.add(c); return true; }
      set.delete(c); return false;
    },
    toString: () => [...set].join(" "),
  };
}
function makeEl(tag, id = "", cls = "", dataset = {}) {
  return {
    tagName: tag.toUpperCase(), id, dataset: { ...dataset }, style: {}, value: "", placeholder: "",
    disabled: false, title: "", scrollTop: 0, scrollHeight: 0, clientHeight: 100, children: [],
    classList: makeClassList(cls),
    get className() { return this.classList.toString(); },
    set className(v) { this.classList = makeClassList(String(v || "")); },
    _text: "", get textContent() { return this._text; },
    set textContent(v) { this._text = String(v); if (v === "") this.children = []; },
    appendChild(c) { this.children.push(c); return c; }, focus() {}, onclick: null, oninput: null, onkeydown: null,
  };
}
const byId = new Map();
const getEl = (id) => { if (!byId.has(id)) byId.set(id, makeEl("div", id)); return byId.get(id); };
const navTabs = ["inbox", "threads", "channels", "notes"].map((tab) => makeEl("button", "nav-" + tab, "nav-tab", { tab }));
const winListeners = new Map();
const document = {
  activeElement: null, getElementById: getEl, createElement: (t) => makeEl(t),
  createTextNode: (t) => ({ nodeType: 3, textContent: String(t) }),
  querySelectorAll: (sel) => (sel === ".nav-tab" ? navTabs : []),
  addEventListener: () => {},
};
const location = { hash: "#threads" };
const history = { pushState: (_s, _t, h) => { location.hash = h; } };
// Start with a STALE cached token to verify auto-recovery into zero-token Tailscale mode!
const store = new Map([["msgbus_token", "stale-bad-token"]]);
const localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
};
const timers = [];
let tid = 1;
const seenHeaders = [];
let sseCalls = 0;
let sseResolve2 = null;

async function fakeFetch(url, opts = {}) {
  const hdrs = opts.headers || {};
  seenHeaders.push({ url, hdrs });
  assert.equal(hdrs["X-Msgbus"], "1", "every UI request must send X-Msgbus: 1 (" + url + ")");
  if (url === "/api/status") {
    if (hdrs.Authorization === "Bearer stale-bad-token") {
      return { ok: false, status: 401, json: async () => ({ error: "unauthorized" }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true, auth_mode: "tailscale" }) };
  }
  if (url.startsWith("/api/events")) {
    sseCalls++;
    const n = sseCalls;
    return {
      ok: true, status: 200,
      body: { getReader: () => ({ read: () => n === 1 ? Promise.resolve({ done: true, value: undefined }) : new Promise((r) => { sseResolve2 = r; }) }) },
    };
  }
  if (url.startsWith("/api/threads")) return { ok: true, status: 200, json: async () => ({ me: ["human", "phone"], inbox_unread: 0, threads: [] }) };
  return { ok: true, status: 200, json: async () => ({ messages: [], channels: [], posts: [], notes: [] }) };
}

const ctx = vm.createContext({
  window: { innerWidth: 1200, addEventListener: (ev, fn) => { if (!winListeners.has(ev)) winListeners.set(ev, []); winListeners.get(ev).push(fn); } },
  document, location, history, localStorage, fetch: fakeFetch, AbortController, TextDecoder, TextEncoder, URLSearchParams,
  setTimeout: (fn, ms) => { const id = tid++; timers.push({ id, fn, ms, cleared: false }); return id; },
  clearTimeout: (id) => { for (const t of timers) if (t.id === id) t.cleared = true; },
  navigator: { clipboard: { writeText: async () => {} } }, console,
});

async function flush() { for (let i = 0; i < 12; i++) await new Promise((r) => setImmediate(r)); }
(async () => {
  vm.runInContext(scriptSrc, ctx);
  await flush();
  assert.equal(store.has("msgbus_token"), false, "stale token must be cleared on Tailscale fallback");
  assert.equal(getEl("authView").classList.contains("hidden"), true, "authView must stay hidden in Tailscale mode");
  assert.equal(getEl("appBody").classList.contains("hidden"), false, "appBody must be visible in Tailscale mode");

  // Clean EOF SSE reconnect must still fire when token === ""!
  const rt = timers.find((t) => !t.cleared && t.ms >= 1000);
  assert.ok(rt, "SSE reconnect timer must be scheduled even with empty token");
  rt.fn();
  await flush();
  assert.equal(sseCalls, 2, "SSE must reconnect with empty token in Tailscale mode");

  // Back/hash nav must still work when token === ""!
  location.hash = "#inbox";
  for (const fn of winListeners.get("popstate") || []) fn();
  await flush();
  assert.equal(getEl("tab-inbox").classList.contains("hidden"), false);

  // Settings opens in Tailscale identity mode & saves without requiring a token.
  getEl("authBtn").onclick();
  assert.equal(getEl("authTitle").textContent, "Identity & settings");
  assert.equal(getEl("cancelAuthBtn").classList.contains("hidden"), false);
  getEl("fromInput").value = "abhik";
  await getEl("saveAuthBtn").onclick();
  await flush();
  assert.equal(store.get("msgbus_from"), "abhik");
  assert.equal(getEl("appBody").classList.contains("hidden"), false);

  if (sseResolve2) sseResolve2({ done: true, value: undefined });
  console.log("TS_UI_HARNESS_OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
            ui_env = dict(os.environ)
            ui_env["UI_SCRIPT"] = ui_script
            r_ts_ui = subprocess.run(
                ["node", "-e", ts_harness],
                env=ui_env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(r_ts_ui.returncode, 0, f"TS UI harness failed:\n{r_ts_ui.stdout}\n{r_ts_ui.stderr}")
            self.assertIn("TS_UI_HARNESS_OK", r_ts_ui.stdout)
        finally:
            self._stop_proc(proc)
            ts_td.cleanup()


if __name__ == "__main__":
    unittest.main()
