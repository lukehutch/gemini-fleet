  // =========================================================================
  // 8. Compact Dark Telemetry Stylesheet (loaded from panel/panel.css)
  // =========================================================================
  const PANEL_CSS = __PANEL_CSS_JSON__;

  // =========================================================================
  // 9. Mount & Reactive Renderers (Zero innerHTML)
  // =========================================================================
  unwireGeminiUi();

  const styleEl = el('style', { id: 'zed-fleet-style', text: PANEL_CSS });
  document.head.appendChild(styleEl);

  const topbarEl = el('div', { className: 'zf-topbar' });
  const acctGridEl = el('div', { className: 'zf-acct-grid' });
  const resGridEl = el('div', { className: 'zf-res-grid' });
  const resMetaEl = el('div', { style: { display: 'flex', alignItems: 'center', gap: '8px', fontSize: '10.5px', color: '#64748b' } });
  const controlsBarEl = el('div', { className: 'zf-controls-bar' });
  const sessGridEl = el('div', { className: 'zf-sess-grid' });
  const llmSummaryEl = el('div', { id: 'zf-poll-age', style: { fontSize: '10.5px', color: '#64748b' } });
  const computeGridEl = el('div', { className: 'zf-sess-grid' });
  const computeMetaEl = el('div', { style: { fontSize: '10.5px', color: '#7dd3fc' } });
  const logPanelEl = el('div', { className: 'zf-log-panel' });
  const modalLayerEl = el('div', {});

  const mainEl = el(
    'div',
    { className: 'zf-main' },
    el(
      'section',
      {},
      el(
        'div',
        { className: 'zf-section-hdr' },
        el('div', { className: 'zf-section-title', text: 'Lane A (Always On) · Gemini Web UI Accounts & Worker Pool' }),
        el('div', { id: 'zf-quota-age', style: { fontSize: '10.5px', color: '#64748b' } })
      ),
      acctGridEl
    ),
    el(
      'section',
      {},
      el(
        'div',
        { className: 'zf-section-hdr' },
        el('div', { className: 'zf-section-title', text: 'Parallel LLM Lanes (B1: pi API + pi OAuth -> B2: agy CLI) & Compute Offload (Colab)' }),
        resMetaEl
      ),
      resGridEl
    ),
    el(
      'section',
      {},
      el(
        'div',
        { className: 'zf-section-hdr' },
        el('div', { className: 'zf-section-title', text: 'LLM workers' }),
        llmSummaryEl
      ),
      controlsBarEl,
      el('div', { style: { height: '7px' } }),
      sessGridEl,
      el('hr', { className: 'zf-workers-divider' }),
      el(
        'div',
        { className: 'zf-section-hdr' },
        el('div', { className: 'zf-section-title', style: { color: '#7dd3fc' }, text: 'Computational workers' }),
        computeMetaEl
      ),
      computeGridEl
    ),
    el(
      'section',
      {},
      el('div', { className: 'zf-section-hdr' }, el('div', { className: 'zf-section-title', text: 'Activity Log' })),
      logPanelEl
    )
  );

  const rootEl = el('div', { id: 'zed-fleet-root' }, topbarEl, mainEl, modalLayerEl);
  document.body.appendChild(rootEl);

  function countKinds() {
    const c = { ALL: 0, WORKING: 0, 'DONE+DL': 0, APPROVAL: 0, RESUME: 0, ZOMBIE: 0, IDLE: 0, FREE: 0 };
    for (const s of Object.values(state.sessions)) {
      c.ALL++;
      if (c[s.kind] !== undefined) c[s.kind]++;
    }
    const extraLlm = Array.isArray(state.resources?.llmWorkers) ? state.resources.llmWorkers : [];
    for (const w of extraLlm) {
      c.ALL++;
      const k = w.kind === 'DONE' ? 'IDLE' : w.kind;
      if (c[k] !== undefined) c[k]++;
    }
    return c;
  }

  let _scrollDepth = 0;
  let _savedScroll = null;
  function preserveScroll(fn) {
    if (_scrollDepth === 0) {
      const modal = modalLayerEl.querySelector('.zf-modal');
      const mb = modalLayerEl.querySelector('.zf-modal-body');
      const hl = modalLayerEl.querySelector('.zf-hist-list');
      const preMap = {};
      for (const pre of modalLayerEl.querySelectorAll('.zf-pre[data-scroll-key]')) {
        preMap[pre.getAttribute('data-scroll-key')] = {
          top: pre.scrollTop,
          left: pre.scrollLeft,
        };
      }
      const noteEl = modalLayerEl.querySelector('input[data-note-input="1"]');
      const noteDraft = noteEl
        ? {
            value: noteEl.value,
            focused: document.activeElement === noteEl,
            selStart: noteEl.selectionStart,
            selEnd: noteEl.selectionEnd,
          }
        : null;
      _savedScroll = {
        mainTop: mainEl.scrollTop,
        mainLeft: mainEl.scrollLeft,
        logTop: logPanelEl.scrollTop,
        modalScrollTop: modal ? modal.scrollTop : 0,
        modalTop: mb ? mb.scrollTop : 0,
        histTop: hl ? hl.scrollTop : 0,
        histLeft: hl ? hl.scrollLeft : 0,
        preMap,
        noteDraft,
        winX: window.scrollX || 0,
        winY: window.scrollY || 0,
      };
    }
    _scrollDepth++;
    try {
      return fn();
    } finally {
      _scrollDepth--;
      if (_scrollDepth === 0 && _savedScroll) {
        const s = _savedScroll;
        _savedScroll = null;
        if (mainEl.scrollTop !== s.mainTop) mainEl.scrollTop = s.mainTop;
        if (mainEl.scrollLeft !== s.mainLeft) mainEl.scrollLeft = s.mainLeft;
        if (logPanelEl.scrollTop !== s.logTop) logPanelEl.scrollTop = s.logTop;
        const modalAfter = modalLayerEl.querySelector('.zf-modal');
        if (modalAfter && modalAfter.scrollTop !== s.modalScrollTop) modalAfter.scrollTop = s.modalScrollTop;
        const mbAfter = modalLayerEl.querySelector('.zf-modal-body');
        if (mbAfter && mbAfter.scrollTop !== s.modalTop) mbAfter.scrollTop = s.modalTop;
        const hlAfter = modalLayerEl.querySelector('.zf-hist-list');
        if (hlAfter) {
          hlAfter.scrollTop = s.histTop;
          hlAfter.scrollLeft = s.histLeft;
        }
        for (const pre of modalLayerEl.querySelectorAll('.zf-pre[data-scroll-key]')) {
          const rec = s.preMap[pre.getAttribute('data-scroll-key')];
          if (rec) {
            pre.scrollTop = rec.top;
            pre.scrollLeft = rec.left;
          }
        }
        if (s.noteDraft) {
          const noteAfter = modalLayerEl.querySelector('input[data-note-input="1"]');
          if (noteAfter) {
            if (noteAfter.value !== s.noteDraft.value) noteAfter.value = s.noteDraft.value;
            if (s.noteDraft.focused) {
              try {
                noteAfter.focus({ preventScroll: true });
                if (typeof s.noteDraft.selStart === 'number' && typeof s.noteDraft.selEnd === 'number') {
                  noteAfter.setSelectionRange(s.noteDraft.selStart, s.noteDraft.selEnd);
                }
              } catch (_) {}
            }
          }
        }
        if ((window.scrollX || 0) !== s.winX || (window.scrollY || 0) !== s.winY) {
          try { window.scrollTo(s.winX, s.winY); } catch (_) {}
        }
      }
    }
  }

  function renderTopBar() {
    clearNode(topbarEl);
    const counts = countKinds();
    const dotCls = state.captchaGate.active ? 'zf-dot captcha' : state.settings.paused ? 'zf-dot paused' : 'zf-dot';

    topbarEl.appendChild(
      el('div', { className: 'zf-brand' }, el('span', { className: dotCls }), el('span', { text: 'Gemini Fleet' }))
    );

    const pills = el('div', { className: 'zf-pills' });
    const pillSpecs = [
      ['ALL', `All ${counts.ALL}`, ''],
      ['WORKING', `Working ${counts.WORKING}`, 'working'],
      ['DONE+DL', `Done+DL ${counts['DONE+DL']}`, 'dl'],
      ['APPROVAL', `Approval ${counts.APPROVAL}`, 'approval'],
      ['RESUME', `Resume ${counts.RESUME}`, 'resume'],
      ['ZOMBIE', `Zombie ${counts.ZOMBIE}`, 'zombie'],
      ['IDLE', `Idle ${counts.IDLE}`, ''],
      ['FREE', `Free ${counts.FREE}`, 'free'],
    ];
    for (const [k, label, cls] of pillSpecs) {
      pills.appendChild(
        el('span', {
          className: `zf-pill ${cls}${state.settings.filterKind === k ? ' active' : ''}`,
          text: label,
          onClick: () => {
            state.settings.filterKind = k;
            if (k === 'FREE') state.settings.showFreeSlots = true;
            renderTopBar();
            renderControlsBar();
            renderSessions();
          },
        })
      );
    }
    topbarEl.appendChild(pills);

    if (state.busy.currentOp) {
      topbarEl.appendChild(el('span', { style: { fontSize: '11px', color: '#60a5fa' }, text: state.busy.currentOp }));
    }

    topbarEl.appendChild(el('div', { className: 'zf-spacer' }));

    if (state.actionQueue.length > 0) {
      topbarEl.appendChild(
        el('button', {
          className: 'zf-btn warn',
          text: `Run Queued (${state.actionQueue.length})`,
          onClick: () => drainActionQueue(true),
        })
      );
    }

    topbarEl.appendChild(
      el('button', {
        className: state.settings.paused ? 'zf-btn ok' : 'zf-btn',
        text: state.settings.paused ? 'Resume' : 'Pause',
        onClick: () => {
          if (state.captchaGate.active) {
            openCaptchaPopup();
            return;
          }
          state.settings.paused = !state.settings.paused;
          renderTopBar();
        },
      })
    );
    topbarEl.appendChild(
      el('button', {
        className: 'zf-btn',
        text: 'Restore Gemini UI',
        onClick: () => location.reload(),
      })
    );
  }

  function renderCompactQuotaCol(label, pool) {
    const pct = pool?.percentageUsed ?? 0;
    const width = Math.min(100, Math.max(0, pct * 100));
    const fillCls = width >= 90 ? 'zf-bar-high' : width >= 60 ? 'zf-bar-mid' : 'zf-bar-low';
    // Only show reset countdown if usage > 90%
    const showReset = pct > 0.9 && pool?.windowRefreshesAt;
    const resetStr = showReset ? ` ↻${fmtReset(pool.windowRefreshesAt)}` : '';
    return el(
      'div',
      { className: 'zf-qcol', title: pool?.windowRefreshesAt ? `Resets in ${fmtReset(pool.windowRefreshesAt)}` : '' },
      el(
        'div',
        { className: 'zf-qmeta' },
        el('span', { text: label }),
        el(
          'span',
          {},
          el('span', { text: fmtPctShort(pool?.percentageUsed) }),
          showReset ? el('span', { className: 'zf-qreset', text: resetStr }) : null
        )
      ),
      el('div', { className: 'zf-bar-track' }, el('div', { className: `zf-bar-fill ${fillCls}`, style: { width: `${width.toFixed(1)}%` } }))
    );
  }

  function renderAccounts() {
    return preserveScroll(() => {
    clearNode(acctGridEl);
    const accts = Object.values(state.accounts).sort((a, b) => a.acct - b.acct);
    const ageEl = document.getElementById('zf-quota-age');
    if (ageEl) {
      ageEl.textContent = state.lastQuotaPollTs
        ? `Quotas ${fmtDur((Date.now() - state.lastQuotaPollTs) / 1000)} ago`
        : 'Scanning…';
    }
    if (!accts.length) {
      acctGridEl.appendChild(el('div', { style: { color: '#64748b' }, text: 'Discovering logged-in accounts…' }));
      return;
    }
    for (const a of accts) {
      const list = acctSessions(a.acct);
      const workingCnt = list.filter((s) => s.kind === 'WORKING' || s.kind === 'APPROVAL' || s.kind === 'RESUME').length;
      const freeCnt = list.filter((s) => !s.convId || s.kind === 'FREE').length;
      const drainingCnt = list.filter((s) => s.draining).length;
      const target = ensureTargetWorkers(a.acct);
      const planCls =
        a.planLabel === 'AI Ultra' ? 'zf-plan-ultra' : a.planLabel === 'AI Pro' ? 'zf-plan-pro' : 'zf-plan-other';

      const countNode = el(
        'span',
        {},
        freeCnt > 0 ? `${workingCnt} work · ${freeCnt} free · ${list.length}` : `${workingCnt} working · ${list.length} tracked`,
        drainingCnt > 0 ? el('span', { className: 'zf-drain-tag', text: ` (→${target})` }) : null
      );

      const card = el(
        'div',
        { className: `zf-acct-card${a.isDasher ? ' dasher' : ''}` },
        el(
          'div',
          { className: 'zf-acct-row1' },
          el(
            'div',
            { className: 'zf-acct-left', title: a.email || `u/${a.acct}` },
            el('span', { className: 'zf-acct-id', text: `u/${a.acct}` }),
            a.email ? el('span', { className: 'zf-acct-email', text: a.email.split('@')[0] }) : null
          ),
          el('span', { className: `zf-plan-badge ${planCls}`, text: a.planLabel })
        ),
        a.hasPools
          ? el(
              'div',
              { className: 'zf-quota-pair' },
              renderCompactQuotaCol('5h', a.pools?.GXU_FIVE_HOURLY),
              renderCompactQuotaCol('Wk', a.pools?.GXU_WEEKLY)
            )
          : el('div', { style: { fontSize: '10.5px', color: '#64748b' }, text: a.isDasher ? 'Workspace (no Ultra pool)' : 'No quota pool' }),
        el(
          'div',
          { className: 'zf-acct-row3' },
          countNode,
          !a.isDasher
            ? el(
                'div',
                { className: 'zf-wbtns' },
                el('button', {
                  className: 'zf-btn xs',
                  text: '- worker',
                  disabled: target <= 0,
                  title: 'Decrease provisioned workers (drains active workers until Done+DL)',
                  onClick: () => removeWorkerForAccount(a.acct),
                }),
                el('button', {
                  className: 'zf-btn xs primary',
                  text: '+ worker',
                  disabled: target >= MAX_WORKERS_PER_ACCOUNT,
                  title:
                    target >= MAX_WORKERS_PER_ACCOUNT
                      ? `At hard server limit (${MAX_WORKERS_PER_ACCOUNT} concurrent workers per account)`
                      : `Increase provisioned workers for this account (max ${MAX_WORKERS_PER_ACCOUNT})`,
                  onClick: () => addWorkerForAccount(a.acct),
                })
              )
            : null
        )
      );
      acctGridEl.appendChild(card);
    }
    });
  }

  let controlsMounted = false;
  let acctSelEl = null;
  let projSelEl = null;
  let freeSlotsBtnEl = null;


  function shortProf(name) {
    const s = String(name || '');
    return s.replace(/^gemini/i, 'g');
  }

  function formatCu(cu) {
    if (cu == null || Number.isNaN(Number(cu))) return '?';
    const n = Number(cu);
    return n >= 1000 ? `${(n / 1000).toFixed(1)}k` : `${Math.round(n)}`;
  }

  function renderResources() {
    return preserveScroll(() => {
    clearNode(resGridEl);
    clearNode(resMetaEl);
    const res = state.resources;
    if (!res) {
      resMetaEl.appendChild(el('span', { text: 'No multi-resource survey seeded yet — run fleet_resources.py survey --push-panel' }));
      resGridEl.appendChild(
        el('div', { className: 'zf-res-card' }, el('div', { className: 'zf-res-sub', text: 'Waiting for pi API / pi OAuth / agy CLI / Colab snapshot…' }))
      );
      return;
    }

    const ps = res.prioritySummary || {};
    const targetN = Number(res.targetUltraCount || 0);
    const expectedProfs = Array.isArray(res.expectedProfiles) ? res.expectedProfiles : [];
    const gaps = Array.isArray(res.setupGaps) ? res.setupGaps : [];
    if (res.ts) {
      const ageSec = Math.max(0, Math.floor(Date.now() / 1000) - Number(res.ts));
      resMetaEl.appendChild(el('span', { text: `surveyed ${fmtDur(ageSec)} ago` }));
    }
    if (gaps.length > 0) {
      resMetaEl.appendChild(
        el('button', {
          className: 'zf-gap-btn',
          text: `⚠ ${gaps.length} Setup Gap${gaps.length === 1 ? '' : 's'}`,
          onClick: () => { state.showGapsModal = true; renderModals(); },
        })
      );
    } else {
      resMetaEl.appendChild(el('span', { style: { color: '#34d399', fontWeight: 600 }, text: '✓ All resources synced' }));
    }

    // 1. pi Gemini API Keys (~/.env GOOGLE_GEMINI_API_KEY_0..n-1) — Lane B1
    const apiSlots = Array.isArray(res.piApiEnvSlots) ? res.piApiEnvSlots : [];
    const apiReadyCount = apiSlots.filter((s) => s.ready && !s.cooledDown).length;
    const apiChips = el('div', { className: 'zf-res-chips' });
    for (const s of apiSlots) {
      const cls = s.cooledDown ? 'warn' : 'ok';
      const lbl = s.cooledDown ? `${s.slot} (${Math.ceil((s.cooldownSec || 0) / 60)}m)` : s.slot;
      apiChips.appendChild(el('span', { className: `zf-rchip ${cls}`, title: `${s.envVar} (${s.source || '~/.env'}) — ${s.cooledDown ? 'cooldown' : 'READY'}`, text: lbl }));
    }
    for (let i = apiSlots.length; i < targetN; i++) {
      apiChips.appendChild(el('span', { className: 'zf-rchip miss', title: `Missing GOOGLE_GEMINI_API_KEY_${i} in ~/.env ($100/mo AI Studio promo)`, text: `api${i} ✕` }));
    }
    resGridEl.appendChild(
      el(
        'div',
        { className: 'zf-res-card' },
        el(
          'div',
          { className: 'zf-res-hdr' },
          el('div', { className: 'zf-res-title' }, el('span', { text: 'pi · Gemini API Keys' }), el('span', { className: 'zf-lane-tag b1', text: 'Lane B1' })),
          el('span', { className: 'zf-res-sub', text: `${apiReadyCount}/${targetN || apiSlots.length} READY · $100/mo ea` })
        ),
        apiChips
      )
    );

    // 2. pi 3P Ultra OAuth (google-ai-ultra) — Lane B1
    const piList = Array.isArray(res.pi) ? res.pi : [];
    const piBy = Object.fromEntries(piList.map((p) => [p.profile, p]));
    const oauthReadyCount = piList.filter((p) => p.oauthReady && !p.oauthCooledDown).length;
    const oauthChips = el('div', { className: 'zf-res-chips' });
    for (const prof of expectedProfs.length ? expectedProfs : piList.map((p) => p.profile)) {
      const p = piBy[prof];
      if (!p || !p.oauthReady) {
        oauthChips.appendChild(el('span', { className: 'zf-rchip miss', title: `${prof}: OAuth missing/expired (7-day Google AI Ultra OAuth)`, text: `${shortProf(prof)} ✕` }));
      } else if (p.oauthCooledDown) {
        oauthChips.appendChild(el('span', { className: 'zf-rchip warn', title: `${prof}: cooldown (${p.oauthCooldownSec}s)`, text: `${shortProf(prof)} ⏳` }));
      } else {
        oauthChips.appendChild(el('span', { className: 'zf-rchip ok', title: `${prof}: google-ai-ultra OAuth READY ($100/mo × 12mo separate 3P pool)`, text: `${shortProf(prof)} ✓` }));
      }
    }
    resGridEl.appendChild(
      el(
        'div',
        { className: 'zf-res-card' },
        el(
          'div',
          { className: 'zf-res-hdr' },
          el('div', { className: 'zf-res-title' }, el('span', { text: 'pi · 3P Ultra OAuth' }), el('span', { className: 'zf-lane-tag b1', text: 'Lane B1' })),
          el('span', { className: 'zf-res-sub', text: `${oauthReadyCount}/${targetN || piList.length} READY · $100/mo × 12m` })
        ),
        oauthChips
      )
    );

    // 3. agy CLI Multi-Account — Lane B2 (parallel w/ Web UI after B1 exhausted)
    const agyList = Array.isArray(res.agy) ? res.agy : [];
    const agyBy = Object.fromEntries(agyList.map((a) => [a.profile, a]));
    const agyActive = Boolean(ps.tier3_agyAllowedNow);
    const agyQuotaCount = agyList.filter((a) => a.hasGeminiQuota).length;
    const agyChips = el('div', { className: 'zf-res-chips' });
    for (const prof of expectedProfs.length ? expectedProfs : agyList.map((a) => a.profile)) {
      const a = agyBy[prof];
      if (!a || !a.signedIn) {
        agyChips.appendChild(el('span', { className: 'zf-rchip miss', title: `${prof}: agy CLI not signed in`, text: `${shortProf(prof)} ✕` }));
      } else {
        const wk = a.weeklyRemainingPct;
        const cls = wk == null ? 'ok' : wk >= 50 ? 'ok' : wk > 0 ? 'warn' : 'dim';
        const wkTxt = wk == null ? '?' : `${Math.round(wk)}%`;
        const tip = `${prof} (${a.email || '?'}) · Gemini wk=${wkTxt} · 5h=${a.fiveHourRemainingPct == null ? 'disabled' : Math.round(a.fiveHourRemainingPct) + '%'}${a.weeklyReset ? ' · reset ' + a.weeklyReset : ''}`;
        agyChips.appendChild(el('span', { className: `zf-rchip ${cls}`, title: tip, text: `${shortProf(prof)} ${wkTxt}` }));
      }
    }
    resGridEl.appendChild(
      el(
        'div',
        { className: 'zf-res-card' },
        el(
          'div',
          { className: 'zf-res-hdr' },
          el(
            'div',
            { className: 'zf-res-title' },
            el('span', { text: 'agy CLI · Multi-Account' }),
            el('span', { className: `zf-lane-tag ${agyActive ? 'b2-active' : 'b2-held'}`, text: agyActive ? 'Lane B2 · ACTIVE' : 'Lane B2 · HELD' })
          ),
          el('span', { className: 'zf-res-sub', text: `${agyQuotaCount}/${targetN || agyList.length} w/ Gemini wk` })
        ),
        agyChips
      )
    );

    // 4. Multi-Account Google Colab High-Mem Farm (Non-PMU Compute Offload)
    const colabList = Array.isArray(res.colab) ? res.colab : [];
    const colabBy = Object.fromEntries(colabList.map((c) => [c.profile, c]));
    const totalActiveVms = colabList.reduce((acc, c) => acc + (Number(c.activeVms) || 0), 0);
    const maxHmVms = Number(ps.colabMaxHighMemVms || colabList.filter((c) => c.hasAdc).length * 5);
    const totalCu = Number(ps.colabTotalComputeUnits || 0);
    const colabChips = el('div', { className: 'zf-res-chips' });
    for (const prof of expectedProfs.length ? expectedProfs : colabList.map((c) => c.profile)) {
      const c = colabBy[prof];
      if (!c || !c.hasAdc) {
        colabChips.appendChild(el('span', { className: 'zf-rchip miss', title: `${prof}: Colab ADC login missing — click Setup Gaps for command`, text: `${shortProf(prof)} NO ADC` }));
      } else if (c.liveErr) {
        colabChips.appendChild(el('span', { className: 'zf-rchip warn', title: `${prof}: ${c.liveErr}`, text: `${shortProf(prof)} ERR` }));
      } else {
        const act = Number(c.activeVms || 0);
        const maxv = Number(c.maxHmVms || 5);
        const cls = act > 0 ? 'cu-busy' : 'cu';
        const tip = `${prof}${c.email ? ' (' + c.email + ')' : ''} · ${Number(c.balanceUnits || 0).toFixed(1)} CU · ${act}/${maxv} hm VMs · rate ${c.usageRatePerHr || 0}/hr`;
        colabChips.appendChild(el('span', { className: `zf-rchip ${cls}`, title: tip, text: `${shortProf(prof)} ${formatCu(c.balanceUnits)} · ${act}/${maxv}` }));
      }
    }
    resGridEl.appendChild(
      el(
        'div',
        { className: 'zf-res-card compute' },
        el(
          'div',
          { className: 'zf-res-hdr' },
          el('div', { className: 'zf-res-title' }, el('span', { text: 'Colab · High-Mem Compute' }), el('span', { className: 'zf-lane-tag compute', text: 'Non-PMU' })),
          el('span', { className: 'zf-res-sub', text: `${totalActiveVms}/${maxHmVms} hm VMs · ${formatCu(totalCu)} CU` })
        ),
        colabChips
      )
    );
    });
  }

  function renderAll() {
    preserveScroll(() => {
      renderTopBar();
      renderAccounts();
      renderResources();
      renderControlsBar();
      renderSessions();
      renderLogs();
      renderModals();
    });
  }
