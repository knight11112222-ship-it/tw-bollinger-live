import json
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
WARRANT_TYPE_RE = re.compile(r"(購|售)\d{2}$")

TW_WARRANT_ISSUERS = (
    "元大", "凱基", "群益", "富邦", "永豐", "國泰", "元富", "兆豐",
    "統一", "中信", "台新", "國票", "玉山", "康和", "第一", "華南",
    "日盛", "麥格", "摩根", "高盛", "美林", "瑞銀", "花旗", "法興",
    "合庫", "土銀", "彰銀", "台銀", "宏遠", "大慶", "福邦", "亞東",
)

CONFIG = {
    "SCHEMA_VERSION": 2,
    "FINMIND_TOKEN": os.getenv("FINMIND_TOKEN", "").strip(),
    "FINMIND_URL": "https://api.finmindtrade.com/api/v4/data",

    # 官方免費 OpenAPI（0 FinMind 額度消耗）
    "TWSE_OPENAPI_URL": "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
    "TPEX_OPENAPI_URL": "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
    "TWSE_MARGIN_URL": "https://openapi.twse.com.tw/v1/exchangeReport/MI_MARGN",
    "TPEX_MARGIN_URL": "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_margin_balance",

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
# 2. 官方免費 OpenAPI：個股成交值快篩 ＋ 同批解析全市場權證認購/認售動能
# ==============================================================================
def aggregate_warrants_from_rows(warrant_rows: list[dict], name_to_id: dict[str, str]) -> dict[str, dict]:
    """
    從 TWSE / TPEx 當日全市場報價清單直接加總各標的之認購／認售權證成交金額。
    0 額外 API 請求，精準比對台灣權證命名格式（標的簡稱 + 券商簡稱 + 期別 + 購/售 + 序號）。
    """
    if not warrant_rows or not name_to_id:
        return {}

    # 依名稱長度由長到短排序，避免短名稱誤匹配長名稱標的
    sorted_names = sorted(name_to_id.keys(), key=len, reverse=True)
    agg: dict[str, dict] = {}

    for row in warrant_rows:
        w_name = row["name"]
        m = WARRANT_TYPE_RE.search(w_name)
        if not m:
            continue
        w_type = m.group(1)  # "購" or "售"
        tval = row["tradeVal"]
        if np.isnan(tval) or tval <= 0:
            continue

        matched_sid = None
        for stock_name in sorted_names:
            if not w_name.startswith(stock_name):
                continue
            rest = w_name[len(stock_name):]
            if len(rest) >= 4 and (rest[:2] in TW_WARRANT_ISSUERS or re.match(r"^[\u4e00-\u9fff]{2}[0-9A-Z]{2}(購|售)\d{2}$", rest)):
                matched_sid = name_to_id[stock_name]
                break

        if not matched_sid:
            continue

        bucket = agg.setdefault(matched_sid, {"callVal": 0.0, "putVal": 0.0, "callCnt": 0, "putCnt": 0})
        if w_type == "購":
            bucket["callVal"] += tval
            bucket["callCnt"] += 1
        else:
            bucket["putVal"] += tval
            bucket["putCnt"] += 1

    result = {}
    for sid, b in agg.items():
        total_val = b["callVal"] + b["putVal"]
        call_ratio = round((b["callVal"] / total_val) * 100.0, 1) if total_val > 0 else 0.0
        result[sid] = {
            "totalWan": round(total_val / 10_000.0, 1),
            "callWan": round(b["callVal"] / 10_000.0, 1),
            "putWan": round(b["putVal"] / 10_000.0, 1),
            "callRatio": call_ratio,
            "callCnt": b["callCnt"],
            "putCnt": b["putCnt"],
        }
    return result


def fetch_liquid_stocks_and_warrants(
    min_money: float, max_stocks: int, exclude_etf: bool = True
) -> tuple[list[dict], dict, dict[str, dict]]:
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    records = []
    market_dates = {"twse": "", "tpex": ""}
    name_to_id: dict[str, str] = {}
    warrant_rows: list[dict] = []

    def _register_stock_name(sid: str, name: str):
        clean_name = name.strip()
        if len(clean_name) >= 2:
            name_to_id[clean_name] = sid
            # 常見權證簡稱會去掉 "-KY" 或 "*"
            alias = clean_name.replace("-KY", "").replace("*", "").strip()
            if len(alias) >= 2 and alias not in name_to_id:
                name_to_id[alias] = sid

    # 1) TWSE 上市
    resp_twse = requests.get(CONFIG["TWSE_OPENAPI_URL"], headers=headers, timeout=25)
    resp_twse.raise_for_status()
    for row in resp_twse.json():
        sid = str(get_any(row, ["Code", "證券代號"], "")).strip()
        name = str(get_any(row, ["Name", "證券名稱"], "")).strip()
        d_str = parse_roc_date(get_any(row, ["Date", "日期"], ""))
        if d_str and d_str > market_dates["twse"]:
            market_dates["twse"] = d_str
        trade_val = parse_number(get_any(row, ["TradeValue", "成交金額"]))
        close_px = parse_number(get_any(row, ["ClosingPrice", "收盤價"]))

        if ORDINARY_STOCK_RE.match(sid):
            _register_stock_name(sid, name)
            if not np.isnan(trade_val) and not np.isnan(close_px) and trade_val >= min_money:
                records.append({
                    "id": sid,
                    "name": name,
                    "market": "twse",
                    "valYi": round(trade_val / 1e8, 2),
                    "openapiClose": round(close_px, 2),
                    "openapiDate": d_str,
                })
        elif WARRANT_CODE_RE.match(sid) and WARRANT_TYPE_RE.search(name):
            warrant_rows.append({"code": sid, "name": name, "tradeVal": trade_val})

    # 2) TPEx 上櫃
    resp_tpex = requests.get(CONFIG["TPEX_OPENAPI_URL"], headers=headers, timeout=25)
    resp_tpex.raise_for_status()
    for row in resp_tpex.json():
        sid = str(get_any(row, ["SecuritiesCompanyCode", "代號"], "")).strip()
        name = str(get_any(row, ["CompanyName", "名稱"], "")).strip()
        d_str = parse_roc_date(get_any(row, ["Date", "資料日期"], ""))
        if d_str and d_str > market_dates["tpex"]:
            market_dates["tpex"] = d_str
        trade_val = parse_number(get_any(row, ["TransactionAmount", "成交金額(元)"]))
        close_px = parse_number(get_any(row, ["Close", "收盤"], ""))

        if ORDINARY_STOCK_RE.match(sid):
            _register_stock_name(sid, name)
            if not np.isnan(trade_val) and not np.isnan(close_px) and trade_val >= min_money:
                records.append({
                    "id": sid,
                    "name": name,
                    "market": "tpex",
                    "valYi": round(trade_val / 1e8, 2),
                    "openapiClose": round(close_px, 2),
                    "openapiDate": d_str,
                })
        elif WARRANT_CODE_RE.match(sid) and WARRANT_TYPE_RE.search(name):
            warrant_rows.append({"code": sid, "name": name, "tradeVal": trade_val})

    warrant_map = aggregate_warrants_from_rows(warrant_rows, name_to_id)
    records.sort(key=lambda x: x["valYi"], reverse=True)
    return records[:max_stocks], market_dates, warrant_map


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
# 4. FinMind 免費 API 客戶端（拆分外資／投信／自營自行／自營避險）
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


# ==============================================================================
# 5. 多週期 K 線轉換與緊湊序列化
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
    """輸出 [[ts_ms, open, high, low, close, volume_lots], ...] 與對應 YYYY-MM-DD 清單"""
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


def parse_institutional_df(df: pd.DataFrame, daily_dates: list[str]) -> dict:
    """
    將 FinMind 三大法人表拆分為 4 欄：[外資 F, 投信 T, 自營自行 DS, 自營避險 DH]
    其中自營避險 (Dealer_Hedging) 為權證認購大單所觸發之券商現貨避險核心指標。
    """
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

    trust_streak = 0
    for d in reversed(valid_dates):
        if piv.loc[d, "T"] > 0:
            trust_streak += 1
        else:
            break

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
        "trustDays": trust_streak,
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
# 6. 快取與滾動 5 日紀錄更新（融資與權證皆自動累積多日趨勢，0 額外 API）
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
        # 依日期覆蓋或附加最新一天
        hist = [h for h in prev_hist if h and h[0] != market_date]
        hist.append([market_date, latest_margin["bal"], latest_margin["chg"]])
        hist = hist[-5:]

        chg_5d = sum(h[2] for h in hist)
        # 計算融資連續減少天數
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
    w = latest_w or {"totalWan": 0.0, "callWan": 0.0, "putWan": 0.0, "callRatio": 0.0, "callCnt": 0, "putCnt": 0}

    hist = [h for h in prev_hist if h and h[0] != market_date]
    hist.append([market_date, w["totalWan"]])
    hist = hist[-5:]

    avg_wan = (sum(h[1] for h in hist) / len(hist)) if hist else 0.0
    vol_ratio = round(w["totalWan"] / avg_wan, 2) if avg_wan > 0 else (1.0 if w["totalWan"] > 0 else 0.0)
    to_stock_pct = round((w["totalWan"] / (val_yi * 10000.0)) * 100.0, 2) if val_yi > 0 else 0.0

    return {
        "totalWan": w["totalWan"],
        "callWan": w["callWan"],
        "putWan": w["putWan"],
        "callRatio": w["callRatio"],
        "callCnt": w["callCnt"],
        "putCnt": w["putCnt"],
        "volRatio": vol_ratio,
        "toStockPct": to_stock_pct,
        "hist": hist,
    }


def main():
    now_tw = datetime.now(TW_TZ)
    print("=" * 74)
    print(f"🚀 開始更新台股多週期布林 × 法人 × 融資 × 權證資料 v2 ({now_tw.strftime('%Y-%m-%d %H:%M:%S CST')})")
    print("=" * 74)

    liquid_stocks, market_dates, warrant_map = fetch_liquid_stocks_and_warrants(
        min_money=CONFIG["FETCH_MIN_TRADING_MONEY"],
        max_stocks=CONFIG["MAX_STOCKS"],
        exclude_etf=CONFIG["EXCLUDE_ETF"],
    )
    margin_map = fetch_official_margin_map()

    valid_dates = [d for d in market_dates.values() if d]
    latest_market_date = max(valid_dates) if valid_dates else now_tw.strftime("%Y-%m-%d")
    print(
        f"📊 TWSE日: {market_dates['twse']} | TPEx日: {market_dates['tpex']} | "
        f"高量池: {len(liquid_stocks)} 檔 | 權證對應標的: {len(warrant_map)} 檔"
    )

    existing = load_existing_cache(CONFIG["OUTPUT_FILE"])
    prev_by_id = {s["id"]: s for s in existing.get("stocks", [])}

    is_same_schema = existing.get("meta", {}).get("schemaVersion") == CONFIG["SCHEMA_VERSION"]
    can_reuse_daily = (
        not CONFIG["FORCE_FULL_REFRESH"]
        and is_same_schema
        and existing.get("meta", {}).get("marketDate") == latest_market_date
        and len(prev_by_id) >= 30
    )

    if not is_same_schema and prev_by_id:
        print("🆕 偵測到舊版 data.json，執行完整升級更新以補齊月線、融資、自營商避險與權證資料...")

    if can_reuse_daily:
        prev_ts = existing.get("meta", {}).get("updatedAt", "")
        if now_tw.hour >= 16 and prev_ts[:10] == now_tw.strftime("%Y-%m-%d") and prev_ts[11:16] < "16:00":
            print("🕓 已過 16:00 法人揭露時間，執行完整更新補齊最新三大法人與自營商避險...")
            can_reuse_daily = False
        else:
            print(f"⚡ 盤中快取命中 (日期 {latest_market_date} 未變動)：重用月/週/日線與法人，刷新分K/融資/權證！")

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
            # --- A. 取得或重用月線、週線、日線與三大法人（含自營避險） ---
            if can_reuse_daily and prev_rec and prev_rec.get("bars", {}).get("M"):
                bars_m = prev_rec["bars"]["M"]
                bars_w = prev_rec["bars"]["W"]
                bars_d = prev_rec["bars"]["D"]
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
                if item["openapiDate"] and item["openapiDate"] > last_fm_date and item["openapiClose"] > 0:
                    df_d = pd.concat([df_d, pd.DataFrame([{
                        "date": item["openapiDate"],
                        "open": item["openapiClose"],
                        "high": item["openapiClose"],
                        "low": item["openapiClose"],
                        "close": item["openapiClose"],
                        "volume": 0,
                    }])], ignore_index=True)

                df_w = daily_to_weekly(df_d)
                df_m = daily_to_monthly(df_d)

                bars_d, daily_dates = df_daily_to_compact_bars(df_d, CONFIG["KEEP_BARS_D"])
                bars_w, _ = df_daily_to_compact_bars(df_w, CONFIG["KEEP_BARS_W"])
                bars_m, _ = df_daily_to_compact_bars(df_m, CONFIG["KEEP_BARS_M"])
                sector = industry_map.get(sid, "上市" if market == "twse" else "上櫃")

                inst_info = fetch_institutional_series(client, sid, daily_dates, inst_start, query_end)

            # --- B. 即時刷新 yfinance 30m / 60m 分K ---
            bars_30m = fetch_yfinance_intraday_compact(sid, market, "30m", CONFIG["KEEP_BARS_30M"])
            time.sleep(CONFIG["YFINANCE_SLEEP_SEC"])
            bars_60m = fetch_yfinance_intraday_compact(sid, market, "60m", CONFIG["KEEP_BARS_60M"])
            time.sleep(CONFIG["YFINANCE_SLEEP_SEC"])

            latest_daily_close = bars_d[-1][4]
            prev_daily_close = bars_d[-2][4] if len(bars_d) >= 2 else latest_daily_close
            latest_price = latest_daily_close
            prev_close = prev_daily_close

            if bars_30m:
                last_30m_dt = datetime.fromtimestamp(bars_30m[-1][0] / 1000.0, tz=TW_TZ).strftime("%Y-%m-%d")
                last_d_dt = datetime.fromtimestamp(bars_d[-1][0] / 1000.0, tz=TW_TZ).strftime("%Y-%m-%d")
                if last_30m_dt > last_d_dt:
                    latest_price = bars_30m[-1][4]
                    prev_close = latest_daily_close
                elif last_30m_dt == last_d_dt:
                    latest_price = bars_30m[-1][4]

            total_5d_lots = inst_info["foreign5dLots"] + inst_info["trust5dLots"] + inst_info["dealer5dLots"]
            inst_5d_yi = round((total_5d_lots * 1000.0 * latest_price) / 1e8, 2)

            # --- C. 整合官方免費融資融券與權證動能 ---
            margin_obj = update_rolling_margin(prev_rec, margin_map.get(sid), latest_market_date)
            warrant_obj = update_rolling_warrant(prev_rec, warrant_map.get(sid), latest_market_date, item["valYi"])

            output_stocks.append({
                "id": sid,
                "name": item["name"],
                "market": market,
                "sector": sector,
                "valYi": item["valYi"],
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
                "inst5dYi": inst_5d_yi,
                "trustDays": inst_info["trustDays"],
                "instDaily": inst_info["instDaily"],
                "margin": margin_obj,
                "warrant": warrant_obj,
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

    payload = {
        "meta": {
            "schemaVersion": CONFIG["SCHEMA_VERSION"],
            "updatedAt": now_tw.strftime("%Y-%m-%d %H:%M:%S CST"),
            "marketDate": latest_market_date,
            "twseDate": market_dates["twse"],
            "tpexDate": market_dates["tpex"],
            "stockCount": len(output_stocks),
            "marginCount": len(margin_map),
            "warrantUnderlyingCount": len(warrant_map),
            "source": "TWSE/TPEx OpenAPI (報價/融資/權證) + FinMind (月週日/法人避險) + yfinance (分K)",
            "finmindRequests": client.request_count,
            "reusedDailyCache": can_reuse_daily,
        },
        "stocks": output_stocks,
    }

    with open(CONFIG["OUTPUT_FILE"], "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))

    size_kb = os.path.getsize(CONFIG["OUTPUT_FILE"]) / 1024.0
    print("=" * 74)
    print(f"✅ 已產出 {CONFIG['OUTPUT_FILE']} v2 ({size_kb:.1f} KB, 共 {len(output_stocks)} 檔真實台股)")
    print("=" * 74)


if __name__ == "__main__":
    main()
