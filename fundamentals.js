/* ============================================================================
 * fundamentals.js — 台股布林 v8.9.1「全市場個股基本面關鍵速覽 ＋ Antigravity 深研直達」
 * 支援全市場 1,800+ 檔上市櫃個股，只整理最關鍵的估值／營收／獲利數值（一屏看完不雜亂）。
 * ============================================================================ */
(function () {
  "use strict";

  const ANTIGRAVITY_FUND_URL =
    "https://antigravity.google.com/remote/d847f310-8808-4186-930e-72de743441d0?project=outside-of-project";

  const CACHE_TTL_MS = 30 * 60 * 1000;
  const _cache = new Map(); // sid -> { ts, data }
  const _inFlight = new Set();

  const state = {
    subTab: "fund", // "fund" | "risk"
    activeId: "",
    activeName: "",
    searchText: "",
    errorMsg: ""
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
    if (Math.abs(yi) >= 100) return `${yi.toFixed(0)}億`;
    if (Math.abs(yi) >= 10) return `${yi.toFixed(1)}億`;
    return `${yi.toFixed(2)}億`;
  }

  function fmtPct(v, showPlus = true) {
    const n = Number(v);
    if (!Number.isFinite(n)) return "-";
    return `${showPlus && n > 0 ? "+" : ""}${n.toFixed(1)}%`;
  }

  function dateToQuarterLabel(dtStr) {
    const s = String(dtStr || "").slice(0, 10);
    if (s.length < 7) return s;
    const y = s.slice(2, 4);
    const m = Number(s.slice(5, 7));
    const q = m <= 3 ? 1 : (m <= 6 ? 2 : (m <= 9 ? 3 : 4));
    return `${y}Q${q}`;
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
      const dPer = new Date(now.getTime() - 380 * 86400_000).toISOString().slice(0, 10);
      const dRev = new Date(now.getTime() - 480 * 86400_000).toISOString().slice(0, 10);
      const dFin = new Date(now.getTime() - 550 * 86400_000).toISOString().slice(0, 10);
      const dDiv = new Date(now.getTime() - 760 * 86400_000).toISOString().slice(0, 10);

      const [perRows, revRows, finRows, divRows] = await Promise.all([
        fetchFinMind("TaiwanStockPER", sid, dPer).catch(() => []),
        fetchFinMind("TaiwanStockMonthRevenue", sid, dRev).catch(() => []),
        fetchFinMind("TaiwanStockFinancialStatements", sid, dFin).catch(() => []),
        fetchFinMind("TaiwanStockDividend", sid, dDiv).catch(() => [])
      ]);

      // 1) PE / PB / Yield + 1Y PE Band
      const validPer = perRows.filter(r => r && (Number(r.PER) > 0 || Number(r.PBR) > 0));
      const latestPer = validPer.length ? validPer[validPer.length - 1] : null;
      const peVals = validPer.map(r => Number(r.PER)).filter(v => Number.isFinite(v) && v > 0 && v < 200);
      let peMin = null, peMax = null, pePosPct = null, peBandLabel = "";
      if (latestPer && Number(latestPer.PER) > 0 && peVals.length >= 20) {
        const curPe = Number(latestPer.PER);
        peMin = +Math.min(...peVals).toFixed(1);
        peMax = +Math.max(...peVals).toFixed(1);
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

      // 3) Last 4 Quarters (Margins + EPS)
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
            qLabel: q.qLabel,
            revenue: rev,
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
      const latestQ = last4Q.length ? last4Q[last4Q.length - 1] : null;
      const prevQ = last4Q.length >= 2 ? last4Q[last4Q.length - 2] : null;
      const gmQoq = (latestQ && prevQ && latestQ.gmPct != null && prevQ.gmPct != null)
        ? +(latestQ.gmPct - prevQ.gmPct).toFixed(1)
        : null;

      // 4) Latest Dividend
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
          per: latestPer ? {
            date: String(latestPer.date || "").slice(0, 10),
            pe: Number(latestPer.PER) > 0 ? +Number(latestPer.PER).toFixed(1) : null,
            pb: Number(latestPer.PBR) > 0 ? +Number(latestPer.PBR).toFixed(2) : null,
            yieldPct: Number(latestPer.dividend_yield) >= 0 ? +Number(latestPer.dividend_yield).toFixed(2) : null,
            peMin, peMax, pePosPct, peBandLabel
          } : null,
          latestRev,
          ytdYoy,
          last4Q,
          latestQ,
          ttmEps,
          gmQoq,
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

  function buildQuickVerdict(data) {
    if (!data) return null;
    const revUp = data.latestRev && data.latestRev.yoy != null && data.latestRev.yoy >= 10;
    const revDn = data.latestRev && data.latestRev.yoy != null && data.latestRev.yoy <= -10;
    const gmUp = data.gmQoq != null && data.gmQoq > 0;
    const peCheap = data.per && data.per.pePosPct != null && data.per.pePosPct <= 35;
    const peHigh = data.per && data.per.pePosPct != null && data.per.pePosPct >= 75;
    const epsNeg = (data.ttmEps != null && data.ttmEps < 0) || (data.latestQ && data.latestQ.eps != null && data.latestQ.eps < 0);

    if (epsNeg) return { cls: "t-warn", txt: "⚠️ 近期虧損（EPS 為負），屬題材轉機股，需嚴守技術停損" };
    if (revUp && gmUp) return { cls: "t-red", txt: `🔥 營運動能強：營收年增 ${fmtPct(data.latestRev.yoy)} ＋ 毛利率季升${peHigh ? "（但本益比處偏貴區，切忌盲追）" : "，基本面有撐"}` };
    if (revUp && peCheap) return { cls: "t-gold", txt: `💎 成長＋低估值：營收年增 ${fmtPct(data.latestRev.yoy)} 且本益比處近一年相對便宜區` };
    if (revDn) return { cls: "t-green", txt: `📉 營收轉弱（年減 ${fmtPct(data.latestRev.yoy)}），留意基本面下修風險` };
    if (peHigh) return { cls: "t-orange", txt: `⚡ 本益比處近一年高檔（${data.per.pePosPct}%分位），進場須看籌碼與量能保護` };
    return { cls: "t-cyan", txt: `📋 基本面表現穩健${data.per && data.per.peBandLabel ? ` · 估值處${data.per.peBandLabel}` : ""}` };
  }

  function buildAntigravityPrompt(sid, sname, data, st) {
    const lines = [`幫我用法人方法論分析 ${sid} ${sname} 的基本面與合理估值：`];
    if (st && st.price > 0) {
      lines.push(`- 現價 ${st.price} (${st.chgPct >= 0 ? "+" : ""}${st.chgPct}%)｜20MA乖離 ${st.dBias != null ? (st.dBias >= 0 ? "+" : "") + st.dBias + "%" : "-"}｜5日外資 ${st.foreign5dLots >= 0 ? "+" : ""}${st.foreign5dLots}張 / 投信 ${st.trust5dLots >= 0 ? "+" : ""}${st.trust5dLots}張`);
    }
    if (data && data.per) {
      lines.push(`- 估值：PE ${data.per.pe ?? "-"}（1年區間 ${data.per.peMin ?? "-"}～${data.per.peMax ?? "-"}）、PB ${data.per.pb ?? "-"}、殖利率 ${data.per.yieldPct != null ? data.per.yieldPct + "%" : "-"}`);
    }
    if (data && data.latestRev) {
      lines.push(`- 月營收（${data.latestRev.ym}）：${fmtYi(data.latestRev.rev)}（MoM ${fmtPct(data.latestRev.mom)} / YoY ${fmtPct(data.latestRev.yoy)}｜累計YoY ${fmtPct(data.ytdYoy)}）`);
    }
    if (data && data.latestQ) {
      lines.push(`- 季報（${data.latestQ.qLabel}）：EPS ${data.latestQ.eps ?? "-"}（TTM ${data.ttmEps ?? "-"}）、毛利 ${data.latestQ.gmPct ?? "-"}%、營益 ${data.latestQ.omPct ?? "-"}%、淨利 ${data.latestQ.nmPct ?? "-"}%`);
    }
    lines.push("請給我精簡重點：1) 產業動能與營收/毛利趨勢 2) 三情境 EPS 與合理價位 3) 最大風險與財報排雷。");
    return lines.join("\n");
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

    // 1) 全市場任意台股搜尋列
    const searchHtml = `
      <div class="info-card" style="padding:10px 11px;margin-bottom:10px;">
        <div style="display:flex;gap:6px;align-items:center;">
          <input type="text" id="fundSearchInput" class="search-input" value="${esc(state.searchText)}" placeholder="查全台股基本面（輸入任意代號或股名，如 2330、南亞）..." style="flex:1;padding:8px 11px;font-size:13px;" />
          <button class="btn btn-gold" id="btnFundSearchGo" style="padding:8px 12px;font-size:12.5px;flex-shrink:0;">查詢</button>
        </div>
        <div id="fundSearchResults">${buildSearchChipsHtml(state.searchText, sid, quickPicks, ctx)}</div>
      </div>
    `;

    // 2) 核心關鍵基本面總覽卡（6 項最關鍵數值 + 一句體質結論 + 近4季EPS，一屏看完！）
    const per = data && data.per;
    const rev = data && data.latestRev;
    const lq = data && data.latestQ;
    const verdict = buildQuickVerdict(data);

    let summaryBody = "";
    if (loading && !data) {
      summaryBody = `<div style="padding:20px 8px;text-align:center;color:var(--text-sub);font-size:12.5px;">⏳ 載入 <strong>${esc(sid)} ${esc(sname)}</strong> 關鍵基本面中...</div>`;
    } else if (!data && state.errorMsg) {
      summaryBody = `<div style="padding:14px 8px;text-align:center;color:var(--text-sub);font-size:12px;">⚠ 暫無法讀取財報（${esc(state.errorMsg)}），可直接點下方開啟 Antigravity 深度查詢。</div>`;
    } else {
      const kpiCell = (lbl, valHtml, sub) => `
        <div style="background:var(--bg-sub);border:1px solid var(--border);border-radius:9px;padding:7px 9px;">
          <div style="font-size:10px;color:var(--text-muted);">${lbl}</div>
          <div style="font-size:15px;font-weight:800;font-family:ui-monospace,monospace;margin-top:2px;">${valHtml}</div>
          <div style="font-size:10px;color:var(--text-sub);margin-top:1px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${sub}</div>
        </div>
      `;

      const peColor = per && per.pePosPct != null
        ? (per.pePosPct <= 30 ? "#22c55e" : (per.pePosPct >= 75 ? "#ef4444" : "var(--gold)"))
        : "var(--gold)";

      summaryBody = `
        ${verdict ? `<div style="margin:8px 0 9px;padding:6px 9px;border-radius:8px;background:var(--bg-sub);border-left:3px solid var(--gold);font-size:12px;color:var(--text-main);">${verdict.txt}</div>` : ""}
        <div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;">
          ${kpiCell("本益比 PE", `<span style="color:${peColor};">${per && per.pe != null ? per.pe : "-"}</span>`, per && per.peBandLabel ? `${per.peBandLabel} (${per.peMin}～${per.peMax})` : "近1年位階")}
          ${kpiCell("淨值比 PB", `<span style="color:var(--cyan);">${per && per.pb != null ? per.pb : "-"}</span>`, `殖利率 ${per && per.yieldPct != null ? per.yieldPct + "%" : "-"}`)}
          ${kpiCell("近4季 EPS", `<span class="${data && data.ttmEps > 0 ? "c-up" : "c-down"}">${data && data.ttmEps != null ? data.ttmEps : (lq && lq.eps != null ? lq.eps : "-")}</span>`, lq ? `${lq.qLabel} 單季 ${lq.eps ?? "-"}` : "-")}
          ${kpiCell("最新月營收", `<span class="${rev && rev.yoy >= 0 ? "c-up" : "c-down"}">${rev && rev.yoy != null ? fmtPct(rev.yoy) : "-"}</span>`, rev ? `${rev.ym.slice(2)} ${fmtYi(rev.rev)} · 月${fmtPct(rev.mom)}` : "-")}
          ${kpiCell("毛利率", `<span style="color:var(--text-strong);">${lq && lq.gmPct != null ? lq.gmPct + "%" : "-"}</span>`, data && data.gmQoq != null ? `季變動 ${data.gmQoq >= 0 ? "+" : ""}${data.gmQoq}%` : (lq ? lq.qLabel : "-"))}
          ${kpiCell("營益率", `<span style="color:var(--text-strong);">${lq && lq.omPct != null ? lq.omPct + "%" : "-"}</span>`, lq && lq.nmPct != null ? `淨利率 ${lq.nmPct}%` : "-")}
        </div>

        ${data && data.last4Q && data.last4Q.length ? `
          <div style="margin-top:8px;display:grid;grid-template-columns:repeat(${data.last4Q.length},minmax(0,1fr));gap:5px;">
            ${data.last4Q.map(q => `
              <div style="background:var(--bg-sub);border-radius:7px;padding:5px 6px;text-align:center;font-family:ui-monospace,monospace;">
                <div style="font-size:10px;color:var(--text-muted);">${esc(q.qLabel)}</div>
                <div class="${q.eps >= 0 ? "c-up" : "c-down"}" style="font-size:12px;font-weight:800;">${q.eps != null ? q.eps.toFixed(2) : "-"}</div>
                <div style="font-size:9.5px;color:var(--text-sub);">毛 ${q.gmPct != null ? q.gmPct + "%" : "-"}</div>
              </div>
            `).join("")}
          </div>
        ` : ""}

        ${data && data.latestDiv ? `
          <div style="margin-top:8px;font-size:11px;color:var(--text-sub);display:flex;justify-content:space-between;gap:6px;flex-wrap:wrap;padding:5px 8px;border-radius:7px;background:var(--bg-sub);">
            <span>💰 最近配息（${esc(data.latestDiv.year || data.latestDiv.exDate)}）：<strong style="color:var(--gold);">現金 ${data.latestDiv.cash} 元</strong>${data.latestDiv.stock > 0 ? ` ＋ 股票 ${data.latestDiv.stock}` : ""}</span>
            <span style="color:var(--text-muted);">除息日 ${esc(data.latestDiv.exDate || "-")}</span>
          </div>
        ` : ""}
      `;
    }

    const mainCardHtml = `
      <div class="info-card" style="padding:12px;margin-bottom:10px;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap;">
            <strong style="font-size:16px;color:var(--text-strong);">📊 ${esc(sid)} ${esc(sname)}</strong>
            ${st ? `<span class="${st.chgPct >= 0 ? "c-up" : "c-down"}" style="font-family:ui-monospace,monospace;font-size:14px;font-weight:800;">${st.price.toFixed(st.price >= 100 ? 1 : 2)} (${st.chgPct >= 0 ? "+" : ""}${st.chgPct.toFixed(2)}%)</span>` : ""}
          </div>
          <div style="display:flex;gap:5px;">
            <button class="btn" data-fund-open-chart="${esc(sid)}" data-fund-name="${esc(sname)}" style="padding:5px 9px;font-size:11.5px;">📈 K線</button>
            <button class="btn" id="btnFundReload" style="padding:5px 8px;font-size:11.5px;" title="重新整理">↻</button>
          </div>
        </div>
        ${summaryBody}
      </div>
    `;

    // 3) Antigravity 基本面深研一鍵直達卡 + 3 顆外部捷徑
    const agCardHtml = `
      <div class="info-card" style="padding:12px;background:linear-gradient(135deg, rgba(245,184,46,0.12), rgba(56,189,248,0.08));border:1px solid rgba(245,184,46,0.38);">
        <div style="font-size:12.5px;font-weight:800;color:var(--text-strong);margin-bottom:3px;">🤖 Antigravity 深度基本面查詢</div>
        <div style="font-size:11px;color:var(--text-sub);margin-bottom:9px;">想看完整產業前景、三情境 EPS 或財報排雷？點一下自動複製 ${esc(sid)} ${esc(sname)} 關鍵數據並直開你的 Antigravity 研究視窗</div>
        <div style="display:flex;gap:7px;flex-wrap:wrap;margin-bottom:9px;">
          <button class="btn btn-gold" id="btnFundCopyAndAg" style="flex:1;min-width:200px;padding:8px 12px;font-size:12.5px;font-weight:800;">
            🚀 複製 ${esc(sname)} 關鍵數值並開啟 Antigravity
          </button>
          <a href="${ANTIGRAVITY_FUND_URL}" target="_blank" rel="noopener noreferrer" class="btn" style="padding:8px 11px;font-size:12px;text-decoration:none;display:inline-flex;align-items:center;">
            🔗 直接開啟
          </a>
        </div>
        <div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;">
          <a href="https://goodinfo.tw/tw/StockDetail.asp?STOCK_ID=${encodeURIComponent(sid)}" target="_blank" rel="noopener noreferrer" class="btn" style="text-align:center;text-decoration:none;font-size:11.5px;padding:6px 4px;">📊 Goodinfo</a>
          <a href="https://statementdog.com/analysis/${encodeURIComponent(sid)}" target="_blank" rel="noopener noreferrer" class="btn" style="text-align:center;text-decoration:none;font-size:11.5px;padding:6px 4px;">🐶 財報狗</a>
          <a href="https://www.cnyes.com/twstock/${encodeURIComponent(sid)}" target="_blank" rel="noopener noreferrer" class="btn" style="text-align:center;text-decoration:none;font-size:11.5px;padding:6px 4px;">📰 鉅亨新聞</a>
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

    if (e.target.closest("#btnFundCopyAndAg")) {
      const sid = state.activeId || "2330";
      const sname = resolveName(sid, ctx);
      const cached = _cache.get(sid);
      const evalList = (ctx && ctx.getEvaluated && ctx.getEvaluated()) || [];
      const st = evalList.find(x => x.id === sid) || null;
      const promptTxt = buildAntigravityPrompt(sid, sname, cached ? cached.data : null, st);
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
