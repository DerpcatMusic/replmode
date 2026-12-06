#!/usr/bin/env python3
"""Universal local Code Mode MCP server (Python 3 stdlib only, lazy-spawning).

Replaces multi-turn file/search/shell/MCP round-trips with a 2-tool Programmatic Tool
Calling engine (~30ms startup, minimal prompt schema):
  - codemode_search : discover tool names & argument schemas across all backend MCPs
                      (zero-spawn when cached schemas exist)
  - codemode_run    : run Python with universal helpers + lazy backend MCP proxies:
                        read(path, start=1, end=None, numbered=False)
                        rg(pattern, path=".", glob=None, max_hits=100, ignore_case=False, fixed=False)
                        files(path=".", glob=None, max_files=200)
                        sh(cmd, cwd=None, timeout=30, raw=False)   # cached RTK rewrite
                        git(*args, cwd=None)
                        edit(path, old, new, count=1)              # exact atomic replace
                        par(*fns, **named_fns)                     # concurrent execution
                        pmap(fn, items, max_workers=None)          # concurrent map
                        MEM                                        # explicit session cache dict
                        mcp.<server>.<tool>(**kwargs)              # any configured backend MCP
                        call(server, tool, **kwargs)
                      ONLY distilled `print()` output enters the model's context.
"""
from __future__ import annotations

import ast
import atexit
import collections
import concurrent.futures
import contextlib
import csv
import datetime
import difflib
import functools
import glob as glob_mod
import html.parser
import importlib.machinery
import importlib.util
import io
import itertools
import json
import math
import os
import re
import select
import signal
import sqlite3
import statistics
import subprocess
import urllib.request

try:
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]
import sys
import threading
import time
import traceback
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, ClassVar, TypeVar, overload

from . import engines as _v4

def _default_config_path() -> Path:
    for env_key in ("REPLMODE_CONFIG", "CODEMODE_MCP_CONFIG"):
        v = os.environ.get(env_key)
        if v:
            return Path(os.path.expanduser(v))
    for cand in (
        Path.home() / ".config/replmode/servers.json",
        Path.home() / ".config/codemode-mcp/servers.json",
    ):
        if cand.exists():
            return cand
    return Path.home() / ".config/replmode/servers.json"


CONFIG_PATH = _default_config_path()
SCHEMA_CACHE_ROOT = Path(os.environ.get("REPLMODE_SCHEMA_CACHE", str(Path.home() / ".gemini/antigravity/mcp")))
RTK_ENFORCE_PATH = Path(os.environ.get("REPLMODE_RTK_ENFORCE", str(Path.home() / ".local/bin/rtk-enforce")))
SERVER_VERSION = "4.5.0"

# Capture the real JSON-RPC wire stdout before any exec() redirects sys.stdout.
_WIRE_OUT = sys.stdout

# Explicit session-scoped cache + Prime/RLM persistent REPL namespaces.
MEM: dict[str, Any] = {}
_REPL_SESSIONS: dict[str, dict[str, Any]] = {}
_REPL_LOCK = threading.RLock()

_T = TypeVar("_T")
_R = TypeVar("_R")


class ShResult(str):
    """Shell result that works both as a `str` (stdout) AND unpacks as `(rc, out)`.

    Prevents the two most common Code Mode agent mistakes:
      - `out = sh("cmd"); out.splitlines()` -> works directly as `str`
      - `rc, out = sh("cmd")`              -> unpacks `(returncode, stdout)`
      - `r = sh("cmd"); r.rc / r.ok / r.out` -> attribute access
    """

    rc: int
    returncode: int
    out: str

    def __new__(cls, rc: int, out: str) -> ShResult:
        obj = super().__new__(cls, out)
        obj.rc = rc
        obj.returncode = rc
        obj.out = out
        return obj

    @property
    def ok(self) -> bool:
        return self.rc == 0

    def __iter__(self):  # type: ignore[override]
        yield self.rc
        yield str(self)


TOOLS: list[dict[str, Any]] = [
    {
        "name": "codemode_search",
        "description": (
            "Search available backend MCP tools (github, linear, postgres, filesystem, etc.) and inspect "
            "their argument schemas before writing a `codemode_run` script. Zero backend spawn "
            "when local schemas are cached."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "server": {"type": "string", "description": "Optional backend server name. Omit to list all."},
                "query": {"type": "string", "description": "Case-insensitive substring filter on tool name/description."},
                "with_schema": {"type": "boolean", "default": False, "description": "Include parameter schemas."},
                "limit": {"type": "integer", "default": 25},
            },
        },
    },
    {
        "name": "codemode_run",
        "description": (
            "Hyper Code Mode v4 (Persistent Python REPL + FTS5 + L3 History + Lazy LSP + MCP Proxy). "
            "Variables persist across calls (Prime/RLM L2): use `whos()`, `drop(*names)`, `reset_repl()`, "
            "and `_LAST_OUT` (auto-saved & FTS5-indexed whenever stdout > max_output_chars). "
            "Pre-imported: os, re, glob, json, sqlite3, datetime, time, math, statistics, difflib, "
            "subprocess, itertools, Counter, defaultdict, Path. "
            "Core I/O & Batch Codegen: `read`, `read_many`, `head`, `tail`, `outline`, `rg`, `ctx`, `files`, `fetch`, "
            "`sh` (ShResult: str OR `rc, out = sh(...)`), `sh_ok`, `sh_par`, `git`, `edit`, `write`, `write_many`, "
            "`patch`, `patch_many`, `replace_all(old, new, word=True)`, `insert_lines`, `delete_lines`, `diff`, `table`, `par`, `pmap`, `MEM`. "
            "Knowledge/FTS5 (Porter+Trigram RRF): `fts_index(src, text)`, `fts_index_files(dir_or_paths, glob_pat=None)`, "
            "`fts_search(q, source=None, limit=8)`, `fts_sources()`, `fts_clear(src=None)`. "
            "Durable L3 Stash (survives /compact & restarts): `stash_set(k, v)`, `stash_get(k)`, `stash_list()`, `stash_del(k)`. "
            "Lossless L3 Transcript (query pre-compaction history): `history_search(q, full=False)`, "
            "`history_step(n)`, `history_stats()`, `history_find()`. "
            "Lazy Persistent LSP (rust-analyzer/clangd): `lsp_symbols(path_or_q)`, `lsp_def(path, line, col)`, "
            "`lsp_refs(path, line, col)`, `lsp_hover(path, line, col)`, `lsp_diag(path)`, `lsp_status()`, `lsp_stop()`. "
            "Backend MCPs: `mcp.<server>.<tool>(**kw)`, `call(srv, tool, **kw)`. "
            "ONLY `print()` output returns (smart head+tail cap at 9000 chars)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Python script to execute in the persistent REPL; print() only the distilled answer."},
                "cwd": {"type": "string", "description": "Working directory for relative paths, rg, git, and sh."},
                "session": {"type": "string", "default": "default", "description": "Named persistent REPL session (variables survive across calls)."},
                "reset": {"type": "boolean", "default": False, "description": "Clear persisted user variables in this session before running."},
                "timeout_secs": {"type": "integer", "default": 60, "description": "Per-call timeout in seconds."},
                "max_output_chars": {"type": "integer", "default": 9000, "description": "Hard cap on returned stdout (default 9000; full overflow kept in `_LAST_OUT` & FTS5 '_last_out')."},
            },
            "required": ["code"],
        },
    },
]

_POOL: concurrent.futures.ThreadPoolExecutor | None = None
_POOL_LOCK = threading.Lock()
_MAX_POOL_WORKERS = min(16, max(4, (os.cpu_count() or 4) * 2))


def _get_pool() -> concurrent.futures.ThreadPoolExecutor:
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = concurrent.futures.ThreadPoolExecutor(
                max_workers=_MAX_POOL_WORKERS,
                thread_name_prefix="codemode-io",
            )
        return _POOL


_RTK_LOCK = threading.Lock()
_RTK_REWRITE_FN: Callable[[str], str | None] | None = None
_RTK_LOADED = False


def _load_rtk_rewriter() -> Callable[[str], str | None] | None:
    global _RTK_REWRITE_FN, _RTK_LOADED
    if _RTK_LOADED:
        return _RTK_REWRITE_FN
    with _RTK_LOCK:
        if _RTK_LOADED:
            return _RTK_REWRITE_FN
        try:
            if RTK_ENFORCE_PATH.is_file():
                loader = importlib.machinery.SourceFileLoader("_codemode_rtk_enforce", str(RTK_ENFORCE_PATH))
                spec = importlib.util.spec_from_loader(loader.name, loader)
                if spec is not None:
                    mod = importlib.util.module_from_spec(spec)
                    loader.exec_module(mod)
                    fn = getattr(mod, "rewrite_cmd", None)
                    if callable(fn):
                        _RTK_REWRITE_FN = fn
            if _RTK_REWRITE_FN is None:
                import shutil as _shutil
                rtk_bin = _shutil.which("rtk")
                if rtk_bin:
                    def _cli_rtk_rewrite(cmd: str, _bin: str = rtk_bin) -> str | None:
                        p = subprocess.run([_bin, "rewrite", cmd], capture_output=True, text=True, timeout=2)
                        out = p.stdout.strip()
                        return out if (p.returncode == 0 and out) else None
                    _RTK_REWRITE_FN = _cli_rtk_rewrite
        except (OSError, ImportError, SyntaxError, RuntimeError):
            _RTK_REWRITE_FN = None
        _RTK_LOADED = True
        return _RTK_REWRITE_FN


@functools.lru_cache(maxsize=512)
def _rewrite_rtk_cached(cmd: str) -> str:
    fn = _load_rtk_rewriter()
    if fn is None:
        return cmd
    try:
        rewritten = fn(cmd)
        if isinstance(rewritten, str) and rewritten.strip():
            return rewritten
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return cmd
    return cmd


class BackendClient:
    """Single-owner stdio JSON-RPC 2.0 client for one backend MCP server."""

    _READ_CHUNK = 65536

    def __init__(self, name: str, spec: dict[str, Any]) -> None:
        self.name = name
        self.spec = spec
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._rbuf = bytearray()
        self._next_id = 1
        self._tools_cache: list[dict[str, Any]] | None = None

    def _ensure_started(self) -> subprocess.Popen[bytes]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._rbuf.clear()
        env = dict(os.environ)
        for k, v in (self.spec.get("env") or {}).items():
            env[str(k)] = str(v)
        cmd = [str(self.spec["command"]), *(str(a) for a in (self.spec.get("args") or []))]
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            bufsize=0,
        )
        self._rpc_unlocked(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "replmode", "version": SERVER_VERSION},
            },
            timeout=30.0,
        )
        self._notify_unlocked("notifications/initialized", {})
        return self._proc

    def _send_unlocked(self, obj: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        raw = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        self._proc.stdin.write(raw)
        self._proc.stdin.flush()

    def _notify_unlocked(self, method: str, params: dict[str, Any]) -> None:
        self._send_unlocked({"jsonrpc": "2.0", "method": method, "params": params})

    def _readline_timeout(self, timeout: float) -> bytes:
        assert self._proc is not None and self._proc.stdout is not None
        fd = self._proc.stdout.fileno()
        deadline = time.monotonic() + timeout
        while True:
            nl = self._rbuf.find(b"\n")
            if nl != -1:
                line = bytes(self._rbuf[: nl + 1])
                del self._rbuf[: nl + 1]
                return line
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"backend '{self.name}' timed out after {timeout:.0f}s")
            rlist, _, _ = select.select([fd], [], [], rem)
            if not rlist:
                raise TimeoutError(f"backend '{self.name}' timed out after {timeout:.0f}s")
            chunk = os.read(fd, self._READ_CHUNK)
            if not chunk:
                if self._rbuf:
                    line = bytes(self._rbuf)
                    self._rbuf.clear()
                    return line
                raise RuntimeError(f"backend '{self.name}' closed stdout unexpectedly")
            self._rbuf.extend(chunk)

    def _rpc_unlocked(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        req_id = self._next_id
        self._next_id += 1
        self._send_unlocked({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        while True:
            line = self._readline_timeout(timeout).decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("id") != req_id:
                continue
            if "error" in msg and msg["error"] is not None:
                raise RuntimeError(f"{self.name}.{method} error: {msg['error']}")
            return msg.get("result")

    def list_tools(self, allow_spawn: bool = True) -> list[dict[str, Any]]:
        cached_tools = self._tools_cache
        if cached_tools is not None:
            return cached_tools
        cache_dir = SCHEMA_CACHE_ROOT / self.name
        if cache_dir.is_dir():
            cached: list[dict[str, Any]] = []
            for p in sorted(cache_dir.glob("*.json")):
                try:
                    d = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(d, dict) and d.get("name"):
                        cached.append(d)
                except (OSError, json.JSONDecodeError):
                    continue
            if cached:
                self._tools_cache = cached
                return cached
        if not allow_spawn:
            return []
        with self._lock:
            if self._tools_cache is not None:
                return self._tools_cache
            self._ensure_started()
            res = self._rpc_unlocked("tools/list", {}, timeout=30.0) or {}
            self._tools_cache = list(res.get("tools") or [])
            return self._tools_cache

    def call_tool(self, tool_name: str, arguments: dict[str, Any], timeout: float = 60.0) -> Any:
        with self._lock:
            self._ensure_started()
            res = self._rpc_unlocked(
                "tools/call",
                {"name": tool_name, "arguments": arguments},
                timeout=timeout,
            ) or {}
        content = res.get("content") or []
        texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
        joined = "\n".join(texts) if texts else json.dumps(res)
        if res.get("isError"):
            raise RuntimeError(f"{self.name}.{tool_name} failed: {joined}")
        stripped = joined.strip()
        if stripped and stripped[0] in "{[":
            try:
                return json.loads(stripped)
            except json.JSONDecodeError:
                pass
        return joined

    def close(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            self._rbuf.clear()
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except OSError:
            return


class ServerProxy:
    def __init__(self, client: BackendClient, timeout: float) -> None:
        self._client = client
        self._timeout = timeout

    def __getattr__(self, tool_name: str) -> Callable[..., Any]:
        def _invoke(**kwargs: Any) -> Any:
            return self._client.call_tool(tool_name, kwargs, timeout=self._timeout)

        return _invoke


class McpNamespace:
    ALIASES: ClassVar[dict[str, str]] = {}

    def __init__(self, clients: dict[str, BackendClient], timeout: float) -> None:
        self._clients = clients
        self._timeout = timeout

    def __getattr__(self, name: str) -> ServerProxy:
        resolved = self.ALIASES.get(name, name)
        c = self._clients.get(resolved) or self._clients.get(resolved.replace("_", "-"))
        if c is None:
            raise AttributeError(f"Unknown backend MCP server '{name}'. Available: {sorted(self._clients)}")
        return ServerProxy(c, self._timeout)


def load_clients() -> dict[str, BackendClient]:
    if not CONFIG_PATH.exists():
        return {}
    data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    raw = data.get("servers") or data.get("mcpServers") or {}
    return {name: BackendClient(name, spec) for name, spec in raw.items()}


CLIENTS = load_clients()


def cleanup_all() -> None:
    global _POOL
    with contextlib.suppress(Exception):
        _v4.LSP.stop_all()
    for c in CLIENTS.values():
        c.close()
    with _POOL_LOCK:
        pool = _POOL
        _POOL = None
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)


atexit.register(cleanup_all)
signal.signal(signal.SIGTERM, lambda *_: (cleanup_all(), sys.exit(0)))


def _resolve_path(path: str | os.PathLike[str], base_cwd: Path) -> Path:
    p = Path(os.path.expanduser(str(path)))
    return p if p.is_absolute() else (base_cwd / p)


def _terminate_proc(proc: subprocess.Popen[str]) -> None:
    if proc.stdout is not None:
        with contextlib.suppress(OSError):
            proc.stdout.close()
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1.0)


@overload
def par(*fns: Callable[[], Any]) -> list[Any]: ...


@overload
def par(**named_fns: Callable[[], Any]) -> dict[str, Any]: ...


def par(*fns: Callable[[], Any], **named_fns: Callable[[], Any]) -> list[Any] | dict[str, Any]:
    """Run zero-arg callables concurrently on the shared I/O pool, preserving order/keys."""
    if fns and named_fns:
        raise TypeError("par() accepts either positional or keyword callables, not both")
    if named_fns:
        items = list(named_fns.items())
        if len(items) == 1:
            k, fn = items[0]
            return {k: fn()}
        pool = _get_pool()
        futs = [(k, pool.submit(fn)) for k, fn in items]
        try:
            return {k: fut.result() for k, fut in futs}
        except BaseException:
            for _, fut in futs:
                fut.cancel()
            raise
    if not fns:
        return []
    if len(fns) == 1:
        return [fns[0]()]
    pool = _get_pool()
    futs_list = [pool.submit(fn) for fn in fns]
    try:
        return [fut.result() for fut in futs_list]
    except BaseException:
        for fut in futs_list:
            fut.cancel()
        raise


def pmap(
    fn: Callable[[_T], _R],
    items: Iterable[_T],
    max_workers: int | None = None,
) -> list[_R]:
    """Run `fn(item)` concurrently across `items`, preserving input order."""
    seq = list(items)
    if len(seq) <= 1:
        return [fn(x) for x in seq]
    pool = _get_pool()
    if max_workers is not None and max_workers > 0:
        sem = threading.Semaphore(int(max_workers))

        def _bounded(item: _T) -> _R:
            with sem:
                return fn(item)

        futs = [pool.submit(_bounded, x) for x in seq]
    else:
        futs = [pool.submit(fn, x) for x in seq]
    try:
        return [fut.result() for fut in futs]
    except BaseException:
        for fut in futs:
            fut.cancel()
        raise


def _make_helpers(base_cwd: Path, timeout: float) -> dict[str, Any]:
    base_prefix = str(base_cwd).rstrip(os.sep) + os.sep

    def _rel(fpath: str) -> str:
        if fpath.startswith(base_prefix):
            return fpath[len(base_prefix) :]
        return fpath

    def read(path: str | os.PathLike[str], start: int = 1, end: int | None = None, numbered: bool = False) -> str:
        p = _resolve_path(path, base_cwd)
        s = max(1, int(start))
        if end is not None:
            e = int(end)
            if e < s:
                return ""
            stop: int | None = e
        else:
            stop = None
        with p.open("r", encoding="utf-8", errors="replace", newline=None) as f:
            sliced = [line.rstrip("\n") for line in itertools.islice(f, s - 1, stop)]
        if numbered:
            return "\n".join(f"{i}: {line}" for i, line in enumerate(sliced, s))
        return "\n".join(sliced)

    def rg(
        pattern: str,
        path: str = ".",
        glob: str | list[str] | None = None,
        max_hits: int = 100,
        ignore_case: bool = False,
        fixed: bool = False,
    ) -> list[dict[str, Any]]:
        if max_hits <= 0:
            return []
        target = str(_resolve_path(path, base_cwd))
        cmd = ["rg", "--json", "--no-messages"]
        if ignore_case:
            cmd.append("-i")
        if fixed:
            cmd.append("-F")
        if isinstance(glob, str):
            cmd.extend(["-g", glob])
        elif isinstance(glob, list):
            for g in glob:
                cmd.extend(["-g", g])
        cmd.extend([pattern, target])

        eff_timeout = min(timeout, 30.0)
        proc = subprocess.Popen(
            cmd,
            cwd=base_cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        timed_out = threading.Event()
        timer = threading.Timer(eff_timeout, lambda: (timed_out.set(), proc.kill()))
        timer.daemon = True
        timer.start()
        hits: list[dict[str, Any]] = []
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                if '"type":"match"' not in raw and '"type": "match"' not in raw:
                    continue
                try:
                    ev = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if ev.get("type") != "match":
                    continue
                data = ev["data"]
                fpath = _rel(data["path"].get("text") or "")
                hits.append({
                    "file": fpath,
                    "line": data["line_number"],
                    "text": (data["lines"].get("text") or "").rstrip("\r\n"),
                })
                if len(hits) >= max_hits:
                    break
        finally:
            timer.cancel()
            _terminate_proc(proc)
        if timed_out.is_set():
            raise subprocess.TimeoutExpired(cmd, eff_timeout)
        return hits

    def files(path: str = ".", glob: str | list[str] | None = None, max_files: int = 200) -> list[str]:
        if max_files <= 0:
            return []
        target = str(_resolve_path(path, base_cwd))
        cmd = ["rg", "--files", "--no-messages"]
        if isinstance(glob, str):
            cmd.extend(["-g", glob])
        elif isinstance(glob, list):
            for g in glob:
                cmd.extend(["-g", g])
        cmd.append(target)

        eff_timeout = min(timeout, 20.0)
        proc = subprocess.Popen(
            cmd,
            cwd=base_cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        timed_out = threading.Event()
        timer = threading.Timer(eff_timeout, lambda: (timed_out.set(), proc.kill()))
        timer.daemon = True
        timer.start()
        out: list[str] = []
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                if not line:
                    continue
                out.append(_rel(line))
                if len(out) >= max_files:
                    break
        finally:
            timer.cancel()
            _terminate_proc(proc)
        if timed_out.is_set():
            raise subprocess.TimeoutExpired(cmd, eff_timeout)
        return out

    def sh(
        cmd: str,
        cwd: str | None = None,
        timeout_s: float | None = None,
        raw: bool = False,
        *,
        timeout: float | None = None,
    ) -> ShResult:
        run_cwd = _resolve_path(cwd, base_cwd) if cwd else base_cwd
        effective = cmd if raw else _rewrite_rtk_cached(cmd)
        eff_timeout = timeout if timeout is not None else (timeout_s if timeout_s is not None else default_timeout)
        p = subprocess.run(
            ["bash", "-lc", effective],
            cwd=run_cwd,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=eff_timeout,
        )
        return ShResult(p.returncode, p.stdout)

    def sh_ok(
        cmd: str,
        cwd: str | None = None,
        timeout: float | None = None,
        raw: bool = False,
    ) -> str:
        res = sh(cmd, cwd=cwd, timeout=timeout, raw=raw)
        if res.rc != 0:
            raise RuntimeError(f"sh_ok({cmd!r}) exited {res.rc}:\n{res.out[-2000:]}")
        return str(res)

    def sh_par(
        cmds: list[str] | dict[str, str],
        cwd: str | None = None,
        timeout: float | None = None,
        raw: bool = False,
    ) -> list[ShResult] | dict[str, ShResult]:
        if isinstance(cmds, dict):
            return par(**{k: (lambda c=c: sh(c, cwd=cwd, timeout=timeout, raw=raw)) for k, c in cmds.items()})
        return pmap(lambda c: sh(c, cwd=cwd, timeout=timeout, raw=raw), cmds)

    def read_many(
        paths: Iterable[str | os.PathLike[str]],
        start: int = 1,
        end: int | None = None,
        numbered: bool = False,
    ) -> dict[str, str]:
        plist = [str(p) for p in paths]
        vals = pmap(lambda p: read(p, start=start, end=end, numbered=numbered), plist)
        return dict(zip(plist, vals))

    def head(path: str | os.PathLike[str], n: int = 60, numbered: bool = True) -> str:
        return read(path, start=1, end=max(1, int(n)), numbered=numbered)

    def tail(path: str | os.PathLike[str], n: int = 60, numbered: bool = True) -> str:
        p = _resolve_path(path, base_cwd)
        with p.open("r", encoding="utf-8", errors="replace", newline=None) as f:
            lines = [line.rstrip("\n") for line in f]
        total = len(lines)
        start = max(1, total - max(1, int(n)) + 1)
        sliced = lines[start - 1 :]
        if numbered:
            return "\n".join(f"{i}: {line}" for i, line in enumerate(sliced, start))
        return "\n".join(sliced)

    def ctx(
        pattern: str,
        path: str = ".",
        before: int = 3,
        after: int = 3,
        glob: str | list[str] | None = None,
        max_hits: int = 40,
        ignore_case: bool = False,
        fixed: bool = False,
    ) -> str:
        """Ripgrep with surrounding context lines, grouped cleanly by file."""
        hits = rg(pattern, path=path, glob=glob, max_hits=max_hits, ignore_case=ignore_case, fixed=fixed)
        if not hits:
            return "(no matches)"
        by_file: dict[str, list[int]] = defaultdict(list)
        for h in hits:
            by_file[h["file"]].append(int(h["line"]))
        blocks: list[str] = []
        for fpath, lnos in by_file.items():
            p = _resolve_path(fpath, base_cwd)
            try:
                lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            # Merge overlapping [lno - before, lno + after] windows
            ranges: list[list[int]] = []
            for ln in sorted(set(lnos)):
                lo = max(1, ln - before)
                hi = min(len(lines), ln + after)
                if ranges and lo <= ranges[-1][1] + 1:
                    ranges[-1][1] = max(ranges[-1][1], hi)
                else:
                    ranges.append([lo, hi])
            match_set = set(lnos)
            blocks.append(f"=== {fpath} ===")
            for lo, hi in ranges:
                for i in range(lo, hi + 1):
                    mark = ">" if i in match_set else " "
                    blocks.append(f"{mark}{i:5d}: {lines[i - 1]}")
                if len(ranges) > 1:
                    blocks.append("---")
        return "\n".join(blocks)

    _OUTLINE_PATTERNS: dict[str, list[tuple[str, re.Pattern[str]]]] = {
        ".rs": [
            ("mod", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+(\w+)")),
            ("struct", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|union|trait|type)\s+(\w+[^{;]{0,60})")),
            ("impl", re.compile(r"^\s*(?:unsafe\s+)?impl(?:<[^>]*>)?\s+([^{]{1,80})")),
            ("fn", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:const\s+|async\s+|unsafe\s+|extern\s+\"[^\"]*\"\s+)*fn\s+(\w+[^{;]{0,80})")),
        ],
        ".ts": [
            ("class", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(?:class|interface|type|enum)\s+(\w+[^{=;]{0,60})")),
            ("fn", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+(\w+[^(]*\([^)]{0,60}\))")),
            ("const", re.compile(r"^\s*(?:export\s+)?const\s+(\w+)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_]\w*)\s*=>")),
        ],
        ".go": [
            ("type", re.compile(r"^type\s+(\w+\s+(?:struct|interface)\b)")),
            ("fn", re.compile(r"^func\s+([^{]{1,90})")),
        ],
        ".md": [
            ("h", re.compile(r"^(#{1,4}\s+.{1,80})")),
        ],
    }

    def outline(path: str | os.PathLike[str], max_items: int = 120) -> str:
        """Compact symbol + line-number outline for .py/.rs/.ts/.tsx/.js/.go/.c/.cpp/.md."""
        p = _resolve_path(path, base_cwd)
        ext = p.suffix.lower()
        text = p.read_text(encoding="utf-8", errors="replace")
        items: list[str] = []
        if ext == ".py":
            try:
                tree = ast.parse(text)
                for node in ast.walk(tree):
                    pass  # validate parse
                def _walk_py(body: list[ast.stmt], prefix: str = "") -> None:
                    for n in body:
                        if isinstance(n, ast.ClassDef):
                            end_ln = getattr(n, "end_lineno", n.lineno)
                            items.append(f"L{n.lineno}-{end_ln}: class {prefix}{n.name}")
                            _walk_py(n.body, f"{prefix}{n.name}.")
                        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            end_ln = getattr(n, "end_lineno", n.lineno)
                            kind = "async def" if isinstance(n, ast.AsyncFunctionDef) else "def"
                            args_s = ", ".join(a.arg for a in n.args.args[:6])
                            if len(n.args.args) > 6:
                                args_s += ", ..."
                            items.append(f"L{n.lineno}-{end_ln}: {kind} {prefix}{n.name}({args_s})")
                _walk_py(tree.body)
            except SyntaxError:
                pass
        if not items:
            key = ".ts" if ext in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs") else ext
            pats = _OUTLINE_PATTERNS.get(key)
            if not pats and ext in (".c", ".cc", ".cpp", ".h", ".hpp"):
                pats = [("def", re.compile(r"^(?:template\s*<[^>]*>\s*)?(?:class|struct|enum|namespace)\s+(\w+)|^[A-Za-z_][\w:*&<>\s]{1,50}\s+(\w+)\s*\([^;]{0,60}\)\s*(?:const\s*)?\{?$"))]
            if pats:
                for ln, line in enumerate(text.splitlines(), 1):
                    for kind, pat in pats:
                        m = pat.match(line)
                        if m:
                            sig = next((g for g in m.groups() if g), line.strip()).strip().rstrip("{")
                            items.append(f"L{ln}: {kind} {sig}")
                            break
                    if len(items) >= max_items:
                        break
        total_lines = text.count("\n") + (1 if text and not text.endswith("\n") else 0)
        hdr = f"# {p.name} ({total_lines} lines, {len(items)} symbols)"
        if len(items) > max_items:
            items = items[:max_items] + [f"... (+{len(items) - max_items} more)"]
        return "\n".join([hdr, *items]) if items else hdr

    def write(path: str | os.PathLike[str], content: str, append: bool = False) -> int:
        p = _resolve_path(path, base_cwd)
        p.parent.mkdir(parents=True, exist_ok=True)
        if append:
            with p.open("a", encoding="utf-8") as f:
                f.write(content)
            return len(content)
        mode = (p.stat().st_mode & 0o777) if p.exists() else 0o644
        tmp = p.with_name(p.name + ".codemode.tmp")
        tmp.write_text(content, encoding="utf-8")
        os.chmod(tmp, mode)
        os.replace(tmp, p)
        return len(content)

    def _apply_edits_in_mem(p: Path, text: str, edits: list[Any]) -> tuple[str, int]:
        updated = text
        applied = 0
        for item in edits:
            if isinstance(item, dict):
                old = item["old"]
                new = item["new"]
                cnt = int(item.get("count", 1))
            else:
                old, new = item[0], item[1]
                cnt = int(item[2]) if len(item) > 2 else 1
            found = updated.count(old)
            if found == 0:
                raise ValueError(f"patch({p}): target not found: {old[:80]!r}")
            if cnt > 0 and found != cnt:
                raise ValueError(f"patch({p}): expected {cnt} match(es), found {found} for {old[:80]!r}")
            updated = updated.replace(old, new) if cnt <= 0 else updated.replace(old, new, cnt)
            applied += found if cnt <= 0 else cnt
        return updated, applied

    def diff(a: str, b: str, label_a: str = "before", label_b: str = "after", n: int = 2) -> str:
        return "\n".join(difflib.unified_diff(a.splitlines(), b.splitlines(), fromfile=label_a, tofile=label_b, lineterm="", n=n))

    def patch(path: str | os.PathLike[str], edits: list[Any], show_diff: bool = False) -> str:
        """Atomically apply multiple (old, new[, count]) edits to one file."""
        p = _resolve_path(path, base_cwd)
        orig = p.read_text(encoding="utf-8")
        updated, applied = _apply_edits_in_mem(p, orig, edits)
        write(p, updated)
        added = sum(1 for l in difflib.ndiff(orig.splitlines(), updated.splitlines()) if l.startswith("+ "))
        removed = sum(1 for l in difflib.ndiff(orig.splitlines(), updated.splitlines()) if l.startswith("- "))
        summary = f"patched {_rel(str(p))}: {applied} edits (+{added}/-{removed} lines)"
        if show_diff:
            return summary + "\n" + diff(orig, updated, _rel(str(p)), _rel(str(p)))
        return summary

    def patch_many(edits_by_path: dict[str | os.PathLike[str], list[Any]], show_diff: bool = False) -> str:
        """All-or-nothing atomic multi-file patcher: validates every file before writing any."""
        staged: list[tuple[Path, str, str, int]] = []
        for raw_p, edits in edits_by_path.items():
            p = _resolve_path(raw_p, base_cwd)
            orig = p.read_text(encoding="utf-8")
            updated, applied = _apply_edits_in_mem(p, orig, edits)
            staged.append((p, orig, updated, applied))
        out_lines: list[str] = []
        for p, orig, updated, applied in staged:
            write(p, updated)
            dlines = list(difflib.unified_diff(orig.splitlines(), updated.splitlines(), fromfile=_rel(str(p)), tofile=_rel(str(p)), lineterm="", n=2))
            added = sum(1 for l in dlines if l.startswith("+") and not l.startswith("+++"))
            removed = sum(1 for l in dlines if l.startswith("-") and not l.startswith("---"))
            out_lines.append(f"patched {_rel(str(p))}: {applied} edits (+{added}/-{removed})")
            if show_diff and dlines:
                out_lines.append("\n".join(dlines))
        return "\n".join(out_lines)

    def table(rows: Iterable[Iterable[Any]], headers: list[str] | None = None, max_rows: int = 50) -> str:
        rlist = [[str(c) for c in r] for r in itertools.islice(rows, max_rows)]
        if headers:
            all_rows = [[str(h) for h in headers], *rlist]
        else:
            all_rows = rlist
        if not all_rows:
            return "(empty)"
        ncols = max(len(r) for r in all_rows)
        widths = [max((len(r[i]) if i < len(r) else 0) for r in all_rows) for i in range(ncols)]
        def fmt(r: list[str]) -> str:
            return "| " + " | ".join((r[i] if i < len(r) else "").ljust(widths[i]) for i in range(ncols)) + " |"
        out_l = [fmt(all_rows[0])]
        if headers:
            out_l.append("| " + " | ".join("-" * w for w in widths) + " |")
            out_l.extend(fmt(r) for r in all_rows[1:])
        else:
            out_l.extend(fmt(r) for r in all_rows[1:])
        return "\n".join(out_l)

    def stat_cache(key: str, path: str | os.PathLike[str], loader: Callable[[Path], Any]) -> Any:
        """Cache parsed file content in MEM keyed by (resolved_path, mtime_ns, size)."""
        p = _resolve_path(path, base_cwd)
        st = p.stat()
        sig = (str(p), st.st_mtime_ns, st.st_size)
        cache = MEM.setdefault("_stat_cache", {})
        hit = cache.get(key)
        if hit is not None and hit[0] == sig:
            return hit[1]
        val = loader(p)
        cache[key] = (sig, val)
        return val

    default_timeout = timeout

    def git(*args: str, cwd: str | None = None) -> str:
        run_cwd = _resolve_path(cwd, base_cwd) if cwd else base_cwd
        p = subprocess.run(
            ["git", *args],
            cwd=run_cwd,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=min(timeout, 30.0),
        )
        if p.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} exited {p.returncode}:\n{p.stdout}")
        return p.stdout

    def edit(path: str | os.PathLike[str], old: str, new: str, count: int = 1) -> int:
        p = _resolve_path(path, base_cwd)
        text = p.read_text(encoding="utf-8")
        found = text.count(old)
        if found == 0:
            raise ValueError(f"edit({p}): target string not found")
        if count > 0 and found != count:
            raise ValueError(f"edit({p}): expected {count} match(es), found {found}")
        updated = text.replace(old, new) if count <= 0 else text.replace(old, new, count)
        mode = p.stat().st_mode & 0o777
        tmp = p.with_name(p.name + ".codemode.tmp")
        tmp.write_text(updated, encoding="utf-8")
        os.chmod(tmp, mode)
        os.replace(tmp, p)
        return found if count <= 0 else count

    class _HtmlTextExtractor(html.parser.HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self._skip = 0
            self._parts: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag in ("script", "style", "noscript", "svg"):
                self._skip += 1
            elif tag in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "section", "article"):
                self._parts.append("\n")

        def handle_endtag(self, tag: str) -> None:
            if tag in ("script", "style", "noscript", "svg") and self._skip > 0:
                self._skip -= 1

        def handle_data(self, data: str) -> None:
            if self._skip == 0 and data:
                self._parts.append(data)

        def text(self) -> str:
            raw_t = "".join(self._parts)
            lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw_t.splitlines()]
            return "\n".join(ln for ln in lines if ln)

    def fetch(
        url: str,
        *,
        index_as: str | None = None,
        max_chars: int = 24_000,
        timeout: float = 15.0,
        raw: bool = False,
        headers: dict[str, str] | None = None,
    ) -> str:
        """Fetch a URL, strip HTML cleanly, and auto-index large pages into FTS5."""
        req_headers = {"User-Agent": f"replmode/{SERVER_VERSION}", **(headers or {})}
        req = urllib.request.Request(url, headers=req_headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            body = resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
        text = body
        if not raw and ("html" in ctype or body.lstrip().startswith(("<!DOCTYPE", "<!doctype", "<html"))):
            ext = _HtmlTextExtractor()
            ext.feed(body)
            text = ext.text()
        if index_as:
            _v4.FTS.index(index_as, text, replace=True)
        elif len(text) > max_chars:
            auto_src = f"url:{url[:80]}"
            _v4.FTS.index(auto_src, text, replace=True)
            return (
                text[:max_chars]
                + f"\n... [fetch truncated {len(text):,} -> {max_chars:,} chars; full text indexed in FTS5 as {auto_src!r}]"
            )
        return text[:max_chars] if len(text) > max_chars else text

    def write_many(
        files_map: dict[str | os.PathLike[str], str],
        *,
        overwrite: bool = True,
    ) -> str:
        """Atomically write multiple files (great for batch function/module scaffolding)."""
        resolved: list[tuple[Path, str]] = []
        for raw_p, content in files_map.items():
            p = _resolve_path(raw_p, base_cwd)
            if not overwrite and p.exists():
                raise FileExistsError(f"write_many: target already exists and overwrite=False: {p}")
            resolved.append((p, content))
        total_lines = 0
        total_bytes = 0
        for p, content in resolved:
            write(p, content)
            total_lines += content.count("\n") + (1 if content and not content.endswith("\n") else 0)
            total_bytes += len(content.encode("utf-8"))
        return f"wrote {len(resolved)} files ({total_lines:,} lines, {total_bytes:,} bytes)"

    def replace_all(
        old: str,
        new: str,
        path: str | os.PathLike[str] | list[str | os.PathLike[str]] = ".",
        *,
        glob: str | None = None,
        regex: bool = False,
        word: bool = False,
        ignore_case: bool = False,
        dry_run: bool = False,
        max_files: int = 500,
        max_file_bytes: int = 1_000_000,
    ) -> dict[str, Any]:
        """Mechanically rename/replace across files atomically (literal, whole-word, or regex)."""
        if not old:
            raise ValueError("replace_all: `old` must be non-empty")
        flags = re.IGNORECASE if ignore_case else 0
        pat: re.Pattern[str] | None = None
        if regex:
            pat = re.compile(old, flags)
        elif word:
            pat = re.compile(r"\b" + re.escape(old) + r"\b", flags)
        elif ignore_case:
            pat = re.compile(re.escape(old), flags)

        if isinstance(path, (str, os.PathLike)):
            p_root = _resolve_path(path, base_cwd)
            targets = [str(p_root)] if p_root.is_file() else files(str(p_root), glob=glob, max_files=max_files)
        else:
            targets = [str(_resolve_path(x, base_cwd)) for x in path[:max_files]]

        staged: list[tuple[Path, str, int]] = []
        scanned = 0
        for fp in targets:
            p = Path(fp)
            try:
                if not p.is_file() or p.stat().st_size > max_file_bytes:
                    continue
                raw_b = p.read_bytes()
                if b"\x00" in raw_b[:4096]:
                    continue
                txt = raw_b.decode("utf-8", errors="replace")
            except OSError:
                continue
            scanned += 1
            if pat is not None:
                repl_fn: Any = new if regex else (lambda _m, _new=new: _new)
                updated, cnt = pat.subn(repl_fn, txt)
            else:
                cnt = txt.count(old)
                updated = txt.replace(old, new) if cnt else txt
            if cnt > 0 and updated != txt:
                staged.append((p, updated, cnt))

        if not dry_run:
            for p, updated, _cnt in staged:
                mode = p.stat().st_mode & 0o777
                tmp = p.with_name(p.name + ".codemode.tmp")
                tmp.write_text(updated, encoding="utf-8")
                os.chmod(tmp, mode)
                os.replace(tmp, p)

        return {
            "dry_run": dry_run,
            "files_scanned": scanned,
            "files_changed": len(staged),
            "total_replacements": sum(c for _, _, c in staged),
            "changes": [{"file": _rel(str(p)), "count": c} for p, _, c in staged[:100]],
        }

    def insert_lines(
        path: str | os.PathLike[str],
        line: int,
        text: str,
        *,
        before: bool = False,
    ) -> str:
        """Insert text at 1-based `line` (after by default, or before=True; line=0 prepends)."""
        p = _resolve_path(path, base_cwd)
        orig = p.read_text(encoding="utf-8")
        lines = orig.splitlines(keepends=True)
        add = text if (not text or text.endswith("\n")) else text + "\n"
        if line <= 0:
            idx = 0
        else:
            idx = max(0, min(len(lines), line - 1 if before else line))
        if idx == len(lines) and lines and not lines[-1].endswith("\n"):
            lines[-1] = lines[-1] + "\n"
        lines.insert(idx, add)
        updated = "".join(lines)
        mode = p.stat().st_mode & 0o777
        tmp = p.with_name(p.name + ".codemode.tmp")
        tmp.write_text(updated, encoding="utf-8")
        os.chmod(tmp, mode)
        os.replace(tmp, p)
        added_n = add.count("\n")
        return f"inserted {added_n} lines at {_rel(str(p))}:{idx + 1}"

    def delete_lines(path: str | os.PathLike[str], start: int, end: int) -> str:
        """Delete 1-based inclusive line range [start, end]."""
        if start < 1 or end < start:
            raise ValueError(f"delete_lines: invalid range {start}..{end}")
        p = _resolve_path(path, base_cwd)
        lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
        if start > len(lines):
            raise ValueError(f"delete_lines: start {start} > file length {len(lines)}")
        clamped_end = min(end, len(lines))
        del lines[start - 1 : clamped_end]
        updated = "".join(lines)
        mode = p.stat().st_mode & 0o777
        tmp = p.with_name(p.name + ".codemode.tmp")
        tmp.write_text(updated, encoding="utf-8")
        os.chmod(tmp, mode)
        os.replace(tmp, p)
        return f"deleted {clamped_end - start + 1} lines ({start}..{clamped_end}) in {_rel(str(p))}"

    return {
        "read": read,
        "read_many": read_many,
        "head": head,
        "tail": tail,
        "outline": outline,
        "rg": rg,
        "ctx": ctx,
        "files": files,
        "fetch": fetch,
        "sh": sh,
        "sh_ok": sh_ok,
        "sh_par": sh_par,
        "git": git,
        "edit": edit,
        "write": write,
        "write_many": write_many,
        "replace_all": replace_all,
        "insert_lines": insert_lines,
        "delete_lines": delete_lines,
        "patch": patch,
        "patch_many": patch_many,
        "diff": diff,
        "table": table,
        "stat_cache": stat_cache,
        "par": par,
        "pmap": pmap,
        "MEM": MEM,
        "Path": Path,
        "CWD": base_cwd,
    }


def handle_search(args: dict[str, Any]) -> tuple[bool, str]:
    srv = args.get("server")
    query = (args.get("query") or "").strip().lower()
    with_schema = bool(args.get("with_schema", False))
    limit = max(1, min(100, int(args.get("limit") or 25)))

    if not CLIENTS:
        return True, f"No backend servers configured in {CONFIG_PATH}"
    names = [srv] if srv else sorted(CLIENTS)
    out_lines: list[str] = []
    total_matches = 0
    for name in names:
        c = CLIENTS.get(name)
        if c is None:
            return True, f"Unknown server '{name}'. Available: {sorted(CLIENTS)}"
        tools = c.list_tools(allow_spawn=True)
        matched = []
        for t in tools:
            tname = str(t.get("name", ""))
            tdesc = str(t.get("description", ""))
            if not query or query in tname.lower() or query in tdesc.lower():
                matched.append(t)
        total_matches += len(matched)
        out_lines.append(f"# {name} ({len(matched)}/{len(tools)} tools matched)")
        for t in matched[:limit]:
            tname = t.get("name", "")
            desc1 = " ".join(str(t.get("description", "")).split())[:140]
            if with_schema:
                schema = t.get("inputSchema") or t.get("parameters") or {}
                out_lines.append(f"- {name}.{tname}: {desc1}\n  schema: {json.dumps(schema, separators=(',', ':'))}")
            else:
                out_lines.append(f"- {name}.{tname}: {desc1}")
        if len(matched) > limit:
            out_lines.append(f"  ... (+{len(matched) - limit} more; refine `query` or raise `limit`)")
    if total_matches == 0:
        out_lines.append("(no matching tools)")
    return False, "\n".join(out_lines)


def handle_run(args: dict[str, Any]) -> tuple[bool, str]:
    code = args.get("code")
    if not isinstance(code, str) or not code.strip():
        return True, "codemode_run requires non-empty `code`"
    timeout = float(args.get("timeout_secs") or 60)
    max_chars = max(512, min(64000, int(args.get("max_output_chars") or 9000)))
    base_cwd = Path(os.path.expanduser(args["cwd"])).resolve() if args.get("cwd") else Path.cwd()
    session_id = str(args.get("session") or "default")
    do_reset = bool(args.get("reset", False))

    def call(server: str, tool: str, **kwargs: Any) -> Any:
        resolved = McpNamespace.ALIASES.get(server, server)
        c = CLIENTS.get(resolved) or CLIENTS.get(resolved.replace("_", "-"))
        if c is None:
            raise KeyError(f"Unknown server '{server}'. Available: {sorted(CLIENTS)}")
        return c.call_tool(tool, kwargs, timeout=timeout)

    def tools(server: str, query: str = "") -> list[str]:
        resolved = McpNamespace.ALIASES.get(server, server)
        c = CLIENTS.get(resolved) or CLIENTS.get(resolved.replace("_", "-"))
        if c is None:
            raise KeyError(f"Unknown server '{server}'. Available: {sorted(CLIENTS)}")
        q = query.lower()
        return [t["name"] for t in c.list_tools(allow_spawn=True) if not q or q in t["name"].lower()]

    core_helpers = _make_helpers(base_cwd, timeout)
    v4_helpers = _v4.make_v4_helpers(base_cwd, _resolve_path, core_helpers["files"], _get_pool)

    base_bindings: dict[str, Any] = {
        "__builtins__": __builtins__,
        "mcp": McpNamespace(CLIENTS, timeout),
        "call": call,
        "tools": tools,
        "servers": sorted(CLIENTS),
        "json": json,
        "csv": csv,
        "tomllib": tomllib,
        "os": os,
        "re": re,
        "glob": glob_mod,
        "sqlite3": sqlite3,
        "datetime": datetime,
        "time": time,
        "math": math,
        "statistics": statistics,
        "difflib": difflib,
        "subprocess": subprocess,
        "itertools": itertools,
        "collections": collections,
        "Counter": Counter,
        "defaultdict": defaultdict,
        **core_helpers,
        **v4_helpers,
    }
    reserved_keys = set(base_bindings) | {"whos", "drop", "reset_repl", "__name__", "__doc__"}

    with _REPL_LOCK:
        if do_reset or session_id not in _REPL_SESSIONS:
            _REPL_SESSIONS[session_id] = {}
        ns = _REPL_SESSIONS[session_id]

        def whos() -> list[dict[str, Any]]:
            rows: list[dict[str, Any]] = []
            for k, v in sorted(ns.items()):
                if k in reserved_keys or (k.startswith("_") and k != "_LAST_OUT"):
                    continue
                size: int | None = None
                with contextlib.suppress(TypeError):
                    size = len(v)  # type: ignore[arg-type]
                rows.append({"name": k, "type": type(v).__name__, "len": size})
            return rows

        def drop(*names: str) -> list[str]:
            removed: list[str] = []
            for n in names:
                if n not in reserved_keys and n in ns:
                    del ns[n]
                    removed.append(n)
            return removed

        def reset_repl() -> int:
            user_keys = [k for k in list(ns) if k not in reserved_keys]
            for k in user_keys:
                del ns[k]
            return len(user_keys)

        ns.update(base_bindings)
        ns["whos"] = whos
        ns["drop"] = drop
        ns["reset_repl"] = reset_repl

        buf = io.StringIO()
        err = False
        prev_cwd: Path | None = None
        try:
            if args.get("cwd"):
                prev_cwd = Path.cwd()
                os.chdir(base_cwd)
            with contextlib.redirect_stdout(buf):
                exec(compile(code, "<codemode_run>", "exec"), ns, ns)  # noqa: S102
        except Exception:  # noqa: BLE001
            err = True
            buf.write("\n" + traceback.format_exc())
        finally:
            if prev_cwd is not None:
                with contextlib.suppress(OSError):
                    os.chdir(prev_cwd)

        out = buf.getvalue()
        if len(out) > max_chars:
            ns["_LAST_OUT"] = out
            fts_note = ""
            with contextlib.suppress(Exception):
                idx_info = _v4.FTS.index("_last_out", out, replace=True)
                fts_note = f" & FTS5 source '_last_out' ({idx_info['chunks']} chunks)"
            head_n = int(max_chars * 0.70)
            tail_n = max(200, max_chars - head_n - 180)
            omitted_chars = len(out) - head_n - tail_n
            omitted_lines = out[head_n:-tail_n].count("\n")
            out = (
                out[:head_n]
                + f"\n\n... [omitted {omitted_chars:,} chars / ~{omitted_lines:,} lines; full output ({len(out):,} chars) saved in `_LAST_OUT`{fts_note} — slice `_LAST_OUT` or call `fts_search(..., source='_last_out')`] ...\n\n"
                + out[-tail_n:]
            )
    if not out.strip() and not err:
        out = "(ok; no stdout — print() the distilled result you need)"
    return err, out


def write_msg(obj: dict[str, Any]) -> None:
    _WIRE_OUT.write(json.dumps(obj, separators=(",", ":")) + "\n")
    _WIRE_OUT.flush()


def main() -> int:
    global _WIRE_OUT
    # Isolate the JSON-RPC wire on a private duplicated FD and route OS fd 1 -> stderr
    # so child processes spawned inside `codemode_run` without capture_output=True can
    # NEVER corrupt the MCP stdio stream.
    try:
        proto_fd = os.dup(1)
        os.dup2(2, 1)
        _WIRE_OUT = os.fdopen(proto_fd, "w", encoding="utf-8", buffering=1)
    except OSError:
        _WIRE_OUT = sys.stdout

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue

        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        if method == "initialize":
            write_msg({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "replmode", "version": SERVER_VERSION},
                },
            })
        elif method == "notifications/initialized":
            continue
        elif method == "ping":
            write_msg({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "tools/list":
            write_msg({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            name = params.get("name", "")
            targs = params.get("arguments") or {}
            if name == "codemode_search":
                is_err, text = handle_search(targs)
            elif name == "codemode_run":
                is_err, text = handle_run(targs)
            else:
                is_err, text = True, f"unknown tool: {name}"
            write_msg({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": text}], "isError": is_err},
            })
        elif req_id is not None:
            write_msg({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            })
    cleanup_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
