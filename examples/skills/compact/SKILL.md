---
name: compact
description: >-
  Real context compaction for Google Antigravity App. Distills the current
  conversation into a dense lossless continuation handoff, spawns a fresh
  ~2k-token continuation chat in the exact same project with full replmode L3
  transcript recall (`history_search`), tags the old chat `compacted`, and
  returns a clickable link to continue immediately.
---

# Real Compaction (`/compact`) for Antigravity App

Antigravity App does not have a built-in server-side `/compact` command.
When the user invokes `/compact` (or asks to compact/reset context), execute
this exact 3-step lossless handoff compaction:

1. **Synthesize a dense `<=700`-word continuation brief** (no filler, exact facts only) covering:
   - Primary goal & user constraints
   - Workspace/repo paths, current git branch & HEAD commit
   - Completed & verified work (cite test/build results)
   - Key architectural decisions & exact absolute file paths
   - Exact open items & immediate next step

2. **Write the brief & spawn the fresh ~2k-token continuation chat** in ONE `codemode_run` call (or `run_command` if MCP is unavailable):
   ```python
   # Use the current conversation ID from <user_information> / Conversation ID
   conv_id = "<CURRENT_CONVERSATION_ID>"
   handoff_path = f"/tmp/agy-compact-{conv_id[:8]}.md"
   write(handoff_path, handoff_markdown)
   rc, out = sh(f"replmode compact-agy {conv_id} --handoff-file {handoff_path}")
   print(out)
   ```
   *(Optional: also stash key structured state via `stash_set("handoff", {...})`.)*

3. **Reply in 2 lines** with the clickable link returned in `out["link"]`:
   > Compacted into a fresh ~2k-token chat (full history stays searchable via `history_search(conv_id="<old_id>")`):
   > Continue here: `[<Title> (Compacted)](conversation://<new_cid>)`
