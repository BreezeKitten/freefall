"""Zero-dependency Windows Private + Background mode (PrintWindow + UIA patterns).

Captures a single bound window even when covered by other windows, and acts on
its controls through UI Automation patterns (Invoke, Toggle, SelectionItem,
ExpandCollapse, Value) or posted window messages without ever moving the mouse
cursor or stealing foreground focus.
"""

from __future__ import annotations

import ctypes
import sys
import time
from concurrent.futures import TimeoutError as FutureTimeout
from ctypes import wintypes
from dataclasses import dataclass
from io import BytesIO

from PIL import Image

from .._win32 import ensure_dpi_aware
from ..capture.uia_win import (
    CONTROL_ROLES,
    DEFAULT_TIMEOUT_S,
    MAX_SCAN_NODES,
    UIElement,
    _GUID,
    _POOL,
    _clean_name,
    _document_rect_offset,
    _get_thread_uia,
    _make_guid,
    _release,
    _vcall,
)
from ..types import DisplayGeometry, Frame
from .focus import WindowsFrontApp
from .mapping import Mapping
from .windows import WHEEL_UNITS_PER_LINE

# Win32 constants
DWMWA_CLOAKED = 14
DWMWA_EXTENDED_FRAME_BOUNDS = 9
PW_RENDERFULLCONTENT = 0x00000002
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
BI_RGB = 0
DIB_RGB_COLORS = 0

WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
VK_RETURN = 0x0D
LPARAM_RETURN_DOWN = 0x001C0001  # repeat=1, scan=0x1C
LPARAM_RETURN_UP = 0xC01C0001  # repeat=1, scan=0x1C, prev=1, transition=1
WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E
MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002

# UIA Pattern IDs & IIDs (from UIAutomationCore.dll typelib)
UIA_INVOKE_PATTERN = 10000
UIA_VALUE_PATTERN = 10002
UIA_EXPAND_COLLAPSE_PATTERN = 10005
UIA_SELECTION_ITEM_PATTERN = 10010
UIA_TOGGLE_PATTERN = 10015

IID_INVOKE = "{FB377FBE-8EA6-46D5-9C73-6499642D3059}"
IID_VALUE = "{A94CD8B1-0844-4CD6-9D2D-640537AB39E9}"
IID_EXPAND_COLLAPSE = "{619BE086-1F4E-4EE4-BAFA-210128738730}"
IID_SELECTION_ITEM = "{A8EFA66A-0FDA-421A-9194-38021F3578EA}"
IID_TOGGLE = "{94CF8058-9B8D-4AB9-8BFD-4CD0A33C8C70}"


# Chromium-based browsers raise/focus the top-level window inside
# BrowserAccessibilityComWin::Invoke(), SelectionItemPattern::Select(), and
# ValuePattern::SetValue(). Routing #N clicks and typing through PostMessageW
# to the child window at the UIA element's center keeps the browser completely
# silent in the background without stealing foreground focus.
CHROMIUM_NO_UIA_INVOKE_EXES = frozenset(
    {"msedge.exe", "chrome.exe", "brave.exe", "vivaldi.exe", "opera.exe", "arc.exe"}
)


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    pid: int
    exe: str
    title: str
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    def to_dict(self) -> dict:
        return {
            "hwnd": self.hwnd,
            "exe": self.exe,
            "title": self.title,
            "x": self.left,
            "y": self.top,
            "width": self.width,
            "height": self.height,
        }


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


def _window_rect(user32, dwmapi, hwnd: int) -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    if dwmapi is not None:
        try:
            hr = dwmapi.DwmGetWindowAttribute(
                hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect)
            )
            if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
                return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        except Exception:
            pass
    if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    return 0, 0, 0, 0


def _is_cloaked(dwmapi, hwnd: int) -> bool:
    if dwmapi is None:
        return False
    cloaked = wintypes.DWORD(0)
    try:
        hr = dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        return hr == 0 and bool(cloaked.value)
    except Exception:
        return False


def get_window_info(hwnd: int) -> WindowInfo | None:
    """Inspect a single top-level HWND, returning None if closed or minimized."""
    if sys.platform != "win32" or not hwnd:
        return None
    ensure_dpi_aware()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
        return None
    left, top, right, bottom = _window_rect(user32, dwmapi, hwnd)
    if right - left < 20 or bottom - top < 20:
        return None
    fa = WindowsFrontApp()
    pid = fa._pid_of(hwnd) or 0
    hosted = getattr(fa, "hosted_pid", None)
    app_pid = (hosted(hwnd, pid) if callable(hosted) and pid else None) or pid
    exe = (fa.bundle_id(app_pid) if app_pid else None) or ""
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, len(buf))
    return WindowInfo(
        hwnd=int(hwnd),
        pid=int(app_pid),
        exe=exe,
        title=buf.value.strip(),
        left=left,
        top=top,
        right=right,
        bottom=bottom,
    )


def list_windows(max_windows: int = 25) -> list[WindowInfo]:
    """List visible, non-minimized, non-cloaked top-level windows in Z-order."""
    if sys.platform != "win32":
        return []
    ensure_dpi_aware()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    fa = WindowsFrontApp()
    hosted = getattr(fa, "hosted_pid", None)
    found: list[WindowInfo] = []

    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def visit(hwnd, _lparam):
        if len(found) >= max_windows:
            return False
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        ex = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE)) & 0xFFFFFFFF
        if ex & WS_EX_TOOLWINDOW:
            return True
        if _is_cloaked(dwmapi, hwnd):
            return True
        buf = ctypes.create_unicode_buffer(256)
        length = user32.GetWindowTextW(hwnd, buf, len(buf))
        title = buf.value.strip() if length else ""
        if not title:
            return True
        left, top, right, bottom = _window_rect(user32, dwmapi, hwnd)
        if right - left < 60 or bottom - top < 40:
            return True
        pid = fa._pid_of(hwnd) or 0
        app_pid = (hosted(hwnd, pid) if callable(hosted) and pid else None) or pid
        exe = (fa.bundle_id(app_pid) if app_pid else None) or ""
        found.append(WindowInfo(int(hwnd), int(app_pid), exe, title, left, top, right, bottom))
        return True

    cb = enum_proc(visit)
    user32.EnumWindows(cb, 0)
    return found


def find_window(query: str, windows: list[WindowInfo] | None = None) -> WindowInfo | None:
    """Find the topmost visible window matching executable name or title substring."""
    q = (query or "").strip().lower()
    if not q:
        return None
    q_stem = q[:-4] if q.endswith(".exe") else q
    items = list_windows(max_windows=60) if windows is None else windows
    # Pass 1: exact exe match (with or without .exe).
    for w in items:
        exe = w.exe.lower()
        stem = exe[:-4] if exe.endswith(".exe") else exe
        if exe == q or stem == q_stem:
            return w
    # Pass 2: exe substring or title substring.
    for w in items:
        if q_stem in w.exe.lower() or q in w.title.lower():
            return w
    return None


def window_meta_frame(hwnd: int, clock, *, seq: int = 0, max_edge: int = 1280) -> tuple[Frame, WindowInfo]:
    """Build a zero-repaint metadata Frame for a bound window when `image=False`.

    Avoids calling PrintWindow (which can briefly flash GPU-accelerated windows
    under Windows 11 DWM) while preserving exact coordinate mapping for UIA.
    """
    if sys.platform != "win32":
        raise RuntimeError("background window capture is Windows-only")
    info = get_window_info(hwnd)
    if info is None:
        raise ValueError("bound window is closed or minimized; restore it and retry")
    w, h = max(1, info.width), max(1, info.height)
    if max(w, h) > max_edge:
        scale = max_edge / float(max(w, h))
        w, h = max(1, round(w * scale)), max(1, round(h * scale))
    disp = DisplayGeometry(
        display_id=0,
        x=float(info.left),
        y=float(info.top),
        width_pt=float(info.width),
        height_pt=float(info.height),
        scale=1.0,
        is_main=False,
    )
    frame = Frame(
        jpeg=b"",
        width=w,
        height=h,
        t=clock.now(),
        seq=seq,
        display=disp,
        changed=False,
        meta={"backend": "window-meta", "hwnd": info.hwnd, "exe": info.exe},
    )
    return frame, info


def capture_window_frame(
    hwnd: int,
    clock,
    *,
    seq: int = 0,
    max_edge: int = 1280,
    jpeg_quality: int = 70,
) -> tuple[Frame, WindowInfo]:
    """Capture a single window via PrintWindow even when covered by other windows."""
    if sys.platform != "win32":
        raise RuntimeError("background window capture is Windows-only")
    info = get_window_info(hwnd)
    if info is None:
        raise ValueError("bound window is closed or minimized; restore it and retry")

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    user32.GetWindowDC.argtypes = [wintypes.HWND]
    user32.GetWindowDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user32.PrintWindow.restype = wintypes.BOOL
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL
    gdi32.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.POINTER(_BITMAPINFO),
        wintypes.UINT,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int

    # PrintWindow uses GetWindowRect's full pixel size (including shadows/borders).
    wrect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(wrect))
    pw = max(1, int(wrect.right - wrect.left))
    ph = max(1, int(wrect.bottom - wrect.top))

    hdc_win = user32.GetWindowDC(hwnd)
    if not hdc_win:
        raise RuntimeError("GetWindowDC failed for bound window")
    hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_win, pw, ph)
    old = gdi32.SelectObject(hdc_mem, hbmp)
    try:
        ok = user32.PrintWindow(hwnd, hdc_mem, PW_RENDERFULLCONTENT)
        if not ok:
            ok = user32.PrintWindow(hwnd, hdc_mem, 0)
        if not ok:
            raise RuntimeError("PrintWindow failed for bound window")

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = pw
        bmi.bmiHeader.biHeight = -ph  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        buf = ctypes.create_string_buffer(pw * ph * 4)
        rows = gdi32.GetDIBits(hdc_mem, hbmp, 0, ph, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
        if rows == 0:
            raise RuntimeError("GetDIBits failed for bound window")
        img = Image.frombuffer("RGB", (pw, ph), buf, "raw", "BGRX", 0, 1).copy()
    finally:
        gdi32.SelectObject(hdc_mem, old)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(hwnd, hdc_win)

    # Crop DWM invisible drop-shadow margins to match extended frame bounds.
    cl = max(0, info.left - int(wrect.left))
    ct = max(0, info.top - int(wrect.top))
    cr = min(pw, info.right - int(wrect.left))
    cb = min(ph, info.bottom - int(wrect.top))
    if cr - cl >= 20 and cb - ct >= 20 and (cl or ct or cr < pw or cb < ph):
        img = img.crop((cl, ct, cr, cb))

    if max(img.width, img.height) > max_edge:
        scale = max_edge / float(max(img.width, img.height))
        img = img.resize(
            (max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.Resampling.LANCZOS
        )

    out = BytesIO()
    img.save(out, format="JPEG", quality=jpeg_quality)
    disp = DisplayGeometry(
        display_id=0,
        x=float(info.left),
        y=float(info.top),
        width_pt=float(info.width),
        height_pt=float(info.height),
        scale=1.0,
        is_main=False,
    )
    frame = Frame(
        jpeg=out.getvalue(),
        width=img.width,
        height=img.height,
        t=clock.now(),
        seq=seq,
        display=disp,
        changed=True,
        meta={"backend": "printwindow", "hwnd": info.hwnd, "exe": info.exe},
    )
    return frame, info


def _child_at_screen_point(user32, hwnd: int, gx: float, gy: float) -> int:
    """Walk into the deepest visible, enabled child window under screen point (gx, gy)."""
    pt = wintypes.POINT(int(round(gx)), int(round(gy)))
    target = int(hwnd)
    while True:
        cpt = wintypes.POINT(pt.x, pt.y)
        user32.ScreenToClient(target, ctypes.byref(cpt))
        child = user32.ChildWindowFromPointEx(target, cpt, 0x0001 | 0x0002)  # CWP_SKIPINVISIBLE | CWP_SKIPDISABLED
        if not child or int(child) == target:
            break
        target = int(child)
    return target


def _post_client_click(hwnd: int, gx: float, gy: float, *, button: str = "left", double: bool = False) -> str:
    """Post mouse click messages directly to the child window at (gx, gy) without moving cursor."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    target = _child_at_screen_point(user32, hwnd, gx, gy)
    cpt = wintypes.POINT(int(round(gx)), int(round(gy)))
    user32.ScreenToClient(target, ctypes.byref(cpt))
    lparam = ((cpt.y & 0xFFFF) << 16) | (cpt.x & 0xFFFF)
    if button == "right":
        user32.PostMessageW(target, WM_RBUTTONDOWN, MK_RBUTTON, lparam)
        user32.PostMessageW(target, WM_RBUTTONUP, 0, lparam)
        return "postmessage-rclick"
    user32.PostMessageW(target, WM_LBUTTONDOWN, MK_LBUTTON, lparam)
    user32.PostMessageW(target, WM_LBUTTONUP, 0, lparam)
    if double:
        user32.PostMessageW(target, WM_LBUTTONDBLCLK, MK_LBUTTON, lparam)
        user32.PostMessageW(target, WM_LBUTTONUP, 0, lparam)
        return "postmessage-dblclick"
    return "postmessage-click"


def _post_client_type(hwnd: int, gx: float, gy: float, text: str) -> str:
    """Click the target child window at (gx, gy) and post UTF-16 WM_CHAR messages without stealing focus."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    target = _child_at_screen_point(user32, hwnd, gx, gy)
    _post_client_click(hwnd, gx, gy)
    if text:
        time.sleep(0.05)
        normalized = text.replace("\r\n", "\n")
        for ch in normalized:
            if ch in ("\n", "\r"):
                # Rich-text editors (Lexical/ProseMirror contenteditable) listen
                # for keydown(Enter) rather than a bare WM_CHAR('\r'). Sending
                # the standard Win32 Enter triple works in both contenteditable
                # and plain <textarea> without stealing focus.
                user32.PostMessageW(target, WM_KEYDOWN, VK_RETURN, LPARAM_RETURN_DOWN)
                user32.PostMessageW(target, WM_CHAR, VK_RETURN, LPARAM_RETURN_DOWN)
                user32.PostMessageW(target, WM_KEYUP, VK_RETURN, LPARAM_RETURN_UP)
                continue
            raw = ch.encode("utf-16-le")
            for i in range(0, len(raw), 2):
                unit = raw[i] | (raw[i + 1] << 8)
                user32.PostMessageW(target, WM_CHAR, unit, 0)
    return "postmessage-type"


def _uia_act_sync(
    hwnd: int, element: UIElement, mapping: Mapping, action: str, text: str | None, exe: str | None = None
) -> str:
    """Locate `element` inside `hwnd` and perform Invoke/Toggle/Select/Expand/Value in the background."""
    if element.password:
        raise ValueError(f"refused to act on password field #{element.n}")
    # Recompute target element's expected global center for matching / click routing.
    want_gx, want_gy = mapping.to_global(element.cx, element.cy)
    if action in ("click", "double", "press", "focus", "type"):
        resolved_exe = exe
        if resolved_exe is None:
            info = get_window_info(hwnd)
            resolved_exe = info.exe if info is not None else ""
        if resolved_exe.lower() in CHROMIUM_NO_UIA_INVOKE_EXES:
            if action == "type":
                return _post_client_type(hwnd, want_gx, want_gy, text or "")
            return _post_client_click(hwnd, want_gx, want_gy, double=(action == "double"))

    ctx = _get_thread_uia()
    if ctx is None:
        raise RuntimeError("UI Automation unavailable")
    ole32, oleaut32, uia, req = ctx
    oleaut32_raw = ctypes.WinDLL("oleaut32")
    oleaut32_raw.SysAllocString.argtypes = [wintypes.LPCWSTR]
    oleaut32_raw.SysAllocString.restype = ctypes.c_void_p
    oleaut32_raw.SysFreeString.argtypes = [ctypes.c_void_p]
    oleaut32_raw.SysFreeString.restype = None

    root = ctypes.c_void_p()
    _vcall(uia, 10, ctypes.HRESULT, wintypes.HWND, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
        uia, hwnd, req, ctypes.byref(root)
    )
    if not root.value:
        raise ValueError("bound window no longer responds to UI Automation")

    best: list[tuple[float, ctypes.c_void_p, bool]] = []
    scanned = 0

    def walk(
        elem: ctypes.c_void_p,
        inside_pw: bool,
        parent_rect: tuple[int, int, int, int] | None = None,
        offset: tuple[int, int] = (0, 0),
    ) -> None:
        nonlocal scanned
        if scanned >= MAX_SCAN_NODES:
            return
        scanned += 1

        ct = ctypes.c_int()
        pw = wintypes.BOOL()
        rect = wintypes.RECT()
        bname = ctypes.c_void_p()
        try:
            _vcall(elem, 53, ctypes.HRESULT, ctypes.POINTER(ctypes.c_int))(elem, ctypes.byref(ct))
            _vcall(elem, 67, ctypes.HRESULT, ctypes.POINTER(wintypes.BOOL))(elem, ctypes.byref(pw))
            _vcall(elem, 75, ctypes.HRESULT, ctypes.POINTER(wintypes.RECT))(elem, ctypes.byref(rect))
            _vcall(elem, 55, ctypes.HRESULT, ctypes.POINTER(ctypes.c_void_p))(elem, ctypes.byref(bname))
        except Exception:
            return
        finally:
            raw_name = ""
            if bname.value:
                try:
                    raw_name = ctypes.wstring_at(bname.value)
                finally:
                    oleaut32.SysFreeString(bname)

        raw_r = (rect.left, rect.top, rect.right, rect.bottom)
        cur_offset = _document_rect_offset(ct.value, raw_r, parent_rect, offset)
        ox, oy = cur_offset
        adj_r = (rect.left + ox, rect.top + oy, rect.right + ox, rect.bottom + oy)

        is_pw = inside_pw or bool(pw.value)
        role = "password" if is_pw else CONTROL_ROLES.get(ct.value, "")
        name = "password field" if is_pw else _clean_name(raw_name)
        if role == element.role and name == element.name and adj_r[2] > adj_r[0] and adj_r[3] > adj_r[1]:
            cx = (adj_r[0] + adj_r[2]) / 2.0
            cy = (adj_r[1] + adj_r[3]) / 2.0
            dist = abs(cx - want_gx) + abs(cy - want_gy)
            if dist <= 40.0 and (not best or dist < best[0][0]):
                if best:
                    _release(best[0][1])
                _vcall(elem, 1, ctypes.c_ulong)(elem)  # AddRef to keep alive past walk
                best[:] = [(dist, ctypes.c_void_p(elem.value), is_pw)]

        children = ctypes.c_void_p()
        try:
            _vcall(elem, 19, ctypes.HRESULT, ctypes.POINTER(ctypes.c_void_p))(elem, ctypes.byref(children))
            if children.value:
                count = ctypes.c_int()
                _vcall(children, 3, ctypes.HRESULT, ctypes.POINTER(ctypes.c_int))(children, ctypes.byref(count))
                get_el = _vcall(children, 4, ctypes.HRESULT, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))
                for idx in range(count.value):
                    if scanned >= MAX_SCAN_NODES:
                        break
                    child = ctypes.c_void_p()
                    get_el(children, idx, ctypes.byref(child))
                    if child.value:
                        try:
                            walk(child, is_pw, adj_r, cur_offset)
                        finally:
                            _release(child)
        except Exception:
            pass
        finally:
            _release(children)

    try:
        walk(root, False)
        if not best:
            if action == "click":
                return _post_client_click(hwnd, want_gx, want_gy)
            raise ValueError(f"element #{element.n} ({element.role} {element.name!r}) no longer matches")

        _dist, target, is_pw = best[0]
        try:
            if is_pw:
                raise ValueError(f"refused to act on password field #{element.n}")

            get_pat = _vcall(
                target,
                14,
                ctypes.HRESULT,
                ctypes.c_int,
                ctypes.POINTER(_GUID),
                ctypes.POINTER(ctypes.c_void_p),
            )

            def try_pattern(pid: int, iid_str: str) -> ctypes.c_void_p | None:
                pat = ctypes.c_void_p()
                iid = _make_guid(ole32, iid_str)
                try:
                    hr = get_pat(target, pid, ctypes.byref(iid), ctypes.byref(pat))
                    if hr == 0 and pat.value:
                        return pat
                except Exception:
                    pass
                return None

            if action == "type":
                val = text or ""
                pat = try_pattern(UIA_VALUE_PATTERN, IID_VALUE)
                if pat is not None:
                    bstr = oleaut32_raw.SysAllocString(val)
                    try:
                        _vcall(pat, 3, ctypes.HRESULT, ctypes.c_void_p)(pat, bstr)
                        return "uia-value"
                    finally:
                        if bstr:
                            oleaut32_raw.SysFreeString(bstr)
                        _release(pat)
                # Fallback: post WM_CHAR to the element's native hwnd (or top hwnd).
                nhwnd = wintypes.HWND()
                try:
                    _vcall(target, 36, ctypes.HRESULT, ctypes.POINTER(wintypes.HWND))(target, ctypes.byref(nhwnd))
                except Exception:
                    pass
                dest = int(nhwnd.value) if nhwnd.value else hwnd
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                for ch in val:
                    user32.PostMessageW(dest, WM_CHAR, ord(ch), 0)
                return "postmessage-char"

            # Click / press / focus: try Invoke -> Toggle -> SelectionItem -> ExpandCollapse -> PostMessage.
            for pid, iid_str, via in (
                (UIA_INVOKE_PATTERN, IID_INVOKE, "uia-invoke"),
                (UIA_TOGGLE_PATTERN, IID_TOGGLE, "uia-toggle"),
                (UIA_SELECTION_ITEM_PATTERN, IID_SELECTION_ITEM, "uia-select"),
            ):
                pat = try_pattern(pid, iid_str)
                if pat is not None:
                    try:
                        _vcall(pat, 3, ctypes.HRESULT)(pat)
                        return via
                    finally:
                        _release(pat)

            pat = try_pattern(UIA_EXPAND_COLLAPSE_PATTERN, IID_EXPAND_COLLAPSE)
            if pat is not None:
                try:
                    state = ctypes.c_int(0)
                    _vcall(pat, 5, ctypes.HRESULT, ctypes.POINTER(ctypes.c_int))(pat, ctypes.byref(state))
                    slot = 4 if state.value in (1, 2) else 3  # Collapse if expanded, else Expand
                    _vcall(pat, slot, ctypes.HRESULT)(pat)
                    return "uia-expand"
                finally:
                    _release(pat)

            return _post_client_click(hwnd, want_gx, want_gy, double=(action == "double"))
        finally:
            _release(target)
    finally:
        _release(root)


def background_act_element(
    hwnd: int,
    element: UIElement,
    mapping: Mapping,
    action: str,
    text: str | None = None,
    *,
    exe: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> str:
    """Invoke or type into an element of a background window without moving the mouse."""
    fut = _POOL.submit(_uia_act_sync, int(hwnd), element, mapping, action, text, exe)
    try:
        return fut.result(timeout=timeout_s)
    except FutureTimeout as exc:
        raise TimeoutError(f"background UIA action timed out after {timeout_s}s") from exc


def background_click_point(
    hwnd: int, mapping: Mapping, x: float, y: float, *, button: str = "left", double: bool = False
) -> str:
    gx, gy = mapping.to_global(x, y)
    return _post_client_click(int(hwnd), gx, gy, button=button, double=double)


def background_scroll(hwnd: int, mapping: Mapping, x: float, y: float, dx: int, dy: int) -> str:
    """Post WM_MOUSEWHEEL/WM_MOUSEHWHEEL to the bound background window without moving the cursor."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gx, gy = mapping.to_global(x, y)
    target = _child_at_screen_point(user32, int(hwnd), gx, gy)
    lparam = ((int(round(gy)) & 0xFFFF) << 16) | (int(round(gx)) & 0xFFFF)
    # Match events.py sign convention: positive dy = scroll down -> negative wheel delta.
    # PostMessageW delivers WM_MOUSEWHEEL straight to the window queue, bypassing
    # hardware/software mouse drivers (so FREEFALL_INVERT_SCROLL does not apply).
    if dy:
        lines_y = -round(dy / 40) or (-1 if dy > 0 else 1)
        delta = lines_y * WHEEL_UNITS_PER_LINE
        wparam = (delta & 0xFFFF) << 16
        user32.PostMessageW(target, WM_MOUSEWHEEL, wparam, lparam)
    if dx:
        lines_x = -round(dx / 40) or (-1 if dx > 0 else 1)
        delta = -lines_x * WHEEL_UNITS_PER_LINE
        wparam = (delta & 0xFFFF) << 16
        user32.PostMessageW(target, WM_MOUSEHWHEEL, wparam, lparam)
    return "postmessage-wheel"
