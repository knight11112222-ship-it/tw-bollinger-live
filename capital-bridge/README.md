# ⚡ 群益 API（SKCOM）本機毫秒級行情橋接（方案 A：純行情唯讀）

把你 Windows 電腦上的 **群益策略王 API (`SKQuoteLib`)** 串到手機網頁，享有無額度限制的 **1～2 秒真即時跳價（現股＋加權/櫃買＋台指期＋全池個股期貨＋權證）**；電腦關機時網頁會**自動退回 Cloudflare Worker 備援**，零中斷！

> 🔒 **安全保證**：本工具完全不載入下單元件 (`SKOrderLib`)，僅唯讀接收行情；帳號密碼只存在你自己電腦的 `.env` 檔，絕不經過 GitHub。

---

## 3 分鐘上手步驟（Windows 64 位元）

### 步驟 1：確認群益 64 位元 COM 元件已註冊
1. 從群益官網下載最新版 **群益 API (`SKCOM` x64)** 並解壓縮（例如 `C:\SKCOM\x64`）。
2. 對該資料夾裡的 `install.bat` 按右鍵 → **以系統管理員身分執行**（完成 `SKCOM.dll` 註冊）。
3. 確認你安裝的是 **64 位元 Python**（建議 Python 3.10～3.12，終端機執行 `python -c "import struct; print(struct.calcsize('P')*8)"` 應顯示 `64`）。

### 步驟 2：安裝免費 Cloudflare Tunnel（讓手機在外也能安全連回家裡電腦）
開一個 PowerShell 或命令提示字元執行一次即可：
```powershell
winget install Cloudflare.cloudflared
```

### 步驟 3：填好 `.env` 並點兩下啟動！
1. 把本資料夾裡的 `.env.example` 複製一份改名為 `.env`。
2. 用記事本打開 `.env`，填入：
   - `CAPITAL_ID`：你的群益身分證字號（大寫）
   - `CAPITAL_PASSWORD`：群益登入密碼
   - `BRIDGE_TOKEN`：自己隨便設一組密碼（例如 `my_fast_quote_888`）
   - `SKCOM_DLL_PATH`：若元件已用 `install.bat` 註冊可留空，或填 `C:\SKCOM\x64\SKCOM.dll`
3. 直接點兩下 **`start_bridge.bat`**！
   - 看到 `✅ 3003 就緒！已訂閱 XXX 檔` 代表群益行情已經開始毫秒級串流。
   - 另一個視窗會印出一段免費加密網址：`https://xxxxx.trycloudflare.com`。

### 步驟 4：貼進手機網頁
1. 打開你的網頁 → 右上角 **⚙️ 設定** → 找到 **⚡ 群益 API 本機極速通道**。
2. 貼上剛剛的 `https://xxxxx.trycloudflare.com` 與你在 `.env` 設的 `BRIDGE_TOKEN`。
3. 點 **🔌 測群益連線** → 看到台積電／台指期報價跳出來後點 **💾 儲存並啟用**，即可把更新頻率切到 **每 2 秒**！

---

## 常見問題排解
- **登入回傳 `2017`**：已內建登入前自動掛載 `OnReplyMessage -> -1`，若仍發生請確認沒有同時重複登入過多連線。
- **登入回傳 `9996`**：群益 `SKCOM.dll` 版本過舊，請至群益官網下載最新版覆蓋並重跑 `install.bat`。
- **想固定網址（每次重開電腦不用重貼）**：到 Cloudflare Zero Trust 後台建一個免費 Named Tunnel 綁定自己的網域，指向 `http://127.0.0.1:8765` 即可永久固定網址。
