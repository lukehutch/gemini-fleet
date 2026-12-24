"""Zero-tab GraphQL task dispatch: new workers, prompts, slot claiming, approvals, janitors & queues."""

from __future__ import annotations

import json
import os
import pathlib
import random
import re
import sys
import time
import uuid
from typing import Any

from ..browser import ab_eval, broadcast_panel_sync, check_hub_and_sorry_gate
from ..config import (
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    MAX_WORKERS_PER_ACCOUNT,
    WEBUI_LAUNCH_MAX_INTERVAL_SECS,
    WEBUI_LAUNCH_MIN_INTERVAL_SECS,
    WEBUI_LAUNCH_PACER_FILE,
    WEBUI_LAUNCH_QUEUE_DIR,
    FileLock,
    atomic_write_json,
    ensure_project_header,
    extract_project_from_text,
    read_json,
    sanitize_project_name,
    state_lock,
    webui_launch_lock,
)
from ..js_snippets import GQL_HELPER_JS
from .backoff import MAX_ORIGIN_PROMPT_CHARS
from .rpc import backend_delete_conversation, backend_release_workers, backend_scan, backend_upload_attachment
from .state import (
    archive_turn_into_history,
    assert_project_ownership,
    load_sessions_raw,
    load_state,
    make_action_history_entry,
    mark_acked,
    merge_worker_history,
    push_hydrated_state_to_panel,
    resolve_target,
    save_sessions_raw,
    save_state,
    slot_has_active_lease,
)

DEFAULT_CONTINUE_PROMPT = os.environ.get(
    "GEMINI_CONTINUE_PROMPT",
    "Continue right from your persisted workspace without resetting prior work. "
    "SHARED-VM DISK & HYGIENE PROTOCOL (all sibling sessions on this account share ONE ~7.8 GiB / 0-swap / ~20 GiB XFS ~471k-inode VM): "
    "(1) If cloning fresh, always use `git clone --depth 50`. Never delete sibling active checkouts. "
    "(2) Finish all remaining implementation, formatting, lint, test, and benchmark verification gates. "
    "AFTER all verification passes, run `git fetch --depth 50 origin main && git rebase origin/main` (recording exact BASE_COMMIT); "
    "if there are any merge conflicts or colliding upstream edits, resolve them and re-run all verification gates until clean on latest origin/main. "
    "Verify forward & reverse `git apply --check changes.patch` on a clean detached worktree, IMMEDIATELY remove that detached worktree and run `git worktree prune`, "
    "write the deliverable `.zip` archive (`BASE_COMMIT.txt`, `changes.patch`, `REPORT.md`, `verification_logs.txt`) outside the repo directory "
    "AND export/attach that `.zip` as a downloadable file attachment card in your final reply (do NOT merely mention its path in text — writing it to disk without attaching a download link leaves it unharvestable!), "
    "and IMMEDIATELY delete unused worktrees, build caches, temp scratch, and your checkout directory (unless your original prompt asked to keep it for reuse). "
    "CRITICAL: NEVER delete `/tmp/shell.sock` or any socket (`-type s`), FIFO (`-type p`), or sandbox daemon file in `/tmp` — deleting `/tmp/shell.sock` permanently bricks the sandbox container. "
    "Do NOT stop to ask for confirmation.",
)

_INPUT_TOOL_ZIP_RE = re.compile(r"^(?:stage\d+[^/]*\.xz\.zip|toolchain[^/]*\.zip)$", re.I)


def detect_missing_download_card_zip(row: dict[str, Any]) -> str | None:
    """Return the deliverable `.zip` name if the worker finished mentioning a zip without attaching a download card.

    Returns ``None`` when ``dlUrls`` is already populated, when the turn failed, when the worker is not
    paused/waiting (``DONE_WAIT`` / ``DONE_RESUME``), or when the only mentioned `.zip` names are input
    prompt attachments (from ``originSpec.attachments`` or common toolchain bundles like ``stage2_o3.xz.zip``).
    """
    if row.get("dlUrls"):
        return None
    if row.get("isFailedTurn"):
        return None
    if row.get("kind") not in ("DONE_WAIT", "DONE_RESUME"):
        return None
    raw_zips = [str(z).strip() for z in (row.get("zipNames") or []) if str(z).strip().lower().endswith(".zip")]
    if not raw_zips:
        return None
    origin = row.get("originSpec") if isinstance(row.get("originSpec"), dict) else {}
    input_names = {
        pathlib.Path(str(a)).name.lower()
        for a in (origin.get("attachments") or [])
        if str(a).strip()
    }
    candidates = [
        z for z in raw_zips
        if z.lower() not in input_names and not _INPUT_TOOL_ZIP_RE.match(z)
    ]
    if not candidates:
        return None
    for z in candidates:
        zl = z.lower()
        if any(tok in zl for tok in ("deliverable", "patch", "artifact", "bundle", "result")):
            return z
    return candidates[0]


def build_missing_download_card_prompt(zip_name: str) -> str:
    """Build a targeted nudge asking a finished worker to export/attach its on-disk `.zip` as a downloadable file card."""
    return (
        f"Export/attach deliverable archive — Your archive `{zip_name}` was written on disk / mentioned in text, "
        "but NO downloadable file attachment card/URL was attached to your reply! "
        "Do NOT redo finished implementation or tests. Immediately export/attach "
        f"`{zip_name}` (e.g. ensure `/working_dir/{zip_name}` exists, or recreate it cleanly if deleted, and return it "
        "as a downloadable file attachment card in this reply so the orchestrator can download it). "
        "CRITICAL: NEVER delete `/tmp/shell.sock` or any socket/FIFO in `/tmp`."
    )


def build_vm_wipe_prompt(acct: int) -> str:
    """Build a full shared-VM filesystem wipe prompt for an unclaimed account ``acct``.

    Safety: callers MUST verify zero active fleet workers remain across ALL projects on
    ``acct`` before sending this prompt. NEVER delete ``/tmp/shell.sock`` or any socket/FIFO
    in ``/tmp`` (that permanently bricks the container's shell daemon). The response
    intentionally ends with ``The workspace is empty.`` so ``watcher.py`` classifies it as
    ``DONE_EMPTY`` and auto-deletes the ephemeral wipe conversation remotely.
    """
    return (
        f"FULL VM FILESYSTEM WIPE (unclaimed account u/{acct} — zero active workers remain): "
        "Execute ONE clean shell wipe to reclaim all disk/inodes and leave this VM spotless:\n"
        "1. Print BEFORE stats: `df -h / /working_dir /tmp && du -sh /working_dir 2>/dev/null || true`\n"
        "2. Stop any lingering user background disk watchdogs or stray processes whose cwd is inside `/working_dir` "
        "(NEVER kill PID 1, your own shell, or the sandbox shell daemon): "
        "`for p in /proc/[0-9]*; do pid=${p##*/}; [ \"$pid\" = 1 ] && continue; [ \"$pid\" = \"$$\" ] && continue; "
        "cmd=$(tr '\\0' ' ' < \"$p/cmdline\" 2>/dev/null || true); cwd=$(readlink -f \"$p/cwd\" 2>/dev/null || true); "
        "case \"$cmd\" in *vm-disk-watchdog*) kill -TERM \"$pid\" 2>/dev/null || true ;; esac; "
        "case \"$cwd\" in /working_dir*) kill -TERM \"$pid\" 2>/dev/null || true ;; esac; done; sleep 1`\n"
        "3. Make everything writable and wipe ALL files and hidden directories under `/working_dir` "
        "(literal-path `rm -rf --one-file-system --preserve-root=all`, keeping `/working_dir` itself). "
        "CRITICAL — NEVER delete `/tmp/shell.sock` or ANY socket (`-type s`), FIFO (`-type p`), or sandbox/system daemon file in `/tmp` "
        "(deleting `/tmp/shell.sock` permanently bricks the sandbox container!). Only remove explicitly allowlisted temp scratch under `/tmp`:\n"
        "   `chmod -R u+w /working_dir 2>/dev/null || true`\n"
        "   `find /working_dir -mindepth 1 -maxdepth 1 -exec rm -rf --one-file-system --preserve-root=all {} + 2>/dev/null || true`\n"
        "   `find /tmp -mindepth 1 -maxdepth 1 -user \"$(id -u)\" ! -type s ! -type p ! -name '*.sock' ! -name 'shell*' \\( -name 'rustc*' -o -name 'zed_*' -o -name '*.profraw' -o -name 's2*' -o -name 'p5_*' -o -name 'cargo*' -o -name 'cc*' -o -name 'tmp.*' \\) -exec rm -rf --one-file-system --preserve-root=all {} + 2>/dev/null || true`\n"
        "4. Print AFTER stats: `df -h / /working_dir /tmp && du -sh /working_dir && ls -la /working_dir`\n"
        "5. Do NOT create any files or zip archives. End your reply with the exact sentence: `The workspace is empty.`"
    )


def backend_wipe_account_vm(
    acct: int,
    *,
    project: str,
    model: str | None = DEFAULT_MODEL,
    effort: str | None = DEFAULT_EFFORT,
    force: bool = False,
) -> dict[str, Any]:
    """Launch an ephemeral full-VM wipe conversation on ``acct`` if no active workers remain.

    Refuses fail-closed (``ACCOUNT_HAS_ACTIVE_WORKERS``) whenever ANY project still holds a
    tracked active ``convId`` on ``acct`` (unless ``force=True``). Marks the spawned slot with
    ``ephemeralWipe: True`` so ``watch`` automatically deletes the wipe chat remotely once it
    reaches ``DONE_EMPTY``.
    """
    proj = sanitize_project_name(project)
    if not proj:
        raise RuntimeError("backend_wipe_account_vm requires a valid project name")
    with state_lock():
        entries = load_sessions_raw()
        active_on_acct = [
            {"name": e.get("name"), "project": e.get("project"), "convId": e.get("convId")}
            for e in entries
            if int(e.get("acct", -1)) == int(acct) and e.get("convId")
        ]
    if active_on_acct and not force:
        return {
            "ok": False,
            "skipped": True,
            "acct": int(acct),
            "reason": "ACCOUNT_HAS_ACTIVE_WORKERS",
            "active": active_on_acct,
        }
    res = backend_new_worker(
        int(acct),
        build_vm_wipe_prompt(int(acct)),
        model=model,
        effort=effort,
        register=True,
        force=force,
        project=proj,
    )
    if res.get("ok") and res.get("convId"):
        with state_lock():
            entries = load_sessions_raw()
            for e in entries:
                if int(e.get("acct", -1)) == int(acct) and e.get("convId") == res.get("convId"):
                    e["ephemeralWipe"] = True
                    break
            save_sessions_raw(entries)
    res["ephemeralWipe"] = bool(res.get("ok"))
    return res


def build_account_janitor_prompt(acct: int) -> str:
    """Build an allowlist-guarded shared-VM disk & PID janitor prompt protecting ALL active projects on ``acct``."""
    entries = load_sessions_raw()
    live_cids = sorted({str(e["convId"]) for e in entries if int(e.get("acct", -1)) == int(acct) and e.get("convId")})
    allow_csv = " ".join(f"c_{c}" for c in live_cids)
    return (
        f"URGENT SHARED-VM DISK & PID JANITOR (run FIRST on account u{acct} before continuing your task): "
        "The shared sandbox container (`/working_dir` `/dev/vdb` 20 GiB / ~471k inodes + container `pids.max` process limit) "
        "hit disk/inode exhaustion OR `[Errno 11] Resource temporarily unavailable` PID exhaustion because completed/released "
        "conversations (`c_<deadConvId>`), stray background processes, unused git worktrees, and old build trees were left behind. "
        "Execute this SAFE, ALLOWLIST-GUARDED cleanup right now:\n"
        "1. Print BEFORE stats: `ps -e --no-headers | wc -l; ps -eo pid,ppid,etime,comm,args | head -n 40; df -h / /working_dir && df -hi /working_dir && du -sh /working_dir/* /working_dir/.[!.]* 2>/dev/null | sort -hr | head -n 35`\n"
        f"2. EXACT live-session allowlist across ALL projects on u{acct} (NEVER delete these dirs, nor `.mbx`, `.cargo`, `.tmp`, `.zed_shared_bin`):\n"
        f"   `LIVE_ALLOW=\" {allow_csv} \"`\n"
        "3. Safely clear stray/orphan PIDs FIRST (NEVER kill PID 1, your own shell/subshell, or the sandbox shell daemon):\n"
        "   Inspect `/proc/[0-9]*/cwd` and `ps -eo pid,etimes,comm,args`: terminate (`kill -TERM`, then `kill -KILL` after 2s) ONLY stray/orphan "
        "`cargo`, `rustc`, `rust-lld`, `zedc`, `sleep`, `tail`, or `watch` processes whose `/proc/$pid/cwd` points into a dead `c_*` directory NOT in `$LIVE_ALLOW`, "
        "OR stuck orphaned `sleep`/`tail` pollers with `etimes > 600`.\n"
        "4. Safely reclaim disk space & inodes:\n"
        "   a) Remove legacy pre-`mbx` shared target dirs: `rm -rf --one-file-system --preserve-root=all /working_dir/.zed_shared_target /working_dir/.zed_shared_target_* /working_dir/.shared_target* 2>/dev/null || true`\n"
        "   b) Delete ONLY orphaned `/working_dir/c_*` directories whose basename is NOT in `$LIVE_ALLOW` AND has no active process cwd in `/proc/[0-9]*/cwd` (`rm -rf --one-file-system --preserve-root=all \"$d\"`).\n"
        "   c) Inside `/working_dir/c_*`, delete ONLY stale `build/cargo/doc`, `target/doc`, `build/cov`, `target/llvm-cov-target`, and `target/debug/incremental` dirs with no files modified in the last 10 min. Also remove redundant `/working_dir/.cargo/registry/cache/*.crate` (>60m), prune stale git worktrees (`git worktree prune`), `/working_dir/.tmp/*` (>30m), and `/tmp/rustc*`, `/tmp/*.profraw` (>20m). CRITICAL: NEVER delete `/tmp/shell.sock` or any socket (`-type s`) / FIFO (`-type p`) / `*.sock` file in `/tmp` (deleting `/tmp/shell.sock` permanently bricks the sandbox container!).\n"
        "   d) If `/working_dir/.mbx/bin/mbx` exists (Rust projects only), run `MBX_CACHE_DIR=/working_dir/.mbx/cache MBX_GC_MAX_TOTAL_SIZE=1.5GiB MBX_GC_MIN_FREE_SIZE=8GiB /working_dir/.mbx/bin/mbx gc || true` (NEVER delete `/working_dir/.mbx` if a sibling Rust project uses it).\n"
        "   e) If `/working_dir` still has `< 6 GiB` free or `< 150,000` free inodes, remove `build/cargo` / `target` inside idle (no file modified in last 20 min, no active proc) `$LIVE_ALLOW` checkouts.\n"
        "5. Print AFTER stats: `ps -e --no-headers | wc -l; df -h / /working_dir && df -hi /working_dir && du -sh /working_dir/* /working_dir/.[!.]* 2>/dev/null | sort -hr | head -n 25`\n"
        "6. Immediately proceed with your assigned task and delete unused worktrees, build caches, temp scratch, and your checkout directory once your `.zip` deliverable is written outside the repo. Do NOT stop to ask for confirmation."
    )


def _pacer_acct_map(rec: Any) -> dict[str, dict[str, Any]]:
    """Extract normalized ``byAcct`` map from ``webui_launch_pacer.json`` (tolerating legacy flat schema)."""
    if not isinstance(rec, dict):
        return {}
    raw = rec.get("byAcct")
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
    return {}


def peek_webui_launch_pacer(*, acct: int | None = None, now_fn: Any = time.time) -> dict[str, Any]:
    """Return current per-account Web UI new-session launch timer state without mutating it.

    Enforces ``>= 180s`` (3 minutes) between launches *within* the same Ultra account while
    allowing different Ultra accounts (``u/0``, ``u/2``, ...) to launch in parallel with zero delay.
    """
    now = float(now_fn())
    rec = read_json(WEBUI_LAUNCH_PACER_FILE, {})
    by_acct = _pacer_acct_map(rec)
    if acct is not None:
        key = str(int(acct))
        arec = by_acct.get(key) or {}
        next_allowed = float(arec.get("nextAllowedTs") or 0.0)
        wait_s = max(0.0, next_allowed - now)
        return {
            "acct": int(acct),
            "ready": wait_s <= 0.0,
            "waitSecs": round(wait_s, 2),
            "nextAllowedTs": next_allowed,
            "lastScheduledTs": float(arec.get("lastScheduledTs") or 0.0),
            "lastGapSecs": float(arec.get("nextGapSecs") or 0.0),
            "minIntervalSecs": WEBUI_LAUNCH_MIN_INTERVAL_SECS,
            "maxIntervalSecs": WEBUI_LAUNCH_MAX_INTERVAL_SECS,
        }

    acct_summary: dict[str, dict[str, Any]] = {}
    for k, arec in sorted(by_acct.items(), key=lambda kv: (0, int(kv[0])) if kv[0].isdigit() else (1, kv[0])):
        na = float(arec.get("nextAllowedTs") or 0.0)
        ws = max(0.0, na - now)
        acct_summary[k] = {
            "ready": ws <= 0.0,
            "waitSecs": round(ws, 2),
            "nextAllowedTs": na,
            "lastScheduledTs": float(arec.get("lastScheduledTs") or 0.0),
            "lastGapSecs": float(arec.get("nextGapSecs") or 0.0),
        }
    return {
        "scope": "per_account",
        "ready": True,
        "byAcct": acct_summary,
        "minIntervalSecs": WEBUI_LAUNCH_MIN_INTERVAL_SECS,
        "maxIntervalSecs": WEBUI_LAUNCH_MAX_INTERVAL_SECS,
    }


def reserve_webui_launch_slot(
    *,
    acct: int | None = None,
    min_interval_s: float | None = None,
    max_interval_s: float | None = None,
    sleep_fn: Any = time.sleep,
    now_fn: Any = time.time,
    rand_fn: Any = random.uniform,
    label: str = "",
) -> dict[str, Any]:
    """Enforce a cross-process ``>= 180s`` (random ``[180s, 210s]``) interval WITHIN each Ultra account.

    Different Ultra accounts (e.g. ``u/0``, ``u/2``, ``u/3``) have independent pacer slots and
    launch in parallel with zero wait between accounts. Within the same account, callers reserve
    sequential FIFO slots under ``webui_launch_lock()``, release the lock, and sleep until their
    scheduled launch timestamp.
    """
    lo = WEBUI_LAUNCH_MIN_INTERVAL_SECS if min_interval_s is None else float(min_interval_s)
    hi = WEBUI_LAUNCH_MAX_INTERVAL_SECS if max_interval_s is None else float(max_interval_s)
    if min_interval_s is None:
        lo = max(180.0, lo)
    if hi < lo:
        hi = lo
    acct_key = str(int(acct)) if acct is not None else "global"

    with webui_launch_lock():
        now = float(now_fn())
        rec = read_json(WEBUI_LAUNCH_PACER_FILE, {})
        if not isinstance(rec, dict):
            rec = {}
        by_acct = _pacer_acct_map(rec)
        arec = by_acct.get(acct_key) or {}
        prev_next = float(arec.get("nextAllowedTs") or 0.0)
        scheduled_ts = max(now, prev_next)
        wait_s = max(0.0, scheduled_ts - now)
        gap_s = float(rand_fn(lo, hi))
        next_allowed = scheduled_ts + gap_s
        by_acct[acct_key] = {
            "lastScheduledTs": scheduled_ts,
            "nextAllowedTs": next_allowed,
            "nextGapSecs": round(gap_s, 3),
            "minIntervalSecs": lo,
            "maxIntervalSecs": hi,
            "lastLabel": label,
            "updatedTs": int(now),
        }
        atomic_write_json(
            WEBUI_LAUNCH_PACER_FILE,
            {
                "scope": "per_account",
                "byAcct": by_acct,
                "minIntervalSecs": lo,
                "maxIntervalSecs": hi,
                "updatedTs": int(now),
            },
        )

    if wait_s > 0.0:
        tag = f" ({label})" if label else ""
        acct_tag = f"u/{acct_key}" if acct is not None else "global"
        print(
            f"[webui-launch-pacer] waiting {wait_s:.1f}s before launching new Web UI session on {acct_tag}{tag} "
            f"(next same-account gap={gap_s:.1f}s in [{lo:.0f}s, {hi:.0f}s]; other accounts unaffected)",
            file=sys.stderr,
            flush=True,
        )
        sleep_fn(wait_s)
    return {
        "acct": int(acct) if acct is not None else None,
        "waitedSecs": round(wait_s, 3),
        "scheduledTs": scheduled_ts,
        "nextAllowedTs": next_allowed,
        "nextGapSecs": round(gap_s, 3),
    }


def enqueue_webui_launch(
    project: str,
    requests: list[dict[str, Any]],
    *,
    model: str | None = DEFAULT_MODEL,
    effort: str | None = DEFAULT_EFFORT,
    max_active_per_acct: int = MAX_WORKERS_PER_ACCOUNT,
    queue_dir: pathlib.Path | str | None = None,
) -> list[dict[str, Any]]:
    """Enqueue new Web UI session submissions to be launched one at a time on a random 60–120s timer."""
    proj = sanitize_project_name(project)
    if not proj:
        raise ValueError("enqueue_webui_launch requires a non-empty --project name")
    qdir = pathlib.Path(queue_dir).expanduser() if queue_dir else WEBUI_LAUNCH_QUEUE_DIR
    qdir.mkdir(parents=True, exist_ok=True)
    base_ns = time.time_ns()
    queued: list[dict[str, Any]] = []
    for idx, req in enumerate(requests):
        item = dict(req)
        if item.get("file") and not item.get("text"):
            item["text"] = pathlib.Path(item["file"]).read_text()
            item.pop("file", None)
        if not str(item.get("text") or "").strip():
            queued.append({"index": idx, "ok": False, "error": "empty_prompt"})
            continue
        item.setdefault("model", model or DEFAULT_MODEL)
        item.setdefault("effort", effort or DEFAULT_EFFORT)
        item["project"] = proj
        item["max_active_per_acct"] = int(max_active_per_acct)
        item["enqueuedTs"] = int(time.time())
        fname = f"{base_ns + idx:020d}_{proj}_{idx:03d}.json"
        target = qdir / fname
        atomic_write_json(target, item)
        queued.append({"index": idx, "ok": True, "queuedFile": str(target), "project": proj})
    return queued


def list_queued_webui_launches(
    *,
    project: str | None = None,
    queue_dir: pathlib.Path | str | None = None,
) -> list[dict[str, Any]]:
    """List pending queued Web UI session submissions in FIFO order."""
    proj = sanitize_project_name(project)
    qdir = pathlib.Path(queue_dir).expanduser() if queue_dir else WEBUI_LAUNCH_QUEUE_DIR
    if not qdir.exists():
        return []
    out: list[dict[str, Any]] = []
    for jf in sorted(qdir.glob("*.json")):
        data = read_json(jf, None)
        if not isinstance(data, dict):
            continue
        if proj and sanitize_project_name(data.get("project")) != proj:
            continue
        out.append({
            "file": jf.name,
            "project": data.get("project"),
            "acct": data.get("acct"),
            "name": data.get("name"),
            "model": data.get("model"),
            "effort": data.get("effort"),
            "enqueuedTs": data.get("enqueuedTs"),
            "promptHead": str(data.get("text") or "")[:100],
        })
    return out


_PERMANENT_QUEUE_ERRORS = frozenset({
    "empty_prompt",
    "missing_project",
})


def _is_retryable_queue_result(item: dict[str, Any] | None) -> tuple[bool, str]:
    """Return ``(retryable, reason)`` for a single ``backend_claim_and_start`` result."""
    if not isinstance(item, dict):
        return (True, "empty_result")
    if item.get("ok"):
        return (False, "ok")
    if item.get("blocked"):
        return (True, f"blocked:{item.get('blocked')}")
    if item.get("skipped_1095"):
        return (True, "skipped_1095")
    err = str(item.get("error") or "")
    if err in _PERMANENT_QUEUE_ERRORS or err.startswith(("PROJECT_HEADER_MISMATCH", "PROJECT_OWNERSHIP_CONFLICT")):
        return (False, err)
    if err in ("no_unnamed_free_worker_available", "already_running_on_backend") or err.startswith("SLOT_ALREADY_LEASED"):
        return (True, err)
    send = item.get("send") if isinstance(item.get("send"), dict) else {}
    if _is_sorry_or_bot_gate(send):
        return (True, f"bot_gate:{send.get('blocked') or send.get('status')}")
    if "1095" in str(send.get("errSnippet") or "") or "1095" in err:
        return (True, "quota_1095")
    return (True, err or "transient_send_failure")


def _resolve_queued_job_target_acct(spec: dict[str, Any], launched_accts: set[int], now_fn: Any) -> tuple[int | None, bool]:
    """Determine target account for a queued launch spec and whether its per-account 3m pacer is ready.

    Returns ``(resolved_acct, is_ready)``. When ``spec`` specifies no account/name, picks the
    least-loaded free account whose per-account pacer is ready and not yet launched this cycle.
    """
    if spec.get("acct") is not None:
        a = int(spec["acct"])
        if a in launched_accts:
            return (a, False)
        return (a, bool(peek_webui_launch_pacer(acct=a, now_fn=now_fn)["ready"]))
    if spec.get("name"):
        entries = load_sessions_raw()
        slot = next((e for e in entries if e["name"] == str(spec["name"])), None)
        if slot is not None:
            a = int(slot["acct"])
            if a in launched_accts:
                return (a, False)
            return (a, bool(peek_webui_launch_pacer(acct=a, now_fn=now_fn)["ready"]))
        return (None, True)
    # Wildcard account: find any free unleased slot whose account pacer is ready right now.
    exclude_accts = {int(x) for x in (spec.get("excludeAccts") or [])}
    entries = load_sessions_raw()
    now = float(now_fn())
    max_per = int(spec.get("max_active_per_acct") or MAX_WORKERS_PER_ACCOUNT)
    active_cnt: dict[int, int] = {}
    free_accts: set[int] = set()
    for e in entries:
        a = int(e["acct"])
        if e.get("convId") or slot_has_active_lease(e, now=now):
            active_cnt[a] = active_cnt.get(a, 0) + 1
        elif not e.get("project"):
            free_accts.add(a)
    if not free_accts:
        # No tracked free slots in sessions.json — let backend_claim_and_start decide (supports mocked tests too)
        pacer_all = peek_webui_launch_pacer(now_fn=now_fn)
        by_a = pacer_all.get("byAcct") or {}
        if by_a and all(not v.get("ready") for v in by_a.values()):
            return (None, False)
        return (None, True)
    ready_accts = [
        a for a in sorted(free_accts, key=lambda x: (active_cnt.get(x, 0), x))
        if a not in launched_accts
        and a not in exclude_accts
        and active_cnt.get(a, 0) < max_per
        and bool(peek_webui_launch_pacer(acct=a, now_fn=now_fn)["ready"])
    ]
    if not ready_accts:
        return (None, False)
    return (ready_accts[0], True)


def drain_webui_launch_queue(
    *,
    project: str | None = None,
    default_model: str = DEFAULT_MODEL,
    default_effort: str = DEFAULT_EFFORT,
    queue_dir: pathlib.Path | str | None = None,
    now_fn: Any = time.time,
) -> dict[str, Any]:
    """Launch AT MOST ONE queued Web UI session PER READY ACCOUNT (3-minute spacing per account; parallel across accounts).

    Serialized via a queue directory lock so concurrent watchers never double-launch the same
    queued job. Retryable/unfilled failures (e.g. ``no_unnamed_free_worker_available``, ``1095``,
    or bot-gate blocks) keep the job in the pending queue instead of silently dropping it.
    """
    proj = sanitize_project_name(project)
    qdir = pathlib.Path(queue_dir).expanduser() if queue_dir else WEBUI_LAUNCH_QUEUE_DIR
    if not qdir.exists():
        return {"launched": 0, "pending": 0, "pacer": peek_webui_launch_pacer(now_fn=now_fn)}

    with FileLock(qdir / ".queue.lock"):
        pending_files: list[tuple[pathlib.Path, dict[str, Any]]] = []
        for jf in sorted(qdir.glob("*.json")):
            spec = read_json(jf, None)
            if not isinstance(spec, dict):
                continue
            if proj and sanitize_project_name(spec.get("project")) != proj:
                continue
            pending_files.append((jf, spec))
        if not pending_files:
            return {"launched": 0, "pending": 0, "pacer": peek_webui_launch_pacer(now_fn=now_fn)}

        done_dir = qdir / "done"
        done_dir.mkdir(parents=True, exist_ok=True)
        launched_results: list[dict[str, Any]] = []
        launched_accts: set[int] = set()
        deferred: list[dict[str, Any]] = []
        archived_count = 0

        for jf, spec in pending_files:
            item_proj = sanitize_project_name(spec.get("project") or proj)
            if not item_proj:
                out = {"file": jf.name, "project": None, "ts": int(now_fn()), "ok": False, "error": "missing_project"}
                atomic_write_json(done_dir / f"{jf.stem}.result.json", out)
                if jf.exists():
                    jf.replace(done_dir / jf.name)
                archived_count += 1
                continue

            cand_acct, is_ready = _resolve_queued_job_target_acct(spec, launched_accts, now_fn)
            if not is_ready:
                deferred.append({"file": jf.name, "project": item_proj, "acct": cand_acct, "reason": "per_acct_pacer_cooldown"})
                continue

            req = {
                "text": spec.get("text") or "",
                "acct": spec.get("acct") if spec.get("acct") is not None else cand_acct,
                "name": spec.get("name"),
                "model": spec.get("model") or default_model,
                "effort": spec.get("effort") or default_effort,
                "attachments": spec.get("attachments") or [],
                "excludeAccts": spec.get("excludeAccts") or [],
                "failoverMeta": spec.get("failoverMeta"),
            }
            res = backend_claim_and_start(
                item_proj,
                [req],
                model=req["model"],
                effort=req["effort"],
                max_active_per_acct=int(spec.get("max_active_per_acct") or MAX_WORKERS_PER_ACCOUNT),
            )
            first = res[0] if res else None
            if isinstance(first, dict) and (first.get("blocked") or _is_sorry_or_bot_gate(first.get("send"))):
                raise RuntimeError(f"HUB_GATE_BLOCKED: {json.dumps({'blocked': first.get('blocked') or first.get('send'), 'file': jf.name})}")
            retryable, reason = _is_retryable_queue_result(first)
            if retryable:
                deferred.append({"file": jf.name, "project": item_proj, "acct": req.get("acct"), "reason": reason, "result": first})
                print(
                    f"WEBUI_LAUNCH_QUEUE_DEFERRED file={jf.name} project={item_proj} "
                    f"reason={reason} pending={len(pending_files) - archived_count}",
                    file=sys.stderr,
                    flush=True,
                )
                if reason == "no_unnamed_free_worker_available" and spec.get("acct") is None and not spec.get("name"):
                    break
                continue

            out = {"file": jf.name, "project": item_proj, "ts": int(now_fn()), "result": res}
            atomic_write_json(done_dir / f"{jf.stem}.result.json", out)
            if jf.exists():
                jf.replace(done_dir / jf.name)
            archived_count += 1
            ok_flag = bool(first and first.get("ok"))
            if ok_flag:
                launched_results.append(first)
                if first.get("acct") is not None:
                    launched_accts.add(int(first["acct"]))
                elif cand_acct is not None:
                    launched_accts.add(int(cand_acct))
                else:
                    # Unknown/mocked account without acct field -> launch at most 1 per wildcard drain
                    break
            print(
                f"WEBUI_LAUNCH_QUEUE_LAUNCHED file={jf.name} project={item_proj} "
                f"acct={first.get('acct') if isinstance(first, dict) else cand_acct} "
                f"ok={ok_flag} remaining={len(pending_files) - archived_count}",
                file=sys.stderr,
                flush=True,
            )

        remaining = len(pending_files) - archived_count
        ret: dict[str, Any] = {
            "launched": len(launched_results),
            "pending": remaining,
            "result": launched_results,
            "pacer": peek_webui_launch_pacer(now_fn=now_fn),
        }
        if deferred:
            ret["deferred"] = len(deferred)
            ret["reason"] = deferred[0]["reason"]
            ret["deferredDetails"] = deferred
        return ret


def _interleave_by_acct(items: list[Any], acct_fn: Any) -> list[Any]:
    """Interleave items round-robin across Google account indices."""
    by_acct: dict[int, list[Any]] = {}
    for item in items:
        by_acct.setdefault(int(acct_fn(item)), []).append(item)
    ordered: list[Any] = []
    accts = sorted(by_acct.keys())
    idx = 0
    while True:
        added = False
        for a in accts:
            if idx < len(by_acct[a]):
                ordered.append(by_acct[a][idx])
                added = True
        if not added:
            break
        idx += 1
    return ordered


def _unclaim_slot_if_empty(acct: int, name: str, *, lease_token: str | None = None) -> None:
    """Release an optimistically leased ``convId=None`` slot if RPC creation failed."""
    with state_lock():
        entries = load_sessions_raw()
        for e in entries:
            if int(e["acct"]) == acct and e["name"] == name and not e.get("convId"):
                if lease_token is not None and e.get("leaseToken") and e.get("leaseToken") != lease_token:
                    continue
                e["project"] = None
                e.pop("reservedUntilTs", None)
                e.pop("reservedProject", None)
                e.pop("leaseToken", None)
        save_sessions_raw(entries)


def _resolve_attachments_for_acct(acct: int, attachments: list[str] | None) -> list[dict[str, Any]]:
    """Upload local attachment file path(s) for ``acct`` via Scotty and return GraphQL attachment objects."""
    if not attachments:
        return []
    return [backend_upload_attachment(int(acct), p) for p in attachments]


def backend_new_worker(
    acct: int,
    prompt: str,
    name: str | None = None,
    model: str | None = DEFAULT_MODEL,
    effort: str | None = DEFAULT_EFFORT,
    register: bool = True,
    force: bool = False,
    project: str | None = None,
    attachments: list[str] | None = None,
) -> dict[str, Any]:
    """Create a brand-new Task worker via direct GraphQL ``executeSubscription`` (zero tabs/popups)."""
    proj = sanitize_project_name(project) or extract_project_from_text(prompt)
    prompt = ensure_project_header(prompt, proj)

    with state_lock():
        existing_entries = load_sessions_raw()
        now_ts = time.time()
        active_on_acct = [
            s for s in existing_entries
            if int(s["acct"]) == int(acct) and (s.get("convId") or slot_has_active_lease(s, now=now_ts))
        ]
        if not force and len(active_on_acct) >= MAX_WORKERS_PER_ACCOUNT:
            raise RuntimeError(
                f"PER_ACCOUNT_WORKER_LIMIT: u/{acct} already has {len(active_on_acct)} active/leased workers "
                f"(hard server limit: {MAX_WORKERS_PER_ACCOUNT} concurrent tasks per account; pass --force to override)."
            )

    gate = check_hub_and_sorry_gate()
    if not gate.get("ok"):
        raise RuntimeError(f"HUB_GATE_BLOCKED: {json.dumps(gate)}")
    # Reserve this account's 3-minute launch window BEFORE claiming/leasing a FREE slot so
    # concurrent launchers never race on the same FREE slot during the pacer wait (other accounts
    # launch in parallel with zero delay).
    reserve_webui_launch_slot(acct=int(acct), label=f"new-worker:u/{int(acct)}:{name or 'auto'}")

    lease_token = uuid.uuid4().hex
    reserved_slot_name = name
    leased_slot = False
    with state_lock():
        existing_entries = load_sessions_raw()
        now_ts = time.time()
        active_on_acct = [
            s for s in existing_entries
            if int(s["acct"]) == int(acct) and (s.get("convId") or slot_has_active_lease(s, now=now_ts))
        ]
        if not force and len(active_on_acct) >= MAX_WORKERS_PER_ACCOUNT:
            raise RuntimeError(
                f"PER_ACCOUNT_WORKER_LIMIT: u/{acct} already has {len(active_on_acct)} active/leased workers "
                f"(hard server limit: {MAX_WORKERS_PER_ACCOUNT} concurrent tasks per account; pass --force to override)."
            )
        chosen_slot: dict[str, Any] | None = None
        if reserved_slot_name:
            chosen_slot = next(
                (s for s in existing_entries if int(s["acct"]) == int(acct) and s["name"] == reserved_slot_name),
                None,
            )
            if chosen_slot is not None and not force:
                if chosen_slot.get("convId"):
                    raise RuntimeError(f"SLOT_ALREADY_ACTIVE: u/{acct}:{reserved_slot_name} already has convId={chosen_slot['convId']}")
                if slot_has_active_lease(chosen_slot, now=now_ts):
                    raise RuntimeError(f"SLOT_ALREADY_LEASED: u/{acct}:{reserved_slot_name} is leased by another launch")
        else:
            free_on_acct = [
                s for s in existing_entries
                if int(s["acct"]) == int(acct)
                and not s.get("convId")
                and not s.get("project")
                and not slot_has_active_lease(s, now=now_ts)
            ]
            if free_on_acct:
                chosen_slot = free_on_acct[0]
                reserved_slot_name = chosen_slot["name"]
        if chosen_slot is not None and not chosen_slot.get("convId"):
            chosen_slot["reservedUntilTs"] = now_ts + 240.0
            chosen_slot["reservedProject"] = proj
            chosen_slot["leaseToken"] = lease_token
            save_sessions_raw(existing_entries)
            leased_slot = True

    try:
        uploaded_attachments = _resolve_attachments_for_acct(int(acct), attachments)
        js = f"""(async () => {{
{GQL_HELPER_JS}
  const send = await gqlSendTaskTurn({{
    acct: {int(acct)},
    convId: null,
    text: {json.dumps(prompt)},
    model: {json.dumps(model or DEFAULT_MODEL)},
    effort: {json.dumps(effort or DEFAULT_EFFORT)},
    isConfirmation: false,
    attachments: {json.dumps(uploaded_attachments)},
  }});
  let verify = null;
  if (send.ok && send.convId) {{
    await new Promise(r => setTimeout(r, 2500));
    const q = await gqlExecuteQuery({int(acct)}, 'SavedConversationPageQuery', {{ conversationId: 'c_' + send.convId }});
    const t0 = q?.body?.data?.viewer?.conversationTurns?.edges?.[0]?.node;
    const r = t0?.response || {{}};
    verify = {{
      reqId: t0?.currentTurnIdentifiers?.requestId || null,
      modelAttr: r.modelAttributionName || null,
      modeCategory: r.resolvedModeCategory || null,
      thinkingLevel: r.thinkingLevel || null,
      finalResponse: r.finalResponse,
    }};
  }}
  return JSON.stringify({{ send, verify }});
}})()"""
        res = ab_eval(js, timeout=60, retries=0)
    except Exception:
        if leased_slot and reserved_slot_name:
            _unclaim_slot_if_empty(int(acct), reserved_slot_name, lease_token=lease_token)
        raise
    if not isinstance(res, dict):
        if leased_slot and reserved_slot_name:
            _unclaim_slot_if_empty(int(acct), reserved_slot_name, lease_token=lease_token)
        return {"ok": False, "raw": res}
    send = res.get("send") or {}
    verify = res.get("verify") or {}
    cid = send.get("convId")
    ok = bool(send.get("ok") and cid)
    worker_name = reserved_slot_name or (f"u{acct}_{cid[:6]}" if cid else f"u{acct}_new")
    if ok and register and cid:
        start_ev = make_action_history_entry(
            "new_worker",
            f"Started new worker session ({model or DEFAULT_MODEL} · {effort or DEFAULT_EFFORT})",
            actor="cli",
            detail=prompt[:300],
            meta={"reqId": verify.get("reqId") or send.get("reqId")},
        )
        with state_lock():
            entries = load_sessions_raw()
            replaced = False
            for e in entries:
                if int(e["acct"]) == int(acct) and e["name"] == worker_name:
                    e["convId"] = str(cid)
                    e["project"] = proj
                    e.pop("reservedUntilTs", None)
                    e.pop("reservedProject", None)
                    e.pop("leaseToken", None)
                    replaced = True
                    break
            if not replaced:
                entries.append({"name": worker_name, "acct": int(acct), "convId": str(cid), "project": proj})
            save_sessions_raw(entries)
            st = load_state()
            now_ts = int(time.time())
            st.setdefault("convs", {})[f"{int(acct)}:{cid}"] = {
                "name": worker_name,
                "acct": int(acct),
                "convId": str(cid),
                "project": proj,
                "respId": verify.get("reqId") or send.get("reqId"),
                "promptHead": prompt[:200],
                "candState": [1],
                "stepCount": 0,
                "lastStep": "Starting turn…",
                "steps": [],
                "lastChangeTs": now_ts,
                "firstSeenTs": now_ts,
                "lastPollTs": now_ts,
                "errStreak": 0,
                "kind": "LIVE",
                "originSpec": {
                    "text": prompt[:MAX_ORIGIN_PROMPT_CHARS],
                    "attachments": [str(a) for a in (attachments or []) if isinstance(a, str)],
                    "model": model or DEFAULT_MODEL,
                    "effort": effort or DEFAULT_EFFORT,
                    "project": proj,
                    "failedAccts": [],
                    "reruns": 0,
                },
                "history": [start_ev],
            }
            save_state(st)
        broadcast_panel_sync({
            "type": "PROMPT_STARTED",
            "acct": int(acct),
            "convId": str(cid),
            "respId": verify.get("reqId") or send.get("reqId"),
            "name": worker_name,
            "project": proj,
            "promptHead": prompt[:200],
            "historyEvent": start_ev,
        })
    elif leased_slot and reserved_slot_name:
        _unclaim_slot_if_empty(int(acct), reserved_slot_name, lease_token=lease_token)
    return {
        "ok": ok,
        "name": worker_name,
        "acct": int(acct),
        "convId": cid,
        "project": proj,
        "send": send,
        "verify": verify,
        "effortVerified": verify.get("thinkingLevel") == send.get("requestedThinkingLevel"),
    }


def _is_sorry_or_bot_gate(send: Any) -> bool:
    """Return True if a GraphQL send response indicates a Google Sorry / CAPTCHA / 429 / 503 gate."""
    if not isinstance(send, dict):
        return False
    if send.get("blocked") or send.get("status") in (429, 503):
        return True
    err = str(send.get("errSnippet") or send.get("err") or "").lower()
    if "<title>sorry" in err or "unusual traffic" in err or "/sorry/index" in err or "sorry_redirect" in err or "http_503" in err or "http_429" in err:
        return True
    return False


def _infer_prompt_action(
    text: str,
    *,
    starting_fresh: bool,
    actor: str,
    action_label: str | None,
    action_summary: str | None,
) -> tuple[str, str]:
    if action_label:
        return (action_label, action_summary or action_label.replace("_", " ").capitalize())
    if starting_fresh:
        return ("session_started", action_summary or "Claimed slot & started new session")
    head = (text or "").strip()
    head_l = head.lower()
    if (
        head == DEFAULT_CONTINUE_PROMPT.strip()
        or head_l.startswith(("resume", "continue", "try again"))
        or "continue right from your persisted workspace" in head_l
    ):
        act = "auto_resume" if actor == "watcher" else "manual_resume"
        summ = action_summary or ("Auto-resumed worker turn" if actor == "watcher" else "Manually resumed / continued worker")
        return (act, summ)
    act = "watcher_prompt" if actor == "watcher" else "manual_prompt"
    summ = action_summary or "Sent follow-up prompt"
    return (act, summ)


def backend_prompt_batch(
    jobs: list[tuple[Any, ...]],
    stagger_s: float = 2.0,
    return_home: bool = True,
    model: str | None = DEFAULT_MODEL,
    effort: str | None = DEFAULT_EFFORT,
    project: str | None = None,
    force: bool = False,
    skip_pre_scan: bool = False,
    verify_delay_ms: int = 2500,
    actor: str = "cli",
    action_label: str | None = None,
    action_summary: str | None = None,
) -> list[dict[str, Any]]:
    """Submit prompts/resumes round-robin across accounts via zero-tab GraphQL ``executeSubscription``."""
    _ = return_home
    if not jobs:
        return []
    proj = sanitize_project_name(project)
    gate = check_hub_and_sorry_gate()
    if not gate.get("ok"):
        raise RuntimeError(f"HUB_GATE_BLOCKED: {json.dumps(gate)}")

    normalized: list[tuple[dict[str, Any], str, str | None, str | None, list[str], str | None]] = []
    for item in jobs:
        if len(item) >= 6:
            normalized.append((item[0], item[1], item[2], item[3], list(item[4] or []), item[5]))
        elif len(item) == 5:
            normalized.append((item[0], item[1], item[2], item[3], list(item[4] or []), None))
        elif len(item) == 4:
            normalized.append((item[0], item[1], item[2], item[3], [], None))
        else:
            normalized.append((item[0], item[1], model, effort, [], None))
    ordered = _interleave_by_acct(normalized, lambda it: it[0]["acct"])

    last_acct_ts: dict[int, float] = {}
    rate_limited_accts: set[int] = set()
    results: list[dict[str, Any]] = []

    for i, (tgt, text, j_model, j_effort, j_attachments, caller_lease_token) in enumerate(ordered):
        acct = int(tgt["acct"])
        name = str(tgt["name"])
        if acct in rate_limited_accts:
            if caller_lease_token:
                _unclaim_slot_if_empty(acct, name, lease_token=caller_lease_token)
            results.append({"name": name, "acct": acct, "convId": tgt.get("convId"), "ok": False, "skipped_1095": True, "error": "skipped_after_acct_1095"})
            continue
        eff_proj = proj or extract_project_from_text(text) or sanitize_project_name(tgt.get("project"))

        starting_fresh = False
        old_unnamed_cid = None
        cid = tgt.get("convId")
        lease_token = caller_lease_token or uuid.uuid4().hex
        lease_ttl_s = max(float(WEBUI_LAUNCH_MAX_INTERVAL_SECS) * 2.0, 300.0) + 180.0
        try:
            with state_lock():
                entries = load_sessions_raw()
                now_ts = time.time()
                slot = next((e for e in entries if int(e["acct"]) == acct and e["name"] == name), None)
                if slot is not None:
                    cur_owner = sanitize_project_name(slot.get("project"))
                    cur_cid = slot.get("convId")
                    if eff_proj and cur_owner and cur_owner != eff_proj and not force:
                        raise RuntimeError(
                            f"PROJECT_OWNERSHIP_CONFLICT: worker {name} belongs to project '{cur_owner}', refused for '{eff_proj}'"
                        )
                    cid = cur_cid
                    if not cur_cid:
                        if slot_has_active_lease(slot, now=now_ts) and slot.get("leaseToken") != caller_lease_token and not force:
                            raise RuntimeError(
                                f"SLOT_ALREADY_LEASED: worker {name} (u/{acct}) is reserved by another launch"
                            )
                        starting_fresh = True
                        slot["reservedUntilTs"] = now_ts + lease_ttl_s
                        slot["reservedProject"] = eff_proj
                        slot["leaseToken"] = lease_token
                        save_sessions_raw(entries)
                    elif eff_proj and not cur_owner:
                        starting_fresh = True
                        old_unnamed_cid = cur_cid
                        slot["convId"] = None
                        slot["project"] = None
                        slot["reservedUntilTs"] = now_ts + lease_ttl_s
                        slot["reservedProject"] = eff_proj
                        slot["leaseToken"] = lease_token
                        save_sessions_raw(entries)
                else:
                    assert_project_ownership(tgt, eff_proj, allow_claim_unnamed=True, force=force)
                    if not cid:
                        starting_fresh = True
                        entries.append({
                            "name": name,
                            "acct": acct,
                            "convId": None,
                            "project": None,
                            "reservedUntilTs": now_ts + lease_ttl_s,
                            "reservedProject": eff_proj,
                            "leaseToken": lease_token,
                        })
                        save_sessions_raw(entries)
        except Exception as exc:
            if caller_lease_token:
                _unclaim_slot_if_empty(acct, name, lease_token=caller_lease_token)
            results.append({"name": name, "acct": acct, "convId": cid, "ok": False, "error": str(exc)})
            continue

        if starting_fresh:
            try:
                reserve_webui_launch_slot(acct=acct, label=f"fresh:u/{acct}:{name}")
            except Exception:
                _unclaim_slot_if_empty(acct, name, lease_token=lease_token)
                raise
        else:
            prev_ts = last_acct_ts.get(acct, 0.0)
            wait_acct = max(1.2, stagger_s) - (time.time() - prev_ts)
            if prev_ts > 0 and wait_acct > 0:
                time.sleep(wait_acct)

        if old_unnamed_cid:
            try:
                backend_delete_conversation(acct, old_unnamed_cid)
            except Exception:
                pass

        old_resp_id = tgt.get("respId")
        if not starting_fresh and cid and not skip_pre_scan:
            pre_scan = backend_scan([{"name": name, "acct": acct, "convId": cid, "project": eff_proj}], spacing_ms=50)
            pre_rec = pre_scan[0] if pre_scan else {}
            old_resp_id = pre_rec.get("respId")
            if pre_rec.get("candState") == [1]:
                results.append({"name": name, "acct": acct, "convId": cid, "ok": False, "error": "already_running_on_backend", "respId": old_resp_id})
                continue

        send_text = ensure_project_header(text, eff_proj) if starting_fresh else text
        send_cid = None if starting_fresh else cid
        use_model = j_model or model or DEFAULT_MODEL
        use_effort = j_effort or effort or DEFAULT_EFFORT
        try:
            uploaded_attachments = _resolve_attachments_for_acct(acct, j_attachments)
        except Exception as exc:
            if starting_fresh:
                _unclaim_slot_if_empty(acct, name, lease_token=lease_token)
            results.append({"name": name, "acct": acct, "convId": send_cid, "ok": False, "error": str(exc)})
            continue
        js = f"""(async () => {{
{GQL_HELPER_JS}
  const send = await gqlSendTaskTurn({{
    acct: {acct},
    convId: {json.dumps(send_cid)},
    text: {json.dumps(send_text)},
    model: {json.dumps(use_model)},
    effort: {json.dumps(use_effort)},
    isConfirmation: false,
    attachments: {json.dumps(uploaded_attachments)},
  }});
  let verify = null;
  const targetCid = send.convId || {json.dumps(send_cid)};
  if (send.ok && targetCid) {{
    await new Promise(r => setTimeout(r, {int(verify_delay_ms)}));
    try {{
      const q = await gqlExecuteQuery({acct}, 'SavedConversationPageQuery', {{ conversationId: 'c_' + targetCid }});
      const t0 = q?.body?.data?.viewer?.conversationTurns?.edges?.[0]?.node;
      const r = t0?.response || {{}};
      verify = {{
        reqId: t0?.currentTurnIdentifiers?.requestId || null,
        modelAttr: r.modelAttributionName || null,
        modeCategory: r.resolvedModeCategory || null,
        thinkingLevel: r.thinkingLevel || null,
        finalResponse: r.finalResponse,
        failed: r.responseFailed,
      }};
    }} catch (e) {{
      verify = {{ err: String(e) }};
    }}
  }}
  return JSON.stringify({{ send, verify }});
}})()"""
        try:
            res = ab_eval(js, timeout=45, retries=0)
        except Exception as exc:
            if starting_fresh:
                _unclaim_slot_if_empty(acct, name, lease_token=lease_token)
            results.append({"name": name, "acct": acct, "convId": send_cid, "ok": False, "error": str(exc)})
            continue
        last_acct_ts[acct] = time.time()
        send = res.get("send") if isinstance(res, dict) else {}
        verify = res.get("verify") if isinstance(res, dict) else {}
        if _is_sorry_or_bot_gate(send):
            if starting_fresh:
                _unclaim_slot_if_empty(acct, name, lease_token=lease_token)
            results.append({"name": name, "acct": acct, "convId": send_cid, "ok": False, "blocked": send})
            for rem in ordered[i + 1 :]:
                if rem[5]:
                    _unclaim_slot_if_empty(int(rem[0]["acct"]), str(rem[0]["name"]), lease_token=rem[5])
            break
        final_cid = (send or {}).get("convId") or send_cid
        new_req_id = (verify or {}).get("reqId") or (send or {}).get("reqId")
        ok = bool(
            isinstance(send, dict)
            and send.get("ok")
            and final_cid
            and (starting_fresh or new_req_id != old_resp_id or (verify or {}).get("finalResponse") is False)
        )
        effort_ok = bool(verify and verify.get("thinkingLevel") == (send or {}).get("requestedThinkingLevel"))
        hist_ev: dict[str, Any] | None = None
        if ok:
            inferred_act, inferred_summ = _infer_prompt_action(
                send_text,
                starting_fresh=starting_fresh,
                actor=actor,
                action_label=action_label,
                action_summary=action_summary,
            )
            hist_ev = make_action_history_entry(
                inferred_act,
                inferred_summ,
                actor=actor,
                detail=send_text[:300],
                meta={"oldRespId": old_resp_id, "newRespId": new_req_id, "model": use_model, "effort": use_effort},
            )
            with state_lock():
                entries = load_sessions_raw()
                updated = False
                for e in entries:
                    if int(e["acct"]) == acct and e["name"] == name:
                        e["convId"] = str(final_cid)
                        if eff_proj:
                            e["project"] = eff_proj
                        e.pop("reservedUntilTs", None)
                        e.pop("reservedProject", None)
                        e.pop("leaseToken", None)
                        updated = True
                        break
                if not updated:
                    entries.append({"name": name, "acct": acct, "convId": str(final_cid), "project": eff_proj})
                save_sessions_raw(entries)
                st = load_state()
                now_ts = int(time.time())
                if old_unnamed_cid:
                    st.get("convs", {}).pop(f"{acct}:{old_unnamed_cid}", None)
                    st.get("acked", {}).pop(f"{acct}:{old_unnamed_cid}", None)
                ckey = f"{acct}:{final_cid}"
                prev_conv = None if starting_fresh else st.get("convs", {}).get(ckey)
                prev_history = archive_turn_into_history(prev_conv)
                fmeta = tgt.get("failoverMeta") if isinstance(tgt.get("failoverMeta"), dict) else {}
                if starting_fresh:
                    origin_spec = {
                        "text": send_text[:MAX_ORIGIN_PROMPT_CHARS],
                        "attachments": [str(a) for a in (j_attachments or []) if isinstance(a, str)],
                        "model": use_model,
                        "effort": use_effort,
                        "project": eff_proj,
                        "failedAccts": [int(x) for x in (fmeta.get("failedAccts") or [])],
                        "reruns": int(fmeta.get("reruns") or 0),
                    }
                    retry_state = None
                else:
                    origin_spec = prev_conv.get("originSpec") if isinstance(prev_conv, dict) else None
                    retry_state = prev_conv.get("retryState") if isinstance(prev_conv, dict) else None
                new_conv_rec: dict[str, Any] = {
                    "name": name,
                    "acct": acct,
                    "convId": str(final_cid),
                    "project": eff_proj,
                    "respId": new_req_id,
                    "promptHead": send_text[:200],
                    "candState": [1],
                    "stepCount": 0,
                    "lastStep": "Starting turn…",
                    "steps": [],
                    "lastChangeTs": now_ts,
                    "firstSeenTs": now_ts,
                    "lastPollTs": now_ts,
                    "errStreak": 0,
                    "kind": "LIVE",
                    "history": merge_worker_history(prev_history, [hist_ev]),
                }
                if isinstance(origin_spec, dict):
                    new_conv_rec["originSpec"] = origin_spec
                if isinstance(retry_state, dict):
                    new_conv_rec["retryState"] = retry_state
                st.setdefault("convs", {})[ckey] = new_conv_rec
                save_state(st)
            broadcast_panel_sync({
                "type": "PROMPT_STARTED",
                "acct": acct,
                "convId": str(final_cid),
                "oldConvId": old_unnamed_cid,
                "respId": new_req_id,
                "promptHead": send_text[:200],
                "name": name,
                "project": eff_proj,
                "modelAttr": (verify or {}).get("modelAttr"),
                "thinkingLevel": (verify or {}).get("thinkingLevel"),
                "historyEvent": hist_ev,
            })
        elif starting_fresh:
            _unclaim_slot_if_empty(acct, name, lease_token=lease_token)
        if not ok and "1095" in str((send or {}).get("errSnippet") or ""):
            rate_limited_accts.add(acct)
        results.append({
            "name": name,
            "acct": acct,
            "convId": final_cid,
            "project": eff_proj,
            "startedFresh": starting_fresh,
            "ok": ok,
            "effortVerified": effort_ok,
            "oldRespId": old_resp_id,
            "send": send,
            "verify": verify,
            "historyEvent": hist_ev,
        })
        if i + 1 < len(ordered) and stagger_s > 0:
            next_acct = int(ordered[i + 1][0]["acct"])
            if next_acct == acct:
                time.sleep(stagger_s)
            elif stagger_s > 0.2:
                time.sleep(min(0.25, stagger_s))
    return results


def backend_claim_and_start(
    project: str,
    requests: list[dict[str, Any]],
    *,
    stagger_s: float = 1.5,
    model: str | None = DEFAULT_MODEL,
    effort: str | None = DEFAULT_EFFORT,
    max_active_per_acct: int = MAX_WORKERS_PER_ACCOUNT,
) -> list[dict[str, Any]]:
    """Atomically claim unnamed ``FREE`` slots for ``project`` and start fresh tagged sessions."""
    proj = sanitize_project_name(project)
    if not proj:
        raise ValueError("claim requires a non-empty --project name")
    jobs: list[tuple[dict[str, Any], str, str | None, str | None, list[str], str | None]] = []
    unfilled: list[dict[str, Any]] = []
    leased_keys: list[tuple[int, str, str]] = []

    with state_lock():
        entries = load_sessions_raw()
        convs = load_state().get("convs", {})
        now_ts = time.time()
        lease_ttl_s = max(float(WEBUI_LAUNCH_MAX_INTERVAL_SECS) * max(2, len(requests) + 1), 300.0) + 180.0
        active_cnt: dict[int, int] = {}
        for e in entries:
            if e.get("convId") or slot_has_active_lease(e, now=now_ts):
                a = int(e["acct"])
                active_cnt[a] = active_cnt.get(a, 0) + 1
        used_slots: set[tuple[int, str]] = set()
        entries_dirty = False

        def pick_free(
            want_acct: int | None,
            want_name: str | None,
            exclude_accts: set[int] | None = None,
        ) -> tuple[dict[str, Any], str | None] | None:
            nonlocal entries_dirty
            excl = exclude_accts or set()
            cands = []
            for e in entries:
                key = (int(e["acct"]), str(e["name"]))
                if key in used_slots or e.get("project") or slot_has_active_lease(e, now=now_ts):
                    continue
                if want_name and e["name"] != want_name:
                    continue
                if want_acct is not None and int(e["acct"]) != int(want_acct):
                    continue
                if want_acct is None and int(e["acct"]) in excl:
                    continue
                cid = e.get("convId")
                if cid:
                    c = convs.get(f"{e['acct']}:{cid}", {})
                    if c.get("kind") not in (None, "", "DONE_ACKED", "DONE_WAIT", "IDLE", "FREE"):
                        continue
                elif active_cnt.get(int(e["acct"]), 0) >= max_active_per_acct:
                    continue
                cands.append((0 if not cid else 1, active_cnt.get(int(e["acct"]), 0), int(e["acct"]), str(e["name"]), e))
            if not cands:
                return None
            cands.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
            chosen = cands[0][4]
            used_slots.add((int(chosen["acct"]), str(chosen["name"])))
            tok: str | None = None
            if not chosen.get("convId"):
                active_cnt[int(chosen["acct"])] = active_cnt.get(int(chosen["acct"]), 0) + 1
                tok = uuid.uuid4().hex
                chosen["reservedUntilTs"] = now_ts + lease_ttl_s
                chosen["reservedProject"] = proj
                chosen["leaseToken"] = tok
                entries_dirty = True
                leased_keys.append((int(chosen["acct"]), str(chosen["name"]), tok))
            return (dict(chosen), tok)

        for idx, req in enumerate(requests):
            want_acct = int(req["acct"]) if req.get("acct") is not None else None
            want_name = str(req["name"]) if req.get("name") else None
            excl_accts = {int(x) for x in (req.get("excludeAccts") or [])}
            txt = pathlib.Path(req["file"]).read_text() if req.get("file") else str(req.get("text") or "")
            if not txt.strip():
                unfilled.append({"index": idx, "ok": False, "error": "empty_prompt"})
                continue
            picked = pick_free(want_acct, want_name, excl_accts)
            if picked is None:
                unfilled.append({"index": idx, "ok": False, "error": "no_unnamed_free_worker_available", "acct": want_acct, "name": want_name})
                continue
            slot, tok = picked
            if isinstance(req.get("failoverMeta"), dict):
                slot["failoverMeta"] = dict(req["failoverMeta"])
            jobs.append((slot, txt, req.get("model", model), req.get("effort", effort), req.get("attachments") or [], tok))

        if entries_dirty:
            save_sessions_raw(entries)

    try:
        started = (
            backend_prompt_batch(jobs, stagger_s=stagger_s, model=model, effort=effort, project=proj)
            if jobs
            else []
        )
    except Exception:
        for a, n, tok in leased_keys:
            _unclaim_slot_if_empty(a, n, lease_token=tok)
        raise
    return started + unfilled


def backend_approve_batch(
    targets: list[dict[str, Any]],
    stagger_s: float = 2.0,
    return_home: bool = True,
    model: str | None = DEFAULT_MODEL,
    effort: str | None = DEFAULT_EFFORT,
    actor: str = "cli",
) -> list[dict[str, Any]]:
    """Approve safe Computer Use confirmation cards via GraphQL while refusing Drive/Workspace connectors."""
    _ = return_home
    if not targets:
        return []
    gate = check_hub_and_sorry_gate()
    if not gate.get("ok"):
        raise RuntimeError(f"HUB_GATE_BLOCKED: {json.dumps(gate)}")
    ordered = _interleave_by_acct(targets, lambda t: t["acct"])
    last_acct_ts: dict[int, float] = {}
    results: list[dict[str, Any]] = []
    use_model = model or DEFAULT_MODEL
    use_effort = effort or DEFAULT_EFFORT

    for i, tgt in enumerate(ordered):
        acct = int(tgt["acct"])
        cid = tgt["convId"]
        prev_ts = last_acct_ts.get(acct, 0.0)
        wait_acct = 2.0 - (time.time() - prev_ts)
        if prev_ts > 0 and wait_acct > 0:
            time.sleep(wait_acct)

        pre_scan = backend_scan([tgt], spacing_ms=50)
        pre_rec = pre_scan[0] if pre_scan else {}
        old_resp_id = pre_rec.get("respId")
        if pre_rec.get("candState") == [1]:
            results.append({"name": tgt["name"], "acct": acct, "convId": cid, "ok": True, "alreadyRunning": True, "respId": old_resp_id})
            continue

        js = f"""(async () => {{
{GQL_HELPER_JS}
  const acct = {acct};
  const cid = {json.dumps(cid)};
  const q0 = await gqlExecuteQuery(acct, 'SavedConversationPageQuery', {{ conversationId: 'c_' + cid }});
  const t0 = q0?.body?.data?.viewer?.conversationTurns?.edges?.[0]?.node || null;
  let card = null;
  function findCard(o) {{
    if (!o || typeof o !== 'object' || card) return;
    if (o.remyConfirmationCard && (o.remyConfirmationCard.headerText || o.remyConfirmationCard.groupedPrimaryActions)) {{
      card = o.remyConfirmationCard;
      return;
    }}
    if (Array.isArray(o)) {{ for (const v of o) findCard(v); return; }}
    for (const v of Object.values(o)) findCard(v);
  }}
  findCard(t0?.response);
  const HANDOFF_RE = /hand\\s+off\\s+tasks\\s+to\\s+gemini/i;
  const DENY_RE = /connect these google apps|google workspace|google drive|gmail|google calendar|google keep|google tasks|youtube/i;
  const cardTxt = card ? `${{card.headerText || ''}} ${{card.bodyText || ''}}` : '';
  let actionQuery = 'Allow';
  let decision = 'approved';
  if (card && HANDOFF_RE.test(cardTxt)) {{
    const allBtns = [
      ...(card?.groupedSecondaryActions || []),
      ...(card?.secondaryButtons || []),
      ...(card?.groupedPrimaryActions || []),
      ...(card?.primaryButtons || []),
    ];
    const noBtn = allBtns.find(a => /no\\s+thank\\s*you|no\\s+thanks|not\\s+now|dismiss/i.test(String(a?.labelText || '')));
    actionQuery = noBtn?.action?.userQuery
      ? String(noBtn.action.userQuery)
      : 'No thank you — decline personal assistant handoff and continue my task.';
    decision = 'declined_handoff';
  }} else if (card && DENY_RE.test(cardTxt)) {{
    const secBtns = [
      ...(card?.groupedSecondaryActions || []),
      ...(card?.secondaryButtons || []),
      ...(card?.groupedPrimaryActions || []),
      ...(card?.primaryButtons || []),
    ];
    const denyBtn = secBtns.find(a => /deny|decline|don'?t\\s+(?:allow|connect)|cancel|no\\s+thank|not\\s+now|dismiss|skip/i.test(String(a?.labelText || '')));
    actionQuery = denyBtn?.action?.userQuery
      ? String(denyBtn.action.userQuery)
      : 'Deny — do not connect Google Drive or Google Workspace apps; continue the task locally.';
    decision = 'auto_denied_google_connector';
  }} else {{
    const primaryList = [...(card?.groupedPrimaryActions || []), ...(card?.primaryButtons || [])];
    const allowBtn = primaryList.find(a => /allow|confirm|proceed|approve|run/i.test(String(a?.labelText || ''))) || primaryList[0];
    if (allowBtn?.action?.userQuery) actionQuery = String(allowBtn.action.userQuery);
  }}
  const send = await gqlSendTaskTurn({{
    acct,
    convId: cid,
    text: actionQuery,
    model: {json.dumps(use_model)},
    effort: {json.dumps(use_effort)},
    isConfirmation: true,
  }});
  let verify = null;
  if (send.ok) {{
    await new Promise(r => setTimeout(r, 1500));
    try {{
      const q1 = await gqlExecuteQuery(acct, 'SavedConversationPageQuery', {{ conversationId: 'c_' + cid }});
      const n1 = q1?.body?.data?.viewer?.conversationTurns?.edges?.[0]?.node;
      const r1 = n1?.response || {{}};
      verify = {{
        reqId: n1?.currentTurnIdentifiers?.requestId || null,
        modelAttr: r1.modelAttributionName || null,
        modeCategory: r1.resolvedModeCategory || null,
        thinkingLevel: r1.thinkingLevel || null,
        finalResponse: r1.finalResponse,
        failed: r1.responseFailed,
      }};
    }} catch (e) {{
      verify = {{ err: String(e) }};
    }}
  }}
  return JSON.stringify({{ ok: !!send.ok, decision, actionQuery, cardHeader: card?.headerText || null, send, verify }});
}})()"""
        try:
            res = ab_eval(js, timeout=30, retries=0)
        except Exception as exc:
            results.append({"name": tgt["name"], "acct": acct, "convId": cid, "ok": False, "error": str(exc)})
            continue
        last_acct_ts[acct] = time.time()
        if not isinstance(res, dict):
            results.append({"name": tgt["name"], "acct": acct, "convId": cid, "ok": False, "raw": res})
            continue
        if res.get("refused"):
            results.append({"name": tgt["name"], "acct": acct, "convId": cid, **res})
            continue
        send = res.get("send") or {}
        verify = res.get("verify") or {}
        if _is_sorry_or_bot_gate(send):
            results.append({"name": tgt["name"], "acct": acct, "convId": cid, "ok": False, "blocked": send})
            break
        new_req_id = verify.get("reqId") or send.get("reqId")
        ok = bool(send.get("ok") and (new_req_id != old_resp_id or verify.get("finalResponse") is False))
        ap_ev: dict[str, Any] | None = None
        if ok:
            dec = str(res.get("decision") or "approved")
            act_name = (
                "auto_decline_handoff" if dec == "declined_handoff"
                else "auto_deny_drive" if dec == "auto_denied_google_connector"
                else ("auto_approve" if actor == "watcher" else "manual_approve")
            )
            hdr = str(res.get("cardHeader") or "").strip()
            aq = str(res.get("actionQuery") or "Allow").strip()
            summ = (
                f"Declined personal-assistant handoff (\"{aq}\")" if dec == "declined_handoff"
                else f"Auto-denied Google Drive/Apps connector (\"{aq}\")" if dec == "auto_denied_google_connector"
                else f"Approved confirmation (\"{aq}\")"
            )
            ap_ev = make_action_history_entry(
                act_name,
                summ,
                actor=actor,
                detail=f"Card: {hdr} | Reply: {aq}" if hdr else f"Reply: {aq}",
                meta={"oldRespId": old_resp_id, "newRespId": new_req_id, "decision": dec},
            )
            with state_lock():
                st = load_state()
                now_ts = int(time.time())
                ckey = f"{acct}:{cid}"
                prev_conv = st.get("convs", {}).get(ckey)
                prev_history = archive_turn_into_history(prev_conv)
                st.setdefault("convs", {})[ckey] = {
                    "name": tgt["name"],
                    "acct": acct,
                    "convId": cid,
                    "project": tgt.get("project") or (prev_conv.get("project") if isinstance(prev_conv, dict) else None),
                    "respId": new_req_id,
                    "promptHead": aq[:200],
                    "candState": [1],
                    "stepCount": 0,
                    "lastStep": "Approved — running…",
                    "steps": [],
                    "lastChangeTs": now_ts,
                    "firstSeenTs": now_ts,
                    "lastPollTs": now_ts,
                    "errStreak": 0,
                    "kind": "LIVE",
                    "history": merge_worker_history(prev_history, [ap_ev]),
                }
                save_state(st)
            broadcast_panel_sync({
                "type": "PROMPT_STARTED",
                "acct": acct,
                "convId": cid,
                "respId": new_req_id,
                "promptHead": aq[:200],
                "name": tgt["name"],
                "project": tgt.get("project"),
                "modelAttr": verify.get("modelAttr"),
                "thinkingLevel": verify.get("thinkingLevel"),
                "historyEvent": ap_ev,
            })
        results.append({
            "name": tgt["name"],
            "acct": acct,
            "convId": cid,
            "ok": ok,
            "decision": res.get("decision"),
            "effortVerified": verify.get("thinkingLevel") == send.get("requestedThinkingLevel"),
            "actionQuery": res.get("actionQuery"),
            "cardHeader": res.get("cardHeader"),
            "send": send,
            "verify": verify,
            "historyEvent": ap_ev,
        })
        if i + 1 < len(ordered):
            time.sleep(max(1.0, stagger_s))
    return results


def drain_dispatch_queue(
    dispatch_dir: str,
    *,
    default_model: str,
    default_effort: str,
    project: str | None = None,
) -> list[dict[str, Any]]:
    """Process queued ``ack``/``claim``/``prompts``/``release``/``sync_panel`` JSON files atomically."""
    if not dispatch_dir:
        return []
    qdir = pathlib.Path(dispatch_dir).expanduser()
    if not qdir.exists():
        return []
    done_dir = qdir / "done"
    done_dir.mkdir(parents=True, exist_ok=True)
    processed: list[dict[str, Any]] = []
    with FileLock(qdir / ".dispatch.lock"):
        for jf in sorted(qdir.glob("*.json")):
            try:
                spec = json.loads(jf.read_text())
            except Exception as exc:
                print(f"DISPATCH_QUEUE_BAD_JSON file={jf.name}: {exc}", file=sys.stderr, flush=True)
                continue
            job_proj = sanitize_project_name(spec.get("project") or project)
            out: dict[str, Any] = {"file": jf.name, "ts": int(time.time()), "project": job_proj}
            try:
                ack_targets = spec.get("ack") or []
                if ack_targets:
                    targets = [resolve_target(t) for t in ack_targets]
                    if job_proj:
                        for t in targets:
                            assert_project_ownership(t, job_proj, allow_claim_unnamed=True)
                    scan = backend_scan(targets, spacing_ms=120)
                    acked = []
                    for r in scan:
                        if r.get("respId"):
                            mark_acked(r["acct"], r["convId"], r["respId"], r["name"])
                            acked.append({"name": r["name"], "respId": r["respId"]})
                    out["acked"] = acked
                release_targets = spec.get("release") or []
                if release_targets:
                    targets = [resolve_target(t) for t in release_targets]
                    out["released"] = backend_release_workers(
                        targets,
                        project=job_proj,
                        delete_remote=bool(spec.get("delete_remote", True)),
                    )
                    if spec.get("wipe_if_empty") and job_proj:
                        rel_accts = sorted({int(t["acct"]) for t in targets})
                        out["wiped_vms"] = [
                            backend_wipe_account_vm(a, project=job_proj, model=default_model, effort=default_effort)
                            for a in rel_accts
                        ]
                wipe_accts = spec.get("wipe_vm") or []
                if wipe_accts:
                    if not job_proj:
                        raise RuntimeError("dispatch queue 'wipe_vm' requires 'project' (or watcher --project)")
                    out.setdefault("wiped_vms", []).extend(
                        backend_wipe_account_vm(int(a), project=job_proj, model=default_model, effort=default_effort)
                        for a in wipe_accts
                    )
                claim_reqs = spec.get("claim") or []
                if claim_reqs:
                    if not job_proj:
                        raise RuntimeError("dispatch queue 'claim' requires 'project' (or watcher --project)")
                    out["queued_claims"] = enqueue_webui_launch(
                        job_proj,
                        claim_reqs,
                        model=default_model,
                        effort=default_effort,
                        max_active_per_acct=int(spec.get("max_active_per_acct", MAX_WORKERS_PER_ACCOUNT)),
                    )
                    out["claimed"] = drain_webui_launch_queue(
                        project=job_proj,
                        default_model=default_model,
                        default_effort=default_effort,
                    )
                prompts = spec.get("prompts") or []
                if prompts:
                    jobs = []
                    for entry in prompts:
                        tgt = resolve_target(entry["target"])
                        if entry.get("continue"):
                            text = DEFAULT_CONTINUE_PROMPT
                        elif entry.get("file"):
                            text = pathlib.Path(entry["file"]).read_text()
                        else:
                            text = str(entry["text"])
                        jobs.append((tgt, text, entry.get("model", default_model), entry.get("effort", default_effort), entry.get("attachments") or []))
                    out["prompted"] = backend_prompt_batch(
                        jobs,
                        stagger_s=float(spec.get("stagger_s", 1.1)),
                        model=default_model,
                        effort=default_effort,
                        project=job_proj,
                    )
                if spec.get("sync_panel"):
                    out["sync_panel"] = push_hydrated_state_to_panel(
                        project=job_proj,
                        include_free=True,
                        force_target=(job_proj is None),
                        replace=(job_proj is None),
                    )
                out["ok"] = True
            except Exception as exc:
                out["ok"] = False
                out["err"] = str(exc)
            (done_dir / f"{jf.stem}.result.json").write_text(json.dumps(out, indent=2) + "\n")
            if jf.exists():
                jf.replace(done_dir / jf.name)
            print(
                f"DISPATCH_QUEUE_DONE file={jf.name} project={job_proj} ok={out.get('ok')} "
                f"acked={len(out.get('acked') or [])} claimed={len(out.get('claimed') or [])} "
                f"prompted={len(out.get('prompted') or [])} released={len(out.get('released') or [])}",
                file=sys.stderr,
                flush=True,
            )
            processed.append(out)
    return processed
