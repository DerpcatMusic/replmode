#!/usr/bin/env python3
"""Unified CLI entrypoint for `replmode`.

- `replmode` (no args) or `replmode mcp` -> stdio MCP server (backwards-compatible)
- `replmode install [antigravity|claude|codex|all]` -> 1-command MCP + hooks setup
- `replmode uninstall [antigravity|claude|codex|all]` -> clean removal
- `replmode doctor` -> verify binaries, hooks, FTS5/trigram, and LSP servers
- `replmode guard ...` -> PreToolUse + SessionStart hook
- `replmode exec ...` -> transparent auto-compressing command wrapper
- `replmode cache-guard` -> PreInvocation cache health guard
- `replmode idle-compactor ...` -> safe pre-expiry idle compactor
"""
from __future__ import annotations

import sys

from . import __version__


def _main_run(argv: list[str]) -> int:
    """Execute a replmode Python snippet directly from CLI (ideal for MCP-less swarm workers)."""
    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser(
        prog="replmode run",
        description="Run a replmode Python script directly via CLI (all read_many/rg/outline/replace_all/patch_many/fts/lsp helpers).",
    )
    parser.add_argument("-c", "--code", help="Inline Python code to execute.")
    parser.add_argument("file", nargs="?", help="Optional Python script file path (reads stdin if omitted).")
    parser.add_argument("--cwd", default=None, help="Working directory.")
    parser.add_argument("--max-chars", type=int, default=9000, help="Output char cap (default 9000).")
    parser.add_argument("--timeout", type=int, default=60, help="Per-command timeout in seconds.")
    ns = parser.parse_args(argv)

    if ns.code is not None:
        code = ns.code
    elif ns.file:
        code = Path(ns.file).read_text(encoding="utf-8")
    else:
        code = sys.stdin.read()

    if not code.strip():
        parser.error("Provide -c CODE, a script file, or pipe Python on stdin.")

    from . import server

    is_err, out = server.handle_run(
        {
            "code": code,
            "cwd": ns.cwd,
            "max_output_chars": ns.max_chars,
            "timeout_secs": ns.timeout,
        }
    )
    if out:
        sys.stdout.write(out)
        if not out.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.flush()
    return 1 if is_err else 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] == "mcp":
        from .server import main as server_main

        return server_main()

    cmd, rest = args[0], args[1:]
    if cmd in ("-h", "--help", "help"):
        print(
            f"replmode {__version__} — 2-tool Persistent Python REPL + Hybrid FTS5 + Lazy LSP MCP & Hook Suite\n\n"
            "Usage:\n"
            "  replmode [mcp]                          Start stdio MCP server (default)\n"
            "  replmode install [antigravity|claude|codex|all] [--mode enforce|hybrid|auto]\n"
            "  replmode uninstall [antigravity|claude|codex|all]\n"
            "  replmode doctor                         Check MCP, hooks, FTS5 & LSP setup\n"
            "  replmode guard [options]                Run PreToolUse / SessionStart hook\n"
            "  replmode run [-c CODE | FILE | stdin]   Run replmode Python helpers directly via CLI\n  replmode exec (--b64 STR | -- CMD...)   Run command with auto-FTS5 overflow capture\n"
            "  replmode cache-guard                    Run PreInvocation hot-cache guard\n"
            "  replmode idle-compactor [options]       Run safe pre-expiry idle compactor\n"
        )
        return 0
    if cmd in ("-V", "--version", "version"):
        print(f"replmode {__version__}")
        return 0
    if cmd == "install":
        from .installer import main_install

        return main_install(rest)
    if cmd == "uninstall":
        from .installer import main_uninstall

        return main_uninstall(rest)
    if cmd == "doctor":
        from .installer import run_doctor

        return run_doctor()
    if cmd == "guard":
        from .guard import main as guard_main

        return guard_main(rest)
    if cmd == "run":
        return _main_run(rest)
    if cmd == "exec":
        from .exec_wrap import main as exec_main

        return exec_main(rest)
    if cmd == "cache-guard":
        from .cache_guard import main as cg_main

        return cg_main()
    if cmd == "idle-compactor":
        from .idle_compactor import main as ic_main

        sys.argv = ["replmode-idle-compactor", *rest]
        return ic_main()

    print(f"replmode: unknown subcommand `{cmd}`. Run `replmode --help`.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
