"""Direct same-origin Gemini Web RPCs: scan, quota discovery, download, abort, release & audit."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import pathlib
import re
import time
import urllib.parse
from typing import Any

from ..browser import ab_eval, broadcast_panel_sync, check_hub_and_sorry_gate
from ..config import PANEL_SYNC_CHANNEL, ROSTER_FILE, atomic_write_json, read_json, sanitize_project_name, state_lock
from ..js_snippets import ACCOUNT_CTX_HELPER_JS, GQL_HELPER_JS, SCOTTY_UPLOAD_HELPER_JS
from .state import (
    assert_project_ownership,
    load_sessions_raw,
    load_state,
    load_tracked_conversations,
    mark_acked,
    record_conv_action,
    save_sessions_raw,
    save_state,
)


def backend_scan(items: list[dict[str, Any]] | None = None, spacing_ms: int = 1200) -> list[dict[str, Any]]:
    """Poll authoritative backend turn state (``hNvQHb``) in parallel per-account paced chunks."""
    if items is None:
        items = load_tracked_conversations()
    items = [it for it in items if it.get("convId")]
    if not items:
        return []
    gate = check_hub_and_sorry_gate()
    if not gate.get("ok"):
        raise RuntimeError(f"HUB_GATE_BLOCKED: {json.dumps(gate)}")

    by_acct: dict[int, list[dict[str, Any]]] = {}
    for it in items:
        by_acct.setdefault(int(it["acct"]), []).append(it)
    accts_sorted = sorted(by_acct.keys())
    max_per_acct_chunk = max(1, min(6, int(12000 // max(spacing_ms, 250))))
    max_acct_len = max((len(v) for v in by_acct.values()), default=0)
    all_results: list[dict[str, Any]] = []

    for chunk_start in range(0, max_acct_len, max_per_acct_chunk):
        chunk_by_acct = {
            str(a): by_acct[a][chunk_start : chunk_start + max_per_acct_chunk]
            for a in accts_sorted
            if chunk_start < len(by_acct[a])
        }
        if not chunk_by_acct:
            continue
        js = f"""(async () => {{
{ACCOUNT_CTX_HELPER_JS}
  const byAcct = {json.dumps(chunk_by_acct)};
  const scanOneAcct = async (list) => {{
    const out = [];
    for (let i = 0; i < list.length; i++) {{
      const item = list[i];
      try {{
        const r = await batchRpc(item.acct, 'hNvQHb', [`c_${{item.convId}}`, 1, null, 1, [0], [4], null, 1], `/u/${{item.acct}}/app/${{item.convId}}`);
        const t = r.parsed?.[0]?.[0];
        if (!t) {{
          out.push({{ ...item, status: r.status, err: r.err || 'no_turn' }});
        }} else {{
          const cand = t?.[3]?.[0]?.[0];
          const respText = cand?.[1]?.[0] || '';
          const promptHead = String(t?.[2]?.[0]?.[0] || '').slice(0, 160);
          const rawSteps = Array.isArray(cand?.[37]?.[1]) ? cand[37][1] : [];
          const steps = rawSteps.map((st, idx) => ({{
            idx: idx + 1,
            title: String(st?.[6] || st?.[0]?.[0] || '').trim(),
          }}));
          const stepCount = steps.length;
          const lastStep = stepCount > 0 ? steps[stepCount - 1].title : '';
          const rawTurn = JSON.stringify(t);
          const rawResp = JSON.stringify(t?.[3] ?? '');
          const dlUrls = [...new Set(rawResp.match(/https:\\/\\/contribution\\.usercontent\\.google\\.com\\/download[^"\\\\]+/g) || [])]
            .map(u => u.replace(/\\\\u003d/g, '=').replace(/\\\\u0026/g, '&'));
          const zipNames = [...new Set(rawResp.match(/[A-Za-z0-9._-]+\\.zip/g) || [])].filter(z => !z.startsWith('u003d'));
          const hasApprovalCard = /remyConfirmationCard|action_card_content|hand\\s+off\\s+tasks\\s+to\\s+gemini|are\\s+you\\s+sure\\s+you\\s+want\\s+to\\s+proceed/i.test(rawTurn);
          const isFailedTurn = /responseFailed|something\\s+went\\s+wrong|try\\s+again\\s+later|can['’]?t\\s+respond\\s+right\\s+now|resource\\s+has\\s+been\\s+exhausted/i.test(rawTurn);
          const tsSec = Array.isArray(t?.[4]) ? t[4][0] : null;
          out.push({{
            name: item.name,
            acct: item.acct,
            convId: item.convId,
            project: item.project || null,
            promptHead,
            status: r.status,
            respId: t?.[0]?.[1] || null,
            candId: cand?.[0] || null,
            candState: cand?.[8] || null,
            tsSec,
            respLen: respText.length,
            stepCount,
            lastStep: lastStep.slice(0, 120),
            steps,
            respTail: respText.slice(-500).replace(/\\s+/g, ' '),
            respFull: respText.slice(-10000),
            dlUrls,
            zipNames: zipNames.slice(0, 6),
            hasApprovalCard,
            isFailedTurn,
          }});
        }}
      }} catch (e) {{
        out.push({{ ...item, err: String(e) }});
      }}
      if (i + 1 < list.length) await new Promise(res => setTimeout(res, {int(spacing_ms)}));
    }}
    return out;
  }};
  const batches = await Promise.all(Object.values(byAcct).map(scanOneAcct));
  return JSON.stringify(batches.flat());
}})()"""
        data = ab_eval(js, timeout=60)
        if not isinstance(data, list):
            raise RuntimeError(f"Unexpected backend_scan chunk output: {str(data)[:200]}")
        sorry_hits = [
            r for r in data
            if "SORRY_REDIRECT" in str(r.get("err") or "")
            or "HTTP_429" in str(r.get("err") or "")
            or "HTTP_503" in str(r.get("err") or "")
            or r.get("status") in (429, 503)
        ]
        if sorry_hits:
            raise RuntimeError(f"HUB_GATE_BLOCKED: {json.dumps({'blocked': 'sorry_429_or_503_mid_scan', 'sample': sorry_hits[0]})}")
        fetch_errs = sum(1 for r in data if "Failed to fetch" in str(r.get("err") or ""))
        all_results.extend(data)
        if fetch_errs >= max(2, len(data) // 2):
            recheck = check_hub_and_sorry_gate(wait_reload_secs=5.0)
            if not recheck.get("ok"):
                raise RuntimeError(f"HUB_GATE_BLOCKED: {json.dumps(recheck)}")
        if chunk_start + max_per_acct_chunk < max_acct_len:
            time.sleep(max(0.15, spacing_ms / 1000.0))

    all_results.sort(key=lambda r: str(r.get("name") or ""))
    return all_results


def backend_download(target: dict[str, Any], dest_dir: str, ack: bool = False) -> dict[str, Any]:
    """Fetch a worker's latest deliverable archive directly with ``&authuser=<K>`` (zero popups)."""
    scan = backend_scan([target], spacing_ms=50)
    if not scan or not scan[0].get("dlUrls"):
        return {"ok": False, "error": "no_download_url", "scan": scan[0] if scan else None}
    rec = scan[0]
    acct = rec["acct"]
    dl_url = rec["dlUrls"][-1]
    if "authuser=" not in dl_url:
        dl_url += ("&" if "?" in dl_url else "?") + f"authuser={acct}"
    fallback_name = rec["zipNames"][0] if rec.get("zipNames") else f"{rec['name']}.zip"
    js = f"""(async () => {{
      const resp = await fetch({json.dumps(dl_url)}, {{ credentials: 'include' }});
      if (!resp.ok) return JSON.stringify({{ ok: false, status: resp.status }});
      const cd = resp.headers.get('content-disposition') || '';
      const buf = new Uint8Array(await resp.arrayBuffer());
      let bin = '';
      for (let i = 0; i < buf.length; i += 0x8000) {{
        bin += String.fromCharCode(...buf.subarray(i, i + 0x8000));
      }}
      return JSON.stringify({{ ok: true, status: resp.status, bytes: buf.length, cd, b64: btoa(bin) }});
    }})()"""
    res = ab_eval(js, timeout=90)
    if not isinstance(res, dict) or not res.get("ok"):
        return {"ok": False, "error": res, "acct": acct, "name": rec["name"]}
    raw_bytes = base64.b64decode(res["b64"])
    m = re.search(r'filename="?([^";]+)"?', str(res.get("cd") or ""))
    mq = re.search(r"[?&]filename=([^&]+)", dl_url)
    if m:
        fname = os.path.basename(m.group(1))
    elif mq:
        fname = os.path.basename(urllib.parse.unquote(mq.group(1)))
    else:
        fname = os.path.basename(fallback_name)
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, fname)
    with open(dest, "wb") as f:
        f.write(raw_bytes)
    dl_ev = record_conv_action(
        rec["acct"],
        rec["convId"],
        "downloaded",
        f"Downloaded {fname} ({len(raw_bytes):,} bytes)",
        actor="watcher" if not ack else "cli",
        detail=dest,
        name=rec["name"],
        project=rec.get("project"),
        meta={"file": fname, "bytes": len(raw_bytes), "respId": rec.get("respId")},
        broadcast=True,
    )
    if ack and rec.get("respId"):
        mark_acked(rec["acct"], rec["convId"], rec["respId"], rec["name"])
    elif rec.get("respId"):
        broadcast_panel_sync({
            "type": "ACK",
            "acct": rec["acct"],
            "convId": rec["convId"],
            "respId": rec["respId"],
            "name": rec["name"],
        })
    return {
        "ok": True,
        "name": rec["name"],
        "acct": acct,
        "respId": rec.get("respId"),
        "dest": dest,
        "bytes": len(raw_bytes),
        "historyEvent": dl_ev,
    }


def backend_abort(
    target: dict[str, Any],
    resp_id: str | None = None,
    verify: bool = True,
    *,
    actor: str = "cli",
    action: str = "manual_abort",
    reason: str = "",
) -> dict[str, Any]:
    """Abort a wedged/running turn directly via ``NkpXw`` (``[1] -> [2]``)."""
    if not resp_id:
        scan = backend_scan([target], spacing_ms=50)
        if not scan or not scan[0].get("respId"):
            return {"ok": False, "error": "missing_resp_id", "scan": scan[0] if scan else None}
        resp_id = scan[0]["respId"]
    acct = target["acct"]
    cid = target["convId"]
    js = f"""(async () => {{
{ACCOUNT_CTX_HELPER_JS}
  const ab = await batchRpc({acct}, 'NkpXw', [[`c_{cid}`, {json.dumps(resp_id)}], [""]], `/u/{acct}/app/{cid}`);
  return JSON.stringify({{ ok: ab.status === 200, abortStatus: ab.status, respId: {json.dumps(resp_id)} }});
}})()"""
    try:
        res = ab_eval(js, timeout=22, retries=0)
    except Exception as exc:
        return {"ok": False, "error": str(exc), "respId": resp_id}
    if not isinstance(res, dict):
        return {"ok": False, "raw": res}
    if res.get("ok"):
        res["historyEvent"] = record_conv_action(
            acct,
            cid,
            action,
            reason or f"Aborted turn {resp_id} via NkpXw",
            actor=actor,
            name=str(target.get("name") or ""),
            project=target.get("project"),
            meta={"respId": resp_id},
            broadcast=True,
        )
    if verify and res.get("ok"):
        time.sleep(1.5)
        try:
            ck_js = f"""(async () => {{
{ACCOUNT_CTX_HELPER_JS}
  const ck = await batchRpc({acct}, 'hNvQHb', [`c_{cid}`, 1, null, 1, [0], [4], null, 1], `/u/{acct}/app/{cid}`);
  const t = ck.parsed?.[0]?.[0];
  const cand = t?.[3]?.[0]?.[0];
  return JSON.stringify({{ status: ck.status, respId: t?.[0]?.[1] || null, candState: cand?.[8] || null }});
}})()"""
            res["after"] = ab_eval(ck_js, timeout=22, retries=0)
        except Exception as exc:
            res["after"] = {"error": str(exc)}
    return res


def backend_delete_conversation(acct: int, conv_id: str) -> dict[str, Any]:
    """Delete a conversation remotely via ``useDeleteConversationMutation``."""
    cid = str(conv_id).replace("c_", "", 1)
    js = f"""(async () => {{
{GQL_HELPER_JS}
  const res = await gqlExecuteQuery({int(acct)}, 'useDeleteConversationMutation', {{
    request: {{ conversationId: 'c_' + {json.dumps(cid)} }},
  }});
  const present = !!res?.body?.data?.deleteConversation?._isPresent;
  return JSON.stringify({{ ok: !!(res?.ok && (present || !res?.body?.errors)), status: res?.status, present, errors: res?.body?.errors || null }});
}})()"""
    try:
        res = ab_eval(js, timeout=25, retries=1)
        return res if isinstance(res, dict) else {"ok": False, "raw": res}
    except Exception as exc:
        return {"ok": False, "err": str(exc)}


def backend_release_workers(
    targets: list[dict[str, Any]],
    *,
    project: str | None = None,
    delete_remote: bool = True,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Close/delete finished sessions and return slots to the unnamed ``FREE`` pool."""
    proj = sanitize_project_name(project)
    results: list[dict[str, Any]] = []
    for tgt in targets:
        acct = int(tgt["acct"])
        name = str(tgt["name"])
        cid = tgt.get("convId")
        try:
            assert_project_ownership(tgt, proj, allow_claim_unnamed=True, force=force)
        except Exception as exc:
            results.append({"name": name, "acct": acct, "ok": False, "error": str(exc)})
            continue

        abort_res = None
        del_res = None
        if cid and delete_remote:
            try:
                pre = backend_scan([tgt], spacing_ms=50)
                if pre and pre[0].get("candState") == [1]:
                    abort_res = backend_abort(tgt, resp_id=pre[0].get("respId"), verify=False)
                    time.sleep(0.4)
            except Exception:
                pass
            del_res = backend_delete_conversation(acct, cid)

        with state_lock():
            entries = load_sessions_raw()
            found = False
            for e in entries:
                if int(e["acct"]) == acct and (e["name"] == name or (cid and e.get("convId") == cid)):
                    e["convId"] = None
                    e["project"] = None
                    e.pop("ephemeralWipe", None)
                    found = True
                    break
            if not found:
                entries.append({"name": name, "acct": acct, "convId": None, "project": None})
            save_sessions_raw(entries)
            if cid:
                st = load_state()
                key = f"{acct}:{cid}"
                st.get("convs", {}).pop(key, None)
                st.get("acked", {}).pop(key, None)
                save_state(st)
                roster = read_json(ROSTER_FILE, None)
                if isinstance(roster, dict) and isinstance(roster.get("tabs"), list):
                    new_tabs = [t for t in roster["tabs"] if cid not in str(t.get("url") or "")]
                    if len(new_tabs) != len(roster["tabs"]):
                        roster["tabs"] = new_tabs
                        atomic_write_json(ROSTER_FILE, roster)

        try:
            ab_eval(
                f"""(() => {{
                  const msg = {{ type: 'WORKER_RELEASED', acct: {acct}, name: {json.dumps(name)}, oldConvId: {json.dumps(cid)} }};
                  try {{ window.__ZED_FLEET_PANEL__?.releaseWorker?.({acct}, {json.dumps(name)}, {json.dumps(cid)}); }} catch (_) {{}}
                  try {{ const c = new BroadcastChannel({json.dumps(PANEL_SYNC_CHANNEL)}); c.postMessage(msg); c.close(); }} catch (_) {{}}
                  return true;
                }})()""",
                timeout=10,
                retries=0,
            )
        except Exception:
            pass
        results.append({
            "name": name,
            "acct": acct,
            "oldConvId": cid,
            "ok": True,
            "aborted": abort_res,
            "deleted": del_res,
        })
    return results


def backend_list_convs(acct: int, limit: int = 20) -> dict[str, Any]:
    """Enumerate recent conversations for account ``acct`` via ``MaZiqc``."""
    js = f"""(async () => {{
{ACCOUNT_CTX_HELPER_JS}
  const r = await batchRpc({acct}, 'MaZiqc', [{int(limit)}, null, [0, null, 1]], `/u/{acct}/app`);
  const list = Array.isArray(r.parsed?.[2]) ? r.parsed[2] : [];
  const convs = list.map(c => ({{
    convId: String(c?.[0] || '').replace(/^c_/, ''),
    title: c?.[1] || '',
    tsSec: Array.isArray(c?.[5]) ? c[5][0] : null,
    lastCand: c?.[21] || null,
  }}));
  return JSON.stringify({{ ok: r.status === 200, status: r.status, acct: {acct}, count: convs.length, convs }});
}})()"""
    res = ab_eval(js, timeout=30)
    return res if isinstance(res, dict) else {"ok": False, "raw": res}


def backend_quota(accts: list[int] | None = None, *, auto_stop_alias: bool | None = None) -> list[dict[str, Any]]:
    """Query plan tier and GXU quota windows via ``UsagePageRefetchQuery``.

    When ``accts`` is omitted/empty, probes ``0..15`` automatically and stops on the first
    account whose quota fingerprint aliases ``/u/0/`` (Google's out-of-range multi-login fallback).
    """
    auto_mode = auto_stop_alias if auto_stop_alias is not None else (not accts)
    probe_accts = list(accts) if accts else list(range(16))
    js = f"""(async () => {{
  const accts = {json.dumps(probe_accts)};
  const autoStop = {json.dumps(bool(auto_mode))};
  const DEFAULT_QSIG = "2/yV6ogJH305BmDAuEcd/qMMe5cm2NO9iZW2ahPv/ynt0=";
  const vars = JSON.stringify({{ includeUsageLimits: true, g1Request: {{}}, workspaceRequest: {{}} }});
  let qsig = (() => {{
    try {{ return sessionStorage.getItem('__zedUsageQsig_v1') || DEFAULT_QSIG; }} catch (_) {{ return DEFAULT_QSIG; }}
  }})();
  async function discoverLiveUsageQsig() {{
    try {{
      const scripts = [...document.querySelectorAll('script[src]')].map(s => s.src).filter(u => /gstatic\\.com|boq-bard-web|gemini\\.google\\.com/.test(u));
      const htmlResp = await fetch('/u/0/app', {{ credentials: 'include', redirect: 'manual', signal: AbortSignal.timeout(12000) }});
      if (htmlResp.ok) {{
        const h = await htmlResp.text();
        for (const m of h.matchAll(/https:\\/\\/www\\.gstatic\\.com\\/[^"'\\s<>]+\\.js/g)) scripts.push(m[0]);
      }}
      for (const src of [...new Set(scripts)].slice(0, 24)) {{
        try {{
          const r = await fetch(src, {{ signal: AbortSignal.timeout(10000) }});
          if (!r.ok) continue;
          const body = await r.text();
          const idx = body.indexOf('includeUsageLimits');
          if (idx < 0) continue;
          const win = body.slice(Math.max(0, idx - 600), Math.min(body.length, idx + 600));
          const m = win.match(/["']([A-Za-z0-9+/]{{32,64}}={{0,2}})["']/);
          if (m && m[1]) {{
            try {{ sessionStorage.setItem('__zedUsageQsig_v1', m[1]); }} catch (_) {{}}
            return m[1];
          }}
        }} catch (_) {{}}
      }}
    }} catch (_) {{}}
    return null;
  }}
  const fingerprint = (tier, isDasher, pools) => {{
    const sorted = [...(pools || [])]
      .filter(p => p && typeof p === 'object')
      .sort((a, b) => String(a.poolType || '').localeCompare(String(b.poolType || '')));
    const hasRefreshTs = sorted.some(p => p?.gxu?.windowRefreshesAt);
    return JSON.stringify([
      tier || '',
      !!isDasher,
      sorted.map(p => hasRefreshTs
        ? [p.poolType || '', p?.gxu?.windowRefreshesAt || '']
        : [p.poolType || '', p.remainingCredits ?? null, p.percentageUsed ?? null]),
    ]);
  }};
  let refreshedQsig = false;
  const seenFps = new Set();
  const out = [];
  for (const a of accts) {{
    try {{
      const runOnce = async (sig) => {{
        const qs = new URLSearchParams({{ query_signature: sig, variables: vars }});
        return await fetch(`/u/${{a}}/_/BardChatUi/graphql/schemas/GEMINI_WEB_GRAPHQL/executeQuery?${{qs}}`, {{
          method: 'GET',
          credentials: 'same-origin',
          redirect: 'manual',
          headers: {{ Accept: 'application/json' }},
          signal: AbortSignal.timeout(12000),
        }});
      }};
      let r = await runOnce(qsig);
      if (r.type === 'opaqueredirect' || r.status === 429) {{
        out.push({{ acct: a, blocked: r.type === 'opaqueredirect' ? 'SORRY_REDIRECT' : 'HTTP_429', status: r.status }});
        break;
      }}
      let txt = await r.text();
      const parseFirst = (s) => {{
        try {{
          const parsed = JSON.parse(s);
          return Array.isArray(parsed) ? parsed[0] : parsed;
        }} catch (_) {{
          const m = s.match(/\\{{\\s*"data"[\\s\\S]*?"path":\\s*\\[\\]\\s*\\}}/);
          if (m) try {{ return JSON.parse(m[0]); }} catch (__) {{}}
          return null;
        }}
      }};
      let firstObj = parseFirst(txt);
      if ((!r.ok || !firstObj?.data?.viewer) && !refreshedQsig) {{
        refreshedQsig = true;
        const found = await discoverLiveUsageQsig();
        if (found && found !== qsig) {{
          qsig = found;
          r = await runOnce(qsig);
          txt = await r.text();
          firstObj = parseFirst(txt);
        }}
      }}
      const viewer = firstObj?.data?.viewer || null;
      const usage = viewer?.if_can_see_usage_limits?.rpcs?.getUsageInfo || null;
      const attrs = viewer?.status?.accountAttributes || null;
      const tier = usage?.subscriptionTier || null;
      const isDasher = !!attrs?.isDasherAccount;
      const isTier2 = !!attrs?.isTier2ConsumerAccount;
      const isTier1 = !!attrs?.isTier1ConsumerAccount;
      const isTierNeon = !!attrs?.isTierNeonConsumerAccount;
      const pools = usage?.pools || null;
      const hasPools = Array.isArray(pools) && pools.length > 0;
      const fp = fingerprint(tier, isDasher, pools);
      if (a > 0 && autoStop) {{
        if (hasPools && seenFps.has(fp)) {{
          break;
        }}
        if (!hasPools) {{
          try {{
            const chk = await fetch(`/u/${{a}}/app`, {{
              credentials: 'include',
              redirect: 'manual',
              signal: AbortSignal.timeout(8000),
            }});
            if (chk.type === 'opaqueredirect' || chk.status >= 300) {{
              break;
            }}
          }} catch (_) {{}}
        }}
      }}
      if (hasPools) {{
        seenFps.add(fp);
      }}
      out.push({{
        acct: a,
        status: r.status,
        subscriptionTier: tier,
        isDasherAccount: isDasher,
        isTier2ConsumerAccount: isTier2,
        isTier1ConsumerAccount: isTier1,
        isTierNeonConsumerAccount: isTierNeon,
        pools,
      }});
    }} catch (e) {{
      out.push({{ acct: a, err: String(e) }});
    }}
    await new Promise(res => setTimeout(res, 400));
  }}
  return JSON.stringify(out);
}})()"""
    res = ab_eval(js, timeout=45)
    return res if isinstance(res, list) else [{"raw": res}]


def backend_audit_effort(items: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Audit server-recorded model and ``thinkingLevel`` across tracked conversations."""
    if items is None:
        items = load_tracked_conversations()
    if not items:
        return []
    gate = check_hub_and_sorry_gate()
    if not gate.get("ok"):
        raise RuntimeError(f"HUB_GATE_BLOCKED: {json.dumps(gate)}")
    lite = [{"name": it["name"], "acct": int(it["acct"]), "convId": it["convId"]} for it in items]
    js = f"""(async () => {{
{GQL_HELPER_JS}
  const items = {json.dumps(lite)};
  const byAcct = {{}};
  for (const it of items) (byAcct[it.acct] ||= []).push(it);
  const results = [];
  await Promise.all(Object.entries(byAcct).map(async ([acctStr, list]) => {{
    const acct = Number(acctStr);
    for (const it of list) {{
      try {{
        const res = await gqlExecuteQuery(acct, 'SavedConversationPageQuery', {{ conversationId: 'c_' + it.convId }});
        const t0 = res?.body?.data?.viewer?.conversationTurns?.edges?.[0]?.node;
        const r = t0?.response || {{}};
        results.push({{
          name: it.name,
          acct,
          convId: it.convId,
          reqId: t0?.currentTurnIdentifiers?.requestId || null,
          modelAttr: r.modelAttributionName || null,
          modeCategory: r.resolvedModeCategory || null,
          thinkingLevel: r.thinkingLevel || null,
          finalResponse: r.finalResponse,
          failed: r.responseFailed,
        }});
      }} catch (e) {{
        results.push({{ name: it.name, acct, convId: it.convId, err: String(e) }});
      }}
      await new Promise(r => setTimeout(r, 150));
    }}
  }}));
  return JSON.stringify(results);
}})()"""
    res = ab_eval(js, timeout=60)
    return res if isinstance(res, list) else [{"raw": res}]


ATTACHMENT_BLOB_CACHE_TTL_SECS = 1800.0
_ATTACHMENT_BLOB_CACHE: dict[tuple[int, str, str], tuple[float, dict[str, Any]]] = {}

_CODE_EXTS = frozenset({
    ".c", ".cc", ".cpp", ".cs", ".diff", ".go", ".h", ".hpp", ".java", ".js",
    ".jsx", ".kt", ".lua", ".patch", ".py", ".rb", ".rs", ".sh", ".sql",
    ".swift", ".toml", ".ts", ".tsx", ".yaml", ".yml", ".zed", ".zsh",
})


def infer_attachment_mime_and_type(path: str | pathlib.Path) -> tuple[str, str]:
    """Return ``(mimeType, GraphQL fileType enum)`` for a local prompt attachment path."""
    ext = pathlib.Path(path).suffix.lower()
    if ext == ".zip":
        return ("application/zip", "FILE_TYPE_ZIP")
    if ext == ".json":
        return ("application/json", "FILE_TYPE_JSON")
    if ext == ".pdf":
        return ("application/pdf", "FILE_TYPE_PDF")
    if ext == ".png":
        return ("image/png", "FILE_TYPE_IMAGE")
    if ext in (".jpg", ".jpeg"):
        return ("image/jpeg", "FILE_TYPE_IMAGE")
    if ext == ".webp":
        return ("image/webp", "FILE_TYPE_IMAGE")
    if ext in (".txt", ".md", ".csv", ".log"):
        return ("text/plain", "FILE_TYPE_TEXT")
    if ext in _CODE_EXTS:
        return ("text/plain", "FILE_TYPE_CODE")
    return ("application/octet-stream", "FILE_TYPE_UNKNOWN")


def backend_upload_attachment(
    acct: int,
    file_path: str | pathlib.Path,
    *,
    chunk_bytes: int = 2 * 1024 * 1024,
    use_cache: bool = True,
    cache_ttl_s: float = ATTACHMENT_BLOB_CACHE_TTL_SECS,
    now_fn: Any = time.time,
) -> dict[str, Any]:
    """Upload a local file via Gemini's Scotty resumable upload protocol and return its GraphQL attachment spec.

    Streams in ``chunk_bytes`` chunks (default 2 MiB) so large archives (e.g. a 18 MiB static
    ``zedc.xz.zip``) upload smoothly without exceeding ``ab_eval`` payload limits. Note that
    Gemini Web accepts ``.zip`` (``FILE_TYPE_ZIP``) natively while rejecting unknown binary
    extensions (``FILE_TYPE_UNKNOWN``), so binary payloads like ``zedc.xz`` should be wrapped
    in a store-mode ``.zip`` archive (``zip -0 zedc.xz.zip zedc.xz``).
    """
    p = pathlib.Path(file_path).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Attachment file not found: {p}")
    raw = p.read_bytes()
    total_bytes = len(raw)
    sha256 = hashlib.sha256(raw).hexdigest()
    file_name = p.name
    mime_type, file_type = infer_attachment_mime_and_type(p)
    cache_key = (int(acct), sha256, file_name)
    now_ts = float(now_fn())
    if use_cache and cache_key in _ATTACHMENT_BLOB_CACHE:
        exp_ts, cached_att = _ATTACHMENT_BLOB_CACHE[cache_key]
        if now_ts < exp_ts:
            return dict(cached_att)
        _ATTACHMENT_BLOB_CACHE.pop(cache_key, None)

    gate = check_hub_and_sorry_gate()
    if not gate.get("ok"):
        raise RuntimeError(f"HUB_GATE_BLOCKED: {json.dumps(gate)}")

    start_js = f"""(async () => {{
{SCOTTY_UPLOAD_HELPER_JS}
  return JSON.stringify(await scottyStartSession({{
    acct: {int(acct)},
    totalBytes: {total_bytes},
    mimeType: {json.dumps(mime_type)},
  }}));
}})()"""
    start_res = ab_eval(start_js, timeout=30, retries=0)
    if isinstance(start_res, dict) and start_res.get("blocked"):
        raise RuntimeError(f"HUB_GATE_BLOCKED: {json.dumps({'blocked': start_res.get('blocked'), 'phase': 'scotty_start', 'acct': int(acct)})}")
    if not isinstance(start_res, dict) or not start_res.get("ok") or not start_res.get("sessionUrl"):
        raise RuntimeError(f"SCOTTY_START_FAILED (u/{acct} {file_name}): {start_res}")
    session_url = str(start_res["sessionUrl"])

    step = max(65536, int(chunk_bytes))
    offset = 0
    blob_id: str | None = None
    while True:
        chunk = raw[offset : offset + step]
        is_final = (offset + len(chunk)) >= total_bytes
        b64_chunk = base64.b64encode(chunk).decode("ascii")
        chunk_js = f"""(async () => {{
{SCOTTY_UPLOAD_HELPER_JS}
  return JSON.stringify(await scottyUploadChunk({{
    sessionUrl: {json.dumps(session_url)},
    offset: {offset},
    b64Chunk: {json.dumps(b64_chunk)},
    isFinal: {'true' if is_final else 'false'},
  }}));
}})()"""
        cres = ab_eval(chunk_js, timeout=60, retries=0)
        if isinstance(cres, dict) and cres.get("blocked"):
            raise RuntimeError(f"HUB_GATE_BLOCKED: {json.dumps({'blocked': cres.get('blocked'), 'phase': 'scotty_chunk', 'acct': int(acct), 'offset': offset})}")
        if not isinstance(cres, dict) or not cres.get("ok"):
            raise RuntimeError(f"SCOTTY_CHUNK_FAILED (u/{acct} {file_name} offset={offset}): {cres}")
        offset += len(chunk)
        if is_final:
            blob_id = cres.get("blobId")
            break

    if not blob_id:
        raise RuntimeError(f"SCOTTY_MISSING_BLOB_ID (u/{acct} {file_name})")

    attachment = {
        "name": file_name,
        "blob": {
            "fileType": file_type,
            "mimeType": mime_type,
            "blobId": str(blob_id),
        },
    }
    if use_cache and cache_ttl_s > 0:
        _ATTACHMENT_BLOB_CACHE[cache_key] = (float(now_fn()) + float(cache_ttl_s), dict(attachment))
    return attachment
