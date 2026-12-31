/* ============================================================================
 * risk-coach.js — 台股布林 v8.0「主委 × 大叔風控官 ＋ 持倉記憶 ＋ 3 秒直觀結論引擎」
 * 所有個人交易紀錄、持倉與憲法筆記僅存於使用者本機瀏覽器 localStorage，絕不寫入公開 Repo。
 * ============================================================================ */
(function () {
  "use strict";

  const LS_TRADES = "tw_bb_rc_trades_v1";
  const LS_POSITIONS = "tw_bb_rc_positions_v1";
  const LS_RULES = "tw_bb_rc_rules_v1";
  const LS_LOGS = "tw_bb_rc_audit_logs_v1";

  const DEFAULT_RULES = {
    noMorningMargin: true,
    cooldownHours: 24,
    maxDailyTrades: 4,
    maxBiasPct: 10,
    requireStopLoss: true,
    maxSingleLossNtd: 15000,
    totalCapitalWan: 200,
    coreMinPct: 40,
    roastApiUrl: "",
    gooayeNotes:
      "1. 開槓桿（融資／當沖）就要有按紀律砍單的覺悟，絕不凹單，也絕不在開盤前 30 分鐘情緒亂追。\n" +
      "2. 砍完一檔就讓子彈飛，至少冷卻 24 小時，禁止 3～15 分鐘內怕飛又追回來當快樂寶貝。\n" +
      "3. 單日交易超過 4 筆通常是手癢不是機會，直接關 App。\n" +
      "4. 沒看懂產業與籌碼結構的題材股，賺賠比不到 2R 不出手。",
    uncleNotes:
      "1. 核心倉（如 0050／權值長線）與短線交易倉嚴格分帳，不拿核心資金去賭盤中波動。\n" +
      "2. 尊重景氣週期與大盤建議水位（防守期控在 30～45%），絕不滿倉開融資。\n" +
      "3. 少動多看，高頻刷單只會把報酬全送給券商跟證交稅。\n" +
      "4. 買進前先寫好劇本：為什麼買、看錯在哪認賠、預計抱多久。"
  };

  let state = {
    trades: [],
    positions: [],
    rules: Object.assign({}, DEFAULT_RULES),
    logs: [],
    subTab: "audit", // audit | positions | history | rules
    auditForm: {
      code: "",
      lots: "1",
      tradeType: "普通",
      entryPrice: "",
      stopLoss: "",
      reason: ""
    },
    lastAudit: null,
    detailAuditOpen: false,
    detailLastAudit: null,
    editingPosCode: null
  };

  let statsCache = null;

  function escHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function loadAll() {
    try {
      const t = JSON.parse(localStorage.getItem(LS_TRADES) || "[]");
      if (Array.isArray(t)) state.trades = t;
    } catch (_) {}
    try {
      const p = JSON.parse(localStorage.getItem(LS_POSITIONS) || "[]");
      if (Array.isArray(p)) state.positions = p;
    } catch (_) {}
    try {
      const r = JSON.parse(localStorage.getItem(LS_RULES) || "{}");
      if (r && typeof r === "object") state.rules = Object.assign({}, DEFAULT_RULES, r);
    } catch (_) {}
    try {
      const l = JSON.parse(localStorage.getItem(LS_LOGS) || "[]");
      if (Array.isArray(l)) state.logs = l.slice(0, 40);
    } catch (_) {}
    statsCache = null;
  }

  function saveTrades() {
    try { localStorage.setItem(LS_TRADES, JSON.stringify(state.trades)); } catch (_) {}
    statsCache = null;
  }
  function savePositions() {
    try { localStorage.setItem(LS_POSITIONS, JSON.stringify(state.positions)); } catch (_) {}
  }
  function saveRules() {
    try { localStorage.setItem(LS_RULES, JSON.stringify(state.rules)); } catch (_) {}
  }
  function saveLogs() {
    try { localStorage.setItem(LS_LOGS, JSON.stringify(state.logs.slice(0, 40))); } catch (_) {}
  }

  function getTwNow() {
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: "Asia/Taipei",
      year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit",
      hour12: false
    }).formatToParts(new Date());
    const m = {};
    parts.forEach(p => { m[p.type] = p.value; });
    const hour = Number(m.hour || 0);
    const minute = Number(m.minute || 0);
    const dateStr = `${m.year}-${m.month}-${m.day}`;
    const timeStr = `${m.hour}:${m.minute}:${m.second}`;
    const mins = hour * 60 + minute;
    const isMorningDanger = mins >= 9 * 60 && mins < 9 * 60 + 30;
    const isMarketHours = mins >= 9 * 60 && mins <= 13 * 60 + 35;
    return { dateStr, timeStr, hour, minute, mins, isMorningDanger, isMarketHours };
  }

  // --------------------------------------------------------------------------
  // 1. CSV Parser (支援群益/兆豐/標準台股 CSV 與 Tab 貼上)
  // --------------------------------------------------------------------------
  function parseCsvText(rawText) {
    const lines = String(rawText || "")
      .replace(/^\uFEFF/, "")
      .split(/\r?\n/)
      .map(l => l.trim())
      .filter(Boolean);
    if (!lines.length) return { added: 0, skipped: 0, total: state.trades.length };

    const sep = lines[0].includes("\t") ? "\t" : ",";
    const existingKeys = new Set(state.trades.map(t => t.key));
    let added = 0;
    let skipped = 0;

    lines.forEach((line, idx) => {
      if (idx === 0 && (line.includes("股票代號") || line.includes("買賣"))) return;
      const cols = line.split(sep).map(c => c.trim().replace(/^"|"$/g, ""));
      if (cols.length < 7) return;
      const date = cols[0];
      const code = cols[1];
      const name = cols[2];
      const side = cols[3];
      const type = cols[4] || "普通";
      const shares = Number(String(cols[5] || "0").replace(/,/g, "")) || 0;
      const price = Number(String(cols[6] || "0").replace(/,/g, "")) || 0;
      const amount = Number(String(cols[7] || "").replace(/,/g, "")) || Math.round(shares * price);
      const feeRaw = cols[8] !== undefined && cols[8] !== "" ? Number(String(cols[8]).replace(/,/g, "")) : null;
      const taxRaw = cols[9] !== undefined && cols[9] !== "" ? Number(String(cols[9]).replace(/,/g, "")) : null;
      const note = cols.slice(10).join(sep);

      if (!/^\d{4}-\d{2}-\d{2}$/.test(date) || !code || !(shares > 0) || !(price > 0)) return;
      const tmMatch = note.match(/(\d{2}:\d{2}:\d{2})/);
      const time = tmMatch ? tmMatch[1] : "";
      const key = `${date}|${time}|${code}|${side}|${type}|${shares}|${price}|${idx}`;
      // 使用穩定去重 key（不含行號，但允許同秒同價多筆以序號區分）
      const baseKey = `${date}|${time}|${code}|${side}|${type}|${shares}|${price}`;
      let dupIdx = 0;
      let stableKey = baseKey;
      // 若同批匯入內有重複完全一樣成交（如 12/23 09:40:58 濱川兩筆同價 60.3），保留批次內多筆，但跨次貼同一份 CSV 不重複
      const sameInState = state.trades.filter(t => t.baseKey === baseKey).length;
      const sameBeforeInBatch = lines.slice(0, idx).filter(prevLine => {
        const pc = prevLine.split(sep).map(c => c.trim().replace(/^"|"$/g, ""));
        if (pc.length < 7) return false;
        const pTm = (pc.slice(10).join(sep).match(/(\d{2}:\d{2}:\d{2})/) || [""])[0];
        const pSh = Number(String(pc[5] || "0").replace(/,/g, "")) || 0;
        const pPx = Number(String(pc[6] || "0").replace(/,/g, "")) || 0;
        return `${pc[0]}|${pTm}|${pc[1]}|${pc[3]}|${pc[4] || "普通"}|${pSh}|${pPx}` === baseKey;
      }).length;
      dupIdx = sameBeforeInBatch;
      stableKey = `${baseKey}#${dupIdx}`;

      if (existingKeys.has(stableKey) || sameBeforeInBatch < sameInState) {
        skipped++;
        return;
      }
      existingKeys.add(stableKey);
      state.trades.push({
        key: stableKey,
        baseKey,
        date,
        time,
        code,
        name,
        side,
        type,
        shares,
        price,
        amount,
        fee: Number.isFinite(feeRaw) ? feeRaw : null,
        tax: Number.isFinite(taxRaw) ? taxRaw : null,
        note
      });
      added++;
    });

    state.trades.sort((a, b) => (a.date + " " + (a.time || "99:99:99")).localeCompare(b.date + " " + (b.time || "99:99:99")));
    saveTrades();
    return { added, skipped, total: state.trades.length };
  }

  function timeToSec(t) {
    if (!t) return null;
    const p = t.split(":").map(Number);
    if (p.length < 2 || p.some(isNaN)) return null;
    return p[0] * 3600 + p[1] * 60 + (p[2] || 0);
  }

  // --------------------------------------------------------------------------
  // 2. Analytics & Hall of Shame Engine
  // --------------------------------------------------------------------------
  function getStats() {
    if (statsCache) return statsCache;
    const trades = state.trades;
    const daysSet = new Set();
    const byDay = {};
    const byStock = {};
    let totalVol = 0, buyVol = 0, sellVol = 0;
    let estTax = 0, estFeeLow = 0;
    let timedCount = 0, early30Count = 0;
    let marginSellCount = 0, earlyMarginSellCount = 0;

    trades.forEach(t => {
      daysSet.add(t.date);
      if (!byDay[t.date]) byDay[t.date] = { date: t.date, count: 0, vol: 0, stocks: new Set(), trades: [] };
      byDay[t.date].count++;
      byDay[t.date].vol += t.amount;
      byDay[t.date].stocks.add(t.code);
      byDay[t.date].trades.push(t);

      if (!byStock[t.code]) {
        byStock[t.code] = {
          code: t.code, name: t.name, count: 0,
          buyShares: 0, sellShares: 0, buyAmt: 0, sellAmt: 0,
          marginSellCount: 0, dayTradeCount: 0,
          trades: [], lastTrade: null, lastSell: null
        };
      }
      const bs = byStock[t.code];
      bs.count++;
      if (t.name) bs.name = t.name;
      bs.trades.push(t);
      bs.lastTrade = t;
      if (t.side === "買進") {
        bs.buyShares += t.shares;
        bs.buyAmt += t.amount;
        buyVol += t.amount;
      } else {
        bs.sellShares += t.shares;
        bs.sellAmt += t.amount;
        sellVol += t.amount;
        bs.lastSell = t;
        if (t.type === "融資") {
          bs.marginSellCount++;
          marginSellCount++;
          if (t.time && t.time >= "09:00:00" && t.time < "09:20:00") earlyMarginSellCount++;
        }
      }
      if (t.type === "當沖") bs.dayTradeCount++;
      totalVol += t.amount;

      if (t.time) {
        timedCount++;
        if (t.time >= "09:00:00" && t.time < "09:30:00") early30Count++;
      }

      if (t.tax != null) {
        estTax += t.tax;
      } else if (t.side === "賣出") {
        const rate = t.type === "當沖" ? 0.0015 : (t.code === "0050" ? 0.001 : 0.003);
        estTax += Math.round(t.amount * rate);
      }
      estFeeLow += Math.round(t.amount * 0.001425 * 0.28);
    });

    // 偵測「砍完 30 分鐘內反悔買回」黑歷史
    const rapidReentries = [];
    Object.values(byDay).forEach(dayObj => {
      const lastSellByCode = {};
      dayObj.trades.forEach(t => {
        const sec = timeToSec(t.time);
        if (t.side === "賣出" && sec != null) {
          lastSellByCode[t.code] = { trade: t, sec };
        } else if (t.side === "買進" && sec != null && lastSellByCode[t.code]) {
          const prev = lastSellByCode[t.code];
          const diffMin = Math.round((sec - prev.sec) / 60);
          if (diffMin >= 1 && diffMin <= 30) {
            rapidReentries.push({
              date: t.date,
              code: t.code,
              name: t.name,
              sellTime: prev.trade.time.slice(0, 5),
              sellPrice: prev.trade.price,
              buyTime: t.time.slice(0, 5),
              buyPrice: t.price,
              diffMin,
              chasedHigher: t.price >= prev.trade.price
            });
            delete lastSellByCode[t.code];
          }
        }
      });
    });

    // 各股整理（含完全結清價差與平均價差）
    const stockList = Object.values(byStock).map(s => {
      const netShares = s.buyShares - s.sellShares;
      const avgBuy = s.buyShares > 0 ? s.buyAmt / s.buyShares : 0;
      const avgSell = s.sellShares > 0 ? s.sellAmt / s.sellShares : 0;
      const matchedShares = Math.min(s.buyShares, s.sellShares);
      const matchedGross = matchedShares > 0 ? Math.round((avgSell - avgBuy) * matchedShares) : 0;
      const isFlat = netShares === 0 && matchedShares > 0;
      return Object.assign({}, s, {
        vol: s.buyAmt + s.sellAmt,
        netShares,
        avgBuy,
        avgSell,
        matchedShares,
        matchedGross,
        isFlat
      });
    }).sort((a, b) => b.vol - a.vol);

    const dayList = Object.values(byDay).sort((a, b) => b.count - a.count);
    const maxChurnDay = dayList[0] || null;
    const stock0050 = stockList.find(s => s.code === "0050") || null;

    // 找出今天已交易筆數（或資料中最後一天）
    const twNow = getTwNow();
    const todayCount = byDay[twNow.dateStr] ? byDay[twNow.dateStr].count : 0;

    statsCache = {
      totalTrades: trades.length,
      daysCount: daysSet.size,
      stockCount: stockList.length,
      totalVol, buyVol, sellVol,
      estTax,
      estFeeLow,
      estTotalFriction: estTax + estFeeLow,
      timedCount,
      early30Count,
      early30Pct: timedCount > 0 ? +(early30Count / timedCount * 100).toFixed(1) : 0,
      marginSellCount,
      earlyMarginSellCount,
      earlyMarginSellPct: marginSellCount > 0 ? +(earlyMarginSellCount / marginSellCount * 100).toFixed(1) : 0,
      rapidReentries,
      stockList,
      byStock,
      maxChurnDay,
      stock0050,
      todayCount,
      latestDate: trades.length ? trades[trades.length - 1].date : ""
    };
    return statsCache;
  }

  function getStockHistory(code) {
    const st = getStats();
    const s = st.byStock[code];
    if (!s) return null;
    const netShares = s.buyShares - s.sellShares;
    const avgBuy = s.buyShares > 0 ? s.buyAmt / s.buyShares : 0;
    const avgSell = s.sellShares > 0 ? s.sellAmt / s.sellShares : 0;
    const matchedShares = Math.min(s.buyShares, s.sellShares);
    const matchedGross = matchedShares > 0 ? Math.round((avgSell - avgBuy) * matchedShares) : 0;

    // 檢查冷卻期（最後一次賣出距今是否小於 cooldownHours）
    let inCooldown = false;
    let cooldownReason = "";
    if (s.lastSell) {
      const sellTsStr = `${s.lastSell.date}T${s.lastSell.time || "13:30:00"}+08:00`;
      const sellTs = Date.parse(sellTsStr);
      const hrs = Number.isFinite(sellTs) ? (Date.now() - sellTs) / 3600000 : 9999;
      if (hrs >= 0 && hrs < (state.rules.cooldownHours || 24)) {
        inCooldown = true;
        cooldownReason = `距上次賣出 (${s.lastSell.date} ${(s.lastSell.time || "").slice(0, 5)} @${s.lastSell.price}) 僅 ${Math.max(0.1, hrs).toFixed(1)} 小時`;
      }
    }

    const rapidHits = st.rapidReentries.filter(r => r.code === code);
    return {
      code,
      name: s.name,
      count: s.count,
      buyShares: s.buyShares,
      sellShares: s.sellShares,
      netShares,
      avgBuy,
      avgSell,
      matchedShares,
      matchedGross,
      marginSellCount: s.marginSellCount,
      dayTradeCount: s.dayTradeCount,
      lastTrade: s.lastTrade,
      lastSell: s.lastSell,
      inCooldown,
      cooldownReason,
      rapidHits
    };
  }

  function getHeldStockIds() {
    const set = new Set();
    state.positions.forEach(p => { if (p.code && Number(p.shares) > 0) set.add(p.code); });
    // 若還沒建立手動庫存，從交易紀錄取淨買超 > 0 的股票加入優先報價
    if (set.size === 0 && state.trades.length) {
      const st = getStats();
      st.stockList.forEach(s => { if (s.netShares > 0) set.add(s.code); });
    }
    return Array.from(set);
  }

  function autoInferPositionsFromTrades() {
    const st = getStats();
    const inferred = [];
    st.stockList.forEach(s => {
      if (s.netShares > 0) {
        // 用近期買進均價估計成本
        const recentBuys = s.trades.filter(t => t.side === "買進");
        let rem = s.netShares;
        let costAmt = 0;
        let lastType = "普通";
        for (let i = recentBuys.length - 1; i >= 0 && rem > 0; i--) {
          const take = Math.min(rem, recentBuys[i].shares);
          costAmt += take * recentBuys[i].price;
          rem -= take;
          if (i === recentBuys.length - 1) lastType = recentBuys[i].type;
        }
        const avgCost = s.netShares > 0 ? +(costAmt / s.netShares).toFixed(2) : +s.avgBuy.toFixed(2);
        inferred.push({
          code: s.code,
          name: s.name,
          shares: s.netShares,
          avgCost,
          isMargin: lastType === "融資",
          stopLoss: +(avgCost * 0.94).toFixed(2),
          thesis: `由對帳單推算（最近買進 ${recentBuys[recentBuys.length - 1]?.date || ""}）— 請補上買進劇本！`,
          updatedAt: getTwNow().dateStr
        });
      }
    });
    if (inferred.length) {
      state.positions = inferred;
      savePositions();
    }
    return inferred.length;
  }

  function getPortfolioExposure(evaluatedList) {
    const map = {};
    (evaluatedList || []).forEach(x => { map[x.id] = x; });
    let totalVal = 0;
    let marginVal = 0;
    let coreVal = 0;
    let totalCost = 0;
    const rows = state.positions.filter(p => Number(p.shares) > 0).map(p => {
      const liveSt = map[p.code];
      const px = liveSt && liveSt.price > 0 ? liveSt.price : p.avgCost;
      const mktVal = px * p.shares;
      const costVal = p.avgCost * p.shares;
      const pnl = mktVal - costVal;
      const pnlPct = costVal > 0 ? (pnl / costVal) * 100 : 0;
      totalVal += mktVal;
      totalCost += costVal;
      if (p.isMargin) marginVal += mktVal;
      if (p.code === "0050" || p.code === "006208" || p.code === "2330") coreVal += mktVal;
      const sysStop = liveSt && liveSt.tradePlan ? liveSt.tradePlan.stopLoss : null;
      const hitStop = p.stopLoss > 0 && px <= p.stopLoss;
      return Object.assign({}, p, { px, mktVal, costVal, pnl, pnlPct, liveSt, sysStop, hitStop });
    });
    const capNtd = Math.max(100000, (Number(state.rules.totalCapitalWan) || 200) * 10000);
    const exposurePct = +(totalVal / capNtd * 100).toFixed(1);
    const marginPct = +(marginVal / capNtd * 100).toFixed(1);
    const corePct = totalVal > 0 ? +(coreVal / totalVal * 100).toFixed(1) : 0;
    return { rows, totalVal, totalCost, totalPnl: totalVal - totalCost, exposurePct, marginPct, corePct, capNtd };
  }

  // --------------------------------------------------------------------------
  // 3. 3-Second Intuitive Verdict Engine (Fixes conflicting scores vs R:R!)
  // --------------------------------------------------------------------------
  function evaluateStockVerdict(st, dg) {
    if (!st) return null;
    const p = st.tradePlan;
    const hist = getStockHistory(st.id);
    const held = state.positions.find(x => x.code === st.id && x.shares > 0) || null;
    const tw = getTwNow();
    const maxBias = Number(state.rules.maxBiasPct) || 10;

    let nowRisk = 0, nowRiskPct = 0, nowRr1 = 0, nowRr2 = 0;
    if (p && p.stopLoss > 0 && st.price > p.stopLoss) {
      nowRisk = st.price - p.stopLoss;
      nowRiskPct = +((nowRisk / st.price) * 100).toFixed(1);
      nowRr1 = +(((p.t1 - st.price) / nowRisk)).toFixed(2);
      nowRr2 = +(((p.t2 - st.price) / nowRisk)).toFixed(2);
    }

    const highBias = st.dBias != null && st.dBias > maxBias;
    const aboveT1 = p && p.t1 > 0 && st.price >= p.t1 * 0.995;
    const hasChipWarn = st.penalties && st.penalties.length > 0;
    const inZone = p && p.status === "in_zone";
    const waitPull = p && p.status === "wait_pull";
    const broken = p && p.status === "broken";
    const avoid = !p || p.mode === "avoid";

    let level = "orange";
    let badge = "🟠 觀望觀察";
    let shortTag = "觀望";
    let headline = "目前格局尚未進入甜蜜進場區，先放自選觀察即可。";

    if (hist && hist.inCooldown) {
      level = "red";
      badge = "🔴 冷卻禁買";
      shortTag = "冷卻";
      headline = `剛賣出這檔還沒滿 ${state.rules.cooldownHours} 小時（${hist.cooldownReason}），嚴禁手癢追回！`;
    } else if (avoid || broken) {
      level = "red";
      badge = broken ? "🔴 已破防守・勿接刀" : "🔴 暫避觀望";
      shortTag = broken ? "破防" : "暫避";
      headline = broken
        ? `現價 ${st.price} 已跌破系統防守位 ${p.stopLoss}，別在半空中徒手接飛刀。`
        : (hasChipWarn ? `籌碼出現紅燈（${st.penalties.join("、")}），目前勝率不佳先閃遠一點。` : `結構尚未翻多，等站回 ${p ? p.entryLow : "關鍵均線"} 再看。`);
    } else if (aboveT1 || highBias || (waitPull && nowRr1 < 0.8)) {
      level = "yellow";
      badge = "🟡 好股太貴・等回測";
      shortTag = "等回";
      const pullTxt = p ? `${p.entryLow}～${p.entryHigh}` : "月線附近";
      if (aboveT1) {
        headline = `別被 ${st.grade}${st.score} 分騙去追！現價 ${st.price} 已衝過第一目標 ${p.t1}，現在買幾乎沒肉吃，乖乖等回測 ${pullTxt}。`;
      } else if (highBias) {
        headline = `乖離已飆到 +${st.dBias.toFixed(1)}%（紅線 ${maxBias}%），追高變快樂寶貝機率極高，等回測 ${pullTxt} 再出手。`;
      } else {
        headline = `現價高於進場區 +${p.distEntryPct}%，現在追的真實賺賠比僅 ${nowRr1}R；耐心等回測 ${pullTxt} 才有 ${p.rr1}R～${p.rr2}R。`;
      }
    } else if (inZone && !hasChipWarn && nowRr2 >= 1.5) {
      const isWeakFlow = st.sectorQuad === "ebbing" || (st.mainstreamFlow === false && (Number(st.flowMomScore) || 0) < 55);
      if (isWeakFlow) {
        level = "orange";
        badge = "🟠 打擊區但非主流";
        shortTag = "非主流";
        headline = `雖回到打擊區 (${p.entryLow}～${p.entryHigh})，但所屬「${st.theme || "族群"}」目前金流退潮／動能偏弱（金流×動能 ${st.flowMomScore ?? "-"} 分），容易變死魚盤，優先挑漲潮主流！`;
      } else {
        level = "green";
        badge = st.mainstreamFlow ? "🟢 主流打擊區・可按劇本打" : "🟢 已入進場區・可按劇本打";
        shortTag = "可打";
        const flowTxt = st.flowMomScore != null ? `｜金流×動能 ${st.flowMomScore} 分` : "";
        headline = `現價在進場區 (${p.entryLow}～${p.entryHigh}) 內${flowTxt}，防守 ${p.stopLoss}（風險 -${nowRiskPct}%），直看 T2 具 ${nowRr2}R 賺賠比。`;
      }
    } else {
      level = "orange";
      badge = inZone ? "🟠 區間內但有雜音" : "🟡 接近區間・留意防守";
      shortTag = "留意";
      headline = hasChipWarn
        ? `雖然在價格區間，但有「${st.penalties.join("、")}」雜音，要買只能小試單、嚴守 ${p.stopLoss}。`
        : `進場區 ${p.entryLow}～${p.entryHigh}，防守 ${p.stopLoss}（現價風險 -${nowRiskPct}%），分批布局不追市價。`;
    }

    // 主委一句話（綁個人歷史黑帳！）
    let gooayeLine = "";
    if (hist && hist.code === "0050") {
      gooayeLine = `主委點頭：你對帳單裡唯一穩穩賺錢的模範生（價差 ${hist.matchedGross >= 0 ? "+" : ""}${hist.matchedGross.toLocaleString()}），這檔才適合乖乖抱著睡覺。`;
    } else if (hist && hist.rapidHits.length > 0) {
      const r0 = hist.rapidHits[hist.rapidHits.length - 1];
      gooayeLine = `主委翻舊帳：快樂寶貝還記得嗎？你 ${r0.date} 才在這檔砍完 ${r0.sellPrice}，過 ${r0.diffMin} 分鐘又追回 ${r0.buyPrice}！今天沒寫好停損不准碰。`;
    } else if (hist && hist.matchedGross < -5000) {
      gooayeLine = `主委警告：你在 ${st.name} 已經交過 ${Math.abs(hist.matchedGross).toLocaleString()} 元學費（買賣 ${hist.count} 筆），別想在同一個坑裡靠凹單翻本！`;
    } else if (hist && hist.count >= 4) {
      gooayeLine = `主委碎念：你在這檔已經進出 ${hist.count} 筆（價差 ${hist.matchedGross >= 0 ? "+" : ""}${hist.matchedGross.toLocaleString()}），券商很愛你，但你真的有看懂這檔嗎？`;
    } else if (tw.isMorningDanger && state.rules.noMorningMargin) {
      gooayeLine = `主委開噴：現在是 09:00–09:30 早盤洗盤區！先去泡杯咖啡，不要剛開盤就開融資當市場流動性。`;
    } else if (shortTag === "非主流") {
      gooayeLine = `主委提醒：便宜不代表會漲！這檔目前沒金流沒動能，買進去只會看別人主流股噴出自己乾瞪眼。`;
    } else if (level === "yellow") {
      gooayeLine = `主委提醒：好股票不代表現在這根紅 K 能盲追，等回測支撐再接，追在阿呆山頂只會明天開盤 09:05 又砍地板。`;
    } else if (level === "green") {
      gooayeLine = `主委認證：主流金流＋位置＋賺賠比都過關！重點是「停損 ${p.stopLoss} 設好、別亂開槓桿」，破位就認錯不要演內心戲。`;
    } else {
      gooayeLine = `主委冷眼：位置不甜、結構不對，忍住不下單就是今天最好的交易。`;
    }

    const posRange = dg && dg.stance ? dg.stance.posRange : "30～45%";
    const uncleLine = held
      ? `大叔提醒：你目前持有 ${held.shares.toLocaleString()} 股（均價 ${held.avgCost}${held.isMargin ? "・融資" : ""}），先守好既有劇本停損 ${held.stopLoss || (p ? p.stopLoss : "-")}，別情緒加碼。`
      : `大叔提醒：大盤目前建議水位 ${posRange}，衛星短線單單筆停損請控制在 NT$${(state.rules.maxSingleLossNtd || 15000).toLocaleString()} 內。`;

    return {
      level, badge, shortTag, headline, gooayeLine, uncleLine,
      nowRiskPct, nowRr1, nowRr2, highBias, aboveT1,
      hist, held
    };
  }

  // --------------------------------------------------------------------------
  // 4. Pre-Trade Gatekeeper Audit Engine (主委 × 大叔下單前五道硬核審核)
  // --------------------------------------------------------------------------
  function auditProposedTrade(params, st, dg, evaluatedList) {
    const code = String(params.code || "").trim();
    const lots = Number(params.lots) || 0;
    const shares = Math.round(lots * 1000);
    const tradeType = params.tradeType || "普通"; // 普通 | 融資 | 當沖
    const isMargin = tradeType === "融資";
    const isDayTrade = tradeType === "當沖";
    const entryPrice = Number(params.entryPrice) || (st ? st.price : 0);
    const stopLoss = Number(params.stopLoss) || 0;
    const reason = String(params.reason || "").trim();

    const tw = getTwNow();
    const hist = getStockHistory(code);
    const stats = getStats();
    const verdict = st ? evaluateStockVerdict(st, dg) : null;
    const exp = getPortfolioExposure(evaluatedList);
    const orderVal = shares * entryPrice;
    const nextExposurePct = +((exp.totalVal + orderVal) / exp.capNtd * 100).toFixed(1);
    const _posNums = dg && dg.stance && dg.stance.posRange ? dg.stance.posRange.match(/\d+/g) : null;
    const maxRecPos = _posNums && _posNums.length ? (Number(_posNums[_posNums.length - 1]) || 60) : 60;

    const checks = [];
    let blocks = 0;
    let warns = 0;

    // 1. 時段與融資檢查
    if (tw.isMorningDanger && (isMargin || isDayTrade) && state.rules.noMorningMargin) {
      blocks++;
      checks.push({
        status: "block",
        title: "⏰ 早盤紅區＋槓桿（09:00–09:30）",
        detail: `現在台灣時間 ${tw.timeStr.slice(0, 5)}，你歷史紀錄有 ${stats.earlyMarginSellPct || 55}% 融資都在開盤前 20 分鐘恐慌砍低，此規則直接紅燈！`
      });
    } else if (isMargin || isDayTrade) {
      warns++;
      checks.push({
        status: "warn",
        title: `⚡ 使用高風險類別：${tradeType}`,
        detail: isDayTrade
          ? "你對帳單裡當沖高頻刷單（如 12/18 濱川 13 筆）長期扣完稅費期望值偏低，確定有明確量價訊號嗎？"
          : "開融資會大幅降低抗震度，盤中甩一下就容易隔天 09:05 砍在地板。"
      });
    } else {
      checks.push({
        status: "pass",
        title: "⏰ 時段與交易類別",
        detail: `現股普通單（${tw.timeStr.slice(0, 5)}），沒有在早盤紅區開槓桿。`
      });
    }

    // 1B. 現貨抄底 78.1% 濾網專屬檢查（限現股、嚴禁開槓桿）
    if (st && st.spotDip && st.spotDip.triggered) {
      if (isMargin || isDayTrade) {
        blocks++;
        checks.push({
          status: "block",
          title: "🚫 現貨抄底訊號嚴禁開槓桿！",
          detail: `這檔觸發的是「MACD<0走低＋RSI(2)<10＋破布林下軌」現貨撿便宜濾網（近10年32筆勝率78.1%、均抱12天彈回 20MA ${st.spotDip.bbMid}）。前提是不開槓桿分批撿現貨，開${tradeType}接刀只會先被洗斷頭！`
        });
      } else {
        checks.push({
          status: "pass",
          title: "💎 符合現貨抄底 3/3 濾網（近10年勝率 78.1%）",
          detail: `MACD ${st.spotDip.macd} (<3日前 ${st.spotDip.macd3}) · RSI(2) ${st.spotDip.rsi2} · 破下軌 ${st.spotDip.bbDn}。不開槓桿分批撿現貨，目標彈回 20MA（${st.spotDip.bbMid} · 空間 +${st.spotDip.toMa20Pct}%）獲利了結！`
        });
      }
    }

    // 2. 冷卻期 & 個人黑歷史檢查
    if (hist && hist.inCooldown) {
      blocks++;
      checks.push({
        status: "block",
        title: "🧊 停損冷卻期違規（防 3～15 分鐘買回）",
        detail: `${hist.cooldownReason}，強制冷卻 ${state.rules.cooldownHours} 小時內嚴禁反悔追回！`
      });
    } else if (hist && (hist.rapidHits.length > 0 || hist.matchedGross < -8000)) {
      warns++;
      checks.push({
        status: "warn",
        title: "💀 此股有重傷前科",
        detail: `過去在 ${hist.name} 進出 ${hist.count} 筆，已結算價差 ${hist.matchedGross >= 0 ? "+" : ""}${hist.matchedGross.toLocaleString()} 元${hist.rapidHits.length ? `，且曾有 ${hist.rapidHits.length} 次砍完 30 分內追回紀錄` : ""}。`
      });
    } else {
      checks.push({
        status: "pass",
        title: "🧊 冷卻期與前科檢查",
        detail: hist ? `過去交易 ${hist.count} 筆，未處於剛賣出冷卻期。` : "無近期砍單冷卻紀錄。"
      });
    }

    // 3. 停損價與單筆實賠風險
    const estLossNtd = stopLoss > 0 && entryPrice > stopLoss ? Math.round((entryPrice - stopLoss) * shares) : null;
    const estLossPct = stopLoss > 0 && entryPrice > stopLoss ? +(((entryPrice - stopLoss) / entryPrice) * 100).toFixed(1) : null;
    if (state.rules.requireStopLoss && (!(stopLoss > 0) || stopLoss >= entryPrice)) {
      blocks++;
      checks.push({
        status: "block",
        title: "🛡️ 停損位缺失或不合理",
        detail: `還沒寫合理停損價（必須低於進場價 ${entryPrice}）！沒有出場點的單都是賭博單。${st && st.tradePlan ? `系統防守位參考：${st.tradePlan.stopLoss}` : ""}`
      });
    } else if (estLossNtd > (state.rules.maxSingleLossNtd || 15000)) {
      blocks++;
      checks.push({
        status: "block",
        title: "💸 單筆停損金額超標",
        detail: `若打到停損 ${stopLoss}（-${estLossPct}%），這單會實賠 NT$${estLossNtd.toLocaleString()}，超過你設的上限 NT$${(state.rules.maxSingleLossNtd || 15000).toLocaleString()}！請縮小張數。`
      });
    } else {
      checks.push({
        status: "pass",
        title: "🛡️ 停損與單筆風險可控",
        detail: estLossNtd != null
          ? `停損 ${stopLoss}（-${estLossPct}%），看錯實賠約 NT$${estLossNtd.toLocaleString()}（上限 ${(state.rules.maxSingleLossNtd || 15000).toLocaleString()}）。`
          : "已通過停損檢查。"
      });
    }

    // 4. 系統位置、乖離與現價賺賠比
    if (st && st.tradePlan) {
      const p = st.tradePlan;
      const customRisk = stopLoss > 0 && entryPrice > stopLoss ? (entryPrice - stopLoss) : (entryPrice - p.stopLoss);
      const customRr1 = customRisk > 0 ? +(((p.t1 - entryPrice) / customRisk)).toFixed(2) : 0;
      const customRr2 = customRisk > 0 ? +(((p.t2 - entryPrice) / customRisk)).toFixed(2) : 0;
      if (verdict && (verdict.aboveT1 || verdict.highBias || p.mode === "avoid" || p.status === "broken")) {
        blocks++;
        checks.push({
          status: "block",
          title: "🎯 價格位置不甜（追高／破防警報）",
          detail: verdict.headline + `（以你的價格算 T1 僅 ${customRr1}R / T2 ${customRr2}R）`
        });
      } else if (p.status === "wait_pull" || customRr2 < 1.5) {
        warns++;
        checks.push({
          status: "warn",
          title: "🎯 略高於進場區或賺賠比偏低",
          detail: `系統進場區 ${p.entryLow}～${p.entryHigh}，以 ${entryPrice} 買進到 T2(${p.t2}) 為 ${customRr2}R，建議掛低接單不要追市價。`
        });
      } else {
        checks.push({
          status: "pass",
          title: "🎯 符合系統進場區與賺賠比",
          detail: `在進場區 ${p.entryLow}～${p.entryHigh} 附近，到 T1(${p.t1}) ${customRr1}R / T2(${p.t2}) ${customRr2}R。`
        });
      }
    } else {
      warns++;
      checks.push({
        status: "warn",
        title: "🎯 非高流動性 160 檔主池",
        detail: "此代號不在主池資料中，系統無法自動驗算布林進場區，請務必自行確認流動性與籌碼。"
      });
    }

    // 5. 水位、今日刷單頻率 & 買進理由
    const overTrades = stats.todayCount >= (state.rules.maxDailyTrades || 4);
    const overPos = nextExposurePct > maxRecPos + 5;
    const weakReason = reason.length < 6;
    if (overTrades || overPos) {
      if (overTrades) blocks++;
      else warns++;
      checks.push({
        status: overTrades ? "block" : "warn",
        title: "📊 頻率與總水位控管",
        detail: `${overTrades ? `今日已交易 ${stats.todayCount} 筆達上限（${state.rules.maxDailyTrades} 筆），強制收手！` : ""}${overPos ? `買進後總水位將達 ${nextExposurePct}%（超過大盤建議上限 ${maxRecPos}%）。` : ""}`
      });
    } else if (weakReason) {
      warns++;
      checks.push({
        status: "warn",
        title: "📝 買進劇本太薄弱",
        detail: "連一句超過 6 個字的買進理由都寫不出來，八成只是看盤手癢或聽消息想沖！"
      });
    } else {
      checks.push({
        status: "pass",
        title: "📊 水位、頻率與理由過關",
        detail: `買進後總水位約 ${nextExposurePct}%（建議上限 ${maxRecPos}%），今日已交易 ${stats.todayCount} 筆。`
      });
    }

    // 總裁決與主委＋大叔開罵文案
    let finalLevel = "green";
    let finalTitle = "✅ 審核過關：照劇本執行，嚴守停損！";
    let roastGooaye = "";
    let roastUncle = "";

    const stName = st ? `${st.id} ${st.name}` : (hist ? `${code} ${hist.name}` : code);
    if (blocks > 0) {
      finalLevel = "red";
      finalTitle = "🛑 主委沒收你的滑鼠：快樂寶貝退下！";
      roastGooaye = `「蛤？你真的要在這種條件下買 ${stName} ${lots} 張（${tradeType}）？` +
        `紅燈直接亮了 ${blocks} 顆欸！` +
        (hist && hist.matchedGross < 0 ? `你在這檔已經賠過 ${Math.abs(hist.matchedGross).toLocaleString()} 了還沒學乖？` : "") +
        (isMargin ? `又想開融資，準備明天 09:05 開盤恐慌砍在阿呆谷喔？` : "") +
        (reason ? `你說的理由「${reason}」聽起來根本就是 FOMO 找藉口。` : `連買進理由都懶得寫，你乾脆直接把錢匯給券商算了。`) +
        `現在手離開滑鼠，去喝口水，這單不准下！」`;
      roastUncle = `大叔補刀：你歷史紀錄裡最賺錢、最省心的其實是 0050，不是這種硬追的短線單。目前總水位進場後會到 ${nextExposurePct}%（大盤建議 ${dg && dg.stance ? dg.stance.posRange : "30～45%"}），少做一筆爛交易就是多賺一筆。`;
    } else if (warns > 0) {
      finalLevel = "yellow";
      finalTitle = "⚠️ 黃燈警戒：可觀察，但建議減碼或改掛低接";
      roastGooaye = `「好啦，沒有直接觸發硬紅線，但黃燈也有 ${warns} 顆，算你半個快樂寶貝。` +
        `要打 ${stName} 可以，張數砍半或改掛進場區下緣低接，停損 ${stopLoss || (st && st.tradePlan ? st.tradePlan.stopLoss : "先設好")} 跌破直接砍，不要又演『再等五分鐘看看』！」`;
      roastUncle = `大叔建議：單筆最大風險控制好（預估實賠 ${estLossNtd != null ? "NT$" + estLossNtd.toLocaleString() : "待填停損"}），確定這筆屬於你的衛星短線預算，不要動到核心長線資金。`;
    } else {
      finalLevel = "green";
      finalTitle = "✅ 主委放行：這筆像個有紀律的交易者";
      roastGooaye = `「難得看你沒在亂沖欸！${stName} 位置、賺賠比、停損 ${stopLoss}（實賠約 NT$${(estLossNtd || 0).toLocaleString()}）跟水位都交代清楚了。照表操課就好，買完關掉看盤軟體，不要 15 分鐘後又手癢亂賣！」`;
      roastUncle = `大叔肯定：先寫劇本再下單就贏過市場八成人了。把這筆存進「持倉劇本」，之後就按計畫執行。`;
    }

    const res = {
      ts: `${tw.dateStr} ${tw.timeStr.slice(0, 5)}`,
      code,
      name: st ? st.name : (hist ? hist.name : ""),
      lots,
      shares,
      tradeType,
      entryPrice,
      stopLoss,
      reason,
      estLossNtd,
      nextExposurePct,
      finalLevel,
      finalTitle,
      checks,
      roastGooaye,
      roastUncle
    };

    state.logs.unshift({
      ts: res.ts, code: res.code, name: res.name,
      lots: res.lots, tradeType: res.tradeType, entryPrice: res.entryPrice,
      finalLevel: res.finalLevel, finalTitle: res.finalTitle
    });
    saveLogs();
    return res;
  }

  // 選填：若使用者在設定裡填了 Cloudflare Worker /roast AI 端點，可即時叫真 AI 逐字拷問
  async function requestRemoteAiRoast(auditRes, st) {
    const url = (state.rules.roastApiUrl || "").trim();
    if (!url) return null;
    const hist = getStockHistory(auditRes.code);
    const payload = {
      stock: st ? {
        id: st.id, name: st.name, price: st.price, chgPct: st.chgPct,
        score: st.score, grade: st.grade, dBias: st.dBias,
        tradePlan: st.tradePlan, penalties: st.penalties
      } : { id: auditRes.code, name: auditRes.name },
      proposed: {
        lots: auditRes.lots, tradeType: auditRes.tradeType,
        entryPrice: auditRes.entryPrice, stopLoss: auditRes.stopLoss,
        reason: auditRes.reason, estLossNtd: auditRes.estLossNtd
      },
      history: hist,
      rules: {
        gooayeNotes: state.rules.gooayeNotes,
        uncleNotes: state.rules.uncleNotes
      }
    };
    const resp = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    return data.roast || data.reply || data.text || JSON.stringify(data);
  }

  // --------------------------------------------------------------------------
  // 5. UI Renderers (首頁 3 秒作戰卡 / 個股 3 秒結論卡 / 🛡️ 風控專屬分頁)
  // --------------------------------------------------------------------------
  function renderOverviewActionCard(dg, evaluatedList, taiexDip, crashRadar) {
    const stc = dg.stance;
    const tw = getTwNow();
    const stats = getStats();
    const exp = getPortfolioExposure(evaluatedList);
    const maxRecPos = Number((stc.posRange.match(/(\d+)\s*%?\s*$/) || [])[1]) || 50;
    const isOverPos = exp.rows.length > 0 && exp.exposurePct > maxRecPos;

    // 偵測冷卻中標的
    const coolingStocks = stats.stockList.filter(s => {
      const h = getStockHistory(s.code);
      return h && h.inCooldown;
    }).slice(0, 3);

    // 偵測現貨抄底 78.1% 濾網（MACD<0且低於3日前 ＋ RSI(2)<10 ＋ 收破布林下軌 → 不開槓桿分批撿現貨、彈回20MA停利）
    const dipHits = (evaluatedList || [])
      .filter(s => s && s.spotDip && s.spotDip.triggered)
      .sort((a, b) => (a.spotDip.rsi2 - b.spotDip.rsi2) || (b.valYi - a.valYi));
    const dipNear = (evaluatedList || [])
      .filter(s => s && s.spotDip && s.spotDip.near)
      .sort((a, b) => (a.spotDip.rsi2 - b.spotDip.rsi2) || (b.valYi - a.valYi))
      .slice(0, 3);

    const fmtMissingConds = (d) => {
      if (!d) return "";
      const miss = [];
      if (!d.condMacd) miss.push("MACD<0走低");
      if (!d.condRsi2) miss.push(`RSI2<10(現${d.rsi2})`);
      if (!d.condBbDn) miss.push("破下軌");
      return miss.join("、");
    };

    let taiexDipHtml = "";
    if (taiexDip && taiexDip.triggered) {
      taiexDipHtml = `<span style="color:#38bdf8;font-weight:800;">🔥 大盤 3/3 亮燈！</span>MACD ${taiexDip.macd} 走低 · RSI(2) ${taiexDip.rsi2} · 破下軌 ${Math.round(taiexDip.bbDn).toLocaleString()} → <strong style="color:var(--gold);">不開槓桿分批撿現貨，彈回 20MA（${Math.round(taiexDip.bbMid).toLocaleString()} / +${taiexDip.toMa20Pct}%）停利</strong>（近10年32筆勝率78.1%・均抱12天）`;
    } else if (taiexDip && taiexDip.near) {
      taiexDipHtml = `<span style="color:var(--gold);font-weight:700;">👀 大盤逼近 2/3</span>（還差 ${fmtMissingConds(taiexDip)}｜彈回20MA空間 +${taiexDip.toMa20Pct}%）`;
    } else if (taiexDip) {
      taiexDipHtml = `大盤待機（${taiexDip.passedCount}/3 · RSI(2) ${taiexDip.rsi2}）`;
    } else {
      taiexDipHtml = `大盤待機（MACD<0走低＋RSI2<10＋破下軌）`;
    }

    let stockDipHtml = "";
    if (dipHits.length > 0) {
      const pills = dipHits.slice(0, 5).map(s =>
        `<button class="rc-mini-btn" data-open="${escHtml(s.id)}" style="border-color:rgba(56,189,248,.55);color:#38bdf8;background:rgba(56,189,248,.12);padding:2px 7px;">💎 ${escHtml(s.name)} <span style="opacity:.85;">+${s.spotDip.toMa20Pct}%→20MA</span></button>`
      ).join(" ");
      stockDipHtml = `<div style="margin-top:5px;display:flex;align-items:center;gap:5px;flex-wrap:wrap;"><span style="color:#38bdf8;font-weight:700;font-size:11px;">個股亮燈 ${dipHits.length} 檔（限現股・禁融資）：</span>${pills}</div>`;
    } else if (dipNear.length > 0) {
      const pills = dipNear.map(s =>
        `<button class="rc-mini-btn" data-open="${escHtml(s.id)}" style="padding:2px 7px;font-size:10.5px;">${escHtml(s.name)} <span style="color:var(--text-muted);">RSI2 ${s.spotDip.rsi2}</span></button>`
      ).join(" ");
      stockDipHtml = `<div style="margin-top:4px;display:flex;align-items:center;gap:5px;flex-wrap:wrap;"><span style="color:var(--text-muted);font-size:11px;">個股 0 檔亮燈｜2/3 逼近：</span>${pills}</div>`;
    } else {
      stockDipHtml = ` · 個股 0 檔符合（待機中）`;
    }

    // 盤中即時金流×動能主流（不追極端過熱 dBias <= 16%，優先族群漲潮/輪動＋盤中放量點火）
    const flowMomLeaders = (evaluatedList || [])
      .filter(s => s && s.passMoney && s.mainstreamFlow && !s.retailKnife && !s.warrantDump && (s.dBias == null || s.dBias <= 16) && (s.chgPct == null || s.chgPct >= -0.5))
      .sort((a, b) => ((b.flowMomScore || 0) - (a.flowMomScore || 0)) || (b.score - a.score))
      .slice(0, 3);

    const flowRowHtml = flowMomLeaders.length > 0
      ? `
          <div class="rc-ac-row">
            <span class="rc-ac-ic">🔥</span>
            <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;flex-wrap:wrap;width:100%;">
              <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
                <strong>盤中主流：</strong>
                ${flowMomLeaders.map(s => {
                  const pctStr = s.chgPct >= 0 ? `+${s.chgPct.toFixed(1)}%` : `${s.chgPct.toFixed(1)}%`;
                  const volTag = s.volSurgeRatio >= 1.4 ? ` 量${s.volSurgeRatio.toFixed(1)}x` : "";
                  return `<button class="rc-mini-btn" data-open="${escHtml(s.id)}" style="border-color:rgba(248,113,113,.35);padding:2px 7px;">${escHtml(s.name)} <span class="${s.chgPct >= 0 ? "c-up" : "c-down"}" style="font-weight:800;">${pctStr}</span> <span style="opacity:.75;font-size:10px;">流${s.flowMomScore}${volTag}</span></button>`;
                }).join("")}
              </div>
              <button class="rc-mini-btn gold" data-go-chip="flow_mom">全部 ›</button>
            </div>
          </div>`
      : "";

    // 系統性崩盤減碼雷達（5 燈：VIX結構 / HYG信用 / 匯率×費半 / 盤面廣度 / 破月籌碼）
    let crashRadarHtml = "";
    if (crashRadar && Array.isArray(crashRadar.items)) {
      const cr = crashRadar;
      const isAlert = cr.lightsOn >= 2;
      const borderCol = cr.level === "danger"
        ? "rgba(239,68,68,.55)"
        : (cr.level === "high" ? "rgba(249,115,22,.50)" : (cr.level === "warn" ? "rgba(245,158,11,.45)" : ""));
      const bgCol = cr.level === "danger"
        ? "rgba(239,68,68,.11)"
        : (cr.level === "high" ? "rgba(249,115,22,.10)" : (cr.level === "warn" ? "rgba(245,158,11,.09)" : ""));
      const dots = cr.items.map(it =>
        `<span title="${escHtml(it.name)}: ${escHtml(it.val)}" style="display:inline-block;width:7px;height:7px;border-radius:50%;background:${it.on ? "#ef4444" : "rgba(16,185,129,.55)"};"></span>`
      ).join("");
      const detailRows = cr.items.map(it => `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:3px 0;border-bottom:1px dashed var(--border);font-size:11px;">
          <span style="font-weight:700;color:${it.on ? "#f87171" : "var(--text-sub)"};white-space:nowrap;">${it.on ? "🔴" : "🟢"} ${escHtml(it.name)}</span>
          <span style="font-family:var(--font-mono);color:var(--text);text-align:right;">${escHtml(it.val)}</span>
        </div>
      `).join("");
      crashRadarHtml = `
        <div class="rc-ac-row" ${isAlert ? `style="background:${bgCol};border:1px solid ${borderCol};border-radius:8px;padding:6px 8px;"` : ""}>
          <span class="rc-ac-ic">${isAlert ? "🚨" : "🛡️"}</span>
          <details style="width:100%;" ${isAlert ? "open" : ""}>
            <summary style="cursor:pointer;list-style:none;display:flex;align-items:center;justify-content:space-between;gap:6px;flex-wrap:wrap;">
              <span>
                <strong>崩盤雷達：</strong>
                <strong style="color:${isAlert ? (cr.level === "danger" ? "#f87171" : "var(--gold)") : "var(--accent)"};">${escHtml(cr.badge)}</strong>
                <span style="color:var(--text-sub);margin-left:4px;">${escHtml(cr.action)}</span>
              </span>
              <span style="display:inline-flex;align-items:center;gap:3px;font-size:10.5px;color:var(--text-muted);">${dots} <span style="margin-left:3px;">▾</span></span>
            </summary>
            <div style="margin-top:6px;padding-top:4px;border-top:1px solid var(--border);">
              ${detailRows}
              <div style="margin-top:4px;font-size:10.5px;color:var(--text-muted);">紀律：2燈清融資(50-60%) · 3燈停新單降倉(30-40%) · ≥4燈純核心現貨(≤25%)</div>
            </div>
          </details>
        </div>
      `;
    }

    const stanceLevel = stc.key === "cold_defend"
      ? "red"
      : (stc.key === "bull_overheat" ? "orange" : (stc.key === "aggressive" || stc.key === "panic_buy" ? "green" : "yellow"));

    return `
      <section class="rc-action-card rc-lvl-${stanceLevel}">
        <div class="rc-ac-top">
          <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap;">
            <span class="rc-badge rc-b-${stanceLevel}">🚦 今日 3 秒作戰卡</span>
            <strong style="font-size:13.5px;color:var(--text-strong);">${escHtml(stc.short)} · 建議水位 ${escHtml(stc.posRange)}</strong>
          </div>
          <button class="rc-mini-btn" data-rc-go="audit">🛡️ 主委風控 ›</button>
        </div>

        <div class="rc-ac-grid">
          <div class="rc-ac-row">
            <span class="rc-ac-ic">✅</span>
            <div><strong>今日原則：</strong>${escHtml(stc.summary || "守日K 8MA，只接低乖離 ≤6% 回測，不追開盤紅K。")}</div>
          </div>
          ${crashRadarHtml}
          ${flowRowHtml}
          <div class="rc-ac-row ${tw.isMorningDanger ? "rc-danger-flash" : ""}">
            <span class="rc-ac-ic">🚫</span>
            <div><strong>主委紅線：</strong>${tw.isMorningDanger
              ? `<span class="c-up" style="font-weight:800;">現在 ${tw.timeStr.slice(0, 5)} 早盤高危區！禁開新融資（你歷史 ${stats.earlyMarginSellPct || 55}% 融資停損都在早盤砍地板！）</span>`
              : `09:00–09:30 禁開新融資 · 單日上限 ${state.rules.maxDailyTrades} 筆（今日 ${stats.todayCount} 筆）${coolingStocks.length ? ` · 冷卻中：${coolingStocks.map(x => x.name).join("、")}` : ""}`}
            </div>
          </div>
          <div class="rc-ac-row" ${(taiexDip && taiexDip.triggered) || dipHits.length > 0 ? `style="background:rgba(56,189,248,.10);border:1px solid rgba(56,189,248,.35);border-radius:8px;padding:6px 8px;"` : ""}>
            <span class="rc-ac-ic">💎</span>
            <div style="width:100%;">
              <strong>現貨抄底：</strong>${taiexDipHtml}${dipHits.length > 0 || dipNear.length > 0 ? stockDipHtml : stockDipHtml}
            </div>
          </div>
          <div class="rc-ac-row">
            <span class="rc-ac-ic">💼</span>
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;width:100%;">
              ${exp.rows.length > 0
                ? `<span><strong>我的持倉：</strong>${exp.rows.length} 檔 · 水位 <strong class="${isOverPos ? "c-up" : "c-down"}">${exp.exposurePct}%</strong>${isOverPos ? "（⚠超標）" : ""} · 帳面 <strong class="${exp.totalPnl >= 0 ? "c-up" : "c-down"}">${exp.totalPnl >= 0 ? "+" : ""}${Math.round(exp.totalPnl).toLocaleString()}</strong></span>`
                : (stats.totalTrades > 0
                  ? `<span><strong>已載入 ${stats.totalTrades} 筆紀錄</strong>（${stats.daysCount} 交易日）· 尚未確認目前庫存</span>`
                  : `<span><strong>尚未匯入個人對帳單</strong> — 1 秒貼上 CSV 立即啟用主委記憶與持倉監控</span>`)}
              ${stats.totalTrades === 0
                ? `<button class="rc-mini-btn gold" data-rc-go="history">📥 匯入 CSV</button>`
                : (exp.rows.length === 0 ? `<button class="rc-mini-btn gold" data-rc-go="positions">💼 匯入持倉</button>` : `<button class="rc-mini-btn" data-rc-go="positions">看持倉</button>`)}
            </div>
          </div>
        </div>
      </section>
    `;
  }

  function renderDetailVerdictHtml(st, dg) {
    const v = evaluateStockVerdict(st, dg);
    if (!v) return "";
    const p = st.tradePlan;
    const dip = st.spotDip;
    const f = state.auditForm;
    const defaultStop = p && p.stopLoss > 0 ? p.stopLoss : +(st.price * 0.94).toFixed(2);
    const curLots = f.code === st.id ? f.lots : "1";
    const curType = f.code === st.id ? f.tradeType : "普通";
    const curStop = f.code === st.id && f.stopLoss ? f.stopLoss : String(defaultStop);
    const curReason = f.code === st.id ? f.reason : "";

    let spotDipBannerHtml = "";
    if (dip && dip.triggered) {
      spotDipBannerHtml = `
        <div style="margin:8px 0;padding:8px 10px;border-radius:9px;background:rgba(56,189,248,.12);border:1px solid rgba(56,189,248,.45);font-size:12px;line-height:1.5;">
          <div style="font-weight:800;color:#38bdf8;">💎 現貨抄底濾網 3/3 亮燈（限現股・禁槓桿｜近10年勝率 78.1%・均抱 12 天）</div>
          <div style="color:var(--text-main);margin-top:2px;">
            日線 <strong>MACD ${dip.macd}</strong>（低於3日前 ${dip.macd3}）＋ <strong>RSI(2) ${dip.rsi2}</strong>（&lt;10）＋ <strong>收破下軌 ${dip.bbDn}</strong>
          </div>
          <div style="color:var(--gold);font-weight:700;margin-top:2px;">
            🎯 策略：不開融資分批撿現貨 → 彈回 20MA（${dip.bbMid} · 預期空間 +${dip.toMa20Pct}%）獲利了結
          </div>
        </div>
      `;
    } else if (dip && dip.near) {
      const miss = [];
      if (!dip.condMacd) miss.push("MACD<0走低");
      if (!dip.condRsi2) miss.push(`RSI(2)<10 (現 ${dip.rsi2})`);
      if (!dip.condBbDn) miss.push(`收破下軌 ${dip.bbDn}`);
      spotDipBannerHtml = `
        <div style="margin:6px 0;padding:5px 9px;border-radius:8px;background:var(--bg-sub);border:1px dashed var(--border);font-size:11px;color:var(--text-sub);">
          💎 現貨抄底逼近 <strong style="color:var(--gold);">2/3</strong>（還差：${miss.join("、")}｜彈回 20MA ${dip.bbMid} 空間 +${dip.toMa20Pct}%）
        </div>
      `;
    }

    return `
      <div class="rc-verdict-box rc-lvl-${v.level}">
        <div class="rc-v-head">
          <span class="rc-badge rc-b-${v.level}">${v.badge}</span>
          <div style="display:flex;align-items:center;gap:6px;">
            ${v.held ? `<span class="pill-tag t-gold">💼 持有 ${v.held.shares}股</span>` : ""}
            <button class="rc-audit-trigger" id="btnToggleDetailAudit">🚨 我想買這檔（主委審核）</button>
          </div>
        </div>

        <div class="rc-v-headline">${escHtml(v.headline)}</div>
        ${spotDipBannerHtml}

        ${p ? `
          <div class="rc-v-kpis">
            <div class="rc-vk">
              <span>現價真實賺賠比</span>
              <strong class="${v.nowRr2 >= 1.5 && !v.aboveT1 ? "c-up" : "c-down"}">${v.aboveT1 ? "已過T1" : `${v.nowRr1}R / ${v.nowRr2}R`}</strong>
              <small>現價買風險 -${v.nowRiskPct}%</small>
            </div>
            <div class="rc-vk">
              <span>系統進場區</span>
              <strong style="color:var(--gold);">${p.entryLow}～${p.entryHigh}</strong>
              <small>${p.distEntryPct === 0 ? "🎯 現價在區間內" : (p.distEntryPct > 0 ? `現價高 +${p.distEntryPct}%` : `現價低 ${p.distEntryPct}%`)}</small>
            </div>
            <div class="rc-vk">
              <span>防守停損 / 8MA</span>
              <strong class="c-down">${p.stopLoss}</strong>
              <small>8MA ${p.trailStop} · 日乖離 ${st.dBias != null ? (st.dBias >= 0 ? "+" : "") + st.dBias.toFixed(1) + "%" : "-"}</small>
            </div>
          </div>
        ` : ""}

        <div class="rc-v-quotes">
          <div class="rc-q-line">🎙️ ${escHtml(v.gooayeLine)}</div>
          <div class="rc-q-line sub">☕ ${escHtml(v.uncleLine)}</div>
        </div>

        ${state.detailAuditOpen ? `
          <div class="rc-inline-audit" id="rcDetailAuditPanel">
            <div class="rc-form-row">
              <label>張數<input type="number" step="0.1" min="0.001" id="rcDetLots" value="${escHtml(curLots)}" /></label>
              <label>類別
                <select id="rcDetType">
                  <option value="普通" ${curType === "普通" ? "selected" : ""}>現股普通</option>
                  <option value="融資" ${curType === "融資" ? "selected" : ""}>融資（高風險）</option>
                  <option value="當沖" ${curType === "當沖" ? "selected" : ""}>當沖（極高風險）</option>
                </select>
              </label>
              <label>預計進場價<input type="number" step="0.05" id="rcDetEntry" value="${st.price}" /></label>
              <label>停損價（必填）<input type="number" step="0.05" id="rcDetStop" value="${escHtml(curStop)}" /></label>
            </div>
            <div class="rc-form-row" style="margin-top:6px;">
              <label style="flex:1;">一句話買進劇本（為什麼買？憑什麼贏？）
                <input type="text" id="rcDetReason" placeholder="例：回測日線8MA縮量不破、法人連買、跌破防守立刻砍" value="${escHtml(curReason)}" />
              </label>
            </div>
            <div style="display:flex;gap:7px;flex-wrap:wrap;margin-top:8px;">
              <button class="btn btn-gold" id="btnRunDetailAudit">🎙️ 給主委審核</button>
              <button class="btn" id="btnSaveDetAsPos">💾 記進我的持倉劇本</button>
            </div>
            ${state.detailLastAudit && state.detailLastAudit.code === st.id ? renderAuditResultCard(state.detailLastAudit, true) : ""}
          </div>
        ` : ""}
      </div>
    `;
  }

  function renderAuditResultCard(res, isInline = false) {
    if (!res) return "";
    const iconMap = { pass: "✅", warn: "⚠️", block: "🛑" };
    return `
      <div class="rc-res-card rc-lvl-${res.finalLevel}" style="${isInline ? "margin-top:10px;" : ""}">
        <div class="rc-res-title">${escHtml(res.finalTitle)}</div>
        <div class="rc-roast-box">
          <div class="rc-roast-main">🎙️ ${escHtml(res.roastGooaye)}</div>
          <div class="rc-roast-sub">☕ ${escHtml(res.roastUncle)}</div>
          <div id="${isInline ? "rcDetRemoteRoast" : "rcTabRemoteRoast"}" class="rc-remote-roast"></div>
        </div>
        <div class="rc-checks-list">
          ${res.checks.map(c => `
            <div class="rc-chk-item rc-chk-${c.status}">
              <span class="rc-chk-ic">${iconMap[c.status] || "•"}</span>
              <div>
                <div class="rc-chk-t">${escHtml(c.title)}</div>
                <div class="rc-chk-d">${escHtml(c.detail)}</div>
              </div>
            </div>
          `).join("")}
        </div>
        ${state.rules.roastApiUrl ? `<button class="btn" style="margin-top:8px;font-size:11.5px;" data-rc-remote-roast="${isInline ? "inline" : "tab"}">🤖 呼叫真 AI 主委逐字拷問</button>` : ""}
      </div>
    `;
  }

  function renderRiskTabView(evaluatedList, dg) {
    const stats = getStats();
    const exp = getPortfolioExposure(evaluatedList);
    const subTabs = `
      <div class="top-subtabs" style="margin-bottom:10px;">
        <button class="top-subtab ${state.subTab === "audit" ? "active" : ""}" data-rc-sub="audit">🚨 下單審核</button>
        <button class="top-subtab ${state.subTab === "positions" ? "active" : ""}" data-rc-sub="positions">💼 持倉 (${exp.rows.length})</button>
        <button class="top-subtab ${state.subTab === "history" ? "active" : ""}" data-rc-sub="history">💀 黑歷史 (${stats.totalTrades})</button>
        <button class="top-subtab ${state.subTab === "rules" ? "active" : ""}" data-rc-sub="rules">📜 股癌×大叔憲法</button>
      </div>
    `;

    if (state.subTab === "positions") return subTabs + renderPositionsSubView(exp, stats, dg);
    if (state.subTab === "history") return subTabs + renderHistorySubView(stats);
    if (state.subTab === "rules") return subTabs + renderRulesSubView();
    return subTabs + renderAuditSubView(evaluatedList, stats, dg);
  }

  function renderAuditSubView(evaluatedList, stats, dg) {
    const f = state.auditForm;
    // 快速選取常交易或熱門股
    const quickStocks = stats.stockList.slice(0, 6).map(s => ({ id: s.code, name: s.name }));
    if (!quickStocks.length) {
      (evaluatedList || []).slice().sort((a, b) => b.score - a.score).slice(0, 6).forEach(s => quickStocks.push({ id: s.id, name: s.name }));
    }
    const matchedSt = (evaluatedList || []).find(x => x.id === f.code);
    const sugStop = matchedSt && matchedSt.tradePlan ? matchedSt.tradePlan.stopLoss : "";

    return `
      <div class="rc-wrap">
        <div class="rc-card">
          <div class="rc-card-head">
            <div>
              <strong style="font-size:15px;color:var(--text-strong);">🚨 主委 × 大叔 下單前冷靜室</strong>
              <div style="font-size:11.5px;color:var(--text-sub);margin-top:2px;">按送出下單前先過這關——自動比對你的黑歷史、早盤紅區、系統進場區與停損金額</div>
            </div>
            ${stats.totalTrades === 0 ? `<button class="rc-mini-btn gold" data-rc-sub="history">📥 先匯入 CSV</button>` : ""}
          </div>

          <div class="rc-quick-chips">
            <span style="font-size:11px;color:var(--text-muted);">常看／常沖快選：</span>
            ${quickStocks.map(q => `<button class="rc-qchip ${f.code === q.id ? "active" : ""}" data-rc-pick="${escHtml(q.id)}">${escHtml(q.id)} ${escHtml(q.name)}</button>`).join("")}
          </div>

          <div class="rc-form-row" style="margin-top:8px;">
            <label>股票代號
              <input type="text" id="rcTabCode" placeholder="例 3715 / 6285" value="${escHtml(f.code)}" />
            </label>
            <label>張數（零股填小數）
              <input type="number" step="0.1" min="0.001" id="rcTabLots" value="${escHtml(f.lots)}" />
            </label>
            <label>類別
              <select id="rcTabType">
                <option value="普通" ${f.tradeType === "普通" ? "selected" : ""}>現股普通</option>
                <option value="融資" ${f.tradeType === "融資" ? "selected" : ""}>融資（高風險）</option>
                <option value="當沖" ${f.tradeType === "當沖" ? "selected" : ""}>當沖（極高風險）</option>
              </select>
            </label>
          </div>

          <div class="rc-form-row" style="margin-top:8px;">
            <label>預計進場價 ${matchedSt ? `(現價 ${matchedSt.price})` : ""}
              <input type="number" step="0.05" id="rcTabEntry" placeholder="${matchedSt ? matchedSt.price : "輸入價格"}" value="${escHtml(f.entryPrice || (matchedSt ? String(matchedSt.price) : ""))}" />
            </label>
            <label>停損價（必填）${sugStop ? `(系統防守 ${sugStop})` : ""}
              <input type="number" step="0.05" id="rcTabStop" placeholder="${sugStop || "輸入停損價"}" value="${escHtml(f.stopLoss || (sugStop ? String(sugStop) : ""))}" />
            </label>
          </div>

          <div class="rc-form-row" style="margin-top:8px;">
            <label style="flex:1;">買進理由（至少寫 1 句，寫不出來就是手癢！）
              <input type="text" id="rcTabReason" placeholder="例：回測日線中軌有撐、法人連買、跌破停損就砍" value="${escHtml(f.reason)}" />
            </label>
          </div>

          <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:10px;">
            <button class="btn btn-gold" id="btnRunTabAudit">🎙️ 給主委審核開罵</button>
            <button class="btn" id="btnSaveTabAsPos">💾 確認並存進持倉劇本</button>
          </div>
        </div>

        ${state.lastAudit ? renderAuditResultCard(state.lastAudit, false) : ""}

        ${state.logs.length ? `
          <div class="rc-card">
            <strong style="font-size:13px;color:var(--text-strong);">📋 最近審核紀錄（成功攔截幾次手癢？）</strong>
            <div class="rc-log-list">
              ${state.logs.slice(0, 8).map(l => `
                <div class="rc-log-row" data-open="${escHtml(l.code)}">
                  <span class="rc-badge rc-b-${l.finalLevel}" style="font-size:10px;padding:2px 6px;">${l.finalLevel === "red" ? "攔截" : (l.finalLevel === "yellow" ? "警戒" : "放行")}</span>
                  <strong style="color:var(--text-strong);">${escHtml(l.code)} ${escHtml(l.name)}</strong>
                  <span style="color:var(--text-sub);">${l.lots}張 ${escHtml(l.tradeType)} @${l.entryPrice}</span>
                  <span style="margin-left:auto;font-size:10.5px;color:var(--text-muted);">${escHtml(l.ts)}</span>
                </div>
              `).join("")}
            </div>
          </div>
        ` : ""}
      </div>
    `;
  }

  function renderPositionsSubView(exp, stats, dg) {
    const posRange = dg && dg.stance ? dg.stance.posRange : "30～45%";
    return `
      <div class="rc-wrap">
        <div class="rc-kpi-grid">
          <div class="rc-kpi-box"><span>總持倉市值</span><strong>${(exp.totalVal / 10000).toFixed(1)} 萬</strong><small>設定本金 ${state.rules.totalCapitalWan} 萬</small></div>
          <div class="rc-kpi-box"><span>目前水位</span><strong class="${exp.exposurePct > 55 ? "c-up" : "c-down"}">${exp.exposurePct}%</strong><small>系統建議 ${escHtml(posRange)}</small></div>
          <div class="rc-kpi-box"><span>融資部位</span><strong class="${exp.marginPct > 15 ? "c-up" : ""}">${exp.marginPct}%</strong><small>核心指數佔 ${exp.corePct}%</small></div>
          <div class="rc-kpi-box"><span>即時未實現</span><strong class="${exp.totalPnl >= 0 ? "c-up" : "c-down"}">${exp.totalPnl >= 0 ? "+" : ""}${Math.round(exp.totalPnl).toLocaleString()}</strong><small>依最新報價即時算</small></div>
        </div>

        <div class="rc-card">
          <div class="rc-card-head">
            <strong style="font-size:14px;color:var(--text-strong);">💼 我的持倉與停損劇本</strong>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
              ${stats.totalTrades > 0 ? `<button class="rc-mini-btn gold" id="btnAutoInferPos">⚡ 從對帳單自動推算留倉</button>` : ""}
            </div>
          </div>

          <div class="rc-form-row" style="margin-top:8px;">
            <label>代號<input type="text" id="rcPosCode" placeholder="6285" /></label>
            <label>股名<input type="text" id="rcPosName" placeholder="啟碁(可留空)" /></label>
            <label>股數(1張=1000)<input type="number" id="rcPosShares" placeholder="1000" /></label>
            <label>均價成本<input type="number" step="0.05" id="rcPosCost" placeholder="278.5" /></label>
            <label>停損位<input type="number" step="0.05" id="rcPosStop" placeholder="265" /></label>
            <label>融資<select id="rcPosMargin"><option value="0">現股</option><option value="1">融資</option></select></label>
          </div>
          <div class="rc-form-row" style="margin-top:6px;">
            <label style="flex:1;">買進劇本 / 認錯條件<input type="text" id="rcPosThesis" placeholder="例：波段趨勢單，跌破 8MA 或 265 立刻停損，禁早盤恐慌亂砍" /></label>
            <button class="btn btn-gold" id="btnAddPosition" style="align-self:flex-end;">＋ 新增／更新</button>
          </div>

          ${exp.rows.length ? `
            <div class="rc-pos-list">
              ${exp.rows.map(r => `
                <div class="rc-pos-item ${r.hitStop ? "rc-pos-danger" : ""}">
                  <div class="rc-pos-top">
                    <div style="display:flex;align-items:center;gap:6px;cursor:pointer;" data-open="${escHtml(r.code)}">
                      <strong style="font-size:14px;color:var(--text-strong);">${escHtml(r.code)} ${escHtml(r.name || (r.liveSt ? r.liveSt.name : ""))}</strong>
                      <span class="pill-tag ${r.isMargin ? "t-warn" : "t-muted"}">${r.isMargin ? "融資" : "現股"}</span>
                      ${r.hitStop ? `<span class="pill-tag t-warn">🚨 破停損！</span>` : ""}
                    </div>
                    <div style="display:flex;align-items:center;gap:8px;">
                      <strong class="${r.pnl >= 0 ? "c-up" : "c-down"}" style="font-family:ui-monospace,monospace;">${r.pnl >= 0 ? "+" : ""}${Math.round(r.pnl).toLocaleString()} (${r.pnlPct >= 0 ? "+" : ""}${r.pnlPct.toFixed(1)}%)</strong>
                      <button class="rc-del-btn" data-rc-del-pos="${escHtml(r.code)}" title="移除這筆持倉">✕</button>
                    </div>
                  </div>
                  <div class="rc-pos-meta">
                    <span>${r.shares.toLocaleString()} 股 ｜ 均價 ${r.avgCost} → 現價 <strong>${r.px}</strong></span>
                    <span>自設停損 <strong class="c-down">${r.stopLoss || "未設!"}</strong>${r.sysStop ? ` ｜ 系統防守 ${r.sysStop}` : ""}</span>
                  </div>
                  <div class="rc-pos-thesis">📝 ${escHtml(r.thesis || "⚠ 尚未填寫買進劇本（手癢單警戒！）")}</div>
                </div>
              `).join("")}
            </div>
          ` : `<div style="text-align:center;padding:18px;color:var(--text-muted);font-size:12.5px;">尚無持倉紀錄，可於上方新增，或先匯入 CSV 再點「從對帳單自動推算留倉」。</div>`}
        </div>
      </div>
    `;
  }

  function renderHistorySubView(stats) {
    return `
      <div class="rc-wrap">
        <div class="rc-card">
          <div class="rc-card-head">
            <div>
              <strong style="font-size:14px;color:var(--text-strong);">📥 匯入個人券商對帳單 CSV（純本機儲存・絕不上傳公開 Repo）</strong>
              <div style="font-size:11.5px;color:var(--text-sub);margin-top:2px;">支援直接貼上 <code>日期,股票代號,名稱,買賣,類別,股數,價格,金額,手續費,交易稅,備註</code>，自動去重累加</div>
            </div>
          </div>
          <textarea id="rcCsvInput" class="rc-textarea" rows="4" placeholder="直接把券商成交明細 CSV 整段貼在這裡，按「立即匯入」即可..."></textarea>
          <div style="display:flex;gap:7px;flex-wrap:wrap;margin-top:8px;">
            <button class="btn btn-gold" id="btnImportCsvText">📥 立即匯入並體檢</button>
            <label class="btn" style="cursor:pointer;">📂 選取 CSV 檔<input type="file" id="rcCsvFile" accept=".csv,.txt" style="display:none;"></label>
            <button class="btn" id="btnExportRcBackup">⬇ 匯出完整備份 JSON</button>
            <label class="btn" style="cursor:pointer;">⬆ 還原備份<input type="file" id="rcJsonRestore" accept=".json" style="display:none;"></label>
            ${stats.totalTrades > 0 ? `<button class="btn" id="btnClearRcTrades" style="margin-left:auto;color:var(--up-text);">🗑 清空紀錄</button>` : ""}
          </div>
        </div>

        ${stats.totalTrades > 0 ? `
          <div class="rc-kpi-grid">
            <div class="rc-kpi-box"><span>總成交筆數 / 天數</span><strong>${stats.totalTrades} 筆</strong><small>${stats.daysCount} 交易日 · 摸了 ${stats.stockCount} 檔</small></div>
            <div class="rc-kpi-box"><span>總成交金額</span><strong style="color:var(--gold);">${(stats.totalVol / 10000).toFixed(0)} 萬</strong><small>估計稅費黑洞 ~${(stats.estTotalFriction / 10000).toFixed(2)} 萬</small></div>
            <div class="rc-kpi-box"><span>09:00–09:29 佔比</span><strong class="${stats.early30Pct >= 25 ? "c-up" : ""}">${stats.early30Pct}%</strong><small>${stats.early30Count}/${stats.timedCount} 筆擠在開盤30分</small></div>
            <div class="rc-kpi-box"><span>開盤20分融資砍單</span><strong class="${stats.earlyMarginSellPct >= 40 ? "c-up" : ""}">${stats.earlyMarginSellPct}%</strong><small>${stats.earlyMarginSellCount}/${stats.marginSellCount} 筆融資賣出</small></div>
          </div>

          ${stats.stock0050 ? `
            <div class="rc-card rc-lvl-green">
              <strong style="font-size:13.5px;color:var(--text-strong);">☕ 大叔最諷刺對照：0050 模範生 vs 高頻主動沖</strong>
              <div style="font-size:12.5px;color:var(--text);margin-top:5px;line-height:1.55;">
                你在 <strong>0050</strong> 只佔了 <strong>${(stats.stock0050.vol / Math.max(1, stats.totalVol) * 100).toFixed(1)}%</strong> 成交額，結算價差卻穩穩賺 <strong class="c-up">+${stats.stock0050.matchedGross.toLocaleString()} 元</strong>；
                反觀全帳戶狂刷 ${stats.totalTrades} 筆、${stats.maxChurnDay ? `單日最高 ${stats.maxChurnDay.date} 連刷 ${stats.maxChurnDay.count} 筆（${(stats.maxChurnDay.vol / 10000).toFixed(0)} 萬）` : ""}，光證交稅＋手續費就燒掉約 <strong>${stats.estTotalFriction.toLocaleString()} 元</strong>。
              </div>
            </div>
          ` : ""}

          ${stats.rapidReentries.length ? `
            <div class="rc-card rc-lvl-red">
              <strong style="font-size:13.5px;color:var(--text-strong);">💀 快樂寶貝黑歷史：剛賣完 30 分鐘內反悔買回（抓到 ${stats.rapidReentries.length} 次！）</strong>
              <div class="rc-log-list" style="margin-top:6px;">
                ${stats.rapidReentries.slice().reverse().slice(0, 10).map(r => `
                  <div class="rc-log-row" data-open="${escHtml(r.code)}">
                    <span class="pill-tag t-warn">${r.diffMin}分買回</span>
                    <strong>${escHtml(r.code)} ${escHtml(r.name)}</strong>
                    <span style="font-size:11.5px;color:var(--text-sub);">${r.date} ${r.sellTime} 賣 ${r.sellPrice} → ${r.buyTime} 買 ${r.buyPrice} ${r.chasedHigher ? '<strong class="c-up">(追更貴!)</strong>' : ""}</span>
                  </div>
                `).join("")}
              </div>
            </div>
          ` : ""}

          <div class="rc-card">
            <strong style="font-size:13.5px;color:var(--text-strong);">📊 各股成交與結算價差排行榜（點擊看個股詳情）</strong>
            <div style="overflow-x:auto;margin-top:8px;">
              <table class="mini-tbl">
                <thead><tr><th>股票</th><th class="r">筆數</th><th class="r">成交額</th><th class="r">買均 / 賣均</th><th class="r">配對價差</th><th class="r">淨股數</th></tr></thead>
                <tbody>
                  ${stats.stockList.map(s => `
                    <tr style="cursor:pointer;" data-open="${escHtml(s.code)}">
                      <td><strong>${escHtml(s.code)} ${escHtml(s.name)}</strong></td>
                      <td class="r">${s.count}</td>
                      <td class="r">${(s.vol / 10000).toFixed(1)}萬</td>
                      <td class="r">${s.avgBuy ? s.avgBuy.toFixed(1) : "-"} / ${s.avgSell ? s.avgSell.toFixed(1) : "-"}</td>
                      <td class="r ${s.matchedGross > 0 ? "c-up" : (s.matchedGross < 0 ? "c-down" : "")}" style="font-weight:700;">${s.matchedShares > 0 ? (s.matchedGross >= 0 ? "+" : "") + s.matchedGross.toLocaleString() : "-"}</td>
                      <td class="r">${s.netShares === 0 ? "結清" : (s.netShares > 0 ? "+" : "") + s.netShares}</td>
                    </tr>
                  `).join("")}
                </tbody>
              </table>
            </div>
          </div>
        ` : ""}
      </div>
    `;
  }

  function renderRulesSubView() {
    const r = state.rules;
    return `
      <div class="rc-wrap">
        <div class="rc-card">
          <strong style="font-size:14.5px;color:var(--text-strong);">📜 股癌 × 大叔 個人風控紅線設定</strong>
          <div style="font-size:11.5px;color:var(--text-sub);margin:3px 0 10px;">修改後立即套用到首頁作戰卡、個股 3 秒結論卡與下單審核引擎</div>

          <label class="chk-row"><span>🚫 09:00–09:30 早盤高危區禁止開新融資／當沖</span><input type="checkbox" id="rcRuleMorning" ${r.noMorningMargin ? "checked" : ""} /></label>
          <label class="chk-row"><span>🛡️ 下單前強制填寫停損價（未填直接亮紅燈）</span><input type="checkbox" id="rcRuleStopReq" ${r.requireStopLoss ? "checked" : ""} /></label>

          <div class="rc-form-row" style="margin-top:10px;">
            <label>賣出後冷卻小時<input type="number" id="rcRuleCool" value="${r.cooldownHours}" /></label>
            <label>單日交易筆數上限<input type="number" id="rcRuleMaxDay" value="${r.maxDailyTrades}" /></label>
            <label>禁追高日乖離紅線(%)<input type="number" id="rcRuleBias" value="${r.maxBiasPct}" /></label>
          </div>
          <div class="rc-form-row" style="margin-top:8px;">
            <label>總投資本金（萬元）<input type="number" id="rcRuleCap" value="${r.totalCapitalWan}" /></label>
            <label>單筆最大可賠金額（NT$）<input type="number" step="1000" id="rcRuleLoss" value="${r.maxSingleLossNtd}" /></label>
          </div>

          <div style="margin-top:12px;">
            <label style="display:block;font-size:12px;font-weight:700;color:var(--gold);margin-bottom:4px;">🎙️ 主委（股癌）操作與風控筆記</label>
            <textarea id="rcRuleGooaye" class="rc-textarea" rows="4">${escHtml(r.gooayeNotes)}</textarea>
          </div>
          <div style="margin-top:10px;">
            <label style="display:block;font-size:12px;font-weight:700;color:var(--cyan);margin-bottom:4px;">☕ 大叔資產配置與節奏筆記</label>
            <textarea id="rcRuleUncle" class="rc-textarea" rows="4">${escHtml(r.uncleNotes)}</textarea>
          </div>
          <div style="margin-top:10px;">
            <label style="display:block;font-size:11.5px;color:var(--text-sub);margin-bottom:4px;">🤖 選填：進階真 AI 毒舌端點（如 Cloudflare Worker 的 <code>/roast</code> URL，留空即用零延遲本地智慧引擎）</label>
            <input type="url" class="worker-input" id="rcRuleApiUrl" placeholder="https://tw-stock-proxy.你的帳號.workers.dev/roast" value="${escHtml(r.roastApiUrl)}" />
          </div>

          <div style="display:flex;gap:8px;margin-top:10px;">
            <button class="btn btn-gold" id="btnSaveRcRules">💾 儲存憲法與紅線</button>
            <button class="btn" id="btnResetRcRules">↺ 恢復預設</button>
          </div>
        </div>
      </div>
    `;
  }

  // --------------------------------------------------------------------------
  // 6. Event Wiring & Styles
  // --------------------------------------------------------------------------
  function injectStyles() {
    if (document.getElementById("rcStyles")) return;
    const style = document.createElement("style");
    style.id = "rcStyles";
    style.textContent = `
      .rc-wrap { padding: 0 14px 16px; display: flex; flex-direction: column; gap: 12px; }
      .rc-card, .rc-action-card, .rc-verdict-box, .rc-res-card {
        background-color: var(--bg-card); background-image: var(--card-grad);
        border: 1px solid var(--border); border-radius: 16px; padding: 14px;
        box-shadow: var(--surface-shadow);
      }
      .rc-lvl-red { border-left: 3px solid var(--up) !important; background-image: linear-gradient(135deg, rgba(239,99,99,0.07), transparent 52%); }
      .rc-lvl-yellow { border-left: 3px solid var(--gold) !important; background-image: linear-gradient(135deg, rgba(230,186,88,0.07), transparent 52%); }
      .rc-lvl-green { border-left: 3px solid var(--down) !important; background-image: linear-gradient(135deg, rgba(56,184,145,0.07), transparent 52%); }
      .rc-lvl-orange { border-left: 3px solid var(--orange) !important; background-image: linear-gradient(135deg, rgba(230,148,88,0.07), transparent 52%); }
      .rc-ac-top, .rc-v-head, .rc-card-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
      .rc-badge { font-size: 11px; font-weight: 800; padding: 3.5px 10px; border-radius: 999px; display: inline-flex; align-items: center; gap: 4px; white-space: nowrap; flex-shrink: 0; letter-spacing: 0.01em; }
      .rc-b-red { background: rgba(239,99,99,0.16); color: #fca5a5; border: 1px solid rgba(239,99,99,0.34); }
      .rc-b-yellow { background: rgba(230,186,88,0.16); color: var(--gold); border: 1px solid rgba(230,186,88,0.34); }
      .rc-b-green { background: rgba(56,184,145,0.16); color: #6ee7b7; border: 1px solid rgba(56,184,145,0.34); }
      .rc-b-orange { background: rgba(230,148,88,0.16); color: var(--orange); border: 1px solid rgba(230,148,88,0.34); }
      [data-mode="light"] .rc-b-red { color: #b91c1c; }
      [data-mode="light"] .rc-b-green { color: #047857; }
      [data-mode="light"] .rc-b-yellow { color: #8f5c09; }
      .rc-mini-btn { border: 1px solid var(--border); background: var(--bg-sub); color: var(--text-strong); border-radius: 999px; padding: 4.5px 11px; font-size: 11.5px; font-weight: 700; cursor: pointer; transition: background 0.14s, border-color 0.14s; }
      .rc-mini-btn:hover { background: var(--bg-card-hover); border-color: var(--border-strong); }
      .rc-mini-btn.gold { background: var(--gold-dim); color: var(--gold); border-color: rgba(230,186,88,0.38); }
      .rc-ac-grid { display: flex; flex-direction: column; gap: 7px; margin-top: 10px; font-size: 12.5px; line-height: 1.5; color: var(--text); }
      .rc-ac-row { display: flex; align-items: flex-start; gap: 8px; padding: 7px 10px; border-radius: 10px; background: var(--bg-sub); border: 1px solid var(--border); }
      .rc-danger-flash { background: rgba(239,99,99,0.12); border-color: rgba(239,99,99,0.32); }
      .rc-verdict-box { margin-bottom: 12px; }
      .rc-v-headline { font-size: 13.5px; font-weight: 800; color: var(--text-strong); margin-top: 9px; line-height: 1.48; }
      .rc-v-kpis { display: grid; grid-template-columns: repeat(3, 1fr); gap: 7px; margin-top: 10px; }
      .rc-vk { background: var(--bg-sub); border: 1px solid var(--border); border-radius: 11px; padding: 8px 9px; display: flex; flex-direction: column; gap: 2px; }
      .rc-vk span { font-size: 10.5px; color: var(--text-muted); font-weight: 600; }
      .rc-vk strong { font-size: 14px; font-family: var(--font-mono); font-variant-numeric: tabular-nums; color: var(--text-strong); }
      .rc-vk small { font-size: 10px; color: var(--text-sub); }
      .rc-v-quotes { margin-top: 9px; display: flex; flex-direction: column; gap: 4px; font-size: 12px; line-height: 1.55; background: var(--bg-sub); border: 1px solid var(--border); padding: 9px 11px; border-radius: 11px; }
      .rc-q-line { color: var(--text-strong); font-weight: 600; }
      .rc-q-line.sub { color: var(--text-sub); font-weight: 500; font-size: 11.5px; }
      .rc-audit-trigger { border: 1px solid rgba(239,99,99,0.42); background: rgba(239,99,99,0.14); color: var(--text-strong); font-weight: 800; font-size: 11.5px; padding: 5px 11px; border-radius: 999px; cursor: pointer; }
      .rc-inline-audit { margin-top: 10px; padding-top: 10px; border-top: 1px dashed var(--border); }
      .rc-form-row { display: flex; gap: 8px; flex-wrap: wrap; }
      .rc-form-row label { flex: 1 1 115px; display: flex; flex-direction: column; gap: 3px; font-size: 11px; color: var(--text-sub); font-weight: 600; }
      .rc-form-row input, .rc-form-row select, .rc-textarea {
        width: 100%; background: var(--bg-sub); color: var(--text-strong); border: 1px solid var(--border);
        border-radius: 10px; padding: 8px 10px; font-size: 13px; font-family: inherit;
      }
      .rc-textarea { resize: vertical; line-height: 1.45; font-size: 12px; }
      .rc-quick-chips { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-top: 8px; }
      .rc-qchip { border: 1px solid var(--border); background: var(--bg-sub); color: var(--text); border-radius: 999px; padding: 4px 10px; font-size: 11.5px; cursor: pointer; }
      .rc-qchip.active { border-color: rgba(230,186,88,0.5); color: var(--gold); background: var(--gold-dim); font-weight: 700; }
      .rc-res-title { font-size: 14.5px; font-weight: 900; color: var(--text-strong); margin-bottom: 8px; }
      .rc-roast-box { background: var(--bg-sub); border: 1px solid var(--border); border-radius: 11px; padding: 10px 12px; display: flex; flex-direction: column; gap: 6px; margin-bottom: 10px; }
      .rc-roast-main { font-size: 13px; font-weight: 700; color: var(--text-strong); line-height: 1.55; }
      .rc-roast-sub { font-size: 12px; color: var(--text-sub); line-height: 1.5; }
      .rc-remote-roast:not(:empty) { margin-top: 6px; padding-top: 6px; border-top: 1px dashed var(--border); font-size: 12.5px; color: var(--gold); white-space: pre-wrap; }
      .rc-checks-list { display: flex; flex-direction: column; gap: 6px; }
      .rc-chk-item { display: flex; gap: 8px; align-items: flex-start; padding: 8px 10px; border-radius: 10px; background: var(--bg-sub); border: 1px solid var(--border); border-left: 3px solid transparent; }
      .rc-chk-block { border-left-color: var(--up); }
      .rc-chk-warn { border-left-color: var(--gold); }
      .rc-chk-pass { border-left-color: var(--down); }
      .rc-chk-t { font-size: 12px; font-weight: 700; color: var(--text-strong); }
      .rc-chk-d { font-size: 11.5px; color: var(--text-sub); margin-top: 1px; line-height: 1.4; }
      .rc-kpi-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px; }
      @media (min-width: 680px) { .rc-kpi-grid { grid-template-columns: repeat(4, 1fr); } }
      .rc-kpi-box { background-color: var(--bg-card); background-image: var(--card-grad); border: 1px solid var(--border); border-radius: 14px; padding: 11px 12px; display: flex; flex-direction: column; gap: 2px; box-shadow: var(--surface-shadow); }
      .rc-kpi-box span { font-size: 11px; color: var(--text-sub); font-weight: 600; }
      .rc-kpi-box strong { font-size: 18px; font-family: var(--font-mono); font-variant-numeric: tabular-nums; color: var(--text-strong); }
      .rc-kpi-box small { font-size: 10.5px; color: var(--text-muted); }
      .rc-pos-list, .rc-log-list { display: flex; flex-direction: column; gap: 7px; margin-top: 10px; }
      .rc-pos-item { background: var(--bg-sub); border: 1px solid var(--border); border-radius: 12px; padding: 10px 11px; }
      .rc-pos-danger { border-color: rgba(239,99,99,0.48); background: rgba(239,99,99,0.08); }
      .rc-pos-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; flex-wrap: wrap; }
      .rc-pos-meta { display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap; font-size: 11.5px; color: var(--text-sub); margin-top: 4px; font-family: var(--font-mono); font-variant-numeric: tabular-nums; }
      .rc-pos-thesis { font-size: 11.5px; color: var(--text); margin-top: 5px; padding-top: 5px; border-top: 1px dashed var(--border); }
      .rc-del-btn { border: none; background: transparent; color: var(--text-muted); cursor: pointer; font-size: 13px; padding: 2px 5px; }
      .rc-log-row { display: flex; align-items: center; gap: 8px; padding: 8px 10px; background: var(--bg-sub); border: 1px solid var(--border); border-radius: 10px; font-size: 12px; cursor: pointer; flex-wrap: wrap; }
      @media (max-width: 520px) { .rc-v-kpis { grid-template-columns: 1fr; } }
    `;
    document.head.appendChild(style);
  }

  function handleUiClick(e, ctx) {
    const { getEvaluated, getDigest, findStock, switchNav, rerender, rerenderDetail, toast, openDetail } = ctx;

    const goBtn = e.target.closest("[data-rc-go]");
    if (goBtn) {
      e.stopPropagation();
      state.subTab = goBtn.dataset.rcGo;
      if (window.FundamentalsHub) window.FundamentalsHub.setSubTab("risk");
      switchNav("risk");
      return true;
    }

    const subBtn = e.target.closest("[data-rc-sub]");
    if (subBtn) {
      e.stopPropagation();
      state.subTab = subBtn.dataset.rcSub;
      rerender();
      return true;
    }

    const pickBtn = e.target.closest("[data-rc-pick]");
    if (pickBtn) {
      e.stopPropagation();
      const cid = pickBtn.dataset.rcPick;
      const st = findStock(cid);
      state.auditForm.code = cid;
      state.auditForm.entryPrice = st ? String(st.price) : "";
      state.auditForm.stopLoss = st && st.tradePlan ? String(st.tradePlan.stopLoss) : "";
      rerender();
      return true;
    }

    if (e.target.closest("#btnToggleDetailAudit")) {
      e.stopPropagation();
      state.detailAuditOpen = !state.detailAuditOpen;
      rerenderDetail();
      return true;
    }

    if (e.target.closest("#btnRunDetailAudit")) {
      e.stopPropagation();
      const code = ctx.getDetailId();
      const st = findStock(code);
      const params = {
        code,
        lots: document.getElementById("rcDetLots")?.value || "1",
        tradeType: document.getElementById("rcDetType")?.value || "普通",
        entryPrice: document.getElementById("rcDetEntry")?.value || (st ? st.price : 0),
        stopLoss: document.getElementById("rcDetStop")?.value || "",
        reason: document.getElementById("rcDetReason")?.value || ""
      };
      state.auditForm = Object.assign({}, params);
      state.detailLastAudit = auditProposedTrade(params, st, getDigest(), getEvaluated());
      rerenderDetail();
      return true;
    }

    if (e.target.closest("#btnSaveDetAsPos")) {
      e.stopPropagation();
      const code = ctx.getDetailId();
      const st = findStock(code);
      const lots = Number(document.getElementById("rcDetLots")?.value) || 1;
      const entry = Number(document.getElementById("rcDetEntry")?.value) || (st ? st.price : 0);
      const stop = Number(document.getElementById("rcDetStop")?.value) || 0;
      const isMargin = (document.getElementById("rcDetType")?.value || "") === "融資";
      const thesis = (document.getElementById("rcDetReason")?.value || "").trim();
      upsertPosition({ code, name: st ? st.name : "", shares: Math.round(lots * 1000), avgCost: entry, stopLoss: stop, isMargin, thesis });
      toast(`💾 已將 ${code} 寫入個人持倉劇本`);
      rerender();
      rerenderDetail();
      return true;
    }

    if (e.target.closest("#btnRunTabAudit")) {
      e.stopPropagation();
      const code = (document.getElementById("rcTabCode")?.value || "").trim();
      if (!code) { toast("請先輸入股票代號"); return true; }
      const st = findStock(code);
      const params = {
        code,
        lots: document.getElementById("rcTabLots")?.value || "1",
        tradeType: document.getElementById("rcTabType")?.value || "普通",
        entryPrice: document.getElementById("rcTabEntry")?.value || (st ? st.price : 0),
        stopLoss: document.getElementById("rcTabStop")?.value || "",
        reason: document.getElementById("rcTabReason")?.value || ""
      };
      state.auditForm = Object.assign({}, params);
      state.lastAudit = auditProposedTrade(params, st, getDigest(), getEvaluated());
      rerender();
      return true;
    }

    if (e.target.closest("#btnSaveTabAsPos")) {
      e.stopPropagation();
      const code = (document.getElementById("rcTabCode")?.value || "").trim();
      if (!code) { toast("請先輸入股票代號"); return true; }
      const st = findStock(code);
      const lots = Number(document.getElementById("rcTabLots")?.value) || 1;
      const entry = Number(document.getElementById("rcTabEntry")?.value) || (st ? st.price : 0);
      const stop = Number(document.getElementById("rcTabStop")?.value) || 0;
      const isMargin = (document.getElementById("rcTabType")?.value || "") === "融資";
      const thesis = (document.getElementById("rcTabReason")?.value || "").trim();
      upsertPosition({ code, name: st ? st.name : "", shares: Math.round(lots * 1000), avgCost: entry, stopLoss: stop, isMargin, thesis });
      state.subTab = "positions";
      toast(`💾 已記錄 ${code} 持倉劇本`);
      rerender();
      return true;
    }

    if (e.target.closest("#btnAddPosition")) {
      e.stopPropagation();
      const code = (document.getElementById("rcPosCode")?.value || "").trim();
      const name = (document.getElementById("rcPosName")?.value || "").trim();
      const shares = Number(document.getElementById("rcPosShares")?.value) || 0;
      const avgCost = Number(document.getElementById("rcPosCost")?.value) || 0;
      const stopLoss = Number(document.getElementById("rcPosStop")?.value) || 0;
      const isMargin = (document.getElementById("rcPosMargin")?.value || "0") === "1";
      const thesis = (document.getElementById("rcPosThesis")?.value || "").trim();
      if (!code || !(shares > 0) || !(avgCost > 0)) {
        toast("請填寫代號、股數與均價成本");
        return true;
      }
      const st = findStock(code);
      upsertPosition({ code, name: name || (st ? st.name : ""), shares, avgCost, stopLoss, isMargin, thesis });
      toast(`✅ 已更新 ${code} 持倉`);
      rerender();
      return true;
    }

    const delPosBtn = e.target.closest("[data-rc-del-pos]");
    if (delPosBtn) {
      e.stopPropagation();
      const code = delPosBtn.dataset.rcDelPos;
      state.positions = state.positions.filter(p => p.code !== code);
      savePositions();
      toast(`已移除 ${code} 持倉`);
      rerender();
      return true;
    }

    if (e.target.closest("#btnAutoInferPos")) {
      e.stopPropagation();
      const n = autoInferPositionsFromTrades();
      toast(n > 0 ? `⚡ 已從對帳單推算 ${n} 檔近期留倉（請補齊實際成本與劇本）` : "對帳單中無淨買超留倉");
      rerender();
      return true;
    }

    if (e.target.closest("#btnImportCsvText")) {
      e.stopPropagation();
      const txt = document.getElementById("rcCsvInput")?.value || "";
      if (!txt.trim()) { toast("請先貼上 CSV 成交紀錄"); return true; }
      const r = parseCsvText(txt);
      if (state.positions.length === 0 && r.total > 0) autoInferPositionsFromTrades();
      toast(`✅ 匯入完成：新增 ${r.added} 筆（略過重複 ${r.skipped} 筆），共 ${r.total} 筆`);
      rerender();
      return true;
    }

    if (e.target.closest("#btnClearRcTrades")) {
      e.stopPropagation();
      if (!confirm("確定清空本機所有交易紀錄？")) return true;
      state.trades = [];
      saveTrades();
      toast("已清空交易紀錄");
      rerender();
      return true;
    }

    if (e.target.closest("#btnExportRcBackup")) {
      e.stopPropagation();
      const blob = new Blob([JSON.stringify({
        exportedAt: new Date().toISOString(),
        trades: state.trades,
        positions: state.positions,
        rules: state.rules,
        logs: state.logs
      }, null, 2)], { type: "application/json" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = `tw-risk-coach-backup-${getTwNow().dateStr}.json`;
      a.click();
      toast("⬇ 已匯出個人風控備份 JSON");
      return true;
    }

    if (e.target.closest("#btnSaveRcRules")) {
      e.stopPropagation();
      state.rules.noMorningMargin = !!document.getElementById("rcRuleMorning")?.checked;
      state.rules.requireStopLoss = !!document.getElementById("rcRuleStopReq")?.checked;
      state.rules.cooldownHours = Math.max(0, Number(document.getElementById("rcRuleCool")?.value) || 24);
      state.rules.maxDailyTrades = Math.max(1, Number(document.getElementById("rcRuleMaxDay")?.value) || 4);
      state.rules.maxBiasPct = Math.max(3, Number(document.getElementById("rcRuleBias")?.value) || 10);
      state.rules.totalCapitalWan = Math.max(10, Number(document.getElementById("rcRuleCap")?.value) || 200);
      state.rules.maxSingleLossNtd = Math.max(1000, Number(document.getElementById("rcRuleLoss")?.value) || 15000);
      state.rules.gooayeNotes = document.getElementById("rcRuleGooaye")?.value || "";
      state.rules.uncleNotes = document.getElementById("rcRuleUncle")?.value || "";
      state.rules.roastApiUrl = (document.getElementById("rcRuleApiUrl")?.value || "").trim();
      saveRules();
      toast("💾 已儲存你的股癌×大叔投資憲法");
      rerender();
      return true;
    }

    if (e.target.closest("#btnResetRcRules")) {
      e.stopPropagation();
      state.rules = Object.assign({}, DEFAULT_RULES);
      saveRules();
      toast("↺ 已恢復預設紅線與心法");
      rerender();
      return true;
    }

    const remoteBtn = e.target.closest("[data-rc-remote-roast]");
    if (remoteBtn) {
      e.stopPropagation();
      const mode = remoteBtn.dataset.rcRemoteRoast;
      const targetAudit = mode === "inline" ? state.detailLastAudit : state.lastAudit;
      const box = document.getElementById(mode === "inline" ? "rcDetRemoteRoast" : "rcTabRemoteRoast");
      if (!targetAudit || !box) return true;
      box.textContent = "🤖 連線真 AI 主委開噴中...";
      requestRemoteAiRoast(targetAudit, findStock(targetAudit.code))
        .then(txt => { box.textContent = "🤖 AI 主委加碼開噴：\n" + txt; })
        .catch(err => { box.textContent = "⚠ 遠端 AI 連線失敗：" + err.message; });
      return true;
    }

    const openRow = e.target.closest(".rc-log-row[data-open], .rc-pos-top [data-open], tr[data-open]");
    if (openRow && openRow.closest(".rc-wrap")) {
      e.stopPropagation();
      openDetail(openRow.dataset.open);
      return true;
    }

    return false;
  }

  function handleUiChange(e, ctx) {
    const { rerender, toast } = ctx;
    if (e.target && e.target.id === "rcCsvFile") {
      const file = e.target.files && e.target.files[0];
      if (!file) return true;
      const reader = new FileReader();
      reader.onload = () => {
        const r = parseCsvText(reader.result);
        if (state.positions.length === 0 && r.total > 0) autoInferPositionsFromTrades();
        toast(`✅ 已匯入 ${file.name}：新增 ${r.added} 筆，共 ${r.total} 筆`);
        rerender();
      };
      reader.readAsText(file, "utf-8");
      return true;
    }
    if (e.target && e.target.id === "rcJsonRestore") {
      const file = e.target.files && e.target.files[0];
      if (!file) return true;
      const reader = new FileReader();
      reader.onload = () => {
        try {
          const d = JSON.parse(reader.result);
          if (Array.isArray(d.trades)) { state.trades = d.trades; saveTrades(); }
          if (Array.isArray(d.positions)) { state.positions = d.positions; savePositions(); }
          if (d.rules) { state.rules = Object.assign({}, DEFAULT_RULES, d.rules); saveRules(); }
          if (Array.isArray(d.logs)) { state.logs = d.logs; saveLogs(); }
          toast(`✅ 已還原備份（${state.trades.length} 筆交易 / ${state.positions.length} 檔持倉）`);
          rerender();
        } catch (err) {
          toast("備份檔格式錯誤：" + err.message);
        }
      };
      reader.readAsText(file, "utf-8");
      return true;
    }
    return false;
  }

  function upsertPosition(pos) {
    const idx = state.positions.findIndex(p => p.code === pos.code);
    const rec = Object.assign({ updatedAt: getTwNow().dateStr }, pos);
    if (idx >= 0) state.positions[idx] = rec;
    else state.positions.unshift(rec);
    savePositions();
  }

  loadAll();
  injectStyles();

  window.RiskCoach = {
    parseCsvText,
    getStats,
    getStockHistory,
    getHeldStockIds,
    evaluateStockVerdict,
    auditProposedTrade,
    renderOverviewActionCard,
    renderDetailVerdictHtml,
    renderRiskTabView,
    handleUiClick,
    handleUiChange,
    resetDetailAuditState: () => { state.detailAuditOpen = false; }
  };
})();
