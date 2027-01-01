# Draft Spec: Alternative Gemini API Key Authentication (`gemini-api-key`)

> **Status:** `DRAFT / FUTURE IDEA` (Post-`v1.10.0`)
> **Engine Requirement:** `agy >= 1.6.6` (verified against `agy 1.6.7` ACP protocol)
> **Scope:** Optional, explicitly configured Gemini Developer API Key authentication for `agy acp`, completely decoupled from **Settings → API Keys**.

---

## 1. Executive Summary & Motivation

Antigravity Studio currently authenticates `agy` exclusively via **Google OAuth** (`agy login --no-browser`). Some users may prefer to authenticate `agy` with their own **Google AI Studio / Gemini Developer API key** (pay-as-you-go or separate billing account) without signing into a personal Google OAuth session.

### Non-Negotiable Design Principle
**NEVER infer or auto-enable `agy` authentication from keys stored in Settings → API Keys.**
- **Settings → API Keys** is a user-defined credential vault for agent tools, scripts, and MCP servers where users choose arbitrary names (e.g., a key named `GEMINI_API_KEY` for a user's own project or skill).
- Authenticating `agy` via a Gemini API key MUST be an **explicit opt-in auth mode** chosen in **Settings → Account** (or the Sign-In Overlay) backed by its **own dedicated internal KeystoreVault slot** (`__AGY_GEMINI_API_KEY__`), never conflated with general tool API keys.

---

## 2. Live-Verified `agy 1.6.7` ACP Wire Contract (`ARGON-09`)

Probed directly against `agy 1.6.7` in an isolated temporary `HOME`:

1. **`initialize` advertises 3 `authMethods`:**
   ```json
   "authMethods": [
     {
       "id": "oauth-personal",
       "name": "Continue with Google",
       "description": "Log in with your Google account"
     },
     {
       "id": "gemini-api-key",
       "name": "Gemini API key",
       "description": "Use an API key with Gemini Developer API"
     },
     {
       "id": "agent-platform",
       "name": "Gemini Enterprise Agent Platform",
       "description": "Use Gemini Enterprise Agent Platform (formerly Vertex AI) with Application Default Credentials"
     }
   ]
   ```
2. **Environment variable alone is insufficient for ACP:**
   - Spawning `agy acp` with `GEMINI_API_KEY` set and calling `session/new` directly returns:
     `{"code": -32000, "message": "Authentication required"}`.
3. **Explicit ACP `authenticate` RPC activates API-key auth:**
   - Calling `{"method": "authenticate", "params": {"methodId": "gemini-api-key"}}` right after `initialize` succeeds with `{"result": {}}`.
   - Subsequent `session/new` succeeds immediately and returns the available Gemini models in `result.models.availableModels` + `result.models.currentModelId`.
4. **CLI Utility Caveats under API-Key Mode:**
   - `agy login --status` returns `rc=1` (`not signed in`).
   - `agy models` returns `rc=1` (`Please sign in to view available models`).
   - `agy usage --json` returns `rc=1` (`Please sign in to view account usage`).
   - Therefore, in `gemini-api-key` mode, Antigravity Studio must NOT rely on `agy login --status`, `agy models`, or `agy usage --json`.
5. **Pre-Implementation Verification Gate (`ARGON-09`):**
   - `agy 1.6.7` contains a `GOOGLE_GEMINI_BASE_URL` environment variable reference (distinct from `GEMINI_BASE_URL`).
   - Before writing implementation code, run a 1-turn live probe with a real Gemini Developer API key against a local loopback capture proxy to confirm whether `agy acp` routes all Gemini Developer API requests through `GOOGLE_GEMINI_BASE_URL` (using header `x-goog-api-key` or query `?key=`).

---

## 3. Target Architecture

```mermaid
flowchart TD
    UI["Mobile UI (index.html)\nSettings -> Account & Sign-In Overlay"]
    Srv["Backend (agy-ui/server.py)\nauth_mode: oauth | gemini-api-key"]
    Vault["Android KeystoreVault\n__AGY_GOOGLE_OAUTH__\n__AGY_GEMINI_API_KEY__"]
    Proxy["Local Loopback Proxy (127.0.0.1)\n/proxy/agy-gemini-auth\n(if GOOGLE_GEMINI_BASE_URL verified)"]
    ACP["Single-Process agy acp\ninitialize -> authenticate(gemini-api-key)"]

    UI <-->|WS: set_auth_mode / save_agy_gemini_key| Srv
    Srv <-->|Encrypted Read/Write| Vault
    Srv <-->|JSON-RPC stdio| ACP
    ACP -.->|GOOGLE_GEMINI_BASE_URL + placeholder key| Proxy
    Proxy -->|Real key injected in-flight| Google["Google Gemini Developer API"]
```

---

## 4. Detailed Design Specification

### 4.1 Explicit Auth Mode & Dedicated Vault Storage
- **`app_settings.json` (guarded by `APP_SETTINGS_LOCK` + `atomic_write_secure()`):**
  - `"auth_mode"`: `"oauth"` (default) or `"gemini-api-key"`.
  - Switching `auth_mode` does **not** automatically wipe an existing Google OAuth token so users can switch back cleanly unless they explicitly tap **Log Out**.
- **Dedicated Android KeystoreVault Slot:**
  - Constant: `GEMINI_AUTH_VAULT_KEY = "__AGY_GEMINI_API_KEY__"` (double-underscore prefix ensures `load_api_keys_store()` and **Settings → API Keys** never list or export it alongside user tool keys).
  - Never write the raw key to `app_settings.json`, FUSE shared storage, logs, or `.agy.md` plaintext exports.
  - Validate basic non-empty format on save (trimmed, no whitespace/control chars, min length guard); never echo the saved key back over WebSocket (only return masked suffix e.g. `AIza...7xQ2` and `configured: true/false`).

### 4.2 Credential Injection & Subprocess Isolation
Two modes, gated by the Phase 0 `GOOGLE_GEMINI_BASE_URL` probe:
1. **Preferred — Proxy-Isolated Injection (Zero-Secret Child Environment):**
   - If the live probe confirms `agy acp` honors `GOOGLE_GEMINI_BASE_URL`:
     - Set `proc_env["GOOGLE_GEMINI_BASE_URL"] = f"http://127.0.0.1:{PORT}/proxy/agy-gemini-auth"` (loopback-only, authenticated via internal per-boot proxy token in `GEMINI_API_KEY`).
     - In-flight reverse proxy strips the placeholder token and injects the real `__AGY_GEMINI_API_KEY__` from KeystoreVault before forwarding strictly to `https://generativelanguage.googleapis.com`.
     - **Security benefit:** Agent-spawned shell commands (`run_command`, terminal mode, MCP servers) NEVER see the real Gemini API key in `/proc/self/environ`.
2. **Fallback — Direct Env Injection with Scrubbing (if `GOOGLE_GEMINI_BASE_URL` is ignored by `agy`):**
   - Pass the real key from `__AGY_GEMINI_API_KEY__` into `agy acp`'s `proc_env["GEMINI_API_KEY"]` ONLY when `auth_mode == "gemini-api-key"`.
   - Explicitly document in the UI that direct API-key mode injects the key into the `agy` runtime environment, and never leak it into `TerminalExecutionManager` standalone terminal subshells or `server.log`.

### 4.3 ACP Daemon Initialization & Lifecycle (`AgyProcessOrchestrator`)
- Inside `ensure_acp_daemon()`:
  - Read `auth_mode = get_active_auth_mode()`.
  - After `initialize` succeeds:
    - If `auth_mode == "gemini-api-key"` and `is_gemini_auth_key_configured()`:
      - Call `await self.acp_call("authenticate", {"methodId": "gemini-api-key"}, timeout=15.0)`.
      - Record `self._acp_active_auth_method = "gemini-api-key"`.
    - Else (`"oauth"`): use existing Google OAuth flow (`oauth-personal`).
- Switching `auth_mode` or saving/removing `__AGY_GEMINI_API_KEY__`:
  - Recycle the ACP daemon cleanly (`recycle_acp_daemon()` when idle, or defer via `_needs_acp_recycle` if a turn is running) so the new auth method takes effect immediately.
- Turn gating (`execute_turn()`):
  - When `auth_mode == "oauth"`: gate on `is_oauth_token_valid()`.
  - When `auth_mode == "gemini-api-key"`: gate on `is_gemini_auth_key_configured()`.
  - If `session/prompt` returns an auth/invalid-key error in `gemini-api-key` mode, show a clear `"Invalid Gemini API Key"` alert directing the user to **Settings → Account** (never silently launching Google OAuth!).

### 4.4 Model Discovery, Quotas & Slash Commands in API-Key Mode
- **Model Discovery (`discover_models()`):**
  - When `auth_mode == "gemini-api-key"`: do not run `agy models` (which fails without OAuth). Instead, extract models from `session/new` (or a lightweight probe/cached ACP `availableModels` payload) and normalize into the existing `discovered_models` schema (`id`, `label`, `provider`, `supported_efforts`, `default_effort`).
- **Quotas (`/quota`, `/usage`, header pill):**
  - Skip `agy usage --json` in `gemini-api-key` mode (avoiding `rc=1` subprocess overhead).
  - Display `"Gemini API Key billing (no Google subscription quota buckets)"` in `/quota` & `/usage`, while continuing to display live ACP context window utilization (`usage_update`).
- **Account Status (`get_account_status`):**
  - Return `{"auth_mode": "oauth" | "gemini-api-key", "authenticated": bool, "email": ..., "auth_method": ..., "gemini_key_configured": bool, "gemini_key_hint": "AIza...XXXX" | null}`.

### 4.5 Mobile Touch UI (`agy-ui/index.html`)
- **Settings [⚙] → Account:**
  - Add a compact 2-tab / segmented **Auth Method** selector (`Google OAuth` | `Gemini API Key`), each button `>= 44px` height with `touch-action: manipulation` (`SYS-09`).
  - **Google OAuth tab:** Existing Sign In / Re-Sign In / Log Out UI unchanged.
  - **Gemini API Key tab:**
    - Status badge (`API Key Configured` / `Not Configured`), masked key preview (`AIza••••XXXX`), password-masked input field (`type="password"`, `autocomplete="off"`), **Save & Activate**, **Test Key**, and **Remove Key** buttons (all `>= 44px`, `touch-action: manipulation`).
    - Explicit note: *"Dedicated to Antigravity CLI authentication. Separate from Settings → API Keys."*
- **Sign-In Overlay:**
  - Keep **Sign In with Google** as the primary CTA; add a subtle secondary button **"Use Gemini API Key instead"** that switches to an inline key entry form inside the overlay (so a user on a fresh install can onboard with an API key without ever signing into Google OAuth).

---

## 5. Security Threat Matrix

| Threat ID | Severity | Vector | Mitigation |
| :--- | :--- | :--- | :--- |
| **THREAT-GKEY-01** | HIGH | User's unrelated tool key in Settings → API Keys accidentally used for `agy` auth (or triggers fake "API Key Active" status when logged out) | Strict isolation: dedicated `__AGY_GEMINI_API_KEY__` KeystoreVault slot + explicit `auth_mode` in `app_settings.json`. Never read user tool API keys for `agy` auth. |
| **THREAT-GKEY-02** | HIGH | Agent shell commands (`run_command`) read raw `GEMINI_API_KEY` from process environment and exfiltrate it | Prefer `GOOGLE_GEMINI_BASE_URL` loopback proxy injection (zero raw secret in `agy acp` env) once verified in Phase 0; otherwise document boundary and scrub from standalone terminal sessions. |
| **THREAT-GKEY-03** | MEDIUM | Raw API key leaked in WebSocket payloads, `server.log`, `.agy.md` export, or FUSE storage | Store exclusively in Android `KeystoreVault`; return only masked suffix (`AIza...XXXX`) to UI; redact `AIza[0-9A-Za-z_-]{20,}` in auth log sanitizer. |
| **THREAT-GKEY-04** | MEDIUM | Switching auth mode while a turn is running kills an in-flight turn | Defer `recycle_acp_daemon()` via `_needs_acp_recycle` when `self.is_running` is true, or guard mode switch while running with a clear toast. |

---

## 6. Acceptance Criteria

- [ ] **AC-GKEY-1:** Pre-implementation probe verifies `GOOGLE_GEMINI_BASE_URL` proxy routing (and documents whether proxy-isolated or direct env mode is used) on live `agy >= 1.6.6`.
- [ ] **AC-GKEY-2:** Storing a key named `GEMINI_API_KEY` in **Settings → API Keys** has **zero** effect on **Settings → Account** or `agy` authentication.
- [ ] **AC-GKEY-3:** Configuring a dedicated Gemini API key in **Settings → Account** stores it strictly in Android `KeystoreVault` (`__AGY_GEMINI_API_KEY__`), never writes it to shared storage or logs, and activates ACP `authenticate({"methodId": "gemini-api-key"})`.
- [ ] **AC-GKEY-4:** With `auth_mode == "gemini-api-key"` and no Google OAuth token present, turns execute cleanly, available Gemini models populate from ACP, and `/usage` / `/quota` report context usage + API-key billing cleanly without calling `agy usage --json`.
- [ ] **AC-GKEY-5:** Switching back to `Google OAuth` mode or removing the Gemini API key recycles `agy acp` cleanly and restores OAuth gating without breaking existing OAuth credentials.
- [ ] **AC-GKEY-6:** All new touch controls meet `SYS-09` (`>= 44px`, `touch-action: manipulation`) and `python3 scripts/verify_architectural_invariants.py` passes with zero errors.

---

## 7. Manual Verification Test Cases

- [ ] **MT-GKEY-1 — Strict Separation from Settings → API Keys:** Add a dummy `GEMINI_API_KEY` in **Settings → API Keys** while signed out of Google OAuth. Verify **Settings → Account** still shows **Not Signed In** and sending a prompt still opens the Sign-In Overlay.
- [ ] **MT-GKEY-2 — Fresh Onboarding with Gemini API Key:** While signed out, open the Sign-In Overlay, tap **Use Gemini API Key instead**, enter a valid Gemini Developer API key, submit, and send a prompt. Verify the turn succeeds and models appear in the Model Picker.
- [ ] **MT-GKEY-3 — Invalid Key Handling:** Enter an invalid Gemini API key in **Settings → Account**, send a prompt, and verify a clear invalid-key error appears without falsely opening Google OAuth.
- [ ] **MT-GKEY-4 — Switching Between OAuth and Gemini API Key:** Switch between **Google OAuth** and **Gemini API Key** in **Settings → Account**, verifying persistence across force-stop/relaunch and clean turn execution in both modes.
- [ ] **MT-GKEY-5 — Removal & Clean Fallback:** Tap **Remove Key** in **Settings → Account**, verify the key is deleted from KeystoreVault and turns cleanly require authentication again.
