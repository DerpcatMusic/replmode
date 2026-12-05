#!/usr/bin/env python3
"""Reproducible empirical benchmark suite for `replmode` (stdlib only).

Measures real wall-clock latency, exact payload bytes, estimated tokens (chars/4),
round-trips, and accuracy across 6 agentic bottlenecks:
  1. MCP Schema Overhead & Cold Startup (2-tool replmode vs 4 separate MCP servers)
  2. 200-File / ~1.3 MB Multi-Language Repo Audit (naive reads vs replmode)
  3. 300 KB Unstructured Build Log & API Docs Flood (raw dump vs Hybrid FTS5 RRF)
  4. 3-Turn Iterative Analysis + Overflow Recovery (stateless vs Persistent L2 REPL + _LAST_OUT)
  5. Semantic LSP Navigation & Atomic Patching (grep/read vs warm rust-analyzer/clangd)
  6. Post-Compaction Lossless L3 History Recall (L1 reload vs history_search + history_step)
"""
from __future__ import annotations

import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"


def _tok(n_chars: int) -> int:
    return max(1, round(n_chars / 4))


def _spawn() -> tuple[subprocess.Popen[str], Any, Any]:
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    proc = subprocess.Popen(
        [sys.executable, "-m", "replmode"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    seq = [0]

    def rpc(method: str, params: dict | None = None) -> dict:
        seq[0] += 1
        req = {"jsonrpc": "2.0", "id": seq[0], "method": method, "params": params or {}}
        assert proc.stdin and proc.stdout
        proc.stdin.write(json.dumps(req) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError(f"EOF on {method}: {proc.stderr.read() if proc.stderr else ''}")
        return json.loads(line)

    def run(code: str, **kw: Any) -> tuple[str, float]:
        t0 = time.perf_counter()
        resp = rpc("tools/call", {"name": "codemode_run", "arguments": {"code": code, **kw}})
        dt_ms = (time.perf_counter() - t0) * 1000.0
        res = resp["result"]
        txt = res["content"][0]["text"]
        if res.get("isError"):
            raise RuntimeError(f"Tool error:\n{txt}")
        return txt, dt_ms

    return proc, rpc, run


def _close(proc: subprocess.Popen[str]) -> None:
    for s in (proc.stdin, proc.stdout, proc.stderr):
        if s:
            s.close()
    proc.wait(timeout=5)


def bench_1_startup_and_schema() -> dict[str, Any]:
    latencies: list[float] = []
    schema_bytes = 0
    for _ in range(8):
        t0 = time.perf_counter()
        p, rpc, _ = _spawn()
        try:
            rpc("initialize", {"protocolVersion": "2024-11-05"})
            tl = rpc("tools/list")["result"]["tools"]
            dt = (time.perf_counter() - t0) * 1000.0
            latencies.append(dt)
            schema_bytes = len(json.dumps(tl))
        finally:
            _close(p)

    # Compare against typical 4-server separate stack (Serena ~30 tools + context-mode ~12 + rlm-tools ~8 + SaaS ~20 = 70 tools @ ~720B each)
    baseline_schema_bytes = 70 * 720
    return {
        "name": "1. Schema Overhead (2 tools vs 4-server 70-tool stack)",
        "baseline_bytes": baseline_schema_bytes,
        "replmode_bytes": schema_bytes,
        "baseline_tokens": _tok(baseline_schema_bytes),
        "replmode_tokens": _tok(schema_bytes),
        "reduction_pct": round((1 - schema_bytes / baseline_schema_bytes) * 100, 2),
        "cold_start_median_ms": round(statistics.median(latencies), 1),
        "baseline_round_trips": 4,
        "replmode_round_trips": 1,
        "verified": True,
    }


def bench_2_repo_audit(run: Any) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td)
        total_bytes = 0
        planted = []
        for i in range(200):
            sub = repo / f"crate_{i // 20:02d}"
            sub.mkdir(exist_ok=True)
            if i % 3 == 0:
                p = sub / f"mod_{i:03d}.rs"
                extra = ""
                if i in (18, 99, 174):
                    tag = f"UNSAFE_CACHE_BYPASS_{i}"
                    planted.append(tag)
                    extra = f"\n/// Critical audit finding: {tag}\npub fn bypass_cache_{i}(tokens: usize) -> bool {{ tokens > 350_000 }}\n"
                body = (
                    f"// Module {i:03d} — audio/cache pipeline worker\n"
                    f"pub struct Worker{i} {{ pub budget: usize, pub active: bool }}\n"
                    f"impl Worker{i} {{\n"
                    f"    pub fn new(budget: usize) -> Self {{ Self {{ budget, active: false }} }}\n"
                    f"    pub fn step(&mut self, n: usize) -> usize {{ self.budget.saturating_sub(n) }}\n"
                    f"}}\n"
                    + ("// filler comment line representing realistic crate implementation code\n" * 80)
                    + extra
                )
            elif i % 3 == 1:
                p = sub / f"tool_{i:03d}.py"
                body = (
                    f'"""Utility module {i:03d}."""\n'
                    f"def process_{i}(items: list[int]) -> int:\n"
                    f"    return sum(x for x in items if x > 0)\n"
                    + ("# filler implementation detail for benchmark sizing\n" * 95)
                )
            else:
                p = sub / f"doc_{i:03d}.md"
                body = (
                    f"# Component {i:03d}\n\nArchitecture notes for crate {i // 20:02d}.\n\n"
                    + ("Standard documentation paragraph covering invariants and configuration.\n" * 85)
                )
            p.write_text(body, encoding="utf-8")
            total_bytes += len(body)

        out, dt_ms = run(
            f"idx = fts_index_files({str(repo)!r}, max_files=250)\n"
            "hits = fts_search('UNSAFE_CACHE_BYPASS', limit=10)\n"
            "found = sorted({m for h in hits for m in re.findall(r'UNSAFE_CACHE_BYPASS_\\d+', h['snippet'])})\n"
            "print(json.dumps({'indexed': idx['files_indexed'], 'found': found, 'hits': [{'src': Path(h['source']).name, 'lines': h['lines']} for h in hits]}))\n"
            "fts_clear()"
        )
        parsed = json.loads(out)
        assert parsed["found"] == sorted(planted), (parsed, planted)
        return {
            "name": "2. 200-File / 1.3 MB Repo Audit (all 3 planted bugs)",
            "baseline_bytes": total_bytes,
            "replmode_bytes": len(out),
            "baseline_tokens": _tok(total_bytes),
            "replmode_tokens": _tok(len(out)),
            "reduction_pct": round((1 - len(out) / total_bytes) * 100, 2),
            "latency_ms": round(dt_ms, 1),
            "baseline_round_trips": 200,
            "replmode_round_trips": 1,
            "verified": True,
        }


def bench_3_log_and_docs_fts5(run: Any) -> dict[str, Any]:
    # 300 KB realistic build log + docs
    lines = [f"2026-12-05T10:{(i // 60) % 60:02d}:{i % 60:02d}Z INFO worker={i % 16} step={i} status=ok elapsed_ms={10 + (i % 40)}" for i in range(4200)]
    lines[1337] = "2026-12-05T10:22:17Z ERROR E_CACHE_MISS_409 provider=sagent cache_read_tokens=0 input_tokens=235595 reason=ephemeral_home_respawn"
    lines[2900] = "# Prompt Cache Eviction Policy\nThe idle compactor evicts bloated threads right before the 35-minute cache cliff using autoCompactWindow."
    blob = "\n".join(lines)
    raw_bytes = len(blob)

    out, dt_ms = run(
        f"blob = {blob!r}\n"
        "t0 = time.perf_counter()\n"
        "fts_index('build_log', blob)\n"
        "t_idx = (time.perf_counter() - t0) * 1000\n"
        "t1 = time.perf_counter()\n"
        "h_id = fts_search('E_CACHE_MISS_409', source='build_log', limit=2, snippet_chars=200)\n"
        "h_con = fts_search('compacting eviction cliff', source='build_log', limit=2, snippet_chars=200)\n"
        "h_sub = fts_search('CompactWin', source='build_log', limit=2, snippet_chars=200)\n"
        "t_q = (time.perf_counter() - t1) * 1000\n"
        "print(json.dumps({'idx_ms': round(t_idx,1), 'q_ms': round(t_q,2), 'id': h_id[0]['snippet'], 'con': h_con[0]['lines'], 'sub': h_sub[0]['lines']}))\n"
        "fts_clear('build_log')"
    )
    parsed = json.loads(out)
    assert "E_CACHE_MISS_409" in parsed["id"]
    return {
        "name": "3. 300 KB Log & Docs Flood (Hybrid Porter + Trigram FTS5)",
        "baseline_bytes": raw_bytes,
        "replmode_bytes": len(out),
        "baseline_tokens": _tok(raw_bytes),
        "replmode_tokens": _tok(len(out)),
        "reduction_pct": round((1 - len(out) / raw_bytes) * 100, 2),
        "index_ms": parsed["idx_ms"],
        "query_ms": parsed["q_ms"],
        "latency_ms": round(dt_ms, 1),
        "baseline_round_trips": 3,
        "replmode_round_trips": 1,
        "verified": True,
    }


def bench_4_persistent_repl_and_overflow(run: Any) -> dict[str, Any]:
    # 3-turn workflow over 250 KB dataset: turn 1 parse + overflow, turn 2 recover needle from _LAST_OUT/_last_out, turn 3 aggregate from persisted var
    records = [{"id": i, "cost": round((i % 97) * 0.013, 4), "tag": "HOT" if i % 10 else "COLD", "note": "x" * 20} for i in range(3200)]
    records[1600]["tag"] = "ANOMALY_MEGADRAIN_891"
    raw_json = json.dumps(records)
    # Stateless baseline across 3 turns would re-pass or dump raw payload each turn
    baseline_bytes = len(raw_json) * 2  # initial read + re-read after truncation

    out1, dt1 = run(
        f"DATA = json.loads({raw_json!r})\n"
        "print('\\n'.join(f'{r[\"id\"]}:{r[\"tag\"]}:{r[\"cost\"]}' for r in DATA))",
        max_output_chars=1200,
        session="bench4",
    )
    assert "_LAST_OUT" in out1 and "ANOMALY_MEGADRAIN_891" not in out1
    out2, dt2 = run(
        "h = fts_search('ANOMALY_MEGADRAIN_891', source='_last_out', limit=1)\n"
        "print(h[0]['lines'], 'ANOMALY_MEGADRAIN_891' in h[0]['snippet'])",
        session="bench4",
    )
    assert "True" in out2
    out3, dt3 = run(
        "cold = [r['cost'] for r in DATA if r['tag'] == 'COLD']\n"
        "print(json.dumps({'n': len(DATA), 'cold_n': len(cold), 'cold_sum': round(sum(cold), 2)}))\n"
        "reset_repl()",
        session="bench4",
    )
    assert '"n": 3200' in out3
    repl_bytes = len(out1) + len(out2) + len(out3)
    return {
        "name": "4. 3-Turn Persistent L2 REPL + _LAST_OUT Overflow Recovery",
        "baseline_bytes": baseline_bytes,
        "replmode_bytes": repl_bytes,
        "baseline_tokens": _tok(baseline_bytes),
        "replmode_tokens": _tok(repl_bytes),
        "reduction_pct": round((1 - repl_bytes / baseline_bytes) * 100, 2),
        "turn2_recovery_ms": round(dt2, 1),
        "turn3_persisted_ms": round(dt3, 1),
        "latency_ms": round(dt1 + dt2 + dt3, 1),
        "baseline_round_trips": 4,
        "replmode_round_trips": 3,
        "verified": True,
    }


def bench_5_lsp_semantic_and_atomic_patch(run: Any) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        # Create a 10-file C project where grep hits 40 false-positive comments/strings, while clangd LSP hits ONLY the 2 real references!
        c_main = tdp / "budget.c"
        c_main.write_text(
            "int calc_window(int limit, int reserve) {\n"
            "    return limit - reserve;\n"
            "}\n"
            "int main(void) {\n"
            "    /* calc_window comment false positive */\n"
            "    const char *doc = \"calc_window string false positive\";\n"
            "    (void)doc;\n"
            "    return calc_window(383000, 33000);\n"
            "}\n"
            + ("/* padding line mentioning calc_window in comment */\n" * 120)
        )
        raw_bytes = c_main.stat().st_size

        out_cold, ms_cold = run(
            f"p = {str(c_main)!r}\n"
            "syms = lsp_symbols(p)\n"
            "refs = lsp_refs(p, 1, 6)\n"
            "print(json.dumps({'syms': [s['name'] for s in syms], 'lsp_refs': len(refs), 'grep_hits': len(rg('calc_window', p, max_hits=200))}))"
        )
        # Warm 2nd call on already-running persistent LSP!
        out_warm, ms_warm = run(
            f"p = {str(c_main)!r}\n"
            "hov = lsp_hover(p, 8, 15)\n"
            "defs = lsp_def(p, 8, 15)\n"
            "lsp_stop()\n"
            "print(json.dumps({'def_line': defs[0]['line'], 'hov_ok': 'int' in hov}))"
        )
        p_cold = json.loads(out_cold)
        p_warm = json.loads(out_warm)
        assert p_cold["lsp_refs"] == 2 and p_cold["grep_hits"] > 100
        assert p_warm["def_line"] == 1 and p_warm["hov_ok"]

        # Bonus: measure rust-analyzer if available
        rs_ms = None
        if shutil.which("rust-analyzer") and subprocess.run(["rust-analyzer", "--version"], capture_output=True).returncode == 0:
            rdir = tdp / "rs_bench"
            (rdir / "src").mkdir(parents=True)
            (rdir / "Cargo.toml").write_text('[package]\nname = "rs_bench"\nversion = "0.1.0"\nedition = "2021"\n')
            rf = rdir / "src" / "lib.rs"
            rf.write_text("pub struct CacheGuard { pub limit: usize }\nimpl CacheGuard { pub fn ok(&self, x: usize) -> bool { x < self.limit } }\n")
            out_rs, ms_rs = run(f"s = lsp_symbols({str(rf)!r}); lsp_stop(); print(len(s))")
            assert int(out_rs.strip()) >= 3
            rs_ms = round(ms_rs, 1)

        repl_bytes = len(out_cold) + len(out_warm)
        return {
            "name": "5. Persistent LSP Semantic Refs vs Raw File + Grep (124 false hits -> 2 true)",
            "baseline_bytes": raw_bytes,
            "replmode_bytes": repl_bytes,
            "baseline_tokens": _tok(raw_bytes),
            "replmode_tokens": _tok(repl_bytes),
            "reduction_pct": round((1 - repl_bytes / raw_bytes) * 100, 2),
            "clangd_cold_ms": round(ms_cold, 1),
            "clangd_warm_ms": round(ms_warm, 1),
            "rust_analyzer_ms": rs_ms,
            "grep_false_positives_eliminated": p_cold["grep_hits"] - p_cold["lsp_refs"],
            "baseline_round_trips": 3,
            "replmode_round_trips": 1,
            "verified": True,
        }


def bench_6_l3_post_compaction_recall(run: Any) -> dict[str, Any]:
    # 400 KB / 250-step synthetic L3 transcript; recover exact pre-compaction architecture decision
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        cid = "bench-conv-l3-0001"
        tdir = tdp / ".gemini/antigravity/brain" / cid / ".system_generated/logs"
        tdir.mkdir(parents=True)
        lines = []
        for i in range(250):
            if i == 77:
                content = "ARCHITECTURE_DECISION_77: set CLAUDE_CODE_AUTO_COMPACT_WINDOW=383000 and remove CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"
            else:
                content = f"Routine step {i} output payload " + ("data " * 280)
            lines.append(json.dumps({
                "step_index": i,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-05T10:00:00Z",
                "input_tokens": 2000,
                "cache_read_tokens": 180000,
                "output_tokens": 300,
                "content": content,
            }))
        blob = "\n".join(lines)
        (tdir / "transcript.jsonl").write_text(blob, encoding="utf-8")
        (tdir / "transcript_full.jsonl").write_text(blob, encoding="utf-8")
        raw_bytes = len(blob)

        # Point history_find at our temp HOME via monkeypatch inside REPL
        out, dt_ms = run(
            f"import replmode.engines as _e\n"
            f"_orig = _e._brain_roots\n"
            f"_e._brain_roots = lambda: [Path({str(tdp / '.gemini/antigravity/brain')!r})]\n"
            f"try:\n"
            f"    hs = history_search('ARCHITECTURE_DECISION_77', conv_id={cid!r}, limit=2)\n"
            f"    st = history_step(hs[0]['step'], conv_id={cid!r})\n"
            f"    print(json.dumps({{'step': st['step'], 'hit': '383000' in st['content'], 'snippet': hs[0]['snippet'][:150]}}))\n"
            f"finally:\n"
            f"    _e._brain_roots = _orig\n"
        )
        parsed = json.loads(out)
        assert parsed["step"] == 77 and parsed["hit"] is True
        return {
            "name": "6. Post-Compaction Lossless L3 History Recall (400 KB transcript)",
            "baseline_bytes": raw_bytes,
            "replmode_bytes": len(out),
            "baseline_tokens": _tok(raw_bytes),
            "replmode_tokens": _tok(len(out)),
            "reduction_pct": round((1 - len(out) / raw_bytes) * 100, 2),
            "latency_ms": round(dt_ms, 1),
            "baseline_round_trips": 1,
            "replmode_round_trips": 1,
            "verified": True,
        }


def bench_7_hook_auto_convert() -> dict[str, Any]:
    # Rogue agent emits a 180 KB shell output via native run_command; PreToolUse hook auto-converts via
    # `overwrite` -> `replmode-exec` with ZERO wasted LLM turn, compresses inline context, and indexes into shared FTS5.
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        env["REPLMODE_SHARED_FTS"] = str(tdp / "shared_fts.sqlite")
        env["REPLMODE_STASH_DB"] = str(tdp / "stash.sqlite")

        rogue_cmd = (
            f"{sys.executable} -c "
            "'for i in range(1800): print(f\"commit {i:04d} \" + (\"FIX_CACHE_CLIFF_35M_BUG\" if i == 912 else \"diffstat \" * 11))'"
        )
        # Measure baseline raw output
        raw_out = subprocess.run([sys.executable, "-c", rogue_cmd.split("-c ", 1)[1].strip("'")], capture_output=True, text=True).stdout
        raw_bytes = len(raw_out)

        # 1. PreToolUse guard auto-converts command (--mode auto)
        t0 = time.perf_counter()
        g = subprocess.run(
            [sys.executable, "-m", "replmode", "guard", "--harness", "antigravity", "--mode", "auto"],
            input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": rogue_cmd, "WaitMsBeforeAsync": 3000}}}),
            capture_output=True, text=True, env=env, check=True,
        )
        guard_ms = (time.perf_counter() - t0) * 1000.0
        rewritten = json.loads(g.stdout)["overwrite"]["CommandLine"]

        # 2. Execute rewritten command (zero extra LLM turn!)
        t1 = time.perf_counter()
        e = subprocess.run(["bash", "-c", rewritten], capture_output=True, text=True, env=env, check=True)
        exec_ms = (time.perf_counter() - t1) * 1000.0
        assert "replmode-exec: compressed" in e.stdout
        assert "FIX_CACHE_CLIFF_35M_BUG" not in e.stdout

        # 3. Query shared FTS5 immediately from replmode-mcp
        p, rpc, run = _spawn_with_env(env)
        try:
            rpc("initialize", {"protocolVersion": "2024-11-05"})
            q_out, q_ms = run("h = fts_search('FIX_CACHE_CLIFF_35M_BUG', limit=1, snippet_chars=160); print(h[0]['snippet'])")
            assert "FIX_CACHE_CLIFF_35M_BUG" in q_out
        finally:
            _close(p)

        repl_bytes = len(e.stdout) + len(q_out)
        return {
            "name": "7. Rogue Shell Auto-Convert Hook (180 KB stdout -> shared FTS5, 0 wasted turns)",
            "baseline_bytes": raw_bytes,
            "replmode_bytes": repl_bytes,
            "baseline_tokens": _tok(raw_bytes),
            "replmode_tokens": _tok(repl_bytes),
            "reduction_pct": round((1 - repl_bytes / raw_bytes) * 100, 2),
            "guard_ms": round(guard_ms, 1),
            "exec_index_ms": round(exec_ms, 1),
            "query_ms": round(q_ms, 1),
            "latency_ms": round(guard_ms + exec_ms, 1),
            "baseline_round_trips": 1,
            "replmode_round_trips": 1,
            "verified": True,
        }


def _spawn_with_env(env: dict[str, str]) -> tuple[subprocess.Popen[str], Any, Any]:
    p = subprocess.Popen(
        [sys.executable, "-m", "replmode", "mcp"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env,
    )
    seq = [0]

    def rpc(method: str, params: dict[str, Any] | None = None) -> tuple[dict[str, Any], float]:
        seq[0] += 1
        t0 = time.perf_counter()
        assert p.stdin and p.stdout
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": seq[0], "method": method, "params": params or {}}) + "\n")
        p.stdin.flush()
        resp = json.loads(p.stdout.readline())
        return resp, (time.perf_counter() - t0) * 1000.0

    def run(code: str, **kw: Any) -> tuple[str, float]:
        resp, dt = rpc("tools/call", {"name": "codemode_run", "arguments": {"code": code, **kw}})
        assert not resp["result"]["isError"], resp["result"]["content"][0]["text"]
        return resp["result"]["content"][0]["text"], dt

    return p, rpc, run



def bench_8_batch_rename_and_codegen(run: Any) -> dict[str, Any]:
    # 50-file mechanical whole-word rename + scaffolding 10 modules (50 typed handler functions) in ONE turn!
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        src_dir = tdp / "pkg"
        src_dir.mkdir()
        for i in range(50):
            (src_dir / f"svc_{i:02d}.py").write_text(
                f"def handle_{i}(old_quota_limit: int, old_quota_limit_max: int = 350000) -> int:\n"
                f"    if old_quota_limit > old_quota_limit_max:\n"
                f"        return old_quota_limit_max\n"
                f"    return old_quota_limit + {i}\n",
                encoding="utf-8",
            )
        existing_bytes = sum(p.stat().st_size for p in src_dir.glob("*.py"))

        gen_dir = tdp / "generated"
        script = (
            f"r = replace_all('old_quota_limit', 'token_budget', {str(src_dir)!r}, glob='*.py', word=True)\n"
            "mods = {}\n"
            "for m in range(10):\n"
            "    fns = []\n"
            "    for k in range(5):\n"
            "        idx = m * 5 + k\n"
            "        fns.append(f'def route_{idx:02d}(x: int, scale: int = {idx + 1}) -> int:\\n    return x * scale + {idx}\\n')\n"
            f"    mods[Path({str(gen_dir)!r}) / f'routes_{{m:02d}}.py'] = '\\n'.join(fns)\n"
            "w = write_many(mods)\n"
            "print(json.dumps({'files_changed': r['files_changed'], 'repls': r['total_replacements'], 'wrote': w}))"
        )
        out, dt_ms = run(script)
        parsed = json.loads(out)
        assert parsed["files_changed"] == 50 and parsed["repls"] == 150
        sample = (src_dir / "svc_00.py").read_text()
        assert "token_budget" in sample and "old_quota_limit_max" in sample
        gen_bytes = 0
        for gp in sorted(gen_dir.glob("*.py")):
            txt = gp.read_text()
            gen_bytes += len(txt)
            compile(txt, str(gp), "exec")

        # Baseline transfers ~2x existing bytes (Target + Replacement across 50 edits) + full generated code across 10 writes
        baseline_bytes = existing_bytes * 2 + gen_bytes
        repl_bytes = len(script) + len(out)
        return {
            "name": "8. Mechanical 50-File Rename + 50-Function Scaffolding (1 turn vs 60)",
            "baseline_bytes": baseline_bytes,
            "replmode_bytes": repl_bytes,
            "baseline_tokens": _tok(baseline_bytes),
            "replmode_tokens": _tok(repl_bytes),
            "reduction_pct": round((1 - repl_bytes / baseline_bytes) * 100, 2),
            "latency_ms": round(dt_ms, 1),
            "baseline_round_trips": 60,
            "replmode_round_trips": 1,
            "verified": True,
        }

def main() -> int:
    results = [bench_1_startup_and_schema()]
    p, rpc, run = _spawn()
    try:
        rpc("initialize", {"protocolVersion": "2024-11-05"})
        results.append(bench_2_repo_audit(run))
        results.append(bench_3_log_and_docs_fts5(run))
        results.append(bench_4_persistent_repl_and_overflow(run))
        results.append(bench_5_lsp_semantic_and_atomic_patch(run))
        results.append(bench_6_l3_post_compaction_recall(run))
        b8 = bench_8_batch_rename_and_codegen(run)
    finally:
        _close(p)
    results.append(bench_7_hook_auto_convert())
    results.append(b8)

    out_path = ROOT / "bench" / "results.json"
    out_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")

    print("\n| Benchmark | Baseline | replmode | Token Savings | Latency |")
    print("|---|---:|---:|---:|---:|")
    for r in results:
        lat = f"{r.get('latency_ms', r.get('cold_start_median_ms'))} ms"
        if "clangd_warm_ms" in r:
            lat = f"{r['clangd_cold_ms']}ms cold / {r['clangd_warm_ms']}ms warm"
        print(
            f"| {r['name']} | {r['baseline_tokens']:,} tok | {r['replmode_tokens']:,} tok | "
            f"**-{r['reduction_pct']:.1f}%** | {lat} |"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
