# Module 01: Engine v1.6.6 Compatibility Baseline & Required Fixes

## 1. Executive Summary & Problem Statement

### 1.1 Context
Antigravity Studio `v1.9.5` (Build `126`) enforces an engine baseline of `AGY_MIN_VERSION=1.5.1` (`ENGINE_COMPAT_EPOCH=1`). Between `agy v1.5.1` (Nov 5, 2026) and `agy v1.6.6` (Dec 30, 2026) — 38 upstream CLI releases, with `v1.6.7` available on the release manifest — several protocol, validation, permission, auth, and skill-discovery changes introduced silent bugs or fragility hazards against the existing `v1.9.5` codebase.

### 1.2 Objectives
This specification defines:
1. Raising the enforced minimum engine baseline to **`AGY_MIN_VERSION=1.6.6`** with a mandatory staged VA39/seccomp binary patch verification gate.
2. Fixing **`xhigh` and `max` reasoning efforts** being silently dropped across backend validation sites, plus honoring per-family server-configured default effort (`agy 1.5.31`).
3. Replacing blind `options[0]` approval in **`session/request_permission`** with option-kind parsing, `autoReview` escalation detection, and fail-closed cancellation (`agy 1.5.2`, `1.5.25`, `1.6.4`, `1.6.7`).
4. Fixing the existing **`execute_turn()` attachment payload key mismatch** where WebSocket-saved attachments are silently dropped from ACP `session/prompt` content blocks.
5. Extending **skills discovery** to user-global `~/.agents/skills/` (`agy 1.5.16`), versioned `<pkg>/<ver>/SKILL.md` directories (`agy 1.5.21`), and strict symlink confinement (`agy 1.5.2`, `1.6.4`).
6. Fixing **ghost / empty-stub sidebar sessions** (`Session <id> · 0 steps · 739980d ago`) caused by leftover `brain/<cid>` stub folders, aborted 0-step `.db` shells with Go zero-time (`0001-01-01`), and unguarded `formatRelativeTime()` rendering.
7. Recording and aligning behavioral changes across `agy 1.5.2`–`1.6.6` (including `1.6.6` unauthenticated `-p` exits and `/codesearch` removal).

> **Scope note:** This document specifies changes only. No source files are modified until implementation begins.

---

## 2. Engine Upgrade & Compatibility Gate Flow

```mermaid
flowchart TD
    Boot["App Startup / AgyForegroundService"] --> Env["Inject AGY_MIN_VERSION=1.6.6,\nENGINE_COMPAT_EPOCH=1, FORCE_ENGINE_UPDATE"]
    Env --> Check["server.py: get_engine_status()"]
    Check --> Ver{"installed AND\nsemver >= 1.6.6?"}
    Ver -- "No (e.g. v1.5.26)" --> Gate["Return status: update_required\nBlock execute_turn() cleanly"]
    Gate --> UI["Prompt user: Settings ->\nSoftware Updates -> Update Engine"]
    UI --> DL["Download official linux_arm64 tarball\nVerify streaming SHA-512"]
    DL --> Patch["apply_android_compatibility_patches()\nVerify pattern counts > 0"]
    Patch --> DryRun["Dry-run via ld-linux-aarch64.so.1\n--version & assert >= 1.6.6"]
    DryRun -- "Pass" --> Swap["Atomic rename to usr/opt/agy/agy\nWrite version.json & chmod 0555 opt/agy"]
    DryRun -- "Fail" --> Rollback["Discard staging; preserve\nprevious binary intact"]
    Ver -- "Yes" --> Ready["Spawn persistent agy acp daemon"]
```

---

## 3. Detailed Component Specifications

### 3.1 Engine Minimum Version Bump (`AGY_MIN_VERSION=1.6.6`) & VA39 Verification Gate

#### 3.1.1 Files & Fallback Constants
Update every baseline constant synchronously so Gradle, Kotlin `BuildConfig`, and `server.py` never drift (`SYS-04`):

| File | Current Value | Target `v1.10.0` Value | Notes |
| :--- | :--- | :--- | :--- |
| `version.properties` | `VERSION_NAME=1.9.5`, `AGY_MIN_VERSION=1.5.1`, `AGY_VERSION=1.5.1` | `VERSION_CODE=<next>`, `VERSION_NAME=1.10.0`, `AGY_MIN_VERSION=1.6.6`, `AGY_VERSION=1.6.6` (or latest verified `>=1.6.6`) | `ENGINE_COMPAT_EPOCH` stays `1` unless VA39 patch logic changes (in which case bump to `2`). |
| `app/build.gradle.kts` (`L25-L35`) | Fallback `AGY_VERSION` `"1.4.2"`, `AGY_MIN_VERSION` `"1.4.12"` | Fallback `AGY_VERSION` `"1.6.6"`, `AGY_MIN_VERSION` `"1.6.6"` | Matches `BuildConfig.AGY_MIN_VERSION`. |
| `AgyForegroundService.kt` (`L253-L258`) | Injects `BuildConfig.AGY_MIN_VERSION`, `ENGINE_COMPAT_EPOCH`, `FORCE_ENGINE_UPDATE` | Unchanged mechanism; verify injected values reflect `1.6.6` | Runtime process boundary sync. |
| `agy-ui/server.py` (`L3241-L3243`) | `AGY_MIN_VERSION = os.environ.get("AGY_MIN_VERSION", "1.5.1")` | Default fallback `"1.6.6"` | Defense-in-depth if invoked outside service env. |
| `agy-ui/server.py` (`L595`, `L597-L598`) | Fallback `"1.4.7"`, `APP_VERSION` `"1.9.5"` | Fallback `"1.6.6"`, `APP_VERSION` `"1.10.0"` | Remove stale fallback strings. |

#### 3.1.2 Mandatory VA39 & Seccomp Pre-Flight Gate (`server.py:3263-3315`)
`apply_android_compatibility_patches(data: bytearray)` rewrites ARM64 machine-code patterns (`ubfx`, `lsl`, `mask`, `mmap`, `word_rewrites`, `fac`). Before shipping `v1.10.0` or bumping `AGY_MIN_VERSION`:
1. **Staged verification:** In `install_or_update_engine()` (`server.py:3439-3634`), keep the existing binary untouched until ALL gates succeed on `ENGINE_STAGING_DIR / "agy.patched"`:
   - **Mandatory SHA-512 verification:** Require a non-empty `expected_sha512` from Google's official manifest (`GOOGLE_AGY_MANIFEST_URL`) — fail closed if missing, rather than silently skipping checksum validation (`server.py:3532`).
   - Patch match check: assert required VA39/seccomp patch categories match (`ubfx > 0`, `lsl > 0`, `mmap > 0`, `words > 0`, and `fac >= 1`, calibrated against Phase 0 `patch_stats` on live `1.6.6`/`1.6.7`, rather than a single loose `or` across all counters). If Go/TCMalloc changes patterns in a future build, fail explicitly with diagnostic `patch_stats` rather than installing a half-patched binary.
   - Dry-run execution through `GLIBC_LD_PATH --library-path GLIBC_LIB_DIR staged_patched --version` with `_clean_glibc_env()` (`LD_PRELOAD` stripped).
   - **Post-dry-run semver assertion:** Extract `X.Y.Z` via regex (`r"\b([0-9]+\.[0-9]+(?:\.[0-9]+)?)\b"`, matching `get_agy_version()`) from `--version` stdout before checking `_parse_semver(discovered_ver) >= _parse_semver(AGY_MIN_VERSION)`; reject downgrades or unparseable output.
   - **Smoke check (optional on update):** invoke `staged_patched models --help` or `staged_patched acp --help` (timeout 5s) to catch early dynamic-linker or syscall traps.
2. **Atomic swap, live daemon reload & VFS hardening (`SYS-01` / `SYS-06`):**
   - Remove the pre-rename `ENGINE_BIN.unlink(missing_ok=True)` (`server.py:3595`); replace `ENGINE_BIN` in a single atomic `os.replace(staged_patched, ENGINE_BIN)` only after all verification gates pass.
   - Immediately after a successful swap, invalidate `_cached_agy_version` / `_cached_agy_version_at` (`server.py:547-548`) and call `orchestrator.recycle_acp_daemon()` (when idle, or immediately if `requires_update` blocked turns) so the running `agy acp` process switches to the newly installed `>= 1.6.6` binary without requiring an app force-close.
   - Always re-lock `ENGINE_OPT_DIR` to `0o555` in `finally:` so agent processes cannot tamper with the binary.
   - Never mutate `usr/bin` permissions beyond the existing `EnvironmentBootstrapper` / `AgyForegroundService` unlock-relink-lock cycle.
3. **Graceful Upgrade Prompt for `< 1.6.6` Users:**
   - When an existing user upgrades the APK while `usr/opt/agy/version.json` reports `1.5.26` (or any `< 1.6.6`), `get_engine_status()` returns `status: "update_required"`, `requires_update: true`, and `incompat_reason: "Version v1.5.26 is below minimum required v1.6.6"`.
   - `execute_turn()` (`server.py:8430-8451`) blocks execution cleanly and emits the existing `ENGINE_UPDATE_REQUIRED` card directing the user to **Settings [⚙] → Software Updates → Antigravity CLI Engine** (~58 MB download + on-device VA39 patching).

#### 3.1.3 Pre-Release Dry-Run Checklist (Phase 0)
- Download `1.6.6` (and latest `1.6.7`) tarball into internal ext4 staging (`$TMPDIR`), never on FUSE.
- Record exact `patch_stats` across all 6 counters (`ubfx`, `lsl`, `mask`, `mmap`, `words`, `fac`), `--version` output, and `agy acp` `initialize` response into `specs/v1.10.0/fixtures/`.
- Calibrate the required non-zero counter assertions from the verified `1.6.6`/`1.6.7` fixture; if any required VA39 pattern count drops to 0, halt implementation and update `apply_android_compatibility_patches()` first (bumping `ENGINE_COMPAT_EPOCH` to `2`).

---

### 3.2 Reasoning Effort Support (`xhigh` & `max`) & Per-Family Defaults

#### 3.2.1 Defect Summary
Newer models discovered by `agy models` (`gemini-4-neon`, `gemini-helium`, `gemini-4-hydrogen`, custom models) expose `xhigh` and `max` reasoning efforts (`agy 1.5.8`–`1.5.20`). The frontend (`agy-ui/index.html:9510`) already appends non-standard efforts to the picker, yet `agy-ui/server.py:545` hardcodes:
```python
VALID_EFFORTS = ["low", "medium", "high"]
```
This silently drops `xhigh` and `max` on config updates, prompt submission, skill/MCP AI creation prompts, and `/effort`.

#### 3.2.2 Required Changes
1. **Expand `VALID_EFFORTS` (`server.py:545`):**
   ```python
   VALID_EFFORTS = ["low", "medium", "high", "xhigh", "max"]
   ```
2. **Audit every validation & display site in `server.py`:**
   - `L8271` (`build_cli_args` fallback check before model discovery)
   - `L12167` & `L12304` (WebSocket initial config payloads sent to UI)
   - `L12657`, `L12696`, `L12968`, `L13108`, `L13695` (AI wizard prompt handlers)
   - `L13493` (chat prompt submission handler)
   - `L13990` (`update_config` handler)
   - `L14513` (`/effort` slash command validation) & `L14538` (update help text from `` `low` | `medium` | `high` `` to dynamically render `VALID_EFFORTS` or the active model's `supported_efforts`)
3. **Update `index.html` defaults & per-family effort tracking (`L5368`, `L5377`, `L9641-L9649`):**
   - Change initial fallback `efforts: ['low', 'medium', 'high']` to `['low', 'medium', 'high', 'xhigh', 'max']`, while keeping per-model button rendering strictly gated by `currentModel.supported_efforts`.
   - Format label cleanly: `xhigh` → `XHigh`, `max` → `Max` (not `Xhigh`).
   - Allow `state.effort` to be `null` (family default) when the user has not explicitly picked an effort for the newly selected model family, rather than blindly defaulting to `'high'` (`L5368`) or forcing `supported_efforts[0]` (`L9641-L9645`) and sending an explicit `"effort"` on every `user_prompt`.
4. **Honor Per-Family Default Effort (`agy 1.5.31`) & active session sync:**
   - In `discover_models()` (`server.py:11242-11252`), stop forcing `"high"` unconditionally as `default_effort` when a model family does not specify one.
   - Persist explicit per-family effort choices in `app_settings.json["model_efforts"]` (under `APP_SETTINGS_LOCK` + atomic write) and update `update_config` (`server.py:13990`) so model/effort changes synchronize **both** `self.orchestrator.config` and the active session's `SessionExecutionContext` (`self._sessions.get(cid)`).
   - During `execute_turn()` (`server.py:8586-8594`), if `ctx.effort` is `None`, not in the selected model's `supported_efforts`, or was never explicitly picked for that family, **omit** the `thought_level` `session/set_config_option` call so `agy acp` applies the model family's server-configured default (`agy 1.5.31`).
   - Switching from `gemini-4-neon-xhigh` to a model without `xhigh` (e.g. `claude-opus-5-5`) restores that family's saved explicit effort or `None` (default), never sending an invalid `xhigh` value.

---

### 3.3 Hardened `session/request_permission` Handling (`agy 1.5.2`, `1.5.25`, `1.6.4`, `1.6.7`)

#### 3.3.1 Defect Summary
Currently, `ensure_acp_daemon()` launches `agy acp --dangerously-skip-permissions` (`server.py:7298`), and `_handle_acp_notification()` (`server.py:8212-8230`) blindly picks `opts[0]["optionId"]` for every `session/request_permission` call.

In `agy >= 1.5.2` (and tightened in `1.6.7`):
- Built-in **protected commands** and **enterprise-reviewed actions** are no longer auto-approved under `--dangerously-skip-permissions`.
- Requests whose approval scope filter allows no auto-approval scope escalate even with the flag (`1.6.7`).
- `ask_question` steps preceded by a permission check emit sequential permission/elicitation requests (`1.6.4`).
- If `opts[0]` is a `reject_once` option or an escalated dangerous command, blindly selecting `opts[0]` causes either silent failure or unsafe auto-approval.

#### 3.3.2 Required Changes (Hands-Free Android Policy)
1. **Always keep `--dangerously-skip-permissions` on Android:** `ensure_acp_daemon()` (`server.py:7298`) **always** launches `agy acp --dangerously-skip-permissions`. Do **not** omit this flag in `default` or `accept-edits` modes: Android lacks Linux unprivileged user-namespace sandboxing, so omitting `--dangerously-skip-permissions` would prompt on **every single shell command**. All normal file reads/edits, shell commands (`git`, `gradle`, `apk`, `python3`, `npm`), and MCP calls continue running completely silently with zero prompts.
2. **Option-kind classifier:** Parse each entry in `params.get("options", [])` using ACP's `kind` field (`allow_once`, `allow_always`, `reject_once`, `reject_always`) and `optionId`. Never assume index `0` is an allow option.
3. **Strict escalation triggers (5 forced cases only):** Read `params.get("toolCall", {})` and `_meta.antigravity.autoReview` (`1.5.25`). Under `--dangerously-skip-permissions`, `agy >= 1.6.6` only emits `session/request_permission` for these 5 forced escalations:
   1. **Built-in protected commands (`1.5.2+`)** on `agy`'s internal safety list.
   2. **One-time-only approval scopes (`1.6.7+`)** that disallow auto-approval.
   3. **User-configured `ask` rules or `PreToolUse` `force_ask` hooks (`1.5.30+`)** explicitly added in `~/.gemini/antigravity-cli/settings.json` or plugins.
   4. **Interactive MCP elicitations** (including `ask_question` permission/elicitation chains fixed in `1.6.4`).
   5. **Gemini Enterprise admin policies (`1.5.2+`)** on organization-managed accounts that require human review.
4. **Non-blocking interactive routing, reconnect hydration & fail-closed default:**
   - Route these forced escalations to Spec 03's mobile **Allow / Deny Bottom Sheet** via a per-request `asyncio.Future` keyed by `(cid, rpc_req_id)`.
   - **CRITICAL (No reader deadlock):** `_handle_acp_notification()` runs inline inside `_consume_stdout_stream()`. **NEVER** `await` the permission future inline — always spawn an independent `asyncio.create_task()` to await the future (with timeout), write the JSON-RPC response under `self._acp_stdin_lock`, and clean up `_pending_permissions`, so all other concurrent ACP sessions, notifications, and `session/cancel` RPCs remain completely unblocked.
   - Emit a high-priority native Android notification (`emit_native_notif_event({"event": "permission_request", ...})`) so the user is alerted if the app is backgrounded, and **re-hydrate unresolved `_pending_permissions`** during WebSocket connect/reconnect (`ws_handler` initial sync) so returning to the app restores the open sheet.
   - If no WebSocket client responds within timeout or the session is cancelled (`session/cancel`, `session/close`, or turn end per `1.5.1`/`1.5.31`), resolve the RPC with `{"outcome": {"outcome": "cancelled"}}` (or select the `reject_once` option) — **fail closed**, never auto-allow.
   - Never silently override `agy`'s explicit escalation.
5. **Mode synchronization:** Keep `plan` mode synchronization via `session/set_config_option("mode", "plan")` (switches the planning workflow without disabling `--dangerously-skip-permissions`). Do **not** drop `--dangerously-skip-permissions` when `ctx.mode` is `default` or `accept-edits`.

---

### 3.4 Fix `execute_turn()` Attachment Payload Mismatch

#### 3.4.1 Defect Summary
In `server.py:13419-13426`, the WebSocket chat handler populates `saved_attachments` with:
```python
{
    "name": fname,
    "safe_name": safe_name,
    "path": str(file_path),
    "url": f"/uploads/{unique_name}",
    "size": len(file_bytes),
    "type": str(att.get("type") or "application/octet-stream"),
}
```
However, `execute_turn()` (`server.py:8608-8615`) checks:
```python
if att.get("mime_type", "").startswith("image/"):
    prompt_payload.append({
        "type": "image",
        "data": att.get("data"),
        "mimeType": att.get("mime_type"),
    })
```
Because neither `"mime_type"` nor `"data"` exists in `saved_attachments`, **native ACP image blocks are silently skipped** on every turn, forcing the agent to rely solely on reading the injected file path text.

#### 3.4.2 Required Fix (Unified Attachment Schema)
Standardize `saved_attachments` items across WebSocket upload, HTTP multipart upload (Spec 03), pending auth retries (`_pending_auth_attachments`), and `execute_turn()`:
```python
{
    "name": str,         # Original sanitized display name
    "safe_name": str,    # Filesystem-safe filename
    "path": str,         # Absolute internal path inside UPLOADS_DIR
    "url": str,          # "/uploads/<unique_name>"
    "size": int,         # Raw byte length
    "mime_type": str,    # Canonical MIME type (also alias "type" for UI compat)
}
```
In `execute_turn()`, read the raw bytes from `att["path"]` inside `asyncio.to_thread()` (never hold megabytes of base64 in memory across auth retries!) when constructing ACP `session/prompt` content blocks (extended in Spec 03 Feature 1 for PDF, audio, video, and Office docs).

---

### 3.5 Cross-Tool Skills Discovery (`~/.agents/skills`) & Versioned Skills

#### 3.5.1 Changes Required (`server.py:1659-1760`)
1. **Scan `~/.agents/skills/` (`agy 1.5.16`) & precedence order:**
   - Extend `discover_skills()` to scan `HOME_DIR / ".agents" / "skills"` as a second global root (`scope: "global_agents"` or `"global"` with `source: "~/.agents/skills"` badge).
   - Enforce deterministic collision precedence matching `agy >= 1.5.16`: **Workspace** (`<ws>/.agents/skills/`) > **User Primary** (`~/.gemini/config/skills/`) > **User Cross-Tool** (`~/.agents/skills/`) > **Builtin** (`~/.gemini/antigravity-cli/builtin/skills/`).
   - Extend `get_skill_content()`, `save_skill()`, and delete path validation allowlists to include `HOME_DIR / ".agents" / "skills"`.
2. **Versioned skill directories (`agy 1.5.21`) & depth-2 path validation:**
   - When a skill folder contains version subdirectories (`<pkg>/<version>/SKILL.md`) instead of a root `SKILL.md`, pick **`stable`** if present, otherwise the **highest valid SemVer** subfolder (reusing `_parse_semver()`). Never emit duplicate entries for older versions.
   - Update `resolve_safe_skill_dir()` (`server.py:1650-1655`), which currently enforces strict depth-1 (`os.path.dirname(real_target) == real_root`), to validate both depth-1 (`<root>/<slug>`) and depth-2 versioned paths (`<root>/<pkg>/<ver>`) under `os.path.commonpath()`, rejecting traversal segments and invalid slugs so versioned skills can be read, edited, or deleted safely.
3. **Symlink & Workspace Confinement (`agy 1.5.2`, `1.6.4`):**
   - Replace `real_path.startswith(os.path.realpath(r))` string prefix checks (vulnerable to sibling-prefix tricks like `/skills_evil`) with `os.path.commonpath([real_path, real_root]) == real_root`.
   - Reject workspace `.agents/skills` symlinks resolving outside the workspace root (or its Git repo root).

---

### 3.6 Fix Ghost / Empty-Stub Sidebar Sessions & `739980d ago` Zero-Time Rendering

#### 3.6.1 Defect Summary
In `v1.9.5`, pruned, aborted, or headless sessions frequently remain stuck at the bottom of the drawer as `Session <8chars> · 0 steps · 739980d ago`:
1. **Weak ghost check (`server.py:5794-5798`):** `list_conversations()` only treats a row as a ghost when `not conv_db.exists() and not brain_dir.exists()`. When a `.db` is deleted or pruned but `brain/<cid>/` still contains empty `scratch/` or `.user_uploaded/` directories (no `transcript.jsonl`), the dead row survives indefinitely.
2. **Aborted zero-step empty shells:** Failed/interrupted `session/new` calls or legacy `-p /usage` runs leave empty 384 KB `.db` shells with `step_count == 0`, `title == ""`, `preview == ""`, Go zero-time `last_modified_time == "0001-01-01 00:00:00+00:00"`, and no `transcript.jsonl`. Because `conversation_summaries.db` still lists them, `run_storage_cleanup_sync()` (`server.py:4268`) skips them too.
3. **Unguarded relative timestamp (`index.html:9235-9244`):** `formatRelativeTime()` parses `"0001-01-01 00:00:00+00:00"` as year 1 AD and displays `739980d ago`.

#### 3.6.2 Required Changes
1. **Harden ghost & empty-stub detection (`server.py:5790-5842`):**
   - Treat a summary row as a **ghost/stub** (never shown in drawer, queued for cleanup) when `cid` is **not** active in `_sessions`, **not** pinned/starred in `conversation_org`, and matches either:
     - **Missing DB + missing transcript:** `not conv_db.exists()` AND `brain/<cid>/.system_generated/logs/transcript.jsonl` does not exist (or is 0 bytes), regardless of empty `scratch/` or `.user_uploaded/` folders; OR
     - **Aged empty zero-step shell:** `step_count == 0`, empty `title` and `preview`, zero/invalid `last_modified_time` (`year < 2000`), no non-empty `transcript.jsonl`, AND on-disk `.db`/`brain` mtime is at least 10 minutes old (preventing races with a brand-new session starting up).
   - Prune matched ghost rows from `conversation_summaries`, `conversations_fts`, proto caches, and remove their empty stub `brain/<cid>` / empty 0-step `.db` shell during background cleanup (`run_storage_cleanup_sync()`).
2. **Zero-time fallback & UI guard (`server.py:5821`, `index.html:9235-9244`):**
   - On the backend, if a real non-empty session has a zero/invalid `last_modified_time` (`year < 2000`), fall back to the ISO timestamp of `conv_db` or `transcript.jsonl` `st_mtime`.
   - In `formatRelativeTime(isoStr)` (`index.html:9235-9244`), guard `d.getUTCFullYear() < 2000` (or `diffSec < 0`) and return `""` instead of `739980d ago`.

---

### 3.7 Additional `1.5.2`–`1.6.6` Behavioral Alignment

- **`1.6.6` unauthenticated `-p` immediate exit:** Any remaining headless `-p` helper exits immediately when unauthenticated instead of prompting on stdin. Spec 02 moves quota fetching to `agy usage --json` (never `-p /usage`), and `server.py` maps exit code non-zero + auth error strings to the standard `auth_required` event.
- **`1.5.28` `/codesearch` removal:** Verify `index.html` slash autocomplete and `server.py` slash documentation do not advertise `/codesearch`, `/cs`, or `/search`.
- **`1.5.30` `settings.json` `permissions` in ACP:** Document that user-authored `permissions` (`allow`, `ask`, `deny`) in `~/.gemini/antigravity-cli/settings.json` are now actively enforced by `agy acp`; do not overwrite `settings.json` when saving app-only preferences (`app_settings.json` remains separate).
- **`1.6.0` OAuth credential blocking:** Agent file tools are unconditionally blocked from reading `~/.gemini/antigravity-cli/antigravity-oauth-token`. App backup/account metadata reads remain strictly inside `server.py` host logic.
- **`1.6.0` Non-interactive subagents by default:** Subagents and `run_workflow` workers omit `ask_question` and `update_steps` unless explicitly enabled. Do not treat absent checklist calls in subagents as errors.
- **`1.6.1` `read_file` prefix omission:** `read_file` omits `<line>:` prefixes by default. Verify no UI tool-card formatter assumes `<line>:` prefixes exist.
- **`1.6.4` Subagent nesting depth cap (5) & headless `session/list` exclusion:** Unresumed `-p`/`stream-json` runs are excluded from `session/list` in ACP; surface clear error cards if nesting depth hits 5.
- **`1.6.5` Gemini direct API thinking & `1.6.6` symlinked workspaces:** Resolved automatically upon upgrading binary to `>= 1.6.6`.

---

## 4. Security & Architectural Invariants

- **SYS-01 / SYS-06 (VFS Hardening):** `usr/opt/agy` remains `0555` after atomic binary swap; never chmod `files/usr/bin` to writable outside bootstrap relink windows.
- **SYS-04 (Version Boundary Sync):** `AGY_MIN_VERSION=1.6.6` originates in `version.properties` → Gradle `BuildConfig` → `AgyForegroundService` env → `server.py`.
- **Atomic `app_settings.json` Persistence:** Wrap `save_app_settings()` (`server.py:389-396`) with a dedicated lock (`APP_SETTINGS_LOCK`) and `atomic_write_secure()` so concurrent updates (`last_active_cid`, `session_workspaces`, `model_efforts`, `conversation_org`) never race or corrupt settings on disk.
- **SYS-08 (AST Scope Integrity):** All edits inside `AgyProcessOrchestrator` must pass `python3 scripts/verify_architectural_invariants.py`.
- **Zero-Assumption Binary Fixtures (ARGON-09):** All `agy 1.6.6` JSON/ACP outputs referenced above must be captured and verified in Phase 0 before implementation merges.

---

## 5. Acceptance Criteria

- [x] **AC-1.1:** `version.properties`, `app/build.gradle.kts`, and `server.py` all report/default `AGY_MIN_VERSION=1.6.6` and `VERSION_NAME=1.10.0`.
- [x] **AC-1.2:** Running app with an installed `< 1.6.6` engine cleanly blocks turns with `ENGINE_UPDATE_REQUIRED` and offers one-tap engine update in **Settings → Software Updates**.
- [x] **AC-1.3:** On-device VA39 patcher requires non-empty `expected_sha512`, verifies non-zero pattern match counts across required categories, executes `--version` dry-run with regex semver extraction asserting `>= 1.6.6`, swaps atomically via `os.replace()` (no pre-unlink), invalidates `_cached_agy_version`, recycles `agy acp` to the live binary, and re-locks `usr/opt/agy` to `0555`. Failed dry-runs leave the previous binary intact.
- [x] **AC-1.4:** Selecting `xhigh` or `max` on supported models persists through `update_config` (syncing active `SessionExecutionContext`), `execute_turn`, `/effort`, and reloads correctly in the UI; switching to a model without an explicit saved effort uses `effort: null` and omits `thought_level` so ACP applies the family default.
- [x] **AC-1.5:** `ensure_acp_daemon()` always passes `--dangerously-skip-permissions` (keeping normal edits, shell commands, and MCP calls silent on Android); `_handle_acp_notification` spawns a non-blocking task (never deadlocking `_consume_stdout_stream`), emits native notification + reconnect re-hydration, never blindly selects `options[0]`, and routes only `agy`'s 5 forced escalations to the interactive approval flow (failing closed with `cancelled`/`reject_once` when unattended or cancelled).
- [x] **AC-1.6:** Attaching an image sends a real ACP `{"type": "image", ...}` content block via `att["mime_type"]` and file bytes loaded off the event loop (not silently skipped).
- [x] **AC-1.7:** Skills placed in `~/.agents/skills/` appear in **Settings → Skills**, precedence follows Workspace > `~/.gemini/config/skills/` > `~/.agents/skills/` > Builtin, versioned `<pkg>/<ver>/SKILL.md` resolves only `stable` or highest SemVer with depth-2 safe validation, and escaping symlinks are rejected using `os.path.commonpath`.
- [x] **AC-1.8:** Ghost/pruned sessions (missing `.db` + missing `transcript.jsonl`, or idle `>= 10m` empty 0-step zero-time shells) are filtered out of `list_conversations()` and swept cleanly during storage cleanup; `formatRelativeTime()` never renders `739980d ago` for Go zero timestamps (`year < 2000`).
- [x] **AC-1.9:** `python3 scripts/verify_architectural_invariants.py` passes with zero errors.

---

## 6. Manual Verification & Regression Test Cases (Post-Implementation)

> All test cases below are designed for direct touch-UI execution inside Antigravity Studio on Android (no terminal required).

### 6.1 Feature & Fix Verification Tests

- [x] **MT-1.1 — Engine Version Floor Gate (`< 1.6.6` Upgrade Prompt)** *(PASSED — 2026-12-31)*
  - **Precondition:** Device has `agy < 1.6.6` installed (e.g., `v1.5.26`), then `v1.10.0` APK is installed in-place.
  - **Steps:** Launch the app, open any chat, and send a short prompt (e.g., `"hello"`).
  - **Expected:** Turn is blocked cleanly without crashing; an error card (`Antigravity CLI Engine Update Required`) explains the version is below `v1.6.6` and directs to **Settings [⚙] → Software Updates**.

- [x] **MT-1.2 — Engine Update, Dry-Run Gate & Immediate Live Switch** *(PASSED — 2026-12-31)*
  - **Steps:** Open **Settings [⚙] → Software Updates → Antigravity CLI Engine**, tap **Update / Install Engine**, and wait for progress to reach 100%. Return to chat and send `/version`.
  - **Expected:** Progress steps cleanly through Downloading → Extracting → Patching → Verifying → Ready. `/version` immediately reports App `1.10.0` and CLI `>= 1.6.6` (no force-close needed), and normal prompts succeed right away.

- [x] **MT-1.3 — `xhigh` & `max` Reasoning Effort Selection & Persistence** *(PASSED — 2026-12-31)*
  - **Steps:** Tap the **Model** pill, pick a model supporting `xhigh`/`max` (e.g., `gemini-4-neon`), tap **XHigh** (verify label capitalization), send a prompt, then force-close and reopen the app. Repeat via `/effort max` in chat.
  - **Expected:** `XHigh` / `Max` button highlights cleanly, persists across app restarts, and `/effort` card displays the updated effort and supported levels (not hardcoded `low | medium | high`).

- [x] **MT-1.4 — Cross-Model Switching & Per-Family Default Effort** *(PASSED — 2026-12-31)*
  - **Steps:** With `xhigh` active on a supporting model, open the **Model** sheet and switch to a model that does not support `xhigh` (or a model with no reasoning effort). Send a prompt.
  - **Expected:** No error or rejected `thought_level` failure occurs; the UI reflects the target model's valid effort or `UNSUPPORTED`, and the turn completes cleanly using the model's family default.

- [x] **MT-1.5 — Hands-Free Normal Execution (Zero Prompt Fatigue)** *(PASSED — 2026-12-31)*
  - **Steps:** In `default` mode, ask the agent to read a file, make a small edit in a test file, and run a normal command (e.g., `"check git status"`).
  - **Expected:** All reads, edits, and standard shell/MCP calls execute silently with zero permission popups (`--dangerously-skip-permissions` remains active).

- [x] **MT-1.6 — Forced Permission Escalation & Fail-Closed Behavior** *(PASSED — 2026-12-31)*
  - **Steps:** Trigger one of `agy`'s forced escalations (e.g., add a temporary `ask` rule for a benign tool/command in `~/.gemini/antigravity-cli/settings.json` via chat, or invoke a built-in protected command). First test tapping **Deny**, then re-trigger and tap **Allow once**, then re-trigger and tap **Stop/Cancel** on the turn.
  - **Expected:** Escalation does **not** blindly auto-approve. **Deny** rejects the tool cleanly; **Allow once** executes it; cancelling the turn dismisses the prompt and fails closed without executing the command.

- [x] **MT-1.7 — Native ACP Image Attachment Delivery** *(PASSED — 2026-12-31)*
  - **Steps:** Tap the attach button, pick a clear photo or screenshot containing readable text/numbers, and ask `"What text or numbers are visible in this image? Reply without running any shell or Python tools."`
  - **Expected:** The model accurately reads the image content directly from the ACP `image` content block without needing to invoke `read_file` or Python scripts.

- [x] **MT-1.8 — Cross-Tool Skills (`~/.agents/skills`), Precedence & Versioned Skills** *(PASSED — 2026-12-31)*
  - **Steps:** Ask the agent to create a test skill in `~/.agents/skills/test-cross-skill/SKILL.md`, a colliding skill name in both `~/.agents/skills/collide-skill/` and `~/.gemini/config/skills/collide-skill/`, and a versioned skill in `~/.agents/skills/ver-skill/1.0.0/SKILL.md` + `2.0.0/SKILL.md`. Open **Settings [⚙] → Skills**.
  - **Expected:** `test-cross-skill` appears with its source badge; `collide-skill` resolves to the `~/.gemini/config/skills/` copy; `ver-skill` shows only one entry pointing to `2.0.0` (or `stable` if present); tapping to view loads content cleanly. Clean up test skills afterward.

- [x] **MT-1.9 — Ghost / Empty-Stub Sidebar Session Cleanup & Zero-Time Guard** *(PASSED — 2026-12-31)*
  - **Steps:** Open the conversation drawer and scroll to the bottom where old `Session <8chars> · 0 steps · 739980d ago` entries previously appeared. Also start a new chat and immediately cancel before any response completes, then verify after cleanup.
  - **Expected:** No `0 steps · 739980d ago` ghost rows remain in the sidebar; real historical conversations (including older ones with real transcripts) remain intact with valid relative dates.

### 6.2 Manual Regression Tests

- [x] **REG-1.1 — Failed / Offline Engine Update Preserves Working Binary** *(PASSED — 2026-12-31)*
  - **Steps:** Enable Airplane Mode (or disconnect Wi-Fi/cellular) while on a working `>= 1.6.6` engine, tap **Check / Update Engine** in **Settings [⚙] → Software Updates**, then turn connectivity back on and send a chat prompt.
  - **Expected:** Update fails gracefully with a readable error; existing engine binary remains intact and chat continues working normally.

- [x] **REG-1.2 — Existing Global & Workspace Skills Edit/Delete Still Works** *(PASSED — 2026-12-31)*
  - **Steps:** In **Settings [⚙] → Skills**, create a new global skill, edit its body, save, reopen to confirm changes persisted, then delete it. Confirm protected system skills do not appear editable.
  - **Expected:** Create, read, update, and delete succeed without permission errors.

- [x] **REG-1.3 — Slash Commands & `/codesearch` Removal Check** *(PASSED — 2026-12-31)*
  - **Steps:** Type `/` in the composer to inspect autocomplete, then run `/status`, `/version`, `/mode`, and `/help`.
  - **Expected:** All standard slash commands return valid cards; `/codesearch`, `/cs`, and `/search` are not advertised in autocomplete or `/help`.

- [x] **REG-1.4 — `read_file` Tool Cards & Non-Interactive Subagent Stability** *(PASSED — 2026-12-31)*
  - **Steps:** Ask the agent to inspect a file and delegate a quick research task to a subagent.
  - **Expected:** `read_file` output renders cleanly without assuming `<line>:` prefixes; subagent completion does not produce UI errors when no checklist updates are emitted.
