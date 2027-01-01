/* ============================================================================
 * fundamentals.js — 台股布林 v9.1
 * 1) 全市場 1,800+ 檔上市櫃個股關鍵基本面速覽（估值/營收/獲利/配息）
 * 2) 免 API Key 自動算「3 年本益比／淨值比河流便宜·合理·昂貴價」＋「財報排雷 4 燈（ROE/負債比/自由現金流/流動比）」
 * 3) 站內「✨ AI 一鍵基本面快評」（支援 Cloudflare Worker GEMINI_API_KEY 或本機免費 Gemini Key，免跳轉貼上）
 *    ＋ 保留 Antigravity 深度研究一鍵帶數據跳轉
 * ============================================================================ */
(function () {
  "use strict";

  const ANTIGRAVITY_FUND_URL =
    "https://antigravity.google.com/remote/d847f310-8808-4186-930e-72de743441d0?project=outside-of-project";
  const LOCAL_GEMINI_KEY_STORAGE = "tw_bb_gemini_key_v91";

  const CACHE_TTL_MS = 30 * 60 * 1000;
  const _cache = new Map();     // sid -> { ts, data }
  const _inFlight = new Set();
  const _aiCache = new Map();   // sid -> { ts, text, model, grounded, source }
  const _aiInFlight = new Set();

  const state = {
    subTab: "fund", // "fund" | "risk"
    activeId: "",
    activeName: "",
    searchText: "",
    errorMsg: "",
    aiError: "",
    showKeySetup: false
  };

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtYi(rawNtd) {
    const n = Number(rawNtd);
    if (!Number.isFinite(n)) return "-";
    const yi = n / 1e8;
    if (Math.abs(yi) >= 1000) return `${(yi / 10000).toFixed(2)}兆`;
    if (Math.abs(yi) >= 100) return `${yi.toFixed(0)}億`;
    if (Math.abs(yi) >= 10) return `${yi.toFixed(1)}億`;
    return `${yi.toFixed(2)}億`;
  }

  function fmtPx(p) {
    const n = Number(p);
    if (!Number.isFinite(n) || n <= 0) return "-";
    return n >= 1000 ? Math.round(n).toLocaleString() : (n >= 100 ? n.toFixed(1) : n.toFixed(2));
  }

  function fmtPct(v, showPlus = true) {
    const n = Number(v);
    if (!Number.isFinite(n)) return "-";
    return `${showPlus && n > 0 ? "+" : ""}${n.toFixed(1)}%`;
  }

  function quantile(sortedArr, q) {
    if (!sortedArr.length) return null;
    const pos = (sortedArr.length - 1) * q;
    const base = Math.floor(pos);
    const rest = pos - base;
    if (sortedArr[base + 1] !== undefined) {
      return sortedArr[base] + rest * (sortedArr[base + 1] - sortedArr[base]);
    }
    return sortedArr[base];
  }

  function dateToQuarterLabel(dtStr) {
    const s = String(dtStr || "").slice(0, 10);
    if (s.length < 7) return s;
    const y = s.slice(2, 4);
    const m = Number(s.slice(5, 7));
    const q = m <= 3 ? 1 : (m <= 6 ? 2 : (m <= 9 ? 3 : 4));
    return `${y}Q${q}`;
  }

  function getSavedLocalGeminiKey() {
    try { return (localStorage.getItem(LOCAL_GEMINI_KEY_STORAGE) || "").trim(); } catch (_) { return ""; }
  }

  function setSavedLocalGeminiKey(val) {
    try {
      const v = String(val || "").trim();
      if (v) localStorage.setItem(LOCAL_GEMINI_KEY_STORAGE, v);
      else localStorage.removeItem(LOCAL_GEMINI_KEY_STORAGE);
    } catch (_) {}
  }

  function resolveName(sid, ctx) {
    const id = String(sid || "").trim().toUpperCase();
    if (!id) return "";
    const evalList = (ctx && ctx.getEvaluated && ctx.getEvaluated()) || [];
    const hit = evalList.find(x => x.id === id);
    if (hit && hit.name) return hit.name;
    const dir = (ctx && ctx.getFullDirectory && ctx.getFullDirectory()) || [];
    const dRow = dir.find(r => String(r[0]) === id);
    if (dRow && dRow[1]) return String(dRow[1]);
    return state.activeId === id && state.activeName ? state.activeName : id;
  }

  async function fetchFinMind(dataset, sid, startDate) {
    const url = `https://api.finmindtrade.com/api/v4/data?dataset=${encodeURIComponent(dataset)}&data_id=${encodeURIComponent(sid)}&start_date=${encodeURIComponent(startDate)}`;
    const resp = await fetch(url);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const j = await resp.json();
    return Array.isArray(j && j.data) ? j.data : [];
  }

  async function fetchFundamentals(rawSid, rawName, ctx, forceRefresh = false) {
    const sid = String(rawSid || "").trim().toUpperCase();
    if (!sid) return;
    const sname = (rawName && rawName !== sid) ? rawName : resolveName(sid, ctx);

    state.activeId = sid;
    state.activeName = sname;
    state.errorMsg = "";
    state.aiError = "";

    const cached = _cache.get(sid);
    if (!forceRefresh && cached && (Date.now() - cached.ts < CACHE_TTL_MS)) {
      if (ctx && ctx.rerender) ctx.rerender();
      return;
    }
    if (_inFlight.has(sid)) {
      if (ctx && ctx.rerender) ctx.rerender();
      return;
    }

    _inFlight.add(sid);
    if (ctx && ctx.rerender) ctx.rerender();

    try {
      const now = new Date();
      const dPer3y = new Date(now.getTime() - 1120 * 86400_000).toISOString().slice(0, 10);
      const dRev   = new Date(now.getTime() - 480 * 86400_000).toISOString().slice(0, 10);
      const dFin   = new Date(now.getTime() - 560 * 86400_000).toISOString().slice(0, 10);
      const dBsCf  = new Date(now.getTime() - 420 * 86400_000).toISOString().slice(0, 10);
      const dDiv   = new Date(now.getTime() - 760 * 86400_000).toISOString().slice(0, 10);
      const dPx    = new Date(now.getTime() - 18 * 86400_000).toISOString().slice(0, 10);

      const evalList = (ctx && ctx.getEvaluated && ctx.getEvaluated()) || [];
      const inPool = evalList.find(x => x.id === sid) || null;

      const [perRows, revRows, finRows, bsRows, cfRows, divRows, pxRows] = await Promise.all([
        fetchFinMind("TaiwanStockPER", sid, dPer3y).catch(() => []),
        fetchFinMind("TaiwanStockMonthRevenue", sid, dRev).catch(() => []),
        fetchFinMind("TaiwanStockFinancialStatements", sid, dFin).catch(() => []),
        fetchFinMind("TaiwanStockBalanceSheet", sid, dBsCf).catch(() => []),
        fetchFinMind("TaiwanStockCashFlowsStatement", sid, dBsCf).catch(() => []),
        fetchFinMind("TaiwanStockDividend", sid, dDiv).catch(() => []),
        inPool ? Promise.resolve([]) : fetchFinMind("TaiwanStockPrice", sid, dPx).catch(() => [])
      ]);

      // Latest price (for stocks outside 160-stock pool too!)
      let livePrice = inPool && inPool.price > 0 ? inPool.price : null;
      let liveChgPct = inPool ? inPool.chgPct : null;
      if (!livePrice && pxRows.length) {
        const lastBar = pxRows[pxRows.length - 1];
        const prevBar = pxRows.length >= 2 ? pxRows[pxRows.length - 2] : null;
        if (lastBar && Number(lastBar.close) > 0) {
          livePrice = Number(lastBar.close);
          if (prevBar && Number(prevBar.close) > 0) {
            liveChgPct = +(((livePrice / Number(prevBar.close)) - 1) * 100).toFixed(2);
          }
        }
      }

      // 1) PE / PB / Yield + 1Y Band + 3Y River Quantiles
      const validPer = perRows.filter(r => r && (Number(r.PER) > 0 || Number(r.PBR) > 0));
      const latestPer = validPer.length ? validPer[validPer.length - 1] : null;
      const cutoff1y = new Date(now.getTime() - 370 * 86400_000).toISOString().slice(0, 10);
      const pe1yVals = validPer
        .filter(r => String(r.date || "") >= cutoff1y)
        .map(r => Number(r.PER))
        .filter(v => Number.isFinite(v) && v > 0 && v < 200);
      let peMin = null, peMax = null, pePosPct = null, peBandLabel = "";
      if (latestPer && Number(latestPer.PER) > 0 && pe1yVals.length >= 20) {
        const curPe = Number(latestPer.PER);
        peMin = +Math.min(...pe1yVals).toFixed(1);
        peMax = +Math.max(...pe1yVals).toFixed(1);
        pePosPct = peMax > peMin ? Math.max(0, Math.min(100, Math.round(((curPe - peMin) / (peMax - peMin)) * 100))) : 50;
        peBandLabel = pePosPct <= 30 ? "相對便宜" : (pePosPct >= 75 ? "歷史偏貴" : "合理區間");
      }

      // 2) Latest Monthly Revenue (MoM, YoY, YTD YoY)
      const revMap = new Map();
      for (const r of revRows) {
        const ry = Number(r.revenue_year);
        const rm = Number(r.revenue_month);
        const rv = Number(r.revenue);
        if (ry > 2000 && rm >= 1 && rm <= 12 && Number.isFinite(rv) && rv >= 0) {
          revMap.set(`${ry}-${String(rm).padStart(2, "0")}`, { ym: `${ry}-${String(rm).padStart(2, "0")}`, year: ry, month: rm, rev: rv });
        }
      }
      const revList = Array.from(revMap.values()).sort((a, b) => a.ym.localeCompare(b.ym));
      let latestRev = null, ytdYoy = null;
      if (revList.length) {
        const cur = revList[revList.length - 1];
        const prevM = revList.length >= 2 ? revList[revList.length - 2] : null;
        const prevY = revMap.get(`${cur.year - 1}-${String(cur.month).padStart(2, "0")}`);
        latestRev = {
          ym: cur.ym,
          rev: cur.rev,
          mom: (prevM && prevM.rev > 0) ? +(((cur.rev / prevM.rev) - 1) * 100).toFixed(1) : null,
          yoy: (prevY && prevY.rev > 0) ? +(((cur.rev / prevY.rev) - 1) * 100).toFixed(1) : null
        };
        let yCur = 0, yPrev = 0;
        for (let m = 1; m <= cur.month; m++) {
          const cObj = revMap.get(`${cur.year}-${String(m).padStart(2, "0")}`);
          const pObj = revMap.get(`${cur.year - 1}-${String(m).padStart(2, "0")}`);
          if (cObj) yCur += cObj.rev;
          if (pObj) yPrev += pObj.rev;
        }
        if (yPrev > 0) ytdYoy = +(((yCur / yPrev) - 1) * 100).toFixed(1);
      }

      // 3) Last 4 Quarters (Margins + EPS + Net Income)
      const qMap = new Map();
      for (const r of finRows) {
        const dt = String(r.date || "").slice(0, 10);
        if (!dt) continue;
        if (!qMap.has(dt)) qMap.set(dt, { date: dt, qLabel: dateToQuarterLabel(dt) });
        const q = qMap.get(dt);
        const tp = String(r.type || "");
        const val = Number(r.value);
        if (!Number.isFinite(val)) continue;
        if (tp === "Revenue") q.revenue = val;
        else if (tp === "GrossProfit") q.grossProfit = val;
        else if (tp === "OperatingIncome") q.opIncome = val;
        else if (tp === "IncomeAfterTaxes" || tp === "IncomeFromContinuingOperations") {
          if (q.netIncome == null || tp === "IncomeAfterTaxes") q.netIncome = val;
        } else if (tp === "EPS") q.eps = val;
      }
      const quarters = Array.from(qMap.values())
        .filter(q => q.revenue > 0 || q.eps != null)
        .sort((a, b) => a.date.localeCompare(b.date))
        .map(q => {
          const rev = q.revenue || 0;
          return {
            date: q.date,
            qLabel: q.qLabel,
            revenue: rev,
            netIncome: q.netIncome != null ? q.netIncome : null,
            gmPct: (rev > 0 && q.grossProfit != null) ? +((q.grossProfit / rev) * 100).toFixed(1) : null,
            omPct: (rev > 0 && q.opIncome != null) ? +((q.opIncome / rev) * 100).toFixed(1) : null,
            nmPct: (rev > 0 && q.netIncome != null) ? +((q.netIncome / rev) * 100).toFixed(1) : null,
            eps: q.eps != null ? +q.eps.toFixed(2) : null
          };
        });
      const last4Q = quarters.slice(-4);
      const ttmEps = last4Q.length === 4 && last4Q.every(q => q.eps != null)
        ? +last4Q.reduce((s, q) => s + q.eps, 0).toFixed(2)
        : null;
      const ttmNetIncome = last4Q.length === 4 && last4Q.every(q => q.netIncome != null)
        ? last4Q.reduce((s, q) => s + q.netIncome, 0)
        : null;
      const latestQ = last4Q.length ? last4Q[last4Q.length - 1] : null;
      const prevQ = last4Q.length >= 2 ? last4Q[last4Q.length - 2] : null;
      const gmQoq = (latestQ && prevQ && latestQ.gmPct != null && prevQ.gmPct != null)
        ? +(latestQ.gmPct - prevQ.gmPct).toFixed(1)
        : null;

      // 4) Balance Sheet & Cash Flow -> 4-Light Health Radar (ROE, Debt Ratio, FCF, Current Ratio)
      const bsDates = Array.from(new Set(bsRows.map(r => String(r.date || "").slice(0, 10)).filter(Boolean))).sort();
      const bsLatestDt = bsDates.length ? bsDates[bsDates.length - 1] : "";
      const bsMap = {};
      if (bsLatestDt) {
        for (const r of bsRows) {
          if (String(r.date || "").slice(0, 10) === bsLatestDt) {
            const v = Number(r.value);
            if (Number.isFinite(v)) bsMap[String(r.type || "")] = v;
          }
        }
      }
      const totalAssets = bsMap.TotalAssets || 0;
      const liabilities = bsMap.Liabilities || 0;
      const equity = bsMap.EquityAttributableToOwnersOfParent || bsMap.Equity || 0;
      const curAssets = bsMap.CurrentAssets || 0;
      const curLiab = bsMap.CurrentLiabilities || 0;

      const debtRatioPct = Number.isFinite(bsMap.Liabilities_per)
        ? +bsMap.Liabilities_per.toFixed(1)
        : (totalAssets > 0 && liabilities >= 0 ? +((liabilities / totalAssets) * 100).toFixed(1) : null);
      const currentRatioPct = (curAssets > 0 && curLiab > 0)
        ? +((curAssets / curLiab) * 100).toFixed(0)
        : null;
      const roePct = (ttmNetIncome != null && equity > 0)
        ? +((ttmNetIncome / equity) * 100).toFixed(1)
        : null;

      const cfDates = Array.from(new Set(cfRows.map(r => String(r.date || "").slice(0, 10)).filter(Boolean))).sort();
      const cfLatestDt = cfDates.length ? cfDates[cfDates.length - 1] : "";
      const cfMap = {};
      if (cfLatestDt) {
        for (const r of cfRows) {
          if (String(r.date || "").slice(0, 10) === cfLatestDt) {
            const v = Number(r.value);
            if (Number.isFinite(v)) cfMap[String(r.type || "")] = v;
          }
        }
      }
      const ocf = cfMap.CashFlowsFromOperatingActivities ?? cfMap.NetCashInflowFromOperatingActivities ?? null;
      const capex = cfMap.PropertyAndPlantAndEquipment ?? cfMap.CashProvidedByInvestingActivities ?? null;
      const fcf = (ocf != null && capex != null) ? (ocf + capex) : ocf;

      const isFinancial = /^(28|58)\d{2}$/.test(sid);
      const health = {
        dateLabel: bsLatestDt ? dateToQuarterLabel(bsLatestDt) : (cfLatestDt ? dateToQuarterLabel(cfLatestDt) : ""),
        isFinancial,
        roePct,
        debtRatioPct,
        currentRatioPct,
        ocf,
        fcf
      };

      // 5) 3-Year Fair Value River Band (PE River -> auto-fallback to PB River for cyclical/distorted PE)
      let fairValue = null;
      const pe3y = validPer.map(r => Number(r.PER)).filter(v => Number.isFinite(v) && v > 0 && v < 100).sort((a, b) => a - b);
      const pb3y = validPer.map(r => Number(r.PBR)).filter(v => Number.isFinite(v) && v > 0 && v < 30).sort((a, b) => a - b);
      const curPeVal = latestPer && Number(latestPer.PER) > 0 ? Number(latestPer.PER) : null;
      const curPbVal = latestPer && Number(latestPer.PBR) > 0 ? Number(latestPer.PBR) : null;

      if (ttmEps != null && ttmEps > 0 && pe3y.length >= 60) {
        const mLow = +quantile(pe3y, 0.20).toFixed(1);
        const mMid = +quantile(pe3y, 0.50).toFixed(1);
        const mHigh = +quantile(pe3y, 0.80).toFixed(1);
        const refPx = livePrice || (curPeVal ? +(curPeVal * ttmEps).toFixed(2) : null);
        const pLow = +(ttmEps * mLow).toFixed(2);
        const pMid = +(ttmEps * mMid).toFixed(2);
        const pHigh = +(ttmEps * mHigh).toFixed(2);
        const isDistorted = mMid > 45 || (refPx && (pMid > refPx * 2.2 || pMid < refPx * 0.4));
        if (mHigh > mLow && mMid > 0 && !isDistorted) {
          const posPct = refPx ? Math.max(0, Math.min(100, Math.round(((refPx - pLow) / Math.max(0.01, pHigh - pLow)) * 100))) : 50;
          const diffMidPct = refPx && pMid > 0 ? +(((refPx / pMid) - 1) * 100).toFixed(1) : null;
          fairValue = {
            method: "3年本益比河流",
            unit: "倍",
            mLow, mMid, mHigh,
            pLow, pMid, pHigh,
            refPx, posPct, diffMidPct
          };
        }
      }
      if (!fairValue && curPbVal && livePrice && pb3y.length >= 60) {
        const bvps = livePrice / curPbVal;
        const mLow = +quantile(pb3y, 0.20).toFixed(2);
        const mMid = +quantile(pb3y, 0.50).toFixed(2);
        const mHigh = +quantile(pb3y, 0.80).toFixed(2);
        if (mHigh > mLow && bvps > 0) {
          const pLow = +(bvps * mLow).toFixed(2);
          const pMid = +(bvps * mMid).toFixed(2);
          const pHigh = +(bvps * mHigh).toFixed(2);
          const posPct = Math.max(0, Math.min(100, Math.round(((livePrice - pLow) / Math.max(0.01, pHigh - pLow)) * 100)));
          const diffMidPct = pMid > 0 ? +(((livePrice / pMid) - 1) * 100).toFixed(1) : null;
          fairValue = {
            method: "3年淨值比河流",
            unit: "xPB",
            mLow, mMid, mHigh,
            pLow, pMid, pHigh,
            refPx: livePrice, posPct, diffMidPct
          };
        }
      }

      // 6) Latest Dividend
      const divs = divRows
        .map(r => ({
          year: String(r.year || "").trim(),
          cash: +((Number(r.CashEarningsDistribution) || 0) + (Number(r.CashStatutorySurplus) || 0)).toFixed(2),
          stock: +((Number(r.StockEarningsDistribution) || 0) + (Number(r.StockStatutorySurplus) || 0)).toFixed(2),
          exDate: String(r.CashExDividendTradingDate || r.StockExDividendTradingDate || r.date || "").slice(0, 10)
        }))
        .filter(d => d.cash > 0 || d.stock > 0);
      const latestDiv = divs.length ? divs[divs.length - 1] : null;

      _cache.set(sid, {
        ts: Date.now(),
        data: {
          sid, sname,
          livePrice, liveChgPct,
          per: latestPer ? {
            date: String(latestPer.date || "").slice(0, 10),
            pe: curPeVal ? +curPeVal.toFixed(1) : null,
            pb: curPbVal ? +curPbVal.toFixed(2) : null,
            yieldPct: Number(latestPer.dividend_yield) >= 0 ? +Number(latestPer.dividend_yield).toFixed(2) : null,
            peMin, peMax, pePosPct, peBandLabel
          } : null,
          latestRev,
          ytdYoy,
          last4Q,
          latestQ,
          ttmEps,
          gmQoq,
          health,
          fairValue,
          latestDiv
        }
      });
    } catch (err) {
      state.errorMsg = err && err.message ? err.message : "抓取基本面失敗";
    } finally {
      _inFlight.delete(sid);
      if (ctx && ctx.rerender) ctx.rerender();
    }
  }

  function evaluateHealthLights(h) {
    if (!h) return { items: [], greens: 0, reds: 0 };
    const items = [];
    // 1) ROE
    if (h.roePct != null) {
      const lv = h.roePct >= 15 ? "ok" : (h.roePct >= 8 ? "warn" : "bad");
      items.push({ lbl: "近4季ROE", val: `${h.roePct}%`, tag: lv === "ok" ? "🟢 優良" : (lv === "warn" ? "🟡 普通" : "🔴 偏弱"), lv });
    } else {
      items.push({ lbl: "近4季ROE", val: "-", tag: "—", lv: "muted" });
    }
    // 2) Debt Ratio
    if (h.debtRatioPct != null) {
      if (h.isFinancial) {
        items.push({ lbl: "負債比", val: `${h.debtRatioPct}%`, tag: "🏦 金融業", lv: "warn" });
      } else {
        const lv = h.debtRatioPct < 50 ? "ok" : (h.debtRatioPct <= 70 ? "warn" : "bad");
        items.push({ lbl: "負債比", val: `${h.debtRatioPct}%`, tag: lv === "ok" ? "🟢 穩健" : (lv === "warn" ? "🟡 留意" : "🔴 偏高"), lv });
      }
    } else {
      items.push({ lbl: "負債比", val: "-", tag: "—", lv: "muted" });
    }
    // 3) Free Cash Flow
    if (h.fcf != null) {
      let lv = "ok", tag = "🟢 進帳";
      if (h.ocf != null && h.ocf < 0) { lv = "bad"; tag = "🔴 失血"; }
      else if (h.fcf < 0) { lv = "warn"; tag = "🟡 擴產中"; }
      items.push({ lbl: "自由現金流", val: fmtYi(h.fcf), tag, lv });
    } else {
      items.push({ lbl: "自由現金流", val: "-", tag: "—", lv: "muted" });
    }
    // 4) Current Ratio
    if (h.currentRatioPct != null) {
      const lv = h.currentRatioPct >= 150 ? "ok" : (h.currentRatioPct >= 100 ? "warn" : "bad");
      items.push({ lbl: "流動比", val: `${h.currentRatioPct}%`, tag: lv === "ok" ? "🟢 充裕" : (lv === "warn" ? "🟡 尚可" : "🔴 吃緊"), lv });
    } else {
      items.push({ lbl: "流動比", val: "-", tag: h.isFinancial ? "🏦 金融" : "—", lv: "muted" });
    }
    const greens = items.filter(x => x.lv === "ok").length;
    const reds = items.filter(x => x.lv === "bad").length;
    return { items, greens, reds };
  }

  function buildQuickVerdict(data) {
    if (!data) return null;
    const revUp = data.latestRev && data.latestRev.yoy != null && data.latestRev.yoy >= 10;
    const revDn = data.latestRev && data.latestRev.yoy != null && data.latestRev.yoy <= -10;
    const gmUp = data.gmQoq != null && data.gmQoq > 0;
    const fvCheap = data.fairValue && data.fairValue.diffMidPct != null && data.fairValue.diffMidPct <= -10;
    const fvHigh = data.fairValue && data.fairValue.diffMidPct != null && data.fairValue.diffMidPct >= 18;
    const epsNeg = (data.ttmEps != null && data.ttmEps < 0) || (data.latestQ && data.latestQ.eps != null && data.latestQ.eps < 0);

    if (epsNeg) return { txt: "⚠️ 近期虧損（EPS 為負），屬題材轉機股，操作須嚴守技術停損" };
    if (revUp && gmUp) return { txt: `🔥 營運動能強：營收年增 ${fmtPct(data.latestRev.yoy)} ＋ 毛利率季升${fvHigh ? "（目前高於合理價，切忌盲追）" : "，基本面有撐"}` };
    if (revUp && fvCheap) return { txt: `💎 成長＋折價：營收年增 ${fmtPct(data.latestRev.yoy)} 且低於 3 年合理價（${fmtPct(data.fairValue.diffMidPct)}）` };
    if (revDn) return { txt: `📉 營收轉弱（年減 ${fmtPct(data.latestRev.yoy)}），留意獲利下修風險` };
    if (fvHigh) return { txt: `⚡ 目前股價高於 3 年合理價 ${fmtPct(data.fairValue.diffMidPct)}，進場須看籌碼與量能保護` };
    return { txt: `📋 基本面表現穩健${data.per && data.per.peBandLabel ? ` · 近一年本益比處${data.per.peBandLabel}` : ""}` };
  }

  function buildAiPrompt(sid, sname, data, st, isConciseInApp = true) {
    const lines = [
      isConciseInApp
        ? `你是台灣頂尖買方法人研究員，請用繁體中文給 ${sid} ${sname} 一份精簡但切中要害的基本面快評（總字數約 320–450 字，不要廢話）。`
        : `幫我用法人方法論分析 ${sid} ${sname} 的基本面與合理估值：`
    ];
    const px = (st && st.price > 0) ? st.price : (data && data.livePrice);
    const chg = st ? st.chgPct : (data && data.liveChgPct);
    if (px > 0) {
      lines.push(`- 現價 ${fmtPx(px)}${chg != null ? ` (${chg >= 0 ? "+" : ""}${chg}%)` : ""}${st && st.dBias != null ? `｜20MA乖離 ${st.dBias >= 0 ? "+" : ""}${st.dBias}%｜5日外資 ${st.foreign5dLots >= 0 ? "+" : ""}${st.foreign5dLots}張 / 投信 ${st.trust5dLots >= 0 ? "+" : ""}${st.trust5dLots}張` : ""}`);
    }
    if (data && data.per) {
      lines.push(`- 估值：PE ${data.per.pe ?? "-"}（1年 ${data.per.peMin ?? "-"}～${data.per.peMax ?? "-"}）、PB ${data.per.pb ?? "-"}、殖利率 ${data.per.yieldPct != null ? data.per.yieldPct + "%" : "-"}`);
    }
    if (data && data.fairValue) {
      const fv = data.fairValue;
      lines.push(`- ${fv.method}：便宜價 ${fmtPx(fv.pLow)} / 合理價 ${fmtPx(fv.pMid)} / 昂貴價 ${fmtPx(fv.pHigh)}（現價距合理價 ${fmtPct(fv.diffMidPct)}）`);
    }
    if (data && data.latestRev) {
      lines.push(`- 月營收（${data.latestRev.ym}）：${fmtYi(data.latestRev.rev)}（MoM ${fmtPct(data.latestRev.mom)} / YoY ${fmtPct(data.latestRev.yoy)}｜累計YoY ${fmtPct(data.ytdYoy)}）`);
    }
    if (data && data.latestQ) {
      lines.push(`- 季報（${data.latestQ.qLabel}）：EPS ${data.latestQ.eps ?? "-"}（TTM ${data.ttmEps ?? "-"}）、毛利 ${data.latestQ.gmPct ?? "-"}%、營益 ${data.latestQ.omPct ?? "-"}%、淨利 ${data.latestQ.nmPct ?? "-"}%`);
    }
    if (data && data.health) {
      const h = data.health;
      lines.push(`- 財務體質：ROE ${h.roePct ?? "-"}%、負債比 ${h.debtRatioPct ?? "-"}%、自由現金流 ${fmtYi(h.fcf)}、流動比 ${h.currentRatioPct ?? "-"}%`);
    }
    if (isConciseInApp) {
      lines.push("");
      lines.push("請嚴格依以下 4 個小標條列回覆（每點 2–3 句）：");
      lines.push("【1. 一句話定調】目前是成長加速、景氣谷底翻轉、還是高檔估值過熱？");
      lines.push("【2. 產業催化與財報重點】核心產品/題材動能，及近期營收與三率變化代表什麼？");
      lines.push("【3. 合理價位判斷】結合目前河流估值與獲利趨勢，哪個區間具安全邊際？");
      lines.push("【4. 最大風險與排雷】最需要緊盯的 1–2 個利空或財報風險點。");
    } else {
      lines.push("請給我完整重點：1) 產業動能與營收/毛利趨勢 2) 三情境 EPS 與合理價位 3) 最大風險與財報排雷。");
    }
    return lines.join("\n");
  }

  function formatAiTextToHtml(rawText) {
    const safe = esc(String(rawText || "").trim());
    return safe
      .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
      .replace(/^(【[^】]+】|###\s*.+)$/gm, m => `<div class="ai-h">${m.replace(/^###\s*/, "")}</div>`)
      .replace(/\n{2,}/g, "<br><br>")
      .replace(/\n/g, "<br>");
  }

  function buildLocalFundamentalReview(sid, sname, data, st, fallbackReason = "") {
    const px = (st && st.price > 0) ? st.price : (data && data.livePrice);
    const per = data && data.per;
    const rev = data && data.latestRev;
    const lq = data && data.latestQ;
    const fv = data && data.fairValue;
    const h = data && data.health;
    const qs = Array.isArray(data && data.quarters) ? data.quarters : [];
    const tp = st && st.tradePlan;

    // 判斷是否為低毛利高週轉型（通路/代工/營建等）
    const isLowMarginDist = lq && lq.gmPct != null && lq.gmPct > 0 && lq.gmPct < 8.5;
    const revYoY = rev && rev.yoy != null ? rev.yoy : null;
    const diffMid = fv && fv.diffMidPct != null ? fv.diffMidPct : null;
    const epsNeg = (data && data.ttmEps != null && data.ttmEps < 0) || (lq && lq.eps != null && lq.eps < 0);

    // 1. 一句話定調
    let s1 = "";
    if (epsNeg) {
      s1 = `${sname}(${sid}) 目前仍處虧損（TTM EPS ${data?.ttmEps ?? "-"}），屬題材轉機股而非基本面保護股，操作須嚴守技術防守位、切忌攤平。`;
    } else if (revYoY != null && revYoY >= 25 && diffMid != null && diffMid <= -15) {
      s1 = `${sname}(${sid}) 屬於「高成長＋顯著折價」格局：營收年增 ${fmtPct(revYoY)} 爆發加速，股價卻較 3 年合理價折價 ${fmtPct(diffMid)}，具備基本面安全邊際與估值修復空間。`;
    } else if (revYoY != null && revYoY >= 15 && diffMid != null && diffMid >= 18) {
      s1 = `${sname}(${sid}) 屬「強成長但估值偏貴」型態：營運動能強勁（年增 ${fmtPct(revYoY)}），但股價已高於 3 年合理價 ${fmtPct(diffMid)}，順勢操作不盲追長紅。`;
    } else if (revYoY != null && revYoY >= 10) {
      s1 = `${sname}(${sid}) 處於營運動能擴張期（月營收年增 ${fmtPct(revYoY)}），搭配${data?.gmQoq > 0 ? "毛利率季升" : "獲利維持正成長"}，基本面具支撐。`;
    } else if (revYoY != null && revYoY <= -10) {
      s1 = `${sname}(${sid}) 營收年減 ${fmtPct(revYoY)} 呈現動能放緩，屬景氣修正或整理階段，宜等月營收翻正與均線轉強再評估。`;
    } else {
      s1 = `${sname}(${sid}) 基本面維持穩健中性${fv && diffMid != null ? `，現價距 3 年合理價 ${fmtPct(diffMid)}` : ""}，進出場節奏以籌碼與布林位置為主。`;
    }

    // 2. 財報與獲利重點
    const p2Parts = [];
    if (rev) {
      p2Parts.push(`${rev.ym} 月營收 ${fmtYi(rev.rev)}（YoY ${fmtPct(rev.yoy)}${rev.mom != null ? `、MoM ${fmtPct(rev.mom)}` : ""}${data?.ytdYoy != null ? `，累計年增 ${fmtPct(data.ytdYoy)}` : ""}）`);
    }
    if (qs.length >= 2) {
      const recentQ = qs.slice(-4);
      const epsSeq = recentQ.map(q => `${q.qLabel} ${q.eps ?? "-"}`).join(" → ");
      const firstE = recentQ[0].eps, lastE = recentQ[recentQ.length - 1].eps;
      const trendTxt = (firstE != null && lastE != null)
        ? (lastE > firstE * 1.2 ? "呈現明顯逐季加速" : (lastE < firstE * 0.8 ? "呈現逐季滑落" : "表現相對平穩"))
        : "";
      p2Parts.push(`近 4 季 EPS 軌跡：${epsSeq}（TTM ${data?.ttmEps ?? "-"} 元${trendTxt ? `，${trendTxt}` : ""}）`);
    } else if (lq) {
      p2Parts.push(`最新季報 ${lq.qLabel} EPS ${lq.eps ?? "-"} 元（TTM ${data?.ttmEps ?? "-"} 元）`);
    }
    if (lq && lq.gmPct != null) {
      p2Parts.push(`三率為毛利 ${lq.gmPct}%${data?.gmQoq != null ? `（季變動 ${fmtPct(data.gmQoq)}）` : ""} / 營益 ${lq.omPct ?? "-"}% / 淨利 ${lq.nmPct ?? "-"}%${isLowMarginDist ? "，屬低毛利高週轉商業模式，獲利關鍵在營收規模與費用控管" : ""}`);
    }
    const s2 = p2Parts.length ? p2Parts.join("；") + "。" : "暫無最新完整財報明細，可先搭配上方月營收與技術線圖追蹤。";

    // 3. 合理價位判斷
    const p3Parts = [];
    if (fv && fv.pLow > 0 && fv.pMid > 0) {
      p3Parts.push(`依 ${fv.method || "3年本益比河流"} 估算，便宜價 **${fmtPx(fv.pLow)}**、合理價 **${fmtPx(fv.pMid)}**、昂貴價 **${fmtPx(fv.pHigh)}**`);
      if (px > 0 && diffMid != null) {
        if (px <= fv.pLow) p3Parts.push(`現價 ${fmtPx(px)} 已落入便宜區間下方（折價 ${fmtPct(diffMid)}），中長線具估值保護，但仍須確認量縮止跌不破前低`);
        else if (px <= fv.pMid) p3Parts.push(`現價 ${fmtPx(px)} 位於便宜～合理區間（折價 ${fmtPct(diffMid)}），回測支撐分批布局的風險報酬較佳`);
        else if (px <= fv.pHigh) p3Parts.push(`現價 ${fmtPx(px)} 處於合理～昂貴區間（溢價 ${fmtPct(diffMid)}），宜守日 K 8MA 移動停利，不宜重押追高`);
        else p3Parts.push(`現價 ${fmtPx(px)} 已突破昂貴區（溢價 ${fmtPct(diffMid)}），高檔乖離大，嚴防利多出盡回檔`);
      }
    } else if (per && per.pe != null) {
      p3Parts.push(`目前本益比 ${per.pe} 倍（近 1 年區間 ${per.peMin ?? "-"}～${per.peMax ?? "-"} 倍）、股價淨值比 ${per.pb ?? "-"} 倍`);
    }
    if (per && per.yieldPct != null && per.yieldPct > 0) {
      p3Parts.push(`殖利率約 ${per.yieldPct}%${data?.dividend?.cash ? `（近期現金股息 ${data.dividend.cash} 元）` : ""}`);
    }
    if (tp && tp.entryLow > 0) {
      p3Parts.push(`搭配技術面參考進場區 **${fmtPx(tp.entryLow)}～${fmtPx(tp.entryHigh)}**、防守位 **${fmtPx(tp.stopLoss)}**`);
    }
    const s3 = p3Parts.length ? p3Parts.join("；") + "。" : "目前缺乏完整河流估值資料，建議以技術面布林下軌／月線作為防守參考。";

    // 4. 最大風險與排雷
    const risks = [];
    if (h) {
      if (h.debtRatioPct != null && h.debtRatioPct > 70 && !h.isFinancial) {
        risks.push(
          isLowMarginDist
            ? `負債比 ${h.debtRatioPct}% 偏高（低毛利高週轉／通路或代工業受營收激增推升應付與短期借款屬常態，但須緊盯利率變動與流動比 ${h.currentRatioPct ?? "-"}% 是否跌破 100%）`
            : `負債比高達 ${h.debtRatioPct}%，須留意財務槓桿與升息／景氣反轉時的償債壓力`
        );
      }
      if (h.fcf != null && h.fcf < 0) {
        risks.push(
          (revYoY != null && revYoY >= 20 && isLowMarginDist)
            ? `自由現金流 ${fmtYi(h.fcf)} 呈現流出：高速成長期應收帳款與備貨存貨墊高營運資金，須追蹤下季營業現金流是否轉正、防範呆帳或庫存跌價`
            : `自由現金流為負（${fmtYi(h.fcf)}），若非明確擴產投資，須提防獲利含金量不足與現金增資稀釋風險`
        );
      }
      if (h.currentRatioPct != null && h.currentRatioPct < 100 && !h.isFinancial) {
        risks.push(`流動比 ${h.currentRatioPct}% 低於 100%，短期資金週轉偏緊`);
      }
      if (h.roePct != null && h.roePct < 8 && !epsNeg) {
        risks.push(`近 4 季 ROE 僅 ${h.roePct}% 偏低，資本運用效率不足`);
      }
    }
    if (st && st.dBias != null && st.dBias >= 15) {
      risks.push(`技術面 20MA 正乖離達 +${st.dBias}%，短線過熱追高易挨震盪洗盤`);
    }
    if (!risks.length) {
      risks.push(`財報四大體質無明顯紅燈（ROE ${h?.roePct ?? "-"}%、負債比 ${h?.debtRatioPct ?? "-"}%），後續重點追蹤月營收年增能否延續與法人籌碼是否轉賣`);
    }
    const s4 = risks.map((r, i) => `${i + 1}) ${r}`).join("\n");

    const text = [
      `【1. 一句話定調】\n${s1}`,
      `【2. 財報與獲利重點】\n${s2}`,
      `【3. 合理價位判斷】\n${s3}`,
      `【4. 最大風險與排雷】\n${s4}`,
    ].join("\n\n");

    return {
      ok: true,
      model: "站內量化快評引擎",
      grounded: false,
      isLocalFallback: true,
      fallbackReason,
      text,
      source: "local_engine",
    };
  }

  async function callDirectGemini(apiKey, promptText) {
    // 2026/2027 Google AI Studio 免費層實際高配額模型（flash-lite 優先免浪費搜尋額度，再試 3.8-flash / 4-hydrogen）
    const modelPlan = [
      { id: "gemini-3.5-flash-lite", trySearch: [false] },
      { id: "gemini-3.8-flash", trySearch: [true, false] },
      { id: "gemini-4-hydrogen", trySearch: [false] },
      { id: "gemini-3.1-flash-lite", trySearch: [false] },
      { id: "gemini-2.5-flash-lite", trySearch: [false] },
    ];
    let lastErr = "Gemini 呼叫失敗";

    const tryModel = async (model, searchModes = [false]) => {
      for (const useSearch of searchModes) {
        try {
          const body = {
            contents: [{ role: "user", parts: [{ text: promptText }] }],
            generationConfig: { temperature: 0.35, maxOutputTokens: 1200 }
          };
          if (useSearch) body.tools = [{ google_search: {} }];
          const resp = await fetch(
            `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent`,
            {
              method: "POST",
              headers: {
                "Content-Type": "application/json",
                "x-goog-api-key": apiKey
              },
              body: JSON.stringify(body)
            }
          );
          const j = await resp.json().catch(() => ({}));
          if (!resp.ok) {
            lastErr = (j && j.error && j.error.message) ? j.error.message : `HTTP ${resp.status}`;
            // 404 / deprecated -> skip remaining searchModes on same model
            if (resp.status === 404 || /no longer available|not found/i.test(lastErr)) break;
            // 429 on search grounding -> retry without search; 429 without search -> move to next model
            continue;
          }
          const parts = (j && j.candidates && j.candidates[0] && j.candidates[0].content && j.candidates[0].content.parts) || [];
          const text = parts.map(p => (p && p.text) || "").join("").trim();
          if (text) return { ok: true, model, grounded: useSearch, text, source: "local_key" };
        } catch (err) {
          lastErr = err && err.message ? err.message : "連線失敗";
        }
      }
      return null;
    };

    const triedIds = new Set();
    for (const item of modelPlan) {
      triedIds.add(item.id);
      const hit = await tryModel(item.id, item.trySearch);
      if (hit) return hit;
    }

    // Dynamic auto-discovery fallback（含免費獨立配額的 gemma / flash-lite / hydrogen）
    try {
      const mr = await fetch("https://generativelanguage.googleapis.com/v1beta/models", {
        headers: { "x-goog-api-key": apiKey }
      });
      if (mr.ok) {
        const mj = await mr.json().catch(() => ({}));
        const avail = (Array.isArray(mj && mj.models) ? mj.models : [])
          .filter(x => Array.isArray(x.supportedGenerationMethods) && x.supportedGenerationMethods.includes("generateContent"))
          .map(x => String(x.name || "").replace(/^models\//, ""))
          .filter(n => /(gemini.*(flash|hydrogen)|gemma)/i.test(n) && !/tts|image|audio|embedding|live/i.test(n) && !triedIds.has(n))
          .reverse();
        for (const m of avail.slice(0, 3)) {
          const hit = await tryModel(m, [false]);
          if (hit) return hit;
        }
      }
    } catch (_) {}

    return { ok: false, error: lastErr };
  }

  async function runInAppAiAnalysis(sid, ctx, force = false) {
    if (!sid || _aiInFlight.has(sid)) return;
    const cachedAi = _aiCache.get(sid);
    if (!force && cachedAi && !cachedAi.isLocalFallback && (Date.now() - cachedAi.ts < 6 * 3600 * 1000)) {
      if (ctx && ctx.rerender) ctx.rerender();
      return;
    }

    const sname = resolveName(sid, ctx);
    const cachedFund = _cache.get(sid);
    const data = cachedFund ? cachedFund.data : null;
    const evalList = (ctx && ctx.getEvaluated && ctx.getEvaluated()) || [];
    const st = evalList.find(x => x.id === sid) || null;
    const promptText = buildAiPrompt(sid, sname, data, st, true);

    const workerBase = (ctx && ctx.getWorkerUrl && ctx.getWorkerUrl()) || "";
    const localKey = getSavedLocalGeminiKey();

    state.aiError = "";
    _aiInFlight.add(sid);
    if (ctx && ctx.rerender) ctx.rerender();

    try {
      let result = null;

      // 1) 優先走 Cloudflare Worker 安全代理
      if (workerBase) {
        try {
          const resp = await fetch(`${workerBase}/?aifund=1`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ sid, sname, prompt: promptText, force })
          });
          const j = await resp.json().catch(() => null);
          if (resp.ok && j && j.ok && j.text) {
            result = { ok: true, text: j.text, model: j.model || "gemini", grounded: !!j.grounded, source: "worker" };
          } else if (j && j.code === "NO_KEY") {
            result = null;
          } else if (!localKey && j && j.error && resp.status >= 500) {
            result = { ok: false, error: j.error };
          }
        } catch (_) {
          result = null;
        }
      }

      // 2) 若 Worker 未回傳結果，使用瀏覽器本機保存的 Gemini Key 直連
      if (!result && localKey) {
        result = await callDirectGemini(localKey, promptText);
      }

      if (result && result.ok && result.text) {
        _aiCache.set(sid, { ts: Date.now(), ...result });
        state.showKeySetup = false;
      } else {
        // 3) 若 Gemini 免費額度達上限 (429 quota) 或未設 Key，自動切換站內量化快評引擎，永不空白報錯！
        const rawErr = (result && result.error) || "";
        const isQuota = /quota|rate.?limit|429|resource.?exhausted/i.test(rawErr);
        const reason = !localKey
          ? "未設 Gemini Key，已先產出站內量化快評（設定個人 Gmail 免費 Key 可升級聯網 AI）"
          : (isQuota
              ? "Gemini API 免費額度已滿（常見於當日用完或非個人 Gmail / 帳單未啟用），已自動切換站內量化快評；完整聯網深度研究請點右側「🚀 帶數據開 Antigravity」"
              : `Gemini 暫時無回應（${rawErr.slice(0, 80)}），已自動切換站內量化快評`);
        const localRes = buildLocalFundamentalReview(sid, sname, data, st, reason);
        _aiCache.set(sid, { ts: Date.now(), ...localRes });
        if (!localKey) state.showKeySetup = true;
      }
    } finally {
      _aiInFlight.delete(sid);
      if (ctx && ctx.rerender) ctx.rerender();
    }
  }

  function getQuickPickList(ctx) {
    const out = [];
    const seen = new Set();
    const evalList = (ctx && ctx.getEvaluated && ctx.getEvaluated()) || [];
    const add = (id, name) => {
      if (!id || seen.has(id) || out.length >= 8) return;
      seen.add(id);
      out.push({ id, name: name || resolveName(id, ctx) });
    };
    if (ctx && ctx.getHeldIds) ctx.getHeldIds().forEach(id => add(id));
    if (ctx && ctx.getFavorites) ctx.getFavorites().forEach(id => add(id));
    ["2330", "2454", "2317", "2382", "3017", "6285", "3715"].forEach(id => {
      const hit = evalList.find(x => x.id === id);
      add(id, hit ? hit.name : "");
    });
    return out;
  }

  function searchStocksForFund(rawQ, ctx) {
    const q = String(rawQ || "").trim().toLowerCase();
    if (!q) return [];
    const out = [];
    const seen = new Set();
    const add = (id, name, mkt) => {
      if (!id || seen.has(id) || out.length >= 8) return;
      seen.add(id);
      out.push({ id, name: name || id, mkt: mkt || "" });
    };
    const evalList = (ctx && ctx.getEvaluated && ctx.getEvaluated()) || [];
    evalList.forEach(s => {
      if (`${s.id} ${s.name}`.toLowerCase().includes(q)) add(s.id, s.name, s.market);
    });
    const dir = (ctx && ctx.getFullDirectory && ctx.getFullDirectory()) || [];
    if (out.length < 8 && dir.length) {
      for (const r of dir) {
        const sid = String(r[0] || ""), sn = String(r[1] || "");
        if (sid.toLowerCase().startsWith(q) || sn.toLowerCase().startsWith(q)) add(sid, sn, r[2] === 1 ? "tpex" : "twse");
        if (out.length >= 8) break;
      }
      if (out.length < 8) {
        for (const r of dir) {
          const sid = String(r[0] || ""), sn = String(r[1] || "");
          if (`${sid} ${sn}`.toLowerCase().includes(q)) add(sid, sn, r[2] === 1 ? "tpex" : "twse");
          if (out.length >= 8) break;
        }
      }
    }
    const upQ = rawQ.trim().toUpperCase();
    if ((/^[1-9]\d{3}$/.test(upQ) || /^00\d{2,4}[A-Z]?$/.test(upQ)) && !seen.has(upQ)) add(upQ, upQ, "");
    return out;
  }

  function buildSearchChipsHtml(rawText, sid, quickPicks, ctx) {
    const q = String(rawText || "").trim();
    const hits = q ? searchStocksForFund(q, ctx) : [];
    if (hits.length) {
      return `<div style="display:flex;gap:5px;flex-wrap:wrap;margin-top:8px;">
        ${hits.map(h => `<button class="chip-pill ${h.id === sid ? "active" : ""}" data-fund-pick="${esc(h.id)}" data-fund-name="${esc(h.name)}" style="padding:4px 9px;font-size:11.5px;">${esc(h.id)} ${esc(h.name)}</button>`).join("")}
      </div>`;
    }
    if (q) {
      return `<div style="margin-top:7px;font-size:11px;color:var(--text-muted);">找不到符合「${esc(q)}」的股票，可直接輸入 4 碼代號按「查詢」</div>`;
    }
    return `<div style="display:flex;gap:5px;flex-wrap:wrap;margin-top:7px;align-items:center;">
      <span style="font-size:10.5px;color:var(--text-muted);">快選：</span>
      ${quickPicks.slice(0, 7).map(h => `<button class="chip-pill ${h.id === sid ? "active" : ""}" data-fund-pick="${esc(h.id)}" data-fund-name="${esc(h.name)}" style="padding:3px 8px;font-size:11px;">${esc(h.name)}</button>`).join("")}
    </div>`;
  }

  function renderFundContent(ctx) {
    if (ctx && ctx.ensureDirectory) ctx.ensureDirectory();
    if (!state.activeId) {
      const first = getQuickPickList(ctx)[0] || { id: "2330", name: "台積電" };
      state.activeId = first.id;
      state.activeName = first.name;
    }

    const sid = state.activeId;
    const sname = resolveName(sid, ctx);
    const cached = _cache.get(sid);
    const data = cached ? cached.data : null;
    const loading = _inFlight.has(sid);

    if (!data && !loading && !state.errorMsg) {
      setTimeout(() => fetchFundamentals(sid, sname, ctx, false), 0);
    }

    const evalList = (ctx && ctx.getEvaluated && ctx.getEvaluated()) || [];
    const st = evalList.find(x => x.id === sid) || null;
    const quickPicks = getQuickPickList(ctx);

    const dispPrice = (st && st.price > 0) ? st.price : (data && data.livePrice);
    const dispChg = st ? st.chgPct : (data && data.liveChgPct);

    // 1) 全市場任意台股搜尋列
    const searchHtml = `
      <div class="fund-card">
        <div style="display:flex;gap:7px;align-items:center;">
          <input type="text" id="fundSearchInput" class="search-input" value="${esc(state.searchText)}" placeholder="查全台股代號或股名（如 2330、南亞）" style="flex:1;padding:9px 11px;font-size:13px;" />
          <button class="btn btn-gold" id="btnFundSearchGo" style="padding:9px 13px;font-size:12.5px;flex-shrink:0;">查詢</button>
        </div>
        <div id="fundSearchResults">${buildSearchChipsHtml(state.searchText, sid, quickPicks, ctx)}</div>
      </div>
    `;

    // 2) 核心基本面 ＋ 便宜/合理/昂貴價 ＋ 財報排雷 4 燈
    const per = data && data.per;
    const rev = data && data.latestRev;
    const lq = data && data.latestQ;
    const fv = data && data.fairValue;
    const healthEval = evaluateHealthLights(data && data.health);
    const verdict = buildQuickVerdict(data);

    let summaryBody = "";
    if (loading && !data) {
      summaryBody = `<div style="padding:22px 8px;text-align:center;color:var(--text-sub);font-size:12.5px;">⏳ 載入 <strong>${esc(sid)} ${esc(sname)}</strong> 估值、財報與排雷燈號中...</div>`;
    } else if (!data && state.errorMsg) {
      summaryBody = `<div style="padding:16px 8px;text-align:center;color:var(--text-sub);font-size:12px;">⚠ 暫無法讀取財報（${esc(state.errorMsg)}），可直接點下方執行 AI 查詢。</div>`;
    } else {
      const kpiCell = (lbl, valHtml, sub) => `
        <div class="fund-kpi">
          <div class="fund-kpi-lbl">${lbl}</div>
          <div class="fund-kpi-val">${valHtml}</div>
          <div class="fund-kpi-sub">${sub}</div>
        </div>
      `;

      const peColor = per && per.pePosPct != null
        ? (per.pePosPct <= 30 ? "var(--down-text)" : (per.pePosPct >= 75 ? "var(--up-text)" : "var(--gold)"))
        : "var(--gold)";

      const fvHtml = fv ? `
        <div class="fund-fv-box">
          <div class="fund-fv-top">
            <span class="fund-fv-title">💎 河流合理價（${esc(fv.method)}）</span>
            <span class="fund-fv-meta">${fv.diffMidPct != null ? (fv.diffMidPct <= 0 ? `較合理價折價 ${fv.diffMidPct}%` : `較合理價溢價 +${fv.diffMidPct}%`) : ""}</span>
          </div>
          <div class="fund-fv-grid">
            <div class="fund-fv-cell">
              <div class="fund-fv-lbl">便宜價 (20%)</div>
              <div class="fund-fv-px fh-ok">${fmtPx(fv.pLow)}</div>
              <div class="fund-fv-mult">${fv.mLow}${fv.unit}</div>
            </div>
            <div class="fund-fv-cell">
              <div class="fund-fv-lbl">合理價 (50%)</div>
              <div class="fund-fv-px fh-warn">${fmtPx(fv.pMid)}</div>
              <div class="fund-fv-mult">${fv.mMid}${fv.unit}</div>
            </div>
            <div class="fund-fv-cell">
              <div class="fund-fv-lbl">昂貴價 (80%)</div>
              <div class="fund-fv-px fh-bad">${fmtPx(fv.pHigh)}</div>
              <div class="fund-fv-mult">${fv.mHigh}${fv.unit}</div>
            </div>
          </div>
          <div class="fund-fv-track">
            <span class="fund-fv-dot" style="left:${fv.posPct}%;"></span>
          </div>
        </div>
      ` : "";

      const healthHtml = healthEval.items.length ? `
        <div class="fund-health-grid">
          ${healthEval.items.map(it => `
            <div class="fund-h-cell">
              <div class="fund-h-lbl">${it.lbl}</div>
              <div class="fund-h-val ${it.lv === "ok" ? "fh-ok" : (it.lv === "bad" ? "fh-bad" : (it.lv === "warn" ? "fh-warn" : ""))}">${esc(it.val)}</div>
              <div class="fund-h-tag ${it.lv === "ok" ? "fh-ok" : (it.lv === "bad" ? "fh-bad" : (it.lv === "warn" ? "fh-warn" : ""))}">${it.tag}</div>
            </div>
          `).join("")}
        </div>
      ` : "";

      summaryBody = `
        ${verdict ? `<div class="fund-verdict">${verdict.txt}</div>` : ""}
        <div class="fund-kpi-grid">
          ${kpiCell("本益比 PE", `<span style="color:${peColor};">${per && per.pe != null ? per.pe : "-"}</span>`, per && per.peBandLabel ? `${per.peBandLabel} ${per.peMin}–${per.peMax}` : "近1年位階")}
          ${kpiCell("淨值比 PB", `<span style="color:var(--cyan);">${per && per.pb != null ? per.pb : "-"}</span>`, `殖利率 ${per && per.yieldPct != null ? per.yieldPct + "%" : "-"}`)}
          ${kpiCell("近4季 EPS", `<span class="${data && data.ttmEps > 0 ? "c-up" : "c-down"}">${data && data.ttmEps != null ? data.ttmEps : (lq && lq.eps != null ? lq.eps : "-")}</span>`, lq ? `${lq.qLabel} 單季 ${lq.eps ?? "-"}` : "-")}
          ${kpiCell("最新月營收", `<span class="${rev && rev.yoy >= 0 ? "c-up" : "c-down"}">${rev && rev.yoy != null ? fmtPct(rev.yoy) : "-"}</span>`, rev ? `${Number(rev.ym.slice(5))}月 ${fmtYi(rev.rev)}` : "-")}
          ${kpiCell("毛利率", `<span style="color:var(--text-strong);">${lq && lq.gmPct != null ? lq.gmPct + "%" : "-"}</span>`, data && data.gmQoq != null ? `季變動 ${data.gmQoq >= 0 ? "+" : ""}${data.gmQoq}%` : (lq ? lq.qLabel : "-"))}
          ${kpiCell("營益率", `<span style="color:var(--text-strong);">${lq && lq.omPct != null ? lq.omPct + "%" : "-"}</span>`, lq && lq.nmPct != null ? `淨利率 ${lq.nmPct}%` : "-")}
        </div>

        ${fvHtml}
        ${healthHtml}

        ${data && data.last4Q && data.last4Q.length ? `
          <div class="fund-q-strip" style="grid-template-columns:repeat(${data.last4Q.length},minmax(0,1fr));">
            ${data.last4Q.map(q => `
              <div class="fund-q-cell">
                <div class="fund-q-lbl">${esc(q.qLabel)}</div>
                <div class="fund-q-eps ${q.eps >= 0 ? "c-up" : "c-down"}">${q.eps != null ? q.eps.toFixed(2) : "-"}</div>
                <div class="fund-q-gm">毛 ${q.gmPct != null ? q.gmPct + "%" : "-"}</div>
              </div>
            `).join("")}
          </div>
        ` : ""}

        ${data && data.latestDiv ? `
          <div class="fund-div-bar">
            <span>💰 最近配息（${esc(data.latestDiv.year || data.latestDiv.exDate)}）：<strong style="color:var(--gold);">現金 ${data.latestDiv.cash} 元</strong>${data.latestDiv.stock > 0 ? ` ＋ 股票 ${data.latestDiv.stock}` : ""}</span>
            <span style="color:var(--text-muted);">除息日 ${esc(data.latestDiv.exDate || "-")}</span>
          </div>
        ` : ""}
      `;
    }

    const healthBadge = data ? (
      healthEval.reds > 0
        ? `<span class="pill-tag t-warn" style="font-size:10px;">⚠ ${healthEval.reds} 紅燈</span>`
        : (healthEval.greens >= 3 ? `<span class="pill-tag t-green" style="font-size:10px;">🛡️ 體質優良</span>` : "")
    ) : "";

    const mainCardHtml = `
      <div class="fund-card">
        <div class="fund-head">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;min-width:0;flex:1;">
            <strong class="fund-title">${esc(sid)} ${esc(sname)}</strong>
            ${dispPrice ? `<span class="${dispChg >= 0 ? "c-up" : "c-down"}" style="font-family:var(--font-mono);font-variant-numeric:tabular-nums;font-size:13px;font-weight:700;white-space:nowrap;">${fmtPx(dispPrice)}${dispChg != null ? ` (${dispChg >= 0 ? "+" : ""}${dispChg.toFixed(2)}%)` : ""}</span>` : ""}
            ${healthBadge}
          </div>
          <div style="display:flex;gap:5px;flex-shrink:0;">
            <button class="btn" data-fund-open-chart="${esc(sid)}" data-fund-name="${esc(sname)}" style="padding:5px 9px;font-size:11.5px;">📈 K線</button>
            <button class="btn" id="btnFundReload" style="padding:5px 8px;font-size:11.5px;" title="重新整理">↻</button>
          </div>
        </div>
        ${summaryBody}
      </div>
    `;

    // 3) 站內「✨ AI 一鍵基本面快評」＋ Antigravity 深度研究直達卡
    const aiCached = _aiCache.get(sid);
    const aiLoading = _aiInFlight.has(sid);
    const hasLocalKey = !!getSavedLocalGeminiKey();

    let aiBodyHtml = "";
    if (aiLoading) {
      aiBodyHtml = `<div class="fund-ai-out" style="text-align:center;color:var(--gold);">✨ AI 正在聯網分析 <strong>${esc(sid)} ${esc(sname)}</strong> 產業動能、估值與風險（約 3–6 秒）...</div>`;
    } else if (aiCached && aiCached.text) {
      aiBodyHtml = `
        <div class="fund-ai-out">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;margin-bottom:7px;padding-bottom:6px;border-bottom:1px solid var(--border);font-size:10.5px;color:var(--text-muted);">
            <span>${aiCached.isLocalFallback ? "⚡" : "🤖"} ${esc(aiCached.model || "Gemini")}${aiCached.grounded ? " · 聯網即時搜尋" : (aiCached.isLocalFallback ? " · 0 額度限制" : "")}</span>
            <button class="btn" id="btnFundAiRefresh" style="padding:2px 7px;font-size:10.5px;">↻ 重算</button>
          </div>
          ${aiCached.isLocalFallback && aiCached.fallbackReason ? `<div style="font-size:11px;color:var(--gold);background:var(--gold-dim);border:1px solid var(--border);border-radius:8px;padding:5px 8px;margin-bottom:8px;line-height:1.45;">💡 ${esc(aiCached.fallbackReason)}</div>` : ""}
          <div>${formatAiTextToHtml(aiCached.text)}</div>
        </div>
      `;
    } else if (state.aiError) {
      aiBodyHtml = `<div class="fund-ai-out" style="color:var(--up-text);font-size:12px;">⚠ ${esc(state.aiError)}</div>`;
    }

    const keySetupHtml = state.showKeySetup ? `
      <div class="fund-ai-setup">
        <div style="font-weight:800;color:var(--text-strong);margin-bottom:4px;">🔑 免費啟用「站內 1 鍵 AI 快評」（只需設定一次）</div>
        <div>1) 點 <a href="https://aistudio.google.com/apikey" target="_blank" rel="noopener noreferrer" style="color:var(--gold);font-weight:700;">Google AI Studio 領免費 API Key ↗</a>（免費額度即夠日常個股研究）</div>
        <div style="margin:3px 0 7px;">2) 貼在下方保存（僅存於你自己的手機瀏覽器，或填進 Cloudflare Worker Secret <code style="color:var(--cyan);">GEMINI_API_KEY</code> 跨裝置共用）：</div>
        <div style="display:flex;gap:6px;align-items:center;">
          <input type="password" id="fundGeminiKeyInput" class="search-input" value="${esc(getSavedLocalGeminiKey())}" placeholder="貼上 AQ. 或 AIza 開頭的 Gemini API Key" style="flex:1;padding:7px 10px;font-size:12px;" />
          <button class="btn btn-gold" id="btnSaveGeminiKey" style="padding:7px 11px;font-size:12px;flex-shrink:0;">儲存並分析</button>
        </div>
      </div>
    ` : "";

    const agCardHtml = `
      <div class="fund-ag-card">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:4px;">
          <span style="font-size:13px;font-weight:800;color:var(--text-strong);letter-spacing:-0.01em;">✨ AI 一鍵基本面快評 & 深度研究</span>
          <button class="btn" id="btnToggleGeminiKey" style="padding:3px 8px;font-size:10.5px;">${hasLocalKey ? "🔑 已設 Key" : "🔑 設定 Key"}</button>
        </div>
        <div style="font-size:11.5px;color:var(--text-sub);margin-bottom:10px;line-height:1.45;">站內按一下直接生成 ${esc(sid)} ${esc(sname)} 產業＋估值＋排雷快評，免切換視窗；需要完整 12 模組報告可直開 Antigravity</div>
        <div style="display:flex;gap:7px;flex-wrap:wrap;margin-bottom:9px;">
          <button class="btn btn-gold" id="btnFundRunAi" ${aiLoading ? "disabled" : ""} style="flex:1.25;min-width:170px;padding:9px 12px;font-size:12.5px;justify-content:center;">
            ${aiLoading ? "⏳ AI 分析中..." : `✨ AI 秒評 ${esc(sname)}（免跳轉）`}
          </button>
          <button class="btn" id="btnFundCopyAndAg" style="flex:1;min-width:140px;padding:9px 11px;font-size:12px;justify-content:center;">
            🚀 帶數據開 Antigravity
          </button>
        </div>
        ${aiBodyHtml}
        ${keySetupHtml}
        <div class="fund-ext-grid" style="margin-top:9px;">
          <a href="https://goodinfo.tw/tw/StockDetail.asp?STOCK_ID=${encodeURIComponent(sid)}" target="_blank" rel="noopener noreferrer" class="btn fund-ext-link">📊 Goodinfo</a>
          <a href="https://statementdog.com/analysis/${encodeURIComponent(sid)}" target="_blank" rel="noopener noreferrer" class="btn fund-ext-link">🐶 財報狗</a>
          <a href="https://www.cnyes.com/twstock/${encodeURIComponent(sid)}" target="_blank" rel="noopener noreferrer" class="btn fund-ext-link">📰 鉅亨新聞</a>
        </div>
      </div>
    `;

    return searchHtml + mainCardHtml + agCardHtml;
  }

  function renderTabView(ctx) {
    const subTabs = `
      <div class="top-subtabs" style="margin-bottom:10px;">
        <button class="top-subtab ${state.subTab === "fund" ? "active" : ""}" data-fund-sub="fund">📊 個股基本面速覽</button>
        <button class="top-subtab ${state.subTab === "risk" ? "active" : ""}" data-fund-sub="risk">🛡️ 主委風控 & 持倉</button>
      </div>
    `;
    if (state.subTab === "risk") {
      const riskBody = window.RiskCoach
        ? window.RiskCoach.renderRiskTabView(ctx.getEvaluated(), ctx.getDigest())
        : `<div class="empty-state">風控模組載入中...</div>`;
      return `<div class="panel-wrap">${subTabs}${riskBody}</div>`;
    }
    return `<div class="panel-wrap">${subTabs}${renderFundContent(ctx)}</div>`;
  }

  function openStockFundamentals(sid, sname, ctx) {
    state.subTab = "fund";
    state.searchText = "";
    state.aiError = "";
    if (ctx && ctx.switchNav) ctx.switchNav("risk");
    fetchFundamentals(sid, sname, ctx, false);
  }

  function setSubTab(tab) {
    state.subTab = tab === "risk" ? "risk" : "fund";
  }

  function handleUiClick(e, ctx) {
    const subBtn = e.target.closest("[data-fund-sub]");
    if (subBtn) {
      state.subTab = subBtn.dataset.fundSub;
      if (ctx && ctx.rerender) ctx.rerender();
      return true;
    }

    const pickBtn = e.target.closest("[data-fund-pick]");
    if (pickBtn) {
      state.searchText = "";
      fetchFundamentals(pickBtn.dataset.fundPick, pickBtn.dataset.fundName || "", ctx, false);
      return true;
    }

    if (e.target.closest("#btnFundSearchGo")) {
      const inp = document.getElementById("fundSearchInput");
      const raw = (inp ? inp.value : state.searchText).trim();
      if (!raw) return true;
      const hits = searchStocksForFund(raw, ctx);
      if (hits.length) {
        state.searchText = "";
        fetchFundamentals(hits[0].id, hits[0].name, ctx, false);
      } else if (ctx && ctx.toast) {
        ctx.toast(`找不到「${raw}」，請輸入 4 碼台股代號或股名`);
      }
      return true;
    }

    if (e.target.closest("#btnFundReload")) {
      if (state.activeId) fetchFundamentals(state.activeId, state.activeName, ctx, true);
      return true;
    }

    const chartBtn = e.target.closest("[data-fund-open-chart]");
    if (chartBtn) {
      const id = chartBtn.dataset.fundOpenChart;
      const nm = chartBtn.dataset.fundName || "";
      if (ctx && ctx.openStockOrLoad) ctx.openStockOrLoad(id, nm);
      return true;
    }

    if (e.target.closest("#btnFundRunAi")) {
      if (state.activeId) runInAppAiAnalysis(state.activeId, ctx, false);
      return true;
    }

    if (e.target.closest("#btnFundAiRefresh")) {
      if (state.activeId) runInAppAiAnalysis(state.activeId, ctx, true);
      return true;
    }

    if (e.target.closest("#btnToggleGeminiKey")) {
      state.showKeySetup = !state.showKeySetup;
      if (ctx && ctx.rerender) ctx.rerender();
      return true;
    }

    if (e.target.closest("#btnSaveGeminiKey")) {
      const inp = document.getElementById("fundGeminiKeyInput");
      const key = inp ? inp.value.trim() : "";
      setSavedLocalGeminiKey(key);
      state.showKeySetup = false;
      state.aiError = "";
      if (ctx && ctx.toast) ctx.toast(key ? "✅ Gemini API Key 已存於本機，開始分析！" : "已清除本機 Gemini API Key");
      if (key && state.activeId) runInAppAiAnalysis(state.activeId, ctx, true);
      else if (ctx && ctx.rerender) ctx.rerender();
      return true;
    }

    if (e.target.closest("#btnFundCopyAndAg")) {
      const sid = state.activeId || "2330";
      const sname = resolveName(sid, ctx);
      const cached = _cache.get(sid);
      const evalList = (ctx && ctx.getEvaluated && ctx.getEvaluated()) || [];
      const st = evalList.find(x => x.id === sid) || null;
      const promptTxt = buildAiPrompt(sid, sname, cached ? cached.data : null, st, false);
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(promptTxt).catch(() => {});
      }
      if (ctx && ctx.toast) ctx.toast(`✅ 已複製 ${sid} ${sname} 關鍵基本面，正開啟 Antigravity！`);
      window.open(ANTIGRAVITY_FUND_URL, "_blank", "noopener,noreferrer");
      return true;
    }

    return false;
  }

  let _fundInpTimer = null;
  function handleUiInput(e, ctx) {
    if (e.target && e.target.id === "fundSearchInput") {
      state.searchText = e.target.value;
      if (_fundInpTimer) clearTimeout(_fundInpTimer);
      _fundInpTimer = setTimeout(() => {
        _fundInpTimer = null;
        if (ctx && ctx.ensureDirectory) ctx.ensureDirectory();
        const box = document.getElementById("fundSearchResults");
        if (box) {
          box.innerHTML = buildSearchChipsHtml(state.searchText, state.activeId, getQuickPickList(ctx), ctx);
        }
      }, 90);
      return true;
    }
    return false;
  }

  window.FundamentalsHub = {
    ANTIGRAVITY_FUND_URL,
    renderTabView,
    openStockFundamentals,
    setSubTab,
    handleUiClick,
    handleUiInput
  };
})();
