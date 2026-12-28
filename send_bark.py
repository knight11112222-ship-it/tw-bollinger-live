"""
tw-bollinger-live Bark iOS 每日盤前／盤後重點推播腳本 (v5.0)

環境變數：
  BARK_URL      必填。可直接貼 Bark APP 複製的完整網址 (如 https://api.day.app/AbCdEf123456/)
                或只貼 Device Key (如 AbCdEf123456)。
  DASHBOARD_URL 選填。點擊通知後要開啟的看板網址，預設自動對應 GitHub Pages。
  DATA_FILE     選填。預設 data.json。

使用方式：
  python send_bark.py --mode morning
  python send_bark.py --mode evening
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests

TW_TZ = ZoneInfo("Asia/Taipei")


def resolve_bark_endpoint(raw_url: str) -> tuple[str, str]:
    """
    解析使用者貼上的 Bark 網址或 Device Key：
    - 輸入 https://api.day.app/KEY/任何文字 -> ("https://api.day.app/push", "KEY")
    - 輸入 https://my-bark.example.com/KEY -> ("https://my-bark.example.com/push", "KEY")
    - 輸入 KEY -> ("https://api.day.app/push", "KEY")
    """
    s = str(raw_url or "").strip()
    if not s:
        raise ValueError("未設定環境變數 BARK_URL，請至 GitHub Repo Settings → Secrets → Actions 新增 BARK_URL")

    if re.match(r"^https?://", s, re.I):
        u = urlparse(s)
        parts = [p for p in u.path.split("/") if p]
        if not parts:
            raise ValueError(f"BARK_URL 缺少 Device Key：{s}")
        device_key = parts[0]
        push_endpoint = f"{u.scheme}://{u.netloc}/push"
        return push_endpoint, device_key

    # 僅貼入 Device Key
    key = s.strip("/")
    return "https://api.day.app/push", key


def build_fallback_digest(data: dict) -> dict:
    """若 data.json 尚未升級至 v5.0 (無 dailyDigest)，仍可即時組出基本盤前重點"""
    meta = data.get("meta") or {}
    stocks = data.get("stocks") or []
    m_date = meta.get("marketDate") or datetime.now(TW_TZ).strftime("%Y-%m-%d")
    macro = meta.get("marketMacro") or {}

    top_mom = sorted(
        [s for s in stocks if float((s.get("momentum") or {}).get("daily") or 0) >= 6.0],
        key=lambda x: float(x.get("valYi") or 0),
        reverse=True,
    )[:3]
    mom_str = "、".join(s["name"] for s in top_mom) if top_mom else "無"

    lines = [
        f"資料日期：{m_date}（共 {len(stocks)} 檔高量股）",
        f"動能強勢：{mom_str}",
    ]
    if macro.get("vix") is not None:
        lines.append(f"美股 VIX：{macro['vix']}（期限比 {macro.get('vixTermRatio', '-')}）")

    return {
        "barkTitleMorning": "還有 30 分鐘開盤｜台股盤前重點",
        "barkBodyMorning": "\n".join(lines),
        "barkTitleEvening": f"📊 {m_date} 台股盤後重點整理",
        "barkBodyEvening": "\n".join(lines),
    }


def send_bark_notification(
    bark_url: str,
    title: str,
    body: str,
    dashboard_url: str = "",
    group: str = "台股看板",
    sound: str = "minuet",
    dry_run: bool = False,
    notif_id: str = "",
) -> dict:
    endpoint, device_key = resolve_bark_endpoint(bark_url)
    payload = {
        "device_key": device_key,
        "title": title,
        "body": body,
        "group": group,
        "sound": sound,
        "isArchive": "1",
    }
    if notif_id:
        payload["id"] = notif_id
    if dashboard_url:
        payload["url"] = dashboard_url

    if dry_run:
        print("=== DRY RUN (未實際送出) ===")
        print("Endpoint:", endpoint)
        print("Title:", title)
        print("Body:\n" + body)
        if dashboard_url:
            print("URL:", dashboard_url)
        return {"code": 200, "message": "dry-run"}

    resp = requests.post(
        endpoint,
        json=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        timeout=20,
    )
    resp.raise_for_status()
    res = resp.json()
    if int(res.get("code", 0)) != 200:
        raise RuntimeError(f"Bark 推播回傳失敗：{res}")
    return res


def main():
    parser = argparse.ArgumentParser(description="Send daily Taiwan stock digest via Bark")
    parser.add_argument("--mode", choices=("morning", "evening"), default="morning")
    parser.add_argument("--data", default=os.getenv("DATA_FILE", "data.json"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not os.path.exists(args.data):
        print(f"❌ 找不到 {args.data}，請先執行 update_data.py")
        sys.exit(1)

    with open(args.data, "r", encoding="utf-8") as f:
        data = json.load(f)

    digest = (data.get("meta") or {}).get("dailyDigest") or build_fallback_digest(data)

    if args.mode == "morning":
        title = digest.get("barkTitleMorning") or "☀️ 08:00 台股盤前簡報"
        body = digest.get("barkBodyMorning") or ""
    else:
        title = digest.get("barkTitleEvening") or "📊 台股盤後重點整理"
        body = digest.get("barkBodyEvening") or ""

    bark_url = os.getenv("BARK_URL", "").strip()
    dashboard_url = os.getenv("DASHBOARD_URL", "").strip()

    if not bark_url and not args.dry_run:
        print("⚠️ 尚未在 GitHub Secrets 設定 BARK_URL，略過推播。")
        sys.exit(0)

    today_tw = datetime.now(TW_TZ).strftime("%Y%m%d")
    res = send_bark_notification(
        bark_url=bark_url or "https://api.day.app/DRY_RUN_KEY/",
        title=title,
        body=body,
        dashboard_url=dashboard_url,
        dry_run=args.dry_run,
        notif_id=f"tw_{args.mode}_{today_tw}",
    )
    print(f"✅ Bark 推播完成 ({args.mode}): {res}")


if __name__ == "__main__":
    main()
