import json
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yfinance as yf

TW_TZ = ZoneInfo("Asia/Taipei")
ORDINARY_STOCK_RE = re.compile(r"^[1-9]\d{3}$")
WARRANT_CODE_RE = re.compile(r"^(0[3-8]\d{3,4}[A-Z]?|7[0-3]\d{3,4}[A-Z]?)$")
WARRANT_TYPE_RE = re.compile(r"(購|售)\d{2}[A-Z]?$")

TW_WARRANT_ISSUERS = (
    "元大", "凱基", "群益", "富邦", "永豐", "國泰", "元富", "兆豐",
    "統一", "中信", "台新", "國票", "玉山", "康和", "第一", "華南",
    "日盛", "麥格", "摩根", "高盛", "美林", "瑞銀", "花旗", "法興",
    "合庫", "土銀", "彰銀", "台銀", "宏遠", "大慶", "福邦", "亞東",
)

CONFIG = {
    "SCHEMA_VERSION": 12,
    "FINMIND_TOKEN": os.getenv("FINMIND_TOKEN", "").strip(),
    "FINMIND_URL": "https://api.finmindtrade.com/api/v4/data",

    # 官方免費 OpenAPI（0 FinMind 額度消耗）
    "TWSE_OPENAPI_URL": "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
    "TPEX_OPENAPI_URL": "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
    "TWSE_MARGIN_URL": "https://openapi.twse.com.tw/v1/exchangeReport/MI_MARGN",
    "TWSE_MARGIN_SUMMARY_URL": "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN",
    "TWSE_BFI82U_URL": "https://www.twse.com.tw/rwd/zh/fund/BFI82U",
    "TPEX_MARGIN_URL": "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_margin_balance",

    # 官方免費權證每日成交資料（STOCK_DAY_ALL 不含權證，需走獨立權證端點＋MI_INDEX 備援）
    "TWSE_WARRANT_OPENAPI_URL": "https://openapi.twse.com.tw/v1/opendata/t187ap42_L",
    "TWSE_MI_INDEX_URL": "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX",
    "TPEX_WARRANT_OPENAPI_URL": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap42_O",

    # 期交所官方免費個股期貨（股期）端點（0 FinMind 額度消耗）
    "TAIFEX_FUT_DAILY_URL": "https://openapi.taifex.com.tw/v1/DailyMarketReportFut",
    "TAIFEX_STOCK_LIST_URL": "https://www.taifex.com.tw/cht/2/stockLists",
    "TWSE_COMPANY_INFO_URL": "https://openapi.twse.com.tw/v1/opendata/t187ap03_L",

    # 撈取門檻：納入成交值 >= 3 億元前 160 檔普通股
    "FETCH_MIN_TRADING_MONEY": 300_000_000,
    "MAX_STOCKS": 160,
    "EXCLUDE_ETF": True,

    # 各週期保留 K 棒數量（3 年日線可算出精準 20/22 期月線布林）
    "DAILY_LOOKBACK_DAYS": 1150,
    "KEEP_BARS_M": 36,
    "KEEP_BARS_W": 65,
    "KEEP_BARS_D": 95,
    "KEEP_BARS_60M": 85,
    "KEEP_BARS_30M": 95,

    "FINMIND_SLEEP_SEC": 0.14,
    "YFINANCE_SLEEP_SEC": 0.18,
    "OUTPUT_FILE": "data.json",
    "FORCE_FULL_REFRESH": os.getenv("FORCE_FULL_REFRESH", "false").lower() == "true",
}


# ==============================================================================
# 1. 通用解析工具
# ==============================================================================
def parse_roc_date(raw_date: str) -> str:
    cleaned = re.sub(r"\D", "", str(raw_date or "").strip())
    if len(cleaned) == 7:
        return f"{int(cleaned[:3]) + 1911:04d}-{cleaned[3:5]}-{cleaned[5:7]}"
    if len(cleaned) == 8:
        return f"{cleaned[:4]}-{cleaned[4:6]}-{cleaned[6:8]}"
    return ""


def parse_number(raw_val) -> float:
    if raw_val is None:
        return np.nan
    s = str(raw_val).strip().replace(",", "").replace("%", "")
    if not s or s in ("-", "--", "---", "----", "N/A", "nan", "None", "null"):
        return np.nan
    try:
        return float(s)
    except ValueError:
        return np.nan


def get_any(row: dict, keys: list[str], default=None):
    for k in keys:
        if k in row and row[k] not in (None, ""):
            return row[k]
    return default


def safe_resample(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    """相容 pandas 2.1 ('M') 與 pandas 2.2+ ('ME')"""
    try:
        return df.resample(rule).agg({
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
        })
    except ValueError:
        fallback = "M" if rule == "ME" else rule
        return df.resample(fallback).agg({
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
        })


# ==============================================================================
# 2. 官方免費 OpenAPI：個股官方開高低收快篩 ＋ 獨立官方權證大單雷達
# ==============================================================================
def _find_key_by_patterns(sample_row: dict, exact_candidates: list[str], contains_candidates: list[str]) -> str:
    for k in exact_candidates:
        if k in sample_row:
            return k
    for k in sample_row.keys():
        kl = str(k).lower()
        for pat in contains_candidates:
            if pat in kl:
                return k
    return ""


def parse_warrant_openapi_rows(rows: list[dict], source_label: str = "") -> list[dict]:
    """
    彈性解析 TWSE t187ap42_L 與 TPEx mopsfin_t187ap42_O 權證每日成交資料檔。
    自動相容中/英文欄位名稱，並自動偵測成交金額單位（元 / 千元 / 萬元）。
    """
    if not rows or not isinstance(rows, list):
        return []
    sample = next((r for r in rows if isinstance(r, dict) and r), None)
    if not sample:
        return []

    k_code = _find_key_by_patterns(
        sample,
        ["權證代號", "代號", "證券代號", "WarrantCode", "Code", "SecuritiesCompanyCode"],
        ["權證代號", "warrantcode", "code"],
    )
    k_name = _find_key_by_patterns(
        sample,
        ["權證簡稱", "權證名稱", "證券名稱", "名稱", "WarrantName", "Name"],
        ["權證簡稱", "權證名稱", "warrantname", "name"],
    )
    k_val = _find_key_by_patterns(
        sample,
        ["成交金額", "成交金額(元)", "成交金額(千元)", "交易金額", "TradeValue", "TransactionAmount", "Turnover"],
        ["成交金額", "交易金額", "tradevalue", "amount", "turnover"],
    )
    k_vol = _find_key_by_patterns(
        sample,
        ["成交股數", "成交張數", "成交數量", "成交量", "TradeVolume", "Volume"],
        ["成交股數", "成交張數", "成交量", "volume"],
    )
    k_close = _find_key_by_patterns(
        sample,
        ["收盤價", "收市價", "收盤", "ClosingPrice", "Close"],
        ["收盤", "收市", "close"],
    )
    k_und_id = _find_key_by_patterns(
        sample,
        ["標的代號", "標的證券代號", "UnderlyingCode", "StockCode"],
        ["標的代號", "標的證券代號", "underlyingcode"],
    )
    k_type = _find_key_by_patterns(
        sample,
        ["權證類型", "認購(售)別", "種類", "WarrantType"],
        ["權證類型", "認購", "warranttype"],
    )

    val_mult = 1.0
    if "千" in k_val:
        val_mult = 1000.0
    elif "萬" in k_val:
        val_mult = 10000.0

    vol_mult = 1000.0 if ("張" in k_vol or "千股" in k_vol) else 1.0

    parsed = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = str(row.get(k_code, "")).strip() if k_code else ""
        name = str(row.get(k_name, "")).strip() if k_name else ""
        if not code or not name:
            continue

        tval = parse_number(row.get(k_val)) if k_val else np.nan
        close_px = parse_number(row.get(k_close)) if k_close else np.nan
        if (np.isnan(tval) or tval <= 0) and k_vol and not np.isnan(close_px) and close_px > 0:
            vol = parse_number(row.get(k_vol))
            if not np.isnan(vol) and vol > 0:
                tval = vol * vol_mult * close_px
        elif not np.isnan(tval):
            tval = tval * val_mult

        if np.isnan(tval) or tval <= 0:
            continue

        und_id = str(row.get(k_und_id, "")).strip() if k_und_id else ""
        w_type = ""
        if k_type:
            raw_t = str(row.get(k_type, "")).strip()
            if "購" in raw_t or "call" in raw_t.lower():
                w_type = "購"
            elif "售" in raw_t or "put" in raw_t.lower():
                w_type = "售"
        if not w_type:
            m = WARRANT_TYPE_RE.search(name)
            if m:
                w_type = m.group(1)
        if w_type not in ("購", "售"):
            continue

        parsed.append({
            "code": code,
            "name": name,
            "wType": w_type,
            "underlyingId": und_id if ORDINARY_STOCK_RE.match(und_id) else "",
            "tradeVal": float(tval),
            "close": 0.0 if np.isnan(close_px) else round(float(close_px), 2),
        })

    print(f"⚡ 解析 {source_label} 權證有量合約: {len(parsed)} 筆 (欄位: code={k_code}, name={k_name}, val={k_val}, mult={val_mult:g})")
    return parsed


def parse_twse_mi_index_warrants(payload: dict, forced_type: str) -> list[dict]:
    """
    解析證交所 RWD MI_INDEX?type=0999 (認購) / 0999P (認售) JSON 作為高可靠度備援。
    """
    if not isinstance(payload, dict) or payload.get("stat") != "OK":
        return []
    tables = payload.get("tables") or []
    out = []
    for tbl in tables:
        fields = [str(f).strip() for f in (tbl.get("fields") or [])]
        data = tbl.get("data") or []
        if not fields or not data or "證券代號" not in fields or "成交金額" not in fields:
            continue
        i_code = fields.index("證券代號")
        i_name = fields.index("證券名稱") if "證券名稱" in fields else -1
        i_val = fields.index("成交金額")
        i_close = fields.index("收盤價") if "收盤價" in fields else -1

        for r in data:
            if len(r) <= max(i_code, i_name, i_val):
                continue
            code = str(r[i_code]).strip()
            name = str(r[i_name]).strip() if i_name >= 0 else ""
            tval = parse_number(r[i_val])
            if np.isnan(tval) or tval <= 0:
                continue
            close_px = parse_number(r[i_close]) if i_close >= 0 else np.nan
            m = WARRANT_TYPE_RE.search(name)
            w_type = m.group(1) if m else forced_type
            out.append({
                "code": code,
                "name": name,
                "wType": w_type,
                "underlyingId": "",
                "tradeVal": float(tval),
                "close": 0.0 if np.isnan(close_px) else round(float(close_px), 2),
            })
    return out


def fetch_official_warrant_rows(latest_market_date: str = "") -> list[dict]:
    """
    從 TWSE / TPEx 官方獨立權證端點抓取每日全市場權證成交資料（0 FinMind 額度）。
    上市優先抓 t187ap42_L，若遇連假/空陣列自動切換 MI_INDEX (0999 認購 + 0999P 認售)；
    上櫃抓 mopsfin_t187ap42_O。
    """
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    all_rows: list[dict] = []

    # 1) TWSE 上市權證：優先 OpenAPI t187ap42_L
    twse_rows: list[dict] = []
    try:
        resp = requests.get(CONFIG["TWSE_WARRANT_OPENAPI_URL"], headers=headers, timeout=35)
        resp.raise_for_status()
        raw = resp.json()
        if isinstance(raw, list) and len(raw) > 0:
            twse_rows = parse_warrant_openapi_rows(raw, "TWSE t187ap42_L")
    except Exception as e:
        print(f"⚠️ TWSE t187ap42_L 讀取異常 ({e})，將切換 MI_INDEX 備援")

    # 若 t187ap42_L 回傳空陣列或失敗，改抓證交所 MI_INDEX 0999 (認購) + 0999P (認售)
    if not twse_rows:
        date_param = latest_market_date.replace("-", "") if latest_market_date else ""
        for w_code, w_type in (("0999", "購"), ("0999P", "售")):
            try:
                params = {"response": "json", "type": w_code}
                if date_param:
                    params["date"] = date_param
                resp = requests.get(CONFIG["TWSE_MI_INDEX_URL"], params=params, headers=headers, timeout=30)
                resp.raise_for_status()
                parsed = parse_twse_mi_index_warrants(resp.json(), w_type)
                twse_rows.extend(parsed)
                time.sleep(0.35)
            except Exception as e:
                print(f"⚠️ TWSE MI_INDEX ({w_code}) 備援失敗: {e}")
        print(f"⚡ TWSE MI_INDEX 備援取得有量權證合約: {len(twse_rows)} 筆")

    all_rows.extend(twse_rows)

    # 2) TPEx 上櫃權證：OpenAPI mopsfin_t187ap42_O
    try:
        resp = requests.get(CONFIG["TPEX_WARRANT_OPENAPI_URL"], headers=headers, timeout=35)
        resp.raise_for_status()
        raw = resp.json()
        if isinstance(raw, list) and len(raw) > 0:
            tpex_rows = parse_warrant_openapi_rows(raw, "TPEx mopsfin_t187ap42_O")
            all_rows.extend(tpex_rows)
    except Exception as e:
        print(f"⚠️ TPEx mopsfin_t187ap42_O 讀取異常 ({e})，將略過上櫃權證")

    return all_rows


def aggregate_warrants_from_rows(warrant_rows: list[dict], name_to_id: dict[str, str]) -> dict[str, dict]:
    """
    將全市場有量認購／認售權證歸戶至對應標的股票，
    計算總成交額（萬）、認購占比（%）、單檔最大成交額與前 3 大熱門合約明細。
    """
    if not warrant_rows or not name_to_id:
        return {}

    sorted_names = sorted(name_to_id.keys(), key=len, reverse=True)
    agg: dict[str, dict] = {}

    for row in warrant_rows:
        w_name = row["name"]
        w_type = row.get("wType", "")
        if w_type not in ("購", "售"):
            m = WARRANT_TYPE_RE.search(w_name)
            if not m:
                continue
            w_type = m.group(1)

        tval = row["tradeVal"]
        if np.isnan(tval) or tval <= 0:
            continue

        matched_sid = row.get("underlyingId") or None
        if not matched_sid:
            for stock_name in sorted_names:
                if not w_name.startswith(stock_name):
                    continue
                rest = w_name[len(stock_name):]
                if len(rest) >= 4 and (
                    rest[:2] in TW_WARRANT_ISSUERS
                    or re.match(r"^[\u4e00-\u9fff]{2,4}[0-9A-Z]{2}(購|售)\d{2}[A-Z]?$", rest)
                ):
                    matched_sid = name_to_id[stock_name]
                    break

        if not matched_sid:
            continue

        bucket = agg.setdefault(
            matched_sid,
            {"callVal": 0.0, "putVal": 0.0, "callCnt": 0, "putCnt": 0, "contracts": []},
        )
        if w_type == "購":
            bucket["callVal"] += tval
            bucket["callCnt"] += 1
        else:
            bucket["putVal"] += tval
            bucket["putCnt"] += 1

        bucket["contracts"].append([
            row["code"],
            w_name,
            w_type,
            round(tval / 10_000.0, 1),
            row.get("close", 0.0),
        ])

    result = {}
    for sid, b in agg.items():
        total_val = b["callVal"] + b["putVal"]
        call_ratio = round((b["callVal"] / total_val) * 100.0, 1) if total_val > 0 else 0.0
        top_contracts = sorted(b["contracts"], key=lambda x: x[3], reverse=True)[:3]
        max_single_wan = top_contracts[0][3] if top_contracts else 0.0
        result[sid] = {
            "totalWan": round(total_val / 10_000.0, 1),
            "callWan": round(b["callVal"] / 10_000.0, 1),
            "putWan": round(b["putVal"] / 10_000.0, 1),
            "callRatio": call_ratio,
            "callCnt": b["callCnt"],
            "putCnt": b["putCnt"],
            "maxSingleWan": max_single_wan,
            "topContracts": top_contracts,
        }
    return result


def fetch_liquid_stocks_and_warrants(
    min_money: float, max_stocks: int, exclude_etf: bool = True
) -> tuple[list[dict], dict, dict[str, dict], dict[str, float], dict[str, float], list[list]]:
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    records = []
    market_dates = {"twse": "", "tpex": ""}
    name_to_id: dict[str, str] = {}
    all_vol_lots: dict[str, float] = {}
    all_val_k: dict[str, float] = {}
    stock_index_map: dict[str, list] = {}
    popular_etfs = {
        "0050", "0056", "00878", "006208", "00919", "00929", "00713",
        "00631L", "00675L", "00940", "00939", "0052", "00881", "00922", "00981A",
    }

    def _register_stock_name(sid: str, name: str):
        clean_name = name.strip()
        if len(clean_name) >= 2:
            name_to_id[clean_name] = sid
            alias = clean_name.replace("-KY", "").replace("*", "").strip()
            if len(alias) >= 2 and alias not in name_to_id:
                name_to_id[alias] = sid

    def _clean_px(v: float, fallback: float) -> float:
        return round(v, 2) if (not np.isnan(v) and v > 0) else round(fallback, 2)

    def _put_index_entry(sid: str, name: str, mkt_flag: int, close_px: float, chg_val: float, trade_val: float):
        if not sid or not name or np.isnan(close_px) or close_px <= 0:
            return
        chg_f = 0.0 if np.isnan(chg_val) else float(chg_val)
        prev_px = float(close_px) - chg_f
        chg_pct = round((chg_f / prev_px) * 100.0, 2) if prev_px > 0 else 0.0
        val_yi = 0.0 if np.isnan(trade_val) or trade_val < 0 else round(float(trade_val) / 1e8, 2)
        stock_index_map[sid] = [sid, name, mkt_flag, round(float(close_px), 2), chg_pct, val_yi]

    # 1) TWSE 上市普通股（官方收盤價含 13:30 最後一盤撮合價）
    twse_rows = []
    for _attempt in range(4):
        try:
            resp_twse = requests.get(CONFIG["TWSE_OPENAPI_URL"], headers=headers, timeout=60)
            resp_twse.raise_for_status()
            twse_rows = resp_twse.json()
            break
        except Exception as e:
            print(f"TWSE OpenAPI attempt {_attempt + 1}/4 failed: {e}")
            if _attempt < 3:
                time.sleep(5 * (_attempt + 1))
    for row in twse_rows:
        sid = str(get_any(row, ["Code", "證券代號"], "")).strip()
        name = str(get_any(row, ["Name", "證券名稱"], "")).strip()
        d_str = parse_roc_date(get_any(row, ["Date", "日期"], ""))
        if d_str and d_str > market_dates["twse"]:
            market_dates["twse"] = d_str
        trade_val = parse_number(get_any(row, ["TradeValue", "成交金額"]))
        close_px = parse_number(get_any(row, ["ClosingPrice", "收盤價"]))
        tv_sh = parse_number(get_any(row, ["TradeVolume", "成交股數"]))
        chg_val = parse_number(get_any(row, ["Change", "漲跌價差"]))
        if sid and not np.isnan(tv_sh) and tv_sh > 0:
            all_vol_lots[sid] = tv_sh / 1000.0
        if sid and not np.isnan(trade_val) and trade_val > 0:
            all_val_k[sid] = trade_val / 1000.0

        if ORDINARY_STOCK_RE.match(sid) or sid in popular_etfs:
            _put_index_entry(sid, name, 0, close_px, chg_val, trade_val)

        if ORDINARY_STOCK_RE.match(sid):
            _register_stock_name(sid, name)
            if not np.isnan(trade_val) and not np.isnan(close_px) and close_px > 0 and trade_val >= min_money:
                open_px = parse_number(get_any(row, ["OpeningPrice", "開盤價"]))
                high_px = parse_number(get_any(row, ["HighestPrice", "最高價"]))
                low_px = parse_number(get_any(row, ["LowestPrice", "最低價"]))
                vol_shares = parse_number(get_any(row, ["TradeVolume", "成交股數"]))
                records.append({
                    "id": sid,
                    "name": name,
                    "market": "twse",
                    "valYi": round(trade_val / 1e8, 2),
                    "openapiOpen": _clean_px(open_px, close_px),
                    "openapiHigh": _clean_px(high_px, close_px),
                    "openapiLow": _clean_px(low_px, close_px),
                    "openapiClose": round(close_px, 2),
                    "openapiChange": None if np.isnan(chg_val) else round(chg_val, 2),
                    "openapiVolShares": 0.0 if np.isnan(vol_shares) else vol_shares,
                    "openapiDate": d_str,
                })

    # 2) TPEx 上櫃普通股（官方收盤價含 13:30 最後一盤撮合價）
    tpex_rows = []
    for _attempt in range(4):
        try:
            resp_tpex = requests.get(CONFIG["TPEX_OPENAPI_URL"], headers=headers, timeout=60)
            resp_tpex.raise_for_status()
            tpex_rows = resp_tpex.json()
            break
        except Exception as e:
            print(f"TPEx OpenAPI attempt {_attempt + 1}/4 failed: {e}")
            if _attempt < 3:
                time.sleep(5 * (_attempt + 1))
    for row in tpex_rows:
        sid = str(get_any(row, ["SecuritiesCompanyCode", "代號"], "")).strip()
        name = str(get_any(row, ["CompanyName", "名稱"], "")).strip()
        d_str = parse_roc_date(get_any(row, ["Date", "資料日期"], ""))
        if d_str and d_str > market_dates["tpex"]:
            market_dates["tpex"] = d_str
        trade_val = parse_number(get_any(row, ["TransactionAmount", "成交金額(元)"]))
        close_px = parse_number(get_any(row, ["Close", "收盤"]))
        tv_sh = parse_number(get_any(row, ["TradingShares", "成交股數"]))
        chg_val = parse_number(get_any(row, ["Change", "漲跌"]))
        if sid and not np.isnan(tv_sh) and tv_sh > 0:
            all_vol_lots[sid] = tv_sh / 1000.0
        if sid and not np.isnan(trade_val) and trade_val > 0:
            all_val_k[sid] = trade_val / 1000.0

        if ORDINARY_STOCK_RE.match(sid) or sid in popular_etfs:
            _put_index_entry(sid, name, 1, close_px, chg_val, trade_val)

        if ORDINARY_STOCK_RE.match(sid):
            _register_stock_name(sid, name)
            if not np.isnan(trade_val) and not np.isnan(close_px) and close_px > 0 and trade_val >= min_money:
                open_px = parse_number(get_any(row, ["Open", "開盤"]))
                high_px = parse_number(get_any(row, ["High", "最高"]))
                low_px = parse_number(get_any(row, ["Low", "最低"]))
                vol_shares = parse_number(get_any(row, ["TradingShares", "成交股數"]))
                records.append({
                    "id": sid,
                    "name": name,
                    "market": "tpex",
                    "valYi": round(trade_val / 1e8, 2),
                    "openapiOpen": _clean_px(open_px, close_px),
                    "openapiHigh": _clean_px(high_px, close_px),
                    "openapiLow": _clean_px(low_px, close_px),
                    "openapiClose": round(close_px, 2),
                    "openapiChange": None if np.isnan(chg_val) else round(chg_val, 2),
                    "openapiVolShares": 0.0 if np.isnan(vol_shares) else vol_shares,
                    "openapiDate": d_str,
                })

    # 3) 抓取 TWSE / TPEx 官方獨立權證每日成交資料檔並歸戶至標的股
    valid_dates = [d for d in market_dates.values() if d]
    latest_d = max(valid_dates) if valid_dates else ""
    warrant_rows = fetch_official_warrant_rows(latest_d)
    warrant_map = aggregate_warrants_from_rows(warrant_rows, name_to_id)

    records.sort(key=lambda x: x["valYi"], reverse=True)
    all_stock_index = sorted(stock_index_map.values(), key=lambda x: x[5], reverse=True)
    return records[:max_stocks], market_dates, warrant_map, all_vol_lots, all_val_k, all_stock_index


# ==============================================================================
# 3. 官方免費 OpenAPI：全市場融資融券餘額、單日增減、使用率與券資比
# ==============================================================================
def parse_margin_rows(rows: list[dict], is_tpex: bool = False) -> dict[str, dict]:
    out = {}
    for row in rows:
        sid = str(get_any(row, [
            "股票代號", "代號", "Code", "SecuritiesCompanyCode"
        ], "")).strip()
        if not ORDINARY_STOCK_RE.match(sid):
            continue

        prev_bal = parse_number(get_any(row, [
            "融資前日餘額", "前資餘額(張)", "前資餘額",
            "MarginPurchasePreviousBalance", "MarginPrevBalance"
        ]))
        today_bal = parse_number(get_any(row, [
            "融資今日餘額", "資餘額", "融資餘額",
            "MarginPurchaseTodayBalance", "MarginPurchaseBalance", "MarginBalance"
        ]))
        m_buy = parse_number(get_any(row, ["融資買進", "資買", "MarginPurchaseBuy"]))
        m_sell = parse_number(get_any(row, ["融資賣出", "資賣", "MarginPurchaseSell"]))
        m_cash = parse_number(get_any(row, ["融資現金償還", "資現償", "MarginPurchaseCashRepayment", "MarginPurchaseRedemption"]))
        m_limit = parse_number(get_any(row, ["融資限額", "資限額", "MarginPurchaseLimit", "MarginPurchaseQuota"]))
        short_bal = parse_number(get_any(row, [
            "融券今日餘額", "券餘額", "融券餘額",
            "ShortSaleTodayBalance", "ShortSaleBalance"
        ]))

        if np.isnan(today_bal):
            continue

        if not np.isnan(prev_bal):
            m_chg = today_bal - prev_bal
        elif not np.isnan(m_buy) and not np.isnan(m_sell):
            m_chg = m_buy - m_sell - (0.0 if np.isnan(m_cash) else m_cash)
        else:
            m_chg = 0.0

        usage = round((today_bal / m_limit) * 100.0, 2) if (not np.isnan(m_limit) and m_limit > 0) else 0.0
        s_bal = 0 if np.isnan(short_bal) else int(round(short_bal))
        short_ratio = round((s_bal / today_bal) * 100.0, 2) if today_bal > 0 else 0.0

        out[sid] = {
            "bal": int(round(today_bal)),
            "chg": int(round(m_chg)),
            "limit": 0 if np.isnan(m_limit) else int(round(m_limit)),
            "usage": usage,
            "shortBal": s_bal,
            "shortRatio": short_ratio,
        }
    return out


def fetch_official_margin_map() -> dict[str, dict]:
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    merged = {}

    for label, url, is_tpex in (
        ("TWSE", CONFIG["TWSE_MARGIN_URL"], False),
        ("TPEx", CONFIG["TPEX_MARGIN_URL"], True),
    ):
        try:
            resp = requests.get(url, headers=headers, timeout=25)
            resp.raise_for_status()
            payload = resp.json()
            if isinstance(payload, list):
                parsed = parse_margin_rows(payload, is_tpex=is_tpex)
                merged.update(parsed)
                print(f"💳 取得 {label} 官方融資融券: {len(parsed)} 檔")
        except Exception as e:
            print(f"⚠️ 無法取得 {label} 融資融券 ({e})，將略過或延用快取")

    return merged


# ==============================================================================
# 4. FinMind 免費 API 客戶端（拆分外資／投信／自營自行／自營避險＋連買天數）
# ==============================================================================
class FinMindFreeClient:
    def __init__(self, token: str, url: str):
        self.url = url
        self.request_count = 0
        self.rate_limited = False
        self.session = requests.Session()
        if token:
            self.session.headers.update({"Authorization": f"Bearer {token}"})

    def get_dataset(self, dataset: str, data_id: str = None, start_date: str = None, end_date: str = None) -> pd.DataFrame:
        if self.rate_limited:
            return pd.DataFrame()
        params = {"dataset": dataset}
        if data_id:
            params["data_id"] = data_id
        if start_date:
            params["start_date"] = start_date
        if end_date:
            params["end_date"] = end_date

        resp = self.session.get(self.url, params=params, timeout=25)
        self.request_count += 1
        if resp.status_code in (402, 429):
            print(f"⚠️ FinMind 達到每小時請求上限 (HTTP {resp.status_code})，後續將保留已取得資料。")
            self.rate_limited = True
            return pd.DataFrame()
        if resp.status_code == 403:
            return pd.DataFrame()
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("status") != 200:
            return pd.DataFrame()
        data = payload.get("data", [])
        return pd.DataFrame(data) if data else pd.DataFrame()


def fetch_industry_map(client: FinMindFreeClient) -> dict:
    try:
        df = client.get_dataset("TaiwanStockInfo")
        if not df.empty and "stock_id" in df.columns and "industry_category" in df.columns:
            df = df.drop_duplicates(subset=["stock_id"])
            return dict(zip(df["stock_id"].astype(str), df["industry_category"].astype(str)))
    except Exception as e:
        print(f"ℹ️ 無法取得產業分類表，將改用市場別標示: {e}")
    return {}


def compute_signed_streak(values: list[float]) -> int:
    """正數=連續買超天數、負數=連續賣超天數、0=無買賣"""
    if not values:
        return 0
    last = values[-1]
    if last == 0:
        return 0
    sign = 1 if last > 0 else -1
    streak = 0
    for v in reversed(values):
        if (sign > 0 and v > 0) or (sign < 0 and v < 0):
            streak += 1
        else:
            break
    return sign * streak


def parse_institutional_df(df: pd.DataFrame, daily_dates: list[str]) -> dict:
    empty_series = [[0, 0, 0, 0] for _ in daily_dates]
    default_out = {
        "instDaily": empty_series,
        "foreign1dLots": 0,
        "trust1dLots": 0,
        "hedge1dLots": 0,
        "foreign5dLots": 0,
        "trust5dLots": 0,
        "dealerSelf5dLots": 0,
        "hedge5dLots": 0,
        "dealer5dLots": 0,
        "foreignDays": 0,
        "trustDays": 0,
    }
    if df.empty or not daily_dates:
        return default_out

    work = df.copy()
    work["net_lots"] = (
        pd.to_numeric(work["buy"], errors="coerce").fillna(0)
        - pd.to_numeric(work["sell"], errors="coerce").fillna(0)
    ) / 1000.0

    def _cat(name):
        if name in ("Foreign_Investor", "Foreign_Dealer_Self"):
            return "F"
        if name == "Investment_Trust":
            return "T"
        if name == "Dealer_Hedging":
            return "DH"
        return "DS"

    work["cat"] = work["name"].map(_cat)
    piv = work.pivot_table(index="date", columns="cat", values="net_lots", aggfunc="sum", fill_value=0.0)
    for col in ("F", "T", "DS", "DH"):
        if col not in piv.columns:
            piv[col] = 0.0

    aligned = []
    for d in daily_dates:
        if d in piv.index:
            r = piv.loc[d]
            aligned.append([
                int(round(r["F"])),
                int(round(r["T"])),
                int(round(r["DS"])),
                int(round(r["DH"])),
            ])
        else:
            aligned.append([0, 0, 0, 0])

    valid_dates = sorted(piv.index.tolist())
    last1 = piv.loc[valid_dates[-1]] if valid_dates else None
    last5 = piv.loc[valid_dates[-5:]] if valid_dates else pd.DataFrame(columns=["F", "T", "DS", "DH"])

    f5 = int(round(last5["F"].sum())) if not last5.empty else 0
    t5 = int(round(last5["T"].sum())) if not last5.empty else 0
    ds5 = int(round(last5["DS"].sum())) if not last5.empty else 0
    dh5 = int(round(last5["DH"].sum())) if not last5.empty else 0

    foreign_days = compute_signed_streak([float(piv.loc[d, "F"]) for d in valid_dates])
    trust_days = compute_signed_streak([float(piv.loc[d, "T"]) for d in valid_dates])

    return {
        "instDaily": aligned,
        "foreign1dLots": int(round(last1["F"])) if last1 is not None else 0,
        "trust1dLots": int(round(last1["T"])) if last1 is not None else 0,
        "hedge1dLots": int(round(last1["DH"])) if last1 is not None else 0,
        "foreign5dLots": f5,
        "trust5dLots": t5,
        "dealerSelf5dLots": ds5,
        "hedge5dLots": dh5,
        "dealer5dLots": ds5 + dh5,
        "foreignDays": foreign_days,
        "trustDays": trust_days,
    }


def fetch_institutional_series(
    client: FinMindFreeClient, stock_id: str, daily_dates: list[str], start_date: str, end_date: str
) -> dict:
    if client.rate_limited or not daily_dates:
        return parse_institutional_df(pd.DataFrame(), daily_dates)
    try:
        df = client.get_dataset("TaiwanStockInstitutionalInvestorsBuySell", stock_id, start_date, end_date)
        time.sleep(CONFIG["FINMIND_SLEEP_SEC"])
        return parse_institutional_df(df, daily_dates)
    except Exception:
        return parse_institutional_df(pd.DataFrame(), daily_dates)


# ==============================================================================
# 5. 多週期 K 線轉換、官方收盤價校正與日/週/法人動能計算引擎
# ==============================================================================
def daily_to_weekly(df_daily: pd.DataFrame) -> pd.DataFrame:
    df = df_daily.copy()
    df["dt"] = pd.to_datetime(df["date"])
    df = df.set_index("dt").sort_index()
    weekly = safe_resample(df, "W-FRI").dropna(subset=["close"]).reset_index()
    weekly["date"] = weekly["dt"].dt.strftime("%Y-%m-%d")
    return weekly


def daily_to_monthly(df_daily: pd.DataFrame) -> pd.DataFrame:
    df = df_daily.copy()
    df["dt"] = pd.to_datetime(df["date"])
    df = df.set_index("dt").sort_index()
    monthly = safe_resample(df, "ME").dropna(subset=["close"]).reset_index()
    monthly["date"] = monthly["dt"].dt.strftime("%Y-%m-%d")
    return monthly


def df_daily_to_compact_bars(df: pd.DataFrame, keep_n: int) -> tuple[list, list]:
    sub = df.tail(keep_n).copy()
    bars = []
    dates = []
    for _, r in sub.iterrows():
        d_str = str(r["date"])[:10]
        dt = datetime.strptime(d_str, "%Y-%m-%d").replace(hour=13, minute=30, tzinfo=TW_TZ)
        ts_ms = int(dt.timestamp() * 1000)
        vol_raw = float(r["volume"])
        vol_lots = int(round(vol_raw / 1000.0)) if vol_raw > 50000 else int(round(vol_raw))
        bars.append([
            ts_ms,
            round(float(r["open"]), 2),
            round(float(r["high"]), 2),
            round(float(r["low"]), 2),
            round(float(r["close"]), 2),
            max(0, vol_lots),
        ])
        dates.append(d_str)
    return bars, dates


def resolve_official_price_and_calibrate(
    item: dict,
    bars_d: list,
    bars_w: list,
    bars_m: list,
    bars_30m: list,
    bars_60m: list,
) -> tuple[float, float]:
    """
    核心報價校正邏輯：
    1. 若官方 OpenAPI 日期 == 日線最後一根日期，強制以證交所／櫃買官方收盤價（含 13:30 最後一盤）為準，
       同步校正日/週/月線及同日最後一根 30m/60m K 棒收盤價。
    2. 僅在盤中新交易日（yfinance 30m 日期嚴格大於官方日線日期）時，採用 yfinance 盤中即時價。
    """
    last_d_dt = datetime.fromtimestamp(bars_d[-1][0] / 1000.0, tz=TW_TZ).strftime("%Y-%m-%d")
    oa_date = item.get("openapiDate") or ""
    oa_close = float(item.get("openapiClose") or 0.0)
    oa_open = float(item.get("openapiOpen") or oa_close)
    oa_high = float(item.get("openapiHigh") or oa_close)
    oa_low = float(item.get("openapiLow") or oa_close)
    oa_chg = item.get("openapiChange")

    if oa_close > 0 and oa_date == last_d_dt:
        bars_d[-1][1] = oa_open
        bars_d[-1][2] = max(oa_high, oa_open, oa_close)
        bars_d[-1][3] = min(oa_low, oa_open, oa_close)
        bars_d[-1][4] = oa_close
        if bars_w:
            bars_w[-1][4] = oa_close
            bars_w[-1][2] = max(bars_w[-1][2], oa_close)
            bars_w[-1][3] = min(bars_w[-1][3], oa_close)
        if bars_m:
            bars_m[-1][4] = oa_close
            bars_m[-1][2] = max(bars_m[-1][2], oa_close)
            bars_m[-1][3] = min(bars_m[-1][3], oa_close)

    latest_daily_close = bars_d[-1][4]
    prev_daily_close = bars_d[-2][4] if len(bars_d) >= 2 else latest_daily_close

    if oa_close > 0 and oa_date == last_d_dt and oa_chg is not None:
        calc_prev = round(oa_close - float(oa_chg), 2)
        if calc_prev > 0:
            prev_daily_close = calc_prev

    latest_price = latest_daily_close
    prev_close = prev_daily_close

    if bars_30m:
        last_30m_dt = datetime.fromtimestamp(bars_30m[-1][0] / 1000.0, tz=TW_TZ).strftime("%Y-%m-%d")
        if last_30m_dt > last_d_dt:
            latest_price = bars_30m[-1][4]
            prev_close = latest_daily_close
        elif last_30m_dt == last_d_dt and oa_close > 0 and oa_date == last_d_dt:
            bars_30m[-1][4] = oa_close
            bars_30m[-1][2] = max(bars_30m[-1][2], oa_close)
            bars_30m[-1][3] = min(bars_30m[-1][3], oa_close)

    if bars_60m and oa_close > 0 and oa_date == last_d_dt:
        last_60m_dt = datetime.fromtimestamp(bars_60m[-1][0] / 1000.0, tz=TW_TZ).strftime("%Y-%m-%d")
        if last_60m_dt == last_d_dt:
            bars_60m[-1][4] = oa_close
            bars_60m[-1][2] = max(bars_60m[-1][2], oa_close)
            bars_60m[-1][3] = min(bars_60m[-1][3], oa_close)

    return round(latest_price, 2), round(prev_close, 2)


def compute_momentum_metrics(
    bars_d: list, bars_w: list, inst_info: dict, val_yi: float, inst_5d_yi: float
) -> dict:
    """
    計算台股動能三軸指標（對應動能節奏看板）：
    - 日動能 (daily, dailyDelta, strongStreak, weakStreak)
    - 週動能 (weekly, weeklyDelta)
    - 法人動能 (inst, foreignDays, trustDays)
    """
    def _bar_mom_series(bars: list, short_w: int = 5, long_w: int = 20) -> list[float]:
        n = len(bars)
        if n < long_w + 1:
            return []
        closes = np.array([b[4] for b in bars], dtype=float)
        vols = np.array([b[5] for b in bars], dtype=float)
        scores = []
        start_i = max(long_w, n - 12)
        for i in range(start_i, n):
            c0 = closes[i]
            r1 = ((c0 / closes[i - 1]) - 1.0) * 100.0 if closes[i - 1] > 0 else 0.0
            r3 = ((c0 / closes[i - 3]) - 1.0) * 100.0 if i >= 3 and closes[i - 3] > 0 else r1
            r5 = ((c0 / closes[i - 5]) - 1.0) * 100.0 if i >= 5 and closes[i - 5] > 0 else r3
            ma_s = float(np.mean(closes[i - short_w + 1:i + 1]))
            ma_l = float(np.mean(closes[i - long_w + 1:i + 1]))
            bias_s = ((c0 / ma_s) - 1.0) * 100.0 if ma_s > 0 else 0.0
            bias_l = ((c0 / ma_l) - 1.0) * 100.0 if ma_l > 0 else 0.0
            v_ma5 = float(np.mean(vols[max(0, i - 4):i + 1]))
            v_ratio = min(3.5, max(0.3, (vols[i] / v_ma5) if v_ma5 > 0 else 1.0))
            v_boost = 0.9 * (v_ratio - 1.0) * (1.0 if r1 >= 0 else -1.0)
            # 強勢鎖漲停/急拉常因提早鎖單而量縮，不倒扣量能分數
            if r1 >= 6.5 and v_boost < 0:
                v_boost = 0.0
            elif r1 <= -6.5 and v_boost > 0:
                v_boost = 0.0
            score = 0.38 * r1 + 0.20 * r3 + 0.12 * r5 + 0.22 * bias_s + 0.12 * bias_l + v_boost
            scores.append(round(float(score), 2))
        return scores

    d_scores = _bar_mom_series(bars_d, 5, 20)
    w_scores = _bar_mom_series(bars_w, 5, 20)

    d_val = d_scores[-1] if d_scores else 0.0
    d_delta = round(d_scores[-1] - d_scores[-2], 2) if len(d_scores) >= 2 else 0.0

    # 計算強勢動能連榜天數（>= 6.0 觸發「新」上榜）與弱勢連榜天數（<= -6.0）
    strong_streak = 0
    for s in reversed(d_scores):
        if s >= 6.0:
            strong_streak += 1
        else:
            break

    weak_streak = 0
    for s in reversed(d_scores):
        if s <= -6.0:
            weak_streak += 1
        else:
            break

    w_val = w_scores[-1] if w_scores else 0.0
    w_delta = round(w_scores[-1] - w_scores[-2], 2) if len(w_scores) >= 2 else 0.0

    # 法人動能：外資連買/連賣 + 投信連買 + 5日法人買超佔成交值力道 + 自營避險
    f_days = int(inst_info.get("foreignDays", 0))
    t_days = int(inst_info.get("trustDays", 0))
    hedge_1d = int(inst_info.get("hedge1dLots", 0))
    inst_ratio = (inst_5d_yi / max(1.0, val_yi)) * 10.0
    inst_ratio = max(-8.0, min(8.0, inst_ratio))
    inst_mom = (
        max(-5.0, min(5.0, f_days * 1.1))
        + max(-5.0, min(6.0, t_days * 1.4))
        + inst_ratio
        + (1.2 if hedge_1d >= 50 else (-1.2 if hedge_1d <= -50 else 0.0))
    )

    return {
        "daily": round(d_val, 1),
        "dailyDelta": d_delta,
        "strongStreak": strong_streak,
        "weakStreak": weak_streak,
        "weekly": round(w_val, 1),
        "weeklyDelta": w_delta,
        "inst": round(float(inst_mom), 1),
    }


def build_market_weather(stocks: list[dict]) -> list[dict]:
    """
    彙整高量池近 5 個交易日的市場多空氣象（☀ 偏多 / ☁ 震盪 / 🌧 偏空）
    """
    by_date: dict[str, dict] = {}
    for s in stocks:
        bars = s.get("bars", {}).get("D", [])
        if len(bars) < 6:
            continue
        for i in range(len(bars) - 5, len(bars)):
            dt_str = datetime.fromtimestamp(bars[i][0] / 1000.0, tz=TW_TZ).strftime("%m/%d")
            prev_c = bars[i - 1][4]
            c = bars[i][4]
            if prev_c <= 0:
                continue
            b = by_date.setdefault(dt_str, {"up": 0, "down": 0, "sumPct": 0.0, "n": 0})
            pct = ((c / prev_c) - 1.0) * 100.0
            b["sumPct"] += pct
            b["n"] += 1
            if pct > 0.15:
                b["up"] += 1
            elif pct < -0.15:
                b["down"] += 1

    # 依時間排序取近 5 日
    recent = list(by_date.items())[-5:]
    weather = []
    for dt_str, b in reversed(recent):
        n = max(1, b["n"])
        up_ratio = round((b["up"] / n) * 100.0, 1)
        avg_pct = round(b["sumPct"] / n, 2)
        if up_ratio >= 55 or avg_pct >= 0.6:
            mood = "sun"
        elif up_ratio <= 40 or avg_pct <= -0.6:
            mood = "rain"
        else:
            mood = "cloud"
        weather.append({"date": dt_str, "mood": mood, "upRatio": up_ratio, "avgPct": avg_pct})
    return weather


# ==============================================================================
# 5B. 板塊資金四象限泡泡圖運算引擎（漲潮／輪動／觀望／退潮 ＋ 近5日軌跡回放）
# ==============================================================================
HOT_THEME_STOCK_MAP = {
    # 記憶體 / 模組
    "2408": "記憶體/模組", "2344": "記憶體/模組", "2337": "記憶體/模組", "8299": "記憶體/模組",
    "3260": "記憶體/模組", "4967": "記憶體/模組", "5289": "記憶體/模組", "8271": "記憶體/模組",
    "3006": "記憶體/模組", "8150": "記憶體/模組", "6239": "記憶體/模組",
    # AI伺服器 / 散熱 / 滑軌
    "2382": "AI伺服器/散熱", "3231": "AI伺服器/散熱", "6669": "AI伺服器/散熱", "2356": "AI伺服器/散熱",
    "2317": "AI伺服器/散熱", "2376": "AI伺服器/散熱", "3017": "AI伺服器/散熱", "3324": "AI伺服器/散熱",
    "2421": "AI伺服器/散熱", "3653": "AI伺服器/散熱", "2059": "AI伺服器/散熱", "8210": "AI伺服器/散熱",
    "2308": "AI伺服器/散熱", "2301": "AI伺服器/散熱", "6805": "AI伺服器/散熱",
    # PCB / CCL 載板 / 連接器
    "2383": "PCB/CCL載板", "6274": "PCB/CCL載板", "6213": "PCB/CCL載板", "2368": "PCB/CCL載板",
    "3037": "PCB/CCL載板", "8046": "PCB/CCL載板", "3189": "PCB/CCL載板", "2313": "PCB/CCL載板",
    "2316": "PCB/CCL載板", "4958": "PCB/CCL載板", "3044": "PCB/CCL載板", "1815": "PCB/CCL載板",
    "5349": "PCB/CCL載板", "6191": "PCB/CCL載板", "5469": "PCB/CCL載板", "8358": "PCB/CCL載板",
    "5457": "PCB/CCL載板",
    # 矽光子 / 網通 / 光模組 / PA
    "2345": "網通/高速光模組", "6442": "網通/高速光模組", "3363": "網通/高速光模組", "3163": "網通/高速光模組",
    "4979": "網通/高速光模組", "4908": "網通/高速光模組", "3081": "網通/高速光模組", "6451": "網通/高速光模組",
    "3450": "網通/高速光模組", "3105": "網通/高速光模組", "2455": "網通/高速光模組", "8086": "網通/高速光模組",
    "3491": "網通/高速光模組", "5388": "網通/高速光模組", "6285": "網通/高速光模組", "2332": "網通/高速光模組",
    # 晶圓代工 / IC設計 / 設備
    "2330": "半導體/IC設計", "2454": "半導體/IC設計", "3661": "半導體/IC設計", "3443": "半導體/IC設計",
    "3034": "半導體/IC設計", "2379": "半導體/IC設計", "3529": "半導體/IC設計", "5269": "半導體/IC設計",
    "2303": "半導體/IC設計", "3711": "半導體/IC設計", "2449": "半導體/IC設計", "3131": "半導體/IC設計",
    "3583": "半導體/IC設計", "6187": "半導體/IC設計", "2404": "半導體/IC設計", "6139": "半導體/IC設計",
    "3680": "半導體/IC設計", "6640": "半導體/IC設計", "5443": "半導體/IC設計", "3455": "半導體/IC設計",
    # 重電 / 儲能 / 綠能
    "1519": "重電/儲能系統", "1513": "重電/儲能系統", "1503": "重電/儲能系統", "1514": "重電/儲能系統",
    "1609": "重電/儲能系統", "1605": "重電/儲能系統", "6806": "重電/儲能系統", "6781": "重電/儲能系統",
    "3211": "重電/儲能系統", "4931": "重電/儲能系統",
    # 航運 / 航空
    "2603": "航運/航空", "2609": "航運/航空", "2615": "航運/航空", "2618": "航運/航空",
    "2610": "航運/航空", "2606": "航運/航空", "2637": "航運/航空",
    # 軍工 / 低軌 / 機器人精密件
    "4916": "軍工/精密機構件", "2634": "軍工/精密機構件", "8033": "軍工/精密機構件", "2208": "軍工/精密機構件",
    "2049": "軍工/精密機構件", "2359": "軍工/精密機構件", "4562": "軍工/精密機構件", "4576": "軍工/精密機構件",
    "1590": "軍工/精密機構件", "2354": "軍工/精密機構件", "3019": "軍工/精密機構件", "2374": "軍工/精密機構件",
    # 軟體 / 資服 AI
    "8099": "軟體/資服AI", "6214": "軟體/資服AI", "3029": "軟體/資服AI", "2453": "軟體/資服AI",
}


def resolve_stock_theme(stock_id: str, sector: str) -> str:
    if stock_id in HOT_THEME_STOCK_MAP:
        return HOT_THEME_STOCK_MAP[stock_id]
    s = str(sector or "")
    if "半導體" in s:
        return "半導體/IC設計"
    if "通信" in s or "網路" in s:
        return "網通/高速光模組"
    if "電腦" in s or "週邊" in s:
        return "AI伺服器/散熱"
    if "零組件" in s:
        return "PCB/CCL載板"
    if "光電" in s:
        return "光電/面板光學"
    if "航運" in s:
        return "航運/航空"
    if "電機" in s or "電器" in s or "綠能" in s:
        return "重電/儲能系統"
    if "金融" in s or "保險" in s:
        return "金融保險"
    if "生技" in s or "醫療" in s:
        return "生技醫療"
    if "塑膠" in s or "化學" in s or "化學生技" in s:
        return "石化/特用化學"
    if "鋼鐵" in s or "建材" in s or "營造" in s or "水泥" in s:
        return "鋼鐵/營建傳產"
    if "資訊服務" in s or "數位" in s:
        return "軟體/資服AI"
    return s if s and s not in ("上市", "上櫃") else "其他熱門族群"


def _classify_quadrant(x_val: float, y_val: float) -> str:
    if x_val > 0 and y_val >= 0:
        return "rising"     # 漲潮：加速流入
    if x_val > 0 and y_val < 0:
        return "rotating"   # 輪動：流入但放緩
    if x_val <= 0 and y_val >= 0:
        return "watching"   # 觀望：流出但放緩
    return "ebbing"         # 退潮：加速流出


def build_sector_capital_flows(stocks: list[dict], group_field: str = "sector", replay_days: int = 5) -> dict:
    """
    依各板塊每日法人淨流與量價資金流，計算四象限泡泡圖座標（X=近5日累計資金流 億、Y=今日對比20日均額加速度 億/天），
    並輸出最近 5 個交易日快照供前端「回放」動畫使用。
    """
    # 建立所有個股的日期 -> (instFlowYi, volFlowYi, turnoverYi, pctChg) 對照
    all_dates_set = set()
    stock_daily_maps = []

    for st in stocks:
        bars = st.get("bars", {}).get("D", [])
        inst = st.get("instDaily", [])
        if len(bars) < 6:
            continue
        grp = str(st.get(group_field) or "其他").strip() or "其他"
        dmap = {}
        n_b = len(bars)
        n_i = len(inst)
        start_idx = max(1, n_b - 26)
        for i in range(start_idx, n_b):
            dt_str = datetime.fromtimestamp(bars[i][0] / 1000.0, tz=TW_TZ).strftime("%Y-%m-%d")
            close_px = float(bars[i][4])
            prev_px = float(bars[i - 1][4])
            vol_lots = float(bars[i][5])
            pct = ((close_px / prev_px) - 1.0) * 100.0 if prev_px > 0 else 0.0
            tv_yi = (vol_lots * 1000.0 * close_px) / 1e8
            # 量價方向資金流：以 ±3% 漲跌作為滿額力道權重
            strength = max(-1.0, min(1.0, pct / 3.0))
            vol_flow_yi = tv_yi * strength

            inst_lots = 0.0
            if n_i == n_b:
                r = inst[i]
                inst_lots = float(r[0] + r[1] + r[2] + (r[3] if len(r) >= 4 else 0))
            inst_flow_yi = (inst_lots * 1000.0 * close_px) / 1e8

            dmap[dt_str] = (inst_flow_yi, vol_flow_yi, tv_yi, pct)
            all_dates_set.add(dt_str)

        if dmap:
            stock_daily_maps.append((grp, st["id"], st["name"], st.get("valYi", 0.0), dmap))

    sorted_dates = sorted(all_dates_set)
    if len(sorted_dates) < 2:
        return {"dates": [], "snapshots": {}}

    target_dates = sorted_dates[-min(replay_days, len(sorted_dates)):]

    # 彙總各板塊每日序列
    group_stocks: dict[str, list] = {}
    for grp, sid, sname, val_yi, dmap in stock_daily_maps:
        group_stocks.setdefault(grp, []).append((sid, sname, val_yi, dmap))

    snapshots = {}
    for snap_dt in target_dates:
        dt_idx = sorted_dates.index(snap_dt)
        win20_dates = sorted_dates[max(0, dt_idx - 19):dt_idx + 1]
        win5_dates = sorted_dates[max(0, dt_idx - 4):dt_idx + 1]

        bubbles = []
        for grp, members in group_stocks.items():
            # 計算該板塊在 win20_dates 每一天的彙總
            inst_by_day = []
            vol_by_day = []
            for d in win20_dates:
                s_inst = 0.0
                s_vol = 0.0
                for _, _, _, dm in members:
                    rec = dm.get(d)
                    if rec:
                        s_inst += rec[0]
                        s_vol += rec[1]
                inst_by_day.append(s_inst)
                vol_by_day.append(s_vol)

            # 近 5 日累計 (X)
            k5 = len(win5_dates)
            inst_x = sum(inst_by_day[-k5:]) if inst_by_day else 0.0
            vol_x = sum(vol_by_day[-k5:]) if vol_by_day else 0.0

            # 今日值 - 近20日平均 (Y = 比平常更偏買 億/天)
            inst_today = inst_by_day[-1] if inst_by_day else 0.0
            inst_avg20 = (sum(inst_by_day) / len(inst_by_day)) if inst_by_day else 0.0
            inst_y = inst_today - inst_avg20

            vol_today = vol_by_day[-1] if vol_by_day else 0.0
            vol_avg20 = (sum(vol_by_day) / len(vol_by_day)) if vol_by_day else 0.0
            vol_y = vol_today - vol_avg20

            # 當日板塊成交總值與上漲家數
            tv_today = 0.0
            up_cnt = 0
            tot_cnt = 0
            pct_sum = 0.0
            for _, _, _, dm in members:
                rec = dm.get(snap_dt)
                if rec:
                    tv_today += rec[2]
                    pct_sum += rec[3]
                    tot_cnt += 1
                    if rec[3] > 0:
                        up_cnt += 1

            if tot_cnt == 0:
                continue

            top_names = [m[1] for m in sorted(members, key=lambda x: x[2], reverse=True)[:3]]
            bubbles.append({
                "name": grp,
                "cnt": len(members),
                "tvYi": round(tv_today, 1),
                "avgPct": round(pct_sum / max(1, tot_cnt), 2),
                "upRatio": round((up_cnt / max(1, tot_cnt)) * 100.0, 0),
                "ix": round(inst_x, 2),
                "iy": round(inst_y, 2),
                "i1d": round(inst_today, 2),
                "iq": _classify_quadrant(inst_x, inst_y),
                "vx": round(vol_x, 2),
                "vy": round(vol_y, 2),
                "v1d": round(vol_today, 2),
                "vq": _classify_quadrant(vol_x, vol_y),
                "top": top_names,
            })

        # 依成交金額排序，保留前 18 大主要板塊避免畫面過於擁擠
        bubbles.sort(key=lambda b: b["tvYi"], reverse=True)
        snapshots[snap_dt] = bubbles[:18]

    return {"dates": target_dates, "snapshots": snapshots}


def fetch_yfinance_intraday_compact(stock_id: str, market: str, freq: str, keep_n: int) -> list:
    suffix = ".TWO" if market == "tpex" else ".TW"
    interval = "30m" if freq == "30m" else "60m"
    period = "1mo" if freq == "30m" else "2mo"
    try:
        hist = yf.Ticker(f"{stock_id}{suffix}").history(period=period, interval=interval, auto_adjust=False)
        if hist.empty:
            return []
        if isinstance(hist.columns, pd.MultiIndex):
            hist.columns = hist.columns.get_level_values(0)
        hist = hist.reset_index()
        time_col = "Datetime" if "Datetime" in hist.columns else hist.columns[0]
        hist = hist.rename(columns={
            time_col: "dt", "Open": "open", "High": "high",
            "Low": "low", "Close": "close", "Volume": "volume",
        })
        dt_series = pd.to_datetime(hist["dt"])
        if dt_series.dt.tz is None:
            dt_series = dt_series.dt.tz_localize(TW_TZ)
        else:
            dt_series = dt_series.dt.tz_convert(TW_TZ)
        hist["dt"] = dt_series
        hist = hist.dropna(subset=["close"])
        hist = hist[hist["close"] > 0].sort_values("dt").tail(keep_n)

        bars = []
        for _, r in hist.iterrows():
            ts_ms = int(r["dt"].timestamp() * 1000)
            vol_lots = int(round(float(r["volume"]) / 1000.0))
            bars.append([
                ts_ms,
                round(float(r["open"]), 2),
                round(float(r["high"]), 2),
                round(float(r["low"]), 2),
                round(float(r["close"]), 2),
                max(0, vol_lots),
            ])
        return bars
    except Exception:
        return []


# ==============================================================================
# 6. 快取與滾動 5 日紀錄更新（融資與權證皆累積跨日延續天數）
# ==============================================================================
def load_existing_cache(filepath: str) -> dict:
    if not os.path.exists(filepath):
        return {}
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def update_rolling_margin(prev_rec: dict | None, latest_margin: dict | None, market_date: str) -> dict:
    prev_hist = list((prev_rec or {}).get("margin", {}).get("hist", []))
    prev_m = (prev_rec or {}).get("margin", {})

    if latest_margin:
        hist = [h for h in prev_hist if h and h[0] != market_date]
        hist.append([market_date, latest_margin["bal"], latest_margin["chg"]])
        hist = hist[-5:]

        chg_5d = sum(h[2] for h in hist)
        dec_streak = 0
        for h in reversed(hist):
            if h[2] < 0:
                dec_streak += 1
            else:
                break

        return {
            "bal": latest_margin["bal"],
            "chg": latest_margin["chg"],
            "chg5d": int(chg_5d),
            "decDays": dec_streak,
            "limit": latest_margin["limit"],
            "usage": latest_margin["usage"],
            "shortBal": latest_margin["shortBal"],
            "shortRatio": latest_margin["shortRatio"],
            "hist": hist,
        }

    if prev_m:
        return prev_m

    return {
        "bal": 0, "chg": 0, "chg5d": 0, "decDays": 0,
        "limit": 0, "usage": 0.0, "shortBal": 0, "shortRatio": 0.0, "hist": [],
    }


def update_rolling_warrant(prev_rec: dict | None, latest_w: dict | None, market_date: str, val_yi: float) -> dict:
    prev_hist = list((prev_rec or {}).get("warrant", {}).get("hist", []))
    w = latest_w or {
        "totalWan": 0.0, "callWan": 0.0, "putWan": 0.0,
        "callRatio": 0.0, "callCnt": 0, "putCnt": 0,
        "maxSingleWan": 0.0, "topContracts": [],
    }

    hist = [h for h in prev_hist if h and h[0] != market_date]
    hist.append([market_date, w["totalWan"]])
    hist = hist[-5:]

    avg_wan = (sum(h[1] for h in hist) / len(hist)) if hist else 0.0
    vol_ratio = round(w["totalWan"] / avg_wan, 2) if avg_wan > 0 else (1.0 if w["totalWan"] > 0 else 0.0)
    to_stock_pct = round((w["totalWan"] / (val_yi * 10000.0)) * 100.0, 2) if val_yi > 0 else 0.0

    # 計算權證跨日延續活躍天數（單日成交額 >= 300 萬元）
    hot_streak = 0
    for h in reversed(hist):
        if h[1] >= 300.0:
            hot_streak += 1
        else:
            break

    return {
        "totalWan": w["totalWan"],
        "callWan": w["callWan"],
        "putWan": w["putWan"],
        "callRatio": w["callRatio"],
        "callCnt": w["callCnt"],
        "putCnt": w["putCnt"],
        "maxSingleWan": w.get("maxSingleWan", 0.0),
        "topContracts": w.get("topContracts", []),
        "volRatio": vol_ratio,
        "toStockPct": to_stock_pct,
        "hotStreak": hot_streak,
        "hist": hist,
    }



# ==============================================================================
# 3B. 期交所官方免費 OpenAPI：個股期貨（股期）日成交口數、未平倉 OI 與價差
# ==============================================================================
# 常見熱門個股期貨備援對照表（依期交所官方 stockLists 校正；僅在 stockLists 無法連線時啟用）
BUILTIN_STF_MAP: dict[str, tuple[str, int]] = {
    "CDF": ("2330", 2000), "QFF": ("2330", 100),
    "DVF": ("2454", 2000), "PUF": ("2454", 100),
    "DHF": ("2317", 2000), "FRF": ("2308", 2000), "RVF": ("2308", 100),
    "CCF": ("2303", 2000), "FQF": ("2301", 2000), "DKF": ("2382", 2000),
    "DXF": ("3231", 2000), "RAF": ("3017", 2000), "UHF": ("3017", 100),
    "PTF": ("3324", 2000), "ULF": ("3324", 100), "GHF": ("2376", 2000),
    "SLF": ("2376", 100),  "LQF": ("2356", 2000), "PVF": ("6669", 2000),
    "PWF": ("6669", 100),  "JMF": ("3653", 2000), "RGF": ("3653", 100),
    "CYF": ("2408", 2000), "FZF": ("2344", 2000), "DIF": ("2337", 2000),
    "NWF": ("8299", 2000), "QNF": ("8299", 100),  "NDF": ("3260", 2000),
    "PJF": ("2383", 2000), "SFF": ("2383", 100),  "OVF": ("6274", 2000),
    "IRF": ("3037", 2000), "LYF": ("8046", 2000), "QSF": ("8046", 100),
    "IXF": ("3189", 2000), "FTF": ("2313", 2000), "RKF": ("2368", 2000),
    "VGF": ("2368", 100),  "LUF": ("4958", 2000), "VVF": ("4958", 100),
    "LBF": ("3044", 2000), "OPF": ("2345", 2000), "SEF": ("2345", 100),
    "OTF": ("3081", 2000), "NAF": ("3105", 2000), "QIF": ("3105", 100),
    "GUF": ("2455", 2000), "PRF": ("8086", 2000), "RBF": ("5388", 2000),
    "KGF": ("6285", 2000), "IOF": ("3034", 2000), "QHF": ("3034", 100),
    "GJF": ("2379", 2000), "QGF": ("2379", 100),  "JBF": ("3443", 2000),
    "RWF": ("3443", 100),  "UMF": ("3661", 2000), "UOF": ("3661", 100),
    "PIF": ("3529", 2000), "RSF": ("3529", 100),  "PHF": ("5269", 2000),
    "PNF": ("5269", 100),  "OZF": ("3711", 2000), "VPF": ("3711", 100),
    "GRF": ("2449", 2000), "VOF": ("2449", 100),  "VMF": ("1519", 2000),
    "VNF": ("1519", 100),  "SDF": ("1513", 2000), "UAF": ("1503", 2000),
    "CSF": ("1605", 2000), "CZF": ("2603", 2000), "DAF": ("2609", 2000),
    "QXF": ("2615", 2000), "HSF": ("2618", 2000), "DBF": ("2610", 2000),
    "FFF": ("2049", 2000), "QMF": ("2049", 100),  "EPF": ("1590", 2000),
    "GCF": ("2354", 2000), "IMF": ("3019", 2000), "RCF": ("2634", 2000),
    "OWF": ("6488", 2000), "PBF": ("6488", 100),  "NOF": ("5483", 2000),
    "CEF": ("2881", 2000), "CKF": ("2882", 2000), "CNF": ("2891", 2000),
    "CLF": ("2886", 2000), "DNF": ("2884", 2000), "DOF": ("2885", 2000),
    "CFF": ("1301", 2000), "CAF": ("1303", 2000), "CBF": ("2002", 2000),
}


def fetch_taifex_stf_contract_map(prev_map: dict | None = None) -> dict[str, tuple[str, int]]:
    """
    從期交所 stockLists 取得所有個股期貨契約代碼 -> (標的股票代號, 契約乘數 2000或100) 對照表。
    精準解析「標準型證券股數/受益權單位」欄位（100 / 2,000），避免小型股期被誤判為 2,000 股，
    且官方表解析成功時直接以官方為準，不混入過期舊快取造成錯配。
    """
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        resp = requests.get(CONFIG["TAIFEX_STOCK_LIST_URL"], headers=headers, timeout=22)
        resp.raise_for_status()
        html = resp.text
        fresh_mapping: dict[str, tuple[str, int]] = {}
        for tr_html in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.I | re.S):
            tds = [
                re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", td)).strip()
                for td in re.findall(r"<td[^>]*>(.*?)</td>", tr_html, re.I | re.S)
            ]
            if len(tds) < 4:
                continue
            root_code = ""
            stock_id = ""
            for cell in tds[:6]:
                c_up = cell.strip().upper()
                if not root_code and re.match(r"^[A-Z]{2,3}$", c_up):
                    root_code = c_up
                elif not stock_id and ORDINARY_STOCK_RE.match(c_up):
                    stock_id = c_up
            if not (root_code and stock_id):
                continue
            # 依期交所表格「標準型證券股數/受益權單位」欄位判定乘數（100=小型、2,000=標準）
            mult = 2000
            for cell in tds[4:]:
                norm_num = cell.replace(",", "").strip()
                if norm_num in ("100", "1000", "2000", "10000"):
                    mult = int(norm_num)
                    break
            else:
                if any("小型" in c for c in tds):
                    mult = 100
            fut_code = root_code if (len(root_code) == 3 and root_code.endswith("F")) else f"{root_code}F"
            fresh_mapping[fut_code] = (stock_id, mult)

        if len(fresh_mapping) >= 50:
            mini_cnt = sum(1 for _, m in fresh_mapping.values() if m == 100)
            print(f"📈 解析期交所個股期貨標的對照表: {len(fresh_mapping)} 組契約（其中小型100股 {mini_cnt} 組）")
            return fresh_mapping
    except Exception as e:
        print(f"⚠️ 期交所 stockLists 讀取異常 ({e})，退回內建＋快取個股期貨對照表")

    mapping: dict[str, tuple[str, int]] = dict(BUILTIN_STF_MAP)
    if isinstance(prev_map, dict):
        for k, v in prev_map.items():
            if isinstance(v, (list, tuple)) and len(v) >= 2:
                mapping[str(k).strip().upper()] = (str(v[0]).strip(), int(v[1]))
    return mapping


def fetch_twse_issued_shares_map() -> dict[str, float]:
    """
    從證交所 OpenAPI t187ap03_L 抓取上市公司已發行普通股股數（換算為「億股」，0 FinMind 額度），
    供計算加權指數成分股「正／負貢獻點數」。
    """
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    out: dict[str, float] = {}
    try:
        resp = requests.get(CONFIG["TWSE_COMPANY_INFO_URL"], headers=headers, timeout=25)
        resp.raise_for_status()
        rows = resp.json()
        if not isinstance(rows, list):
            return out
        for r in rows:
            if not isinstance(r, dict):
                continue
            sid = str(get_any(r, ["公司代號", "Code"], "")).strip()
            if not ORDINARY_STOCK_RE.match(sid):
                continue
            sh = parse_number(get_any(r, ["已發行普通股數或TDR原股發行股數", "已發行普通股數"], ""))
            if not np.isnan(sh) and sh > 0:
                out[sid] = round(float(sh) / 1e8, 4)
            else:
                cap = parse_number(get_any(r, ["實收資本額"], ""))
                if not np.isnan(cap) and cap > 0:
                    out[sid] = round((float(cap) / 10.0) / 1e8, 4)
        print(f"🏢 取得證交所上市公司發行股數: {len(out)} 檔")
    except Exception as e:
        print(f"⚠️ 證交所 t187ap03_L 讀取異常 ({e})，將使用內建權值股股本表")
    return out


def fetch_official_stock_futures(
    stf_map: dict[str, tuple[str, int]],
    spot_prices: dict[str, float],
    spot_vol_lots: dict[str, float],
) -> tuple[dict[str, dict], str, dict]:
    """
    從期交所 OpenAPI DailyMarketReportFut 抓取最新一般交易時段個股期貨行情（0 FinMind 額度）：
    - 彙總同標的各到期月份之總成交口數、總未平倉口數 (OI)
    - 取成交量最大之近月主契約計算期貨收盤價、期現價差 (basis / basisPct) 與折合現股張數比 (toSpotPct)
    """
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        resp = requests.get(CONFIG["TAIFEX_FUT_DAILY_URL"], headers=headers, timeout=30)
        resp.raise_for_status()
        rows = resp.json()
    except Exception as e:
        print(f"⚠️ 期交所 DailyMarketReportFut 讀取異常 ({e})，將略過或延用快取")
        return {}, "", {}

    if not isinstance(rows, list) or not rows:
        return {}, "", {}

    fut_date = ""
    by_stock: dict[str, dict] = {}
    tx_info: dict = {}
    best_tx_vol = -1

    for r in rows:
        if not isinstance(r, dict):
            continue
        session_lbl = str(get_any(r, ["TradingSession", "交易時段"], "")).strip()
        if session_lbl and session_lbl != "一般":
            continue

        contract = str(get_any(r, ["Contract", "契約"], "")).strip().upper()
        month_str = str(get_any(r, ["ContractMonth(Week)", "到期月份(週別)"], "")).strip()
        if contract == "TX" and month_str and "/" not in month_str:
            tx_date = parse_roc_date(get_any(r, ["Date", "交易日期"], ""))
            if tx_date and tx_date > fut_date:
                fut_date = tx_date
            tx_vol = parse_number(get_any(r, ["Volume", "成交量"]))
            tx_close = parse_number(get_any(r, ["Last", "Close", "最後成交價", "收盤價"]))
            tx_chg = parse_number(get_any(r, ["Change", "漲跌價"]))
            tx_chg_pct = parse_number(get_any(r, ["%", "Change%", "ChangePercent", "漲跌%"]))
            tv = 0 if np.isnan(tx_vol) else int(round(tx_vol))
            if not np.isnan(tx_close) and tx_close > 0 and tv >= best_tx_vol:
                best_tx_vol = tv
                chg_f = 0.0 if np.isnan(tx_chg) else round(float(tx_chg), 2)
                if (np.isnan(tx_chg_pct) or float(tx_chg_pct) == 0.0) and chg_f != 0.0 and (float(tx_close) - chg_f) > 0:
                    pct_f = round((chg_f / (float(tx_close) - chg_f)) * 100.0, 2)
                else:
                    pct_f = 0.0 if np.isnan(tx_chg_pct) else round(float(tx_chg_pct), 2)
                tx_info = {
                    "txf": round(float(tx_close), 2),
                    "txfChg": chg_f,
                    "txfChgPct": pct_f,
                    "txfDate": tx_date or fut_date,
                }
            continue
        if not contract or contract not in stf_map:
            continue

        # 排除跨月價差單 (含 '/')
        if not month_str or "/" in month_str:
            continue

        d_raw = parse_roc_date(get_any(r, ["Date", "交易日期"], ""))
        if d_raw and d_raw > fut_date:
            fut_date = d_raw

        vol_v = parse_number(get_any(r, ["Volume", "成交量"]))
        oi_v = parse_number(get_any(r, ["OpenInterest", "未沖銷契約數", "未平倉契約數"]))
        close_v = parse_number(get_any(r, ["Last", "Close", "最後成交價", "收盤價"]))
        settle_v = parse_number(get_any(r, ["SettlementPrice", "結算價"]))
        chg_pct_v = parse_number(get_any(r, ["Change%", "漲跌%"]))

        vol_c = 0 if np.isnan(vol_v) else int(round(max(0.0, vol_v)))
        oi_c = 0 if np.isnan(oi_v) else int(round(max(0.0, oi_v)))
        px_c = close_v if (not np.isnan(close_v) and close_v > 0) else (
            settle_v if (not np.isnan(settle_v) and settle_v > 0) else 0.0
        )

        sid, mult = stf_map[contract]
        spot_px_chk = float(spot_prices.get(sid, 0.0))
        # 25% 期現價差防呆護欄：若期貨價與現股價偏離 >25% 視為錯配契約並略過
        if spot_px_chk > 0 and px_c > 0 and abs(px_c - spot_px_chk) / spot_px_chk > 0.25:
            continue

        bucket = by_stock.setdefault(sid, {
            "eqSpotLots": 0.0,
            "eqOiLots": 0.0,
            "contracts": {},
        })

        # 累計折合現股張數（標準股期 1口=2張, 小型股期 1口=0.1張）
        lot_factor = mult / 1000.0
        bucket["eqSpotLots"] += vol_c * lot_factor
        bucket["eqOiLots"] += oi_c * lot_factor

        # 逐契約追蹤成交口數、未平倉與該契約近月收盤價
        c_rec = bucket["contracts"].setdefault(
            contract,
            {
                "code": contract, "mult": mult, "vol": 0, "oi": 0,
                "nearMonth": "", "nearClose": 0.0, "nearChgPct": 0.0, "bestRank": (-1, ""),
            },
        )
        c_rec["vol"] += vol_c
        c_rec["oi"] += oi_c

        c_rank = (vol_c, -len(month_str))
        if px_c > 0 and c_rank > c_rec["bestRank"]:
            c_rec["bestRank"] = c_rank
            c_rec["nearMonth"] = month_str
            c_rec["nearClose"] = round(float(px_c), 2)
            c_rec["nearChgPct"] = 0.0 if np.isnan(chg_pct_v) else round(float(chg_pct_v), 2)

    out: dict[str, dict] = {}
    for sid, b in by_stock.items():
        # 主契約挑選：依實際折合股數流動性 (vol * mult) 為主，平手時優先標準契約 (2000股) 與未平倉
        main_list = list(b["contracts"].values())
        main_list.sort(
            key=lambda x: (x["vol"] * x["mult"], 1 if x["mult"] == 2000 else 0, x["oi"] * x["mult"]),
            reverse=True,
        )
        main_c = main_list[0]

        spot_px = float(spot_prices.get(sid, 0.0))
        near_px = float(main_c["nearClose"] or spot_px)
        if spot_px > 0 and near_px > 0 and abs(near_px - spot_px) / spot_px > 0.25:
            continue
        basis = round(near_px - spot_px, 2) if (spot_px > 0 and near_px > 0) else 0.0
        basis_pct = round(((near_px / spot_px) - 1.0) * 100.0, 2) if (spot_px > 0 and near_px > 0) else 0.0

        spot_lots = float(spot_vol_lots.get(sid, 0.0))
        eq_lots = round(b["eqSpotLots"], 1)
        to_spot_pct = round((eq_lots / spot_lots) * 100.0, 1) if spot_lots > 0 else 0.0

        out[sid] = {
            "code": main_c["code"],
            "mult": main_c["mult"],
            "nearMonth": main_c["nearMonth"],
            "nearClose": near_px,
            "nearChgPct": main_c["nearChgPct"],
            "basis": basis,
            "basisPct": basis_pct,
            "volContracts": int(main_c["vol"]),
            "oiContracts": int(main_c["oi"]),
            "eqSpotLots": eq_lots,
            "eqOiLots": round(b["eqOiLots"], 1),
            "toSpotPct": to_spot_pct,
        }

    print(f"📈 取得期交所個股期貨（股期）有效標的: {len(out)} 檔 (日期: {fut_date or '最新'})")
    return out, fut_date, tx_info


def update_rolling_futures(prev_rec: dict | None, latest_f: dict | None, market_date: str) -> dict:
    """維護近 5 日個股期貨成交口數與未平倉 OI 滾動紀錄，計算爆量倍數 (volRatio) 與 OI 單日增減"""
    prev_f = (prev_rec or {}).get("futures") or {}
    prev_hist = list(prev_f.get("hist") or [])

    if not latest_f:
        if prev_f and prev_f.get("code"):
            return prev_f
        return {
            "code": "", "mult": 2000, "nearMonth": "", "nearClose": 0.0, "nearChgPct": 0.0,
            "basis": 0.0, "basisPct": 0.0, "volContracts": 0, "oiContracts": 0, "oiChg": 0,
            "eqSpotLots": 0.0, "toSpotPct": 0.0, "volRatio": 0.0, "avg5dVol": 0, "hist": [],
        }

    # 若主契約代碼切換（例如標準股期 2000股 <-> 小型股期 100股），重置 5 日均量紀錄避免不同口數基準混算
    code_changed = bool(prev_f.get("code")) and str(prev_f.get("code")).strip().upper() != str(latest_f["code"]).strip().upper()
    if code_changed:
        prev_hist = []

    f_date = market_date or ""
    hist = [h for h in prev_hist if h and h[0] != f_date]
    prev_oi = hist[-1][2] if (hist and len(hist[-1]) >= 3) else (int(latest_f["oiContracts"]) if code_changed else int(prev_f.get("oiContracts") or latest_f["oiContracts"]))
    hist.append([f_date, int(latest_f["volContracts"]), int(latest_f["oiContracts"])])
    hist = hist[-5:]

    avg_vol = (sum(int(h[1]) for h in hist) / len(hist)) if hist else 0.0
    vol_ratio = round(latest_f["volContracts"] / avg_vol, 2) if avg_vol > 0 else (1.0 if latest_f["volContracts"] > 0 else 0.0)
    oi_chg = int(latest_f["oiContracts"]) - int(prev_oi)

    return {
        "code": latest_f["code"],
        "mult": int(latest_f["mult"]),
        "nearMonth": latest_f["nearMonth"],
        "nearClose": latest_f["nearClose"],
        "nearChgPct": latest_f["nearChgPct"],
        "basis": latest_f["basis"],
        "basisPct": latest_f["basisPct"],
        "volContracts": int(latest_f["volContracts"]),
        "oiContracts": int(latest_f["oiContracts"]),
        "oiChg": oi_chg,
        "eqSpotLots": latest_f["eqSpotLots"],
        "toSpotPct": latest_f["toSpotPct"],
        "volRatio": vol_ratio,
        "avg5dVol": int(round(avg_vol)),
        "hist": hist,
    }


# ==============================================================================
# 5C. 市場過熱／恐慌溫度計宏觀數據（^VIX、^VIX3M 期限結構、^TWII 加權乖離、大盤融資）
# ==============================================================================
def _yf_close_series(symbol: str, period: str = "6mo") -> pd.Series:
    try:
        hist = yf.Ticker(symbol).history(period=period, interval="1d", auto_adjust=False)
        if hist is not None and not hist.empty:
            if isinstance(hist.columns, pd.MultiIndex):
                hist.columns = hist.columns.get_level_values(0)
            s = pd.to_numeric(hist["Close"], errors="coerce").dropna()
            s = s[s > 0]
            if len(s) > 0:
                return s
    except Exception:
        pass

    # 備援：直連 Yahoo v8 Chart JSON（避開 yfinance 在 GitHub Actions IP 被限流導致靜默回傳空值）
    try:
        from urllib.parse import quote
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol)}?range={period}&interval=1d"
        resp = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            timeout=15,
        )
        resp.raise_for_status()
        res = ((resp.json().get("chart") or {}).get("result") or [None])[0]
        if res:
            ts_list = res.get("timestamp") or []
            closes = (((res.get("indicators") or {}).get("quote") or [{}])[0].get("close")) or []
            idx_dates, vals = [], []
            for ts, c in zip(ts_list, closes):
                if c is None:
                    continue
                cf = float(c)
                if cf > 0:
                    dt_str = datetime.fromtimestamp(int(ts), tz=TW_TZ).strftime("%Y-%m-%d")
                    idx_dates.append(dt_str)
                    vals.append(cf)
            if vals:
                return pd.Series(vals, index=idx_dates, dtype=float)
    except Exception:
        pass
    return pd.Series(dtype=float)


def fetch_twse_taiex_history(months: int = 4) -> list[tuple[str, float, float]]:
    """
    直接從證交所官方 RWD FMTQIK 抓取最近數個月的每日「發行量加權股價指數」收盤與漲跌點數（0 Yahoo 依賴）。
    回傳依日期遞增排序的 [(YYYY-MM-DD, close, chg), ...]。
    """
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    now_tw = datetime.now(TW_TZ)
    y, m = now_tw.year, now_tw.month
    by_date: dict[str, tuple[float, float]] = {}

    for _ in range(max(1, months)):
        date_param = f"{y:04d}{m:02d}01"
        try:
            resp = requests.get(
                "https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK",
                params={"response": "json", "date": date_param},
                headers=headers,
                timeout=15,
            )
            resp.raise_for_status()
            payload = resp.json()
            if isinstance(payload, dict) and payload.get("stat") == "OK":
                for row in (payload.get("data") or []):
                    if not isinstance(row, list) or len(row) < 6:
                        continue
                    dt = parse_roc_date(row[0])
                    close_v = parse_number(row[4])
                    chg_v = parse_number(row[5])
                    if dt and not np.isnan(close_v) and close_v > 0:
                        by_date[dt] = (float(close_v), 0.0 if np.isnan(chg_v) else float(chg_v))
        except Exception as e:
            print(f"⚠️ TWSE FMTQIK ({date_param}) 讀取失敗: {e}")
        m -= 1
        if m == 0:
            m = 12
            y -= 1

    return [(dt, vals[0], vals[1]) for dt, vals in sorted(by_date.items())]


def fetch_tpex_index_latest() -> dict:
    """
    直接從櫃買中心官方 OpenAPI tpex_index 抓取最新櫃買指數收盤與漲跌（取代已失效的 Yahoo ^TWOII）。
    """
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        resp = requests.get(
            "https://www.tpex.org.tw/openapi/v1/tpex_index",
            headers=headers,
            timeout=15,
        )
        resp.raise_for_status()
        rows = resp.json()
        if isinstance(rows, list) and rows:
            for r in reversed(rows):
                if not isinstance(r, dict):
                    continue
                dt = parse_roc_date(get_any(r, ["Date", "日期"], ""))
                close_v = parse_number(get_any(r, ["Close", "收盤"], ""))
                chg_v = parse_number(get_any(r, ["Change", "漲跌"], ""))
                if not np.isnan(close_v) and close_v > 0:
                    chg_f = 0.0 if np.isnan(chg_v) else round(float(chg_v), 2)
                    prev_v = float(close_v) - chg_f
                    pct_f = round((chg_f / prev_v) * 100.0, 2) if prev_v > 0 else 0.0
                    return {
                        "tpex": round(float(close_v), 2),
                        "tpexChg": chg_f,
                        "tpexChgPct": pct_f,
                        "tpexDate": dt,
                    }
    except Exception as e:
        print(f"⚠️ 櫃買中心 tpex_index 讀取失敗: {e}")
    return {}


def fetch_taifex_mis_txf() -> dict:
    """
    直接從期交所 MIS 即時／收盤端點抓取當日台指期近月主契約收盤與漲跌（彌補 OpenAPI 日報收盤後延遲一天的问题）。
    """
    try:
        resp = requests.post(
            "https://mis.taifex.com.tw/futures/api/getQuoteList",
            json={
                "MarketType": "0",
                "SymbolType": "F",
                "KindID": "1",
                "CID": "TXF",
                "ExpireMonth": "",
                "RowSize": "全部",
                "PageNo": "",
                "SortColumn": "",
                "AscDesc": "A",
            },
            headers={
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Origin": "https://mis.taifex.com.tw",
                "Referer": "https://mis.taifex.com.tw/futures/RegularSession/EquityIndices/FuturesDomestic/",
            },
            timeout=15,
        )
        resp.raise_for_status()
        qlist = ((resp.json().get("RtData") or {}).get("QuoteList")) or []
        best = None
        best_vol = -1
        for q in qlist:
            if not isinstance(q, dict):
                continue
            sym_id = str(q.get("SymbolID") or "").strip().upper()
            if not sym_id.endswith("-F") or "/" in sym_id or sym_id == "TXF-S":
                continue
            px = parse_number(q.get("CLastPrice"))
            vol = parse_number(q.get("CTotalVolume"))
            tv = 0 if np.isnan(vol) else int(round(vol))
            if not np.isnan(px) and px > 0 and tv >= best_vol:
                best_vol = tv
                best = q
        if best:
            px = round(float(parse_number(best.get("CLastPrice"))), 2)
            diff_v = parse_number(best.get("CDiff"))
            pct_v = parse_number(best.get("CDiffRate"))
            ref_v = parse_number(best.get("CRefPrice"))
            chg_f = 0.0 if np.isnan(diff_v) else round(float(diff_v), 2)
            if np.isnan(pct_v):
                pct_f = round((chg_f / float(ref_v)) * 100.0, 2) if (not np.isnan(ref_v) and ref_v > 0) else 0.0
            else:
                pct_f = round(float(pct_v), 2)
            dt = parse_roc_date(best.get("CDate") or "")
            return {
                "txf": px,
                "txfChg": chg_f,
                "txfChgPct": pct_f,
                "txfDate": dt,
            }
    except Exception as e:
        print(f"⚠️ 期交所 MIS 台指期抓取失敗 ({e})，將改用 OpenAPI 日報")
    return {}


def fetch_twse_total_margin_summary(latest_market_date: str = "") -> dict:
    """
    從證交所 RWD MI_MARGN?selectType=MS 抓取上市大盤「融資金額(千元)」今日餘額與前日餘額，
    換算為億元與單日增減億元。失敗時安全回傳空 dict。
    """
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    params = {"response": "json", "selectType": "MS"}
    if latest_market_date:
        params["date"] = latest_market_date.replace("-", "")
    try:
        resp = requests.get(CONFIG["TWSE_MARGIN_SUMMARY_URL"], params=params, headers=headers, timeout=20)
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict) or payload.get("stat") != "OK":
            return {}
        for tbl in (payload.get("tables") or []):
            fields = [str(f).strip() for f in (tbl.get("fields") or [])]
            data = tbl.get("data") or []
            if not fields or not data:
                continue
            for r in data:
                if not r:
                    continue
                label = str(r[0]).strip()
                if "融資金額" in label:
                    # 欄位通常為: 項目, 買進, 賣出, 現金償還, 前日餘額, 今日餘額 (單位: 千元)
                    prev_k = parse_number(r[4]) if len(r) > 4 else np.nan
                    today_k = parse_number(r[5]) if len(r) > 5 else np.nan
                    if not np.isnan(today_k) and today_k > 0:
                        bal_yi = round(today_k / 100_000.0, 2)
                        chg_yi = round((today_k - prev_k) / 100_000.0, 2) if not np.isnan(prev_k) else 0.0
                        return {"twseMarginBalYi": bal_yi, "twseMarginChgYi": chg_yi}
    except Exception as e:
        print(f"⚠️ 無法取得大盤融資金額總計 ({e})，將改用高量池融資估算")
    return {}


def fetch_twse_taiex_ohlc_history(months: int = 5) -> list[tuple[str, float, float, float, float]]:
    """
    從證交所官方 RWD MI_5MINS_HIST 抓取近 N 個月加權指數每日開高低收 (date, O, H, L, C)，
    供期貨 A+D+C 趨勢溫度計計算 ATR20%、ATR5/20、ATR10/60、ADX(14)、20日高低突破與月季線距。
    """
    now_tw = datetime.now(TW_TZ)
    y, m = now_tw.year, now_tw.month
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    by_date: dict[str, tuple[float, float, float, float]] = {}

    for _ in range(months):
        date_param = f"{y:04d}{m:02d}01"
        try:
            resp = requests.get(
                "https://www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST",
                params={"response": "json", "date": date_param},
                headers=headers,
                timeout=15,
            )
            resp.raise_for_status()
            payload = resp.json()
            if isinstance(payload, dict) and payload.get("stat") == "OK":
                for row in (payload.get("data") or []):
                    if not isinstance(row, list) or len(row) < 5:
                        continue
                    dt = parse_roc_date(row[0])
                    ov = parse_number(row[1])
                    hv = parse_number(row[2])
                    lv = parse_number(row[3])
                    cv = parse_number(row[4])
                    if dt and not any(np.isnan(x) for x in (ov, hv, lv, cv)) and cv > 0:
                        by_date[dt] = (float(ov), float(hv), float(lv), float(cv))
        except Exception as e:
            print(f"⚠️ TWSE MI_5MINS_HIST ({date_param}) 讀取失敗: {e}")
        m -= 1
        if m == 0:
            m = 12
            y -= 1

    return [(dt, v[0], v[1], v[2], v[3]) for dt, v in sorted(by_date.items())]


def compute_ad_trend_thermo(ohlc_rows: list[tuple[str, float, float, float, float]], source: str = "TWSE") -> dict | None:
    """
    計算台指期 A_v4 + D_v3 + C_v3 每日趨勢溫度計：
    - ATR20% (<1.30% 提醒評估切回 D_v2；>2.0% 高波動趨勢燃料)
    - ATR5/20 (>1.25 短線波動擴張點火)
    - ATR10/60 (<0.75 彈簧壓緊蓄力)
    - ADX(14) 與 5 日變化 (<25 且 5日+3 以上為低檔剛翻揚)
    - 20 日高低突破 & C_v3 自動開關 (Close > 22MA 且 |MA20-MA60|/Close < 3%)
    """
    if len(ohlc_rows) < 65:
        return None
    dates = [r[0] for r in ohlc_rows]
    h = pd.Series([r[2] for r in ohlc_rows], dtype=float)
    l = pd.Series([r[3] for r in ohlc_rows], dtype=float)
    c = pd.Series([r[4] for r in ohlc_rows], dtype=float)
    pc = c.shift(1)
    tr = pd.concat([(h - l), (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)

    atr5 = tr.rolling(5).mean()
    atr10 = tr.rolling(10).mean()
    atr20 = tr.rolling(20).mean()
    atr60 = tr.rolling(60).mean()

    up_m = h.diff()
    dn_m = -l.diff()
    pdm = pd.Series(np.where((up_m > dn_m) & (up_m > 0), up_m, 0.0), dtype=float)
    mdm = pd.Series(np.where((dn_m > up_m) & (dn_m > 0), dn_m, 0.0), dtype=float)
    tr14 = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean()
    pdi = 100.0 * pdm.ewm(alpha=1.0 / 14.0, adjust=False).mean() / tr14
    mdi = 100.0 * mdm.ewm(alpha=1.0 / 14.0, adjust=False).mean() / tr14
    dx = 100.0 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    adx14 = dx.ewm(alpha=1.0 / 14.0, adjust=False).mean()

    ma20 = c.rolling(20).mean()
    ma22 = c.rolling(22).mean()
    ma60 = c.rolling(60).mean()

    cur_c = float(c.iloc[-1])
    cur_atr20 = float(atr20.iloc[-1])
    cur_atr5 = float(atr5.iloc[-1])
    cur_atr10 = float(atr10.iloc[-1])
    cur_atr60 = float(atr60.iloc[-1])
    cur_adx = float(adx14.iloc[-1])
    cur_adx_chg5 = float(adx14.iloc[-1] - adx14.iloc[-6])
    cur_ma20 = float(ma20.iloc[-1])
    cur_ma22 = float(ma22.iloc[-1])
    cur_ma60 = float(ma60.iloc[-1])

    if any(np.isnan(x) for x in (cur_c, cur_atr20, cur_atr5, cur_atr10, cur_atr60, cur_adx, cur_ma60)) or cur_c <= 0:
        return None

    atr20_pct = round(cur_atr20 / cur_c * 100.0, 2)
    atr5_20 = round(cur_atr5 / cur_atr20, 2) if cur_atr20 > 0 else 1.0
    atr10_60 = round(cur_atr10 / cur_atr60, 2) if cur_atr60 > 0 else 1.0
    adx_val = round(cur_adx, 1)
    adx_chg5 = round(cur_adx_chg5, 1)
    ma_gap_pct = round(abs(cur_ma20 - cur_ma60) / cur_c * 100.0, 2)
    c_switch_on = bool(cur_c > cur_ma22 and ma_gap_pct < 3.0)

    prev20_hi = float(h.iloc[-21:-1].max())
    prev20_lo = float(l.iloc[-21:-1].min())
    donch20 = "high" if cur_c > prev20_hi else ("low" if cur_c < prev20_lo else "none")

    triggers: list[str] = []
    if atr10_60 < 0.75:
        triggers.append("彈簧壓緊")
    if adx_val < 25.0 and adx_chg5 > 3.0:
        triggers.append("ADX低檔翻揚")
    if atr5_20 > 1.25:
        triggers.append("波動擴張點火")
    if donch20 == "high":
        triggers.append("創20日新高")
    elif donch20 == "low":
        triggers.append("破20日新低")

    if atr5_20 > 1.25 or (adx_val < 25.0 and adx_chg5 > 3.0) or donch20 != "none":
        phase, phase_code = "趨勢點火／突破", "ignite"
    elif atr10_60 < 0.75:
        phase, phase_code = "彈簧壓緊蓄力", "squeeze"
    elif atr20_pct < 1.30:
        phase, phase_code = "低波動溫和期", "low_vol"
    elif adx_val >= 25.0 and atr20_pct >= 2.0:
        phase, phase_code = "高波動強趨勢", "trend_high"
    else:
        phase, phase_code = "高波動整理蓄力", "coil_high"

    return {
        "date": dates[-1],
        "close": round(cur_c, 2),
        "atr20Pct": atr20_pct,
        "atr5_20": atr5_20,
        "atr10_60": atr10_60,
        "adx14": adx_val,
        "adxChg5": adx_chg5,
        "donch20Brk": donch20,
        "maGapPct": ma_gap_pct,
        "cSwitchOn": c_switch_on,
        "dMode": "D_v2" if atr20_pct < 1.30 else "D_v3",
        "phase": phase,
        "phaseCode": phase_code,
        "triggers": triggers,
        "source": source,
    }


def fetch_market_thermometer_macro(
    latest_market_date: str = "", prev_macro: dict | None = None, tx_info: dict | None = None
) -> dict:
    """
    抓取全球與台股市場溫度計核心宏觀指標（0 FinMind 額度）：
    - 美股 ^VIX、^VIX3M 與期限結構比 (VIX / VIX3M，> 1.0 為逆價差恐慌)
    - 台股加權指數：優先走證交所官方 FMTQIK（含 taiexDate 與精準 20MA/60MA 乖離），Yahoo ^TWII 僅作備援
    - 櫃買指數：直接走櫃買中心官方 OpenAPI tpex_index（含 tpexDate）
    - 台指期：比對期交所 MIS 當日收盤與 OpenAPI 日報，自動取最新交易日（含 txfDate）
    - 上市大盤總融資餘額與單日增減（億元）
    - 期貨 A+D+C 趨勢溫度計（證交所 MI_5MINS_HIST 日線 OHLC：ATR20%、ATR5/20、ATR10/60、ADX14、C開關）
    """
    prev = dict(prev_macro or {})
    out = {
        "vix": prev.get("vix"),
        "vixChg": prev.get("vixChg"),
        "vix3m": prev.get("vix3m"),
        "vixTermRatio": prev.get("vixTermRatio"),
        "hygPrice": prev.get("hygPrice"),
        "hygRet5dPct": prev.get("hygRet5dPct"),
        "hygBias60Pct": prev.get("hygBias60Pct"),
        "hygIefRatioRet5dPct": prev.get("hygIefRatioRet5dPct"),
        "usdTwd": prev.get("usdTwd"),
        "usdTwdRet1dPct": prev.get("usdTwdRet1dPct"),
        "usdTwdRet5dPct": prev.get("usdTwdRet5dPct"),
        "usdTwdBias20Pct": prev.get("usdTwdBias20Pct"),
        "sox": prev.get("sox"),
        "soxRet5dPct": prev.get("soxRet5dPct"),
        "soxBias20Pct": prev.get("soxBias20Pct"),
        "soxBias60Pct": prev.get("soxBias60Pct"),
        "taiexBelow20Streak": prev.get("taiexBelow20Streak", 0),
        "taiex": prev.get("taiex"),
        "taiexChg": prev.get("taiexChg"),
        "taiexChgPct": prev.get("taiexChgPct"),
        "taiexBias20": prev.get("taiexBias20"),
        "taiexBias60": prev.get("taiexBias60"),
        "taiexDate": prev.get("taiexDate"),
        "twseMarginBalYi": prev.get("twseMarginBalYi"),
        "twseMarginChgYi": prev.get("twseMarginChgYi"),
        "tpex": prev.get("tpex"),
        "tpexChg": prev.get("tpexChg"),
        "tpexChgPct": prev.get("tpexChgPct"),
        "tpexDate": prev.get("tpexDate"),
        "txf": prev.get("txf"),
        "txfChg": prev.get("txfChg"),
        "txfChgPct": prev.get("txfChgPct"),
        "txfDate": prev.get("txfDate"),
        "trendThermo": prev.get("trendThermo"),
        "taiexCloses": prev.get("taiexCloses"),
        "taiexDipSignal": prev.get("taiexDipSignal"),
        "crashRadar": prev.get("crashRadar"),
    }

    s_vix = _yf_close_series("^VIX", period="2mo")
    if len(s_vix) >= 1:
        out["vix"] = round(float(s_vix.iloc[-1]), 2)
        if len(s_vix) >= 2:
            out["vixChg"] = round(float(s_vix.iloc[-1] - s_vix.iloc[-2]), 2)

    s_vix3m = _yf_close_series("^VIX3M", period="2mo")
    if len(s_vix3m) >= 1:
        out["vix3m"] = round(float(s_vix3m.iloc[-1]), 2)

    if out["vix"] and out["vix3m"] and out["vix3m"] > 0:
        out["vixTermRatio"] = round(out["vix"] / out["vix3m"], 3)

    # 0B) 系統性崩盤跨市場預警（HYG/IEF 信用流動性、USD/TWD 匯率急貶、費半 ^SOX）
    s_hyg = _yf_close_series("HYG", period="6mo")
    s_ief = _yf_close_series("IEF", period="6mo")
    if len(s_hyg) >= 6:
        h0 = float(s_hyg.iloc[-1])
        h5 = float(s_hyg.iloc[-6])
        out["hygPrice"] = round(h0, 2)
        if h5 > 0:
            out["hygRet5dPct"] = round(((h0 / h5) - 1.0) * 100.0, 2)
        if len(s_hyg) >= 60:
            hma60 = float(s_hyg.tail(60).mean())
            if hma60 > 0:
                out["hygBias60Pct"] = round(((h0 / hma60) - 1.0) * 100.0, 2)
        if len(s_ief) >= 6:
            i0 = float(s_ief.iloc[-1])
            i5 = float(s_ief.iloc[-6])
            if i0 > 0 and i5 > 0 and h5 > 0:
                r0 = h0 / i0
                r5 = h5 / i5
                out["hygIefRatioRet5dPct"] = round(((r0 / r5) - 1.0) * 100.0, 2)

    s_twd = _yf_close_series("TWD=X", period="3mo")
    if len(s_twd) >= 6:
        t0 = float(s_twd.iloc[-1])
        t1 = float(s_twd.iloc[-2])
        t5 = float(s_twd.iloc[-6])
        if 20.0 <= t0 <= 45.0:
            out["usdTwd"] = round(t0, 3)
            if t1 > 0:
                out["usdTwdRet1dPct"] = round(((t0 / t1) - 1.0) * 100.0, 2)
            if t5 > 0:
                out["usdTwdRet5dPct"] = round(((t0 / t5) - 1.0) * 100.0, 2)
            if len(s_twd) >= 20:
                tma20 = float(s_twd.tail(20).mean())
                if tma20 > 0:
                    out["usdTwdBias20Pct"] = round(((t0 / tma20) - 1.0) * 100.0, 2)

    s_sox = _yf_close_series("^SOX", period="6mo")
    if len(s_sox) >= 6:
        sx0 = float(s_sox.iloc[-1])
        sx5 = float(s_sox.iloc[-6])
        out["sox"] = round(sx0, 1)
        if sx5 > 0:
            out["soxRet5dPct"] = round(((sx0 / sx5) - 1.0) * 100.0, 2)
        if len(s_sox) >= 20:
            sma20 = float(s_sox.tail(20).mean())
            if sma20 > 0:
                out["soxBias20Pct"] = round(((sx0 / sma20) - 1.0) * 100.0, 2)
        if len(s_sox) >= 60:
            sma60 = float(s_sox.tail(60).mean())
            if sma60 > 0:
                out["soxBias60Pct"] = round(((sx0 / sma60) - 1.0) * 100.0, 2)

    # 1) 加權指數：優先用證交所官方 FMTQIK（絕對不會卡前幾天舊資料）
    def _calc_below20_streak(closes: list[float]) -> int:
        if len(closes) < 20:
            return 0
        streak = 0
        for end_idx in range(len(closes), 19, -1):
            win = closes[end_idx - 20 : end_idx]
            ma = sum(win) / 20.0
            if closes[end_idx - 1] < ma:
                streak += 1
            else:
                break
        return streak

    def _compute_spot_dip_signal(closes: list[float], dt_str: str = "") -> dict | None:
        if len(closes) < 30:
            return None
        k12, k26 = 2.0 / 13.0, 2.0 / 27.0
        e12, e26 = float(closes[0]), float(closes[0])
        macd_arr = []
        for cv in closes:
            fv = float(cv)
            e12 = fv * k12 + e12 * (1.0 - k12)
            e26 = fv * k26 + e26 * (1.0 - k26)
            macd_arr.append(e12 - e26)
        gains = [max(0.0, float(closes[i]) - float(closes[i - 1])) for i in range(1, len(closes))]
        losses = [max(0.0, float(closes[i - 1]) - float(closes[i])) for i in range(1, len(closes))]
        ag = (gains[0] + gains[1]) / 2.0
        al = (losses[0] + losses[1]) / 2.0
        for i in range(2, len(gains)):
            ag = (ag + gains[i]) / 2.0
            al = (al + losses[i]) / 2.0
        rsi2 = 50.0 if (ag == 0.0 and al == 0.0) else (100.0 if al == 0.0 else 100.0 - 100.0 / (1.0 + ag / al))
        w20 = [float(x) for x in closes[-20:]]
        ma20 = float(np.mean(w20))
        std20 = float(np.std(w20, ddof=0))
        bb_dn = ma20 - 2.0 * std20
        cur_c = float(closes[-1])
        c_macd = bool(macd_arr[-1] < 0.0 and macd_arr[-1] < macd_arr[-4])
        c_rsi2 = bool(rsi2 < 10.0)
        c_bb = bool(cur_c < bb_dn)
        cnt = int(c_macd) + int(c_rsi2) + int(c_bb)
        return {
            "triggered": bool(c_macd and c_rsi2 and c_bb),
            "near": bool(cnt == 2),
            "passedCount": cnt,
            "condMacd": c_macd,
            "condRsi2": c_rsi2,
            "condBbDn": c_bb,
            "macd": round(macd_arr[-1], 2),
            "macd3": round(macd_arr[-4], 2),
            "rsi2": round(rsi2, 1),
            "bbMid": round(ma20, 2),
            "bbDn": round(bb_dn, 2),
            "toMa20Pct": round(((ma20 / cur_c) - 1.0) * 100.0, 1) if cur_c > 0 else 0.0,
            "date": dt_str,
        }

    twse_hist = fetch_twse_taiex_history(months=4)
    if len(twse_hist) >= 2:
        dt0, c0, chg0 = twse_hist[-1]
        prev_c = c0 - chg0
        closes_arr = [row[1] for row in twse_hist]
        out["taiex"] = round(c0, 2)
        out["taiexChg"] = round(chg0, 2)
        out["taiexChgPct"] = round((chg0 / prev_c) * 100.0, 2) if prev_c > 0 else 0.0
        out["taiexDate"] = dt0
        if len(closes_arr) >= 20:
            ma20 = float(np.mean(closes_arr[-20:]))
            if ma20 > 0:
                out["taiexBias20"] = round(((c0 / ma20) - 1.0) * 100.0, 2)
            out["taiexBelow20Streak"] = _calc_below20_streak(closes_arr)
        if len(closes_arr) >= 60:
            ma60 = float(np.mean(closes_arr[-60:]))
            if ma60 > 0:
                out["taiexBias60"] = round(((c0 / ma60) - 1.0) * 100.0, 2)
        out["taiexCloses"] = [round(float(x), 2) for x in closes_arr[-60:]]
        dip_sig = _compute_spot_dip_signal(closes_arr, dt0)
        if dip_sig:
            out["taiexDipSignal"] = dip_sig
    else:
        s_twii = _yf_close_series("^TWII", period="6mo")
        if len(s_twii) >= 2:
            c0 = float(s_twii.iloc[-1])
            c1 = float(s_twii.iloc[-2])
            out["taiex"] = round(c0, 2)
            out["taiexChg"] = round(c0 - c1, 2)
            out["taiexChgPct"] = round(((c0 / c1) - 1.0) * 100.0, 2) if c1 > 0 else 0.0
            dt_fb = ""
            try:
                dt_fb = str(s_twii.index[-1])[:10]
                out["taiexDate"] = dt_fb
            except Exception:
                pass
            closes_fb = [float(x) for x in s_twii.tolist()]
            if len(s_twii) >= 20:
                ma20 = float(s_twii.tail(20).mean())
                if ma20 > 0:
                    out["taiexBias20"] = round(((c0 / ma20) - 1.0) * 100.0, 2)
                out["taiexBelow20Streak"] = _calc_below20_streak(closes_fb)
            if len(s_twii) >= 60:
                ma60 = float(s_twii.tail(60).mean())
                if ma60 > 0:
                    out["taiexBias60"] = round(((c0 / ma60) - 1.0) * 100.0, 2)
            out["taiexCloses"] = [round(x, 2) for x in closes_fb[-60:]]
            dip_sig = _compute_spot_dip_signal(closes_fb, dt_fb)
            if dip_sig:
                out["taiexDipSignal"] = dip_sig

    # 1B) 期貨 A+D+C 趨勢溫度計（官方 TWSE MI_5MINS_HIST 每日 OHLC，失敗則備援 ^TWII）
    ohlc_hist = fetch_twse_taiex_ohlc_history(months=5)
    thermo = compute_ad_trend_thermo(ohlc_hist, source="TWSE") if len(ohlc_hist) >= 65 else None
    if thermo is None:
        try:
            yf_df = yf.download("^TWII", period="6mo", progress=False, auto_adjust=False)
            if isinstance(yf_df.columns, pd.MultiIndex):
                yf_df.columns = [c[0] for c in yf_df.columns]
            yf_df = yf_df.dropna(subset=["Open", "High", "Low", "Close"])
            yf_rows = [
                (str(idx)[:10], float(r["Open"]), float(r["High"]), float(r["Low"]), float(r["Close"]))
                for idx, r in yf_df.iterrows()
            ]
            thermo = compute_ad_trend_thermo(yf_rows, source="YF")
        except Exception as e:
            print(f"⚠️ ^TWII 趨勢溫度計備援失敗: {e}")
    if thermo:
        out["trendThermo"] = thermo

    # 2) 櫃買指數：官方 TPEx OpenAPI
    tpex_info = fetch_tpex_index_latest()
    if tpex_info:
        out.update(tpex_info)

    # 3) 台指期：比對期交所 MIS 當日收盤與 OpenAPI 日報，永遠採用日期最新者
    mis_txf = fetch_taifex_mis_txf()
    oa_txf = dict(tx_info or {})
    mis_dt = str(mis_txf.get("txfDate") or "")
    oa_dt = str(oa_txf.get("txfDate") or "")
    if mis_txf and (not oa_txf or mis_dt >= oa_dt):
        out.update(mis_txf)
    elif oa_txf:
        out.update(oa_txf)

    ms = fetch_twse_total_margin_summary(out.get("taiexDate") or latest_market_date)
    if ms:
        out.update(ms)

    tt = out.get("trendThermo") or {}
    print(
        f"🌡️ 市場溫度計宏觀: VIX={out['vix']} | 期限比={out['vixTermRatio']} | "
        f"HYG={out['hygPrice']}(5日{out['hygRet5dPct']}%,60MA乖{out['hygBias60Pct']}%) | "
        f"台幣={out['usdTwd']}(5日{out['usdTwdRet5dPct']}%) | 費半={out['sox']}(20MA乖{out['soxBias20Pct']}%) | "
        f"加權={out['taiex']}({out['taiexChg']}/{out['taiexChgPct']}% @{out['taiexDate']}, 20MA乖離 {out['taiexBias20']}%) | "
        f"融資增減={out['twseMarginChgYi']}億 | A+D溫度計={tt.get('phase')}"
    )
    return out




# ==============================================================================
# 5D. 關鍵分點進出追蹤引擎（MoneyDJ 公開分點報表多鏡像抓取，0 FinMind 額度）
# ==============================================================================
MONEYDJ_ZGB_MIRRORS = (
    "https://fubon-ebrokerdj.fbs.com.tw/z/zg/zgb/zgb0.djhtm",
    "https://concords.moneydj.com/z/zg/zgb/zgb0.djhtm",
    "https://newjust.masterlink.com.tw/z/zg/zgb/zgb0.djhtm",
)

# 完整涵蓋 42 家多元關鍵分點（2026年度大戶王／隔日沖／波段主力／地緣大戶／外資主力）＋ 自動計算近 20 日買超準確率排行
# (broker_code, branch_code_or_empty_for_autoresolve, display_name, tags, default_fav)
KEY_BROKER_BRANCHES = [
    # --- 2026 年度獲利王 × 獲利率王（WarrantScope 榜單核心大戶） ---
    ("9800", "9853", "元大-市府", ["2026大戶王", "波段大戶"], True),               # 原元大-南屯(115/11/30遷址更名市府)，南亞科兩次進出+5.5億、總獲利率+32%
    ("9100", "0039003100380067", "群益金鼎-大甲", ["2026大戶王", "波段大戶"], True), # 2026總獲利率王+49%（群創22抱到65）
    ("9A00", "0039004100390067", "永豐金-內湖", ["2026大戶王", "波段大戶"], True),   # 2026獲利#2(+3.8億 創意) & 總獲利率#2(+4x%)
    ("9800", "9837", "元大-北港", ["2026大戶王", "波段大戶"], True),               # 2026總獲利率#4(+34%)，宜鼎單波狂攬+2.7億
    ("7000", "0037003000300052", "兆豐-小港", ["2026大戶王", "權證神分點"], True),  # 雍智科技權證1854%單波神分點
    ("7790", "0037003700390050", "國票-九鼎", ["2026大戶王", "波段大戶"], False),   # 2026獲利#3(+3.2億 華邦電)
    ("9600", "0039003600310046", "富邦-公益", ["2026大戶王", "波段大戶"], False),   # 2026總獲利率#3(+35%)
    ("9200", "0039003200300046", "凱基-站前", ["2026大戶王", "波段大戶"], False),   # 2026獲利#5(+2.2億 南亞科)
    # --- 核心自選主力 ---
    ("8880", "8888", "國泰-敦南", ["自營", "隔日沖"], True),
    ("9200", "9217", "凱基-松山", ["自營", "隔日沖"], True),
    ("9200", "9268", "凱基-台北", ["自營", "隔日沖"], True),
    ("9600", "9661", "富邦-新店", ["波段主力"], True),
    ("9200", "9227", "凱基-城中", ["2026大戶王", "自營", "關鍵主力"], True),        # 2026獲利#4(+2.6億 聯發科)
    ("9200", "9275", "凱基-三多", ["高雄主力"], True),
    ("9800", "9875", "元大-土城永寧", ["自營", "波段大戶"], True),
    ("9B00", "003900420032006e", "台新-西松", ["關鍵主力"], True),
    ("7790", "003700370039005a", "國票-安和", ["自營", "關鍵主力"], True),
    ("9B00", "0039004200320061", "台新-松德", ["關鍵主力"], True),
    # --- 高報酬／波段／地緣大戶（大幅擴大樣本池供近20日準確率統整） ---
    ("9600", "9698", "富邦-數位大安", ["高報酬王"], False),
    ("9800", "9822", "元大-土城學府", ["高報酬王"], False),
    ("5960", "5962", "日茂-南投", ["高報酬王"], False),
    ("9A00", "0039004100390051", "永豐金-豐原", ["高報酬王"], False),
    ("9600", "9658", "富邦-建國", ["波段主力"], False),
    ("9200", "9239", "凱基-市政", ["波段主力"], False),
    ("9800", "0039003800390050", "元大-敦南", ["波段主力"], False),
    ("9800", "003900380030004b", "元大-竹科", ["竹科地緣"], False),
    ("9A00", "0039004100390058", "永豐金-竹科", ["竹科地緣"], False),
    ("9600", "9647", "富邦-新竹", ["竹科地緣"], False),
    ("5850", "5854", "統一-城中", ["波段主力"], False),
    ("7000", "0037003000300053", "兆豐-大同", ["波段主力"], False),
    ("8880", "0038003800380041", "國泰-館前", ["波段主力"], False),
    ("9100", "9100", "群益金鼎", ["關鍵主力"], False),
    ("9600", "9667", "富邦-台南", ["南部大戶"], False),
    # --- 經典隔日沖 & 外資大主力 ---
    ("9200", "9216", "凱基-信義", ["隔日沖"], False),
    ("9200", "9236", "凱基-虎尾", ["隔日沖"], False),
    ("9600", "9692", "富邦-嘉義", ["隔日沖"], False),
    ("8440", "8440", "摩根大通", ["外資"], False),
    ("1440", "1440", "美林", ["外資", "隔日沖"], False),
    ("1480", "1480", "美商高盛", ["外資"], False),
    ("1470", "1470", "台灣摩根士丹利", ["外資"], False),
    ("1650", "1650", "新加坡商瑞銀", ["外資"], False),
    ("1560", "1560", "港商野村", ["外資"], False),
]

_ZGB_DATE_RE = re.compile(r"資料日期[：:]\s*(\d{4})[/-]?(\d{2})[/-]?(\d{2})")
_ZGB_OPT_RE = re.compile(r"<option[^>]*value=['\"]?([^'\"\s>]+)['\"]?[^>]*>([^<]+)</option>", re.I)
_ZGB_TR_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.I | re.S)
_ZGB_TD_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.I | re.S)
_ZGB_GENLINK_RE = re.compile(r"GenLink2stk\s*\(\s*['\"](?:AS)?([0-9A-Za-z]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]", re.I)
_ZGB_LINK_RE = re.compile(r"([0-9]{4,6}[A-Za-z]?)\s*([^\s<]{2,14})")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_PURE_STOCK_RE = re.compile(r"^[1-9]\d{3}$")


def _fetch_zgb_html(session: requests.Session, params: dict) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    }
    for base_url in MONEYDJ_ZGB_MIRRORS:
        try:
            resp = session.get(base_url, params=params, headers=headers, timeout=18)
            if resp.status_code != 200 or not resp.content:
                continue
            html = resp.content.decode("cp950", errors="ignore")
            if "資料日期" in html or "GenLink2stk" in html or "select" in html.lower():
                return html
        except Exception:
            continue
    return ""


def _fetch_zbroker_directory(session: requests.Session) -> dict[str, tuple[str, str]]:
    """從 MoneyDJ /z/js/zbrokerjs.djjs 一次解析全台 840+ 分點代碼，徹底解決舊版抓不到下拉選單的問題"""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }
    mapping: dict[str, tuple[str, str]] = {}
    for mirror in MONEYDJ_ZGB_MIRRORS:
        js_url = mirror.split("/z/")[0] + "/z/js/zbrokerjs.djjs"
        try:
            resp = session.get(js_url, headers=headers, timeout=15)
            if resp.status_code != 200 or not resp.content:
                continue
            txt = resp.content.decode("cp950", errors="ignore")
            m = re.search(r"g_BrokerList\s*=\s*'([^']+)'", txt)
            if not m:
                continue
            for grp in m.group(1).split(";"):
                items = grp.split("!")
                if not items:
                    continue
                hq = items[0].split(",")
                if len(hq) < 2:
                    continue
                broker_code = hq[0].strip()
                for it in items[1:]:
                    p = it.split(",")
                    if len(p) >= 2:
                        bcode, bname = p[0].strip(), p[1].strip()
                        if bcode and bname:
                            mapping[bname] = (broker_code, bcode)
                            mapping[bname.replace("-", "")] = (broker_code, bcode)
            if mapping:
                return mapping
        except Exception:
            continue
    return mapping


def parse_zgb_branch_options(html: str) -> dict[str, str]:
    """解析 zgb0.djhtm 頁面內所有分點下拉選單：回傳 {分點名稱: b參數值}"""
    mapping: dict[str, str] = {}
    if not html:
        return mapping
    for val, label in _ZGB_OPT_RE.findall(html):
        clean_lbl = re.sub(r"\s+", "", label).strip()
        clean_val = val.strip()
        if clean_lbl and clean_val:
            mapping[clean_lbl] = clean_val
            no_dash = clean_lbl.replace("-", "")
            if no_dash not in mapping:
                mapping[no_dash] = clean_val
    return mapping


def parse_zgb_table_rows(html: str, pure_stocks_only: bool = True) -> tuple[str, list[dict]]:
    """
    解析 MoneyDJ zgb0.djhtm 的買超與賣超排行表格。
    v8.2: 預設 pure_stocks_only=True，過濾掉 00xxx ETF、債券與 6 碼權證，
    避免自營造市分點（國泰-敦南、凱基-台北等）整張榜單被主動式 ETF 洗版。
    """
    if not html:
        return "", []

    m_dt = _ZGB_DATE_RE.search(html)
    data_date = f"{m_dt.group(1)}-{m_dt.group(2)}-{m_dt.group(3)}" if m_dt else ""

    rows_by_id: dict[str, dict] = {}

    for tr_html in _ZGB_TR_RE.findall(html):
        tds = _ZGB_TD_RE.findall(tr_html)
        if len(tds) < 4:
            continue
        i = 0
        while i <= len(tds) - 4:
            cell = tds[i]
            sid, sname = "", ""
            m_gen = _ZGB_GENLINK_RE.search(cell)
            if m_gen:
                sid = m_gen.group(1).strip()
                sname = m_gen.group(2).strip()
            else:
                txt = _HTML_TAG_RE.sub("", cell).strip()
                m_lnk = _ZGB_LINK_RE.match(txt)
                if m_lnk and len(m_lnk.group(1)) >= 4:
                    sid = m_lnk.group(1).strip()
                    sname = m_lnk.group(2).strip()

            if sid and sname:
                if pure_stocks_only and not _PURE_STOCK_RE.match(sid):
                    i += 4
                    continue
                b_val = parse_number(_HTML_TAG_RE.sub("", tds[i + 1]))
                s_val = parse_number(_HTML_TAG_RE.sub("", tds[i + 2]))
                n_val = parse_number(_HTML_TAG_RE.sub("", tds[i + 3]))
                if not np.isnan(b_val) and not np.isnan(s_val) and not np.isnan(n_val):
                    prev = rows_by_id.get(sid)
                    if prev is None or abs(n_val) > abs(prev["net"]):
                        rows_by_id[sid] = {
                            "id": sid,
                            "name": sname,
                            "buy": float(b_val),
                            "sell": float(s_val),
                            "net": float(n_val),
                        }
                    i += 4
                    continue
            i += 1

    return data_date, list(rows_by_id.values())


KEY_BRANCH_DAY_WINDOWS = (1, 3, 5, 10, 20)


def fetch_key_broker_branches(
    all_vol_lots: dict[str, float],
    all_val_k: dict[str, float] | None = None,
    latest_market_date: str = "",
    prev_branches: list[dict] | None = None,
    output_stocks: list[dict] | None = None,
) -> list[dict]:
    """
    v8.2: 從 MoneyDJ 公開分點報表抓取 34 家關鍵分點（排除 ETF 雜訊）
    1/3/5/10/20 日純個股張數與金額雙排行，並結合真實近 20 日股價報酬率
    自動統整各分點「近 20 日買超準確率（勝率% × 平均報酬%）」排行！
    """
    prev_by_name = {
        b.get("name", ""): b for b in (prev_branches or []) if isinstance(b, dict) and b.get("name")
    }
    val_k_map = all_val_k or {}

    # 預先計算各天期累計成交張數/金額 ＋ 個股近 5/10/20 日真實報酬率與最新收盤價（供 20 日準確率回測與金額/張數互補）
    period_vol_lots: dict[int, dict[str, float]] = {d: dict(all_vol_lots) for d in KEY_BRANCH_DAY_WINDOWS}
    period_val_k: dict[int, dict[str, float]] = {d: dict(val_k_map) for d in KEY_BRANCH_DAY_WINDOWS}
    for d in KEY_BRANCH_DAY_WINDOWS:
        if d <= 1:
            continue
        for sid, v in all_vol_lots.items():
            period_vol_lots[d][sid] = float(v) * d
        for sid, vk in val_k_map.items():
            period_val_k[d][sid] = float(vk) * d

    stock_px_map: dict[str, float] = {}
    stock_perf_map: dict[str, dict] = {}
    for st in (output_stocks or []):
        sid = str(st.get("id", "")).strip()
        px = float(st.get("price") or 0.0)
        if sid and px > 0:
            stock_px_map[sid] = px
        bars_d = st.get("bars", {}).get("D", [])
        if not sid or not bars_d:
            continue
        for d in KEY_BRANCH_DAY_WINDOWS:
            sub = bars_d[-d:]
            sum_lots = sum(max(0.0, float(b[5])) for b in sub if len(b) >= 6)
            sum_val_k = sum(max(0.0, float(b[5]) * float(b[4])) for b in sub if len(b) >= 6)
            if sum_lots > 0:
                period_vol_lots[d][sid] = sum_lots
            if sum_val_k > 0:
                period_val_k[d][sid] = sum_val_k

        closes = [float(b[4]) for b in bars_d if len(b) >= 5 and float(b[4]) > 0]
        if len(closes) >= 6:
            c_now = closes[-1]
            c_5 = closes[-6] if len(closes) >= 6 else closes[0]
            c_10 = closes[-11] if len(closes) >= 11 else closes[0]
            c_20 = closes[-21] if len(closes) >= 21 else closes[0]
            ma20 = sum(closes[-20:]) / min(20, len(closes))
            stock_perf_map[sid] = {
                "name": st.get("name", sid),
                "ret5": round(((c_now / c_5) - 1.0) * 100.0, 2) if c_5 > 0 else 0.0,
                "ret10": round(((c_now / c_10) - 1.0) * 100.0, 2) if c_10 > 0 else 0.0,
                "ret20": round(((c_now / c_20) - 1.0) * 100.0, 2) if c_20 > 0 else 0.0,
                "aboveMa20": c_now >= ma20,
            }

    # 透過 zbrokerjs.djjs 一次取得全台分點代碼，補齊任何缺代碼的分點
    init_session = requests.Session()
    zdir = _fetch_zbroker_directory(init_session)
    resolved_targets: list[tuple[int, str, str, str, list[str], bool]] = []

    for idx_b, (broker_code, explicit_b, display_name, tags, default_fav) in enumerate(KEY_BROKER_BRANCHES):
        b_code = explicit_b
        if not b_code and zdir:
            hit = zdir.get(display_name) or zdir.get(display_name.replace("-", ""))
            if hit:
                broker_code, b_code = hit
        resolved_targets.append((idx_b, broker_code, b_code, display_name, list(tags), bool(default_fav)))

    def _fetch_one_window(sess: requests.Session, broker_code: str, b_code: str, days: int) -> dict | None:
        d_str = str(days)
        html_lots = _fetch_zgb_html(sess, {"a": broker_code, "b": b_code, "c": "E", "d": d_str})
        dt_lots, rows_lots = parse_zgb_table_rows(html_lots, pure_stocks_only=True)
        time.sleep(0.05)

        html_amt = _fetch_zgb_html(sess, {"a": broker_code, "b": b_code, "c": "B", "d": d_str})
        dt_amt, rows_amt = parse_zgb_table_rows(html_amt, pure_stocks_only=True)
        time.sleep(0.05)

        if ("買進金額" in html_lots and "買進張數" not in html_lots) and ("買進張數" in html_amt):
            dt_lots, dt_amt = dt_amt, dt_lots
            rows_lots, rows_amt = rows_amt, rows_lots

        if not rows_lots and not rows_amt:
            return None

        lots_by_id = {r["id"]: r for r in rows_lots}
        amt_by_id = {r["id"]: r for r in rows_amt}
        vol_map_d = period_vol_lots.get(days, all_vol_lots)
        val_map_d = period_val_k.get(days, val_k_map)

        # 純個股買賣金額合計（仟元 -> 億元），排除 ETF 造市干擾
        total_buy_yi = round(sum(max(0.0, r["buy"]) for r in rows_amt) / 100_000.0, 2) if rows_amt else 0.0
        total_sell_yi = round(sum(max(0.0, r["sell"]) for r in rows_amt) / 100_000.0, 2) if rows_amt else 0.0
        net_yi = round(total_buy_yi - total_sell_yi, 2)

        def _format_top_lots(items: list[dict], limit: int = 8) -> list:
            out_list = []
            for r in items[:limit]:
                sid = r["id"]
                net_lots = int(round(r["net"]))
                vol_lots = float(vol_map_d.get(sid, 0.0))
                # 避免冷門股或不同步日期導致假 100.0% 或缺量假 0.0%
                ratio = round(min(99.9, (abs(net_lots) / vol_lots) * 100.0), 1) if vol_lots > 0 else -1.0
                a_rec = amt_by_id.get(sid)
                if a_rec:
                    net_wan = round(a_rec["net"] / 10.0, 1)
                elif stock_px_map.get(sid, 0.0) > 0:
                    net_wan = round((net_lots * stock_px_map[sid]) / 10.0, 1)
                else:
                    net_wan = 0.0
                out_list.append([sid, r["name"], net_lots, ratio, net_wan])
            return out_list

        def _format_top_amt(items: list[dict], limit: int = 8) -> list:
            out_list = []
            for r in items[:limit]:
                sid = r["id"]
                net_k = float(r["net"])
                net_wan = round(net_k / 10.0, 1)
                val_k = float(val_map_d.get(sid, 0.0))
                ratio = round(min(99.9, (abs(net_k) / val_k) * 100.0), 1) if val_k > 0 else -1.0
                l_rec = lots_by_id.get(sid)
                if l_rec:
                    net_lots = int(round(l_rec["net"]))
                elif stock_px_map.get(sid, 0.0) > 0:
                    net_lots = int(round(net_k / stock_px_map[sid]))
                else:
                    net_lots = 0
                out_list.append([sid, r["name"], net_wan, ratio, net_lots])
            return out_list

        buys_lots = sorted([r for r in rows_lots if r["net"] > 0], key=lambda x: x["net"], reverse=True)
        sells_lots = sorted([r for r in rows_lots if r["net"] < 0], key=lambda x: x["net"])
        buys_amt = sorted([r for r in rows_amt if r["net"] > 0], key=lambda x: x["net"], reverse=True)
        sells_amt = sorted([r for r in rows_amt if r["net"] < 0], key=lambda x: x["net"])

        return {
            "date": dt_lots or dt_amt or latest_market_date,
            "buyYi": total_buy_yi,
            "sellYi": total_sell_yi,
            "netYi": net_yi,
            "topBuy": _format_top_lots(buys_lots, 8),
            "topSell": _format_top_lots(sells_lots, 8),
            "topBuyAmt": _format_top_amt(buys_amt, 8),
            "topSellAmt": _format_top_amt(sells_amt, 8),
        }

    def _compute_branch_acc20(by_days: dict[str, dict]) -> dict:
        """依近 20 日（輔以 10 日）純個股買超名單對照真實股價報酬，計算分點買超準確率"""
        seen_ids: set[str] = set()
        eval_items: list[tuple[str, str, float]] = []
        for win_key, ret_field in (("20", "ret20"), ("10", "ret10")):
            snap = by_days.get(win_key) or {}
            cand_rows = list(snap.get("topBuyAmt") or []) + list(snap.get("topBuy") or [])
            for r in cand_rows:
                sid = str(r[0]).strip()
                if sid in seen_ids or sid not in stock_perf_map:
                    continue
                seen_ids.add(sid)
                perf = stock_perf_map[sid]
                eval_items.append((sid, perf["name"], float(perf[ret_field])))
            if len(eval_items) >= 6:
                break

        samples = len(eval_items)
        if samples == 0:
            return {"winRate": 0.0, "avgRet": 0.0, "wins": 0, "samples": 0, "score": 0.0, "bestPick": None, "qualified": False}

        wins = sum(1 for _, _, ret in eval_items if ret > 0)
        win_rate = round((wins / samples) * 100.0, 1)
        avg_ret = round(sum(ret for _, _, ret in eval_items) / samples, 1)
        best = max(eval_items, key=lambda x: x[2])
        # 綜合準確率分數（勝率 65% + 平均報酬加權 + 有效樣本數加權）
        ret_bonus = max(-20.0, min(35.0, avg_ret * 2.2))
        sample_bonus = min(8, samples) * 1.2
        score = round(win_rate * 0.65 + ret_bonus + sample_bonus, 1)
        return {
            "winRate": win_rate,
            "avgRet": avg_ret,
            "wins": wins,
            "samples": samples,
            "score": score,
            "bestPick": [best[0], best[1], round(best[2], 1)],
            "qualified": samples >= 3,
        }

    def _worker_branch(item: tuple[int, str, str, str, list[str], bool]) -> tuple[int, dict | None]:
        idx_b, broker_code, b_code, display_name, tags, default_fav = item
        prev_obj = prev_by_name.get(display_name)
        if not b_code:
            return idx_b, prev_obj
        sess = requests.Session()
        prev_by_days = (prev_obj or {}).get("byDays") or {}
        by_days: dict[str, dict] = {}
        try:
            for d in KEY_BRANCH_DAY_WINDOWS:
                d_key = str(d)
                win_data = _fetch_one_window(sess, broker_code, b_code, d)
                if win_data:
                    by_days[d_key] = win_data
                elif d_key in prev_by_days:
                    by_days[d_key] = prev_by_days[d_key]

            d1 = by_days.get("1")
            if not d1:
                return idx_b, prev_obj

            acc20 = _compute_branch_acc20(by_days)

            return idx_b, {
                "id": f"{broker_code}_{b_code}",
                "name": display_name,
                "brokerCode": broker_code,
                "branchCode": b_code,
                "tags": list(tags),
                "defaultFav": default_fav,
                "date": d1.get("date") or latest_market_date,
                "buyYi": d1.get("buyYi", 0.0),
                "sellYi": d1.get("sellYi", 0.0),
                "netYi": d1.get("netYi", 0.0),
                "topBuy": d1.get("topBuy", []),
                "topSell": d1.get("topSell", []),
                "topBuyAmt": d1.get("topBuyAmt", []),
                "topSellAmt": d1.get("topSellAmt", []),
                "byDays": by_days,
                "acc20": acc20,
            }
        except Exception as e:
            print(f"   [關鍵分點略過 {display_name}] {e}")
            return idx_b, prev_obj

    ordered_map: dict[int, dict] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(_worker_branch, item) for item in resolved_targets]
        for fut in as_completed(futures):
            idx_b, res_obj = fut.result()
            if res_obj:
                ordered_map[idx_b] = res_obj

    results = [ordered_map[i] for i in sorted(ordered_map.keys())]

    # 依近 20 日買超準確率評分，自動標註 Top 10「20日高準確率」分點
    qualified = sorted(
        [b for b in results if (b.get("acc20") or {}).get("qualified")],
        key=lambda x: (x["acc20"]["score"], x["acc20"]["winRate"], x["acc20"]["avgRet"]),
        reverse=True,
    )
    for rank_i, br in enumerate(qualified, start=1):
        br["acc20"]["rank"] = rank_i
        if rank_i <= 10 and "20日高準確率" not in br["tags"]:
            br["tags"].insert(0, "20日高準確率")

    print(f"🏦 取得純個股關鍵分點 (1/3/5/10/20日 + 20日買超準確率): {len(results)}/{len(KEY_BROKER_BRANCHES)} 家 (合格評比 {len(qualified)} 家)")
    return results


# ==============================================================================
# 5E. 大盤三大法人買賣超連買賣統計 (TWSE BFI82U) ＋ 每日重點摘要 (Bark 推播)
# ==============================================================================
_TW_WEEKDAYS = ("一", "二", "三", "四", "五", "六", "日")


def _weekday_zh(date_str: str) -> str:
    try:
        dt = datetime.strptime(date_str[:10], "%Y-%m-%d")
        return _TW_WEEKDAYS[dt.weekday()]
    except Exception:
        return ""


def _fetch_bfi82u_one_day(session: requests.Session, date_str: str) -> dict | None:
    """抓取證交所單日三大法人買賣金額統計表 (單位換算為億元)"""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    params = {"response": "json", "dayDate": date_str.replace("-", ""), "type": "day"}
    try:
        resp = session.get(CONFIG["TWSE_BFI82U_URL"], params=params, headers=headers, timeout=18)
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict) or payload.get("stat") != "OK":
            return None
        rows = payload.get("data") or []
        if not rows:
            return None

        foreign_ntd = 0.0
        trust_ntd = 0.0
        dealer_ntd = 0.0
        total_ntd = 0.0
        has_any = False

        for r in rows:
            if not r or len(r) < 4:
                continue
            name = str(r[0]).strip()
            net = parse_number(r[3])
            if np.isnan(net):
                continue
            if "外資" in name:
                foreign_ntd += net
                has_any = True
            elif "投信" in name:
                trust_ntd += net
                has_any = True
            elif "自營商" in name:
                dealer_ntd += net
                has_any = True
            elif "合計" in name:
                total_ntd = net
                has_any = True

        if not has_any:
            return None
        if total_ntd == 0.0:
            total_ntd = foreign_ntd + trust_ntd + dealer_ntd

        actual_date = parse_roc_date(payload.get("date") or date_str) or date_str
        return {
            "date": actual_date,
            "foreignYi": round(foreign_ntd / 1e8, 1),
            "trustYi": round(trust_ntd / 1e8, 1),
            "dealerYi": round(dealer_ntd / 1e8, 1),
            "totalYi": round(total_ntd / 1e8, 1),
        }
    except Exception:
        return None


def fetch_twse_market_inst_history(
    latest_market_date: str,
    prev_hist: list | None = None,
) -> tuple[list, dict]:
    """
    維護近 25 個交易日的大盤三大法人買賣超紀錄（0 FinMind 額度）。
    首次執行若歷史不足 10 筆，自動往前補抓最近 15 個交易日，第一天即可算出精準「連買／連賣天數」。
    """
    hist_map: dict[str, list] = {}
    for row in (prev_hist or []):
        if isinstance(row, list) and len(row) >= 4 and row[0]:
            hist_map[str(row[0])[:10]] = [str(row[0])[:10], float(row[1]), float(row[2]), float(row[3])]

    session = requests.Session()
    try:
        base_dt = datetime.strptime(latest_market_date[:10], "%Y-%m-%d")
    except Exception:
        base_dt = datetime.now(TW_TZ)

    # 先抓最新交易日
    latest_rec = _fetch_bfi82u_one_day(session, base_dt.strftime("%Y-%m-%d"))
    if latest_rec:
        hist_map[latest_rec["date"]] = [
            latest_rec["date"],
            latest_rec["foreignYi"],
            latest_rec["trustYi"],
            latest_rec["dealerYi"],
        ]

    # 若歷史少於 12 筆，往前補抓最近工作日以精準計算外資連買／連賣天數
    if len(hist_map) < 12:
        checked = 0
        offset = 1
        while len(hist_map) < 15 and checked < 24 and offset <= 35:
            d = base_dt - timedelta(days=offset)
            offset += 1
            if d.weekday() >= 5:
                continue
            ds = d.strftime("%Y-%m-%d")
            if ds in hist_map:
                continue
            checked += 1
            rec = _fetch_bfi82u_one_day(session, ds)
            if rec:
                hist_map[rec["date"]] = [rec["date"], rec["foreignYi"], rec["trustYi"], rec["dealerYi"]]
            time.sleep(0.22)

    sorted_hist = [hist_map[k] for k in sorted(hist_map.keys())][-25:]

    summary = {
        "date": latest_market_date,
        "foreignYi": 0.0,
        "trustYi": 0.0,
        "dealerYi": 0.0,
        "totalYi": 0.0,
        "foreignStreak": 0,
        "foreignPrevStreak": 0,
        "trustStreak": 0,
    }
    if sorted_hist:
        last = sorted_hist[-1]
        summary["date"] = last[0]
        summary["foreignYi"] = round(float(last[1]), 1)
        summary["trustYi"] = round(float(last[2]), 1)
        summary["dealerYi"] = round(float(last[3]), 1)
        summary["totalYi"] = round(float(last[1] + last[2] + last[3]), 1)

        f_vals = [float(r[1]) for r in sorted_hist]
        t_vals = [float(r[2]) for r in sorted_hist]
        summary["foreignStreak"] = compute_signed_streak(f_vals)
        summary["foreignPrevStreak"] = compute_signed_streak(f_vals[:-1]) if len(f_vals) >= 2 else 0
        summary["trustStreak"] = compute_signed_streak(t_vals)

    print(
        f"🏛️ 大盤三大法人 ({summary['date']}): 外資 {summary['foreignYi']:+.1f}億 (連{summary['foreignStreak']:+d}天/前{summary['foreignPrevStreak']:+d}天) | "
        f"投信 {summary['trustYi']:+.1f}億 | 自營 {summary['dealerYi']:+.1f}億"
    )
    return sorted_hist, summary


def _compute_daily_stance(
    temp: int,
    above20_pct: float,
    above_w_pct: float,
    avg_bias: float,
    taiex_bias20: float | None,
    ext_hot_cnt: int,
    ext_cold_cnt: int,
    pool_n: int,
    vix: float | None,
    vix_ratio: float | None,
    prev_pos_mid: float | None = None,
) -> dict:
    """
    核心「趨勢結構 × 熱度乖離」平滑動態水位引擎 (v9.2)：
    1) 區分「多頭高檔過熱（不追高、核心續抱、局部調節 5~10%）」與「空頭破線防守（降溫減碼）」，
       絕不因為多頭盤多 2 檔過熱股就從 70% 斷崖跳水到 30%。
    2) 水位以連續公式計算並限制單日最大變動 ±10%（VIX 逆價差恐慌最多 -15%），確保實務可執行。
    """
    vix_inv = bool(vix_ratio is not None and vix_ratio >= 1.0)
    hot_ratio = (ext_hot_cnt / max(1, pool_n)) * 100.0
    t_b20 = float(taiex_bias20) if taiex_bias20 is not None else avg_bias

    # 1) 連續型趨勢基準水位（由慢變數「站月/週線廣度」主導，不隨單日雜訊劇烈翻臉）
    trend_anchor = 36.0 + (above20_pct * 0.44) + (above_w_pct * 0.16)
    taiex_adj = -8.0 if t_b20 < -3.0 else (-4.0 if t_b20 < 0.0 else (3.0 if t_b20 <= 4.0 else 0.0))
    vix_pen = -14.0 if vix_inv else (-10.0 if (vix is not None and vix >= 22.0) else (-4.0 if (vix is not None and vix >= 18.0) else 0.0))

    # 短線過熱只「溫和修剪邊際追價倉」（上限 -12%），不砍多頭核心倉
    heat_trim = 0.0
    if temp > 70:
        heat_trim += min(8.0, (temp - 70.0) * 0.55)
    if t_b20 > 4.5:
        heat_trim += min(4.0, (t_b20 - 4.5) * 1.2)
    if hot_ratio > 18.0:
        heat_trim += min(4.0, (hot_ratio - 18.0) * 0.35)
    heat_trim = min(12.0, heat_trim)

    raw_mid = max(30.0, min(82.0, trend_anchor + taiex_adj + vix_pen - heat_trim))

    # 2) 每日平滑限速（單日目標中位最多變動 ±10%；VIX 逆價差最多 -15%）
    target_mid = raw_mid
    daily_delta = 0
    if prev_pos_mid is not None and 25.0 <= float(prev_pos_mid) <= 90.0:
        pm = float(prev_pos_mid)
        max_drop = 15.0 if vix_inv else 10.0
        max_rise = 10.0
        target_mid = max(pm - max_drop, min(pm + max_rise, raw_mid))
        daily_delta = int(round(target_mid - pm))

    pos_low = int(max(25, min(70, round((target_mid - 7.5) / 5.0) * 5)))
    pos_high = pos_low + 15
    pos_range = f"{pos_low}～{pos_high}%"
    pos_mid_int = int(round((pos_low + pos_high) / 2.0))
    step_note = (
        f"（較昨日微調 {daily_delta:+d}%，漸進調整不急砍）"
        if abs(daily_delta) >= 5
        else ""
    )

    # A) 極度恐慌 / 深負乖離分批撿鑽
    if temp <= 22 or (avg_bias <= -5.5 and ext_cold_cnt >= 12):
        return {
            "key": "panic_buy",
            "badge": "💎 恐慌分批撿鑽",
            "short": "恐慌分批撿鑽",
            "tone": "green",
            "posRange": f"{pos_low}～{pos_high}%（分批低接）",
            "posMid": pos_mid_int,
            "prevPosMid": int(round(prev_pos_mid)) if prev_pos_mid is not None else None,
            "dailyDelta": daily_delta,
            "summary": f"極端恐慌與負乖離超賣區（熱度 {temp}°、均乖離 {avg_bias:+.2f}%），勿接第一根長黑，靜待止跌訊號分批承接。",
            "tactics": "等 VIX 留長上影線回落＋融資減肥＋日K下影線止跌後，優先鎖定現貨分批撿便宜（不開融資）與法人逆勢買超權值股。",
        }

    # B) 趨勢轉弱 / VIX 逆價差防守（真正該降水位的情況）
    if vix_inv or above20_pct < 35.0 or (temp <= 38 and t_b20 < 0):
        reason = f"VIX 逆價差 ({vix_ratio}) 避險升溫" if vix_inv else f"熱度 {temp}° 偏冷且站月線廣度僅 {above20_pct:.1f}%"
        return {
            "key": "cold_defend",
            "badge": "🧊 降溫防守（控風險・不攤平）",
            "short": "降溫防守",
            "tone": "cyan",
            "posRange": pos_range,
            "posMid": pos_mid_int,
            "prevPosMid": int(round(prev_pos_mid)) if prev_pos_mid is not None else None,
            "dailyDelta": daily_delta,
            "summary": f"{reason}，盤面轉弱易有假反彈，建議分批降倉至 {pos_range}{step_note}。",
            "tactics": "不任意攤平破線弱勢股，既有持股跌破支撐分批減碼 10% 保留現金；僅少量觀察逆勢站上月線＋土洋同買標的。",
        }

    # C) 多頭高檔偏熱（核心續抱，只禁追高＋局部調節 5～10%，絕不叫你一夜砍到 30%！）
    if temp >= 72 or t_b20 >= 5.0 or avg_bias >= 5.0 or hot_ratio >= 16.0:
        return {
            "key": "bull_overheat",
            "badge": "🔥 高檔順勢（不追高・局部調節）",
            "short": "高檔順勢",
            "tone": "orange",
            "posRange": pos_range,
            "posMid": pos_mid_int,
            "prevPosMid": int(round(prev_pos_mid)) if prev_pos_mid is not None else None,
            "dailyDelta": daily_delta,
            "summary": f"熱度 {temp}° 短線偏熱（均乖離 {avg_bias:+.2f}%・過熱 {ext_hot_cnt} 檔），但站月線 {above20_pct:.1f}% 多頭仍在；維持 {pos_range}{step_note}，不需恐慌砍核心倉。",
            "tactics": "核心持股沿日K 8MA 續抱，僅對單日急噴或正乖離 ≥15% 標的局部減碼 5～10% 落袋；嚴禁追開高長紅，新倉改等拉回低乖離（≤8%）切入。",
        }

    # D) 黃金進攻區（熱度健康、多頭廣度足、乖離不擁擠）
    if 46 <= temp < 72 and above20_pct >= 50.0 and -1.0 <= avg_bias <= 3.5 and t_b20 <= 4.0 and not vix_inv:
        return {
            "key": "aggressive",
            "badge": "🚀 順勢偏多（黃金波段區）",
            "short": "順勢偏多",
            "tone": "red",
            "posRange": pos_range,
            "posMid": pos_mid_int,
            "prevPosMid": int(round(prev_pos_mid)) if prev_pos_mid is not None else None,
            "dailyDelta": daily_delta,
            "summary": f"熱度 {temp}° 健康、站月線 {above20_pct:.1f}%、均乖離 {avg_bias:+.2f}% 不擁擠，風險報酬比處波段甜蜜區{step_note}。",
            "tactics": "順勢鎖定「漲潮板塊 × 動能新點火（買點D）× 開口點火（買點A）」，盤中拉回 8MA 或 30 分下軌果斷分批承接。",
        }

    # E) 中性溫和輪動
    return {
        "key": "neutral_bull",
        "badge": "🌤️ 輪動控倉（汰弱留強）",
        "short": "輪動控倉",
        "tone": "gold",
        "posRange": pos_range,
        "posMid": pos_mid_int,
        "prevPosMid": int(round(prev_pos_mid)) if prev_pos_mid is not None else None,
        "dailyDelta": daily_delta,
        "summary": f"熱度 {temp}° 處中性區、站月線 {above20_pct:.1f}%、均乖離 {avg_bias:+.2f}%，盤面以板塊輪動為主{step_note}。",
        "tactics": "聚焦法人買超且處於「漲潮／輪動」象限主流股，以低乖離（≤8%）切入並汰弱留強，水位平穩控在建議區間內。",
    }


def _analyze_theme_rotation(
    output_stocks: list[dict],
    sector_flows: dict,
    stock_bias_map: dict[str, float],
) -> tuple[list[dict], list[dict]]:
    """
    族群輪動雙雷達 (v5.3)：
    1) overheated_themes（已連噴多日・動能雖高但防追高族群）：
       檢查各主題族群近 3~5 日漲幅、連續走強/流入天數、族群均乖離率、高乖離(>=12%/15%)家數與動能，
       點名已經連噴多日或正乖離拉大的族群，明確警示「前一日動能雖高，切勿追價」。
    2) fresh_inflow_themes（新資金流入・可留意族群）：
       排除過熱族群後，找出「剛轉入漲潮象限」或「法人剛轉買 1~2 天 / 買超加速」且族群均乖離仍在健康區間(-3% ~ +6.5%)的族群，
       提醒開盤可優先留意與低接。
    """
    theme_sf = (sector_flows or {}).get("theme") or {}
    t_dates = theme_sf.get("dates") or []
    snaps = theme_sf.get("snapshots") or {}
    if not t_dates:
        return [], []

    latest_dt = t_dates[-1]
    prev_dt = t_dates[-2] if len(t_dates) >= 2 else None
    latest_bubbles = snaps.get(latest_dt, []) or []
    prev_map = {b["name"]: b for b in (snaps.get(prev_dt, []) or [])} if prev_dt else {}

    # 依主題彙整成分股的 5日漲幅、20MA乖離、日動能
    members_by_theme: dict[str, list[dict]] = {}
    for s in output_stocks:
        th = str(s.get("theme") or "其他熱門族群")
        bars_d = s.get("bars", {}).get("D", [])
        c0 = float(s.get("price") or (bars_d[-1][4] if bars_d else 0.0))
        ret5d = 0.0
        if len(bars_d) >= 6 and float(bars_d[-6][4]) > 0:
            ret5d = ((c0 / float(bars_d[-6][4])) - 1.0) * 100.0
        elif len(bars_d) >= 2 and float(bars_d[0][4]) > 0:
            ret5d = ((c0 / float(bars_d[0][4])) - 1.0) * 100.0
        ret3d = 0.0
        if len(bars_d) >= 4 and float(bars_d[-4][4]) > 0:
            ret3d = ((c0 / float(bars_d[-4][4])) - 1.0) * 100.0

        members_by_theme.setdefault(th, []).append({
            "id": s["id"],
            "name": s["name"],
            "valYi": float(s.get("valYi") or 0.0),
            "bias": stock_bias_map.get(s["id"]),
            "mom": float((s.get("momentum") or {}).get("daily") or 0.0),
            "ret3d": ret3d,
            "ret5d": ret5d,
        })

    # 計算每個主題在近 5 日快照中的連續上漲天數、連續量價/法人流入天數
    def _theme_streaks(t_name: str) -> tuple[int, int, int]:
        up_days = 0
        inst_buy_days = 0
        vol_in_days = 0
        for d in reversed(t_dates):
            b = next((x for x in (snaps.get(d, []) or []) if x.get("name") == t_name), None)
            if not b:
                break
            if float(b.get("avgPct") or 0.0) > 0.25 or float(b.get("upRatio") or 0.0) >= 60.0:
                up_days += 1
            else:
                break
        for d in reversed(t_dates):
            b = next((x for x in (snaps.get(d, []) or []) if x.get("name") == t_name), None)
            if not b:
                break
            if float(b.get("i1d") or 0.0) > 0.0:
                inst_buy_days += 1
            else:
                break
        for d in reversed(t_dates):
            b = next((x for x in (snaps.get(d, []) or []) if x.get("name") == t_name), None)
            if not b:
                break
            if float(b.get("v1d") or 0.0) > 0.0:
                vol_in_days += 1
            else:
                break
        return up_days, inst_buy_days, vol_in_days

    overheated: list[dict] = []
    fresh_inflow: list[dict] = []

    for b in latest_bubbles:
        t_name = b.get("name", "")
        if not t_name or t_name == "其他熱門族群":
            continue
        mems = members_by_theme.get(t_name, [])
        if not mems:
            continue

        biases = [m["bias"] for m in mems if m["bias"] is not None]
        avg_bias = round(sum(biases) / len(biases), 2) if biases else 0.0
        avg_mom = round(sum(m["mom"] for m in mems) / len(mems), 1)
        avg_ret5d = round(sum(m["ret5d"] for m in mems) / len(mems), 1)
        avg_ret3d = round(sum(m["ret3d"] for m in mems) / len(mems), 1)
        hot12_cnt = sum(1 for x in biases if x >= 12.0)
        ext15_cnt = sum(1 for x in biases if x >= 15.0)
        up_days, inst_buy_days, vol_in_days = _theme_streaks(t_name)
        surge_days = max(up_days, vol_in_days)

        i1d = float(b.get("i1d") or 0.0)
        iy = float(b.get("iy") or 0.0)
        ix = float(b.get("ix") or 0.0)
        v1d = float(b.get("v1d") or 0.0)
        vy = float(b.get("vy") or 0.0)
        iq = str(b.get("iq") or "")
        vq = str(b.get("vq") or "")
        prev_b = prev_map.get(t_name) or {}
        prev_iq = str(prev_b.get("iq") or "")
        prev_vq = str(prev_b.get("vq") or "")

        top_hot_names = [
            m["name"] for m in sorted(
                mems,
                key=lambda x: ((x["bias"] if x["bias"] is not None else -99.0), x["mom"]),
                reverse=True,
            )[:3]
        ]
        top_low_names = [
            m["name"] for m in sorted(
                [m for m in mems if m["bias"] is None or m["bias"] <= 9.0] or mems,
                key=lambda x: (x["mom"], x["valYi"]),
                reverse=True,
            )[:3]
        ]

        # A) 判斷「已連噴多日・防追高族群」
        is_hot_active = (avg_bias >= 4.5) or (avg_ret5d >= 7.0) or (avg_mom >= 4.0)
        cond_multi_day = (surge_days >= 3 and (avg_bias >= 4.5 or avg_ret5d >= 6.0))
        cond_high_bias = (avg_bias >= 6.5 and (avg_mom >= 3.2 or avg_ret5d >= 6.0))
        cond_cluster_hot = (ext15_cnt >= 2 and avg_bias >= 4.0) or (hot12_cnt >= 3 and avg_bias >= 5.0)
        cond_fast_run = (avg_ret3d >= 6.0 and avg_bias >= 5.5)

        if is_hot_active and (cond_multi_day or cond_high_bias or cond_cluster_hot or cond_fast_run):
            if surge_days >= 3:
                reason = f"連噴{surge_days}日"
            elif ext15_cnt >= 2:
                reason = f"{ext15_cnt}檔過熱"
            else:
                reason = f"5日+{avg_ret5d:.1f}%"
            heat_score = avg_bias * 1.4 + avg_ret5d * 0.75 + surge_days * 2.0 + avg_mom * 0.6 + ext15_cnt * 2.5
            overheated.append({
                "name": t_name,
                "cnt": len(mems),
                "surgeDays": surge_days,
                "avgBias": avg_bias,
                "avgMom": avg_mom,
                "ret5d": avg_ret5d,
                "ext15Cnt": ext15_cnt,
                "i1d": round(i1d, 1),
                "reason": reason,
                "top": top_hot_names,
                "_score": heat_score,
            })
            continue

        # B) 判斷「新資金流入・可留意族群」（排除過熱，乖離需在健康不追高範圍）
        if -3.5 <= avg_bias <= 6.2 and avg_ret5d < 8.5:
            new_inst_rising = (iq == "rising" and prev_iq != "rising" and i1d > 0)
            new_vol_rising = (vq == "rising" and prev_vq != "rising" and v1d > 0 and vy > 0)
            fresh_inst_turn = (i1d > 0 and 1 <= inst_buy_days <= 2 and iy > 0)
            low_bias_accum = (i1d > 0 and iy > 0 and avg_bias <= 4.0 and (v1d > 0 or avg_mom >= 0.5))

            if new_inst_rising or fresh_inst_turn or new_vol_rising or low_bias_accum:
                if new_inst_rising:
                    tag = "新轉漲潮"
                elif fresh_inst_turn:
                    tag = f"法人連買{inst_buy_days}日" if inst_buy_days == 2 else "法人首日轉買"
                elif new_vol_rising:
                    tag = "量價剛轉強"
                else:
                    tag = "低乖離吸籌"

                fresh_score = (
                    (25.0 if new_inst_rising else 0.0)
                    + (18.0 if fresh_inst_turn else 0.0)
                    + (12.0 if new_vol_rising else 0.0)
                    + min(30.0, max(0.0, i1d) * 0.5)
                    + min(20.0, max(0.0, iy) * 1.2)
                    + (8.0 if avg_bias <= 4.0 else 0.0)
                    - max(0.0, avg_bias - 4.0) * 3.0
                )
                fresh_inflow.append({
                    "name": t_name,
                    "cnt": len(mems),
                    "tag": tag,
                    "instDays": inst_buy_days,
                    "i1d": round(i1d, 1),
                    "iy": round(iy, 1),
                    "ix": round(ix, 1),
                    "avgBias": avg_bias,
                    "avgMom": avg_mom,
                    "ret5d": avg_ret5d,
                    "top": top_low_names,
                    "_score": fresh_score,
                })

    overheated.sort(key=lambda x: x["_score"], reverse=True)
    fresh_inflow.sort(key=lambda x: x["_score"], reverse=True)

    for arr in (overheated, fresh_inflow):
        for item in arr:
            item.pop("_score", None)

    return overheated[:3], fresh_inflow[:3]


def build_daily_digest(
    output_stocks: list[dict],
    sector_flows: dict,
    market_macro: dict,
    key_branches: list[dict],
    market_inst_hist: list,
    market_inst_summary: dict,
    latest_market_date: str,
    market_weather: list[dict] | None = None,
    prev_digest: dict | None = None,
) -> dict:
    """
    彙整「每日盤前／盤後詳細早報 (v5.2)」：
    整合與前端 100% 同步的市場溫度計、乖離率結構、攻守定調建議、
    大盤三大法人連買賣、主流板塊、動能強攻、低乖離蓄勢、高乖離警戒與分點集火。
    """
    m_date = market_inst_summary.get("date") or latest_market_date
    wd = _weekday_zh(m_date)
    dt_short = f"{m_date[5:7].lstrip('0')}/{m_date[8:10].lstrip('0')}" if len(m_date) >= 10 else m_date
    dt_label = f"{dt_short} ({wd})" if wd else dt_short

    # 1) 與前端 computeMarketThermometer() 100% 同步的市場廣度、乖離率與溫度計算
    valid_d, above_d, valid_w, above_w = 0, 0, 0, 0
    bias_sum, bias_n = 0.0, 0
    hot_bias_12, cold_bias_12 = 0, 0
    ext_hot_list, ext_cold_list = [], []
    strong_mom_cnt, weak_mom_cnt = 0, 0
    pool_margin_chg_yi = 0.0
    stock_bias_map: dict[str, float] = {}

    for s in output_stocks:
        bars_d = s.get("bars", {}).get("D", [])
        bars_w = s.get("bars", {}).get("W", [])
        c0 = float(s.get("price") or (bars_d[-1][4] if bars_d else 0.0))
        prev_c = float(s.get("prevClose") or c0 or 1.0)
        chg_pct = round(((c0 / prev_c) - 1.0) * 100.0, 2) if prev_c > 0 else 0.0

        if len(bars_d) >= 20:
            ma20 = sum(float(b[4]) for b in bars_d[-20:]) / 20.0
            if ma20 > 0:
                valid_d += 1
                if c0 > ma20:
                    above_d += 1
                bias = round(((c0 / ma20) - 1.0) * 100.0, 2)
                stock_bias_map[s["id"]] = bias
                bias_sum += bias
                bias_n += 1
                if bias >= 12.0:
                    hot_bias_12 += 1
                if bias <= -12.0:
                    cold_bias_12 += 1
                if bias >= 15.0:
                    ext_hot_list.append({"id": s["id"], "name": s["name"], "bias": bias, "chgPct": chg_pct})
                elif bias <= -15.0:
                    ext_cold_list.append({"id": s["id"], "name": s["name"], "bias": bias, "chgPct": chg_pct})

        if len(bars_w) >= 20:
            ma20_w = sum(float(b[4]) for b in bars_w[-20:]) / 20.0
            if ma20_w > 0:
                valid_w += 1
                if c0 > ma20_w:
                    above_w += 1

        mom_d = float((s.get("momentum") or {}).get("daily") or 0.0)
        if mom_d >= 6.0:
            strong_mom_cnt += 1
        if mom_d <= -6.0:
            weak_mom_cnt += 1

        m_chg = int((s.get("margin") or {}).get("chg") or 0)
        if m_chg:
            pool_margin_chg_yi += (m_chg * 1000.0 * c0) / 1e8

    ext_hot_list.sort(key=lambda x: x["bias"], reverse=True)
    ext_cold_list.sort(key=lambda x: x["bias"])
    ext_hot = len(ext_hot_list)
    ext_cold = len(ext_cold_list)

    above20_pct = round((above_d / max(1, valid_d)) * 100.0, 1) if valid_d else 50.0
    above_w_pct = round((above_w / max(1, valid_w)) * 100.0, 1) if valid_w else above20_pct
    avg_bias = round(bias_sum / max(1, bias_n), 2) if bias_n else 0.0

    breadth_t = max(0.0, min(100.0, round(above20_pct * 0.65 + above_w_pct * 0.35)))
    hot_pct_12 = (hot_bias_12 / max(1, bias_n)) * 100.0
    cold_pct_12 = (cold_bias_12 / max(1, bias_n)) * 100.0
    bias_t = max(0.0, min(100.0, round(50.0 + avg_bias * 5.2 + (hot_pct_12 - cold_pct_12) * 1.1)))

    vix = market_macro.get("vix")
    vix_ratio = market_macro.get("vixTermRatio")
    has_vix = vix is not None and float(vix) > 0
    vix_t = 50.0
    if has_vix:
        vix_t = max(0.0, min(100.0, 100.0 - ((float(vix) - 11.0) / 24.0) * 100.0))
        if vix_ratio is not None:
            if float(vix_ratio) >= 1.0:
                vix_t -= min(25.0, (float(vix_ratio) - 0.98) * 120.0)
            elif float(vix_ratio) <= 0.85:
                vix_t += 6.0
        vix_t = max(0.0, min(100.0, round(vix_t)))

    sun_streak, rain_streak = 0, 0
    for w_item in (market_weather or []):
        if w_item.get("mood") == "sun":
            sun_streak += 1
        else:
            break
    for w_item in (market_weather or []):
        if w_item.get("mood") == "rain":
            rain_streak += 1
        else:
            break

    off_margin_chg = market_macro.get("twseMarginChgYi")
    margin_chg_yi = round(float(off_margin_chg), 1) if off_margin_chg is not None else round(pool_margin_chg_yi, 1)
    mom_net_pct = ((strong_mom_cnt - weak_mom_cnt) / max(1, len(output_stocks))) * 100.0
    margin_adj = max(-15.0, min(15.0, (margin_chg_yi / 25.0) * 10.0))
    lev_t = max(0.0, min(100.0, round(50.0 + mom_net_pct * 1.4 + (sun_streak - rain_streak) * 3.5 + margin_adj)))

    if has_vix:
        temp = int(round(breadth_t * 0.30 + bias_t * 0.30 + vix_t * 0.25 + lev_t * 0.15))
    else:
        temp = int(round(breadth_t * 0.38 + bias_t * 0.38 + lev_t * 0.24))
    temp = max(0, min(100, temp))

    if temp >= 80:
        zone_lbl, zone_ico = "極度過熱", "🚨"
    elif temp >= 65:
        zone_lbl, zone_ico = "偏熱升溫", "🔥"
    elif temp <= 20:
        zone_lbl, zone_ico = "極度恐慌", "🥶"
    elif temp <= 35:
        zone_lbl, zone_ico = "偏冷警戒", "❄️"
    else:
        zone_lbl, zone_ico = "健康中性", "🌤️"

    taiex_bias20 = market_macro.get("taiexBias20")
    prev_stance = (prev_digest or {}).get("stance") if isinstance(prev_digest, dict) else None
    prev_dg_date = str((prev_digest or {}).get("marketDate") or "") if isinstance(prev_digest, dict) else ""
    prev_pos_mid = None
    if isinstance(prev_stance, dict):
        if prev_dg_date and prev_dg_date != m_date and prev_stance.get("posMid") is not None:
            prev_pos_mid = prev_stance.get("posMid")
        elif prev_dg_date == m_date and prev_stance.get("prevPosMid") is not None:
            prev_pos_mid = prev_stance.get("prevPosMid")

    stance = _compute_daily_stance(
        temp=temp,
        above20_pct=above20_pct,
        above_w_pct=above_w_pct,
        avg_bias=avg_bias,
        taiex_bias20=taiex_bias20,
        ext_hot_cnt=ext_hot,
        ext_cold_cnt=ext_cold,
        pool_n=len(output_stocks),
        vix=vix,
        vix_ratio=vix_ratio,
        prev_pos_mid=prev_pos_mid,
    )

    # 2) 法人買最多 / 調節最多主題板塊（以最新一日法人淨買超 i1d 排序，其次近5日 ix）
    theme_sf = (sector_flows or {}).get("theme") or {}
    t_dates = theme_sf.get("dates") or []
    latest_bubbles = (theme_sf.get("snapshots") or {}).get(t_dates[-1], []) if t_dates else []
    buy_sorted = sorted(latest_bubbles, key=lambda b: (b.get("i1d", 0.0), b.get("ix", 0.0)), reverse=True)
    sell_sorted = sorted(latest_bubbles, key=lambda b: (b.get("i1d", 0.0), b.get("ix", 0.0)))

    top_buy_themes = [
        {
            "name": b["name"],
            "i1d": b.get("i1d", 0.0),
            "ix": b.get("ix", 0.0),
            "top": (b.get("top") or [])[:3],
        }
        for b in buy_sorted if b.get("i1d", 0.0) > 0
    ][:3]
    if not top_buy_themes and buy_sorted:
        top_buy_themes = [
            {"name": b["name"], "i1d": b.get("i1d", 0.0), "ix": b.get("ix", 0.0), "top": (b.get("top") or [])[:3]}
            for b in buy_sorted[:2]
        ]

    top_sell_themes = [
        {"name": b["name"], "i1d": b.get("i1d", 0.0), "ix": b.get("ix", 0.0)}
        for b in sell_sorted if b.get("i1d", 0.0) < 0
    ][:2]

    overheated_themes, fresh_inflow_themes = _analyze_theme_rotation(
        output_stocks=output_stocks,
        sector_flows=sector_flows,
        stock_bias_map=stock_bias_map,
    )

    # 3) 實戰三大精選清單：
    #    A) 動能強攻 (hotMomentum): 修正須「當日收紅 >0.5%」且「日乖離 <= 18%」避免把拉回股或過熱股當點火
    #    B) 低乖離蓄勢 (lowBiasFocus): 站上月線、乖離 0~8%、法人5日買超或動能正向、收盤不破低（適合偏保守低接）
    #    C) 高乖離警戒 (highBiasWarn): 日乖離 >= 15% 前 4 檔（提醒防追高）
    mom_candidates = []
    low_bias_candidates = []
    for s in output_stocks:
        m = s.get("momentum") or {}
        d_val = float(m.get("daily") or 0.0)
        d_del = float(m.get("dailyDelta") or 0.0)
        streak = int(m.get("strongStreak") or 0)
        val_yi = float(s.get("valYi") or 0.0)
        prev_c = float(s.get("prevClose") or s.get("price") or 1.0)
        c0 = float(s.get("price") or prev_c)
        chg_pct = round(((c0 / prev_c) - 1.0) * 100.0, 2) if prev_c > 0 else 0.0
        d_bias = stock_bias_map.get(s["id"])
        inst_5d_yi = float(s.get("inst5dYi") or 0.0)

        if val_yi >= 5.0 and d_val >= 6.0 and chg_pct > 0.5 and (d_bias is None or d_bias <= 18.0):
            mom_candidates.append({
                "id": s["id"],
                "name": s["name"],
                "price": c0,
                "chgPct": chg_pct,
                "daily": d_val,
                "delta": d_del,
                "bias": d_bias if d_bias is not None else 0.0,
                "isNew": streak == 1,
                "valYi": val_yi,
            })

        if (
            val_yi >= 5.0
            and d_bias is not None
            and 0.0 <= d_bias <= 8.0
            and chg_pct >= -0.5
            and (inst_5d_yi > 0.0 or d_val >= 3.0)
        ):
            low_bias_candidates.append({
                "id": s["id"],
                "name": s["name"],
                "price": c0,
                "chgPct": chg_pct,
                "bias": d_bias,
                "daily": d_val,
                "inst5dYi": inst_5d_yi,
                "valYi": val_yi,
            })

    mom_candidates.sort(key=lambda x: (1 if x["isNew"] else 0, x["chgPct"] >= 2.0, x["valYi"], x["daily"]), reverse=True)
    hot_momentum = mom_candidates[:4]

    low_bias_candidates.sort(key=lambda x: (x["inst5dYi"] > 0, x["daily"], x["valYi"]), reverse=True)
    low_bias_focus = low_bias_candidates[:4]
    high_bias_warn = ext_hot_list[:4]

    # 4) 關鍵分點同步集火 Top 3 買超 / Top 2 賣超（嚴格只計 4 碼純個股，排除 ETF；高準確率分點加權優先）
    co_buy_map: dict[str, dict] = {}
    co_sell_map: dict[str, dict] = {}
    for br in (key_branches or []):
        bname = br.get("name", "")
        is_hi_acc = "20日高準確率" in (br.get("tags") or [])
        for r in (br.get("topBuyAmt") or br.get("topBuy") or []):
            sid, sname, val = str(r[0]), str(r[1]), int(round(float(r[2])))
            if not _PURE_STOCK_RE.match(sid):
                continue
            obj = co_buy_map.setdefault(sid, {"id": sid, "name": sname, "cnt": 0, "hiCnt": 0, "lots": 0, "branches": []})
            obj["cnt"] += 1
            if is_hi_acc:
                obj["hiCnt"] += 1
            obj["lots"] += val
            obj["branches"].append(bname)
        for r in (br.get("topSellAmt") or br.get("topSell") or []):
            sid, sname, val = str(r[0]), str(r[1]), int(round(float(r[2])))
            if not _PURE_STOCK_RE.match(sid):
                continue
            obj = co_sell_map.setdefault(sid, {"id": sid, "name": sname, "cnt": 0, "hiCnt": 0, "lots": 0, "branches": []})
            obj["cnt"] += 1
            if is_hi_acc:
                obj["hiCnt"] += 1
            obj["lots"] += val
            obj["branches"].append(bname)

    branch_co_buy = sorted(
        [v for v in co_buy_map.values() if v["cnt"] >= 2],
        key=lambda x: (x["hiCnt"], x["cnt"], x["lots"]),
        reverse=True,
    )[:3]
    branch_co_sell = sorted(
        [v for v in co_sell_map.values() if v["cnt"] >= 2],
        key=lambda x: (x["cnt"], abs(x["lots"])),
        reverse=True,
    )[:2]

    # 5) 組合精簡直觀 08:00 盤前作戰簡報（5 秒看懂：定調水位 / 紀律 / 籌碼族群 / 留意與禁追 / 純個股分點集火）
    f_yi = float(market_inst_summary.get("foreignYi") or 0.0)
    t_yi = float(market_inst_summary.get("trustYi") or 0.0)
    f_st = int(market_inst_summary.get("foreignStreak") or 0)
    f_prev = int(market_inst_summary.get("foreignPrevStreak") or 0)

    f_dir = "買" if f_yi >= 0 else "賣"
    f_abs = abs(f_yi)
    f_num_str = f"{round(f_abs)}" if f_abs >= 10 else f"{f_abs:.1f}"
    line_foreign = f"外資 {dt_label} {f_dir}超 {f_num_str} 億"

    if f_st == 1 and f_prev <= -2:
        line_streak = f"終止連賣{abs(f_prev)}天｜投信 {t_yi:+.0f}億｜融資 {margin_chg_yi:+.1f}億"
    elif f_st == -1 and f_prev >= 2:
        line_streak = f"終止連買{f_prev}天｜投信 {t_yi:+.0f}億｜融資 {margin_chg_yi:+.1f}億"
    elif f_st >= 2:
        line_streak = f"連買{f_st}天｜投信 {t_yi:+.0f}億｜融資 {margin_chg_yi:+.1f}億"
    elif f_st <= -2:
        line_streak = f"連賣{abs(f_st)}天｜投信 {t_yi:+.0f}億｜融資 {margin_chg_yi:+.1f}億"
    else:
        line_streak = f"投信 {t_yi:+.0f}億｜融資 {margin_chg_yi:+.1f}億"

    theme_names = "、".join(t["name"] for t in top_buy_themes[:2]) if top_buy_themes else "輪動整理"
    sell_theme_names = "、".join(t["name"] for t in top_sell_themes[:2])
    line_theme = f"法人買：{theme_names}" + (f"｜調節：{sell_theme_names}" if sell_theme_names else "")

    tb20_str = f"月乖 {taiex_bias20:+.1f}%｜" if taiex_bias20 is not None else ""
    vix_str = f"｜VIX {vix}" + ("(逆)" if (vix_ratio and vix_ratio >= 1.0) else "") if vix else ""
    line_heat_bias = f"熱度 {temp}° {zone_ico}{zone_lbl}｜站月線 {above20_pct}%｜{tb20_str}過熱 {ext_hot}檔{vix_str}"

    mom_str = "、".join(f"{'新' if m['isNew'] else ''}{m['name']}({m['chgPct']:+.1f}%)" for m in hot_momentum[:3])
    lowb_str = "、".join(f"{x['name']}({x['bias']:+.1f}%)" for x in low_bias_focus[:3])
    warnb_str = "、".join(f"{x['name']}(+{x['bias']:.0f}%)" for x in high_bias_warn[:3])
    cb_str = "、".join(f"{c['name']}({c['cnt']}家)" for c in branch_co_buy[:3])

    hot_th_short = "、".join(f"{t['name']}(均乖{t['avgBias']:+.0f}%)" for t in overheated_themes[:2])
    fresh_th_short = "、".join(f"{t['name']}({t['i1d']:+.0f}億)" for t in fresh_inflow_themes[:2])

    # 5) 系統性崩盤減碼雷達（5 燈跨市場預警：VIX倒掛 / HYG信用 / 台幣×費半 / 20MA廣度 / 破月籌碼）
    def _compute_crash_radar() -> dict:
        mm = market_macro or {}
        v_val = mm.get("vix")
        v_rat = mm.get("vixTermRatio")
        hyg_b60 = mm.get("hygBias60Pct")
        hyg_r5 = mm.get("hygRet5dPct")
        hi_r5 = mm.get("hygIefRatioRet5dPct")
        twd = mm.get("usdTwd")
        twd_r5 = mm.get("usdTwdRet5dPct")
        twd_b20 = mm.get("usdTwdBias20Pct")
        sox_b20 = mm.get("soxBias20Pct")
        sox_b60 = mm.get("soxBias60Pct")
        sox_r5 = mm.get("soxRet5dPct")
        b20_streak = int(mm.get("taiexBelow20Streak") or 0)

        l1_on = bool((v_rat is not None and v_rat >= 1.0) or (v_val is not None and v_val >= 25.0))
        l1_val = f"VIX {v_val:.1f} / 比 {v_rat:.2f}" if (v_val is not None and v_rat is not None) else (f"VIX {v_val:.1f}" if v_val is not None else "待更新")

        l2_has = hyg_b60 is not None or hyg_r5 is not None or hi_r5 is not None
        l2_on = bool(
            (hyg_b60 is not None and hyg_r5 is not None and hyg_b60 <= -0.5 and hyg_r5 <= -1.2)
            or (hi_r5 is not None and hi_r5 <= -1.5 and (hyg_b60 is None or hyg_b60 < 0))
        )
        l2_val = f"HYG 季乖{hyg_b60:+.1f}% · 5日{hyg_r5:+.1f}%" if (hyg_b60 is not None and hyg_r5 is not None) else ("待下次排程更新" if not l2_has else f"信用5日{hi_r5:+.1f}%")

        l3_has = twd is not None or sox_b20 is not None
        l3_on = bool(
            (twd_r5 is not None and twd_b20 is not None and sox_b20 is not None and twd_r5 >= 0.7 and twd_b20 > 0 and sox_b20 < 0)
            or (sox_b60 is not None and sox_r5 is not None and sox_b60 <= -2.0 and sox_r5 <= -4.0)
        )
        l3_parts = []
        if twd is not None and twd_r5 is not None:
            l3_parts.append(f"台幣{twd:.2f}({twd_r5:+.1f}%)")
        if sox_b20 is not None:
            l3_parts.append(f"費半月乖{sox_b20:+.1f}%")
        l3_val = " · ".join(l3_parts) if l3_parts else "待下次排程更新"

        l4_on = bool(above20_pct < 38.0 or (above20_pct < 42.0 and above_w_pct < 40.0))
        l4_val = f"站月 {above20_pct:.1f}% · 站週 {above_w_pct:.1f}%"

        taiex_weak = bool(b20_streak >= 2 or (taiex_bias20 is not None and taiex_bias20 <= -1.5))
        chip_weak = bool(f_yi <= -150.0 or f_st <= -3 or margin_chg_yi >= 10.0)
        l5_on = bool(taiex_weak and chip_weak)
        l5_val = f"月乖 {taiex_bias20:+.1f}% · 外資{f_yi:+.0f}億 · 融資{margin_chg_yi:+.0f}億" if taiex_bias20 is not None else f"外資{f_yi:+.0f}億 · 融資{margin_chg_yi:+.0f}億"

        items = [
            {"id": "vix", "name": "恐慌結構", "on": l1_on, "val": l1_val, "rule": "VIX/VIX3M ≥ 1.00 或 VIX ≥ 25"},
            {"id": "credit", "name": "信用流動性", "on": l2_on, "val": l2_val, "rule": "HYG破季線且5日跌≥1.2%"},
            {"id": "fx_sox", "name": "匯率×費半", "on": l3_on, "val": l3_val, "rule": "台幣急貶＋費半破線"},
            {"id": "breadth", "name": "盤面廣度", "on": l4_on, "val": l4_val, "rule": "高量池站月線 < 38%"},
            {"id": "taiex_chip", "name": "破月×籌碼", "on": l5_on, "val": l5_val, "rule": "加權破月線＋外資大賣/資增"},
        ]
        lights_on = sum(1 for it in items if it["on"])
        triggered_names = [it["name"] for it in items if it["on"]]
        if lights_on >= 4:
            lvl, badge, short_lbl = "danger", f"🔴 {lights_on}/5 紅燈崩盤", "紅燈崩盤"
            action = "系統性去槓桿！水位壓至 ≤20～30% 純核心現貨，嚴禁接刀，靜待 VIX 倒掛解除＋💎抄底亮燈。"
        elif lights_on == 3:
            lvl, badge, short_lbl = "high", "🟠 3/5 橘燈高危", "橘燈高危"
            action = "停止開新多單！逢無量反彈分 2～3 天降水位至 30～40%（或搭配小台／反向避險）。"
        elif lights_on == 2:
            lvl, badge, short_lbl = "warn", "🟡 2/5 黃燈警戒", "黃燈清融資"
            action = "立刻歸零融資槓桿、汰弱留強，總水位壓回 50～60%，不再追突破。"
        else:
            lvl, badge, short_lbl = "safe", f"🟢 {lights_on}/5 正常", "正常安全"
            action = "系統性崩盤風險低，依個股 8MA 與停損紀律操作即可。"
        return {
            "lightsOn": lights_on,
            "total": 5,
            "level": lvl,
            "badge": badge,
            "short": short_lbl,
            "action": action,
            "triggered": triggered_names,
            "items": items,
        }

    crash_radar = _compute_crash_radar()
    if isinstance(market_macro, dict):
        market_macro["crashRadar"] = crash_radar

    morning_lines = [
        f"🚦 {stance['badge']}｜建議水位 {stance['posRange']}",
        f"🌡️ {line_heat_bias}",
        f"🎯 紀律：{stance['tactics']}（09:00-09:30 禁開新融資）",
        "",
        f"💰 {line_foreign}（{line_streak}）",
        f"📊 {line_theme}" + (f"\n🔥 新流入：{fresh_th_short}" if fresh_th_short else "") + (f"\n⚠️ 過熱防追：{hot_th_short}" if hot_th_short else ""),
        "",
    ]
    if crash_radar["lightsOn"] >= 2:
        trig_str = "、".join(crash_radar["triggered"])
        morning_lines.insert(0, f"🚨 【崩盤減碼雷達 {crash_radar['badge']}】{crash_radar['action']}（亮燈：{trig_str}）")
    if lowb_str:
        morning_lines.append(f"🟢 低乖離留意：{lowb_str}")
    if mom_str:
        morning_lines.append(f"🚀 動能轉強：{mom_str}")
    if warnb_str:
        morning_lines.append(f"🔴 高乖離禁追：{warnb_str}")
    if cb_str:
        morning_lines.append(f"🏦 準點集火(純個股)：{cb_str}")

    taiex = market_macro.get("taiex")
    taiex_chg = market_macro.get("taiexChg")
    taiex_pct = market_macro.get("taiexChgPct")
    taiex_date = str(market_macro.get("taiexDate") or "").strip()
    taiex_dt_tag = f"{taiex_date[5:].replace('-', '/')} " if taiex_date else ""
    taiex_line = (
        f"【加權收盤】{taiex_dt_tag}{taiex:,.0f} ({taiex_chg:+.0f} / {taiex_pct:+.2f}%)"
        if (taiex is not None and taiex_chg is not None and taiex_pct is not None)
        else ""
    )

    div_stocks = sorted(
        output_stocks,
        key=lambda s: abs(int(s.get("foreign1dLots") or 0)) + abs(int(s.get("trust1dLots") or 0)) * 1.5,
        reverse=True,
    )[:3]
    div_notes = []
    for ds in div_stocks:
        f_l = int(ds.get("foreign1dLots") or 0)
        t_l = int(ds.get("trust1dLots") or 0)
        h_l = int(ds.get("hedge1dLots") or 0)
        tot_l = f_l + t_l + h_l
        div_notes.append(f"{ds['name']}(外{f_l:+d}/投{t_l:+d}/合{tot_l:+d}張)")
    div_line = f"【法人個股動向】{'、'.join(div_notes)}" if div_notes else ""

    txf_val = market_macro.get("txf")
    txf_chg = market_macro.get("txfChg")
    tpex_val = market_macro.get("tpex")
    tpex_pct = market_macro.get("tpexChgPct")
    idx_extra = []
    if tpex_val is not None and tpex_pct is not None:
        idx_extra.append(f"櫃買 {tpex_val:.2f}({tpex_pct:+.2f}%)")
    txf_date = str(market_macro.get("txfDate") or "").strip()
    if txf_val is not None and taiex is not None:
        ref_dt = taiex_date or m_date
        if txf_date and ref_dt and txf_date != ref_dt:
            idx_extra.append(f"台指期 {txf_val:,.0f}({txf_date[5:].replace('-', '/')}資料，與{ref_dt[5:].replace('-', '/')}不同日)")
        else:
            basis_pts = round(float(txf_val) - float(taiex), 2)
            idx_extra.append(f"台指期 {txf_val:,.0f}({'正價差' if basis_pts >= 0 else '逆價差'}{basis_pts:+.2f}點)")
    extra_idx_line = f"【櫃買與期現價差】{' ｜ '.join(idx_extra)}" if idx_extra else ""

    evening_lines = (
        ([taiex_line] if taiex_line else [])
        + ([extra_idx_line] if extra_idx_line else [])
        + ([div_line] if div_line else [])
        + morning_lines
    )

    morning_title_prefix = f"🚨 崩盤雷達{crash_radar['lightsOn']}/5燈｜" if crash_radar["lightsOn"] >= 2 else "☀️ 08:00 台股盤前簡報｜"

    return {
        "marketDate": m_date,
        "dateLabel": dt_label,
        "foreignYi": f_yi,
        "trustYi": t_yi,
        "dealerYi": float(market_inst_summary.get("dealerYi") or 0.0),
        "totalInstYi": float(market_inst_summary.get("totalYi") or 0.0),
        "marginChgYi": margin_chg_yi,
        "foreignStreak": f_st,
        "foreignPrevStreak": f_prev,
        "trustStreak": int(market_inst_summary.get("trustStreak") or 0),
        "lineForeign": line_foreign,
        "lineStreak": line_streak,
        "lineTheme": line_theme,
        "lineHeatBias": line_heat_bias,
        "stance": stance,
        "crashRadar": crash_radar,
        "topBuyThemes": top_buy_themes,
        "topSellThemes": top_sell_themes,
        "overheatedThemes": overheated_themes,
        "freshInflowThemes": fresh_inflow_themes,
        "thermo": {
            "temp": temp,
            "zoneLabel": zone_lbl,
            "icon": zone_ico,
            "above20Pct": above20_pct,
            "aboveWPct": above_w_pct,
            "avgBias": avg_bias,
            "taiexBias20": taiex_bias20,
            "extremeHot": ext_hot,
            "extremeCold": ext_cold,
            "vix": vix,
            "vixTermRatio": vix_ratio,
        },
        "hotMomentum": hot_momentum,
        "lowBiasFocus": low_bias_focus,
        "highBiasWarn": high_bias_warn,
        "branchCoBuy": branch_co_buy,
        "branchCoSell": branch_co_sell,
        "instHist": market_inst_hist,
        "barkTitleMorning": f"{morning_title_prefix}{stance['short']} ({temp}°)",
        "barkBodyMorning": "\n".join(morning_lines),
        "barkTitleEvening": f"📊 {dt_label} 盤後｜{stance['short']} ({temp}°)",
        "barkBodyEvening": "\n".join(evening_lines),
    }

def main():
    now_tw = datetime.now(TW_TZ)
    print("=" * 76)
    print(f"🚀 開始更新台股布林 × 動能節奏 × 權證大單 × 板塊資金流 v5.3 ({now_tw.strftime('%Y-%m-%d %H:%M:%S CST')})")
    print("=" * 76)

    liquid_stocks, market_dates, warrant_map, all_vol_lots, all_val_k, all_stock_index = fetch_liquid_stocks_and_warrants(
        min_money=CONFIG["FETCH_MIN_TRADING_MONEY"],
        max_stocks=CONFIG["MAX_STOCKS"],
        exclude_etf=CONFIG["EXCLUDE_ETF"],
    )
    margin_map = fetch_official_margin_map()

    valid_dates = [d for d in market_dates.values() if d]
    latest_market_date = max(valid_dates) if valid_dates else now_tw.strftime("%Y-%m-%d")
    existing = load_existing_cache(CONFIG["OUTPUT_FILE"])
    stf_map = fetch_taifex_stf_contract_map(existing.get("meta", {}).get("stfContractMap"))
    issued_shares_map = fetch_twse_issued_shares_map()
    spot_px_map = {s["id"]: float(s.get("openapiClose") or 0.0) for s in liquid_stocks}
    futures_map, futures_date, tx_info = fetch_official_stock_futures(stf_map, spot_px_map, all_vol_lots)
    print(
        f"📊 TWSE日: {market_dates['twse']} | TPEx日: {market_dates['tpex']} | "
        f"高量池: {len(liquid_stocks)} 檔 | 權證對應標的: {len(warrant_map)} 檔"
    )

    prev_by_id = {s["id"]: s for s in existing.get("stocks", [])}

    is_same_schema = existing.get("meta", {}).get("schemaVersion", 0) >= 3
    can_reuse_daily = (
        not CONFIG["FORCE_FULL_REFRESH"]
        and is_same_schema
        and existing.get("meta", {}).get("marketDate") == latest_market_date
        and len(prev_by_id) >= 30
    )

    if not is_same_schema and prev_by_id:
        print("🆕 偵測到舊版 data.json，執行 v3 升級更新（補齊動能指標、外資連買天數與熱門權證合約）...")

    if can_reuse_daily:
        prev_ts = existing.get("meta", {}).get("updatedAt", "")
        if now_tw.hour >= 16 and prev_ts[:10] == now_tw.strftime("%Y-%m-%d") and prev_ts[11:16] < "16:00":
            print("🕓 已過 16:00 法人揭露時間，執行完整更新補齊最新三大法人與自營商避險...")
            can_reuse_daily = False
        else:
            print(f"⚡ 快取命中 (日期 {latest_market_date})：重用歷史日線與法人，重算官方收盤校正、動能與權證！")

    client = FinMindFreeClient(CONFIG["FINMIND_TOKEN"], CONFIG["FINMIND_URL"])
    industry_map = {} if can_reuse_daily else fetch_industry_map(client)

    daily_start = (now_tw - timedelta(days=CONFIG["DAILY_LOOKBACK_DAYS"])).strftime("%Y-%m-%d")
    inst_start = (now_tw - timedelta(days=150)).strftime("%Y-%m-%d")
    query_end = (now_tw + timedelta(days=1)).strftime("%Y-%m-%d")

    output_stocks = []

    for idx, item in enumerate(liquid_stocks, 1):
        sid = item["id"]
        market = item["market"]
        prev_rec = prev_by_id.get(sid)

        try:
            # --- A. 取得或重用月/週/日線與法人 ---
            if can_reuse_daily and prev_rec and prev_rec.get("bars", {}).get("M"):
                bars_m = [list(b) for b in prev_rec["bars"]["M"]]
                bars_w = [list(b) for b in prev_rec["bars"]["W"]]
                bars_d = [list(b) for b in prev_rec["bars"]["D"]]
                sector = prev_rec.get("sector", market.upper())
                inst_info = {
                    "instDaily": prev_rec.get("instDaily", []),
                    "foreign1dLots": prev_rec.get("foreign1dLots", 0),
                    "trust1dLots": prev_rec.get("trust1dLots", 0),
                    "hedge1dLots": prev_rec.get("hedge1dLots", 0),
                    "foreign5dLots": prev_rec.get("foreign5dLots", 0),
                    "trust5dLots": prev_rec.get("trust5dLots", 0),
                    "dealerSelf5dLots": prev_rec.get("dealerSelf5dLots", 0),
                    "hedge5dLots": prev_rec.get("hedge5dLots", 0),
                    "dealer5dLots": prev_rec.get("dealer5dLots", 0),
                    "foreignDays": prev_rec.get("foreignDays", 0),
                    "trustDays": prev_rec.get("trustDays", 0),
                }
            else:
                df_d = client.get_dataset("TaiwanStockPrice", sid, daily_start, query_end)
                time.sleep(CONFIG["FINMIND_SLEEP_SEC"])
                if df_d.empty or len(df_d) < 30:
                    continue

                df_d = df_d.rename(columns={
                    "max": "high",
                    "min": "low",
                    "Trading_Volume": "volume",
                    "Trading_money": "trading_money",
                }).sort_values("date").reset_index(drop=True)
                for col in ("open", "high", "low", "close", "volume"):
                    df_d[col] = pd.to_numeric(df_d[col], errors="coerce")
                df_d = df_d.dropna(subset=["close"])
                df_d = df_d[df_d["close"] > 0].reset_index(drop=True)
                if len(df_d) < 25:
                    continue

                last_fm_date = str(df_d.iloc[-1]["date"])[:10]
                if item["openapiDate"] and item["openapiClose"] > 0:
                    if item["openapiDate"] > last_fm_date:
                        df_d = pd.concat([df_d, pd.DataFrame([{
                            "date": item["openapiDate"],
                            "open": item["openapiOpen"],
                            "high": item["openapiHigh"],
                            "low": item["openapiLow"],
                            "close": item["openapiClose"],
                            "volume": item["openapiVolShares"],
                        }])], ignore_index=True)
                    elif item["openapiDate"] == last_fm_date:
                        df_d.loc[df_d.index[-1], "open"] = item["openapiOpen"]
                        df_d.loc[df_d.index[-1], "high"] = item["openapiHigh"]
                        df_d.loc[df_d.index[-1], "low"] = item["openapiLow"]
                        df_d.loc[df_d.index[-1], "close"] = item["openapiClose"]
                        if item["openapiVolShares"] > 0:
                            df_d.loc[df_d.index[-1], "volume"] = item["openapiVolShares"]

                df_w = daily_to_weekly(df_d)
                df_m = daily_to_monthly(df_d)

                bars_d, daily_dates = df_daily_to_compact_bars(df_d, CONFIG["KEEP_BARS_D"])
                bars_w, _ = df_daily_to_compact_bars(df_w, CONFIG["KEEP_BARS_W"])
                bars_m, _ = df_daily_to_compact_bars(df_m, CONFIG["KEEP_BARS_M"])
                sector = industry_map.get(sid, "上市" if market == "twse" else "上櫃")

                inst_info = fetch_institutional_series(client, sid, daily_dates, inst_start, query_end)

            # --- B. 刷新分K並校正官方收盤價 ---
            bars_30m = fetch_yfinance_intraday_compact(sid, market, "30m", CONFIG["KEEP_BARS_30M"])
            time.sleep(CONFIG["YFINANCE_SLEEP_SEC"])
            bars_60m = fetch_yfinance_intraday_compact(sid, market, "60m", CONFIG["KEEP_BARS_60M"])
            time.sleep(CONFIG["YFINANCE_SLEEP_SEC"])

            latest_price, prev_close = resolve_official_price_and_calibrate(
                item, bars_d, bars_w, bars_m, bars_30m, bars_60m
            )

            total_5d_lots = inst_info["foreign5dLots"] + inst_info["trust5dLots"] + inst_info["dealer5dLots"]
            inst_5d_yi = round((total_5d_lots * 1000.0 * latest_price) / 1e8, 2)

            # --- C. 計算日/週/法人動能、融資與權證大單 ---
            mom_obj = compute_momentum_metrics(bars_d, bars_w, inst_info, item["valYi"], inst_5d_yi)
            margin_obj = update_rolling_margin(prev_rec, margin_map.get(sid), latest_market_date)
            warrant_obj = update_rolling_warrant(prev_rec, warrant_map.get(sid), latest_market_date, item["valYi"])
            futures_obj = update_rolling_futures(prev_rec, futures_map.get(sid), futures_date or latest_market_date)

            output_stocks.append({
                "id": sid,
                "name": item["name"],
                "market": market,
                "sector": sector,
                "theme": resolve_stock_theme(sid, sector),
                "valYi": item["valYi"],
                "issuedSharesYi": issued_shares_map.get(sid, 0.0),
                "price": latest_price,
                "prevClose": prev_close,
                "foreign1dLots": inst_info["foreign1dLots"],
                "trust1dLots": inst_info["trust1dLots"],
                "hedge1dLots": inst_info["hedge1dLots"],
                "foreign5dLots": inst_info["foreign5dLots"],
                "trust5dLots": inst_info["trust5dLots"],
                "dealerSelf5dLots": inst_info["dealerSelf5dLots"],
                "hedge5dLots": inst_info["hedge5dLots"],
                "dealer5dLots": inst_info["dealer5dLots"],
                "foreignDays": inst_info["foreignDays"],
                "trustDays": inst_info["trustDays"],
                "inst5dYi": inst_5d_yi,
                "instDaily": inst_info["instDaily"],
                "momentum": mom_obj,
                "margin": margin_obj,
                "warrant": warrant_obj,
                "futures": futures_obj,
                "bars": {
                    "M": bars_m,
                    "W": bars_w,
                    "D": bars_d,
                    "60m": bars_60m,
                    "30m": bars_30m,
                },
            })

        except Exception as e:
            print(f"   [略過 {sid}] {e}")

        if idx % 25 == 0 or idx == len(liquid_stocks):
            print(f"   進度: {idx}/{len(liquid_stocks)} | 成功寫入: {len(output_stocks)} 檔 | FinMind 請求: {client.request_count}")

    market_weather = build_market_weather(output_stocks)
    sector_flows = {
        "sector": build_sector_capital_flows(output_stocks, group_field="sector", replay_days=5),
        "theme": build_sector_capital_flows(output_stocks, group_field="theme", replay_days=5),
    }
    market_macro = fetch_market_thermometer_macro(
        latest_market_date=latest_market_date,
        prev_macro=existing.get("meta", {}).get("marketMacro"),
        tx_info=tx_info,
    )
    # 若證交所官方 FMTQIK (taiexDate) 與多數個股日K都已進入今日，但 STOCK_DAY_ALL OpenAPI 尚未翻日，主動推進 marketDate
    taiex_dt = str(market_macro.get("taiexDate") or "").strip()
    if taiex_dt and taiex_dt > latest_market_date and output_stocks:
        bars_on_taiex_dt = 0
        for st_obj in output_stocks:
            d_bars = (st_obj.get("bars") or {}).get("D") or []
            if d_bars:
                try:
                    last_bar_dt = datetime.fromtimestamp(int(d_bars[-1][0]) / 1000.0, tz=TW_TZ).strftime("%Y-%m-%d")
                    if last_bar_dt >= taiex_dt:
                        bars_on_taiex_dt += 1
                except Exception:
                    pass
        if bars_on_taiex_dt >= max(10, len(output_stocks) // 2):
            print(f"📅 偵測 STOCK_DAY_ALL 尚未翻日 ({latest_market_date})，但官方指數與 {bars_on_taiex_dt}/{len(output_stocks)} 檔日K已達 {taiex_dt} -> 對齊 marketDate={taiex_dt}")
            latest_market_date = taiex_dt
    key_branches = fetch_key_broker_branches(
        all_vol_lots=all_vol_lots,
        all_val_k=all_val_k,
        latest_market_date=latest_market_date,
        prev_branches=existing.get("keyBranches"),
        output_stocks=output_stocks,
    )
    prev_inst_hist = existing.get("meta", {}).get("dailyDigest", {}).get("instHist")
    market_inst_hist, market_inst_summary = fetch_twse_market_inst_history(
        latest_market_date=latest_market_date,
        prev_hist=prev_inst_hist,
    )
    daily_digest = build_daily_digest(
        output_stocks=output_stocks,
        sector_flows=sector_flows,
        market_macro=market_macro,
        key_branches=key_branches,
        market_inst_hist=market_inst_hist,
        market_inst_summary=market_inst_summary,
        latest_market_date=latest_market_date,
        market_weather=market_weather,
        prev_digest=existing.get("meta", {}).get("dailyDigest"),
    )

    payload = {
        "meta": {
            "schemaVersion": CONFIG["SCHEMA_VERSION"],
            "updatedAt": now_tw.strftime("%Y-%m-%d %H:%M:%S CST"),
            "marketDate": latest_market_date,
            "twseDate": market_dates["twse"],
            "tpexDate": market_dates["tpex"],
            "stockCount": len(output_stocks),
            "keyBranchCount": len(key_branches),
            "marginCount": len(margin_map),
            "warrantUnderlyingCount": len(warrant_map),
            "futuresUnderlyingCount": len(futures_map),
            "stfContractMap": {k: list(v) for k, v in stf_map.items()},
            "stockIndex": all_stock_index if all_stock_index else (existing.get("meta", {}).get("stockIndex") or []),
            "marketWeather": market_weather,
            "marketMacro": market_macro,
            "sectorFlows": sector_flows,
            "dailyDigest": daily_digest,
            "source": "TWSE/TPEx 官方收盤/融資/三大法人/權證大單 + FinMind (月週日/法人避險) + MoneyDJ 關鍵分點 + yfinance (分K/VIX)",
            "finmindRequests": client.request_count,
            "reusedDailyCache": can_reuse_daily,
        },
        "stocks": output_stocks,
        "keyBranches": key_branches,
    }

    with open(CONFIG["OUTPUT_FILE"], "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))

    size_kb = os.path.getsize(CONFIG["OUTPUT_FILE"]) / 1024.0
    print("=" * 76)
    print(f"✅ 已產出 {CONFIG['OUTPUT_FILE']} v5.3 ({size_kb:.1f} KB, 共 {len(output_stocks)} 檔真實台股)")
    print("=" * 76)


if __name__ == "__main__":
    main()
