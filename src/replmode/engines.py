#!/usr/bin/env python3
"""replmode core engines (Python 3 stdlib only):

1. FtsEngine  : Hybrid SQLite FTS5 (Porter BM25 + Trigram RRF) inspired by `context-mode`.
2. StashStore : Cross-restart SQLite WAL KV store inspired by Prime Agent L3 memory.
3. HistoryL3  : Lossless uncompacted transcript query engine inspired by Prime Agent L3 JSONL.
4. LspManager : Lazy persistent JSON-RPC 2.0 LSP client (`rust-analyzer`, `clangd`, etc.)
                inspired by Serena v2.1 single-tool REPL mode.
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import datetime
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

# =============================================================================
# 1. Hybrid SQLite FTS5 Engine (Porter BM25 + Trigram Reciprocal Rank Fusion)
# =============================================================================

_MD_HEADING_RE = re.compile(r"^#{1,6}\s+.+$")
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")


def _chunk_text(text: str, *, max_chars: int = 900, overlap_lines: int = 2) -> list[tuple[int, int, str]]:
    """Split text into heading/block-aware chunks returning `(start_line, end_line, chunk)`."""
    lines = text.splitlines()
    if not lines:
        return []

    chunks: list[tuple[int, int, str]] = []
    cur: list[str] = []
    cur_start = 1
    cur_len = 0

    def flush(end_line: int) -> None:
        nonlocal cur, cur_len
        if cur:
            body = "\n".join(cur).strip()
            if body:
                chunks.append((cur_start, end_line, body))
            cur = []
            cur_len = 0

    for idx, line in enumerate(lines, 1):
        # Break before markdown headings when current chunk already has content
        if cur and _MD_HEADING_RE.match(line) and cur_len >= max_chars // 4:
            flush(idx - 1)
            cur_start = idx

        cur.append(line)
        cur_len += len(line) + 1

        # Prefer breaking on blank lines once past 70% of max_chars, or hard break at max_chars
        if (cur_len >= int(max_chars * 0.7) and not line.strip()) or cur_len >= max_chars:
            flush(idx)
            if overlap_lines > 0 and idx < len(lines):
                ov_start = max(1, idx - overlap_lines + 1)
                cur = lines[ov_start - 1 : idx]
                cur_start = ov_start
                cur_len = sum(len(x) + 1 for x in cur)
            else:
                cur_start = idx + 1

    flush(len(lines))
    return chunks


def _sanitize_porter_queries(query: str) -> list[tuple[str, float]]:
    """Return `(fts_query, weight)` pairs: strict AND first, then OR recall fallback."""
    tokens = _FTS_TOKEN_RE.findall(query)
    if not tokens:
        return []
    toks = tokens[:12]
    if len(toks) == 1:
        return [(f'"{toks[0]}"', 1.0)]
    and_q = " ".join(f'"{t}"' for t in toks[:6])
    or_q = " OR ".join(f'"{t}"' for t in toks)
    return [(and_q, 1.0), (or_q, 0.7)]


def _sanitize_trigram_query(query: str) -> str:
    cleaned = query.strip().replace('"', " ")
    if len(cleaned) < 3:
        return ""
    return f'"{cleaned}"'


class FtsEngine:
    """Hybrid Porter BM25 + Trigram FTS5 index with Reciprocal Rank Fusion.

    Supports both in-memory (`db_path=None`) and cross-process WAL SQLite (`db_path=Path`).
    """

    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = db_path
        self._lock = threading.RLock()
        self._con: sqlite3.Connection | None = None
        self._has_trigram = False

    def _conn(self) -> sqlite3.Connection:
        if self._con is None:
            if self._db_path is not None:
                self._db_path.parent.mkdir(parents=True, exist_ok=True)
                con = sqlite3.connect(str(self._db_path), timeout=5.0, check_same_thread=False)
                con.execute("PRAGMA journal_mode=WAL")
                con.execute("PRAGMA synchronous=NORMAL")
            else:
                con = sqlite3.connect(":memory:", check_same_thread=False)
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    start_line INTEGER NOT NULL,
                    end_line INTEGER NOT NULL,
                    content TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chunks_source ON chunks(source);
                CREATE VIRTUAL TABLE IF NOT EXISTS fts_porter USING fts5(
                    content, content='chunks', content_rowid='id',
                    tokenize='porter unicode61'
                );
                """
            )
            try:
                con.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS fts_trigram USING fts5(
                        content, content='chunks', content_rowid='id',
                        tokenize='trigram'
                    )
                    """
                )
                self._has_trigram = True
            except sqlite3.OperationalError:
                self._has_trigram = False
            con.commit()
            self._con = con
        return self._con

    def close(self) -> None:
        with self._lock:
            if self._con is not None:
                with contextlib.suppress(Exception):
                    self._con.close()
                self._con = None

    def prune_sources(self, prefix: str, *, keep: int = 40) -> int:
        """Keep at most `keep` most-recent sources starting with `prefix`."""
        with self._lock:
            con = self._conn()
            rows = con.execute(
                "SELECT source, MAX(id) AS max_id FROM chunks WHERE source LIKE ? "
                "GROUP BY source ORDER BY max_id DESC",
                (f"{prefix}%",),
            ).fetchall()
            if len(rows) <= keep:
                return 0
            dropped = 0
            for src, _ in rows[keep:]:
                dropped += self._delete_source_locked(con, src)
            con.commit()
            return dropped

    def index(self, source: str, text: str, *, replace: bool = True, max_chars: int = 900) -> dict[str, Any]:
        chunks = _chunk_text(text, max_chars=max_chars)
        with self._lock:
            con = self._conn()
            if replace:
                self._delete_source_locked(con, source)
            for sline, eline, body in chunks:
                cur = con.execute(
                    "INSERT INTO chunks(source, start_line, end_line, content) VALUES (?,?,?,?)",
                    (source, sline, eline, body),
                )
                rid = cur.lastrowid
                con.execute("INSERT INTO fts_porter(rowid, content) VALUES (?,?)", (rid, body))
                if self._has_trigram:
                    con.execute("INSERT INTO fts_trigram(rowid, content) VALUES (?,?)", (rid, body))
            con.commit()
        return {"source": source, "chunks": len(chunks), "chars": len(text)}

    def _delete_source_locked(self, con: sqlite3.Connection, source: str) -> int:
        rows = con.execute("SELECT id, content FROM chunks WHERE source = ?", (source,)).fetchall()
        for rid, body in rows:
            con.execute("INSERT INTO fts_porter(fts_porter, rowid, content) VALUES ('delete', ?, ?)", (rid, body))
            if self._has_trigram:
                con.execute("INSERT INTO fts_trigram(fts_trigram, rowid, content) VALUES ('delete', ?, ?)", (rid, body))
        con.execute("DELETE FROM chunks WHERE source = ?", (source,))
        return len(rows)

    def clear(self, source: str | None = None) -> int:
        with self._lock:
            con = self._conn()
            if source is None:
                n = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
                con.execute("DELETE FROM chunks")
                con.execute("INSERT INTO fts_porter(fts_porter) VALUES ('delete-all')")
                if self._has_trigram:
                    con.execute("INSERT INTO fts_trigram(fts_trigram) VALUES ('delete-all')")
                con.commit()
                return int(n)
            n = self._delete_source_locked(con, source)
            con.commit()
            return n

    def sources(self) -> list[dict[str, Any]]:
        with self._lock:
            con = self._conn()
            rows = con.execute(
                "SELECT source, COUNT(*) AS chunks, SUM(LENGTH(content)) AS chars "
                "FROM chunks GROUP BY source ORDER BY source"
            ).fetchall()
            return [{"source": r[0], "chunks": r[1], "chars": r[2]} for r in rows]

    def search(
        self,
        query: str,
        *,
        source: str | None = None,
        limit: int = 8,
        snippet_chars: int = 380,
    ) -> list[dict[str, Any]]:
        if not query or not query.strip():
            return []
        fetch_k = max(20, limit * 4)
        rrf_scores: dict[int, float] = {}
        meta: dict[int, tuple[str, int, int, str]] = {}
        k_rrf = 60.0

        with self._lock:
            con = self._conn()
            where_src = " AND c.source = ?" if source else ""
            src_arg: tuple[Any, ...] = (source,) if source else ()

            # 1. Porter BM25 (strict AND first, then OR recall fallback)
            for pq, weight in _sanitize_porter_queries(query):
                try:
                    rows = con.execute(
                        f"""
                        SELECT c.id, c.source, c.start_line, c.end_line, c.content
                        FROM fts_porter f
                        JOIN chunks c ON c.id = f.rowid
                        WHERE fts_porter MATCH ?{where_src}
                        ORDER BY bm25(fts_porter)
                        LIMIT ?
                        """,
                        (pq, *src_arg, fetch_k),
                    ).fetchall()
                    for rank, (rid, src, sl, el, body) in enumerate(rows, 1):
                        rrf_scores[rid] = rrf_scores.get(rid, 0.0) + weight / (k_rrf + rank)
                        meta[rid] = (src, sl, el, body)
                    if len(rows) >= limit and weight >= 1.0:
                        break
                except sqlite3.OperationalError:
                    pass

            # 2. Trigram exact/substring match (great for identifiers like `autoCompactWindow` or `E_TIMEOUT`)
            tq = _sanitize_trigram_query(query)
            if self._has_trigram and tq:
                try:
                    rows = con.execute(
                        f"""
                        SELECT c.id, c.source, c.start_line, c.end_line, c.content
                        FROM fts_trigram f
                        JOIN chunks c ON c.id = f.rowid
                        WHERE fts_trigram MATCH ?{where_src}
                        ORDER BY bm25(fts_trigram)
                        LIMIT ?
                        """,
                        (tq, *src_arg, fetch_k),
                    ).fetchall()
                    for rank, (rid, src, sl, el, body) in enumerate(rows, 1):
                        # Slight boost for exact identifier/substring hits
                        rrf_scores[rid] = rrf_scores.get(rid, 0.0) + 1.15 / (k_rrf + rank)
                        meta[rid] = (src, sl, el, body)
                except sqlite3.OperationalError:
                    pass

            # 3. Fallback substring scan if FTS tokenizers missed punctuation-heavy queries
            if not rrf_scores:
                q_low = query.strip().lower()
                rows = con.execute(
                    f"SELECT id, source, start_line, end_line, content FROM chunks c "
                    f"WHERE INSTR(LOWER(c.content), ?) > 0{where_src} LIMIT ?",
                    (q_low, *src_arg, limit),
                ).fetchall()
                for rank, (rid, src, sl, el, body) in enumerate(rows, 1):
                    rrf_scores[rid] = 1.0 / (k_rrf + rank)
                    meta[rid] = (src, sl, el, body)

        ranked = sorted(rrf_scores.items(), key=lambda kv: kv[1], reverse=True)[:limit]
        q_terms = [t.lower() for t in _FTS_TOKEN_RE.findall(query) if len(t) >= 2]
        out: list[dict[str, Any]] = []
        for rid, score in ranked:
            src, sl, el, body = meta[rid]
            snip = _extract_best_snippet(body, q_terms, snippet_chars)
            out.append({
                "source": src,
                "lines": f"{sl}-{el}",
                "score": round(score, 5),
                "snippet": snip,
            })
        return out


def _extract_best_snippet(body: str, terms: list[str], max_chars: int) -> str:
    if len(body) <= max_chars:
        return body
    low = body.lower()
    pos = -1
    for t in terms:
        idx = low.find(t)
        if idx != -1:
            pos = idx
            break
    if pos == -1:
        return body[:max_chars] + "..."
    start = max(0, pos - max_chars // 3)
    end = min(len(body), start + max_chars)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(body) else ""
    return prefix + body[start:end] + suffix


# =============================================================================
# 2. Disk-Backed Cross-Restart Stash (Prime L3 Durable KV Store)
# =============================================================================


def shared_fts_path() -> Path:
    env = os.environ.get("REPLMODE_SHARED_FTS")
    if env:
        return Path(os.path.expanduser(env))
    return Path.home() / ".cache/replmode/shared_fts.sqlite"


class StashStore:
    """WAL-mode SQLite KV store surviving /compact and MCP server restarts."""

    def __init__(self, path: Path | None = None) -> None:
        if path is not None:
            self._path = path
        else:
            env = os.environ.get("REPLMODE_STASH_DB")
            self._path = Path(os.path.expanduser(env)) if env else (Path.home() / ".cache/replmode/stash.sqlite")
        self._lock = threading.RLock()
        self._inited = False

    def _conn(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(self._path), timeout=5.0)
        if not self._inited:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS stash (
                    ns TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (ns, key)
                )
                """
            )
            con.commit()
            self._inited = True
        return con

    def set(self, key: str, value: Any, *, ns: str = "default") -> dict[str, Any]:
        payload = json.dumps(value, default=str, separators=(",", ":"))
        now = time.time()
        with self._lock:
            con = self._conn()
            try:
                con.execute(
                    "INSERT INTO stash(ns, key, value_json, updated_at) VALUES (?,?,?,?) "
                    "ON CONFLICT(ns, key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                    (ns, key, payload, now),
                )
                con.commit()
            finally:
                con.close()
        return {"ns": ns, "key": key, "bytes": len(payload)}

    def get(self, key: str, default: Any = None, *, ns: str = "default") -> Any:
        with self._lock:
            con = self._conn()
            try:
                row = con.execute(
                    "SELECT value_json FROM stash WHERE ns=? AND key=?", (ns, key)
                ).fetchone()
            finally:
                con.close()
        if row is None:
            return default
        try:
            return json.loads(row[0])
        except ValueError:
            return row[0]

    def delete(self, key: str, *, ns: str = "default") -> bool:
        with self._lock:
            con = self._conn()
            try:
                cur = con.execute("DELETE FROM stash WHERE ns=? AND key=?", (ns, key))
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()

    def list(self, *, ns: str | None = "default") -> list[dict[str, Any]]:
        with self._lock:
            con = self._conn()
            try:
                if ns is None:
                    rows = con.execute(
                        "SELECT ns, key, LENGTH(value_json), updated_at FROM stash ORDER BY updated_at DESC"
                    ).fetchall()
                else:
                    rows = con.execute(
                        "SELECT ns, key, LENGTH(value_json), updated_at FROM stash WHERE ns=? ORDER BY updated_at DESC",
                        (ns,),
                    ).fetchall()
            finally:
                con.close()
        return [
            {
                "ns": r[0],
                "key": r[1],
                "bytes": r[2],
                "updated_at": datetime.datetime.fromtimestamp(r[3], tz=datetime.timezone.utc).isoformat(timespec="seconds"),
            }
            for r in rows
        ]


# =============================================================================
# 3. Prime-Style L3 Uncompacted Transcript Query Engine
# =============================================================================


def _brain_roots() -> list[Path]:
    home = Path.home()
    roots: list[Path] = []
    t3_home = Path(os.environ.get("T3CODE_HOME", str(home / ".t3-desktop")))
    ag_dir = t3_home / "userdata" / "providers" / "antigravity"
    if ag_dir.is_dir():
        roots.extend(sorted(ag_dir.glob("*/antigravity-acp/brain")))
    nat = home / ".gemini" / "antigravity" / "brain"
    if nat.is_dir():
        roots.append(nat)
    return roots


def _resolve_t3_native_conv_id(thread_id: str) -> str | None:
    t3_home = Path(os.environ.get("T3CODE_HOME", str(Path.home() / ".t3-desktop")))
    db = t3_home / "userdata" / "statev2.sqlite"
    if not db.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
        try:
            row = con.execute(
                """
                SELECT pt.payload_json
                FROM orchestration_v2_projection_threads t
                JOIN orchestration_v2_projection_provider_threads pt
                  ON pt.provider_thread_id = t.active_provider_thread_id
                WHERE t.thread_id = ?
                """,
                (thread_id,),
            ).fetchone()
            if row and row[0]:
                pj = json.loads(row[0])
                nid = (pj.get("nativeThreadRef") or {}).get("nativeId")
                if nid:
                    return str(nid)
        finally:
            con.close()
    except Exception:
        return None
    return None


def history_find(conv_id: str | None = None) -> dict[str, Any] | None:
    """Resolve active/target conversation's L3 brain & transcript paths."""
    target = conv_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    if not target and os.environ.get("T3CODE_THREAD_ID"):
        target = _resolve_t3_native_conv_id(os.environ["T3CODE_THREAD_ID"])

    roots = _brain_roots()
    if target:
        for r in roots:
            cdir = r / target
            tf = cdir / ".system_generated" / "logs" / "transcript.jsonl"
            if tf.is_file():
                full = cdir / ".system_generated" / "logs" / "transcript_full.jsonl"
                return {
                    "conv_id": target,
                    "brain_dir": str(cdir),
                    "transcript": str(tf),
                    "transcript_full": str(full) if full.is_file() else None,
                }

    # Fallback: most recently modified transcript.jsonl
    newest: tuple[float, Path] | None = None
    for r in roots:
        for tf in r.glob("*/.system_generated/logs/transcript.jsonl"):
            try:
                mt = tf.stat().st_mtime
                if newest is None or mt > newest[0]:
                    newest = (mt, tf)
            except OSError:
                continue
    if newest is None:
        return None
    tf = newest[1]
    cdir = tf.parent.parent.parent
    full = tf.with_name("transcript_full.jsonl")
    return {
        "conv_id": cdir.name,
        "brain_dir": str(cdir),
        "transcript": str(tf),
        "transcript_full": str(full) if full.is_file() else None,
    }


def history_search(
    query: str,
    *,
    conv_id: str | None = None,
    full: bool = False,
    limit: int = 10,
    step_type: str | None = None,
    regex: bool = False,
    snippet_chars: int = 300,
) -> list[dict[str, Any]]:
    """Search uncompacted L3 transcript history without loading it into L1 context."""
    info = history_find(conv_id)
    if not info:
        return []
    path_s = info["transcript_full"] if (full and info["transcript_full"]) else info["transcript"]
    p = Path(path_s)
    if not p.is_file():
        return []

    pat = re.compile(query, re.IGNORECASE) if regex else None
    q_low = query.lower()
    hits: list[dict[str, Any]] = []
    try:
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if pat is None:
                    if q_low not in line.lower():
                        continue
                elif not pat.search(line):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                t = str(obj.get("type") or "")
                if step_type and t.upper() != step_type.upper():
                    continue
                blob = json.dumps(obj.get("content", obj), ensure_ascii=False)
                low = blob.lower()
                idx = pat.search(blob).start() if (pat and pat.search(blob)) else low.find(q_low)
                if idx < 0:
                    idx = 0
                s0 = max(0, idx - snippet_chars // 3)
                s1 = min(len(blob), s0 + snippet_chars)
                hits.append({
                    "step": obj.get("step_index"),
                    "type": t,
                    "created_at": obj.get("created_at"),
                    "snippet": ("..." if s0 > 0 else "") + blob[s0:s1] + ("..." if s1 < len(blob) else ""),
                })
    except OSError:
        return []
    # Most recent matches first, capped to limit
    return hits[-limit:][::-1]


def history_step(
    step_index: int,
    *,
    conv_id: str | None = None,
    full: bool = True,
    max_chars: int = 4000,
) -> dict[str, Any]:
    """Fetch an exact uncompacted step (and any offloaded output.txt) from L3."""
    info = history_find(conv_id)
    if not info:
        return {"error": "no transcript found"}
    path_s = info["transcript_full"] if (full and info["transcript_full"]) else info["transcript"]
    p = Path(path_s)
    found: dict[str, Any] | None = None
    with contextlib.suppress(OSError):
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if f'"step_index":{step_index}' not in line and f'"step_index": {step_index}' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if obj.get("step_index") == step_index:
                    found = obj
                    break
    out_file = Path(info["brain_dir"]) / ".system_generated" / "steps" / str(step_index) / "output.txt"
    offloaded = None
    if out_file.is_file():
        raw = out_file.read_text(encoding="utf-8", errors="replace")
        offloaded = raw[:max_chars] + (f"\n... [+{len(raw)-max_chars:,} chars in {out_file}]" if len(raw) > max_chars else "")
    if found is None and offloaded is None:
        return {"error": f"step {step_index} not found in {info['conv_id']}"}
    res: dict[str, Any] = {"conv_id": info["conv_id"], "step": step_index}
    if found is not None:
        res["type"] = found.get("type")
        res["created_at"] = found.get("created_at")
        res["model"] = found.get("model")
        if "input_tokens" in found:
            res["usage"] = {
                "in": found.get("input_tokens"),
                "cr": found.get("cache_read_tokens"),
                "out": found.get("output_tokens"),
            }
        content_s = json.dumps(found.get("content"), ensure_ascii=False)
        res["content"] = content_s[:max_chars] + (f"... [+{len(content_s)-max_chars:,} chars]" if len(content_s) > max_chars else "")
    if offloaded is not None:
        res["offloaded_output"] = offloaded
    return res


def history_stats(conv_id: str | None = None) -> dict[str, Any]:
    """Summarize L3 transcript steps, context size, and cache hit rate."""
    info = history_find(conv_id)
    if not info:
        return {"error": "no transcript found"}
    p = Path(info["transcript"])
    steps = 0
    calls = 0
    tot_in = 0
    tot_cr = 0
    tot_out = 0
    last_ctx = 0
    last_model = ""
    with contextlib.suppress(OSError):
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                steps += 1
                if '"PLANNER_RESPONSE"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if obj.get("type") != "PLANNER_RESPONSE":
                    continue
                inp = int(obj.get("input_tokens") or 0)
                cr = int(obj.get("cache_read_tokens") or 0)
                outp = int(obj.get("output_tokens") or 0)
                calls += 1
                tot_in += inp
                tot_cr += cr
                tot_out += outp
                last_ctx = inp + cr
                last_model = str(obj.get("model") or last_model)
    hit_pct = round(tot_cr / (tot_in + tot_cr) * 100.0, 2) if (tot_in + tot_cr) > 0 else 0.0
    return {
        "conv_id": info["conv_id"],
        "steps": steps,
        "llm_calls": calls,
        "last_model": last_model,
        "last_ctx_tokens": last_ctx,
        "total_uncached_in": tot_in,
        "total_cache_read": tot_cr,
        "total_out": tot_out,
        "cache_hit_pct": hit_pct,
    }


# =============================================================================
# 4. Serena v2.1-Style Lazy Persistent JSON-RPC 2.0 LSP Client
# =============================================================================

_LANG_SPECS: dict[str, dict[str, Any]] = {
    "rust": {
        "exts": {".rs"},
        "bins": [["rust-analyzer"]],
        "markers": ["Cargo.toml"],
        "lang_id": "rust",
    },
    "cpp": {
        "exts": {".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx"},
        "bins": [["clangd", "--background-index=false", "--log=error"]],
        "markers": ["compile_commands.json", "CMakeLists.txt", ".git"],
        "lang_id": "cpp",
    },
    "python": {
        "exts": {".py", ".pyi"},
        "bins": [["basedpyright-langserver", "--stdio"], ["pyright-langserver", "--stdio"], ["pylsp"]],
        "markers": ["pyproject.toml", "setup.py", ".git"],
        "lang_id": "python",
    },
    "typescript": {
        "exts": {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"},
        "bins": [["typescript-language-server", "--stdio"]],
        "markers": ["tsconfig.json", "package.json", ".git"],
        "lang_id": "typescript",
    },
    "go": {
        "exts": {".go"},
        "bins": [["gopls"]],
        "markers": ["go.mod", ".git"],
        "lang_id": "go",
    },
}

_SYMBOL_KIND = {
    1: "File", 2: "Module", 3: "Namespace", 4: "Package", 5: "Class", 6: "Method",
    7: "Property", 8: "Field", 9: "Constructor", 10: "Enum", 11: "Interface",
    12: "Function", 13: "Variable", 14: "Constant", 15: "String", 16: "Number",
    17: "Boolean", 18: "Array", 19: "Object", 20: "Key", 21: "Null", 22: "EnumMember",
    23: "Struct", 24: "Event", 25: "Operator", 26: "TypeParam",
}

_DIAG_SEV = {1: "error", 2: "warning", 3: "info", 4: "hint"}


def _path_to_uri(p: Path) -> str:
    return p.resolve().as_uri()


def _uri_to_path(uri: str) -> str:
    if uri.startswith("file://"):
        return urllib.parse.unquote(urllib.parse.urlparse(uri).path)
    return uri


def _detect_lang(path: Path) -> str | None:
    ext = path.suffix.lower()
    for lang, spec in _LANG_SPECS.items():
        if ext in spec["exts"]:
            return lang
    return None


def _detect_root(path: Path, lang: str) -> Path:
    cur = path.resolve()
    if cur.is_file():
        cur = cur.parent
    markers = _LANG_SPECS[lang]["markers"]
    # For Rust workspaces, prefer highest ancestor Cargo.toml containing [workspace]
    best: Path | None = None
    for parent in [cur, *cur.parents]:
        for m in markers:
            cand = parent / m
            if cand.exists():
                if best is None:
                    best = parent
                if lang == "rust" and m == "Cargo.toml":
                    with contextlib.suppress(OSError):
                        if "[workspace]" in cand.read_text(encoding="utf-8", errors="ignore"):
                            return parent
        if parent == Path.home() or parent == Path("/"):
            break
    return best or cur


def _find_lsp_cmd(lang: str) -> list[str] | None:
    for cmd in _LANG_SPECS[lang]["bins"]:
        resolved = shutil.which(cmd[0])
        if resolved:
            return [resolved, *cmd[1:]]
    return None


class LspClient:
    """Persistent Content-Length framed JSON-RPC 2.0 client for a single language server."""

    def __init__(self, lang: str, root: Path, cmd: list[str]) -> None:
        self.lang = lang
        self.root = root.resolve()
        self.cmd = cmd
        self._proc: subprocess.Popen[bytes] | None = None
        self._lock = threading.RLock()          # lifecycle + opened-file state (never held in _reader_loop)
        self._state_lock = threading.Lock()     # tiny lock for _pending & _diagnostics only (never held across waits)
        self._write_lock = threading.Lock()     # stdin write framing
        self._next_id = 1
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._opened: dict[str, tuple[int, float]] = {}  # uri -> (version, mtime)
        self._diagnostics: dict[str, list[dict[str, Any]]] = {}
        self._diag_events: dict[str, threading.Event] = {}
        self._ready = False
        self._last_used = time.monotonic()
        self._reader_thread: threading.Thread | None = None
        self._stderr_tail: list[str] = []

    def ensure_started(self, timeout: float = 25.0) -> None:
        with self._lock:
            self._last_used = time.monotonic()
            if self._proc is not None and self._proc.poll() is None and self._ready:
                return
            self.close()
            self._proc = subprocess.Popen(
                self.cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(self.root),
                start_new_session=True,
            )
            self._reader_thread = threading.Thread(
                target=self._reader_loop, name=f"lsp-{self.lang}", daemon=True
            )
            self._reader_thread.start()
            threading.Thread(
                target=self._stderr_drain, args=(self._proc,), name=f"lsp-{self.lang}-err", daemon=True
            ).start()
            root_uri = _path_to_uri(self.root)
            self._request(
                "initialize",
                {
                    "processId": os.getpid(),
                    "rootPath": str(self.root),
                    "rootUri": root_uri,
                    "workspaceFolders": [{"uri": root_uri, "name": self.root.name}],
                    "capabilities": {
                        "textDocument": {
                            "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                            "hover": {"contentFormat": ["markdown", "plaintext"]},
                            "definition": {"linkSupport": True},
                            "references": {},
                            "publishDiagnostics": {"relatedInformation": False},
                        },
                        "workspace": {"symbol": {}, "workspaceFolders": True},
                    },
                },
                timeout=timeout,
            )
            self._notify("initialized", {})
            self._ready = True

    def _send(self, obj: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise RuntimeError(f"LSP {self.lang} process not running")
        body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        with self._write_lock:
            self._proc.stdin.write(header + body)
            self._proc.stdin.flush()

    def _notify(self, method: str, params: Any) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method: str, params: Any, *, timeout: float = 20.0) -> Any:
        with self._state_lock:
            req_id = self._next_id
            self._next_id += 1
            ev = threading.Event()
            box: dict[str, Any] = {}
            self._pending[req_id] = (ev, box)
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        if not ev.wait(timeout):
            with self._state_lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f"LSP {self.lang} {method} timed out after {timeout}s")
        if "error" in box:
            raise RuntimeError(f"LSP {self.lang} {method} error: {box['error']}")
        return box.get("result")

    def _stderr_drain(self, proc: subprocess.Popen[bytes]) -> None:
        if proc.stderr is None:
            return
        try:
            for raw in proc.stderr:
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    self._stderr_tail.append(line)
                    if len(self._stderr_tail) > 8:
                        del self._stderr_tail[:-8]
        except Exception:
            return

    def _reader_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        stream = proc.stdout
        try:
            while True:
                content_len = 0
                while True:
                    line = stream.readline()
                    if not line:
                        return
                    if line in (b"\r\n", b"\n"):
                        break
                    if line.lower().startswith(b"content-length:"):
                        content_len = int(line.split(b":", 1)[1].strip())
                if content_len <= 0:
                    continue
                raw = stream.read(content_len)
                if not raw:
                    return
                try:
                    msg = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                self._handle_incoming(msg)
        except Exception:
            return
        finally:
            err_tail = " | ".join(self._stderr_tail[-4:])
            msg_err = f"LSP server exited: {err_tail}" if err_tail else "LSP server exited"
            # Wake all pending waiters on server EOF
            with self._state_lock:
                for ev, box in self._pending.values():
                    box.setdefault("error", msg_err)
                    ev.set()
                self._pending.clear()
            self._ready = False

    def _handle_incoming(self, msg: dict[str, Any]) -> None:
        # Response to our request
        if "id" in msg and "method" not in msg:
            rid = msg["id"]
            with self._state_lock:
                entry = self._pending.pop(rid, None)
            if entry is not None:
                ev, box = entry
                if "error" in msg:
                    box["error"] = msg["error"]
                else:
                    box["result"] = msg.get("result")
                ev.set()
            return

        method = msg.get("method", "")
        # Server-to-client request -> must reply so server doesn't stall!
        if "id" in msg and method:
            rid = msg["id"]
            result: Any = None
            if method == "workspace/configuration":
                items = (msg.get("params") or {}).get("items") or []
                result = [{} for _ in items]
            with contextlib.suppress(Exception):
                self._send({"jsonrpc": "2.0", "id": rid, "result": result})
            return

        # Notification
        if method == "textDocument/publishDiagnostics":
            params = msg.get("params") or {}
            uri = str(params.get("uri") or "")
            diags = params.get("diagnostics") or []
            if uri:
                with self._state_lock:
                    self._diagnostics[uri] = diags
                    ev = self._diag_events.get(uri)
                    if ev is not None:
                        ev.set()

    def sync_file(self, path: Path) -> str:
        p = path.resolve()
        uri = _path_to_uri(p)
        mtime = p.stat().st_mtime
        text = p.read_text(encoding="utf-8", errors="replace")
        with self._lock:
            prev = self._opened.get(uri)
            if prev is None:
                self._opened[uri] = (1, mtime)
                with self._state_lock:
                    self._diag_events.setdefault(uri, threading.Event()).clear()
                self._notify(
                    "textDocument/didOpen",
                    {
                        "textDocument": {
                            "uri": uri,
                            "languageId": _LANG_SPECS[self.lang]["lang_id"],
                            "version": 1,
                            "text": text,
                        }
                    },
                )
            elif abs(prev[1] - mtime) > 1e-6:
                ver = prev[0] + 1
                self._opened[uri] = (ver, mtime)
                with self._state_lock:
                    self._diag_events.setdefault(uri, threading.Event()).clear()
                self._notify(
                    "textDocument/didChange",
                    {
                        "textDocument": {"uri": uri, "version": ver},
                        "contentChanges": [{"text": text}],
                    },
                )
        return uri

    def document_symbols(self, path: Path, *, timeout: float = 20.0) -> list[dict[str, Any]]:
        self.ensure_started()
        uri = self.sync_file(path)
        res = self._request("textDocument/documentSymbol", {"textDocument": {"uri": uri}}, timeout=timeout) or []
        flat: list[dict[str, Any]] = []

        def walk(items: list[dict[str, Any]], parent: str = "") -> None:
            for it in items:
                name = str(it.get("name") or "")
                kind = _SYMBOL_KIND.get(int(it.get("kind") or 0), "Symbol")
                rng = it.get("range") or (it.get("location") or {}).get("range") or {}
                sline = int((rng.get("start") or {}).get("line", 0)) + 1
                eline = int((rng.get("end") or {}).get("line", 0)) + 1
                full = f"{parent}::{name}" if parent else name
                flat.append({"kind": kind, "name": full, "lines": f"{sline}-{eline}"})
                kids = it.get("children")
                if isinstance(kids, list) and kids:
                    walk(kids, full)

        walk(res)
        return flat

    def workspace_symbols(self, query: str, *, limit: int = 40, timeout: float = 20.0) -> list[dict[str, Any]]:
        self.ensure_started()
        res = self._request("workspace/symbol", {"query": query}, timeout=timeout) or []
        out: list[dict[str, Any]] = []
        for it in res[:limit]:
            loc = it.get("location") or {}
            rng = loc.get("range") or {}
            out.append({
                "kind": _SYMBOL_KIND.get(int(it.get("kind") or 0), "Symbol"),
                "name": it.get("name"),
                "container": it.get("containerName") or "",
                "file": _uri_to_path(str(loc.get("uri") or "")),
                "line": int((rng.get("start") or {}).get("line", 0)) + 1,
            })
        return out

    def definition(self, path: Path, line: int, col: int = 1, *, timeout: float = 20.0) -> list[dict[str, Any]]:
        self.ensure_started()
        uri = self.sync_file(path)
        res = self._request(
            "textDocument/definition",
            {"textDocument": {"uri": uri}, "position": {"line": max(0, line - 1), "character": max(0, col - 1)}},
            timeout=timeout,
        )
        return _format_locations(res)

    def references(
        self, path: Path, line: int, col: int = 1, *, max_refs: int = 50, timeout: float = 25.0
    ) -> list[dict[str, Any]]:
        self.ensure_started()
        uri = self.sync_file(path)
        res = self._request(
            "textDocument/references",
            {
                "textDocument": {"uri": uri},
                "position": {"line": max(0, line - 1), "character": max(0, col - 1)},
                "context": {"includeDeclaration": True},
            },
            timeout=timeout,
        )
        return _format_locations(res, limit=max_refs)

    def hover(self, path: Path, line: int, col: int = 1, *, timeout: float = 20.0) -> str:
        self.ensure_started()
        uri = self.sync_file(path)
        res = self._request(
            "textDocument/hover",
            {"textDocument": {"uri": uri}, "position": {"line": max(0, line - 1), "character": max(0, col - 1)}},
            timeout=timeout,
        )
        if not res:
            return ""
        contents = res.get("contents")
        if isinstance(contents, str):
            return contents
        if isinstance(contents, dict):
            return str(contents.get("value") or "")
        if isinstance(contents, list):
            parts = [c.get("value", "") if isinstance(c, dict) else str(c) for c in contents]
            return "\n".join(p for p in parts if p)
        return str(contents)

    def diagnostics(self, path: Path, *, wait_secs: float = 3.0) -> list[dict[str, Any]]:
        self.ensure_started()
        uri = self.sync_file(path)
        with self._state_lock:
            ev = self._diag_events.get(uri)
        if ev is not None and not ev.is_set():
            ev.wait(wait_secs)
        with self._state_lock:
            raw = list(self._diagnostics.get(uri) or [])
        out: list[dict[str, Any]] = []
        for d in raw:
            rng = d.get("range") or {}
            st = rng.get("start") or {}
            out.append({
                "severity": _DIAG_SEV.get(int(d.get("severity") or 1), "info"),
                "line": int(st.get("line", 0)) + 1,
                "col": int(st.get("character", 0)) + 1,
                "code": d.get("code"),
                "message": str(d.get("message") or "").strip(),
            })
        return out

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        self._ready = False
        self._opened.clear()
        if proc is None:
            return
        with contextlib.suppress(Exception):
            if proc.poll() is None and proc.stdin is not None:
                self._send({"jsonrpc": "2.0", "id": 999999, "method": "shutdown", "params": None})
                self._send({"jsonrpc": "2.0", "method": "exit", "params": None})
                proc.wait(timeout=1.5)
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(os.getpgid(proc.pid), 15)
            with contextlib.suppress(Exception):
                proc.wait(timeout=1.5)
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(os.getpgid(proc.pid), 9)
        for s in (proc.stdin, proc.stdout, proc.stderr):
            if s is not None:
                with contextlib.suppress(OSError):
                    s.close()


def _format_locations(res: Any, *, limit: int = 50) -> list[dict[str, Any]]:
    if not res:
        return []
    items = res if isinstance(res, list) else [res]
    out: list[dict[str, Any]] = []
    for it in items[:limit]:
        if not isinstance(it, dict):
            continue
        uri = it.get("uri") or it.get("targetUri") or ""
        rng = it.get("range") or it.get("targetSelectionRange") or it.get("targetRange") or {}
        st = rng.get("start") or {}
        fpath = _uri_to_path(str(uri))
        line = int(st.get("line", 0)) + 1
        col = int(st.get("character", 0)) + 1
        preview = ""
        with contextlib.suppress(OSError):
            flines = Path(fpath).read_text(encoding="utf-8", errors="replace").splitlines()
            if 1 <= line <= len(flines):
                preview = flines[line - 1].strip()[:140]
        out.append({"file": fpath, "line": line, "col": col, "preview": preview})
    return out


class LspManager:
    """Lazy multi-workspace LSP pool with idle auto-reaper."""

    IDLE_REAP_SECS = 900.0  # 15 min idle auto-shutdown

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._clients: dict[tuple[str, Path], LspClient] = {}

    def _reap_idle_locked(self) -> None:
        now = time.monotonic()
        stale = [k for k, c in self._clients.items() if (now - c._last_used) > self.IDLE_REAP_SECS]
        for k in stale:
            c = self._clients.pop(k)
            c.close()

    def get(self, path: Path, *, lang: str | None = None, root: Path | None = None) -> LspClient:
        resolved_lang = lang or _detect_lang(path)
        if not resolved_lang:
            raise ValueError(f"Unsupported LSP language for {path}")
        cmd = _find_lsp_cmd(resolved_lang)
        if not cmd:
            raise RuntimeError(f"No LSP binary found in PATH for '{resolved_lang}' (tried {_LANG_SPECS[resolved_lang]['bins']})")
        ws_root = (root.resolve() if root else _detect_root(path, resolved_lang))
        key = (resolved_lang, ws_root)
        with self._lock:
            self._reap_idle_locked()
            client = self._clients.get(key)
            if client is None:
                client = LspClient(resolved_lang, ws_root, cmd)
                self._clients[key] = client
            client._last_used = time.monotonic()
            return client

    def status(self) -> list[dict[str, Any]]:
        with self._lock:
            self._reap_idle_locked()
            now = time.monotonic()
            return [
                {
                    "lang": lang,
                    "root": str(root),
                    "alive": bool(c._proc is not None and c._proc.poll() is None),
                    "opened_files": len(c._opened),
                    "idle_secs": round(now - c._last_used, 1),
                }
                for (lang, root), c in self._clients.items()
            ]

    def stop(self, root: Path | None = None) -> int:
        with self._lock:
            if root is None:
                n = len(self._clients)
                for c in self._clients.values():
                    c.close()
                self._clients.clear()
                return n
            target = root.resolve()
            keys = [k for k in self._clients if k[1] == target]
            for k in keys:
                self._clients.pop(k).close()
            return len(keys)

    def stop_all(self) -> None:
        self.stop(None)


# Singleton instances shared across codemode_run calls within the MCP server process
FTS = FtsEngine()
STASH = StashStore()
LSP = LspManager()


def make_v4_helpers(
    base_cwd: Path,
    resolve_path: Callable[[str | os.PathLike[str], Path], Path],
    files_fn: Callable[..., list[str]],
    pool_fn: Callable[[], concurrent.futures.ThreadPoolExecutor],
) -> dict[str, Any]:
    """Build v4.0 Prime/RLM/FTS5/LSP helper functions bound to `base_cwd`."""

    def fts_index(source: str, text: str, *, replace: bool = True, max_chars: int = 900) -> dict[str, Any]:
        return FTS.index(source, text, replace=replace, max_chars=max_chars)

    def fts_index_files(
        paths_or_dir: str | os.PathLike[str] | list[str],
        *,
        glob_pat: str | None = None,
        max_files: int = 200,
        max_file_bytes: int = 512_000,
    ) -> dict[str, Any]:
        if isinstance(paths_or_dir, (str, os.PathLike)):
            p = resolve_path(paths_or_dir, base_cwd)
            if p.is_file():
                targets = [str(p)]
            else:
                targets = files_fn(str(p), glob=glob_pat, max_files=max_files)
        else:
            targets = [str(resolve_path(x, base_cwd)) for x in paths_or_dir[:max_files]]

        def _load(fp: str) -> tuple[str, str | None]:
            try:
                pp = Path(fp)
                if not pp.is_file() or pp.stat().st_size > max_file_bytes:
                    return fp, None
                raw = pp.read_bytes()
                if b"\x00" in raw[:4096]:
                    return fp, None
                return fp, raw.decode("utf-8", errors="replace")
            except OSError:
                return fp, None

        loaded = list(pool_fn().map(_load, targets))
        total_chunks = 0
        total_chars = 0
        indexed = 0
        for fp, txt in loaded:
            if txt is None:
                continue
            r = FTS.index(fp, txt, replace=True)
            indexed += 1
            total_chunks += r["chunks"]
            total_chars += r["chars"]
        return {"files_indexed": indexed, "chunks": total_chunks, "chars": total_chars}

    def fts_search(
        query: str, *, source: str | None = None, limit: int = 8, snippet_chars: int = 380
    ) -> list[dict[str, Any]]:
        hits = FTS.search(query, source=source, limit=limit, snippet_chars=snippet_chars)
        sf_path = shared_fts_path()
        if sf_path.is_file():
            shared = FtsEngine(db_path=sf_path)
            try:
                shits = shared.search(query, source=source, limit=limit, snippet_chars=snippet_chars)
            finally:
                shared.close()
            if shits:
                seen = {(h["source"], h["lines"]) for h in hits}
                for h in shits:
                    key = (h["source"], h["lines"])
                    if key not in seen:
                        hits.append(h)
                        seen.add(key)
                hits.sort(key=lambda h: h["score"], reverse=True)
                hits = hits[:limit]
        return hits

    def fts_sources() -> list[dict[str, Any]]:
        out = FTS.sources()
        sf_path = shared_fts_path()
        if sf_path.is_file():
            shared = FtsEngine(db_path=sf_path)
            try:
                ss = shared.sources()
            finally:
                shared.close()
            known = {s["source"] for s in out}
            for item in ss:
                if item["source"] not in known:
                    out.append(item)
        return out

    def fts_clear(source: str | None = None) -> int:
        removed = FTS.clear(source)
        sf_path = shared_fts_path()
        if sf_path.is_file() and (source is None or source.startswith("cmd:")):
            shared = FtsEngine(db_path=sf_path)
            try:
                removed += shared.clear(source)
            finally:
                shared.close()
        return removed

    def stash_set(key: str, value: Any, *, ns: str = "default") -> dict[str, Any]:
        return STASH.set(key, value, ns=ns)

    def stash_get(key: str, default: Any = None, *, ns: str = "default") -> Any:
        return STASH.get(key, default, ns=ns)

    def stash_del(key: str, *, ns: str = "default") -> bool:
        return STASH.delete(key, ns=ns)

    def stash_list(*, ns: str | None = "default") -> list[dict[str, Any]]:
        return STASH.list(ns=ns)

    def _lsp_for(path_or_dir: str | os.PathLike[str], lang: str | None = None, root: str | None = None) -> tuple[LspClient, Path]:
        p = resolve_path(path_or_dir, base_cwd)
        r = resolve_path(root, base_cwd) if root else None
        return LSP.get(p, lang=lang, root=r), p

    def lsp_symbols(
        path_or_query: str | os.PathLike[str], *, root: str | None = None, lang: str | None = None, limit: int = 60
    ) -> list[dict[str, Any]]:
        cand = resolve_path(path_or_query, base_cwd)
        if cand.is_file():
            client, p = _lsp_for(cand, lang=lang, root=root)
            return client.document_symbols(p)[:limit]
        # Workspace symbol search
        anchor = resolve_path(root, base_cwd) if root else base_cwd
        if not lang:
            if (anchor / "Cargo.toml").exists():
                lang = "rust"
            elif (anchor / "compile_commands.json").exists():
                lang = "cpp"
            else:
                lang = "rust"
        client = LSP.get(anchor, lang=lang, root=anchor)
        return client.workspace_symbols(str(path_or_query), limit=limit)

    def lsp_def(path: str | os.PathLike[str], line: int, col: int = 1, *, root: str | None = None) -> list[dict[str, Any]]:
        client, p = _lsp_for(path, root=root)
        return client.definition(p, line, col)

    def lsp_refs(
        path: str | os.PathLike[str], line: int, col: int = 1, *, max_refs: int = 50, root: str | None = None
    ) -> list[dict[str, Any]]:
        client, p = _lsp_for(path, root=root)
        return client.references(p, line, col, max_refs=max_refs)

    def lsp_hover(path: str | os.PathLike[str], line: int, col: int = 1, *, root: str | None = None) -> str:
        client, p = _lsp_for(path, root=root)
        return client.hover(p, line, col)

    def lsp_diag(path: str | os.PathLike[str], *, wait_secs: float = 3.0, root: str | None = None) -> list[dict[str, Any]]:
        client, p = _lsp_for(path, root=root)
        return client.diagnostics(p, wait_secs=wait_secs)

    def lsp_status() -> list[dict[str, Any]]:
        return LSP.status()

    def lsp_stop(root: str | None = None) -> int:
        return LSP.stop(resolve_path(root, base_cwd) if root else None)

    return {
        # context-mode FTS5 hybrid search
        "fts_index": fts_index,
        "fts_index_files": fts_index_files,
        "fts_search": fts_search,
        "fts_sources": fts_sources,
        "fts_clear": fts_clear,
        # Prime L3 durable stash
        "stash_set": stash_set,
        "stash_get": stash_get,
        "stash_del": stash_del,
        "stash_list": stash_list,
        # Prime L3 lossless uncompacted transcript query
        "history_find": history_find,
        "history_search": history_search,
        "history_step": history_step,
        "history_stats": history_stats,
        # Serena v2.1-style lazy persistent LSP
        "lsp_symbols": lsp_symbols,
        "lsp_def": lsp_def,
        "lsp_refs": lsp_refs,
        "lsp_hover": lsp_hover,
        "lsp_diag": lsp_diag,
        "lsp_status": lsp_status,
        "lsp_stop": lsp_stop,
    }
