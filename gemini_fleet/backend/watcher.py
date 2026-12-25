"""Turn state classification and cooperative project-scoped background watch daemon."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import subprocess
import sys
import time
from typing import Any

from ..browser import check_hub_and_sorry_gate
from ..config import (
    DEFAULT_COLAB_IDLE_REAP_SECS,
    REPO_ROOT,
    STATE_DIR,
    extract_project_from_text,
    sanitize_project_name,
    state_lock,
)
from .backoff import (
    DEFAULT_MAX_FAILOVER_RERUNS,
    DEFAULT_RETRY_BACKOFF_BASE_SECS,
    DEFAULT_RETRY_BACKOFF_MAX_SECS,
    SANDBOX_DEAD_RE,
    evaluate_worker_retry_backoff,
    format_backoff_duration,
    mark_retry_dispatched,
    pick_alternate_free_acct,
    reset_retry_state,
)
from .dispatch import (
    DEFAULT_CONTINUE_PROMPT,
    backend_approve_batch,
    backend_prompt_batch,
    build_account_janitor_prompt,
    build_missing_download_card_prompt,
    detect_missing_download_card_zip,
    drain_dispatch_queue,
    drain_webui_launch_queue,
    enqueue_webui_launch,
)
from .rpc import backend_abort, backend_download, backend_release_workers, backend_scan
from .state import (
    archive_turn_into_history,
    load_sessions_raw,
    load_state,
    load_tracked_conversations,
    make_turn_history_entry,
    merge_worker_history,
    push_hydrated_state_to_panel,
    push_state_to_panel,
    record_conv_action,
    save_sessions_raw,
    save_state,
)

APPROVAL_TAIL_RE = re.compile(
    r"are\s+you\s+sure\s+you\s+want\s+to\s+proceed\s+with\s+this\s+action\?"
    r"|googleusercontent\.com/action_card_content/"
    r"|hand\s+off\s+tasks\s+to\s+gemini"
    r"|remyConfirmationCard",
    re.I,
)

EMPTY_WORKSPACE_RE = re.compile(
    r"workspace\s+is\s+(?:still\s+)?empty"
    r"|empty\s+workspace\s+and\s+no\s+assigned"
    r"|no\s+persisted\s+[^.]*\s+checkout,\s+branch,\s+or\s+task\s+specification"
    r"|provide\s+the\s+task\s+(?:specification|details)\s+(?:or\s+target\s+track\s+)?to\s+begin",
    re.I,
)

RESUME_TAIL_RE = re.compile(
    r"(?:(?:reply|send|say)\s+(?:with\s+)?(?:a\s+(?:\w+\s+){0,2})?(?:\([^)]*\)\s*)?[\*\"'`]*(?:to\s+)?(?:continue|resume|try\s+again)[\*\"'`]*"
    r"|(?:from|on)\s+(?:the|this|your)\s+persisted\s+workspace"
    r"|sandbox\s+vm\s+enter(?:ed|ing)\s+a\s+stopped\s+state"
    r"|resume\s+directly\s+from"
    r"|pick\s+up\s+(?:right|immediately|directly)\s+from"
    r"|fresh\s+sandbox\s+session"
    r"|fresh\s+(?:shell\s+)?vm\s+session"
    r"|so\s+a\s+fresh\s+(?:shell\s+)?(?:vm|sandbox)"
    r"|sandbox\s+session\s+pause"
    r"|report\s+the\s+sandbox\s+status"
    r"|reply\s+once\s+the\s+sandbox"
    r"|recreated\)\s+and\s+I\s+will"
    r"|(?:package|packaging|deliver|delivering|surface|present|presenting|output)\s+(?:the\s+downloadable\s+)?`?[A-Za-z0-9._-]*\.zip`?\s*(?:\(|\.$|$|archive|containing|in\s+the\s+next\s+turn)"
    r"|into\s+the\s+downloadable\s+`?[A-Za-z0-9._-]*\.zip`?"
    r"|to\s+resume\s+(?:your\s+)?work"
    r"|attached\s+via\s+a\s+display\s+chip"
    r"|`?[A-Za-z0-9._-]+\.zip`?\s+packaging"
    r"|restarting\s+your\s+session\s+to\s+resume"
    r"|final\s+`?\.zip`?\s+packaging"
    r"|(?:send\s+a\s+|with\s+a\s+)?(?:short|quick|brief)\s+follow-?up"
    r"|reply\s+with\s+a\s+(?:short|quick|brief)?\s*(?:prompt|message|reply)"
    r"|wake\s+the\s+sandbox"
    r"|once\s+the\s+(?:sandbox(?:\s+vm)?|u?vm|environment|session)\s+(?:is\s+back|resets|restarts|recovers)"
    r"|recreat(?:e|ed|ing)\s+(?:the\s+|your\s+)?(?:sandbox|u?vm|session\s+environment)"
    r"|rebooting\s+your\s+(?:workspace|terminal|sandbox)\s+environment"
    r"|in\s+a\s+new\s+run\s+or\s+reply"
    r"|waking\s+your\s+environment"
    r"|spotting\s+system\s+storage\s+limits\s+to\s+reset"
    r"|sandbox\s+infrastructure\s+(?:failure|stop|error|reset)"
    r"|valid\s+sandbox\s+alternatives"
    r"|(?:output|produce)\s+the\s+clickable\s+`?[A-Za-z0-9._-]+\.zip`?"
    r"|(?:zip|package|bundle)\s+`?BASE_COMMIT\.txt`?"
    r"|git\s+apply\s+--check\s+(?:changes\.patch)?"
    r"|gemini\s+can['’]?t\s+respond\s+right\s+now"
    r"|something\s+went\s+wrong"
    r"|try\s+again(?:\s+later)?\.?"
    r"|click\s+[\*\"'`]?(?:resume|continue|try\s+again)[\*\"'`]?"
    r"|resource\s+has\s+been\s+exhausted)",
    re.I,
)

DISK_FULL_RE = re.compile(
    r"(?:no\s+space\s+left\s+on\s+device"
    r"|enospc"
    r"|disk\s+(?:exhaustion|shortage|full|space\s+(?:shortage|limit|is\s+exhausted))"
    r"|exhausted\s+vm\s+disk\s+space"
    r"|out\s+of\s+(?:disk\s+)?space"
    r"|free\s+inodes"
    r"|/dev/vdb[^\n]{0,80}(?:100%|48\s*k|0\s*(?:b|k|m|bytes?)\s*(?:avail|free))"
    r"|clearing\s+space\s+on\s+your\s+(?:disk|device)"
    r"|free(?:ing)?\s+(?:up\s+)?(?:disk\s+)?space"
    r"|system\s+storage\s+details)",
    re.I,
)

PID_EXHAUST_RE = re.compile(
    r"(?:errno\s*11"
    r"|resource\s+temporarily\s+unavailable"
    r"|hitting\s+its\s+process\s+limit"
    r"|process\s+limit"
    r"|pid\s+exhaustion"
    r"|pids\.max"
    r"|fork:\s*retry"
    r"|cannot\s+fork)",
    re.I,
)


def classify_and_update_state(
    scan: list[dict[str, Any]],
    zombie_mins: float = 10.0,
    zero_step_zombie_mins: float = 5.0,
) -> list[dict[str, Any]]:
    """Classify each polled turn and atomically persist updated telemetry to ``STATE_FILE``."""
    with state_lock():
        st = load_state()
        convs = st.setdefault("convs", {})
        acked = st.setdefault("acked", {})
        reg = load_sessions_raw()
        reg_by_cid = {(int(e["acct"]), str(e["convId"])): e for e in reg if e.get("convId")}
        reg_changed = False
        now = int(time.time())
        enriched: list[dict[str, Any]] = []

        for r in scan:
            if not r.get("convId"):
                continue
            key = f"{r['acct']}:{r['convId']}"
            prev = convs.get(key, {})
            ack_info = acked.get(key, {})
            reg_entry = reg_by_cid.get((int(r["acct"]), str(r["convId"])))
            detected_proj = extract_project_from_text(r.get("promptHead"))
            proj = sanitize_project_name(
                r.get("project")
                or (reg_entry.get("project") if reg_entry else None)
                or detected_proj
                or prev.get("project")
            )
            if reg_entry is not None and proj and not reg_entry.get("project"):
                reg_entry["project"] = proj
                reg_changed = True

            resp_id = r.get("respId")
            step_count = int(r.get("stepCount") or 0)
            last_step = str(r.get("lastStep") or "")
            raw_steps = r.get("steps")
            steps = list(raw_steps) if isinstance(raw_steps, list) else (list(prev.get("steps") or []) if prev.get("respId") == resp_id else [])
            resp_full = str(r.get("respFull") or (prev.get("respFull") if prev.get("respId") == resp_id else "") or "")
            cand_state = r.get("candState")
            prev_step_count = prev.get("stepCount")
            changed = (
                prev.get("respId") != resp_id
                or prev_step_count is None
                or int(prev_step_count) != step_count
                or str(prev.get("lastStep") or "") != last_step
                or prev.get("candState") != cand_state
            )
            last_change_ts = now if changed else int(prev.get("lastChangeTs") or now)
            first_seen_ts = now if prev.get("respId") != resp_id else int(prev.get("firstSeenTs") or now)
            silent_secs = now - last_change_ts
            if step_count == 0 and not last_step and prev.get("respId") == resp_id:
                silent_secs = max(silent_secs, now - first_seen_ts)
            age_secs = (now - int(r["tsSec"])) if r.get("tsSec") else (now - first_seen_ts)
            is_acked = bool(resp_id and ack_info.get("respId") == resp_id)
            prev_same_resp = bool(resp_id and prev.get("respId") == resp_id)
            raw_dl_urls = list(r.get("dlUrls") or [])
            raw_zip_names = list(r.get("zipNames") or [])[:6]
            # Preserve un-acked pending downloads across transient/truncated polls for the same respId!
            if not raw_dl_urls and not is_acked and prev_same_resp and prev.get("dlUrls"):
                raw_dl_urls = list(prev.get("dlUrls") or [])
            if not raw_zip_names and prev_same_resp and prev.get("zipNames"):
                raw_zip_names = list(prev.get("zipNames") or [])[:6]
            has_dl = bool(raw_dl_urls)
            resp_tail = str(r.get("respTail") or "")
            wants_approval = (not has_dl) and (
                bool(r.get("hasApprovalCard")) or bool(APPROVAL_TAIL_RE.search(resp_tail))
            )
            empty_mid_run_stop = (not has_dl) and (not is_acked) and int(r.get("respLen") or 0) == 0 and step_count > 0
            wants_resume = (not has_dl) and (not wants_approval) and (
                empty_mid_run_stop
                or bool(r.get("isFailedTurn"))
                or bool(RESUME_TAIL_RE.search(resp_tail))
                or bool(RESUME_TAIL_RE.search(last_step))
            )
            if r.get("err"):
                if prev.get("kind") in ("LIVE", "DONE+DL", "DONE_APPROVAL", "DONE_RESUME", "DONE_ACKED") and int(prev.get("errStreak") or 0) < 2:
                    kind = str(prev["kind"])
                    resp_id = prev.get("respId")
                    cand_state = prev.get("candState")
                    step_count = int(prev.get("stepCount") or 0)
                    last_step = str(prev.get("lastStep") or "")
                    steps = list(prev.get("steps") or [])
                    resp_full = str(prev.get("respFull") or "")
                    raw_dl_urls = list(prev.get("dlUrls") or [])
                    raw_zip_names = list(prev.get("zipNames") or [])[:6]
                    err_streak = int(prev.get("errStreak") or 0) + 1
                else:
                    kind = "ERROR"
                    err_streak = int(prev.get("errStreak") or 0) + 1
            elif cand_state == [2]:
                err_streak = 0
                if has_dl and not is_acked:
                    kind = "DONE+DL"
                elif wants_approval:
                    kind = "DONE_APPROVAL"
                elif (not has_dl) and bool(EMPTY_WORKSPACE_RE.search(resp_tail)):
                    kind = "DONE_EMPTY"
                elif wants_resume:
                    kind = "DONE_RESUME"
                elif is_acked:
                    kind = "DONE_ACKED"
                else:
                    kind = "DONE_WAIT"
            elif cand_state == [1]:
                err_streak = 0
                thresh = (zero_step_zombie_mins if step_count == 0 else zombie_mins) * 60.0
                kind = "ZOMBIE" if silent_secs >= thresh else "LIVE"
            else:
                err_streak = int(prev.get("errStreak") or 0) + 1
                kind = str(prev.get("kind") or "UNKNOWN") if prev.get("kind") and err_streak < 2 else "UNKNOWN"

            prompt_head = str(r.get("promptHead") or (prev.get("promptHead") if prev.get("respId") == resp_id else "") or "")[:200]
            prev_retry = prev.get("retryState") if isinstance(prev.get("retryState"), dict) else None
            origin_spec = prev.get("originSpec") if isinstance(prev.get("originSpec"), dict) else None
            if kind == "DONE+DL" or (
                kind == "LIVE"
                and step_count >= 2
                and not SANDBOX_DEAD_RE.search(f"{last_step}\n{resp_tail}")
            ):
                retry_state = reset_retry_state()
            else:
                retry_state = dict(prev_retry) if isinstance(prev_retry, dict) else None
            if (
                isinstance(retry_state, dict)
                and retry_state.get("gaveUp")
                and (not resp_id or retry_state.get("lastEvaluatedRespId") == str(resp_id))
                and kind in ("DONE_RESUME", "DONE_WAIT", "ZOMBIE")
            ):
                kind = "GAVE_UP"
            # Preserve prior history across respId changes by archiving the previous turn before updating!
            base_history = archive_turn_into_history(prev)
            cur_record: dict[str, Any] = {
                "name": r["name"],
                "acct": r["acct"],
                "convId": r["convId"],
                "project": proj,
                "respId": resp_id,
                "promptHead": prompt_head,
                "candState": cand_state,
                "stepCount": step_count,
                "lastStep": last_step,
                "steps": steps,
                "respTail": resp_tail[:500],
                "respFull": resp_full[-10000:],
                "dlUrls": raw_dl_urls,
                "zipNames": raw_zip_names,
                "tsSec": r.get("tsSec"),
                "lastChangeTs": last_change_ts,
                "firstSeenTs": first_seen_ts,
                "lastPollTs": now,
                "errStreak": err_streak,
                "kind": kind,
            }
            if isinstance(origin_spec, dict):
                cur_record["originSpec"] = origin_spec
            if isinstance(retry_state, dict):
                cur_record["retryState"] = retry_state
            cur_turn_entry = make_turn_history_entry(cur_record)
            merged_history = merge_worker_history(base_history, [cur_turn_entry] if cur_turn_entry else [])
            cur_record["history"] = merged_history
            convs[key] = cur_record
            item = dict(r)
            item.update({
                "project": proj,
                "respId": resp_id,
                "promptHead": prompt_head,
                "candState": cand_state,
                "stepCount": step_count,
                "lastStep": last_step,
                "steps": steps,
                "respFull": resp_full[-10000:],
                "dlUrls": raw_dl_urls,
                "zipNames": raw_zip_names,
                "lastChangeTs": last_change_ts,
                "kind": kind,
                "isAcked": is_acked,
                "silentSecs": silent_secs,
                "ageSecs": age_secs,
                "retryState": retry_state,
                "originSpec": origin_spec,
                "history": merged_history,
            })
            enriched.append(item)
        save_state(st)
        if reg_changed:
            save_sessions_raw(reg)
    return enriched


def _append_event(events_jsonl: str, payload: dict[str, Any]) -> None:
    if not events_jsonl:
        return
    p = pathlib.Path(events_jsonl)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as ef:
        ef.write(json.dumps(payload) + "\n")


def _mark_worker_live(
    enriched: list[dict[str, Any]],
    name: str,
    req_id: str | None,
    step_text: str,
    history_event: dict[str, Any] | None = None,
) -> None:
    for r in enriched:
        if r["name"] == name:
            r["kind"] = "LIVE"
            if req_id:
                r["respId"] = req_id
            r["lastStep"] = step_text
            if isinstance(history_event, dict):
                r["history"] = merge_worker_history(r.get("history"), [history_event])


def _handle_vm_health_and_janitors(
    enriched: list[dict[str, Any]],
    *,
    project: str | None,
    cycle: int,
    auto_resume: bool,
    model: str,
    effort: str,
    janitor_last_ts: dict[int, float],
    acct_backoff_until: dict[int, float],
    pid_hold_seen_reqs: dict[int, set[str]],
) -> set[int]:
    """Detect ENOSPC / Errno-11 PID exhaustion and trigger at most one allowlist janitor per account."""
    now_ts = time.time()
    disk_hit_by_acct: dict[int, list[dict[str, Any]]] = {}
    pid_hit_by_acct: dict[int, list[dict[str, Any]]] = {}
    live_disk_stress_accts: set[int] = set()

    for r in enriched:
        rt = str(r.get("respTail") or "")
        ls = str(r.get("lastStep") or "")
        acct_i = int(r["acct"])
        if (PID_EXHAUST_RE.search(rt) or PID_EXHAUST_RE.search(ls)) and r["kind"] in ("DONE_RESUME", "DONE_WAIT") and not (r.get("dlUrls") or []):
            pid_hit_by_acct.setdefault(acct_i, []).append(r)
        if DISK_FULL_RE.search(rt) or DISK_FULL_RE.search(ls):
            if r["kind"] in ("DONE_RESUME", "DONE_WAIT") and not (r.get("dlUrls") or []):
                disk_hit_by_acct.setdefault(acct_i, []).append(r)
            elif r["kind"] == "LIVE" and int(r.get("ageSecs") or 0) >= 120:
                live_disk_stress_accts.add(acct_i)

    for acct, pworkers in sorted(pid_hit_by_acct.items()):
        seen = pid_hold_seen_reqs.setdefault(acct, set())
        unseen = [r for r in pworkers if str(r.get("respId") or "") not in seen]
        min_age_s = min(int(r.get("ageSecs") or 0) for r in pworkers)
        if unseen and now_ts >= acct_backoff_until.get(acct, 0.0):
            for r in pworkers:
                if r.get("respId"):
                    seen.add(str(r["respId"]))
            if min_age_s < 1200:
                hold_s = max(60, 1200 - min_age_s)
                acct_backoff_until[acct] = now_ts + hold_s
                for pw in pworkers:
                    if pw.get("convId"):
                        ev = record_conv_action(
                            acct,
                            str(pw["convId"]),
                            "pid_recycle_hold",
                            f"PID limit (Errno 11) on u/{acct} — holding silent {hold_s}s for container recycle",
                            actor="watcher",
                            name=str(pw.get("name") or ""),
                            project=pw.get("project"),
                            broadcast=False,
                        )
                        pw["history"] = merge_worker_history(pw.get("history"), [ev])
                print(
                    f"BACKEND_PID_RECYCLE_HOLD project={project or '*'} cycle={cycle} acct=u{acct} hold_s={hold_s} min_age_s={min_age_s}",
                    file=sys.stderr,
                    flush=True,
                )
        if now_ts < acct_backoff_until.get(acct, 0.0):
            for r in enriched:
                if int(r["acct"]) == acct and r["kind"] in ("DONE_RESUME", "DONE_WAIT"):
                    rem = int(max(1, round(acct_backoff_until[acct] - now_ts)))
                    r["lastStep"] = f"PID limit Errno 11 on u/{acct} — container recycle hold ({rem}s)"
        else:
            disk_hit_by_acct.setdefault(acct, []).extend(pworkers)

    for acct in sorted(live_disk_stress_accts):
        if acct not in disk_hit_by_acct:
            sibs = [
                r for r in enriched
                if int(r["acct"]) == acct and r["kind"] in ("DONE_RESUME", "DONE_WAIT") and not (r.get("dlUrls") or [])
            ]
            if sibs:
                disk_hit_by_acct[acct] = sibs

    janitor_needed: set[int] = set()
    janitor_jobs: list[tuple[dict[str, Any], str]] = []
    for acct, dworkers in sorted(disk_hit_by_acct.items()):
        if now_ts < acct_backoff_until.get(acct, 0.0):
            continue
        if (now_ts - janitor_last_ts.get(acct, 0.0)) >= 600.0:
            janitor_needed.add(acct)
            dworkers.sort(key=lambda r: (-int(r.get("ageSecs") or 0), r["name"]))
            jw = dworkers[0]
            janitor_jobs.append((jw, build_account_janitor_prompt(acct)))
            print(f"BACKEND_AUTO_JANITOR project={project or '*'} cycle={cycle} acct=u{acct} worker={jw['name']}", file=sys.stderr, flush=True)

    if janitor_jobs and auto_resume:
        jres = backend_prompt_batch(
            janitor_jobs,
            stagger_s=1.5,
            model=model,
            effort=effort,
            project=project,
            actor="watcher",
            action_label="janitor",
            action_summary="Dispatched allowlist shared-VM disk/PID janitor",
        )
        for jr in jres:
            ja = int(jr.get("acct", -1))
            if jr.get("ok"):
                janitor_last_ts[ja] = time.time()
                _mark_worker_live(
                    enriched,
                    jr["name"],
                    (jr.get("send") or {}).get("reqId"),
                    "Running allowlist disk janitor…",
                    jr.get("historyEvent"),
                )
            elif "1095" in str((jr.get("send") or {}).get("errSnippet") or ""):
                acct_backoff_until[ja] = time.time() + 45.0
        print(f"BACKEND_AUTO_JANITOR_DONE project={project or '*'} cycle={cycle} count={len(jres)} results={json.dumps(jres)}", file=sys.stderr, flush=True)
        if any(x.get("blocked") for x in jres):
            raise RuntimeError(f"HUB_GATE_BLOCKED: {json.dumps({'blocked': 'janitor_bot_gate', 'results': jres})}")
    return janitor_needed


_BOT_GATE_MARKERS = ("HUB_GATE_BLOCKED", "SORRY_REDIRECT", "HTTP_429", "HTTP_503", "sorry_page", "http_429", "http_503")


def _is_hard_bot_gate_state(gate: dict[str, Any] | None) -> bool:
    """Return True if a hub gate dict represents a Sorry/429/503 anti-bot or service block."""
    if not isinstance(gate, dict):
        return False
    blk = str(gate.get("blocked") or "").lower()
    return blk in ("sorry_page", "sorry_redirect", "http_429", "http_503") or "sorry" in blk or "429" in blk or "503" in blk


def _is_bot_gate_exception(exc: Exception) -> bool:
    if isinstance(exc, subprocess.TimeoutExpired):
        return False
    msg = str(exc)
    return any(tok in msg for tok in _BOT_GATE_MARKERS)


def _persist_retry_state(
    acct: int,
    conv_id: str | None,
    retry_state: dict[str, Any],
    *,
    kind_override: str | None = None,
    last_step_override: str | None = None,
) -> None:
    if not conv_id:
        return
    key = f"{int(acct)}:{str(conv_id).replace('c_', '', 1)}"
    with state_lock():
        st = load_state()
        cur = st.setdefault("convs", {}).get(key)
        if isinstance(cur, dict):
            cur["retryState"] = dict(retry_state)
            if kind_override:
                cur["kind"] = kind_override
            if last_step_override is not None:
                cur["lastStep"] = last_step_override[:160]
            save_state(st)


def _build_resume_prompt_for_worker(row: dict[str, Any]) -> tuple[str, str, str]:
    """Return ``(prompt_text, action_label, action_summary)`` for a paused/waiting worker.

    When a worker wrote/mentioned a deliverable ``.zip`` without attaching a downloadable file card
    (``dlUrls == []``), returns a targeted export-card nudge instead of the generic continue prompt.
    """
    missing_zip = detect_missing_download_card_zip(row)
    if missing_zip:
        return (
            build_missing_download_card_prompt(missing_zip),
            "auto_nudge_download_card",
            f"Auto-nudged worker to attach missing downloadable card for {missing_zip}",
        )
    prefix = "Resume / Try again — " if (row.get("isFailedTurn") or int(row.get("respLen") or 0) == 0) else "Resume — "
    return (
        prefix + DEFAULT_CONTINUE_PROMPT,
        "auto_resume",
        "Auto-resumed paused/stopped worker turn",
    )


def _handle_exhausted_failover(
    exhausted: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]],
    *,
    project: str | None,
    cycle: int,
    auto_failover: bool,
    max_failover_reruns: int,
    retry_backoff_max_secs: int,
    default_model: str,
    default_effort: str,
    events_jsonl: str,
) -> tuple[list[dict[str, Any]], set[str]]:
    """Handle workers that exhausted 30s->16m exponential backoff: reap/delete and re-run on another node."""
    outcomes: list[dict[str, Any]] = []
    reaped_names: set[str] = set()
    max_lbl = format_backoff_duration(retry_backoff_max_secs)

    for r, decision, rstate in exhausted:
        acct = int(r["acct"])
        cid = str(r.get("convId") or "")
        name = str(r["name"])
        reason = str(decision.get("reason") or "retry_exhausted")
        attempts = int(decision.get("attempts") or 0)
        eff_proj = sanitize_project_name(r.get("project") or project)
        origin_spec = r.get("originSpec")
        if not isinstance(origin_spec, dict) and cid:
            origin_spec = (load_state().get("convs", {}).get(f"{acct}:{cid}") or {}).get("originSpec")

        reruns = int(origin_spec.get("reruns") or 0) if isinstance(origin_spec, dict) else 0
        prompt_text = str(origin_spec.get("text") or "").strip() if isinstance(origin_spec, dict) else ""

        if cid:
            ev_hist = record_conv_action(
                acct,
                cid,
                "retry_exhausted",
                f"Exhausted exponential backoff (30s→{max_lbl}, {attempts} retries) — {reason}",
                actor="watcher",
                name=name,
                project=eff_proj,
                meta={"reason": reason, "attempts": attempts, "reruns": reruns},
                broadcast=False,
            )
            r["history"] = merge_worker_history(r.get("history"), [ev_hist])

        if auto_failover and eff_proj and prompt_text and reruns < int(max_failover_reruns):
            prev_failed = [int(x) for x in (origin_spec.get("failedAccts") or [])] if isinstance(origin_spec, dict) else []
            failed_accts = sorted(set(prev_failed) | {acct})
            alt_acct = pick_alternate_free_acct(load_sessions_raw(), failed_accts)
            rel_res = backend_release_workers([r], project=eff_proj, delete_remote=True)
            rel_ok = bool(rel_res and rel_res[0].get("ok"))
            if rel_ok:
                reaped_names.add(name)
            req_spec: dict[str, Any] = {
                "text": prompt_text,
                "attachments": list(origin_spec.get("attachments") or []) if isinstance(origin_spec, dict) else [],
                "model": (origin_spec.get("model") if isinstance(origin_spec, dict) else None) or default_model,
                "effort": (origin_spec.get("effort") if isinstance(origin_spec, dict) else None) or default_effort,
                "excludeAccts": failed_accts,
                "failoverMeta": {
                    "failedAccts": failed_accts,
                    "reruns": reruns + 1,
                    "fromWorker": name,
                    "fromAcct": acct,
                    "fromConvId": cid,
                    "reason": reason,
                },
            }
            if alt_acct is not None:
                req_spec["acct"] = alt_acct
            qres = enqueue_webui_launch(
                eff_proj,
                [req_spec],
                model=req_spec["model"],
                effort=req_spec["effort"],
            )
            ev = {
                "event": "worker_failover_reaped_and_requeued",
                "ts": int(time.time()),
                "project": eff_proj,
                "cycle": cycle,
                "worker": name,
                "failedAcct": acct,
                "oldConvId": cid,
                "reason": reason,
                "attempts": attempts,
                "rerunNumber": reruns + 1,
                "targetAcct": alt_acct,
                "excludeAccts": failed_accts,
                "released": rel_res,
                "queued": qres,
            }
            _append_event(events_jsonl, ev)
            print(
                f"BACKEND_FAILOVER_REAPED_REQUEUED project={eff_proj} cycle={cycle} worker={name} "
                f"failed_acct=u{acct} target_acct={'u'+str(alt_acct) if alt_acct is not None else 'any_non_failed'} "
                f"rerun={reruns + 1}/{max_failover_reruns} reason={reason}",
                file=sys.stderr,
                flush=True,
            )
            outcomes.append({"action": "reaped_and_requeued", **ev})
        else:
            rstate_final = dict(rstate)
            rstate_final["exhausted"] = True
            rstate_final["gaveUp"] = True
            rstate_final["lastReason"] = reason
            msg = f"Gave up after 30s→{max_lbl} backoff ({reason}) — rerun on alternate node or Colab/pi"
            r["kind"] = "GAVE_UP"
            r["lastStep"] = msg
            r["retryState"] = rstate_final
            _persist_retry_state(acct, cid, rstate_final, kind_override="GAVE_UP", last_step_override=msg)
            why_no_auto = (
                "auto_failover_disabled"
                if not auto_failover
                else ("max_failover_reruns_reached" if prompt_text else "no_persisted_origin_prompt")
            )
            ev = {
                "event": "worker_retry_exhausted",
                "ts": int(time.time()),
                "project": eff_proj,
                "cycle": cycle,
                "worker": name,
                "acct": acct,
                "convId": cid,
                "reason": reason,
                "attempts": attempts,
                "reruns": reruns,
                "failoverSkippedReason": why_no_auto,
                "recommendation": "reap_and_rerun_on_alternate_node_or_colab_pi",
            }
            _append_event(events_jsonl, ev)
            print(
                f"BACKEND_RETRY_EXHAUSTED project={eff_proj or '*'} cycle={cycle} worker={name} "
                f"acct=u{acct} attempts={attempts} reason={reason} skip={why_no_auto}",
                file=sys.stderr,
                flush=True,
            )
            outcomes.append({"action": "gave_up", **ev})
    return (outcomes, reaped_names)


def cmd_watch(args: argparse.Namespace) -> None:
    """Run the cooperative project-scoped backend watcher / daemon."""
    daemon_mode = bool(getattr(args, "daemon", False))
    project = sanitize_project_name(getattr(args, "project", None) or os.environ.get("GEMINI_PROJECT"))
    events_jsonl = str(getattr(args, "events_jsonl", "") or "")
    dispatch_dir = str(getattr(args, "dispatch_dir", "") or "")
    auto_download_dir = str(getattr(args, "auto_download_dir", "") or "")
    if project:
        dispatch_dir = dispatch_dir or str(STATE_DIR / f"dispatch_{project}")
        auto_download_dir = auto_download_dir or f"/tmp/fleet_dl_{project}"
        events_jsonl = events_jsonl or f"/tmp/fleet_dl_{project}/events.jsonl"

    auto_resume_wait = not bool(getattr(args, "no_auto_resume_wait", False))
    auto_approve = not bool(getattr(args, "no_auto_approve", False))
    auto_resume = not bool(getattr(args, "no_auto_resume", False))
    auto_abort_zombies = not bool(getattr(args, "no_auto_abort_zombies", False))
    auto_failover = not bool(getattr(args, "no_auto_failover", False))
    retry_backoff_base_secs = int(getattr(args, "retry_backoff_base_secs", DEFAULT_RETRY_BACKOFF_BASE_SECS) or DEFAULT_RETRY_BACKOFF_BASE_SECS)
    retry_backoff_max_secs = int(getattr(args, "retry_backoff_max_secs", DEFAULT_RETRY_BACKOFF_MAX_SECS) or DEFAULT_RETRY_BACKOFF_MAX_SECS)
    max_failover_reruns = int(getattr(args, "max_failover_reruns", DEFAULT_MAX_FAILOVER_RERUNS) if getattr(args, "max_failover_reruns", None) is not None else DEFAULT_MAX_FAILOVER_RERUNS)
    reap_idle_colab_secs = int(getattr(args, "reap_idle_colab_secs", DEFAULT_COLAB_IDLE_REAP_SECS) or 0)
    last_colab_reap_ts = 0.0
    deadline = float("inf") if daemon_mode else (time.time() + args.timeout)
    cycle = 0
    downloaded_keys: set[tuple[str, str]] = set()
    janitor_last_ts: dict[int, float] = {}
    acct_backoff_until: dict[int, float] = {}
    acct_1095_streak: dict[int, int] = {}
    pid_hold_seen_reqs: dict[int, set[str]] = {}

    print(
        f"WATCH_START project={project or '*'} daemon={daemon_mode} dispatch_dir={dispatch_dir} dl_dir={auto_download_dir}",
        file=sys.stderr,
        flush=True,
    )

    while time.time() < deadline:
        cycle += 1
        gate = check_hub_and_sorry_gate()
        if not gate.get("ok"):
            ev = {"event": "hub_blocked_requires_user", "project": project, "cycle": cycle, "gate": gate}
            print(json.dumps(ev, indent=2), flush=True)
            _append_event(events_jsonl, ev)
            if _is_hard_bot_gate_state(gate) or not daemon_mode:
                print(
                    f"BACKEND_HALTED_BOT_GATE project={project or '*'} cycle={cycle} phase=hub_gate gate={json.dumps(gate)}",
                    file=sys.stderr,
                    flush=True,
                )
                return
            time.sleep(30.0)
            continue
        try:
            if dispatch_dir:
                drain_dispatch_queue(dispatch_dir, default_model=args.model, default_effort=args.effort, project=project)
            drain_webui_launch_queue(project=project, default_model=args.model, default_effort=args.effort)
        except Exception as exc:
            if _is_bot_gate_exception(exc):
                ev = {"event": "hub_blocked_requires_user", "project": project, "cycle": cycle, "phase": "queue", "error": str(exc)}
                print(json.dumps(ev, indent=2), flush=True)
                print(f"BACKEND_HALTED_BOT_GATE project={project or '*'} cycle={cycle} phase=queue reason={exc}", file=sys.stderr, flush=True)
                _append_event(events_jsonl, ev)
                return
            print(f"BACKEND_QUEUE_ERR project={project or '*'} cycle={cycle}: {exc}", file=sys.stderr, flush=True)

        try:
            all_items = load_tracked_conversations(project=project, include_free=False)
            free_only = [it for it in load_tracked_conversations(project=None, include_free=True) if not it.get("convId")]
            convs = load_state().get("convs", {})
            if cycle > 1 and cycle % 4 != 1:
                items = [it for it in all_items if convs.get(f"{it['acct']}:{it['convId']}", {}).get("kind") != "DONE_ACKED"] or all_items
            else:
                items = all_items
            raw = backend_scan(items, spacing_ms=args.spacing_ms) if items else []
            enriched = classify_and_update_state(raw, zombie_mins=args.zombie_mins, zero_step_zombie_mins=args.zero_step_zombie_mins) if raw else []
        except Exception as exc:
            msg = str(exc)
            if _is_bot_gate_exception(exc):
                ev = {"event": "hub_blocked_requires_user", "project": project, "cycle": cycle, "error": msg}
                print(json.dumps(ev, indent=2), flush=True)
                print(f"BACKEND_HALTED_BOT_GATE project={project or '*'} cycle={cycle} reason={msg}", file=sys.stderr, flush=True)
                _append_event(events_jsonl, ev)
                return
            print(f"BACKEND_SCAN_ERR project={project or '*'} cycle={cycle}: {exc}", file=sys.stderr, flush=True)
            time.sleep(args.interval if daemon_mode else min(args.interval, max(1.0, deadline - time.time())))
            continue

        # Phase 0: Shared-VM ENOSPC / PID-exhaustion guard
        try:
            janitor_needed_accts = _handle_vm_health_and_janitors(
                enriched,
                project=project,
                cycle=cycle,
                auto_resume=auto_resume,
                model=args.model,
                effort=args.effort,
                janitor_last_ts=janitor_last_ts,
                acct_backoff_until=acct_backoff_until,
                pid_hold_seen_reqs=pid_hold_seen_reqs,
            )
        except Exception as exc:
            if _is_bot_gate_exception(exc):
                ev = {"event": "hub_blocked_requires_user", "project": project, "cycle": cycle, "phase": "janitor", "error": str(exc)}
                print(json.dumps(ev, indent=2), flush=True)
                print(f"BACKEND_HALTED_BOT_GATE project={project or '*'} cycle={cycle} phase=janitor reason={exc}", file=sys.stderr, flush=True)
                _append_event(events_jsonl, ev)
                return
            print(f"BACKEND_JANITOR_ERR project={project or '*'} cycle={cycle}: {exc}", file=sys.stderr, flush=True)
            janitor_needed_accts = set()

        # Phase 1: Instant programmatic Computer Use approvals
        approvals = [
            r for r in enriched
            if r["kind"] == "DONE_APPROVAL"
            and int(r["acct"]) not in janitor_needed_accts
            and time.time() >= acct_backoff_until.get(int(r["acct"]), 0.0)
        ]
        auto_approved_log: list[dict[str, Any]] = []
        if approvals and (auto_approve or auto_resume):
            picked_ap = approvals[:48]
            auto_approved_log = backend_approve_batch(
                picked_ap,
                stagger_s=0.6,
                model=args.model,
                effort=args.effort,
                actor="watcher",
            )
            for ap in auto_approved_log:
                if ap.get("ok"):
                    _mark_worker_live(
                        enriched,
                        ap["name"],
                        (ap.get("send") or {}).get("reqId"),
                        "Approved — running…",
                        ap.get("historyEvent"),
                    )
                elif "1095" in str((ap.get("send") or {}).get("errSnippet") or ""):
                    acct_backoff_until[int(ap.get("acct", -1))] = time.time() + 30.0
            print(f"BACKEND_AUTO_APPROVED project={project or '*'} cycle={cycle} count={len(auto_approved_log)} pending={len(approvals)-len(picked_ap)} results={json.dumps(auto_approved_log)}", file=sys.stderr, flush=True)
            if any(x.get("blocked") for x in auto_approved_log):
                ev = {"event": "hub_blocked_requires_user", "project": project, "cycle": cycle, "approved": auto_approved_log}
                print(json.dumps(ev, indent=2), flush=True)
                print(f"BACKEND_HALTED_BOT_GATE project={project or '*'} cycle={cycle} phase=approve", file=sys.stderr, flush=True)
                _append_event(events_jsonl, ev)
                return

        # Phase 2: Programmatic resumes with per-worker exponential backoff (30s -> 16m)
        resumes = [
            r for r in enriched
            if r["kind"] == "DONE_RESUME" or (auto_resume_wait and r["kind"] == "DONE_WAIT" and not (r.get("dlUrls") or []))
        ]
        pending_same_acct_resumes = 0
        auto_resumed_log: list[dict[str, Any]] = []
        exhausted_workers: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
        if resumes and auto_resume:
            resumes.sort(key=lambda r: (-int(r.get("ageSecs") or 0), r["acct"], r["name"]))
            now_ts = time.time()
            jobs_rs: list[tuple[dict[str, Any], str]] = []
            jobs_dl_nudge: list[tuple[dict[str, Any], str]] = []
            resume_meta: dict[str, tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = {}
            per_acct_sent: dict[int, int] = {}
            worker_backed_off = 0
            for r in resumes:
                if (len(jobs_rs) + len(jobs_dl_nudge)) >= 48:
                    break
                acct = int(r["acct"])
                if now_ts < acct_backoff_until.get(acct, 0.0):
                    continue
                if acct in janitor_needed_accts or (now_ts - janitor_last_ts.get(acct, 0.0)) < 120.0:
                    continue
                decision, new_rs = evaluate_worker_retry_backoff(
                    r,
                    r.get("retryState"),
                    now=now_ts,
                    base_s=retry_backoff_base_secs,
                    max_s=retry_backoff_max_secs,
                )
                r["retryState"] = new_rs
                _persist_retry_state(acct, r.get("convId"), new_rs)
                act = decision["action"]
                if act == "already_gave_up":
                    r["kind"] = "GAVE_UP"
                    worker_backed_off += 1
                    continue
                if act == "give_up":
                    exhausted_workers.append((r, decision, new_rs))
                    worker_backed_off += 1
                    continue
                if act == "wait_backoff":
                    worker_backed_off += 1
                    rem_lbl = format_backoff_duration(decision["waitSecs"])
                    r["lastStep"] = (
                        f"Retry backoff #{decision['attempt']}/{decision['maxAttempts']} "
                        f"in {rem_lbl} ({decision['reason']})"
                    )
                    continue
                if per_acct_sent.get(acct, 0) >= 15:
                    continue
                per_acct_sent[acct] = per_acct_sent.get(acct, 0) + 1
                prompt_text, act_label, _act_summary = _build_resume_prompt_for_worker(r)
                if act_label == "auto_nudge_download_card":
                    jobs_dl_nudge.append((r, prompt_text))
                else:
                    jobs_rs.append((r, prompt_text))
                resume_meta[r["name"]] = (r, decision, new_rs)
            backed_off = worker_backed_off + sum(1 for r in resumes if now_ts < acct_backoff_until.get(int(r["acct"]), 0.0))
            pending_same_acct_resumes = max(0, len(resumes) - len(jobs_rs) - len(jobs_dl_nudge) - backed_off)
            auto_resumed_log = []
            if jobs_dl_nudge:
                auto_resumed_log.extend(
                    backend_prompt_batch(
                        jobs_dl_nudge,
                        stagger_s=0.35,
                        model=args.model,
                        effort=args.effort,
                        project=project,
                        skip_pre_scan=True,
                        verify_delay_ms=1000,
                        actor="watcher",
                        action_label="auto_nudge_download_card",
                        action_summary="Auto-nudged worker to attach missing downloadable .zip card",
                    )
                )
            if jobs_rs:
                auto_resumed_log.extend(
                    backend_prompt_batch(
                        jobs_rs,
                        stagger_s=0.35,
                        model=args.model,
                        effort=args.effort,
                        project=project,
                        skip_pre_scan=True,
                        verify_delay_ms=1000,
                        actor="watcher",
                        action_label="auto_resume",
                        action_summary="Auto-resumed paused/stopped worker turn",
                    )
                )
            hit_1095_accts: set[int] = set()
            for rs in auto_resumed_log:
                ra = int(rs.get("acct", -1))
                if rs.get("ok"):
                    acct_1095_streak[ra] = 0
                    meta = resume_meta.get(rs["name"])
                    step_msg = "Resumed — running…"
                    if meta is not None:
                        orig_r, dec, cur_rs = meta
                        updated_rs = mark_retry_dispatched(
                            cur_rs,
                            resp_id=orig_r.get("respId"),
                            now=time.time(),
                            delay_secs=int(dec.get("delaySecs") or 0),
                            reason=str(dec.get("reason") or ""),
                            increment_attempt=not bool(dec.get("immediate")),
                        )
                        orig_r["retryState"] = updated_rs
                        _persist_retry_state(ra, orig_r.get("convId"), updated_rs)
                        if not dec.get("immediate"):
                            step_msg = f"Resumed (backoff retry #{dec['attempt']}/{dec['maxAttempts']})…"
                    _mark_worker_live(
                        enriched,
                        rs["name"],
                        (rs.get("send") or {}).get("reqId"),
                        step_msg,
                        rs.get("historyEvent"),
                    )
                elif not rs.get("skipped_1095") and "1095" in str((rs.get("send") or {}).get("errSnippet") or ""):
                    hit_1095_accts.add(ra)
            for ra in hit_1095_accts:
                streak = acct_1095_streak.get(ra, 0) + 1
                acct_1095_streak[ra] = streak
                acct_backoff_until[ra] = time.time() + min(300.0, 90.0 * (2 ** min(streak - 1, 2)))
            now_after = time.time()
            for r in enriched:
                until = acct_backoff_until.get(int(r["acct"]), 0.0)
                if now_after < until and r["kind"] in ("DONE_RESUME", "DONE_WAIT") and "PID limit" not in str(r.get("lastStep") or ""):
                    rem = int(max(1, round(until - now_after)))
                    r["lastStep"] = f"Quota 1095 on u/{r['acct']} (auto-retry in {rem}s)"
                    r["quota1095Until"] = int(until)
            print(f"BACKEND_AUTO_RESUMED project={project or '*'} cycle={cycle} count={len(auto_resumed_log)} pending={pending_same_acct_resumes} results={json.dumps(auto_resumed_log)}", file=sys.stderr, flush=True)
            if any(x.get("blocked") for x in auto_resumed_log):
                ev = {"event": "hub_blocked_requires_user", "project": project, "cycle": cycle, "resumed": auto_resumed_log}
                print(json.dumps(ev, indent=2), flush=True)
                print(f"BACKEND_HALTED_BOT_GATE project={project or '*'} cycle={cycle} phase=resume", file=sys.stderr, flush=True)
                _append_event(events_jsonl, ev)
                return

        # Phase 3: Zombie abort + restart with the same 30s -> 16m exponential backoff
        zombies = [r for r in enriched if r["kind"] == "ZOMBIE"]
        aborted_z_log: list[dict[str, Any]] = []
        resumed_z_log: list[dict[str, Any]] = []
        stuck_repeat: list[dict[str, Any]] = []
        if zombies:
            now_z = time.time()
            eligible_z: list[dict[str, Any]] = []
            zombie_meta: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
            for z in zombies:
                decision, new_rs = evaluate_worker_retry_backoff(
                    z,
                    z.get("retryState"),
                    now=now_z,
                    base_s=retry_backoff_base_secs,
                    max_s=retry_backoff_max_secs,
                )
                z["retryState"] = new_rs
                _persist_retry_state(int(z["acct"]), z.get("convId"), new_rs)
                act = decision["action"]
                if act == "already_gave_up":
                    z["kind"] = "GAVE_UP"
                    stuck_repeat.append(z)
                elif act == "give_up":
                    stuck_repeat.append(z)
                    exhausted_workers.append((z, decision, new_rs))
                elif act == "wait_backoff":
                    rem_lbl = format_backoff_duration(decision["waitSecs"])
                    z["lastStep"] = (
                        f"Zombie backoff #{decision['attempt']}/{decision['maxAttempts']} "
                        f"in {rem_lbl} (silent {int(z.get('silentSecs') or 0) // 60}m)"
                    )
                else:
                    eligible_z.append(z)
                    zombie_meta[z["name"]] = (decision, new_rs)
            if auto_abort_zombies and eligible_z:
                by_a: dict[int, list[dict[str, Any]]] = {}
                for z in eligible_z:
                    by_a.setdefault(z["acct"], []).append(z)
                batch_z: list[dict[str, Any]] = []
                while by_a and len(batch_z) < 6:
                    for a in sorted(list(by_a.keys())):
                        batch_z.append(by_a[a].pop(0))
                        if not by_a[a]:
                            del by_a[a]
                        if len(batch_z) >= 6:
                            break
                for z in batch_z:
                    ares = backend_abort(
                        z,
                        resp_id=z.get("respId"),
                        verify=False,
                        actor="watcher",
                        action="zombie_abort",
                        reason=f"Aborted stalled zombie turn (silent {int(z.get('silentSecs') or 0) // 60}m, step {z.get('stepCount', 0)})",
                    )
                    aborted_z_log.append({"name": z["name"], "acct": z["acct"], "convId": z["convId"], "abort": ares})
                    if ares.get("historyEvent"):
                        z["history"] = merge_worker_history(z.get("history"), [ares["historyEvent"]])
                    time.sleep(0.25)
                if auto_resume and batch_z:
                    ok_z = [z for z, a in zip(batch_z, aborted_z_log) if a["abort"].get("ok")]
                    if ok_z:
                        resumed_z_log = backend_prompt_batch(
                            [(z, "Resume / Try again — " + DEFAULT_CONTINUE_PROMPT) for z in ok_z],
                            stagger_s=0.35,
                            model=args.model,
                            effort=args.effort,
                            project=project,
                            skip_pre_scan=True,
                            verify_delay_ms=1000,
                            actor="watcher",
                            action_label="zombie_resume",
                            action_summary="Restarted worker after zombie abort",
                        )
                        by_zname = {z["name"]: z for z in ok_z}
                        for rz in resumed_z_log:
                            if rz.get("ok"):
                                orig_z = by_zname.get(rz["name"])
                                zmeta = zombie_meta.get(rz["name"])
                                if orig_z is not None and zmeta is not None:
                                    dec, cur_rs = zmeta
                                    updated_rs = mark_retry_dispatched(
                                        cur_rs,
                                        resp_id=orig_z.get("respId"),
                                        now=time.time(),
                                        delay_secs=int(dec.get("delaySecs") or 0),
                                        reason="zombie_stall",
                                        increment_attempt=True,
                                    )
                                    orig_z["retryState"] = updated_rs
                                    _persist_retry_state(int(orig_z["acct"]), orig_z.get("convId"), updated_rs)
                                _mark_worker_live(
                                    enriched,
                                    rz["name"],
                                    (rz.get("send") or {}).get("reqId"),
                                    "Recovered from zombie — running…",
                                    rz.get("historyEvent"),
                                )
                        print(f"BACKEND_ZOMBIE_RESUMED project={project or '*'} cycle={cycle} count={len(resumed_z_log)} pending={len(eligible_z)-len(batch_z)} results={json.dumps(resumed_z_log)}", file=sys.stderr, flush=True)
                        if any(x.get("blocked") for x in resumed_z_log):
                            ev = {"event": "hub_blocked_requires_user", "project": project, "cycle": cycle, "phase": "zombie_resume", "resumed": resumed_z_log}
                            print(json.dumps(ev, indent=2), flush=True)
                            print(f"BACKEND_HALTED_BOT_GATE project={project or '*'} cycle={cycle} phase=zombie_resume", file=sys.stderr, flush=True)
                            _append_event(events_jsonl, ev)
                            return

        # Phase 3c: Failover for workers that exhausted 30s -> 16m backoff (reap/delete + re-run on another node)
        failover_outcomes: list[dict[str, Any]] = []
        if exhausted_workers:
            failover_outcomes, reaped_failovers = _handle_exhausted_failover(
                exhausted_workers,
                project=project,
                cycle=cycle,
                auto_failover=auto_failover,
                max_failover_reruns=max_failover_reruns,
                retry_backoff_max_secs=retry_backoff_max_secs,
                default_model=args.model,
                default_effort=args.effort,
                events_jsonl=events_jsonl,
            )
            if reaped_failovers:
                enriched = [r for r in enriched if r["name"] not in reaped_failovers]

        # Phase 3b: Auto-release & delete completed ephemeral full-VM wipe conversations
        ephemeral_cids = {
            (int(e.get("acct", -1)), str(e.get("convId")))
            for e in load_sessions_raw()
            if e.get("ephemeralWipe") and e.get("convId")
        }
        if ephemeral_cids:
            done_wipes = [
                r for r in enriched
                if (int(r["acct"]), str(r.get("convId") or "")) in ephemeral_cids
                and (
                    r["kind"] == "DONE_EMPTY"
                    or (r.get("candState") == [2] and "the workspace is empty" in str(r.get("respFull") or r.get("respTail") or "").lower())
                )
            ]
            if done_wipes:
                rel_wipes = backend_release_workers(done_wipes, project=project, delete_remote=True)
                released_names = {x["name"] for x in rel_wipes if x.get("ok")}
                enriched = [r for r in enriched if r["name"] not in released_names]
                print(
                    f"BACKEND_AUTO_RELEASED_WIPE project={project or '*'} cycle={cycle} count={len(released_names)} results={json.dumps(rel_wipes)}",
                    file=sys.stderr,
                    flush=True,
                )

        # Push updated state to the mounted Fleet Control Panel
        panel_rows = list(enriched) + (free_only if cycle == 1 or cycle % 4 == 1 else [])
        push_state_to_panel(
            panel_rows,
            force_target=(cycle == 1 and project is None),
            replace=(cycle == 1 and project is None and len(enriched) == len(all_items)),
            project=project,
        )

        # Phase 4: Download completed deliverables
        actionable = [
            r for r in enriched
            if r["kind"] == "DONE+DL"
            or (r["kind"] == "DONE_WAIT" and not (auto_resume_wait and auto_resume and not (r.get("dlUrls") or [])))
            or (r["kind"] == "DONE_RESUME" and not auto_resume)
            or (r["kind"] == "DONE_APPROVAL" and not (auto_approve or auto_resume))
        ]
        if actionable:
            downloads = []
            if auto_download_dir:
                for r in actionable:
                    if r["kind"] == "DONE+DL":
                        dkey = (r["name"], str(r.get("respId") or ""))
                        if daemon_mode and dkey in downloaded_keys:
                            continue
                        ddir = os.path.join(auto_download_dir, f"harvest_{r['name']}")
                        dl = backend_download(r, ddir, ack=False)
                        if dl.get("ok"):
                            downloaded_keys.add(dkey)
                        downloads.append(dl)
            ev = {
                "event": "actionable",
                "project": project,
                "ts": int(time.time()),
                "cycle": cycle,
                "items": actionable,
                "downloads": downloads,
                "auto_approved": auto_approved_log,
                "auto_resumed": auto_resumed_log,
                "auto_zombies_resumed": resumed_z_log,
            }
            if daemon_mode:
                if downloads:
                    _append_event(events_jsonl, {
                        "ts": ev["ts"],
                        "project": project,
                        "cycle": cycle,
                        "downloads": downloads,
                        "items": [
                            {"name": it["name"], "kind": it["kind"], "respId": it.get("respId"), "zipNames": it.get("zipNames"), "respTail": (it.get("respTail") or "")[:200]}
                            for it in actionable
                        ],
                    })
                    print(f"DAEMON_DOWNLOADS project={project or '*'} cycle={cycle} count={len(downloads)} files={[d.get('dest') for d in downloads]}", file=sys.stderr, flush=True)
            else:
                print(json.dumps(ev, indent=2), flush=True)
                return

        if not daemon_mode and zombies and (stuck_repeat or not auto_abort_zombies):
            print(json.dumps({"event": "zombies", "project": project, "cycle": cycle, "zombies": stuck_repeat or zombies, "aborted": aborted_z_log, "resumed": resumed_z_log}, indent=2), flush=True)
            return

        # Phase 5: Zero-standby idle Colab VM backstop reaper
        if daemon_mode and reap_idle_colab_secs > 0 and (time.time() - last_colab_reap_ts) >= 30.0:
            last_colab_reap_ts = time.time()
            fr_py = REPO_ROOT / "fleet_resources.py"
            if fr_py.is_file():
                try:
                    cr = subprocess.run(
                        [sys.executable, str(fr_py), "colab", "reap", "--idle-secs", str(reap_idle_colab_secs), "--push-panel"],
                        capture_output=True,
                        text=True,
                        timeout=45,
                    )
                    if '"stopped": [' in (cr.stdout or "") and '"session"' in (cr.stdout or ""):
                        print(f"BACKEND_COLAB_REAPED project={project or '*'} cycle={cycle} out={cr.stdout.strip()[:400]}", file=sys.stderr, flush=True)
                except Exception as exc:
                    print(f"BACKEND_COLAB_REAP_ERR cycle={cycle}: {exc}", file=sys.stderr, flush=True)

        counts: dict[str, int] = {}
        for r in enriched:
            counts[r["kind"]] = counts.get(r["kind"], 0) + 1
        print(
            f"BACKEND_HEARTBEAT project={project or '*'} cycle={cycle} total={len(enriched)} free={len(free_only)} "
            f"counts={counts} pending_resumes={pending_same_acct_resumes} stuck_zombies={len(stuck_repeat)} failovers={len(failover_outcomes)}",
            file=sys.stderr,
            flush=True,
        )
        has_more_work = (
            pending_same_acct_resumes > 0
            or len(approvals) > len(auto_approved_log)
            or bool(failover_outcomes)
            or (len(zombies) > len(resumed_z_log) + len(stuck_repeat))
        )
        eff_interval = 4.0 if has_more_work else float(args.interval)
        sleep_s = eff_interval if daemon_mode else min(eff_interval, max(1.0, deadline - time.time()))
        if sleep_s <= 0:
            break
        sleep_end = time.time() + sleep_s
        while time.time() < sleep_end:
            if dispatch_dir:
                did = drain_dispatch_queue(dispatch_dir, default_model=args.model, default_effort=args.effort, project=project)
                if did:
                    push_hydrated_state_to_panel(project=project, include_free=True, force_target=False, replace=False)
            rem = sleep_end - time.time()
            if rem <= 0:
                break
            time.sleep(min(2.0, rem))

    print(json.dumps({"event": "timeout", "project": project, "cycles": cycle}), flush=True)
