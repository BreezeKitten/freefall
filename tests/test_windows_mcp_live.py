"""Local MCP live drive mode (FREEFALL_MCP_LIVE=1): opt-in, Esc x2 kill switch, fast safety denials."""

from __future__ import annotations

import asyncio
import time
from io import BytesIO

import pytest
from PIL import Image

from freefall.config import Config
from freefall.server.session import Session
from freefall.types import DisplayGeometry, Frame


def _fake_frame(seq: int = 1, w: int = 640, h: int = 360) -> Frame:
    buf = BytesIO()
    Image.new("RGB", (w, h), "white").save(buf, "JPEG")
    return Frame(
        seq=seq,
        t=0.5,
        width=w,
        height=h,
        jpeg=buf.getvalue(),
        display=DisplayGeometry(
            display_id=1, x=0.0, y=0.0, width_pt=float(w), height_pt=float(h), scale=1.0, is_main=True
        ),
    )


class _FakeCapture:
    def __init__(self, ring):
        self.ring = ring
        self.stopped = False

    def stop(self):
        self.stopped = True


class _FakeMonitor:
    def __init__(self, killswitch, on_kill=None, error=None):
        self.killswitch = killswitch
        self.on_kill = on_kill
        self.error = error
        self.user_events = 0
        self.stopped = False

    def start(self):
        return self

    def stop(self):
        self.stopped = True


class _RecordingBackend:
    name = "fake-live"

    def __init__(self):
        self.events = []

    def post(self, e):
        self.events.append(e)


def _install_fakes(monkeypatch, *, monitor_error: str | None = None):
    monitors: list[_FakeMonitor] = []
    backend = _RecordingBackend()

    def make_monitor(ks, on_user_input=None, on_kill=None):
        m = _FakeMonitor(ks, on_kill=on_kill, error=monitor_error)
        monitors.append(m)
        return m

    monkeypatch.setattr("freefall.act.interrupt.UserInputMonitor", make_monitor)
    monkeypatch.setattr("freefall.act.backend.make_input_backend", lambda live: backend)
    return monitors, backend


def test_local_mcp_stays_dry_run_without_opt_in(monkeypatch):
    monkeypatch.delenv("FREEFALL_MCP_LIVE", raising=False)

    async def run():
        s = Session(Config(provider="fake", decider="local"))
        s.capture = _FakeCapture(s.ring)
        s.ring.push(_fake_frame())
        try:
            assert s.local_live is False
            assert s.mode == "dry-run"
            with pytest.raises(ValueError, match="mode unavailable"):
                await s.call("set_mode", mode="drive")
        finally:
            await s.close()

    asyncio.run(run())


def test_local_mcp_live_opt_in_click_type_and_observe_dimensions(monkeypatch):
    monkeypatch.setenv("FREEFALL_MCP_LIVE", "1")
    monitors, backend = _install_fakes(monkeypatch)

    async def run():
        s = Session(Config(provider="fake", decider="local"))
        s.capture = _FakeCapture(s.ring)
        s.ring.push(_fake_frame(seq=1, w=1280, h=720))
        try:
            # Starts safely in dry-run until explicitly switched to drive.
            assert s.local_live is True
            assert s.mode == "dry-run"
            obs = await s.call("observe")
            assert obs["width"] == 1280 and obs["height"] == 720 and obs["display"] == 1
            assert obs["mode"] == "dry-run"

            # Switching to drive arms the monitor and allows live input.
            res_mode = await s.call("set_mode", mode="drive")
            assert res_mode == {"mode": "drive"}
            assert len(monitors) == 1 and not monitors[0].stopped

            out = await s.call("act", lines=["click 100 200", 'type "hello"'])
            assert any(e.kind == "mouse_down" for e in backend.events)
            assert any(e.kind == "unicode" and e.text == "hello" for e in backend.events)
            assert len(out) == 2 and all("simulated" not in line for line in out)
        finally:
            await s.close()
        assert monitors[0].stopped is True

    asyncio.run(run())


def test_local_mcp_live_refuses_drive_when_monitor_fails(monkeypatch):
    monkeypatch.setenv("FREEFALL_MCP_LIVE", "1")
    monitors, _backend = _install_fakes(monkeypatch, monitor_error="hook blocked")

    async def run():
        s = Session(Config(provider="fake", decider="local"))
        s.capture = _FakeCapture(s.ring)
        s.ring.push(_fake_frame())
        try:
            with pytest.raises(ValueError, match="refusing live drive without the input monitor"):
                await s.call("set_mode", mode="drive")
            assert s.mode == "dry-run"
            assert monitors[0].stopped is True
        finally:
            await s.close()

    asyncio.run(run())


def test_local_mcp_live_blocks_dangerous_commands_and_fails_fast_on_confirm(monkeypatch):
    monkeypatch.setenv("FREEFALL_MCP_LIVE", "1")
    _monitors, backend = _install_fakes(monkeypatch)

    async def run():
        s = Session(Config(provider="fake", decider="local"))
        s.capture = _FakeCapture(s.ring)
        s.ring.push(_fake_frame())
        try:
            await s.call("set_mode", mode="drive")
            t0 = time.monotonic()
            out_shell = await s.call("act", lines=['type "rm -rf /"'])
            out_close = await s.call("act", lines=["press alt+f4"])
            elapsed = time.monotonic() - t0
            assert elapsed < 5.0, f"confirm should fail fast instead of waiting 60s (took {elapsed:.2f}s)"
            assert any("denied" in line for line in out_shell)
            assert any("denied" in line for line in out_close)
            assert backend.events == []
        finally:
            await s.close()

    asyncio.run(run())


def test_local_mcp_live_esc_twice_reverts_to_dry_run_and_can_rearm(monkeypatch):
    monkeypatch.setenv("FREEFALL_MCP_LIVE", "1")
    monitors, backend = _install_fakes(monkeypatch)

    async def run():
        s = Session(Config(provider="fake", decider="local"))
        s.capture = _FakeCapture(s.ring)
        s.ring.push(_fake_frame())
        try:
            await s.call("set_mode", mode="drive")
            mon = monitors[0]
            # Simulate Esc pressed twice within 1 second.
            assert mon.killswitch.on_escape(10.0) is False
            assert mon.killswitch.on_escape(10.2) is True
            mon.on_kill()
            await asyncio.sleep(0.05)
            assert s.mode == "dry-run"
            assert s.local_killswitch.stopped is True

            # Re-arming drive creates a fresh killswitch and resumes live input.
            await s.call("set_mode", mode="drive")
            assert s.mode == "drive" and not s.local_killswitch.stopped
            await s.call("act", lines=["click 50 50"])
            assert any(e.kind == "mouse_down" for e in backend.events)
        finally:
            await s.close()

    asyncio.run(run())


def test_local_mcp_observe_switches_display_and_maps_secondary_coords(monkeypatch):
    monkeypatch.setenv("FREEFALL_MCP_LIVE", "1")
    _monitors, backend = _install_fakes(monkeypatch)
    d1 = DisplayGeometry(display_id=1, x=0.0, y=0.0, width_pt=1920.0, height_pt=1080.0, scale=1.0, is_main=True)
    d2 = DisplayGeometry(display_id=2, x=1920.0, y=-366.0, width_pt=2560.0, height_pt=1440.0, scale=1.0, is_main=False)
    started_captures = []

    class _SwitchableCapturer:
        def __init__(self, _backend, display, clock, ring, **_kw):
            self.display = display
            self.ring = ring
            self.stopped = False

        def start(self):
            started_captures.append(self)
            buf = BytesIO()
            Image.new("RGB", (1280, 720), "white").save(buf, "JPEG")
            self.ring.push(
                Frame(
                    seq=0,
                    t=0.5,
                    width=1280,
                    height=720,
                    jpeg=buf.getvalue(),
                    display=self.display,
                )
            )
            return self

        def stop(self):
            self.stopped = True

    monkeypatch.setattr("freefall.capture.displays.list_displays", lambda: [d1, d2])
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda idx: d2 if idx == 2 else d1)
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda *_a, **_kw: object())
    monkeypatch.setattr("freefall.capture.capturer.Capturer", _SwitchableCapturer)

    async def run():
        s = Session(Config(provider="fake", decider="local"))
        try:
            obs1 = await s.call("observe", display=1)
            assert obs1["display"] == 1
            assert [d["id"] for d in obs1["displays"]] == [1, 2]

            obs2 = await s.call("observe", display=2)
            assert obs2["display"] == 2
            assert obs2["seq"] > obs1["seq"]
            assert started_captures[0].stopped is True

            # Click on display 2 maps into secondary display's global coordinates (x >= 1920, y can be negative).
            await s.call("set_mode", mode="drive")
            await s.call("act", lines=["click 100 100"])
            moves = [e for e in backend.events if e.kind == "mouse_move"]
            assert moves and moves[0].x > 1920.0 and moves[0].y < 0.0
        finally:
            await s.close()

    asyncio.run(run())


def test_local_mcp_live_allows_return_in_browser_but_blocks_in_windows_terminal(monkeypatch):
    monkeypatch.setenv("FREEFALL_MCP_LIVE", "1")
    _monitors, backend = _install_fakes(monkeypatch)
    active_bundle = ["msedge.exe"]

    class _FakeFrontApp:
        def front_pid(self):
            return 42

        def bundle_id(self, pid):
            return active_bundle[0]

    monkeypatch.setattr("freefall.act.focus.make_front_app", lambda: _FakeFrontApp())

    async def run():
        s = Session(Config(provider="fake", decider="local"))
        s.capture = _FakeCapture(s.ring)
        s.ring.push(_fake_frame(w=1280, h=720))
        try:
            await s.call("set_mode", mode="drive")
            # Browser address bar & search box: click + CJK type + Return works.
            out_edge = await s.call("act", lines=["click 1120 100", 'type "對帳"', "press Return"])
            assert not any("denied" in line for line in out_edge)
            assert any(e.kind == "unicode" and e.text == "對帳" for e in backend.events)
            assert any(e.kind == "key_down" and e.key == "return" for e in backend.events)

            # Windows terminals / IDEs: Return with unknown focus is still blocked fast.
            for term in ("powershell.exe", "pwsh.exe", "cmd.exe", "windowsterminal.exe", "code.exe"):
                backend.events.clear()
                active_bundle[0] = term
                out_term = await s.call("act", lines=['type "echo hi"', "press return"])
                assert any("denied" in line for line in out_term), (term, out_term)
                assert not any(e.kind == "key_down" and e.key == "return" for e in backend.events)
        finally:
            await s.close()

    asyncio.run(run())


def test_openai_decisions_missing_key_raises_provider_error(monkeypatch):
    from freefall.decide.base import Question
    from freefall.decide.openai_decisions import OpenAIDecisions
    from freefall.providers.base import ProviderError

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    decider = OpenAIDecisions()
    with pytest.raises(ProviderError, match="OPENAI_API_KEY"):
        asyncio.run(decider.decide([Question(name="q", kind="predicate", instructions="Is it visible?")]))


def test_mcp_freefall_tasks_returns_json_array_when_empty():
    from mcp.shared.memory import create_connected_server_and_client_session

    from freefall.mcp import build

    class _EmptyBridge:
        async def call(self, op, **args):
            assert op == "tasks"
            return []

        async def close(self):
            pass

    async def run():
        async with create_connected_server_and_client_session(build(_EmptyBridge())) as c:
            res = await c.call_tool("freefall_tasks", {})
            assert not res.isError
            assert len(res.content) == 1
            assert res.content[0].text == "[]"

    asyncio.run(run())


def test_uia_clip_and_expand_element_lines_with_password_guard():
    from freefall.act.mapping import Mapping
    from freefall.capture.uia_win import UIElement, _clip_to_mapping, expand_element_lines

    # Secondary monitor with negative Y offset (-366).
    m2 = Mapping(1280, 720, 1920.0, -366.0, 2560.0, 1440.0, 2)
    mapped = _clip_to_mapping((2120, -266, 2320, -166), m2)
    assert mapped == (150, 75, 100, 50, 100, 50)
    # Off-monitor rect is dropped.
    assert _clip_to_mapping((0, 0, 100, 100), m2) is None

    els = [
        UIElement(n=1, role="edit", name="搜尋", cx=600, cy=100, x=500, y=85, w=200, h=30, focused=True),
        UIElement(n=2, role="button", name="確定", cx=112, cy=661, x=84, y=653, w=55, h=16),
        UIElement(
            n=3, role="password", name="password field", cx=200, cy=200, x=150, y=190, w=100, h=20, password=True
        ),
    ]
    expanded = expand_element_lines(['type #1 "對帳"', "press return", "press #2", "double #2"], els)
    assert expanded == ["click 600 100", 'type "對帳"', "press return", "click 112 661", "double 112 661"]

    with pytest.raises(ValueError, match="password field"):
        expand_element_lines(['type #3 "secret"'], els)
    with pytest.raises(ValueError, match="password field"):
        expand_element_lines(["click #3"], els)
    with pytest.raises(ValueError, match="unknown element #99"):
        expand_element_lines(["click #99"], els)


def test_local_mcp_observe_image_false_and_act_by_element_id(monkeypatch):
    import json

    from mcp.shared.memory import create_connected_server_and_client_session

    from freefall.capture.uia_win import UIElement
    from freefall.mcp import build

    monkeypatch.setenv("FREEFALL_MCP_LIVE", "1")
    _monitors, backend = _install_fakes(monkeypatch)

    class _FakeFrontApp:
        def front_pid(self):
            return 42

        def bundle_id(self, pid):
            return "msedge.exe"

    fake_els = [UIElement(n=1, role="edit", name="Search", cx=300, cy=100, x=200, y=85, w=200, h=30, focused=True)]
    monkeypatch.setattr("freefall.act.focus.make_front_app", lambda: _FakeFrontApp())
    monkeypatch.setattr("freefall.capture.uia_win.read_foreground_elements", lambda mapping, **kw: fake_els)

    async def run():
        s = Session(Config(provider="fake", decider="local"))
        s.capture = _FakeCapture(s.ring)
        s.ring.push(_fake_frame(w=1280, h=720))
        try:
            async with create_connected_server_and_client_session(build(s)) as c:
                # image=False returns lightweight JSON + UIA elements without JPEG attachment.
                res = await c.call_tool("freefall_observe", {"image": False})
                assert not res.isError
                assert len(res.content) == 1
                data = json.loads(res.content[0].text)
                assert data["front_app"] == "msedge.exe"
                assert data["elements"] == ['#1 edit "Search" @(300,100) [200,85,200,30] *focused']

                await c.call_tool("freefall_set_mode", {"mode": "drive"})
                act_res = await c.call_tool("freefall_act", {"lines": ['type #1 "對帳"', "press return"]})
                assert not act_res.isError
                assert any(e.kind == "mouse_down" for e in backend.events)
                assert any(e.kind == "unicode" and e.text == "對帳" for e in backend.events)
                assert any(e.kind == "key_down" and e.key == "return" for e in backend.events)
        finally:
            await s.close()

    asyncio.run(run())


def test_find_window_prefers_exact_exe_then_title():
    from freefall.act.bg_win import WindowInfo, find_window

    wins = [
        WindowInfo(10, 100, "msedge.exe", "Calculator Docs - Edge", 0, 0, 1200, 800),
        WindowInfo(20, 200, "calculatorapp.exe", "小算盤", 100, 100, 420, 600),
        WindowInfo(30, 300, "notepad.exe", "未命名 - 記事本", 200, 200, 800, 600),
    ]
    assert find_window("CalculatorApp", wins).hwnd == 20
    assert find_window("notepad.exe", wins).hwnd == 30
    assert find_window("小算盤", wins).hwnd == 20
    assert find_window("nonexistent", wins) is None


def test_local_mcp_background_mode_binds_window_and_acts_without_sendinput(monkeypatch):
    import json

    from mcp.shared.memory import create_connected_server_and_client_session

    from freefall.act.bg_win import WindowInfo
    from freefall.capture.uia_win import UIElement
    from freefall.mcp import build

    monkeypatch.setenv("FREEFALL_MCP_LIVE", "1")
    _monitors, backend = _install_fakes(monkeypatch)
    win = WindowInfo(777, 4242, "calculatorapp.exe", "小算盤", 100, 100, 420, 600)
    fake_els = [
        UIElement(n=1, role="button", name="七", cx=60, cy=250, x=30, y=230, w=60, h=40),
        UIElement(n=2, role="edit", name="輸入", cx=150, cy=80, x=40, y=60, w=220, h=40),
        UIElement(n=3, role="password", name="password field", cx=150, cy=140, x=40, y=120, w=220, h=40, password=True),
    ]
    bg_calls = []

    monkeypatch.setattr("freefall.act.bg_win.find_window", lambda q: win if "calc" in q.lower() else None)
    monkeypatch.setattr("freefall.act.bg_win.get_window_info", lambda hwnd: win if hwnd == 777 else None)
    capture_calls = []

    def fake_capture(hwnd, clock, **kw):
        capture_calls.append(hwnd)
        return _fake_frame(seq=kw.get("seq", 1), w=320, h=500), win

    monkeypatch.setattr("freefall.act.bg_win.capture_window_frame", fake_capture)
    monkeypatch.setattr(
        "freefall.act.bg_win.window_meta_frame",
        lambda hwnd, clock, **kw: (_fake_frame(seq=kw.get("seq", 1), w=320, h=500), win),
    )
    monkeypatch.setattr("freefall.capture.uia_win.read_foreground_elements", lambda mapping, **kw: fake_els)

    def fake_bg_act(hwnd, el, mapping, action, text=None, *, exe=None):
        bg_calls.append((hwnd, el.n, action, text, exe))
        return "uia-value" if action == "type" else "uia-invoke"

    monkeypatch.setattr("freefall.act.bg_win.background_act_element", fake_bg_act)

    async def run():
        s = Session(Config(provider="fake", decider="local"))
        s.capture = _FakeCapture(s.ring)
        s.ring.push(_fake_frame())
        try:
            async with create_connected_server_and_client_session(build(s)) as c:
                # Background mode refuses to act before a window is bound.
                mode_res = await c.call_tool("freefall_set_mode", {"mode": "background"})
                assert not mode_res.isError
                assert json.loads(mode_res.content[0].text) == {"mode": "background"}
                unbound = await c.call_tool("freefall_act", {"lines": ["click #1"]})
                assert unbound.isError and "bound window" in unbound.content[0].text

                # Bind Calculator in Private + Background mode without JPEG (must NOT call PrintWindow).
                obs = await c.call_tool("freefall_observe", {"window": "CalculatorApp", "image": False})
                assert not obs.isError and len(obs.content) == 1
                assert capture_calls == []
                data = json.loads(obs.content[0].text)
                assert data["window"]["exe"] == "calculatorapp.exe"
                assert len(data["elements"]) == 3

                # Background click + type route through UIA patterns, NEVER SendInput.
                act = await c.call_tool("freefall_act", {"lines": ["click #1", 'type #2 "對帳"', "wait 10"]})
                assert not act.isError
                assert bg_calls == [
                    (777, 1, "click", None, "calculatorapp.exe"),
                    (777, 2, "type", "對帳", "calculatorapp.exe"),
                ]
                assert backend.events == []

                # Password fields and dangerous shell text stay blocked in background mode.
                pw_res = await c.call_tool("freefall_act", {"lines": ['type #3 "secret"']})
                assert "denied" in pw_res.content[0].text
                rm_res = await c.call_tool("freefall_act", {"lines": ['type #2 "rm -rf /"']})
                assert "denied" in rm_res.content[0].text
                assert len(bg_calls) == 2

                # Empty window="" unbinds back to display capture.
                await c.call_tool("freefall_observe", {"window": "", "image": False})
                assert s.local_window_hwnd is None
        finally:
            await s.close()

    asyncio.run(run())


def test_chromium_background_click_skips_uia_invoke_to_avoid_focus_steal(monkeypatch):
    import pytest

    from freefall.act import bg_win
    from freefall.act.mapping import Mapping
    from freefall.capture.uia_win import UIElement

    posted = []
    typed = []

    def fake_post(hwnd, gx, gy, *, button="left", double=False):
        posted.append((hwnd, gx, gy, button, double))
        return "postmessage-dblclick" if double else "postmessage-click"

    def fake_type(hwnd, gx, gy, text):
        typed.append((hwnd, gx, gy, text))
        return "postmessage-type"

    def fail_uia():
        raise AssertionError("Chromium background click/type must not call UIA Invoke/SetValue")

    monkeypatch.setattr(bg_win, "_post_client_click", fake_post)
    monkeypatch.setattr(bg_win, "_post_client_type", fake_type)
    monkeypatch.setattr(bg_win, "_get_thread_uia", fail_uia)

    mapping = Mapping.for_frame(_fake_frame(w=1280, h=688))
    el = UIElement(n=42, role="link", name="美食", cx=83, cy=319, x=40, y=300, w=86, h=38)
    edit = UIElement(n=1, role="edit", name="社群或主題", cx=505, cy=541, x=398, y=528, w=214, h=27)
    pw = UIElement(n=99, role="password", name="password field", cx=100, cy=100, x=50, y=90, w=100, h=20, password=True)

    via = bg_win._uia_act_sync(67676, el, mapping, "click", None, exe="msedge.exe")
    assert via == "postmessage-click"
    assert len(posted) == 1 and posted[0][0] == 67676 and posted[0][4] is False

    via2 = bg_win._uia_act_sync(67676, el, mapping, "double", None, exe="Chrome.EXE")
    assert via2 == "postmessage-dblclick"
    assert len(posted) == 2 and posted[1][4] is True

    via3 = bg_win._uia_act_sync(67676, edit, mapping, "type", "AI Threads測試", exe="msedge.exe")
    assert via3 == "postmessage-type"
    assert len(typed) == 1 and typed[0][0] == 67676 and typed[0][3] == "AI Threads測試"

    with pytest.raises(ValueError, match="password field"):
        bg_win._uia_act_sync(67676, pw, mapping, "click", None, exe="msedge.exe")
    with pytest.raises(ValueError, match="password field"):
        bg_win._uia_act_sync(67676, pw, mapping, "type", "secret", exe="msedge.exe")


def test_post_client_type_posts_utf16_wm_char_without_focus_steal(monkeypatch):
    import ctypes

    from freefall.act import bg_win

    clicked = []
    posted = []

    class _FakeUser32:
        def PostMessageW(self, hwnd, msg, wparam, lparam):
            posted.append((hwnd, msg, wparam, lparam))
            return 1

    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kw: _FakeUser32())
    monkeypatch.setattr(bg_win, "_child_at_screen_point", lambda u32, hwnd, gx, gy: hwnd)
    monkeypatch.setattr(bg_win, "_post_client_click", lambda hwnd, gx, gy, **kw: clicked.append((hwnd, gx, gy)))
    monkeypatch.setattr(bg_win.time, "sleep", lambda _s: None)

    via = bg_win._post_client_type(67676, 3500.0, 400.0, "hi測\n🎉")
    assert via == "postmessage-type"
    assert clicked == [(67676, 3500.0, 400.0)]
    emoji_units = [int.from_bytes("🎉".encode("utf-16-le")[i : i + 2], "little") for i in range(0, 4, 2)]
    assert [(m[0], m[1], m[2]) for m in posted] == [
        (67676, bg_win.WM_CHAR, ord("h")),
        (67676, bg_win.WM_CHAR, ord("i")),
        (67676, bg_win.WM_CHAR, ord("測")),
        (67676, bg_win.WM_KEYDOWN, bg_win.VK_RETURN),
        (67676, bg_win.WM_CHAR, bg_win.VK_RETURN),
        (67676, bg_win.WM_KEYUP, bg_win.VK_RETURN),
        (67676, bg_win.WM_CHAR, emoji_units[0]),
        (67676, bg_win.WM_CHAR, emoji_units[1]),
    ]


def test_document_rect_offset_fixes_mixed_dpi_chromium_shift():
    from freefall.capture.uia_win import _document_rect_offset

    # Mixed-DPI Display 2 @(1920,-366): Chromium shifts Document down by +259px
    # relative to its same-sized parent Pane.
    parent = (1920, -225, 4480, 1014)
    shifted_doc = (1920, 34, 4480, 1273)
    assert _document_rect_offset(50030, shifted_doc, parent, (0, 0)) == (0, -259)

    # Normal aligned document needs no offset.
    assert _document_rect_offset(50030, parent, parent, (0, 0)) == (0, 0)

    # Nested iframe inside an already-shifted document keeps the existing offset.
    assert _document_rect_offset(50030, (2000, 100, 2600, 500), shifted_doc, (0, -259)) == (0, -259)

    # Non-document controls never trigger document alignment.
    assert _document_rect_offset(50033, shifted_doc, parent, (0, 0)) == (0, 0)


def test_background_scroll_ignores_invert_scroll_env(monkeypatch):
    import ctypes

    from freefall.act import bg_win
    from freefall.act.mapping import Mapping

    posted = []

    class _FakeUser32:
        def ScreenToClient(self, hwnd, pt_ref):
            return 1

        def PostMessageW(self, hwnd, msg, wparam, lparam):
            posted.append((hwnd, msg, wparam, lparam))
            return 1

    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kw: _FakeUser32())
    monkeypatch.setattr(bg_win, "_child_at_screen_point", lambda u32, hwnd, gx, gy: hwnd)
    monkeypatch.setenv("FREEFALL_INVERT_SCROLL", "1")

    mapping = Mapping.for_frame(_fake_frame(w=1280, h=690))
    via = bg_win.background_scroll(67676, mapping, 640, 400, 0, 120)
    assert via == "postmessage-wheel"
    wheel_msgs = [m for m in posted if m[1] == bg_win.WM_MOUSEWHEEL]
    assert len(wheel_msgs) == 1
    _hwnd, msg, wparam, _lparam = wheel_msgs[0]
    hiword = (wparam >> 16) & 0xFFFF
    delta = hiword - 0x10000 if hiword >= 0x8000 else hiword
    assert delta < 0  # dy > 0 = scroll down = negative WM_MOUSEWHEEL delta


def test_background_act_uses_bound_window_frame_not_display_ring(monkeypatch):
    from mcp.shared.memory import create_connected_server_and_client_session

    from freefall.act.bg_win import WindowInfo
    from freefall.capture.uia_win import UIElement
    from freefall.mcp import build
    from freefall.types import DisplayGeometry, Frame

    monkeypatch.setenv("FREEFALL_MCP_LIVE", "1")
    _install_fakes(monkeypatch)
    edge = WindowInfo(67676, 15856, "msedge.exe", "搜尋 • Threads - Edge", 1920, -366, 4480, 1014)
    edge_disp = DisplayGeometry(0, 1920.0, -366.0, 2560.0, 1380.0, 1.0, False)
    edge_frame = Frame(
        jpeg=b"",
        width=1280,
        height=690,
        t=1.0,
        seq=2,
        display=edge_disp,
        changed=False,
        meta={"backend": "window-meta", "hwnd": 67676, "exe": "msedge.exe"},
    )
    fake_els = [
        UIElement(n=7, role="edit", name="地址和搜尋列", cx=575, cy=37, x=65, y=30, w=1021, h=15),
        UIElement(n=40, role="link", name="個人檔案", cx=78, cy=213, x=9, y=203, w=138, h=20),
    ]
    seen_origins = []

    monkeypatch.setattr("freefall.act.bg_win.find_window", lambda q: edge)
    monkeypatch.setattr("freefall.act.bg_win.get_window_info", lambda hwnd: edge if hwnd == 67676 else None)
    monkeypatch.setattr("freefall.act.bg_win.window_meta_frame", lambda hwnd, clock, **kw: (edge_frame, edge))
    monkeypatch.setattr("freefall.capture.uia_win.read_foreground_elements", lambda mapping, **kw: fake_els)

    def fake_bg_act(hwnd, el, mapping, action, text=None, *, exe=None):
        seen_origins.append((action, mapping.origin_x, mapping.origin_y, mapping.width_pt, mapping.height_pt))
        return "uia-value" if action == "type" else "postmessage-click"

    def fake_bg_click(hwnd, mapping, x, y, **kw):
        seen_origins.append(("pt-click", mapping.origin_x, mapping.origin_y, mapping.width_pt, mapping.height_pt))
        return "postmessage-click"

    def fake_bg_scroll(hwnd, mapping, x, y, dx, dy):
        seen_origins.append(("scroll", mapping.origin_x, mapping.origin_y, mapping.width_pt, mapping.height_pt))
        return "postmessage-wheel"

    monkeypatch.setattr("freefall.act.bg_win.background_act_element", fake_bg_act)
    monkeypatch.setattr("freefall.act.bg_win.background_click_point", fake_bg_click)
    monkeypatch.setattr("freefall.act.bg_win.background_scroll", fake_bg_scroll)

    async def run():
        s = Session(Config(provider="fake", decider="local"))
        fake_cap = _FakeCapture(s.ring)
        stopped = []
        fake_cap.stop = lambda: stopped.append(True)
        s.capture = fake_cap
        s.ring.push(_fake_frame(seq=1, w=1280, h=720))  # Display 1 @(0, 0)
        try:
            async with create_connected_server_and_client_session(build(s)) as c:
                await c.call_tool("freefall_observe", {"window": "msedge", "image": False})
                # Binding a window must stop background display capture so it cannot overwrite the ring.
                assert stopped == [True] and s.capture is None

                # Even if an unrelated Display 1 frame lands in the ring, background act must still
                # map against the bound Display 2 Edge window!
                s.ring.push(_fake_frame(seq=99, w=1280, h=720))
                await c.call_tool("freefall_set_mode", {"mode": "background"})
                res = await c.call_tool(
                    "freefall_act",
                    {
                        "lines": [
                            "click #40",
                            'type #7 "https://www.threads.com/@chihling0914"',
                            "click 78 213",
                            "scroll 640 400 0 360",
                        ]
                    },
                )
                assert not res.isError
                assert seen_origins == [
                    ("click", 1920.0, -366.0, 2560.0, 1380.0),
                    ("type", 1920.0, -366.0, 2560.0, 1380.0),
                    ("pt-click", 1920.0, -366.0, 2560.0, 1380.0),
                    ("scroll", 1920.0, -366.0, 2560.0, 1380.0),
                ]
        finally:
            await s.close()

    asyncio.run(run())


def test_windows_invert_scroll_env_flips_vertical_wheel(monkeypatch):
    from freefall.act import windows as W
    from freefall.act.events import OSEvent

    def signed32(value: int) -> int:
        return value - (1 << 32) if value >= (1 << 31) else value

    b = W.WindowsBackend.__new__(W.WindowsBackend)
    b._virtual_screen = lambda: (0, 0, 1920, 1080)
    sent = []
    b._dispatch = sent.append

    monkeypatch.delenv("FREEFALL_INVERT_SCROLL", raising=False)
    b.post(OSEvent("scroll", 10, 20, dy=-3))
    w_default = [i for i in sent[-1] if i.mi.dwFlags == W.MOUSEEVENTF_WHEEL][0]
    assert signed32(w_default.mi.mouseData) == -120

    monkeypatch.setenv("FREEFALL_INVERT_SCROLL", "1")
    b.post(OSEvent("scroll", 10, 20, dy=-3))
    w_inverted = [i for i in sent[-1] if i.mi.dwFlags == W.MOUSEEVENTF_WHEEL][0]
    assert signed32(w_inverted.mi.mouseData) == 120
