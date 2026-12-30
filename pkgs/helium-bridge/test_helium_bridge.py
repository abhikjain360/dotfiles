#!/usr/bin/env python3
"""Unit and end-to-end integration tests for helium-bridge."""

import base64
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "helium-bridge.py"
EXT_DIR = HERE / "extension"

spec = importlib.util.spec_from_file_location("helium_bridge", SCRIPT)
hb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hb)


def send_nm(pipe, obj):
    pipe.write(hb.encode_native_frame(obj))
    pipe.flush()


def recv_nm(pipe, assembler=None):
    asm = assembler or hb.ChunkAssembler()
    while True:
        frame = hb.read_native_frame_sync(pipe)
        if frame is None:
            return None
        msg = asm.feed(frame)
        if msg is not None:
            return msg


class TestFramingAndManifest(unittest.TestCase):
    def test_native_frame_roundtrip(self):
        payload = {"type": "hello", "profile": "personal", "nested": [1, "äöü"]}
        raw = hb.encode_native_frame(payload)
        (length,) = struct.unpack("<I", raw[:4])
        self.assertEqual(length, len(raw) - 4)
        decoded = hb.read_native_frame_sync(io.BytesIO(raw))
        self.assertEqual(decoded, payload)

    def test_chunk_split_and_out_of_order_reassembly(self):
        big = {"type": "response", "id": "r1", "ok": True, "result": {"data": "A" * 5000}}
        chunks = hb.split_native_messages(big, chunk_chars=1000)
        self.assertGreater(len(chunks), 4)
        asm = hb.ChunkAssembler()
        # Deliver out of order
        for c in reversed(chunks[1:]):
            self.assertIsNone(asm.feed(c))
        reassembled = asm.feed(chunks[0])
        self.assertEqual(reassembled, big)

    def test_profile_allowlist(self):
        self.assertEqual(hb.socket_path("personal").name, "personal.sock")
        self.assertEqual(hb.socket_path("work").name, "work.sock")
        for bad in ("default", "Profile 3", "../evil", "", "admin"):
            with self.assertRaises(ValueError):
                hb.socket_path(bad)

    def test_extension_manifest_key_matches_pinned_id(self):
        manifest = json.loads((EXT_DIR / "manifest.json").read_text())
        der = base64.b64decode(manifest["key"])
        digest = hashlib.sha256(der).hexdigest()[:32]
        ext_id = "".join(chr(ord("a") + int(c, 16)) for c in digest)
        self.assertEqual(ext_id, "nnaamhebmbgkojilhajpkejbebjapfjl")


class TestEndToEndBridge(unittest.TestCase):
    def test_host_rejects_disallowed_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "HELIUM_BRIDGE_SOCK_DIR": tmp}
            proc = subprocess.Popen(
                [sys.executable, str(SCRIPT), "chrome-extension://nnaamhebmbgkojilhajpkejbebjapfjl/"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            send_nm(proc.stdin, {"type": "hello", "profile": "evil"})
            reply = recv_nm(proc.stdout)
            proc.stdin.close()
            proc.stdout.close()
            proc.stderr.close()
            code = proc.wait(timeout=5)
            self.assertEqual(reply["type"], "error")
            self.assertEqual(code, 2)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_full_mcp_and_chunked_screenshot_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            sock_dir = Path(tmp) / "socks"
            env = {**os.environ, "HELIUM_BRIDGE_SOCK_DIR": str(sock_dir)}

            host = subprocess.Popen(
                [sys.executable, str(SCRIPT), "chrome-extension://nnaamhebmbgkojilhajpkejbebjapfjl/"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )

            # Fake extension thread speaking Native Messaging
            seen_requests = []
            big_png_b64 = base64.b64encode(b"\x89PNG" + b"\x00" * 520_000).decode("ascii")

            def fake_extension():
                asm = hb.ChunkAssembler()
                send_nm(host.stdin, {"type": "hello", "profile": "personal", "version": "0.1.0"})
                ack = recv_nm(host.stdout, asm)
                assert ack and ack.get("type") == "hello_ack", ack
                while True:
                    msg = recv_nm(host.stdout, asm)
                    if msg is None:
                        break
                    if msg.get("type") == "request":
                        seen_requests.append(msg)
                        tool = msg["tool"]
                        params = msg.get("params") or {}
                        if tool == "list_pages":
                            res = {"profile": "personal", "pages": [{"tabId": 42, "title": "Knuspr", "url": "https://www.knuspr.de", "active": True}]}
                        elif tool == "new_page":
                            res = {"tabId": 99, "title": "Example", "url": params.get("url", "about:blank"), "active": True}
                        elif tool == "take_snapshot":
                            res = {"tabId": params.get("tabId"), "snapshot": f"# Tab {params.get('tabId')}\n[e1] button \"OK\""}
                        elif tool == "take_screenshot":
                            res = {"tabId": params.get("tabId"), "mimeType": "image/png", "data": big_png_b64}
                        else:
                            res = {"echo": tool, "params": params}
                        for frame in hb.split_native_messages({"type": "response", "id": msg["id"], "ok": True, "result": res}):
                            send_nm(host.stdin, frame)

            t = threading.Thread(target=fake_extension, daemon=True)
            t.start()

            sock = sock_dir / "personal.sock"
            deadline = time.time() + 5.0
            while not sock.exists() and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(sock.exists(), "personal.sock was not created")
            self.assertEqual(stat.S_IMODE(os.stat(sock_dir).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(sock).st_mode), 0o600)

            # Spawn MCP stdio client for personal
            mcp = subprocess.Popen(
                [sys.executable, str(SCRIPT), "mcp", "--profile", "personal"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )

            def rpc(req):
                mcp.stdin.write(json.dumps(req) + "\n")
                mcp.stdin.flush()
                if "id" not in req:
                    return None
                line = mcp.stdout.readline()
                return json.loads(line)

            init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
            self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
            self.assertEqual(init["result"]["serverInfo"]["name"], "helium-bridge-personal")
            rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})

            tools = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            names = {x["name"] for x in tools["result"]["tools"]}
            self.assertIn("take_snapshot", names)
            self.assertIn("take_screenshot", names)
            self.assertIn("detach_page", names)

            # new_page selects tab 99 for this session; subsequent take_snapshot inherits tabId=99
            np = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "new_page", "arguments": {"url": "https://example.com"}}})
            self.assertFalse(np["result"].get("isError", False))

            snap = rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "take_snapshot", "arguments": {}}})
            self.assertIn("# Tab 99", snap["result"]["content"][0]["text"])

            # Large (>500KB) chunked screenshot returned as MCP image block
            shot = rpc({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "take_screenshot", "arguments": {}}})
            self.assertEqual(shot["result"]["content"][0]["type"], "image")
            self.assertEqual(shot["result"]["content"][0]["data"], big_png_b64)

            # Screenshot saved to filePath
            out_png = Path(tmp) / "shot.png"
            shot_file = rpc({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "take_screenshot", "arguments": {"filePath": str(out_png)}}})
            self.assertTrue(out_png.exists())
            self.assertEqual(base64.b64encode(out_png.read_bytes()).decode("ascii"), big_png_b64)
            self.assertIn(str(out_png), shot_file["result"]["content"][0]["text"])

            # Status CLI shows personal CONNECTED and work DISCONNECTED
            st = subprocess.run(
                [sys.executable, str(SCRIPT), "status", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            st_data = json.loads(st.stdout)
            self.assertTrue(st_data["personal"]["connected"])
            self.assertEqual(st_data["personal"]["tabs"], 1)
            self.assertFalse(st_data["work"]["connected"])

            # Clean shutdown removes socket
            mcp.stdin.close()
            mcp.stdout.close()
            mcp.stderr.close()
            mcp.wait(timeout=5)
            host.stdin.close()
            host.wait(timeout=5)
            t.join(timeout=5)
            host.stdout.close()
            host.stderr.close()
            self.assertFalse(sock.exists(), "personal.sock was not cleaned up on host exit")

    def test_remote_tunnel_eof_recovers_without_crashing_mcp(self):
        import socket as sock_mod

        with tempfile.TemporaryDirectory() as tmp:
            sock_dir = Path(tmp) / "socks"
            sock_dir.mkdir(mode=0o700)
            work_sock = sock_dir / "work.sock"
            env = {**os.environ, "HELIUM_BRIDGE_SOCK_DIR": str(sock_dir)}

            # Simulate ssh -R bound socket while Mac-side Helium work profile is closed (immediate EOF),
            # then starts replying once Helium is opened.
            ready_to_reply = threading.Event()
            stop_srv = threading.Event()
            srv = sock_mod.socket(sock_mod.AF_UNIX, sock_mod.SOCK_STREAM)
            srv.bind(str(work_sock))
            srv.listen(5)
            srv.settimeout(0.2)

            def serve():
                while not stop_srv.is_set():
                    try:
                        conn, _ = srv.accept()
                    except TimeoutError:
                        continue
                    except OSError:
                        break
                    with conn:
                        if not ready_to_reply.is_set():
                            # Immediately close without writing (ssh -R remote EOF).
                            continue
                        _ = conn.recv(4096)
                        reply = {"ok": True, "result": {"profile": "work", "pages": []}}
                        conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))

            t = threading.Thread(target=serve, daemon=True)
            t.start()

            mcp = subprocess.Popen(
                [sys.executable, str(SCRIPT), "mcp", "--profile", "work"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            try:
                def rpc(req):
                    mcp.stdin.write(json.dumps(req) + "\n")
                    mcp.stdin.flush()
                    return json.loads(mcp.stdout.readline())

                rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                # First call hits EOF -> MCP returns clean error without crashing.
                r1 = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_pages", "arguments": {}}})
                self.assertTrue(r1["result"].get("isError"))
                self.assertIn("SSH tunnel", r1["result"]["content"][0]["text"])

                # Next call after Helium "2 Work" connects succeeds on the same MCP session!
                ready_to_reply.set()
                r2 = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_pages", "arguments": {}}})
                self.assertFalse(r2["result"].get("isError", False))
                self.assertIn('"pages": []', r2["result"]["content"][0]["text"])
            finally:
                stop_srv.set()
                srv.close()
                t.join(timeout=3)
                mcp.stdin.close()
                mcp.stdout.close()
                mcp.stderr.close()
                mcp.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
