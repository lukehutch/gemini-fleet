  // =========================================================================
  // 10. Timers & Public API (`window.__ZED_FLEET_PANEL__`)
  // =========================================================================
  function startSchedulers() {
    state.timers.push(
      window.setInterval(() => {
        if (!state.destroyed) {
          preserveScroll(() => {
            renderAccounts();
            renderSessions();
          });
        }
      }, 15000)
    );
    state.timers.push(
      window.setInterval(() => {
        if (!state.destroyed && !state.settings.paused && !state.captchaGate.active) {
          scanAllQuotas();
        }
      }, state.settings.quotaIntervalSec * 1000)
    );
    state.timers.push(
      window.setInterval(() => {
        if (!state.destroyed && !state.settings.paused && !state.captchaGate.active) {
          pollAllSessions();
        }
      }, state.settings.pollIntervalSec * 1000)
    );
  }

  function applyAckEntry(acct, convId, respId) {
    const key = `${Number(acct)}:${String(convId).replace(/^c_/, '')}`;
    const s = state.sessions[key];
    if (!s) return false;
    if (respId) s.ackedRespId = String(respId);
    if (s.kind === 'DONE+DL' || (s.candState && s.candState[0] === 2 && (!respId || s.respId === String(respId)))) {
      s.kind = 'IDLE';
      reconcileAccountPool(s.acct);
      return true;
    }
    return false;
  }

  let syncCh = null;
  try {
    syncCh = new BroadcastChannel('zed_fleet_sync_v1');
    syncCh.onmessage = (ev) => {
      const m = ev?.data;
      if (!m || typeof m !== 'object' || state.destroyed) return;
      if (m.type === 'ACK') {
        if (m.historyEvent && m.convId) {
          const ackKey = `${Number(m.acct)}:${String(m.convId).replace(/^c_/, '')}`;
          const ackS = state.sessions[ackKey];
          if (ackS) ackS.history = mergeWorkerHistory(ackS.history, [m.historyEvent]);
        }
        if (applyAckEntry(m.acct, m.convId, m.respId)) {
          addLog('ok', `Downloaded & marked idle: ${m.name || `u${m.acct}:${String(m.convId).slice(0, 6)}`}.`);
        }
        persistState();
        renderAll();
      } else if (m.type === 'WORKER_ACTION' && m.event && m.convId) {
        const actKey = `${Number(m.acct)}:${String(m.convId).replace(/^c_/, '')}`;
        const actS = state.sessions[actKey];
        if (actS) {
          actS.history = mergeWorkerHistory(archiveCurrentTurn(actS), [m.event]);
          persistState();
          if (state.drawerKey === actKey) renderModals();
        }
      } else if (m.type === 'SYNC_ACKED' && m.acked && typeof m.acked === 'object') {
        let changed = 0;
        for (const [k, info] of Object.entries(m.acked)) {
          const [a, cid] = k.split(':');
          if (cid && applyAckEntry(a, cid, info?.respId || info)) changed++;
        }
        if (changed > 0) {
          persistState();
          renderAll();
        }
      } else if (m.type === 'WORKER_RELEASED') {
        window.__ZED_FLEET_PANEL__?.releaseWorker?.(m.acct, m.name, m.oldConvId);
      } else if (m.type === 'PROMPT_STARTED') {
        const acct = Number(m.acct);
        const convId = String(m.convId || '').replace(/^c_/, '');
        const wName = String(m.name || `u${acct}_${convId.slice(0, 6)}`);
        const key = slotKeyFor(acct, convId, wName);
        // Remove any prior FREE slot or replaced oldConvId entry for the same worker name
        delete state.sessions[slotKeyFor(acct, null, wName)];
        if (m.oldConvId) delete state.sessions[slotKeyFor(acct, m.oldConvId, wName)];
        let s = state.sessions[key];
        const nowTs = Math.floor(Date.now() / 1000);
        if (!s && convId) {
          s = {
            acct,
            convId,
            name: wName,
            project: m.project ? String(m.project) : null,
            title: '',
            kind: 'WORKING',
            candState: [1],
            respId: m.respId ? String(m.respId) : null,
            promptHead: m.promptHead ? String(m.promptHead).slice(0, 200) : '',
            stepCount: 0,
            lastStep: 'Starting turn…',
            steps: [],
            respTail: '',
            respFull: '',
            dlUrls: [],
            zipNames: [],
            tsSec: nowTs,
            lastChangeTs: nowTs,
            firstSeenTs: nowTs,
            lastPollTs: nowTs,
            ackedRespId: null,
            draining: false,
            history: m.historyEvent ? [m.historyEvent] : [],
          };
          state.sessions[key] = s;
          const accObj = state.accounts[acct];
          if (accObj && !accObj.isDasher) {
            accObj.targetWorkers = Math.max(Number(accObj.targetWorkers || 0), acctSessions(acct).length);
          }
        }
        if (s) {
          // Archive prior turn BEFORE starting the new turn so resume/continue NEVER wipes Inspect history!
          archiveCurrentTurn(s);
          if (m.historyEvent && typeof m.historyEvent === 'object') {
            s.history = mergeWorkerHistory(s.history, [m.historyEvent]);
          } else {
            recordSessionAction(s, {
              action: 'turn_started',
              actor: 'system',
              summary: 'Started new turn',
              ts: nowTs,
            });
          }
          s.kind = 'WORKING';
          s.candState = [1];
          if (m.project) s.project = String(m.project);
          if (m.respId) s.respId = String(m.respId);
          if (m.promptHead) s.promptHead = String(m.promptHead).slice(0, 200);
          s.stepCount = 0;
          s.steps = [];
          s.respTail = '';
          s.respFull = '';
          s.lastStep = 'Starting turn…';
          s.firstSeenTs = nowTs;
          s.lastChangeTs = nowTs;
          s.lastPollTs = nowTs;
          persistState();
          addLog('info', `Worker ${s.name}${s.project ? ` [${s.project}]` : ''} (u/${s.acct}) started new turn.`);
          renderAll();
        }
      } else if ((m.type === 'SYNC_SESSIONS' || m.type === 'SYNC_STATE' || m.type === 'zed_fleet_sync') && Array.isArray(m.sessions)) {
        window.__ZED_FLEET_PANEL__?.seedSessions(m.sessions, {
          forceTarget: !!m.forceTarget,
          replace: !!m.replace,
          liveUpdate: m.type === 'SYNC_STATE' || !!m.liveUpdate,
        });
      } else if (m.type === 'RESOURCES_UPDATE' && m.resources && typeof m.resources === 'object') {
        window.__ZED_FLEET_PANEL__?.updateResources(m.resources);
      }
    };
  } catch (_) {}

  window.__ZED_FLEET_PANEL__ = {
    version: '2.0.0',
    getState: () => ({
      accounts: state.accounts,
      sessionCount: Object.keys(state.sessions).length,
      counts: countKinds(),
      captchaGate: {
        active: state.captchaGate.active,
        acct: state.captchaGate.acct,
        reason: state.captchaGate.reason,
      },
      actionQueueLen: state.actionQueue.length,
      paused: state.settings.paused,
      lastQuotaPollTs: state.lastQuotaPollTs,
      lastSessionPollTs: state.lastSessionPollTs,
    }),
    getProvisionedTargets: () => {
      const out = {};
      for (const a of Object.values(state.accounts)) {
        if (a.isDasher) continue;
        const list = acctSessions(a.acct);
        out[a.acct] = {
          targetWorkers: ensureTargetWorkers(a.acct),
          tracked: list.length,
          working: list.filter((s) => s.kind === 'WORKING').length,
          draining: list.filter((s) => s.draining).length,
          convIds: list.map((s) => ({ name: s.name, convId: s.convId, kind: s.kind, draining: !!s.draining })),
        };
      }
      return out;
    },
    releaseWorker: (acct, name, oldConvId = null) => {
      const a = Number(acct);
      const wName = String(name || '');
      const nowSec = Math.floor(Date.now() / 1000);
      for (const [k, s] of Object.entries(state.sessions)) {
        if (Number(s.acct) === a && (s.name === wName || (oldConvId && s.convId === String(oldConvId).replace(/^c_/, '')))) {
          delete state.sessions[k];
        }
      }
      if (wName) {
        const freeKey = slotKeyFor(a, null, wName);
        state.sessions[freeKey] = {
          acct: a,
          convId: null,
          name: wName,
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
      }
      if (state.drawerKey && oldConvId && state.drawerKey === `${a}:${String(oldConvId).replace(/^c_/, '')}`) {
        state.drawerKey = null;
      }
      persistState();
      addLog('info', `Released worker ${wName} (u/${a}) — session closed, now unnamed & free.`);
      renderAll();
      return { ok: true };
    },
    seedSessions: (items, opts = {}) => {
      let added = 0;
      const incomingKeys = new Set();
      const nowSec = Math.floor(Date.now() / 1000);
      for (const it of items || []) {
        const acct = Number(it.acct);
        const convId = it.convId ? String(it.convId).replace(/^c_/, '') : null;
        const wName = String(it.name || (convId ? `u${acct}_${convId.slice(0, 6)}` : ''));
        if (!convId && !wName) continue;
        const key = slotKeyFor(acct, convId, wName);
        incomingKeys.add(key);
        const rawKind = convId ? String(it.kind || 'UNKNOWN') : 'FREE';
        const mappedKind =
          rawKind === 'LIVE' ? 'WORKING'
          : rawKind === 'DONE_ACKED' ? 'IDLE'
          : rawKind === 'DONE_APPROVAL' ? 'APPROVAL'
          : rawKind === 'DONE_RESUME' ? 'RESUME'
          : rawKind;
        const incomingProj = convId && mappedKind !== 'FREE' && it.project ? String(it.project) : null;

        // Deduplicate by (acct, name) when transitioning between FREE <-> active convId
        if (wName) {
          for (const [ek, es] of Object.entries(state.sessions)) {
            if (ek !== key && Number(es.acct) === acct && es.name === wName) {
              delete state.sessions[ek];
            }
          }
        }

        if (!state.sessions[key]) {
          const initSteps = Array.isArray(it.steps)
            ? it.steps
            : (it.lastStep && it.stepCount ? [{ idx: Number(it.stepCount), title: String(it.lastStep) }] : []);
          const initSess = {
            acct,
            convId,
            name: wName,
            project: incomingProj,
            title: String(it.title || ''),
            kind: mappedKind,
            candState: it.candState || null,
            respId: it.respId || null,
            promptHead: String(it.promptHead || '').slice(0, 200),
            stepCount: Number(it.stepCount || 0),
            lastStep: String(it.lastStep || ''),
            steps: initSteps,
            respTail: String(it.respTail || ''),
            respFull: String(it.respFull || ''),
            dlUrls: Array.isArray(it.dlUrls) ? it.dlUrls : [],
            zipNames: Array.isArray(it.zipNames) ? it.zipNames : [],
            tsSec: it.tsSec || null,
            lastChangeTs: Number(it.lastChangeTs || nowSec),
            firstSeenTs: Number(it.firstSeenTs || nowSec),
            lastPollTs: Number(it.lastPollTs || nowSec),
            ackedRespId: it.ackedRespId || null,
            draining: false,
            history: [],
          };
          const firstTurn = convId ? makeTurnHistoryEntry(initSess) : null;
          initSess.history = mergeWorkerHistory(Array.isArray(it.history) ? it.history : [], firstTurn ? [firstTurn] : []);
          state.sessions[key] = initSess;
          added++;
        } else {
          const s = state.sessions[key];
          s.draining = false;
          if (wName) s.name = wName;
          if (!convId || mappedKind === 'FREE') {
            s.convId = null;
            s.project = null;
            s.kind = 'FREE';
            s.lastStep = '';
            s.stepCount = 0;
            s.steps = [];
            s.history = [];
            s.respId = null;
            s.lastPollTs = nowSec;
          } else {
            if (incomingProj !== null) s.project = incomingProj;
            else if (it.project === null) s.project = null;
            if (it.ackedRespId) {
              s.ackedRespId = String(it.ackedRespId);
            }
            // CRITICAL: NEVER allow an UNKNOWN status to overwrite an already-known live worker state!
            const isMeaningful = Boolean(mappedKind && mappedKind !== 'UNKNOWN');
            if (isMeaningful) {
              const isAcked = s.ackedRespId && it.respId && String(it.respId) === String(s.ackedRespId);
              const sameResp = !it.respId || (s.respId && String(it.respId) === String(s.respId));
              // Archive outgoing turn BEFORE switching respId so resume NEVER loses previous steps!
              if (!sameResp && s.respId) {
                archiveCurrentTurn(s);
              }
              const keepPendingDl =
                sameResp &&
                !isAcked &&
                s.kind === 'DONE+DL' &&
                Array.isArray(s.dlUrls) &&
                s.dlUrls.length > 0 &&
                mappedKind === 'IDLE';
              s.kind = keepPendingDl
                ? 'DONE+DL'
                : (mappedKind === 'DONE+DL' && isAcked) ? 'IDLE' : mappedKind;
              if (it.respId) s.respId = String(it.respId);
              if (it.promptHead) s.promptHead = String(it.promptHead).slice(0, 200);
              if (it.candState !== undefined && it.candState !== null) s.candState = it.candState;
              if (typeof it.stepCount === 'number' && (it.stepCount > 0 || !sameResp)) s.stepCount = it.stepCount;
              if (typeof it.lastStep === 'string' && it.lastStep) s.lastStep = it.lastStep;
              if (Array.isArray(it.steps) && (it.steps.length > 0 || !sameResp)) {
                s.steps = it.steps;
              } else if (!sameResp) {
                s.steps = (s.lastStep && s.stepCount > 0) ? [{ idx: s.stepCount, title: s.lastStep }] : [];
              } else if (s.lastStep && s.stepCount > 0) {
                const cur = Array.isArray(s.steps) ? s.steps.slice() : [];
                const lastRec = cur.length > 0 ? cur[cur.length - 1] : null;
                if (!lastRec || Number(lastRec.idx || 0) < s.stepCount || lastRec.title !== s.lastStep) {
                  const existingIdx = cur.findIndex((st) => Number(st.idx) === s.stepCount);
                  if (existingIdx >= 0) cur[existingIdx] = { idx: s.stepCount, title: s.lastStep };
                  else cur.push({ idx: s.stepCount, title: s.lastStep });
                  s.steps = cur;
                }
              }
              if (typeof it.respTail === 'string' && it.respTail) s.respTail = it.respTail;
              if (typeof it.respFull === 'string' && (it.respFull || !sameResp)) s.respFull = it.respFull;
              if (Array.isArray(it.dlUrls) && (it.dlUrls.length > 0 || !sameResp || isAcked)) {
                s.dlUrls = it.dlUrls;
              }
              if (Array.isArray(it.zipNames) && (it.zipNames.length > 0 || !sameResp || isAcked)) {
                s.zipNames = it.zipNames;
              }
              if (it.lastChangeTs) s.lastChangeTs = Number(it.lastChangeTs);
              s.lastPollTs = nowSec;
              const curSnap = makeTurnHistoryEntry(s);
              s.history = mergeWorkerHistory(
                mergeWorkerHistory(s.history, Array.isArray(it.history) ? it.history : []),
                curSnap ? [curSnap] : []
              );
            } else if (Array.isArray(it.history) && it.history.length) {
              s.history = mergeWorkerHistory(s.history, it.history);
            }
          }
        }
      }
      if (opts?.replace && incomingKeys.size > 0) {
        for (const k of Object.keys(state.sessions)) {
          if (!incomingKeys.has(k)) delete state.sessions[k];
        }
      }
      state.lastSessionPollTs = Date.now();
      // Sync targetWorkers to match seeded/authoritative count and clear draining on active accounts
      for (const a of Object.values(state.accounts)) {
        if (!a.isDasher) {
          const cnt = acctSessions(a.acct).length;
          if (opts?.forceTarget || typeof a.targetWorkers !== 'number' || cnt > a.targetWorkers) {
            a.targetWorkers = cnt;
          }
          for (const s of acctSessions(a.acct)) s.draining = false;
        }
      }
      persistState();
      renderAll();
      return { added, total: Object.keys(state.sessions).length };
    },
    updateResources: (resObj) => {
      if (resObj && typeof resObj === 'object') {
        state.resources = resObj;
        persistState();
        preserveScroll(() => {
          renderTopBar();
          renderResources();
          renderSessions();
          if (state.showGapsModal || state.inspectResourceWorker) renderModals();
        });
        return {
          ok: true,
          ts: resObj.ts || null,
          gaps: (resObj.setupGaps || []).length,
          llmWorkers: (resObj.llmWorkers || []).length,
          computeWorkers: (resObj.computeWorkers || []).length,
        };
      }
      return { ok: false };
    },
    addWorkerForAccount,
    removeWorkerForAccount,
    scanAllQuotas,
    pollAllSessions,
    clearCaptchaGate,
    destroy: () => {
      state.destroyed = true;
      for (const id of state.timers) window.clearInterval(id);
      if (captchaMonitorTimer) window.clearInterval(captchaMonitorTimer);
      try { syncCh?.close(); } catch (_) {}
      try { rootEl.remove(); } catch (_) {}
      try { styleEl.remove(); } catch (_) {}
    },
  };

  if (Array.isArray(window.__ZED_FLEET_SEED__) && window.__ZED_FLEET_SEED__.length) {
    window.__ZED_FLEET_PANEL__.seedSessions(window.__ZED_FLEET_SEED__, {
      forceTarget: true,
      replace: true,
      liveUpdate: true,
    });
    delete window.__ZED_FLEET_SEED__;
  }
  if (window.__ZED_FLEET_RESOURCES__ && typeof window.__ZED_FLEET_RESOURCES__ === 'object') {
    window.__ZED_FLEET_PANEL__.updateResources(window.__ZED_FLEET_RESOURCES__);
    delete window.__ZED_FLEET_RESOURCES__;
  }

  const justScannedTs = Number(window.__ZED_FLEET_JUST_SCANNED__ || 0);
  const skipImmediateSessionPoll = justScannedTs > 0 && (Date.now() - justScannedTs) < 20000;
  try { delete window.__ZED_FLEET_JUST_SCANNED__; } catch (_) {}

  renderAll();
  startSchedulers();
  addLog('ok', 'Gemini Fleet Control Panel v2 mounted (compact quotas, graceful worker pool, Inspect-only cards).');

  (async () => {
    const tasks = [scanAllQuotas()];
    if (!skipImmediateSessionPoll && !state.captchaGate.active && Object.keys(state.sessions).length > 0) {
      tasks.push(pollAllSessions(null, { force: true }));
    }
    await Promise.all(tasks);
  })();
  return 'mounted';
})();
