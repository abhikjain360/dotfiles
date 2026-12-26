#!/usr/bin/env python3
"""Unit & integration tests for bgjob (pgid + live macOS launchd)."""

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

BGJOB = Path(__file__).resolve().parent / "bgjob.py"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class BgjobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="bgjob-test-")
        self.state = Path(self.td.name) / "state"
        self.env = dict(os.environ)
        self.env["BGJOB_STATE_DIR"] = str(self.state)

    def tearDown(self) -> None:
        subprocess.run(
            [sys.executable, str(BGJOB), "stop", "--all"],
            env=self.env,
            capture_output=True,
        )
        self.td.cleanup()

    def run_cli(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        r = subprocess.run(
            [sys.executable, str(BGJOB), *args],
            env=self.env,
            capture_output=True,
            text=True,
        )
        if check and r.returncode != 0:
            self.fail(
                f"bgjob {args} failed ({r.returncode}):\n"
                f"STDOUT: {r.stdout}\nSTDERR: {r.stderr}"
            )
        return r

    def _exercise_backend(self, backend: str, prefix: str) -> None:
        # 1. Start an HTTP server with --wait-port and verify response + logs + 0600 perms.
        port = free_port()
        srv_name = f"{prefix}-http"
        r = self.run_cli(
            "start", srv_name,
            "--backend", backend,
            "--wait-port", str(port),
            "--timeout", "10",
            "--env", "BGJOB_MARKER=hello-bgjob",
            "--",
            sys.executable, "-c",
            (
                "import http.server, os, sys; "
                "print('ENV=' + os.environ.get('BGJOB_MARKER', ''), flush=True); "
                f"http.server.HTTPServer(('127.0.0.1', {port}), "
                "http.server.BaseHTTPRequestHandler).serve_forever()"
            ),
        )
        self.assertIn(f"port={port}", r.stdout)

        # Verify state dir is 0700 and metadata/log files are 0600.
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(
            stat.S_IMODE((self.state / f"{srv_name}.json").stat().st_mode), 0o600
        )
        self.assertEqual(
            stat.S_IMODE((self.state / f"{srv_name}.log").stat().st_mode), 0o600
        )

        # Duplicate start without --replace must fail.
        dup = self.run_cli(
            "start", srv_name, "--backend", backend, "--", "sleep", "5", check=False
        )
        self.assertNotEqual(dup.returncode, 0)
        self.assertIn("already running", dup.stderr)

        # ls --json reports running.
        ls_out = json.loads(self.run_cli("ls", "--json").stdout)
        rec = [x for x in ls_out if x["name"] == srv_name][0]
        self.assertTrue(rec["running"])
        self.assertEqual(rec["backend"], backend)

        # Logs captured env var.
        logs = self.run_cli("logs", srv_name).stdout
        self.assertIn("ENV=hello-bgjob", logs)

        # Stop cleanly.
        self.run_cli("stop", srv_name)
        time.sleep(0.2)
        st = json.loads(self.run_cli("status", srv_name, "--json").stdout)
        self.assertFalse(st["running"])

        # 2. Process-tree kill: parent spawns a grandchild `sleep 300`; stop must kill BOTH.
        pidfile = Path(self.td.name) / f"{prefix}-child.pid"
        tree_name = f"{prefix}-tree"
        self.run_cli(
            "start", tree_name, "--backend", backend, "--",
            "/bin/sh", "-c", f"sleep 300 & echo $! > '{pidfile}'; wait",
        )
        deadline = time.monotonic() + 5.0
        while not pidfile.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(pidfile.exists(), "grandchild pidfile not written")
        child_pid = int(pidfile.read_text().strip())
        self.assertTrue(pid_alive(child_pid), "grandchild should be alive before stop")

        self.run_cli("stop", tree_name)
        deadline = time.monotonic() + 5.0
        while pid_alive(child_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(
            pid_alive(child_pid),
            f"grandchild pid {child_pid} survived stop on backend {backend}!",
        )

        # 3. Fail-fast --wait-port when command crashes immediately.
        dead_port = free_port()
        crash_name = f"{prefix}-crash"
        t0 = time.monotonic()
        crash = self.run_cli(
            "start", crash_name,
            "--backend", backend,
            "--wait-port", str(dead_port),
            "--timeout", "10",
            "--",
            sys.executable, "-c", "import sys; print('BOOM', flush=True); sys.exit(42)",
            check=False,
        )
        elapsed = time.monotonic() - t0
        self.assertNotEqual(crash.returncode, 0)
        self.assertLess(elapsed, 4.0, "should fail fast without waiting full timeout")
        self.assertIn("BOOM", crash.stderr)

        # 4. wait returns the exact exit code of a short-lived job.
        short_name = f"{prefix}-short"
        self.run_cli(
            "start", short_name, "--backend", backend, "--",
            sys.executable, "-c", "import time, sys; time.sleep(0.3); sys.exit(7)",
        )
        wr = self.run_cli("wait", short_name, "--timeout", "10", check=False)
        self.assertEqual(wr.returncode, 7)

        # 5. clean removes stopped jobs.
        self.run_cli("clean")
        ls_after = json.loads(self.run_cli("ls", "--json").stdout)
        self.assertEqual(ls_after, [])

    def test_pgid_backend(self) -> None:
        self._exercise_backend("pgid", f"tpgid-{os.getpid()}")

    @unittest.skipUnless(sys.platform == "darwin", "macOS launchd test")
    def test_launchd_backend(self) -> None:
        self._exercise_backend("launchd", f"tlaunch-{os.getpid()}")

    def test_invalid_name_rejected(self) -> None:
        r = self.run_cli("start", "../evil", "--", "true", check=False)
        self.assertNotEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
