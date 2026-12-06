"""Comprehensive non-circular test suite for replmode (stdlib unittest only)."""
from __future__ import annotations

import datetime
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from replmode import cache_guard, engines, idle_compactor  # noqa: E402


def _spawn_mcp() -> tuple[subprocess.Popen[str], callable, callable]:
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
        assert line, f"EOF on {method}; stderr={proc.stderr.read() if proc.stderr else ''}"
        return json.loads(line)

    def run(code: str, **kw) -> str:
        resp = rpc("tools/call", {"name": "codemode_run", "arguments": {"code": code, **kw}})
        res = resp["result"]
        txt = res["content"][0]["text"]
        assert not res.get("isError"), f"Tool error:\n{txt}"
        return txt

    return proc, rpc, run


class TestReplmodeMCP(unittest.TestCase):
    def test_mcp_e2e_repl_fts_stash_patch_and_lsp(self) -> None:
        proc, rpc, run = _spawn_mcp()
        try:
            init = rpc("initialize", {"protocolVersion": "2024-11-05"})
            self.assertEqual(init["result"]["serverInfo"]["name"], "replmode")
            self.assertEqual(init["result"]["serverInfo"]["version"], "4.5.0")
            tools = rpc("tools/list")["result"]["tools"]
            self.assertEqual([t["name"] for t in tools], ["codemode_search", "codemode_run"])

            # ShResult dual mode (str + (rc, out) unpacking)
            out_sh = run("r = sh('printf hello', raw=True)\nrc, s = sh('printf world', raw=True)\nprint(r.upper(), rc, s, r.ok)")
            self.assertIn("HELLO 0 world True", out_sh)

            # Persistent REPL across turns + isolation + whos/drop/reset
            run("vals = [i * 3 for i in range(100)]\ndef f(x): return x + 5\nprint('ok')")
            out2 = run("print(vals[10], f(7), [w['name'] for w in whos()])")
            self.assertIn("30 12", out2)
            self.assertIn("vals", out2)
            self.assertIn("False", run("print('vals' in globals())", session="isolated"))
            self.assertIn("['vals']", run("print(drop('vals'))"))
            self.assertIn("False", run("print('f' in globals())", reset=True))

            # RLM overflow -> _LAST_OUT + automatic FTS5 '_last_out' recovery
            out_ov = run(
                "lines = [f'row {i:04d} filler alpha beta' for i in range(350)]\n"
                "lines[175] = 'row 0175 UNIQUE_OVERFLOW_MARKER_99182 critical'\n"
                "print('\\n'.join(lines))",
                max_output_chars=1400,
            )
            self.assertIn("_LAST_OUT", out_ov)
            self.assertNotIn("UNIQUE_OVERFLOW_MARKER_99182", out_ov)
            out_rec = run(
                "hits = fts_search('UNIQUE_OVERFLOW_MARKER_99182', source='_last_out')\n"
                "print(len(_LAST_OUT), len(hits), 'UNIQUE_OVERFLOW_MARKER_99182' in hits[0]['snippet'])"
            )
            self.assertIn("True", out_rec)

            # Hybrid FTS5: Porter conceptual + Trigram exact identifier substring
            out_fts = run(
                "fts_index('d', '# Cache\\nThe compactor evicts stale buffers.\\nconst autoCompactWindow = 383000;\\n')\n"
                "h1 = fts_search('compacting eviction', source='d')\n"
                "h2 = fts_search('CompactWin', source='d')\n"
                "print(len(h1), len(h2))"
            )
            self.assertEqual(out_fts.strip(), "1 1")

            # Atomic patch_many rollback proof: failure in file B leaves file A 100% untouched
            with tempfile.TemporaryDirectory() as td:
                fa = Path(td) / "a.txt"
                fb = Path(td) / "b.txt"
                fa.write_text("alpha = 1\n")
                fb.write_text("beta = 2\n")
                out_pm = run(
                    f"try:\n  patch_many({{{str(fa)!r}: [('alpha = 1', 'alpha = 9')], {str(fb)!r}: [('MISSING', 'x')]}})\n"
                    "  print('NO_ERR')\nexcept Exception as e:\n  print('ROLLED_BACK', type(e).__name__)"
                )
                self.assertIn("ROLLED_BACK", out_pm)
                self.assertEqual(fa.read_text(), "alpha = 1\n")

                # Live LSP test (clangd / rust-analyzer if installed)
                if shutil.which("clangd"):
                    cf = Path(td) / "t.c"
                    cf.write_text("int add_one(int x) { return x + 1; }\nint main(void) { return add_one(41); }\n")
                    out_c = run(
                        f"p = {str(cf)!r}\n"
                        "syms = lsp_symbols(p)\n"
                        "defs = lsp_def(p, 2, 27)\n"
                        "refs = lsp_refs(p, 1, 6)\n"
                        "stopped = lsp_stop()\n"
                        "print([s['name'] for s in syms], defs[0]['line'], len(refs), stopped)"
                    )
                    self.assertIn("add_one", out_c)
                    self.assertIn("1 2 1", out_c)

                if shutil.which("rust-analyzer"):
                    rc_v = subprocess.run(["rust-analyzer", "--version"], capture_output=True)
                    if rc_v.returncode == 0:
                        rdir = Path(td) / "crate_t"
                        (rdir / "src").mkdir(parents=True)
                        (rdir / "Cargo.toml").write_text('[package]\nname = "crate_t"\nversion = "0.1.0"\nedition = "2021"\n')
                        rf = rdir / "src" / "lib.rs"
                        rf.write_text("pub struct TokenCap { pub max: usize }\npub fn ok(t: &TokenCap) -> usize { t.max }\n")
                        out_rs = run(
                            f"p = {str(rf)!r}\n"
                            "syms = lsp_symbols(p)\n"
                            "stopped = lsp_stop()\n"
                            "print([s['name'] for s in syms], stopped)"
                        )
                        self.assertIn("TokenCap", out_rs)
                        self.assertIn(" 1", out_rs)

            # Verify child process writing directly to OS fd 1 cannot corrupt MCP JSON-RPC wire
            out_fd1 = run(
                f"subprocess.run([{sys.executable!r}, '-c', \"print('STRAY_FD1_NOISE')\"], check=True)\n"
                "print('WIRE_STILL_CLEAN')"
            )
            self.assertEqual(out_fd1.strip(), "WIRE_STILL_CLEAN")

            # Stash write for cross-restart verification
            run("stash_set('test_restart_key', {'n': 350000}, ns='__unit__')\nprint('stashed')")
        finally:
            for s in (proc.stdin, proc.stdout, proc.stderr):
                if s:
                    s.close()
            proc.wait(timeout=5)

        # Fresh subprocess confirms durable L3 stash survival
        proc2, rpc2, run2 = _spawn_mcp()
        try:
            rpc2("initialize", {"protocolVersion": "2024-11-05"})
            out_s = run2("v = stash_get('test_restart_key', ns='__unit__'); d = stash_del('test_restart_key', ns='__unit__'); print(v, d)")
            self.assertIn("350000", out_s)
            self.assertIn("True", out_s)
        finally:
            for s in (proc2.stdin, proc2.stdout, proc2.stderr):
                if s:
                    s.close()
            proc2.wait(timeout=5)


class TestCacheGuardAndIdleCompactor(unittest.TestCase):
    def test_cache_guard_zero_mutation_and_alarms(self) -> None:
        now = datetime.datetime(2026, 12, 5, 12, 0, 0, tzinfo=datetime.timezone.utc).timestamp()

        def iso(mins: float) -> str:
            return datetime.datetime.fromtimestamp(now - mins * 60, tz=datetime.timezone.utc).isoformat()

        with tempfile.TemporaryDirectory() as td:
            tp = Path(td) / "t.jsonl"
            orig_state = cache_guard.STATE_PATH
            cache_guard.STATE_PATH = Path(td) / "state.json"
            try:
                # 1. Normal hot turn below 350k -> strictly {} (zero KV cache mutation)
                tp.write_text(json.dumps({"input_tokens": 3000, "cache_read_tokens": 200000, "created_at": iso(1)}) + "\n")
                self.assertEqual(cache_guard.evaluate({"conversationId": "c1", "transcriptPath": str(tp)}, now_ts=now), {})

                # 2. Crosses 350k -> fires once, then deduped on next call
                tp.write_text(json.dumps({"input_tokens": 5000, "cache_read_tokens": 350000, "created_at": iso(1)}) + "\n")
                r = cache_guard.evaluate({"conversationId": "c1", "transcriptPath": str(tp)}, now_ts=now)
                self.assertIn("355k", str(r))
                self.assertEqual(cache_guard.evaluate({"conversationId": "c1", "transcriptPath": str(tp)}, now_ts=now), {})

                # 3. Two consecutive cr=0 calls -> broken cache alarm
                tp.write_text(
                    json.dumps({"input_tokens": 80000, "cache_read_tokens": 0, "created_at": iso(2)}) + "\n"
                    + json.dumps({"input_tokens": 85000, "cache_read_tokens": 0, "created_at": iso(1)}) + "\n"
                )
                r_bad = cache_guard.evaluate({"conversationId": "c2", "transcriptPath": str(tp)}, now_ts=now)
                self.assertIn("ALARM", str(r_bad))

                # 4. >=35m idle on >=200k thread -> idle cliff advisory
                tp.write_text(json.dumps({"input_tokens": 4000, "cache_read_tokens": 210000, "created_at": iso(40)}) + "\n")
                r_idle = cache_guard.evaluate({"conversationId": "c3", "transcriptPath": str(tp)}, now_ts=now)
                self.assertIn("35m", str(r_idle))
            finally:
                cache_guard.STATE_PATH = orig_state

    def test_idle_compactor_never_touches_working_programs(self) -> None:
        now = datetime.datetime(2026, 12, 5, 12, 0, 0, tzinfo=datetime.timezone.utc).timestamp()

        def iso(mins: float) -> str:
            return datetime.datetime.fromtimestamp(now - mins * 60, tz=datetime.timezone.utc).isoformat()

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            db = tdp / "statev2.sqlite"
            con = sqlite3.connect(db)
            con.executescript(
                """
                CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, title TEXT, provider_instance_id TEXT, active_provider_thread_id TEXT, deleted_at TEXT, archived_at TEXT, updated_at TEXT, payload_json TEXT);
                CREATE TABLE orchestration_v2_projection_provider_threads (provider_thread_id TEXT, driver TEXT, payload_json TEXT);
                CREATE TABLE orchestration_v2_projection_runs (run_id TEXT, thread_id TEXT, ordinal INT, status TEXT, completed_at TEXT, payload_json TEXT);
                CREATE TABLE orchestration_v2_projection_runtime_requests (thread_id TEXT, status TEXT);
                CREATE TABLE orchestration_v2_projection_turn_items (thread_id TEXT, type TEXT, status TEXT);
                CREATE TABLE orchestration_v2_projection_subagents (thread_id TEXT, status TEXT, completion_delivery_state TEXT);
                CREATE TABLE orchestration_v2_projection_context_transfers (target_thread_id TEXT, type TEXT, status TEXT);
                CREATE TABLE workflow_waits (run_id TEXT, key TEXT, watch_json TEXT, signalled_at TEXT);
                CREATE TABLE orchestration_v2_projection_messages (thread_id TEXT, role TEXT, created_at TEXT, search_text TEXT, payload_json TEXT);
                """
            )

            def add(tid: str, *, tok=360_000, idle=28.0, active_run=False, item=None, sub=None, lines=None):
                con.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?,?)",
                            (tid, tid, "antigravity", f"pt:{tid}", None, None, iso(idle), "{}"))
                con.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?)",
                            (f"pt:{tid}", "antigravity", json.dumps({"contextUsage": {"usedTokens": tok}, "nativeThreadRef": {"nativeId": f"n-{tid}"}})))
                con.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?)",
                            (f"r:{tid}:1", tid, 1, "completed", iso(idle), "{}"))
                if active_run:
                    con.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?)",
                                (f"r:{tid}:2", tid, 2, "running", None, "{}"))
                if item:
                    con.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?)", (tid, item[0], item[1]))
                if sub:
                    con.execute("INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?)", (tid, sub[0], sub[1]))
                con.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?)", (tid, "user", iso(idle + 1), "go", "{}"))
                if lines is not None:
                    tp = tdp / f"userdata/providers/antigravity/i/antigravity-acp/brain/n-{tid}/.system_generated/logs/transcript.jsonl"
                    tp.parent.mkdir(parents=True, exist_ok=True)
                    tp.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
                    mt = now - idle * 60
                    os.utime(tp, (mt, mt))

            add("ok_idle")
            add("ok_stale_todo", item=("todo_list", "running"))
            add("skip_running_run", active_run=True)
            add("skip_running_cmd", item=("command_execution", "running"))
            add("skip_subagent", sub=("running", "none"))
            add("skip_mid_turn", lines=[{"type": "RUN_COMMAND", "status": "DONE"}])
            add("skip_broken_cache", lines=[
                {"type": "PLANNER_RESPONSE", "status": "DONE", "input_tokens": 355000, "cache_read_tokens": 0, "created_at": iso(29)},
                {"type": "PLANNER_RESPONSE", "status": "DONE", "input_tokens": 360000, "cache_read_tokens": 0, "created_at": iso(28)},
            ])
            add("skip_past_cliff", idle=36.0)
            con.commit()
            con.close()

            elig, _ = idle_compactor.find_candidates(db, now_ts=now, state={}, t3_home=tdp)
            self.assertEqual(sorted(x["thread_id"] for x in elig), ["ok_idle", "ok_stale_todo"])

            # Verify live t3-bridge dispatch refuses RUN_STATE_RUNNING and accepts RUN_STATE_IDLE
            sock_p = tdp / "bridge.sock"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_p))
            srv.listen(4)

            seen_actions: list[str] = []
            created_payloads: list[dict] = []
            tagged_ids: list[str] = []
            state_p = tdp / "state.json"

            def serve() -> None:
                for _ in range(6):
                    conn, _ = srv.accept()
                    req = json.loads(conn.recv(65536).decode())
                    act = req["action"]
                    seen_actions.append(act)
                    if act == "get_conversation":
                        cid = req["params"]["conversation_id"]
                        st = "RUN_STATE_RUNNING" if cid == "busy" else "RUN_STATE_IDLE"
                        tags = ["compacted"] if cid in tagged_ids else []
                        resp = {
                            "ok": True,
                            "data": {
                                "conversation": {
                                    "state": {"runState": st, "summary": "Audio Engine Parity"},
                                    "metadata": {"projectId": "proj-matari"},
                                    "annotations": {"title": "Audio Engine Parity", "archived": False, "tags": tags},
                                }
                            },
                        }
                    elif act == "send_message":
                        resp = {
                            "ok": True,
                            "wait": {
                                "reply": {
                                    "content": "<COMPACT_HANDOFF>Goal: ship parity. Branch: feat/parity @ abc123. Completed: DSP + UI. Next: run final bench.</COMPACT_HANDOFF>"
                                }
                            },
                        }
                    elif act == "new_conversation":
                        created_payloads.append(req["params"])
                        resp = {"ok": True, "conversation_id": "new-fresh-0001"}
                    elif act == "update_conversation":
                        tagged_ids.append(req["params"]["conversation_id"])
                        resp = {"ok": True}
                    else:
                        resp = {"ok": True}
                    conn.sendall((json.dumps(resp) + "\n").encode())
                    conn.close()

            th = threading.Thread(target=serve, daemon=True)
            th.start()
            rc_b, _ = idle_compactor.dispatch_native_compact("busy", sock_path=sock_p, state_path=state_p)
            rc_i, out_i = idle_compactor.dispatch_native_compact("idle", sock_path=sock_p, used_tokens=399000, state_path=state_p)
            # 2nd call on already-tagged `idle` MUST skip with rc=2 (zero infinite loops!)
            rc_i2, out_i2 = idle_compactor.dispatch_native_compact("idle", sock_path=sock_p, used_tokens=399000, state_path=state_p)
            th.join(timeout=2)
            srv.close()
            self.assertEqual(rc_b, 2)
            self.assertEqual(rc_i, 0, out_i)
            self.assertEqual(rc_i2, 2, out_i2)
            self.assertEqual(len(created_payloads), 1)
            self.assertEqual(created_payloads[0]["project"], "proj-matari")
            self.assertEqual(created_payloads[0]["title"], "Audio Engine Parity (Compacted)")
            self.assertIn("history_search", created_payloads[0]["message"])
            self.assertEqual(json.loads(state_p.read_text())["native:idle"]["compacted_into"], "new-fresh-0001")
            self.assertEqual(idle_compactor._next_compacted_title("Foo (Compacted)"), "Foo (Compacted #2)")

            # Anti-loop regression: XML-wrapped <USER_REQUEST>/compact</USER_REQUEST> & ineffective retry blocked!
            self.assertEqual(
                idle_compactor._extract_user_text("<USER_REQUEST>\n/compact\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x"),
                "/compact",
            )
            self.assertEqual(
                idle_compactor._circuit_breaker_blocked({"ts": now - 1500, "used_tokens": 399000}, used_tok=399100, now=now),
                "prev_compact_ineffective",
            )
            self.assertIsNone(
                idle_compactor._circuit_breaker_blocked({"ts": now - 1500, "used_tokens": 399000}, used_tok=120000, now=now)
            )


class TestGuardExecAndInstaller(unittest.TestCase):
    def _run_guard(self, payload: dict, *args: str, env_extra: dict | None = None) -> tuple[int, str]:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        if env_extra:
            env.update(env_extra)
        r = subprocess.run(
            [sys.executable, "-m", "replmode", "guard", *args],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        return r.returncode, r.stdout.strip()

    def test_guard_modes_and_harnesses(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            big_file = Path(td) / "huge.py"
            big_file.write_text("\n".join(f"x_{i} = {i}" for i in range(400)) + "\n")
            img_file = Path(td) / "diagram.png"
            img_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 50000)

            # 1. Antigravity allowlist -> MUST emit empty stdout (silent exit 0)
            for cmd in (
                "blaze test -p foo",
                "cargo test --lib",
                "git push origin feat",
                "pytest tests/",
                "gh pr create --fill",
                "systemctl --user restart agy-usage",
            ):
                rc, out = self._run_guard(
                    {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd, "WaitMsBeforeAsync": 5000}}},
                    "--mode", "enforce",
                )
                self.assertEqual((rc, out), (0, ""), f"Expected allow for {cmd}")

            # Daemon allowed
            rc, out = self._run_guard(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": "python3 -m http.server", "IsDaemon": True}}},
                "--mode", "enforce",
            )
            self.assertEqual((rc, out), (0, ""))

            # Media & bounded <=120-line slice allowed
            rc, out = self._run_guard({"toolCall": {"name": "read_file", "args": {"Path": str(img_file)}}})
            self.assertEqual((rc, out), (0, ""))
            rc, out = self._run_guard({"toolCall": {"name": "read_file", "args": {"Path": str(big_file), "StartLine": 1, "EndLine": 100}}})
            self.assertEqual((rc, out), (0, ""))

            # 2. Unbounded & >120-line read -> deny on both Antigravity and Claude
            rc, out = self._run_guard({"toolCall": {"name": "read_file", "args": {"Path": str(big_file)}}})
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["decision"], "deny")

            rc, out = self._run_guard({"toolCall": {"name": "read_file", "args": {"Path": str(big_file), "StartLine": 1, "EndLine": 180}}})
            self.assertEqual(json.loads(out)["decision"], "deny")

            rc, out = self._run_guard({"tool_name": "Read", "tool_input": {"file_path": str(big_file)}})
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

            # 3. Default `enforce` mode blocks read-only queries, inline python, WebFetch, pipes & chains!
            for blocked_cmd in (
                "rg foo src/",
                "git log -n 50 --stat",
                "gh pr list --state open",
                "gh api repos/foo/bar",
                "systemctl --user status agy-usage",
                "journalctl -u foo -n 50",
                "cargo metadata --no-deps",
                "python3 -c 'print(1)'",
                "curl -s https://example.com",
                "git status && ls -la",
            ):
                rc, out = self._run_guard(
                    {"toolCall": {"name": "run_command", "args": {"CommandLine": blocked_cmd}}},
                )
                self.assertEqual(json.loads(out)["decision"], "deny", f"Expected deny in default enforce for {blocked_cmd}")

            # WebFetch & view_file_outline blocked -> redirected to codemode_run
            rc, out = self._run_guard({"tool_name": "WebFetch", "tool_input": {"url": "https://example.com"}})
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertIn("fetch(", json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"])

            rc, out = self._run_guard({"toolCall": {"name": "view_file_outline", "args": {"AbsolutePath": str(big_file)}}})
            self.assertEqual(json.loads(out)["decision"], "deny")

            # 4. Hybrid mode denies inspection/git/pipes but auto-converts standalone ad-hoc tools
            rc, out = self._run_guard(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": "kubectl get pods", "WaitMsBeforeAsync": 3000}}},
                "--mode", "hybrid",
            )
            parsed = json.loads(out)
            self.assertEqual(parsed["decision"], "allow")
            self.assertIn("--b64 ", parsed["overwrite"]["CommandLine"])
            self.assertEqual(parsed["overwrite"]["WaitMsBeforeAsync"], 10000)

            # Claude/Codex auto-convert via updatedInput (--mode auto)
            rc, out = self._run_guard(
                {"tool_name": "Bash", "tool_input": {"command": "git log -n 50 | head -20"}},
                "--mode", "auto",
            )
            parsed = json.loads(out)
            self.assertEqual(parsed["hookSpecificOutput"]["permissionDecision"], "allow")
            self.assertIn("--b64 ", parsed["hookSpecificOutput"]["updatedInput"]["command"])

            # Auto mode auto-converts even `cat`
            rc, out = self._run_guard(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": f"cat {big_file}"}}},
                "--mode", "auto",
            )
            self.assertEqual(json.loads(out)["decision"], "allow")
            self.assertIn("--b64 ", json.loads(out)["overwrite"]["CommandLine"])

            # Bulk write overwrite of existing large file -> denied in enforce, brand-new file allowed!
            rc, out = self._run_guard({"toolCall": {"name": "write_file", "args": {"Path": str(big_file), "Overwrite": True, "Content": "x"}}})
            self.assertEqual(json.loads(out)["decision"], "deny")
            rc, out = self._run_guard({"toolCall": {"name": "write_file", "args": {"Path": str(Path(td) / "brand_new.py"), "Content": "x = 1\n"}}})
            self.assertEqual((rc, out), (0, ""))

            # MultiEdit & >=4-hunk edit_file denied in enforce; small single surgical edit allowed!
            rc, out = self._run_guard({"tool_name": "MultiEdit", "tool_input": {"file_path": str(big_file), "edits": []}})
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")
            rc, out = self._run_guard({"toolCall": {"name": "edit_file", "args": {"Path": str(big_file), "Edits": [{"Target": "a", "Replacement": "b"}] * 4}}})
            self.assertEqual(json.loads(out)["decision"], "deny")
            rc, out = self._run_guard({"toolCall": {"name": "edit_file", "args": {"Path": str(big_file), "Target": "x_1 = 1", "Replacement": "x_1 = 2"}}})
            self.assertEqual((rc, out), (0, ""))

            # SessionStart injection on Antigravity + Claude/Codex
            rc, out = self._run_guard({"conversationId": "c1"}, "--harness", "antigravity", "--session-start")
            self.assertIn("injectSteps", json.loads(out))
            rc, out = self._run_guard({"hook_event_name": "SessionStart"}, "--harness", "claude", "--session-start")
            self.assertIn("additionalContext", json.loads(out)["hookSpecificOutput"])

    def test_fetch_helper_strips_html_and_indexes_fts5(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer

        html_body = (
            "<html><head><script>evil_js()</script><style>.x{color:red}</style></head>"
            "<body><h1>Replmode Docs</h1><p>Use FETCH_NEEDLE_99 for clean HTML indexing.</p></body></html>"
        ).encode("utf-8")

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html_body)

            def log_message(self, format: str, *args: object) -> None:
                return

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.handle_request, daemon=True)
        th.start()

        proc, rpc, run = _spawn_mcp()
        try:
            rpc("initialize", {"protocolVersion": "2024-11-05"})
            out = run(
                f"txt = fetch('http://127.0.0.1:{port}/docs', index_as='web:docs')\n"
                "hits = fts_search('FETCH_NEEDLE_99', source='web:docs')\n"
                "print(json.dumps({'has_script': 'evil_js' in txt, 'has_text': 'Replmode Docs' in txt, 'fts_hits': len(hits)}))"
            )
            parsed = json.loads(out)
            self.assertFalse(parsed["has_script"])
            self.assertTrue(parsed["has_text"])
            self.assertEqual(parsed["fts_hits"], 1)
        finally:
            th.join(timeout=2)
            srv.server_close()
            proc.terminate()
            proc.wait(timeout=5)
            for s in (proc.stdin, proc.stdout, proc.stderr):
                if s:
                    s.close()

    def test_exec_wrap_shared_fts_and_mcp_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            shared_fts = tdp / "shared_fts.sqlite"
            stash_db = tdp / "stash.sqlite"
            env = dict(os.environ)
            env["PYTHONPATH"] = str(SRC)
            env["REPLMODE_SHARED_FTS"] = str(shared_fts)
            env["REPLMODE_STASH_DB"] = str(stash_db)

            # 1. Small output + exact non-zero exit code preserved + tricky quoting via --b64
            from replmode.exec_wrap import encode_cmd_b64

            tricky = """printf "hello 'world' \\"quoted\\"\\n"; exit 7"""
            r_small = subprocess.run(
                [sys.executable, "-m", "replmode", "exec", "--b64", encode_cmd_b64(tricky)],
                capture_output=True, text=True, env=env, timeout=10,
            )
            self.assertEqual(r_small.returncode, 7)
            self.assertIn("hello 'world' \"quoted\"", r_small.stdout)

            # 2. Large 60 KB output with planted middle needle -> auto-compressed & indexed into shared FTS5
            big_cmd = (
                f"{sys.executable} -c "
                "'for i in range(600): print(f\"line {i:04d} \" + (\"NEEDLE_AUTO_CONVERT_42\" if i == 333 else \"padding \" * 14))'"
            )
            r_big = subprocess.run(
                [sys.executable, "-m", "replmode", "exec", "--b64", encode_cmd_b64(big_cmd)],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_big.returncode, 0)
            self.assertLess(len(r_big.stdout), 4000)
            self.assertIn("replmode-exec: compressed", r_big.stdout)
            self.assertNotIn("NEEDLE_AUTO_CONVERT_42", r_big.stdout)
            self.assertTrue(shared_fts.is_file())

            # 3. Verify live MCP server immediately queries the auto-captured output via fts_search & stash_get!
            proc = subprocess.Popen(
                [sys.executable, "-m", "replmode", "mcp"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, env=env,
            )
            try:
                assert proc.stdin and proc.stdout
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n")
                proc.stdin.flush()
                proc.stdout.readline()

                code = (
                    "hits = fts_search('NEEDLE_AUTO_CONVERT_42')\n"
                    "meta = stash_get('_last_cmd')\n"
                    "full = stash_get(meta['key'], ns='exec')\n"
                    "print(json.dumps({'hits': len(hits), 'has_needle': 'NEEDLE_AUTO_CONVERT_42' in hits[0]['snippet'], 'full_len': len(full)}))"
                )
                proc.stdin.write(json.dumps({
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "codemode_run", "arguments": {"code": code}},
                }) + "\n")
                proc.stdin.flush()
                resp = json.loads(proc.stdout.readline())
                res = json.loads(resp["result"]["content"][0]["text"])
                self.assertGreaterEqual(res["hits"], 1)
                self.assertTrue(res["has_needle"])
                self.assertGreater(res["full_len"], 50000)
            finally:
                proc.terminate()
                proc.wait(timeout=5)
                for s in (proc.stdin, proc.stdout, proc.stderr):
                    if s:
                        s.close()

    def test_installer_roundtrip_all_harnesses(self) -> None:
        from replmode import installer

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            # Seed synthetic Antigravity + T3 + Claude + Codex files
            (home / ".gemini/config").mkdir(parents=True)
            (home / ".gemini/config/hooks.json").write_text('{"other-hook": {}}\n')
            t3_cfg = home / ".t3-desktop/userdata/providers/antigravity/prof1/config"
            t3_cfg.mkdir(parents=True)
            (t3_cfg / "mcp_config.json").write_text('{"mcpServers": {"keep": {"command": "x"}}}\n')
            (home / ".claude").mkdir(parents=True)
            (home / ".claude/settings.json").write_text('{"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "keep-me"}]}]}}\n')
            (home / ".claude.json").write_text('{"mcpServers": {"keep": {"command": "y"}}}\n')
            (home / ".codex").mkdir(parents=True)
            (home / ".codex/config.toml").write_text('model = "gpt-5"\n\n[mcp_servers.keep]\ncommand = "z"\n')
            (home / ".codex/hooks.json").write_text('{"hooks": {"PreToolUse": []}}\n')

            rc = installer.main_install(["all", "--mode", "hybrid", "--with-cache-guard", "--home", str(home)])
            self.assertEqual(rc, 0)
            # Idempotent second install
            rc2 = installer.main_install(["all", "--mode", "strict", "--home", str(home)])
            self.assertEqual(rc2, 0)

            ag_hooks = json.loads((home / ".gemini/config/hooks.json").read_text())
            self.assertIn("other-hook", ag_hooks)
            self.assertIn("replmode-guard", ag_hooks)
            self.assertIn("--mode strict", ag_hooks["replmode-guard"]["PreToolUse"][0]["hooks"][0]["command"])
            self.assertIn("codemode", json.loads((t3_cfg / "mcp_config.json").read_text())["mcpServers"])

            cl_hooks = json.loads((home / ".claude/settings.json").read_text())["hooks"]["PreToolUse"]
            self.assertEqual(len(cl_hooks), 2)  # keep-me + single deduped replmode-guard
            self.assertIn("codemode", json.loads((home / ".claude.json").read_text())["mcpServers"])

            import tomllib
            cx_toml = tomllib.loads((home / ".codex/config.toml").read_text())
            self.assertIn("codemode", cx_toml["mcp_servers"])
            self.assertIn("keep", cx_toml["mcp_servers"])

            # Uninstall cleanly restores without touching user's other entries
            rc_rm = installer.main_uninstall(["all", "--home", str(home)])
            self.assertEqual(rc_rm, 0)
            self.assertNotIn("replmode-guard", json.loads((home / ".gemini/config/hooks.json").read_text()))
            self.assertIn("other-hook", json.loads((home / ".gemini/config/hooks.json").read_text()))
            self.assertNotIn("codemode", json.loads((home / ".claude.json").read_text())["mcpServers"])
            self.assertIn("keep", json.loads((home / ".claude.json").read_text())["mcpServers"])
            self.assertNotIn("codemode", tomllib.loads((home / ".codex/config.toml").read_text())["mcp_servers"])


    def test_batch_refactor_and_codegen_helpers(self) -> None:
        proc, rpc, run = _spawn_mcp()
        try:
            rpc("initialize", {"protocolVersion": "2024-11-05"})
            with tempfile.TemporaryDirectory() as td:
                tdp = Path(td)
                # 1. write_many scaffolds 12 modules atomically + generates 24 functions in 1 call
                out_w = run(
                    f"root = Path({str(tdp)!r})\n"
                    "mods = {}\n"
                    "for i in range(12):\n"
                    "    mods[root / f'mod_{i:02d}.py'] = (\n"
                    "        f'def legacy_token_calc_{i}(legacy_token_val, legacy_token_extra=1):\\n'\n"
                    "        f'    return legacy_token_val + legacy_token_extra + {i}\\n'\n"
                    "        f'def helper_{i}():\\n'\n"
                    "        f'    return legacy_token_calc_{i}(10)  # keep legacy_token_extra_name untouched\\n'\n"
                    "    )\n"
                    "print(write_many(mods))"
                )
                self.assertIn("wrote 12 files", out_w)

                # 2. replace_all(word=True) renames ONLY whole-word `legacy_token_val` across all 12 files
                out_r = run(
                    f"d = replace_all('legacy_token_val', 'budget_tokens', {str(tdp)!r}, glob='*.py', word=True, dry_run=True)\n"
                    f"a = replace_all('legacy_token_val', 'budget_tokens', {str(tdp)!r}, glob='*.py', word=True)\n"
                    f"txt = read({str(tdp / 'mod_00.py')!r})\n"
                    "print(json.dumps({'dry': d['total_replacements'], 'applied': a['total_replacements'], 'files': a['files_changed'], 'has_new': 'budget_tokens' in txt, 'kept_extra': 'legacy_token_extra' in txt}))"
                )
                pr = json.loads(out_r)
                self.assertEqual(pr["dry"], 24)
                self.assertEqual(pr["applied"], 24)
                self.assertEqual(pr["files"], 12)
                self.assertTrue(pr["has_new"])
                self.assertTrue(pr["kept_extra"])

                # 3. insert_lines + delete_lines (zero surrounding context needed)
                out_l = run(
                    f"p = {str(tdp / 'mod_00.py')!r}\n"
                    "r1 = insert_lines(p, 1, '# HEADER_GENERATED', before=True)\n"
                    "r2 = delete_lines(p, 1, 1)\n"
                    "print(json.dumps({'r1': r1, 'r2': r2, 'starts_def': read(p).startswith('def ')}))"
                )
                pl = json.loads(out_l)
                self.assertIn("inserted 1 lines", pl["r1"])
                self.assertIn("deleted 1 lines", pl["r2"])
                self.assertTrue(pl["starts_def"])
        finally:
            for s in (proc.stdin, proc.stdout, proc.stderr):
                if s:
                    s.close()
            proc.wait(timeout=5)

    def test_swarm_worker_detection_and_cli_run(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            # 1. Test `replmode run` CLI directly (inline -c and stdin heredoc)
            f1 = tdp / "sample.py"
            f1.write_text("alpha = 1\nbeta = 2\n")
            env = dict(os.environ)
            env["PYTHONPATH"] = str(SRC)
            r_cli = subprocess.run(
                [sys.executable, "-m", "replmode", "run", "--cwd", str(tdp), "-c", "print(replace_all('alpha', 'omega', '.', word=True)['total_replacements'])"],
                capture_output=True, text=True, env=env, timeout=10,
            )
            self.assertEqual(r_cli.returncode, 0, r_cli.stderr)
            self.assertEqual(r_cli.stdout.strip(), "1")
            self.assertIn("omega = 1", f1.read_text())

            # 2. Synthetic Antigravity conversation_summaries.db with a swarm worker vs a builtin `self` subagent
            dbp = tdp / "conversation_summaries.db"
            con = sqlite3.connect(str(dbp))
            con.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, nesting_depth INT, agent_name TEXT)")
            con.execute("INSERT INTO conversation_summaries VALUES ('worker-cid', 1, 'w3-bridge-and-verify')")
            con.execute("INSERT INTO conversation_summaries VALUES ('self-cid', 1, 'self')")
            con.commit()
            con.close()

            worker_tp = str(tdp / "brain/worker-cid/.system_generated/logs/transcript.jsonl")
            self_tp = str(tdp / "brain/self-cid/.system_generated/logs/transcript.jsonl")
            big_300 = tdp / "mid.rs"
            big_300.write_text("\n".join(f"let x_{i} = {i};" for i in range(300)) + "\n")

            # Swarm worker: SessionStart points to `replmode run` (NOT nonexistent `codemode_run`)
            rc, out = self._run_guard({"conversationId": "worker-cid", "transcriptPath": worker_tp}, "--harness", "antigravity", "--session-start")
            self.assertIn("replmode run", out)

            # Swarm worker: `replmode run <<'PY'` allowed untouched!
            rc, out = self._run_guard({
                "conversationId": "worker-cid", "transcriptPath": worker_tp,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "replmode run <<'PY'\nprint(1)\nPY"}},
            })
            self.assertEqual((rc, out), (0, ""))

            # Swarm worker: `rg foo src/` auto-converts via replmode-exec (NO denial!)
            rc, out = self._run_guard({
                "conversationId": "worker-cid", "transcriptPath": worker_tp,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "rg foo src/"}},
            })
            self.assertEqual(json.loads(out)["decision"], "allow")
            self.assertIn("--b64 ", json.loads(out)["overwrite"]["CommandLine"])

            # Swarm worker: 300-line file allowed (<=400-line worker cap, prevents 100-line slice storms!)
            rc, out = self._run_guard({
                "conversationId": "worker-cid", "transcriptPath": worker_tp,
                "toolCall": {"name": "read_file", "args": {"Path": str(big_300)}},
            })
            self.assertEqual((rc, out), (0, ""))

            # Builtin `self` subagent (HAS MCP tools): 300-line file & `rg` STILL strictly enforced -> `codemode_run`!
            rc, out = self._run_guard({
                "conversationId": "self-cid", "transcriptPath": self_tp,
                "toolCall": {"name": "read_file", "args": {"Path": str(big_300)}},
            })
            self.assertEqual(json.loads(out)["decision"], "deny")
            self.assertIn("codemode_run", json.loads(out)["reason"])


if __name__ == "__main__":
    unittest.main()
