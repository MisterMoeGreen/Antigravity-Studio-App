# Module 03: New Features & Mobile Capabilities (`v1.10.0`)

## 1. Executive Summary & User Interview Decisions

This specification captures the **8 approved mobile features** for **Antigravity Studio `v1.10.0`** (requiring `agy >= 1.6.6`), directly derived from the 3-round user design interview:

- **Q1 — Multimodal Attachments:** Full media (**Images, PDFs, Office/OpenDocument docs, Audio, Video**) + **media-only prompts** without text (no dedicated voice-note recorder button).
- **Q2 — Live Step Checklist (`update_steps`):** Pinned collapsible pill above the composer (`"3/7 steps"`, tap to expand, auto-hides when done).
- **Q3 — Per-Turn Forking:** `"Fork from here"` action on every assistant message bubble + existing `/branch` and drawer branch.
- **Q4 — Permissions & Escalations:** Always keep `agy acp --dangerously-skip-permissions` on Android (zero prompts for normal edits, shell commands, and MCP calls); show an interactive **Allow/Deny bottom sheet + multi-edit diff preview** only for `agy`'s 5 forced escalations (protected commands, one-time-only scopes, explicit `ask` rules/`force_ask` hooks, MCP elicitations, and Enterprise policies).
- **Q5 — Drawer Organization:** Stay on **single-process `agy acp`** (no `agy server` migration, no `agy --hub` launcher). Add **Pin / Star / Archive / Groups** in the mobile drawer.
- **Q6 — Remote Control:** **Skipped** for `v1.10.0`.
- **Q7 — Settings → Plugins Manager:** **Full** screen: list installed, enable/disable/uninstall, install by name (`plugin[@marketplace]`) or `https://github.com/...` URL, plus mandatory **hook-review bottom sheet** before enabling/installing plugins with hooks.
- **Q8 — Context & Quota Controls:** **Live Context % & active model Quota badge** in header/composer only (no Orchestrator pickers, AI Credits toggle, or auto-compaction threshold UI).
- **Q9 — Swarms / Subagents UX:** **Lightweight live Swarm/Subagent status strip** (active workers + models, tap to inspect child conversation; no full Swarm Board modal).

---

## 2. Mobile UI Layout Architecture

```mermaid
flowchart TD
    TopBar["Top Bar: Drawer | Workspace | Live Pill 'ctx 38% · 96%'"]
    Strip["Swarm / Subagent Strip (hidden when idle)\n[Research · Flash] [Audit · Pro]"]
    Chat["Chat Viewport\nAssistant Bubbles + 'Fork from here' action"]
    Steps["Pinned Checklist Pill (hidden when idle)\n'3/7 steps · Running tests' [v]"]
    Comp["Composer: Attach (Images/PDF/Docs/Audio/Video) | Terminal | / | Send"]
    Sheets["Bottom Sheets (z-index: 30+)\n• Permission & Multi-Edit Diff\n• Context & Quota Breakdown\n• Child Agent Inspector\n• Hook Security Review\n• Drawer Row Actions"]

    TopBar --> Strip --> Chat --> Steps --> Comp
    Chat -.-> Sheets
    TopBar -.-> Sheets
    Strip -.-> Sheets
```

> **Touch & Stacking Standard (`SYS-09`):** All interactive pills, buttons, and chips enforce minimum `44px × 44px` touch targets, `touch-action: manipulation`, explicit `z-index: 10+` (`15` for pinned strips, `30+` for bottom sheets), and dual `click` + `touchend` binding where inside input wrappers.

---

## 3. Feature Specifications

### Feature 1 (Q1): Full Multimodal Attachments & Media-Only Prompts (`agy 1.5.27`, `1.6.1`, `1.6.2`)

#### 3.1.1 Capabilities & Upload Transport
- **Supported types:**
  - **Images:** `image/png`, `image/jpeg`, `image/webp`, `image/gif`
  - **Audio:** `audio/*` (`.mp3`, `.wav`, `.m4a`, `.ogg`, `.flac`, `.aac`)
  - **Video:** `video/*` (`.mp4`, `.mov`, `.webm`)
  - **PDF:** `application/pdf`
  - **Office / OpenDocument & text:** `.docx`, `.xlsx`, `.pptx`, `.odt`, `.ods`, `.odp`, `.csv`, `.txt`, `.md`
- **Loopback Chunked Binary HTTP Upload (`ARCH-V110-04`):**
  - Because `server.py` runs on `websockets`' monkeypatched `_patched_request_parse()` (`server.py:51-100`, `MAX_REQUEST_BODY_SIZE = 16 MiB`, which buffers a single HTTP body in RAM), do **not** send a single 25–64 MiB multipart body.
  - Add `POST /api/upload/chunk` (plus small single-shot `POST /api/upload` for files `<= 4 MiB`) guarded by `X-Agy-Auth: <AUTH_TOKEN>` and `is_valid_local_origin()`.
  - Frontend slices files into **2–4 MiB raw binary chunks** sent with `X-Upload-Id`, `X-Chunk-Index`, `X-Total-Chunks`, `X-File-Name`, and `Content-Type` headers. Backend appends each chunk directly to `UPLOADS_DIR/<uuid>_<safe_name>.part` (`0o600`), keeping peak RAM under **~8 MiB** even for 25–64 MiB uploads, then atomically renames on the final chunk and returns unified attachment metadata (`name`, `safe_name`, `path`, `url`, `size`, `mime_type`).
  - Fix `_patched_request_parse()` (`server.py:72-80`) so any request with `Content-Length > MAX_REQUEST_BODY_SIZE` fails explicitly with **`413 Payload Too Large`** (closing cleanly) instead of silently setting `body = b""` and leaving unread bytes on the socket.
  - Guard `GET /uploads/<name>` (`server.py:11610`) with `is_request_authorized()` (supporting `?auth=<token>` for `<img>`/`<video>` preview URLs) and include `UPLOADS_DIR` in `get_storage_status_sync()`.
  - Keep small legacy base64 WS attachments (`<= 4 MiB`) working for backward compatibility.
- **Android File Chooser (`MainActivity.kt:244-274`):**
  - Preserve existing `onShowFileChooser()` `*/*` normalization (ensures DocumentsUI never greys out `.md`, `.docx`, `.m4a`, etc.).
  - Update `<input type="file" multiple>` `accept` attribute in `index.html` to advertise supported MIME types + extensions.

#### 3.1.2 Media-Only Prompts
- In `index.html` (`L8813`) and `server.py` (`L13430-L13440`), allow submitting when `prompt` is empty AND `saved_attachments` is non-empty.
- Render `"(attached media)"` in drawer previews, transcript fallback labels, and rewind pickers (matching `agy 1.6.1`).

#### 3.1.3 ACP `session/prompt` Content Blocks (`server.py:8606-8616`)
Verify exact block format in Phase 0 fixture capture on `agy >= 1.6.6` (`ARGON-09`):
- **Images (`image/*`):** `{"type": "image", "data": "<b64>", "mimeType": att["mime_type"]}`
- **Audio (`audio/*`):** `{"type": "audio", "data": "<b64>", "mimeType": att["mime_type"]}` (only when `promptCapabilities.audio` is advertised in `initialize`; otherwise fall back to file path reference)
- **PDF & Video (`application/pdf`, `video/*`):** `{"type": "resource", "resource": {"uri": "file://" + att["path"], "mimeType": att["mime_type"], "blob": "<b64>"}}` (verify in Phase 0 whether `agy >= 1.6.6` accepts `file://` URI resources without inline `blob` for large files, and confirm inline JSON-RPC stdin buffer limits so oversized items degrade cleanly to path references without OOM).
- **Office / OpenDocument & text files:** pass path reference in the text prompt block so `read_file` multimodal slicing (`1.6.1` `DocumentOptions`, `SpreadsheetOptions`) reads pages/sheets on demand without bloating the prompt payload.

#### 3.1.4 Validation & Resource Guards
- Enforce per-file cap (`25 MiB` default mobile safety cap, configurable up to `64 MiB` total encoded budget matching `agy 1.6.2`).
- Validate magic bytes for images/PDF/MP4/MOV; reject 0-byte files and **zero-duration MP4/MOV** rollover files up front (`agy 1.5.31`) using a **pure-Python ISO BMFF `moov → mvhd` box parser** (`struct`, ~40 lines — no `ffprobe` dependency on Android) with a clear toast message.
- Prune `UPLOADS_DIR` files older than 7 days (unless referenced by a pinned/starred conversation) inside `run_storage_cleanup_sync()`, and clean abandoned `.part` chunks older than 1 hour.

---

### Feature 2 (Q2): Pinned Live Step Checklist Pill (`update_steps`, `agy 1.5.16`)

#### 3.2.1 Backend Event Parsing (`server.py:9592-9697`)
- Support **both** wire representations (verified in Phase 0 on live `agy >= 1.6.6`):
  1. `tool_call` / `tool_call_update` with `name == "update_steps"`, parsing `args.get("steps")` list of `{"title": str, "status": "pending"|"in_progress"|"done"|"skipped"|"failed"}`.
  2. Native ACP `sessionUpdate == "plan"` notifications (`update.get("entries")`), normalizing entry statuses into the same canonical step structure.
- Store `ctx.active_steps` on `SessionExecutionContext` and include active `steps` inside `session_history` and WebSocket initial state sync (so switching sessions or reconnecting WebView restores the live checklist immediately).
- Broadcast:
    ```json
    {
      "type": "steps_updated",
      "conversation_id": "<cid>",
      "steps": [{"title": "...", "status": "done"}],
      "done_count": 3,
      "total_count": 7,
      "failed_count": 0,
      "skipped_count": 0,
      "all_finished": false
    }
    ```
  - Suppress redundant verbose tool cards for `update_steps` in chat (or keep a single subtle collapsed line).

#### 3.2.2 Mobile UI (`index.html`)
- Pinned bar directly above composer wrapper (`z-index: 15`, `min-height: 44px`, `touch-action: manipulation`):
  - **Collapsed:** status icon (spinner while active, check/warn when finished) + `3/7 steps` + active `in_progress` step title (truncated with ellipsis) + chevron.
  - **Expanded:** compact card showing up to 7 rows (`max-height: 220px; overflow-y: auto`) with distinct icons for `pending`, `in_progress`, `done`, `skipped`, and `failed`.
  - **Auto-hide:** smoothly collapses/hides 3 seconds after `all_finished == true` (if no failures), or immediately on user dismiss (`×`). Re-appears if a new `update_steps` call arrives.

---

### Feature 3 (Q3): Per-Turn `"Fork from here"` Chat Bubble Action (`agy 1.5.23`, `1.5.28`)

#### 3.3.1 Data Tracking & UI Trigger
- Bind `data-message-id="<msg_id>"` on every assistant message bubble from **both** live streaming (`agent_token` / `agent_thought` / `turn_complete`, captured in Spec 02 Section 3.3) **and** historical loads (`load_session_history()` extracting persisted per-step `messageId` from `transcript.jsonl` / `conversations/<cid>.db`, verified in Phase 0) so `"Fork from here"` remains available after switching chats or restarting the app.
- In the assistant bubble action bar (alongside Copy, and mirrored in `bubbleActionSheet` for long-press parity), render a `44px × 44px` icon/label button **`Fork`** (`aria-label="Fork from here"`) whenever `messageId` is available.
- Keep existing `/branch` slash command and drawer **Branch** action for full-session forking.

#### 3.3.2 WebSocket Protocol & UX Flow
- Client sends:
  ```json
  {
    "type": "fork_conversation",
    "conversation_id": "<cid>",
    "message_id": "<msg_id_or_null>",
    "title": "<optional custom title>"
  }
  ```
- Backend invokes Spec 02's ACP `session/fork` (with `_meta.jetbrains.air.fork.messageId` when `message_id` is non-null).
- Returns `session_history` + `config_updated` with `force_switch: true` targeting the newly created `new_cid`, plus a toast banner: *"Forked into new branch — tap to return to original."*
- On `-32602` (messageId unavailable for an older pre-1.5.28 message), show a clear warning toast offering a full-session fork instead.

---

### Feature 4 (Q4): Escalated Permission Bottom Sheet & Multi-Edit Diff Preview (`agy 1.5.2`, `1.5.22`, `1.5.25`, `1.6.4`, `1.6.7`)

#### 3.4.1 Backend Request Queue (`server.py:8212-8230`)
- **`agy acp` always launches with `--dangerously-skip-permissions`** (no sandbox-less prompting on every shell command on Android; normal reads, edits, builds, and MCP tools run silently). `plan` mode is applied via `session/set_config_option("mode", "plan")` without dropping the flag.
- The bottom sheet opens **only** when `agy >= 1.6.6` emits `session/request_permission` for one of the 5 forced escalations: (1) built-in protected commands (`1.5.2+`), (2) one-time-only approval scopes (`1.6.7+`), (3) user-authored `ask` rules in `settings.json` or `PreToolUse` `force_ask` hooks (`1.5.30+`), (4) interactive MCP elicitations (including `ask_question` chains per `1.6.4`), or (5) Gemini Enterprise admin policies (`1.5.2+`).
- On `session/request_permission`, store an `asyncio.Future` in `self._pending_permissions[(cid, rpc_req_id)]` and **spawn an independent `asyncio.create_task()`** to await the future and write the JSON-RPC response under `self._acp_stdin_lock` (NEVER awaiting inline inside `_consume_stdout_stream()`, which would deadlock all concurrent ACP sessions).
- Emit a high-priority native Android notification (`emit_native_notif_event({"event": "permission_request", ...})`) if backgrounded, and re-emit unresolved `_pending_permissions` during WebSocket connect/reconnect (`ws_handler`) so returning to the app restores the sheet.
- Build sanitized display payload (`ARCH-V110-03`):
  - Escape tabs (`\t`), bare CR (`\r`), control/ESC bytes (`\x1b`), Unicode bidi/format chars, and replacement/invalid bytes as visible escapes (matching `agy 1.6.7`).
  - Include `autoReview` escalation reason from `_meta.antigravity.autoReview` (`1.5.25`), e.g. `protected_command`, `one_time_scope`, `user_ask_rule`, `mcp_elicitation`, or `enterprise_policy`.
  - Extract multi-edit diff sections (`[{path, old_text, new_text}]`) for atomic `edit_file` prompts (`1.5.22`).
  - Forward ACP `options[]` (`optionId`, `name`, `kind`).
- Broadcast:
  ```json
  {
    "type": "permission_request",
    "request_id": "<cid>:<rpc_req_id>",
    "conversation_id": "<cid>",
    "tool_name": "run_command",
    "reason": "Protected command requires confirmation",
    "target_display": "<escaped command or path>",
    "diffs": [],
    "options": [{"optionId": "...", "name": "Allow once", "kind": "allow_once"}]
  }
  ```
- Client replies:
  ```json
  {
    "type": "permission_response",
    "request_id": "<cid>:<rpc_req_id>",
    "option_id": "<selected_option_id_or_null>"
  }
  ```
- **Lifecycle safety:** When `session/cancel`, `session/close`, or turn end occurs, cancel all pending permission futures for that `cid`, emit `permission_dismissed`, and reply `{"outcome": {"outcome": "cancelled"}}` (`1.5.1`, `1.5.31`). If no WS client connects within a configurable timeout (default `300s`), **fail closed** (cancel/reject).
- **Chained `ask_question` prompts (`1.6.4`):** Clear the permission sheet as soon as the user responds so a subsequent `ask_question` modal opens immediately without stacking collisions.

#### 3.4.2 Mobile Bottom Sheet (`index.html`)
- `z-index: 35`, safe-area padding (`env(safe-area-inset-bottom)`), scrollable body, sticky action buttons (`min-height: 44px`).
- Shows escalation badge, tool name, monospaced scrollable escaped command/path block, and collapsible per-section unified diff blocks for multi-edit `edit_file` requests.
- Renders action buttons dynamically from ACP `options[]` (`Deny` muted/red, `Allow Once` primary, `Allow Always` secondary).

---

### Feature 5 (Q5): Drawer Conversation Organization — Pin, Star, Archive & Groups

#### 3.5.1 Storage Model (Single-Process `agy acp`)
No `agy server` daemon is added. Store organization metadata in `app_settings.json` under `"conversation_org"`:
```json
{
  "pinned": ["<cid1>"],
  "starred": ["<cid2>"],
  "archived": ["<cid3>"],
  "groups": [
    {"id": "grp-abc123", "name": "AgyStudio", "color": "#4f8cff", "collapsed": false}
  ],
  "session_groups": {
    "<cid1>": "grp-abc123"
  }
}
```
- Protect all writes to `app_settings.json` with a dedicated `APP_SETTINGS_LOCK` + `atomic_write_secure()` so concurrent pin/star/group updates and turn metadata (`last_active_cid`, `session_workspaces`) never race or corrupt JSON.
- Update `list_conversations(limit=100)` (`server.py:5747`) to **expose `group_id`** (already selected in SQL at `L5765`/`L5778`) for first-load seeding AND **union-fetch** all conversation IDs referenced in `conversation_org` (`pinned | starred | archived | session_groups`) so older organized threads are never hidden past the 100-row recency limit.
- When a conversation is deleted, automatically prune its ID from `conversation_org` (`pinned`, `starred`, `archived`, `session_groups`).
- Add a dedicated `"## Section: Conversation Organization"` section (`conversation_org` category, enabled by default) to `generate_config_export_bundle()` and `restore_configurations_bundle()` (`server.py:4980-5028`, `13278`) so Pin/Star/Archive/Groups survive `.agy.md` encrypted backup/restore (`v1.6.3` Spec 03 Scrypt + AES-256-GCM compatibility).
- Expose pinned and starred sets to Spec 02's explicit-ID `agy conversations clean` guard so pinned/starred sessions are never auto-deleted.

#### 3.5.2 Mobile Drawer UX (`index.html`)
- **Top filter pills** (horizontal row, `min-height: 44px` touch zone): `All` | `★ Starred` | `Archived (N)`.
- **Ordered sections:**
  1. **Pinned** (always at top when non-empty)
  2. **Groups** (collapsible folder headers with count badge + `+ New Group` action)
  3. **Recent** (ungrouped, non-archived conversations)
- **Per-row `⋮` action button (`44px × 44px`):** Opens a bottom sheet with:
  - Pin / Unpin
  - Star / Unstar
  - Move to Group… (shows group list + Remove from Group + Create New Group)
  - Rename
  - Branch (`session/fork`)
  - Archive / Unarchive
  - Delete (with confirmation)

#### 3.5.3 WebSocket Messages
- `update_conversation_org` (`conversation_id`, `action`: `pin|unpin|star|unstar|archive|unarchive|move_group`, `group_id`)
- `manage_conversation_group` (`action`: `create|rename|delete|toggle_collapse`, `group_id`, `name`, `color`)
- Broadcasts updated `session_list` with `org` fields (`pinned`, `starred`, `archived`, `group_id`) and `groups[]`.

---

### Feature 6 (Q7): Full Settings → Plugins Manager (`agy 1.5.30`, `1.6.1`, `1.6.2`, `1.6.4`)

#### 3.6.1 Backend CLI Wrapper & Safety (`ARCH-V110-02`)
Add async handlers in `server.py` invoking `AGY_BIN` via `asyncio.create_subprocess_exec` with `_clean_glibc_env()` and strict timeouts (`15s` list/validate/toggle, `60s` install):
- `plugins_list` → `agy plugin list --json` (normalize empty/installed list, mark plugins with hooks or pending sign-in).
- `plugins_validate` → `agy plugin validate <target> --json` (surfaces Agent Plugins 1.1.0, `auth.json`, `hooks.json`, and theme validation results per `1.6.4`).
- `plugins_install` → `agy plugin install <target>` where `<target>` is strictly validated:
  - Either safe plugin identifier (`^[a-zA-Z0-9._-]+(@[a-zA-Z0-9._-]+)?$`), OR
  - Canonical `https://github.com/<owner>/<repo>` URL (reject `http://`, embedded credentials, whitespace, control chars, shell metacharacters, `..`, or arbitrary local paths outside permitted workspace). Verify in Phase 0 whether `agy >= 1.6.6` accepts raw GitHub URLs directly on `install` or requires marketplace/zip/staged clone.
- `plugins_enable` / `plugins_disable` / `plugins_uninstall` → validate plugin name with strict allowlist (`^[a-zA-Z0-9._ -]+$`, no `/`, `\`, `..`, NUL, or leading `-`). Verify target folder stays within plugin root via `os.path.realpath()` + `os.path.commonpath()` (`1.5.2`, `1.6.1`, `1.6.4`).
- **ACP daemon reload:** Verify in Phase 0 whether `agy acp` hot-reloads newly enabled/disabled plugins; if not, recycle `agy acp` when idle (or prompt to reload) after plugin state mutations.

#### 3.6.2 Mandatory Pre-Activation Hook Security Review Bottom Sheet (`agy 1.6.2`)
Never allow `agy plugin install` to activate hooks before user review:
1. **Pre-install inspection (remote targets):** Run read-only `agy plugin validate <target> --json` (which fetches to a temporary folder without installing or running anything) and/or stage-inspect `hooks.json` **before** calling `agy plugin install` (or pass `--disabled` if supported on `1.6.6+`, verified in Phase 0). For already-installed disabled plugins being enabled, inspect the installed `hooks.json` on disk.
2. Backend parses `hooks.json` (read-only, bounded `<= 256 KiB`, classic or Agent Plugins 1.1.0 portable format `1.6.1`) and extracts all hook entries (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`), matchers, and exact command strings (ANSI/control/bidi chars visibly escaped).
3. Backend emits `{"type": "plugin_hook_review", "plugin_name": "...", "action": "enable"|"install", "hooks": [...], "review_token": "<nonce>"}`.
4. Mobile UI displays a dedicated **Hook Security Review** bottom sheet listing every command that will execute, a clear warning badge, and two distinct `44px` buttons: **Cancel** and **Approve Hooks & Enable** (never auto-focused or triggered by keyboard Enter; mirrors `agy 1.6.4`'s explicit-confirmation principle).
5. Backend requires the matching single-use `review_token` before proceeding with final install/enable.

#### 3.6.3 Plugin OAuth Sign-In (`SYS-07`)
- When a plugin indicates sign-in required (`1.5.3`, `1.5.29`), show a **`Sign in required`** badge with a button that validates the OAuth URL (`https://` only, no embedded credentials or metacharacters per `1.6.0`/`1.6.1`) and opens it via `AndroidApp.openUrl()` (never raw `window.open`).

#### 3.6.4 Settings Hub UI (`index.html`)
- Add **Plugins** row under the Extensions/Integrations section in Settings Hub.
- View shows: **Installed Plugins** list (name, version, source, enabled toggle, hooks badge, OAuth status, Uninstall button) + **+ Install Plugin** button opening an input sheet (`name`, `name@marketplace`, or `https://github.com/...`).

#### 3.6.5 Backup & Restore Integration (`.agy.md` Export/Import for Plugins & Cross-Tool Agent Skills)
Extend the encrypted `.agy.md` backup/restore subsystem (`generate_config_export_bundle()`, `restore_configurations_bundle()`, and **Settings → Backup & Restore** in `index.html`) so user-installed plugins and cross-tool `~/.agents/skills/` survive device migrations without bypassing hook security:

1. **UI & Protocol Parity (`index.html` + `server.py`):**
   - Add a **Plugins** checkbox (`chkExportPlugins`, checked by default, alongside `chkExportOrg` for `conversation_org`) in **Settings → Backup & Restore**.
   - Update `validateExportMarkdown()` tallies, `renderImportConfirmSheet()`, and the restore completion summary card to count and report **Plugins** (including any queued `pending_hook_review` entries) alongside **Custom & Agent Skills** and **Conversation Organization**.
   - Update the `.agy.md` export preamble (`DIRECTORY BOOTSTRAP` and `CRITICAL ZERO-OVERWRITE INVARIANT`) to list `~/.agents/skills`, `~/.gemini/config/plugins`, `~/.agents/plugins`, and `conversation_org`.

2. **Plugins Export (`## Section: Plugins`, `plugins` category):**
   - Export **user-installed plugins only** from `~/.gemini/config/plugins/` and `~/.agents/plugins/`. Strictly **exclude** built-in plugins under `~/.gemini/antigravity-cli/builtin/plugins/` (e.g., `swarm`).
   - Record a JSON manifest block containing per-plugin entries with:
     - `dir_name` (plugin directory name under the plugins root)
     - `root` (`~/.gemini/config/plugins` or `~/.agents/plugins`)
     - `name` & `version` (from `plugin.json`)
     - `enabled` (boolean resolved from `agy plugin list --json` / `~/.gemini/config/config.json["plugins"][dir_name]["enabled"]`)
     - `install_target` (optional; persisted in `app_settings.json["plugin_sources"][dir_name]` when installed via **Settings → Plugins**, or validated `https://github.com/<owner>/<repo>` from `plugin.json["repository"]`)
     - `has_hooks` (boolean; whether root `hooks.json` or staged extension hooks exist)
   - For **local-only plugins** (no verified remote `install_target`), recursively bundle text files (`#### File: \`rel/path\``) while excluding `.git/`, `node_modules/`, `__pycache__/`, dotfiles, symlinks, binary files, and OAuth credential files, bounded at `<= 256 KiB` per file and `<= 2 MiB` per plugin.
   - **Never** export plugin OAuth tokens, refresh tokens, or unrelated credentials.

3. **Plugins Restore (`restore_configurations_bundle()`, `## Section: Plugins`):**
   - **Zero-Overwrite Invariant:** If `<root>/<dir_name>` already exists on disk, skip it and record `[PRESERVED]` (`summary["plugins"]["preserved"]`).
   - **Path & Target Hardening (`ARCH-V110-02`):** Validate `dir_name` against `^[a-zA-Z0-9._-]+$` (reject `/`, `\`, `..`, NUL, and leading `-`). Confine every destination file with `os.path.realpath()` + `os.path.commonpath()` / `is_relative_to()` inside `~/.gemini/config/plugins/` or `~/.agents/plugins/` (rejecting traversal and symlinks). Enforce Feature 6's strict allowlist plus `GIT_TERMINAL_PROMPT=0` and `stdin=DEVNULL` for remote `install_target` values.
   - **Mandatory Hook Security Gate on Restore (`ARCH-V110-02`):**
     - **Never** auto-enable or auto-activate a restored plugin containing `hooks.json` (root or staged extension hooks).
     - **Local-bundled plugin with `hooks.json`:** Write `~/.gemini/config/config.json["plugins"][dir_name] = {"enabled": false}` **first** (before writing plugin files to disk, because `config.json` overrides `agy`'s default-enabled behavior), restore its files in disabled state, and append it to `summary["plugins"]["pending_hook_review"]` so the user must explicitly approve it in the **Hook Security Review** bottom sheet.
     - **Remote-source plugin (`install_target`):** Run read-only `agy plugin validate <target> --json` (or staged inspection) **before** calling `agy plugin install` (since `agy 1.6.7` has no `--disabled` flag). If hooks are present, **do not invoke `agy plugin install` automatically** during restore — queue it in `summary["plugins"]["pending_hook_review"]` with its `install_target` and hook list for explicit approval via the **Hook Security Review** sheet.
     - **Hook-free plugins:** Restore/install cleanly and apply their exported `enabled`/`disabled` state via `agy plugin enable` / `disable` (or `~/.gemini/config/config.json`).
   - Surface a `"Sign in required"` note in the restore summary for any restored plugin declaring `auth.json` / OAuth requirements.

4. **Cross-Tool Agent Skills (`~/.agents/skills/`) & Versioned Skills (`## Section: Custom Skills`, `skills` category):**
   - **Export:** Extend `"skills"` export in `generate_config_export_bundle()` to scan **both** `GLOBAL_SKILLS_DIR` (`~/.gemini/config/skills/`) **and** `CROSS_TOOL_SKILLS_DIR` (`~/.agents/skills/`), strictly excluding `BUILTIN_SKILLS_DIR` and workspace-local `.agents/skills/`. Support both depth-1 (`<root>/<slug>/SKILL.md`) and depth-2 versioned (`<root>/<pkg>/<ver>/SKILL.md`, per Spec 01 `§3.5`) directories, skipping escaping symlinks (`os.path.commonpath`), `__pycache__`, and dotfiles. Preserve the exact original root and relative folder in `- **Folder**: \`~/.gemini/config/skills/<path>/\`` or `- **Folder**: \`~/.agents/skills/<path>/\``.
   - **Restore:** Extend `## Section: Custom Skills` restore in `restore_configurations_bundle()` to resolve the target root from `- **Folder**:` (strictly allowlisting only `~/.gemini/config/skills/...` and `~/.agents/skills/...`, defaulting to `GLOBAL_SKILLS_DIR` for legacy `.agy.md` bundles). Validate depth-1 (`<slug>`) and depth-2 (`<pkg>/<ver>`) segments against `SKILL_NAME_RE` / `SKILL_VERSION_RE` with `os.path.commonpath()` confinement, preserve existing directories (`[PRESERVED]`), and broadcast refreshed `skills_list` afterward.

---

### Feature 7 (Q8): Live Context % & Active Model Quota Pill (`agy 1.5.8`, `1.5.17`, `1.5.22`, `1.5.30`, `1.5.31`, `1.6.5`)

#### 3.7.1 Pill Placement, Display & Polling Cadence
- Place a compact touch pill (`min-height: 44px`, `touch-action: manipulation`) next to the Model pill in the header/composer config bar:
  - Example: `ctx 38% · 96%` (or `ctx 38%` alone when quota bars are unavailable, e.g. `GEMINI_API_KEY` or enterprise account without quota visibility).
  - On a brand-new draft session (0 tokens), render `ctx 0% · 96%` (or quota-only `96%` if preferred) — never `NaN%` or `undefined`.
- **Polling cadence:** Trigger non-blocking `agy usage --json` on initial WebSocket connect, refresh opportunistically after turn completion (honoring the 45s cache TTL), and allow manual refresh from the sheet (debounced 5s).
- **Color thresholds:**
  - Context `%`: green `< 70%`, amber `70%–85%`, red `> 85%`.
  - Quota `%`: normal `> 30%`, amber `10%–30%`, red `<= 10%`.
- **Deterministic 3-tier governing bucket resolution (`1.6.5`):**
  1. Match `model.quota_bucket` if exposed by `agy models`.
  2. Otherwise match active model family (`gemini`/`argon` → Gemini, `claude` → Claude, `gpt`/`oss` → OpenAI) against `group.name` and `group.description` from `agy usage --json`.
  3. If still unmatched, fall back to hiding the inline quota `%` (while still showing all groups inside the bottom sheet) rather than displaying the wrong family's quota. Within the matched group, display the **tightest** (lowest `remaining_fraction`) active bucket between `5h` and `weekly`.

#### 3.7.2 Context & Quota Bottom Sheet
Tapping the pill opens a mobile bottom sheet containing:
- **Context Window:** Progress bar (`used_tokens / limit_tokens`, aligned with auto-compaction ceiling per `1.5.30`), cumulative session tokens, and a 1-tap **`Compact Now`** button (dispatches `/compact`).
- **Account Quotas:** Per-group `5h` and `Weekly` remaining bars with human-readable reset countdowns (`in 4h 57m`, `in 5d 2h` per `1.5.17`).
- **Refresh** button triggering fresh `agy usage --json` (bypassing 45s cache once, debounced 5s).

---

### Feature 8 (Q9): Lightweight Live Swarm / Subagent Status Strip (`agy 1.5.3`, `1.5.5`, `1.5.9`, `1.5.26`, `1.6.1`)

#### 3.8.1 Backend Child-Agent Discovery
- Watch active child conversations tied to the currently viewed `cid`:
  - Track ACP `tool_call` / `tool_call_update` records for `invoke_subagent`, `swarm`, and `run_workflow` (which expose child `conversation_id` per `1.5.26`).
  - Supplement by querying `conversation_summaries.db` (read-only) for `parent_conversation_id = active_cid`, **filtering strictly** to active/in-turn child agents (`not_fully_idle = 1` or status active, or child ID seen in current turn's subagent/swarm/workflow tool calls) so legacy branched conversations (which `branch_conversation()` at `server.py:6349` also links via `parent_conversation_id`) are **never** misclassified as subagents.
- Broadcast lightweight updates (throttled `<= 1 Hz`):
  ```json
  {
    "type": "subagents_updated",
    "conversation_id": "<parent_cid>",
    "kind": "subagents",
    "items": [
      {
        "child_id": "<child_cid>",
        "label": "research: Codebase Researcher",
        "model": "Flash",
        "status": "working",
        "blocked_tool": null,
        "elapsed_sec": 14
      }
    ]
  }
  ```
- Sanitize all labels for control/bidirectional Unicode characters (`1.6.1`).

#### 3.8.2 Mobile Status Strip & Read-Only Inspector Sheet
- Hidden automatically when `items` is empty.
- When active, renders a compact horizontally scrollable strip (`min-height: 44px`, `z-index: 14`) above the chat/composer showing e.g. `2 subagents` + chips (`research: Codebase · Flash · 14s`, `Blocked · AskQuestion`).
- Tapping a chip opens a **read-only Child Agent Inspector Bottom Sheet** streaming the tail (last ~50 steps) of `brain/<child_cid>/.system_generated/logs/transcript.jsonl` plus latest tool status. (Because subagents run in-process inside `agy acp` rather than as killable child PIDs, only expose a per-child **Stop** button if Phase 0 verifies `agy acp` supports `session/cancel` targeting a child `sessionId`; otherwise keep the inspector strictly read-only and stop via the parent turn's abort button.)

---

## 4. Explicit Non-Goals & Deferred Capabilities (Per User Interview)

The following `agy 1.5.x`–`1.6.x` features are **explicitly excluded** from `v1.10.0`:
- **Shared local server (`agy server`) & `ConversationService` migration** — staying on single-process `agy acp` (Q5).
- **Embedded Google Web UI (`agy --hub` / `--hub-port`)** — excluded (Q5).
- **Remote Control (`agy remote-control` WebRTC daemon)** — deferred (Q6).
- **In-composer Voice Note Recorder button** — excluded (Q1; audio files attach via file picker).
- **Orchestrator Planner/Executor role pickers** — excluded (Q8).
- **AI Credits (`useG1Credits`) toggle & Plan management** — excluded (Q8).
- **Auto-compaction threshold setting (`AGY_CLI_AUTO_COMPACT_OVERRIDE`)** — excluded (Q8).
- **Full multi-pane Swarm Board modal** — excluded (Q9; lightweight status strip + inspector sheet only).

---

## 5. Acceptance Criteria

- [ ] **AC-3.1 (Q1):** Users can attach Images, PDFs, Office/OpenDocument files, Audio, and Video via chunked binary `POST /api/upload/chunk` (returning `413` above cap, `GET /uploads/` auth-guarded) and send media-only prompts with empty text; 0-byte and zero-duration MP4/MOV files are rejected cleanly via pure-Python `moov/mvhd` parsing.
- [ ] **AC-3.2 (Q2):** `update_steps` calls and/or ACP `plan` updates drive the pinned collapsible pill above the composer (`N/M steps`), persisting across session switch and WS reconnect, and auto-hiding 3s after completion.
- [ ] **AC-3.3 (Q3):** Every assistant bubble with a `messageId` (both live-streamed and reloaded from history) shows a `44px` **Fork** action invoking ACP `session/fork` and switching to the new branch.
- [ ] **AC-3.4 (Q4):** Normal file edits, shell commands, and MCP calls remain completely silent under `--dangerously-skip-permissions`; the mobile Allow/Deny sheet (with visible-escaped command text, multi-edit diff previews, non-blocking async task, native notification, and reconnect re-hydration) opens only on `agy`'s 5 forced escalations, failing closed on cancel or disconnect.
- [ ] **AC-3.5 (Q5):** Drawer displays **Pinned**, collapsible **Groups**, and **Recent** with `All` / `Starred` / `Archived` filters (union-fetching organized chats beyond the 100-row limit); metadata persists under `APP_SETTINGS_LOCK` + atomic write in `app_settings.json`, cleans up on delete, and survives `.agy.md` encrypted backup/restore.
- [ ] **AC-3.6 (Q7):** **Settings → Plugins** lists, enables, disables, uninstalls, and installs plugins (`name[@marketplace]` or `https://github.com/...`); any plugin with `hooks.json` is inspected **before** activation and requires explicit approval via the Hook Review Bottom Sheet with single-use nonce before enabling.
- [ ] **AC-3.7 (Q8):** Header/composer pill populates on launch and displays live `ctx XX% · YY%` using deterministic 3-tier family matching (hiding quota `%` cleanly when unavailable, zero `NaN%` on draft), opening the Context & Quota bottom sheet with 1-tap `Compact Now` and formatted reset countdowns.
- [ ] **AC-3.8 (Q9):** Active subagents/swarm workers (excluding normal branched conversations) display in the lightweight status strip with sanitized `type: role` + model badge; tapping opens the read-only Child Agent Inspector sheet.
- [ ] **AC-3.9 (Mobile & Security):** All new buttons/pills meet `44px` minimum height, `z-index: 10+`, `touch-action: manipulation`, and plugin OAuth URLs route strictly through `AndroidApp.openUrl()`.
- [ ] **AC-3.10 (Backup & Restore — Plugins & Agent Skills):** `.agy.md` export/restore includes user-installed plugins (`## Section: Plugins`, excluding built-in plugins and OAuth secrets) and both `~/.gemini/config/skills/` and `~/.agents/skills/` (including depth-2 versioned skills under `## Section: Custom Skills`) with Backup & Restore UI checkboxes/tallies. Existing entries report `[PRESERVED]`; local plugins with `hooks.json` are pre-disabled in `config.json` before files land on disk, remote plugins with hooks are queued in `pending_hook_review` instead of auto-installed, and skill paths enforce `SKILL_NAME_RE`/`SKILL_VERSION_RE` + `commonpath` confinement while keeping legacy `.agy.md` backups restoring cleanly to `~/.gemini/config/skills/`.

---

## 6. Manual Verification & Regression Test Cases (Post-Implementation)

> All test cases below are designed for direct touch-UI execution inside Antigravity Studio on Android (no terminal required).

### 6.1 Feature Verification Tests

- **MT-3.1 — Full Multimodal Attachments & Media-Only Prompts (Feature 1)**
  - **Steps:**
    1. Attach a **PDF** and ask the agent to summarize page 1.
    2. Attach an **Office/OpenDocument** file (`.docx` or `.xlsx`) and ask for its contents.
    3. Attach an **Audio** clip (`.mp3` or `.m4a`) and a short **Video** clip (`.mp4`, ~5–15 MB) in separate turns.
    4. Attach an image or PDF with **completely empty prompt text** and tap **Send**.
  - **Expected:** Android DocumentsUI allows selecting all file types (none greyed out); uploads complete smoothly without WebView freezes or crashes; media-only prompt sends cleanly and displays `"(attached media)"` in drawer preview and history; agent accurately inspects each media type.

- **MT-3.2 — Upload Validation Guards (Oversized, 0-Byte & Zero-Duration Media)**
  - **Steps:** Attempt to attach (a) a 0-byte file, (b) a file exceeding the 25 MiB default safety cap, and (c) a corrupted/zero-duration `.mp4` file (if available).
  - **Expected:** Each invalid file is rejected up front with a clear toast error message; the chat composer recovers cleanly and subsequent normal turns are not wedged.

- **MT-3.3 — Pinned Live Step Checklist Pill (`update_steps`, Feature 2)**
  - **Steps:** Ask the agent to perform a multi-step task (e.g., `"Create a 4-step checklist using update_steps and execute each step"`). Tap the pinned pill above the composer to expand it, tap again to collapse, switch to another session and switch back mid-turn, then wait for all steps to finish.
  - **Expected:** Pill sits cleanly above the composer (`>= 44px` touch height) without blocking input typing, shows live `N/M steps` + active step title, expands/collapses smoothly, restores properly when switching sessions, and auto-hides ~3 seconds after all steps complete (or immediately on `×` dismiss).

- **MT-3.4 — Per-Turn `"Fork from here"` Action (Feature 3)**
  - **Steps:** In a conversation with at least 3 assistant turns, tap **Fork** on **Turn 1's** assistant bubble. Verify the new branch opens, then switch away, restart the app, reopen the original conversation, and verify **Fork** is still usable on historical bubbles.
  - **Expected:** Fork creates a new branch truncated at Turn 1 (Turn 2 and Turn 3 are excluded from the branch's context), switches directly to the branch with a toast offering to return to the original, and leaves the original conversation untouched.

- **MT-3.5 — Escalated Permission Bottom Sheet & Multi-Edit Diff Preview (Feature 4)**
  - **Steps:**
    1. Trigger a forced escalation (e.g., temporary `ask` rule in `settings.json` on `run_command` or `edit_file` with multiple edits, or a protected command).
    2. Inspect command/argument display (verify no garbled ANSI/bidi rendering) and expand multi-edit diff sections if triggered on `edit_file`.
    3. Test **Deny**, **Allow Once**, backgrounding/foregrounding the app while the sheet is open, and Android Back button behavior.
  - **Expected:** Bottom sheet renders above keyboard/safe-area with `>= 44px` buttons, clearly displays escalation reason, escaped command text, and collapsible unified diffs. Returning from background preserves the pending sheet until answered or cancelled.

- **MT-3.6 — Drawer Pin, Star, Archive, Groups & Backup Persistence (Feature 5)**
  - **Steps:**
    1. Open the drawer, tap `+ New Group` to create a group (e.g., `"Test Group"`), collapse and expand it.
    2. On different conversations, tap `⋮` → **Pin**, **Star**, **Move to Group**, and **Archive**.
    3. Tap the top filter pills: `All`, `★ Starred`, and `Archived (N)`.
    4. Export an encrypted `.agy.md` backup in **Settings [⚙] → Backup & Restore**, undo one pin/group locally, then import the backup.
  - **Expected:** Pinned threads stay pinned at the top; grouped threads sit under their collapsible header; archived threads disappear from `All` and appear under `Archived`; all organization survives app restart and `.agy.md` backup/restore.

- **MT-3.7 — Settings → Plugins Manager & Mandatory Hook Security Review (Feature 6)**
  - **Steps:**
    1. Open **Settings [⚙] → Plugins** and view installed plugins (verify empty state if none).
    2. Tap **+ Install Plugin**, test entering an invalid target (e.g., `http://example.com/bad` or `../evil`) — confirm rejection.
    3. Install a valid test plugin containing `hooks.json` (or enable one that has hooks).
    4. On the **Hook Security Review** bottom sheet, verify every hook event and command string is displayed visibly; tap **Cancel** first and confirm plugin stays disabled/uninstalled; repeat and tap **Approve Hooks & Enable**.
    5. Test disabling and uninstalling the test plugin.
  - **Expected:** Invalid names/URLs are blocked with clear errors; plugins with hooks **cannot** be enabled without explicit tap on **Approve Hooks & Enable** (pressing keyboard Enter does not auto-approve); list state reflects enable/disable/uninstall accurately.

- **MT-3.8 — Plugin OAuth Sign-In Native Bridge (Feature 6)**
  - **Steps:** If a plugin displays a **Sign in required** badge, tap its sign-in button.
  - **Expected:** Opens the `https://` OAuth URL in Android Chrome Custom Tabs (via `AndroidApp.openUrl`), never inside a broken WebView popup or `window.open`.

- **MT-3.9 — Live `ctx % · quota %` Pill & Context/Quota Sheet (Feature 7)**
  - **Steps:** Observe the `ctx XX% · YY%` pill next to the Model pill on launch and across multiple turns. Switch between model families (e.g., Gemini vs Claude) and watch the quota `%` update. Tap the pill to open the **Context & Quota** bottom sheet; tap **Refresh**, then tap **Compact Now**.
  - **Expected:** Pill updates live after turns with proper color thresholds (green/amber/red), hides quota `%` cleanly if unavailable (no `NaN%`/`undefined`), sheet shows accurate `used / limit` bar and human-readable reset countdowns, and **Compact Now** triggers compaction and lowers `ctx %`.

- **MT-3.10 — Lightweight Swarm / Subagent Status Strip & Inspector (Feature 8)**
  - **Steps:** Ask the agent to run 2 parallel `research` subagents on the codebase. Observe the strip while they run, tap a worker chip to open the **Child Agent Inspector** bottom sheet, inspect live tail steps, close the sheet, and wait for subagents to finish.
  - **Expected:** Strip appears only while subagents are active (hides when idle, does not show normal branched chats as subagents), chips show sanitized role + model + elapsed timer, tapping opens the read-only transcript tail without crashing, and strip hides once idle.

- **MT-3.11 — Backup & Restore of Plugins & Cross-Tool Agent Skills (`~/.agents/skills/`)**
  - **Steps:**
    1. Have a user-installed hook-free plugin, a plugin containing `hooks.json`, a skill in `~/.gemini/config/skills/`, and a skill (plus a versioned `<pkg>/<ver>/SKILL.md`) in `~/.agents/skills/`.
    2. Open **Settings [⚙] → Backup & Restore**, verify **Plugins** (`chkExportPlugins`) is checked, and export an encrypted `.agy.md` backup.
    3. Remove or disable the test plugins/skills (or restore onto a clean state) and import the `.agy.md` backup.
    4. Review the import confirmation tallies and completion summary.
  - **Expected:** Export includes user plugins (excluding built-in `swarm` and plugin OAuth secrets) and skills from both `~/.gemini/config/skills/` and `~/.agents/skills/` (including versioned skills). On import, hook-free plugins restore with their exported enabled/disabled state; plugins with `hooks.json` stay disabled (local-bundled) or queued in `pending_hook_review` (remote-sourced) until explicitly approved via the **Hook Security Review** bottom sheet; `~/.agents/skills/` entries restore back to `~/.agents/skills/` (not collapsed into `~/.gemini/config/skills/`).

### 6.2 Manual Regression Tests

- **REG-3.1 — Composer Touch Targets, Keyboard & Android Back-Button Navigation**
  - **Steps:** Open each new bottom sheet (Permission, Context/Quota, Hook Review, Child Inspector, Drawer Row Actions) and press Android's hardware/gesture **Back** button. Also tap composer Attach, Terminal, `/`, and Send buttons rapidly with soft keyboard open.
  - **Expected:** Android Back dismisses the topmost sheet cleanly instead of exiting the app; no new pill or strip intercepts or swallows taps intended for the text input or composer buttons.

- **REG-3.2 — Chained Permission Sheet + `ask_question` Interactive Dialog**
  - **Steps:** Trigger a turn where a permission escalation is immediately followed by an interactive `ask_question` bottom sheet (or test `ask_question` standalone).
  - **Expected:** Answering the permission sheet closes it immediately so the `ask_question` bottom sheet renders cleanly on top without overlapping backdrops or frozen input.

- **REG-3.3 — Drawer Search, Rename, Delete & >100 Conversations Integrity**
  - **Steps:** Search for a conversation by keyword in the drawer, rename a conversation, and delete a throwaway conversation. Confirm pinned/starred older conversations remain visible even in large histories.
  - **Expected:** Search, rename, and delete continue working cleanly; deleting a pinned/starred/grouped conversation cleanly removes its stale ID from `conversation_org`.

- **REG-3.4 — Existing `.agy.md` Backup/Restore Zero-Overwrite Invariant**
  - **Steps:** Export and re-import an encrypted `.agy.md` backup when existing SSH keys, API keys, skills (both `~/.gemini/config/skills/` and `~/.agents/skills/`), plugins, MCP servers, and Alpine packages are already present. Also import an older `.agy.md` backup that omits `- **Folder**: ~/.agents/skills/`.
  - **Expected:** All existing credentials, skills, plugins, MCPs, and packages report `[PRESERVED]` with zero overwrites, `conversation_org` restores cleanly, and legacy skill entries without `~/.agents/skills/` continue restoring into `~/.gemini/config/skills/`.

- **REG-3.5 — Multi-Session Switching & App Reconnect State Integrity**
  - **Steps:** While a session has an active checklist pill, subagent strip, and context pill, switch to another Android app for 30+ seconds and return to Antigravity Studio.
  - **Expected:** WebSocket reconnects seamlessly and restores the live context %, active step checklist, active subagent strip, and any pending permission request without duplicating bubbles or losing state.
