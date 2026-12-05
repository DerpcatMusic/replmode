#!/usr/bin/env python3
"""replmode installer & doctor: 1-command MCP + hook setup for Antigravity, Claude Code & Codex."""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shlex
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]


def _resolve_bin(name: str, subcmd: str) -> tuple[str, list[str]]:
    """Return `(command, args)` for an installed console script or `python -m replmode` fallback."""
    found = shutil.which(name)
    if found:
        return found, []
    sibling = Path(sys.argv[0]).resolve().parent / name
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling), []
    return sys.executable, ["-m", "replmode", subcmd]


def _cmd_str(name: str, subcmd: str, extra_args: list[str] | None = None) -> str:
    cmd, args = _resolve_bin(name, subcmd)
    parts = [cmd, *args, *(extra_args or [])]
    return " ".join(shlex.quote(p) for p in parts)


def _backup_once(path: Path) -> None:
    if path.exists():
        bak = path.with_name(path.name + ".bak-pre-replmode")
        if not bak.exists():
            shutil.copy2(path, bak)


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: dict[str, Any], *, dry_run: bool) -> None:
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    _backup_once(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _is_replmode_guard_cmd(cmd: str) -> bool:
    return ("replmode-guard" in cmd) or ("-m replmode guard" in cmd)


def _upsert_hook_list(
    entries: list[dict[str, Any]],
    *,
    new_entry: dict[str, Any],
) -> list[dict[str, Any]]:
    """Replace any existing replmode-guard entry, or append `new_entry`."""
    out: list[dict[str, Any]] = []
    replaced = False
    for entry in entries:
        hooks = entry.get("hooks") if isinstance(entry, dict) else None
        if isinstance(hooks, list) and any(
            isinstance(h, dict) and _is_replmode_guard_cmd(str(h.get("command") or "")) for h in hooks
        ):
            if not replaced:
                out.append(new_entry)
                replaced = True
            continue
        out.append(entry)
    if not replaced:
        out.append(new_entry)
    return out


def _remove_hook_list(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for entry in entries:
        hooks = entry.get("hooks") if isinstance(entry, dict) else None
        if isinstance(hooks, list) and any(
            isinstance(h, dict) and _is_replmode_guard_cmd(str(h.get("command") or "")) for h in hooks
        ):
            continue
        out.append(entry)
    return out


# -----------------------------------------------------------------------------
# Antigravity (Native `~/.gemini` + T3 Code Antigravity profiles)
# -----------------------------------------------------------------------------

def _antigravity_targets(home: Path, include_t3: bool) -> list[tuple[Path, Path | None]]:
    targets: list[tuple[Path, Path | None]] = [
        (home / ".gemini/config/mcp_config.json", home / ".gemini/config/hooks.json")
    ]
    if (home / ".gemini/antigravity").is_dir():
        targets.append((home / ".gemini/antigravity/mcp_config.json", None))
    if include_t3:
        for cfg_dir in sorted(glob.glob(str(home / ".t3-desktop/userdata/providers/antigravity/*/config"))):
            p = Path(cfg_dir)
            targets.append((p / "mcp_config.json", p / "hooks.json"))
    return targets


def install_antigravity(
    *,
    home: Path,
    mcp_name: str,
    mode: str,
    with_cache_guard: bool,
    include_t3: bool,
    dry_run: bool,
) -> list[str]:
    actions: list[str] = []
    mcp_cmd, mcp_args = _resolve_bin("replmode-mcp", "mcp")
    guard_pre = _cmd_str("replmode-guard", "guard", ["--harness", "antigravity", "--mode", mode])
    guard_start = _cmd_str("replmode-guard", "guard", ["--harness", "antigravity", "--session-start"])
    cache_cmd = _cmd_str("replmode-cache-guard", "cache-guard")

    for mcp_path, hooks_path in _antigravity_targets(home, include_t3):
        mcp_cfg = _read_json(mcp_path)
        servers = mcp_cfg.setdefault("mcpServers", {})
        servers[mcp_name] = {"command": mcp_cmd, "args": mcp_args}
        _write_json(mcp_path, mcp_cfg, dry_run=dry_run)
        actions.append(f"MCP  -> {mcp_path} ({mcp_name})")

        if hooks_path is None:
            continue
        hooks_cfg = _read_json(hooks_path)
        # Avoid duplicate guard firing if an older standalone `codemode-guard` entry exists
        hooks_cfg.pop("codemode-guard", None)
        hooks_cfg["replmode-guard"] = {
            "SessionStart": [
                {"type": "command", "command": guard_start, "timeout": 5}
            ],
            "PreToolUse": [
                {
                    "matcher": "read_file|view_file|view_file_outline|view_code_item|grep_search|find_by_name|list_dir|run_command|write_file|edit_file",
                    "hooks": [
                        {"type": "command", "command": guard_pre, "timeout": 5}
                    ],
                }
            ],
        }
        if with_cache_guard:
            hooks_cfg["replmode-cache-guard"] = {
                "PreInvocation": [
                    {"type": "command", "command": cache_cmd, "timeout": 5}
                ]
            }
        _write_json(hooks_path, hooks_cfg, dry_run=dry_run)
        actions.append(f"HOOK -> {hooks_path} (mode={mode})")
    return actions


def uninstall_antigravity(*, home: Path, mcp_name: str, include_t3: bool, dry_run: bool) -> list[str]:
    actions: list[str] = []
    for mcp_path, hooks_path in _antigravity_targets(home, include_t3):
        if mcp_path.is_file():
            cfg = _read_json(mcp_path)
            if isinstance(cfg.get("mcpServers"), dict) and mcp_name in cfg["mcpServers"]:
                del cfg["mcpServers"][mcp_name]
                _write_json(mcp_path, cfg, dry_run=dry_run)
                actions.append(f"RM MCP  -> {mcp_path}")
        if hooks_path is not None and hooks_path.is_file():
            cfg = _read_json(hooks_path)
            changed = False
            for key in ("replmode-guard", "replmode-cache-guard"):
                if key in cfg:
                    del cfg[key]
                    changed = True
            if changed:
                _write_json(hooks_path, cfg, dry_run=dry_run)
                actions.append(f"RM HOOK -> {hooks_path}")
    return actions


# -----------------------------------------------------------------------------
# Claude Code (`~/.claude.json` + `~/.claude/settings.json`)
# -----------------------------------------------------------------------------

def install_claude(*, home: Path, mcp_name: str, mode: str, dry_run: bool) -> list[str]:
    actions: list[str] = []
    mcp_cmd, mcp_args = _resolve_bin("replmode-mcp", "mcp")
    guard_pre = _cmd_str("replmode-guard", "guard", ["--harness", "claude", "--mode", mode])
    guard_start = _cmd_str("replmode-guard", "guard", ["--harness", "claude", "--session-start"])

    claude_json = home / ".claude.json"
    cj = _read_json(claude_json)
    cj.setdefault("mcpServers", {})[mcp_name] = {
        "type": "stdio",
        "command": mcp_cmd,
        "args": mcp_args,
    }
    _write_json(claude_json, cj, dry_run=dry_run)
    actions.append(f"MCP  -> {claude_json} ({mcp_name})")

    settings_path = home / ".claude/settings.json"
    cs = _read_json(settings_path)
    hooks = cs.setdefault("hooks", {})
    hooks["PreToolUse"] = _upsert_hook_list(
        list(hooks.get("PreToolUse") or []),
        new_entry={
            "matcher": "Bash|Read|Grep|Glob|WebFetch|Write|Edit|MultiEdit",
            "hooks": [{"type": "command", "command": guard_pre, "timeout": 5}],
        },
    )
    hooks["SessionStart"] = _upsert_hook_list(
        list(hooks.get("SessionStart") or []),
        new_entry={
            "hooks": [{"type": "command", "command": guard_start, "timeout": 5}],
        },
    )
    _write_json(settings_path, cs, dry_run=dry_run)
    actions.append(f"HOOK -> {settings_path} (mode={mode})")
    return actions


def uninstall_claude(*, home: Path, mcp_name: str, dry_run: bool) -> list[str]:
    actions: list[str] = []
    claude_json = home / ".claude.json"
    if claude_json.is_file():
        cj = _read_json(claude_json)
        if isinstance(cj.get("mcpServers"), dict) and mcp_name in cj["mcpServers"]:
            del cj["mcpServers"][mcp_name]
            _write_json(claude_json, cj, dry_run=dry_run)
            actions.append(f"RM MCP  -> {claude_json}")
    settings_path = home / ".claude/settings.json"
    if settings_path.is_file():
        cs = _read_json(settings_path)
        hooks = cs.get("hooks")
        if isinstance(hooks, dict):
            changed = False
            for ev in ("PreToolUse", "SessionStart"):
                if isinstance(hooks.get(ev), list):
                    after = _remove_hook_list(hooks[ev])
                    if len(after) != len(hooks[ev]):
                        hooks[ev] = after
                        changed = True
            if changed:
                _write_json(settings_path, cs, dry_run=dry_run)
                actions.append(f"RM HOOK -> {settings_path}")
    return actions


# -----------------------------------------------------------------------------
# OpenAI Codex (`~/.codex/config.toml` + `~/.codex/hooks.json`)
# -----------------------------------------------------------------------------

def _upsert_codex_toml_mcp(text: str, mcp_name: str, cmd: str, args: list[str]) -> str:
    section_header = f"[mcp_servers.{mcp_name}]"
    args_toml = ", ".join(json.dumps(a) for a in args)
    block = f'{section_header}\ncommand = {json.dumps(cmd)}\nargs = [{args_toml}]\n'

    pattern = re.compile(
        rf"(?ms)^\[mcp_servers\.{re.escape(mcp_name)}\]\s*\n.*?(?=^\[|\Z)"
    )
    if pattern.search(text):
        updated = pattern.sub(block + "\n", text, count=1)
    else:
        sep = "\n\n" if text and not text.endswith("\n\n") else ("\n" if text and not text.endswith("\n") else "")
        updated = text + sep + block

    if tomllib is not None:
        tomllib.loads(updated)  # Validate TOML before ever touching disk!
    return updated


def _remove_codex_toml_mcp(text: str, mcp_name: str) -> str:
    pattern = re.compile(
        rf"(?ms)\n?^\[mcp_servers\.{re.escape(mcp_name)}\]\s*\n.*?(?=^\[|\Z)"
    )
    updated = pattern.sub("", text)
    if tomllib is not None:
        tomllib.loads(updated)
    return updated


def install_codex(*, home: Path, mcp_name: str, mode: str, dry_run: bool) -> list[str]:
    actions: list[str] = []
    mcp_cmd, mcp_args = _resolve_bin("replmode-mcp", "mcp")
    guard_pre = _cmd_str("replmode-guard", "guard", ["--harness", "codex", "--mode", mode])
    guard_start = _cmd_str("replmode-guard", "guard", ["--harness", "codex", "--session-start"])

    toml_path = home / ".codex/config.toml"
    orig = toml_path.read_text(encoding="utf-8") if toml_path.is_file() else ""
    updated = _upsert_codex_toml_mcp(orig, mcp_name, mcp_cmd, mcp_args)
    if not dry_run:
        toml_path.parent.mkdir(parents=True, exist_ok=True)
        _backup_once(toml_path)
        tmp = toml_path.with_name(toml_path.name + ".tmp")
        tmp.write_text(updated, encoding="utf-8")
        tmp.replace(toml_path)
    actions.append(f"MCP  -> {toml_path} ([mcp_servers.{mcp_name}])")

    hooks_path = home / ".codex/hooks.json"
    ch = _read_json(hooks_path)
    hooks = ch.setdefault("hooks", {})
    hooks["PreToolUse"] = _upsert_hook_list(
        list(hooks.get("PreToolUse") or []),
        new_entry={
            "matcher": "Bash",
            "hooks": [{"type": "command", "command": guard_pre, "timeout": 5}],
        },
    )
    hooks["SessionStart"] = _upsert_hook_list(
        list(hooks.get("SessionStart") or []),
        new_entry={
            "hooks": [{"type": "command", "command": guard_start, "timeout": 5}],
        },
    )
    _write_json(hooks_path, ch, dry_run=dry_run)
    actions.append(f"HOOK -> {hooks_path} (mode={mode})")
    return actions


def uninstall_codex(*, home: Path, mcp_name: str, dry_run: bool) -> list[str]:
    actions: list[str] = []
    toml_path = home / ".codex/config.toml"
    if toml_path.is_file():
        orig = toml_path.read_text(encoding="utf-8")
        updated = _remove_codex_toml_mcp(orig, mcp_name)
        if updated != orig:
            if not dry_run:
                _backup_once(toml_path)
                tmp = toml_path.with_name(toml_path.name + ".tmp")
                tmp.write_text(updated, encoding="utf-8")
                tmp.replace(toml_path)
            actions.append(f"RM MCP  -> {toml_path}")
    hooks_path = home / ".codex/hooks.json"
    if hooks_path.is_file():
        ch = _read_json(hooks_path)
        hooks = ch.get("hooks")
        if isinstance(hooks, dict):
            changed = False
            for ev in ("PreToolUse", "SessionStart"):
                if isinstance(hooks.get(ev), list):
                    after = _remove_hook_list(hooks[ev])
                    if len(after) != len(hooks[ev]):
                        hooks[ev] = after
                        changed = True
            if changed:
                _write_json(hooks_path, ch, dry_run=dry_run)
                actions.append(f"RM HOOK -> {hooks_path}")
    return actions


# -----------------------------------------------------------------------------
# Doctor
# -----------------------------------------------------------------------------

def run_doctor(home: Path | None = None) -> int:
    home = home or Path.home()
    print("replmode doctor")
    print("=" * 60)

    # 1. Python + SQLite FTS5/trigram
    con = sqlite3.connect(":memory:")
    has_fts5 = False
    has_trigram = False
    try:
        con.execute("CREATE VIRTUAL TABLE t1 USING fts5(x, tokenize='porter unicode61')")
        has_fts5 = True
        con.execute("CREATE VIRTUAL TABLE t2 USING fts5(x, tokenize='trigram')")
        has_trigram = True
    except sqlite3.OperationalError:
        pass
    finally:
        con.close()
    print(f"Python       : {sys.version.split()[0]} ({sys.executable})")
    print(f"SQLite FTS5  : porter={'OK' if has_fts5 else 'MISSING'}  trigram={'OK' if has_trigram else 'MISSING'}")

    # 2. Entrypoints
    for name, sub in [
        ("replmode-mcp", "mcp"),
        ("replmode-guard", "guard"),
        ("replmode-exec", "exec"),
        ("replmode-cache-guard", "cache-guard"),
    ]:
        cmd, args = _resolve_bin(name, sub)
        loc = cmd if not args else f"{cmd} {' '.join(args)}"
        print(f"Binary       : {name:22s} -> {loc}")

    # 3. Harnesses
    print("\nHarnesses:")
    ag_mcp = home / ".gemini/config/mcp_config.json"
    ag_hooks = home / ".gemini/config/hooks.json"
    ag_ok = ag_mcp.is_file() and "replmode" in ag_mcp.read_text(errors="ignore")
    ag_hok = ag_hooks.is_file() and "replmode-guard" in ag_hooks.read_text(errors="ignore")
    t3_profiles = glob.glob(str(home / ".t3-desktop/userdata/providers/antigravity/*/config"))
    print(f"  Antigravity: mcp={'OK' if ag_ok else 'not wired'}  hooks={'OK' if ag_hok else 'not wired'}  t3_profiles={len(t3_profiles)}")

    cl_mcp = home / ".claude.json"
    cl_hooks = home / ".claude/settings.json"
    cl_ok = cl_mcp.is_file() and "replmode" in cl_mcp.read_text(errors="ignore")
    cl_hok = cl_hooks.is_file() and "replmode-guard" in cl_hooks.read_text(errors="ignore")
    print(f"  Claude Code: mcp={'OK' if cl_ok else 'not wired'}  hooks={'OK' if cl_hok else 'not wired'}")

    cx_mcp = home / ".codex/config.toml"
    cx_hooks = home / ".codex/hooks.json"
    cx_ok = cx_mcp.is_file() and "replmode" in cx_mcp.read_text(errors="ignore")
    cx_hok = cx_hooks.is_file() and "replmode-guard" in cx_hooks.read_text(errors="ignore")
    print(f"  Codex      : mcp={'OK' if cx_ok else 'not wired'}  hooks={'OK' if cx_hok else 'not wired'}")

    # 4. Detected LSPs & RTK
    print("\nOptional Accelerators:")
    for tool in ("rtk", "rg", "rust-analyzer", "clangd", "basedpyright-langserver", "pyright-langserver", "typescript-language-server", "gopls"):
        found = shutil.which(tool)
        print(f"  {tool:27s}: {found or 'not installed'}")
    return 0


def _detect_installed_harnesses(home: Path) -> list[str]:
    found: list[str] = []
    if (home / ".gemini").exists() or glob.glob(str(home / ".t3-desktop/userdata/providers/antigravity/*")):
        found.append("antigravity")
    if (home / ".claude").exists() or (home / ".claude.json").exists():
        found.append("claude")
    if (home / ".codex").exists():
        found.append("codex")
    return found or ["antigravity"]


def main_install(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="replmode install",
        description="Wire replmode MCP + PreToolUse/SessionStart guard hooks in one command.",
    )
    parser.add_argument(
        "target",
        nargs="?",
        default="antigravity",
        choices=("antigravity", "claude", "codex", "all"),
        help="Target harness to configure (default: antigravity).",
    )
    parser.add_argument(
        "--mode",
        choices=("enforce", "strict", "hybrid", "auto"),
        default="enforce",
        help="Enforcement mode: enforce (default: Code Mode First — routes ~95%% of commands + >120-line reads + Grep/Glob/WebFetch to codemode_run), hybrid (deny inspection/pipes/chains + auto-convert standalone commands), auto (auto-convert all non-build shell via replmode-exec).",
    )
    parser.add_argument("--mcp-name", default="codemode", help="MCP server key name (default: codemode).")
    parser.add_argument("--with-cache-guard", action="store_true", help="Also wire Antigravity PreInvocation cache guard.")
    parser.add_argument("--no-t3", action="store_true", help="Skip T3 Code Antigravity provider profiles.")
    parser.add_argument("--dry-run", action="store_true", help="Show planned changes without writing files.")
    parser.add_argument("--home", type=Path, default=Path.home(), help=argparse.SUPPRESS)
    ns = parser.parse_args(argv)

    targets = _detect_installed_harnesses(ns.home) if ns.target == "all" else [ns.target]
    actions: list[str] = []
    for t in targets:
        if t == "antigravity":
            actions.extend(
                install_antigravity(
                    home=ns.home,
                    mcp_name=ns.mcp_name,
                    mode=ns.mode,
                    with_cache_guard=ns.with_cache_guard,
                    include_t3=not ns.no_t3,
                    dry_run=ns.dry_run,
                )
            )
        elif t == "claude":
            actions.extend(install_claude(home=ns.home, mcp_name=ns.mcp_name, mode=ns.mode, dry_run=ns.dry_run))
        elif t == "codex":
            actions.extend(install_codex(home=ns.home, mcp_name=ns.mcp_name, mode=ns.mode, dry_run=ns.dry_run))

    prefix = "[dry-run] " if ns.dry_run else ""
    for act in actions:
        print(f"{prefix}{act}")
    if not ns.dry_run:
        print(f"\nDone! Restart your agent session (mode={ns.mode}). Run `replmode doctor` to verify.")
    return 0


def main_uninstall(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="replmode uninstall", description="Remove replmode MCP & hook entries.")
    parser.add_argument("target", nargs="?", default="all", choices=("antigravity", "claude", "codex", "all"))
    parser.add_argument("--mcp-name", default="codemode")
    parser.add_argument("--no-t3", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--home", type=Path, default=Path.home(), help=argparse.SUPPRESS)
    ns = parser.parse_args(argv)

    targets = ["antigravity", "claude", "codex"] if ns.target == "all" else [ns.target]
    actions: list[str] = []
    for t in targets:
        if t == "antigravity":
            actions.extend(uninstall_antigravity(home=ns.home, mcp_name=ns.mcp_name, include_t3=not ns.no_t3, dry_run=ns.dry_run))
        elif t == "claude":
            actions.extend(uninstall_claude(home=ns.home, mcp_name=ns.mcp_name, dry_run=ns.dry_run))
        elif t == "codex":
            actions.extend(uninstall_codex(home=ns.home, mcp_name=ns.mcp_name, dry_run=ns.dry_run))
    for act in actions:
        print(("[dry-run] " if ns.dry_run else "") + act)
    return 0
