#!/usr/bin/env bun
// deps: none (Bun stdlib + bun:sqlite)
//
// Structured SQLite store for recurring security, maintenance, and PQC sweeps.
// Keeps host snapshots, CVE tracking (watching/patched/unaffected), open
// actions, and dated run history in ~/.local/state/security-sweep/audit.db so
// sweep runs stay compact without an ever-growing markdown log.

import { Database } from "bun:sqlite";
import { chmodSync, existsSync, mkdirSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";

const VALID_CVE_STATUS = new Set(["watching", "patched", "unaffected"]);
const VALID_RUN_KIND = new Set(["weekly", "radar", "manual"]);

function defaultDbPath(): string {
  const override = process.env.SECURITY_SWEEP_DB?.trim();
  if (override) return override;
  const stateHome = process.env.XDG_STATE_HOME?.trim() || join(homedir(), ".local", "state");
  return join(stateHome, "security-sweep", "audit.db");
}

function nowIso(): string {
  return new Date().toISOString().replace(/\.\d{3}Z$/, "Z");
}

function todayIso(): string {
  return new Date().toISOString().slice(0, 10);
}

const SCHEMA_SQL = `
CREATE TABLE IF NOT EXISTS hosts (
  name TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  os_kernel TEXT NOT NULL DEFAULT '',
  generation TEXT NOT NULL DEFAULT '',
  notes TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cves (
  id TEXT PRIMARY KEY,
  status TEXT NOT NULL CHECK (status IN ('watching', 'patched', 'unaffected')),
  severity TEXT NOT NULL DEFAULT '',
  affected TEXT NOT NULL DEFAULT '',
  summary TEXT NOT NULL DEFAULT '',
  first_seen TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS actions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scope TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done')),
  title TEXT NOT NULL,
  command TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  closed_at TEXT
);

CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_date TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('weekly', 'radar', 'manual')),
  hosts_checked TEXT NOT NULL,
  summary TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cves_status ON cves(status);
CREATE INDEX IF NOT EXISTS idx_actions_status ON actions(status);
CREATE INDEX IF NOT EXISTS idx_runs_date ON runs(run_date DESC, id DESC);
`;

function openDb(dbPath: string, readonly = false): Database {
  if (!readonly) {
    const dir = dirname(dbPath);
    mkdirSync(dir, { recursive: true, mode: 0o700 });
    try {
      chmodSync(dir, 0o700);
    } catch {}
  }
  const existed = existsSync(dbPath);
  const db = new Database(dbPath, readonly ? { readonly: true } : { create: true });
  if (!readonly) {
    if (!existed) {
      try {
        chmodSync(dbPath, 0o600);
      } catch {}
    }
    db.exec("PRAGMA journal_mode = WAL; PRAGMA foreign_keys = ON;");
    db.exec(SCHEMA_SQL);
  }
  return db;
}

interface ParsedArgs {
  flags: Record<string, string | boolean>;
  positionals: string[];
}

function parseArgs(argv: string[]): ParsedArgs {
  const flags: Record<string, string | boolean> = {};
  const positionals: string[] = [];
  for (let i = 0; i < argv.length; i++) {
    const tok = argv[i]!;
    if (tok === "--") {
      positionals.push(...argv.slice(i + 1));
      break;
    }
    if (tok.startsWith("--")) {
      const eq = tok.indexOf("=");
      if (eq >= 0) {
        flags[tok.slice(2, eq)] = tok.slice(eq + 1);
      } else {
        const key = tok.slice(2);
        const next = argv[i + 1];
        if (next !== undefined && !next.startsWith("--")) {
          flags[key] = next;
          i++;
        } else {
          flags[key] = true;
        }
      }
    } else if (tok === "-h") {
      flags.help = true;
    } else {
      positionals.push(tok);
    }
  }
  return { flags, positionals };
}

function strFlag(flags: Record<string, string | boolean>, key: string): string | undefined {
  const v = flags[key];
  return typeof v === "string" ? v : undefined;
}

function boolFlag(flags: Record<string, string | boolean>, key: string): boolean {
  return flags[key] === true || flags[key] === "true" || flags[key] === "1";
}

function intFlag(flags: Record<string, string | boolean>, key: string, fallback: number): number {
  const raw = strFlag(flags, key);
  if (raw === undefined) return fallback;
  const n = Number(raw);
  if (!Number.isInteger(n) || n < 0) {
    throw new Error(`--${key} must be a non-negative integer`);
  }
  return n;
}

function reqStr(flags: Record<string, string | boolean>, key: string): string {
  const v = strFlag(flags, key)?.trim();
  if (!v) throw new Error(`missing required flag --${key}`);
  return v;
}

function printUsage(): void {
  console.log(`Usage: security-sweep [--db PATH] <command> [args...]

Commands:
  init
  summary [--runs N] [--json]
  host set <name> --status <text> [--os <text>] [--gen <text>] [--notes <text>]
  host list [--json]
  host rm <name>
  cve set <id> --status <watching|patched|unaffected> [--severity <text>] [--affected <text>] [--summary <text>] [--first-seen YYYY-MM-DD]
  cve get <id> [--json]
  cve list [--status <watching|patched|unaffected>] [--q <text>] [--limit N] [--json]
  action add --scope <scope> --title <text> [--cmd <text>] [--status open|done]
  action done <id>
  action reopen <id>
  action list [--all] [--scope <scope>] [--json]
  run add [--date YYYY-MM-DD] --kind <weekly|radar|manual> --hosts <text> --summary <text>
  run list [--limit N] [--json]
  sql "<SELECT ...>" [--json]`);
}

function main(argv: string[]): number {
  const { flags, positionals } = parseArgs(argv);
  if (boolFlag(flags, "help") || positionals.length === 0) {
    printUsage();
    return 0;
  }

  const dbPath = strFlag(flags, "db") || defaultDbPath();
  const asJson = boolFlag(flags, "json");
  const cmd = positionals[0]!;
  const sub = positionals[1];

  if (cmd === "init") {
    const db = openDb(dbPath);
    db.close();
    console.log(dbPath);
    return 0;
  }

  if (cmd === "sql") {
    const query = positionals[1];
    if (!query) throw new Error("sql requires a SELECT query argument");
    const db = openDb(dbPath, true);
    try {
      const rows = db.query(query).all();
      console.log(JSON.stringify(rows, null, 2));
    } finally {
      db.close();
    }
    return 0;
  }

  const db = openDb(dbPath);
  try {
    if (cmd === "summary") {
      const runLimit = intFlag(flags, "runs", 3);
      const hosts = db.query("SELECT * FROM hosts ORDER BY name").all() as Array<Record<string, string>>;
      const actions = db
        .query("SELECT * FROM actions WHERE status = 'open' ORDER BY id")
        .all() as Array<Record<string, unknown>>;
      const watching = db
        .query("SELECT * FROM cves WHERE status = 'watching' ORDER BY updated_at DESC, id")
        .all() as Array<Record<string, string>>;
      const runs = db
        .query("SELECT * FROM runs ORDER BY run_date DESC, id DESC LIMIT ?")
        .all(runLimit) as Array<Record<string, unknown>>;
      const counts = db
        .query("SELECT status, COUNT(*) as n FROM cves GROUP BY status")
        .all() as Array<{ status: string; n: number }>;

      if (asJson) {
        console.log(
          JSON.stringify(
            { db: dbPath, hosts, open_actions: actions, watching_cves: watching, recent_runs: runs, cve_counts: counts },
            null,
            2,
          ),
        );
        return 0;
      }

      const lastRunDate = runs[0]?.run_date ?? "never";
      const cveSummary = counts.map((c) => `${c.status}=${c.n}`).join(", ") || "none";
      console.log(`DB: ${dbPath}`);
      console.log(`Last run: ${lastRunDate} | CVEs: ${cveSummary}`);
      console.log("");

      console.log("=== HOSTS ===");
      for (const h of hosts) {
        console.log(`- ${h.name}: [${h.status}] ${h.os_kernel}${h.generation ? ` | ${h.generation}` : ""}`);
        if (h.notes) console.log(`  ${h.notes}`);
      }
      if (hosts.length === 0) console.log("(none)");
      console.log("");

      console.log(`=== OPEN ACTIONS (${actions.length}) ===`);
      for (const a of actions) {
        console.log(`- #${a.id} [${a.scope}] ${a.title}`);
        if (a.command) console.log(`  cmd: ${a.command}`);
      }
      if (actions.length === 0) console.log("(none)");
      console.log("");

      console.log(`=== WATCHING CVES / ITEMS (${watching.length}) ===`);
      for (const c of watching) {
        const meta = [c.severity, c.affected].filter(Boolean).join(" / ");
        console.log(`- ${c.id}${meta ? ` (${meta})` : ""}: ${c.summary}`);
      }
      if (watching.length === 0) console.log("(none)");
      console.log("");

      console.log(`=== RECENT RUNS (last ${runs.length}) ===`);
      for (const r of runs) {
        console.log(`- ${r.run_date} [${r.kind}] (${r.hosts_checked}): ${r.summary}`);
      }
      if (runs.length === 0) console.log("(none)");
      return 0;
    }

    if (cmd === "host") {
      if (sub === "set") {
        const name = positionals[2];
        if (!name) throw new Error("host set requires <name>");
        const existing = db.query("SELECT * FROM hosts WHERE name = ?").get(name) as
          | Record<string, string>
          | null;
        const status = strFlag(flags, "status") ?? existing?.status;
        if (!status) throw new Error("host set requires --status for a new host");
        const osKernel = strFlag(flags, "os") ?? existing?.os_kernel ?? "";
        const gen = strFlag(flags, "gen") ?? existing?.generation ?? "";
        const notes = strFlag(flags, "notes") ?? existing?.notes ?? "";
        db.query(
          `INSERT INTO hosts (name, status, os_kernel, generation, notes, updated_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(name) DO UPDATE SET
             status = excluded.status,
             os_kernel = excluded.os_kernel,
             generation = excluded.generation,
             notes = excluded.notes,
             updated_at = excluded.updated_at`,
        ).run(name, status, osKernel, gen, notes, nowIso());
        console.log(`host ${name} updated`);
        return 0;
      }
      if (sub === "list") {
        const rows = db.query("SELECT * FROM hosts ORDER BY name").all() as Array<Record<string, string>>;
        if (asJson) {
          console.log(JSON.stringify(rows, null, 2));
        } else {
          for (const h of rows) {
            console.log(`${h.name}\t${h.status}\t${h.os_kernel}\t${h.generation}`);
          }
        }
        return 0;
      }
      if (sub === "rm") {
        const name = positionals[2];
        if (!name) throw new Error("host rm requires <name>");
        db.query("DELETE FROM hosts WHERE name = ?").run(name);
        console.log(`host ${name} removed`);
        return 0;
      }
      throw new Error(`unknown host subcommand: ${sub ?? "(none)"}`);
    }

    if (cmd === "cve") {
      if (sub === "set") {
        const id = positionals[2];
        if (!id) throw new Error("cve set requires <id>");
        const existing = db.query("SELECT * FROM cves WHERE id = ?").get(id) as
          | Record<string, string>
          | null;
        const status = strFlag(flags, "status") ?? existing?.status;
        if (!status || !VALID_CVE_STATUS.has(status)) {
          throw new Error("--status must be one of: watching, patched, unaffected");
        }
        const severity = strFlag(flags, "severity") ?? existing?.severity ?? "";
        const affected = strFlag(flags, "affected") ?? existing?.affected ?? "";
        const summary = strFlag(flags, "summary") ?? existing?.summary ?? "";
        const firstSeen = strFlag(flags, "first-seen") ?? existing?.first_seen ?? todayIso();
        db.query(
          `INSERT INTO cves (id, status, severity, affected, summary, first_seen, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
             status = excluded.status,
             severity = excluded.severity,
             affected = excluded.affected,
             summary = excluded.summary,
             updated_at = excluded.updated_at`,
        ).run(id, status, severity, affected, summary, firstSeen, nowIso());
        console.log(`cve ${id} -> ${status}`);
        return 0;
      }
      if (sub === "get") {
        const id = positionals[2];
        if (!id) throw new Error("cve get requires <id>");
        const row = db.query("SELECT * FROM cves WHERE id = ?").get(id) as Record<string, string> | null;
        if (!row) {
          console.error(`not found: ${id}`);
          return 1;
        }
        if (asJson) {
          console.log(JSON.stringify(row, null, 2));
        } else {
          console.log(`${row.id} [${row.status}] ${row.severity} (${row.affected}): ${row.summary}`);
        }
        return 0;
      }
      if (sub === "list") {
        const status = strFlag(flags, "status");
        const q = strFlag(flags, "q");
        const limit = intFlag(flags, "limit", 100);
        const clauses: string[] = [];
        const params: (string | number)[] = [];
        if (status) {
          if (!VALID_CVE_STATUS.has(status)) throw new Error(`invalid status: ${status}`);
          clauses.push("status = ?");
          params.push(status);
        }
        if (q) {
          clauses.push("(id LIKE ? OR affected LIKE ? OR summary LIKE ?)");
          const pat = `%${q}%`;
          params.push(pat, pat, pat);
        }
        const where = clauses.length ? `WHERE ${clauses.join(" AND ")}` : "";
        params.push(limit);
        const rows = db
          .query(`SELECT * FROM cves ${where} ORDER BY updated_at DESC, id LIMIT ?`)
          .all(...params) as Array<Record<string, string>>;
        if (asJson) {
          console.log(JSON.stringify(rows, null, 2));
        } else {
          for (const c of rows) {
            console.log(`${c.id}\t${c.status}\t${c.severity}\t${c.affected}\t${c.summary}`);
          }
        }
        return 0;
      }
      throw new Error(`unknown cve subcommand: ${sub ?? "(none)"}`);
    }

    if (cmd === "action") {
      if (sub === "add") {
        const scope = reqStr(flags, "scope");
        const title = reqStr(flags, "title");
        const command = strFlag(flags, "cmd") ?? "";
        const status = strFlag(flags, "status") ?? "open";
        if (status !== "open" && status !== "done") throw new Error("--status must be open or done");
        const ts = nowIso();
        const closedAt = status === "done" ? ts : null;
        const info = db
          .query(
            "INSERT INTO actions (scope, status, title, command, created_at, closed_at) VALUES (?, ?, ?, ?, ?, ?)",
          )
          .run(scope, status, title, command, ts, closedAt);
        console.log(`action #${info.lastInsertRowid} added (${status})`);
        return 0;
      }
      if (sub === "done" || sub === "reopen") {
        const id = Number(positionals[2]);
        if (!Number.isInteger(id) || id <= 0) throw new Error(`action ${sub} requires numeric <id>`);
        const info =
          sub === "done"
            ? db.query("UPDATE actions SET status = 'done', closed_at = ? WHERE id = ?").run(nowIso(), id)
            : db.query("UPDATE actions SET status = 'open', closed_at = NULL WHERE id = ?").run(id);
        if (info.changes === 0) throw new Error(`action #${id} not found`);
        console.log(`action #${id} -> ${sub === "done" ? "done" : "open"}`);
        return 0;
      }
      if (sub === "list") {
        const showAll = boolFlag(flags, "all");
        const scope = strFlag(flags, "scope");
        const clauses: string[] = [];
        const params: string[] = [];
        if (!showAll) clauses.push("status = 'open'");
        if (scope) {
          clauses.push("scope = ?");
          params.push(scope);
        }
        const where = clauses.length ? `WHERE ${clauses.join(" AND ")}` : "";
        const rows = db
          .query(`SELECT * FROM actions ${where} ORDER BY status DESC, id`)
          .all(...params) as Array<Record<string, unknown>>;
        if (asJson) {
          console.log(JSON.stringify(rows, null, 2));
        } else {
          for (const a of rows) {
            console.log(`#${a.id}\t[${a.status}]\t[${a.scope}]\t${a.title}${a.command ? `\tcmd=${a.command}` : ""}`);
          }
        }
        return 0;
      }
      throw new Error(`unknown action subcommand: ${sub ?? "(none)"}`);
    }

    if (cmd === "run") {
      if (sub === "add") {
        const runDate = strFlag(flags, "date") || todayIso();
        const kind = reqStr(flags, "kind");
        if (!VALID_RUN_KIND.has(kind)) throw new Error("--kind must be one of: weekly, radar, manual");
        const hostsChecked = reqStr(flags, "hosts");
        const summary = reqStr(flags, "summary");
        const info = db
          .query(
            "INSERT INTO runs (run_date, kind, hosts_checked, summary, created_at) VALUES (?, ?, ?, ?, ?)",
          )
          .run(runDate, kind, hostsChecked, summary, nowIso());
        console.log(`run #${info.lastInsertRowid} logged (${runDate}, ${kind})`);
        return 0;
      }
      if (sub === "list") {
        const limit = intFlag(flags, "limit", 5);
        const rows = db
          .query("SELECT * FROM runs ORDER BY run_date DESC, id DESC LIMIT ?")
          .all(limit) as Array<Record<string, unknown>>;
        if (asJson) {
          console.log(JSON.stringify(rows, null, 2));
        } else {
          for (const r of rows) {
            console.log(`#${r.id}\t${r.run_date}\t[${r.kind}]\t${r.hosts_checked}\t${r.summary}`);
          }
        }
        return 0;
      }
      throw new Error(`unknown run subcommand: ${sub ?? "(none)"}`);
    }

    throw new Error(`unknown command: ${cmd}`);
  } finally {
    db.close();
  }
}

try {
  process.exit(main(process.argv.slice(2)));
} catch (err) {
  console.error(`security-sweep: ${err instanceof Error ? err.message : String(err)}`);
  process.exit(2);
}
