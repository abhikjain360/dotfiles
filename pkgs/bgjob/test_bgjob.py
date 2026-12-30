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

    def test_wait_port_fails_when_port_already_held_by_other_process(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        port = srv.getsockname()[1]
        try:
            r = self.run_cli(
                "start", "occupied",
                "--backend", "pgid",
                "--wait-port", str(port),
                "--timeout", "3",
                "--",
                sys.executable, "-c", "import sys; sys.exit(42)",
                check=False,
            )
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("already accepting connections", r.stderr)
        finally:
            srv.close()

    def test_signal_exit_codes_and_unknown_wait_nonzero(self) -> None:
        # pgid signal death reports 128 + SIGTERM = 143 consistently.
        self.run_cli(
            "start", "sig-pgid", "--backend", "pgid", "--",
            "/bin/sh", "-c", "kill -TERM $$",
        )
        wr = self.run_cli("wait", "sig-pgid", "--timeout", "5", check=False)
        self.assertEqual(wr.returncode, 143)
        st = json.loads(self.run_cli("status", "sig-pgid", "--json").stdout)
        self.assertEqual(st["exit_code"], 143)

        # Unknown exit code (stopped job with no exit file) must NOT return 0 on wait.
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "ghost.json").write_text(
            json.dumps({
                "name": "ghost",
                "backend": "pgid",
                "cmd": ["true"],
                "cwd": "/tmp",
                "pid": None,
                "pgid": None,
                "log": str(self.state / "ghost.log"),
                "started_at": time.time(),
            }),
            encoding="utf-8",
        )
        gw = self.run_cli("wait", "ghost", "--timeout", "2", check=False)
        self.assertNotEqual(gw.returncode, 0)

        if sys.platform == "darwin":
            name = f"sig-launchd-{os.getpid()}"
            self.run_cli(
                "start", name, "--backend", "launchd", "--",
                "/bin/sh", "-c", "kill -TERM $$",
            )
            wl = self.run_cli("wait", name, "--timeout", "5", check=False)
            self.assertEqual(wl.returncode, 143)
            stl = json.loads(self.run_cli("status", name, "--json").stdout)
            self.assertEqual(stl["exit_code"], 143)

    @unittest.skipUnless(sys.platform == "darwin", "macOS launchd test")
    def test_launchd_stop_kills_sigterm_trapper_and_replace_works(self) -> None:
        name = f"trapper-{os.getpid()}"
        pidfile = Path(self.td.name) / "trapper.pid"
        self.run_cli(
            "start", name, "--backend", "launchd", "--",
            "/bin/sh", "-c", f'trap "" TERM; echo $$ > "{pidfile}"; sleep 30',
        )
        deadline = time.monotonic() + 5.0
        while not pidfile.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(pidfile.exists())
        pid = int(pidfile.read_text().strip())
        self.assertTrue(pid_alive(pid))

        self.run_cli("stop", name)
        self.assertFalse(pid_alive(pid), "launchd stop returned while process was still alive")

        # --replace must succeed cleanly without Bootstrap failed: 5 race.
        self.run_cli("start", name, "--backend", "launchd", "--", "sleep", "20")
        self.run_cli("start", name, "--backend", "launchd", "--replace", "--", "sleep", "20")
        st = json.loads(self.run_cli("status", name, "--json").stdout)
        self.assertTrue(st["running"])

    def test_env_secrets_not_in_meta_and_preserved_on_restart(self) -> None:
        env_file = Path(self.td.name) / "secrets.env"
        env_file.write_text('FILE_SECRET="super-file-secret"\n# comment\n', encoding="utf-8")
        os.chmod(env_file, 0o600)

        env_with_secret = dict(self.env)
        env_with_secret["ENV_SECRET"] = "super-env-secret"
        r = subprocess.run(
            [
                sys.executable, str(BGJOB),
                "start", "secjob", "--backend", "pgid",
                "-e", "ENV_SECRET",
                "-e", "PLAIN_K=plain-v",
                "--env-file", str(env_file),
                "--",
                sys.executable, "-c",
                "import os; print(os.environ.get('ENV_SECRET'), os.environ.get('FILE_SECRET'), os.environ.get('PLAIN_K'), flush=True)",
            ],
            env=env_with_secret,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.run_cli("wait", "secjob", "--timeout", "5")

        meta_raw = (self.state / "secjob.json").read_text(encoding="utf-8")
        self.assertNotIn("super-file-secret", meta_raw)
        self.assertNotIn("super-env-secret", meta_raw)
        self.assertNotIn("plain-v", meta_raw)
        meta = json.loads(meta_raw)
        self.assertEqual(sorted(meta["extra_env_keys"]), ["ENV_SECRET", "FILE_SECRET", "PLAIN_K"])

        logs = self.run_cli("logs", "secjob").stdout
        self.assertIn("super-env-secret super-file-secret plain-v", logs)

        # Restart WITHOUT ENV_SECRET in caller env -> preserved via 0600 env file!
        self.run_cli("restart", "secjob")
        self.run_cli("wait", "secjob", "--timeout", "5")
        logs2 = self.run_cli("logs", "secjob").stdout
        self.assertIn("super-env-secret super-file-secret plain-v", logs2)

    def test_bounded_tail_and_pgid_pid_reuse_and_backend_errors(self) -> None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("bgjob_mod", BGJOB)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # Large log bounded tail: only reads from end.
        big_log = Path(self.td.name) / "big.log"
        with big_log.open("w", encoding="utf-8") as f:
            for i in range(50000):
                f.write(f"line-{i:05d} " + ("x" * 60) + "\n")
        tail = mod.read_tail(big_log, 3).splitlines()
        self.assertEqual(len(tail), 3)
        self.assertTrue(tail[0].startswith("line-49997"))
        self.assertTrue(tail[2].startswith("line-49999"))

        # systemd_status ExecMainCode=2 (killed by SIGTERM=15) -> 143.
        orig_run = mod.subprocess.run
        orig_find = mod.find_systemd_bins
        try:
            mod.find_systemd_bins = lambda: ("/bin/systemd-run", "/bin/systemctl")
            mod.subprocess.run = lambda *a, **kw: subprocess.CompletedProcess(
                a[0], 0,
                stdout="LoadState=loaded\nActiveState=failed\nSubState=failed\nMainPID=0\nExecMainPID=0\nExecMainCode=2\nExecMainStatus=15\n",
                stderr="",
            )
            st = mod.systemd_status("x", {"unit": "bgjob-x.service"})
            self.assertEqual(st["exit_code"], 143)
            self.assertEqual(st["state"], "failed(143)")
        finally:
            mod.subprocess.run = orig_run
            mod.find_systemd_bins = orig_find

        # pgid PID reuse guard: metadata pointing at our own PID with mismatched marker must not be treated as ours!
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "reused.json").write_text(
            json.dumps({
                "name": "reused",
                "backend": "pgid",
                "cmd": ["sleep", "10"],
                "cwd": "/tmp",
                "pid": os.getpid(),
                "pgid": os.getpgid(os.getpid()),
                "boot_id": mod.current_boot_id(),
                "reaper_marker": "/nonexistent/different-job.exit",
                "log": str(self.state / "reused.log"),
                "started_at": time.time(),
            }),
            encoding="utf-8",
        )
        st_reuse = json.loads(self.run_cli("status", "reused", "--json").stdout)
        self.assertFalse(st_reuse["running"])
        # Stopping it must be a safe no-op (must NOT kill this test runner!).
        self.run_cli("stop", "reused")

        # Unavailable backend gives clean SystemExit message, no traceback.
        bad_backend = "systemd" if sys.platform == "darwin" else "launchd"
        br = self.run_cli("start", "badbe", "--backend", bad_backend, "--", "true", check=False)
        self.assertNotEqual(br.returncode, 0)
        self.assertIn("unavailable", br.stderr)
        self.assertNotIn("Traceback", br.stderr)

    def test_pgid_lossless_env_restart_and_systemd_env_validation(self) -> None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("bgjob_mod", BGJOB)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # 1. pgid start + restart preserves non-POSIX keys (A.B), multiline values, quotes & backslashes.
        self.run_cli(
            "start", "envw", "--backend", "pgid",
            "-e", "A.B=dotval",
            "-e", "MULTI=x\ny",
            "-e", 'QUOTED=a"b\\c',
            "--",
            sys.executable, "-c",
            (
                "import os; print("
                "'DOT=' + str(os.environ.get('A.B')), "
                "'MULTI=' + repr(os.environ.get('MULTI')), "
                "'QUOTED=' + repr(os.environ.get('QUOTED')), flush=True)"
            ),
        )
        self.run_cli("wait", "envw", "--timeout", "5")
        expected = "DOT=dotval MULTI='x\\ny' QUOTED='a\"b\\\\c'"
        self.assertIn(expected, self.run_cli("logs", "envw").stdout)

        # Secret values must still stay out of meta.json, and env file must remain 0600.
        meta_raw = (self.state / "envw.json").read_text(encoding="utf-8")
        self.assertNotIn("dotval", meta_raw)
        self.assertEqual(stat.S_IMODE((self.state / "envw.env").stat().st_mode), 0o600)

        # Restart must preserve every override losslessly.
        self.run_cli("restart", "envw")
        self.run_cli("wait", "envw", "--timeout", "5")
        self.assertIn(expected, self.run_cli("logs", "envw").stdout)

        # Legacy KEY="VAL" pgid .env file still loads cleanly for backward compatibility.
        (self.state / "legacy.env").write_text('OLD_KEY="old\\"val\\\\"\n', encoding="utf-8")
        os.chmod(self.state / "legacy.env", 0o600)
        old_env_dir = os.environ.get("BGJOB_STATE_DIR")
        os.environ["BGJOB_STATE_DIR"] = str(self.state)
        try:
            loaded = mod.load_saved_env_overrides(
                "legacy", {"backend": "pgid", "extra_env_keys": ["OLD_KEY"]}
            )
            self.assertEqual(loaded, {"OLD_KEY": 'old"val\\'})
        finally:
            if old_env_dir is None:
                os.environ.pop("BGJOB_STATE_DIR", None)
            else:
                os.environ["BGJOB_STATE_DIR"] = old_env_dir

        # 2. systemd override validation rejects unrepresentable keys and multiline values clearly.
        with self.assertRaises(SystemExit) as ctx_key:
            mod.validate_systemd_overrides({"A.B": "dotval"})
        self.assertIn("A.B", str(ctx_key.exception))

        with self.assertRaises(SystemExit) as ctx_nl:
            mod.validate_systemd_overrides({"MULTI": "x\ny"})
        self.assertIn("multiline", str(ctx_nl.exception))

        with self.assertRaises(SystemExit) as ctx_cr:
            mod.validate_systemd_overrides({"CR": "x\ry"})
        self.assertIn("multiline", str(ctx_cr.exception))

        # Valid overrides pass validation and round-trip through format_systemd_env_file + parse_env_file;
        # ambient inherited weird keys (e.g. bash functions) are still safely skipped.
        mod.validate_systemd_overrides({"GOOD_1": 'a"b\\c'})
        env_bytes = mod.format_systemd_env_file({
            "GOOD_1": 'a"b\\c',
            "BASH_FUNC_foo%%": "() {\n echo hi\n}",
        })
        tmp_ef = Path(self.td.name) / "sd.env"
        tmp_ef.write_bytes(env_bytes)
        self.assertEqual(mod.parse_env_file(tmp_ef), {"GOOD_1": 'a"b\\c'})


if __name__ == "__main__":
    unittest.main()
