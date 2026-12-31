#!/usr/bin/env python3
"""
群益 API（SKCOM.dll）毫秒級即時行情橋接服務（方案 A：純行情唯讀＋無黑框背景常駐版）
==================================================================================
- 僅載入 SKCenterLib / SKReplyLib / SKQuoteLib（完全不載入下單元件 SKOrderLib，零誤觸風險）
- 透過 Windows COM 事件推播接收台股現貨、加權/櫃買指數、台指期與個股期貨逐筆即時報價
- 支援 --with-tunnel / AUTO_TUNNEL=1：背景隱藏啟動 cloudflared（零黑框），抓到最新 HTTPS
  Tunnel 網址後自動註冊到你的 Cloudflare Worker (ALERT_KV)，手機只要填一次 BRIDGE_TOKEN
  重開機後就會自動抓到最新網址，永遠免重貼！
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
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


class QuoteStore:
    """執行緒安全的記憶體報價快取（所有網站請求直接從記憶體 1ms 回應）"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.quotes: Dict[str, Dict[str, Any]] = {}
        self.futures: Dict[str, Dict[str, Any]] = {}
        self.txf: Optional[Dict[str, Any]] = None
        self.latest_date: str = tw_now().strftime("%Y-%m-%d")
        self.latest_time: str = ""
        self.connected: bool = False
        self.stocks_ready: bool = False
        self.last_status: str = "啟動中..."
        self.tunnel_url: str = ""
        self.subscribed_symbols: Set[str] = set()
        self.pending_subscribe: queue.Queue[str] = queue.Queue()
        self.tick_events: int = 0
        self.started_at: float = time.time()

    def request_dynamic_symbols(self, symbols: List[str]) -> None:
        with self._lock:
            for sym in symbols:
                if sym and sym not in self.subscribed_symbols:
                    self.pending_subscribe.put(sym)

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

            # 3) 大盤指數（TSEA -> t00, OTCA -> o00）或台股個股/權證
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

    def build_snapshot_response(
        self, req_tokens: List[str], want_futures: bool
    ) -> Dict[str, Any]:
        req_keys: List[str] = []
        missing_capital_syms: List[str] = []

        for tok in req_tokens:
            if tok in ("t00", "o00"):
                req_keys.append(tok)
                missing_capital_syms.append(WEB_TO_CAPITAL_INDEX[tok])
            elif len(tok) >= 2 and tok[0] in ("t", "o"):
                sym = tok[1:].upper()
                req_keys.append(sym)
                missing_capital_syms.append(sym)
            else:
                sym = tok.upper()
                req_keys.append(sym)
                missing_capital_syms.append(sym)

        self.request_dynamic_symbols(missing_capital_syms)

        with self._lock:
            if req_keys:
                out_quotes = {k: self.quotes[k] for k in req_keys if k in self.quotes}
            else:
                out_quotes = dict(self.quotes)

            out_futures = dict(self.futures) if want_futures else {}
            out_txf = dict(self.txf) if (want_futures and self.txf) else None
            return {
                "ok": len(out_quotes) > 0 or len(out_futures) > 0 or out_txf is not None,
                "source": "capital_skcom",
                "fugleCount": 0,
                "date": self.latest_date or tw_now().strftime("%Y-%m-%d"),
                "time": self.latest_time or tw_now().strftime("%H:%M:%S"),
                "count": len(out_quotes),
                "futuresCount": len(out_futures),
                "futuresSource": "capital_skcom" if out_futures else "",
                "misDiag": {
                    "ok": self.stocks_ready,
                    "quotesCount": len(out_quotes),
                    "tradeCount": sum(1 for q in out_quotes.values() if q.get("ps") == "t"),
                    "bookCount": sum(1 for q in out_quotes.values() if q.get("ps") == "b"),
                    "refCount": sum(1 for q in out_quotes.values() if q.get("ps") == "r"),
                    "cacheCount": 0,
                    "pzCount": 0,
                    "error": "" if self.stocks_ready else self.last_status,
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
            ready = self.stocks_ready and len(self.quotes) > 0
            if ready:
                tsmc_part = f" · 台積電 {q_tsmc['p']}" if q_tsmc else ""
                txf_part = f" · 台指期 {int(round(txf_px))}" if txf_px else ""
                msg = (
                    f"⚡ 群益 API 毫秒級連線正常（已收 {len(self.quotes)} 檔現股"
                    f" · {len(self.futures)} 組股期{tsmc_part}{txf_part}）"
                )
            else:
                msg = f"群益橋接程式已啟動，狀態：{self.last_status}（已訂閱 {len(self.subscribed_symbols)} 檔，等待報價推播）"
            return {
                "ok": self.connected or ready,
                "ready": ready,
                "source": "capital_skcom",
                "status": self.last_status,
                "tunnelUrl": self.tunnel_url,
                "uptimeSec": uptime_sec,
                "subscribedCount": len(self.subscribed_symbols),
                "quoteCount": len(self.quotes),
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


def fetch_initial_symbols_from_data_json(data_json_url: str) -> List[str]:
    """啟動時自動從網站 data.json 載入 160 檔個股＋個股期貨＋主力權證代碼"""
    syms: List[str] = ["TSEA", "OTCA", "TX00", "2330", "2454", "2317", "0050"]
    seen: Set[str] = set(syms)

    def add(s: str) -> None:
        c = str(s or "").strip().upper()
        if c and c not in seen:
            seen.add(c)
            syms.append(c)

    if not data_json_url:
        return syms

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
            if sid:
                add(sid)
            ft = s.get("futures") or {}
            fcode = str(ft.get("code") or "").strip().upper()
            if len(fcode) == 3 and fcode.isalpha():
                add(fcode + "00")
            w = s.get("warrant") or {}
            if (w.get("totalWan") or 0) >= 80:
                for c in (w.get("topContracts") or [])[:2]:
                    if isinstance(c, list) and c:
                        add(str(c[0]))
        log(f"[Bridge] 已從 data.json 預載 {len(syms)} 檔訂閱清單（含指數、個股、股期與權證）")
    except Exception as exc:
        log(f"[Bridge] 讀取 data.json 略過（改用動態按需訂閱）：{exc}")
    return syms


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
        log("[Tunnel] 找不到 cloudflared.exe，略過內建隱藏通道（請執行 winget install Cloudflare.cloudflared）")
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
                # 每 25 分鐘定期心跳續約 KV；若首次註冊失敗則 20 秒後重試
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
    initial_symbols: List[str],
    stop_event: threading.Event,
) -> None:
    """Windows COM STA 主迴圈（嚴格遵守 SKCOM 事件紀律：回呼只記索引、主迴圈統一抽送與取快照）"""
    if sys.platform != "win32":
        store.last_status = "目前非 Windows 環境，請在 Windows 電腦上執行群益 SKCOM.dll"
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
                    store.last_status = "商品下載就緒，即時報價推播中"
                    log("[SKQuote] ✅ 3003 就緒！開始訂閱即時行情...")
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

        PAGE_CAP = 80
        pages: List[List[str]] = []
        all_wanted: List[str] = list(initial_symbols)
        all_wanted_set: Set[str] = set(all_wanted)

        def subscribe_all_pages() -> None:
            pages.clear()
            for i in range(0, len(all_wanted), PAGE_CAP):
                if len(pages) >= 48:
                    break
                chunk = all_wanted[i : i + PAGE_CAP]
                pages.append(chunk)
                page_no = len(pages)
                res_page, res_code = skQ.SKQuoteLib_RequestStocks(page_no, ",".join(chunk))
                if res_code != 0:
                    log(
                        f"[SKQuote] 訂閱第 {page_no} 頁 ({len(chunk)}檔) 回傳 {res_code}: "
                        f"{skC.SKCenterLib_GetReturnCodeMessage(res_code)}"
                    )
            with store._lock:
                store.subscribed_symbols = set(all_wanted[: 48 * PAGE_CAP])
            # 立刻用 GetStockByNoLONG 暖機抓一次現價，不等冷門股下一次成交就能秒滿全池 160 檔＋全股期！
            warmed = 0
            for sym in all_wanted[: 48 * PAGE_CAP]:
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
            log(f"[SKQuote] ✅ 已訂閱 {len(store.subscribed_symbols)} 檔（共 {len(pages)} 頁，即時暖機 {warmed} 檔）")

        def subscribe_extra_symbol(sym: str) -> None:
            if sym in all_wanted_set or len(all_wanted) >= 48 * PAGE_CAP:
                return
            all_wanted.append(sym)
            all_wanted_set.add(sym)
            if not flags["ready"]:
                return
            if not pages or len(pages[-1]) >= PAGE_CAP:
                if len(pages) >= 48:
                    return
                pages.append([sym])
            else:
                pages[-1].append(sym)
            page_no = len(pages)
            skQ.SKQuoteLib_RequestStocks(page_no, ",".join(pages[-1]))
            with store._lock:
                store.subscribed_symbols.add(sym)

        while not stop_event.is_set():
            pythoncom.PumpWaitingMessages()

            if flags["disconnected"] and (time.time() - flags["last_reconnect_ts"] >= 5.0):
                flags["last_reconnect_ts"] = time.time()
                flags["disconnected"] = False
                rc = skQ.SKQuoteLib_EnterMonitorLONG()
                log(f"[SKQuote] 重新連線 EnterMonitorLONG -> {rc}")

            if flags["ready"] and flags["need_resubscribe"]:
                flags["need_resubscribe"] = False
                subscribe_all_pages()

            for _ in range(10):
                try:
                    new_sym = store.pending_subscribe.get_nowait()
                    subscribe_extra_symbol(new_sym)
                except queue.Empty:
                    break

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
    parser = argparse.ArgumentParser(description="群益 API 即時行情橋接服務（方案 A）")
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
    log(f"⚡ 群益 API 行情橋接已啟動：http://{host}:{port}")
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
    initial_syms = fetch_initial_symbols_from_data_json(data_json_url)

    try:
        run_capital_com_loop(store, user_id, password, dll_path, initial_syms, stop_event)
    except KeyboardInterrupt:
        log("[Bridge] 正在安全關閉...")
    finally:
        stop_event.set()
        httpd.shutdown()


if __name__ == "__main__":
    main()
