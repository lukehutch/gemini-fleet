  function renderControlsBar() {
    const accts = Object.values(state.accounts).sort((a, b) => a.acct - b.acct);
    if (!controlsMounted) {
      clearNode(controlsBarEl);
      acctSelEl = el('select', {
        className: 'zf-select',
        onChange: (e) => {
          state.settings.filterAcct = e.target.value;
          renderSessions();
        },
      });
      projSelEl = el('select', {
        className: 'zf-select',
        onChange: (e) => {
          state.settings.filterProj = e.target.value;
          renderSessions();
        },
      });
      const searchInput = el('input', {
        className: 'zf-input',
        placeholder: 'Filter worker, project, or status…',
        value: state.settings.search,
        style: { minWidth: '210px' },
        onInput: (e) => {
          state.settings.search = e.target.value;
          renderSessions();
        },
      });
      freeSlotsBtnEl = el('button', {
        className: 'zf-btn',
        text: 'Show free slots',
        onClick: () => {
          state.settings.showFreeSlots = !state.settings.showFreeSlots;
          if (!state.settings.showFreeSlots && state.settings.filterKind === 'FREE') {
            state.settings.filterKind = 'ALL';
          }
          renderTopBar();
          renderControlsBar();
          renderSessions();
        },
      });
      controlsBarEl.append(acctSelEl, projSelEl, searchInput, freeSlotsBtnEl);
      controlsMounted = true;
    }
    if (freeSlotsBtnEl) {
      const showing = Boolean(state.settings.showFreeSlots);
      freeSlotsBtnEl.textContent = showing ? 'Hide free slots' : 'Show free slots';
      freeSlotsBtnEl.className = showing ? 'zf-btn primary' : 'zf-btn';
      freeSlotsBtnEl.title = showing ? 'Hide free slot tiles' : 'Show free slot tiles';
    }
    if (acctSelEl) {
      const curVal = state.settings.filterAcct;
      clearNode(acctSelEl);
      acctSelEl.appendChild(el('option', { value: 'ALL', text: 'All Accounts' }));
      for (const a of accts) {
        if (!a.isDasher) {
          acctSelEl.appendChild(el('option', { value: String(a.acct), text: `u/${a.acct} (${a.planLabel})` }));
        }
      }
      acctSelEl.value = curVal;
    }
    if (projSelEl) {
      const curProj = state.settings.filterProj || 'ALL';
      const projSet = new Set();
      for (const s of Object.values(state.sessions)) {
        if (s.convId && s.project) projSet.add(String(s.project));
      }
      clearNode(projSelEl);
      projSelEl.appendChild(el('option', { value: 'ALL', text: 'All Projects' }));
      projSelEl.appendChild(el('option', { value: '__FREE__', text: 'Unnamed / Free' }));
      for (const p of [...projSet].sort()) {
        projSelEl.appendChild(el('option', { value: p, text: `Project: ${p}` }));
      }
      projSelEl.value = [...projSelEl.options].some((o) => o.value === curProj) ? curProj : 'ALL';
      state.settings.filterProj = projSelEl.value;
    }
  }

  function statusLineForSession(s, silentStr) {
    if (!s.convId || s.kind === 'FREE') {
      return { text: 'No active session — available to claim', isIdle: true };
    }
    if (s.kind === 'IDLE' || s.kind === 'DONE+DL') {
      return { text: 'Done + output downloaded; idle', isIdle: true };
    }
    if (s.kind === 'APPROVAL') {
      return { text: 'Waiting for confirmation approval…', isIdle: false };
    }
    if (s.kind === 'RESUME') {
      return { text: 'Paused — awaiting resume', isIdle: false };
    }
    if (s.kind === 'ZOMBIE') {
      return { text: `Stalled (${silentStr}) · ${s.lastStep || 'no recent status'}`, isIdle: false };
    }
    if (s.kind === 'WORKING') {
      return {
        text: s.lastStep ? `Step ${s.stepCount || 0} · ${s.lastStep}` : 'Working — awaiting first status update…',
        isIdle: false,
      };
    }
    if (s.err) return { text: `Backend error: ${s.err}`, isIdle: false };
    return { text: s.lastStep || 'Idle', isIdle: true };
  }

  function svcChipClass(svc) {
    if (svc === 'pi-api-key') return 'pi-api';
    if (svc === 'pi-oauth') return 'pi-oauth';
    if (svc === 'agy') return 'agy';
    return 'colab';
  }

  function renderResourceWorkerCard(w, isCompute) {
    const nowSec = Math.floor(Date.now() / 1000);
    const kind = w.kind === 'DONE' ? 'IDLE' : (w.kind || 'IDLE');
    const cssKind = String(kind).replace('+', '-');
    const ageStr = w.updatedTs ? fmtDur(Math.max(0, nowSec - Number(w.updatedTs))) : '—';
    const showProj = Boolean(w.project && kind === 'WORKING');
    const lineText = w.statusLine || (isCompute ? 'Ready for non-PMU cloud compute' : 'Ready');
    const isIdle = kind === 'IDLE' || kind === 'FREE';
    const titleName = isCompute ? (w.session || w.name || w.profile) : (w.name || w.profile);
    const shortChip = isCompute
      ? `Colab · ${shortProf(w.profile)}`
      : `${w.serviceLabel || w.service}`;
    return el(
      'div',
      { className: `zf-sess-card${isCompute ? ' compute-card' : ''} kind-${cssKind}` },
      el(
        'div',
        { className: 'zf-sess-hdr' },
        el(
          'div',
          { className: 'zf-sess-left' },
          el('span', { className: `zf-svc-chip ${svcChipClass(w.service)}`, text: shortChip }),
          el('span', { className: 'zf-sess-name', text: isCompute ? titleName : shortProf(titleName), title: `${w.service}: ${titleName}` }),
          showProj
            ? el('span', {
                className: 'zf-proj-badge',
                style: projectBadgeStyle(w.project),
                text: w.project,
                title: `Project: ${w.project}`,
              })
            : null
        ),
        el(
          'div',
          { className: 'zf-sess-right' },
          el('span', { className: `zf-state-badge zf-st-${cssKind}`, text: kind }),
          el('button', {
            className: 'zf-btn xs',
            text: 'Inspect',
            onClick: () => {
              state.inspectResourceWorker = w;
              renderModals();
            },
          })
        )
      ),
      el('div', { className: `zf-step-line${isIdle ? ' idle' : ''}`, text: lineText, title: lineText }),
      el(
        'div',
        { className: 'zf-sess-meta' },
        el('span', { text: w.meta || (isCompute ? w.shape || 'Colab high-mem' : w.lane || '') }),
        el('span', { text: isCompute ? (w.shape || 'non-PMU') : (w.model || `updated ${ageStr} ago`) })
      )
    );
  }

  function renderComputeWorkers() {
    clearNode(computeGridEl);
    clearNode(computeMetaEl);
    const list = Array.isArray(state.resources?.computeWorkers) ? state.resources.computeWorkers : [];
    const q = state.settings.search.trim().toLowerCase();
    const workingCnt = list.filter((w) => w.kind === 'WORKING').length;
    const warmVms = list.filter((w) => Boolean(w.session)).length;
    const totalCu = Number(state.resources?.prioritySummary?.colabTotalComputeUnits || 0);
    const maxVms = Number(state.resources?.prioritySummary?.colabMaxHighMemVms || 0);
    computeMetaEl.textContent = `${workingCnt} working · ${warmVms}/${maxVms || 40} active high-mem VMs · ${formatCu(totalCu)} CU · Non-PMU`;

    const orderRank = { WORKING: 0, ERROR: 1, IDLE: 2, FREE: 3 };
    const includeFree =
      Boolean(state.settings.showFreeSlots) ||
      state.settings.filterKind === 'FREE' ||
      state.settings.filterProj === '__FREE__';
    let hiddenFreeCompute = 0;
    const filtered = list
      .filter((w) => {
        if (!includeFree && w.kind === 'FREE') {
          hiddenFreeCompute++;
          return false;
        }
        if (q) {
          const hay = `colab ${w.profile || ''} ${w.session || ''} ${w.name || ''} ${w.statusLine || ''} ${w.meta || ''}`.toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      })
      .sort((a, b) => {
        const ra = orderRank[a.kind] ?? 9;
        const rb = orderRank[b.kind] ?? 9;
        if (ra !== rb) return ra - rb;
        return String(a.id).localeCompare(String(b.id));
      });

    if (!filtered.length) {
      const emptyMsg =
        !includeFree && hiddenFreeCompute > 0
          ? `No active computational workers (${hiddenFreeCompute} free slot${hiddenFreeCompute === 1 ? '' : 's'} hidden — click "Show free slots" to view).`
          : list.length
          ? 'No computational workers match the active search.'
          : 'No Colab computational workers seeded yet — run fleet_resources.py survey --push-panel.';
      computeGridEl.appendChild(el('div', { style: { color: '#64748b', padding: '10px' }, text: emptyMsg }));
      return;
    }
    for (const w of filtered) {
      computeGridEl.appendChild(renderResourceWorkerCard(w, true));
    }
  }

  function renderSessions() {
    return preserveScroll(() => {
    clearNode(sessGridEl);
    const extraLlmAll = Array.isArray(state.resources?.llmWorkers) ? state.resources.llmWorkers : [];
    const pollAgeEl = document.getElementById('zf-poll-age');
    if (pollAgeEl) {
      const webCnt = Object.keys(state.sessions).length;
      const syncStr = state.lastSessionPollTs
        ? `Synced ${fmtDur((Date.now() - state.lastSessionPollTs) / 1000)} ago`
        : 'Syncing…';
      pollAgeEl.textContent = `${webCnt} Web UI · ${extraLlmAll.length} CLI/API (pi + agy) · ${syncStr}`;
    }

    const q = state.settings.search.trim().toLowerCase();
    const fp = state.settings.filterProj || 'ALL';
    const includeFree =
      Boolean(state.settings.showFreeSlots) || state.settings.filterKind === 'FREE' || fp === '__FREE__';
    let hiddenFreeLlm = 0;
    const orderRank = { APPROVAL: 0, ZOMBIE: 1, RESUME: 2, WORKING: 3, 'DONE+DL': 4, ERROR: 5, IDLE: 6, FREE: 7, UNKNOWN: 8 };
    const list = Object.values(state.sessions)
      .filter((s) => {
        if (!includeFree && (!s.convId || s.kind === 'FREE')) {
          hiddenFreeLlm++;
          return false;
        }
        if (state.settings.filterKind !== 'ALL' && s.kind !== state.settings.filterKind) return false;
        if (state.settings.filterAcct !== 'ALL' && String(s.acct) !== state.settings.filterAcct) return false;
        if (fp === '__FREE__') {
          if (s.convId && s.project) return false;
        } else if (fp !== 'ALL') {
          if (!s.convId || s.project !== fp) return false;
        }
        if (q) {
          const hay = `${s.name} ${s.project || ''} ${s.title || ''} ${s.convId || ''} ${s.lastStep || ''}`.toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      })
      .sort((a, b) => {
        const ra = orderRank[a.kind] ?? 9;
        const rb = orderRank[b.kind] ?? 9;
        if (ra !== rb) return ra - rb;
        if (a.acct !== b.acct) return a.acct - b.acct;
        return String(a.name).localeCompare(String(b.name));
      });

    const filteredExtraLlm = extraLlmAll
      .filter((w) => {
        if (state.settings.filterAcct !== 'ALL') return false;
        const wk = w.kind === 'DONE' ? 'IDLE' : w.kind;
        if (!includeFree && wk === 'FREE') {
          hiddenFreeLlm++;
          return false;
        }
        if (state.settings.filterKind !== 'ALL' && wk !== state.settings.filterKind) return false;
        if (fp === '__FREE__') {
          if (w.project && wk === 'WORKING') return false;
        } else if (fp !== 'ALL') {
          if (!w.project || w.project !== fp) return false;
        }
        if (q) {
          const hay = `${w.service || ''} ${w.serviceLabel || ''} ${w.profile || ''} ${w.name || ''} ${w.project || ''} ${w.statusLine || ''} ${w.model || ''} ${w.meta || ''}`.toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      })
      .sort((a, b) => {
        const ka = a.kind === 'DONE' ? 'IDLE' : a.kind;
        const kb = b.kind === 'DONE' ? 'IDLE' : b.kind;
        const ra = orderRank[ka] ?? 9;
        const rb = orderRank[kb] ?? 9;
        if (ra !== rb) return ra - rb;
        const svcOrd = { 'pi-api-key': 0, 'pi-oauth': 1, agy: 2 };
        const sa = svcOrd[a.service] ?? 9;
        const sb = svcOrd[b.service] ?? 9;
        if (sa !== sb) return sa - sb;
        return String(a.profile).localeCompare(String(b.profile));
      });

    if (!list.length && !filteredExtraLlm.length) {
      const emptyLlmMsg =
        !includeFree && hiddenFreeLlm > 0
          ? `No active LLM workers (${hiddenFreeLlm} free slot${hiddenFreeLlm === 1 ? '' : 's'} hidden — click "Show free slots" to view).`
          : 'No LLM workers match the active filter.';
      sessGridEl.appendChild(el('div', { style: { color: '#64748b', padding: '10px' }, text: emptyLlmMsg }));
      renderComputeWorkers();
      return;
    }

    // Active (WORKING) CLI/API LLM workers appear right alongside active Web UI workers; idle/free CLI/API boxes follow Web UI slots
    const activeExtraLlm = filteredExtraLlm.filter((w) => w.kind === 'WORKING');
    const otherExtraLlm = filteredExtraLlm.filter((w) => w.kind !== 'WORKING');
    for (const w of activeExtraLlm) {
      sessGridEl.appendChild(renderResourceWorkerCard(w, false));
    }

    const nowSec = Math.floor(Date.now() / 1000);
    for (const s of list) {
      const key = slotKeyFor(s.acct, s.convId, s.name);
      const cssKind = s.kind.replace('+', '-');
      const silentStr = s.lastChangeTs ? fmtDur(nowSec - s.lastChangeTs) : '—';
      const line = statusLineForSession(s, silentStr);
      const showProj = Boolean(s.convId && s.kind !== 'FREE' && s.project);

      const card = el(
        'div',
        { className: `zf-sess-card kind-${cssKind}` },
        el(
          'div',
          { className: 'zf-sess-hdr' },
          el(
            'div',
            { className: 'zf-sess-left' },
            el('span', { className: 'zf-acct-chip', text: `u/${s.acct}` }),
            el('span', { className: 'zf-sess-name', text: s.name || (s.convId ? s.convId.slice(0, 8) : 'slot'), title: s.convId || 'No active session' }),
            showProj
              ? el('span', {
                  className: 'zf-proj-badge',
                  style: projectBadgeStyle(s.project),
                  text: s.project,
                  title: `Project: ${s.project}`,
                })
              : null
          ),
          el(
            'div',
            { className: 'zf-sess-right' },
            s.draining ? el('span', { className: 'zf-state-badge zf-st-DRAIN', text: 'Draining' }) : null,
            el('span', { className: `zf-state-badge zf-st-${cssKind}`, text: s.kind }),
            s.convId
              ? el('button', {
                  className: 'zf-btn xs',
                  text: 'Inspect',
                  onClick: () => {
                    state.drawerKey = key;
                    renderModals();
                    pollAllSessions(key).catch(() => {});
                    fetchSessionFullHistory(key).catch(() => {});
                  },
                })
              : null
          )
        ),
        el('div', { className: `zf-step-line${line.isIdle ? ' idle' : ''}`, text: line.text, title: line.text }),
        el(
          'div',
          { className: 'zf-sess-meta' },
          el('span', {
            text:
              !s.convId || s.kind === 'FREE'
                ? 'Ready for any agy session'
                : s.kind === 'WORKING'
                ? `Step ${s.stepCount || 0} · updated ${silentStr} ago`
                : `Updated ${silentStr} ago`,
          }),
          el('span', { text: s.convId ? s.convId.slice(0, 8) : 'unnamed' })
        )
      );
      sessGridEl.appendChild(card);
    }

    for (const w of otherExtraLlm) {
      sessGridEl.appendChild(renderResourceWorkerCard(w, false));
    }
    renderComputeWorkers();
    });
  }
