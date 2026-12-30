#!/usr/bin/env bun
// deps: none (Bun stdlib)
//
// Pre-commit PII & secret guardrail for public dotfiles repos.
// Scans added lines in `git diff --cached` against:
//   1. Built-in high-confidence secret/private-key markers
//   2. Optional untracked personal deny-list at ~/.config/dotfiles/deny-patterns.txt
//      (one pattern per line; `#` comments ignored; prefix `regex:` for regex,
//       otherwise matched as a case-insensitive literal substring).

import { existsSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

interface Rule {
  label: string;
  test: (line: string) => boolean;
}

const BUILTIN_RULES: Rule[] = [
  {
    label: "private-key-header",
    test: (l) => /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----/.test(l),
  },
  {
    label: "token-prefix",
    test: (l) => /\b(ghp_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_-]{16,}|sk-ant-[A-Za-z0-9_-]{20,}|sk-proj-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16})\b/.test(l),
  },
];

function loadDenyRules(): Rule[] {
  const denyPath =
    process.env.DOTFILES_DENY_PATTERNS?.trim() ||
    join(process.env.XDG_CONFIG_HOME?.trim() || join(homedir(), ".config"), "dotfiles", "deny-patterns.txt");
  const rules: Rule[] = [...BUILTIN_RULES];
  if (!existsSync(denyPath)) return rules;

  const lines = readFileSync(denyPath, "utf8").split(/\r?\n/);
  lines.forEach((raw, idx) => {
    const trimmed = raw.trim();
    if (!trimmed || trimmed.startsWith("#")) return;
    if (trimmed.startsWith("regex:")) {
      const expr = trimmed.slice(6).trim();
      if (!expr) return;
      const re = new RegExp(expr, "i");
      rules.push({
        label: `deny-patterns.txt:${idx + 1} (regex)`,
        test: (l) => re.test(l),
      });
    } else {
      const needle = trimmed.toLowerCase();
      rules.push({
        label: `deny-patterns.txt:${idx + 1} (literal)`,
        test: (l) => l.toLowerCase().includes(needle),
      });
    }
  });
  return rules;
}

function main(): number {
  const diffProc = Bun.spawnSync(["git", "diff", "--cached", "--unified=0", "--no-color", "--diff-filter=AM"], {
    stdout: "pipe",
    stderr: "pipe",
  });
  if (diffProc.exitCode !== 0) {
    console.error("pre-commit-pii-guard: git diff --cached failed");
    return 1;
  }

  const rules = loadDenyRules();
  const diffText = new TextDecoder().decode(diffProc.stdout);
  let currentFile = "";
  let lineNo = 0;
  const violations: string[] = [];

  for (const line of diffText.split(/\r?\n/)) {
    if (line.startsWith("+++ b/")) {
      currentFile = line.slice(6);
      continue;
    }
    const hunk = /^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
    if (hunk) {
      lineNo = Number(hunk[1]) - 1;
      continue;
    }
    if (!line.startsWith("+") || line.startsWith("+++")) continue;
    lineNo++;
    const added = line.slice(1);
    for (const rule of rules) {
      if (rule.test(added)) {
        violations.push(`${currentFile}:${lineNo} matched ${rule.label}`);
      }
    }
  }

  if (violations.length > 0) {
    console.error("BLOCKED by pre-commit PII/secret guard:");
    for (const v of violations) {
      console.error(`  - ${v}`);
    }
    console.error("Move personal/work/hardware values into ~/.config/dotfiles/local.env (or ~/.config/git/local).");
    console.error("Bypass only if intentional: git commit --no-verify");
    return 1;
  }
  return 0;
}

process.exit(main());
