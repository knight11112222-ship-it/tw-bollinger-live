export default {
  async fetch(request, env, ctx) {
    const corsHeaders = {
      "Access-Control-Allow-Origin": "*",
      "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
      "Access-Control-Allow-Headers": "Content-Type, X-Bridge-Token",
      "Content-Type": "application/json; charset=utf-8",
    };

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: corsHeaders });
    }

    const url = new URL(request.url);

    // 0A) 群益本機極速通道自動網址註冊與查詢（免買網域！重開機自動同步最新 Tunnel 網址至 ALERT_KV）
    if (url.searchParams.get("setbridge") === "1" || url.searchParams.get("getbridge") === "1") {
      const hashTokenHex = async (rawTok) => {
        const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode("tw_cap_v97:" + rawTok));
        return Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, "0")).join("").slice(0, 32);
      };

      if (url.searchParams.get("setbridge") === "1") {
        let body = {};
        try {
          if (request.method === "POST") body = await request.json();
        } catch (_) {}
        const bridgeUrl = String(body.url || url.searchParams.get("url") || "").trim().replace(/\/+$/, "");
        const token = String(body.token || request.headers.get("X-Bridge-Token") || url.searchParams.get("token") || "").trim();
        if (!token || token.length < 4) {
          return new Response(JSON.stringify({ ok: false, error: "缺少有效 BRIDGE_TOKEN（至少 4 碼）" }), { status: 400, headers: corsHeaders });
        }
        if (!/^https:\/\/[a-z0-9.-]+/i.test(bridgeUrl)) {
          return new Response(JSON.stringify({ ok: false, error: "bridge url 必須為 https:// 網址" }), { status: 400, headers: corsHeaders });
        }
        const keyHash = await hashTokenHex(token);
        const kvKey = `capital_bridge_v97:${keyHash}`;
        const rec = JSON.stringify({ url: bridgeUrl, updatedAt: new Date().toISOString() });
        const cache = caches.default;
        await setAlertStateValue(env, cache, kvKey, rec, 172800);
        return new Response(JSON.stringify({ ok: true, url: bridgeUrl, kv: !!(env && env.ALERT_KV) }), { status: 200, headers: corsHeaders });
      }

      // GET ?getbridge=1&token=...
      const token = String(request.headers.get("X-Bridge-Token") || url.searchParams.get("token") || "").trim();
      if (!token || token.length < 4) {
        return new Response(JSON.stringify({ ok: false, error: "請先填寫 BRIDGE_TOKEN" }), { status: 400, headers: corsHeaders });
      }
      const keyHash = await hashTokenHex(token);
      const kvKey = `capital_bridge_v97:${keyHash}`;
      const cache = caches.default;
      const raw = await getAlertStateValue(env, cache, kvKey);
      if (!raw) {
        return new Response(JSON.stringify({ ok: false, error: "尚未收到電腦端回報群益通道網址（請確認電腦端背景服務已啟動）" }), { status: 404, headers: corsHeaders });
      }
      try {
        const parsed = JSON.parse(raw);
        return new Response(JSON.stringify({ ok: true, url: parsed.url || "", updatedAt: parsed.updatedAt || "" }), {
          status: 200,
          headers: { ...corsHeaders, "Cache-Control": "no-store" },
        });
      } catch (_) {
        return new Response(JSON.stringify({ ok: false, error: "通道紀錄格式異常" }), { status: 500, headers: corsHeaders });
      }
    }

    // 0) 站內一鍵 AI 基本面深研代理（POST ?aifund=1）與連線測試（GET ?testgemini=1）
    if (url.searchParams.get("testgemini") === "1") {
      const gKey = String(env?.GEMINI_API_KEY || "").trim();
      if (!gKey) {
        return new Response(
          JSON.stringify({ ok: false, error: "尚未設定 GEMINI_API_KEY（請至 Cloudflare Worker Settings -> Variables and Secrets 新增 Secret: GEMINI_API_KEY）" }),
          { status: 400, headers: corsHeaders }
        );
      }
      const res = await callGeminiFundamental(gKey, "請用繁體中文回覆 OK", false, env);
      return new Response(JSON.stringify(res), { status: res.ok ? 200 : 502, headers: corsHeaders });
    }

    if (url.searchParams.get("aifund") === "1") {
      const gKey = String(env?.GEMINI_API_KEY || "").trim();
      if (!gKey) {
        return new Response(
          JSON.stringify({ ok: false, code: "NO_KEY", error: "Worker 尚未設定 GEMINI_API_KEY" }),
          { status: 400, headers: corsHeaders }
        );
      }
      let payload = {};
      try {
        if (request.method === "POST") payload = await request.json();
      } catch (_) {}
      const sid = String(payload.sid || url.searchParams.get("sid") || "").trim().toUpperCase();
      const sname = String(payload.sname || url.searchParams.get("sname") || sid).trim();
      const prompt = String(payload.prompt || "").trim();
      const force = !!payload.force || url.searchParams.get("nocache") === "1";
      if (!sid || !prompt) {
        return new Response(JSON.stringify({ ok: false, error: "缺少 sid 或 prompt 參數" }), { status: 400, headers: corsHeaders });
      }
      const clk = getTwClockInfo();
      const cacheKeyStr = `aifund_v91:${clk.dateStr}:${sid}`;
      const cache = caches.default;
      const cacheReq = new Request(`https://aifund-cache.local/${clk.dateStr}/${encodeURIComponent(sid)}`, { method: "GET" });
      if (!force) {
        if (env && env.ALERT_KV) {
          try {
            const kvHit = await env.ALERT_KV.get(cacheKeyStr);
            if (kvHit) return new Response(kvHit, { status: 200, headers: corsHeaders });
          } catch (_) {}
        }
        const cHit = await cache.match(cacheReq);
        if (cHit) return cHit;
      }
      const aiRes = await callGeminiFundamental(gKey, prompt, true, env);
      if (!aiRes.ok) {
        return new Response(JSON.stringify(aiRes), { status: 502, headers: corsHeaders });
      }
      const outJson = JSON.stringify({
        ok: true,
        sid,
        sname,
        model: aiRes.model,
        grounded: aiRes.grounded,
        date: clk.dateStr,
        time: clk.timeStr,
        text: aiRes.text,
      });
      if (env && env.ALERT_KV) {
        ctx.waitUntil(env.ALERT_KV.put(cacheKeyStr, outJson, { expirationTtl: 21600 }).catch(() => {}));
      }
      const outResp = new Response(outJson, {
        status: 200,
        headers: { ...corsHeaders, "Cache-Control": "public, max-age=21600" },
      });
      ctx.waitUntil(cache.put(cacheReq, outResp.clone()));
      return outResp;
    }

    // 1) 一鍵測試富果 Fugle 行情 API v1.0 連線（自動判斷：全市場快照 vs 單檔混合加速模式）
    if (url.searchParams.get("testfugle") === "1") {
      const rawKey = String(env?.FUGLE_API_KEY || "");
      const apiKey = rawKey.trim();
      const keyMeta = {
        length: apiKey.length,
        hasQuotes: /^["'].*["']$/.test(apiKey),
        hasInnerWhitespace: /\s/.test(apiKey),
        hadEdgeWhitespace: rawKey !== apiKey,
      };
      if (!apiKey) {
        return new Response(
          JSON.stringify({
            ok: false,
            error: "尚未設定 FUGLE_API_KEY 環境變數（請至 Cloudflare Worker Settings -> Variables and Secrets 新增 Secret: FUGLE_API_KEY）",
          }),
          { status: 400, headers: corsHeaders }
        );
      }
      const maxHybrid = getFugleHybridCap(env);
      const cache = caches.default;
      const t0 = Date.now();
      const fg = await fetchFugleSnapshots(apiKey);
      const ms = Date.now() - t0;

      if (fg.ok) {
        await setSnapshotBlockedCache(cache, false);
        const q2330 = fg.quotes["2330"] || null;
        const qT00 = fg.quotes["t00"] || null;
        return new Response(
          JSON.stringify({
            ok: true,
            mode: "snapshot",
            source: "fugle_v1_snapshot",
            latencyMs: ms,
            totalQuotes: Object.keys(fg.quotes).length,
            date: fg.latestDate,
            time: fg.latestTime,
            sample: {
              taiex: qT00 ? qT00.p : null,
              tsmc2330: q2330 ? q2330.p : null,
            },
            message: `🚀 富果全市場快照連線成功（${ms}ms · ${Object.keys(fg.quotes).length} 檔）`,
          }),
          { status: 200, headers: corsHeaders }
        );
      }

      const snapIs403 = Object.values(fg.errors || {}).some((e) => e && e.status === 403);
      if (snapIs403) {
        await setSnapshotBlockedCache(cache, true);
      }

      const [probe2330, probeTaiex] = await Promise.all([
        probeFugleSingleQuote(apiKey, "2330"),
        probeFugleSingleQuote(apiKey, "IX0001"),
      ]);
      const totalMs = Date.now() - t0;

      if (probe2330.ok) {
        const tsmcPx = probe2330.price;
        const taiexPx = probeTaiex.ok ? probeTaiex.price : null;
        return new Response(
          JSON.stringify({
            ok: true,
            mode: "hybrid",
            source: "fugle_hybrid",
            snapshotBlocked: true,
            snapshotErrors: fg.errors || {},
            hybridCap: maxHybrid,
            latencyMs: totalMs,
            totalQuotes: maxHybrid,
            sample: {
              taiex: taiexPx,
              tsmc2330: tsmcPx,
            },
            message: `⚡ 富果混合模式已啟用（快照端點 403 受限，已自動改走單檔即時＋MIS 全池補齊；台積電 ${tsmcPx ?? "-"}${taiexPx ? ` · 加權 ${Math.round(taiexPx)}` : ""} · 單次加強上限 ${maxHybrid} 檔）`,
          }),
          { status: 200, headers: corsHeaders }
        );
      }

      const errSummary = fg.errorSummary || fg.error || "富果 API 連線失敗";
      const probeTag = `｜單檔2330也回 ${probe2330.status || "ERR"}${probe2330.hint ? `(${probe2330.hint})` : ""}`;
      const keyWarn = keyMeta.hasQuotes
        ? "｜偵測到金鑰含引號"
        : (keyMeta.hasInnerWhitespace ? "｜偵測到金鑰含空白/換行" : "");
      return new Response(
        JSON.stringify({
          ok: false,
          latencyMs: totalMs,
          error: `${errSummary}${probeTag}${keyWarn}`,
          errors: fg.errors || {},
          probe2330,
          keyMeta,
        }),
        { status: 502, headers: corsHeaders }
      );
    }

    // 1B) 一鍵測試期交所個股期貨 (STF) 與台指期 (TXF) 即時連線狀態（?testfutures=1）
    if (url.searchParams.get("testfutures") === "1") {
      const t0 = Date.now();
      const cache = caches.default;
      const { futures, txf, futuresSource, futuresDiag, txfDiag, openApiDiag, latestDate, latestTime } = await fetchMarketSnapshot(
        [],
        true,
        env,
        { skipFugle: true, skipMis: true, cache, ctx, isDiag: true }
      );
      const ms = Date.now() - t0;
      const keys = Object.keys(futures || {});
      const samples = ["CDF", "DHF", "CLF", "DNF", "CZF"]
        .filter((k) => futures[k])
        .concat(keys.filter((k) => !["CDF", "DHF", "CLF", "DNF", "CZF"].includes(k)))
        .slice(0, 5)
        .map((k) => ({
          code: k,
          name: futures[k].name || "",
          price: futures[k].p,
          vol: futures[k].v,
          oi: futures[k].oi,
          time: futures[k].t || "",
          isDailyFallback: !!futures[k].isDailyFallback,
        }));
      const liveOk = futuresSource === "taifex_mis" && keys.length > 0;
      const fallbackOk = !liveOk && futuresSource === "taifex_openapi_daily" && keys.length > 0;
      const txfTag = txfDiag?.ok
        ? `TXF正常`
        : (txfDiag?.status ? `TXF:${txfDiag.status}` : (txfDiag?.error ? `TXF錯誤` : ""));
      const cdfTag = futuresDiag?.probeCdf
        ? `CDF探測:${futuresDiag.probeCdf.status || "ERR"}`
        : "";
      const diagTail = [txfTag, cdfTag].filter(Boolean).join(" / ");
      let msg = "";
      if (liveOk) {
        msg = `股期即時連線正常（${ms}ms · ${keys.length} 組契約${txf ? ` · 台指期 ${Math.round(txf.p)}` : ""}）`;
      } else if (fallbackOk) {
        msg = `MIS 即時異常（${futuresDiag?.error || "失敗"}${diagTail ? `｜${diagTail}` : ""}），已自動改用期交所 OpenAPI 日報備援（${keys.length} 組 · ${latestDate} · 非盤中即時）`;
      } else {
        const oaErr = openApiDiag?.error ? `｜OpenAPI:${openApiDiag.error}` : "";
        msg = `股期未撈到資料（${futuresDiag?.error || "回傳筆數 0"}${diagTail ? `｜${diagTail}` : ""}${oaErr}）`;
      }
      return new Response(
        JSON.stringify({
          ok: liveOk,
          fallbackOk,
          futuresSource: futuresSource || "",
          latencyMs: ms,
          date: latestDate,
          time: latestTime,
          futuresCount: keys.length,
          futuresDiag,
          txf: txf || null,
          txfDiag,
          openApiDiag: openApiDiag || null,
          samples,
          message: msg,
        }),
        { status: (liveOk || fallbackOk) ? 200 : 502, headers: corsHeaders }
      );
    }

    // 2) 查詢雲端背景 Cron 排程最近一次執行狀態（?bgstatus=1）
    if (url.searchParams.get("bgstatus") === "1") {
      const cache = caches.default;
      const hit = await cache.match(new Request("https://bg-cache.local/last_cron_status_v83", { method: "GET" }));
      if (!hit) {
        return new Response(
          JSON.stringify({
            ok: true,
            workerVersion: "v9.1",
            hasRun: false,
            hasAlertKv: !!(env && env.ALERT_KV),
            hasFugleKey: !!String(env?.FUGLE_API_KEY || "").trim(),
            hasBarkKey: !!resolveBarkEndpoint(env),
            hasGeminiKey: !!String(env?.GEMINI_API_KEY || "").trim(),
            cooldownSec: Math.max(60, parseInt(env?.ALERT_COOLDOWN_SEC || "1800", 10) || 1800),
            dailyMaxAlerts: getDailyAlertMax(env),
            message: "尚未有盤中背景排程執行紀錄（平日 08:00 盤前簡報 · 09:02–13:33 盤中監控；單檔每日上限 2 次）",
          }),
          { status: 200, headers: corsHeaders }
        );
      }
      return hit;
    }

    // 3) 一鍵測試背景 Bark 連線（?testbark=1）
    if (url.searchParams.get("testbark") === "1") {
      const barkTarget = resolveBarkEndpoint(env, url.searchParams.get("bark") || "");
      if (!barkTarget) {
        return new Response(
          JSON.stringify({
            ok: false,
            error: "尚未設定 BARK_KEY 環境變數（請至 Cloudflare Worker Settings -> Variables and Secrets 新增 BARK_KEY）",
          }),
          { status: 400, headers: corsHeaders }
        );
      }
      const hasFugle = !!String(env?.FUGLE_API_KEY || "").trim();
      const maxPerDay = getDailyAlertMax(env);
      const sent = await pushBarkNotification(
        barkTarget,
        "🚨 盤前早報＋盤中爆量推播連線成功",
        `Cloudflare Worker v8.3 排程已就緒（行情源：${hasFugle ? "富果 Fugle ＋ MIS" : "TWSE MIS"}｜KV防重：${env?.ALERT_KV ? "已啟用" : "未綁定"}）：平日 08:00 盤前簡報，09:02–13:33 自動監控爆量（同一檔每日上限 ${maxPerDay} 次）！`,
        env.APP_URL || "https://knight11112222-ship-it.github.io/tw-bollinger-live/",
        "TWStockDigest"
      );
      return new Response(
        JSON.stringify({ ok: sent, message: sent ? "已發送測試推播至 iPhone Bark" : "Bark 推播發送失敗，請檢查 BARK_KEY" }),
        { status: sent ? 200 : 502, headers: corsHeaders }
      );
    }

    // 4) 一鍵測試 08:30 盤前早報推播（?testmorning=1）
    if (url.searchParams.get("testmorning") === "1") {
      const barkTarget = resolveBarkEndpoint(env, url.searchParams.get("bark") || "");
      if (!barkTarget) {
        return new Response(
          JSON.stringify({ ok: false, error: "尚未設定 BARK_KEY 環境變數" }),
          { status: 400, headers: corsHeaders }
        );
      }
      const appUrl = env.APP_URL || "https://knight11112222-ship-it.github.io/tw-bollinger-live/";
      const dataJsonUrl = env.DATA_JSON_URL || (appUrl.replace(/\/+$/, "") + "/data.json");
      const resp = await fetch(dataJsonUrl + "?t=" + Date.now());
      if (!resp.ok) {
        return new Response(JSON.stringify({ ok: false, error: "讀取 data.json 失敗" }), { status: 502, headers: corsHeaders });
      }
      const payload = await resp.json();
      const digest = payload?.meta?.dailyDigest || {};
      const title = digest.barkTitleMorning || "還有 30 分鐘開盤｜台股盤前重點早報";
      const body = digest.barkBodyMorning || "data.json 尚未包含 dailyDigest，請先執行一次 GitHub Actions 更新資料。";
      const sent = await pushBarkNotification(barkTarget, title, body, appUrl, "TWStockDigest");
      return new Response(
        JSON.stringify({ ok: sent, title, preview: body.slice(0, 120) + "..." }),
        { status: sent ? 200 : 502, headers: corsHeaders }
      );
    }

    const rawSymbols = (url.searchParams.get("symbols") || "t00,o00,t2330,t2454,o3163").trim();
    const rawFocus = (url.searchParams.get("focus") || "").trim();
    const wantFutures = url.searchParams.get("futures") === "1";
    const nocache = url.searchParams.get("nocache") === "1";
    const skipFugleParam = url.searchParams.get("nofugle") === "1";

    const tokens = rawSymbols
      .split(",")
      .map((s) => s.trim())
      .filter((s) => /^[to]\d{2,6}[A-Za-z]?$/.test(s));

    const focusSymbols = rawFocus
      ? rawFocus
          .split(",")
          .map((s) => s.trim().replace(/^[to](?=\d{2,6}[A-Za-z]?$)/i, "").toUpperCase())
          .filter((s) => /^(IX0001|IX0043|\d{4,6}[A-Za-z]?)$/.test(s))
      : [];

    if (!tokens.length && !wantFutures) {
      return new Response(
        JSON.stringify({ ok: false, error: "缺少有效的 symbols 參數" }),
        { status: 400, headers: corsHeaders }
      );
    }

    const cache = caches.default;
    const cacheKey = new Request(
      url.origin + "/v94/?s=" + tokens.join(",") + (focusSymbols.length ? "&fc=" + focusSymbols.slice(0, 15).join(",") : "") + (wantFutures ? "&f=1" : "") + (skipFugleParam ? "&nf=1" : ""),
      { method: "GET" }
    );
    if (!nocache) {
      const hit = await cache.match(cacheKey);
      if (hit) return hit;
    }

    try {
      const { quotes, futures, txf, source, fugleCount, futuresSource, misDiag, futuresDiag, txfDiag, openApiDiag, latestDate, latestTime } = await fetchMarketSnapshot(
        tokens,
        wantFutures,
        env,
        { focusSymbols, cache, ctx, skipFugle: skipFugleParam }
      );

      const quoteCount = Object.keys(quotes).length;
      if (tokens.length > 0 && quoteCount === 0) {
        return new Response(
          JSON.stringify({
            ok: false,
            error: (misDiag && misDiag.error) || "上游即時報價回傳 0 檔（TWSE MIS 可能暫時無回應或攔截）",
            source,
            count: 0,
            futuresCount: Object.keys(futures).length,
            futuresSource: futuresSource || "",
            misDiag,
            futuresDiag,
            txfDiag,
            openApiDiag: openApiDiag || null,
            futures,
            txf,
          }),
          { status: 502, headers: corsHeaders }
        );
      }

      const body = JSON.stringify({
        ok: true,
        source,
        fugleCount: fugleCount || 0,
        date: latestDate,
        time: latestTime,
        count: quoteCount,
        futuresCount: Object.keys(futures).length,
        futuresSource: futuresSource || "",
        misDiag,
        futuresDiag,
        txfDiag,
        openApiDiag: openApiDiag || null,
        quotes,
        futures,
        txf,
      });

      const maxAge = source === "fugle" ? 3 : (source === "fugle_hybrid" ? 5 : 4);
      const outResp = new Response(body, {
        status: 200,
        headers: {
          ...corsHeaders,
          "Cache-Control": `public, max-age=${maxAge}`,
        },
      });

      if (!nocache && (Object.keys(quotes).length > 0 || Object.keys(futures).length > 0)) {
        ctx.waitUntil(cache.put(cacheKey, outResp.clone()));
      }
      return outResp;
    } catch (err) {
      return new Response(
        JSON.stringify({ ok: false, error: err?.message || "抓取即時報價失敗" }),
        { status: 502, headers: corsHeaders }
      );
    }
  },

  // 5) Cloudflare Cron Trigger 背景排程（支援 */1 或 */3 0-5 * * 1-5）：
  //    - 平日 08:00–08:02 準時發送盤前重點簡報（同日僅發送一次）
  //    - 平日 09:02–13:33 自動掃描全池個股期貨與權證異常爆量（同一檔一天最多 2 次，間隔 >= 30 分鐘）
  async scheduled(event, env, ctx) {
    ctx.waitUntil(runScheduledTasks(env));
  },
};

function getDailyAlertMax(env) {
  const n = parseInt(String(env?.ALERT_DAILY_MAX ?? "2"), 10);
  if (!Number.isFinite(n)) return 2;
  return Math.max(1, Math.min(10, n));
}

function resolveBarkEndpoint(env, overrideRaw = "") {
  const raw = String(overrideRaw || env?.BARK_KEY || env?.BARK_URL || "").trim().replace(/\/+$/, "");
  if (!raw) return "";
  if (/^https?:\/\//i.test(raw)) return raw;
  return `https://api.day.app/${raw}`;
}

async function pushBarkNotification(barkBase, title, body, targetUrl, groupName = "TWStockAlert", notifId = "") {
  try {
    const idParam = notifId ? `&id=${encodeURIComponent(notifId)}` : "";
    const pushUrl = `${barkBase}/${encodeURIComponent(title)}/${encodeURIComponent(body)}?group=${encodeURIComponent(groupName)}&sound=minuet&level=timeSensitive&isArchive=1${idParam}&url=${encodeURIComponent(targetUrl)}`;
    const resp = await fetch(pushUrl, { method: "GET" });
    return resp.ok;
  } catch (_) {
    return false;
  }
}

// 跨機房防重複讀取/寫入層：優先使用全球一致 Cloudflare KV (ALERT_KV)，再搭配記憶體快取與 Edge Cache API
const __MEM_ALERT_STORE = globalThis.__TW_ALERT_MEM || (globalThis.__TW_ALERT_MEM = new Map());

async function getAlertStateValue(env, cache, key) {
  const now = Date.now();
  const mem = __MEM_ALERT_STORE.get(key);
  if (mem && mem.exp > now) return mem.val;

  if (env && env.ALERT_KV && typeof env.ALERT_KV.get === "function") {
    try {
      const kvVal = await env.ALERT_KV.get(key);
      if (kvVal !== null && kvVal !== undefined) {
        __MEM_ALERT_STORE.set(key, { val: kvVal, exp: now + 3600_000 });
        return kvVal;
      }
    } catch (_) {}
  }

  try {
    const hit = await cache.match(new Request(`https://cooldown.local/v82/${encodeURIComponent(key)}`, { method: "GET" }));
    if (hit) {
      const txt = await hit.text();
      __MEM_ALERT_STORE.set(key, { val: txt, exp: now + 1800_000 });
      return txt;
    }
  } catch (_) {}
  return null;
}

async function setAlertStateValue(env, cache, key, val, ttlSec = 57600) {
  const sVal = String(val);
  __MEM_ALERT_STORE.set(key, { val: sVal, exp: Date.now() + ttlSec * 1000 });
  const tasks = [
    cache.put(
      new Request(`https://cooldown.local/v82/${encodeURIComponent(key)}`, { method: "GET" }),
      new Response(sVal, { headers: { "Cache-Control": `public, max-age=${ttlSec}` } })
    ).catch(() => {}),
  ];
  if (env && env.ALERT_KV && typeof env.ALERT_KV.put === "function") {
    tasks.push(env.ALERT_KV.put(key, sVal, { expirationTtl: Math.max(60, ttlSec) }).catch(() => {}));
  }
  await Promise.all(tasks);
}

function getTwClockInfo() {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: "Asia/Taipei",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    weekday: "short",
    hour12: false,
  }).formatToParts(new Date());
  const map = {};
  parts.forEach((p) => (map[p.type] = p.value));
  const hh = Number(map.hour) % 24;
  const mm = Number(map.minute);
  return {
    dateStr: `${map.year}-${map.month}-${map.day}`,
    timeStr: `${String(hh).padStart(2, "0")}:${String(mm).padStart(2, "0")}`,
    totalMin: hh * 60 + mm,
    isWeekday: !["Sat", "Sun"].includes(map.weekday),
  };
}

function getIntradayVolMultiplier(totalMin) {
  const curve = [
    [0, 0.04], [5, 0.08], [15, 0.17], [30, 0.27], [60, 0.41],
    [90, 0.52], [120, 0.62], [150, 0.70], [180, 0.78], [210, 0.85],
    [240, 0.92], [265, 0.97], [270, 1.00],
  ];
  const elapsed = totalMin - 540;
  if (elapsed <= 0 || elapsed >= 270) return { isIntraday: false, mult: 1.0 };
  let frac = 1.0;
  for (let i = 1; i < curve.length; i++) {
    const [t0, f0] = curve[i - 1];
    const [t1, f1] = curve[i];
    if (elapsed <= t1) {
      frac = f0 + ((elapsed - t0) / Math.max(1, t1 - t0)) * (f1 - f0);
      break;
    }
  }
  return { isIntraday: true, mult: Math.min(12.0, +(1.0 / Math.max(0.06, frac)).toFixed(2)) };
}

async function loadCachedDataJson(cache, dataJsonUrl, maxAgeSec = 1800) {
  const dataCacheKey = new Request("https://bg-cache.local/data_json_snapshot_v70", { method: "GET" });
  const cachedData = await cache.match(dataCacheKey);
  if (cachedData) {
    return await cachedData.json();
  }
  const resp = await fetch(dataJsonUrl + "?t=" + Math.floor(Date.now() / 600000));
  if (!resp.ok) return null;
  const text = await resp.text();
  const payload = JSON.parse(text);
  await cache.put(
    dataCacheKey,
    new Response(text, { headers: { "Content-Type": "application/json", "Cache-Control": `public, max-age=${maxAgeSec}` } })
  );
  return payload;
}

async function runScheduledTasks(env) {
  const barkBase = resolveBarkEndpoint(env);
  if (!barkBase) return;

  const clk = getTwClockInfo();
  if (!clk.isWeekday) return;

  const appUrl = env.APP_URL || "https://knight11112222-ship-it.github.io/tw-bollinger-live/";
  const dataJsonUrl = env.DATA_JSON_URL || (appUrl.replace(/\/+$/, "") + "/data.json");
  const cache = caches.default;
  const dateCompact = clk.dateStr.replace(/-/g, "");

  // 任務 A：平日台灣時間 08:00–08:02 準時發送盤前簡報（縮短視窗避免跨機房多次觸發，並帶固定 Bark id 與 KV 防重複）
  if (clk.totalMin >= 480 && clk.totalMin <= 482) {
    const morningKey = `morning_digest_${dateCompact}`;
    const alreadySentMorning = await getAlertStateValue(env, cache, morningKey);
    if (!alreadySentMorning) {
      const resp = await fetch(dataJsonUrl + "?t=" + Date.now());
      if (resp.ok) {
        const text = await resp.text();
        const payload = JSON.parse(text);
        await cache.put(
          new Request("https://bg-cache.local/data_json_snapshot_v70", { method: "GET" }),
          new Response(text, { headers: { "Content-Type": "application/json", "Cache-Control": "public, max-age=3600" } })
        );
        const digest = payload?.meta?.dailyDigest;
        if (digest && digest.barkBodyMorning) {
          const title = digest.barkTitleMorning || "☀️ 08:00 台股盤前簡報";
          const sent = await pushBarkNotification(
            barkBase,
            title,
            digest.barkBodyMorning,
            appUrl,
            "TWStockDigest",
            `tw_morning_${dateCompact}`
          );
          if (sent) {
            await setAlertStateValue(env, cache, morningKey, "1", 43200);
          }
        }
      }
    }
    return;
  }

  // 任務 B：平日台股盤中 09:02–13:33 偵測全池個股期貨與權證異常爆量
  if (clk.totalMin < 542 || clk.totalMin > 813) return;

  const alertMult = Math.max(1.3, parseFloat(env.ALERT_MULT || "2.0") || 2.0);
  const payload = await loadCachedDataJson(cache, dataJsonUrl, 1800);
  const stocks = Array.isArray(payload?.stocks) ? payload.stocks : [];
  if (!stocks.length) return;

  const scanStocks = stocks.slice(0, 160);
  const symTokens = [];
  const wSeen = new Set();

  for (const s of scanStocks) {
    const pfx = s.market === "tpex" ? "o" : "t";
    symTokens.push(pfx + s.id);
    const w = s.warrant || {};
    if (w.totalWan >= 60 && Array.isArray(w.topContracts)) {
      for (const c of w.topContracts.slice(0, 2)) {
        const wc = String(c[0] || "").trim();
        if (wc && !wSeen.has(wc) && wSeen.size < 90) {
          wSeen.add(wc);
          symTokens.push(pfx + wc);
        }
      }
    }
  }

  const cooldownSec = Math.max(60, parseInt(env?.ALERT_COOLDOWN_SEC || "1800", 10) || 1800);
  const dailyMaxAlerts = getDailyAlertMax(env);
  const { quotes, futures, txf, source, futuresSource, futuresDiag, latestTime } = await fetchMarketSnapshot(symTokens, true, env, { cache, skipFugle: true });
  const proj = getIntradayVolMultiplier(clk.totalMin);
  const mult = proj.isIntraday ? proj.mult : 1.0;

  // 將台股盤中切為 2 個自然時段：早盤 (09:00-11:15 = slot 1)、午盤 (11:15-13:35 = slot 2)
  // 每個時段同一檔最多通知 1 次，並附固定 Bark id 確保跨機房也不重複洗版！
  const sessionSlot = clk.totalMin < 675 ? 1 : 2;

  let sentCount = 0;
  const triggeredList = [];

  for (const s of scanStocks) {
    if (sentCount >= 3) break;
    const q = quotes[s.id];
    if (!q || !(q.p > 0)) continue;
    const chgPct = q.y > 0 ? +(((q.p - q.y) / q.y) * 100).toFixed(2) : 0;

    // 1) 檢查權證異常爆量
    let wSurge = false;
    let estTotalWan = 0;
    let wRatio = 0;
    const w = s.warrant || {};
    if (Array.isArray(w.topContracts) && w.topContracts.length) {
      let liveTopWan = 0;
      let baseTopSum = 0;
      let hasW = false;
      for (const c of w.topContracts) {
        const wc = String(c[0] || "").trim();
        baseTopSum += Number(c[3]) || 0;
        const wq = quotes[wc];
        if (wq && wq.p > 0) {
          hasW = true;
          liveTopWan += Math.max(0, wq.v) * wq.p * 0.1;
        }
      }
      if (hasW) {
        const share = w.totalWan > 0 && baseTopSum > 0 ? Math.max(0.25, Math.min(1.0, baseTopSum / w.totalWan)) : 0.65;
        estTotalWan = +((liveTopWan / share) * mult).toFixed(1);
        const avg5dWan = w.totalWan > 0 && w.volRatio > 0 ? w.totalWan / w.volRatio : (w.totalWan || 150);
        wRatio = avg5dWan > 0 ? +(estTotalWan / avg5dWan).toFixed(2) : 0;
        if (estTotalWan >= 320 && wRatio >= alertMult) wSurge = true;
      }
    }

    // 2) 檢查股期異常爆量（需期交所即時 MIS 暢通，避免拿前日 OpenAPI 日報誤報）
    let fSurge = false;
    let estFutVol = 0;
    let fRatio = 0;
    let basis = 0;
    const ft = s.futures || {};
    if (futuresSource === "taifex_mis" && ft.code && futures[ft.code] && !futures[ft.code].isDailyFallback) {
      const fq = futures[ft.code];
      const futPriceSane = !(fq.p > 0 && q.p > 0 && Math.abs(fq.p - q.p) / q.p > 0.25);
      if (futPriceSane) {
        estFutVol = Math.round(Math.max(0, fq.v) * mult);
        const avg5dVol = ft.avg5dVol || (ft.volContracts > 0 && ft.volRatio > 0 ? Math.round(ft.volContracts / ft.volRatio) : 0);
        fRatio = avg5dVol > 0 ? +(estFutVol / avg5dVol).toFixed(2) : 0;
        basis = fq.p > 0 ? +(fq.p - q.p).toFixed(2) : 0;
        if (avg5dVol > 0 && estFutVol >= 220 && fRatio >= alertMult) fSurge = true;
      }
    }

    if (!wSurge && !fSurge) continue;

    const kind = wSurge && fSurge ? "dual" : fSurge ? "futures" : "warrant";

    // 四層防洗版檢查：1) 該時段已發過 -> 跳過 2) 全天達上限 -> 跳過 3) 30分冷卻中 -> 跳過 4) Bark id 同槽覆寫
    const slotKey = `slot_${dateCompact}_${s.id}_s${sessionSlot}`;
    const dailyKey = `daily_cnt_${dateCompact}_${s.id}`;
    const coolKey = `cool_${dateCompact}_${s.id}`;

    const [slotHit, dailyRaw, coolHit] = await Promise.all([
      getAlertStateValue(env, cache, slotKey),
      getAlertStateValue(env, cache, dailyKey),
      getAlertStateValue(env, cache, coolKey),
    ]);
    const dailyCnt = parseInt(String(dailyRaw || "0"), 10) || 0;
    if (slotHit || dailyCnt >= dailyMaxAlerts || coolHit) continue;

    const nextCnt = Math.min(dailyMaxAlerts, Math.max(sessionSlot, dailyCnt + 1));
    const slotLabel = sessionSlot === 1 ? "早盤 1/2" : "午盤 2/2";
    const notifId = `tw_${dateCompact}_${s.id}_s${sessionSlot}`;

    let title = "";
    let body = "";
    if (kind === "dual") {
      title = `🔥 股期×權證雙爆量 (${slotLabel})｜${s.name}(${s.id})`;
      body = `現股 ${q.p} (${chgPct >= 0 ? "+" : ""}${chgPct}%)｜${ft.code} 預估${estFutVol}口(${fRatio}x) ＋ 權證預估${Math.round(estTotalWan)}萬(${wRatio}x)`;
    } else if (kind === "futures") {
      const bStr = basis >= 0 ? `正價差+${basis}` : `逆價差${basis}`;
      title = `📈 股期異常爆量 (${slotLabel})｜${s.name}(${s.id})`;
      body = `現股 ${q.p} (${chgPct >= 0 ? "+" : ""}${chgPct}%)｜${ft.code} 預估${estFutVol}口 (${fRatio}x均量 · ${bStr})`;
    } else {
      title = `⚡ 權證異常爆量 (${slotLabel})｜${s.name}(${s.id})`;
      body = `現股 ${q.p} (${chgPct >= 0 ? "+" : ""}${chgPct}%)｜權證預估${Math.round(estTotalWan)}萬 (${wRatio}x均量 · 認購${w.callRatio || 0}%)`;
    }

    const ok = await pushBarkNotification(barkBase, title, body, appUrl, "TWStockAlert", notifId);
    if (ok) {
      sentCount++;
      triggeredList.push(`${s.id} ${s.name}(${kind} ${slotLabel})`);
      await Promise.all([
        setAlertStateValue(env, cache, slotKey, "1", 57600),
        setAlertStateValue(env, cache, dailyKey, String(nextCnt), 57600),
        setAlertStateValue(env, cache, coolKey, "1", cooldownSec),
      ]);
    }
  }

  // 記錄最近一次背景掃描狀態供 ?bgstatus=1 查詢
  await cache.put(
    new Request("https://bg-cache.local/last_cron_status_v83", { method: "GET" }),
    new Response(
      JSON.stringify({
        ok: true,
        workerVersion: "v8.3",
        hasRun: true,
        hasAlertKv: !!(env && env.ALERT_KV),
        date: clk.dateStr,
        time: latestTime || clk.timeStr,
        source,
        scannedStocks: scanStocks.length,
        futuresCount: Object.keys(futures || {}).length,
        futuresSource: futuresSource || "",
        futuresError: (futuresDiag && !futuresDiag.ok) ? futuresDiag.error : "",
        txfPrice: txf ? txf.p : null,
        cooldownSec,
        dailyMaxAlerts,
        estMult: mult,
        sentCount,
        triggeredList,
      }),
      { headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "public, max-age=86400" } }
    )
  );
}

function formatTwTimeFromEpoch(rawTs) {
  const n = Number(rawTs);
  if (!Number.isFinite(n) || n <= 0) return "";
  const ms = n > 1e14 ? Math.floor(n / 1000) : (n < 1e11 ? n * 1000 : n);
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: "Asia/Taipei",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).formatToParts(new Date(ms));
  const map = {};
  parts.forEach((p) => (map[p.type] = p.value));
  const hh = String(Number(map.hour) % 24).padStart(2, "0");
  return `${hh}:${map.minute}:${map.second}`;
}

function summarizeFugleErrorBody(bodyText, status) {
  const raw = String(bodyText || "").replace(/\s+/g, " ").trim();
  if (!raw) return "";
  try {
    const j = JSON.parse(raw);
    const msg = j?.message || j?.error || j?.detail || "";
    if (msg) return String(msg).slice(0, 100);
  } catch (_) {}
  if (/<!doctype html|<html|cf-challenge|cloudflare|just a moment/i.test(raw)) {
    return "疑遭 WAF/Cloudflare 防護攔截(HTML)";
  }
  return raw.slice(0, 100);
}

async function probeFugleSingleQuote(apiKey, symbol = "2330") {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 3000);
  try {
    const resp = await fetch(`https://api.fugle.tw/marketdata/v1.0/stock/intraday/quote/${symbol}`, {
      method: "GET",
      signal: ctrl.signal,
      headers: {
        "X-API-KEY": apiKey,
        Accept: "application/json",
        "User-Agent": "Mozilla/5.0 (compatible; TW-Bollinger-Worker/1.0)",
      },
    });
    if (!resp.ok) {
      const txt = await resp.text().catch(() => "");
      const hint = summarizeFugleErrorBody(txt, resp.status);
      return { ok: false, status: resp.status, hint };
    }
    const data = await resp.json().catch(() => ({}));
    return {
      ok: true,
      status: resp.status,
      symbol: data?.symbol || symbol,
      price: data?.lastPrice ?? data?.closePrice ?? data?.referencePrice ?? null,
    };
  } catch (err) {
    return { ok: false, status: 0, hint: err?.message || "連線逾時" };
  } finally {
    clearTimeout(timer);
  }
}

async function fetchFugleSnapshots(apiKey) {
  const quotes = {};
  let latestDate = "";
  let latestTime = "";
  let anyOk = false;
  let lastErr = "";
  const errors = {};

  const num = (v) => {
    const n = parseFloat(String(v ?? "").replace(/,/g, ""));
    return Number.isFinite(n) ? n : 0;
  };

  const markets = ["TSE", "OTC"];
  await Promise.all(
    markets.map(async (mkt) => {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 3500);
      try {
        const resp = await fetch(`https://api.fugle.tw/marketdata/v1.0/stock/snapshot/quotes/${mkt}`, {
          method: "GET",
          signal: ctrl.signal,
          headers: {
            "X-API-KEY": apiKey,
            Accept: "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; TW-Bollinger-Worker/1.0)",
          },
        });
        if (!resp.ok) {
          const txt = await resp.text().catch(() => "");
          const hint = summarizeFugleErrorBody(txt, resp.status);
          lastErr = `Fugle ${mkt} HTTP ${resp.status}`;
          errors[mkt] = { status: resp.status, hint };
          return;
        }
        const payload = await resp.json();
        const rows = Array.isArray(payload?.data) ? payload.data : (Array.isArray(payload) ? payload : []);
        const snapDate = String(payload?.date || "").slice(0, 10);
        if (snapDate && snapDate > latestDate) latestDate = snapDate;

        if (rows.length > 0) anyOk = true;

        for (const item of rows) {
          let sym = String(item.symbol || item.code || "").trim();
          if (!sym) continue;
          if (sym === "IX0001") sym = "t00";
          else if (sym === "IX0043") sym = "o00";

          const y = num(item.referencePrice) || num(item.previousClose) || num(item.prevClose);
          const lastPx = num(item.lastPrice) || num(item.closePrice) || num(item.lastTrade?.price);
          const p = lastPx > 0 ? lastPx : y;
          const ps = lastPx > 0 ? "t" : "r";
          if (!(p > 0)) continue;

          const o = num(item.openPrice) || p;
          const h = num(item.highPrice) || p;
          const l = num(item.lowPrice) || p;
          const v = Math.max(0, Math.round(num(item.tradeVolume ?? item.total?.tradeVolume)));

          let t = "";
          if (item.lastUpdated) t = formatTwTimeFromEpoch(item.lastUpdated);
          else if (item.lastTrade?.time) t = formatTwTimeFromEpoch(item.lastTrade.time);
          else if (typeof item.time === "string") t = item.time.slice(0, 8);

          const u = num(item.limitUpPrice);
          const wPx = num(item.limitDownPrice);
          if (t && t > latestTime) latestTime = t;
          const qSnap = { p, o, h, l, y, v, t, ps };
          if (u > 0) qSnap.u = u;
          if (wPx > 0) qSnap.w = wPx;
          quotes[sym] = qSnap;
        }
      } catch (err) {
        const msg = err?.message || `Fugle ${mkt} 逾時`;
        lastErr = msg;
        errors[mkt] = { status: 0, hint: msg };
      } finally {
        clearTimeout(timer);
      }
    })
  );

  const errorSummary = Object.entries(errors)
    .map(([m, info]) => `${m} ${info.status || "ERR"}${info.hint ? `(${info.hint})` : ""}`)
    .join(" / ");

  return {
    ok: anyOk && Object.keys(quotes).length > 0,
    quotes,
    latestDate,
    latestTime,
    error: lastErr,
    errorSummary,
    errors,
  };
}

const SNAP_BLOCK_KEY = "https://bg-cache.local/fugle_snapshot_blocked_v73";
const FUGLE_RL_KEY = "https://bg-cache.local/fugle_ratelimit_cool_v73";
const TAIFEX_MIS_BLOCK_KEY = "https://bg-cache.local/taifex_mis_blocked_v81";

function getFugleHybridCap(env) {
  const raw = parseInt(String(env?.FUGLE_MAX_QUOTES ?? "10"), 10);
  if (!Number.isFinite(raw)) return 10;
  return Math.max(0, Math.min(25, raw));
}

async function isSnapshotBlockedCached(cache) {
  if (!cache) return false;
  try {
    const hit = await cache.match(new Request(SNAP_BLOCK_KEY, { method: "GET" }));
    return !!hit;
  } catch (_) {
    return false;
  }
}

async function setSnapshotBlockedCache(cache, blocked) {
  if (!cache) return;
  try {
    const req = new Request(SNAP_BLOCK_KEY, { method: "GET" });
    if (blocked) {
      await cache.put(req, new Response("1", { headers: { "Cache-Control": "public, max-age=21600" } }));
    } else {
      await cache.delete(req);
    }
  } catch (_) {}
}

async function isTaifexMisBlocked(cache) {
  if (!cache) return false;
  try {
    const hit = await cache.match(new Request(TAIFEX_MIS_BLOCK_KEY, { method: "GET" }));
    return !!hit;
  } catch (_) {
    return false;
  }
}

async function setTaifexMisBlocked(cache, blocked, ttlSec = 600) {
  if (!cache) return;
  try {
    const req = new Request(TAIFEX_MIS_BLOCK_KEY, { method: "GET" });
    if (blocked) {
      await cache.put(req, new Response("1", { headers: { "Cache-Control": `public, max-age=${ttlSec}` } }));
    } else {
      await cache.delete(req);
    }
  } catch (_) {}
}

async function isFugleRateLimited(cache) {
  if (!cache) return false;
  try {
    const hit = await cache.match(new Request(FUGLE_RL_KEY, { method: "GET" }));
    return !!hit;
  } catch (_) {
    return false;
  }
}

async function markFugleRateLimited(cache, sec = 60) {
  if (!cache) return;
  try {
    await cache.put(
      new Request(FUGLE_RL_KEY, { method: "GET" }),
      new Response("1", { headers: { "Cache-Control": `public, max-age=${sec}` } })
    );
  } catch (_) {}
}

function buildFuglePriorityList(tokens, focusSymbols, cap) {
  if (cap <= 0) return [];
  const picked = [];
  const seen = new Set();
  const addSym = (raw) => {
    if (picked.length >= cap) return;
    let sym = String(raw || "").trim();
    if (!sym) return;
    if (sym === "t00") sym = "IX0001";
    else if (sym === "o00") sym = "IX0043";
    else if (/^[to]\d{2,6}[A-Za-z]?$/i.test(sym)) sym = sym.slice(1).toUpperCase();
    if (!sym || seen.has(sym)) return;
    if (/^(0[3-8]\d{3,4}[A-Z]?|7[0-3]\d{3,4}[A-Z]?)$/.test(sym)) return;
    seen.add(sym);
    picked.push(sym);
  };

  (focusSymbols || []).forEach(addSym);
  (tokens || []).forEach(addSym);
  return picked;
}

function parseFugleIntradayItem(data, numFn) {
  if (!data || typeof data !== "object") return null;
  const y = numFn(data.referencePrice) || numFn(data.previousClose) || numFn(data.prevClose);
  const lastPx = numFn(data.lastPrice) || numFn(data.closePrice) || numFn(data.lastTrade?.price);
  const bid = Array.isArray(data.bids) && data.bids[0] ? numFn(data.bids[0].price) : 0;
  const ask = Array.isArray(data.asks) && data.asks[0] ? numFn(data.asks[0].price) : 0;
  let p = 0;
  let ps = "r";
  if (lastPx > 0) {
    p = lastPx; ps = "t";
  } else if (bid > 0 && ask > 0 && (ask - bid) / bid <= 0.05) {
    p = roundTwTick((bid + ask) / 2, isWarrantCodeJs(data.symbol)); ps = "b";
  } else if (bid > 0) {
    p = bid; ps = "b";
  } else if (ask > 0) {
    p = ask; ps = "b";
  } else if (y > 0) {
    p = y; ps = "r";
  }
  if (!(p > 0)) return null;
  const o = numFn(data.openPrice) || p;
  const h = numFn(data.highPrice) || p;
  const l = numFn(data.lowPrice) || p;
  const v = Math.max(0, Math.round(numFn(data.total?.tradeVolume ?? data.tradeVolume)));
  const d = String(data.date || "").slice(0, 10);
  let t = "";
  if (data.lastUpdated) t = formatTwTimeFromEpoch(data.lastUpdated);
  else if (data.lastTrade?.time) t = formatTwTimeFromEpoch(data.lastTrade.time);
  else if (typeof data.time === "string") t = data.time.slice(0, 8);
  const u = numFn(data.limitUpPrice);
  const wPx = numFn(data.limitDownPrice);
  return { p, o, h, l, y, v, d, t, ps, bid, ask, u, w: wPx };
}

async function fetchFuglePriorityQuotes(apiKey, symList, cache, numFn) {
  const overlay = {};
  let latestDate = "";
  let latestTime = "";
  let hit429 = false;
  if (!symList.length) return { overlay, latestDate, latestTime, count: 0 };

  await Promise.all(
    symList.map(async (sym) => {
      if (hit429) return;
      const ctrl = new AbortController();
      // v8.1: 收斂逾時至 2.5s，避免單一慢請求拖累整包回應
      const timer = setTimeout(() => ctrl.abort(), 2500);
      try {
        const resp = await fetch(`https://api.fugle.tw/marketdata/v1.0/stock/intraday/quote/${encodeURIComponent(sym)}`, {
          method: "GET",
          signal: ctrl.signal,
          headers: {
            "X-API-KEY": apiKey,
            Accept: "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; TW-Bollinger-Worker/1.0)",
          },
        });
        if (resp.status === 429) {
          hit429 = true;
          await markFugleRateLimited(cache, 60);
          return;
        }
        if (!resp.ok) return;
        const payload = await resp.json();
        const parsed = parseFugleIntradayItem(payload, numFn);
        if (!parsed) return;
        const outKey = sym === "IX0001" ? "t00" : (sym === "IX0043" ? "o00" : sym);
        if (parsed.d && parsed.d > latestDate) latestDate = parsed.d;
        if (parsed.t && parsed.t > latestTime) latestTime = parsed.t;
        const ovObj = { p: parsed.p, o: parsed.o, h: parsed.h, l: parsed.l, y: parsed.y, v: parsed.v, t: parsed.t, ps: parsed.ps, bid: parsed.bid, ask: parsed.ask };
        if (parsed.u > 0) ovObj.u = parsed.u;
        if (parsed.w > 0) ovObj.w = parsed.w;
        overlay[outKey] = ovObj;
      } catch (_) {
      } finally {
        clearTimeout(timer);
      }
    })
  );

  return { overlay, latestDate, latestTime, count: Object.keys(overlay).length };
}

const LAST_TRADE_CACHE_KEY = "https://bg-cache.local/last_trade_map_v76";
const WARRANT_CODE_JS_RE = /^(0[3-8]\d{3,4}[A-Z]?|7[0-3]\d{3,4}[A-Z]?)$/;

function isWarrantCodeJs(code) {
  return WARRANT_CODE_JS_RE.test(String(code || "").trim().toUpperCase());
}

function roundTwTick(px, isWarrant = false) {
  if (!(px > 0) || !Number.isFinite(px)) return 0;
  let step = 0.01;
  let dec = 2;
  if (isWarrant) {
    if (px < 5) { step = 0.01; dec = 2; }
    else if (px < 10) { step = 0.05; dec = 2; }
    else if (px < 50) { step = 0.1; dec = 1; }
    else if (px < 100) { step = 0.5; dec = 1; }
    else if (px < 500) { step = 1; dec = 0; }
    else { step = 5; dec = 0; }
  } else {
    if (px < 10) { step = 0.01; dec = 2; }
    else if (px < 50) { step = 0.05; dec = 2; }
    else if (px < 100) { step = 0.1; dec = 1; }
    else if (px < 500) { step = 0.5; dec = 1; }
    else if (px < 1000) { step = 1; dec = 0; }
    else { step = 5; dec = 0; }
  }
  return Number((Math.round(px / step) * step).toFixed(dec));
}

function firstBookPx(raw, numFn) {
  const parts = String(raw || "").split("_");
  for (const s of parts) {
    const n = numFn(s);
    if (n > 0) return n;
  }
  return 0;
}

async function loadLastTradeMap(cache, twDateStr) {
  if (!cache) return { date: twDateStr, map: {} };
  try {
    const hit = await cache.match(new Request(LAST_TRADE_CACHE_KEY, { method: "GET" }));
    if (!hit) return { date: twDateStr, map: {} };
    const j = await hit.json();
    if (j && j.date === twDateStr && j.map && typeof j.map === "object") {
      return { date: twDateStr, map: j.map };
    }
  } catch (_) {}
  return { date: twDateStr, map: {} };
}

async function saveLastTradeMap(cache, store) {
  if (!cache || !store || !store.date || !store.map) return;
  try {
    await cache.put(
      new Request(LAST_TRADE_CACHE_KEY, { method: "GET" }),
      new Response(JSON.stringify(store), {
        headers: {
          "Content-Type": "application/json",
          "Cache-Control": "public, max-age=28800",
        },
      })
    );
  } catch (_) {}
}

const TAIFEX_OPENAPI_CACHE_KEY = "https://bg-cache.local/taifex_openapi_daily_v78";
const NON_STF_ROOTS = new Set([
  "TXF", "MXF", "EXF", "FXF", "TMF", "GTF", "G2F", "ZEF", "ZFF",
  "SPF", "UDF", "UNF", "F1F", "RHF", "RTF", "XEF", "XJF", "XBF",
  "GDF", "TGF", "BRF", "BTF", "E4F", "SOF", "CPF", "T5F", "TEF", "TFF"
]);

function sleepMs(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function parseTaifexDate(rawDate) {
  const digits = String(rawDate || "").replace(/\D/g, "");
  if (digits.length === 7) {
    const y = parseInt(digits.slice(0, 3), 10) + 1911;
    return `${y}-${digits.slice(3, 5)}-${digits.slice(5, 7)}`;
  }
  if (digits.length === 8) {
    return `${digits.slice(0, 4)}-${digits.slice(4, 6)}-${digits.slice(6, 8)}`;
  }
  return "";
}

function summarizeTaifexErrBody(rawText, status) {
  const s = String(rawText || "").replace(/\s+/g, " ").trim();
  if (!s) return `空回應(${status})`;
  try {
    const j = JSON.parse(s);
    const m = j?.RtMsg || j?.message || j?.error || "";
    if (m) return String(m).slice(0, 80);
  } catch (_) {}
  if (/error code:\s*520|unknown error|cloudflare/i.test(s)) {
    return "Cloudflare回報520(來源連線中斷/重設)";
  }
  if (/<!doctype html|<html/i.test(s)) {
    return "回傳HTML頁面(疑遭WAF/防護攔截)";
  }
  return s.slice(0, 80);
}

async function postTaifexQuoteList(bodyObj, refererUrl, timeoutMs = 3500) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  const t0 = Date.now();
  try {
    const resp = await fetch("https://mis.taifex.com.tw/futures/api/getQuoteList", {
      method: "POST",
      signal: ctrl.signal,
      headers: {
        "Content-Type": "application/json; charset=UTF-8",
        Accept: "application/json, text/plain, */*",
        "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        Origin: "https://mis.taifex.com.tw",
        Referer: refererUrl,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Cache-Control": "no-cache",
        Pragma: "no-cache",
      },
      body: JSON.stringify(bodyObj),
    });
    const ms = Date.now() - t0;
    const ct = String(resp.headers.get("content-type") || "");
    const cfRay = String(resp.headers.get("cf-ray") || "");
    const rawTxt = await resp.text().catch(() => "");
    if (!resp.ok) {
      return {
        ok: false,
        status: resp.status,
        ms,
        ct,
        cfRay,
        hint: summarizeTaifexErrBody(rawTxt, resp.status),
        retryable: [429, 500, 502, 503, 504, 520, 521, 522, 524].includes(resp.status),
        data: null,
      };
    }
    let data = null;
    try {
      data = JSON.parse(rawTxt);
    } catch (_) {
      return {
        ok: false,
        status: resp.status,
        ms,
        ct,
        cfRay,
        hint: summarizeTaifexErrBody(rawTxt, resp.status),
        retryable: true,
        data: null,
      };
    }
    return { ok: true, status: resp.status, ms, ct, cfRay, hint: "", retryable: false, data };
  } catch (err) {
    const ms = Date.now() - t0;
    const isAbort = err?.name === "AbortError";
    return {
      ok: false,
      status: 0,
      ms,
      ct: "",
      cfRay: "",
      hint: isAbort ? `逾時(${Math.round(timeoutMs / 1000 * 10) / 10}s)` : String(err?.message || "例外").slice(0, 60),
      retryable: true,
      data: null,
    };
  } finally {
    clearTimeout(timer);
  }
}

async function fetchTaifexOpenApiDailyFallback(cache, ctx, numFn) {
  const diag = { ok: false, status: 0, cached: false, date: "", parsedCount: 0, error: "" };
  const reqKey = new Request(TAIFEX_OPENAPI_CACHE_KEY, { method: "GET" });
  if (cache) {
    try {
      const hit = await cache.match(reqKey);
      if (hit) {
        const cachedObj = await hit.json();
        if (cachedObj && cachedObj.ok && cachedObj.futures && Object.keys(cachedObj.futures).length > 0) {
          diag.ok = true;
          diag.status = 200;
          diag.cached = true;
          diag.date = cachedObj.date || "";
          diag.parsedCount = Object.keys(cachedObj.futures).length;
          return { futures: cachedObj.futures, txf: cachedObj.txf || null, date: cachedObj.date || "", diag };
        }
      }
    } catch (_) {}
  }

  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 5000);
  try {
    const resp = await fetch("https://openapi.taifex.com.tw/v1/DailyMarketReportFut", {
      method: "GET",
      signal: ctrl.signal,
      headers: {
        Accept: "application/json",
        "User-Agent": "Mozilla/5.0 (compatible; TW-Bollinger-Worker/1.0)",
      },
    });
    diag.status = resp.status;
    if (!resp.ok) {
      const txt = await resp.text().catch(() => "");
      diag.error = `HTTP ${resp.status} ${summarizeTaifexErrBody(txt, resp.status)}`;
      return { futures: {}, txf: null, date: "", diag };
    }
    const rows = await resp.json();
    if (!Array.isArray(rows) || !rows.length) {
      diag.error = "OpenAPI 回傳空陣列";
      return { futures: {}, txf: null, date: "", diag };
    }

    const outFut = {};
    let outTxf = null;
    let bestTxVol = -1;
    let futDate = "";

    for (const r of rows) {
      if (!r || typeof r !== "object") continue;
      const sess = String(r.TradingSession ?? r["交易時段"] ?? "").trim();
      if (sess && sess !== "一般") continue;
      const contract = String(r.Contract ?? r["契約"] ?? "").trim().toUpperCase();
      const monthStr = String(r["ContractMonth(Week)"] ?? r["到期月份(週別)"] ?? "").trim();
      if (!contract || !monthStr || monthStr.includes("/")) continue;

      const dStr = parseTaifexDate(r.Date ?? r["交易日期"] ?? "");
      if (dStr && dStr > futDate) futDate = dStr;

      const vol = Math.max(0, Math.round(numFn(r.Volume ?? r["成交量"])));
      const oi = Math.max(0, Math.round(numFn(r.OpenInterest ?? r["未沖銷契約數"] ?? r["未平倉契約數"])));
      const closeP = numFn(r.Last ?? r.Close ?? r["最後成交價"] ?? r["收盤價"]);
      const settleP = numFn(r.SettlementPrice ?? r["結算價"]);
      const p = closeP > 0 ? closeP : settleP;
      const chgRaw = numFn(r.Change ?? r["漲跌價"]);
      const pctRaw = numFn(r["Change%"] ?? r.ChangePercent ?? r["漲跌%"]);

      if (contract === "TX") {
        if (p > 0 && vol >= bestTxVol) {
          bestTxVol = vol;
          const prevP = (p - chgRaw) > 0 ? (p - chgRaw) : p;
          const chgPct = (pctRaw !== 0)
            ? pctRaw
            : (chgRaw !== 0 && prevP > 0 ? +((chgRaw / prevP) * 100).toFixed(2) : 0);
          outTxf = {
            sym: `TXF${monthStr}`,
            p,
            o: numFn(r.Open ?? r["開盤價"]) || p,
            h: numFn(r.High ?? r["最高價"]) || p,
            l: numFn(r.Low ?? r["最低價"]) || p,
            y: prevP,
            chg: chgRaw,
            chgPct,
            v: vol,
            t: "日報",
            isDailyFallback: true,
          };
        }
        continue;
      }

      if (!/^[A-Z]{2}F$/.test(contract) || NON_STF_ROOTS.has(contract)) continue;
      if (!outFut[contract]) {
        outFut[contract] = {
          p,
          o: numFn(r.Open ?? r["開盤價"]) || p,
          h: numFn(r.High ?? r["最高價"]) || p,
          l: numFn(r.Low ?? r["最低價"]) || p,
          y: (chgRaw !== 0 && p - chgRaw > 0) ? +(p - chgRaw).toFixed(2) : p,
          v: vol,
          oi,
          t: "日報",
          name: "",
          isDailyFallback: true,
          _nearVol: vol,
        };
      } else {
        outFut[contract].v += vol;
        outFut[contract].oi += oi;
        if (p > 0 && vol > outFut[contract]._nearVol) {
          outFut[contract].p = p;
          outFut[contract].o = numFn(r.Open ?? r["開盤價"]) || p;
          outFut[contract].h = numFn(r.High ?? r["最高價"]) || p;
          outFut[contract].l = numFn(r.Low ?? r["最低價"]) || p;
          outFut[contract].y = (chgRaw !== 0 && p - chgRaw > 0) ? +(p - chgRaw).toFixed(2) : p;
          outFut[contract]._nearVol = vol;
        }
      }
    }

    for (const k of Object.keys(outFut)) delete outFut[k]._nearVol;
    diag.parsedCount = Object.keys(outFut).length;
    diag.date = futDate;
    diag.ok = diag.parsedCount > 0;
    if (!diag.ok) diag.error = "OpenAPI 無符合個股期貨列";

    if (diag.ok && cache) {
      const cachePayload = new Response(
        JSON.stringify({ ok: true, date: futDate, futures: outFut, txf: outTxf }),
        { headers: { "Content-Type": "application/json", "Cache-Control": "public, max-age=600" } }
      );
      if (ctx && typeof ctx.waitUntil === "function") ctx.waitUntil(cache.put(reqKey, cachePayload));
      else await cache.put(reqKey, cachePayload);
    }
    return { futures: outFut, txf: outTxf, date: futDate, diag };
  } catch (err) {
    diag.error = err?.name === "AbortError" ? "OpenAPI 逾時(5s)" : String(err?.message || "OpenAPI 例外").slice(0, 60);
    return { futures: {}, txf: null, date: "", diag };
  } finally {
    clearTimeout(timer);
  }
}

async function fetchMarketSnapshot(tokens, wantFutures, env = {}, opts = {}) {
  const quotes = {};
  const futures = {};
  let txf = null;
  let latestDate = "";
  let latestTime = "";
  let source = "twse_mis";
  let futuresSource = "";
  let fugleCount = 0;
  const cache = opts.cache || caches.default;
  const focusSymbols = Array.isArray(opts.focusSymbols) ? opts.focusSymbols : [];
  const skipFugle = !!opts.skipFugle;
  const skipMis = !!opts.skipMis;
  const isDiag = !!opts.isDiag;
  const ctx = opts.ctx || null;
  const twTodayStr = getTwClockInfo().dateStr;
  const tradeStore = await loadLastTradeMap(cache, twTodayStr);
  let tradeStoreDirty = false;
  const misDiag = { ok: false, chunksTotal: 0, chunksOk: 0, quotesCount: 0, tradeCount: 0, pzCount: 0, cacheCount: 0, bookCount: 0, refCount: 0, error: "" };
  const futuresDiag = { ok: false, status: 0, rawCount: 0, parsedCount: 0, error: "", sampleRaw: [], attempts: [], probeCdf: null };
  const txfDiag = { ok: false, status: 0, rawCount: 0, error: "", attempts: [] };
  let openApiDiag = null;

  const num = (v) => {
    const n = parseFloat(String(v ?? "").replace(/,/g, ""));
    return Number.isFinite(n) ? n : 0;
  };

  // 1) 若設定 FUGLE_API_KEY：先確認是否已知快照端點 403，避免每次輪詢浪費請求
  const fugleKey = skipFugle ? "" : String(env?.FUGLE_API_KEY || "").trim();
  let needTwseFallback = true;
  let useHybridFugle = false;

  if (fugleKey) {
    const snapBlocked = await isSnapshotBlockedCached(cache);
    if (!snapBlocked) {
      const fg = await fetchFugleSnapshots(fugleKey);
      if (fg.ok) {
        source = "fugle";
        if (fg.latestDate) latestDate = fg.latestDate;
        if (fg.latestTime) latestTime = fg.latestTime;

        let matched = 0;
        for (const tok of tokens) {
          const key = (tok === "t00" || tok === "o00") ? tok : tok.slice(1);
          if (fg.quotes[key]) {
            quotes[key] = fg.quotes[key];
            matched++;
          }
        }
        fugleCount = matched;
        if (matched >= Math.min(5, tokens.length)) {
          needTwseFallback = false;
        }
      } else {
        const snapIs403 = Object.values(fg.errors || {}).some((e) => e && e.status === 403);
        if (snapIs403) {
          await setSnapshotBlockedCache(cache, true);
          useHybridFugle = true;
        }
      }
    } else {
      useHybridFugle = true;
    }
  }

  let fugleOverlayPromise = Promise.resolve({ overlay: {}, latestDate: "", latestTime: "", count: 0 });
  if (useHybridFugle && fugleKey && !(await isFugleRateLimited(cache))) {
    const cap = getFugleHybridCap(env);
    const prioSyms = buildFuglePriorityList(tokens, focusSymbols, cap);
    if (prioSyms.length > 0) {
      fugleOverlayPromise = fetchFuglePriorityQuotes(fugleKey, prioSyms, cache, num);
    }
  }

  // 2) 免費證交所／櫃買 MIS 端點（v8.1: 60 檔一批減少併發次數 ＋ 3.5s 逾時防單批拖慢）
  async function fetchTwseMis() {
    if (skipMis || !needTwseFallback || !tokens.length) return;
    const exList = tokens.map((tok) =>
      tok.startsWith("o") ? `otc_${tok.slice(1)}.tw` : `tse_${tok.slice(1)}.tw`
    );
    const chunks = [];
    for (let i = 0; i < exList.length; i += 60) {
      chunks.push(exList.slice(i, i + 60));
    }
    misDiag.chunksTotal = chunks.length;
    const chunkErrs = [];

    await Promise.all(
      chunks.map(async (group, idx) => {
        const ctrl = new AbortController();
        const timer = setTimeout(() => ctrl.abort(), 3500);
        try {
          const apiUrl = `https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch=${encodeURIComponent(
            group.join("|")
          )}&json=1&delay=0&_=${Date.now()}_${idx}`;

          const resp = await fetch(apiUrl, {
            signal: ctrl.signal,
            headers: {
              "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
              Referer: "https://mis.twse.com.tw/stock/fibest.jsp",
              Accept: "application/json, text/plain, */*",
            },
          });
          if (!resp.ok) {
            chunkErrs.push(`MIS#${idx + 1} HTTP ${resp.status}`);
            return;
          }
          const txt = await resp.text();
          let data;
          try {
            data = JSON.parse(txt);
          } catch (_) {
            chunkErrs.push(`MIS#${idx + 1} 非JSON(疑遭攔截/限流)`);
            return;
          }
          const arr = Array.isArray(data?.msgArray) ? data.msgArray : [];
          if (arr.length > 0) misDiag.chunksOk++;

          for (const item of arr) {
            const code = String(item.c || "").trim();
            if (!code || quotes[code]) continue;

            const y = num(item.y);
            const z = num(item.z);
            const pz = num(item.pz);
            const bid = firstBookPx(item.b, num);
            const ask = firstBookPx(item.a, num);
            const rawD = String(item.d || "").trim();
            const d =
              rawD.length === 8
                ? `${rawD.slice(0, 4)}-${rawD.slice(4, 6)}-${rawD.slice(6, 8)}`
                : "";
            const isTodayQuote = !d || d === twTodayStr;
            const cachedPx = isTodayQuote ? num(tradeStore.map[code]) : 0;
            const isW = isWarrantCodeJs(code);

            let p = 0;
            let ps = "r";
            if (z > 0) {
              p = z; ps = "t"; misDiag.tradeCount++;
              if (isTodayQuote && tradeStore.map[code] !== z) {
                tradeStore.map[code] = z; tradeStoreDirty = true;
              }
            } else if (pz > 0) {
              p = pz; ps = "p"; misDiag.pzCount++;
            } else if (
              cachedPx > 0 &&
              (bid === 0 || cachedPx >= bid) &&
              (ask === 0 || cachedPx <= ask)
            ) {
              p = cachedPx; ps = "c"; misDiag.cacheCount++;
            } else if (bid > 0 && ask === 0) {
              p = bid; ps = "b"; misDiag.bookCount++;
            } else if (ask > 0 && bid === 0) {
              p = ask; ps = "b"; misDiag.bookCount++;
            } else if (bid > 0 && ask > 0) {
              p = (ask - bid) / bid <= 0.05 ? roundTwTick((bid + ask) / 2, isW) : bid;
              ps = "b"; misDiag.bookCount++;
            } else if (cachedPx > 0) {
              p = cachedPx; ps = "c"; misDiag.cacheCount++;
            } else if (y > 0) {
              p = y; ps = "r"; misDiag.refCount++;
            }
            if (!(p > 0)) continue;

            const o = num(item.o) || p;
            const h = num(item.h) || p;
            const l = num(item.l) || p;
            const v = Math.max(0, Math.round(num(item.v)));
            const t = String(item.t || "").trim();

            if (d && d > latestDate) latestDate = d;
            if (t && t > latestTime) latestTime = t;

            const u = num(item.u);
            const wPx = num(item.w);
            const qObj = { p, o, h, l, y, v, t, ps };
            if (bid > 0) qObj.bid = bid;
            if (ask > 0) qObj.ask = ask;
            if (u > 0) qObj.u = u;
            if (wPx > 0) qObj.w = wPx;
            quotes[code] = qObj;
            misDiag.quotesCount++;
          }
        } catch (err) {
          chunkErrs.push(err?.name === "AbortError" ? `MIS#${idx + 1} 逾時(3.5s)` : `MIS#${idx + 1} ${String(err?.message || "例外").slice(0, 40)}`);
        } finally {
          clearTimeout(timer);
        }
      })
    );
    misDiag.ok = misDiag.quotesCount > 0;
    if (!misDiag.ok) {
      misDiag.error = chunkErrs.length ? chunkErrs.slice(0, 2).join(" / ") : "TWSE MIS 回傳空陣列(msgArray=[])";
    } else if (chunkErrs.length) {
      misDiag.error = chunkErrs.slice(0, 2).join(" / ");
    }
  }

  // 3) 期交所個股期貨 (STF) ＋ 台指期 (TXF)（v8.1: 新增 10 分鐘 MIS 520 熔斷快取，避免每次輪詢白白重試 4 次拖慢 2~3 秒）
  function parseTaifexStfQuoteList(qList) {
    for (const q of qList) {
      const sym = String(q.SymbolID || q.SpotID || "").trim().toUpperCase();
      if (!sym || sym.includes("/")) continue;
      const m = sym.match(/^([A-Z]{2}F)/);
      if (!m) continue;
      const root3 = m[1];

      const lastP = num(q.CLastPrice);
      const refP = num(q.CRefPrice);
      const p = lastP > 0 ? lastP : refP;
      const vol = Math.max(0, Math.round(num(q.CTotalVolume)));
      const oi = Math.max(0, Math.round(num(q.COpenInterest)));
      const dispName = String(q.DispCName || "").trim();
      const t = String(q.CTime || "").trim();

      if (!futures[root3]) {
        futures[root3] = {
          p,
          o: num(q.COpenPrice) || p,
          h: num(q.CHighPrice) || p,
          l: num(q.CLowPrice) || p,
          y: refP || p,
          v: vol,
          oi,
          t,
          name: dispName,
          _nearVol: vol,
        };
      } else {
        futures[root3].v += vol;
        futures[root3].oi += oi;
        if (p > 0 && vol > futures[root3]._nearVol) {
          futures[root3].p = p;
          futures[root3].o = num(q.COpenPrice) || p;
          futures[root3].h = num(q.CHighPrice) || p;
          futures[root3].l = num(q.CLowPrice) || p;
          futures[root3].y = refP || p;
          futures[root3]._nearVol = vol;
          if (dispName) futures[root3].name = dispName;
        }
      }
    }
    for (const k of Object.keys(futures)) {
      delete futures[k]._nearVol;
    }
  }

  async function fetchTaifexAll() {
    if (!wantFutures) return;

    // v8.1 熔斷加速：非診斷模式下若已知 mis.taifex.com.tw 近期回 520/封鎖，直接毫秒級改讀 OpenAPI 快取（省下 2~3 秒）
    const misBlocked = !isDiag && (await isTaifexMisBlocked(cache));
    if (!misBlocked) {
      const stfPayload = {
        MarketType: "0",
        SymbolType: "F",
        KindID: "1",
        CID: "STF",
        ExpireMonth: "",
        RowSize: "全部",
        PageNo: "",
        SortColumn: "",
        AscDesc: "A",
      };
      const stfPlans = [
        { label: "STF#1", referer: "https://mis.taifex.com.tw/futures/RegularSession/EquityFutures", timeout: 3500 },
        { label: "STF#2", referer: "https://mis.taifex.com.tw/futures/", timeout: 3500 },
      ];

      for (let i = 0; i < stfPlans.length; i++) {
        if (i > 0) await sleepMs(180);
        const plan = stfPlans[i];
        const res = await postTaifexQuoteList(stfPayload, plan.referer, plan.timeout);
        futuresDiag.status = res.status;
        futuresDiag.attempts.push({
          label: plan.label,
          status: res.status,
          ms: res.ms,
          ct: res.ct,
          cfRay: res.cfRay,
          hint: res.hint,
        });
        if (!res.ok) {
          futuresDiag.error = `TAIFEX STF HTTP ${res.status || "ERR"}${res.hint ? ` (${res.hint})` : ""}`;
          if (!res.retryable) break;
          continue;
        }
        const qList = Array.isArray(res.data?.RtData?.QuoteList) ? res.data.RtData.QuoteList : [];
        futuresDiag.rawCount = qList.length;
        if (qList.length === 0) {
          futuresDiag.error = String(res.data?.RtMsg || "TAIFEX STF QuoteList 為空").slice(0, 80);
          break;
        }
        futuresDiag.sampleRaw = qList.slice(0, 3).map((q) => String(q.SymbolID || q.SpotID || "").trim());
        parseTaifexStfQuoteList(qList);
        futuresDiag.parsedCount = Object.keys(futures).length;
        futuresDiag.ok = futuresDiag.parsedCount > 0;
        if (futuresDiag.ok) {
          futuresSource = "taifex_mis";
          futuresDiag.error = "";
          await setTaifexMisBlocked(cache, false);
        } else if (!futuresDiag.error) {
          futuresDiag.error = "有回傳資料但無符合 ^[A-Z]{2}F 格式之契約";
        }
        break;
      }

      // 若 STF 已成功（或正在診斷模式），才去抓 TXF；STF 被 520 封鎖時直接熔斷跳過 TXF 重試，省掉額外 2 秒！
      if (futuresDiag.ok || isDiag) {
        await sleepMs(100);
        const txfPayload = {
          MarketType: "0",
          SymbolType: "F",
          KindID: "1",
          CID: "TXF",
          ExpireMonth: "",
          RowSize: "全部",
          PageNo: "",
          SortColumn: "",
          AscDesc: "A",
        };
        const txfPlans = [
          { label: "TXF#1", referer: "https://mis.taifex.com.tw/futures/RegularSession/IndexFutures", timeout: 3000 },
          { label: "TXF#2", referer: "https://mis.taifex.com.tw/futures/", timeout: 3000 },
        ];
        for (let i = 0; i < txfPlans.length; i++) {
          if (i > 0) await sleepMs(180);
          const plan = txfPlans[i];
          const res = await postTaifexQuoteList(txfPayload, plan.referer, plan.timeout);
          txfDiag.status = res.status;
          txfDiag.attempts.push({ label: plan.label, status: res.status, ms: res.ms, hint: res.hint });
          if (!res.ok) {
            txfDiag.error = `TAIFEX TXF HTTP ${res.status || "ERR"}${res.hint ? ` (${res.hint})` : ""}`;
            if (!res.retryable) break;
            continue;
          }
          const qList = Array.isArray(res.data?.RtData?.QuoteList) ? res.data.RtData.QuoteList : [];
          txfDiag.rawCount = qList.length;
          let bestVol = -1;
          for (const q of qList) {
            const sym = String(q.SymbolID || "").trim().toUpperCase();
            if (!sym || sym.includes("/") || !sym.startsWith("TXF")) continue;
            const lastP = num(q.CLastPrice);
            const refP = num(q.CRefPrice);
            const p = lastP > 0 ? lastP : refP;
            const vol = Math.max(0, Math.round(num(q.CTotalVolume)));
            if (p > 0 && vol >= bestVol) {
              bestVol = vol;
              const chg = refP > 0 ? +(p - refP).toFixed(2) : num(q.CDiff);
              const chgPct = refP > 0 ? +(((p / refP) - 1) * 100).toFixed(2) : num(q.CDiffRate);
              txf = {
                sym,
                p,
                o: num(q.COpenPrice) || p,
                h: num(q.CHighPrice) || p,
                l: num(q.CLowPrice) || p,
                y: refP || p,
                chg,
                chgPct,
                v: vol,
                t: String(q.CTime || "").trim(),
              };
            }
          }
          txfDiag.ok = !!txf;
          if (txfDiag.ok) txfDiag.error = "";
          else if (!txfDiag.error) txfDiag.error = "TAIFEX TXF 未回傳有效近月報價";
          break;
        }
      } else {
        // STF 遭 520 / WAF / 逾時 -> 啟用 10 分鐘熔斷快取
        await setTaifexMisBlocked(cache, true, 600);
      }

      if (isDiag && !futuresDiag.ok) {
        const probe = await postTaifexQuoteList(
          { MarketType: "0", SymbolType: "F", KindID: "1", CID: "CDF", ExpireMonth: "", RowSize: "10", PageNo: "1", SortColumn: "", AscDesc: "A" },
          "https://mis.taifex.com.tw/futures/",
          3000
        );
        futuresDiag.probeCdf = {
          ok: probe.ok && Array.isArray(probe.data?.RtData?.QuoteList) && probe.data.RtData.QuoteList.length > 0,
          status: probe.status,
          ms: probe.ms,
          hint: probe.hint,
          rawCount: Array.isArray(probe.data?.RtData?.QuoteList) ? probe.data.RtData.QuoteList.length : 0,
        };
      }
    } else {
      futuresDiag.error = "TAIFEX MIS 熔斷快取生效中（跳過重試，直讀 OpenAPI 加速）";
    }

    if (!futuresDiag.ok) {
      const oa = await fetchTaifexOpenApiDailyFallback(cache, ctx, num);
      openApiDiag = oa.diag;
      if (oa.diag.ok) {
        Object.assign(futures, oa.futures);
        futuresSource = "taifex_openapi_daily";
        if (!txf && oa.txf) txf = oa.txf;
        if (!latestDate && oa.date) latestDate = oa.date;
      }
    }
  }

  const [, , fgRes] = await Promise.all([
    fetchTwseMis(),
    fetchTaifexAll(),
    fugleOverlayPromise,
  ]);

  if (fgRes && fgRes.count > 0) {
    for (const [k, fq] of Object.entries(fgRes.overlay)) {
      if (fq.ps === "t" && fq.p > 0 && (!fq.d || fq.d === twTodayStr) && tradeStore.map[k] !== fq.p) {
        tradeStore.map[k] = fq.p; tradeStoreDirty = true;
      }
      const prev = quotes[k];
      if (!prev) {
        quotes[k] = fq;
      } else {
        const fqIsReal = fq.ps && fq.ps !== "r";
        const prevIsReal = prev.ps && prev.ps !== "r";
        let useFgPx = fq.p > 0 && (fqIsReal || !prevIsReal);
        if (fq.ps === "b" && prev.ps === "t" && fq.bid > 0 && fq.ask > 0 && prev.p >= fq.bid && prev.p <= fq.ask) {
          useFgPx = false;
        }
        const mergedBid = fq.bid > 0 ? fq.bid : prev.bid;
        const mergedAsk = fq.ask > 0 ? fq.ask : prev.ask;
        const merged = {
          p: useFgPx ? fq.p : prev.p,
          ps: useFgPx ? (fq.ps || "t") : (prev.ps || "r"),
          o: fq.o > 0 ? fq.o : prev.o,
          h: Math.max(fq.h > 0 ? fq.h : 0, prev.h > 0 ? prev.h : 0) || (useFgPx ? fq.p : prev.p),
          l: (fq.l > 0 && prev.l > 0) ? Math.min(fq.l, prev.l) : (fq.l > 0 ? fq.l : prev.l),
          y: fq.y > 0 ? fq.y : prev.y,
          v: fq.v > 0 ? Math.max(fq.v, prev.v || 0) : prev.v,
          t: fq.t || prev.t,
        };
        const mergedU = fq.u > 0 ? fq.u : prev.u;
        const mergedW = fq.w > 0 ? fq.w : prev.w;
        if (mergedBid > 0) merged.bid = mergedBid;
        if (mergedAsk > 0) merged.ask = mergedAsk;
        if (mergedU > 0) merged.u = mergedU;
        if (mergedW > 0) merged.w = mergedW;
        quotes[k] = merged;
      }
    }
    if (fgRes.latestDate && fgRes.latestDate > latestDate) latestDate = fgRes.latestDate;
    if (fgRes.latestTime && fgRes.latestTime > latestTime) latestTime = fgRes.latestTime;
    source = "fugle_hybrid";
    fugleCount = fgRes.count;
  }

  if (tradeStoreDirty) {
    if (ctx && typeof ctx.waitUntil === "function") {
      ctx.waitUntil(saveLastTradeMap(cache, tradeStore));
    } else {
      await saveLastTradeMap(cache, tradeStore);
    }
  }

  if (!latestDate || !latestTime) {
    const nowTw = new Date(Date.now() + 8 * 3600 * 1000);
    if (!latestDate) latestDate = nowTw.toISOString().slice(0, 10);
    if (!latestTime) latestTime = nowTw.toISOString().slice(11, 19);
  }

  return { quotes, futures, txf, source, fugleCount, futuresSource, misDiag, futuresDiag, txfDiag, openApiDiag, latestDate, latestTime };
}

async function callGeminiFundamental(apiKey, promptText, enableSearch = true, env = {}) {
  const prefModel = String(env?.GEMINI_MODEL || "gemini-3.5-flash-lite").trim();
  const baseModels = Array.from(new Set([prefModel, "gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-4-hydrogen", "gemini-3.1-flash-lite", "gemini-2.5-flash-lite"].filter(Boolean)));
  let lastErr = "Gemini API 呼叫失敗";

  const tryModel = async (model, allowSearch) => {
    const isLiteOrGemma = /lite|gemma/i.test(model);
    const attempts = (allowSearch && !isLiteOrGemma) ? [true, false] : [false];
    for (const useSearch of attempts) {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 22000);
      try {
        const body = {
          contents: [{ role: "user", parts: [{ text: promptText }] }],
          generationConfig: { temperature: 0.35, maxOutputTokens: 1200 },
        };
        if (useSearch) body.tools = [{ google_search: {} }];
        const resp = await fetch(
          `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent`,
          {
            method: "POST",
            signal: ctrl.signal,
            headers: {
              "Content-Type": "application/json",
              "x-goog-api-key": apiKey,
            },
            body: JSON.stringify(body),
          }
        );
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          const msg = data?.error?.message || `HTTP ${resp.status}`;
          lastErr = `${model}: ${msg}`;
          if (resp.status === 404 || /no longer available|not found/i.test(msg)) break;
          continue;
        }
        const parts = data?.candidates?.[0]?.content?.parts || [];
        const text = parts.map((p) => p?.text || "").join("").trim();
        if (text) return { ok: true, model, grounded: useSearch, text };
        lastErr = `${model}: 回傳內容為空`;
      } catch (err) {
        lastErr = err?.message || "Gemini 請求逾時";
      } finally {
        clearTimeout(timer);
      }
    }
    return null;
  };

  for (const model of baseModels) {
    const hit = await tryModel(model, enableSearch);
    if (hit) return hit;
  }

  try {
    const mr = await fetch("https://generativelanguage.googleapis.com/v1beta/models", {
      headers: { "x-goog-api-key": apiKey },
    });
    if (mr.ok) {
      const mj = await mr.json().catch(() => ({}));
      const avail = (Array.isArray(mj?.models) ? mj.models : [])
        .filter((x) => Array.isArray(x.supportedGenerationMethods) && x.supportedGenerationMethods.includes("generateContent"))
        .map((x) => String(x.name || "").replace(/^models\//, ""))
        .filter((n) => /(gemini.*(flash|hydrogen)|gemma)/i.test(n) && !/tts|image|audio|embedding|live/i.test(n) && !baseModels.includes(n))
        .reverse();
      for (const m of avail.slice(0, 3)) {
        const hit = await tryModel(m, false);
        if (hit) return hit;
      }
    }
  } catch (_) {}

  return { ok: false, error: lastErr };
}

