# Windows 本機 MCP 即時操作與背景模式（`feat/windows-mcp-live`）

> 🌐 **Language:** [English](WINDOWS_MCP_LIVE.md) | **繁體中文**

這是一個專為 Windows 打造的純 Python、選擇性啟用（opt-in）本機即時控制擴充，讓任何支援 MCP 的 AI 助理（Antigravity、Claude Desktop / Claude Code、Cursor 等）都能直接透過 `freefall mcp` 操作 Windows 桌面與背景視窗——**不需 Rust 工具鏈、不需另外開終端視窗，也不需額外設定獨立的 planner API Key**。

> **上游狀態與授權聲明：** 本分支是基於 [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall)（`v0.6.0`，MIT License）建立的社群 fork；官方 Windows `--stay` 與輔助功能元素表進度追蹤於上游 issue `#1510` 與 PR `#1685`。

---

## 本分支新增的功能

### 1. 選擇性啟用的本機即時模式（`FREEFALL_MCP_LIVE=1`）：`background`＋`drive`
- Session 預設一律從最安全的 `dry-run` 啟動，直到 MCP 用戶端明確呼叫 `freefall_set_mode("background")` 或 `freefall_set_mode("drive")`。
- **Private + Background 背景模式（`mode="background"`＋`freefall_observe(window="...")`）**：
  - 依執行檔名稱或視窗標題綁定單一視窗（例如 `"msedge"`、`"CalculatorApp"`、`"notepad"`），且綁定時會自動停止背景全螢幕擷取並固定 `local_window_frame`，徹底避免被主螢幕全螢幕影格覆寫座標。
  - `image=True` 時透過 Win32 `PrintWindow` 擷取單一視窗畫面；`image=False` 時改走零重繪 `window_meta_frame`，速度更快、不閃爍。
  - **全程不移動滑鼠游標、不搶前景視窗焦點**：
    - 原生 Win32 / UWP App 透過 Windows UI Automation Pattern（`Invoke`、`Toggle`、`SelectionItem`、`ExpandCollapse`、`Value`）直接操作控制項。
    - Chromium 核心瀏覽器（`msedge.exe`、`chrome.exe`、`brave.exe`、`vivaldi.exe`、`opera.exe`、`arc.exe`）自動對 `#N` 點擊與輸入改走純 `PostMessageW`（點擊最深層子視窗 + UTF-16 `WM_CHAR` 逐碼點輸入，支援繁體中文、emoji 代理對，遇到 `\n` 送標準 Win32 Enter 三連訊息以相容 Lexical / ProseMirror 等 `contenteditable` 編輯器），完全避開 Chromium UIA `Invoke` / `SetValue` 強搶前景的問題。
    - 背景滾輪透過 `PostMessageW(WM_MOUSEWHEEL)` 直接送達目標視窗，正 `dy` 往下捲、負 `dy` 往上捲，與 `drive` 模式方向一致。
  - > **Chromium 遮蔽提醒：** 原生 App 即使被完全遮住也能背景擷取與操作；但 Chromium 系瀏覽器在被 100% 遮蓋時會觸發內建的 `NativeWindowOcclusionTrackerWin` 節能機制（畫面暫停繪製、網頁 UIA 節點暫停更新），建議將瀏覽器放在**副螢幕**或**並排露出一部分畫面**即可順暢背景操作。
- **Drive 前景模式（`mode="drive"`）**：
  - 使用 Freefall 內建的 Python `WindowsBackend`（`SendInput`）與底層輸入監控 `UserInputMonitor`（`WH_KEYBOARD_LL` / `WH_MOUSE_LL`），適合需要全域快捷鍵或 Canvas／遊戲等無法走 UIA 的畫面。
- **多層安全防護（`background` 與 `drive` 全程啟用）**：
  - 若底層輸入監控 Hook 無法安裝，拒絕進入任何即時操作模式。
  - 隨時連按兩下 **`Esc`** 立即觸發安全急停（Kill Switch）：中止執行中指令、釋放按住的鍵／滑鼠鍵並切回 `dry-run`。
  - 輸入文字中途若偵測到真人操作鍵鼠，會自動中止輸入。
  - `SafetyGate` 全程把關：阻擋危險系統／Shell 指令（如 `rm -rf`、`shutdown`）、危險快捷鍵（如 `Alt+F4`、`Shift+Delete`）立即拒絕而不卡死 60 秒，並即時偵測前景 App，讓瀏覽器與文字編輯器能正常按 `Return`，同時在 Windows 終端機與 IDE（`powershell.exe`、`cmd.exe`、`windowsterminal.exe`、`code.exe` 等）仍維持保護。

### 2. 零外部相依的 Windows UIA 元素表＋超高速純文字觀察
- `freefall_observe` 透過純 `ctypes` COM（`ElementFromHandleBuildCache`）讀取目標視窗或前景視窗的可互動元件，回傳 `front_app` 與已換算為截圖像素座標的 `elements`（例如 `#43 link "美食" @(78,299) [9,289,138,21]`）。
- **混合 DPI／負座標副螢幕自動校正**：自動偵測並修正 Chromium 在混合 DPI 多螢幕環境（例如副螢幕 2560×1440、125% 縮放、`y = -366`）下 UIA `Document` 節點座標偏移的問題，`background` 與 `drive` 模式同時受惠。
- **密碼欄保護**：自動遮蔽為 `password "password field"`，`freefall_act` 一律拒絕任何針對密碼欄的 `#N` 點擊或輸入。
- 傳入 `image=False` 可略過 JPEG 截圖，大幅降低 token 消耗與延遲。
- `freefall_act` 支援 `#N` 簡寫（`click #1`、`double #1`、`press #1`、`focus #1`、`type #1 "文字"`）與單次最多 12 行批次執行。

### 3. 多螢幕即時切換（`freefall_observe(display=...)`）
- 回傳 `width`、`height`、目前 `display` 與完整 `displays` 清單（`index`、`id`、`main`、`x`、`y`、`width`、`height`）。
- 傳入 `display=1`（主螢幕）、`display=2`（副螢幕）或 `display=0`（滑鼠所在螢幕）即可即時切換，座標自動對應虛擬桌面（含負偏移座標）。

### 4. Windows 滾輪距離修正（`#3393`）與可選滾輪反轉
- 將 `src/freefall/act/windows.py` 調整為每行 40 wheel units（對齊 `clients/windows/src/keys.rs`），修正 Windows 預設「每次捲動 3 行」造成的 3 倍過衝。
- 提供可選環境變數 `FREEFALL_INVERT_SCROLL=1`，讓使用軟體自然捲動／反轉滾輪（例如 Logitech Options+）的機器在 `drive` 模式也能統一維持「正 `dy` 往下捲」。

---

## 快速上手（Windows 10 / 11）

### 1. 下載分支並建立虛擬環境

```powershell
git clone -b feat/windows-mcp-live https://github.com/BreezeKitten/freefall.git
cd freefall
python -m venv .venv
.\.venv\Scripts\pip.exe install -e .
```

### 2. 設定你的 MCP 用戶端

在 MCP 設定檔（例如 Antigravity 的 `~/.gemini/config/mcp_config.json`，或 Claude Desktop / Cursor 的 MCP 設定）指向虛擬環境中的 `freefall.exe`：

```json
{
  "mcpServers": {
    "freefall": {
      "command": "C:\\path\\to\\freefall\\.venv\\Scripts\\freefall.exe",
      "args": ["mcp"],
      "env": {
        "FREEFALL_MCP_LIVE": "1"
      }
    }
  }
}
```

> 若你的滑鼠驅動（如 Logitech Options+）有開啟軟體自然捲動導致 `drive` 模式滾輪方向相反，可在 `env` 中加上 `"FREEFALL_INVERT_SCROLL": "1"`。

### 3. 重載 MCP 用戶端即可開始使用

- **背景模式（推薦，完全不搶主螢幕滑鼠與焦點）**：
  1. 呼叫 `freefall_observe(window="msedge", image=False)` 綁定視窗並取得 `#N` 元件表。
  2. 呼叫 `freefall_set_mode("background")`。
  3. 呼叫 `freefall_act(lines=["click #43", 'type #1 "你好"', "scroll 640 400 0 360"])`。
  4. 結束後呼叫 `freefall_set_mode("dry-run")`（或隨時連按兩下 **`Esc`** 立刻停止）。
- **前景 Drive 模式**：
  1. 呼叫 `freefall_observe()`（或 `freefall_observe(display=2)` 切換副螢幕）。
  2. 呼叫 `freefall_set_mode("drive")`，接著呼叫 `freefall_act(...)`。
  3. 結束後切回 `freefall_set_mode("dry-run")`。

---

## 與上游 `#1510` / `#1685` 的差異

- **輸入路徑**：同時提供純 Python **Private + Background 背景模式**（單視窗 `PrintWindow`＋UIA Pattern／Chromium `PostMessageW` 零搶焦點操作）與前景 `SendInput`（`drive` 模式）。
- **元件表**：使用零相依 `ctypes` UIA（`ElementFromHandleBuildCache`），支援背景綁定視窗與前景視窗，內建混合 DPI 座標校正與密碼欄阻擋。
- **預設行為不變**：未設定 `FREEFALL_MCP_LIVE=1` 時，`freefall mcp` 行為與上游完全一致（僅限 `dry-run`）。
