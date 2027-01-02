"""Fast, zero-dependency Windows UI Automation element reader (ctypes COM).

Uses IUIAutomation::ElementFromHandleBuildCache so the entire foreground
window's control tree is fetched in a single cross-process COM call.
Password fields are always flagged and never have values read.
"""

from __future__ import annotations

import ctypes
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from ctypes import wintypes
from dataclasses import dataclass

from .._win32 import ensure_dpi_aware
from ..act.mapping import Mapping

# UIA property IDs (UIAutomationClient.h)
UIA_BOUNDING_RECTANGLE = 30001
UIA_CONTROL_TYPE = 30003
UIA_NAME = 30005
UIA_HAS_KEYBOARD_FOCUS = 30008
UIA_IS_ENABLED = 30010
UIA_IS_PASSWORD = 30019
UIA_IS_OFFSCREEN = 30022

TREE_SCOPE_SUBTREE = 7

# UIA ControlType IDs -> compact lowercase roles
CONTROL_ROLES: dict[int, str] = {
    50000: "button",
    50002: "checkbox",
    50003: "combobox",
    50004: "edit",
    50005: "link",
    50007: "listitem",
    50011: "menuitem",
    50013: "radiobutton",
    50015: "slider",
    50016: "spinner",
    50019: "tab",
    50020: "text",
    50024: "treeitem",
    50030: "document",
    50031: "splitbutton",
}

# Interactive roles kept even if unnamed (e.g. an unlabeled search input).
UNNAMED_INTERACTIVE_ROLES = frozenset({"edit", "document", "combobox", "slider"})
# Roles skipped unless they are interactive controls.
INTERACTIVE_ROLES = frozenset(CONTROL_ROLES.values()) - {"text"}

MAX_SCAN_NODES = 1500
MAX_ELEMENTS = 60
MAX_NAME_CHARS = 80
DEFAULT_TIMEOUT_S = 1.5


@dataclass(frozen=True)
class UIElement:
    n: int
    role: str
    name: str
    cx: int
    cy: int
    x: int
    y: int
    w: int
    h: int
    focused: bool = False
    password: bool = False

    def line(self) -> str:
        label = f' "{self.name}"' if self.name else ""
        focus = " *focused" if self.focused else ""
        return f"#{self.n} {self.role}{label} @({self.cx},{self.cy}) [{self.x},{self.y},{self.w},{self.h}]{focus}"

    def to_dict(self) -> dict:
        return {
            "n": self.n,
            "role": self.role,
            "name": self.name,
            "cx": self.cx,
            "cy": self.cy,
            "x": self.x,
            "y": self.y,
            "w": self.w,
            "h": self.h,
            "focused": self.focused,
            "password": self.password,
        }


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _make_guid(ole32, text: str) -> _GUID:
    g = _GUID()
    ole32.CLSIDFromString(text, ctypes.byref(g))
    return g


def _vcall(obj_ptr: ctypes.c_void_p, slot: int, restype, *argtypes):
    vtbl = ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.c_void_p)).contents.value
    fn_ptr = ctypes.cast(vtbl + slot * ctypes.sizeof(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p)).contents.value
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(fn_ptr)


def _release(obj_ptr: ctypes.c_void_p | None) -> None:
    if obj_ptr is not None and obj_ptr.value:
        try:
            _vcall(obj_ptr, 2, ctypes.c_ulong)(obj_ptr)
        except Exception:
            pass


def _clean_name(raw: str) -> str:
    cleaned = " ".join(raw.replace("\r", " ").replace("\n", " ").split())
    if len(cleaned) > MAX_NAME_CHARS:
        return cleaned[: MAX_NAME_CHARS - 1] + "…"
    return cleaned


def _document_rect_offset(
    control_type: int,
    raw_rect: tuple[int, int, int, int],
    parent_rect: tuple[int, int, int, int] | None,
    current_offset: tuple[int, int],
) -> tuple[int, int]:
    """Compensate for Chromium's mixed-DPI / negative-origin UIA document shift.

    On Windows multi-monitor setups where a Chromium window sits on a secondary
    monitor with a different DPI or negative origin (e.g. Display 2 @(1920,-366)
    at 125% DPI), Chromium's UIA Document node reports the exact viewport size of
    its parent Pane, but shifted by a constant (dx, dy) so it overflows outside
    the Pane. Aligning the Document subtree back onto its parent Pane restores
    pixel-accurate screen coordinates for all descendant web controls.
    """
    if control_type != 50030 or parent_rect is None or current_offset != (0, 0):
        return current_offset
    dl, dt, dr, db = raw_rect
    pl, pt, pr, pb = parent_rect
    dw, dh = dr - dl, db - dt
    pw, ph = pr - pl, pb - pt
    if dw <= 0 or dh <= 0 or pw <= 0 or ph <= 0:
        return current_offset
    if abs(dw - pw) <= 8 and abs(dh - ph) <= 8:
        dx, dy = pl - dl, pt - dt
        if abs(dx) > 4 or abs(dy) > 4:
            return dx, dy
    return current_offset


def _clip_to_mapping(rect: tuple[int, int, int, int], mapping: Mapping) -> tuple[int, int, int, int, int, int] | None:
    """Map global screen pixel rect (l, t, r, b) into JPEG shot (cx, cy, x, y, w, h)."""
    left, top, right, bottom = rect
    if right <= left or bottom <= top:
        return None
    # Clip against the captured display bounds in global pixels.
    dl, dt = mapping.origin_x, mapping.origin_y
    dr, db = dl + mapping.width_pt, dt + mapping.height_pt
    cl = max(float(left), dl)
    ct = max(float(top), dt)
    cr = min(float(right), dr)
    cb = min(float(bottom), db)
    if cr - cl < 2 or cb - ct < 2:
        return None
    sx1 = int((cl - dl) * mapping.shot_w / mapping.width_pt)
    sy1 = int((ct - dt) * mapping.shot_h / mapping.height_pt)
    sx2 = int((cr - dl) * mapping.shot_w / mapping.width_pt)
    sy2 = int((cb - dt) * mapping.shot_h / mapping.height_pt)
    sx1 = max(0, min(mapping.shot_w - 1, sx1))
    sy1 = max(0, min(mapping.shot_h - 1, sy1))
    sx2 = max(sx1 + 1, min(mapping.shot_w, sx2))
    sy2 = max(sy1 + 1, min(mapping.shot_h, sy2))
    w, h = sx2 - sx1, sy2 - sy1
    if w < 2 or h < 2:
        return None
    return sx1 + w // 2, sy1 + h // 2, sx1, sy1, w, h


_THREAD_COM = threading.local()


def _get_thread_uia():
    """Return a warm (ole32, oleaut32, uia, cache_request) tuple on the worker thread."""
    cached = getattr(_THREAD_COM, "ctx", None)
    if cached is not None:
        return cached
    ensure_dpi_aware()
    ole32 = ctypes.OleDLL("ole32")
    oleaut32 = ctypes.OleDLL("oleaut32")
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.HRESULT
    ole32.CLSIDFromString.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(_GUID)]
    ole32.CLSIDFromString.restype = ctypes.HRESULT
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(_GUID),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.HRESULT
    oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
    oleaut32.SysFreeString.restype = None

    # COINIT_MULTITHREADED (0) works cleanly on dedicated worker threads.
    ole32.CoInitializeEx(None, 0)
    uia = ctypes.c_void_p()
    req = ctypes.c_void_p()
    clsid = _make_guid(ole32, "{FF48DBA4-60EF-4201-AA87-54103EEF594E}")
    iid = _make_guid(ole32, "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}")
    ole32.CoCreateInstance(ctypes.byref(clsid), None, 1, ctypes.byref(iid), ctypes.byref(uia))
    if not uia.value:
        return None
    _vcall(uia, 20, ctypes.HRESULT, ctypes.POINTER(ctypes.c_void_p))(uia, ctypes.byref(req))
    add_prop = _vcall(req, 3, ctypes.HRESULT, ctypes.c_int)
    for pid in (
        UIA_BOUNDING_RECTANGLE,
        UIA_CONTROL_TYPE,
        UIA_NAME,
        UIA_HAS_KEYBOARD_FOCUS,
        UIA_IS_ENABLED,
        UIA_IS_PASSWORD,
        UIA_IS_OFFSCREEN,
    ):
        add_prop(req, pid)
    _vcall(req, 7, ctypes.HRESULT, ctypes.c_int)(req, TREE_SCOPE_SUBTREE)
    ctx = (ole32, oleaut32, uia, req)
    _THREAD_COM.ctx = ctx
    return ctx


def _read_window_sync(hwnd: int, mapping: Mapping, max_elements: int = MAX_ELEMENTS) -> list[UIElement]:
    ctx = _get_thread_uia()
    if ctx is None:
        return []
    _ole32, oleaut32, uia, req = ctx
    root = ctypes.c_void_p()
    try:
        _vcall(uia, 10, ctypes.HRESULT, wintypes.HWND, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
            uia, hwnd, req, ctypes.byref(root)
        )
        if not root.value:
            return []

        raw_items: list[tuple[bool, str, str, tuple[int, int, int, int, int, int], bool]] = []
        seen_keys: set[tuple[str, str, int, int]] = set()
        scanned = 0

        def walk(
            elem: ctypes.c_void_p,
            inside_password: bool,
            parent_rect: tuple[int, int, int, int] | None = None,
            offset: tuple[int, int] = (0, 0),
        ) -> None:
            nonlocal scanned
            if scanned >= MAX_SCAN_NODES or len(raw_items) >= max_elements * 2:
                return
            scanned += 1

            ct = ctypes.c_int()
            en = wintypes.BOOL()
            pw = wintypes.BOOL()
            off = wintypes.BOOL()
            foc = wintypes.BOOL()
            rect = wintypes.RECT()
            bname = ctypes.c_void_p()

            try:
                _vcall(elem, 53, ctypes.HRESULT, ctypes.POINTER(ctypes.c_int))(elem, ctypes.byref(ct))
                _vcall(elem, 60, ctypes.HRESULT, ctypes.POINTER(wintypes.BOOL))(elem, ctypes.byref(en))
                _vcall(elem, 67, ctypes.HRESULT, ctypes.POINTER(wintypes.BOOL))(elem, ctypes.byref(pw))
                _vcall(elem, 70, ctypes.HRESULT, ctypes.POINTER(wintypes.BOOL))(elem, ctypes.byref(off))
                _vcall(elem, 58, ctypes.HRESULT, ctypes.POINTER(wintypes.BOOL))(elem, ctypes.byref(foc))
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

            is_pw = inside_password or bool(pw.value)
            role = "password" if is_pw else CONTROL_ROLES.get(ct.value, "")
            if role in INTERACTIVE_ROLES or role == "password":
                if bool(en.value) and not bool(off.value):
                    name = "password field" if is_pw else _clean_name(raw_name)
                    if name or role in UNNAMED_INTERACTIVE_ROLES or role == "password":
                        mapped = _clip_to_mapping(adj_r, mapping)
                        if mapped is not None:
                            dedup = (role, name, mapped[0] // 4, mapped[1] // 4)
                            if dedup not in seen_keys:
                                seen_keys.add(dedup)
                                raw_items.append((foc.value == 1, role, name, mapped, is_pw))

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

        walk(root, False)
        # Keep focused controls first if truncated, preserving reading order otherwise.
        if len(raw_items) > max_elements:
            focused = [it for it in raw_items if it[0]]
            others = [it for it in raw_items if not it[0]]
            raw_items = (focused + others)[:max_elements]

        return [
            UIElement(
                n=i,
                role=role,
                name=name,
                cx=mapped[0],
                cy=mapped[1],
                x=mapped[2],
                y=mapped[3],
                w=mapped[4],
                h=mapped[5],
                focused=foc,
                password=is_pw,
            )
            for i, (foc, role, name, mapped, is_pw) in enumerate(raw_items, 1)
        ]
    finally:
        _release(root)


_EL_CLICK_RE = re.compile(r"^\s*(click|double|press|focus)\s+#(\d+)\s*$", re.I)
_EL_TYPE_RE = re.compile(r"^\s*type\s+#(\d+)\s+(.+)$", re.I)


def expand_element_lines(lines: list[str], elements: list[UIElement]) -> list[str]:
    """Expand `#N` shorthand lines (`click #3`, `press #3`, `type #3 "hi"`)
    against the latest local UIA element snapshot into pixel commands."""
    if not elements:
        return list(lines)
    by_id = {el.n: el for el in elements}
    out: list[str] = []
    for raw in lines:
        if not isinstance(raw, str):
            out.append(raw)
            continue
        if m := _EL_CLICK_RE.match(raw):
            verb = m.group(1).lower()
            num = int(m.group(2))
            el = by_id.get(num)
            if el is None:
                raise ValueError(f"unknown element #{num}; call freefall_observe to refresh elements")
            if el.password:
                raise ValueError(f"refused to act on password field #{num}")
            cmd_verb = "double" if verb == "double" else "click"
            out.append(f"{cmd_verb} {el.cx} {el.cy}")
            continue
        if m := _EL_TYPE_RE.match(raw):
            num = int(m.group(1))
            rest = m.group(2).strip()
            el = by_id.get(num)
            if el is None:
                raise ValueError(f"unknown element #{num}; call freefall_observe to refresh elements")
            if el.password:
                raise ValueError(f"refused to type into password field #{num}")
            out.append(f"click {el.cx} {el.cy}")
            out.append(f"type {rest}")
            continue
        out.append(raw)
    return out


_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="freefall-uia")


def read_foreground_elements(
    mapping: Mapping,
    *,
    hwnd: int | None = None,
    max_elements: int = MAX_ELEMENTS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> list[UIElement]:
    """Read visible interactive UIA elements of the foreground window mapped to JPEG pixels."""
    if sys.platform != "win32":
        return []
    if hwnd is None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetForegroundWindow.restype = wintypes.HWND
        hwnd = int(user32.GetForegroundWindow() or 0)
    if not hwnd:
        return []
    fut = _POOL.submit(_read_window_sync, int(hwnd), mapping, max_elements)
    try:
        return fut.result(timeout=timeout_s)
    except (FutureTimeout, Exception):
        return []
