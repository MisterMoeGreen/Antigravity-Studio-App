# Module 02: ACP & CLI Optimizations (Retiring Legacy Workarounds)

## 1. Executive Summary & Architectural Goal

Because Antigravity Studio `v1.10.0` raises its engine floor to **`agy >= 1.6.6`**, the backend (`agy-ui/server.py`) can retire large blocks of fragile workaround code originally written for `agy 1.4.x`–`1.5.1`:
1. **Zero-restart per-session workspace switching** (`1.5.13` + `1.6.1`) — retire daemon recycling and binary protobuf patching.
2. **Native shell auth subcommands** (`agy login --no-browser`, `agy login --status`, `agy logout`, `1.5.28` + `1.6.7`) — retire ~260 lines of fragile TUI PTY scraping.
3. **Native ACP `session/fork` & per-turn forking** (`1.5.12`, `1.5.23`, `1.5.28`) — retire manual SQLite online backup + `shutil.copytree(brain)`.
4. **Native quota & live context telemetry** (`agy usage --json`, ACP `/usage`, ACP context usage notifications, `1.5.8`, `1.5.22`, `1.5.31`, `1.6.5`) — retire `agy -p /usage` subprocess turns and hardcoded context limits.
5. **Native conversation compaction & cleanup** (`agy conversations list/compact/clean`, `1.5.19`, `1.5.20`, optional `1.6.7` filters) — mitigate `1.5.15`'s removal of the 500-conversation cap.
6. **Streamlined background-task tracking** (`1.5.10`, `1.5.15`, `1.5.28`) — reduce `/proc` polling overhead while keeping explicit user-stop control.

> **Architectural Decision (from User Interview Q5):** AgyStudio **stays on single-process `agy acp`** rather than migrating to `agy server` + `ConversationService`. This preserves single-daemon RAM efficiency on Android, supports all auth modes (`OAuth`, `GEMINI_API_KEY`, `AGY_ADC_AUTH`), and avoids running two Go language-server processes simultaneously.

---

## 2. Before vs After Architecture

```mermaid
flowchart LR
    subgraph Legacy ["v1.9.5 (Baseline agy 1.5.1)"]
        L1["Workspace switch -> kill & restart\nagy acp + patch protobuf blobs"]
        L2["Login -> PTY scrape color scheme,\nToS, and login method menu"]
        L3["Branch -> sqlite3.backup() +\nshutil.copytree(brain)"]
        L4["Quota -> agy -p /usage turn\nContext -> scan transcript.jsonl"]
        L5["Storage -> custom orphan sweep\n(no DB compaction)"]
    end

    subgraph Optimized ["v1.10.0 (Baseline agy >= 1.6.6)"]
        O1["session/new & session/resume\nwith explicit cwd (parallel workspaces!)"]
        O2["agy login --no-browser /\nagy login --status / agy logout"]
        O3["ACP session/fork (+ messageId\nfor per-turn branch)"]
        O4["agy usage --json + ACP /usage\n+ live ACP context notifications"]
        O5["agy conversations compact &\nclean (guarded by active/pin/star)"]
    end

    L1 --> O1
    L2 --> O2
    L3 --> O3
    L4 --> O4
    L5 --> O5
```

---

## 3. Detailed Optimization Specifications

### 3.1 Zero-Restart Per-Session Workspace Switching (`agy 1.5.13` + `1.6.1`)

#### 3.1.1 Legacy Workaround Being Retired
- `sync_acp_cwd()` (`server.py:7351-7369`) kills and restarts the entire `agy acp` daemon whenever the user switches workspaces (deferred if another session is busy).
- `update_conversation_workspace()` (`server.py:5926-5982`) rewrites raw protobuf blobs (`patch_trajectory_metadata_blob`, `patch_executor_metadata`, `patch_raw_summary_workspace` at `server.py:467-535`) inside `conversations/<cid>.db` and `conversation_summaries.db`.

#### 3.1.2 New `agy >= 1.6.6` Protocol Flow
1. **`session/new` (`server.py:8500` & fallback `server.py:8565`):** Pass `"cwd": str(ws_candidate)` alongside `"workspaceUris": [ws_uri]` at both call sites.
2. **`session/resume` (`server.py:8555`):** Already passes `"cwd"`; keep `"cwd": str(ws_candidate)` and `"workspaceUris": [ws_uri]`.
3. **`session/load` (`server.py:8561`):** Pass `"cwd": str(ws_candidate)`. Verify in Phase 0 whether `session/load` requires `"mcpServers"` and confirm passing `"mcpServers": []` does **not** disable user-configured MCP servers before including it.
4. **In-session workspace change (`update_config` at `server.py:13996-14002` AND `user_prompt` at `server.py:13471-13475`):**
   - Save updated path to `app_settings.json["session_workspaces"][cid]` (under `APP_SETTINGS_LOCK` + atomic write).
   - Whenever a session's workspace changes and it is loaded in `_acp_sessions`, call `close_acp_session(cid)` (`session/close` on that single session, NOT daemon restart) when idle so the next turn calls `session/resume` with the new `cwd` (`agy 1.6.1` fixed shell commands executing in the old directory after `session/load`/`resume` with a new `cwd`).
   - If the session is currently running, queue the workspace change and apply on next turn without disturbing other running sessions.
5. **Retire protobuf patching:**
   - Remove active calls to `patch_executor_metadata()` and `patch_trajectory_metadata_blob()` in the normal `>= 1.6.6` flow; gate legacy helpers behind deprecation or delete after Phase 0 confirms `run_command` `pwd` follows `session/resume` `cwd` reliably across two concurrent sessions in different directories.
   - Keep `app_settings.json["session_workspaces"]` as the app-side override for display/fallback.

---

### 3.2 Native Authentication Subcommands (`agy login` / `agy logout`, `agy 1.5.28` + `1.6.7`)

#### 3.2.1 Legacy Workaround Being Retired
`trigger_in_app_login()` (`server.py:9133-9392`) launches interactive `agy` inside a PTY and scrapes ANSI output for `"Choose your color scheme"`, `"Terms of Service"`, `"[Done]"`, and `"Select login method"`, sending blind `\r\n` and `\t\t\r\n` sequences. Changes to onboarding screens (e.g. `1.6.2` telemetry checkbox, `1.6.5` `Signing in...` spinner) easily break this state machine.

#### 3.2.2 New `agy login --no-browser` Flow
1. **Launch:** Spawn `[AGY_BIN, "login", "--no-browser"]` with `_clean_glibc_env({"TERM": "xterm-256color"})`. Verify in Phase 0 whether plain pipes suffice or a lightweight PTY (`pty.openpty()`) is required (e.g., if `isatty` is checked for code entry), and confirm `HOME` (plus `XDG_CONFIG_HOME` if needed) fully isolates the token write path.
2. **Isolated `HOME` on re-auth / account switch (`ARCH-V110-05`):**
   - If signing in while a valid token already exists (`standalone=True` or `real_token_file.exists()`), create `temp_home = tempfile.mkdtemp(prefix="agy_auth_", dir=str(TMP_DIR))` on internal ext4 (`0o700`, never FUSE).
   - Set `env["HOME"] = temp_home` and target `temp_home/.gemini/antigravity-cli/antigravity-oauth-token`.
   - On cancellation, timeout (120s watchdog), or invalid code, existing user credentials remain completely untouched.
3. **URL capture & strict validation:**
   - Parse the printed `https://accounts.google.com/o/oauth2/auth?...` URL (strip ANSI escapes and wrapped whitespace per `1.6.5`).
   - Validate scheme (`https://`), host (`accounts.google.com`), path (`/o/oauth2/auth`), and reject embedded credentials or control chars before broadcasting `auth_url` / `open_external_url` (opened natively via `AndroidApp.openUrl()` Custom Tabs, `SYS-07`).
4. **Code submission & atomic promotion:**
   - Write sanitized authorization code (`\n` stripped per `1.6.5`, CRLF/LF matching Phase 0 fixture) to stdin/PTY.
   - Wait for process exit code `0` and verify non-empty valid JSON token (`_is_valid_oauth_payload_dict`).
   - Atomically write token to real `GEMINI_DIR / "antigravity-oauth-token"` (`0o600` via `atomic_write_secure`), sync to `KeystoreVault` (`sync_google_oauth_to_keystore(force=True)`), zero-fill/delete `temp_home` in `finally:`, and recycle `agy acp` so the daemon picks up fresh credentials.
5. **Status check (`agy login --status`) & non-OAuth bypass (`GEMINI_API_KEY` / `AGY_ADC_AUTH`):**
   - Use `agy login --status` (exit `0` signed in, `1` signed out) for explicit account-status refreshes (e.g., Settings → Account open), while keeping fast local `is_oauth_token_valid()` for hot-path turn gating to avoid spawning a subprocess per message.
   - Update `execute_turn()` auth gating (`server.py:8458`) to allow turns when **either** `is_oauth_token_valid()` is true **or** an explicit `GEMINI_API_KEY` (in API Keys store/env) or `AGY_ADC_AUTH` is active, matching the stated multi-auth support without triggering false OAuth overlays.
6. **Logout (`logout_google_account()`, `server.py:9393-9431`):**
   - Invoke `agy logout` (best-effort, 5s timeout; verify any extra files cleared in Phase 0) in addition to zero-fill wipe of `antigravity-oauth-token`, `KeystoreVault` deletion of `OAUTH_VAULT_KEY`, and stopping the ACP daemon.

---

### 3.3 Native ACP `session/fork` & Per-Turn Fork Backend (`agy 1.5.12`, `1.5.23`, `1.5.28`)

#### 3.3.1 Legacy Workaround Being Retired
`branch_conversation()` (`server.py:6235-6368`) executes raw `sqlite3.Connection.backup()` on `conversations/<cid>.db`, copies the entire `brain/<cid>` folder (which can be huge if `scratch/` holds cloned repos or builds), clones `.pbtxt`, and manually inserts into `conversation_summaries`.

#### 3.3.2 New ACP `session/fork` Integration
1. **Capability negotiation (`server.py:7334-7339`):**
   Add `"fork": {}` inside `initialize` `params.capabilities.sessionCapabilities`.
   Read `init_res.get("agentCapabilities", {}).get("sessionCapabilities", {})` and record `self._acp_supports_fork`.
2. **Step-keyed `messageId` capture (`agy 1.5.28`):**
   - In `_demux_json_event()` for `agent_message_chunk` and `agent_thought_chunk` (`server.py:9547-9590`), capture `update.get("messageId")` if present.
   - Store the latest `message_id` on `ctx.active_snapshot` and include `"message_id"` in `agent_token`, `agent_thought`, and `turn_complete` WebSocket payloads so the UI binds `data-message-id` to each assistant bubble (Spec 03 Feature 3).
3. **Fork RPC contract (verify exact `_meta` wire key in Phase 0 fixture):**
   - **Full-session fork (`/branch` / drawer branch):**
     ```json
     {
       "method": "session/fork",
       "params": {
         "sessionId": "<orig_cid>",
         "cwd": "<workspace_path>"
       }
     }
     ```
   - **Per-turn fork (`"Fork from here"` bubble button):**
     ```json
     {
       "method": "session/fork",
       "params": {
         "sessionId": "<orig_cid>",
         "cwd": "<workspace_path>",
         "_meta": {
           "jetbrains": {
             "air": {
               "fork": {
                 "messageId": "<step_message_id>"
               }
             }
           }
         }
       }
     }
     ```
4. **Error handling, metadata propagation & registration:**
   - On `-32002` (session not loaded in daemon), call `session/resume` first and retry `session/fork` once.
   - On `-32602` (unknown/malformed `messageId`), return a clear `Fork Error` toast without crashing or falling back to corrupted state.
   - Register the returned `new_cid = res["sessionId"]` directly in `_acp_sessions` and `_acp_session_to_cid` (already active in daemon with zero history replay per `1.5.23`).
   - Propagate `app_settings["session_workspaces"][orig_cid]` (if set) to `new_cid` so the forked branch inherits the parent's workspace override rather than reverting to default workspace.
   - Verify in Phase 0 whether `session/fork` writes `conversation_summaries.db` immediately or lazily on first turn; if lazy, synthesize/cache a transient summary entry so `rename_conversation(new_cid, branch_name)` and drawer `session_list` display the newly forked branch immediately.
   - Optionally call `rename_conversation(new_cid, branch_name)` for user-supplied titles.
   - Preserve `branch_conversation()` SQLite fallback **only** if `_acp_supports_fork` is unexpectedly `False`, logging a warning.
   - Benefit (`1.5.12`): ACP fork avoids copying large `scratch/` artifact folders, dropping multi-second/minute forks to sub-second latency.

---

### 3.4 Native Quota Telemetry & Live Context Window Stream (`agy 1.5.8`, `1.5.22`, `1.5.31`, `1.6.5`)

#### 3.4.1 Structured Quota Polling (`agy usage --json`)
Replace `agy -p /usage` in `get_subscription_quotas()` (`server.py:11272-11313`) with `[AGY_BIN, "usage", "--json"]`:
- Verified live JSON structure (from installed engine test):
  ```json
  {
    "status": "SUCCESS",
    "command": {
      "name": "usage",
      "data": {
        "description": "...",
        "groups": [
          {
            "name": "Gemini Models",
            "description": "Models within this group: ...",
            "buckets": [
              {
                "id": "gemini-weekly",
                "name": "Weekly Limit Remaining",
                "window": "weekly",
                "remaining_fraction": 0.9886,
                "reset_time": "2027-01-05T13:16:22Z"
              },
              {
                "id": "gemini-5h",
                "name": "Five Hour Limit Remaining",
                "window": "5h",
                "remaining_fraction": 0.9599,
                "reset_time": "2026-12-31T15:33:34Z"
              }
            ]
          }
        ]
      }
    }
  }
  ```
- Keep 45s cache TTL (`self._cached_quotas`) plus normalized fields (`id`, `group_name`, `group_description`, `window`, `remaining_fraction`, `remaining_pct`, `reset_time`, `models_hint`). Update all existing callers of `get_subscription_quotas()` (including `/usage` / `/quota` fallback rendering at `server.py:14630-14638` and UI consumers) simultaneously so legacy `family`/`period`/`remaining`/`resets` keys do not trigger `KeyError` regressions.
- Handle non-zero exit / unauthenticated / `GEMINI_API_KEY` gracefully (`quotas_available: false`, zero error spam).
- **Zero headless session creation** (avoids `1.6.6` `-p` auth exits and `1.6.4` headless tracking).

#### 3.4.2 Native ACP `/usage` (`agy 1.5.31`)
When the user runs `/usage` in an active, **idle** ACP chat session (`not ctx.turn_lock.locked()`), send bare `"/usage"` via `session/prompt` (when advertised in `available_commands_update`), returning live session context, cumulative tokens (including resumed/forked history), and refreshed account quota with zero subprocess spawn. Fall back to `agy usage --json` + cached `ctx.context_*` whenever no session is active or the session is currently mid-turn.

#### 3.4.3 Live Context Window Updates (`agy 1.5.8`)
- Consume ACP context-window usage update notifications in `_demux_json_event()` (verify exact `sessionUpdate` name and fields in Phase 0 fixture — e.g. `usage_update` or `used`/`size` fields).
- Store `ctx.context_used_tokens`, `ctx.context_limit_tokens`, `ctx.context_used_pct` on `SessionExecutionContext` (never hardcoding `1_000_000` / `200_000` / `128_000` when ACP provides the authoritative ceiling aligned to auto-compaction per `1.5.30`).
- Broadcast `{"type": "context_usage", "conversation_id": cid, "used_tokens": ..., "limit_tokens": ..., "used_pct": ...}` to drive Spec 03 Feature 7's header/composer pill and `/context`.

---

### 3.5 Native Conversation Compaction, Pre-Compact Backup Expiry & Unbounded Storage Control (`agy 1.5.15`, `1.5.19`, `1.5.20`, `1.6.7`)

#### 3.5.1 Why Critical on `>= 1.5.15`
`agy 1.5.15` removed automatic pruning of older conversations beyond 500, so phone storage grows unbounded (`conversations/*.db` + `brain/<cid>/` easily exceeding 1+ GB across ~50–60 sessions) unless actively compacted, expired, and bounded. Moreover, `agy conversations compact --yes` saves full pre-compact originals in `~/.gemini/antigravity-cli/conversations_precompact/` indefinitely until explicitly deleted — so running auto-compaction *without* expiring old backups would actually **increase** total disk usage instead of reclaiming space.

#### 3.5.2 CLI Integration & Automated Storage Control in **Settings → Storage & Cleanup** (`server.py:3978-4550`)
Guard all operations under `STORAGE_CLEANUP_LOCK` and pass active session IDs + pinned/starred IDs (`conversation_org` from Spec 03 Feature 5) as exclusions (`ARCH-V110-06`).

1. **Full disk inventory & separate storage breakdown (`agy conversations list --limit 0 --sort size`):**
   - Run via `asyncio.create_subprocess_exec` with `_clean_glibc_env()` and 10s timeout.
   - Note: `agy conversations list/compact/clean` do not advertise `--json` in `1.5.26`; capture exact `repr(stdout)` on `1.6.6`/`1.6.7` in Phase 0 (`ARGON-09`) before implementing output parsers (using `--json` if added in `1.6.6+`, otherwise parsing exact table format supplemented by `conversation_summaries.db` + `CONVERSATIONS_DIR` file stats).
   - Expose separate telemetry in `get_storage_status_sync()` and **Settings → Storage & Cleanup** for: `conversations/*.db`, `conversations_precompact/` backups, `brain/` artifacts/logs, and `uploads/`, plus per-conversation DB size.
2. **Idle DB compaction & automatic pre-compact backup expiry (`agy conversations compact`):**
   - Preview: `agy conversations compact --dry-run` (returns reclaimable estimate).
   - Execute: `agy conversations compact --yes` (skips active sessions and `<10m` modified chats; keeps originals in `conversations_precompact/` as backups for safety).
   - Manual controls: **Compact Conversation DBs**, **Restore Backup (`--undo <id>`)**, **Delete Compaction Backups (`--delete-backups --yes`)**.
   - **Auto-Compact + Backup Expiry (Default ON, zero history loss):** Inside the 6-hour idle-gated automated cleanup loop (when `not orchestrator.is_running`), run `agy conversations compact --yes` **and** automatically expire pre-compact backups in `conversations_precompact/` older than **7 days** (via `agy conversations compact --delete-backups --yes <aged_ids>` or safe aged-file deletion), ensuring compaction genuinely shrinks storage on disk.
3. **Ghost / empty-stub sweeping inside `run_storage_cleanup_sync()`:**
   - Extend `run_storage_cleanup_sync()` (`server.py:4262-4278`) to sweep stale empty `brain/<cid>` stub directories (missing `.db` and missing `transcript.jsonl`) and aged (`>= 10m`) zero-step zero-time `.db` shells + their dead `conversation_summaries.db` rows (Spec 01 `§3.6`), rather than skipping them whenever a stale summary row still exists.
4. **Configurable Auto-Retention Policy & Storage Pressure Warning (`app_settings.json["storage_retention"]`):**
   - Because `agy >= 1.5.15` no longer auto-prunes old conversations at 500, add a **Conversation Retention** section in **Settings → Storage & Cleanup** (saved under `APP_SETTINGS_LOCK`):
     - **Auto-Compact Idle DBs** toggle (default **ON**, + 7-day pre-compact backup expiry).
     - **Auto-Clean Old Conversations** selector (default **Off** for user safety; options: `Off`, `Older than 30d`, `Older than 60d`, `Older than 90d`) paired with **"Always keep at least N recent"** (default `50`). When enabled, runs inside the 6-hour idle loop using the **same explicit-ID guard** below (never touching active, pinned, starred, or `<10m` modified chats).
     - **Storage Pressure Banner:** Display a compact non-intrusive warning in Settings / Storage when `conversations + conversations_precompact + brain + uploads` exceeds `1.5 GB`, offering 1-tap **Compact Now** or **Review Old Chats**.
5. **Subagent-aware manual retention cleanup (`agy conversations clean` — Explicit-ID Guard):**
   - **CRITICAL (`ARCH-V110-06`):** `agy conversations clean` accepts `[flags] [id...]` and has **NO `--exclude` flag**. Furthermore, AgyStudio stores Pin/Star metadata in `app_settings.json["conversation_org"]` (Spec 03 Feature 5), which `agy`'s own DB guards cannot read even on `1.6.7+`.
   - Therefore, **on both `1.6.6` and `1.6.7+`**, **NEVER** run `agy conversations clean --older-than ... --yes` blindly!
   - Instead: (1) resolve candidate IDs via `agy conversations clean --dry-run <user_criteria>` (or DB/disk filter), (2) subtract all active `_sessions`, `conversation_org.pinned`, `conversation_org.starred`, and any conversation modified within the last 10 minutes inside `server.py`, (3) present the exact vetted preview list to the user, and (4) upon confirmation, invoke `agy conversations clean --yes <id1> <id2> ...` in bounded chunks (e.g., `<= 50` IDs per call to stay far below `ARG_MAX`).
   - **Conditional `1.6.7` support:** detect installed engine version via `get_engine_status()`; if `>= 1.6.7`, expose optional `--hidden` (workflow workers) and `--agent` filters during candidate discovery (`--dry-run`), while still enforcing the explicit-ID exclusion filter in `server.py` before passing IDs to `--yes`.
   - Keep existing Gradle, npm, APK, log, duplicate MCP binary, and WAL pruning logic in `run_storage_cleanup_sync()`.

---

### 3.6 Streamlined Background Task & Subagent Tracking (`agy 1.5.10`, `1.5.15`, `1.5.28`)

- **Rely on ACP turn lifecycle (`1.5.15`):** Non-daemon background tasks keep `session/prompt` open until completion, while daemon tasks (e.g. dev servers) return promptly. Remove redundant auto-feedback turn queueing (`_schedule_background_feedback()`) when ACP itself delivers the completion inside the active turn or as an immediate wake-up (`1.5.10`).
- **Native cancel/close cleanup (`1.5.10`):** `session/cancel` and `session/close` stop child subagents and tasks natively. Keep targeted PID teardown in `stop_background_task()` strictly for explicit user taps on the "Stop task" button.
- **No auto-resume race (`1.5.28`):** ACP no longer resumes unrelated interrupted sessions at daemon startup; drop defensive startup suppression checks once confirmed in Phase 0.
- **Reduced `/proc` polling (preserving idle daemon tracking):** Throttle `_bg_task_watcher_loop()` from `1.0s` unconditional scanning to `2.5s` whenever **either** any session is running (`ctx.is_running`) **OR** `self.active_background_tasks` is non-empty (so long-lived `IsDaemon=True` processes like dev servers stay monitored after a turn finishes). Enter low-power idle sleep (e.g. `10s` or event wait) only when both no sessions are running and no background/daemon tasks are active.

---

## 4. Security & Performance Considerations

- **Subprocess safety:** Pass argument lists to `create_subprocess_exec` (never `shell=True`), strip `LD_PRELOAD` via `_clean_glibc_env()`, scrub internal tokens (`AGY_AUTH_TOKEN`, `AGY_MASTER_KEY`, `AGY_VAULT_PORT`), and enforce strict timeouts (`5s`–`30s`).
- **Temp auth HOME (`ARCH-V110-05`):** Always create on internal ext4 (`TMP_DIR`), mode `0o700`, and zero-fill/remove in `finally:`.
- **Single-process RAM budget:** Eliminating daemon restarts and avoiding `agy server` keeps Go runtime RSS bounded (`GOMAXPROCS=4` default in `agy >= 1.5.28`).
- **Storage lock (`ARCH-V110-06`):** All `agy conversations compact/clean` runs acquire `STORAGE_CLEANUP_LOCK` and abort if any target conversation is active in `_sessions`.

---

## 5. Acceptance Criteria

- [x] **AC-2.1:** Two concurrent sessions in different workspace directories run simultaneously inside a single `agy acp` PID without restarting the daemon or corrupting `pwd`.
- [x] **AC-2.2:** Switching an idle session's workspace (via Workspace Bar `update_config` or `user_prompt`) calls `close_acp_session(cid)` and executes tools in the new workspace via `session/resume` `cwd` with zero protobuf patching on `>= 1.6.6` (including fallback `session/new`).
- [x] **AC-2.3:** `agy login --no-browser` completes first-time login and re-auth in isolated `TMP_DIR` without scraping TUI menus; cancelling re-auth leaves the existing token intact; `GEMINI_API_KEY` / `AGY_ADC_AUTH` bypasses OAuth gating cleanly when configured.
- [x] **AC-2.4:** `logout_google_account()` invokes `agy logout`, zero-fills the token file, clears `KeystoreVault`, and stops the ACP daemon.
- [x] **AC-2.5:** `/branch` and per-turn fork call ACP `session/fork` without running `sqlite3.backup()` or `shutil.copytree(brain)`, propagate `session_workspaces[orig_cid]`, display immediately in the drawer, retry `-32002` after `session/resume`, and report `-32602` cleanly.
- [x] **AC-2.6:** `get_subscription_quotas()` uses `agy usage --json` (zero `-p /usage` calls) with all `/usage`/`/quota` consumers migrated to the new schema; live context updates flow from ACP into `context_usage` events without scanning `transcript.jsonl`; busy turns fall back cleanly on `/usage`.
- [x] **AC-2.7:** **Settings → Storage & Cleanup** surfaces separate breakdowns for `conversations/`, `conversations_precompact/` (when non-zero), `brain/`, and `uploads/`, exposes per-conversation Disk Inventory (`agy conversations list --limit 0 --sort size`), expires leftover `>7d` pre-compact backups and sweeps empty ghost/stub sessions in the idle loop, provides an optional **Auto-Delete Old Conversations** toggle + custom days (`1–365`, 5-min edit grace window) + `1.5 GB` pressure warning, and runs explicit-ID guarded `clean` (filtering out active, pinned, starred, and `<10m` modified sessions in `server.py` before passing chunked IDs to `--yes`).
- [x] **AC-2.8:** `_bg_task_watcher_loop()` throttles cleanly while continuing to monitor active `IsDaemon=True` tasks when turns are idle, and `python3 scripts/verify_architectural_invariants.py` passes with zero errors.

---

## 6. Manual Verification & Regression Test Cases (Post-Implementation)

> All test cases below are designed for direct touch-UI execution inside Antigravity Studio on Android (no terminal required).

### 6.1 Optimization Verification Tests

- [x] **MT-2.1 — Parallel Concurrent Sessions in Two Different Workspaces** *(PASSED — 2026-12-31)*
  - **Steps:** Create Session A in Workspace 1 (e.g., `~/workspace`) and start a 15–20 second task (e.g., ask the agent to check `pwd` and run a brief analysis). While Session A is still running, switch to Session B in Workspace 2 (e.g., `/storage/emulated/0/Documents/AgyStudio`) and ask `"What is my current working directory via run_command pwd?"`.
  - **Expected:** Session A is **not** interrupted or restarted; Session B responds promptly with Workspace 2's exact `pwd`, while Session A completes in Workspace 1.

- [x] **MT-2.2 — Idle Session Workspace Switch Without Daemon Restart** *(PASSED — 2026-12-31)*
  - **Steps:** In an existing idle session in Workspace 1, tap the **Workspace Bar**, switch to Workspace 2, and ask the agent to run `pwd`. Force-close and reopen the app and check the Workspace Bar for that session.
  - **Expected:** `pwd` immediately reports Workspace 2 (not the old directory), switching feels instant (no daemon restart delay), and the updated workspace persists after restart.

- [x] **MT-2.3 — Native Google Sign-In (`agy login --no-browser`) & Safe Cancelled Re-Auth** *(PASSED — 2026-12-31)*
  - **Steps:**
    1. While already signed in, open **Settings [⚙] → Account** (or run `/login`), tap **Re-Sign In with Google**, wait for the Google OAuth Chrome Custom Tab to open, then **close/cancel** it without completing sign-in and return to the app. Send a chat prompt.
    2. Repeat sign-in to completion: copy the authorization code from Chrome Custom Tab, paste it into the app's auth prompt, and submit.
  - **Expected:**
    1. Cancelling re-auth leaves the existing login completely intact — the follow-up chat prompt succeeds immediately.
    2. Completing sign-in succeeds cleanly without TUI/color-scheme errors, refreshes models, and persists across app restarts.

- [x] **MT-2.4 — Google Sign-Out (`agy logout`)** *(PASSED — 2026-12-31)*
  - **Steps:** Open **Settings [⚙] → Account** and tap **Sign Out**. Attempt to send a chat prompt, then sign back in.
  - **Expected:** Sign-out clears account status cleanly; sending a prompt triggers the sign-in overlay (rather than silently using stale credentials); signing back in automatically retries the pending prompt.

- [x] **MT-2.5 — Native ACP Full-Session Fork (`/branch` & Drawer Branch)** *(PASSED — 2026-12-31)*
  - **Steps:** Open a conversation with several turns (ideally one with artifacts/files in its brain folder). Run `/branch` (and also test Drawer → `⋮` → **Branch** on another session). Ask a follow-up question in the new branch, then switch back to the original session.
  - **Expected:** Fork completes in ~1 second (no long copy stall), switches directly to the new branch, retains full prior context and workspace, and new turns in the branch do **not** appear in the original session.

- [x] **MT-2.6 — Native Quota & Live Context Telemetry (`/usage`, `/quota`, `/context`)** *(PASSED — 2026-12-31)*
  - **Steps:** Inside an active chat session, send `/usage`, `/quota`, and `/context`. Also test `/quota` on a fresh draft (no active session).
  - **Expected:** Responses return quickly with accurate context window utilization (matching the active model's real ceiling) and per-group `5h` / `Weekly` quota percentages and reset times. No stray headless sessions appear in the drawer afterward.

- [ ] **MT-2.7 — Storage & Cleanup: Per-Conversation Disk Inventory**
  - **Steps:** Open **Settings [⚙] → Storage & Cleanup** and tap **Load Inventory** (and then **Refresh**).
  - **Expected:** Displays total conversation count/size and per-conversation DB + total disk sizes sorted by size, marking active/recent/protected chats with protection badges cleanly without freezing the UI.

- [ ] **MT-2.8 — Storage & Cleanup: Optional Auto-Delete Old Conversations & Persistence**
  - **Steps:** In **Settings [⚙] → Storage & Cleanup**, verify **Auto-Delete Old Conversations** is **Off** by default and the days input is hidden. Toggle it **On**, change the threshold (e.g., `30` → `60` days), force-close and reopen the app, then return to **Settings [⚙] → Storage & Cleanup** (and toggle back Off if desired).
  - **Expected:** Toggling On reveals the days input (`1–365`) without immediately deleting chats during the 5-minute edit grace window; the enabled state and custom day count persist reliably across restarts; background auto-delete excludes active, pinned, starred, and `<10m` modified conversations via explicit IDs.

- [ ] **MT-2.9 — Storage Breakdown & Pressure Warning Visibility**
  - **Steps:** Open **Settings [⚙] → Storage & Cleanup** and inspect the **Storage Breakdown** rows.
  - **Expected:** Separate MB totals are shown for **Conversations DBs**, **Brain & Artifacts**, **Uploads**, and **Logs & MCP Binaries** (plus **Pre-Compact Backups** whenever >0 MB); if conversation data exceeds `1.5 GB`, both the Settings Menu `HIGH` badge and the **Storage Pressure Warning** banner appear with a working **Configure Auto-Delete** scroll button.

### 6.2 Manual Regression Tests

- [ ] **REG-2.1 — Background Long-Running & Daemon Tasks + Stop Button**
  - **Steps:** Ask the agent to start a short background command (e.g., 10s sleep/echo) and verify completion notification arrives automatically. Next, ask it to start a local dummy HTTP daemon (`python3 -m http.server 0` with `IsDaemon=True`), wait for the turn to finish, verify the background task indicator stays visible while idle, and tap **Stop** on the task.
  - **Expected:** Non-daemon task completes cleanly inside the turn lifecycle; daemon task stays tracked even while idle and terminates cleanly when **Stop** is tapped.

- [ ] **REG-2.2 — Pending Prompt + Attachment Retry After Auth Expiry**
  - **Steps:** Sign out, attach an image + type a prompt, tap Send to trigger the auth overlay, complete sign-in.
  - **Expected:** After sign-in completes, the pending prompt **and** its attachment automatically retry and succeed without losing the file.

- [ ] **REG-2.3 — Existing Storage Cleanup Categories Still Function**
  - **Steps:** In **Settings [⚙] → Storage & Cleanup**, run standard storage cleanup (caches/logs/WAL) while idle.
  - **Expected:** Storage breakdown updates accurately; installed Alpine packages (`apk`), SSH keys, API keys, and active conversations remain unaffected.

- [ ] **REG-2.4 — Session Resume & History Loading After Force-Stop**
  - **Steps:** Force-stop Antigravity Studio from Android Recents, relaunch, open a previous conversation, and send a follow-up referencing an earlier message.
  - **Expected:** History loads intact and the agent remembers prior context cleanly via `session/resume`.
