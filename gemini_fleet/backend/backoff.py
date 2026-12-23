"""Per-worker exponential retry backoff (30s -> 16m) and dead-session failover helpers."""

from __future__ import annotations

import hashlib
import os
import re
import time
from typing import Any

from ..config import MAX_WORKERS_PER_ACCOUNT
from .state import slot_has_active_lease

DEFAULT_RETRY_BACKOFF_BASE_SECS = max(
    1,
    int(os.environ.get("GEMINI_RETRY_BACKOFF_BASE_SECS", "30") or "30"),
)
DEFAULT_RETRY_BACKOFF_MAX_SECS = max(
    DEFAULT_RETRY_BACKOFF_BASE_SECS,
    int(os.environ.get("GEMINI_RETRY_BACKOFF_MAX_SECS", "960") or "960"),
)
DEFAULT_MAX_FAILOVER_RERUNS = max(
    0,
    int(os.environ.get("GEMINI_MAX_FAILOVER_RERUNS", "2") or "2"),
)
MAX_ORIGIN_PROMPT_CHARS = 131072

SANDBOX_DEAD_RE = re.compile(
    r"(?:/tmp/shell\.sock"
    r"|shell\s+daemon\s+(?:is\s+)?(?:still\s+)?(?:unreachable|dead|down|unavailable|refused)"
    r"|connection\s+refused[^\n]{0,80}shell\.sock"
    r"|cannot\s+be\s+resumed\s+until\s+the\s+(?:vm|container)"
    r"|no\s+commands\s+can\s+run\s+in\s+this\s+session"
    r"|sandbox\s+(?:shell|daemon|container)\s+(?:is\s+)?(?:permanently\s+)?(?:dead|unreachable|broken))",
    re.I,
)


def retry_backoff_schedule(
    base_s: int = DEFAULT_RETRY_BACKOFF_BASE_SECS,
    max_s: int = DEFAULT_RETRY_BACKOFF_MAX_SECS,
) -> list[int]:
    """Return the exact exponential retry delay ladder from ``base_s`` up to ``max_s``.

    Default ``(30, 960)`` yields ``[30, 60, 120, 240, 480, 960]`` (30s through 16 minutes).
    """
    b = max(1, int(base_s))
    m = max(b, int(max_s))
    sched: list[int] = []
    cur = b
    while cur <= m:
        sched.append(cur)
        nxt = cur * 2
        if nxt > m:
            if cur < m:
                sched.append(m)
            break
        cur = nxt
    return sched


def format_backoff_duration(secs: float) -> str:
    """Format a retry delay concisely for Fleet Control Panel cards and logs."""
    s = max(1, int(round(secs)))
    if s < 60:
        return f"{s}s"
    mins, rem = divmod(s, 60)
    return f"{mins}m" if rem == 0 else f"{mins}m{rem}s"


def reset_retry_state() -> dict[str, Any]:
    """Return a clean zeroed per-conversation retry backoff state."""
    return {
        "attempts": 0,
        "nextRetryTs": 0.0,
        "lastDelaySecs": 0,
        "lastEvaluatedRespId": None,
        "lastSentRespId": None,
        "lastTailHash": "",
        "lastReason": "",
        "exhausted": False,
        "exhaustedTs": 0,
        "gaveUp": False,
    }


def _tail_hash(row: dict[str, Any]) -> str:
    txt = str(row.get("respTail") or row.get("lastStep") or "").strip().lower()
    if not txt:
        return ""
    norm = re.sub(r"\s+", " ", txt)[:300]
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]


def is_unproductive_turn(
    row: dict[str, Any],
    prev_state: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Return ``(is_unproductive, reason)`` for a worker turn eligible for retry/resume."""
    tail = str(row.get("respTail") or "")
    full = str(row.get("respFull") or "")
    step = str(row.get("lastStep") or "")
    blob = f"{step}\n{tail}\n{full[-1500:]}"
    if SANDBOX_DEAD_RE.search(blob):
        return (True, "sandbox_shell_unreachable")
    if row.get("kind") == "ZOMBIE":
        return (True, "zombie_stall")
    if row.get("isFailedTurn"):
        return (True, "failed_turn")
    step_count = int(row.get("stepCount") or 0)
    has_dl = bool(row.get("dlUrls"))
    if step_count <= 1 and not has_dl:
        return (True, "no_progress_turn")
    prev_hash = str((prev_state or {}).get("lastTailHash") or "")
    cur_hash = _tail_hash(row)
    if prev_hash and cur_hash and cur_hash == prev_hash and not has_dl:
        return (True, "repeated_identical_output")
    return (False, "")


def evaluate_worker_retry_backoff(
    row: dict[str, Any],
    retry_state: dict[str, Any] | None,
    *,
    now: float | None = None,
    base_s: int = DEFAULT_RETRY_BACKOFF_BASE_SECS,
    max_s: int = DEFAULT_RETRY_BACKOFF_MAX_SECS,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Evaluate per-worker exponential retry backoff (30s -> 16m) before giving up & failing over.

    Returns ``(decision, updated_state)`` where ``decision['action']`` is one of:
    - ``'retry_now'``: send the resume / zombie-restart now (caller must call ``mark_retry_dispatched``).
    - ``'wait_backoff'``: hold silent until ``decision['waitSecs']`` elapses.
    - ``'give_up'``: worker exhausted all backoff steps (through ``max_s`` = 16m); reap & failover.
    - ``'already_gave_up'``: worker already gave up on this turn; do not retry again.
    """
    cur_now = float(time.time() if now is None else now)
    sched = retry_backoff_schedule(base_s=base_s, max_s=max_s)
    st = dict(reset_retry_state())
    if isinstance(retry_state, dict):
        st.update(retry_state)

    resp_id = str(row.get("respId") or "")
    if st.get("gaveUp") and (not resp_id or st.get("lastEvaluatedRespId") == resp_id):
        return (
            {
                "action": "already_gave_up",
                "attempts": int(st.get("attempts") or 0),
                "maxAttempts": len(sched),
                "reason": str(st.get("lastReason") or "retry_exhausted"),
            },
            st,
        )

    unproductive, reason = is_unproductive_turn(row, st)
    cur_hash = _tail_hash(row)
    attempts = int(st.get("attempts") or 0)

    # Genuine forward progress (e.g. multi-step turn pausing normally with no dead sandbox):
    # resume immediately without penalizing the worker, and reset any earlier backoff streak.
    if not unproductive:
        fresh = reset_retry_state()
        fresh["lastEvaluatedRespId"] = resp_id or None
        fresh["lastTailHash"] = cur_hash
        return (
            {
                "action": "retry_now",
                "immediate": True,
                "attempt": 0,
                "maxAttempts": len(sched),
                "delaySecs": 0,
                "reason": "productive_pause",
            },
            fresh,
        )

    # New unproductive response arrived (or first time seeing this stuck turn):
    if st.get("lastEvaluatedRespId") != (resp_id or None) or (
        float(st.get("nextRetryTs") or 0.0) <= 0.0 and not st.get("exhausted")
    ):
        st["lastEvaluatedRespId"] = resp_id or None
        st["lastTailHash"] = cur_hash
        st["lastReason"] = reason
        st["gaveUp"] = False
        if attempts >= len(sched):
            st["exhausted"] = True
            st["exhaustedTs"] = int(cur_now)
            st["nextRetryTs"] = 0.0
            return (
                {
                    "action": "give_up",
                    "attempts": attempts,
                    "maxAttempts": len(sched),
                    "reason": reason,
                },
                st,
            )
        delay = sched[attempts]
        st["lastDelaySecs"] = delay
        st["nextRetryTs"] = cur_now + float(delay)
        return (
            {
                "action": "wait_backoff",
                "attempt": attempts + 1,
                "maxAttempts": len(sched),
                "delaySecs": delay,
                "waitSecs": float(delay),
                "nextRetryTs": st["nextRetryTs"],
                "reason": reason,
            },
            st,
        )

    if st.get("exhausted") or attempts >= len(sched):
        st["exhausted"] = True
        st["exhaustedTs"] = int(st.get("exhaustedTs") or cur_now)
        return (
            {
                "action": "give_up",
                "attempts": attempts,
                "maxAttempts": len(sched),
                "reason": str(st.get("lastReason") or reason),
            },
            st,
        )

    wait_rem = float(st.get("nextRetryTs") or 0.0) - cur_now
    if wait_rem > 0.0:
        return (
            {
                "action": "wait_backoff",
                "attempt": attempts + 1,
                "maxAttempts": len(sched),
                "delaySecs": int(st.get("lastDelaySecs") or sched[min(attempts, len(sched) - 1)]),
                "waitSecs": wait_rem,
                "nextRetryTs": float(st.get("nextRetryTs") or 0.0),
                "reason": str(st.get("lastReason") or reason),
            },
            st,
        )

    return (
        {
            "action": "retry_now",
            "immediate": False,
            "attempt": attempts + 1,
            "maxAttempts": len(sched),
            "delaySecs": int(st.get("lastDelaySecs") or sched[min(attempts, len(sched) - 1)]),
            "reason": str(st.get("lastReason") or reason),
        },
        st,
    )


def mark_retry_dispatched(
    retry_state: dict[str, Any] | None,
    *,
    resp_id: str | None,
    now: float | None = None,
    delay_secs: int = 0,
    reason: str = "",
    increment_attempt: bool = True,
) -> dict[str, Any]:
    """Record that a retry/resume prompt was actually dispatched for this turn."""
    st = dict(reset_retry_state())
    if isinstance(retry_state, dict):
        st.update(retry_state)
    if increment_attempt:
        st["attempts"] = int(st.get("attempts") or 0) + 1
    st["lastSentRespId"] = str(resp_id) if resp_id else st.get("lastSentRespId")
    st["lastEvaluatedRespId"] = str(resp_id) if resp_id else st.get("lastEvaluatedRespId")
    st["nextRetryTs"] = 0.0
    st["lastDelaySecs"] = int(delay_secs)
    if reason:
        st["lastReason"] = reason
    st["lastRetrySentTs"] = int(time.time() if now is None else now)
    return st


def pick_alternate_free_acct(
    entries: list[dict[str, Any]],
    failed_accts: set[int] | list[int],
    *,
    max_active_per_acct: int = MAX_WORKERS_PER_ACCOUNT,
    now: float | None = None,
) -> int | None:
    """Choose the least-loaded account with an unnamed unleased free slot NOT in ``failed_accts``."""
    cur_now = float(time.time() if now is None else now)
    excluded = {int(a) for a in failed_accts}
    active_cnt: dict[int, int] = {}
    free_accts: set[int] = set()
    for e in entries:
        a = int(e["acct"])
        if e.get("convId") or slot_has_active_lease(e, now=cur_now):
            active_cnt[a] = active_cnt.get(a, 0) + 1
        elif not e.get("project"):
            free_accts.add(a)
    candidates = [
        a for a in free_accts
        if a not in excluded and active_cnt.get(a, 0) < int(max_active_per_acct)
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda a: (active_cnt.get(a, 0), a))
    return candidates[0]
