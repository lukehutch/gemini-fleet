"""Injector & CLI controller for the Single-Tab Gemini Fleet Control Panel (``gemini_fleet_panel.js``)."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from typing import Any

from ..browser import ab_eval, ab_tab_list, ab_tab_pin, ab_tab_select
from ..config import (
    BROWSER_SESSION,
    PANEL_BUNDLE_FILE,
    PANEL_SYNC_CHANNEL,
    REPO_ROOT,
    RESOURCES_STATE_FILE,
    ROSTER_FILE,
    SESSIONS_FILE,
    STATE_FILE,
    read_json,
)

_KIND_MAP = {
    "LIVE": "WORKING",
    "DONE_ACKED": "IDLE",
    "DONE_WAIT": "IDLE",
    "DONE_APPROVAL": "APPROVAL",
    "DONE_RESUME": "RESUME",
}


def collect_seed_resources(force_refresh: bool = False, max_age_sec: int = 300) -> dict[str, Any] | None:
    """Load the latest multi-resource survey snapshot, refreshing via ``fleet_resources.py`` if stale."""
    need_refresh = force_refresh or not RESOURCES_STATE_FILE.exists()
    if not need_refresh:
        try:
            need_refresh = (time.time() - RESOURCES_STATE_FILE.stat().st_mtime) > max_age_sec
        except Exception:
            need_refresh = True
    if need_refresh:
        fr_py = REPO_ROOT / "fleet_resources.py"
        if fr_py.is_file():
            try:
                subprocess.run(
                    [sys.executable, str(fr_py), "survey", "--skip-web", "--json"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=35,
                    check=False,
                )
            except Exception:
                pass
    data = read_json(RESOURCES_STATE_FILE, None)
    return data if isinstance(data, dict) else None


def collect_seed_sessions() -> list[dict[str, Any]]:
    """Build hydrated initial session rows from ``SESSIONS_FILE``, ``STATE_FILE``, and ``ROSTER_FILE``."""
    acked_map: dict[str, str] = {}
    conv_state: dict[str, dict[str, Any]] = {}
    st = read_json(STATE_FILE, None)
    if isinstance(st, dict):
        for k, v in (st.get("acked") or {}).items():
            if isinstance(v, dict) and v.get("respId"):
                acked_map[k] = str(v["respId"])
        for k, v in (st.get("convs") or {}).items():
            if isinstance(v, dict):
                conv_state[k] = v

    def build_entry(acct: int, cid: str | None, name: str, project: str | None = None) -> dict[str, Any]:
        if not cid:
            return {
                "acct": acct, "convId": None, "name": name, "project": None,
                "kind": "FREE", "candState": None, "respId": None, "stepCount": 0,
                "lastStep": "", "lastChangeTs": None, "firstSeenTs": None,
                "lastPollTs": None, "ackedRespId": None,
            }
        key = f"{acct}:{cid}"
        cs = conv_state.get(key, {})
        raw_k = str(cs.get("kind") or "")
        return {
            "acct": acct, "convId": cid, "name": name,
            "project": project or cs.get("project") or None,
            "kind": _KIND_MAP.get(raw_k, raw_k or "UNKNOWN"),
            "candState": cs.get("candState"),
            "respId": cs.get("respId"),
            "promptHead": str(cs.get("promptHead") or "")[:200],
            "stepCount": cs.get("stepCount", 0),
            "lastStep": cs.get("lastStep", ""),
            "steps": list(cs.get("steps") or []),
            "respTail": str(cs.get("respTail") or "")[:240],
            "respFull": str(cs.get("respFull") or "")[-10000:],
            "dlUrls": list(cs.get("dlUrls") or []),
            "zipNames": list(cs.get("zipNames") or [])[:6],
            "lastChangeTs": cs.get("lastChangeTs"),
            "firstSeenTs": cs.get("firstSeenTs"),
            "lastPollTs": cs.get("lastPollTs"),
            "ackedRespId": acked_map.get(key),
            "history": list(cs.get("history") or []),
        }

    by_slot: dict[tuple[int, str], dict[str, Any]] = {}
    seen_cids: set[tuple[int, str]] = set()
    extra = read_json(SESSIONS_FILE, None)
    if isinstance(extra, dict):
        for entry in extra.get("sessions", []):
            acct = int(entry["acct"])
            raw_cid = entry.get("convId")
            cid = str(raw_cid).replace("c_", "", 1) if raw_cid else None
            name = str(entry.get("name") or (f"u{acct}_{cid[:6]}" if cid else f"u{acct}_slot"))
            proj = str(entry["project"]) if cid and entry.get("project") else None
            by_slot[(acct, name)] = build_entry(acct, cid, name, project=proj)
            if cid:
                seen_cids.add((acct, cid))

    roster = read_json(ROSTER_FILE, None)
    if isinstance(roster, dict):
        for entry in roster.get("tabs", []):
            m = re.match(r"^https://gemini\.google\.com/u/(\d+)/app/([0-9a-f]+)", str(entry.get("url") or ""))
            if m:
                acct, cid = int(m.group(1)), m.group(2)
                name = str(entry.get("name") or f"u{acct}_{cid[:6]}")
                if (acct, cid) not in seen_cids and (acct, name) not in by_slot:
                    by_slot[(acct, name)] = build_entry(acct, cid, name, project=entry.get("project"))
                    seen_cids.add((acct, cid))
    return sorted(by_slot.values(), key=lambda x: (x["acct"], x["name"]))


def refresh_all_worker_statuses() -> dict[str, Any]:
    """Poll live status of ALL active tracked Web UI workers without acking/dropping pending downloads."""
    from ..backend.rpc import backend_scan
    from ..backend.state import load_tracked_conversations
    from ..backend.watcher import classify_and_update_state

    items = load_tracked_conversations(project=None, include_free=False)
    if not items:
        return {"ok": True, "scanned": 0, "pendingDownloads": []}
    raw = backend_scan(items, spacing_ms=120)
    enriched = classify_and_update_state(raw)
    pending_downloads = [
        {
            "name": str(r.get("name") or ""),
            "project": r.get("project"),
            "acct": int(r["acct"]),
            "convId": str(r.get("convId") or ""),
            "respId": r.get("respId"),
            "zipNames": list(r.get("zipNames") or [])[:6],
            "dlUrls": list(r.get("dlUrls") or []),
        }
        for r in enriched
        if r.get("kind") == "DONE+DL" and not r.get("isAcked") and r.get("dlUrls")
    ]
    return {"ok": True, "scanned": len(enriched), "pendingDownloads": pending_downloads}


def cmd_inject(args: argparse.Namespace) -> int:
    if not PANEL_BUNDLE_FILE.exists():
        print(f"Missing panel bundle: {PANEL_BUNDLE_FILE}", file=sys.stderr)
        return 1
    src = PANEL_BUNDLE_FILE.read_text(encoding="utf-8")

    prev_tab_idx: str | None = None
    if args.target_url:
        tabs = ab_tab_list(args.session)
        for i, t in enumerate(tabs):
            if t.get("active"):
                prev_tab_idx = str(t.get("tabId") or t.get("targetId") or i)
                break
        want = args.target_url
        matched_sel: str | None = None
        for i, t in enumerate(tabs):
            u = str(t.get("url") or "")
            if want.startswith("exact:"):
                if u.rstrip("/") == want[len("exact:"):].rstrip("/"):
                    matched_sel = str(t.get("tabId") or t.get("targetId") or i)
                    break
            elif want in u:
                matched_sel = str(t.get("tabId") or t.get("targetId") or i)
                break
        if not matched_sel:
            print(f"No tab matching {want!r} found among {len(tabs)} tabs.", file=sys.stderr)
            return 2
        ab_tab_pin(matched_sel, args.session)
        time.sleep(0.5)

    try:
        chk = ab_eval(
            "JSON.stringify({ origin: location.origin, href: location.href, ready: document.readyState })",
            session=args.session, use_stdin=True, timeout=30, retries=0,
        )
        if not isinstance(chk, dict) or chk.get("origin") != "https://gemini.google.com":
            print(f"Refusing to inject: attached tab is not on https://gemini.google.com ({chk})", file=sys.stderr)
            return 2

        if not args.target_url:
            # Stickily pin and keep-live the current Gemini hub tab so user browsing
            # in other tabs never causes agent-browser to drift off the panel tab.
            for t in ab_tab_list(args.session):
                if t.get("active"):
                    cur_ref = str(t.get("targetId") or t.get("tabId") or "").strip()
                    if cur_ref:
                        try:
                            ab_tab_pin(cur_ref, args.session)
                        except Exception:
                            pass
                    break

        refresh_summary: dict[str, Any] | None = None
        if not getattr(args, "no_refresh_statuses", False):
            try:
                refresh_summary = refresh_all_worker_statuses()
            except Exception as exc:
                refresh_summary = {"ok": False, "error": str(exc), "scanned": 0, "pendingDownloads": []}

        should_seed = bool(args.seed or not getattr(args, "no_refresh_statuses", False))
        if should_seed:
            seed = collect_seed_sessions()
            just_scanned_ms = int(time.time() * 1000) if (refresh_summary and refresh_summary.get("ok") and refresh_summary.get("scanned", 0) > 0) else 0
            ab_eval(
                f"(() => {{ window.__ZED_FLEET_SEED__ = {json.dumps(seed)}; "
                f"window.__ZED_FLEET_JUST_SCANNED__ = {just_scanned_ms}; return {len(seed)}; }})()",
                session=args.session, use_stdin=True, timeout=30, retries=0,
            )
            resources = collect_seed_resources(
                force_refresh=bool(args.refresh_resources or not getattr(args, "no_refresh_statuses", False)),
            )
            if resources:
                ab_eval(
                    f"(() => {{ window.__ZED_FLEET_RESOURCES__ = {json.dumps(resources)}; return 1; }})()",
                    session=args.session, use_stdin=True, timeout=30, retries=0,
                )

        ab_eval(src, session=args.session, use_stdin=True, timeout=30, retries=0)
        if args.wait_secs > 0:
            time.sleep(args.wait_secs)
        st = ab_eval(
            "JSON.stringify(window.__ZED_FLEET_PANEL__?.getState?.() || null)",
            session=args.session, use_stdin=True, timeout=30, retries=0,
        )
        out: dict[str, Any] = {"ok": True, "injectedOn": chk.get("href"), "panelState": st}
        if refresh_summary is not None:
            out["statusRefresh"] = {
                "ok": bool(refresh_summary.get("ok")),
                "scanned": int(refresh_summary.get("scanned") or 0),
                "pendingDownloadsCount": len(refresh_summary.get("pendingDownloads") or []),
                "pendingDownloads": refresh_summary.get("pendingDownloads") or [],
            }
            if refresh_summary.get("error"):
                out["statusRefresh"]["error"] = refresh_summary["error"]
        print(json.dumps(out, indent=2))
        return 0
    finally:
        if args.restore_tab and prev_tab_idx is not None:
            try:
                ab_tab_select(prev_tab_idx, args.session)
            except Exception:
                pass


def cmd_status(args: argparse.Namespace) -> int:
    st = ab_eval(
        "JSON.stringify(window.__ZED_FLEET_PANEL__?.getState?.() || { installed: false })",
        session=args.session, use_stdin=True, timeout=30, retries=0,
    )
    print(json.dumps(st, indent=2))
    return 0


def cmd_seed(args: argparse.Namespace) -> int:
    seed = collect_seed_sessions()
    res = ab_eval(
        f"JSON.stringify(window.__ZED_FLEET_PANEL__?.seedSessions?.({json.dumps(seed)}) || {{ ok: false }})",
        session=args.session, use_stdin=True, timeout=30, retries=0,
    )
    print(json.dumps(res, indent=2))
    return 0


def cmd_sync_resources(args: argparse.Namespace) -> int:
    resources = collect_seed_resources(force_refresh=args.refresh)
    if not resources:
        print(json.dumps({"ok": False, "error": "no resources snapshot available"}))
        return 1
    js = (
        f"(() => {{ const res = {json.dumps(resources)}; "
        f"try {{ const ch = new BroadcastChannel({json.dumps(PANEL_SYNC_CHANNEL)}); "
        "ch.postMessage({ type: 'RESOURCES_UPDATE', resources: res }); ch.close(); } catch (_) {} "
        "return JSON.stringify(window.__ZED_FLEET_PANEL__?.updateResources?.(res) || { ok: true, broadcastOnly: true }); })()"
    )
    res = ab_eval(js, session=args.session, use_stdin=True, timeout=30, retries=0)
    print(json.dumps(res, indent=2))
    return 0


def cmd_eject(args: argparse.Namespace) -> int:
    ab_eval(
        "(() => { window.__ZED_FLEET_PANEL__?.destroy?.(); location.reload(); return 'reloading'; })()",
        session=args.session, use_stdin=True, timeout=30, retries=0,
    )
    print(json.dumps({"ok": True, "action": "reloading_native_gemini_ui"}))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Single-Tab Gemini Fleet Control Panel injector & CLI")
    p.add_argument("--session", default=BROWSER_SESSION, help="agent-browser session attached to gemini.google.com")
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("inject", help="Unwire Gemini UI and mount the Fleet Control Panel")
    pi.add_argument("--seed", action="store_true")
    pi.add_argument("--refresh-resources", action="store_true")
    pi.add_argument("--no-refresh-statuses", action="store_true", help="Skip live backend status scan of all tracked workers on install")
    pi.add_argument("--target-url", default="")
    pi.add_argument("--restore-tab", action="store_true")
    pi.add_argument("--wait-secs", type=float, default=5.0)
    pi.set_defaults(func=cmd_inject)

    ps = sub.add_parser("status", help="Read live state from the mounted Fleet Control Panel")
    ps.set_defaults(func=cmd_status)

    pd = sub.add_parser("seed", help="Push local tracked session roster into an already-mounted panel")
    pd.set_defaults(func=cmd_seed)

    pr = sub.add_parser("sync-resources", help="Push fresh pi/agy/Colab resource telemetry into the mounted panel")
    pr.add_argument("--refresh", action="store_true")
    pr.set_defaults(func=cmd_sync_resources)

    pe = sub.add_parser("eject", help="Destroy the panel and reload native Gemini Web UI")
    pe.set_defaults(func=cmd_eject)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))
