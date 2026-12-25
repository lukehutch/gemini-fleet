---
name: gemini-fleet
description: Orchestrate multi-account Google AI Ultra coding & compute fleets across FIVE coordinated resources with a Single-Tab Fleet Control Panel: (1) Gemini Web UI (`gemini.google.com`) across all `/u/<K>/` accounts from ONE single tab via 100% direct same-origin GraphQL & batchexecute APIs (up to 15 concurrent Task workers/Ultra account, always maxed first); (2) `pi` CLI via Gemini API keys (`--provider google`, packed `~/.env` `GOOGLE_GEMINI_API_KEY_0..N-1`, $100/mo AI Studio promo); (3) `pi` CLI via Google AI Ultra 3P OAuth (`--provider google-ai-ultra`, $100/mo x 12m separate pool); (4) commandline `agy` CLI multi-account OAuth (isolated `HOME=~/.agy/profiles/<name>`, fallback ONLY after Stage B1 `pi` pools exhaust); and (5) multi-account Google Colab High-Mem compute offload farm (full merged `colab-offload` protocol: shapes/costs/limits, detached long jobs, container gotchas, and strict zero-standby billing with automatic 15s background reaper; NEVER for hardware-PMU runs). On first invocation, lays out all 5 resources to the user and steps them through setting up all logins.
---

# Gemini Fleet — Multi-Resource AI Ultra & Colab Compute Orchestrator

This skill drives the standalone [`gemini-fleet`](README.md) repository (set `FLEET_DIR` to the directory containing this `SKILL.md` file, e.g., `~/Work/gemini-fleet`).

---

## 0. First-Time Invocation: Lay Out All Resources & Step User Through Logins (MANDATORY)

**Check onboarding state EVERY time this skill is invoked:**

```bash
test -f "${GEMINI_FLEET_STATE_DIR:-$HOME/.cache/gemini-web-fleet}/onboarding_complete.json" && echo ONBOARDED || echo FIRST_RUN
python3 "$FLEET_DIR/fleet_resources.py" onboard
```

### When `FIRST_RUN` (or whenever the user asks to set up / inspect resources):

1. **Lay out ALL FIVE available resources clearly to the user before launching any work:**
   - **Lane A (ALWAYS ON — Browser-Backed Web UI):** Gemini Web UI (`gemini.google.com`), up to **`15` concurrent Task workers per Ultra account** driven from **one single attached Chrome tab** via direct same-origin GraphQL & `batchexecute` APIs at server-verified **`4 Neon High` (`THINKING_LEVEL_EXTENDED`)**. Burns tokens so slowly it is nearly impossible to exhaust — **keep ALL available browser-backed slots saturated continuously**.
   - **Lane B — Stage B1 (PARALLEL WITH LANE A): `pi` via Google AI Ultra 3P OAuth (`google-ai-ultra`):** **$100/month free credit for 12 months** per Ultra account — **completely separate** from BOTH Web UI and `agy` CLI (7-day OAuth renewal; isolated `--agent-dir ~/.pi/profiles/<name>`). Run **at the exact same time** as Lane A!
   - **Lane B — Stage B1 (PARALLEL WITH LANE A): `pi` via Gemini API Keys (`google`):** **ANOTHER free $100/month promo credit** per account via Google AI Studio (sign up on `aistudio.google.com`, add Cloud Billing, fund with a non-recurring **$5**, **link** the billing account to a new API key, accept the **$100/mo promo popup**). Store packed in `~/.env` (`chmod 600 ~/.env`) as `GOOGLE_GEMINI_API_KEY_0`, `GOOGLE_GEMINI_API_KEY_1`, ..., `GOOGLE_GEMINI_API_KEY_<n-1>` (packed `0..n-1`; indices do NOT need to match Chrome `/u/<K>/`). Run **at the exact same time** as Lane A and `pi` OAuth!
   - **Lane B — Stage B2 (PARALLEL WITH LANE A AFTER STAGE B1 EXHAUSTED): Commandline `agy` CLI (`~/.agy/profiles/<name>`):** Direct Antigravity CLI 5h/weekly allowance (`1` isolated worker per account, `--no-server`). Activates automatically ONLY once both `pi` API-key and `pi` 3P OAuth pools have zero remaining credit (`run-agy` enforces this fail-closed unless `--force` is passed) — still running in parallel with Lane A!
   - **Compute Offload Lane (PARALLEL, NON-PMU ONLY): Multi-Account Google Colab Farm (`~/.colab/profiles/<name>`):** Included with Ultra (`~2,500–5,000 CU/mo` per Ultra account, expires monthly). Offloads heavy CPU/GPU builds, test batteries, fuzzing, and `llvm-cov` across `2` high-mem (`hm`: `8` vCPUs / `50 GiB` RAM / `226 GiB` disk, `0.26 CU/hr`) VMs per account + stackable `L4` (`12` vCPUs) / `TPU V5E1` (`24` vCPUs) burst VMs. **STRICT ZERO-STANDBY BILLING** (auto-stops on exit + 15s background reaper) and **NEVER** for `ZED_BENCH_REQUIRE_PMU=1` hardware-PMU benchmarks.

2. **Step the user through setting up ALL missing prerequisites and logins ONE STAGE AT A TIME** (using the live readiness matrix from `fleet_resources.py onboard`):
   - **Step 1 — Prerequisites & Chrome Remote Debugging:** Verify `agent-browser`, `pi`, `agy`, `colab`, `gcloud`, and `~/.config/google-chrome/DevToolsActivePort` (`chrome://inspect/#remote-debugging` → enable *"Allow remote debugging for this browser instance"*). Disable Chrome's download popup at `chrome://settings/downloads` (*"Show downloads when they're done"* → OFF).
   - **Step 2 — Chrome Gemini Web UI Accounts (Lane A):** Have the user sign into every Google AI Ultra account in Chrome (`gemini.google.com` → profile avatar → *Add another account*), attach **once** with `agent-browser --session gemini-pool --auto-connect` (click **Allow** in Chrome; NEVER run `--auto-connect` again while connected!), and verify via `python3 "$FLEET_DIR/gemini_backend.py" quota`.
   - **Step 3 — `pi` 3P Ultra OAuth (Lane B1, `$100/mo × 12m`):** Step through `python3 "$FLEET_DIR/fleet_resources.py" login pi-oauth <profile>` for each missing/expired Ultra profile (`gemini0`, `gemini1`, ...).
   - **Step 4 — Packed Gemini API Keys in `~/.env` (Lane B1, `$100/mo` AI Studio promo):** Walk the user through creating & linking each `$5 -> $100/mo` AI Studio API key and saving them packed as `GOOGLE_GEMINI_API_KEY_0..N-1` in `~/.env` (`chmod 600 ~/.env`).
   - **Step 5 — Isolated Multi-Account `agy` CLI OAuth (Lane B2):** Step through `python3 "$FLEET_DIR/fleet_resources.py" login agy <profile>` for each missing profile.
   - **Step 6 — Isolated Multi-Account Colab ADC Logins (Compute Offload):** Step through `python3 "$FLEET_DIR/fleet_resources.py" login colab <profile>` for each missing profile. **Explicitly remind the user to IGNORE `gcloud`'s harmless `WARNING: Cannot find a quota project to add to ADC` and NOT run `gcloud auth application-default set-quota-project`.**
   - **Step 7 — Mount Dashboard, Arm 15s Zero-Standby Colab Reaper & Mark Complete:**
     ```bash
     python3 "$FLEET_DIR/gemini_panel.py" --session gemini-pool inject --seed --wait-secs 3
     python3 "$FLEET_DIR/fleet_resources.py" colab reaper-start --idle-secs 60 --interval 15
     python3 "$FLEET_DIR/fleet_resources.py" onboard --mark-complete
     ```

### On Subsequent Invocations (Already Onboarded):

Always run the fast startup cross-account survey before dispatching work and report any bidirectional setup gaps (e.g., an expired 7-day `pi-oauth` token or a newly added Chrome account missing Colab/agy):

```bash
python3 "$FLEET_DIR/fleet_resources.py" survey
# Optional: resolve Google account emails for Colab ADC dirs and refresh the live dashboard:
python3 "$FLEET_DIR/fleet_resources.py" survey --resolve-colab-emails --push-panel
```

---

## 1. Repository Layout & Runtime State

| File | Role |
| :--- | :--- |
| `fleet_resources.py` → `gemini_fleet/resources/*` | Unified `onboard`, `survey`, `login`, `run-pi`, `run-agy`, multi-lane `dispatch`, and zero-standby `colab` farm CLI. |
| `gemini_backend.py` → `gemini_fleet/backend/*` | 100% zero-tab multi-project Gemini Web UI controller (`scan`, `quota`, `upload`, `prompt [--attach]`, `prompt-batch`, `claim`, `release [--wipe-if-empty]`, `wipe-vm`, `list-free`, `tag-project`, `approve`, `new-worker [--attach]`, `audit-effort`, `download`, `abort`, `ack`, `list-convs`, `sync-panel`, `log-action`, `watch --project <proj>`). |
| `gemini_panel.py` → `gemini_fleet/panel/controller.py` | Single-tab Fleet Control Panel injector (`inject`, `status`, `seed`, `sync-resources`, `eject`). |
| `panel/{panel.css, src/*.js, build.py}` → `gemini_fleet_panel.js` | Modular CSP-Trusted-Types-safe (`0` `innerHTML`/`eval`) dark telemetry dashboard + deterministic bundler. |
| `sandbox_mbx_env.sh` | Project-agnostic multi-project shared-VM Mr. Boxington (`mbx` v2.2.0) low-RAM/low-disk/inode-safe build environment. |

**Runtime State (Strictly Outside Repo):**
- `GEMINI_FLEET_STATE_DIR` (default `~/.cache/gemini-web-fleet`, mode `0700`): atomic flock-protected sessions, state, cooldowns, `colab_activity.json`, `colab_reaper.{pid,log}`, `onboarding_complete.json`, `gemini_pool.lock`, `gemini_fleet_state.lock`, and `dispatch_<projName>/`.
- `FLEET_ENV_FILE` (`~/.env`, mode `0600`), `AGY_PROFILES_DIR` (`~/.agy/profiles`), `PI_PROFILES_DIR` (`~/.pi/profiles`), `PI_API_PROFILES_DIR` (`~/.pi/api-profiles`), `COLAB_PROFILES_DIR` (`~/.colab/profiles`).

---

## 2. Direct-to-Server Gemini Web UI Protocol (Lane A — Always On)

### Authoritative Same-Origin Endpoints (`https://gemini.google.com`)

**Never** use multi-tab DOM polling, manual Download/Stop/Try-Again clicking, or tab reloads. One single attached tab (`--session gemini-pool`, stickily pinned with `--pin-tab` + `tab keep live` so it runs 100% in the background without ever needing Chrome focus or drifting when the user opens/closes other tabs) drives every `/u/<K>/` account via same-origin `fetch(..., { credentials: "include", redirect: "manual" })`:

| Operation | Endpoint / RPC | Key Behavior |
| :--- | :--- | :--- |
| **Account & Quota Discovery** | `GET /u/<K>/_/BardChatUi/graphql/schemas/GEMINI_WEB_GRAPHQL/executeQuery` (`UsagePageRefetchQuery`) | Zero XSRF needed; auto-probes `0..15` and stops automatically when `/u/<K>/` matches `/u/0/`'s pool fingerprint (out-of-range alias). |
| **Per-Account XSRF (4h cache)** | `GET /u/<K>/app` (`redirect: "manual"`, `sessionStorage` `__zedAcctCtxCache_v1`) | Extracts `SNlM0e`, `cfb2h`, `FdrFJe` in memory only (never log tokens!). Refreshes only on HTTP `400`/`401`/`403`. |
| **Authoritative Turn Poll** | `POST .../batchexecute?rpcids=hNvQHb` (`ListConversationTurns`) | `cand[8]`: `[1]` (working/zombie) vs `[2]` (done/approval/resume/idle); `cand[37][1]`: live steps; `cand[1][0]`: text; `contribution.usercontent.google.com/download...`: direct `.zip` URLs. |
| **Direct Cross-Account `.zip`** | `GET <dlUrl>&authuser=<K>` | Fetches raw `.zip` bytes with zero popups and broadcasts `ACK` over `BroadcastChannel`. |
| **Chunked Prompt File Attachments** | `POST https://push.clients6.google.com/upload/?authuser=<K>` (Scotty resumable, `X-Tenant-Id: bard-storage`, `Push-ID: qKIAYe`, `X-Client-Pctx: Ylro7b`) | `gemini_backend.py upload <acct> <file>` and `--attach <file>` on `prompt` / `new-worker` (plus `"attachments": [...]` in batch/claim/queue JSON specs) stream 2 MiB chunks to obtain a Scotty `blobId` (cached per `(acct, sha256, name)`) and pass it inside `query.attachments`. Wrap binary payloads (e.g. `zedc.xz`) in store-mode `.zip` (`zip -0 zedc.xz.zip zedc.xz`) for native `FILE_TYPE_ZIP` acceptance. |
| **Backend Zombie Abort** | `POST .../batchexecute?rpcids=NkpXw` (`AbortGeneration`) | Flips wedged `[1] -> [2]` in 1 POST with zero page refresh. |
| **Zero-Tab Prompts, Resumes, New Workers & Approvals** | `POST .../executeSubscription` (`graphqlSubscriptionChatTransportSubscription`) + `x-goog-ext-525001261-bin` Protobuf header | Sets `MODE_CATEGORY_PRO` (`3`) + `THINKING_LEVEL_EXTENDED` (`2` → server-verified **`Neon High`**). Never send `DEEP_THINK` (`3`) on `4 Neon` (server clamps it to Low!). Persisted query signatures auto-heal from live `gstatic.com` bundles by operation name. |
| **Effort Audit & Approval Safety Check** | `POST .../executeQuery` (`SavedConversationPageQuery`) | Verifies `thinkingLevel === "THINKING_LEVEL_EXTENDED"` and inspects `remyConfirmationCard`: **always auto-approves** normal tool confirmations (no manual checkbox toggle), **always auto-denies** Drive/Workspace/Gmail/Calendar/Keep/Tasks/YouTube connector dialogs, and **always declines `"Hand off tasks to Gemini"` with `"No thank you"`**. |
| **Close/Delete Conversation** | `POST .../executeQuery` (`useDeleteConversationMutation`) | Releases a finished slot back to unnamed `FREE` (`convId=None, project=None`) and removes its project badge in the dashboard. |

### Absolute Rate-Limit, Anti-CAPTCHA & Integrity Rules

1. **NEVER reverse-engineer, spoof, solve, or bypass CAPTCHAs (`/sorry/index`) or anti-bot checks.** Pass `redirect: "manual"` on every fetch; halt immediately on `opaqueredirect` (`SORRY_REDIRECT`) or HTTP `429` and hand the challenge to the human user.
2. **NEVER run `agent-browser --auto-connect` or bare `agent-browser` without `--session gemini-pool` once attached** (opens a second CDP socket and triggers unsolicited Chrome remote-debugging dialogs).
3. **Per-account 3-minute new-session launch pacing (parallel across accounts — MANDATORY):** Within each individual Ultra account (`/u/<K>/`), space new Web UI worker session launches at least **3 minutes apart** (uniformly sampled in **`[180s, 210s]`** via `GEMINI_WEBUI_LAUNCH_MIN_SECS=180`, `GEMINI_WEBUI_LAUNCH_MAX_SECS=210` in per-account `webui_launch_pacer.json`). **Different Ultra accounts (`u/0`, `u/2`, `u/3`, …) have ZERO cross-account delay and can launch simultaneously in parallel!** For multi-session batches, prefer the non-blocking timer queue (`gemini_backend.py --project <proj> queue-launch jobs.json` + `watch --daemon`, or `queue-status --drain-one`), which launches up to **1 new Web UI session per ready account simultaneously** and enforces the `>= 3 min` gap independently inside each account.
4. **Chunking & backoff:** Interleave existing-session writes round-robin across accounts; chunk `hNvQHb` scans to `<= 6`/account; enforce backoff on account-level quota `1095`.

### Shared-VM Hardware Limits (Per Ultra Account) & Mandatory Cleanup

All up to **15** concurrent workers on one Google account (`u/<K>`) share **ONE microVM**:
- **Hard Task Limit:** **`15`** concurrent running Tasks (`candState == [1]`) per Ultra account (`--max-active-per-acct 15`). Sweet spot: `<= 8–10` heavy Rust/C++ compiling workers mixed with lighter pure-code/docs/verification workers up to `15`.
- **Shared RAM (`~7.8 GiB`, `0 B` swap):** Source [`sandbox_mbx_env.sh`](sandbox_mbx_env.sh) (`MBX_PROJECT=<projName>`) so ALL projects on that VM share ONE Mr. Boxington (`mbx` v2.2.0) machine-wide scheduler (`MBX_SCHEDULER_MEMORY=3.5GiB`, `MBX_SCHEDULER_CPUS=2`, `MBX_SCHEDULER_PRESSURE=true`, hardlink cache, debuginfo stripping) while keeping isolated per-project shims (`MBX_SHIMS_DIR=/working_dir/.mbx/shims/<proj>`) and target views (`MBX_TARGET_VIEWS=true`).
- **Shared Disk & Inodes (`4.0 GiB` `/` & `/tmp` + `20.0 GiB` XFS `/working_dir`, ONLY `~470,976` inodes):**
  - `sandbox_mbx_env.sh` moves `CARGO_HOME=/working_dir/.cargo` and `TMPDIR=/working_dir/.tmp`, runs `mbx_disk_guard` + a 90s `vm-disk-watchdog.sh`, and tightens `mbx gc` (`1.5GiB` max / `8GiB` min free / `150k` inode floor).
  - Always use `git clone --depth 50`, immediately delete `build/cargo/doc` (~50k inodes!) after `cargo doc`, immediately delete `build/cov` (~5 GiB) after coverage, and immediately `git worktree remove --force <wt> && git worktree prune`.
  - **NEVER delete `/tmp/shell.sock` (or run blanket `rm`/`find -delete` over `/tmp`)!** Deleting `/tmp/shell.sock` or any socket (`-type s`), FIFO (`-type p`), or sandbox daemon file in `/tmp` permanently bricks the container's shell daemon. Always exclude `! -type s ! -type p ! -name '*.sock' ! -name 'shell*'` and only remove explicitly named scratch files in `/tmp`.
  - **Every worker prompt MUST declare one-off (default) vs reusable (`--keep-build`):**
    - **One-off:** After writing & verifying the downloadable `.zip` outside the repo, call `mbx_cleanup_after_zip "$REPO_DIR"` to delete worktrees, build trees, temp scratch, and the checkout itself (keeping ONLY `/working_dir/.mbx` if Rust was used).
    - **Reusable:** Call `mbx_cleanup_after_zip --keep-build "$REPO_DIR"` (keeps warm checkout/build tree, still prunes worktrees, docs, cov & `.profraw`).
- **Shared Container PID Limit (`[Errno 11] Resource temporarily unavailable`):**
  - Before calling `release` on any worker with leftover builds/worktrees/background jobs, clean its checkout/processes first (never abandon orphaned `c_<deadConvId>` trees or stray daemons).
  - `watch` automatically holds an `Errno 11` account silent so the container recycles, then sends one allowlist-guarded janitor (protecting ALL projects' active `c_<convId>` dirs from `load_sessions_raw()`).

### Multi-`agy`-Instance Cooperative Project Ownership & Mandatory VM Wipe on Unclaim (MANDATORY)

1. First line of every new/claimed worker's first prompt MUST be `# Project: <projName>` (auto-enforced by `--project <projName>`).
2. Watchers launched with `--project <projName>` ONLY touch their own project's workers and ONLY claim unnamed `FREE` slots (refusing foreign workers fail-closed with `PROJECT_OWNERSHIP_CONFLICT`).
3. **Unclaim, Wipe VM Filesystem, & Delete Chats Whenever Not Immediately Reusing a VM (MANDATORY):**
   - You MUST unclaim/release a worker (and wipe its account VM once no active workers remain on that account) **anytime you are NOT about to immediately schedule additional work on that VM that needs a git checkout, build tree, or worktree still set up on it to speed up launching the next round of work**.
   - **Never** leave owned workers parked idle, and **never** leave orphaned filesystems, build trees, caches, or conversations behind on unclaimed/FREE account VMs:
     - **Release + auto-wipe in one command:** `gemini_backend.py --project <proj> release --wipe-if-empty <worker...>` (or `"release": [...], "wipe_if_empty": true` in a `dispatch_<proj>/` JSON file). This deletes the released fleet chats remotely via `useDeleteConversationMutation`, returns slots to unnamed `FREE`, and — if zero active workers across ALL projects remain on that account — spawns a short `ephemeralWipe` task that stops any lingering `vm-disk-watchdog.sh` / `/working_dir` processes, runs `chmod -R u+w`, wipes all files/hidden dirs in `/working_dir` plus explicitly allowlisted temp scratch in `/tmp` (**NEVER touching `/tmp/shell.sock` or any socket/FIFO (`! -type s ! -type p ! -name '*.sock' ! -name 'shell*'`) — deleting `/tmp/shell.sock` bricks the sandbox!**), verifies `du -sh /working_dir == 0`, and finishes with `"The workspace is empty."` (`DONE_EMPTY`).
     - **Explicit wipe on already-FREE accounts:** `gemini_backend.py --project <proj> wipe-vm <acct...>` (or `"wipe_vm": [<acct>]` in `dispatch_<proj>/`). Refuses fail-closed (`ACCOUNT_HAS_ACTIVE_WORKERS`) if ANY project still has an active worker on that account.
     - **Automatic deletion of the wipe chat itself:** `gemini_backend.py watch --daemon` automatically calls `backend_release_workers(..., delete_remote=True)` on completed `ephemeralWipe` sessions the instant they reach `DONE_EMPTY`, leaving **zero leftover files AND zero leftover fleet chats** on the unclaimed account!
     - **Personal chat safety:** NEVER delete non-fleet personal conversations on an account (`release` only deletes tracked fleet `convId`s).
   - **When holding a warm VM IS justified:** If you ARE immediately scheduling another round on that account that benefits from the warm git checkout, build tree, `mbx` cache, or shared binary, keep the account warm (cleaning only per-task scratch with `mbx_cleanup_after_zip --keep-build` or keeping `/working_dir/.mbx` / shared bin), and run `release --wipe-if-empty` as soon as the final round on that account completes.

### Authoritative States & Automatic Non-LLM Watch Daemon

`gemini_backend.py watch --project <proj> --daemon` automatically (without LLM intervention):
- Approves safe Computer Use `DONE_APPROVAL` cards (refusing Drive/Workspace connectors & declining `"Hand off tasks to Gemini"` with `"No thank you"`).
- Injects `"Resume / Try again — ..."` into `DONE_RESUME` / failed / empty-zip `DONE_WAIT` turns at `4 Neon High`.
- **Automatic missing-download-card detection & targeted export nudge (`auto_nudge_download_card`):** Whenever a worker finishes in `DONE_WAIT` / `DONE_RESUME` mentioning a deliverable `.zip` in text (`zipNames` excluding input prompt attachments like `stage2_o3.xz.zip`) WITHOUT attaching a downloadable `contribution.usercontent.google.com` file card (`dlUrls == []`), `watch` automatically sends a targeted `"Export/attach deliverable archive — ..."` prompt (instead of the generic continue prompt) telling the worker to attach the `.zip` as a downloadable file card without redoing finished work (still governed by the `30s → 16m` backoff ladder if it fails to attach).
- Aborts (`NkpXw`) and restarts confirmed `ZOMBIE` turns (`>= 12m` silent, or `>= 5m` at 0 steps).
- Auto-releases and deletes completed `ephemeralWipe` full-VM wipe conversations as soon as they reach `DONE_EMPTY` (`BACKEND_AUTO_RELEASED_WIPE`).
- Auto-downloads `DONE+DL` `.zip` archives into `/tmp/fleet_dl_<proj>/harvest_<name>/` and pushes live hydrated state to the Fleet Control Panel (never wiping `WORKING -> UNKNOWN`).
- Auto-resumes paused/failed/empty-zip turns with **per-worker exponential backoff (`30s → 1m → 2m → 4m → 8m → 16m`)** on unproductive/dead-sandbox turns (such as unreachable `/tmp/shell.sock`, failed turns, zero-step stalls, repeated identical outputs, and zombie aborts), while healthy multi-step progress turns resume immediately and reset backoff.
- **Automatic dead-session reap & alternate-node failover:** Once a stuck worker exhausts its 30s → 16m backoff ladder without progress, `watch` stops retrying, logs `retry_exhausted` in Inspect history, reaps/deletes the dead remote conversation via `backend_release_workers(..., delete_remote=True)` (when `originSpec` is recorded and `reruns < 2`), and re-queues the task onto a **different healthy Ultra account** (`excludeAccts` skips the failed account(s)) via the per-account 3-minute launch queue — or marks `GAVE_UP` and emits `worker_retry_exhausted` so the orchestrator can divert to Colab/`pi`/`agy`.
- Runs a 30s backstop Colab idle reap (`--reap-idle-colab-secs 60`).

---

## 3. Single-Tab Fleet Control Panel

Mount or refresh on the single attached `https://gemini.google.com/u/0/app` tab:

```bash
python3 "$FLEET_DIR/gemini_panel.py" --session gemini-pool inject --seed --wait-secs 3
python3 "$FLEET_DIR/gemini_panel.py" --session gemini-pool sync-resources --refresh
```

- **Automatic Live Status Refresh on Tab Install/Re-Install & Zero Dropped Pending Downloads (MANDATORY):**
  - Installing or re-installing the management tab (`gemini_panel.py --session gemini-pool inject --seed`) **automatically refreshes the live status of ALL tracked workers across all projects** (`backend_scan` + `classify_and_update_state` + fresh `survey --skip-web` resource telemetry, plus concurrent `scanAllQuotas()` + `pollAllSessions(null, { force: true })` on browser mount) so reinstalled tabs NEVER display stale cached statuses.
  - **Pending downloads are NEVER dropped or silently acked during status refresh or re-install:** `classify_and_update_state()` persists `dlUrls` and `zipNames` into `STATE_FILE` without calling `mark_acked`, preserves un-acked `DONE+DL` URLs across transient/partial RPC responses for the same `respId`, and carries them intact through `collect_seed_sessions()`, `push_state_to_panel()`, `seedSessions()`, and `updateSessionFromTurn()`. `inject` explicitly reports `statusRefresh.pendingDownloads` so newly finished un-downloaded tasks are always harvested by `watch --daemon` (or `gemini_backend.py download`) and only acked after their `.zip` archive is written on disk.
- **100% CSP Trusted-Types safe** (zero `innerHTML`/`outerHTML`/`insertAdjacentHTML`/`document.write`/`eval`; verified by `python3 "$FLEET_DIR/panel/build.py" --check`).
- **Scroll-preserving updates** (never jumps to top on refresh) and **anti-`UNKNOWN` state guards**.
- **Persistent Multi-Turn Inspect History & Action Log (MANDATORY):**
  - The **Inspect** modal NEVER wipes a worker's prior steps/output when a worker is resumed, approved, re-prompted, or recovered from a zombie (`respId` transitions archive the outgoing turn into persistent `history[]` in both `STATE_FILE` and `localStorage`, and clicking **Inspect** / **Refresh History** also backfills up to 20 past turns directly from Gemini via `hNvQHb`).
  - **Every automated and manual intervention is recorded chronologically in the worker's Inspect history:** watcher actions (`auto_resume`, `auto_nudge_download_card`, `auto_approve`, `auto_deny_drive`, `auto_decline_handoff`, `zombie_abort`, `zombie_resume`, `janitor`, `pid_recycle_hold`, `downloaded`), CLI actions (`new_worker`, `session_started`, `manual_resume` on `prompt --continue`, `manual_prompt`, `manual_approve`, `manual_abort`, `acked`), panel actions, and operator notes.
  - **Rule for agents/operators:** Whenever you manually resume, continue, approve, or otherwise intervene on a worker outside `gemini_backend.py` (for example, clicking **Continue** directly in Chrome), IMMEDIATELY record it in that worker's Inspect history via:
    ```bash
    python3 "$FLEET_DIR/gemini_backend.py" log-action <worker> manual_resume "<why you intervened>" --actor user
    ```
    (or use the inline **`+ Manual Resume` / `+ Log Action`** controls directly inside the Inspect modal).
- **Layout:** Lane A Web UI Account Quota Strip (compact 5h/Wk bars + `- worker` / `+ worker` pool sizing capped at 15) → Multi-Resource Strip (`pi·API`, `pi·OAuth`, `agy·CLI`, `Colab` + clickable Setup Gaps modal) → **`LLM workers`** → visual divider → **`Computational workers`** (Colab VMs listed last, showing `(off)` at `0.00 CU/hr` when torn down).

---

## 4. Multi-Account Google Colab Offload (Full Merged `colab-offload` Protocol)

Each Ultra account gets its own isolated directory `~/.colab/profiles/<name>/` (`gcloud/`, `adc.json`, `sessions.json`).

### 4.1 Strict Zero-Standby Billing & Automatic 15s Reaper Timer

- **NEVER keep Colab VMs on standby when unused!** Billing runs per live VM whether busy or idle, and Colab leaves idle VMs running ~45 min before reclaiming them. Zero shapes are kept (`POOL_KEEP=""`).
- **Ignore `colab usage` balance deltas for single-job cost** (balance lags by many minutes — compute `rate_table × VM_lifetime`).
- **3-Layer Automatic Teardown:**
  1. `fleet_resources.py colab exec` **automatically runs `colab stop -s <session>`** on exit or timeout (pass `--keep` ONLY when chaining another command within `< 60s`).
  2. `fleet_resources.py colab reaper-start --idle-secs 60 --interval 15` runs a singleton PID-guarded 15s timer polling **every** `~/.colab/profiles/*` AND default `~/.config/colab-cli/sessions.json`. Automatically armed by `colab provision` and `colab exec --keep`. Cross-checks real local `colab exec` PIDs (`load_active_workers()` + OS `ps`) — NEVER trusts stale `sessions.json` `running: true`!
  3. `gemini_backend.py watch --daemon` runs a 30s backstop reap (`--reap-idle-colab-secs 60`).
- **On `Allocation refused (precondition failed)`:** Account limits are unpublished and dynamic (e.g., 8 mixed VMs can hit a total-VM cap below the 5-`hm` per-shape measurement). Reap idle VMs immediately, retry every 15s, or spill to another Ultra account.

### 4.2 Measured VM Shapes, Costs, Performance & Budget Planning

| Shape (`colab new` flags) | Cores | RAM | Disk | Cost (CU/hr) | CU / core-hr | Typical Limit / Ultra Acct | Notes |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| Standard CPU *(none)* | 2 | 12 GB | 226 GB | `0.08` | `0.040` | ~5 | **Avoid for cold builds:** 4.6× slower cold Rust build (`62–65m` vs `14.2m` on `hm`) → costs **~40% MORE CUs** than `hm`! Small prebuilt test runs only. |
| **High-Mem CPU (`--high-mem`)** | **8** | **50 GB** | **226 GB** | **`0.26`** | **`0.033`** | **2 (live cap; L4/TPU stack on top)** | **Default workhorse** (AMD EPYC 7B12; boots in 3–5s; best CU/core-hr & CU/GB). |
| T4 (`--gpu T4`) / T4-hm | 2 / 8 | 12 / 50 GB | 226 GB | `1.15` / `1.57` | `0.58` / `0.20` | ~3 / ~3 | CUDA GPU work only. |
| L4 (`--gpu L4`) | 12 | 52 GB | 226 GB | `1.94` | `0.16` | ~3 | Best GPU-host CPU cores/CU when `hm` is full and monthly CUs would expire unspent. |
| TPU v5e-1 (`--tpu V5E1`) | 24 | 47 GB | 226 GB | `3.09` | `0.13` | ~2 | High-core host CPU overflow (exact spelling `V5E1`, NOT `v5e1`). |
| TPU v6e-1 (`--tpu V6E1`) | 44 | 172 GB | 226 GB | `5.09` | `0.12` | — | AMD EPYC 9B14; ~6 min provision time — keep out of quick pools. |
| A100 / A100-hm (`--gpu A100`) | 12 | 83 / 167 GB | 226 GB | `6.73` / `8.88` | `0.56` / `0.74` | — | Heavy GPU only. **TRAP:** misspelled `--gpu` silently allocates an A100 — always check `colab sessions`! |
| G4, H100 | — | — | — | — | — | — | Returns `Service Unavailable`. |

- **Monthly CU expiration planning:** Ultra deposits ~2,500–5,000 CU/mo per account (expiring on the monthly cycle date). Compute `target_rate = units_left / hours_left`. Paid accounts with positive balance are within Colab FAQ terms for batch builds/tests (disallowed: file hosting, proxies, crypto mining, multi-account limit circumvention, free-tier SSH/workers).
- **Incremental builds when chaining back-to-back commands on one VM:** Small commits rebuild ~3× faster than cold (`~290s` vs `852s`), and `RUSTFLAGS="-Zunstable-options --jobs-frontend=8"` speeds cold Rust builds ~14% on `>= 8` cores. Use `--depth 1` clones (`git fetch --depth 1 origin <sha>`). **NEVER** build inside a freshly unpacked tarball (`tar` restores old mtimes → Cargo reuses stale objects from a previous checkout!); always sync into `/content/src` via **`rsync -rlpc --delete`** (checksum, **NO `-t`**).

### 4.3 Reliable Detached Long-Job Protocol (`> 60s`)

`colab exec --timeout S` counts seconds *without output* (default 30s), `%%bash` buffers until exit, and WebSockets can drop (`RuntimeError: Connection was lost`). `fleet_resources.py colab exec` streams line-by-line via Python `subprocess.Popen` to avoid silence timeouts; for multi-hour jobs, run detached:
1. **Pack source cleanly:** `git ls-files -z -co --exclude-standard | tar --null -T - -czf src.tgz` (fail closed if empty / non-git `git archive`!). Also send `tracked.lst` (`git ls-files -z`, skipping deleted paths) so inside the VM `git init && git add -f --pathspec-from-file=tracked.lst --pathspec-file-nul` tracks only tracked files. Upload with 3× retry and empty local `.tgz` right after upload (`: > src.tgz`) so `/tmp` quota (`EDQUOT`) never fills.
2. **Clear previous job & confirm:** Kill by **session** (`p=$(cat /content/job/pgid); [[ $p =~ ^[0-9]+$ ]] && [ "$p" -gt 1 ] && pkill -s "$p"` — NEVER `kill -- -$p` because `timeout` creates child process groups, and NEVER `pkill -s 0` or `p <= 1`!), delete `/content/job` with literal `rm -rf --one-file-system --preserve-root=all /content/job`, and confirm via split-string `echo "CLEA""RED"`.
3. **Launch detached & confirm in a separate call:** `setsid nohup bash /content/job/run.sh "$TOKEN" > /content/job/run.log 2>&1 & echo $! > /content/job/pgid` (guarded by `[ -s pgid ] ||`), confirmed via split-string `echo "LAUNCH""ED"` (3× retry). Remember: `colab exec` takes code on stdin or `-f` (NEVER positional args), and inside `printf '%%%%bash\n...'` every literal `%` must be doubled!
4. **Poll with unique token, CPU-time stall check & vanished-VM abort:** Emit split-string `"JOB""DONE"`, `"RUN""NING ${bytes} ${cpu_secs}"` (`ps -s "$p" -o times=` so quiet compiles count as active!), or `"JOB""DEAD"`. Abort immediately (exit 5) on `Session '[^']*' (not found|appears to be lost)`. Enforce `JOB_LIMIT` and `JOB_STALL` (`1800s`).
5. **Dylib collision & OOM backoff:**
   - On `cannot satisfy dependencies so 'std' only shows up once`: run `cargo clean --target-dir /content/target` once (with `/content/target/CACHEDIR.TAG` present), or isolate `!` commands in `/content/target-pd` with `RUSTFLAGS="-C prefer-dynamic"` + rpaths (`$ORIGIN`, `$ORIGIN/deps`, sysroot libdir).
   - On OOM (`SIGKILL`/`signal: 9`/`memory allocation of .* failed`/`SIGABRT`, NEVER on `exit 124` timeout): halve `--test-threads` (`8 -> 4 -> 2 -> 1`). Cap individual test pieces at `timeout 60`.
6. **Pack `out.tgz` before touching `DONE-$TOKEN`**, download, unpack, empty `: > out.tgz`, kill session, and **immediately `colab stop -s <session>`** (zero standby!).

### 4.4 Colab Container Environment, Kernel Limitations & Privacy

- **Installed vs. Missing:** Ubuntu 24.04 root container (226 GB `/` & `/content`, open internet, `gcc`/`git`/`curl`/`apt-get`/`python3.13`), **NO** Rust (`curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal`, ~17s), **NO** `/usr/bin/time`, **NO** `ld.lld` (some TPU VMs lack `ld` too → install `gcc binutils lld time gawk`), and **`awk` is `mawk`** (rejects GNU awk `match()` 3rd arg / `gensub` / `PROCINFO` → install `gawk`).
- **Ubuntu LLD `.comment`:** Writes `Linker: Ubuntu LLD 18.1.3` — allow one vendor word before `LLD`.
- **Docker container limits:** Root with `SYS_PTRACE`+`SYS_ADMIN`, NO `NET_ADMIN`, NO user systemd bus (`systemd-run --user` fails), NO `ping`, read-only `/sys/fs/cgroup` & `/proc/sys`.
  - **`O_TMPFILE` on overlayfs `/tmp` fails with `EOPNOTSUPP`** → fall back to `memfd_create`.
  - **`vm.overcommit_memory = 1`:** Kernel grants impossible allocations and OOM-kills silently at ~52 GB → guard against `MemTotal + SwapTotal`.
  - **NEVER run `ZED_BENCH_REQUIRE_PMU=1` hardware-PMU scaling on Colab** (`fleet_resources.py colab exec` refuses fail-closed). For Linux `perf`, call `/usr/lib/linux-tools/*/perf` directly (never `command -v perf`), and unset `ZED_METER_DRRUN`/`ZED_METER_ICOUNT`. DynamoRIO software icount requires `--exact --nocapture` and fails if `instr=` is absent. `valgrind --tool=callgrind` conflicts with 64 TiB meter reservations.
  - **Benchmarks:** Run any non-PMU scaling series in ONE job on ONE VM (host load varies across VMs); never compare VM counts against local hardware PMU counts.
  - **Rootless `podman`:** Fails as root; works as a non-root user with `mknod -m 666 /dev/net/tun c 10 200`, `cgroup_manager = "cgroupfs"`, `pidns = "host"`, `default_sysctls = []`.
- **Privacy & safe scripting:**
  - Always scrub `colab` output via `scrub_colab_output()` (strips `@` lines and redacts URLs carrying runtime-proxy tokens). Never print, upload, or commit `sessions.json` or secrets.
  - Never `cp` over a running bash script (corrupts active shells mid-read!) — write `script.new` then atomic `mv script.new script`.
  - Never poll with `pgrep -f <self>` (matches itself forever!); use recorded PIDs, output markers, or bracketed `pgrep -f '[j]ob.sh'`. Close stdin with `0<&-` if hooks block `/dev`.

---

## 5. Driving `pi` (Lane B1) & `agy` CLI (Lane B2) + Multi-Lane Dispatch

```bash
# Lane B1 — Run pi via Google AI Ultra 3P OAuth ($100/mo x 12m, separate from Web UI & agy):
python3 "$FLEET_DIR/fleet_resources.py" run-pi gemini0 --mode oauth --prompt-file /tmp/task.txt --cwd /path/to/repo --model gemini-4-neon:xhigh

# Lane B1 — Run pi via packed ~/.env Gemini API key ($100/mo AI Studio promo):
python3 "$FLEET_DIR/fleet_resources.py" run-pi api0 --mode api-key --prompt-file /tmp/task.txt --cwd /path/to/repo --model gemini-4-neon:xhigh

# Lane B2 — Run isolated agy CLI (automatically refused while Stage B1 pi credits remain unless --force):
python3 "$FLEET_DIR/fleet_resources.py" run-agy gemini0 --prompt-file /tmp/task.txt --cwd /path/to/repo --model gemini-4-neon-xhigh

# Parallel multi-lane batch dispatch (interleaves Lane A Web UI + Lane B1 pi -> Lane B2 agy):
python3 "$FLEET_DIR/fleet_resources.py" dispatch --jobs /tmp/jobs.json --project myproj --dry-run
python3 "$FLEET_DIR/fleet_resources.py" dispatch --jobs /tmp/jobs.json --project myproj --max-parallel 8
```

---

## 6. Authoring Autonomous Prompts, Conflict-Free Integration & Clean Detach

Always write prompt files via Python raw strings (`r"""..."""`) or single-quoted `<<'EOF'` heredocs (never unquoted `<<EOF`). Every worker prompt MUST specify:
0. `# Project: <projName>` on line 1.
1. Non-destructive fresh sync (`git fetch origin && git checkout -B <branch> origin/main`).
2. Strict disjoint file ownership (in-scope files + excluded sibling paths).
3. Full formatting, lint, test, coverage, parity, and benchmark verification gates.
4. Autonomous-completion clause (*"Do NOT stop to ask for confirmation"*).
5. Post-test rebase-until-clean loop onto `origin/main`, forward & reverse `git apply --check changes.patch` on a clean detached worktree (immediately removed & pruned!), and one deliverable `.zip` written outside the checkout (`BASE_COMMIT.txt`, `changes.patch`, `REPORT.md`, `verification_logs.txt`) **explicitly exported/attached as a downloadable file attachment card in the final reply** (instruct workers NOT to merely write `/working_dir/<name>.zip` and mention its path in text, because omitting the downloadable file card leaves the worker in `DONE_WAIT` with `dlUrls == []`).
6. Explicit proactive post-deliverable cleanup (`mbx_cleanup_after_zip` for one-off sessions vs `mbx_cleanup_after_zip --keep-build` for reusable sessions).

**Clean Detach (leaves Chrome and tabs running):**

```bash
agent-browser --session gemini-pool close 2>/dev/null || true
```

---

## 7. Failures Met in Practice & Fixes (Web UI + Dashboard + Colab)

| Symptom | Root Cause | Fix |
| :--- | :--- | :--- |
| Unsolicited *"Allow remote debugging?"* popup | Ran `--auto-connect` or bare `agent-browser` while connected | Exclusively reuse `--session gemini-pool`. |
| `SORRY_REDIRECT` or HTTP `429` | Polling burst or repeated HTML `/u/<K>/app` fetches | Fail-closed immediately; pause polling; let human clear `/sorry`; use 4h XSRF cache + paced chunks. |
| CSP Trusted-Types error on panel inject | `.innerHTML` / `.outerHTML` / `eval()` on `gemini.google.com` | Pure DOM `el()` helper only; verified by `panel/build.py --check`. |
| Higher `/u/K/` duplicates `/u/0/` quotas | Google aliases out-of-range `/u/K/` to `/u/0/` | Stop auto-discovery on first `/u/0/` pool fingerprint match. |
| `"You have too many tasks running (limit: 15)"` | Hit Google's hard 15-task per-account ceiling | Keep `<= 15` slots/account; abort `ZOMBIE` turns via `NkpXw` first. |
| Shared-VM OOM (`SIGKILL`), `ENOSPC`, or `Errno 11` PID exhaustion | All 15 workers on one account share 7.8 GiB RAM, 20 GiB / 471k inodes, and `pids.max` | Source `sandbox_mbx_env.sh`, delete docs/cov/worktrees immediately, run `mbx_cleanup_after_zip`, let `watch` run allowlist janitors + PID recycle holds. |
| Worker finishes in `DONE_WAIT` mentioning `<name>.zip` with no download button (`dlUrls == []`) | Worker wrote `/working_dir/<name>.zip` on disk and mentioned the path in markdown text without exporting/attaching a downloadable file card | Always require *"export/attach `<name>.zip` as a downloadable file attachment card in your final reply"* in worker prompts; `watch` automatically detects non-input `zipNames` with empty `dlUrls` and sends a targeted `auto_nudge_download_card` prompt. |
| Workers flash `WORKING -> UNKNOWN` | Pushing bare dicts without hydrating disk state | `push_state_to_panel` hydrates from `STATE_FILE`; panel refuses `UNKNOWN` overwrites. |
| Re-installed management tab shows stale worker statuses or drops pending `DONE+DL` downloads | Seeding from stale `STATE_FILE` without a live scan, omitting `dlUrls`/`zipNames` in `STATE_FILE`/seed payloads, or overwriting `s.dlUrls` with `[]` on the same `respId` | `gemini_panel.py inject` runs a full live `backend_scan` + resource refresh by default (without acking `DONE+DL`), persists & forwards `dlUrls`/`zipNames` end-to-end, guards same-`respId` pending downloads in `watcher.py`/`state.py`/`20_rpc.js`/`70_bootstrap.js`, and runs `scanAllQuotas()` + `pollAllSessions(null, { force: true })` concurrently on mount. |
| Colab VM still billing after 45 min idle | Colab does not stop idle VMs quickly; stale `sessions.json` `running: true` fooled old checks | Zero-standby policy: default auto-stop in `colab exec`, 15s singleton `colab reaper-start`, and real OS PID/ps checks. |
| `colab exec` drops mid-build (`Connection was lost` / 30s silence timeout) | `%%bash` buffers until exit; long WebSockets drop | Stream via Python `Popen` (built into `colab exec`) or run detached (`setsid nohup` + split-string `"LAUNCH""ED"` + `"JOB""DONE"` + CPU-time stall check). |
| `colab new --gpu <typo>` silently allocates A100 | Colab CLI fallback on unknown GPU string | Always verify shape in `colab sessions` right after `new`; use exact `--tpu V5E1` / `V6E1`. |
| `cannot satisfy dependencies so 'std' only shows up once` on Colab | Mixed feature dylibs across checkouts sharing `/content/target` | Ensure `CACHEDIR.TAG`, run `cargo clean` once, or isolate `!` commands in `/content/target-pd` with `-C prefer-dynamic` + rpaths. |
| `open(O_TMPFILE)` returns `EOPNOTSUPP` or `mawk` breaks log parsing on Colab | Overlayfs `/tmp` lacks `O_TMPFILE`; Ubuntu ships `mawk` | Fall back to `memfd_create`; install `gcc binutils lld time gawk` during VM setup. |
| `gcloud` prints `WARNING: Cannot find a quota project to add to ADC` | Consumer `colaboratory` OAuth scope does not use a GCP quota project | Harmless — ignore it and do **NOT** run `set-quota-project`. |
| `pgrep -f <script>` hangs forever / `cp` corrupts running script | `pgrep` matches caller shell; `cp` overwrites same inode in place | Use recorded PIDs or `pgrep -f '[j]ob.sh'`; always atomic `mv script.new script`. |
