#!/usr/bin/env python3
"""Hot-cache auto-compaction & broken-cache alarm hook for Antigravity (PreInvocation).

Reads only the tail (last 128 KB) of `transcriptPath` (<2 ms, lock-free) once per user
invocation — never mid-turn — so it never disturbs hot prompt-cache prefixes.

Fires (deduped per conversation so it never spams):
  1. Context budget nudge at 350k / 450k / 550k tokens while cache is HOT
     (aligned with 350k auto-compact policy; avoids premature compactions).
  2. Broken-cache alarm on >=2 consecutive `cache_read_tokens == 0` calls (with
     `input_tokens >= 25k`) OR rolling last-8-call cache hit < 75%.
  3. Idle-cliff advisory when resuming a >=200k thread after >=35 min idle
     (empirical Gemini 4 Neon eviction cliff: 76% hot @ 20-35m -> 43% hot @ 35-50m).
"""
from __future__ import annotations

import datetime
import json
import os
import sys
from pathlib import Path
from typing import Any

STATE_PATH = Path.home() / ".cache/agy-cache-guard/state.json"
THRESHOLDS = (350_000, 450_000, 550_000)
TAIL_BYTES = 131_072


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def _save_state(state: dict[str, Any]) -> None:
    try:
        # Keep only the 200 most recent conversations to bound state file size.
        if len(state) > 200:
            keys = sorted(state, key=lambda k: state[k].get("ts", 0))[-200:]
            state = {k: state[k] for k in keys}
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, STATE_PATH)
    except OSError:
        pass


def _read_recent_usage(transcript_path: str) -> list[dict[str, Any]]:
    p = Path(transcript_path)
    if not p.is_file():
        return []
    try:
        size = p.stat().st_size
        with p.open("rb") as f:
            if size > TAIL_BYTES:
                f.seek(size - TAIL_BYTES)
                f.readline()  # drop partial line
            raw = f.read().decode("utf-8", errors="replace")
    except OSError:
        return []

    rows: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if '"input_tokens"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        inp = obj.get("input_tokens")
        if not isinstance(inp, (int, float)):
            continue
        cr = obj.get("cache_read_tokens") or 0
        outp = obj.get("output_tokens") or 0
        ts_s = obj.get("created_at") or ""
        ts = 0.0
        if ts_s:
            try:
                ts = datetime.datetime.fromisoformat(ts_s.replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
        rows.append({
            "in": int(inp),
            "cr": int(cr),
            "out": int(outp),
            "tot": int(inp) + int(cr),
            "ts": ts,
            "model": str(obj.get("model") or ""),
        })
    return rows


def evaluate(payload: dict[str, Any], now_ts: float | None = None) -> dict[str, Any]:
    cid = str(payload.get("conversationId") or "")
    tpath = str(payload.get("transcriptPath") or "")
    if not cid or not tpath:
        return {}

    rows = _read_recent_usage(tpath)
    if not rows:
        return {}

    now = now_ts if now_ts is not None else datetime.datetime.now(datetime.timezone.utc).timestamp()
    latest = rows[-1]
    ctx_tok = latest["tot"]
    state = _load_state()
    cstate = state.setdefault(cid, {"ts": now, "ctx_warned": 0, "cache_alarm_step": -999, "idle_warned_ts": 0})
    cstate["ts"] = now

    notes: list[str] = []
    user_notes: list[str] = []

    # 1. Context threshold nudge while cache is hot (350k / 450k / 550k)
    crossed = [t for t in THRESHOLDS if ctx_tok >= t and t > int(cstate.get("ctx_warned") or 0)]
    if crossed:
        lvl = max(crossed)
        cstate["ctx_warned"] = lvl
        est_turn = latest["cr"] * 0.15e-6 + max(latest["in"], 4000) * 3e-6
        msg = (
            f"[Cache-Guard] Context reached {ctx_tok // 1000}k tokens (~${est_turn:.3f}/turn). "
            f"Prompt cache is still hot — finish the current atomic step, then recommend `/compact` "
            f"or a clean handoff (breaks even in ~4 turns and saves ~3.5x on the next 50 turns)."
        )
        notes.append(msg)
        user_notes.append(
            f"**Cache-Guard:** Context is at **{ctx_tok // 1000}k** (~${est_turn:.3f}/turn). "
            f"Consider `/compact` after this step while cache is hot (~3.5× cheaper over the next 50 turns)."
        )

    # 2. Broken-cache alarm (>=2 consecutive cr=0 on >=25k inputs, OR rolling last-8 hit <75%)
    streak = 0
    for r in reversed(rows):
        if r["cr"] == 0 and r["in"] >= 25_000:
            streak += 1
        else:
            break
    win = rows[-8:]
    win_in = sum(r["in"] for r in win)
    win_cr = sum(r["cr"] for r in win)
    win_tot = win_in + win_cr
    hit_pct = (win_cr / win_tot * 100.0) if win_tot > 0 else 100.0
    n_calls = len(rows)

    broken = (streak >= 2) or (len(win) >= 6 and win_tot >= 150_000 and hit_pct < 75.0)
    if broken and (n_calls - int(cstate.get("cache_alarm_step") or 0)) >= 4:
        cstate["cache_alarm_step"] = n_calls
        msg = (
            f"[Cache-Guard ALARM] Prompt cache is NOT saving properly: "
            f"rolling {len(win)}-call hit rate = {hit_pct:.1f}% (consecutive cr=0 streak = {streak}, "
            f"latest in={latest['in']:,} cr={latest['cr']:,}). Avoid mutating prefix/model/tools and consider a fresh thread."
        )
        notes.append(msg)
        user_notes.append(
            f"**Cache-Guard ALARM:** Cache hit dropped to **{hit_pct:.1f}%** "
            f"(`cr=0` streak: {streak}, latest `{latest['in']:,}` uncached). Check for model switch or broken harness."
        )

    # 3. Idle-cliff advisory (resuming >=200k context after >=35 min idle)
    if latest["ts"] > 0 and ctx_tok >= 200_000:
        idle_min = (now - latest["ts"]) / 60.0
        if idle_min >= 35.0 and (now - float(cstate.get("idle_warned_ts") or 0)) >= 1800.0:
            cstate["idle_warned_ts"] = now
            msg = (
                f"[Cache-Guard] Resuming a {ctx_tok // 1000}k thread after {idle_min:.0f}m idle "
                f"(past Gemini 4 Neon's ~35m cache eviction cliff). Keep this turn concise and suggest `/compact` or a fresh thread."
            )
            notes.append(msg)
            user_notes.append(
                f"**Cache-Guard:** Thread was idle **{idle_min:.0f} min** at **{ctx_tok // 1000}k** "
                f"(past ~35m cache eviction cliff) — `/compact` or fresh thread saves a cold re-prefill."
            )

    _save_state(state)
    if not notes:
        return {}

    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "\n".join(notes),
                    "metadata": {"user_markdown": "\n\n".join(user_notes)},
                }
            }
        ]
    }


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        print("{}")
        return 0
    if not isinstance(payload, dict):
        print("{}")
        return 0
    out = evaluate(payload)
    print(json.dumps(out, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
