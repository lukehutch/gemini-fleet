"""Live probes across all 5 resource lanes (Web UI, pi API, pi OAuth, agy CLI, Colab) + survey."""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from ..config import (
    AGY_PROFILES_DIR,
    COLAB_PROFILES_DIR,
    DEFAULT_AGY_MODEL,
    DEFAULT_MAX_HM_PER_COLAB_ACCT,
    DEFAULT_PI_API_MODEL,
    DEFAULT_PI_OAUTH_MODEL,
    ENV_FILE,
    MAX_WORKERS_PER_ACCOUNT,
    PI_API_KEYS_DIR,
    PI_PROFILES_DIR,
    REPO_ROOT,
    RESOURCES_STATE_FILE,
    SESSIONS_FILE,
    agy_bin,
    atomic_write_json,
    list_profile_dirs,
    pi_bin,
    pid_alive,
    profile_sort_key,
    read_json,
)
from .colab import colab_reaper_status, load_colab_activity
from .profiles import (
    agy_env,
    colab_base_cmd,
    colab_env,
    is_cooled_down,
    load_active_workers,
    read_email_hint,
    read_env_gemini_api_key_slots,
    resolve_live_worker_entry,
    scan_live_cli_processes,
    write_email_hint,
)


def probe_web_accounts(live: bool = True) -> dict[str, Any]:
    """Probe logged-in Gemini Web UI accounts via ``gemini_backend.py quota`` (with cache fallback)."""
    out: dict[str, Any] = {"source": "none", "accounts": [], "error": None}
    backend = REPO_ROOT / "gemini_backend.py"
    if live and backend.is_file():
        try:
            r = subprocess.run([sys.executable, str(backend), "quota"], capture_output=True, text=True, timeout=35)
            if r.returncode == 0 and r.stdout.strip():
                parsed = json.loads(r.stdout)
                if isinstance(parsed, list):
                    accts = []
                    for item in parsed:
                        tier = str(item.get("subscriptionTier") or item.get("tier") or "").strip()
                        tier_u = tier.upper()
                        is_dasher = bool(item.get("isDasherAccount") or item.get("isDasher"))
                        is_tier2 = bool(item.get("isTier2ConsumerAccount"))
                        is_tier1 = bool(item.get("isTier1ConsumerAccount"))
                        is_plus = bool(item.get("isTierNeonConsumerAccount"))
                        pools = item.get("pools") or []
                        has_gxu = any("GXU_" in str(p.get("poolType", "")) for p in pools if isinstance(p, dict))
                        is_ultra = (
                            tier_u == "TIER2"
                            or "ultra" in tier.lower()
                            or is_tier2
                            or (not tier and not is_tier1 and not is_plus and has_gxu)
                        ) and not is_dasher
                        if is_ultra:
                            plan = "AI Ultra"
                        elif is_dasher:
                            plan = "Workspace"
                        elif tier_u == "TIER1" or is_tier1:
                            plan = "AI Pro"
                        elif is_plus:
                            plan = "AI Plus"
                        elif tier_u == "TIER0":
                            plan = "Standard"
                        else:
                            plan = tier or "Unknown"
                        p5 = next((p for p in pools if str(p.get("poolType", "")) == "GXU_FIVE_HOURLY"), None)
                        pw = next((p for p in pools if str(p.get("poolType", "")) == "GXU_WEEKLY"), None)
                        pct5 = None if not isinstance(p5, dict) or p5.get("percentageUsed") is None else round(float(p5["percentageUsed"]) * 100.0, 1)
                        pctw = None if not isinstance(pw, dict) or pw.get("percentageUsed") is None else round(float(pw["percentageUsed"]) * 100.0, 1)
                        accts.append({
                            "acct": item.get("acct"),
                            "email": (item.get("email") or "").strip().lower() or None,
                            "plan": plan,
                            "isUltra": is_ultra,
                            "pct5h": pct5,
                            "pctWeekly": pctw,
                            "maxWorkers": MAX_WORKERS_PER_ACCOUNT if is_ultra else 0,
                        })
                    out["source"] = "live_quota"
                    out["accounts"] = accts
                    return out
        except Exception as exc:
            out["error"] = f"live web quota unavailable ({type(exc).__name__}: {exc})"

    raw = read_json(SESSIONS_FILE, None)
    if isinstance(raw, dict):
        by_acct: dict[int, int] = {}
        for s in raw.get("sessions", []):
            if isinstance(s, dict) and "acct" in s:
                a = int(s["acct"])
                by_acct[a] = by_acct.get(a, 0) + 1
        out["source"] = "cached_sessions"
        out["accounts"] = [
            {
                "acct": a,
                "email": None,
                "plan": "AI Ultra (cached)",
                "isUltra": True,
                "trackedWorkers": cnt,
                "maxWorkers": MAX_WORKERS_PER_ACCOUNT,
            }
            for a, cnt in sorted(by_acct.items())
        ]
    return out


def pi_auth_check(agent_dir: Path, provider: str) -> dict[str, Any]:
    try:
        r = subprocess.run(
            [pi_bin(), "--agent-dir", str(agent_dir), "auth", "check", "--provider", provider, "--json", "--no-refresh"],
            capture_output=True,
            text=True,
            timeout=12,
        )
        txt = (r.stdout or "").strip()
        if txt.startswith("{"):
            return json.loads(txt)
        return {"status": "error", "reason": (r.stderr or txt)[:160]}
    except Exception as exc:
        return {"status": "error", "reason": str(exc)}


def probe_pi_profile(profile_dir: Path) -> dict[str, Any]:
    name = profile_dir.name
    ultra_chk = pi_auth_check(profile_dir, "google-ai-ultra")
    api_chk = pi_auth_check(profile_dir, "google")
    expires_ms: int | None = None
    auth_data = read_json(profile_dir / "auth.json", None)
    if isinstance(auth_data, dict):
        u = auth_data.get("google-ai-ultra")
        if isinstance(u, dict) and isinstance(u.get("expires"), (int, float)):
            expires_ms = int(u["expires"])
    key_file = PI_API_KEYS_DIR / f"{name}.key"
    has_key_file = key_file.is_file() and key_file.stat().st_size > 10
    oauth_cd, oauth_cd_rem = is_cooled_down("pi-oauth", name)
    api_cd, api_cd_rem = is_cooled_down("pi-api-key", name)
    return {
        "profile": name,
        "dir": str(profile_dir),
        "email": read_email_hint(profile_dir),
        "oauthReady": ultra_chk.get("status") == "ready",
        "oauthStatus": ultra_chk.get("status"),
        "oauthReason": ultra_chk.get("reason"),
        "oauthAccessExpiresMs": expires_ms,
        "oauthCooledDown": oauth_cd,
        "oauthCooldownSec": int(oauth_cd_rem),
        "apiReady": api_chk.get("status") == "ready" or has_key_file,
        "apiSource": "auth.json" if api_chk.get("status") == "ready" else ("key_file" if has_key_file else "none"),
        "apiCooledDown": api_cd,
        "apiCooldownSec": int(api_cd_rem),
    }


def probe_agy_profile(profile_dir: Path, check_quota: bool = True) -> dict[str, Any]:
    name = profile_dir.name
    env = agy_env(profile_dir)
    email = read_email_hint(profile_dir)
    signed_in = False
    status_err: str | None = None
    try:
        r = subprocess.run([agy_bin(), "login", "--status"], env=env, capture_output=True, text=True, timeout=15)
        out = (r.stdout + "\n" + r.stderr).strip()
        m = re.search(r"Signed in as\s+([^\s()]+@[^\s()]+)", out, re.I)
        if m:
            email = m.group(1).strip().lower()
            write_email_hint(profile_dir, email)
            signed_in = True
        elif r.returncode == 0:
            signed_in = True
        else:
            status_err = out[:160]
    except Exception as exc:
        status_err = str(exc)

    weekly_rem: float | None = None
    weekly_reset: str | None = None
    five_h_rem: float | None = None
    if signed_in and check_quota:
        try:
            r = subprocess.run([agy_bin(), "usage", "--json"], env=env, capture_output=True, text=True, timeout=20)
            if r.returncode == 0 and r.stdout.strip().startswith("{"):
                payload = json.loads(r.stdout)
                for g in payload.get("command", {}).get("data", {}).get("groups", []):
                    if "gemini" in str(g.get("name", "")).lower():
                        for b in g.get("buckets", []):
                            bid = str(b.get("id", ""))
                            if bid == "gemini-weekly" or b.get("window") == "weekly":
                                weekly_rem = float(b.get("remaining_fraction", 0.0))
                                weekly_reset = b.get("reset_time")
                            elif (bid == "gemini-5h" or b.get("window") == "5h") and not b.get("disabled"):
                                five_h_rem = float(b.get("remaining_fraction", 0.0))
        except Exception:
            pass

    cd, cd_rem = is_cooled_down("agy", name)
    has_quota = (weekly_rem is None or weekly_rem > 0.0) and (five_h_rem is None or five_h_rem > 0.0)
    return {
        "profile": name,
        "dir": str(profile_dir),
        "email": email,
        "signedIn": signed_in,
        "statusErr": status_err,
        "weeklyRemainingPct": None if weekly_rem is None else round(weekly_rem * 100.0, 1),
        "fiveHourRemainingPct": None if five_h_rem is None else round(five_h_rem * 100.0, 1),
        "weeklyReset": weekly_reset,
        "hasGeminiQuota": signed_in and has_quota and not cd,
        "cooledDown": cd,
        "cooldownSec": int(cd_rem),
    }


def resolve_adc_email(profile_dir: Path) -> str | None:
    """Resolve Google account email for a Colab ADC profile without ever printing tokens."""
    try:
        r = subprocess.run(
            ["gcloud", "auth", "application-default", "print-access-token"],
            env=colab_env(profile_dir),
            capture_output=True,
            text=True,
            timeout=15,
        )
        tok = (r.stdout or "").strip()
        if r.returncode != 0 or not tok:
            return None
        req = urllib.request.Request(
            "https://www.googleapis.com/oauth2/v3/userinfo",
            headers={"Authorization": f"Bearer {tok}"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            info = json.loads(resp.read().decode("utf-8"))
        em = str(info.get("email") or "").strip().lower()
        if "@" in em:
            write_email_hint(profile_dir, em)
            return em
    except Exception:
        pass
    return None


def probe_colab_profile(profile_dir: Path, live: bool = True, resolve_email: bool = False) -> dict[str, Any]:
    name = profile_dir.name
    has_adc = (profile_dir / "adc.json").is_file() or (profile_dir / "gcloud" / "application_default_credentials.json").is_file()
    email = read_email_hint(profile_dir)
    if has_adc and not email and resolve_email:
        email = resolve_adc_email(profile_dir)

    balance: float | None = None
    rate: float | None = None
    active_vms: int | None = None
    live_err: str | None = None
    if has_adc and live:
        try:
            r = subprocess.run(colab_base_cmd(profile_dir) + ["usage"], env=colab_env(profile_dir), capture_output=True, text=True, timeout=20)
            txt = (r.stdout + "\n" + r.stderr).strip()
            if r.returncode == 0:
                m_bal = re.search(r"Current balance:\s*([0-9.]+)", txt)
                m_rate = re.search(r"Usage rate:\s*([0-9.]+)", txt)
                m_act = re.search(r"Active assignments:\s*(\d+)", txt)
                balance = float(m_bal.group(1)) if m_bal else None
                rate = float(m_rate.group(1)) if m_rate else None
                active_vms = int(m_act.group(1)) if m_act else None
            else:
                live_err = txt[:160]
        except Exception as exc:
            live_err = str(exc)

    sessions_meta: list[dict[str, Any]] = []
    sdata = read_json(profile_dir / "sessions.json", None)
    if isinstance(sdata, dict):
        for sname, sval in sorted(sdata.items()):
            if not isinstance(sval, dict):
                continue
            last_ex = sval.get("last_execution")
            sessions_meta.append({
                "name": str(sval.get("name") or sname),
                "machineShape": str(sval.get("machine_shape") or "HIGH_RAM"),
                "accelerator": str(sval.get("accelerator") or "NONE"),
                "endpoint": str(sval.get("endpoint") or ""),
                "lastExecution": last_ex[-1] if isinstance(last_ex, list) and last_ex else None,
                "running": bool(sval.get("running")),
            })

    return {
        "profile": name,
        "dir": str(profile_dir),
        "email": email,
        "hasAdc": has_adc,
        "balanceUnits": balance,
        "usageRatePerHr": rate,
        "activeVms": active_vms if active_vms is not None else len(sessions_meta),
        "maxHmVms": DEFAULT_MAX_HM_PER_COLAB_ACCT if has_adc else 0,
        "sessions": sessions_meta,
        "liveErr": live_err,
    }


def _build_worker_boxes(
    *,
    expected_profiles: list[str],
    env_api_slots: list[dict[str, Any]],
    pi_res: list[dict[str, Any]],
    agy_res: list[dict[str, Any]],
    colab_res: list[dict[str, Any]],
    now_ts: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build structured ``llmWorkers`` and ``computeWorkers`` cards for the Fleet Control Panel."""
    reg_workers = load_active_workers()
    live_procs = scan_live_cli_processes()

    llm_workers: list[dict[str, Any]] = []
    for s in env_api_slots:
        slot = s["slot"]
        wid = f"pi-api-key:{slot}"
        act = resolve_live_worker_entry(wid, reg_workers, live_procs, now_ts)
        if act and act.get("kind") == "WORKING":
            kind, sline = "WORKING", act.get("statusLine") or f"Running {DEFAULT_PI_API_MODEL}…"
        elif s["cooledDown"]:
            kind, sline = "IDLE", f"Cooldown ({max(1, int(s['cooldownSec'] // 60))}m) · credits depleted / rate-limited"
        elif act and act.get("kind") in ("DONE", "ERROR"):
            kind, sline = act["kind"], act.get("statusLine") or "Finished"
        else:
            kind, sline = "FREE", f"Ready ($100/mo AI Studio promo · {s['envVar']})"
        llm_workers.append({
            "id": wid, "service": "pi-api-key", "serviceLabel": "pi·API", "lane": "Lane B1",
            "profile": slot, "name": slot, "project": (act or {}).get("project") if kind == "WORKING" else None,
            "kind": kind, "statusLine": sline, "model": (act or {}).get("model") or DEFAULT_PI_API_MODEL,
            "meta": f"{s['envVar']} · ~/.env", "updatedTs": int((act or {}).get("updatedTs") or now_ts),
            "cooledDown": bool(s["cooledDown"]),
        })

    pi_by = {p["profile"]: p for p in pi_res}
    for prof in expected_profiles:
        p = pi_by.get(prof)
        wid = f"pi-oauth:{prof}"
        act = resolve_live_worker_entry(wid, reg_workers, live_procs, now_ts)
        if act and act.get("kind") == "WORKING":
            kind, sline = "WORKING", act.get("statusLine") or f"Running {DEFAULT_PI_OAUTH_MODEL}…"
        elif not p or not p["oauthReady"]:
            kind, sline = "ERROR", "OAuth missing/expired — run login pi-oauth"
        elif p["oauthCooledDown"]:
            kind, sline = "IDLE", f"OAuth cooldown/expired ({max(1, int(p['oauthCooldownSec'] // 60))}m) — re-login if 7d expired"
        elif act and act.get("kind") in ("DONE", "ERROR"):
            kind, sline = act["kind"], act.get("statusLine") or "Finished"
        else:
            kind, sline = "FREE", "Ready ($100/mo × 12m 3P Ultra OAuth)"
        llm_workers.append({
            "id": wid, "service": "pi-oauth", "serviceLabel": "pi·OAuth", "lane": "Lane B1",
            "profile": prof, "name": prof, "project": (act or {}).get("project") if kind == "WORKING" else None,
            "kind": kind, "statusLine": sline, "model": (act or {}).get("model") or DEFAULT_PI_OAUTH_MODEL,
            "meta": (p or {}).get("email") or prof, "updatedTs": int((act or {}).get("updatedTs") or now_ts),
            "cooledDown": bool((p or {}).get("oauthCooledDown")),
        })

    agy_by = {a["profile"]: a for a in agy_res}
    for prof in expected_profiles:
        a = agy_by.get(prof)
        wid = f"agy:{prof}"
        act = resolve_live_worker_entry(wid, reg_workers, live_procs, now_ts)
        wk = (a or {}).get("weeklyRemainingPct")
        wk_txt = f"wk {round(wk)}%" if wk is not None else "signed in"
        if act and act.get("kind") == "WORKING":
            kind, sline = "WORKING", act.get("statusLine") or f"Running {DEFAULT_AGY_MODEL}…"
        elif not a or not a["signedIn"]:
            kind, sline = "ERROR", "Not signed in — run login agy"
        elif act and act.get("kind") in ("DONE", "ERROR"):
            kind, sline = act["kind"], act.get("statusLine") or "Finished"
        elif wk is not None and wk <= 0:
            kind, sline = "IDLE", f"Weekly Gemini quota 0% ({(a or {}).get('weeklyReset') or 'awaiting reset'})"
        else:
            kind, sline = "FREE", f"Ready ({wk_txt} · 1 worker/account)"
        llm_workers.append({
            "id": wid, "service": "agy", "serviceLabel": "agy·CLI", "lane": "Lane B2",
            "profile": prof, "name": prof, "project": (act or {}).get("project") if kind == "WORKING" else None,
            "kind": kind, "statusLine": sline, "model": (act or {}).get("model") or DEFAULT_AGY_MODEL,
            "meta": f"{(a or {}).get('email') or prof} · {wk_txt}", "updatedTs": int((act or {}).get("updatedTs") or now_ts),
            "weeklyRemainingPct": wk,
        })

    compute_workers: list[dict[str, Any]] = []
    colab_activity = load_colab_activity()
    colab_by = {c["profile"]: c for c in colab_res}
    for prof in expected_profiles:
        c = colab_by.get(prof)
        if not c or not c["hasAdc"]:
            compute_workers.append({
                "id": f"colab:{prof}:none", "service": "colab", "serviceLabel": "Colab",
                "profile": prof, "session": None, "name": prof, "project": None, "kind": "ERROR",
                "statusLine": "Colab ADC missing — click Setup Gaps", "shape": "no ADC",
                "balanceUnits": None, "usageRatePerHr": 0.0, "meta": f"0/{DEFAULT_MAX_HM_PER_COLAB_ACCT} hm VMs",
                "updatedTs": now_ts,
            })
            continue
        bal = c.get("balanceUnits")
        bal_str = f"{bal:.1f} CU" if bal is not None else "? CU"
        rate = c.get("usageRatePerHr") or 0.0
        sessions = c.get("sessions") or []
        if sessions:
            for sm in sessions:
                sname = sm["name"]
                wid = f"colab:{prof}:{sname}"
                act = resolve_live_worker_entry(wid, reg_workers, live_procs, now_ts)
                act_rec = colab_activity.get(f"{prof}:{sname}") or {}
                act_pid = act_rec.get("pid")
                act_busy_live = bool(act_rec.get("busy")) and (
                    (bool(act_rec.get("detached")) and (now_ts - float(act_rec.get("lastActiveTs") or 0)) <= 120)
                    or (not act_rec.get("detached") and pid_alive(act_pid if isinstance(act_pid, int) else None))
                )
                act_working_live = (
                    bool(act and act.get("kind") == "WORKING")
                    and ((not (act or {}).get("detached")) or (now_ts - float((act or {}).get("updatedTs") or 0)) <= 120)
                )
                accel = sm.get("accelerator") or "NONE"
                shape = "8-core · 50 GB" + (f" · {accel}" if accel != "NONE" else " high-mem")
                # Trust ONLY live OS process / active PID (never stale sessions.json running=true).
                if act_working_live or act_busy_live:
                    kind = "WORKING"
                    sline = (act or {}).get("statusLine") or act_rec.get("statusLine") or f"Executing on {sname}…"
                elif act and act.get("kind") == "ERROR":
                    kind, sline = "ERROR", act.get("statusLine") or f"Error on {sname} — auto-reaping <=60s"
                else:
                    last_ex = sm.get("lastExecution")
                    kind = "IDLE"
                    sline = f"IDLE BILLING ({rate:.2f} CU/hr) — auto-reaping <=60s ({shape})" + (f" · last run {last_ex}" if last_ex else "")
                compute_workers.append({
                    "id": wid, "service": "colab", "serviceLabel": "Colab", "profile": prof,
                    "session": sname, "name": sname, "project": (act or {}).get("project") if kind == "WORKING" else None,
                    "kind": kind, "statusLine": sline, "shape": shape, "balanceUnits": bal, "usageRatePerHr": rate,
                    "meta": f"{prof} · {bal_str} · {rate:.2f} CU/hr · {c.get('activeVms') or len(sessions)}/{c.get('maxHmVms') or 5} VMs",
                    "updatedTs": int((act or {}).get("updatedTs") or act_rec.get("lastActiveTs") or now_ts),
                })
        else:
            compute_workers.append({
                "id": f"colab:{prof}:off", "service": "colab", "serviceLabel": "Colab", "profile": prof,
                "session": None, "name": f"{prof} (off)", "project": None, "kind": "FREE",
                "statusLine": f"0/{c.get('maxHmVms') or 5} VMs running (0.00 CU/hr · torn down · {bal_str} available)",
                "shape": "off · on-demand only", "balanceUnits": bal, "usageRatePerHr": 0.0,
                "meta": f"{c.get('email') or prof} · {bal_str} · 0 CU/hr", "updatedTs": now_ts,
            })
    return (llm_workers, compute_workers)


def _compute_setup_gaps(
    *,
    web_ultra: list[dict[str, Any]],
    all_emails: list[str],
    expected_profiles: list[str],
    target_ultra_count: int,
    env_api_slots: list[dict[str, Any]],
    total_api_keys_configured: int,
    pi_by: dict[str, dict[str, Any]],
    agy_by: dict[str, dict[str, Any]],
    colab_by: dict[str, dict[str, Any]],
) -> list[dict[str, str]]:
    """Build bidirectional setup-gap recommendations across all 5 resource lanes."""
    gaps: list[dict[str, str]] = []
    script_ref = f"python3 {REPO_ROOT / 'fleet_resources.py'}"
    web_emails = {a["email"] for a in web_ultra if a.get("email")}
    if len(web_ultra) < target_ultra_count:
        missing_web = [e for e in all_emails if e not in web_emails]
        gaps.append({
            "service": "web",
            "reason": (
                f"Chrome Gemini Web UI has {len(web_ultra)} Ultra account(s), but {target_ultra_count} "
                f"accounts are known across CLI/API/Colab profiles"
                + (f" (missing in Chrome: {', '.join(missing_web)})" if missing_web else "")
            ),
            "command": (
                "Open https://gemini.google.com in your attached Chrome window -> click profile avatar -> "
                "Add another account for each missing Ultra login, then re-run: "
                f"python3 {REPO_ROOT / 'gemini_backend.py'} quota"
            ),
        })

    if total_api_keys_configured < target_ultra_count:
        missing_n = target_ultra_count - total_api_keys_configured
        next_idx = len(env_api_slots)
        gaps.append({
            "service": "pi-api-key",
            "reason": (
                f"{total_api_keys_configured}/{target_ultra_count} packed Gemini API keys configured in "
                f"{ENV_FILE} ({missing_n} more Ultra account(s) can unlock another $100/mo free AI Studio "
                "promo credit: sign up on aistudio.google.com, add billing + non-recurring $5, link billing "
                "to a new API key, accept the $100/mo promo offer)"
            ),
            "command": f"Append GOOGLE_GEMINI_API_KEY_{next_idx}=<key> (through _{target_ultra_count - 1}) to {ENV_FILE} (chmod 600 {ENV_FILE})",
        })

    for prof in expected_profiles:
        em = (agy_by.get(prof) or {}).get("email") or (colab_by.get(prof) or {}).get("email") or ""
        em_tag = f" ({em})" if em else ""
        if prof not in pi_by or not pi_by[prof]["oauthReady"]:
            why = (pi_by.get(prof) or {}).get("oauthReason") or "not configured / 7-day OAuth expired"
            gaps.append({
                "service": "pi-oauth",
                "profile": prof,
                "reason": f"pi Google AI Ultra OAuth ($100/mo x 12mo 3P credit) missing/expired for {prof}{em_tag}: {why}",
                "command": f"{script_ref} login pi-oauth {prof}",
            })
        if prof not in agy_by or not agy_by[prof]["signedIn"]:
            gaps.append({
                "service": "agy",
                "profile": prof,
                "reason": f"agy CLI OAuth not signed in for {prof}{em_tag}",
                "command": f"{script_ref} login agy {prof}",
            })
        if prof not in colab_by or not colab_by[prof]["hasAdc"]:
            gaps.append({
                "service": "colab",
                "profile": prof,
                "reason": (
                    f"Colab ADC login missing for {prof}{em_tag} "
                    f"(worth ~{DEFAULT_MAX_HM_PER_COLAB_ACCT}x 8-core/50GB high-mem VMs; "
                    f"ignore gcloud's harmless 'Cannot find a quota project to add to ADC' warning — do NOT run set-quota-project)"
                ),
                "command": f"{script_ref} login colab {prof}",
            })
    return gaps


def run_survey(
    *,
    live_web: bool = True,
    live_agy_quota: bool = True,
    live_colab: bool = True,
    resolve_colab_emails: bool = False,
) -> dict[str, Any]:
    """Run a full cross-account survey across all 5 resource lanes and cache the snapshot."""
    web = probe_web_accounts(live=live_web)
    pi_dirs = list_profile_dirs(PI_PROFILES_DIR)
    agy_dirs = list_profile_dirs(AGY_PROFILES_DIR)
    colab_dirs = list_profile_dirs(COLAB_PROFILES_DIR)

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        pi_res = [f.result() for f in [ex.submit(probe_pi_profile, d) for d in pi_dirs]]
        agy_res = [f.result() for f in [ex.submit(probe_agy_profile, d, live_agy_quota) for d in agy_dirs]]
        colab_res = [f.result() for f in [ex.submit(probe_colab_profile, d, live_colab, resolve_colab_emails) for d in colab_dirs]]

    env_api_slots = read_env_gemini_api_key_slots()
    env_gemini_key = bool(os.environ.get("GEMINI_API_KEY"))
    extra_key_files = (
        sorted(p.stem for p in PI_API_KEYS_DIR.glob("*.key") if p.stat().st_size > 10)
        if PI_API_KEYS_DIR.is_dir()
        else []
    )
    pi_auth_api_profs = [p["profile"] for p in pi_res if p["apiReady"]]
    total_api_keys_configured = len(env_api_slots) + len(
        [p for p in pi_auth_api_profs if f"api{re.sub(r'[^0-9]', '', p)}" not in {s["slot"] for s in env_api_slots}]
    )

    web_ultra = [a for a in web.get("accounts", []) if a.get("isUltra")]
    all_emails: list[str] = []
    for src in (
        [a.get("email") for a in web_ultra],
        [a.get("email") for a in agy_res if a.get("signedIn")],
        [a.get("email") for a in colab_res if a.get("hasAdc")],
        [a.get("email") for a in pi_res if a.get("oauthReady")],
    ):
        for em in src:
            if em and em not in all_emails:
                all_emails.append(em)

    all_profile_names = sorted(
        {p["profile"] for p in pi_res} | {a["profile"] for a in agy_res} | {c["profile"] for c in colab_res},
        key=profile_sort_key,
    )
    target_ultra_count = max(
        len(web_ultra),
        len(all_emails),
        len(all_profile_names),
        total_api_keys_configured,
        sum(1 for p in pi_res if p["oauthReady"]),
        sum(1 for a in agy_res if a["signedIn"]),
        sum(1 for c in colab_res if c["hasAdc"]),
    )
    expected_profiles = list(all_profile_names)
    idx = 0
    while len(expected_profiles) < target_ultra_count:
        cand = f"gemini{idx}"
        if cand not in expected_profiles:
            expected_profiles.append(cand)
        idx += 1
    expected_profiles.sort(key=profile_sort_key)

    pi_by = {p["profile"]: p for p in pi_res}
    agy_by = {a["profile"]: a for a in agy_res}
    colab_by = {c["profile"]: c for c in colab_res}

    setup_gaps = _compute_setup_gaps(
        web_ultra=web_ultra,
        all_emails=all_emails,
        expected_profiles=expected_profiles,
        target_ultra_count=target_ultra_count,
        env_api_slots=env_api_slots,
        total_api_keys_configured=total_api_keys_configured,
        pi_by=pi_by,
        agy_by=agy_by,
        colab_by=colab_by,
    )

    ready_pi_api = [s["slot"] for s in env_api_slots if s["ready"] and not s["cooledDown"]]
    for p in pi_res:
        if p["apiReady"] and not p["apiCooledDown"] and p["profile"] not in ready_pi_api:
            ready_pi_api.append(p["profile"])
    ready_pi_oauth = [p["profile"] for p in pi_res if p["oauthReady"] and not p["oauthCooledDown"]]
    ready_agy = [a["profile"] for a in agy_res if a["hasGeminiQuota"]]
    ready_colab = [c["profile"] for c in colab_res if c["hasAdc"] and not c.get("liveErr")]
    total_cu = sum(c["balanceUnits"] or 0.0 for c in colab_res if c["hasAdc"])

    now_ts = int(time.time())
    llm_workers, compute_workers = _build_worker_boxes(
        expected_profiles=expected_profiles,
        env_api_slots=env_api_slots,
        pi_res=pi_res,
        agy_res=agy_res,
        colab_res=colab_res,
        now_ts=now_ts,
    )

    report = {
        "ts": now_ts,
        "targetUltraCount": target_ultra_count,
        "expectedProfiles": expected_profiles,
        "web": web,
        "pi": pi_res,
        "piApiEnvSlots": env_api_slots,
        "envGeminiApiKey": env_gemini_key,
        "extraApiKeyFiles": extra_key_files,
        "agy": agy_res,
        "colab": colab_res,
        "llmWorkers": llm_workers,
        "computeWorkers": compute_workers,
        "prioritySummary": {
            "tier1_webUiMaxSlots": len(web_ultra) * MAX_WORKERS_PER_ACCOUNT,
            "tier1_webUltraAccounts": len(web_ultra),
            "tier2a_piApiKeyReady": ready_pi_api,
            "tier2b_piOAuthReady": ready_pi_oauth,
            "tier3_agyQuotaReady": ready_agy,
            "colabReaper": colab_reaper_status(),
            "tier3_agyAllowedNow": len(ready_pi_api) == 0 and len(ready_pi_oauth) == 0 and not env_gemini_key,
            "colabReadyAccounts": ready_colab,
            "colabMaxHighMemVms": len(ready_colab) * DEFAULT_MAX_HM_PER_COLAB_ACCT,
            "colabTotalComputeUnits": round(total_cu, 2),
        },
        "setupGaps": setup_gaps,
    }
    try:
        atomic_write_json(RESOURCES_STATE_FILE, report)
    except Exception:
        pass
    return report


def print_survey_human(rep: dict[str, Any]) -> None:
    """Print a concise, human-readable multi-resource survey and setup-gap summary."""
    ps = rep["prioritySummary"]
    print("=== MULTI-RESOURCE FLEET STARTUP SURVEY ===")
    print(f"Discovered Ultra account target: {rep['targetUltraCount']} ({', '.join(rep['expectedProfiles'])})\n")

    web = rep["web"]
    print(f"[Lane A — ALWAYS ON] Gemini Web UI (source={web['source']}):")
    if web.get("error"):
        print(f"  note: {web['error']}")
    for a in web.get("accounts", []):
        em = a.get("email") or "(email cached)"
        q = (
            f" 5h={a.get('pct5h')}% wk={a.get('pctWeekly')}%"
            if (a.get("pct5h") is not None or a.get("pctWeekly") is not None)
            else (f" tracked={a.get('trackedWorkers')}" if a.get("trackedWorkers") is not None else "")
        )
        print(f"  u/{a['acct']}: {a['plan']} | {em} | max_workers={a['maxWorkers']}{q}")
    print(f"  => Max concurrent Web UI slots: {ps['tier1_webUiMaxSlots']} across {ps['tier1_webUltraAccounts']} Ultra account(s)\n")

    print("[Lane B1 — IN PARALLEL WITH WEB UI] pi CLI (Gemini API Key + 3P Ultra OAuth AT THE SAME TIME):")
    api_slots = rep.get("piApiEnvSlots", [])
    print(f"  Packed ~/.env API keys ($100/mo AI Studio promo each): {len(api_slots)}/{rep['targetUltraCount']}")
    for s in api_slots:
        st = f"COOLDOWN({s['cooldownSec']}s)" if s["cooledDown"] else "READY"
        print(f"    {s['slot']:8s} ({s['envVar']}): {st}")
    print("  pi 3P Ultra OAuth profiles ($100/mo x 12mo separate from Web UI & agy):")
    for p in rep["pi"]:
        oauth_s = f"COOLDOWN({p['oauthCooldownSec']}s)" if p["oauthCooledDown"] else ("READY" if p["oauthReady"] else f"MISSING({p['oauthReason']})")
        print(f"    {p['profile']:8s}: pi-oauth={oauth_s}")
    print()

    print("[Lane B2 — IN PARALLEL WITH WEB UI AFTER B1 EXHAUSTED] agy CLI (1 Worker Per Account):")
    for a in rep["agy"]:
        if not a["signedIn"]:
            print(f"  {a['profile']:8s}: NOT_SIGNED_IN ({a.get('statusErr')})")
        else:
            wk = "?" if a["weeklyRemainingPct"] is None else f"{a['weeklyRemainingPct']}%"
            fh = "disabled/?" if a["fiveHourRemainingPct"] is None else f"{a['fiveHourRemainingPct']}%"
            rst = f" reset={a['weeklyReset']}" if a.get("weeklyReset") else ""
            print(f"  {a['profile']:8s}: {a['email'] or '?':30s} | Gemini wk={wk:>6s} 5h={fh:>10s}{rst}")
    print(f"  => agy fallback currently permitted: {ps['tier3_agyAllowedNow']} (ready w/ quota: {ps['tier3_agyQuotaReady']})\n")

    print("[Offload Compute — NON-PMU ONLY, ZERO STANDBY] Multi-Account Colab High-Mem Farm:")
    reaper = ps.get("colabReaper") or {}
    print(f"  Auto-reaper timer: {'RUNNING (pid=' + str(reaper.get('pid')) + ', idle=' + str(reaper.get('idleSecs')) + 's)' if reaper.get('running') else 'STOPPED'}")
    for c in rep["colab"]:
        if not c["hasAdc"]:
            print(f"  {c['profile']:8s}: NO_ADC")
        elif c.get("liveErr"):
            print(f"  {c['profile']:8s}: ADC_OK (live check err: {c['liveErr']})")
        else:
            bal = "?" if c["balanceUnits"] is None else f"{c['balanceUnits']:.1f} CU"
            act = "?" if c["activeVms"] is None else f"{c['activeVms']}/{c['maxHmVms']} VMs"
            em = f" ({c['email']})" if c.get("email") else ""
            print(f"  {c['profile']:8s}: {bal:>11s} | active={act} | rate={c['usageRatePerHr']}/hr{em}")
    print(f"  => Ready Colab accounts: {len(ps['colabReadyAccounts'])} (up to {ps['colabMaxHighMemVms']} high-mem VMs, {ps['colabTotalComputeUnits']} total CU)\n")

    gaps = rep["setupGaps"]
    if not gaps:
        print("ALL ACCOUNTS FULLY CONFIGURED ACROSS ALL 5 RESOURCES.")
    else:
        print(f"=== SETUP GAPS DETECTED ({len(gaps)} action(s) available) ===")
        by_svc: dict[str, list[dict[str, str]]] = {}
        for g in gaps:
            by_svc.setdefault(g["service"], []).append(g)
        for svc, items in by_svc.items():
            print(f"\n[{svc}] ({len(items)} missing/expired):")
            for it in items:
                print(f"  - {it['reason']}")
                print(f"    Run: {it['command']}")
