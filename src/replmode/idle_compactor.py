#!/usr/bin/env python3
"""Proactive idle auto-compactor for BOTH T3 Code Antigravity threads AND Native Antigravity App.

T3 Code's built-in IdleCompactionService hardcodes `driver === "claudeAgent"`, and
Native Antigravity App has no built-in idle pre-expiry compactor. This utility
handles both safely before Gemini 4 Neon's empirical ~35-minute implicit-cache
eviction cliff:
  - T3 Antigravity threads: mirrors T3's `idleCompactionWindow()` invariants +
    live `transcript.jsonl`, subagent, transfer, and workflow-wait checks; dispatches
    `/compact` via `t3 thread send`.
  - Native Antigravity App: inspects `conversation_summaries.db`, child/swarm status,
    live `transcript.jsonl`, and live `t3-bridge` `GetConversation` (`RUN_STATE_IDLE`);
    dispatches `/compact` (`as_user=True`) via `t3-bridge` only when Antigravity App is open.

Honors T3's `~/.t3-desktop/userdata/settings.json` `idleCompaction == "beforeCacheExpires"`.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

T3_HOME = Path(os.environ.get("T3CODE_HOME", str(Path.home() / ".t3-desktop")))
T3_DB = T3_HOME / "userdata" / "statev2.sqlite"
T3_SETTINGS = T3_HOME / "userdata" / "settings.json"
T3_BIN = Path(os.environ.get("T3_BIN", str(Path.home() / ".local/bin/t3")))

AGY_APP_DATA = Path(os.environ.get("AGY_MCP_APP_DATA", str(Path.home() / ".gemini" / "antigravity")))
AGY_CONFIG_DIR = Path(os.environ.get("AGY_MCP_CONFIG_DIR", str(Path.home() / ".gemini" / "config")))
AGY_SUMMARIES_DB = AGY_APP_DATA / "conversation_summaries.db"
AGY_BRAIN_DIR = AGY_APP_DATA / "brain"
AGY_BRIDGE_SOCK = Path(
    os.environ.get("AGY_BRIDGE_SOCK", str(AGY_APP_DATA / "sidecar_data" / "t3-bridge" / "data" / "bridge.sock"))
)

STATE_PATH = Path.home() / ".cache/agy-idle-compactor/state.json"

# Empirical Gemini 4 Neon curve (36,864 calls):
#   0-35m stays ~73-98% hot (plateau 5-35m ~73-76%);
#   35-50m plunges to 43% hot / 50% cold; 50-58m is 75% cold.
# Waiting 22m avoids disturbing active readers/tests while firing before the 35m cliff;
# capping at 34m prevents paying a cold uncached read after eviction.
DEFAULT_THRESHOLD = 350_000
DEFAULT_MIN_IDLE_MIN = 22.0
DEFAULT_MAX_IDLE_MIN = 34.0
TAIL_BYTES = 131_072


def _parse_iso(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL | re.IGNORECASE)
MIN_COOLDOWN_SECS = 6 * 3600  # Never re-dispatch within 6h if previous /compact didn't drop tokens


def _extract_user_text(raw_content: Any) -> str:
    if isinstance(raw_content, str):
        txt = raw_content.strip()
    elif isinstance(raw_content, dict):
        txt = str(raw_content.get("text") or raw_content.get("user_response") or "").strip()
    else:
        return ""
    m = _USER_REQ_RE.search(txt)
    if m:
        return m.group(1).strip()
    return txt


def _circuit_breaker_blocked(prev: dict[str, Any] | None, *, used_tok: int, now: float) -> str | None:
    """Prevent infinite /compact loops if a prior dispatch did not reduce context tokens."""
    if not isinstance(prev, dict):
        return None
    prev_ts = prev.get("ts")
    prev_tok = prev.get("used_tokens")
    if isinstance(prev_ts, (int, float)) and (now - prev_ts) < MIN_COOLDOWN_SECS:
        # If tokens didn't drop meaningfully (<25% drop) after prior /compact, refuse to retry!
        if isinstance(prev_tok, (int, float)) and prev_tok > 0 and used_tok >= int(prev_tok * 0.75):
            return "prev_compact_ineffective"
    return None


def _load_state(path: Path = STATE_PATH) -> dict[str, Any]:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            return d
    except (OSError, ValueError):
        pass
    return {}


def _save_state(state: dict[str, Any], path: Path = STATE_PATH) -> None:
    if len(state) > 400:
        keys = sorted(state, key=lambda k: state[k].get("ts", 0))[-400:]
        state = {k: state[k] for k in keys}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def _idle_compaction_enabled(settings_path: Path = T3_SETTINGS) -> bool:
    try:
        s = json.loads(settings_path.read_text(encoding="utf-8"))
        return s.get("idleCompaction") == "beforeCacheExpires"
    except (OSError, ValueError):
        return False


def _find_t3_transcript(native_id: str, t3_home: Path = T3_HOME) -> Path | None:
    if not native_id:
        return None
    base = t3_home / "userdata" / "providers" / "antigravity"
    if not base.is_dir():
        return None
    for p in base.glob(f"*/antigravity-acp/brain/{native_id}/.system_generated/logs/transcript.jsonl"):
        if p.is_file():
            return p
    return None


def _inspect_transcript(path: Path, now: float) -> dict[str, Any]:
    """Read tail of transcript.jsonl to verify true idle state, context size & cache warmth."""
    try:
        st = path.stat()
        mtime_idle_min = (now - st.st_mtime) / 60.0
        with path.open("rb") as f:
            if st.st_size > TAIL_BYTES:
                f.seek(st.st_size - TAIL_BYTES)
                f.readline()
            raw = f.read().decode("utf-8", errors="replace")
    except OSError:
        return {}

    last_rec: dict[str, Any] | None = None
    last_user_text = ""
    planner_rows: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        last_rec = obj
        t = obj.get("type")
        if t == "USER_INPUT":
            last_user_text = _extract_user_text(obj.get("content"))
        elif t == "PLANNER_RESPONSE" and isinstance(obj.get("input_tokens"), (int, float)):
            inp = int(obj.get("input_tokens") or 0)
            cr = int(obj.get("cache_read_tokens") or 0)
            ts = _parse_iso(obj.get("created_at"))
            planner_rows.append({"in": inp, "cr": cr, "tot": inp + cr, "ts": ts})

    last_type = str((last_rec or {}).get("type") or "")
    last_status = str((last_rec or {}).get("status") or "").upper()
    mid_turn = False
    if last_rec is not None:
        if last_status in ("RUNNING", "PENDING", "IN_PROGRESS", "WAITING"):
            mid_turn = True
        elif last_type and last_type not in ("PLANNER_RESPONSE", "CHECKPOINT", "COMPACTION", "ERROR_MESSAGE"):
            mid_turn = True

    last_llm_idle_min: float | None = None
    used_tokens = 0
    if planner_rows:
        used_tokens = planner_rows[-1]["tot"]
        if planner_rows[-1]["ts"] is not None:
            last_llm_idle_min = (now - planner_rows[-1]["ts"]) / 60.0

    recent_big = [r for r in planner_rows[-4:] if r["tot"] >= 50_000]
    cache_broken = len(recent_big) >= 2 and all(r["cr"] == 0 for r in recent_big[-2:])

    return {
        "mtime_idle_min": mtime_idle_min,
        "last_llm_idle_min": last_llm_idle_min,
        "used_tokens": used_tokens,
        "mid_turn": mid_turn,
        "last_type": last_type,
        "last_user_text": last_user_text,
        "cache_broken": cache_broken,
    }


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    row = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def find_candidates(
    db_path: Path = T3_DB,
    *,
    now_ts: float | None = None,
    threshold: int = DEFAULT_THRESHOLD,
    min_idle_min: float = DEFAULT_MIN_IDLE_MIN,
    max_idle_min: float = DEFAULT_MAX_IDLE_MIN,
    state: dict[str, Any] | None = None,
    t3_home: Path = T3_HOME,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return `(eligible, inspected)` for T3 Code Antigravity threads."""
    now = now_ts if now_ts is not None else datetime.datetime.now(datetime.timezone.utc).timestamp()
    seen = state if state is not None else _load_state()
    if not db_path.is_file():
        return [], []

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    eligible: list[dict[str, Any]] = []
    inspected: list[dict[str, Any]] = []
    has_subagents = _table_exists(con, "orchestration_v2_projection_subagents")
    has_transfers = _table_exists(con, "orchestration_v2_projection_context_transfers")
    has_wf_waits = _table_exists(con, "workflow_waits")

    try:
        rows = con.execute(
            """
            SELECT t.thread_id, t.title, t.provider_instance_id, t.active_provider_thread_id,
                   t.payload_json, pt.payload_json
            FROM orchestration_v2_projection_threads t
            JOIN orchestration_v2_projection_provider_threads pt
              ON pt.provider_thread_id = t.active_provider_thread_id
            WHERE pt.driver = 'antigravity'
              AND t.deleted_at IS NULL
              AND t.archived_at IS NULL
            ORDER BY t.updated_at DESC
            LIMIT 100
            """
        ).fetchall()

        for tid, title, inst, aptid, tpj_s, ptpj_s in rows:
            info: dict[str, Any] = {
                "target": "t3",
                "thread_id": tid,
                "title": (title or "")[:50],
                "instance": inst,
            }
            try:
                tpj = json.loads(tpj_s or "{}")
                ptpj = json.loads(ptpj_s or "{}")
            except ValueError:
                info["skip"] = "bad_json"
                inspected.append(info)
                continue

            if tid.startswith(("workflow:", "thread:delegated-task:")):
                info["skip"] = "workflow_or_delegated"
                inspected.append(info)
                continue
            if tpj.get("settledAt") is not None or tpj.get("settledOverride") == "settled":
                info["skip"] = "settled"
                inspected.append(info)
                continue
            snooze_ts = _parse_iso(tpj.get("snoozedUntil"))
            if snooze_ts is not None and snooze_ts > now:
                info["skip"] = "snoozed"
                inspected.append(info)
                continue
            lineage = tpj.get("lineage") or {}
            if lineage.get("parentThreadId") is not None or lineage.get("relationshipToParent") is not None:
                info["skip"] = "child_thread"
                inspected.append(info)
                continue

            used_tok = int((ptpj.get("contextUsage") or {}).get("usedTokens") or 0)
            info["used_tokens"] = used_tok
            if used_tok < threshold:
                info["skip"] = f"below_threshold({used_tok}<{threshold})"
                inspected.append(info)
                continue

            if ptpj.get("pendingBackgroundTasks"):
                info["skip"] = "pending_bg_tasks"
                inspected.append(info)
                continue

            runs = con.execute(
                """
                SELECT run_id, ordinal, status, completed_at, payload_json
                FROM orchestration_v2_projection_runs
                WHERE thread_id = ?
                ORDER BY ordinal DESC
                LIMIT 10
                """,
                (tid,),
            ).fetchall()
            if not runs:
                info["skip"] = "no_runs"
                inspected.append(info)
                continue
            if any(r[2] in ("preparing", "starting", "running", "queued") for r in runs):
                info["skip"] = "active_run"
                inspected.append(info)
                continue
            latest = next((r for r in runs if r[2] != "cancelled"), None)
            if latest is None or latest[2] != "completed" or not latest[3]:
                info["skip"] = f"latest_not_completed({latest[2] if latest else 'none'})"
                inspected.append(info)
                continue

            run_id, _, _, completed_at, _ = latest
            info["run_id"] = run_id
            comp_ts = _parse_iso(completed_at)
            if comp_ts is None:
                info["skip"] = "bad_completed_at"
                inspected.append(info)
                continue
            run_idle_min = (now - comp_ts) / 60.0

            if (seen.get(tid) or {}).get("run_id") == run_id:
                info["idle_min"] = round(run_idle_min, 1)
                info["skip"] = "already_dispatched"
                inspected.append(info)
                continue
            cb_reason = _circuit_breaker_blocked(seen.get(tid), used_tok=used_tok, now=now)
            if cb_reason:
                info["idle_min"] = round(run_idle_min, 1)
                info["skip"] = cb_reason
                inspected.append(info)
                continue

            pend_req = con.execute(
                "SELECT COUNT(*) FROM orchestration_v2_projection_runtime_requests WHERE thread_id=? AND status='pending'",
                (tid,),
            ).fetchone()[0]
            if pend_req > 0:
                info["skip"] = "pending_runtime_request"
                inspected.append(info)
                continue
            pend_items = con.execute(
                """
                SELECT COUNT(*) FROM orchestration_v2_projection_turn_items
                WHERE thread_id=?
                  AND status IN ('pending','running','waiting')
                  AND COALESCE(type, '') != 'todo_list'
                """,
                (tid,),
            ).fetchone()[0]
            if pend_items > 0:
                info["skip"] = "pending_turn_items"
                inspected.append(info)
                continue

            if has_subagents:
                active_sub = con.execute(
                    """
                    SELECT COUNT(*) FROM orchestration_v2_projection_subagents
                    WHERE thread_id=?
                      AND (
                        status NOT IN ('completed','failed','cancelled','interrupted','idle')
                        OR completion_delivery_state = 'pending'
                      )
                    """,
                    (tid,),
                ).fetchone()[0]
                if active_sub > 0:
                    info["skip"] = "active_subagent"
                    inspected.append(info)
                    continue

            if has_transfers:
                pend_xf = con.execute(
                    """
                    SELECT COUNT(*) FROM orchestration_v2_projection_context_transfers
                    WHERE target_thread_id=? AND type='merge_back' AND status='pending'
                    """,
                    (tid,),
                ).fetchone()[0]
                if pend_xf > 0:
                    info["skip"] = "pending_merge_back"
                    inspected.append(info)
                    continue

            if has_wf_waits:
                open_waits = con.execute(
                    """
                    SELECT COUNT(*) FROM workflow_waits
                    WHERE signalled_at IS NULL
                      AND (run_id = ? OR key LIKE ? OR watch_json LIKE ?)
                    """,
                    (run_id, f"%{tid}%", f"%{tid}%"),
                ).fetchone()[0]
                if open_waits > 0:
                    info["skip"] = "open_workflow_wait"
                    inspected.append(info)
                    continue

            effective_idle_min = run_idle_min
            native_id = str((ptpj.get("nativeThreadRef") or {}).get("nativeId") or "")
            tpath = _find_t3_transcript(native_id, t3_home=t3_home)
            if tpath is not None:
                tinfo = _inspect_transcript(tpath, now)
                if tinfo.get("mid_turn"):
                    info["skip"] = f"transcript_mid_turn({tinfo.get('last_type')})"
                    inspected.append(info)
                    continue
                if tinfo.get("cache_broken"):
                    info["skip"] = "cache_already_broken"
                    inspected.append(info)
                    continue
                for k in ("mtime_idle_min", "last_llm_idle_min"):
                    val = tinfo.get(k)
                    if isinstance(val, (int, float)):
                        effective_idle_min = min(effective_idle_min, val)

            info["idle_min"] = round(effective_idle_min, 1)
            if effective_idle_min < min_idle_min:
                info["skip"] = f"too_fresh({effective_idle_min:.1f}m<{min_idle_min}m)"
                inspected.append(info)
                continue
            if effective_idle_min > max_idle_min:
                info["skip"] = f"past_window({effective_idle_min:.1f}m>{max_idle_min}m)"
                inspected.append(info)
                continue

            last_msg = con.execute(
                """
                SELECT search_text, payload_json
                FROM orchestration_v2_projection_messages
                WHERE thread_id = ? AND role = 'user'
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (tid,),
            ).fetchone()
            last_txt = ""
            if last_msg:
                last_txt = (last_msg[0] or "").strip()
                if not last_txt and last_msg[1]:
                    try:
                        last_txt = str(json.loads(last_msg[1]).get("text") or "").strip()
                    except ValueError:
                        pass
            if _extract_user_text(last_txt).lower() == "/compact":
                info["skip"] = "already_compact"
                inspected.append(info)
                continue

            info["eligible"] = True
            inspected.append(info)
            eligible.append(info)
    finally:
        con.close()
    return eligible, inspected


def _load_sidecar_project_ids(config_dir: Path = AGY_CONFIG_DIR) -> set[str]:
    out: set[str] = set()
    cfg_p = config_dir / "config.json"
    try:
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        for sc in (cfg.get("sidecars") or {}).values():
            if isinstance(sc, dict) and sc.get("projectId"):
                out.add(str(sc["projectId"]))
    except (OSError, ValueError):
        pass
    return out


def _bridge_call(
    action: str,
    params: dict[str, Any] | None = None,
    *,
    sock_path: Path = AGY_BRIDGE_SOCK,
    timeout: float = 15.0,
) -> dict[str, Any]:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(str(sock_path))
        sock.sendall((json.dumps({"action": action, "params": params or {}}) + "\n").encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            buf = sock.recv(65536)
            if not buf:
                break
            chunks.append(buf)
            if b"\n" in buf:
                break
        resp = json.loads(b"".join(chunks).decode("utf-8", errors="replace").strip() or "{}")
        if not resp.get("ok"):
            raise RuntimeError(resp.get("error") or f"t3-bridge {action} failed")
        return resp
    finally:
        sock.close()


def _has_active_swarm(conv_id: str, brain_dir: Path) -> bool:
    mp = brain_dir / conv_id / "swarm" / "members.json"
    if not mp.is_file():
        return False
    try:
        data = json.loads(mp.read_text(encoding="utf-8"))
        members = data.get("members") if isinstance(data, dict) else data
        if isinstance(members, dict):
            members = list(members.values())
        if isinstance(members, list):
            for m in members:
                if isinstance(m, dict) and str(m.get("state") or "").lower() not in ("killed", "stopped", ""):
                    return True
    except (OSError, ValueError):
        return True  # fail closed if swarm metadata unreadable
    return False


def find_native_candidates(
    summaries_db: Path = AGY_SUMMARIES_DB,
    *,
    brain_dir: Path = AGY_BRAIN_DIR,
    config_dir: Path = AGY_CONFIG_DIR,
    bridge_sock: Path = AGY_BRIDGE_SOCK,
    now_ts: float | None = None,
    threshold: int = DEFAULT_THRESHOLD,
    min_idle_min: float = DEFAULT_MIN_IDLE_MIN,
    max_idle_min: float = DEFAULT_MAX_IDLE_MIN,
    state: dict[str, Any] | None = None,
    require_bridge: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return `(eligible, inspected)` for Native Antigravity App conversations."""
    now = now_ts if now_ts is not None else datetime.datetime.now(datetime.timezone.utc).timestamp()
    seen = state if state is not None else _load_state()
    if not summaries_db.is_file():
        return [], []
    if require_bridge and not bridge_sock.exists():
        return [], []

    sidecar_pids = _load_sidecar_project_ids(config_dir)
    con = sqlite3.connect(f"file:{summaries_db}?mode=ro", uri=True, timeout=5.0)
    eligible: list[dict[str, Any]] = []
    inspected: list[dict[str, Any]] = []
    try:
        rows = con.execute(
            """
            SELECT conversation_id, title, step_count, status, project_id,
                   parent_conversation_id, not_fully_idle, last_modified_time
            FROM conversation_summaries
            WHERE killed = 0
              AND (parent_conversation_id = '' OR parent_conversation_id IS NULL)
            ORDER BY last_modified_time DESC
            LIMIT 60
            """
        ).fetchall()

        for cid, title, step_count, status, project_id, _, not_fully_idle, last_mod in rows:
            info: dict[str, Any] = {
                "target": "native-agy",
                "thread_id": cid,
                "title": (title or "")[:50],
                "step_count": int(step_count or 0),
            }
            if project_id and str(project_id) in sidecar_pids:
                info["skip"] = "sidecar_project"
                inspected.append(info)
                continue
            if int(not_fully_idle or 0) != 0 or str(status or "") != "CASCADE_RUN_STATUS_IDLE":
                info["skip"] = f"not_idle({status},nfi={not_fully_idle})"
                inspected.append(info)
                continue

            # Check active child/subagent conversations
            active_kids = con.execute(
                """
                SELECT COUNT(*) FROM conversation_summaries
                WHERE parent_conversation_id = ?
                  AND killed = 0
                  AND (not_fully_idle != 0 OR status != 'CASCADE_RUN_STATUS_IDLE')
                """,
                (cid,),
            ).fetchone()[0]
            if active_kids > 0:
                info["skip"] = "active_child_conv"
                inspected.append(info)
                continue

            if _has_active_swarm(cid, brain_dir):
                info["skip"] = "active_swarm"
                inspected.append(info)
                continue

            tpath = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
            if not tpath.is_file():
                info["skip"] = "no_transcript"
                inspected.append(info)
                continue

            tinfo = _inspect_transcript(tpath, now)
            used_tok = int(tinfo.get("used_tokens") or 0)
            info["used_tokens"] = used_tok
            if used_tok < threshold:
                info["skip"] = f"below_threshold({used_tok}<{threshold})"
                inspected.append(info)
                continue
            if tinfo.get("mid_turn"):
                info["skip"] = f"transcript_mid_turn({tinfo.get('last_type')})"
                inspected.append(info)
                continue
            if tinfo.get("cache_broken"):
                info["skip"] = "cache_already_broken"
                inspected.append(info)
                continue
            lu = str(tinfo.get("last_user_text") or "").strip().lower()
            if lu == "/compact" or "<compact_handoff>" in lu or "pre-expiry auto-compaction" in lu:
                info["skip"] = "already_compact"
                inspected.append(info)
                continue

            idle_candidates = [
                v for v in (tinfo.get("mtime_idle_min"), tinfo.get("last_llm_idle_min"))
                if isinstance(v, (int, float))
            ]
            lm_ts = _parse_iso(last_mod)
            if lm_ts is not None:
                idle_candidates.append((now - lm_ts) / 60.0)
            if not idle_candidates:
                info["skip"] = "no_idle_ts"
                inspected.append(info)
                continue
            effective_idle_min = min(idle_candidates)
            info["idle_min"] = round(effective_idle_min, 1)
            if effective_idle_min < min_idle_min:
                info["skip"] = f"too_fresh({effective_idle_min:.1f}m<{min_idle_min}m)"
                inspected.append(info)
                continue
            if effective_idle_min > max_idle_min:
                info["skip"] = f"past_window({effective_idle_min:.1f}m>{max_idle_min}m)"
                inspected.append(info)
                continue

            dedup_key = f"native:{cid}"
            prev_native = seen.get(dedup_key) or {}
            if prev_native.get("compacted_into"):
                info["skip"] = "already_compacted"
                inspected.append(info)
                continue
            if prev_native.get("step_count") == int(step_count or 0):
                info["skip"] = "already_dispatched"
                inspected.append(info)
                continue
            cb_reason = _circuit_breaker_blocked(seen.get(dedup_key), used_tok=used_tok, now=now)
            if cb_reason:
                info["skip"] = cb_reason
                inspected.append(info)
                continue

            info["dedup_key"] = dedup_key
            info["eligible"] = True
            inspected.append(info)
            eligible.append(info)
    finally:
        con.close()
    return eligible, inspected


def dispatch_compact(thread_id: str, t3_bin: Path = T3_BIN, t3_home: Path = T3_HOME) -> tuple[int, str]:
    cmd = [str(t3_bin), "thread", "send", "--base-dir", str(t3_home), "--json", thread_id, "/compact"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    return p.returncode, (p.stdout or p.stderr).strip()


_COMPACT_SUFFIX_RE = re.compile(r"\s*\(Compacted(?:\s*#(\d+))?\)\s*$")
_HANDOFF_TAG_RE = re.compile(r"<COMPACT_HANDOFF>\s*(.*?)\s*</COMPACT_HANDOFF>", re.DOTALL | re.IGNORECASE)

NATIVE_SUMMARY_PROMPT_TMPL = (
    "Context has reached {used_tokens:,} tokens while idle (pre-expiry auto-compaction). "
    "Do NOT call any tools, run any commands, or edit any files. "
    "Reply ONLY with a dense <=700-word continuation handoff inside <COMPACT_HANDOFF>...</COMPACT_HANDOFF> "
    "so work can resume cleanly in a fresh 0-token conversation:\n"
    "1. Primary goal & user constraints\n"
    "2. Repo/worktree paths, current git branch & HEAD\n"
    "3. Completed & verified work\n"
    "4. Key architectural decisions & exact file paths\n"
    "5. Exact open items & next action"
)


def _next_compacted_title(title: str) -> str:
    base = (title or "Conversation").strip()
    m = _COMPACT_SUFFIX_RE.search(base)
    if not m:
        return f"{base} (Compacted)"
    n = int(m.group(1) or 1) + 1
    stem = _COMPACT_SUFFIX_RE.sub("", base).strip() or "Conversation"
    return f"{stem} (Compacted #{n})"


def _build_continuation_prompt(
    old_conv_id: str,
    old_title: str,
    summary_text: str,
    used_tokens: int = 0,
) -> str:
    tok_note = f" (compacted from ~{used_tokens:,} tokens)" if used_tokens > 0 else ""
    return (
        f"# Compacted Continuation of [{old_title or old_conv_id[:12]}](conversation://{old_conv_id}){tok_note}\n\n"
        f"{summary_text.strip()}\n\n"
        f"---\n"
        f"**Lossless history access:** Full uncompacted transcript remains queryable via `replmode` L3:\n"
        f"`history_search('<query>', conv_id='{old_conv_id}')` / `history_step(n, conv_id='{old_conv_id}')`.\n\n"
        f"Acknowledge in 1–2 concise sentences that context is loaded and wait for the user's next instruction. "
        f"Do NOT run any tools or make edits yet."
    )


def compact_native_conversation(
    conv_id: str,
    *,
    summary_text: str | None = None,
    used_tokens: int = 0,
    archive_old: bool = False,
    sock_path: Path = AGY_BRIDGE_SOCK,
    state_path: Path = STATE_PATH,
) -> tuple[int, dict[str, Any]]:
    """Perform REAL compaction for a Native Antigravity App conversation via sanctioned t3-bridge APIs.

    1. Verify live RUN_STATE_IDLE & not already tagged `compacted` via GetConversation.
    2. If `summary_text` is not provided, request ONE hot-cache handoff summary inside the existing
       conversation (no tools, wait=True) while its prompt cache is still warm.
    3. Spawn a fresh ~2k-token continuation conversation in the exact same project via `new_conversation`.
    4. Best-effort tag the old conversation `compacted` (and optionally archive it) via `UpdateConversation`,
       and permanently record `compacted_into` in state.json so it can NEVER trigger twice.
    """
    try:
        meta = _bridge_call("get_conversation", {"conversation_id": conv_id}, sock_path=sock_path, timeout=15.0)
        conv = (meta.get("data") or {}).get("conversation") or meta.get("data") or {}
        run_state = ((conv.get("state") or {}).get("runState") or "").upper()
        annotations = conv.get("annotations") or {}
        md = conv.get("metadata") or {}
        archived = bool(annotations.get("archived"))
        existing_tags = [str(t) for t in (annotations.get("tags") or [])]

        if archived:
            return 2, {"skipped": "archived"}
        if "compacted" in {t.lower() for t in existing_tags}:
            return 2, {"skipped": "already_tagged_compacted"}
        if summary_text is None and run_state and run_state != "RUN_STATE_IDLE":
            return 2, {"skipped": f"live runState={run_state}"}

        orig_title = str(annotations.get("title") or (conv.get("state") or {}).get("summary") or conv_id[:12]).strip()
        project_id = str(md.get("projectId") or "").strip() or None

        handoff = (summary_text or "").strip()
        if not handoff:
            prompt = NATIVE_SUMMARY_PROMPT_TMPL.format(used_tokens=used_tokens or DEFAULT_THRESHOLD)
            sres = _bridge_call(
                "send_message",
                {
                    "conversation_id": conv_id,
                    "message": prompt,
                    "as_user": True,
                    "wait": True,
                    "timeout_secs": 90,
                },
                sock_path=sock_path,
                timeout=110.0,
            )
            reply = str(((sres.get("wait") or {}).get("reply") or {}).get("content") or "").strip()
            m = _HANDOFF_TAG_RE.search(reply)
            handoff = m.group(1).strip() if m else reply
            if len(handoff) < 80:
                return 1, {"error": f"handoff summary too short ({len(handoff)} chars)"}

        new_title = _next_compacted_title(orig_title)
        cont_prompt = _build_continuation_prompt(conv_id, orig_title, handoff, used_tokens=used_tokens)
        new_params: dict[str, Any] = {
            "title": new_title,
            "message": cont_prompt,
        }
        if project_id:
            new_params["project"] = project_id
        nres = _bridge_call("new_conversation", new_params, sock_path=sock_path, timeout=45.0)
        new_cid = str(nres.get("conversation_id") or "").strip()
        if not new_cid:
            return 1, {"error": f"new_conversation did not return conversation_id: {json.dumps(nres)[:160]}"}

        # Best-effort tag old conversation `compacted` (and optional archive) via documented UpdateConversation
        new_tags = list(dict.fromkeys([*existing_tags, "compacted"]))
        upd_ann: dict[str, Any] = {"tags": new_tags}
        if archive_old:
            upd_ann["archived"] = True
        try:
            _bridge_call(
                "update_conversation",
                {"conversation_id": conv_id, "annotations": upd_ann},
                sock_path=sock_path,
                timeout=15.0,
            )
        except Exception:
            pass

        # Permanently lock old conversation in state so idle-compactor can NEVER re-trigger on it
        st = _load_state(state_path)
        st[f"native:{conv_id}"] = {
            "compacted_into": new_cid,
            "ts": datetime.datetime.now(datetime.timezone.utc).timestamp(),
            "used_tokens": used_tokens,
        }
        _save_state(st, state_path)

        return 0, {
            "ok": True,
            "old_conversation_id": conv_id,
            "new_conversation_id": new_cid,
            "title": new_title,
            "project_id": project_id,
            "link": f"[{new_title}](conversation://{new_cid})",
        }
    except Exception as exc:
        return 1, {"error": str(exc)}


def dispatch_native_compact(
    conv_id: str,
    sock_path: Path = AGY_BRIDGE_SOCK,
    *,
    used_tokens: int = 0,
    state_path: Path = STATE_PATH,
) -> tuple[int, str]:
    """Run real handoff compaction for an idle Native Antigravity App conversation."""
    rc, info = compact_native_conversation(
        conv_id,
        used_tokens=used_tokens,
        sock_path=sock_path,
        state_path=state_path,
    )
    if rc == 2:
        return 2, f"skipped: {info.get('skipped', 'unknown')}"
    if rc != 0:
        return 1, str(info.get("error") or info)
    return 0, json.dumps(info)[:200]


def main() -> int:
    ap = argparse.ArgumentParser(description="Proactive idle auto-compactor for T3 & Native Antigravity")
    ap.add_argument("--dry-run", action="store_true", help="Inspect candidates without sending /compact")
    ap.add_argument("--threshold", type=int, default=DEFAULT_THRESHOLD, help="Min context tokens (default 350000)")
    ap.add_argument("--min-idle", type=float, default=DEFAULT_MIN_IDLE_MIN, help="Min idle minutes (default 22)")
    ap.add_argument("--max-idle", type=float, default=DEFAULT_MAX_IDLE_MIN, help="Max idle minutes (default 34)")
    ap.add_argument(
        "--no-native-agy",
        action="store_true",
        help="Skip Native Antigravity App handoff compaction (T3 Code threads only).",
    )
    args = ap.parse_args()

    if not args.dry_run and not _idle_compaction_enabled():
        print("agy-idle-compactor: skipped (settings.json idleCompaction != beforeCacheExpires)")
        return 0

    state = _load_state()
    t3_elig, t3_insp = find_candidates(
        threshold=args.threshold,
        min_idle_min=args.min_idle,
        max_idle_min=args.max_idle,
        state=state,
    )
    nat_elig, nat_insp = find_native_candidates(
        threshold=args.threshold,
        min_idle_min=args.min_idle,
        max_idle_min=args.max_idle,
        state=state,
        require_bridge=not args.dry_run,
    )

    if args.dry_run:
        bridge_up = AGY_BRIDGE_SOCK.exists()
        print(
            f"agy-idle-compactor DRY RUN: T3 {len(t3_elig)}/{len(t3_insp)} | "
            f"Native AGY {len(nat_elig)}/{len(nat_insp)} (bridge={'UP' if bridge_up else 'app-closed'}) "
            f"[threshold={args.threshold:,}, window={args.min_idle}-{args.max_idle}m]"
        )
        for x in (t3_insp[:12] + nat_insp[:12]):
            tag = "ELIGIBLE" if x.get("eligible") else f"skip:{x.get('skip')}"
            print(f"  [{x['target']:10s}][{tag:30s}] tok={x.get('used_tokens', 0):7,d} idle={str(x.get('idle_min', '-')):>5s}m | {x['thread_id'][:12]} | {x['title']}")
        return 0

    now = datetime.datetime.now(datetime.timezone.utc).timestamp()
    dirty = False
    for x in t3_elig:
        tid = x["thread_id"]
        rc, out = dispatch_compact(tid)
        print(f"agy-idle-compactor [t3]: /compact -> {tid} ({x['used_tokens']:,} tok, idle {x['idle_min']}m) rc={rc} {out[:160]}", flush=True)
        if rc == 0:
            state[tid] = {"run_id": x["run_id"], "ts": now, "used_tokens": x["used_tokens"]}
            dirty = True
    if not args.no_native_agy:
        for x in nat_elig:
            cid = x["thread_id"]
            rc, out = dispatch_native_compact(cid, used_tokens=x["used_tokens"])
            print(f"agy-idle-compactor [native-agy]: handoff-compact -> {cid} ({x['used_tokens']:,} tok, idle {x['idle_min']}m) rc={rc} {out[:200]}", flush=True)
            if rc == 0:
                # Reload state updated by compact_native_conversation so we keep `compacted_into`
                state = _load_state()
                state.setdefault(x["dedup_key"], {}).update({"step_count": x["step_count"], "ts": now, "used_tokens": x["used_tokens"]})
                dirty = True
    if dirty:
        _save_state(state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
