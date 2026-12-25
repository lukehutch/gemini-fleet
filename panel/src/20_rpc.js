  // =========================================================================
  // 6. Same-Origin Gemini Backend RPC Layer
  // =========================================================================
  async function ensureAcctCtx(acct, forceRefresh = false) {
    if (state.captchaGate.active) throw new Error('CAPTCHA_GATE_ACTIVE');
    const cached = acctCtxCache[acct];
    if (!forceRefresh && cached?.at && (!cached.ts || Date.now() - cached.ts < XSRF_TTL_MS)) {
      if (state.accounts[acct] && cached.email && !state.accounts[acct].email) {
        state.accounts[acct].email = cached.email;
      }
      return cached;
    }
    const resp = await fetch(`/u/${acct}/app`, {
      credentials: 'include',
      redirect: 'manual',
      signal: AbortSignal.timeout(12000),
    });
    if (resp.type === 'opaqueredirect') {
      triggerCaptchaGate(acct, 'SORRY_REDIRECT_BOOTSTRAP');
      throw new Error('SORRY_REDIRECT');
    }
    if (resp.status === 429) {
      triggerCaptchaGate(acct, 'HTTP_429_BOOTSTRAP');
      throw new Error('HTTP_429');
    }
    const html = await resp.text();
    const mAt = html.match(/"SNlM0e":"([^"]+)"/) || html.match(/"([A-Za-z0-9_-]{20,}:\d{13})"/);
    const mBl = html.match(/"cfb2h":"([^"]+)"/) || html.match(/"(boq_(?:assistant-bard-web-server|gemini-web-uiserver)_[^"]+)"/);
    const mSid = html.match(/"FdrFJe":"([^"]+)"/) || html.match(/"(-?\d{16,20})"/);
    const mEmail = html.match(/"oPEP7c":"([^"]+)"/) || html.match(/"([^"\s@<>]+@[^"\s@<>]+\.[^"\s@<>]+)"/);
    const mGaia = html.match(/"W3Yyqf":"([^"]+)"/) || html.match(/"(\d{18,22})"/);
    const ctx = {
      acct,
      at: mAt ? mAt[1] : null,
      bl: mBl ? mBl[1] : INITIAL_WIZ.bl || null,
      fsid: mSid ? mSid[1] : null,
      email: mEmail ? mEmail[1] : null,
      gaiaId: mGaia ? mGaia[1] : null,
      ts: Date.now(),
    };
    if (ctx.at) {
      acctCtxCache[acct] = ctx;
      saveAcctCtxCache();
      if (state.accounts[acct]) {
        if (ctx.email) state.accounts[acct].email = ctx.email;
        if (ctx.gaiaId) state.accounts[acct].gaiaId = ctx.gaiaId;
      }
    }
    return ctx;
  }

  async function batchRpc(acct, rpcid, innerArr, sourcePath) {
    if (state.captchaGate.active) throw new Error('CAPTCHA_GATE_ACTIVE');
    let ctx = await ensureAcctCtx(acct, false);
    if (!ctx?.at) return { status: 0, err: 'no_xsrf_token', parsed: null };
    const runOnce = async (c) => {
      const sp = sourcePath || `/u/${acct}/app`;
      const url =
        `/u/${acct}/_/BardChatUi/data/batchexecute` +
        `?rpcids=${encodeURIComponent(rpcid)}` +
        `&source-path=${encodeURIComponent(sp)}` +
        `&bl=${encodeURIComponent(c.bl || '')}` +
        `&f.sid=${encodeURIComponent(c.fsid || '')}` +
        `&hl=en&_reqid=${Math.floor(100000 + Math.random() * 800000)}&rt=c`;
      const freq = JSON.stringify([[[rpcid, JSON.stringify(innerArr), null, 'generic']]]);
      const body = `f.req=${encodeURIComponent(freq)}&at=${encodeURIComponent(c.at)}&`;
      const resp = await fetch(url, {
        method: 'POST',
        credentials: 'include',
        redirect: 'manual',
        headers: { 'content-type': 'application/x-www-form-urlencoded;charset=UTF-8' },
        body,
        signal: AbortSignal.timeout(12000),
      });
      if (resp.type === 'opaqueredirect') {
        triggerCaptchaGate(acct, `SORRY_REDIRECT_${rpcid}`);
        throw new Error('SORRY_REDIRECT');
      }
      if (resp.status === 429) {
        triggerCaptchaGate(acct, `HTTP_429_${rpcid}`);
        throw new Error('HTTP_429');
      }
      return { status: resp.status, text: await resp.text() };
    };
    let res = await runOnce(ctx);
    if (res.status === 400 || res.status === 401 || res.status === 403) {
      ctx = await ensureAcctCtx(acct, true);
      if (ctx?.at) res = await runOnce(ctx);
    }
    let parsed = null;
    for (const line of res.text.split('\n')) {
      if (line.startsWith('[[')) {
        try {
          for (const entry of JSON.parse(line)) {
            if (Array.isArray(entry) && entry[0] === 'wrb.fr' && entry[1] === rpcid && typeof entry[2] === 'string') {
              parsed = JSON.parse(entry[2]);
            }
          }
        } catch (_) {}
      }
    }
    return { status: res.status, parsed, err: res.status >= 400 ? `http_${res.status}` : null };
  }

  async function fetchAccountUsage(acct) {
    if (state.captchaGate.active) throw new Error('CAPTCHA_GATE_ACTIVE');
    const doFetch = async (sig) => {
      const qs = new URLSearchParams({
        query_signature: sig,
        variables: USAGE_QUERY_VARS,
      });
      return await fetch(
        `/u/${acct}/_/BardChatUi/graphql/schemas/GEMINI_WEB_GRAPHQL/executeQuery?${qs}`,
        {
          method: 'GET',
          credentials: 'same-origin',
          redirect: 'manual',
          headers: { Accept: 'application/json' },
          signal: AbortSignal.timeout(12000),
        }
      );
    };
    const parseUsageObj = (raw) => {
      try {
        const parsed = JSON.parse(raw);
        return Array.isArray(parsed) ? parsed[0] : parsed;
      } catch (_) {
        const m = raw.match(/\{\s*"data"[\s\S]*?"path":\s*\[\]\s*\}/);
        if (m) {
          try { return JSON.parse(m[0]); } catch (__) {}
        }
        return null;
      }
    };
    let resp = await doFetch(USAGE_QUERY_SIG);
    if (resp.type === 'opaqueredirect') {
      triggerCaptchaGate(acct, 'SORRY_REDIRECT_USAGE_GQL');
      throw new Error('SORRY_REDIRECT');
    }
    if (resp.status === 429) {
      triggerCaptchaGate(acct, 'HTTP_429_USAGE_GQL');
      throw new Error('HTTP_429');
    }
    let text = await resp.text();
    let firstObj = parseUsageObj(text);
    if (!resp.ok || !firstObj?.data?.viewer) {
      const nextSig = await discoverLiveUsageQuerySig();
      if (nextSig) {
        resp = await doFetch(nextSig);
        text = await resp.text();
        firstObj = parseUsageObj(text);
      }
    }
    const viewer = firstObj?.data?.viewer || null;
    const usage = viewer?.if_can_see_usage_limits?.rpcs?.getUsageInfo || null;
    const attrs = viewer?.status?.accountAttributes || null;
    const tier = usage?.subscriptionTier || null;
    const pools = Array.isArray(usage?.pools) ? usage.pools : [];
    const byType = {};
    for (const p of pools) {
      if (p?.poolType) {
        byType[p.poolType] = {
          percentageUsed: p.percentageUsed,
          remainingCredits: p.remainingCredits,
          windowRefreshesAt: p.gxu?.windowRefreshesAt || null,
        };
      }
    }
    let planLabel = 'Standard';
    if (tier === 'TIER2' || attrs?.isTier2ConsumerAccount) planLabel = 'AI Ultra';
    else if (tier === 'TIER1' || attrs?.isTier1ConsumerAccount) planLabel = 'AI Pro';
    else if (attrs?.isTierNeonConsumerAccount) planLabel = 'AI Plus';
    else if (attrs?.isDasherAccount) planLabel = 'Workspace';
    else if (tier) planLabel = tier;

    // Immutable account fingerprint (never include mutable remainingCredits, which
    // shifts mid-scan as active workers burn quota and breaks /u/9+ fallback detection).
    const fp = [
      tier || '',
      attrs?.isDasherAccount ? 'D' : 'C',
      byType.GXU_WEEKLY?.windowRefreshesAt || '',
      byType.GXU_FIVE_HOURLY?.windowRefreshesAt || '',
    ].join('|');

    return {
      acct,
      http: resp.status,
      tier,
      planLabel,
      isDasher: !!attrs?.isDasherAccount,
      hasPools: pools.length > 0,
      pools: byType,
      fingerprint: fp,
      err: firstObj?.errors?.[0]?.message || (resp.status >= 400 ? `http_${resp.status}` : null),
    };
  }

  async function scanAllQuotas(maxProbe = 15) {
    if (state.busy.quotaScan || state.captchaGate.active) return;
    state.busy.quotaScan = true;
    state.busy.currentOp = 'Updating quotas…';
    renderTopBar();
    try {
      const seenPoolFps = new Set();
      const seenGaiaIds = new Set();
      const discovered = [];
      for (let acct = 0; acct <= maxProbe; acct++) {
        if (state.captchaGate.active || state.destroyed) break;
        const res = await fetchAccountUsage(acct);
        const cachedGaia = acctCtxCache[acct]?.gaiaId || state.accounts[acct]?.gaiaId || null;
        if (acct > 0 && res.hasPools && res.fingerprint && seenPoolFps.has(res.fingerprint)) break;
        if (acct > 0 && cachedGaia && seenGaiaIds.has(cachedGaia)) break;
        if (acct > 0 && res.http >= 400 && !res.tier && !res.isDasher) break;

        // First time encountering an unknown high account slot without cached gaiaId/sessions:
        // verify /u/<acct>/app does not 302-redirect back to /u/0/app (which Google does for
        // out-of-range /u/9..15 indices). Never trigger CAPTCHA gate on a non-existent slot.
        if (acct > 0 && !cachedGaia && !state.accounts[acct] && acctSessions(acct).length === 0) {
          try {
            const chk = await fetch(`/u/${acct}/app`, { credentials: 'include', redirect: 'manual' });
            if (chk.type === 'opaqueredirect' || chk.status >= 300) break;
          } catch (_) {}
        }

        if (res.hasPools && res.fingerprint) seenPoolFps.add(res.fingerprint);
        if (cachedGaia) seenGaiaIds.add(cachedGaia);

        const prev = state.accounts[acct] || {};
        state.accounts[acct] = {
          acct,
          email: acctCtxCache[acct]?.email || prev.email || null,
          gaiaId: acctCtxCache[acct]?.gaiaId || prev.gaiaId || null,
          tier: res.tier,
          planLabel: res.planLabel,
          isDasher: res.isDasher,
          hasPools: res.hasPools,
          pools: res.pools,
          targetWorkers:
            typeof prev.targetWorkers === 'number'
              ? prev.targetWorkers
              : res.isDasher
              ? 0
              : acctSessions(acct).length,
          lastQuotaTs: Date.now(),
          err: res.err,
        };
        discovered.push(acct);
        renderAccounts();
        await sleep(450);
      }
      const maxAcct = discovered.length ? Math.max(...discovered) : -1;
      for (const k of Object.keys(state.accounts)) {
        if (Number(k) > maxAcct) delete state.accounts[k];
      }
      state.lastQuotaPollTs = Date.now();
      persistState();
      addLog('ok', `Refreshed quotas for ${discovered.length} accounts.`);
    } catch (e) {
      if (!/CAPTCHA|SORRY|429/.test(String(e))) addLog('err', `Quota poll error: ${e}`);
    } finally {
      state.busy.quotaScan = false;
      state.busy.currentOp = '';
      renderAll();
    }
  }

  function updateSessionFromTurn(sess, rpcRes) {
    const now = Math.floor(Date.now() / 1000);
    const t = rpcRes.parsed?.[0]?.[0];
    if (!t) {
      // Newly provisioned chats get their URL /u/<k>/app/<convId> seconds before the first
      // turn is committed to hNvQHb read-back storage. Don't flash ERROR: no_turn during warmup.
      const isFreshNoTurn = !rpcRes.err && !sess.respId && now - (sess.firstSeenTs || 0) < 120;
      if (isFreshNoTurn) {
        sess.err = null;
        sess.kind = 'IDLE';
        sess.lastStep = 'Initializing new worker…';
        sess.lastPollTs = now;
        return;
      }
      sess._noTurnStreak = (sess._noTurnStreak || 0) + 1;
      if (!rpcRes.err && sess.respId && sess._noTurnStreak < 2) {
        sess.lastPollTs = now;
        return;
      }
      sess.err = rpcRes.err || 'no_turn';
      sess.kind = 'ERROR';
      sess.lastPollTs = now;
      return;
    }
    sess._noTurnStreak = 0;
    const cand = t?.[3]?.[0]?.[0];
    const respId = t?.[0]?.[1] || null;
    const candState = cand?.[8] || null;
    const promptHead = String(t?.[2]?.[0]?.[0] || '').slice(0, 160);
    const detectedProj = extractProjectFromText(promptHead);
    if (detectedProj && !sess.project) sess.project = detectedProj;
    const respText = String(cand?.[1]?.[0] || '');
    const rawSteps = Array.isArray(cand?.[37]?.[1]) ? cand[37][1] : [];
    const steps = rawSteps.map((st, idx) => ({
      idx: idx + 1,
      title: String(st?.[6] || st?.[0]?.[0] || '').trim(),
    }));
    const stepCount = steps.length;
    const lastStep = stepCount > 0 ? steps[stepCount - 1].title : '';
    const rawTurn = JSON.stringify(t);
    const dlUrls = [
      ...new Set(rawTurn.match(/https:\/\/contribution\.usercontent\.google\.com\/download[^"\\]+/g) || []),
    ].map((u) => u.replace(/\\u003d/g, '=').replace(/\\u0026/g, '&'));
    const zipNames = [
      ...new Set(rawTurn.match(/[A-Za-z0-9._-]+\.zip/g) || []),
    ].filter((z) => !z.startsWith('u003d'));
    const tsSec = Array.isArray(t?.[4]) ? t[4][0] : sess.tsSec || null;
    const respTail = respText.slice(-300).replace(/\s+/g, ' ').trim();

    const changed =
      sess.respId !== respId ||
      sess.stepCount !== stepCount ||
      sess.lastStep !== lastStep ||
      JSON.stringify(sess.candState) !== JSON.stringify(candState);

    // Archive the outgoing turn BEFORE switching respId so resume/re-prompt never wipes prior steps or output!
    if (sess.respId && respId && sess.respId !== respId) {
      archiveCurrentTurn(sess);
    }

    if (sess.respId !== respId) sess.firstSeenTs = now;
    if (changed || !sess.lastChangeTs) sess.lastChangeTs = now;

    const silentSecs = now - sess.lastChangeTs;
    const isAcked = Boolean(respId && sess.ackedRespId === respId);
    const sameResp = Boolean(respId && sess.respId && String(sess.respId) === String(respId));
    // Never drop pending un-acked download URLs on a partial/truncated poll for the same respId!
    const effDlUrls =
      dlUrls.length > 0
        ? dlUrls
        : (sameResp && !isAcked && Array.isArray(sess.dlUrls) && sess.dlUrls.length > 0 ? sess.dlUrls.slice() : []);
    const effZipNames =
      zipNames.length > 0
        ? zipNames.slice(0, 6)
        : (sameResp && Array.isArray(sess.zipNames) && sess.zipNames.length > 0 ? sess.zipNames.slice(0, 6) : []);
    const hasDl = effDlUrls.length > 0;
    const wantsApproval = !hasDl && APPROVAL_TAIL_RE.test(respTail);
    const wantsResume =
      !hasDl && !wantsApproval && (RESUME_TAIL_RE.test(respTail) || RESUME_TAIL_RE.test(lastStep));

    let kind = 'UNKNOWN';
    if (candState && candState[0] === 2) {
      sess._unknownStreak = 0;
      if (hasDl && !isAcked) kind = 'DONE+DL';
      else if (wantsApproval) kind = 'APPROVAL';
      else if (wantsResume) kind = 'RESUME';
      else kind = 'IDLE';
    } else if (candState && candState[0] === 1) {
      sess._unknownStreak = 0;
      const thresh = (stepCount === 0 ? state.settings.zeroStepZombieMins : state.settings.zombieMins) * 60;
      kind = silentSecs >= thresh ? 'ZOMBIE' : 'WORKING';
    } else {
      // Never wipe a known WORKING/IDLE state to UNKNOWN on a single transient response glitch
      sess._unknownStreak = (sess._unknownStreak || 0) + 1;
      kind = (sess.kind && sess.kind !== 'UNKNOWN' && sess._unknownStreak < 3) ? sess.kind : 'UNKNOWN';
    }

    sess.respId = respId;
    if (promptHead) sess.promptHead = promptHead;
    sess.candState = candState;
    sess.stepCount = stepCount;
    sess.lastStep = lastStep;
    sess.steps = steps;
    sess.respTail = respTail;
    sess.respFull = respText.slice(-10000);
    sess.dlUrls = effDlUrls;
    sess.zipNames = effZipNames;
    sess.tsSec = tsSec;
    sess.lastPollTs = now;
    sess.err = null;
    sess.kind = kind;
    const curTurn = makeTurnHistoryEntry(sess);
    sess.history = mergeWorkerHistory(sess.history, curTurn ? [curTurn] : []);
  }

  async function fetchSessionFullHistory(key, maxTurns = 20) {
    const s = state.sessions[key];
    if (!s || !s.convId || s.kind === 'FREE' || state.captchaGate.active || state.destroyed) return;
    try {
      const r = await batchRpc(
        s.acct,
        'hNvQHb',
        [`c_${s.convId}`, maxTurns, null, 1, [0], [4], null, 1],
        `/u/${s.acct}/app/${s.convId}`
      );
      const turns = Array.isArray(r.parsed?.[0]) ? r.parsed[0] : [];
      if (!turns.length) return;
      const incoming = [];
      for (let i = turns.length - 1; i >= 0; i--) {
        const t = turns[i];
        const cand = t?.[3]?.[0]?.[0];
        const rid = t?.[0]?.[1] || null;
        if (!rid) continue;
        const promptHead = String(t?.[2]?.[0]?.[0] || '').slice(0, 200);
        const respText = String(cand?.[1]?.[0] || '');
        const rawSteps = Array.isArray(cand?.[37]?.[1]) ? cand[37][1] : [];
        const steps = rawSteps.map((st, idx) => ({
          idx: idx + 1,
          title: String(st?.[6] || st?.[0]?.[0] || '').trim(),
        }));
        const rawTurn = JSON.stringify(t);
        const zipNames = [...new Set(rawTurn.match(/[A-Za-z0-9._-]+\.zip/g) || [])]
          .filter((z) => !z.startsWith('u003d'))
          .slice(0, 6);
        const tsSec = Array.isArray(t?.[4]) ? Number(t[4][0]) : 0;
        const cs = cand?.[8] || null;
        const respTail = respText.slice(-300).replace(/\s+/g, ' ').trim();
        let tKind = cs && cs[0] === 1 ? 'WORKING' : cs && cs[0] === 2 ? 'DONE' : 'UNKNOWN';
        if (cs && cs[0] === 2) {
          if (zipNames.length > 0 && /contribution\.usercontent\.google\.com\/download/.test(rawTurn)) tKind = 'DONE+DL';
          else if (APPROVAL_TAIL_RE.test(respTail)) tKind = 'APPROVAL';
          else if (RESUME_TAIL_RE.test(respTail)) tKind = 'RESUME';
        }
        incoming.push({
          id: `turn:${rid}`,
          type: 'turn',
          ts: tsSec || Math.floor(Date.now() / 1000) - i * 60,
          updatedTs: tsSec || Math.floor(Date.now() / 1000),
          respId: String(rid),
          kind: tKind,
          promptHead,
          stepCount: steps.length,
          lastStep: steps.length ? steps[steps.length - 1].title : '',
          steps,
          respTail,
          respFull: respText.slice(-MAX_HISTORY_RESP_CHARS),
          zipNames,
        });
      }
      if (incoming.length) {
        s.history = mergeWorkerHistory(s.history, incoming);
        persistState();
        if (state.drawerKey === key) renderModals();
      }
    } catch (_) {}
  }

  async function pollAllSessions(singleKey = null, opts = null) {
    const force = Boolean(opts && opts.force);
    if (state.captchaGate.active || state.destroyed) return;
    if (!singleKey && state.busy.sessionPoll) return;
    if (!singleKey) state.busy.sessionPoll = true;
    state.busy.currentOp = singleKey ? `Polling ${singleKey}…` : 'Syncing worker statuses…';
    renderTopBar();
    try {
      let targets;
      if (singleKey) {
        const s = state.sessions[singleKey];
        targets = (s && s.convId && s.kind !== 'FREE') ? [s] : [];
      } else {
        const nowSec = Math.floor(Date.now() / 1000);
        const byAcct = {};
        for (const s of Object.values(state.sessions)) {
          if (!s.convId || s.kind === 'FREE') continue;
          // Skip sessions freshly pushed by the backend watcher (< 35s ago) unless force-refreshing
          if (!force && s.kind !== 'UNKNOWN' && s.lastPollTs && (nowSec - s.lastPollTs) < 35) continue;
          (byAcct[s.acct] ||= []).push(s);
        }
        targets = [];
        const accts = Object.keys(byAcct).map(Number).sort((a, b) => a - b);
        let idx = 0;
        while (true) {
          let any = false;
          for (const a of accts) {
            if (idx < byAcct[a].length) {
              targets.push(byAcct[a][idx]);
              any = true;
            }
          }
          if (!any) break;
          idx++;
        }
      }

      const newlyApprovals = [];
      const touchedAccts = new Set();
      for (let i = 0; i < targets.length; i++) {
        if (state.captchaGate.active || state.destroyed) break;
        const s = targets[i];
        const key = `${s.acct}:${s.convId}`;
        if (!state.sessions[key]) continue;
        try {
          const r = await batchRpc(
            s.acct,
            'hNvQHb',
            [`c_${s.convId}`, 1, null, 1, [0], [4], null, 1],
            `/u/${s.acct}/app/${s.convId}`
          );
          const prevKind = s.kind;
          updateSessionFromTurn(s, r);
          touchedAccts.add(s.acct);
          if (s.kind === 'APPROVAL') {
            newlyApprovals.push(s);
          }
          if (prevKind !== s.kind && prevKind !== 'UNKNOWN') {
            addLog(
              s.kind === 'DONE+DL' ? 'ok' : s.kind === 'ZOMBIE' || s.kind === 'APPROVAL' ? 'warn' : 'info',
              `${s.name} (u/${s.acct}): ${prevKind} -> ${s.kind}${s.lastStep ? ' · ' + s.lastStep.slice(0, 65) : ''}`
            );
          }
        } catch (e) {
          if (/CAPTCHA|SORRY|429/.test(String(e))) break;
          s.err = String(e);
          s.kind = 'ERROR';
        }
        if (i % 4 === 3 || i + 1 === targets.length) {
          for (const a of touchedAccts) reconcileAccountPool(a);
          renderSessions();
          renderTopBar();
          renderAccounts();
        }
        if (i + 1 < targets.length) await sleep(state.settings.spacingMs);
      }

      for (const a of touchedAccts) reconcileAccountPool(a);
      if (!singleKey) state.lastSessionPollTs = Date.now();
      persistState();

      for (const s of newlyApprovals) {
        enqueueAction({ type: 'APPROVE', acct: s.acct, convId: s.convId, name: s.name }, false);
      }
    } finally {
      if (!singleKey) state.busy.sessionPoll = false;
      state.busy.currentOp = '';
      renderAll();
    }
  }
