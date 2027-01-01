# Antigravity Studio v1.10.0 — Architecture & Implementation Guide

## Executive Summary

**Antigravity Studio `v1.10.0`** upgrades the decoupled Antigravity CLI engine floor from `v1.5.1` to **`v1.6.6`** (covering 38 upstream CLI releases since `1.5.1`, with optional awareness of `v1.6.7` cleanup filters). Staying on our RAM-efficient **single-process `agy acp` daemon**, this release:

1. **Hardens Compatibility & Fixes Silent Bugs (Spec 01):** Raises `AGY_MIN_VERSION=1.6.6` behind a strict VA39/seccomp staged dry-run gate, enables `xhigh`/`max` reasoning efforts, keeps `agy acp --dangerously-skip-permissions` always on for hands-free Android execution while replacing blind `options[0]` handling on the 5 forced escalations, fixes the dropped ACP attachment key mismatch, adds `~/.agents/skills/` + versioned skill discovery, and eliminates ghost/empty-stub sidebar sessions (`0 steps · 739980d ago`).
2. **Retires Legacy Workarounds (Spec 02):** Eliminates ACP daemon restarts and protobuf patching on workspace switch (`cwd` on `session/new`/`resume`/`load`), replaces fragile PTY TUI login scraping with `agy login --no-browser` / `agy logout`, replaces SQLite/folder branching with native ACP `session/fork`, moves quota checks to `agy usage --json` + live ACP context notifications, integrates `agy conversations list/clean` disk inventory + optional guarded auto-delete by days into **Settings → Storage & Cleanup**, and trims `/proc` background polling.
3. **Delivers 8 User-Approved Mobile Features (Spec 03):** Full multimodal attachments + media-only prompts, pinned live step checklist pill, per-turn `"Fork from here"`, escalated permission bottom sheet with multi-edit diff preview, drawer Pin/Star/Archive/Groups, full **Settings → Plugins** manager with mandatory hook review, live `ctx % · quota %` pill, and a lightweight Swarm/Subagent status strip.

---

## 1. System Requirements & Platform Constraints

- **Host Platform:** Android ARM64 (`minSdk 28`, `targetSdk 35`, `compileSdk 35`).
- **Container Subsystem:** W^X-compliant Alpine Linux (PRoot + Anonymous ELF Loader).
- **Engine Baseline:** `agy >= 1.6.6` (`ENGINE_COMPAT_EPOCH=1`, `FORCE_ENGINE_UPDATE=false`; on-device VA39 + seccomp patching).
- **Architecture Choice:** Single-process **`agy acp`** daemon + lightweight on-demand CLI utility invocations (`agy login`, `agy logout`, `agy usage --json`, `agy conversations`, `agy plugin`). **No `agy server` daemon** (avoids double Go RSS pressure on Android).
- **Storage & IPC Boundaries:**
  - Secrets, OAuth tokens (`0600`), temporary auth `HOME` (`0700`), and UNIX domain sockets reside exclusively on internal ext4 (`$TMPDIR` or `~/.gemini/antigravity-cli/`), never on FUSE shared storage.
  - Loopback HTTP (`/api/upload/chunk`, `/api/upload`, `/uploads/*`, proxies) binds strictly to `127.0.0.1` with `X-Agy-Auth` / `?auth=` token verification and `is_valid_local_origin()`.
  - Native links/OAuth tabs route strictly through `MainActivity.kt` `@JavascriptInterface` `AndroidApp.openUrl()` (`SYS-07`).
  - All `app_settings.json` writes (`conversation_org`, `session_workspaces`, `model_efforts`, `last_active_cid`) are serialized under `APP_SETTINGS_LOCK` + `atomic_write_secure()`.

---

## 2. Global Architecture Diagram

```mermaid
flowchart TD
    subgraph AndroidHost ["Android Host Layer (ai.agy.app)"]
        UI["Mobile Touch UI (WebView SPA)\nindex.html"]
        Bridge["MainActivity.kt\nopenUrl / onShowFileChooser"]
        KS["Android KeystoreVault\n(OAuth & API Keys)"]
        Svc["AgyForegroundService.kt\nAGY_MIN_VERSION=1.6.6"]
    end

    subgraph Backend ["Backend Daemon (agy-ui/server.py)"]
        WS["WebSocket / HTTP Server\n127.0.0.1 (X-Agy-Auth)"]
        Upload["POST /api/upload/chunk\n(2-4 MiB Binary Chunks)"]
        Orch["AgyProcessOrchestrator\n(Single-Process ACP)"]
        Store["Storage & Cleanup\n(APP_SETTINGS_LOCK + WAL + Lock)"]
        PlugMgr["Plugin & Hook Review\nManager"]
        EngMgr["Engine Manager\n(SHA-512 + VA39 Dry-Run)"]
    end

    subgraph Engine ["Decoupled agy Engine (>= 1.6.6)"]
        ACP["agy acp\n(cwd, fork, audio/pdf/video,\ncontext updates, permissions)"]
        CLI["On-Demand Subcommands\nagy login --no-browser | logout\nagy usage --json\nagy conversations list/clean\nagy plugin list/validate/install"]
    end

    UI <-->|WS Events & Commands| WS
    UI -->|Chunked Binary <= 64 MiB| Upload
    UI -.->|OAuth & External Links| Bridge
    Svc -->|Env Injection| Backend
    KS <-->|Atomic Token Sync| Orch
    WS <--> Orch
    WS <--> Store
    WS <--> PlugMgr
    WS <--> EngMgr
    Orch <-->|JSON-RPC stdio| ACP
    Backend -->|create_subprocess_exec\nno LD_PRELOAD| CLI
```

---

## 3. Specification Module Map

| Module File | Scope | Key Deliverables |
| :--- | :--- | :--- |
| [`01-engine-v166-compatibility-and-fixes.md`](file:///storage/emulated/0/Documents/AgyStudio/specs/v1.10.0/01-engine-v166-compatibility-and-fixes.md) | Compatibility & Fixes | `AGY_MIN_VERSION=1.6.6`, VA39 staged gate, `xhigh`/`max` effort, hardened `request_permission`, attachment key fix, `~/.agents/skills` + versioned skills. |
| [`02-acp-and-cli-optimizations.md`](file:///storage/emulated/0/Documents/AgyStudio/specs/v1.10.0/02-acp-and-cli-optimizations.md) | ACP & CLI Optimizations | Zero-restart `cwd`, `agy login`/`logout`, ACP `session/fork`, `agy usage --json` + live context stream, `agy conversations list/clean` disk inventory & guarded auto-delete, trimmed `/proc` polling. |
| [`03-new-features-and-capabilities.md`](file:///storage/emulated/0/Documents/AgyStudio/specs/v1.10.0/03-new-features-and-capabilities.md) | 8 Approved Features | Full multimodal + media-only prompts, pinned step checklist, per-turn Fork, permission/diff sheet, drawer Pin/Star/Archive/Groups, Plugins manager + hook review, `ctx/quota` pill, Swarm/Subagent strip. |
| [`ARCHITECTURAL_AUDIT_REPORT.md`](file:///storage/emulated/0/Documents/AgyStudio/specs/v1.10.0/ARCHITECTURAL_AUDIT_REPORT.md) | Security & Invariant Audit | Automated `review-agent` scan results, `SYS-01`..`SYS-09` matrix, and `ARCH-V110-01`..`08` mitigations. |

---

## 4. Consolidated Security Threat Matrix

| Threat ID | Severity | Vector | Mitigation |
| :--- | :--- | :--- | :--- |
| **THREAT-110-01** | CRITICAL | VA39/seccomp patcher drift in `agy >= 1.6.6` breaks binary or leaves stale daemon | Require non-empty `expected_sha512`, non-zero match counts per category, staged `--version` regex semver dry-run, single atomic `os.replace()` (no pre-unlink), `_cached_agy_version` invalidation + `recycle_acp_daemon()`, rollback on failure, `0555` lock on `usr/opt/agy`. |
| **THREAT-110-02** | CRITICAL | Malicious plugin `hooks.json` executes arbitrary shell commands or escapes root via symlinks | Strict name/URL allowlists, `os.path.realpath` + `commonpath` confinement, pre-activation read-only inspection (`validate --json` / staged `hooks.json` before install/enable), mandatory Hook Review Bottom Sheet with single-use nonce and escaped command text, plus `.agy.md` restore hook gating (pre-disable local-bundled plugins in `config.json` before staging; queue remote plugins with hooks in `pending_hook_review`). |
| **THREAT-110-03** | HIGH | Blind `options[0]` auto-approval, ACP reader deadlock, or ANSI/bidi spoofing on forced escalations | Keep `--dangerously-skip-permissions` on Android (zero prompts for normal actions), spawn non-blocking `asyncio.create_task()` (never await inline in `_consume_stdout_stream`), parse option `kind`, escape control/ESC/bidi bytes (`1.6.7`), emit native notification + WS reconnect re-hydration, fail closed on disconnect/cancel. |
| **THREAT-110-04** | HIGH | Large base64 WS frames or >16 MiB single HTTP body (`_patched_request_parse`) silently drop/OOM; zero-duration media wedges turns | Loopback raw-binary chunked `POST /api/upload/chunk` (2–4 MiB chunks, `X-Agy-Auth`, explicit `413` above `MAX_REQUEST_BODY_SIZE`), auth-guarded `GET /uploads/`, magic-byte + pure-Python ISO BMFF `moov/mvhd` duration check, `UPLOADS_DIR` + `.part` pruning. |
| **THREAT-110-05** | HIGH | Re-auth clobbers active OAuth token or leaks temp `HOME` on FUSE | Isolated `mkdtemp(dir=TMP_DIR)` on internal ext4 (`0700`), atomic promote (`0600`) after JSON validation (supporting unified + legacy OAuth files), `finally` wipe, `KeystoreVault` sync, strict Google OAuth gating. |
| **THREAT-110-06** | MEDIUM | `agy conversations clean` races active turn or deletes AgyStudio pinned/starred threads (`clean` has no `--exclude`) | Serialize under `STORAGE_CLEANUP_LOCK`, never run `clean --older-than ... --yes` blindly; resolve candidates via `--dry-run` first, filter out active + `conversation_org` pinned/starred + `<10m` modified in `server.py`, evict open idle ACP sessions, pass vetted chunked `[id...]` to `--yes`, and apply a 5-min edit grace window. |
| **THREAT-110-07** | MEDIUM | Wire-format drift on `session/fork` `_meta`, `1.5.8` context updates, `1.5.27` resource blocks, `conversations` stdout | Mandatory Phase 0 ARGON-09 fixture capture against real `agy >= 1.6.6` binary before implementing Phases 2–3. |
| **THREAT-110-08** | MEDIUM | Unbridged WebView APIs, `server.py` class fragmentation, `app_settings.json` race, or swallowed mobile taps | Enforce `AndroidApp.openUrl()`, AST validation (`verify_architectural_invariants.py`), `APP_SETTINGS_LOCK` + `atomic_write_secure()`, 44px touch targets + `z-index: 10+` + `touch-action: manipulation`. |

---

## 5. Phased Implementation Sequence & Verification Gates

```mermaid
flowchart LR
    P0["Phase 0: VA39 Dry-Run &\nARGON-09 Fixture Capture"] --> P1["Phase 1: Spec 01\nAGY_MIN_VERSION=1.6.6 + Fixes"]
    P1 --> P2["Phase 2: Spec 02\nACP & CLI Optimizations"]
    P2 --> P3["Phase 3: Spec 03\n8 Approved Mobile Features"]
    P3 --> P4["Phase 4: Invariants, Audit\n& agy-sh Release Build"]
```

1. **Phase 0 — Verification & Wire Fixtures (Pre-Code Gate):**
   - Download `agy 1.6.6` (and latest `1.6.7`) in internal ext4 `$TMPDIR`, run `apply_android_compatibility_patches()`, record all 6 `patch_stats` counters and `--version` dry-run output.
   - Capture real JSON/stdio fixtures into `specs/v1.10.0/fixtures/` for: `agy acp` `initialize` (`agentCapabilities`, `promptCapabilities.audio`, `sessionCapabilities.fork`), `session/load` (`mcpServers` effect), `session/fork` `_meta.jetbrains.air.fork` + immediate `conversation_summaries.db` visibility + persisted step `messageId` format, `1.5.8` context usage `sessionUpdate` key, `update_steps` vs ACP `plan` updates, `1.5.25` `autoReview` metadata, `1.5.27` PDF/audio/video `resource` blocks (`file://` URI vs inline `blob` limits), `agy login --no-browser` (pipe vs PTY + `HOME` isolation), `agy conversations list/compact/clean` stdout format, `agy plugin list/validate/install` flags (GitHub URLs, `--disabled`, hot-reload), and `session/cancel` on child subagents.
2. **Phase 1 — Compatibility Baseline & Fixes (Spec 01):**
   - Update `version.properties`, `app/build.gradle.kts`, and `server.py` constants (`1.10.0`, `AGY_MIN_VERSION=1.6.6`); wrap `save_app_settings()` with `APP_SETTINGS_LOCK` + `atomic_write_secure()`.
   - Harden `install_or_update_engine()` (mandatory SHA-512, regex semver dry-run, single `os.replace()`, `_cached_agy_version` clear + `recycle_acp_daemon()`).
   - Expand `VALID_EFFORTS` + nullable per-family `model_efforts`, fix `execute_turn()` attachment key mismatch, harden `session/request_permission` (non-blocking task + native notification + reconnect sync), extend skills discovery to `~/.agents/skills/` + depth-2 versioned folders + `commonpath`, and filter/sweep ghost empty-stub sessions + `739980d ago` zero-time formatting.
3. **Phase 2 — ACP & CLI Optimizations (Spec 02) — COMPLETED & VERIFIED (2027-01-01):**
   - Enable zero-restart `cwd` switching across `session/new` (both sites), `session/resume`, `session/load`, `update_config`, and `user_prompt` (retiring daemon recycle + protobuf mutation); switch auth to `agy login --no-browser` / `agy logout` (Google OAuth only, with unified + legacy OAuth token support); switch branching to ACP `session/fork` (inheriting `session_workspaces`); switch quotas to `agy usage --json` (migrating `/usage`/`/quota` callers) + ACP context updates; integrate `agy conversations list` disk inventory, separate storage breakdown, ghost-stub sweeping, and optional explicit-ID guarded auto-delete (`agy conversations clean`) with a 5-minute edit grace window; throttle `/proc` polling while preserving idle daemon task monitoring.
4. **Phase 3 — New Mobile Features (Spec 03, incremental sub-batches):**
   - Batch 3A: Chunked binary `POST /api/upload/chunk` (`413` fix + auth-guarded `/uploads/` + pure-Python MP4 duration check) + media-only prompts + Live `ctx % · quota %` pill (launch polling + 3-tier family matcher).
   - Batch 3B: Pinned Step Checklist pill (`update_steps` + ACP `plan` + reconnect sync) + Per-turn `"Fork from here"` (live + historical `messageId`) + Escalated Permission/Diff Bottom Sheet (non-blocking task + reconnect re-hydration).
   - Batch 3C: Drawer Pin/Star/Archive/Groups (`LIMIT 100` union fetch + delete cleanup) + Lightweight Swarm/Subagent strip (excluding branches, read-only inspector) + **Settings → Plugins** manager with pre-activation Hook Review Bottom Sheet + `.agy.md` export/restore support for `conversation_org`, user Plugins (with pre-disable / `pending_hook_review` hook-review gate), and cross-tool `~/.agents/skills/` + versioned skills.
5. **Phase 4 — Release Verification & Build:**
   - Run `python3 scripts/verify_architectural_invariants.py` and `bash scripts/verify_or_patch_libagy.sh`.
   - Run `python3 .agents/skills/review-agent/scripts/call_review.py --check-code agy-ui` and `--check-code app/src`.
   - Build signed release APK inside Alpine subsystem: `agy-sh -c "cd /storage/emulated/0/Documents/AgyStudio && bash ./gradlew assembleRelease --max-workers=2 --no-daemon"` and stage to `/storage/emulated/0/Download/AntigravityStudio-v1.10.0.apk`.
