#!/usr/bin/env python3
"""replmode-guard: Code-Mode-First PreToolUse + SessionStart hook for Antigravity, Claude Code & Codex.

Three enforcement modes (`--mode` or `REPLMODE_GUARD_MODE`):
  - `enforce` (DEFAULT — "Code Mode First"; alias `strict`):
      * ONLY genuinely un-codemodeable native work stays native:
        daemons (`IsDaemon=true`), long-running builds/tests/package installs,
        mutating VCS/infra ops (`git commit/push/rebase`, `wt`, `refinery`, `docker`, `ssh`, `sudo`,
        mutating `systemctl`/`gh`), multimodal media (images/PDFs/audio/video),
        skill/manifest files, and small/bounded <=120-line (<=8 KB) reads.
      * EVERYTHING else (~95% of real commands: git log/diff/show/status, gh pr list/view/api,
        cargo metadata/tree, journalctl, systemctl status, curl, jq, ls, find, rg, cat, nl, sed,
        awk, python -c, pipes, chains, >120-line reads, Grep/Glob/WebFetch/list_dir/find_by_name)
        is DENIED and redirected to `codemode_run` so the agent batches work in ONE persistent
        L2 Python REPL + Hybrid FTS5 + Lazy LSP turn.
  - `hybrid`:
      * Denies unbounded reads, native search/fetch tools, raw dump/search shell commands,
        git/gh read queries, and pipes/chains -> redirects to `codemode_run`.
      * Transparently auto-converts standalone ad-hoc shell commands via `overwrite` / `updatedInput`
        into `replmode-exec --b64 <cmd>` (shared FTS5 + stash, 0 wasted turns).
  - `auto`:
      * Zero shell denials: auto-converts all non-allowlisted shell commands through `replmode-exec`
        while still guarding >120-line unbounded text reads.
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

DEFAULT_MAX_LINES = int(os.environ.get("REPLMODE_GUARD_MAX_LINES", "120"))
DEFAULT_MAX_BYTES = int(os.environ.get("REPLMODE_GUARD_MAX_BYTES", "8192"))
DEFAULT_MODE = os.environ.get("REPLMODE_GUARD_MODE", "enforce").strip().lower()

EXEMPT_EXTS = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico", ".svg",
    ".pdf", ".mp3", ".wav", ".flac", ".ogg", ".m4a", ".mp4", ".webm", ".mov", ".avi",
}
EXEMPT_NAMES = {
    "SKILL.md", "RULES.md", "AGENTS.md", "GEMINI.md", "CLAUDE.md",
    "Cargo.toml", "package.json", "pyproject.toml",
}

# STRICT allowlist: ONLY long-running builds/tests/daemons/mutating-infra stay native.
# Read-only log/metadata dumps (`journalctl`, `systemctl status`, `gh pr list/view/api`,
# `cargo metadata/tree`, `git log/diff/show/status`) are intentionally EXCLUDED -> `codemode_run`.
ALLOWED_RUN_BINS = {
    "build-slot", "blaze", "blaze-v2", "matari", "refinery", "wt", "jj", "jj-mega",
    "copybara", "cmake", "ninja", "make", "meson", "pytest", "docker", "podman",
    "systemd-run", "sudo", "ssh", "scp", "rsync",
    "cargo-mutants", "cargo-nextest", "miri", "kani", "replmode-exec",
}
ALLOWED_CARGO_SUBS = {
    "check", "test", "build", "clippy", "run", "doc", "bench", "install", "fix",
    "add", "update", "generate-lockfile", "fetch", "vendor", "clean", "fmt",
    "nextest", "miri", "mutants", "kani", "bolero", "llvm-cov",
}
ALLOWED_BUN_SUBS = {"test", "build", "install", "add", "remove", "run", "x", "dev", "update"}
ALLOWED_NPM_SUBS = {"test", "build", "install", "ci", "run", "exec", "update"}
ALLOWED_UV_SUBS = {"sync", "build", "venv", "tool"}
ALLOWED_GO_SUBS = {"test", "build", "vet", "run", "mod", "generate"}
ALLOWED_GIT_SUBS = {
    "push", "pull", "fetch", "clone", "rebase", "merge", "cherry-pick",
    "checkout", "switch", "reset", "wip", "commit", "stash", "am", "apply",
    "gc", "fsck", "submodule",
}
ALLOWED_SYSTEMCTL_SUBS = {
    "start", "stop", "restart", "reload", "enable", "disable",
    "daemon-reload", "reset-failed", "mask", "unmask",
}
ALLOWED_GH_MUTATING: dict[str, set[str]] = {
    "pr": {"create", "merge", "close", "reopen", "checkout", "review", "comment", "edit", "ready"},
    "issue": {"create", "close", "reopen", "comment", "edit"},
    "release": {"create", "delete", "upload", "edit"},
    "repo": {"create", "clone", "fork", "edit", "delete"},
    "run": {"rerun", "cancel"},
}

# Pure inspection/search/read-query binaries that MUST redirect to `codemode_run` even in `hybrid`.
DENY_INSPECT_BINS = {
    "cat", "head", "tail", "nl", "bat", "less", "more",
    "rg", "grep", "egrep", "fgrep", "ag", "ack",
    "find", "fd", "fdfind", "tree", "wc", "ls", "ll",
    "curl", "wget", "jq", "awk", "journalctl", "diff",
}

NATIVE_REDIRECT_TOOLS = {
    "Grep", "Glob", "WebFetch",
    "grep_search", "find_by_name", "list_dir",
    "view_file_outline", "view_code_item",
}

LEADING_CD_RE = re.compile(r"^\s*cd\s+(?:'[^']*'|\"[^\"]*\"|\S+)\s*&&\s*(.+)$", re.DOTALL)
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
SHELL_CHAIN_RE = re.compile(r"(<<|\|\||[;`\n]|&&)")

SESSION_START_PROMPT = (
    "[replmode active — Code Mode First] Batch inspection, search, git/gh queries, web fetches, AND mechanical/batch "
    "code writing inside `codemode_run`: `replace_all(old, new, word=True)` for repo-wide renames, Python loops + "
    "`write_many()` for batch functions/scaffolding, `patch_many()` for atomic multi-file edits, `insert_lines()`/"
    "`delete_lines()` for line edits, plus `read_many()`, `outline()`, `rg()`, `fetch()`, `fts_search()`, `lsp_refs()`, "
    "`history_search()`, `par()`. Persistent L2 vars & `_LAST_OUT` survive turns; `history_search` survives `/compact`. "
    "Reserve native tools strictly for daemons, builds/tests, mutating git/infra, and single small surgical edits."
)


SWARM_WORKER_SESSION_PROMPT = (
    "[replmode swarm-worker mode] Antigravity swarm workers do not have MCP tools — use `run_command` with "
    "`replmode run <<'PY'\\n...\\nPY` to batch `read_many()`, `outline()`, `rg()`, `files()`, `git()`, "
    "`replace_all(old, new, word=True)`, `write_many()`, `patch_many()`, `insert_lines()`, `lsp_symbols()`, "
    "`fts_search()`, and `par()` in ONE call instead of dozens of tiny `read_file` slices."
)
SWARM_WORKER_MAX_LINES = 400
SWARM_WORKER_MAX_BYTES = 32768


def _is_antigravity_mcp_less_worker(harness: str, payload: dict[str, Any]) -> bool:
    """Detect Antigravity App swarm workers (nesting_depth > 0, non-builtin agent) in <1 ms.

    Swarm workers do NOT receive MCP tools (`codemode_run`), so denying tools and telling them
    to call `codemode_run` traps them in tiny `read_file` slice storms.
    """
    if harness != "antigravity":
        return False
    force = os.environ.get("REPLMODE_FORCE_WORKER", "").strip().lower()
    if force in ("1", "true", "yes"):
        return True
    if force in ("0", "false", "no"):
        return False
    cid = payload.get("conversationId")
    if not isinstance(cid, str) or not cid.strip():
        return False

    db_candidates: list[Path] = []
    tp = payload.get("transcriptPath")
    if isinstance(tp, str) and tp:
        p = Path(os.path.expanduser(tp))
        for anc in p.parents:
            if anc.name == "brain":
                db_candidates.append(anc.parent / "conversation_summaries.db")
                break
    db_candidates.append(Path.home() / ".gemini/antigravity/conversation_summaries.db")

    import sqlite3

    for dbp in db_candidates:
        if not dbp.is_file():
            continue
        try:
            con = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=0.5)
            try:
                row = con.execute(
                    "SELECT nesting_depth, agent_name FROM conversation_summaries WHERE conversation_id = ?",
                    (cid,),
                ).fetchone()
            finally:
                con.close()
            if row is not None:
                depth = int(row[0] or 0)
                agent = str(row[1] or "").strip()
                return depth > 0 and agent not in ("", "self", "research")
        except Exception:
            continue
    return False


def _normalize_mode(mode: str) -> str:
    m = (mode or "enforce").strip().lower()
    if m == "strict":
        return "enforce"
    return m if m in ("enforce", "hybrid", "auto") else "enforce"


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


def emit_session_start(harness: str, *, prompt: str = SESSION_START_PROMPT) -> int:
    if harness == "antigravity":
        print(
            json.dumps(
                {
                    "injectSteps": [
                        {"systemMessage": {"systemMessage": prompt}}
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
                        "additionalContext": prompt,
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

    # Never double-wrap commands already routed through replmode-exec or `replmode run`
    if "replmode-exec" in stripped.split()[:2] or re.match(r"^(?:\S+\s+-m\s+replmode\s+(?:exec|run|compact-agy)|(?:\S+/)?replmode\s+(?:run|compact-agy))\b", stripped):
        return "allow", "replmode"

    rest = stripped
    while True:
        m = LEADING_CD_RE.match(rest)
        if not m:
            break
        rest = m.group(1).strip()

    if SHELL_CHAIN_RE.search(rest):
        return "deny_inspect", "chained command"

    if re.search(r"(?<!2)>\s*[^&]|\|", rest):
        return "deny_inspect", "piped/redirected command"

    try:
        tokens = shlex.split(rest)
    except ValueError:
        return "convertible", "shell expression"

    tokens = _strip_wrappers(tokens)
    if not tokens:
        return "allow", "empty"

    exe = Path(tokens[0]).name
    sub = tokens[1] if len(tokens) > 1 else ""
    sub2 = tokens[2] if len(tokens) > 2 else ""

    if exe in ALLOWED_RUN_BINS:
        return "allow", exe
    if exe == "cargo" and sub in ALLOWED_CARGO_SUBS:
        return "allow", f"cargo {sub}"
    if exe == "bun" and sub in ALLOWED_BUN_SUBS:
        return "allow", f"bun {sub}"
    if exe in {"npm", "pnpm", "yarn"} and sub in ALLOWED_NPM_SUBS:
        return "allow", f"{exe} {sub}"
    if exe == "uv":
        if sub in ALLOWED_UV_SUBS:
            return "allow", f"uv {sub}"
        if sub == "pip" and sub2 in {"install", "uninstall", "sync", "compile"}:
            return "allow", f"uv pip {sub2}"
        return "deny_inspect", f"uv {sub or 'query'}"
    if exe == "go" and sub in ALLOWED_GO_SUBS:
        return "allow", f"go {sub}"
    if exe == "systemctl":
        # Skip flags like --user before checking subcommand
        j = 1
        while j < len(tokens) and tokens[j].startswith("-"):
            j += 1
        ssub = tokens[j] if j < len(tokens) else ""
        if ssub in ALLOWED_SYSTEMCTL_SUBS:
            return "allow", f"systemctl {ssub}"
        return "deny_inspect", f"systemctl {ssub or 'status'}"
    if exe == "gh":
        if sub == "auth":
            return "allow", "gh auth"
        if sub in ALLOWED_GH_MUTATING and sub2 in ALLOWED_GH_MUTATING[sub]:
            return "allow", f"gh {sub} {sub2}"
        return "deny_inspect", f"gh {sub or 'query'} {sub2}".strip()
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
        return "deny_inspect", f"git {gsub or 'query'}"

    # Repo scripts under tools/ or scripts/
    if exe in {"python", "python3", "bash", "sh"} and sub and not sub.startswith("-"):
        if "tools/" in sub or "scripts/" in sub or sub.endswith(".sh"):
            return "allow", f"{exe} {sub}"
    if tokens[0].startswith(("./tools/", "tools/", "./scripts/", "scripts/")):
        return "allow", tokens[0]

    # Inline scripting (`python3 -c`, `node -e`) belongs directly in `codemode_run`!
    if exe in {"python", "python3"} and sub in {"-c", "-"}:
        return "deny_inspect", f"{exe} {sub}"
    if exe in {"node", "bun"} and sub in {"-e", "-p"}:
        return "deny_inspect", f"{exe} {sub}"

    if exe in DENY_INSPECT_BINS:
        return "deny_inspect", exe
    if exe == "sed" and "-n" in tokens[1:]:
        return "deny_inspect", "sed -n"

    return "convertible", exe


def _check_read(harness: str, args: dict[str, Any], max_lines: int, max_bytes: int, *, worker_cli: bool = False) -> int:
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

    if size <= max_bytes and line_count <= max_lines:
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
        (
            f"replmode-guard (swarm-worker): `{p.name}` is {line_count_s} lines ({kb:.1f} KB); {span_note} exceeds "
            f"{max_lines}-line cap. Use `run_command` with `replmode run` (`read_many()`, `outline()`, `rg()`, `lsp_symbols()`) "
            f"or pass a <={max_lines}-line slice."
            if worker_cli else
            f"replmode-guard: `{p.name}` is {line_count_s} lines ({kb:.1f} KB); {span_note} exceeds "
            f"{max_lines}-line / {max_bytes // 1024}KB budget. Batch inspection in `codemode_run` "
            f"(`read_many()`, `outline()`, `rg()`, `lsp_symbols()`, `fts_index()`) or pass a <={max_lines}-line slice."
        ),
    )


MAX_BULK_EDIT_HUNKS = 4
MAX_EDIT_REPLACE_LINES = 100


def _check_write_overwrite(harness: str, args: dict[str, Any], mode: str, max_lines: int, max_bytes: int) -> int:
    """Block full-file overwrites of existing large files; allow brand-new files."""
    if mode != "enforce":
        return emit_allow()
    if args.get("Append") is True:
        return emit_allow()
    path_s = args.get("Path") or args.get("file_path")
    if not isinstance(path_s, str) or not path_s.strip():
        return emit_allow()
    p = Path(os.path.expanduser(path_s))
    if p.suffix.lower() in EXEMPT_EXTS or p.name in EXEMPT_NAMES:
        return emit_allow()
    if not p.is_file():
        return emit_allow()  # Brand-new file creation is fine!
    try:
        size = p.stat().st_size
        with p.open("rb") as f:
            data = f.read(1024 * 1024)
        line_count = data.count(b"\n") + 1
    except OSError:
        return emit_allow()
    if size <= max_bytes and line_count <= max_lines:
        return emit_allow()
    return emit_deny(
        harness,
        f"replmode-guard (enforce): overwriting existing `{p.name}` ({line_count} lines / {size / 1024:.1f} KB) "
        f"via full-file write wastes output tokens. Use `codemode_run` (`patch_many()`, `replace_all(old, new, word=True)`, "
        f"`edit()`, `insert_lines()`, `delete_lines()`, or a Python generator + `write_many()`).",
    )


def _check_bulk_edit(harness: str, tool_name: str, args: dict[str, Any], mode: str) -> int:
    """Block MultiEdit and huge bulk single-tool edits; push mechanical/batch codegen to codemode_run."""
    if mode != "enforce":
        return emit_allow()
    if tool_name == "MultiEdit":
        return emit_deny(
            harness,
            "replmode-guard (enforce): `MultiEdit` blocked — use `codemode_run` (`patch_many()`, "
            "`replace_all(old, new, word=True)`, `insert_lines()`, or Python codegen) for atomic, token-efficient batch edits.",
        )
    edits = args.get("Edits")
    if isinstance(edits, list) and len(edits) >= MAX_BULK_EDIT_HUNKS:
        return emit_deny(
            harness,
            f"replmode-guard (enforce): {len(edits)} hunks in `{tool_name}` — batch mechanical/multi-hunk edits "
            f"in `codemode_run` (`patch_many()`, `replace_all(old, new, word=True)`, `insert_lines()`) to save tokens.",
        )
    repl = args.get("Replacement") or args.get("new_string") or ""
    if isinstance(repl, str) and (repl.count("\n") + 1) > MAX_EDIT_REPLACE_LINES:
        return emit_deny(
            harness,
            f"replmode-guard (enforce): replacement is {repl.count(chr(10)) + 1} lines (>{MAX_EDIT_REPLACE_LINES}) — "
            f"use `codemode_run` (`patch_many()`, `insert_lines()`, or Python loop + `write_many()`) for large/generated edits.",
        )
    return emit_allow()


def _check_shell(harness: str, args: dict[str, Any], cmd: str, mode: str) -> int:
    kind, label = classify_command(cmd, args)
    if kind == "allow":
        return emit_allow()

    if mode == "enforce" or (mode == "hybrid" and kind == "deny_inspect"):
        return emit_deny(
            harness,
            f"replmode-guard ({mode}): shell `{label}` blocked — run it in `codemode_run` instead "
            f"(`read_many()`, `outline()`, `rg()`, `files()`, `git()`, `fetch()`, `sh()`, `lsp_symbols()`, "
            f"`fts_search()`, `par()`) and print only the distilled result. "
            f"(Native shell is reserved strictly for daemons, builds/tests, and mutating git/infra.)",
        )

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
    is_worker = _is_antigravity_mcp_less_worker(h, payload)
    if session_start or payload.get("hookEventName") == "SessionStart" or payload.get("hook_event_name") == "SessionStart":
        return emit_session_start(h, prompt=SWARM_WORKER_SESSION_PROMPT if is_worker else SESSION_START_PROMPT)

    norm_mode = "auto" if is_worker else _normalize_mode(mode)
    eff_max_lines = max(max_lines, SWARM_WORKER_MAX_LINES) if is_worker else max_lines
    eff_max_bytes = max(max_bytes, SWARM_WORKER_MAX_BYTES) if is_worker else max_bytes

    if h == "antigravity":
        tc = payload.get("toolCall") or {}
        tool_name = str(tc.get("name") or "")
        args = tc.get("args") or {}
    else:
        tool_name = str(payload.get("tool_name") or "")
        args = payload.get("tool_input") or {}

    if not isinstance(args, dict):
        return emit_allow()

    # 0. Bulk overwrites & MultiEdit -> route to codemode_run batch codegen/refactoring
    if tool_name in ("write_file", "Write"):
        return _check_write_overwrite(h, args, norm_mode, max_lines=max_lines, max_bytes=max_bytes)
    if tool_name in ("edit_file", "Edit", "MultiEdit"):
        return _check_bulk_edit(h, tool_name, args, norm_mode)

    # 1. File reads (`read_file` / `view_file` / `Read`)
    if tool_name in ("read_file", "view_file", "Read") or (not tool_name and "Path" in args) or ("file_path" in args and tool_name == "Read"):
        return _check_read(h, args, max_lines=eff_max_lines, max_bytes=eff_max_bytes, worker_cli=is_worker)

    # 2. Single-purpose wasteful native tools -> batch in `codemode_run`
    if tool_name in NATIVE_REDIRECT_TOOLS:
        if norm_mode in ("enforce", "hybrid"):
            hint = (
                "`fetch(url, index_as='docs')` + `fts_search()`"
                if tool_name == "WebFetch"
                else "`rg()`, `files()`, `outline()`, `lsp_symbols()`, `read_many()`"
            )
            return emit_deny(
                h,
                f"replmode-guard ({norm_mode}): `{tool_name}` blocked to avoid multi-turn token waste. "
                f"Batch this in `codemode_run` using {hint} and print only what you need.",
            )
        return emit_allow()

    # 3. Shell tools (`run_command` / `Bash`)
    cmd = args.get("CommandLine") if h == "antigravity" else args.get("command")
    if isinstance(cmd, str) and cmd.strip():
        return _check_shell(h, args, cmd, norm_mode)

    return emit_allow()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="replmode-guard",
        description="Code-Mode-First PreToolUse + SessionStart hook for Antigravity, Claude Code & Codex.",
    )
    parser.add_argument("--harness", choices=("auto", "antigravity", "claude", "codex"), default="auto")
    parser.add_argument("--mode", choices=("enforce", "strict", "hybrid", "auto"), default=DEFAULT_MODE)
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
