#!/usr/bin/env python3
"""replmode-exec: zero-turn transparent command wrapper for PreToolUse hooks.

When `replmode-guard` auto-converts a shell command via `overwrite` (Antigravity)
or `updatedInput` (Claude Code / Codex), the command runs through `replmode-exec`:

1. Small outputs (<= max_chars and <= max_lines) pass through verbatim with zero overhead.
2. Large outputs are automatically indexed into the shared WAL SQLite FTS5 store
   (`~/.cache/replmode/shared_fts.sqlite`) AND saved verbatim in `StashStore`
   (`~/.cache/replmode/stash.sqlite`, key `cmd:<slug>:<hash>` and `_last_cmd`).
3. Only a compact head + tail preview and a 1-line `codemode_run` query pointer
   enter the model's context window — zero wasted turn, zero context flood.
4. The original command's exact exit code is always preserved.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys

from .engines import FtsEngine, StashStore, shared_fts_path

DEFAULT_MAX_CHARS = int(os.environ.get("REPLMODE_EXEC_MAX_CHARS", "3500"))
DEFAULT_MAX_LINES = int(os.environ.get("REPLMODE_EXEC_MAX_LINES", "60"))
DEFAULT_TIMEOUT = float(os.environ.get("REPLMODE_EXEC_TIMEOUT", "120"))
HEAD_LINES = 22
TAIL_LINES = 14
MAX_SHARED_CMD_SOURCES = 40

_SLUG_RE = re.compile(r"[^a-zA-Z0-9]+")


def _command_slug(cmd: str, explicit_label: str | None = None) -> str:
    if explicit_label:
        raw = explicit_label
    else:
        try:
            toks = shlex.split(cmd.strip())
        except ValueError:
            toks = cmd.strip().split()
        parts: list[str] = []
        for t in toks:
            if "=" in t and not t.startswith("-"):
                continue
            name = os.path.basename(t)
            if name in ("env", "cd", "rtk", "nice", "time"):
                continue
            parts.append(name)
            if len(parts) >= 2:
                break
        raw = "-".join(parts) or "cmd"
    slug = _SLUG_RE.sub("-", raw.lower()).strip("-")[:24] or "cmd"
    digest = hashlib.sha256(cmd.encode("utf-8", errors="replace")).hexdigest()[:6]
    return f"cmd:{slug}:{digest}"


def _decode_b64(encoded: str) -> str:
    pad = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode((encoded + pad).encode("ascii")).decode("utf-8", errors="replace")


def encode_cmd_b64(cmd: str) -> str:
    return base64.urlsafe_b64encode(cmd.encode("utf-8")).decode("ascii").rstrip("=")


def run_wrapped(
    cmd: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_lines: int = DEFAULT_MAX_LINES,
    timeout: float = DEFAULT_TIMEOUT,
    label: str | None = None,
) -> tuple[int, str]:
    """Execute `cmd` via bash/sh and compress + index output if it exceeds budget."""
    shell = shutil.which("bash") or "/bin/sh"
    try:
        proc = subprocess.run(
            [shell, "-c", cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=timeout,
        )
        rc = proc.returncode
        output = proc.stdout or ""
    except subprocess.TimeoutExpired as exc:
        rc = 124
        partial = exc.stdout
        if isinstance(partial, bytes):
            partial = partial.decode("utf-8", errors="replace")
        output = f"{partial or ''}\n[replmode-exec: command timed out after {timeout:.0f}s]\n"

    lines = output.splitlines()
    if len(output) <= max_chars and len(lines) <= max_lines:
        return rc, output

    key = _command_slug(cmd, label)
    try:
        fts = FtsEngine(db_path=shared_fts_path())
        try:
            fts.index(key, output, replace=True)
            fts.prune_sources("cmd:", keep=MAX_SHARED_CMD_SOURCES)
        finally:
            fts.close()
    except Exception:
        pass

    try:
        stash = StashStore()
        stash.set(key, output, ns="exec")
        stash.set("_last_cmd", {"key": key, "cmd": cmd, "rc": rc, "chars": len(output), "lines": len(lines)}, ns="default")
        stash.set("_last_cmd_output", output, ns="default")
    except Exception:
        pass

    head_n = min(HEAD_LINES, len(lines))
    tail_n = min(TAIL_LINES, max(0, len(lines) - head_n))
    head = "\n".join(lines[:head_n])
    tail = "\n".join(lines[-tail_n:]) if tail_n > 0 else ""

    # Guard against single-line minified blobs (e.g. 50 KB single-line JSON)
    if len(head) > max_chars // 2:
        head = head[: max_chars // 2] + " ..."
    if len(tail) > max_chars // 3:
        tail = "... " + tail[-(max_chars // 3) :]

    omitted_lines = max(0, len(lines) - head_n - tail_n)
    omitted_chars = max(0, len(output) - len(head) - len(tail))
    banner = (
        f"\n... [replmode-exec: compressed {len(output):,} chars / {len(lines):,} lines "
        f"(omitted {omitted_chars:,} chars / {omitted_lines:,} lines; exit={rc})]\n"
        f"[indexed in shared FTS5 & stash as '{key}' — query without re-running via codemode_run:\n"
        f"  fts_search('<query>', source='{key}')  |  stash_get('{key}', ns='exec')]\n"
    )
    compact = f"{head}\n{banner}" + (f"\n{tail}\n" if tail else "\n")
    return rc, compact


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="replmode-exec",
        description="Run a shell command and auto-index overflowing output into shared replmode FTS5 + stash.",
    )
    parser.add_argument("--b64", help="URL-safe base64-encoded shell command string.")
    parser.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS)
    parser.add_argument("--max-lines", type=int, default=DEFAULT_MAX_LINES)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--label", help="Optional short label for the FTS5 source key.")
    parser.add_argument("cmd", nargs=argparse.REMAINDER, help="Shell command after `--`.")

    ns = parser.parse_args(argv)
    if ns.b64:
        cmd_str = _decode_b64(ns.b64)
    else:
        parts = list(ns.cmd)
        if parts and parts[0] == "--":
            parts = parts[1:]
        if not parts:
            parser.error("Provide either --b64 <encoded> or -- <command>")
        cmd_str = parts[0] if len(parts) == 1 else shlex.join(parts)

    rc, out = run_wrapped(
        cmd_str,
        max_chars=ns.max_chars,
        max_lines=ns.max_lines,
        timeout=ns.timeout,
        label=ns.label,
    )
    if out:
        sys.stdout.write(out)
        if not out.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.flush()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
