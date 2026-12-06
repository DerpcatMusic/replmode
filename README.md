<div align="center">

# replmode

### Stop burning Google Antigravity quota.
**Cut coding-agent context bloat by 94%–99.98% in 2 MCP tools, 0 dependencies, and 1 command.**

*Built specifically for **Google Antigravity** (CLI, IDE & App) — and works out-of-the-box on **Claude Code** and **OpenAI Codex**.*

[![CI](https://github.com/DerpcatMusic/replmode/actions/workflows/ci.yml/badge.svg)](https://github.com/DerpcatMusic/replmode/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat)
![Zero Dependencies](https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-10b981?style=flat)
![2 MCP Tools](https://img.shields.io/badge/MCP%20schema-2%20tools%20%C2%B7%20764%20tok-38bdf8?style=flat)
![License: MIT](https://img.shields.io/badge/license-MIT-a78bfa?style=flat)

</div>

---

## Why I built this

I built **`replmode`** after watching **Google Antigravity** burn through quota on routine coding sessions:

- **40 sequential `read_file` & `run_command` calls** dumping 200–300 KB of raw source and logs into prompt history
- **12,600+ schema tokens burned on every single turn** from stacking separate MCP servers (REPL + FTS5 + LSP + proxies)
- **Post-`/compact` amnesia** forcing the model to re-read files and rediscover decisions it already made
- **Agents ignoring system prompts** and firing huge raw shell commands anyway

**`replmode`** replaces the entire 4-server stack with **one stdlib-only Python process** exposing **just 2 MCP tools (`codemode_search` + `codemode_run`)** — **plus universal `PreToolUse` hooks** that enforce it automatically and auto-compress rogue shell output into shared FTS5 with **zero wasted turns**.

![replmode v4.3.0 benchmark results](docs/benchmarks.svg)

---

## Install in 10 seconds

```bash
# 1. Install (Python 3.10+, zero third-party dependencies)
uv tool install git+https://github.com/DerpcatMusic/replmode.git

# 2. Wire MCP + PreToolUse/SessionStart enforcement hooks automatically
replmode install antigravity          # Google Antigravity (CLI, App, IDE + T3 Code profiles)
# Also supported:
# replmode install claude             # Claude Code (~/.claude.json + ~/.claude/settings.json)
# replmode install codex              # OpenAI Codex (~/.codex/config.toml + ~/.codex/hooks.json)
# replmode install all                # Auto-detect and wire every installed agent

# 3. Verify everything is wired
replmode doctor
```

<details>
<summary>Alternative install (<code>pip</code> / <code>pipx</code>) or clean uninstall</summary>

```bash
pipx install git+https://github.com/DerpcatMusic/replmode.git
# or: pip install git+https://github.com/DerpcatMusic/replmode.git

# Cleanly remove replmode MCP + hook entries (preserves all your other hooks/servers):
replmode uninstall all
```

</details>

---

## What you get (all in 2 MCP tools · 764 schema tokens)

| Layer | What it does | Why it saves quota |
|---|---|---|
| **L2 Persistent Python REPL** *(Prime Agent / RLM)* | Variables survive across turns (`session="default"`). Overflow stdout auto-saves to `_LAST_OUT` + FTS5. | Filter 200 files in Python and print 5 lines. Never re-run a truncated command. |
| **Hybrid SQLite FTS5** *(`context-mode`)* | Heading/block chunking + Porter BM25 fused with `trigram` exact-identifier match via RRF. | Search 300 KB of logs or docs in **0.28 ms** for **72 tokens**. |
| **Lazy Persistent LSP** *(Serena v2.1)* | `rust-analyzer`, `clangd`, `pyright`, `tsserver`, `gopls`. 0 RAM until called; auto-reaps after 15 min. | Real AST definitions & references (**122 false grep hits → 2 true**) in **9 ms**. |
| **Lossless L3 History & Stash** *(Survives `/compact`)* | Search raw uncompacted `transcript.jsonl` (`history_search`/`step`) + WAL SQLite `stash_set`/`get`. | Recover exact pre-compaction decisions in **0.7 ms** without reloading context. |
| **Batch Refactor & Mechanical Codegen** *(`replace_all`, `write_many`, `patch_many`)* | Whole-word/regex repo-wide renames, Python-generated batch functions, atomic multi-file patches, line edits. | 50-file rename + 50 generated functions in **1 turn / 150 tok / 9.5 ms** (**−97.4%** vs 60 calls). |
| **Universal `PreToolUse` Hooks** *(`replmode-guard` + `replmode-exec`)* | Enforces Code Mode on 95% of shell calls, bulk overwrites/`MultiEdit`, `>120`-line reads & greps. | Stops context floods & multi-turn token waste automatically across Antigravity, Claude & Codex. |
| **Antigravity Cache Guard & Safe Idle Compactor** | Zero-mutation `PreInvocation` cache alarm + safe pre-expiry compaction before Gemini's 35m cliff. | Prevents silent cold-cache burns without ever interrupting working builds or subagents. |

---

## Why hooks matter: Code-Mode-First Enforcement (95% routed)

Prompting an agent *"please use Code Mode"* fails constantly in long sessions — across 880 real tool calls in 20 coding sessions, **95.0% of native shell calls didn't need a shell at all**. Only **5.0%** (builds, tests, daemons, mutating git/PRs) genuinely belonged on native `run_command`/`Bash`.

**`replmode-guard`** enforces **Code Mode First (`--mode enforce`, default)** across **Antigravity**, **Claude Code**, and **Codex**:

```text
Agent tool call (run_command / Bash / read_file / Read / Grep / Glob / WebFetch / list_dir)
   │
   ├─► 5% — Builds, tests, daemons, mutating git/gh/systemctl, media, <=120-line reads
   │         └─► ALLOW untouched (streams / backgrounds / renders natively)
   │
   └─► 95% — Everything else: git/gh/cargo read queries, journalctl, curl, jq, pipes, chains,
             >120-line reads, Grep/Glob/WebFetch/list_dir/find_by_name/view_file_outline
             ├─► enforce (default): DENY + redirect ─► agent batches in `codemode_run`
             │                      (persistent L2 REPL + FTS5 + Lazy LSP + `fetch()` + `par()`)
             └─► hybrid / auto    : transparently AUTO-CONVERT via `overwrite` / `updatedInput`
                                    ─► `replmode-exec --b64 <cmd>` ─► shared SQLite FTS5 + stash (0 extra turns)
```

Pick your enforcement strictness at install time (`--mode`):

| Mode | Unbounded `>120`-line reads, `Grep`/`Glob`/`WebFetch`, `git`/`gh` queries, pipes & chains | Standalone ad-hoc shell commands | Builds / tests / daemons / mutating git | Best for |
|---|---|---|---|---|
| **`enforce`** *(default)* | **Deny → `codemode_run`** | **Deny → `codemode_run`** | Allow native | **Maximum REPL/LSP/batching (~95% in Code Mode)** |
| **`hybrid`** | **Deny → `codemode_run`** | **Auto-convert** via `replmode-exec` (0 extra turn) | Allow native | Strict inspection + flexible ad-hoc CLIs |
| **`auto`** | Deny `>120`-line reads; auto-convert shell | **Auto-convert** via `replmode-exec` (0 extra turn) | Allow native | Zero shell denials |

```bash
replmode install antigravity                 # defaults to --mode enforce
# replmode install antigravity --mode hybrid # or --mode auto
```

---

## Measured Proof (reproduce locally)

Run `python3 bench/run_bench.py` on your own machine (`bench/results.json`):

| # | Workload | Baseline | `replmode` | Saved | Latency |
|---|---|---:|---:|---:|---:|
| **1** | **MCP Schema Tax** (2 tools vs 70-tool 4-server stack) | `12,600 tok` | **`764 tok`** | **−93.9%** | **49.2 ms** cold start |
| **2** | **200-File / 1.3 MB Repo Audit** (3/3 planted bugs, 1 call) | `287,590 tok` | **`60 tok`** | **−99.98%** | **80.4 ms** |
| **3** | **300 KB Log & Docs Flood** (Porter BM25 + Trigram RRF) | `72,598 tok` | **`72 tok`** | **−99.9%** | **11.5 ms** idx · **0.28 ms** query |
| **4** | **3-Turn Persistent L2 REPL + `_LAST_OUT`** | `119,432 tok` | **`326 tok`** | **−99.7%** | **0.5 ms** overflow · **0.4 ms** warm var |
| **5** | **Lazy Persistent LSP vs Grep** (122 false hits → 2 true) | `1,652 tok` | **`25 tok`** | **−98.5%** | **9.0 ms** `rust-analyzer` · **18.6 ms** `clangd` |
| **6** | **Post-`/compact` Lossless L3 Recall** (400 KB / 250 steps) | `99,990 tok` | **`39 tok`** | **−99.96%** | **0.7 ms** |
| **7** | **Rogue Shell Auto-Convert Hook** (180 KB stdout, 0 wasted turns) | `50,381 tok` | **`852 tok`** | **−98.3%** | **39.7 ms** hook · **1.9 ms** FTS query |
| **8** | **50-File Rename + 50-Fn Codegen** (`replace_all` + `write_many`, 1 vs 60 turns) | `5,695 tok` | **`150 tok`** | **−97.4%** | **9.5 ms** |

---

## Built for Antigravity, works everywhere

| Feature | Google Antigravity | Claude Code | OpenAI Codex |
|---|:---:|:---:|:---:|
| 1-command installer (`replmode install <target>`) | Native + IDE + T3 profiles | `~/.claude.json` + `settings.json` | `~/.codex/config.toml` + `hooks.json` |
| 2-tool MCP (`codemode_search` + `codemode_run`) | Yes | Yes | Yes |
| `PreToolUse` deny + `overwrite`/`updatedInput` auto-convert | Yes (+ Swarm-Worker `replmode run` auto-detect!) | Yes | Yes |
| `SessionStart` routing injection | Yes (`injectSteps`) | Yes (`additionalContext`) | Yes (`additionalContext`) |
| Auto-FTS5 shared bridge (`replmode-exec` → `fts_search`) | Yes | Yes | Yes |
| Lossless L3 `history_search` post-`/compact` | Yes (`transcript.jsonl`) | Stash L3 | Stash L3 |
| `PreInvocation` cache guard + real handoff compaction (`compact-agy` / `/compact` skill) | Yes (`--with-cache-guard`) | Native Claude idle compact | Native Codex compact |

---

## Quick Reference & Advanced Configuration

<details>
<summary><b>Built-in Python helpers inside <code>codemode_run</code></b></summary>

```python
# Files, Search & Web
read(path, start=1, end=None, max_chars=24000)
read_many(paths, start=1, end=None, max_chars_each=8000)
outline(path, max_items=120)
rg(pattern, path=".", glob=None, max_hits=100, ignore_case=False)
ctx(path, line, before=8, after=12)
files(path=".", glob=None, max_files=500)
fetch(url, index_as=None, max_chars=24000)   # HTML-to-text + auto-FTS5 indexing

# Atomic Edits & Shell (dual-mode ShResult: str AND `rc, out = sh(...)` + auto RTK)
edit(path, old, new, count=1)
patch_many({path: [(old, new), ...]})        # atomic validate-all-before-write
replace_all(old, new, path=".", word=True)   # atomic repo-wide literal/word/regex rename
write_many({path: content, ...})             # atomic batch scaffolding / generated modules
insert_lines(path, line, text, before=False) # zero-context line insert
delete_lines(path, start, end)               # zero-context line range delete
sh(cmd, cwd=None, timeout=None, check=False) # supports .rc, .ok, .out, or str methods
git(*args)

# Concurrency
par(fn1, fn2, ...) / par(a=fn1, b=fn2)
pmap(fn, items, max_workers=8)

# L2 Persistent REPL
whos() / drop("var1", "var2") / reset_repl()
_LAST_OUT                                    # full untruncated stdout on overflow

# Hybrid SQLite FTS5 (in-memory + shared `replmode-exec` captures)
fts_index(source, text) / fts_index_files(paths_or_dir, glob_pat=None)
fts_search(query, source=None, limit=8, snippet_chars=380)
fts_sources() / fts_clear(source=None)

# L3 Durable Stash & Lossless Transcript History (survives /compact)
stash_set(key, value, ns="default") / stash_get(key, default=None, ns="default")
stash_list(ns="default") / stash_del(key, ns="default")
history_find(conv_id=None) / history_search(query, conv_id=None, limit=8)
history_step(step_index, conv_id=None) / history_stats(conv_id=None)

# Lazy Persistent LSP (rust-analyzer, clangd, basedpyright/pyright, tsserver, gopls)
lsp_symbols(path_or_query) / lsp_def(path, line, col=1)
lsp_refs(path, line, col=1) / lsp_hover(path, line, col=1)
lsp_diag(path) / lsp_status() / lsp_stop(root=None)

# Backend MCP Proxying (0 extra tool schemas!)
mcp.<server>.<tool>(**kwargs)
```

</details>

<details>
<summary><b>Proxying extra MCP servers with zero schema bloat</b></summary>

Create `~/.config/replmode/servers.json` (see [`examples/servers.example.json`](examples/servers.example.json)):

```json
{
  "servers": {
    "github": { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"] },
    "postgres": { "command": "uvx", "args": ["mcp-server-postgres", "postgresql://..."] }
  }
}
```

Discover tools on demand with `codemode_search`, then call them in parallel inside `codemode_run` via `par(a=lambda: mcp.github.list_issues(...), b=lambda: mcp.postgres.query(...))` — still **only 2 MCP tools** in your agent's prompt!

</details>

<details>
<summary><b>Antigravity Cache Guard & Safe Pre-Expiry Idle Compactor</b></summary>

Pass `--with-cache-guard` during install to wire the zero-mutation `PreInvocation` cache alarm:

```bash
replmode install antigravity --with-cache-guard
```

- Returns `{}` on healthy turns (zero prompt-prefix mutation).
- Alerts once at `350k` / `450k` / `550k` tokens, on broken-cache streaks (`>=2` consecutive `cache_read_tokens == 0`), or `>=35m` idle resumes.
- `replmode-idle-compactor --dry-run` safely compacts idle `>=350k` threads strictly inside Gemini's `22–34 min` hot plateau (before the empirical 35m eviction cliff) while refusing to interrupt active runs, running commands, subagents, swarms, or cold threads.

</details>

<details>
<summary><b>Run tests & benchmarks locally</b></summary>

```bash
git clone https://github.com/DerpcatMusic/replmode.git
cd replmode
python3 -W error -m unittest discover -s tests -v
python3 bench/run_bench.py
```

</details>

---

## License

MIT — see [`LICENSE`](LICENSE).
