/* ============================================================================
 * fundamentals.js — 台股布林 v8.9「全市場個股基本面查詢 ＋ Antigravity 法人深研直達」
 * 資料源：FinMind 官方公開財報 API (PER/PBR/殖利率、月營收、季報三率與EPS、股利)
 * 支援全市場 1,800+ 檔台股即時查詢，並一鍵帶入個股數據啟動 Antigravity 基本面深度研報。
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
    const y = s.slice(0, 4);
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
      const dRev = new Date(now.getTime() - 800 * 86400_000).toISOString().slice(0, 10);
      const dFin = new Date(now.getTime() - 700 * 86400_000).toISOString().slice(0, 10);
      const dDiv = new Date(now.getTime() - 1850 * 86400_000).toISOString().slice(0, 10);

      const [perRows, revRows, finRows, divRows] = await Promise.all([
        fetchFinMind("TaiwanStockPER", sid, dPer).catch(() => []),
        fetchFinMind("TaiwanStockMonthRevenue", sid, dRev).catch(() => []),
        fetchFinMind("TaiwanStockFinancialStatements", sid, dFin).catch(() => []),
        fetchFinMind("TaiwanStockDividend", sid, dDiv).catch(() => [])
      ]);

      // 1) PE / PB / Dividend Yield + 1-year PE river percentile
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

      // 2) Monthly Revenue (MoM, YoY, YTD YoY, 12m high, 12m chart)
      const revMap = new Map();
      for (const r of revRows) {
        const ry = Number(r.revenue_year);
        const rm = Number(r.revenue_month);
        const rv = Number(r.revenue);
        if (ry > 2000 && rm >= 1 && rm <= 12 && Number.isFinite(rv) && rv >= 0) {
          const ym = `${ry}-${String(rm).padStart(2, "0")}`;
          revMap.set(ym, { ym, year: ry, month: rm, rev: rv });
        }
      }
      const revList = Array.from(revMap.values()).sort((a, b) => a.ym.localeCompare(b.ym));
      const revEnriched = revList.map((item, idx) => {
        const prevM = idx > 0 ? revList[idx - 1] : null;
        const prevY = revMap.get(`${item.year - 1}-${String(item.month).padStart(2, "0")}`);
        const mom = (prevM && prevM.rev > 0) ? +(((item.rev / prevM.rev) - 1) * 100).toFixed(1) : null;
        const yoy = (prevY && prevY.rev > 0) ? +(((item.rev / prevY.rev) - 1) * 100).toFixed(1) : null;
        return Object.assign({}, item, { mom, yoy });
      });
      const last12Rev = revEnriched.slice(-12);
      const latestRev = last12Rev.length ? last12Rev[last12Rev.length - 1] : null;
      let ytdCur = 0, ytdPrev = 0, ytdYoy = null, is12mHigh = false;
      if (latestRev) {
        for (let m = 1; m <= latestRev.month; m++) {
          const cObj = revMap.get(`${latestRev.year}-${String(m).padStart(2, "0")}`);
          const pObj = revMap.get(`${latestRev.year - 1}-${String(m).padStart(2, "0")}`);
          if (cObj) ytdCur += cObj.rev;
          if (pObj) ytdPrev += pObj.rev;
        }
        if (ytdPrev > 0) ytdYoy = +(((ytdCur / ytdPrev) - 1) * 100).toFixed(1);
        const max12 = Math.max(...last12Rev.map(x => x.rev));
        is12mHigh = latestRev.rev >= max12 && last12Rev.length >= 6;
      }

      // 3) Quarterly Income Statements (Revenue, Gross Margin, Op Margin, Net Margin, EPS)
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
            gmPct: (rev > 0 && q.grossProfit != null) ? +((q.grossProfit / rev) * 100).toFixed(1) : null,
            omPct: (rev > 0 && q.opIncome != null) ? +((q.opIncome / rev) * 100).toFixed(1) : null,
            nmPct: (rev > 0 && q.netIncome != null) ? +((q.netIncome / rev) * 100).toFixed(1) : null,
            eps: q.eps != null ? +q.eps.toFixed(2) : null
          };
        });
      const last6Q = quarters.slice(-6);
      const last4Q = quarters.slice(-4);
      const ttmEps = last4Q.length === 4 && last4Q.every(q => q.eps != null)
        ? +last4Q.reduce((s, q) => s + q.eps, 0).toFixed(2)
        : null;
      const latestQ = last6Q.length ? last6Q[last6Q.length - 1] : null;
      const prevQ = last6Q.length >= 2 ? last6Q[last6Q.length - 2] : null;
      const gmQoq = (latestQ && prevQ && latestQ.gmPct != null && prevQ.gmPct != null)
        ? +(latestQ.gmPct - prevQ.gmPct).toFixed(1)
        : null;

      // 4) Dividends (last 6 payouts)
      const divs = divRows
        .map(r => {
          const cash = (Number(r.CashEarningsDistribution) || 0) + (Number(r.CashStatutorySurplus) || 0);
          const stock = (Number(r.StockEarningsDistribution) || 0) + (Number(r.StockStatutorySurplus) || 0);
          return {
            year: String(r.year || r.date || "").trim(),
            cash: +cash.toFixed(2),
            stock: +stock.toFixed(2),
            exDate: String(r.CashExDividendTradingDate || r.StockExDividendTradingDate || r.date || "").slice(0, 10),
            payDate: String(r.CashDividendPaymentDate || "").slice(0, 10)
          };
        })
        .filter(d => d.cash > 0 || d.stock > 0)
        .slice(-6)
        .reverse();

      const data = {
        sid,
        sname,
        per: latestPer ? {
          date: String(latestPer.date || "").slice(0, 10),
          pe: Number(latestPer.PER) > 0 ? +Number(latestPer.PER).toFixed(2) : null,
          pb: Number(latestPer.PBR) > 0 ? +Number(latestPer.PBR).toFixed(2) : null,
          yieldPct: Number(latestPer.dividend_yield) >= 0 ? +Number(latestPer.dividend_yield).toFixed(2) : null,
          peMin, peMax, pePosPct, peBandLabel
        } : null,
        latestRev,
        last12Rev,
        ytdCur,
        ytdYoy,
        is12mHigh,
        last6Q,
        latestQ,
        ttmEps,
        gmQoq,
        divs
      };

      _cache.set(sid, { ts: Date.now(), data });
    } catch (err) {
      state.errorMsg = err && err.message ? err.message : "抓取基本面資料失敗";
    } finally {
      _inFlight.delete(sid);
      if (ctx && ctx.rerender) ctx.rerender();
    }
  }

  function buildAntigravityPrompt(sid, sname, data, st) {
    const lines = [`幫我用法人方法論深度分析 ${sid} ${sname} 的基本面與估值：`];
    if (st && st.price > 0) {
      lines.push(`- 目前股價：${st.price} (${st.chgPct >= 0 ? "+" : ""}${st.chgPct}%)｜20MA日乖離：${st.dBias != null ? (st.dBias >= 0 ? "+" : "") + st.dBias + "%" : "-"}｜近5日外資 ${st.foreign5dLots >= 0 ? "+" : ""}${st.foreign5dLots}張 / 投信 ${st.trust5dLots >= 0 ? "+" : ""}${st.trust5dLots}張`);
    }
    if (data && data.per) {
      lines.push(`- 估值現況（${data.per.date}）：本益比 PE ${data.per.pe ?? "-"}（一年區間 ${data.per.peMin ?? "-"}～${data.per.peMax ?? "-"}）、PBR ${data.per.pb ?? "-"}、殖利率 ${data.per.yieldPct != null ? data.per.yieldPct + "%" : "-"}`);
    }
    if (data && data.latestRev) {
      lines.push(`- 最新月營收（${data.latestRev.ym}）：${fmtYi(data.latestRev.rev)}（MoM ${fmtPct(data.latestRev.mom)} / YoY ${fmtPct(data.latestRev.yoy)}｜今年累計 YoY ${fmtPct(data.ytdYoy)}）`);
    }
    if (data && data.latestQ) {
      lines.push(`- 最新季報（${data.latestQ.qLabel}）：單季 EPS ${data.latestQ.eps ?? "-"}（近4季TTM ${data.ttmEps ?? "-"}）、毛利率 ${data.latestQ.gmPct != null ? data.latestQ.gmPct + "%" : "-"}、營益率 ${data.latestQ.omPct != null ? data.latestQ.omPct + "%" : "-"}、淨利率 ${data.latestQ.nmPct != null ? data.latestQ.nmPct + "%" : "-"}`);
    }
    lines.push("請重點分析：1) 近期營收與毛利率變化背後的產業動能 2) 三情境 EPS 與合理估值區間 3) 最大潛在風險與財報排雷 4) 目前位階是否值得布局。");
    return lines.join("\n");
  }

  function buildRevenueBarSvg(last12) {
    if (!Array.isArray(last12) || last12.length < 2) return "";
    const W = 340, H = 96, padT = 18, padB = 18, padX = 6;
    const maxR = Math.max(...last12.map(x => x.rev), 1);
    const barGap = 4;
    const barW = Math.max(8, ((W - padX * 2) - barGap * (last12.length - 1)) / last12.length);
    const barsHtml = last12.map((item, i) => {
      const x = padX + i * (barW + barGap);
      const h = Math.max(4, Math.round((item.rev / maxR) * (H - padT - padB)));
      const y = H - padB - h;
      const isLast = i === last12.length - 1;
      const up = item.yoy == null ? true : item.yoy >= 0;
      const fill = isLast ? "#f5b82e" : (up ? "rgba(239,68,68,0.72)" : "rgba(34,197,94,0.65)");
      const yoyTxt = item.yoy != null ? `${item.yoy >= 0 ? "+" : ""}${Math.round(item.yoy)}%` : "";
      const mLbl = `${item.month}月`;
      return `
        <rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${h}" rx="3" fill="${fill}" />
        ${(isLast || i % 2 === 1) && yoyTxt ? `<text x="${(x + barW / 2).toFixed(1)}" y="${Math.max(11, y - 4).toFixed(1)}" text-anchor="middle" font-size="8.5" fill="${up ? "#f87171" : "#4ade80"}" font-family="ui-monospace,monospace">${yoyTxt}</text>` : ""}
        <text x="${(x + barW / 2).toFixed(1)}" y="${H - 4}" text-anchor="middle" font-size="8.5" fill="${isLast ? "#f5b82e" : "#8b8f99"}">${mLbl}</text>
      `;
    }).join("");
    return `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:104px;display:block;">${barsHtml}</svg>`;
  }

  function getQuickPickList(ctx) {
    const out = [];
    const seen = new Set();
    const evalList = (ctx && ctx.getEvaluated && ctx.getEvaluated()) || [];
    const add = (id, name) => {
      if (!id || seen.has(id) || out.length >= 10) return;
      seen.add(id);
      out.push({ id, name: name || resolveName(id, ctx) });
    };
    if (ctx && ctx.getHeldIds) {
      ctx.getHeldIds().forEach(id => add(id));
    }
    if (ctx && ctx.getFavorites) {
      ctx.getFavorites().forEach(id => add(id));
    }
    ["2330", "2454", "2317", "2382", "3017", "6285", "3715", "2313"].forEach(id => {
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
    const add = (id, name) => {
      if (!id || seen.has(id) || out.length >= 8) return;
      seen.add(id);
      out.push({ id, name: name || id });
    };
    const evalList = (ctx && ctx.getEvaluated && ctx.getEvaluated()) || [];
    evalList.forEach(s => {
      if (`${s.id} ${s.name}`.toLowerCase().includes(q)) add(s.id, s.name);
    });
    const dir = (ctx && ctx.getFullDirectory && ctx.getFullDirectory()) || [];
    if (out.length < 8 && dir.length) {
      for (const r of dir) {
        const sid = String(r[0] || ""), sn = String(r[1] || "");
        if (`${sid} ${sn}`.toLowerCase().includes(q)) add(sid, sn);
        if (out.length >= 8) break;
      }
    }
    const upQ = rawQ.trim().toUpperCase();
    if (/^[1-9]\d{3}$/.test(upQ) && !seen.has(upQ)) add(upQ, upQ);
    return out;
  }

  function renderFundContent(ctx) {
    if (!state.activeId) {
      const picks = getQuickPickList(ctx);
      const first = picks[0] || { id: "2330", name: "台積電" };
      state.activeId = first.id;
      state.activeName = first.name;
    }

    const sid = state.activeId;
    const sname = resolveName(sid, ctx);
    const cached = _cache.get(sid);
    const data = cached ? cached.data : null;
    const loading = _inFlight.has(sid);

    // 首次進入自動拉取預設標的資料
    if (!data && !loading && !state.errorMsg) {
      setTimeout(() => fetchFundamentals(sid, sname, ctx, false), 0);
    }

    const evalList = (ctx && ctx.getEvaluated && ctx.getEvaluated()) || [];
    const st = evalList.find(x => x.id === sid) || null;
    const quickPicks = getQuickPickList(ctx);
    const searchHits = state.searchText.trim() ? searchStocksForFund(state.searchText, ctx) : [];

    const searchHtml = `
      <div class="info-card" style="padding:11px;margin-bottom:10px;">
        <div style="display:flex;gap:6px;align-items:center;">
          <input type="text" id="fundSearchInput" class="search-input" value="${esc(state.searchText)}" placeholder="輸入任意台股代號或名稱查基本面（例：2330、台積電、南亞）..." style="flex:1;padding:8px 11px;font-size:13px;" />
          <button class="btn btn-gold" id="btnFundSearchGo" style="padding:8px 12px;font-size:12.5px;flex-shrink:0;">查詢</button>
        </div>
        ${searchHits.length ? `
          <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:8px;">
            ${searchHits.map(h => `<button class="chip-pill ${h.id === sid ? "active" : ""}" data-fund-pick="${esc(h.id)}" data-fund-name="${esc(h.name)}" style="padding:4px 9px;font-size:11.5px;">${esc(h.id)} ${esc(h.name)}</button>`).join("")}
          </div>
        ` : `
          <div style="display:flex;gap:5px;flex-wrap:wrap;margin-top:8px;align-items:center;">
            <span style="font-size:10.5px;color:var(--text-muted);">快選：</span>
            ${quickPicks.slice(0, 8).map(h => `<button class="chip-pill ${h.id === sid ? "active" : ""}" data-fund-pick="${esc(h.id)}" data-fund-name="${esc(h.name)}" style="padding:3px 8px;font-size:11px;">${esc(h.name)}</button>`).join("")}
          </div>
        `}
      </div>
    `;

    // Antigravity 法人級基本面深研卡（直連使用者指定網址）
    const agCardHtml = `
      <div class="info-card" style="padding:12px;margin-bottom:10px;background:linear-gradient(135deg, rgba(245,184,46,0.12), rgba(56,189,248,0.08));border:1px solid rgba(245,184,46,0.38);">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <div>
            <div style="font-size:14.5px;font-weight:800;color:var(--text-strong);display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <span>📊 ${esc(sid)} ${esc(sname)}</span>
              ${st ? `<span class="${st.chgPct >= 0 ? "c-up" : "c-down"}" style="font-family:ui-monospace,monospace;font-size:13.5px;">${st.price.toFixed(st.price >= 100 ? 1 : 2)} (${st.chgPct >= 0 ? "+" : ""}${st.chgPct.toFixed(2)}%)</span>` : ""}
            </div>
            <div style="font-size:11px;color:var(--text-sub);margin-top:2px;">一鍵打包現價、本益比、月營收、季報三率與法人籌碼，送到 Antigravity 跑法人級深度基本面分析</div>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <button class="btn" data-fund-open-chart="${esc(sid)}" data-fund-name="${esc(sname)}" style="padding:6px 10px;font-size:11.5px;">📈 看布林K線</button>
            <button class="btn" id="btnFundReload" style="padding:6px 9px;font-size:11.5px;" title="重新整理財報數據">↻</button>
          </div>
        </div>
        <div style="display:flex;gap:7px;flex-wrap:wrap;margin-top:10px;">
          <button class="btn btn-gold" id="btnFundCopyAndAg" style="flex:1;min-width:210px;padding:8px 12px;font-size:12.5px;font-weight:800;">
            🚀 複製 ${esc(sname)} 數據並開啟 Antigravity 基本面深研
          </button>
          <a href="${ANTIGRAVITY_FUND_URL}" target="_blank" rel="noopener noreferrer" class="btn" style="padding:8px 12px;font-size:12px;text-decoration:none;display:inline-flex;align-items:center;">
            🔗 直接開啟 Antigravity
          </a>
        </div>
      </div>
    `;

    if (loading && !data) {
      return searchHtml + agCardHtml + `
        <div class="info-card" style="padding:26px;text-align:center;color:var(--text-sub);font-size:13px;">
          ⏳ 正在即時抓取 <strong>${esc(sid)} ${esc(sname)}</strong> 的本益比、月營收、季報三率與股利...
        </div>
      `;
    }

    if (!data && state.errorMsg) {
      return searchHtml + agCardHtml + `
        <div class="info-card" style="padding:18px;text-align:center;color:var(--text-sub);font-size:12.5px;">
          ⚠ 暫時無法取得 ${esc(sid)} 財報數據（${esc(state.errorMsg)}），你仍可直接點上方按鈕前往 Antigravity 或下方 Goodinfo 查詢。
        </div>
      `;
    }

    const per = data && data.per;
    const rev = data && data.latestRev;
    const lq = data && data.latestQ;

    const kpiHtml = `
      <div class="stat-grid-4" style="margin-bottom:10px;">
        <div class="stat-box">
          <div class="stat-l">本益比 PE</div>
          <div class="stat-v" style="color:var(--gold);">${per && per.pe != null ? per.pe : "-"}</div>
          <div class="stat-s">${per && per.peBandLabel ? `${per.peBandLabel} (${per.peMin}～${per.peMax})` : (per ? per.date : "-")}</div>
        </div>
        <div class="stat-box">
          <div class="stat-l">股價淨值比 PB</div>
          <div class="stat-v" style="color:var(--cyan);">${per && per.pb != null ? per.pb : "-"}</div>
          <div class="stat-s">殖利率 ${per && per.yieldPct != null ? per.yieldPct + "%" : "-"}</div>
        </div>
        <div class="stat-box">
          <div class="stat-l">近4季 EPS (TTM)</div>
          <div class="stat-v ${data && data.ttmEps > 0 ? "c-up" : ""}">${data && data.ttmEps != null ? data.ttmEps : (lq && lq.eps != null ? lq.eps : "-")}</div>
          <div class="stat-s">${lq ? `${lq.qLabel} 單季 ${lq.eps ?? "-"}` : "季報尚無資料"}</div>
        </div>
        <div class="stat-box">
          <div class="stat-l">最新月營收 YoY</div>
          <div class="stat-v ${rev && rev.yoy >= 0 ? "c-up" : "c-down"}">${rev && rev.yoy != null ? fmtPct(rev.yoy) : "-"}</div>
          <div class="stat-s">${rev ? `${rev.ym} · ${fmtYi(rev.rev)}` : "-"}</div>
        </div>
      </div>
    `;

    const peBarHtml = (per && per.pePosPct != null) ? `
      <div class="info-card" style="padding:10px 12px;margin-bottom:10px;">
        <div style="display:flex;justify-content:space-between;font-size:11.5px;margin-bottom:5px;">
          <span><strong>🎯 近 1 年本益比位階</strong>（低估 ${per.peMin} ～ 偏貴 ${per.peMax}）</span>
          <strong style="color:${per.pePosPct <= 30 ? "#22c55e" : (per.pePosPct >= 75 ? "#ef4444" : "var(--gold)")};">目前 ${per.pe}（${per.pePosPct}% 分位 · ${per.peBandLabel}）</strong>
        </div>
        <div style="height:8px;border-radius:99px;background:linear-gradient(90deg, #22c55e 0%, #f5b82e 50%, #ef4444 100%);position:relative;">
          <div style="position:absolute;top:-3px;left:calc(${per.pePosPct}% - 7px);width:14px;height:14px;border-radius:50%;background:#fff;border:2.5px solid #121216;box-shadow:0 1px 4px rgba(0,0,0,.6);"></div>
        </div>
      </div>
    ` : "";

    const revCardHtml = (data && data.last12Rev && data.last12Rev.length) ? `
      <div class="info-card" style="padding:11px;margin-bottom:10px;">
        <h3 style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:6px;">
          <span>📈 近 12 個月營收趨勢（紅=年增 / 綠=年減 / 金=最新月）</span>
          ${data.is12mHigh ? `<span class="pill-tag t-red" style="font-size:10px;">🔥 創近12月新高</span>` : ""}
        </h3>
        ${rev ? `
          <div style="display:flex;gap:10px;flex-wrap:wrap;font-size:12px;margin-bottom:6px;padding:6px 8px;border-radius:8px;background:var(--bg-sub);">
            <span>${rev.ym} 營收 <strong>${fmtYi(rev.rev)}</strong></span>
            <span>月增 MoM <strong class="${rev.mom >= 0 ? "c-up" : "c-down"}">${fmtPct(rev.mom)}</strong></span>
            <span>年增 YoY <strong class="${rev.yoy >= 0 ? "c-up" : "c-down"}">${fmtPct(rev.yoy)}</strong></span>
            <span>今年累計 <strong class="${data.ytdYoy >= 0 ? "c-up" : "c-down"}">${fmtYi(data.ytdCur)} (${fmtPct(data.ytdYoy)})</strong></span>
          </div>
        ` : ""}
        ${buildRevenueBarSvg(data.last12Rev)}
      </div>
    ` : "";

    const qTableHtml = (data && data.last6Q && data.last6Q.length) ? `
      <div class="info-card" style="padding:11px;margin-bottom:10px;">
        <h3 style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:6px;">
          <span>📑 近 6 季三率與單季 EPS</span>
          ${data.gmQoq != null ? `<span style="font-size:11px;color:${data.gmQoq >= 0 ? "var(--up-text)" : "var(--down-text)"};">毛利率季變動 ${data.gmQoq >= 0 ? "+" : ""}${data.gmQoq}%</span>` : ""}
        </h3>
        <div style="overflow-x:auto;">
          <table class="kb-tbl" style="width:100%;font-size:11.5px;">
            <thead>
              <tr>
                <th>季別</th>
                <th class="r">單季營收</th>
                <th class="r">毛利率</th>
                <th class="r">營益率</th>
                <th class="r">淨利率</th>
                <th class="r">單季EPS</th>
              </tr>
            </thead>
            <tbody>
              ${data.last6Q.slice().reverse().map(q => `
                <tr>
                  <td><strong>${esc(q.qLabel)}</strong></td>
                  <td class="r">${q.revenue > 0 ? fmtYi(q.revenue) : "-"}</td>
                  <td class="r">${q.gmPct != null ? `${q.gmPct}%` : "-"}</td>
                  <td class="r">${q.omPct != null ? `${q.omPct}%` : "-"}</td>
                  <td class="r">${q.nmPct != null ? `${q.nmPct}%` : "-"}</td>
                  <td class="r"><strong class="${q.eps >= 0 ? "c-up" : "c-down"}">${q.eps != null ? q.eps.toFixed(2) : "-"}</strong></td>
                </tr>
              `).join("")}
            </tbody>
          </table>
        </div>
      </div>
    ` : "";

    const divAndLinksHtml = `
      <div class="info-card" style="padding:11px;">
        ${data && data.divs && data.divs.length ? `
          <h3 style="margin-bottom:6px;">💰 近期股利與除息紀錄</h3>
          <div style="display:flex;flex-direction:column;gap:4px;margin-bottom:10px;font-size:11.5px;">
            ${data.divs.slice(0, 5).map(d => `
              <div style="display:flex;justify-content:space-between;gap:8px;padding:5px 8px;border-radius:7px;background:var(--bg-sub);">
                <span><strong>${esc(d.year)}</strong> · 除息 ${esc(d.exDate || "-")}</span>
                <span style="font-family:ui-monospace,monospace;">現金 <strong style="color:var(--gold);">${d.cash}</strong>${d.stock > 0 ? ` ＋ 股票 <strong>${d.stock}</strong>` : ""} 元</span>
              </div>
            `).join("")}
          </div>
        ` : ""}
        <h3 style="margin-bottom:7px;">🌐 外部權威基本面直達（${esc(sid)} ${esc(sname)}）</h3>
        <div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;">
          <a href="https://goodinfo.tw/tw/StockDetail.asp?STOCK_ID=${encodeURIComponent(sid)}" target="_blank" rel="noopener noreferrer" class="btn" style="text-align:center;text-decoration:none;font-size:12px;">📊 Goodinfo 財報總覽</a>
          <a href="https://statementdog.com/analysis/${encodeURIComponent(sid)}" target="_blank" rel="noopener noreferrer" class="btn" style="text-align:center;text-decoration:none;font-size:12px;">🐶 財報狗 三率/估值</a>
          <a href="https://www.cnyes.com/twstock/${encodeURIComponent(sid)}" target="_blank" rel="noopener noreferrer" class="btn" style="text-align:center;text-decoration:none;font-size:12px;">📰 鉅亨網 個股新聞</a>
          <a href="https://mops.twse.com.tw/mops/web/t05st01" target="_blank" rel="noopener noreferrer" class="btn" style="text-align:center;text-decoration:none;font-size:12px;">🏛️ 公開資訊觀測站</a>
        </div>
      </div>
    `;

    return searchHtml + agCardHtml + kpiHtml + peBarHtml + revCardHtml + qTableHtml + divAndLinksHtml;
  }

  function renderTabView(ctx) {
    const subTabs = `
      <div class="top-subtabs" style="margin-bottom:10px;">
        <button class="top-subtab ${state.subTab === "fund" ? "active" : ""}" data-fund-sub="fund">📊 個股基本面 & AI深研</button>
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
        ctx.toast(`找不到「${raw}」，請輸入 4 碼台股代號或正確股名`);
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
      if (ctx && ctx.toast) ctx.toast(`✅ 已複製 ${sid} ${sname} 基本面指令，正開啟 Antigravity！`);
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
        if (ctx && ctx.rerender) {
          ctx.rerender();
          const el = document.getElementById("fundSearchInput");
          if (el) { el.focus(); el.setSelectionRange(el.value.length, el.value.length); }
        }
      }, 160);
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
