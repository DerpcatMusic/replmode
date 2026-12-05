#!/usr/bin/env python3
"""replmode-guard: universal PreToolUse + SessionStart hook for Antigravity, Claude Code & Codex.

Three enforcement modes (`--mode` or `REPLMODE_GUARD_MODE`):
  - `hybrid` (default, recommended):
      * Native-allowed commands (daemons, builds, tests, mutating git, repo scripts) -> Allow untouched.
      * Unbounded >250-line reads, native Grep/Glob, and raw file-dump/search shell commands
        (`cat`, `head`, `tail`, `nl`, `sed -n`, `rg`, `grep`, `find`, `fd`, `tree`) -> Deny + redirect
        to `codemode_run` so the agent uses persistent L2 REPL, hybrid FTS5, and LSP.
      * All other shell commands (`git log/diff/show`, `curl`, `jq`, piped/compound commands,
        `python3 -c`, `kubectl`, etc.) -> Transparently Auto-Convert via `overwrite` (Antigravity)
        or `updatedInput` (Claude Code / Codex) into `replmode-exec --b64 <cmd>`.
        Zero wasted LLM round-trip + automatic FTS5/stash compression on large outputs!
  - `strict`:
      * Denies ALL non-native-allowed shell commands and unbounded reads, redirecting to `codemode_run`.
  - `auto`:
      * Auto-converts ALL non-native-allowed shell commands through `replmode-exec` (zero shell denials)
        while still guarding unbounded >250-line text reads.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any

from .exec_wrap import encode_cmd_b64

DEFAULT_MAX_LINES = int(os.environ.get("REPLMODE_GUARD_MAX_LINES", "250"))
DEFAULT_MAX_BYTES = int(os.environ.get("REPLMODE_GUARD_MAX_BYTES", "16384"))
DEFAULT_MODE = os.environ.get("REPLMODE_GUARD_MODE", "hybrid").strip().lower()

EXEMPT_EXTS = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico", ".svg",
    ".pdf", ".mp3", ".wav", ".flac", ".ogg", ".m4a", ".mp4", ".webm", ".mov", ".avi",
}
EXEMPT_NAMES = {
    "SKILL.md", "RULES.md", "AGENTS.md", "GEMINI.md", "CLAUDE.md",
    "Cargo.toml", "package.json", "pyproject.toml",
}

# Long-running / daemon / build / test / mutating-infra executables that stay native.
ALLOWED_RUN_BINS = {
    "build-slot", "blaze", "blaze-v2", "matari", "refinery", "wt", "jj", "jj-mega",
    "copybara", "cmake", "ninja", "make", "meson", "pytest", "docker", "podman",
    "systemctl", "journalctl", "systemd-run", "sudo", "ssh", "scp", "rsync", "gh",
    "cargo-mutants", "cargo-nextest", "miri", "kani", "replmode-exec",
}
ALLOWED_CARGO_SUBS = {
    "check", "test", "build", "clippy", "run", "doc", "bench", "install", "fix",
    "add", "update", "generate-lockfile", "fetch", "vendor", "clean", "fmt",
    "nextest", "miri", "mutants", "kani", "bolero", "llvm-cov",
}
ALLOWED_BUN_SUBS = {"test", "build", "install", "add", "remove", "run", "x", "dev", "update"}
ALLOWED_NPM_SUBS = {"test", "build", "install", "ci", "run", "exec", "update"}
ALLOWED_UV_SUBS = {"sync", "run", "pip", "build", "venv", "tool"}
ALLOWED_GO_SUBS = {"test", "build", "vet", "run", "mod", "generate"}
ALLOWED_GIT_SUBS = {
    "push", "pull", "fetch", "clone", "rebase", "merge", "cherry-pick",
    "checkout", "switch", "reset", "wip", "commit", "stash", "am", "apply",
    "gc", "fsck", "submodule",
}

# Pure file-dump / search commands that strongly belong in `codemode_run` (L2 REPL / FTS5 / LSP).
DENY_INSPECT_BINS = {
    "cat", "head", "tail", "nl", "bat", "less", "more",
    "rg", "grep", "egrep", "fgrep", "ag", "ack",
    "find", "fd", "fdfind", "tree", "wc",
}

LEADING_CD_RE = re.compile(r"^\s*cd\s+(?:'[^']*'|\"[^\"]*\"|\S+)\s*&&\s*(.+)$", re.DOTALL)
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
SHELL_CHAIN_RE = re.compile(r"(<<|\|\||[;`\n]|&&)")

SESSION_START_PROMPT = (
    "[replmode active] Use `codemode_run` (`read()`, `read_many()`, `outline()`, `rg()`, `files()`, "
    "`git()`, `sh()`, `patch_many()`, `par()`, `fts_index()`/`fts_search()`, `lsp_symbols()`/`lsp_refs()`, "
    "`history_search()`, `stash_set()`/`stash_get()`) for file inspection, code search, log analysis, and "
    "multi-step commands. Persistent L2 Python variables and `_LAST_OUT` survive across calls; `history_search` "
    "survives `/compact`. Reserve native shell/Bash for daemons, long builds/tests, and mutating git ops."
)


def _resolve_exec_bin() -> str:
    env_bin = os.environ.get("REPLMODE_EXEC_BIN")
    if env_bin:
        return shlex.quote(env_bin)
    found = shutil.which("replmode-exec")
    if found:
        return shlex.quote(found)
    sibling = Path(sys.argv[0]).resolve().parent / "replmode-exec"
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return shlex.quote(str(sibling))
    return f"{shlex.quote(sys.executable)} -m replmode exec"


def detect_harness(payload: dict[str, Any], explicit: str = "auto") -> str:
    if explicit and explicit != "auto":
        return explicit
    if "toolCall" in payload or "conversationId" in payload or "workspacePaths" in payload:
        return "antigravity"
    if "tool_name" in payload or "tool_input" in payload or "hook_event_name" in payload:
        # Claude Code & Codex share the same hookSpecificOutput PreToolUse/SessionStart contract
        return "claude"
    return "antigravity"


def emit_allow() -> int:
    # Silent exit 0 on allow across all harnesses (Antigravity treats `{}` as deny!).
    return 0


def emit_deny(harness: str, reason: str) -> int:
    if harness == "antigravity":
        print(json.dumps({"decision": "deny", "reason": reason}))
    else:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": reason,
                    }
                }
            )
        )
    return 0


def emit_rewrite_cmd(harness: str, orig_args: dict[str, Any], new_cmd: str, reason: str) -> int:
    if harness == "antigravity":
        overwrite: dict[str, Any] = {"CommandLine": new_cmd}
        wait_ms = orig_args.get("WaitMsBeforeAsync")
        if not orig_args.get("IsDaemon") and isinstance(wait_ms, (int, float)) and 0 < wait_ms < 10000:
            overwrite["WaitMsBeforeAsync"] = 10000
        print(json.dumps({"decision": "allow", "reason": reason, "overwrite": overwrite}))
    else:
        updated = dict(orig_args)
        updated["command"] = new_cmd
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "allow",
                        "permissionDecisionReason": reason,
                        "updatedInput": updated,
                    }
                }
            )
        )
    return 0


def emit_session_start(harness: str) -> int:
    if harness == "antigravity":
        print(
            json.dumps(
                {
                    "injectSteps": [
                        {"systemMessage": {"systemMessage": SESSION_START_PROMPT}}
                    ]
                }
            )
        )
    else:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": SESSION_START_PROMPT,
                    }
                }
            )
        )
    return 0


def _strip_wrappers(tokens: list[str]) -> list[str]:
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if ENV_ASSIGN_RE.match(tok):
            i += 1
            continue
        if tok in {"env", "build-slot", "rtk", "nice", "ionice", "time"}:
            i += 1
            if tok == "rtk" and i < len(tokens) and tokens[i] == "bypass":
                i += 1
            continue
        break
    return tokens[i:]


def classify_command(cmd: str, args: dict[str, Any]) -> tuple[str, str]:
    """Classify a shell command into ('allow' | 'deny_inspect' | 'convertible', label)."""
    if args.get("IsDaemon") is True or args.get("run_in_background") is True:
        return "allow", "daemon"

    stripped = cmd.strip()
    if not stripped:
        return "allow", "empty"

    # Never double-wrap commands already routed through replmode-exec
    if "replmode-exec" in stripped.split()[:2] or re.match(r"^(?:\S+\s+-m\s+replmode\s+exec)\b", stripped):
        return "allow", "replmode-exec"

    rest = stripped
    while True:
        m = LEADING_CD_RE.match(rest)
        if not m:
            break
        rest = m.group(1).strip()

    if SHELL_CHAIN_RE.search(rest):
        return "convertible", "chained command"

    if re.search(r"(?<!2)>\s*[^&]|\|", rest):
        return "convertible", "piped/redirected command"

    try:
        tokens = shlex.split(rest)
    except ValueError:
        return "convertible", "shell expression"

    tokens = _strip_wrappers(tokens)
    if not tokens:
        return "allow", "empty"

    exe = Path(tokens[0]).name
    sub = tokens[1] if len(tokens) > 1 else ""

    if exe in ALLOWED_RUN_BINS:
        return "allow", exe
    if exe == "cargo" and sub in ALLOWED_CARGO_SUBS:
        return "allow", f"cargo {sub}"
    if exe == "bun" and sub in ALLOWED_BUN_SUBS:
        return "allow", f"bun {sub}"
    if exe in {"npm", "pnpm", "yarn"} and sub in ALLOWED_NPM_SUBS:
        return "allow", f"{exe} {sub}"
    if exe == "uv" and sub in ALLOWED_UV_SUBS:
        return "allow", f"uv {sub}"
    if exe == "go" and sub in ALLOWED_GO_SUBS:
        return "allow", f"go {sub}"
    if exe == "git":
        j = 1
        while j < len(tokens):
            if tokens[j] in {"-C", "-c", "--git-dir", "--work-tree"}:
                j += 2
            elif tokens[j].startswith("-"):
                j += 1
            else:
                break
        gsub = tokens[j] if j < len(tokens) else ""
        if gsub in ALLOWED_GIT_SUBS:
            return "allow", f"git {gsub}"
        if gsub == "worktree" and j + 1 < len(tokens) and tokens[j + 1] in {"add", "remove", "prune", "move"}:
            return "allow", f"git worktree {tokens[j + 1]}"
        return "convertible", f"git {gsub or 'query'}"

    # Repo scripts under tools/ or scripts/
    if exe in {"python", "python3", "bash", "sh"} and sub and not sub.startswith("-"):
        if "tools/" in sub or "scripts/" in sub or sub.endswith(".sh"):
            return "allow", f"{exe} {sub}"
    if tokens[0].startswith(("./tools/", "tools/", "./scripts/", "scripts/")):
        return "allow", tokens[0]

    # Pure file-dump / search commands belong in codemode_run's Python/FTS5/LSP helpers
    if exe in DENY_INSPECT_BINS:
        return "deny_inspect", exe
    if exe == "sed" and "-n" in tokens[1:]:
        return "deny_inspect", "sed -n"

    return "convertible", exe


def _check_read(harness: str, args: dict[str, Any], max_lines: int, max_bytes: int) -> int:
    path_s = args.get("Path") or args.get("file_path") or args.get("AbsolutePath")
    if not isinstance(path_s, str) or not path_s.strip():
        return emit_allow()

    p = Path(os.path.expanduser(path_s))
    if p.suffix.lower() in EXEMPT_EXTS or p.name in EXEMPT_NAMES:
        return emit_allow()
    if not p.is_file():
        return emit_allow()

    try:
        size = p.stat().st_size
    except OSError:
        return emit_allow()

    # Antigravity: StartLine/EndLine; Claude Code: offset/limit
    start = args.get("StartLine") or args.get("offset")
    end = args.get("EndLine")
    limit = args.get("limit")

    if isinstance(limit, (int, float)) and 0 < limit <= max_lines:
        return emit_allow()

    s_int = int(start) if isinstance(start, (int, float)) and start >= 1 else 1
    e_int = int(end) if isinstance(end, (int, float)) and end >= 1 else None
    if e_int is not None and (e_int - s_int + 1) <= max_lines:
        return emit_allow()

    try:
        with p.open("rb") as f:
            data = f.read(2 * 1024 * 1024)
        line_count = data.count(b"\n") + 1
        line_count_s = f">{line_count}" if len(data) == 2 * 1024 * 1024 else str(line_count)
    except OSError:
        return emit_allow()

    if size <= max_bytes * 2 and line_count <= max_lines:
        return emit_allow()

    kb = size / 1024.0
    span_note = (
        f"requested {e_int - s_int + 1} lines ({s_int}..{e_int})"
        if e_int is not None
        else f"limit={int(limit)}"
        if isinstance(limit, (int, float))
        else "unbounded read"
    )
    return emit_deny(
        harness,
        f"replmode-guard: `{p.name}` is {line_count_s} lines ({kb:.1f} KB); {span_note} exceeds "
        f"{max_lines}-line context budget. Pass a bounded <={max_lines}-line slice or use "
        f"`codemode_run` (`read()`, `outline()`, `rg()`, `lsp_symbols()`, `fts_index()`) to print only what you need.",
    )


def _check_shell(harness: str, args: dict[str, Any], cmd: str, mode: str) -> int:
    kind, label = classify_command(cmd, args)
    if kind == "allow":
        return emit_allow()

    if mode == "strict" or (mode == "hybrid" and kind == "deny_inspect"):
        return emit_deny(
            harness,
            f"replmode-guard ({mode}): shell `{label}` blocked to save context tokens. "
            f"Use `codemode_run` instead (`read_many()`, `outline()`, `rg()`, `files()`, `git()`, "
            f"`sh()`, `lsp_symbols()`, `fts_search()`, `par()`) and print only the distilled result.",
        )

    # Transparent zero-turn auto-convert (`hybrid` for general commands, `auto` for all non-allowlisted commands)
    exec_bin = _resolve_exec_bin()
    wrapped = f"{exec_bin} --b64 {encode_cmd_b64(cmd)}"
    return emit_rewrite_cmd(
        harness,
        args,
        wrapped,
        f"replmode-guard ({mode}): auto-wrapped `{label}` via replmode-exec (auto-FTS5 + stash on overflow).",
    )


def process_payload(
    payload: dict[str, Any],
    *,
    harness: str = "auto",
    mode: str = DEFAULT_MODE,
    session_start: bool = False,
    max_lines: int = DEFAULT_MAX_LINES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> int:
    h = detect_harness(payload, harness)
    if session_start or payload.get("hookEventName") == "SessionStart" or payload.get("hook_event_name") == "SessionStart":
        return emit_session_start(h)

    if mode not in ("hybrid", "strict", "auto"):
        mode = "hybrid"

    if h == "antigravity":
        tc = payload.get("toolCall") or {}
        tool_name = str(tc.get("name") or "")
        args = tc.get("args") or {}
    else:
        tool_name = str(payload.get("tool_name") or "")
        args = payload.get("tool_input") or {}

    if not isinstance(args, dict):
        return emit_allow()

    # 1. File reads (`read_file` / `view_file` / `Read`)
    if tool_name in ("read_file", "view_file", "Read") or ("Path" in args) or ("file_path" in args and tool_name == "Read"):
        return _check_read(h, args, max_lines=max_lines, max_bytes=max_bytes)

    # 2. Native search tools (`Grep` / `Glob` / `grep_search` / `find_by_name` / `list_dir`)
    if tool_name in ("Grep", "Glob", "grep_search", "find_by_name", "list_dir"):
        if mode in ("hybrid", "strict"):
            return emit_deny(
                h,
                f"replmode-guard ({mode}): `{tool_name}` blocked to prevent raw match floods. "
                f"Use `codemode_run` (`rg()`, `files()`, `outline()`, `lsp_symbols()`, `fts_search()`) "
                f"to filter in Python and print only the distilled matches.",
            )
        return emit_allow()

    # 3. Shell tools (`run_command` / `Bash`)
    cmd = args.get("CommandLine") if h == "antigravity" else args.get("command")
    if isinstance(cmd, str) and cmd.strip():
        return _check_shell(h, args, cmd, mode)

    return emit_allow()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="replmode-guard",
        description="Universal PreToolUse + SessionStart hook for Antigravity, Claude Code & Codex.",
    )
    parser.add_argument("--harness", choices=("auto", "antigravity", "claude", "codex"), default="auto")
    parser.add_argument("--mode", choices=("hybrid", "strict", "auto"), default=DEFAULT_MODE)
    parser.add_argument("--session-start", action="store_true", help="Emit SessionStart routing prompt.")
    parser.add_argument("--max-lines", type=int, default=DEFAULT_MAX_LINES)
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    ns = parser.parse_args(argv)

    raw = sys.stdin.read()
    payload: dict[str, Any] = {}
    if raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                payload = parsed
        except Exception:
            if not ns.session_start:
                return emit_allow()

    return process_payload(
        payload,
        harness=ns.harness,
        mode=ns.mode,
        session_start=ns.session_start,
        max_lines=ns.max_lines,
        max_bytes=ns.max_bytes,
    )


if __name__ == "__main__":
    raise SystemExit(main())
