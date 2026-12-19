#!/usr/bin/env python3
"""Browserpass v3 Native Messaging Host backed by Clipper and KeePassXC."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import struct
import subprocess
import sys

VERSION_CODE = 3001002  # Browserpass native host protocol v3.1.2
MAX_REQUEST_BYTES = 16 * 1024 * 1024
DEFAULT_STORE_PATH = "clipper+keepassxc"

CLIPPER_BIN = os.environ.get(
    "BROWSERPASS_CLIPPER", os.path.expanduser("~/.local/bin/clipper")
)
KEEPASSXC_DB = os.environ.get(
    "BROWSERPASS_KEEPASSXC_DB",
    os.path.expanduser("~/.local/share/keepassxc/work.kdbx"),
)
KEEPASSXC_KEYCHAIN = os.environ.get(
    "BROWSERPASS_KEEPASSXC_KEYCHAIN", "keepassxc-work"
)
SECURITY_BIN = os.environ.get("BROWSERPASS_SECURITY_BIN", "/usr/bin/security")

USERNAME_LINE_RE = re.compile(r"^(login|username|user)\s*:", re.IGNORECASE | re.MULTILINE)


def find_keepassxc_cli():
    override = os.environ.get("BROWSERPASS_KEEPASSXC_CLI")
    if override:
        return override
    for candidate in (
        "/opt/homebrew/bin/keepassxc-cli",
        "/Applications/KeePassXC.app/Contents/MacOS/keepassxc-cli",
        shutil.which("keepassxc-cli"),
    ):
        if candidate and os.access(candidate, os.X_OK):
            return candidate
    return None


def send_raw(payload):
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    sys.stdout.buffer.write(struct.pack("<I", len(body)))
    sys.stdout.buffer.write(body)
    sys.stdout.buffer.flush()


def send_ok(data):
    send_raw({"status": "ok", "version": VERSION_CODE, "data": data})


def send_error(code, params):
    send_raw(
        {
            "status": "error",
            "code": code,
            "version": VERSION_CODE,
            "params": params,
        }
    )
    sys.exit(code)


def read_request():
    raw_len = sys.stdin.buffer.read(4)
    if len(raw_len) < 4:
        send_error(
            10,
            {
                "message": "Unable to parse the length of the browser request",
                "error": "unexpected EOF",
            },
        )
    (length,) = struct.unpack("<I", raw_len)
    if length == 0 or length > MAX_REQUEST_BYTES:
        send_error(
            10,
            {
                "message": "Unable to parse the length of the browser request",
                "error": f"invalid request length: {length}",
            },
        )
    raw_body = sys.stdin.buffer.read(length)
    if len(raw_body) < length:
        send_error(
            11,
            {
                "message": "Unable to parse the browser request",
                "error": "truncated request body",
            },
        )
    try:
        req = json.loads(raw_body.decode("utf-8"))
        if not isinstance(req, dict):
            raise ValueError("request must be a JSON object")
        return req
    except Exception as exc:
        send_error(
            11,
            {
                "message": "Unable to parse the browser request",
                "error": str(exc),
            },
        )


def store_mode(store_path):
    key = (store_path or "").strip().lower()
    if key in ("clipper", "personal"):
        return "clipper"
    if key in ("keepassxc", "kp", "work"):
        return "keepassxc"
    return "both"


def get_stores(req):
    settings = req.get("settings") or {}
    stores = settings.get("stores") or {}
    return stores if isinstance(stores, dict) else {}


def list_clipper_raw():
    if not os.access(CLIPPER_BIN, os.X_OK):
        return []
    res = subprocess.run(
        [CLIPPER_BIN, "passwords", "list"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"clipper exited {res.returncode}")
    entries = json.loads(res.stdout or "[]")
    return entries if isinstance(entries, list) else []


def get_keepassxc_master_password():
    res = subprocess.run(
        [SECURITY_BIN, "find-generic-password", "-s", KEEPASSXC_KEYCHAIN, "-w"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if res.returncode != 0:
        return None
    return res.stdout.rstrip("\r\n") + "\n"


def list_keepassxc_entries():
    kp_cli = find_keepassxc_cli()
    if not kp_cli or not os.path.isfile(KEEPASSXC_DB):
        return []
    master_pw = get_keepassxc_master_password()
    if master_pw is None:
        return []
    res = subprocess.run(
        [kp_cli, "ls", "-q", "-R", "-f", KEEPASSXC_DB],
        input=master_pw,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if res.returncode != 0:
        return []
    out = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line or line.endswith("/") or line.startswith("Recycle Bin/"):
            continue
        out.append(line.lstrip("/"))
    return out


def list_files_for_stores(stores):
    modes = {
        store_id: store_mode((store or {}).get("path"))
        for store_id, store in stores.items()
    }
    need_clipper = any(m in ("clipper", "both") for m in modes.values())
    need_kp = any(m in ("keepassxc", "both") for m in modes.values())

    clipper_names = []
    kp_names = []
    clipper_err = None

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_clipper = pool.submit(list_clipper_raw) if need_clipper else None
        fut_kp = pool.submit(list_keepassxc_entries) if need_kp else None

        if fut_clipper is not None:
            try:
                for item in fut_clipper.result():
                    name = str((item or {}).get("name") or "").lstrip("/")
                    if name:
                        clipper_names.append(name)
            except Exception as exc:
                clipper_err = exc

        if fut_kp is not None:
            try:
                kp_names = fut_kp.result()
            except Exception:
                kp_names = []

    if need_clipper and clipper_err is not None and not kp_names:
        raise clipper_err

    result = {}
    for store_id, mode in modes.items():
        files = []
        if mode in ("clipper", "both"):
            files.extend(f"{name}.gpg" for name in clipper_names)
        if mode == "both":
            files.extend(f"kp/{name}.gpg" for name in kp_names)
        elif mode == "keepassxc":
            files.extend(f"{name}.gpg" for name in kp_names)
        result[store_id] = sorted(set(files))
    return result


def handle_configure(req):
    stores = get_stores(req)
    data = {
        "defaultStore": {"path": "", "settings": ""},
        "storeSettings": {},
    }
    if stores:
        for store_id in stores:
            data["storeSettings"][store_id] = "{}"
    else:
        data["defaultStore"] = {"path": DEFAULT_STORE_PATH, "settings": "{}"}
    send_ok(data)


def handle_list(req):
    stores = get_stores(req)
    try:
        files = list_files_for_stores(stores)
    except Exception as exc:
        send_error(
            18,
            {
                "message": "Unable to list files in the password store",
                "action": "list",
                "error": str(exc),
            },
        )
    send_ok({"files": files})


def handle_tree(req):
    stores = get_stores(req)
    try:
        files_map = list_files_for_stores(stores)
    except Exception as exc:
        send_error(
            25,
            {
                "message": "Unable to list directories in the password store",
                "action": "tree",
                "error": str(exc),
            },
        )
    directories = {}
    for store_id, files in files_map.items():
        dirs = set()
        for fpath in files:
            parts = fpath.split("/")[:-1]
            for i in range(1, len(parts) + 1):
                dirs.add("/".join(parts[:i]))
        directories[store_id] = sorted(dirs)
    send_ok({"directories": directories})


def fetch_clipper(entry_name):
    res = subprocess.run(
        [CLIPPER_BIN, "passwords", "get", "--", entry_name],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"clipper exited {res.returncode}")
    contents = res.stdout
    if not contents:
        raise RuntimeError("empty password entry")

    # If Clipper's list metadata includes a username and the entry body doesn't
    # already declare one, append it so Browserpass fills both username & password.
    if not USERNAME_LINE_RE.search(contents):
        try:
            for item in list_clipper_raw():
                if str((item or {}).get("name") or "").lstrip("/") == entry_name:
                    uname = str((item or {}).get("username") or "").strip()
                    if uname:
                        if not contents.endswith("\n"):
                            contents += "\n"
                        contents += f"username: {uname}\n"
                    break
        except Exception:
            pass
    return contents


def fetch_keepassxc(entry_name):
    kp_cli = find_keepassxc_cli()
    if not kp_cli:
        raise RuntimeError("keepassxc-cli not found")
    if not os.path.isfile(KEEPASSXC_DB):
        raise RuntimeError("KeePassXC database not found")
    master_pw = get_keepassxc_master_password()
    if master_pw is None:
        raise RuntimeError("KeePassXC Keychain item not found")

    res = subprocess.run(
        [
            kp_cli,
            "show",
            "-q",
            "-s",
            "-a",
            "UserName",
            "-a",
            "URL",
            "-a",
            "Password",
            "--",
            KEEPASSXC_DB,
            entry_name,
        ],
        input=master_pw,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"keepassxc-cli exited {res.returncode}")

    lines = res.stdout.splitlines()
    username = lines[0].strip() if len(lines) >= 1 else ""
    url = lines[1].strip() if len(lines) >= 2 else ""
    password = "\n".join(lines[2:]) if len(lines) >= 3 else ""

    out_lines = [password]
    if username:
        out_lines.append(f"username: {username}")
    if url:
        out_lines.append(f"url: {url}")

    # Include TOTP seed when present in KeePassXC.
    otp_res = subprocess.run(
        [kp_cli, "show", "-q", "-s", "-a", "otp", "--", KEEPASSXC_DB, entry_name],
        input=master_pw,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if otp_res.returncode == 0:
        otp_val = otp_res.stdout.strip()
        if otp_val.startswith("otpauth://"):
            out_lines.append(otp_val)

    return "\n".join(out_lines) + "\n"


def handle_fetch(req):
    rel_file = str(req.get("file") or "")
    if not rel_file.endswith(".gpg"):
        send_error(
            23,
            {
                "message": "The requested password file does not have the expected '.gpg' extension",
                "action": "fetch",
                "file": rel_file,
            },
        )
    stores = get_stores(req)
    store_id = str(req.get("storeId") or "")
    if store_id not in stores:
        send_error(
            20,
            {
                "message": "The password store is not present in the list of stores",
                "action": "fetch",
                "storeId": store_id,
            },
        )

    entry_name = rel_file[:-4].lstrip("/")
    if not entry_name or "\x00" in entry_name or ".." in entry_name.split("/"):
        send_error(
            24,
            {
                "message": "Invalid password entry path",
                "action": "fetch",
                "file": rel_file,
                "storeId": store_id,
            },
        )

    store = stores[store_id] or {}
    mode = store_mode(store.get("path"))
    try:
        if mode == "keepassxc":
            contents = fetch_keepassxc(entry_name)
        elif mode == "both" and entry_name.startswith("kp/"):
            contents = fetch_keepassxc(entry_name[3:])
        else:
            contents = fetch_clipper(entry_name)
    except Exception as exc:
        send_error(
            24,
            {
                "message": "Unable to decrypt the password file",
                "action": "fetch",
                "error": str(exc),
                "file": rel_file,
                "storeId": store_id,
                "storeName": str(store.get("name") or ""),
                "storePath": str(store.get("path") or ""),
            },
        )

    send_ok({"contents": contents})


def main():
    req = read_request()
    action = str(req.get("action") or "")
    if action == "configure":
        handle_configure(req)
    elif action == "list":
        handle_list(req)
    elif action == "tree":
        handle_tree(req)
    elif action == "fetch":
        handle_fetch(req)
    elif action == "echo":
        send_raw(req.get("echoResponse"))
    elif action in ("save", "delete"):
        send_error(
            12,
            {
                "message": "Store is read-only in Browserpass; edit entries in Clipper or KeePassXC",
                "action": action,
            },
        )
    else:
        send_error(
            12,
            {
                "message": "Invalid request action",
                "action": action,
            },
        )


if __name__ == "__main__":
    main()
