#!/usr/bin/env python3
"""Helium Bridge — Native Messaging host and MCP stdio server for Helium browser.

Bridges per-profile MV3 extension instances ("personal" = 1 Abhik, "work" = 2 Work)
over user-only (0600) Unix domain sockets, exposing a direct MCP tool surface with
zero remote-debugging prompts and zero open TCP ports.
"""

import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
import struct
import sys
import time
import uuid

VERSION = "0.1.0"
_ALL_PROFILE_LABELS = {
    "personal": "1 Abhik",
    "work": "2 Work",
}
ALLOWED_PROFILES = frozenset({"personal", "work"})
PROFILE_LABELS = {
    k: v for k, v in _ALL_PROFILE_LABELS.items() if k in ALLOWED_PROFILES
}
MAX_NATIVE_FRAME = 16 * 1024 * 1024
CHUNK_CHARS = 384 * 1024  # Safely under Chrome's 1 MB Native Messaging limit
DEFAULT_RPC_TIMEOUT = 60.0
MCP_SUPPORTED_PROTOCOLS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)


def default_sock_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "helium-bridge"
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg_cache).expanduser() if xdg_cache else (Path.home() / ".cache")
    return base / "helium-bridge"


def socket_dir() -> Path:
    override = os.environ.get("HELIUM_BRIDGE_SOCK_DIR")
    return Path(override).expanduser() if override else default_sock_dir()


def socket_path(profile: str) -> Path:
    if profile not in ALLOWED_PROFILES:
        raise ValueError(
            f"Unsupported profile {profile!r}; allowed: {', '.join(sorted(ALLOWED_PROFILES))}"
        )
    return socket_dir() / f"{profile}.sock"


# ---------------------------------------------------------------------------
# Native Messaging framing (4-byte little-endian length prefix + UTF-8 JSON)
# with transparent chunking for > 512 KiB payloads
# ---------------------------------------------------------------------------


def encode_native_frame(obj: dict) -> bytes:
    body = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return struct.pack("<I", len(body)) + body


def split_native_messages(obj: dict, chunk_chars: int = CHUNK_CHARS) -> list[dict]:
    serialized = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    if len(serialized) <= chunk_chars:
        return [obj]
    chunk_id = f"host-{uuid.uuid4().hex[:12]}"
    total = (len(serialized) + chunk_chars - 1) // chunk_chars
    return [
        {
            "type": "chunk",
            "chunkId": chunk_id,
            "seq": seq,
            "total": total,
            "data": serialized[seq * chunk_chars : (seq + 1) * chunk_chars],
        }
        for seq in range(total)
    ]


class ChunkAssembler:
    """Reassembles chunked Native Messaging envelopes."""

    def __init__(self) -> None:
        self._buffers: dict[str, tuple[int, dict[int, str]]] = {}

    def feed(self, msg: dict) -> dict | None:
        if not isinstance(msg, dict):
            return None
        if msg.get("type") != "chunk":
            return msg
        chunk_id = msg.get("chunkId")
        seq = msg.get("seq")
        total = msg.get("total")
        data = msg.get("data")
        if (
            not isinstance(chunk_id, str)
            or not isinstance(seq, int)
            or not isinstance(total, int)
            or total <= 0
            or seq < 0
            or seq >= total
            or not isinstance(data, str)
        ):
            return None
        entry = self._buffers.get(chunk_id)
        if entry is None:
            parts: dict[int, str] = {}
            self._buffers[chunk_id] = (total, parts)
        else:
            _, parts = entry
        parts[seq] = data
        if len(parts) < total:
            return None
        self._buffers.pop(chunk_id, None)
        joined = "".join(parts[i] for i in range(total))
        parsed = json.loads(joined)
        return parsed if isinstance(parsed, dict) else None


def read_native_frame_sync(stream) -> dict | None:
    raw_len = stream.read(4)
    if not raw_len:
        return None
    if len(raw_len) < 4:
        raise EOFError("Truncated Native Messaging length prefix")
    (length,) = struct.unpack("<I", raw_len)
    if length == 0 or length > MAX_NATIVE_FRAME:
        raise ValueError(f"Invalid Native Messaging frame length: {length}")
    raw_body = stream.read(length)
    if len(raw_body) < length:
        raise EOFError("Truncated Native Messaging payload")
    parsed = json.loads(raw_body.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("Native Messaging payload must be a JSON object")
    return parsed


# ---------------------------------------------------------------------------
# Native Messaging Host (spawned by Helium per profile)
# ---------------------------------------------------------------------------


class NativeBridgeHost:
    def __init__(self) -> None:
        self.profile: str | None = None
        self.sock_path: Path | None = None
        self.sock_identity: tuple[int, int] | None = None
        self.server: asyncio.AbstractServer | None = None
        self.pending: dict[str, asyncio.Future] = {}
        self.write_lock = asyncio.Lock()
        self.assembler = ChunkAssembler()
        self.started_at = time.time()
        self.req_counter = 0

    async def write_native(self, obj: dict) -> None:
        frames = [encode_native_frame(m) for m in split_native_messages(obj)]
        payload = b"".join(frames)
        async with self.write_lock:
            await asyncio.to_thread(self._write_stdout_bytes, payload)

    @staticmethod
    def _write_stdout_bytes(payload: bytes) -> None:
        sys.stdout.buffer.write(payload)
        sys.stdout.buffer.flush()

    async def call_extension(
        self, tool: str, params: dict, timeout: float = DEFAULT_RPC_TIMEOUT
    ) -> dict:
        self.req_counter += 1
        req_id = f"r{self.req_counter}-{uuid.uuid4().hex[:8]}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self.pending[req_id] = fut
        try:
            await self.write_native(
                {"type": "request", "id": req_id, "tool": tool, "params": params}
            )
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self.pending.pop(req_id, None)

    async def handle_unix_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    req = json.loads(line.decode("utf-8"))
                except Exception as exc:
                    resp = {"ok": False, "error": f"Invalid JSON request: {exc}"}
                else:
                    tool = req.get("tool")
                    params = req.get("params") or {}
                    timeout = float(req.get("timeout") or DEFAULT_RPC_TIMEOUT)
                    if tool == "__status__":
                        resp = {
                            "ok": True,
                            "result": {
                                "profile": self.profile,
                                "label": PROFILE_LABELS.get(self.profile or "", ""),
                                "socket": str(self.sock_path),
                                "pid": os.getpid(),
                                "uptimeSec": round(time.time() - self.started_at, 1),
                                "version": VERSION,
                            },
                        }
                    elif not isinstance(tool, str) or not tool:
                        resp = {"ok": False, "error": "Missing tool name"}
                    else:
                        try:
                            resp = await self.call_extension(
                                tool, params, timeout=timeout
                            )
                        except asyncio.TimeoutError:
                            resp = {
                                "ok": False,
                                "error": f"Timed out after {timeout:.0f}s waiting for Helium ({self.profile}) on {tool}",
                            }
                        except Exception as exc:
                            resp = {"ok": False, "error": str(exc)}
                out = (
                    json.dumps(resp, separators=(",", ":"), ensure_ascii=False) + "\n"
                ).encode("utf-8")
                writer.write(out)
                await writer.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def bind_profile_socket(self, profile: str) -> None:
        if profile not in ALLOWED_PROFILES:
            raise ValueError(f"Profile {profile!r} is not allowed")
        sdir = socket_dir()
        sdir.mkdir(parents=True, exist_ok=True)
        os.chmod(sdir, 0o700)
        spath = sdir / f"{profile}.sock"
        if spath.exists() or spath.is_symlink():
            try:
                spath.unlink()
            except OSError:
                pass

        old_umask = os.umask(0o077)
        try:
            self.server = await asyncio.start_unix_server(
                self.handle_unix_client, path=str(spath), limit=32 * 1024 * 1024
            )
            os.chmod(spath, 0o600)
            st = os.stat(spath)
            self.sock_identity = (st.st_dev, st.st_ino)
        finally:
            os.umask(old_umask)
        self.profile = profile
        self.sock_path = spath

    async def cleanup(self) -> None:
        for fut in list(self.pending.values()):
            if not fut.done():
                fut.set_exception(ConnectionError("Helium extension disconnected"))
        self.pending.clear()
        if self.server is not None:
            self.server.close()
            try:
                await self.server.wait_closed()
            except Exception:
                pass
            self.server = None
        if self.sock_path is not None and self.sock_identity is not None:
            try:
                st = os.stat(self.sock_path)
                if (st.st_dev, st.st_ino) == self.sock_identity:
                    self.sock_path.unlink(missing_ok=True)
            except OSError:
                pass

    async def run(self) -> int:
        try:
            while True:
                frame = await asyncio.to_thread(read_native_frame_sync, sys.stdin.buffer)
                if frame is None:
                    break
                msg = self.assembler.feed(frame)
                if msg is None:
                    continue
                mtype = msg.get("type")
                if mtype == "hello":
                    profile = msg.get("profile")
                    if profile not in ALLOWED_PROFILES:
                        await self.write_native(
                            {
                                "type": "error",
                                "error": (
                                    f"Profile {profile!r} is not in allowed list "
                                    f"({', '.join(sorted(ALLOWED_PROFILES))})."
                                ),
                            }
                        )
                        return 2
                    if self.server is None:
                        await self.bind_profile_socket(profile)
                    await self.write_native(
                        {
                            "type": "hello_ack",
                            "profile": profile,
                            "socket": str(self.sock_path),
                            "version": VERSION,
                        }
                    )
                elif mtype == "ping":
                    await self.write_native({"type": "pong", "ts": msg.get("ts")})
                elif mtype == "response":
                    req_id = msg.get("id")
                    fut = self.pending.get(req_id) if isinstance(req_id, str) else None
                    if fut is not None and not fut.done():
                        if msg.get("ok"):
                            fut.set_result({"ok": True, "result": msg.get("result")})
                        else:
                            fut.set_result(
                                {
                                    "ok": False,
                                    "error": msg.get("error") or "Unknown browser error",
                                }
                            )
        except (EOFError, KeyboardInterrupt):
            pass
        finally:
            await self.cleanup()
        return 0


# ---------------------------------------------------------------------------
# Unix Socket RPC Client (used by MCP server, status, and call CLI)
# ---------------------------------------------------------------------------


async def rpc_call(
    profile: str,
    tool: str,
    params: dict | None = None,
    timeout: float = DEFAULT_RPC_TIMEOUT,
) -> dict:
    spath = socket_path(profile)
    if not spath.exists():
        label = PROFILE_LABELS.get(profile, profile)
        raise ConnectionError(
            f"Helium profile '{profile}' ({label}) is not connected "
            f"(missing socket {spath}). Open Helium '{label}', make sure the "
            f"Helium Bridge extension is loaded and bound to '{profile}'."
        )
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(spath), limit=32 * 1024 * 1024),
            timeout=5.0,
        )
    except OSError as exc:
        label = PROFILE_LABELS.get(profile, profile)
        raise ConnectionError(
            f"Cannot connect to Helium profile '{profile}' ({label}) at {spath}: {exc}. "
            f"Make sure Helium '{label}' is running with Helium Bridge enabled."
        ) from exc

    try:
        req = {"tool": tool, "params": params or {}, "timeout": timeout}
        try:
            writer.write(
                (json.dumps(req, separators=(",", ":"), ensure_ascii=False) + "\n").encode(
                    "utf-8"
                )
            )
            await writer.drain()
            raw = await asyncio.wait_for(reader.readline(), timeout=timeout + 5.0)
        except (BrokenPipeError, ConnectionResetError, ConnectionError) as exc:
            label = PROFILE_LABELS.get(profile, profile)
            raise ConnectionError(
                f"Helium Bridge host for '{profile}' ({label}) closed connection "
                f"unexpectedly (make sure Helium '{label}' is open with Helium Bridge "
                f"enabled, and if remote, that the SSH tunnel is connected)."
            ) from exc
        if not raw:
            label = PROFILE_LABELS.get(profile, profile)
            raise ConnectionError(
                f"Helium Bridge host for '{profile}' ({label}) closed connection "
                f"unexpectedly (make sure Helium '{label}' is open with Helium Bridge "
                f"enabled, and if remote, that the SSH tunnel is connected)."
            )
        return json.loads(raw.decode("utf-8"))
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# MCP Tool Definitions & Stdio Server
# ---------------------------------------------------------------------------

TAB_ID_PROP = {
    "type": "integer",
    "description": "Target tab ID from list_pages. Omit to use this session's selected tab (or active tab).",
}

MCP_TOOLS = [
    {
        "name": "list_pages",
        "description": "List all open tabs in this Helium browser profile.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "new_page",
        "description": "Open a new tab in this Helium profile and select it for this session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "URL to open (default about:blank)."},
                "background": {
                    "type": "boolean",
                    "description": "Open in background without taking focus.",
                },
                "timeout": {"type": "integer", "description": "Load wait timeout in ms (default 15000)."},
            },
        },
    },
    {
        "name": "select_page",
        "description": "Select a tab as this session's default target and focus it in Helium.",
        "inputSchema": {
            "type": "object",
            "properties": {"tabId": {"type": "integer", "description": "Tab ID from list_pages."}},
            "required": ["tabId"],
        },
    },
    {
        "name": "close_page",
        "description": "Close a tab by tabId.",
        "inputSchema": {
            "type": "object",
            "properties": {"tabId": TAB_ID_PROP},
        },
    },
    {
        "name": "detach_page",
        "description": "Detach the debugger from one tab (or all attached tabs if tabId omitted), clearing Chromium's debugging banner.",
        "inputSchema": {
            "type": "object",
            "properties": {"tabId": {"type": "integer", "description": "Optional tab ID; omit to detach all."}},
        },
    },
    {
        "name": "navigate_page",
        "description": "Navigate a tab to a URL, back, forward, or reload.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tabId": TAB_ID_PROP,
                "type": {
                    "type": "string",
                    "enum": ["url", "back", "forward", "reload"],
                    "description": "Navigation action (defaults to 'url' if url given, else 'reload').",
                },
                "url": {"type": "string", "description": "Target URL when type is 'url'."},
                "ignoreCache": {"type": "boolean", "description": "Bypass cache on reload."},
                "timeout": {"type": "integer", "description": "Load timeout in ms (default 15000)."},
            },
        },
    },
    {
        "name": "take_snapshot",
        "description": "Capture a concise accessibility tree snapshot of the page with element uids ([e1], [e2], ...) for click, fill, and hover.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tabId": TAB_ID_PROP,
                "verbose": {"type": "boolean", "description": "Include ignored/structural nodes."},
                "maxChars": {"type": "integer", "description": "Max output characters (default 60000)."},
            },
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "click",
        "description": "Click an element by uid from the latest take_snapshot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tabId": TAB_ID_PROP,
                "uid": {"type": "string", "description": "Element uid (e.g. 'e12') from take_snapshot."},
                "dblClick": {"type": "boolean", "description": "Double-click if true."},
                "button": {"type": "string", "enum": ["left", "right", "middle"]},
            },
            "required": ["uid"],
        },
    },
    {
        "name": "hover",
        "description": "Hover over an element by uid from the latest take_snapshot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tabId": TAB_ID_PROP,
                "uid": {"type": "string", "description": "Element uid from take_snapshot."},
            },
            "required": ["uid"],
        },
    },
    {
        "name": "fill",
        "description": "Focus, clear, and fill an input, textarea, contenteditable, or <select> element by uid.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tabId": TAB_ID_PROP,
                "uid": {"type": "string", "description": "Element uid from take_snapshot."},
                "value": {"type": "string", "description": "Text or option value/label to set."},
                "submit": {"type": "boolean", "description": "Press Enter after filling."},
            },
            "required": ["uid", "value"],
        },
    },
    {
        "name": "fill_form",
        "description": "Fill multiple form fields in a single call.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tabId": TAB_ID_PROP,
                "elements": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "uid": {"type": "string"},
                            "value": {"type": "string"},
                        },
                        "required": ["uid", "value"],
                    },
                },
            },
            "required": ["elements"],
        },
    },
    {
        "name": "type_text",
        "description": "Type text into the currently focused element (supports Unicode), optionally followed by a key.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tabId": TAB_ID_PROP,
                "text": {"type": "string"},
                "submitKey": {"type": "string", "description": "Optional key after typing (e.g. 'Enter', 'Tab')."},
            },
            "required": ["text"],
        },
    },
    {
        "name": "press_key",
        "description": "Press a key or shortcut combo (e.g. 'Enter', 'Escape', 'Tab', 'ArrowDown', 'Meta+A', 'Control+Shift+R').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tabId": TAB_ID_PROP,
                "key": {"type": "string"},
            },
            "required": ["key"],
        },
    },
    {
        "name": "scroll",
        "description": "Scroll the page or a specific element.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tabId": TAB_ID_PROP,
                "direction": {
                    "type": "string",
                    "enum": ["down", "up", "left", "right", "top", "bottom"],
                },
                "amount": {"type": "integer", "description": "Pixels to scroll (default 600)."},
                "uid": {"type": "string", "description": "Optional scrollable container uid."},
            },
        },
    },
    {
        "name": "wait_for",
        "description": "Wait until any of the specified text strings appear on the page.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tabId": TAB_ID_PROP,
                "text": {
                    "oneOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}},
                    ],
                    "description": "Text or array of texts to wait for.",
                },
                "timeout": {"type": "integer", "description": "Timeout in ms (default 10000)."},
            },
            "required": ["text"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "handle_dialog",
        "description": "Accept or dismiss an open JavaScript alert, confirm, or prompt dialog.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tabId": TAB_ID_PROP,
                "action": {"type": "string", "enum": ["accept", "dismiss"]},
                "promptText": {"type": "string", "description": "Optional input text for prompt()."},
            },
            "required": ["action"],
        },
    },
    {
        "name": "take_screenshot",
        "description": "Take a screenshot of the viewport, full page, or a specific element uid. Returns an image block (or saves to filePath).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tabId": TAB_ID_PROP,
                "fullPage": {"type": "boolean"},
                "uid": {"type": "string", "description": "Optional element uid to crop."},
                "format": {"type": "string", "enum": ["png", "jpeg", "webp"]},
                "quality": {"type": "integer", "description": "0-100 quality for jpeg/webp."},
                "filePath": {"type": "string", "description": "Optional local path to save the screenshot instead of returning inline base64."},
            },
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "evaluate_script",
        "description": "Evaluate a JavaScript function in the page context and return its JSON-serializable result.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tabId": TAB_ID_PROP,
                "function": {
                    "type": "string",
                    "description": "JS function expression, e.g. '() => document.title' or 'async (el) => el.innerText'.",
                },
                "args": {
                    "type": "array",
                    "description": "Optional args; objects like {\"uid\": \"e3\"} resolve to DOM elements.",
                },
            },
            "required": ["function"],
        },
    },
    {
        "name": "list_console_messages",
        "description": "List recent console messages and uncaught exceptions captured while attached to the tab.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tabId": TAB_ID_PROP,
                "limit": {"type": "integer", "description": "Max messages (default 50)."},
            },
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "list_network_requests",
        "description": "List recent network requests captured while attached to the tab.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tabId": TAB_ID_PROP,
                "resourceTypes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional filter (e.g. ['xhr', 'fetch', 'document']).",
                },
                "limit": {"type": "integer", "description": "Max requests (default 50)."},
            },
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "get_network_request",
        "description": "Get headers and response body for a captured network request reqId.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tabId": TAB_ID_PROP,
                "reqId": {"type": "string"},
                "includeBody": {"type": "boolean", "description": "Include response body (default true)."},
            },
            "required": ["reqId"],
        },
        "annotations": {"readOnlyHint": True},
    },
]

TOOL_NAMES = frozenset(t["name"] for t in MCP_TOOLS)


class MCPStdioServer:
    def __init__(self, profile: str) -> None:
        if profile not in ALLOWED_PROFILES:
            raise ValueError(f"Unsupported profile: {profile!r}")
        self.profile = profile
        self.selected_tab_id: int | None = None

    @staticmethod
    def write_jsonrpc(msg: dict) -> None:
        sys.stdout.write(json.dumps(msg, separators=(",", ":"), ensure_ascii=False) + "\n")
        sys.stdout.flush()

    async def handle_tool_call(self, name: str, args: dict) -> dict:
        if name not in TOOL_NAMES:
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
            }

        params = dict(args or {})
        file_path = params.pop("filePath", None) if name == "take_screenshot" else None

        # Inject this MCP session's remembered tabId when caller omits tabId
        if (
            name not in ("list_pages", "new_page", "detach_page")
            and "tabId" not in params
            and self.selected_tab_id is not None
        ):
            params["tabId"] = self.selected_tab_id

        try:
            resp = await rpc_call(self.profile, name, params)
        except Exception as exc:
            return {
                "isError": True,
                "content": [{"type": "text", "text": str(exc)}],
            }

        if not resp.get("ok"):
            err = resp.get("error") or "Unknown error"
            # If our remembered tab was closed externally, clear it and retry once on active tab
            if (
                self.selected_tab_id is not None
                and "tabId" not in (args or {})
                and ("No tab with id" in err or "Cannot find tab" in err)
            ):
                self.selected_tab_id = None
                params.pop("tabId", None)
                try:
                    resp = await rpc_call(self.profile, name, params)
                except Exception as exc:
                    return {
                        "isError": True,
                        "content": [{"type": "text", "text": str(exc)}],
                    }
                if not resp.get("ok"):
                    return {
                        "isError": True,
                        "content": [
                            {"type": "text", "text": resp.get("error") or "Unknown error"}
                        ],
                    }
            else:
                return {
                    "isError": True,
                    "content": [{"type": "text", "text": err}],
                }

        result = resp.get("result")

        # Update session-local selected_tab_id
        if name in ("new_page", "select_page") and isinstance(result, dict):
            tid = result.get("tabId")
            if isinstance(tid, int):
                self.selected_tab_id = tid
        elif name == "close_page" and isinstance(result, dict):
            if result.get("closed") == self.selected_tab_id:
                self.selected_tab_id = None

        # Format tool results cleanly for LLMs
        if name == "take_snapshot" and isinstance(result, dict):
            return {
                "content": [{"type": "text", "text": result.get("snapshot", "")}]
            }

        if name == "take_screenshot" and isinstance(result, dict):
            b64 = result.get("data", "")
            mime = result.get("mimeType", "image/png")
            if file_path:
                dest = Path(file_path).expanduser()
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(base64.b64decode(b64))
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": f"Saved screenshot ({mime}) to {dest}",
                        }
                    ]
                }
            return {
                "content": [
                    {"type": "image", "data": b64, "mimeType": mime},
                ]
            }

        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(result, indent=2, ensure_ascii=False),
                }
            ]
        }

    async def handle_message(self, msg: dict) -> dict | None:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications have no id and must not receive a response
        if req_id is None:
            return None

        if method == "initialize":
            client_proto = params.get("protocolVersion")
            proto = (
                client_proto
                if client_proto in MCP_SUPPORTED_PROTOCOLS
                else MCP_SUPPORTED_PROTOCOLS[0]
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": f"helium-bridge-{self.profile}",
                        "version": VERSION,
                    },
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

        if method == "tools/call":
            name = params.get("name", "")
            arguments = params.get("arguments") or {}
            tool_result = await self.handle_tool_call(name, arguments)
            return {"jsonrpc": "2.0", "id": req_id, "result": tool_result}

        if method == "resources/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}

        if method == "prompts/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    async def run(self) -> int:
        write_lock = asyncio.Lock()
        tasks: set[asyncio.Task] = set()

        async def process(msg: dict) -> None:
            resp = await self.handle_message(msg)
            if resp is not None:
                async with write_lock:
                    self.write_jsonrpc(resp)

        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                async with write_lock:
                    self.write_jsonrpc(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32700, "message": f"Parse error: {exc}"},
                        }
                    )
                continue
            if not isinstance(msg, dict):
                continue
            t = asyncio.create_task(process(msg))
            tasks.add(t)
            t.add_done_callback(tasks.discard)

        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return 0


# ---------------------------------------------------------------------------
# Status & one-shot CLI helpers
# ---------------------------------------------------------------------------


async def run_status(as_json: bool = False) -> int:
    report = {}
    for prof in sorted(ALLOWED_PROFILES):
        spath = socket_path(prof)
        try:
            res = await rpc_call(prof, "__status__", timeout=3.0)
            pages = await rpc_call(prof, "list_pages", timeout=5.0)
            tab_count = len((pages.get("result") or {}).get("pages", []))
            report[prof] = {
                **(res.get("result") or {}),
                "connected": True,
                "label": PROFILE_LABELS[prof],
                "socket": str(spath),
                "tabs": tab_count,
            }
        except Exception as exc:
            report[prof] = {
                "connected": False,
                "label": PROFILE_LABELS[prof],
                "socket": str(spath),
                "error": str(exc),
            }
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        for prof, info in report.items():
            state = (
                f"CONNECTED ({info['tabs']} tabs, pid {info.get('pid')})"
                if info["connected"]
                else "DISCONNECTED"
            )
            print(f"{prof:8s} [{info['label']:7s}] {state} — {info['socket']}")
    return 0


async def run_call(profile: str, tool: str, params_json: str | None) -> int:
    params = json.loads(params_json) if params_json else {}
    resp = await rpc_call(profile, tool, params)
    print(json.dumps(resp, indent=2, ensure_ascii=False))
    return 0 if resp.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    # Chrome/Helium invokes Native Messaging hosts with the extension origin as argv[1]
    if not args or args[0].startswith("chrome-extension://") or args[0] == "host":
        return asyncio.run(NativeBridgeHost().run())

    parser = argparse.ArgumentParser(
        prog="helium-bridge",
        description="Native Messaging + MCP bridge for Helium browser.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("host", help="Run as Chrome/Helium Native Messaging host (stdin/stdout).")

    p_mcp = sub.add_parser("mcp", help="Run as MCP stdio server for one Helium profile.")
    p_mcp.add_argument(
        "--profile",
        required=True,
        choices=sorted(ALLOWED_PROFILES),
        help=f"Helium profile to target ({', '.join(sorted(ALLOWED_PROFILES))}).",
    )

    p_status = sub.add_parser("status", help="Show connection status for configured Helium profile(s).")
    p_status.add_argument("--json", action="store_true", help="Output JSON.")

    p_call = sub.add_parser("call", help="Invoke a single browser tool directly from the CLI.")
    p_call.add_argument("--profile", required=True, choices=sorted(ALLOWED_PROFILES))
    p_call.add_argument("tool", help="Tool name (e.g. list_pages, take_snapshot).")
    p_call.add_argument("params", nargs="?", help="Optional JSON object of tool arguments.")

    parsed = parser.parse_args(args)
    if parsed.cmd == "mcp":
        return asyncio.run(MCPStdioServer(parsed.profile).run())
    if parsed.cmd == "status":
        return asyncio.run(run_status(as_json=parsed.json))
    if parsed.cmd == "call":
        return asyncio.run(run_call(parsed.profile, parsed.tool, parsed.params))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
