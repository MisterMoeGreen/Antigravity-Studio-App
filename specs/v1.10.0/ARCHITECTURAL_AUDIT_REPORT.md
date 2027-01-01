# Architectural Audit & Security Report: Antigravity Studio v1.10.0

- **Target**: `specs/v1.10.0/` (`AGY_MIN_VERSION=1.6.6` Baseline, Compatibility Fixes, ACP/CLI Optimizations & 8 Mobile Features)
- **Auditor**: `review-agent (automated)`
- **Reasoning Depth**: `high`
- **Date**: 2026-12-31
- **Overall Status**: **AUDITED & HARDENED** (Automated Scan: `0` Findings / `PASS` across all 4 spec files; 9 Threat & Feasibility Mitigations Incorporated)

---

## 1. Executive Summary

The **Antigravity Studio `v1.10.0`** specification suite underwent automated static heuristic scanning via `python3 .agents/skills/review-agent/scripts/call_review.py --thinking-level high` alongside deep threat modeling against the `SYS-01` through `SYS-09` architectural matrix and Android ARM64 sandbox invariants (`minSdk 28`, `targetSdk 35`, W^X Alpine PRoot, single-process `agy acp`).

### Automated Heuristic Scan Results
| Specification File | Findings Count | Status |
| :--- | :--- | :--- |
| `OVERVIEW_AND_IMPLEMENTATION_GUIDE.md` | `0` | **PASS** |
| `01-engine-v166-compatibility-and-fixes.md` | `0` | **PASS** |
| `02-acp-and-cli-optimizations.md` | `0` | **PASS** |
| `03-new-features-and-capabilities.md` | `0` | **PASS** |

> All 9 threat-model and feasibility mitigations (`ARCH-V110-01`..`09`) — including post-review fixes for chunked uploads, explicit-ID clean guards, non-blocking ACP permission tasks, pre-activation plugin hook inspection, and atomic `app_settings.json` locking — are incorporated into Specs 01, 02, and 03 and must be verified during implementation Phases 0–4.

---

## 2. Threat Modeling & Hardening Analysis

### Issue ARCH-V110-01: VA39 / Seccomp ELF Patcher Drift on `agy >= 1.6.6` (CRITICAL)
- **Threat Subsystem**: On-device engine installer (`apply_android_compatibility_patches()`, `install_or_update_engine()` in `agy-ui/server.py`).
- **Threat & Impact**: Upgrading `AGY_MIN_VERSION` to `1.6.6` without verifying machine-code pattern matches risks installing a partially patched binary that segfaults under Android's 39-bit VA space or seccomp policies, or leaving `usr/opt/agy` writable to direct kernel `svc #0` traps (`SYS-01` / `SYS-06`).
- **Audit Verdict**: **Hardened in Spec 01 (`§3.1.2`, `§3.1.3`)**.
- **Enforced Mitigation**: Require non-empty `expected_sha512` streaming verification against Google's official manifest, non-zero matches across calibrated patch categories (`ubfx`, `lsl`, `mmap`, `words`, `fac >= 1`), staged dry-run execution via `ld-linux-aarch64.so.1 --version` with regex semver extraction asserting `>= 1.6.6`, single atomic `os.replace()` swap (removing pre-unlink, preserving the previous binary on any error), immediate `_cached_agy_version` invalidation + `recycle_acp_daemon()`, and unconditional `0o555` re-lock of `usr/opt/agy` in `finally:`.

### Issue ARCH-V110-02: Plugin Hook Arbitrary Command Execution & Symlink Escape (CRITICAL)
- **Threat Subsystem**: **Settings → Plugins** Manager (Spec 03 Feature 6) & Skills Discovery (Spec 01 `§3.5`).
- **Threat & Impact**: Installing or enabling an untrusted plugin with `hooks.json` (classic or Agent Plugins 1.1.0 portable format) runs arbitrary shell commands on `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, and `Stop`. Unvalidated plugin names or symlinks could also overwrite files outside plugin/skill roots (e.g. `mcp_config.json`).
- **Audit Verdict**: **Hardened in Spec 01 (`§3.5`) & Spec 03 (`§3.6`)**.
- **Enforced Mitigation**: Strict allowlist validation on plugin names (`^[a-zA-Z0-9._ -]+$`, rejecting `/`, `\`, `..`, NUL, leading `-`) and install targets (canonical `plugin[@marketplace]` or `https://github.com/<owner>/<repo>` only), `os.path.realpath()` + `os.path.commonpath()` confinement for all plugin/skill paths (including depth-2 versioned skills in `resolve_safe_skill_dir` and `.agy.md` restore), pre-activation read-only hook inspection (`agy plugin validate <target> --json` / staged `hooks.json` before install/enable, bounded `<= 256 KiB`), visible escaping of ANSI/control/bidi chars, and a mandatory **Hook Security Review Bottom Sheet** guarded by a single-use server nonce (never auto-approved by Enter). For `.agy.md` backup/restore, exclude built-in plugins and OAuth credentials from export, cap local-bundled plugin files (`<= 256 KiB`/file, `<= 2 MiB`/plugin), pre-disable local-bundled plugins with `hooks.json` in `~/.gemini/config/config.json` *before* writing plugin files to disk, and never auto-install remote plugins containing hooks during restore (queueing them in `pending_hook_review`).

### Issue ARCH-V110-03: ACP Permission Escalation Spoofing, Reader Deadlock & Control-Char Injection (HIGH)
- **Threat Subsystem**: `_handle_acp_notification()` `session/request_permission` (Spec 01 `§3.3`, Spec 03 Feature 4).
- **Threat & Impact**: Blindly replying with `options[0]` can auto-approve escalated protected commands or fail unexpectedly if option ordering puts `reject_once` first. Awaiting the permission future inline inside `_consume_stdout_stream()` would deadlock the entire single-process ACP reader for all concurrent sessions. Terminal escape or Unicode bidi characters in tool arguments can disguise malicious commands inside a mobile confirmation sheet.
- **Audit Verdict**: **Hardened in Spec 01 (`§3.3`) & Spec 03 (`§3.4`)**.
- **Enforced Mitigation**: Keep `agy acp --dangerously-skip-permissions` always enabled on Android (preventing sandbox-less prompts on every shell command); spawn an independent `asyncio.create_task()` to await `_pending_permissions` and write responses under `_acp_stdin_lock` (never blocking `_consume_stdout_stream()`); classify ACP `options[]` strictly by `kind` (`allow_once`, `allow_always`, `reject_once`, `reject_always`), route only `agy`'s 5 forced escalations to the interactive sheet, emit native Android notifications + re-hydrate pending sheets on WS reconnect, escape tabs, bare CR, control/ESC bytes (`\x1b`), Unicode format/bidi characters, and invalid UTF-8 as visible escapes before rendering (`agy 1.6.7` parity), clear pending prompts on `session/cancel` / `session/close`, and **fail closed** (`cancelled`) when no UI client responds within timeout.

### Issue ARCH-V110-04: Multimodal 64 MiB HTTP Parser Cap (`16 MiB`), WebView OOM & Malicious Media (HIGH)
- **Threat Subsystem**: Multimodal Upload Pipeline (`_patched_request_parse()` & `/api/upload/chunk`, Spec 03 Feature 1).
- **Threat & Impact**: Encoding multi-megabyte audio, video, or PDF files as base64 JSON inside WebSocket frames inflates peak RAM ~3×, triggering Android WebView renderer crashes or Phantom Process Killer kills. Furthermore, `server.py:52` hard-caps `_patched_request_parse()` at `16 MiB` (buffering the full HTTP body in RAM and silently dropping bodies >16 MiB without `413`), and `GET /uploads/` lacks auth gating. Zero-byte or zero-duration MP4/MOV rollover files can wedge subsequent LLM turns (`agy 1.5.31`).
- **Audit Verdict**: **Hardened in Spec 01 (`§3.4`) & Spec 03 (`§3.1`)**.
- **Enforced Mitigation**: Use raw-binary **chunked HTTP upload** `POST /api/upload/chunk` (2–4 MiB chunks written directly to `.part` on disk under `X-Agy-Auth` + `is_valid_local_origin()`, keeping peak RAM < ~8 MiB within the 16 MiB parser ceiling); return explicit `413 Payload Too Large` when `Content-Length > MAX_REQUEST_BODY_SIZE`; gate `GET /uploads/` with `is_request_authorized()` (`?auth=`); enforce unified attachment metadata without keeping raw base64 in memory across auth retries; validate magic bytes + pure-Python ISO BMFF `moov/mvhd` non-zero duration on MP4/MOV; apply 25 MiB default mobile upload guard (within `agy 1.6.2`'s 64 MiB encoded request budget); prune `UPLOADS_DIR` files older than 7 days and `.part` files older than 1 hour during storage cleanup.

### Issue ARCH-V110-05: Re-Auth Credential Clobbering & Temp `HOME` Leak (HIGH)
- **Threat Subsystem**: `agy login --no-browser` & `logout_google_account()` (Spec 02 `§3.2`).
- **Threat & Impact**: Re-authenticating inside the live `HOME` risks wiping an active token if the user cancels. Placing temp `HOME` on FUSE shared storage breaks POSIX `0600`/`0700` protection.
- **Audit Verdict**: **Hardened in Spec 02 (`§3.2.2`)**.
- **Enforced Mitigation**: Create isolated `mkdtemp(prefix="agy_auth_", dir=str(TMP_DIR))` strictly on internal ext4 (`0o700`), validate OAuth URL strictly (`https://accounts.google.com/o/oauth2/auth`), promote atomically (`0o600`) only after `_is_valid_oauth_payload_dict()` passes, sync to `KeystoreVault`, zero-fill/delete temp directories in `finally:`, and run `agy logout` + zero-fill wipe on sign-out.

### Issue ARCH-V110-06: Destructive Conversation Cleanup Race & Missing `--exclude` Flag (HIGH)
- **Threat Subsystem**: `agy conversations clean` integration & ghost-session sweeping (Spec 01 `§3.6`, Spec 02 `§3.5`).
- **Threat & Impact**: `agy conversations clean` has **no `--exclude` flag**, and `agy 1.6.7`'s built-in DB guards cannot see AgyStudio's `app_settings.json["conversation_org"]` pins/stars. Running `clean --older-than ... --yes` blindly or concurrently with active turns would delete active, pinned, or starred conversations. Conversely, since `agy 1.5.15` removed the 500-conversation cap, stale 0-step ghost stubs and unpruned inactive conversations can accumulate disk usage if left unchecked.
- **Audit Verdict**: **Hardened in Spec 01 (`§3.6`), Spec 02 (`§3.5.2`) & Spec 03 (`§3.5.1`)**.
- **Enforced Mitigation**: Serialize all cleanup runs under `STORAGE_CLEANUP_LOCK`; **never** invoke `agy conversations clean --older-than ... --yes` blindly on either `1.6.6` or `1.6.7+`. Always discover candidate IDs via `--dry-run` first, subtract active `_sessions`, `conversation_org.pinned`, `conversation_org.starred`, and `<10m` modified chats inside `server.py`, evict idle `_acp_sessions`, and pass explicit chunked `[id...]` lists (`<= 50` per call) to `agy conversations clean --yes <ids...>`. Enforce a 5-minute grace window after policy edits, sweep idle ghost/0-step empty stubs (and guard `formatRelativeTime()` against Go zero-time), and expose opt-in auto-delete by days + separate storage breakdown and per-conversation disk inventory.

### Issue ARCH-V110-07: Zero-Assumption Wire Drift (`ARGON-09`) (MEDIUM)
- **Threat Subsystem**: ACP `session/fork` `_meta`, `1.5.8` context usage notifications, `1.5.27` PDF/video/audio prompt blocks, `agy login --no-browser` PTY/pipe behavior.
- **Threat & Impact**: Coding parsers or JSON payloads from changelog prose alone risks silent field mismatches on the live `agy 1.6.6` binary.
- **Audit Verdict**: **Hardened in Overview (`§5` Phase 0), Spec 01 (`§4`), Spec 02 (`§3.3`, `§3.4`), Spec 03 (`§3.1.3`)**.
- **Enforced Mitigation**: Mandatory Phase 0 fixture capture against the live patched `agy >= 1.6.6` binary stored in `specs/v1.10.0/fixtures/` before writing Phases 2–3 integration code.

### Issue ARCH-V110-08: Hybrid WebView Bridge, AST Scope & Mobile Touch Compliance (MEDIUM)
- **Threat Subsystem**: `index.html`, `server.py` (`AgyProcessOrchestrator`), `MainActivity.kt`.
- **Threat & Impact**: Direct desktop browser APIs fail silently in Android WebView; unindented helper insertions break `AgyProcessOrchestrator` scope; cramped or unlayered buttons inside composer wrappers drop mobile taps.
- **Audit Verdict**: **Hardened across Specs 01–03**.
- **Enforced Mitigation**: Route plugin and OAuth links strictly via `AndroidApp.openUrl()` (`https://` only, `SYS-07`); gate every commit with `python3 scripts/verify_architectural_invariants.py` (`SYS-08`); enforce `44px × 44px` minimum touch targets, `z-index: 10+`, `touch-action: manipulation`, and dual `click`/`touchend` bindings on all new pills, chips, and bottom sheets (`SYS-09`).

### Issue ARCH-V110-09: `app_settings.json` Concurrent Write Clobbering & `LIMIT 100` Drawer Truncation (MEDIUM)
- **Threat Subsystem**: `save_app_settings()` (`server.py:389-396`) & `list_conversations()` (`server.py:5747-5828`) (Spec 01 `§4`, Spec 03 Feature 5).
- **Threat & Impact**: `save_app_settings()` currently performs a non-atomic, lock-free read-modify-write. With `v1.10.0` writing `conversation_org`, `model_efforts`, `session_workspaces`, and `last_active_cid` concurrently, parallel WS events or turn completions can lose updates or corrupt JSON. Additionally, `list_conversations(limit=100)` silently drops pinned, starred, or grouped sessions older than the 100 most recent conversations.
- **Audit Verdict**: **Hardened in Spec 01 (`§4`) & Spec 03 (`§3.5.1`)**.
- **Enforced Mitigation**: Guard all `app_settings.json` mutations with `APP_SETTINGS_LOCK` and write via `atomic_write_secure()`; union-fetch all conversation IDs referenced in `conversation_org` (`pinned | starred | archived | session_groups`) inside `list_conversations()`; prune deleted IDs from `conversation_org`; add explicit `"## Section: Conversation Organization"` export/restore support in `.agy.md` backups.

---

## 3. Structural & Architectural Invariants Matrix (`SYS-01`–`SYS-09`)

| Invariant | Applicability in `v1.10.0` | Status | Notes |
| :--- | :--- | :--- | :--- |
| **SYS-01** (Syscall Traps vs Shims) | `usr/opt/agy` binary swap & script invocation | **PASS** | `0o555` lock retained on `usr/opt/agy`; all scripts invoked via explicit interpreter. |
| **SYS-02** (Deterministic CI Keystore) | Release build signing | **PASS** | No signing changes in `v1.10.0`; persistent keystore preserved. |
| **SYS-03** (`nativeLibraryDir` Rotation) | `libagy_launcher.so` symlinks | **PASS** | Engine remains unbundled at `usr/opt/agy/agy`; launcher symlink logic unchanged. |
| **SYS-04** (BuildConfig / Env Sync) | `AGY_MIN_VERSION=1.6.6`, `VERSION_NAME=1.10.0` | **PASS** | Single source in `version.properties` → Gradle `BuildConfig` → `AgyForegroundService` → `server.py`. |
| **SYS-05** (Android 14/15 PendingIntent) | Notifications & intents | **PASS** | No new mutable PendingIntents introduced; `onShowFileChooser` retains explicit ActivityResultLauncher. |
| **SYS-06** (16KB Alignment / VFS Lock) | `usr/bin` & `usr/opt/agy` protection | **PASS** | On-device VA39 patching keeps upstream ELF alignment intact; zero ELF header rewriting (`patchelf --page-size 16384` not required). |
| **SYS-07** (Hybrid WebView Bridge) | Plugin OAuth & Google login tabs | **PASS** | All external/OAuth URLs route strictly through `AndroidApp.openUrl()` Custom Tabs. |
| **SYS-08** (AST Class Scope Integrity) | `AgyProcessOrchestrator` edits in `server.py` | **PASS** | Pre-build gate `scripts/verify_architectural_invariants.py` required in Phases 1–4. |
| **SYS-09** (Mobile Touch & Stacking) | New pills, Fork action, bottom sheets | **PASS** | `>= 44px`, `z-index: 10+` (`14–15` strips, `30–35` sheets), `touch-action: manipulation`. |

---

## 4. Implementation Acceptance Criteria

- [x] **AC-Rev-110.1:** Phase 0 fixtures captured in `specs/v1.10.0/fixtures/` on patched `agy >= 1.6.6` (all 6 VA39 `patch_stats`, `initialize`, `session/load` `mcpServers`, `session/fork` + DB visibility + persisted `messageId`, context usage notification, `update_steps`/ACP `plan`, media `resource` blocks, `agy login --no-browser`, `agy conversations` stdout, `agy plugin` flags, child `session/cancel`).
- [x] **AC-Rev-110.2:** `install_or_update_engine()` requires non-empty `expected_sha512`, enforces calibrated non-zero matches per VA39 category, runs regex semver `>= 1.6.6` dry-run verification, swaps atomically via `os.replace()` (no pre-unlink), clears `_cached_agy_version`, recycles `agy acp`, and re-locks `usr/opt/agy` to `0o555`.
- [x] **AC-Rev-110.3:** `agy acp` always runs with `--dangerously-skip-permissions` on Android; all `session/request_permission` handlers spawn non-blocking `asyncio.create_task()` (never deadlocking `_consume_stdout_stream`), classify `kind`, route only the 5 forced escalations, emit native notifications + WS reconnect re-hydration, visibly escape ANSI/control/bidi chars, and fail closed on disconnect, timeout, or cancel.
- [ ] **AC-Rev-110.4:** Plugin installs/enables enforce strict name/URL allowlists, `commonpath` confinement (including depth-2 versioned skills and `.agy.md` restore), pre-activation hook inspection, and single-use nonce verification via the Hook Security Review Bottom Sheet. `.agy.md` plugin backup/restore excludes built-in plugins and OAuth secrets, enforces zero-overwrite (`[PRESERVED]`), pre-disables local-bundled plugins with `hooks.json` in `config.json` before staging files on disk, queues remote plugins with hooks in `pending_hook_review`, and confines depth-1/depth-2 `~/.agents/skills/` restores under `commonpath`.
- [ ] **AC-Rev-110.5:** Large multimodal uploads flow over chunked binary `POST /api/upload/chunk` (`X-Agy-Auth`, explicit `413` above `MAX_REQUEST_BODY_SIZE`, auth-guarded `GET /uploads/`) with magic-byte and pure-Python `moov/mvhd` zero-duration MP4/MOV rejection; `UPLOADS_DIR` prunes stale files and abandoned `.part` chunks.
- [x] **AC-Rev-110.6:** Re-auth isolates `HOME` on internal ext4 (`TMP_DIR`, `0o700`), validates tokens (unified + legacy) before atomic `0o600` promotion, cleans up in `finally:`, and `execute_turn()` gates strictly on Google OAuth (`is_oauth_token_valid()`).
- [x] **AC-Rev-110.7:** `agy conversations clean` runs under `STORAGE_CLEANUP_LOCK`, evicts idle `_acp_sessions`, passes only explicitly vetted chunked `[id...]` lists (excluding active, pinned, starred, and `<10m` modified sessions in `server.py`) to `--yes`, enforces a 5-min edit grace window, sweeps empty ghost/0-step zero-time stubs, and exposes opt-in auto-delete by days + separate storage breakdown and per-conversation disk inventory.
- [ ] **AC-Rev-110.8:** `save_app_settings()` is guarded by `APP_SETTINGS_LOCK` + `atomic_write_secure()`; `list_conversations()` union-fetches organized chats past `LIMIT 100`; `.agy.md` export/restore includes `conversation_org`, `plugins`, and `~/.agents/skills/` (with Backup & Restore UI checkboxes/tallies); `python3 scripts/verify_architectural_invariants.py` and `call_review.py --check-code` pass before building the signed `v1.10.0` release APK.
