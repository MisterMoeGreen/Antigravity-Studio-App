# Phase 0 Summary — `agy 1.6.7` VA39 Dry-Run & ARGON-09 Fixtures

- **Date:** 2026-12-31
- **Engine Tested:** `agy 1.6.7` (official Google manifest, `cli_linux_arm64.tar.gz`, 123,202,706 bytes, SHA-512 verified)
- **Raw / Patched Size:** 355,947,520 bytes (1:1 size preserved)
- **Staging:** Isolated internal ext4 (`/data/data/ai.agy.app/files/usr/tmp/agy_phase0_v110/`), wiped cleanly after capture; zero mutations to `usr/opt/agy/`, real `~/.gemini/antigravity-cli/`, or app source.

---

## 1. Fixture Files

- [01_va39_and_cli_help.json](file:///storage/emulated/0/Documents/AgyStudio/specs/v1.10.0/fixtures/01_va39_and_cli_help.json) — manifest, SHA-512, VA39 `patch_stats`, `--version`, and 17 `--help` outputs.
- [02_cli_subcommands.json](file:///storage/emulated/0/Documents/AgyStudio/specs/v1.10.0/fixtures/02_cli_subcommands.json) — `login`, `logout`, `usage --json`, `models`, and `plugin` probes.
- [03_acp_core_and_cwd.json](file:///storage/emulated/0/Documents/AgyStudio/specs/v1.10.0/fixtures/03_acp_core_and_cwd.json) — `initialize`, `session/new`, concurrent `ws_a`/`ws_b`, zero-restart `cwd` switch, `session/load`, `usage_update`, and ACP `/usage`.
- [04_acp_fork_and_history.json](file:///storage/emulated/0/Documents/AgyStudio/specs/v1.10.0/fixtures/04_acp_fork_and_history.json) — `transcript.jsonl`, SQLite schemas, per-turn & full `session/fork`, fork errors, and `conversations` CLI.
- [05_acp_features_and_media.json](file:///storage/emulated/0/Documents/AgyStudio/specs/v1.10.0/fixtures/05_acp_features_and_media.json) — `update_steps`, permission probes, multimodal blocks (image-only, audio, PDF blob vs URI-only), and subagent discovery/cancel.

---

## 2. Verified VA39 / Seccomp Patch Stats

- **`patch_ok`:** `true`
- **`--version`:** `rc=0`, `stdout='1.6.7\n'`, `stderr=''`
- **Counters (`1.6.7` vs device `1.5.26`):**
  - `ubfx`: `7` (was `8`)
  - `lsl`: `27` (was `22`)
  - `mask`: **`0`** (was `0` — do NOT assert `mask > 0`)
  - `mmap`: `3` (was `7`)
  - `words`: `7` (was `8`)
  - `fac`: `1` (was `1`)
- **Result:** All 5 required categories (`ubfx`, `lsl`, `mmap`, `words`, `fac`) matched; `ENGINE_COMPAT_EPOCH` can stay `1`.

---

## 3. Verified Wire Contracts

- **ACP `initialize` (`agentCapabilities`):**
  - `loadSession`: `true`
  - `promptCapabilities`: `{"image": true, "audio": true, "embeddedContext": true}` (`audio` is now **`true`**!)
  - `sessionCapabilities`: `resume`, `close`, `load`, `list`, `additionalDirectories`, `fork`
  - `mcpCapabilities`: `{"http": true}`
  - `_meta.antigravity`: `{"tier": true, "systemPrompt": {"append": true}, "autoReview": true, "turnUsage": true}`
  - Startup notifications after `initialize`: `[]` (no auto-resume race).
- **Zero-restart `cwd` & `session/load`:**
  - Concurrent `session/new` in `ws_a` and `ws_b` under a single PID (`17812`) ran `pwd` in each respective dir.
  - `session/close` + `session/resume` with new `cwd=ws_b` switched Session A's `pwd` to `ws_b` (`same_pid=True`).
  - `session/load` succeeded both **without** `mcpServers` and **with** `mcpServers: []` (prefer omitting `mcpServers` unless explicitly needed).
- **Live Context Updates (`usage_update`):**
  - Exact `sessionUpdate` key: `"usage_update"`
  - Fields: `used` (int), `size` (int, e.g. `1048576`), optional `_meta.antigravity.turnUsage` (`inputTokens`, `outputTokens`, `cachedReadTokens`, `cachedWriteTokens`, `thoughtTokens`, `totalTokens`).
  - `session/prompt` `result.usage` returns the same `turnUsage` keys.
- **Native ACP `/usage`:**
  - Advertised in `available_commands_update` as `"usage"`.
  - Sending `"/usage"` returns formatted markdown `agent_message_chunk` (no `messageId`) with Session Context/Total tokens and Account Quota.
- **ACP `session/fork` & persisted `messageId`:**
  - Live `agent_message_chunk` sends `"messageId": "step-1"`, `"step-3"`, etc.
  - `transcript.jsonl` has **no** separate `messageId` field — it maps 1:1 to `f"step-{entry['step_index']}"`.
  - Per-turn `_meta.jetbrains.air.fork.messageId: "step-1"` truncated Turn 2 (fork recalled `APPLE`, not `BANANA`).
  - Invalid `messageId` returned JSON-RPC **`-32602`**: `fork point message "..." is not a message of this agent`.
  - Calling `session/fork` on a closed session **succeeded directly** (no `-32002`).
  - **`conversation_summaries.db` visibility is LAZY:** `conversations/<new_cid>.db` exists immediately after `session/fork`, but the summary row is absent until a turn runs (Phase 2 must synthesize a transient summary entry).
- **`update_steps` vs ACP `plan`:**
  - `agy 1.6.7` emits `tool_call` / `tool_call_update` with `name: "update_steps"`, `kind: "other"`, `args: {"steps": [{"status": ..., "title": ...}]}` (no separate `sessionUpdate: "plan"` emitted; keep `plan` parser as fallback).
- **Multimodal Blocks:**
  - Media-only image prompt (no text block): **`ok=True`**. Note: `conversation_summaries` sets `title`/`preview` to `"<message>"` (override with `"(attached media)"` in UI).
  - Audio block (`type: "audio"`): **`ok=True`**.
  - PDF `resource` **with `blob`**: **`ok=True`**, answered `'PHASE0 PDF OK'` directly (0 tool calls).
  - PDF `resource` **without `blob` (`uri` only)**: **`ok=True`**, model called `read_file` with `DocumentOptions` (`page_text`, `page_image`) and returned `'PHASE0 PDF OK'`. Large PDFs/videos can omit inline `blob`!
- **Subagents & Child Cancel:**
  - `invoke_subagent` `tool_call`/`tool_call_update` do **NOT** include child `conversation_id`!
  - `conversation_summaries.db` (`schema_version=4`) IS the reliable source: child rows have `agent_name: "research"`, `parent_conversation_id`, `spawner_conversation_id`, `nesting_depth: 1`, and **`non_top_level: 1`** (distinguishes subagents from branches cleanly!).
  - `session/cancel` as a JSON-RPC request timed out after 5s (notification-only in ACP); keep Child Agent Inspector read-only.
- **CLI Subcommands:**
  - All `--help` output prints to **`stderr`**, not `stdout`.
  - `agy login --no-browser` prints clean plain-text URL + prompt with **both** plain pipes and PTY (no ANSI codes, no wrapping), and fully isolates files under `HOME`. (`SIGTERM` exits `rc=1`, `Error: login cancelled\n`.)
  - `agy login --status`: exit `0` signed in, exit `1` signed out.
  - `agy logout`: exit `0`, `Signed out.\n`, deleted token file.
  - `agy usage --json`: returns `status`, `response` TSV, and `command.data.groups[].buckets[]`. Note: `reset_time` is **omitted** when `remaining_fraction == 1`!
  - `agy models`: TSV `id\tLabel` on stdout, `"Fetching available models...\n"` on stderr, **no `--json` flag**, **no `quota_bucket`**.
  - `agy --help`: `--effort` accepts `none|low|medium|high|xhigh|max` (`configOptions` labels `xhigh` as `"Extra"`).
  - `agy conversations list --limit 0 --sort size`: fixed-column text table (`no --json` flag).
  - `agy conversations clean`: supports `--hidden` and `--agent`, **no `--exclude` flag**, rejects `--older-than 0s` (`invalid duration`).
  - `agy plugin`: `list --json` works; `plugin validate <dir> --json` works and enforces **`hooks.json` at plugin root** (warns `hooks/hooks.json` is never loaded!); `install` has **no `--disabled` flag** and **no `--help` flag**, and accepts GitHub URLs directly via `git clone` (**must pass `GIT_TERMINAL_PROMPT=0`**!).

---

## 4. Deviations & Notes for Phases 1–3

1. **`session/request_permission` payload NOT captured:** Under `--dangerously-skip-permissions`, neither `settings.json` `permissions.ask: ["run_command(echo phase0_perm_probe*)"]` nor `rm -rf /tmp/nonexistent_phase0_probe_dir` emitted `session/request_permission`. Before finalizing Spec 03 Feature 4 UI parsing in Phase 3, verify the exact payload via a `PreToolUse` `force_ask` hook or a one-off non-bypass ACP test.
2. **Pre-activation plugin install:** Since `plugin install --disabled` does **not** exist in `1.6.7`, Phase 3 Feature 6 **must** validate/inspect `hooks.json` at the plugin root via `agy plugin validate <target> --json` (or staged clone/inspect) **before** calling `agy plugin install`, and always pass `GIT_TERMINAL_PROMPT=0` + `stdin=DEVNULL`.
3. **Subagent discovery:** Do not rely on `invoke_subagent` tool payloads for `child_cid`; query `conversation_summaries.db` filtering `non_top_level = 1` + `parent_conversation_id = active_cid` (and exclude `non_top_level = 1` / `step_count > 0` from Spec 01 ghost deletion despite `last_user_input_time == "0001-01-01 00:00:00+00:00"`).
4. **Effort list & labels:** Include `"none"` awareness if returned by `--effort` / `configOptions`; display `"XHigh"` cleanly even though ACP calls it `"Extra"`.
5. **Lazy `session/fork` summary row:** Always synthesize/cache a transient drawer row right after `session/fork` returns `new_cid`.
6. **Media-only drawer title:** Override `"<message>"` with `"(attached media)"` when prompt text is empty.
7. **Large media PDF/video:** Prefer URI-only `resource` blocks (no inline `blob`) for large PDFs/files to avoid JSON-RPC stdin bloat; `agy 1.6.7` invokes `read_file` with `DocumentOptions` seamlessly.
8. **`usage --json` optional `reset_time`:** Handle missing `reset_time` gracefully when `remaining_fraction == 1`.
