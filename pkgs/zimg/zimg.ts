#!/usr/bin/env bun
// deps: none (Bun stdlib)
//
// zimg — save macOS clipboard image to the active Zellij pane's host
// (auto-detected from the focused tab/pane) and paste its path.
// Reads optional untracked ZM_HOSTS from ~/.config/dotfiles/local.env.

import {
  chmodSync,
  copyFileSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  statSync,
  unlinkSync,
} from "node:fs";
import { homedir, userInfo } from "node:os";
import { join } from "node:path";

const SSH_BIN = process.env.ZIMG_SSH_BIN || "ssh";
const ZELLIJ_BIN = process.env.ZIMG_ZELLIJ_BIN || "zellij";
const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;

const CLIPBOARD_JXA = `
ObjC.import("AppKit");
ObjC.import("Foundation");

function run(argv) {
  var outPath = argv[0];
  var pb = $.NSPasteboard.generalPasteboard;

  // 1. Direct PNG data
  var png = pb.dataForType($("public.png"));
  if (png && !png.isNil() && png.length > 0) {
    if (png.writeToFileAtomically($(outPath), true)) return "ok";
  }

  // 2. Direct TIFF or JPEG data -> convert to PNG
  var types = ["public.tiff", "public.jpeg"];
  for (var i = 0; i < types.length; i++) {
    var data = pb.dataForType($(types[i]));
    if (data && !data.isNil() && data.length > 0) {
      var rep = $.NSBitmapImageRep.imageRepWithData(data);
      if (rep && !rep.isNil()) {
        var encoded = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
        if (encoded && !encoded.isNil() && encoded.writeToFileAtomically($(outPath), true)) {
          return "ok";
        }
      }
    }
  }

  // 3. Copied image file URL in Finder
  var urlStr = pb.stringForType($("public.file-url"));
  if (urlStr && !urlStr.isNil()) {
    var url = $.NSURL.URLWithString(urlStr);
    if (url && !url.isNil()) {
      var filePath = ObjC.unwrap(url.path);
      if (/\\.(png|jpe?g|webp|gif|tiff?)$/i.test(filePath)) {
        var img = $.NSImage.alloc.initWithContentsOfFile($(filePath));
        if (img && !img.isNil()) {
          var tiff = img.TIFFRepresentation;
          if (tiff && !tiff.isNil()) {
            var imgRep = $.NSBitmapImageRep.imageRepWithData(tiff);
            if (imgRep && !imgRep.isNil()) {
              var out = imgRep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
              if (out && !out.isNil() && out.writeToFileAtomically($(outPath), true)) {
                return "ok";
              }
            }
          }
        }
      }
    }
  }

  return "none";
}
`;

const ZELLIJ_WINDOW_APPLESCRIPT = `
tell application "System Events"
  repeat with p in (every process whose name is "zellij")
    try
      return name of window 1 of p
    end try
  end repeat
end tell
`;

function parseEnvFile(filePath: string): Record<string, string> {
  let raw: string;
  try {
    raw = readFileSync(filePath, "utf8");
  } catch {
    return {};
  }
  const out: Record<string, string> = {};
  for (const rawLine of raw.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const stripped = line.startsWith("export ") ? line.slice(7).trim() : line;
    const eq = stripped.indexOf("=");
    if (eq <= 0) continue;
    const key = stripped.slice(0, eq).trim();
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) continue;
    let val = stripped.slice(eq + 1).trim();
    if (
      (val.startsWith('"') && val.endsWith('"') && val.length >= 2) ||
      (val.startsWith("'") && val.endsWith("'") && val.length >= 2)
    ) {
      val = val.slice(1, -1);
    } else {
      const hash = val.indexOf(" #");
      if (hash >= 0) val = val.slice(0, hash).trim();
    }
    out[key] = val;
  }
  return out;
}

function loadKnownHosts(): string[] {
  const xdgConfig = process.env.XDG_CONFIG_HOME || join(homedir(), ".config");
  const fileEnv = parseEnvFile(join(xdgConfig, "dotfiles", "local.env"));
  return (process.env.ZM_HOSTS ?? fileEnv.ZM_HOSTS ?? "")
    .trim()
    .split(/\s+/)
    .filter(Boolean);
}

function usage(): void {
  process.stdout.write(
    [
      "Usage:",
      "  zimg [host|local]   Save macOS clipboard image to the active Zellij pane's host",
      "                      (auto-detected from the focused tab/pane) and paste its path.",
      "",
    ].join("\n"),
  );
}

function validateName(label: string, value: string): void {
  if (!NAME_RE.test(value)) {
    process.stderr.write(`zimg: invalid ${label} ${JSON.stringify(value)}\n`);
    process.exit(1);
  }
}

async function runText(
  cmd: string[],
  stdin?: Uint8Array | ReturnType<typeof Bun.file>,
): Promise<{ code: number; stdout: string }> {
  try {
    const proc = Bun.spawn(cmd, {
      stdin,
      stdout: "pipe",
      stderr: "ignore",
    });
    const [stdout, code] = await Promise.all([
      new Response(proc.stdout).text(),
      proc.exited,
    ]);
    return { code, stdout };
  } catch {
    return { code: 1, stdout: "" };
  }
}

async function extractClipboardPng(outPath: string): Promise<boolean> {
  const { code, stdout } = await runText(
    ["/usr/bin/osascript", "-l", "JavaScript", "-", outPath],
    new TextEncoder().encode(CLIPBOARD_JXA),
  );
  if (code !== 0 || stdout.trim() !== "ok") return false;
  try {
    return statSync(outPath).size > 0;
  } catch {
    return false;
  }
}

async function detectSession(): Promise<string | null> {
  if (process.env.ZELLIJ_SESSION_NAME) return process.env.ZELLIJ_SESSION_NAME;

  const { stdout: sessOut } = await runText([
    ZELLIJ_BIN,
    "list-sessions",
    "--no-formatting",
  ]);
  const sessions = sessOut
    .split(/\r?\n/)
    .filter((l) => l.trim() && !l.includes("(EXITED"))
    .map((l) => l.trim().split(/\s+/)[0]!)
    .filter(Boolean);
  if (!sessions.length) return null;

  const { stdout: winRaw } = await runText([
    "/usr/bin/osascript",
    "-e",
    ZELLIJ_WINDOW_APPLESCRIPT,
  ]);
  const winTitle = winRaw.trim();
  if (winTitle) {
    let candidate = winTitle.startsWith("zellij: ") ? winTitle.slice(8) : winTitle;
    const sep = candidate.indexOf(" | ");
    if (sep >= 0) candidate = candidate.slice(0, sep);
    if (sessions.includes(candidate)) return candidate;
  }

  if (sessions.length === 1) return sessions[0]!;

  const checks = await Promise.all(
    sessions.map(async (s) => {
      const { stdout } = await runText([ZELLIJ_BIN, "-s", s, "action", "list-clients"]);
      const lines = stdout.split(/\r?\n/).filter((l) => l.trim());
      return lines.length > 1 ? s : null;
    }),
  );
  const attached = checks.filter((s): s is string => s !== null);
  if (attached.length === 1) return attached[0]!;

  return sessions[0]!;
}

async function detectHost(session: string, knownHosts: string[]): Promise<string> {
  const { stdout: tabOut } = await runText([
    ZELLIJ_BIN,
    "-s",
    session,
    "action",
    "current-tab-info",
  ]);
  const nameLine = tabOut.split(/\r?\n/).find((l) => l.startsWith("name: "));
  if (nameLine) {
    const tabName = nameLine.slice(6).trim();
    const colon = tabName.indexOf(":");
    if (colon > 0) {
      const prefix = tabName.slice(0, colon);
      if (knownHosts.includes(prefix)) return prefix;
    }
  }

  const { stdout: clientsOut } = await runText([
    ZELLIJ_BIN,
    "-s",
    session,
    "action",
    "list-clients",
  ]);
  const clientLines = clientsOut.split(/\r?\n/).filter((l) => l.trim());
  if (clientLines.length >= 2) {
    const fields = clientLines[1]!.trim().split(/\s+/);
    const cmd = ` ${fields.slice(2).join(" ")} `;
    for (const h of knownHosts) {
      const zmMatch = cmd.includes(` zm ${h} `) || cmd.includes(` zm ${h}:`);
      const sshIdx = cmd.indexOf(" ssh ");
      const sshMatch =
        sshIdx >= 0 &&
        (cmd.slice(sshIdx + 4).includes(` ${h} `) ||
          cmd.slice(sshIdx + 4).includes(` ${h}:`));
      if (zmMatch || sshMatch) return h;
    }
  }

  return "local";
}

function formatTimestamp(now: Date): string {
  const pad = (n: number) => String(n).padStart(2, "0");
  return (
    `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-` +
    `${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`
  );
}

function pruneOldLocalImages(dir: string): void {
  const cutoff = Date.now() - 24 * 60 * 60 * 1000;
  try {
    for (const entry of readdirSync(dir)) {
      if (!entry.startsWith("img-") || !entry.endsWith(".png")) continue;
      const full = join(dir, entry);
      try {
        if (statSync(full).mtimeMs < cutoff) unlinkSync(full);
      } catch {
        // Ignore racing/vanished files.
      }
    }
  } catch {
    // Ignore unreadable dir.
  }
}

async function main(): Promise<number> {
  const arg = process.argv[2] ?? "";
  let explicitHost = "";
  if (arg === "-h" || arg === "--help") {
    usage();
    return 0;
  } else if (arg) {
    explicitHost = arg;
    validateName("host", explicitHost);
  }

  const tmpDir = mkdtempSync("/tmp/zimg-");
  chmodSync(tmpDir, 0o700);
  const tmpPng = join(tmpDir, "clip.png");

  try {
    const ok = await extractClipboardPng(tmpPng);
    if (!ok) {
      process.stderr.write("No image in clipboard\n");
      return 1;
    }
    chmodSync(tmpPng, 0o600);

    const sizeBytes = statSync(tmpPng).size;
    const sizeKb = Math.floor((sizeBytes + 1023) / 1024);

    const session = await detectSession();
    const knownHosts = loadKnownHosts();
    const host =
      explicitHost || (session ? await detectHost(session, knownHosts) : "local");

    const fname = `img-${formatTimestamp(new Date())}-${process.pid}.png`;
    let destPath: string;

    if (host === "local") {
      const user = process.env.USER || userInfo().username;
      const localDir = `/tmp/clip-${user}`;
      mkdirSync(localDir, { recursive: true, mode: 0o700 });
      chmodSync(localDir, 0o700);
      pruneOldLocalImages(localDir);
      destPath = join(localDir, fname);
      copyFileSync(tmpPng, destPath);
      chmodSync(destPath, 0o600);
    } else {
      // Remote $USER/$d/$f expand on the target host; fname is generated safely above.
      // ControlMaster=no reuses an existing ControlMaster without ever creating a poisoned one.
      const remoteCmd =
        'umask 077 && d="/tmp/clip-$USER" && mkdir -p "$d" && chmod 700 "$d" && ' +
        '{ find "$d" -maxdepth 1 -name "img-*.png" -mmin +1440 -delete 2>/dev/null || true; } && ' +
        `f="$d/${fname}" && cat > "$f" && printf "%s\\n" "$f"`;
      const { code, stdout } = await runText(
        [
          SSH_BIN,
          "-o",
          "BatchMode=yes",
          "-o",
          "ConnectTimeout=5",
          "-o",
          "ControlMaster=no",
          "-o",
          "ClearAllForwardings=yes",
          "-o",
          "ForwardAgent=no",
          "--",
          host,
          remoteCmd,
        ],
        Bun.file(tmpPng),
      );
      destPath = stdout.trim();
      if (code !== 0 || !destPath) {
        process.stderr.write(`Failed to upload image to ${host}\n`);
        return 1;
      }
    }

    if (session) {
      await runText([ZELLIJ_BIN, "-s", session, "action", "paste", `${destPath} `]);
    } else {
      process.stdout.write(`${destPath}\n`);
    }

    if (host === "local") {
      process.stdout.write(`Pasted ${destPath} (${sizeKb} KB)\n`);
    } else {
      process.stdout.write(`Pasted ${host}:${destPath} (${sizeKb} KB)\n`);
    }
    return 0;
  } finally {
    rmSync(tmpDir, { recursive: true, force: true });
  }
}

process.exit(await main());
