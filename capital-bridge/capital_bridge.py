#!/usr/bin/env python3
"""
群益 API（SKCOM.dll）毫秒級即時行情＋逐筆 Tick 訊號橋接服務（v9.11）
============================================================================================
- 嚴格遵守群益 SKQuoteLib_RequestStocks 一般用戶「單頁最多 100 檔」官方上限：
  將單頁 96 檔黃金名額保留給 TSEA（加權）、OTCA（櫃買）、TX00（台指期近月）＋ 前 93 檔核心個股，
  毫秒級推播零漏單！
- 新增隨點即查「逐筆 Tick × 即時五檔」引擎（/?ticks=2330）：
  透過 SKQuoteLib_RequestTicks 接收 OnNotifyHistoryTicksLONG（當日全量回補）＋
  OnNotifyTicksLONG（毫秒逐筆成交）＋ OnNotifyBest5LONG（即時五檔掛單），
  即時計算當日 VWAP、內外盤比、主力大單（≥500萬或≥50張）淨額、近 1/3/5 分鐘點火／倒貨訊號與五檔壓撐！
  （自動 LRU 管理最多 4 檔同步 Tick 訂閱並自動 CancelRequestTicks 釋放額度）
- 同時由台灣本機 IP（含 Cookie 暖機）背景每 6 秒補齊全池 160 檔 TWSE/TPEx MIS 與期交所個股期貨。
- 僅載入 SKCenterLib / SKReplyLib / SKQuoteLib（完全不載入下單元件 SKOrderLib，零誤觸風險）。
"""

from __future__ import annotations

import argparse
import http.cookiejar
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
# 群益 SKQuoteLib_RequestTicks 同時保留最多 4 檔（LRU 自動退訂，避免佔滿額度）
SKCOM_MAX_TICK_SUBS = 4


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


def _hms_int_to_sec_and_str(n_timehms: int) -> Tuple[int, str]:
    v = max(0, int(n_timehms or 0))
    hh = (v // 10000) % 24
    mm = (v // 100) % 100
    ss = v % 100
    return hh * 3600 + mm * 60 + ss, f"{hh:02d}:{mm:02d}:{ss:02d}"


class TickBook:
    """單檔商品當日逐筆 Tick 記憶與即時訊號計算器（含 nPtr 去重與五檔快照）"""

    def __init__(self, symbol: str, name: str = "", ref_px: float = 0.0) -> None:
        self.symbol = symbol
        self.name = name or symbol
        self.ref_px = ref_px
        self.trade_date: str = tw_now().strftime("%Y-%m-%d")
        self.ready_event = threading.Event()
        self.last_access_ts: float = time.time()
        self.subscribed_at: float = time.time()

        self.seen_ptrs: Set[int] = set()
        # 每筆: (sec_of_day, ptr, time_str, price, qty, side, is_big, val_wan)
        self.ticks: List[Tuple[int, int, str, float, int, str, bool, float]] = []
        self.recent_big: List[List[Any]] = []  # [[time_str, price, qty, side, val_wan], ...]

        self.sum_pv: float = 0.0
        self.total_lots: int = 0
        self.out_lots: int = 0
        self.in_lots: int = 0
        self.big_buy_lots: int = 0
        self.big_sell_lots: int = 0
        self.big_buy_val_wan: float = 0.0
        self.big_sell_val_wan: float = 0.0
        self.big_buy_cnt: int = 0
        self.big_sell_cnt: int = 0
        self.last_px: float = 0.0
        self.last_time: str = ""
        self.last_sec: int = 0
        self.best5: Optional[Dict[str, Any]] = None

    def reset_for_new_date(self, new_date: str) -> None:
        self.trade_date = new_date
        self.seen_ptrs.clear()
        self.ticks.clear()
        self.recent_big.clear()
        self.sum_pv = 0.0
        self.total_lots = 0
        self.out_lots = 0
        self.in_lots = 0
        self.big_buy_lots = 0
        self.big_sell_lots = 0
        self.big_buy_val_wan = 0.0
        self.big_sell_val_wan = 0.0
        self.big_buy_cnt = 0
        self.big_sell_cnt = 0
        self.last_px = 0.0
        self.last_time = ""
        self.last_sec = 0

    def add_tick(
        self,
        ptr: int,
        date_int: int,
        timehms: int,
        bid_px: float,
        ask_px: float,
        close_px: float,
        qty: int,
        simulate: int,
    ) -> None:
        if simulate == 1 or close_px <= 0 or qty <= 0:
            return
        if date_int >= 20000101:
            d_s = str(date_int)
            dt_str = f"{d_s[0:4]}-{d_s[4:6]}-{d_s[6:8]}"
            if self.trade_date and dt_str > self.trade_date:
                self.reset_for_new_date(dt_str)
            elif not self.trade_date:
                self.trade_date = dt_str

        if ptr in self.seen_ptrs:
            return
        self.seen_ptrs.add(ptr)

        sec, t_str = _hms_int_to_sec_and_str(timehms)
        # 內外盤判定：優先比對當下委買賣價，次採 tick rule
        if ask_px > 0 and close_px >= ask_px:
            side = "B"
        elif bid_px > 0 and close_px <= bid_px:
            side = "S"
        elif self.last_px > 0:
            if close_px > self.last_px:
                side = "B"
            elif close_px < self.last_px:
                side = "S"
            else:
                side = "N"
        else:
            side = "N"

        val_wan = round(close_px * qty / 10.0, 1)
        # 主力大單門檻：單筆 ≥ 500 萬元 OR ≥ 50 張（兼顧千金股與中低價股）
        is_big = (val_wan >= 500.0) or (qty >= 50)

        self.sum_pv += close_px * qty
        self.total_lots += qty
        if side == "B":
            self.out_lots += qty
        elif side == "S":
            self.in_lots += qty

        if is_big:
            if side == "B":
                self.big_buy_lots += qty
                self.big_buy_val_wan += val_wan
                self.big_buy_cnt += 1
            elif side == "S":
                self.big_sell_lots += qty
                self.big_sell_val_wan += val_wan
                self.big_sell_cnt += 1
            self.recent_big.append([t_str, round(close_px, 4), int(qty), side, val_wan])
            if len(self.recent_big) > 80:
                self.recent_big = self.recent_big[-60:]

        self.ticks.append((sec, ptr, t_str, round(close_px, 4), int(qty), side, is_big, val_wan))
        if len(self.ticks) > 35000:
            self.ticks = self.ticks[-25000:]

        if sec >= self.last_sec:
            self.last_sec = sec
            self.last_time = t_str
            self.last_px = round(close_px, 4)

        self.ready_event.set()

    def set_best5(
        self,
        bids: List[List[Any]],
        asks: List[List[Any]],
        simulate: int = 0,
    ) -> None:
        if simulate == 1:
            return
        bid_tot = sum(int(x[1]) for x in bids)
        ask_tot = sum(int(x[1]) for x in asks)
        tot = bid_tot + ask_tot
        imb_pct = round((bid_tot / tot) * 100.0, 1) if tot > 0 else 50.0

        max_ask = max((int(x[1]) for x in asks), default=0)
        max_bid = max((int(x[1]) for x in bids), default=0)
        wall_hint = "五檔力道均衡"
        if ask_tot >= max(30, int(bid_tot * 1.7)) or (ask_tot >= 100 and max_ask >= ask_tot * 0.48):
            wall_hint = "上方壓單偏重（留意突破吃單或遇壓）"
        elif bid_tot >= max(30, int(ask_tot * 1.7)) or (bid_tot >= 100 and max_bid >= bid_tot * 0.48):
            wall_hint = "下方墊單支撐（留意假撐真倒或護盤）"

        self.best5 = {
            "bids": bids,
            "asks": asks,
            "bidTotal": bid_tot,
            "askTotal": ask_tot,
            "imbalancePct": imb_pct,
            "wallHint": wall_hint,
            "time": tw_now().strftime("%H:%M:%S"),
        }
        self.ready_event.set()

    def build_signal_payload(self, quote_item: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        last_px = self.last_px or (float(quote_item.get("p") or 0.0) if quote_item else 0.0)
        ref_px = self.ref_px or (float(quote_item.get("y") or 0.0) if quote_item else 0.0)
        vwap = round(self.sum_pv / self.total_lots, 2) if self.total_lots > 0 else 0.0
        vwap_diff_pct = round(((last_px / vwap) - 1.0) * 100.0, 2) if (vwap > 0 and last_px > 0) else 0.0
        chg_pct = round(((last_px / ref_px) - 1.0) * 100.0, 2) if (ref_px > 0 and last_px > 0) else 0.0

        dir_lots = self.out_lots + self.in_lots
        out_ratio = round((self.out_lots / dir_lots) * 100.0, 1) if dir_lots > 0 else 50.0
        total_val_wan = round(self.sum_pv / 10.0, 1)
        big_net_lots = self.big_buy_lots - self.big_sell_lots
        big_net_val_wan = round(self.big_buy_val_wan - self.big_sell_val_wan, 1)

        def calc_window(span_sec: int) -> Dict[str, Any]:
            if not self.ticks or self.last_sec <= 0:
                return {
                    "lots": 0, "outLots": 0, "inLots": 0, "outRatio": 50.0,
                    "bigBuyCnt": 0, "bigSellCnt": 0, "bigNetLots": 0, "bigNetValWan": 0.0, "pxDeltaPct": 0.0,
                }
            cutoff = self.last_sec - span_sec
            lots = out_l = in_l = bb_c = bs_c = bb_l = bs_l = 0
            bb_w = bs_w = 0.0
            first_px = 0.0
            end_px = 0.0
            for t in reversed(self.ticks):
                sec = t[0]
                if sec < cutoff:
                    continue
                px, q, sd, is_b, vw = t[3], t[4], t[5], t[6], t[7]
                if end_px == 0.0:
                    end_px = px
                first_px = px
                lots += q
                if sd == "B":
                    out_l += q
                elif sd == "S":
                    in_l += q
                if is_b:
                    if sd == "B":
                        bb_c += 1
                        bb_l += q
                        bb_w += vw
                    elif sd == "S":
                        bs_c += 1
                        bs_l += q
                        bs_w += vw
            dl = out_l + in_l
            o_rat = round((out_l / dl) * 100.0, 1) if dl > 0 else 50.0
            d_pct = round(((end_px / first_px) - 1.0) * 100.0, 2) if (first_px > 0 and end_px > 0) else 0.0
            return {
                "lots": lots,
                "outLots": out_l,
                "inLots": in_l,
                "outRatio": o_rat,
                "bigBuyCnt": bb_c,
                "bigSellCnt": bs_c,
                "bigNetLots": bb_l - bs_l,
                "bigNetValWan": round(bb_w - bs_w, 1),
                "pxDeltaPct": d_pct,
            }

        w1m = calc_window(60)
        w3m = calc_window(180)
        w5m = calc_window(300)

        # 綜合 Tick 訊號判讀
        sig_code = "neutral"
        sig_label = "🟡 多空拉鋸觀望"
        sig_reason = "目前內外盤力道均衡，尚未出現連續大單表態。"

        if self.total_lots < 5:
            sig_code = "waiting"
            sig_label = "⏳ 等待逐筆成交回補"
            sig_reason = "剛建立逐筆訂閱或盤前無成交，稍候 1～2 秒將自動更新。"
        elif last_px >= vwap and vwap > 0 and w5m["outRatio"] >= 62.0 and (w5m["bigBuyCnt"] >= 2 or w5m["bigNetLots"] > 0) and big_net_val_wan >= 0:
            sig_code = "ignite"
            sig_label = "🔥 主力點火吃貨"
            sig_reason = (
                f"站穩均價線 VWAP({vwap}) 之上，近 5 分鐘外盤比達 {w5m['outRatio']}%、"
                f"大單敲買 {w5m['bigBuyCnt']} 筆（全日大單淨額 {big_net_val_wan:+.0f} 萬），主動買盤積極。"
            )
        elif chg_pct >= 1.2 and (w5m["bigSellCnt"] >= 2 or (w5m["outRatio"] <= 38.0 and w5m["bigNetLots"] < 0)):
            sig_code = "dump"
            sig_label = "⚠️ 拉高倒貨警訊"
            sig_reason = (
                f"股價雖在紅盤({chg_pct:+.2f}%)，但近 5 分鐘外盤比急縮至 {w5m['outRatio']}%、"
                f"內盤大單連砸 {w5m['bigSellCnt']} 筆（淨 {w5m['bigNetLots']:+d} 張），嚴防追高被倒貨！"
            )
        elif vwap > 0 and last_px < vwap and (out_ratio <= 46.0 or big_net_val_wan < -300.0):
            sig_code = "weak"
            sig_label = "🔻 跌破均價派發"
            sig_reason = (
                f"股價跌破均價線 VWAP({vwap}，偏離 {vwap_diff_pct:+.2f}%)，"
                f"全日外盤比 {out_ratio}%、大單淨額 {big_net_val_wan:+.0f} 萬，賣壓佔上風勿急接刀。"
            )
        elif vwap > 0 and last_px >= vwap and out_ratio >= 55.0 and big_net_val_wan >= 0:
            sig_code = "bull"
            sig_label = "🟢 外盤偏多吸籌"
            sig_reason = (
                f"股價守在均價線 VWAP({vwap}) 上方，全日外盤比 {out_ratio}%、"
                f"大單淨額 {big_net_val_wan:+.0f} 萬，籌碼結構偏多。"
            )
        elif vwap > 0 and last_px < vwap and w5m["outRatio"] >= 60.0 and w5m["bigNetLots"] > 0:
            sig_code = "rebound"
            sig_label = "🟠 均價下方低接試單"
            sig_reason = (
                f"雖仍在 VWAP({vwap}) 下方，但近 5 分鐘外盤回溫至 {w5m['outRatio']}%、"
                f"大單轉淨買 {w5m['bigNetLots']:+d} 張，留意是否翻上均價線。"
            )

        # 依 (sec, ptr) 取最新 20 筆 Tick 與最新 12 筆大單
        recent_raw = sorted(self.ticks[-60:], key=lambda x: (x[0], x[1]), reverse=True)[:20]
        recent_ticks = [[t[2], t[3], t[4], t[5], t[6]] for t in recent_raw]
        recent_big = list(reversed(self.recent_big[-12:]))

        return {
            "ok": True,
            "symbol": self.symbol,
            "name": self.name,
            "date": self.trade_date,
            "time": self.last_time or tw_now().strftime("%H:%M:%S"),
            "price": last_px,
            "refPrice": ref_px,
            "chgPct": chg_pct,
            "tickCount": len(self.ticks),
            "totalLots": self.total_lots,
            "totalValWan": total_val_wan,
            "vwap": vwap,
            "vwapDiffPct": vwap_diff_pct,
            "outLots": self.out_lots,
            "inLots": self.in_lots,
            "outRatio": out_ratio,
            "bigThreshold": "單筆 ≥500萬 或 ≥50張",
            "bigBuyLots": self.big_buy_lots,
            "bigSellLots": self.big_sell_lots,
            "bigNetLots": big_net_lots,
            "bigBuyValWan": round(self.big_buy_val_wan, 1),
            "bigSellValWan": round(self.big_sell_val_wan, 1),
            "bigNetValWan": big_net_val_wan,
            "bigBuyCnt": self.big_buy_cnt,
            "bigSellCnt": self.big_sell_cnt,
            "windows": {"1m": w1m, "3m": w3m, "5m": w5m},
            "signal": {
                "code": sig_code,
                "label": sig_label,
                "reason": sig_reason,
            },
            "best5": self.best5,
            "recentBig": recent_big,
            "recentTicks": recent_ticks,
        }


class TickManager:
    """執行緒安全的逐筆 Tick 訂閱管理器（HTTP 請求排隊 -> COM STA 執行緒訂閱，自動 LRU 退訂）"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.books: Dict[str, TickBook] = {}
        self.idx_to_meta: Dict[Tuple[int, int], Tuple[str, float]] = {}
        self.active_subs: List[str] = []  # LRU 順序：尾端為最新使用
        self.cmd_queue: "queue.Queue[Tuple[str, str]]" = queue.Queue()

    def register_meta(self, market_no: int, stock_idx: int, sym: str, scale: float, name: str = "", ref_px: float = 0.0) -> None:
        code = sym.strip().upper()
        with self._lock:
            self.idx_to_meta[(int(market_no), int(stock_idx))] = (code, scale if scale > 0 else 100.0)
            bk = self.books.get(code)
            if bk is None:
                bk = TickBook(code, name=name, ref_px=ref_px)
                self.books[code] = bk
            else:
                if name:
                    bk.name = name
                if ref_px > 0:
                    bk.ref_px = ref_px

    def request_symbol_and_wait(self, raw_sym: str, wait_sec: float = 1.15) -> TickBook:
        sym = re.sub(r"^[to](?=\d{4,6}[A-Za-z]?$)", "", str(raw_sym or "").strip(), flags=re.I).upper()
        need_sub = False
        with self._lock:
            bk = self.books.get(sym)
            if bk is None:
                bk = TickBook(sym)
                self.books[sym] = bk
            bk.last_access_ts = time.time()
            if sym not in self.active_subs:
                need_sub = True
            else:
                # 更新 LRU 順位
                self.active_subs.remove(sym)
                self.active_subs.append(sym)
        if need_sub:
            self.cmd_queue.put(("sub_tick", sym))
            bk.ready_event.wait(timeout=wait_sec)
            # 稍微多等 0.18s 讓當日歷史回補批次進來更完整
            if bk.ready_event.is_set() and len(bk.ticks) < 5:
                time.sleep(0.18)
        return bk

    def on_tick_event(
        self,
        market_no: int,
        stock_idx: int,
        ptr: int,
        date_int: int,
        timehms: int,
        bid_raw: int,
        ask_raw: int,
        close_raw: int,
        qty: int,
        simulate: int,
    ) -> None:
        with self._lock:
            meta = self.idx_to_meta.get((int(market_no), int(stock_idx)))
            if not meta:
                return
            sym, scale = meta
            bk = self.books.get(sym)
            if bk is None:
                bk = TickBook(sym)
                self.books[sym] = bk
            bk.add_tick(
                ptr=int(ptr),
                date_int=int(date_int),
                timehms=int(timehms),
                bid_px=float(bid_raw) / scale if bid_raw > 0 else 0.0,
                ask_px=float(ask_raw) / scale if ask_raw > 0 else 0.0,
                close_px=float(close_raw) / scale if close_raw > 0 else 0.0,
                qty=int(qty),
                simulate=int(simulate),
            )

    def on_best5_event(
        self,
        market_no: int,
        stock_idx: int,
        bids_raw: List[Tuple[int, int]],
        asks_raw: List[Tuple[int, int]],
        simulate: int,
    ) -> None:
        with self._lock:
            meta = self.idx_to_meta.get((int(market_no), int(stock_idx)))
            if not meta:
                return
            sym, scale = meta
            bk = self.books.get(sym)
            if bk is None:
                bk = TickBook(sym)
                self.books[sym] = bk
            bids = [[round(float(p) / scale, 4), int(q)] for p, q in bids_raw if p > 0 and q > 0]
            asks = [[round(float(p) / scale, 4), int(q)] for p, q in asks_raw if p > 0 and q > 0]
            bk.set_best5(bids=bids, asks=asks, simulate=int(simulate))

    def mark_subscribed(self, sym: str) -> Optional[str]:
        """記錄成功訂閱並於超過上限時回傳應退訂的最舊商品代號"""
        with self._lock:
            if sym in self.active_subs:
                self.active_subs.remove(sym)
            self.active_subs.append(sym)
            if len(self.active_subs) > SKCOM_MAX_TICK_SUBS:
                return self.active_subs.pop(0)
            return None

    def clear_active_subs(self) -> None:
        with self._lock:
            self.active_subs.clear()

    def build_response(self, sym: str, quote_item: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._lock:
            bk = self.books.get(sym)
            if bk is None:
                return {"ok": False, "symbol": sym, "error": "尚無此檔逐筆資料"}
            res = bk.build_signal_payload(quote_item)
            res["activeTickSubs"] = list(self.active_subs)
            return res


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
        self.tick_mgr = TickManager()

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
                    f"⚡ 群益＋Tick＋全池連線正常（共 {len(self.quotes)} 檔：群益毫秒 {sk_n} ＋ 本機MIS {mis_n}"
                    f" · 股期 {len(self.futures)} 組{tsmc_part}{txf_part}）"
                )
            else:
                msg = f"群益橋接程式啟動中，狀態：{self.last_status}（已訂閱 {len(self.subscribed_symbols)} 檔）"
            return {
                "ok": self.connected or ready,
                "ready": ready,
                "version": "9.11",
                "supportsTicks": True,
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
    - skcom_single_page_syms：嚴格 ≤ 96 檔，保留給 TSEA / OTCA / TX00 + 前 93 檔核心高量個股
    - all_mis_tokens：全池 160 檔個股 + 主力權證，由台灣本機 IP 每 6 秒全數補齊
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
        for s in stocks:
            sid = str(s.get("id") or "").strip().upper()
            if not sid:
                continue
            mkt = str(s.get("market") or "twse").lower()
            pfx = "o" if mkt == "tpex" else "t"
            add_mis(pfx + sid)
            add_sk(sid)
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
    # TWSE MIS 偶爾在 Windows Python 3.12 嚴格憑證驗證下拒連，降級相容設定確保本機補齊成功
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def run_local_mis_and_taifex_poller(store: QuoteStore, stop_event: threading.Event) -> None:
    """
    台灣本機 IP 補齊執行緒（含 Cookie 暖機）：
    每 6 秒補全池 160 檔 TWSE/TPEx MIS ＋ 每 18 秒補全市場 TAIFEX 個股期貨。
    """
    ssl_ctx = _make_ssl_ctx()
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(cj),
        urllib.request.HTTPSHandler(context=ssl_ctx),
    )

    def prime_mis_cookie() -> None:
        try:
            req_p = urllib.request.Request(
                "https://mis.twse.com.tw/stock/fibest.jsp",
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            )
            with opener.open(req_p, timeout=5) as _:
                pass
        except Exception:
            pass

    prime_mis_cookie()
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
                for i in range(0, len(ex_list), 55):
                    if stop_event.is_set():
                        break
                    chunk = ex_list[i : i + 55]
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
                        with opener.open(req, timeout=5) as resp:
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
                if mis_ok == 0 and loop_idx % 5 == 0:
                    prime_mis_cookie()
                if loop_idx == 1 or loop_idx % 50 == 0:
                    log(f"[MIS-Local] ✅ 台灣本機補齊全池報價 {mis_ok} 檔（總記憶體 {len(store.quotes)} 檔）")

            # 每 3 圈（約 18 秒）由台灣本機 IP 補齊期交所全部個股期貨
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
                    with opener.open(stf_req, timeout=6) as resp:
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


def make_http_handler(store: QuoteStore, auth_token: str, dry_run: bool = False):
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

            # 新增：隨點即查單檔「逐筆 Tick 訊號 × 即時五檔」（/?ticks=2330）
            tick_sym = (qs.get("ticks") or qs.get("tick") or [""])[0].strip()
            if tick_sym:
                clean_sym = re.sub(r"^[to](?=\d{4,6}[A-Za-z]?$)", "", tick_sym, flags=re.I).upper()
                if not re.match(r"^[A-Z0-9]{2,8}$", clean_sym):
                    self._send_json(400, {"ok": False, "error": "無效的商品代號"})
                    return
                if not dry_run and not store.stocks_ready:
                    self._send_json(503, {"ok": False, "symbol": clean_sym, "error": f"群益行情尚未就緒（{store.last_status}）"})
                    return
                store.tick_mgr.request_symbol_and_wait(clean_sym, wait_sec=0.1 if dry_run else 1.2)
                with store._lock:
                    q_item = store.quotes.get(clean_sym)
                payload = store.tick_mgr.build_response(clean_sym, q_item)
                self._send_json(200 if payload.get("ok") else 503, payload)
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
    """Windows COM STA 主迴圈（單頁 96 檔毫秒報價 ＋ 隨點隨查逐筆 Tick × 五檔）"""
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
                    store.tick_mgr.clear_active_subs()
                    store.last_status = "商品下載就緒，群益毫秒＋逐筆 Tick 服務中"
                    log("[SKQuote] ✅ 3003 就緒！開始單頁訂閱核心 96 檔（＋ 隨點即查 Tick/五檔）...")
                elif nKind == 3002:
                    store.connected = False
                    store.stocks_ready = False
                    flags["ready"] = False
                    flags["disconnected"] = True
                    store.tick_mgr.clear_active_subs()
                    store.last_status = f"報價主機斷線 (3002, code={nCode})，自動重連中..."
                    log(f"[SKQuote] ⚠ {store.last_status}")

            def OnNotifyQuoteLONG(self, sMarketNo: int, nIndex: int) -> None:
                dirty_indices.add((int(sMarketNo), int(nIndex)))

            def OnNotifyHistoryTicksLONG(
                self,
                sMarketNo: int,
                nIndex: int,
                nPtr: int,
                nDate: int,
                nTimehms: int,
                nTimemillismicros: int,
                nBid: int,
                nAsk: int,
                nClose: int,
                nQty: int,
                nSimulate: int,
            ) -> None:
                try:
                    store.tick_mgr.on_tick_event(
                        sMarketNo, nIndex, nPtr, nDate, nTimehms, nBid, nAsk, nClose, nQty, nSimulate
                    )
                except Exception:
                    pass

            def OnNotifyTicksLONG(
                self,
                sMarketNo: int,
                nIndex: int,
                nPtr: int,
                nDate: int,
                nTimehms: int,
                nTimemillismicros: int,
                nBid: int,
                nAsk: int,
                nClose: int,
                nQty: int,
                nSimulate: int,
            ) -> None:
                try:
                    store.tick_mgr.on_tick_event(
                        sMarketNo, nIndex, nPtr, nDate, nTimehms, nBid, nAsk, nClose, nQty, nSimulate
                    )
                except Exception:
                    pass

            def OnNotifyBest5LONG(
                self,
                sMarketNo: int,
                nIndex: int,
                nBestBid1: int,
                nBestBidQty1: int,
                nBestBid2: int,
                nBestBidQty2: int,
                nBestBid3: int,
                nBestBidQty3: int,
                nBestBid4: int,
                nBestBidQty4: int,
                nBestBid5: int,
                nBestBidQty5: int,
                nExtendBid: int,
                nExtendBidQty: int,
                nBestAsk1: int,
                nBestAskQty1: int,
                nBestAsk2: int,
                nBestAskQty2: int,
                nBestAsk3: int,
                nBestAskQty3: int,
                nBestAsk4: int,
                nBestAskQty4: int,
                nBestAsk5: int,
                nBestAskQty5: int,
                nExtendAsk: int,
                nExtendAskQty: int,
                nSimulate: int,
            ) -> None:
                try:
                    bids = [
                        (nBestBid1, nBestBidQty1),
                        (nBestBid2, nBestBidQty2),
                        (nBestBid3, nBestBidQty3),
                        (nBestBid4, nBestBidQty4),
                        (nBestBid5, nBestBidQty5),
                    ]
                    asks = [
                        (nBestAsk1, nBestAskQty1),
                        (nBestAsk2, nBestAskQty2),
                        (nBestAsk3, nBestAskQty3),
                        (nBestAsk4, nBestAskQty4),
                        (nBestAsk5, nBestAskQty5),
                    ]
                    store.tick_mgr.on_best5_event(sMarketNo, nIndex, bids, asks, nSimulate)
                except Exception:
                    pass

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
                        dec = getattr(p_stock, "sDecimal", 2)
                        scale = float(10 ** max(0, int(dec or 0))) or 100.0
                        ref_px = round(float(getattr(p_stock, "nRef", 0)) / scale, 4)
                        store.tick_mgr.register_meta(
                            market_no=getattr(p_stock, "sMarketNo", 0),
                            stock_idx=getattr(p_stock, "nStockIdx", 0),
                            sym=getattr(p_stock, "bstrStockNo", sym),
                            scale=scale,
                            name=getattr(p_stock, "bstrStockName", ""),
                            ref_px=ref_px,
                        )
                        store.update_from_skstock(
                            stock_no=getattr(p_stock, "bstrStockNo", sym),
                            stock_name=getattr(p_stock, "bstrStockName", ""),
                            decimal_digits=dec,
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
            log(f"[SKQuote] ✅ 單頁訂閱 {len(page1_syms)} 檔完成（即時暖機 {warmed} 檔，Tick/五檔隨點隨查已就緒）")

        def handle_tick_subscribe(sym: str) -> None:
            try:
                p_stock = sk.SKSTOCKLONG()
                p_stock, rc = skQ.SKQuoteLib_GetStockByNoLONG(sym, p_stock)
                if rc == 0:
                    dec = getattr(p_stock, "sDecimal", 2)
                    scale = float(10 ** max(0, int(dec or 0))) or 100.0
                    ref_px = round(float(getattr(p_stock, "nRef", 0)) / scale, 4)
                    store.tick_mgr.register_meta(
                        market_no=getattr(p_stock, "sMarketNo", 0),
                        stock_idx=getattr(p_stock, "nStockIdx", 0),
                        sym=getattr(p_stock, "bstrStockNo", sym),
                        scale=scale,
                        name=getattr(p_stock, "bstrStockName", ""),
                        ref_px=ref_px,
                    )
                    # 先順手更新即時報價快照（就算此檔在 96 檔之外也能立刻拿到 SKCOM 價格！）
                    store.update_from_skstock(
                        stock_no=getattr(p_stock, "bstrStockNo", sym),
                        stock_name=getattr(p_stock, "bstrStockName", ""),
                        decimal_digits=dec,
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
                evict_sym = store.tick_mgr.mark_subscribed(sym)
                if evict_sym and evict_sym != sym:
                    try:
                        skQ.SKQuoteLib_CancelRequestTicks(evict_sym)
                        log(f"[SKTick] 自動退訂最舊 Tick：{evict_sym}")
                    except Exception:
                        pass
                res_page, t_rc = skQ.SKQuoteLib_RequestTicks(-1, sym)
                if t_rc != 0:
                    # 部分舊版 SKCOM 不接受 -1，退回 page=0 重試
                    res_page, t_rc = skQ.SKQuoteLib_RequestTicks(0, sym)
                log(f"[SKTick] 訂閱逐筆 Tick＋五檔：{sym} (page={res_page}, rc={t_rc})")
            except Exception as exc:
                log(f"[SKTick] 訂閱 {sym} 異常：{exc}")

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

            if flags["ready"]:
                while True:
                    try:
                        cmd, sym = store.tick_mgr.cmd_queue.get_nowait()
                    except queue.Empty:
                        break
                    if cmd == "sub_tick":
                        handle_tick_subscribe(sym)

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


def _seed_dry_run_ticks(store: QuoteStore) -> None:
    store.tick_mgr.register_meta(0, 1, "2330", 100.0, name="台積電", ref_px=1180.0)
    d_int = int(tw_now().strftime("%Y%m%d"))
    sample_ticks = [
        (1, 90105, 118000, 118500, 118500, 12),
        (2, 90530, 118000, 118500, 118000, 8),
        (3, 91210, 118000, 118500, 118500, 25),
        (4, 100112, 118000, 118500, 118500, 18),
        (5, 100220, 118000, 118500, 118500, 42),
        (6, 100305, 118500, 119000, 119000, 35),
        (7, 100410, 118500, 119000, 118500, 6),
        (8, 100445, 118500, 119000, 119000, 55),
    ]
    for ptr, t_hms, bid_r, ask_r, cls_r, qty in sample_ticks:
        store.tick_mgr.on_tick_event(0, 1, ptr, d_int, t_hms, bid_r, ask_r, cls_r, qty, 0)
    store.tick_mgr.on_best5_event(
        0, 1,
        bids_raw=[(118500, 240), (118000, 510), (117500, 320), (117000, 280), (116500, 190)],
        asks_raw=[(119000, 130), (119500, 180), (120000, 420), (120500, 150), (121000, 110)],
        simulate=0,
    )
    store.tick_mgr.mark_subscribed("2330")


def main() -> None:
    parser = argparse.ArgumentParser(description="群益 API 即時行情＋逐筆 Tick 橋接服務（v9.11）")
    parser.add_argument("--dry-run", action="store_true", help="僅測試本機 HTTP 與假報價/Tick（不連 SKCOM）")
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
        store.update_from_skstock("2330", "台積電", 2, 119000, 118000, 119000, 117500, 118000, 129500, 106500, 118500, 119000, 28500)
        store.update_from_skstock("TX00", "台指期近月", 0, 38100, 38020, 38160, 37980, 37980, 41778, 34182, 38099, 38101, 64200)
        store.update_from_skstock("CDF00", "台積電期", 2, 118600, 118100, 119100, 117600, 118000, 129500, 106500, 118500, 118600, 3100)
        _seed_dry_run_ticks(store)

    handler_cls = make_http_handler(store, token, dry_run=args.dry_run)
    try:
        httpd = ThreadingHTTPServer((host, port), handler_cls)
    except OSError as exc:
        log(f"[Bridge] ❌ 埠號 {port} 已被佔用（可能已有另一個實例在執行）：{exc}")
        sys.exit(1)

    http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    http_thread.start()

    log("=" * 60)
    log(f"⚡ 群益 API 行情＋Tick 橋接 v9.11 已啟動：http://{host}:{port}")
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

    # 啟動台灣本機 IP 全池補齊執行緒（含 Cookie 暖機，補齊全 160 股與 330+ 股期）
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
