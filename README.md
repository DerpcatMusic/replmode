# replmode

**Zero-dependency 2-tool MCP server fusing Persistent Python REPL (RLM L2), Lossless L3 History & Durable Stash, Hybrid SQLite FTS5 (Porter BM25 + Trigram RRF), Lazy Persistent LSP (`rust-analyzer`, `clangd`, `pyright`, `tsserver`, `gopls`), Atomic Multi-File Patching, and Backend MCP Proxying — in ~741 schema tokens.**

Instead of bolting 4 separate MCP servers (`rlm-tools` + `context-mode` + `serena` + a Code Mode proxy = ~70 tools / ~12,600 schema tokens / 4 idle daemons) onto your coding agent, **`replmode`** fuses all four architectures into **one stdlib-only Python process** exposing **two tools** (`codemode_search` and `codemode_run`), plus optional hot-cache guard & safe idle pre-expiry compaction utilities.

![replmode benchmark results](docs/benchmarks.svg)

---

## Measured Proof (Reproducible Locally)

Run `python3 bench/run_bench.py` on your own machine to reproduce every number below (`bench/results.json`):

| # | Problem Solved | Baseline | `replmode` | Token Reduction | Measured Latency |
|---|---|---:|---:|---:|---:|
| **1** | **MCP Schema Bloat** (2 tools vs 4-server 70-tool stack) | `12,600 tok` | **`741 tok`** | **−94.1%** | **33.5 ms** cold start (median of 8) |
| **2** | **200-File / 1.3 MB Repo Audit** (all 3 planted bugs, 100% recall) | `287,590 tok` | **`60 tok`** | **−99.98%** | **77.6 ms** (1 call vs 200 reads) |
| **3** | **300 KB Log & Docs Flood** (Hybrid Porter BM25 + Trigram RRF) | `72,598 tok` | **`72 tok`** | **−99.90%** | **11.4 ms** index · **0.21 ms** query |
| **4** | **3-Turn Analysis + Truncation Loss** (Persistent L2 REPL + `_LAST_OUT`) | `119,432 tok` | **`326 tok`** | **−99.73%** | **0.5 ms** overflow recovery · **0.3 ms** warm var |
| **5** | **Semantic Refactor vs Grep Noise** (`clangd` + `rust-analyzer`, 122 false hits → 2 true) | `1,652 tok` | **`25 tok`** | **−98.50%** | **8.2 ms** `rust-analyzer` · **17.9 ms** `clangd` |
| **6** | **Post-Compaction Amnesia** (400 KB / 250-step L3 JSONL recall) | `99,990 tok` | **`39 tok`** | **−99.96%** | **0.7 ms** (0% L1 context reload) |

### Every Problem Verified by Automated Tests (`tests/test_replmode.py`)
- **Zero-dependency cold start:** Python 3.10+ stdlib only (`sqlite3` with FTS5 + `trigram`, `concurrent.futures`, `ast`, `difflib`).
- **Dual-mode `ShResult`:** Eliminates the #1 agent Code Mode footgun — `sh("cmd")` works **both** as a `str` (`sh("cmd").splitlines()`) **and** unpacks as `rc, out = sh("cmd")` (plus `.rc`, `.ok`, `.out`), with automatic LRU-cached `rtk rewrite` compression when [RTK](https://github.com/rtk-ai/rtk) is installed.
- **RLM Prompt-as-a-Variable (`_LAST_OUT` + Auto-FTS5):** When stdout exceeds `max_output_chars` (`9,000` default, staying under harness disk-offload caps), the head (70%) + tail (25%) return inline while the **complete untruncated output** is saved in `_LAST_OUT` and auto-indexed into FTS5 `source='_last_out'`. Zero re-runs, zero lost middle lines.
- **Atomic `patch_many` rollback:** All targets across all files are validated before writing a single byte; a bad target on file #2 leaves file #1 100% untouched.
- **Zero leaked LSP processes:** Language servers spawn lazily on first `lsp_*` call (0 RAM/CPU otherwise), handle server-to-client `workspace/configuration` requests without deadlocking, drain stderr on a bounded ring buffer, auto-reap after 15 min idle, and tear down process groups cleanly on `atexit`/`SIGTERM`.
- **Cache-safe `PreInvocation` hook & working-program-safe idle compactor:**
  - `replmode-cache-guard` returns `{}` (zero prefix mutation) on normal turns, alerting only once at `350k`/`450k`/`550k`, on broken-cache streaks (`≥2` consecutive `cache_read_tokens == 0` or rolling 8-call hit `<75%`), or `≥35m` idle resumes.
  - `replmode-idle-compactor` compacts idle `≥350k` threads strictly inside the `22–34 min` hot plateau before Gemini's empirical 35-minute cache eviction cliff, refusing to touch active runs, running commands/tools, active subagents, pending merges, active swarms, mid-turn transcripts, broken caches, or cold threads past 34 min.

---

## Architecture: 5 Layers in 2 Tools

```text
┌─────────────────────────────────────────────────────────────────────────┐
│  Agent (Antigravity / Claude Code / Codex / OpenCode)                   │
│  MCP Schema Surface: ONLY 2 tools (codemode_search + codemode_run)      │
└───────────────────────────────┬─────────────────────────────────────────┘
                                │ JSON-RPC 2.0 (stdio, ~33 ms cold start)
┌───────────────────────────────▼─────────────────────────────────────────┐
│  replmode-mcp (single Python 3 stdlib process)                          │
│                                                                         │
│  [L2] Persistent Python REPL  ── named sessions, whos(), drop(),        │
│       (Prime Agent / RLM)        _LAST_OUT auto-overflow + FTS5 index   │
│                                                                         │
│  [L3] Lossless History & Stash ── history_search/step/stats (JSONL),    │
│       (Survives /compact)        WAL SQLite stash_set/get/list          │
│                                                                         │
│  [FTS] Hybrid SQLite FTS5     ── Porter BM25 (AND+OR) + Trigram RRF     │
│        (context-mode)            heading/block chunker, 0.21 ms query   │
│                                                                         │
│  [LSP] Lazy Persistent LSP    ── rust-analyzer, clangd, pyright,        │
│        (Serena v2.1 style)       tsserver, gopls (0 RAM until called)   │
│                                                                         │
│  [I/O] Parallel Local + MCP   ── read_many, outline, rg, ctx, sh(+RTK), │
│        (Code Mode Proxy)         patch_many (atomic), par/pmap, mcp.*   │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## Quick Start

### Install (zero dependencies)

```bash
# With uv (recommended)
uv tool install git+https://github.com/DerpcatMusic/replmode.git

# Or pip / pipx
pip install git+https://github.com/DerpcatMusic/replmode.git
```

### Register in your agent's MCP config

Works in **Google Antigravity**, **Claude Code**, **OpenAI Codex**, **T3 Code**, and **OpenCode**:

```json
{
  "mcpServers": {
    "replmode": {
      "command": "replmode-mcp",
      "args": []
    }
  }
}
```

*(Optional)* Proxy heavy external MCP servers (GitHub, Linear, Postgres, etc.) behind `replmode` so their schemas never bloat your prompt — copy [`examples/servers.example.json`](examples/servers.example.json) to `~/.config/replmode/servers.json` and call them via `mcp.github.<tool>(...)` or discover schemas with `codemode_search`.

---

## Built-in Helpers Inside `codemode_run`

| Category | Helpers |
|---|---|
| **Persistent REPL (L2)** | Variables & functions persist across calls (`session="default"`, `reset=False`); `whos()`, `drop(*names)`, `reset_repl()`, `_LAST_OUT` |
| **Hybrid FTS5 Search** | `fts_index(src, text)`, `fts_index_files(dir_or_paths, glob_pat=None)`, `fts_search(q, source=None, limit=8)`, `fts_sources()`, `fts_clear(src=None)` |
| **Lossless L3 History** | `history_find(conv_id=None)`, `history_stats()`, `history_search(q, full=False, limit=10)`, `history_step(n, full=True)` |
| **Durable L3 Stash** | `stash_set(key, val, ns="default")`, `stash_get(key, default=None)`, `stash_list()`, `stash_del(key)` |
| **Lazy Persistent LSP** | `lsp_symbols(path_or_query)`, `lsp_def(path, line, col)`, `lsp_refs(path, line, col)`, `lsp_hover(path, line, col)`, `lsp_diag(path)`, `lsp_status()`, `lsp_stop()` |
| **Fast Local I/O & Edits** | `read`, `read_many`, `head`, `tail`, `outline` (AST/regex `.rs/.py/.ts/.go/.c/.md`), `rg`, `ctx`, `files`, `edit`, `write`, `patch`, `patch_many` (atomic rollback), `diff`, `table`, `stat_cache` |
| **Shell, Git & Concurrency** | `sh` (`ShResult` + optional RTK rewrite), `sh_ok`, `sh_par`, `git`, `par(*fns, **named)`, `pmap(fn, items)`, `MEM` |
| **Backend MCP Proxy** | `mcp.<server>.<tool>(**kwargs)`, `call(server, tool, **kwargs)`, `tools(server, query="")`, `servers` |

Pre-imported in every session: `os`, `re`, `glob`, `json`, `sqlite3`, `datetime`, `time`, `math`, `statistics`, `difflib`, `subprocess`, `itertools`, `collections`, `Counter`, `defaultdict`, `Path`, `CWD`.

---

## When NOT to Use Code Mode
Empirical studies show **~71% of single-step local edits** wrap just one tool call when Code Mode is forced unconditionally. Best practice:
- Use native `read_file` / `edit_file` for **1–2 small files (`≤250` lines)**.
- Route **multi-file audits, fan-out loops, large log/doc dumps, cross-file atomic refactors, LSP symbol navigation, and multi-MCP pipelines** into `replmode`.

---

## Running Tests & Benchmarks

```bash
python3 -m unittest discover -s tests -v
python3 bench/run_bench.py
```

## License

MIT — see [LICENSE](LICENSE).
