# Windows Local MCP Live Mode (`feat/windows-mcp-live`)

> 🌐 **Language:** **English** | [繁體中文](WINDOWS_MCP_LIVE.zh-TW.md)

An opt-in, pure-Python local live drive mode for `freefall mcp` on Windows—no Rust toolchain, no extra terminal window, and no separate planner API key required when driving Freefall from an MCP-capable assistant (Antigravity, Claude Desktop / Claude Code, Cursor, etc.).

> **Upstream status:** This branch is a community fork based on `walidboulanouar/freefall` (`v0.6.0`, MIT License) while official Windows `--stay` + accessibility element tables are tracked in upstream issue `#1510` and PR `#1685`.

## What this branch adds

1. **Opt-in local live modes (`FREEFALL_MCP_LIVE=1`): `background` + `drive`**
   - Sessions still start safely in `dry-run` mode until the MCP client explicitly calls `freefall_set_mode("background")` or `freefall_set_mode("drive")`.
   - **Private + Background mode (`mode="background"` + `freefall_observe(window="...")`)**: binds a single window by executable name or title (e.g. `"CalculatorApp"`, `"notepad"`, `"msedge"`), stops any background full-display capture and pins the bound window frame so display frames cannot overwrite coordinates, captures it via Win32 `PrintWindow` when `image=True` (or zero-repaint window metadata when `image=False`), and acts through Windows UI Automation patterns (`InvokePattern`, `TogglePattern`, `SelectionItemPattern`, `ExpandCollapsePattern`, `ValuePattern`) or posted child-window messages **without moving your mouse cursor or stealing foreground focus** (Chromium-based browsers like Edge/Chrome/Brave/Vivaldi/Opera/Arc automatically use `PostMessageW` clicks and UTF-16 `WM_CHAR` typing—plus standard Win32 Enter keydown/char/keyup triples for newlines in `contenteditable` editors—at the UIA element center for `#N` actions to avoid Chromium's focus-stealing `Invoke`/`SetValue` patterns, and `uia_win` automatically aligns Chromium's `Document` subtree onto its parent `Pane` on mixed-DPI / negative-origin multi-monitor setups; note that Chromium pauses rendering and UIA updates while a browser window is 100% occluded, so keep Chromium browsers visible on a secondary monitor or side-by-side).
   - **Drive mode (`mode="drive"`)**: uses Freefall's built-in Python `WindowsBackend` (`SendInput`) and low-level `UserInputMonitor` (`WH_KEYBOARD_LL` / `WH_MOUSE_LL`).
   - Refuses live modes if the input monitor hook cannot be installed.
   - Pressing **Esc twice** at any time immediately trips the kill switch, cancels in-flight actions, releases held keys/buttons, and reverts the session to `dry-run`.
   - Typing is automatically interrupted if real user input is detected mid-line.
   - `SafetyGate` remains active in both modes: dangerous shell commands (e.g. `rm -rf`, `shutdown`, etc.) are blocked, close/delete/credential shortcuts (e.g. `Alt+F4`, `Shift+Delete`) fail fast instead of hanging 60 seconds, and foreground-app detection lets `press return` work normally in browsers/editors (e.g. `msedge.exe`, `chrome.exe`, `notepad.exe`) while still blocking unconfirmed `Return` in Windows terminals/IDEs (`powershell.exe`, `cmd.exe`, `windowsterminal.exe`, `code.exe`, etc.).
2. **Windows UI Automation element table + ultra-fast text-only `freefall_observe`**
   - `freefall_observe` automatically reads visible interactive controls of the foreground Windows app via zero-dependency `ctypes` COM (`ElementFromHandleBuildCache`) and returns `front_app` + `elements` (`#1 button "OK" @(112,661) [84,653,55,16]`) mapped directly into JPEG pixel coordinates.
   - Password fields are masked as `password "password field"` and `freefall_act` refuses `#N` actions targeting them.
   - Pass `image=False` to skip attaching the JPEG for ultra-fast, low-token text-only inspection.
   - `freefall_act` supports `#N` shorthand (`click #1`, `double #1`, `press #1`, `focus #1`, `type #1 "text"`) alongside batched multi-step lines (up to 12 lines per call).
3. **Multi-monitor `freefall_observe(display=...)`**
   - `freefall_observe` returns `width`, `height`, active `display`, and a `displays` list (`index`, `id`, `main`, `x`, `y`, `width`, `height`).
   - Pass `display=1` (main), `display=2` (secondary), or `display=0` (monitor under cursor) to switch capture on the fly; subsequent `freefall_act` clicks automatically map to that monitor's virtual-screen coordinates (including negative offsets).
4. **Windows scroll distance fix (`#3393`) & optional scroll inversion**
   - Updates `src/freefall/act/windows.py` to 40 wheel units per scroll line (matching `clients/windows/src/keys.rs`), preventing 3× scroll overshoot on Windows' default 3-lines-per-notch setting.
   - Optional `FREEFALL_INVERT_SCROLL=1` environment variable for machines using software natural/reversed wheel scrolling (e.g. Logitech Options+).

## Quick start (Windows 10/11)

### 1. Clone and install into a virtualenv

```powershell
git clone -b feat/windows-mcp-live https://github.com/BreezeKitten/freefall.git
cd freefall
python -m venv .venv
.\.venv\Scripts\pip.exe install -e .
```

### 2. Configure your MCP client

Point your MCP client's config (for example `~/.gemini/config/mcp_config.json` in Antigravity, or your Claude / Cursor MCP config) at the virtualenv's `freefall.exe`:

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

### 3. Reload your MCP client and use it

- **Background mode (recommended, zero focus/cursor steal):**
  - Call `freefall_observe(window="msedge", image=False)` to bind a window and read `#N` elements.
  - Call `freefall_set_mode("background")`, then `freefall_act(lines=["click #43", 'type #1 "hello"', "scroll 640 400 0 360"])` (`+dy` scrolls down in both `background` and `drive` modes).
  - Call `freefall_set_mode("dry-run")` when finished—or press **Esc twice** at any moment to stop immediately.
- **Foreground drive mode:**
  - Call `freefall_observe()` (or `freefall_observe(display=2)` for a second monitor) to inspect the screen.
  - Call `freefall_set_mode("drive")`, then `freefall_act(...)`, and return to `freefall_set_mode("dry-run")` when finished.

## Differences from upstream `#1510` / `#1685`

- **Input paths:** Supports both pure-Python **Private + Background mode** (`PrintWindow` single-window capture + UIA `Invoke`/`Toggle`/`Select`/`Value` patterns without moving the cursor) and foreground `SendInput` (`drive` mode for canvas apps / global shortcuts).
- **Element table:** Uses zero-dependency `ctypes` UIA (`ElementFromHandleBuildCache`) on either the bound background window or the foreground window, with password fields masked and blocked.
- **Default behavior unchanged:** Without `FREEFALL_MCP_LIVE=1`, `freefall mcp` behaves identically to upstream (`dry-run` only).
