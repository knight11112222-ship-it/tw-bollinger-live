#!/usr/bin/env python3
"""
群益 API（SKCOM.dll）毫秒級即時行情橋接服務（v9.8：100檔額度最佳化 ＋ 全池160檔台灣本機補齊）
============================================================================================
- 嚴格遵守群益 SKQuoteLib_RequestStocks 一般用戶「單頁最多 100 檔」官方上限：
  將單頁 96 檔黃金名額保留給 TSEA（加權）、OTCA（櫃買）、TX00（台指期近月）＋ 前 93 檔核心/畫面個股，
  毫秒級逐筆推播零漏單！
- 同時由台灣本機 IP 背景每 6 秒補齊全池 160 檔 TWSE/TPEx MIS 報價（無海外雲端 WAF 攔截），
  並由群益 SKCOM 毫秒級報價覆蓋優先，達成「160/160 檔個股 100% 全部對上盤中即時價」！
- 僅載入 SKCenterLib / SKReplyLib / SKQuoteLib（完全不載入下單元件 SKOrderLib，零誤觸風險）。
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, urlparse

TW_TZ = timezone(timedelta(hours=8))
BASE_DIR = Path(__file__).resolve().parent
LOG_FILE = BASE_DIR / "bridge.log"
_LOG_LOCK = threading.Lock()

# 群益 SKQuoteLib 國內指數代碼對照
CAPITAL_TO_WEB_INDEX = {
    "TSEA": "t00",  # 加權指數
    "OTCA": "o00",  # 櫃買指數
}
WEB_TO_CAPITAL_INDEX = {v: k for k, v in CAPITAL_TO_WEB_INDEX.items()}

# 群益 SKQuoteLib_RequestStocks 一般帳號單頁上限為 100 檔，保留 96 檔安全值
SKCOM_SINGLE_PAGE_MAX = 96


def tw_now() -> datetime:
    return datetime.now(TW_TZ)


def log(msg: str) -> None:
    """安全日誌：同時支援有視窗 python.exe 與無黑框 pythonw.exe（不會因 stdout=None 崩潰）"""
    ts = tw_now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    with _LOG_LOCK:
        try:
            if LOG_FILE.exists() and LOG_FILE.stat().st_size > 1_000_000:
                LOG_FILE.write_text("", encoding="utf-8")
            with LOG_FILE.open("a", encoding="utf-8") as fp:
                fp.write(line + "\n")
        except Exception:
            pass
        if sys.stdout is not None:
            try:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
            except Exception:
                pass


def load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def _parse_float(v: Any) -> float:
    try:
        s = str(v or "").replace(",", "").strip()
        if not s or s == "-":
            return 0.0
        n = float(s)
        return n if n == n else 0.0
    except Exception:
        return 0.0


def _first_book_px(raw: Any) -> float:
    s = str(raw or "").strip()
    if not s or s == "-":
        return 0.0
    for part in s.split("_"):
        n = _parse_float(part)
        if n > 0:
            return n
    return 0.0


class QuoteStore:
    """執行緒安全的記憶體報價快取（群益 SKCOM 毫秒級優先 ＋ 台灣本機 MIS 全池 160 檔補齊）"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.quotes: Dict[str, Dict[str, Any]] = {}
        self.quote_sources: Dict[str, str] = {}  # key -> "skcom" | "mis"
        self.quote_ts: Dict[str, float] = {}     # key -> epoch sec
        self.futures: Dict[str, Dict[str, Any]] = {}
        self.txf: Optional[Dict[str, Any]] = None
        self.latest_date: str = tw_now().strftime("%Y-%m-%d")
        self.latest_time: str = ""
        self.connected: bool = False
        self.stocks_ready: bool = False
        self.last_status: str = "啟動中..."
        self.tunnel_url: str = ""
        self.subscribed_symbols: Set[str] = set()
        self.all_pool_tokens: List[str] = []     # e.g. ["t00", "o00", "t2330", "o3105", ...]
        self.tick_events: int = 0
        self.mis_count: int = 0
        self.skcom_count: int = 0
        self.started_at: float = time.time()

    def register_pool_tokens(self, tokens: List[str]) -> None:
        with self._lock:
            seen = set(self.all_pool_tokens)
            for tok in tokens:
                if tok and tok not in seen and re.match(r"^[to]\d{2,6}[A-Za-z]?$", tok):
                    seen.add(tok)
                    self.all_pool_tokens.append(tok)

    def update_from_mis(self, key: str, item: Dict[str, Any], dt_str: str, tm_str: str) -> None:
        """由台灣本機 IP 的 TWSE/TPEx MIS 補齊全池報價；若群益 SKCOM 剛在 12 秒內更新過則不覆蓋"""
        now = time.time()
        with self._lock:
            prev_src = self.quote_sources.get(key)
            prev_ts = self.quote_ts.get(key, 0.0)
            if prev_src == "skcom" and (now - prev_ts) < 12.0:
                return
            self.quotes[key] = item
            self.quote_sources[key] = "mis"
            self.quote_ts[key] = now
            if dt_str and dt_str >= self.latest_date:
                self.latest_date = dt_str
            if tm_str and tm_str > self.latest_time:
                self.latest_time = tm_str

    def update_from_skstock(
        self,
        stock_no: str,
        stock_name: str,
        decimal_digits: int,
        close_raw: int,
        open_raw: int,
        high_raw: int,
        low_raw: int,
        ref_raw: int,
        up_raw: int,
        down_raw: int,
        bid_raw: int,
        ask_raw: int,
        total_qty: int,
        time_str: Optional[str] = None,
    ) -> None:
        code = str(stock_no or "").strip().upper()
        if not code:
            return
        scale = float(10 ** max(0, int(decimal_digits or 0)))
        if scale <= 0:
            scale = 1.0

        def px(v: int) -> float:
            n = float(v or 0) / scale
            return round(n, 4) if n > 0 else 0.0

        y = px(ref_raw)
        c = px(close_raw)
        bid = px(bid_raw)
        ask = px(ask_raw)
        if c > 0:
            p, ps = c, "t"
        elif bid > 0 and ask > 0:
            p, ps = round((bid + ask) / 2.0, 4), "b"
        elif y > 0:
            p, ps = y, "r"
        else:
            return

        o = px(open_raw) or p
        h = px(high_raw) or p
        l = px(low_raw) or p
        u = px(up_raw)
        w = px(down_raw)
        v = max(0, int(total_qty or 0))
        t_str = time_str or tw_now().strftime("%H:%M:%S")
        d_str = tw_now().strftime("%Y-%m-%d")
        now = time.time()

        with self._lock:
            self.latest_date = d_str
            self.latest_time = t_str
            self.tick_events += 1

            # 1) 台指期近月 TX00 -> txf
            if code == "TX00":
                chg = round(p - y, 2) if y > 0 else 0.0
                chg_pct = round(((p / y) - 1.0) * 100.0, 2) if y > 0 else 0.0
                self.txf = {
                    "code": "TX00",
                    "name": stock_name or "台指期近月",
                    "p": p,
                    "o": o,
                    "h": h,
                    "l": l,
                    "y": y,
                    "v": v,
                    "chg": chg,
                    "chgPct": chg_pct,
                    "t": t_str,
                    "isDailyFallback": False,
                }
                return

            # 2) 個股期貨近月（例如 CDF00 -> CDF）
            if len(code) == 5 and code.endswith("00") and code[:3].isalpha():
                stf_code = code[:3]
                self.futures[stf_code] = {
                    "code": stf_code,
                    "name": stock_name or stf_code,
                    "p": p,
                    "o": o,
                    "h": h,
                    "l": l,
                    "y": y,
                    "v": v,
                    "oi": 0,
                    "t": t_str,
                    "isDailyFallback": False,
                }
                return

            # 3) 大盤指數（TSEA -> t00, OTCA -> o00）或台股個股
            out_key = CAPITAL_TO_WEB_INDEX.get(code, code)
            item: Dict[str, Any] = {
                "p": p,
                "o": o,
                "h": h,
                "l": l,
                "y": y,
                "v": v,
                "t": t_str,
                "ps": ps,
            }
            if bid > 0:
                item["bid"] = bid
            if ask > 0:
                item["ask"] = ask
            if u > 0:
                item["u"] = u
            if w > 0:
                item["w"] = w
            self.quotes[out_key] = item
            self.quote_sources[out_key] = "skcom"
            self.quote_ts[out_key] = now
            self.skcom_count = sum(1 for s in self.quote_sources.values() if s == "skcom")

    def build_snapshot_response(
        self, req_tokens: List[str], want_futures: bool
    ) -> Dict[str, Any]:
        req_keys: List[str] = []
        self.register_pool_tokens(req_tokens)

        for tok in req_tokens:
            if tok in ("t00", "o00"):
                req_keys.append(tok)
            elif len(tok) >= 2 and tok[0] in ("t", "o"):
                req_keys.append(tok[1:].upper())
            else:
                req_keys.append(tok.upper())

        with self._lock:
            if req_keys:
                out_quotes = {k: self.quotes[k] for k in req_keys if k in self.quotes}
            else:
                out_quotes = dict(self.quotes)

            out_futures = dict(self.futures) if want_futures else {}
            out_txf = dict(self.txf) if (want_futures and self.txf) else None
            sk_live = sum(1 for k in out_quotes if self.quote_sources.get(k) == "skcom")
            return {
                "ok": len(out_quotes) > 0 or len(out_futures) > 0 or out_txf is not None,
                "source": "capital_skcom",
                "fugleCount": sk_live,
                "date": self.latest_date or tw_now().strftime("%Y-%m-%d"),
                "time": self.latest_time or tw_now().strftime("%H:%M:%S"),
                "count": len(out_quotes),
                "futuresCount": len(out_futures),
                "futuresSource": "taifex_mis" if out_futures else "",
                "misDiag": {
                    "ok": True,
                    "quotesCount": len(out_quotes),
                    "tradeCount": sum(1 for q in out_quotes.values() if q.get("ps") == "t"),
                    "bookCount": sum(1 for q in out_quotes.values() if q.get("ps") == "b"),
                    "refCount": sum(1 for q in out_quotes.values() if q.get("ps") == "r"),
                    "cacheCount": 0,
                    "pzCount": 0,
                    "error": "",
                },
                "quotes": out_quotes,
                "futures": out_futures,
                "txf": out_txf,
            }

    def build_health_response(self) -> Dict[str, Any]:
        with self._lock:
            q_taiex = self.quotes.get("t00")
            q_tsmc = self.quotes.get("2330")
            txf_px = self.txf["p"] if self.txf else None
            uptime_sec = int(time.time() - self.started_at)
            sk_n = sum(1 for s in self.quote_sources.values() if s == "skcom")
            mis_n = sum(1 for s in self.quote_sources.values() if s == "mis")
            ready = len(self.quotes) > 0
            if ready:
                tsmc_part = f" · 台積電 {q_tsmc['p']}" if q_tsmc else ""
                txf_part = f" · 台指期 {int(round(txf_px))}" if txf_px else ""
                msg = (
                    f"⚡ 群益＋全池即時連線正常（共 {len(self.quotes)} 檔：群益毫秒 {sk_n} ＋ 本機MIS {mis_n}"
                    f" · 股期 {len(self.futures)} 組{tsmc_part}{txf_part}）"
                )
            else:
                msg = f"群益橋接程式啟動中，狀態：{self.last_status}（已訂閱 {len(self.subscribed_symbols)} 檔）"
            return {
                "ok": self.connected or ready,
                "ready": ready,
                "source": "capital_skcom",
                "status": self.last_status,
                "tunnelUrl": self.tunnel_url,
                "uptimeSec": uptime_sec,
                "subscribedCount": len(self.subscribed_symbols),
                "quoteCount": len(self.quotes),
                "skcomCount": sk_n,
                "misCount": mis_n,
                "futuresCount": len(self.futures),
                "tickEvents": self.tick_events,
                "date": self.latest_date,
                "time": self.latest_time,
                "sample": {
                    "taiex": q_taiex["p"] if q_taiex else None,
                    "tsmc2330": q_tsmc["p"] if q_tsmc else None,
                    "txf": txf_px,
                },
                "message": msg,
            }


def fetch_initial_pool_from_data_json(data_json_url: str) -> Tuple[List[str], List[str]]:
    """
    回傳 (skcom_single_page_syms <= 96, all_mis_tokens)
    - skcom_single_page_syms：嚴格 ≤ 96 檔，保留給 TSEA / OTCA / TX00 + 前 93 檔核心高量個股（零權證浪費額度！）
    - all_mis_tokens：全池 160 檔個股 + 主力權證，由台灣本機 IP 每 6 秒全數補齊！
    """
    skcom_syms: List[str] = ["TSEA", "OTCA", "TX00"]
    skcom_seen: Set[str] = set(skcom_syms)
    mis_tokens: List[str] = ["t00", "o00"]
    mis_seen: Set[str] = set(mis_tokens)

    def add_sk(s: str) -> None:
        c = str(s or "").strip().upper()
        if c and c not in skcom_seen and len(skcom_syms) < SKCOM_SINGLE_PAGE_MAX:
            skcom_seen.add(c)
            skcom_syms.append(c)

    def add_mis(tok: str) -> None:
        if tok and tok not in mis_seen:
            mis_seen.add(tok)
            mis_tokens.append(tok)

    if not data_json_url:
        for s in ["2330", "2454", "2317", "0050"]:
            add_sk(s)
            add_mis("t" + s)
        return skcom_syms, mis_tokens

    try:
        req = urllib.request.Request(
            data_json_url,
            headers={"User-Agent": "TW-Bollinger-CapitalBridge/1.0"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        stocks = payload.get("stocks") or []
        # 1) 全池 160 檔個股優先放進 SKCOM 單頁 96 檔（依成交值/排序前 93 檔）＋ 全部放進 MIS 全池
        for s in stocks:
            sid = str(s.get("id") or "").strip().upper()
            if not sid:
                continue
            mkt = str(s.get("market") or "twse").lower()
            pfx = "o" if mkt == "tpex" else "t"
            add_mis(pfx + sid)
            add_sk(sid)
        # 2) 主力權證放進 MIS 全池（不佔 SKCOM 寶貴 100 檔額度）
        w_cnt = 0
        for s in stocks:
            if w_cnt >= 60:
                break
            mkt = str(s.get("market") or "twse").lower()
            pfx = "o" if mkt == "tpex" else "t"
            w = s.get("warrant") or {}
            if (w.get("totalWan") or 0) >= 80:
                for c in (w.get("topContracts") or [])[:2]:
                    if isinstance(c, list) and c and w_cnt < 60:
                        wc = str(c[0]).strip().upper()
                        if wc:
                            add_mis(pfx + wc)
                            w_cnt += 1
        log(
            f"[Bridge] 預載完成：SKCOM 毫秒核心 {len(skcom_syms)} 檔（嚴守 100 檔上限）"
            f" ＋ 台灣本機 MIS 全池 {len(mis_tokens)} 檔（含全 160 股與權證）"
        )
    except Exception as exc:
        log(f"[Bridge] 讀取 data.json 略過：{exc}")
    return skcom_syms, mis_tokens


def _make_ssl_ctx() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    return ctx


def run_local_mis_and_taifex_poller(store: QuoteStore, stop_event: threading.Event) -> None:
    """
    台灣本機 IP 補齊執行緒（每 6 秒補全池 160 檔 TWSE/TPEx MIS ＋ 每 15 秒補全市場 TAIFEX 個股期貨）
    讓 160/160 檔個股與全部個股期貨 100% 全部對上盤中即時價，且群益核心 96 檔仍由 SKCOM 毫秒覆蓋！
    """
    ssl_ctx = _make_ssl_ctx()
    loop_idx = 0
    while not stop_event.is_set():
        loop_idx += 1
        try:
            with store._lock:
                tokens = list(store.all_pool_tokens)
            if tokens:
                ex_list = [
                    f"otc_{tok[1:]}.tw" if tok.startswith("o") else f"tse_{tok[1:]}.tw"
                    for tok in tokens
                ]
                mis_ok = 0
                for i in range(0, len(ex_list), 60):
                    if stop_event.is_set():
                        break
                    chunk = ex_list[i : i + 60]
                    url = f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch={'|'.join(chunk)}&json=1&delay=0&_={int(time.time()*1000)}"
                    req = urllib.request.Request(
                        url,
                        headers={
                            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                            "Referer": "https://mis.twse.com.tw/stock/fibest.jsp",
                            "Accept": "application/json",
                        },
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5, context=ssl_ctx) as resp:
                            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
                        rows = payload.get("msgArray") or []
                        for r in rows:
                            c_code = str(r.get("c") or "").strip().upper()
                            ex = str(r.get("ex") or "tse").lower()
                            if not c_code:
                                continue
                            out_key = "t00" if c_code == "T00" else ("o00" if c_code == "O00" else c_code)
                            if c_code == "t00" or (c_code == "00" and ex == "tse"):
                                out_key = "t00"
                            elif c_code == "o00" or (c_code == "00" and ex == "otc"):
                                out_key = "o00"

                            y = _parse_float(r.get("y"))
                            z = _parse_float(r.get("z"))
                            pz = _parse_float(r.get("pz"))
                            bid = _first_book_px(r.get("b"))
                            ask = _first_book_px(r.get("a"))
                            if z > 0:
                                p, ps = z, "t"
                            elif pz > 0:
                                p, ps = pz, "t"
                            elif bid > 0 and ask > 0:
                                p, ps = round((bid + ask) / 2.0, 4), "b"
                            elif bid > 0:
                                p, ps = bid, "b"
                            elif ask > 0:
                                p, ps = ask, "b"
                            elif y > 0:
                                p, ps = y, "r"
                            else:
                                continue

                            o = _parse_float(r.get("o")) or p
                            h = _parse_float(r.get("h")) or p
                            l = _parse_float(r.get("l")) or p
                            u = _parse_float(r.get("u"))
                            w = _parse_float(r.get("w"))
                            v = int(round(_parse_float(r.get("v"))))
                            d_raw = str(r.get("d") or "")
                            dt_str = f"{d_raw[0:4]}-{d_raw[4:6]}-{d_raw[6:8]}" if len(d_raw) == 8 else tw_now().strftime("%Y-%m-%d")
                            tm_str = str(r.get("t") or "")[:8] or tw_now().strftime("%H:%M:%S")
                            item: Dict[str, Any] = {
                                "p": p, "o": o, "h": h, "l": l, "y": y, "v": v, "t": tm_str, "ps": ps
                            }
                            if bid > 0:
                                item["bid"] = bid
                            if ask > 0:
                                item["ask"] = ask
                            if u > 0:
                                item["u"] = u
                            if w > 0:
                                item["w"] = w
                            store.update_from_mis(out_key, item, dt_str, tm_str)
                            mis_ok += 1
                    except Exception:
                        continue
                if loop_idx == 1 or loop_idx % 50 == 0:
                    log(f"[MIS-Local] ✅ 台灣本機補齊全池報價 {mis_ok} 檔（總記憶體 {len(store.quotes)} 檔）")

            # 每 3 圈（約 18 秒）由台灣本機 IP 補齊期交所全部個股期貨（330+ 組契約一次拿滿！）
            if loop_idx == 1 or loop_idx % 3 == 0:
                try:
                    stf_req = urllib.request.Request(
                        "https://mis.taifex.com.tw/futures/api/getQuoteList",
                        data=json.dumps({"MarketType": "0", "SymbolType": "F", "KindID": "1", "CID": "STF", "ExpireMonth": "", "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A"}).encode("utf-8"),
                        method="POST",
                        headers={
                            "Content-Type": "application/json;charset=UTF-8",
                            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                            "Referer": "https://mis.taifex.com.tw/futures/RegularSession/EquityIndices/FuturesDomestic/",
                        },
                    )
                    with urllib.request.urlopen(stf_req, timeout=6, context=ssl_ctx) as resp:
                        fdata = json.loads(resp.read().decode("utf-8", errors="ignore"))
                    qlist = (fdata.get("RtData") or {}).get("QuoteList") or []
                    by_code: Dict[str, Dict[str, Any]] = {}
                    for r in qlist:
                        sym_id = str(r.get("SymbolID") or "").strip().upper()
                        if "/" in sym_id or len(sym_id) < 5:
                            continue
                        m_code = re.match(r"^([A-Z]{3})[A-Z]\d", sym_id)
                        if not m_code:
                            continue
                        base3 = m_code.group(1)
                        vol = int(round(_parse_float(r.get("CTotalVolume"))))
                        px = _parse_float(r.get("CLastPrice")) or _parse_float(r.get("CRefPrice"))
                        if px <= 0:
                            continue
                        prev = by_code.get(base3)
                        if prev is None or vol > prev["v"]:
                            by_code[base3] = {
                                "code": base3,
                                "name": str(r.get("DispCName") or base3),
                                "p": px,
                                "o": _parse_float(r.get("COpenPrice")) or px,
                                "h": _parse_float(r.get("CHighPrice")) or px,
                                "l": _parse_float(r.get("CLowPrice")) or px,
                                "y": _parse_float(r.get("CRefPrice")) or px,
                                "v": vol,
                                "oi": int(round(_parse_float(r.get("COpenInterest")))),
                                "t": tw_now().strftime("%H:%M:%S"),
                                "isDailyFallback": False,
                            }
                    if by_code:
                        with store._lock:
                            store.futures.update(by_code)
                        if loop_idx == 1:
                            log(f"[TAIFEX-Local] ✅ 台灣本機補齊全市場個股期貨 {len(by_code)} 組契約")
                except Exception:
                    pass
        except Exception as exc:
            log(f"[MIS-Local] 背景補齊例外：{exc}")

        stop_event.wait(6.0)


def find_cloudflared_exe() -> Optional[str]:
    found = shutil.which("cloudflared")
    if found:
        return found
    candidates = [
        Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe"),
        Path(r"C:\Program Files\cloudflared\cloudflared.exe"),
        Path.home() / "AppData/Local/Microsoft/WinGet/Links/cloudflared.exe",
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return None


def register_tunnel_to_worker(worker_url: str, token: str, tunnel_url: str) -> bool:
    if not worker_url or not token or not tunnel_url:
        return False
    endpoint = worker_url.rstrip("/") + "/?setbridge=1"
    body = json.dumps({"url": tunnel_url, "token": token}).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Bridge-Token": token,
            "User-Agent": "TW-Bollinger-CapitalBridge/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            data = json.loads(raw) if raw else {}
            if resp.status == 200 and data.get("ok"):
                log(f"[Tunnel] ✅ 已自動註冊最新網址至 Worker KV：{tunnel_url}")
                return True
            log(f"[Tunnel] ⚠ Worker 回傳註冊失敗 ({resp.status}): {raw[:160]}")
            return False
    except Exception as exc:
        log(f"[Tunnel] ⚠ 自動註冊至 Worker 失敗（請確認已更新 cloudflare-worker.js）：{exc}")
        return False


def run_hidden_tunnel_manager(
    store: QuoteStore,
    host: str,
    port: int,
    worker_url: str,
    token: str,
    stop_event: threading.Event,
) -> None:
    """背景無黑框管理 cloudflared：自動啟動、擷取 trycloudflare 網址、自動註冊至 Worker、斷線自動重啟"""
    exe = find_cloudflared_exe()
    if not exe:
        log("[Tunnel] 找不到 cloudflared.exe，略過內建隱藏通道")
        return

    url_re = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0

    while not stop_event.is_set():
        cmd = [exe, "tunnel", "--url", f"http://{host}:{port}"]
        log(f"[Tunnel] 背景無黑框啟動 cloudflared -> http://{host}:{port}")
        proc = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creation_flags,
            )
            last_reg_ts = 0.0
            registered_ok = False
            assert proc.stdout is not None
            for line in proc.stdout:
                if stop_event.is_set():
                    break
                m = url_re.search(line)
                if m:
                    t_url = m.group(0).rstrip("/")
                    if t_url != store.tunnel_url:
                        store.tunnel_url = t_url
                        log(f"[Tunnel] 🌐 取得最新通道網址：{t_url}")
                        registered_ok = register_tunnel_to_worker(worker_url, token, t_url)
                        last_reg_ts = time.time()
                now_ts = time.time()
                if store.tunnel_url:
                    retry_gap = 1500.0 if registered_ok else 20.0
                    if now_ts - last_reg_ts >= retry_gap:
                        registered_ok = register_tunnel_to_worker(worker_url, token, store.tunnel_url)
                        last_reg_ts = now_ts
        except Exception as exc:
            log(f"[Tunnel] 啟動異常：{exc}")
        finally:
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        if not stop_event.is_set():
            log("[Tunnel] 通道中斷，5 秒後自動重啟...")
            stop_event.wait(5.0)


def make_http_handler(store: QuoteStore, auth_token: str):
    class BridgeHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _send_json(self, status: int, obj: Dict[str, Any]) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Bridge-Token")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Bridge-Token")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)

            if auth_token:
                req_tok = (
                    (qs.get("token") or [""])[0].strip()
                    or str(self.headers.get("X-Bridge-Token") or "").strip()
                )
                if req_tok != auth_token:
                    self._send_json(
                        401,
                        {"ok": False, "error": "存取密鑰 (Token) 錯誤，請確認手機網頁與 .env 的 BRIDGE_TOKEN 一致"},
                    )
                    return

            if (qs.get("testcapital") or [""])[0] == "1" or (qs.get("health") or [""])[0] == "1":
                self._send_json(200, store.build_health_response())
                return

            raw_syms = (qs.get("symbols") or [""])[0].strip()
            tokens = [s.strip() for s in raw_syms.split(",") if s.strip()] if raw_syms else []
            want_futures = (qs.get("futures") or [""])[0] == "1"

            data = store.build_snapshot_response(tokens, want_futures)
            status = 200 if data.get("ok") else 503
            if not data.get("ok"):
                data["error"] = f"群益行情尚無資料（{store.last_status}）"
            self._send_json(status, data)

    return BridgeHandler


def find_skcom_dll(configured_path: str) -> Optional[str]:
    if configured_path and Path(configured_path).exists():
        return str(Path(configured_path).resolve())
    candidates = [
        BASE_DIR / "SKCOM.dll",
        Path(r"C:\Capital\Capital MultiCharts64\CapitalAPI\SKCOM.dll"),
        Path(r"C:\OrderMaster\4.0(x64)\SKCOM.dll"),
        Path(r"C:\SKCOM\x64\SKCOM.dll"),
        Path(r"D:\SKCOM\x64\SKCOM.dll"),
        Path(r"C:\CapitalAPI\x64\SKCOM.dll"),
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return None


def run_capital_com_loop(
    store: QuoteStore,
    user_id: str,
    password: str,
    dll_path: Optional[str],
    skcom_single_page_syms: List[str],
    stop_event: threading.Event,
) -> None:
    """Windows COM STA 主迴圈（嚴守群益單頁 100 檔官方上限：單頁 96 檔毫秒級推播）"""
    if sys.platform != "win32":
        store.last_status = "目前非 Windows 環境"
        log(f"[Bridge] {store.last_status}")
        return

    try:
        import pythoncom  # type: ignore
        import comtypes.client  # type: ignore
    except ImportError as exc:
        store.last_status = f"缺少套件：{exc}（請執行 pip install -r requirements.txt）"
        log(f"[Bridge] {store.last_status}")
        return

    pythoncom.CoInitialize()
    skQ = None
    try:
        if dll_path:
            log(f"[SKCOM] 載入元件：{dll_path}")
            comtypes.client.GetModule(dll_path)
        else:
            try:
                comtypes.client.GetModule(("{75AAD71C-8F4F-4F1F-9AEE-3D41A8C9BA5E}", 1, 0))
            except Exception:
                pass

        import comtypes.gen.SKCOMLib as sk  # type: ignore

        skC = comtypes.client.CreateObject(sk.SKCenterLib, interface=sk.ISKCenterLib)
        skR = comtypes.client.CreateObject(sk.SKReplyLib, interface=sk.ISKReplyLib)
        skQ = comtypes.client.CreateObject(sk.SKQuoteLib, interface=sk.ISKQuoteLib)

        dirty_indices: Set[Tuple[int, int]] = set()
        flags = {
            "ready": False,
            "need_resubscribe": False,
            "disconnected": False,
            "last_reconnect_ts": 0.0,
        }

        class ReplyEventHandler:
            def OnReplyMessage(self, strUserID: str, bstrMessage: str) -> int:
                return -1

        class QuoteEventHandler:
            def OnConnection(self, nKind: int, nCode: int) -> None:
                if nKind == 3001:
                    store.connected = True
                    store.last_status = "已連上報價主機，等待商品下載完成 (3003)..."
                    log(f"[SKQuote] {store.last_status}")
                elif nKind == 3003:
                    store.connected = True
                    store.stocks_ready = True
                    flags["ready"] = True
                    flags["need_resubscribe"] = True
                    store.last_status = "商品下載就緒，群益毫秒＋全池即時推播中"
                    log("[SKQuote] ✅ 3003 就緒！開始單頁訂閱核心 96 檔毫秒即時...")
                elif nKind == 3002:
                    store.connected = False
                    store.stocks_ready = False
                    flags["ready"] = False
                    flags["disconnected"] = True
                    store.last_status = f"報價主機斷線 (3002, code={nCode})，自動重連中..."
                    log(f"[SKQuote] ⚠ {store.last_status}")

            def OnNotifyQuoteLONG(self, sMarketNo: int, nIndex: int) -> None:
                dirty_indices.add((int(sMarketNo), int(nIndex)))

        reply_handler = ReplyEventHandler()
        quote_handler = QuoteEventHandler()
        _reply_conn = comtypes.client.GetEvents(skR, reply_handler)
        _quote_conn = comtypes.client.GetEvents(skQ, quote_handler)

        log_dir = str(BASE_DIR / "CapitalLog")
        os.makedirs(log_dir, exist_ok=True)
        try:
            skC.SKCenterLib_SetLogPath(log_dir)
        except Exception:
            pass

        store.last_status = "登入群益主機中..."
        login_code = skC.SKCenterLib_Login(user_id, password)
        login_msg = skC.SKCenterLib_GetReturnCodeMessage(login_code)
        log(f"[SKCenter] Login 回傳: {login_code} ({login_msg})")
        if login_code not in (0, 2003):
            store.last_status = f"群益登入失敗 ({login_code}: {login_msg})"
            log(f"[SKCenter] ❌ {store.last_status}")
            return

        conn_code = skQ.SKQuoteLib_EnterMonitorLONG()
        log(
            f"[SKQuote] EnterMonitorLONG 回傳: {conn_code} "
            f"({skC.SKCenterLib_GetReturnCodeMessage(conn_code)})"
        )

        # 嚴格單頁（PageNo = 1，最多 96 檔）避免超過群益一般用戶 100 檔上限被靜默截斷！
        page1_syms = skcom_single_page_syms[:SKCOM_SINGLE_PAGE_MAX]

        def subscribe_single_page() -> None:
            res_page, res_code = skQ.SKQuoteLib_RequestStocks(1, ",".join(page1_syms))
            if res_code != 0:
                log(
                    f"[SKQuote] 訂閱單頁 ({len(page1_syms)}檔) 回傳 {res_code}: "
                    f"{skC.SKCenterLib_GetReturnCodeMessage(res_code)}"
                )
            with store._lock:
                store.subscribed_symbols = set(page1_syms)
            warmed = 0
            for sym in page1_syms:
                try:
                    p_stock = sk.SKSTOCKLONG()
                    p_stock, rc = skQ.SKQuoteLib_GetStockByNoLONG(sym, p_stock)
                    if rc == 0:
                        store.update_from_skstock(
                            stock_no=getattr(p_stock, "bstrStockNo", sym),
                            stock_name=getattr(p_stock, "bstrStockName", ""),
                            decimal_digits=getattr(p_stock, "sDecimal", 2),
                            close_raw=getattr(p_stock, "nClose", 0),
                            open_raw=getattr(p_stock, "nOpen", 0),
                            high_raw=getattr(p_stock, "nHigh", 0),
                            low_raw=getattr(p_stock, "nLow", 0),
                            ref_raw=getattr(p_stock, "nRef", 0),
                            up_raw=getattr(p_stock, "nUp", 0),
                            down_raw=getattr(p_stock, "nDown", 0),
                            bid_raw=getattr(p_stock, "nBid", 0),
                            ask_raw=getattr(p_stock, "nAsk", 0),
                            total_qty=getattr(p_stock, "nTQty", 0),
                        )
                        warmed += 1
                except Exception:
                    continue
            log(f"[SKQuote] ✅ 單頁訂閱 {len(page1_syms)} 檔完成（即時暖機 {warmed} 檔，100% 在額度內）")

        while not stop_event.is_set():
            pythoncom.PumpWaitingMessages()

            if flags["disconnected"] and (time.time() - flags["last_reconnect_ts"] >= 5.0):
                flags["last_reconnect_ts"] = time.time()
                flags["disconnected"] = False
                rc = skQ.SKQuoteLib_EnterMonitorLONG()
                log(f"[SKQuote] 重新連線 EnterMonitorLONG -> {rc}")

            if flags["ready"] and flags["need_resubscribe"]:
                flags["need_resubscribe"] = False
                subscribe_single_page()

            if dirty_indices:
                batch = list(dirty_indices)
                dirty_indices.clear()
                for mkt_no, idx in batch:
                    try:
                        p_stock = sk.SKSTOCKLONG()
                        p_stock, rc = skQ.SKQuoteLib_GetStockByIndexLONG(mkt_no, idx, p_stock)
                        if rc != 0:
                            continue
                        store.update_from_skstock(
                            stock_no=getattr(p_stock, "bstrStockNo", ""),
                            stock_name=getattr(p_stock, "bstrStockName", ""),
                            decimal_digits=getattr(p_stock, "sDecimal", 2),
                            close_raw=getattr(p_stock, "nClose", 0),
                            open_raw=getattr(p_stock, "nOpen", 0),
                            high_raw=getattr(p_stock, "nHigh", 0),
                            low_raw=getattr(p_stock, "nLow", 0),
                            ref_raw=getattr(p_stock, "nRef", 0),
                            up_raw=getattr(p_stock, "nUp", 0),
                            down_raw=getattr(p_stock, "nDown", 0),
                            bid_raw=getattr(p_stock, "nBid", 0),
                            ask_raw=getattr(p_stock, "nAsk", 0),
                            total_qty=getattr(p_stock, "nTQty", 0),
                        )
                    except Exception:
                        continue

            time.sleep(0.025)
    finally:
        if skQ is not None:
            try:
                skQ.SKQuoteLib_LeaveMonitor()
            except Exception:
                pass
        pythoncom.CoUninitialize()


def main() -> None:
    parser = argparse.ArgumentParser(description="群益 API 即時行情橋接服務（v9.8）")
    parser.add_argument("--dry-run", action="store_true", help="僅測試本機 HTTP 與假報價（不連 SKCOM）")
    parser.add_argument("--with-tunnel", action="store_true", help="背景無黑框自動啟動 cloudflared 並註冊最新網址至 Worker")
    args = parser.parse_args()

    load_dotenv(BASE_DIR / ".env")

    host = os.environ.get("BRIDGE_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.environ.get("BRIDGE_PORT", "8765") or "8765")
    token = os.environ.get("BRIDGE_TOKEN", "").strip()
    worker_url = os.environ.get(
        "WORKER_URL",
        "https://tw-stock-proxy.knight11112222.workers.dev",
    ).strip()
    data_json_url = os.environ.get(
        "DATA_JSON_URL",
        "https://knight11112222-ship-it.github.io/tw-bollinger-live/data.json",
    ).strip()
    auto_tunnel = args.with_tunnel or (os.environ.get("AUTO_TUNNEL", "0").strip() == "1")

    store = QuoteStore()

    if args.dry_run:
        store.connected = True
        store.stocks_ready = True
        store.last_status = "Dry-Run 模擬模式"
        store.update_from_skstock("TSEA", "加權指數", 2, 3812345, 3800000, 3820000, 3795000, 3804000, 0, 0, 0, 0, 0)
        store.update_from_skstock("2330", "台積電", 2, 118500, 118000, 119000, 117500, 118000, 129500, 106500, 118000, 118500, 28500)
        store.update_from_skstock("TX00", "台指期近月", 0, 38100, 38020, 38160, 37980, 37980, 41778, 34182, 38099, 38101, 64200)
        store.update_from_skstock("CDF00", "台積電期", 2, 118600, 118100, 119100, 117600, 118000, 129500, 106500, 118500, 118600, 3100)

    handler_cls = make_http_handler(store, token)
    try:
        httpd = ThreadingHTTPServer((host, port), handler_cls)
    except OSError as exc:
        log(f"[Bridge] ❌ 埠號 {port} 已被佔用（可能已有另一個實例在執行）：{exc}")
        sys.exit(1)

    http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    http_thread.start()

    log("=" * 60)
    log(f"⚡ 群益 API 行情橋接 v9.8 已啟動：http://{host}:{port}")
    log(f"🔐 Token 防護：{'已啟用' if token else '未設定'} ｜ 內建無黑框通道：{'開啟' if auto_tunnel else '關閉'}")
    log("=" * 60)

    stop_event = threading.Event()

    if auto_tunnel and not args.dry_run:
        t_thread = threading.Thread(
            target=run_hidden_tunnel_manager,
            args=(store, host, port, worker_url, token, stop_event),
            daemon=True,
        )
        t_thread.start()

    if args.dry_run:
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        stop_event.set()
        httpd.shutdown()
        return

    user_id = os.environ.get("CAPITAL_ID", "").strip().upper()
    password = os.environ.get("CAPITAL_PASSWORD", "").strip()
    if not user_id or not password or user_id == "A123456789":
        log("❌ 請先填妥 .env 的 CAPITAL_ID 與 CAPITAL_PASSWORD！")
        stop_event.set()
        httpd.shutdown()
        sys.exit(1)

    dll_path = find_skcom_dll(os.environ.get("SKCOM_DLL_PATH", "").strip())
    skcom_syms, mis_tokens = fetch_initial_pool_from_data_json(data_json_url)
    store.register_pool_tokens(mis_tokens)

    # 啟動台灣本機 IP 全池補齊執行緒（確保 160/160 檔個股＋330+ 股期 100% 全部對上盤中即時價！）
    mis_thread = threading.Thread(
        target=run_local_mis_and_taifex_poller,
        args=(store, stop_event),
        daemon=True,
    )
    mis_thread.start()

    try:
        run_capital_com_loop(store, user_id, password, dll_path, skcom_syms, stop_event)
    except KeyboardInterrupt:
        log("[Bridge] 正在安全關閉...")
    finally:
        stop_event.set()
        httpd.shutdown()


if __name__ == "__main__":
    main()
