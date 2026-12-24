  // =========================================================================
  // 4. Persistent State, Account Targets & Graceful Worker Pool Reconciliation
  // =========================================================================
  function loadPersisted() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY) || localStorage.getItem('zed_fleet_panel_v1');
      if (raw) return JSON.parse(raw);
    } catch (_) {}
    return {};
  }

  const saved = loadPersisted();
  const state = {
    accounts: saved.accounts || {},          // acct -> { acct, email, gaiaId, tier, planLabel, isDasher, hasPools, pools, targetWorkers, lastQuotaTs }
    sessions: saved.sessions || {},          // `${acct}:${convId}` -> { acct, convId, name, title, kind, candState, respId, stepCount, lastStep, steps, respTail, respFull, dlUrls, zipNames, tsSec, lastChangeTs, firstSeenTs, lastPollTs, ackedRespId, draining }
    retiredSessions: saved.retiredSessions || {}, // acct -> [ { acct, convId, name, title } ]
    resources: saved.resources || null,      // multi-resource snapshot from fleet_resources.py survey (LLM Lanes B1/B2 + Colab compute)
    logs: [],
    settings: {
      quotaIntervalSec: saved.settings?.quotaIntervalSec ?? 300,
      pollIntervalSec: Math.min(saved.settings?.pollIntervalSec ?? 45, 60),
      spacingMs: saved.settings?.spacingMs ?? 800,
      zombieMins: saved.settings?.zombieMins ?? 15,
      zeroStepZombieMins: saved.settings?.zeroStepZombieMins ?? 8,
      paused: false,
      filterKind: 'ALL',
      filterAcct: 'ALL',
      filterProj: 'ALL',
      search: '',
      showFreeSlots: false,
      logCollapsed: false,
    },
    busy: {
      quotaScan: false,
      sessionPoll: false,
      actionRunning: false,
      currentOp: '',
    },
    captchaGate: {
      active: false,
      acct: 0,
      url: '',
      reason: '',
      sinceTs: 0,
      popupRef: null,
    },
    actionQueue: [],                         // { id, type: 'PROVISION_WORKER'|'APPROVE', acct, convId?, name?, createdTs }
    lastAcctActionTs: {},
    lastQuotaPollTs: saved.lastQuotaPollTs || 0,
    lastSessionPollTs: saved.lastSessionPollTs || 0,
    drawerKey: null,
    inspectResourceWorker: null,
    showGapsModal: false,
    runnerWin: null,
    destroyed: false,
    timers: [],
  };

  // Purge any persisted phantom duplicate accounts (e.g., u/9..u/15 fallback clones of u/0)
  (() => {
    const seen = new Set();
    for (const k of Object.keys(state.accounts).sort((a, b) => Number(a) - Number(b))) {
      const a = state.accounts[k];
      const fp = a?.hasPools
        ? [
            a.tier || '',
            a.isDasher ? 'D' : 'C',
            a.pools?.GXU_WEEKLY?.windowRefreshesAt || '',
            a.pools?.GXU_FIVE_HOURLY?.windowRefreshesAt || '',
          ].join('|')
        : '';
      if (Number(k) > 0 && fp && seen.has(fp)) {
        delete state.accounts[k];
      } else if (fp) {
        seen.add(fp);
      }
    }
  })();

  const MAX_HISTORY_ITEMS = 120;
  const MAX_HISTORY_RESP_CHARS = 3500;

  function normHistorySteps(rawSteps) {
    if (!Array.isArray(rawSteps)) return [];
    const out = [];
    for (let i = 0; i < rawSteps.length; i++) {
      const st = rawSteps[i];
      if (st && typeof st === 'object') {
        const title = String(st.title || '').trim();
        if (title) out.push({ idx: Number(st.idx || (i + 1)), title });
      } else if (typeof st === 'string' && st.trim()) {
        out.push({ idx: i + 1, title: st.trim() });
      }
    }
    return out;
  }

  function makeTurnHistoryEntry(s) {
    if (!s || typeof s !== 'object') return null;
    const respId = s.respId ? String(s.respId) : null;
    const steps = normHistorySteps(s.steps);
    const stepCount = Math.max(Number(s.stepCount || 0), steps.length);
    const lastStep = String(s.lastStep || (steps.length ? steps[steps.length - 1].title : '')).slice(0, 160);
    const respFull = String(s.respFull || '');
    const respTail = String(s.respTail || (respFull ? respFull.slice(-300).replace(/\s+/g, ' ').trim() : '')).slice(0, 500);
    if (!respId && !steps.length && !respTail && !lastStep) return null;
    const ts = Number(s.firstSeenTs || s.tsSec || s.ts || s.lastChangeTs || Math.floor(Date.now() / 1000));
    return {
      id: respId ? `turn:${respId}` : `turn:ts:${ts}`,
      type: 'turn',
      ts,
      updatedTs: Number(s.lastChangeTs || s.lastPollTs || ts),
      respId,
      kind: String(s.kind || 'UNKNOWN'),
      promptHead: String(s.promptHead || '').slice(0, 200),
      stepCount,
      lastStep,
      steps,
      respTail,
      respFull: respFull.slice(-MAX_HISTORY_RESP_CHARS),
      zipNames: Array.isArray(s.zipNames) ? s.zipNames.slice(0, 6).map(String) : [],
    };
  }

  function mergeWorkerHistory(existing, incoming) {
    const byTurn = new Map();
    const byActId = new Map();
    const actFp = new Map();

    const ingest = (arr) => {
      if (!Array.isArray(arr)) return;
      for (const item of arr) {
        if (!item || typeof item !== 'object') continue;
        if (item.type === 'turn') {
          const rid = item.respId ? String(item.respId) : null;
          const key = rid ? `turn:${rid}` : String(item.id || `turn:ts:${Number(item.ts || 0)}`);
          const steps = normHistorySteps(item.steps);
          const cur = byTurn.get(key);
          if (!cur) {
            byTurn.set(key, {
              id: key,
              type: 'turn',
              ts: Number(item.ts || 0),
              updatedTs: Number(item.updatedTs || item.ts || 0),
              respId: rid,
              kind: String(item.kind || 'UNKNOWN'),
              promptHead: String(item.promptHead || '').slice(0, 200),
              stepCount: Math.max(Number(item.stepCount || 0), steps.length),
              lastStep: String(item.lastStep || (steps.length ? steps[steps.length - 1].title : '')).slice(0, 160),
              steps,
              respTail: String(item.respTail || '').slice(0, 500),
              respFull: String(item.respFull || '').slice(-MAX_HISTORY_RESP_CHARS),
              zipNames: Array.isArray(item.zipNames) ? item.zipNames.slice(0, 6).map(String) : [],
            });
          } else {
            const incTs = Number(item.ts || 0);
            if (incTs > 0 && (cur.ts <= 0 || incTs < cur.ts)) cur.ts = incTs;
            const incUpd = Number(item.updatedTs || incTs);
            if (incUpd >= cur.updatedTs) {
              cur.updatedTs = incUpd;
              if (item.kind && item.kind !== 'UNKNOWN') cur.kind = String(item.kind);
            }
            if (item.promptHead && !cur.promptHead) cur.promptHead = String(item.promptHead).slice(0, 200);
            if (steps.length >= cur.steps.length && steps.length > 0) cur.steps = steps;
            cur.stepCount = Math.max(Number(cur.stepCount || 0), Number(item.stepCount || 0), cur.steps.length);
            if (item.lastStep && (incUpd >= cur.updatedTs || !cur.lastStep)) cur.lastStep = String(item.lastStep).slice(0, 160);
            const incFull = String(item.respFull || '');
            if (incFull.length >= (cur.respFull || '').length && incFull) cur.respFull = incFull.slice(-MAX_HISTORY_RESP_CHARS);
            const incTail = String(item.respTail || '');
            if (incTail && (incTail.length >= (cur.respTail || '').length || incUpd >= cur.updatedTs)) cur.respTail = incTail.slice(0, 500);
            if (Array.isArray(item.zipNames) && item.zipNames.length) {
              cur.zipNames = [...new Set([...(cur.zipNames || []), ...item.zipNames.map(String)])].slice(0, 6);
            }
          }
        } else if (item.type === 'action') {
          const tsI = Number(item.ts || Math.floor(Date.now() / 1000));
          const act = String(item.action || 'action');
          const actor = String(item.actor || 'system');
          const summ = String(item.summary || act).slice(0, 240);
          const eid = String(item.id || `act:${tsI}:${act}:${summ.slice(0, 24)}`);
          const fp = `${Math.floor(tsI / 5)}|${act}|${actor}|${summ}`;
          if (byActId.has(eid)) continue;
          if (actFp.has(fp)) {
            const prevEv = byActId.get(actFp.get(fp));
            if (prevEv && item.detail && !prevEv.detail) prevEv.detail = String(item.detail).slice(0, 1200);
            continue;
          }
          const ev = { id: eid, type: 'action', ts: tsI, action: act, actor, summary: summ };
          if (item.detail) ev.detail = String(item.detail).slice(0, 1200);
          if (item.meta && typeof item.meta === 'object') ev.meta = item.meta;
          byActId.set(eid, ev);
          actFp.set(fp, eid);
        }
      }
    };

    ingest(existing);
    ingest(incoming);

    const combined = [...byTurn.values(), ...byActId.values()];
    combined.sort((a, b) => {
      const dt = Number(a.ts || 0) - Number(b.ts || 0);
      if (dt !== 0) return dt;
      const ra = a.type === 'turn' ? 0 : 1;
      const rb = b.type === 'turn' ? 0 : 1;
      if (ra !== rb) return ra - rb;
      return String(a.id || '').localeCompare(String(b.id || ''));
    });
    return combined.length > MAX_HISTORY_ITEMS ? combined.slice(-MAX_HISTORY_ITEMS) : combined;
  }

  function archiveCurrentTurn(sess) {
    if (!sess) return [];
    const snap = makeTurnHistoryEntry(sess);
    sess.history = mergeWorkerHistory(sess.history, snap ? [snap] : []);
    return sess.history;
  }

  function recordSessionAction(sess, { action, actor = 'panel', summary, detail = '', ts = null, id = null, meta = null }) {
    if (!sess) return null;
    archiveCurrentTurn(sess);
    const tsI = ts ? Number(ts) : Math.floor(Date.now() / 1000);
    const act = String(action || 'action');
    const summ = String(summary || act).slice(0, 240);
    const ev = {
      id: id ? String(id) : `act:${tsI}:${act}:${Math.random().toString(36).slice(2, 8)}`,
      type: 'action',
      ts: tsI,
      action: act,
      actor: String(actor || 'panel'),
      summary: summ,
    };
    if (detail) ev.detail = String(detail).slice(0, 1200);
    if (meta && typeof meta === 'object') ev.meta = meta;
    sess.history = mergeWorkerHistory(sess.history, [ev]);
    return ev;
  }

  function persistState() {
    try {
      const slimSessions = {};
      for (const [k, s] of Object.entries(state.sessions)) {
        const slimHistory = Array.isArray(s.history)
          ? s.history.slice(-MAX_HISTORY_ITEMS).map((h) =>
              h && h.type === 'turn'
                ? {
                    ...h,
                    respFull: String(h.respFull || '').slice(-2000),
                    steps: Array.isArray(h.steps) ? h.steps : [],
                  }
                : h
            )
          : [];
        slimSessions[k] = {
          acct: s.acct,
          convId: s.convId || null,
          name: s.name,
          project: s.convId ? (s.project || null) : null,
          title: s.title,
          kind: s.kind,
          candState: s.candState,
          respId: s.respId,
          promptHead: String(s.promptHead || '').slice(0, 200),
          stepCount: s.stepCount,
          lastStep: s.lastStep,
          steps: Array.isArray(s.steps) ? s.steps : [],
          respTail: s.respTail,
          dlUrls: s.dlUrls,
          zipNames: s.zipNames,
          tsSec: s.tsSec,
          lastChangeTs: s.lastChangeTs,
          firstSeenTs: s.firstSeenTs,
          lastPollTs: s.lastPollTs,
          ackedRespId: s.ackedRespId,
          draining: !!s.draining,
          history: slimHistory,
        };
      }
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({
          accounts: state.accounts,
          sessions: slimSessions,
          retiredSessions: state.retiredSessions,
          resources: state.resources,
          settings: {
            quotaIntervalSec: state.settings.quotaIntervalSec,
            pollIntervalSec: state.settings.pollIntervalSec,
            spacingMs: state.settings.spacingMs,
            zombieMins: state.settings.zombieMins,
            zeroStepZombieMins: state.settings.zeroStepZombieMins,
          },
          lastQuotaPollTs: state.lastQuotaPollTs,
          lastSessionPollTs: state.lastSessionPollTs,
        })
      );
    } catch (_) {}
  }

  function addLog(level, msg) {
    const ts = new Date().toLocaleTimeString('en-US', { hour12: false });
    state.logs.unshift({ ts, level, msg });
    if (state.logs.length > 150) state.logs.length = 150;
    renderLogs();
  }

  function acctSessions(acct) {
    return Object.values(state.sessions).filter((s) => Number(s.acct) === Number(acct));
  }

  function ensureTargetWorkers(acct) {
    const a = state.accounts[acct];
    if (!a) return 0;
    if (a.isDasher) {
      a.targetWorkers = 0;
      return 0;
    }
    if (typeof a.targetWorkers !== 'number' || !Number.isFinite(a.targetWorkers)) {
      a.targetWorkers = acctSessions(acct).length;
    }
    return a.targetWorkers;
  }

  function isReadyToRetire(s) {
    // Only retire once worker reached FREE / Done+DL / already-downloaded IDLE
    return s.kind === 'FREE' || s.kind === 'DONE+DL' || s.kind === 'IDLE';
  }

  // Reconciles tracked sessions for `acct` against `targetWorkers`:
  // - Never drops a WORKING/APPROVAL/RESUME/ZOMBIE worker immediately.
  // - Marks excess active workers `draining = true` and retires them automatically
  //   the moment they transition to DONE+DL (or downloaded IDLE).
  function reconcileAccountPool(acct) {
    const a = state.accounts[acct];
    if (!a || a.isDasher) return;
    const target = ensureTargetWorkers(acct);
    let list = acctSessions(acct);

    // 1. If we have excess workers, retire finished (IDLE / DONE+DL) ones first
    if (list.length > target) {
      const retireCandidates = list
        .filter(isReadyToRetire)
        .sort((x, y) => {
          // Prefer already-draining, then IDLE (downloaded), then DONE+DL
          const dx = (x.draining ? 0 : 1) * 10 + (x.kind === 'IDLE' ? 0 : 1);
          const dy = (y.draining ? 0 : 1) * 10 + (y.kind === 'IDLE' ? 0 : 1);
          return dx - dy;
        });
      for (const s of retireCandidates) {
        if (list.length <= target) break;
        const key = `${s.acct}:${s.convId}`;
        delete state.sessions[key];
        (state.retiredSessions[acct] ||= []).unshift({
          acct: s.acct,
          convId: s.convId,
          name: s.name,
          title: s.title || '',
          ackedRespId: s.ackedRespId || s.respId || null,
        });
        if (state.retiredSessions[acct].length > 20) state.retiredSessions[acct].length = 20;
        addLog('info', `Retired worker ${s.name} (u/${acct}) after reaching ${s.kind} (pool ${list.length - 1}/${target}).`);
        list = acctSessions(acct);
      }
    }

    // 2. Mark remaining excess active workers as `draining` (or clear `draining` if target grew back!)
    const excess = Math.max(0, list.length - target);
    const active = list
      .filter((s) => !isReadyToRetire(s))
      .sort((x, y) => (y.draining ? 1 : 0) - (x.draining ? 1 : 0) || (x.stepCount || 0) - (y.stepCount || 0));
    let marked = 0;
    for (const s of list) {
      if (isReadyToRetire(s)) s.draining = false;
    }
    for (const s of active) {
      if (marked < excess) {
        s.draining = true;
        marked++;
      } else {
        s.draining = false;
      }
    }
    persistState();
  }

  const MAX_WORKERS_PER_ACCOUNT = 15; // Google hard server limit: 15 concurrent running tasks per account

  function addWorkerForAccount(acct) {
    const a = state.accounts[acct];
    if (!a || a.isDasher) return;
    const prevTarget = ensureTargetWorkers(acct);
    if (prevTarget >= MAX_WORKERS_PER_ACCOUNT) {
      addLog('warn', `u/${acct} is already at the hard limit of ${MAX_WORKERS_PER_ACCOUNT} workers per account.`);
      renderAll();
      return;
    }
    a.targetWorkers = prevTarget + 1;

    // Case 1: If a worker is currently draining on this account, simply un-drain it!
    const drainingList = acctSessions(acct).filter((s) => s.draining);
    if (drainingList.length > 0) {
      drainingList[0].draining = false;
      reconcileAccountPool(acct);
      addLog('ok', `Canceled drain on ${drainingList[0].name} (u/${acct}) -> target ${a.targetWorkers} workers.`);
      renderAll();
      return;
    }

    // Case 2: Re-activate a previously retired idle worker slot on this account if available
    const retired = state.retiredSessions[acct];
    if (Array.isArray(retired) && retired.length > 0) {
      const rec = retired.shift();
      const key = `${rec.acct}:${rec.convId}`;
      if (!state.sessions[key]) {
        state.sessions[key] = {
          acct: rec.acct,
          convId: rec.convId,
          name: rec.name,
          title: rec.title || '',
          kind: 'IDLE',
          candState: [2],
          respId: rec.ackedRespId || null,
          stepCount: 0,
          lastStep: '',
          steps: [],
          respTail: '',
          respFull: '',
          dlUrls: [],
          zipNames: [],
          tsSec: null,
          lastChangeTs: Math.floor(Date.now() / 1000),
          firstSeenTs: Math.floor(Date.now() / 1000),
          lastPollTs: 0,
          ackedRespId: rec.ackedRespId || null,
          draining: false,
        };
        persistState();
        addLog('ok', `Restored provisioned worker ${rec.name} on u/${acct} (target ${a.targetWorkers}).`);
        renderAll();
        pollAllSessions(key);
        return;
      }
    }

    // Case 3: Add a clean unnamed FREE worker slot immediately (ready for any agy instance to claim & launch a # Project session)
    const existingNames = new Set(acctSessions(acct).map((s) => s.name));
    let idx = 2;
    let label = `u${acct}`;
    while (existingNames.has(label)) {
      label = `u${acct}_${idx}`;
      idx++;
    }
    const freeKey = slotKeyFor(acct, null, label);
    const nowSec = Math.floor(Date.now() / 1000);
    state.sessions[freeKey] = {
      acct,
      convId: null,
      name: label,
      project: null,
      title: '',
      kind: 'FREE',
      candState: null,
      respId: null,
      stepCount: 0,
      lastStep: '',
      steps: [],
      respTail: '',
      respFull: '',
      dlUrls: [],
      zipNames: [],
      tsSec: nowSec,
      lastChangeTs: nowSec,
      firstSeenTs: nowSec,
      lastPollTs: nowSec,
      ackedRespId: null,
      draining: false,
    };
    persistState();
    addLog('ok', `Added unnamed free worker slot ${label} on u/${acct} (target ${a.targetWorkers}).`);
    try { syncCh?.postMessage({ type: 'WORKER_RELEASED', acct, name: label, oldConvId: null }); } catch (_) {}
    renderAll();
  }

  function removeWorkerForAccount(acct) {
    const a = state.accounts[acct];
    if (!a || a.isDasher) return;
    const prevTarget = ensureTargetWorkers(acct);
    if (prevTarget <= 0) return;
    a.targetWorkers = prevTarget - 1;
    reconcileAccountPool(acct);
    const cur = acctSessions(acct);
    const drainingCnt = cur.filter((s) => s.draining).length;
    if (drainingCnt > 0) {
      addLog(
        'warn',
        `u/${acct} target lowered to ${a.targetWorkers} (${drainingCnt} active worker${drainingCnt > 1 ? 's' : ''} draining until Done+DL).`
      );
    }
    renderAll();
  }

  // Account XSRF context cache (4h TTL in sessionStorage)
  const acctCtxCache = (() => {
    try {
      const raw = sessionStorage.getItem(XSRF_CACHE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === 'object') return parsed;
      }
    } catch (_) {}
    return {};
  })();

  if (INITIAL_WIZ.at) {
    acctCtxCache[INITIAL_WIZ.acct] = {
      acct: INITIAL_WIZ.acct,
      at: INITIAL_WIZ.at,
      bl: INITIAL_WIZ.bl,
      fsid: INITIAL_WIZ.fsid,
      email: INITIAL_WIZ.email,
      gaiaId: INITIAL_WIZ.gaiaId,
      ts: Date.now(),
    };
    try { sessionStorage.setItem(XSRF_CACHE_KEY, JSON.stringify(acctCtxCache)); } catch (_) {}
  }

  function saveAcctCtxCache() {
    try { sessionStorage.setItem(XSRF_CACHE_KEY, JSON.stringify(acctCtxCache)); } catch (_) {}
  }

  // =========================================================================
  // 5. Fail-Closed Human-in-the-Loop CAPTCHA Gate
  // =========================================================================
  let captchaMonitorTimer = null;

  function triggerCaptchaGate(acct, reason, existingPopup = null) {
    const url = `https://gemini.google.com/u/${acct}/app`;
    state.captchaGate = {
      active: true,
      acct,
      url,
      reason: String(reason || 'CAPTCHA_REQUIRED'),
      sinceTs: Date.now(),
      popupRef: existingPopup || state.captchaGate.popupRef || null,
    };
    state.settings.paused = true;
    addLog('err', `CAPTCHA required on u/${acct} (${reason}) — all polling paused.`);
    renderAll();
    if (state.captchaGate.popupRef && !state.captchaGate.popupRef.closed) {
      startCaptchaPopupWatcher();
    }
  }

  function openCaptchaPopup() {
    const acct = state.captchaGate.acct || 0;
    const url = state.captchaGate.url || `https://gemini.google.com/u/${acct}/app`;
    const w = window.open(url, 'zed_fleet_captcha', 'popup,width=980,height=780');
    if (w) {
      state.captchaGate.popupRef = w;
      try { w.focus(); } catch (_) {}
      startCaptchaPopupWatcher();
    } else {
      addLog('warn', 'Pop-up blocked — open the CAPTCHA URL in a tab, solve it, then click Resume.');
    }
  }

  function startCaptchaPopupWatcher() {
    if (captchaMonitorTimer) window.clearInterval(captchaMonitorTimer);
    captchaMonitorTimer = window.setInterval(() => {
      const w = state.captchaGate.popupRef;
      if (!state.captchaGate.active) {
        window.clearInterval(captchaMonitorTimer);
        captchaMonitorTimer = null;
        return;
      }
      if (!w || w.closed) return;
      try {
        const host = w.location.hostname || '';
        const path = w.location.pathname || '';
        if (host === 'gemini.google.com' && !path.startsWith('/sorry') && w.document.readyState === 'complete') {
          const txt = (w.document.body?.innerText || '').slice(0, 1500);
          if (!/unusual traffic|i'm not a robot|recaptcha/i.test(txt) && w.WIZ_global_data?.SNlM0e) {
            const m = path.match(/^\/u\/(\d+)\//);
            const a = m ? parseInt(m[1], 10) : state.captchaGate.acct;
            acctCtxCache[a] = {
              acct: a,
              at: w.WIZ_global_data.SNlM0e,
              bl: w.WIZ_global_data.cfb2h,
              fsid: w.WIZ_global_data.FdrFJe,
              email: w.WIZ_global_data.oPEP7c || acctCtxCache[a]?.email || null,
              gaiaId: w.WIZ_global_data.W3Yyqf || acctCtxCache[a]?.gaiaId || null,
              ts: Date.now(),
            };
            saveAcctCtxCache();
            addLog('ok', `CAPTCHA cleared on u/${a} — returning to Fleet Panel.`);
            try { w.close(); } catch (_) {}
            clearCaptchaGate();
          }
        }
      } catch (_) {}
    }, 1500);
  }

  function clearCaptchaGate() {
    if (captchaMonitorTimer) {
      window.clearInterval(captchaMonitorTimer);
      captchaMonitorTimer = null;
    }
    state.captchaGate.active = false;
    state.captchaGate.popupRef = null;
    state.settings.paused = false;
    addLog('ok', 'CAPTCHA cleared — polling resumed.');
    renderAll();
  }
