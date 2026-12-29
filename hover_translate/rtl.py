"""عرض النص العربي باتجاه RTL صحيح داخل Tk على Windows.

Tk 8.6 على Windows يرتّب مقاطع النص دائماً من اليسار إلى اليمين، حتى لو كان
السطر عربياً؛ ولذلك تظهر علامات الترقيم والأرقام والكلمات اللاتينية في موضع
معكوس. بدلاً من تشكيل النص مسبقاً في Python (ما يفسد `.` و`؟` والأقواس)،
نستعين بمحرك Windows الأصلي (Uniscribe عبر DrawTextW مع DT_RTLREADING)
لرسم السطر في صورة نقطية ثم عرضها داخل Tk.
"""

from __future__ import annotations

import ctypes
from functools import lru_cache
from typing import Any

import tkinter as tk
from PIL import Image, ImageTk

_gdi = ctypes.windll.gdi32
_user = ctypes.windll.user32

# على Windows 64-bit قد تتجاوز مقابض GDI الحدّ الصحيح 32-bit، لذا نضبط الأنواع صراحةً
_H = ctypes.c_void_p
_I = ctypes.c_int
_U = ctypes.c_uint
_S = ctypes.c_wchar_p
_P = ctypes.c_void_p

_user.GetDC.argtypes = [_H]
_user.GetDC.restype = _H
_user.ReleaseDC.argtypes = [_H, _H]
_user.ReleaseDC.restype = _I
_user.DrawTextW.argtypes = [_H, _S, _I, _P, _U]
_user.DrawTextW.restype = _I

_gdi.CreateCompatibleDC.argtypes = [_H]
_gdi.CreateCompatibleDC.restype = _H
_gdi.DeleteDC.argtypes = [_H]
_gdi.DeleteDC.restype = _I
_gdi.CreateCompatibleBitmap.argtypes = [_H, _I, _I]
_gdi.CreateCompatibleBitmap.restype = _H
_gdi.CreateFontW.argtypes = [_I, _I, _I, _I, _I, _U, _U, _U, _U, _U, _U, _U, _U, _S]
_gdi.CreateFontW.restype = _H
_gdi.SelectObject.argtypes = [_H, _H]
_gdi.SelectObject.restype = _H
_gdi.DeleteObject.argtypes = [_H]
_gdi.DeleteObject.restype = _I
_gdi.CreateSolidBrush.argtypes = [_U]
_gdi.CreateSolidBrush.restype = _H
_gdi.SetBkMode.argtypes = [_H, _I]
_gdi.SetBkMode.restype = _I
_gdi.SetBkColor.argtypes = [_H, _U]
_gdi.SetBkColor.restype = _U
_gdi.SetTextColor.argtypes = [_H, _U]
_gdi.SetTextColor.restype = _U
_gdi.PatBlt.argtypes = [_H, _I, _I, _I, _I, _U]
_gdi.PatBlt.restype = _I
_gdi.GetDIBits.argtypes = [_H, _H, _U, _U, _P, _P, _U]
_gdi.GetDIBits.restype = _I

DT_SINGLELINE = 0x0020
DT_NOPREFIX = 0x0800
DT_VCENTER = 0x0004
DT_CALCRECT = 0x0400
DT_RTLREADING = 0x20000


class _Rect(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class _BitmapInfo(ctypes.Structure):
    _fields_ = [("bmiHeader", _BitmapInfoHeader), ("bmiColors", ctypes.c_uint32 * 3)]


def has_arabic(text: str) -> bool:
    return any("\u0600" <= ch <= "\u06ff" for ch in text)


def _rgb(color: str) -> int:
    """تحويل #rrggbb إلى COLORREF (0x00BBGGRR)."""
    s = color.lstrip("#")
    r, g, b = int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    return r | (g << 8) | (b << 16)


@lru_cache(maxsize=64)
def _font(height_px: int, family: str, weight: int) -> int:
    return _gdi.CreateFontW(
        -height_px, 0, 0, 0, weight, 0, 0, 0,
        0x03, 0, 0, 5, 0, family,
    )


def _flags(text: str) -> int:
    flags = DT_SINGLELINE | DT_NOPREFIX | DT_VCENTER
    if has_arabic(text):
        flags |= DT_RTLREADING
    return flags


def _height_px(size_pt: float, dpi: float) -> int:
    return max(8, round(size_pt * dpi / 72.0))


def measure_line(
    text: str, *, size_pt: float, dpi: float = 96.0,
    family: str = "Segoe UI", bold: bool = False,
) -> int:
    """عرض السطر بالبكسل بعد تطبيق bidi والتشكيل العربي الخاص بـ Windows."""
    if not text:
        return 0
    hfont = _font(_height_px(size_pt, dpi), family, 700 if bold else 400)
    screen_dc = _user.GetDC(0)
    mem_dc = _gdi.CreateCompatibleDC(screen_dc)
    try:
        _gdi.SelectObject(mem_dc, hfont)
        rc = _Rect(0, 0, 0x7FFF, _height_px(size_pt, dpi) * 3)
        _user.DrawTextW(mem_dc, text, -1, ctypes.byref(rc), _flags(text) | DT_CALCRECT)
        return max(1, rc.right - rc.left)
    finally:
        _gdi.DeleteDC(mem_dc)
        _user.ReleaseDC(0, screen_dc)


def render_line(
    text: str,
    *,
    size_pt: float,
    dpi: float = 96.0,
    family: str = "Segoe UI",
    bold: bool = False,
    fg: str = "#f8fafc",
    bg: str = "#111827",
    pad: int = 2,
) -> Image.Image:
    """رسم سطر واحد عبر محرك Windows RTL وإرجاعه كصورة PIL بنفس لون الخلفية."""
    height_px = _height_px(size_pt, dpi)
    hfont = _font(height_px, family, 700 if bold else 400)
    flags = _flags(text)

    screen_dc = _user.GetDC(0)
    mem_dc = _gdi.CreateCompatibleDC(screen_dc)
    try:
        _gdi.SelectObject(mem_dc, hfont)
        _gdi.SetBkMode(mem_dc, 1)  # OPAQUE
        _gdi.SetBkColor(mem_dc, _rgb(bg))
        _gdi.SetTextColor(mem_dc, _rgb(fg))

        rc = _Rect(0, 0, 0x7FFF, height_px * 3)
        _user.DrawTextW(mem_dc, text, -1, ctypes.byref(rc), flags | DT_CALCRECT)
        w = max(8, rc.right - rc.left + pad * 2)
        # DT_CALCRECT يعيد ارتفاع مقطع الخط الكامل (أكبر بكثير من حجم الحرف)،
        # لذا نعتمد ارتفاعاً مطابقاً لمقاييس Tk حتى لا تتضخم النوافذ أو تُقصّ الأسطر.
        h = height_px + pad * 2 + 4

        bmp = _gdi.CreateCompatibleBitmap(screen_dc, w, h)
        brush = _gdi.CreateSolidBrush(_rgb(bg))
        old_bmp = _gdi.SelectObject(mem_dc, bmp)
        old_brush = _gdi.SelectObject(mem_dc, brush)
        try:
            _gdi.PatBlt(mem_dc, 0, 0, w, h, 0x00F00021)  # PATCOPY بلون الخلفية
            draw_rc = _Rect(pad, 0, w - pad, h)
            _user.DrawTextW(mem_dc, text, -1, ctypes.byref(draw_rc), flags)

            bmi = _BitmapInfo()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BitmapInfoHeader)
            bmi.bmiHeader.biWidth = w
            bmi.bmiHeader.biHeight = -h  # top-down
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = 0
            buf = (ctypes.c_ubyte * (w * h * 4))()
            _gdi.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bmi), 0)
            return Image.frombuffer("RGB", (w, h), bytes(buf), "raw", "BGRX", 0, 1).copy()
        finally:
            _gdi.SelectObject(mem_dc, old_brush)
            _gdi.SelectObject(mem_dc, old_bmp)
            _gdi.DeleteObject(brush)
            _gdi.DeleteObject(bmp)
    finally:
        _gdi.DeleteDC(mem_dc)
        _user.ReleaseDC(0, screen_dc)


def wrap_lines(
    text: str, max_px: int, *, size_pt: float, dpi: float = 96.0,
    family: str = "Segoe UI", bold: bool = False,
) -> list[str]:
    """تقسيم النص إلى أسطر تناسب العرض المطلوب مع الحفاظ على ترتيب الكلمات المنطقي."""
    out: list[str] = []
    for paragraph in text.split("\n"):
        if not paragraph:
            out.append("")
            continue
        cur = ""
        for word in paragraph.split():
            candidate = f"{cur} {word}".strip()
            if cur and measure_line(candidate, size_pt=size_pt, dpi=dpi,
                                    family=family, bold=bold) > max_px:
                out.append(cur)
                cur = word
            else:
                cur = candidate
        out.append(cur)
    return out or [""]


def render_text(
    text: str,
    *,
    size_pt: float,
    dpi: float = 96.0,
    family: str = "Segoe UI",
    bold: bool = False,
    fg: str = "#f8fafc",
    bg: str = "#111827",
    pad: int = 2,
    max_px: int | None = None,
    align: str | None = None,
) -> Image.Image:
    """رسم نص (سطر أو عدة أسطر) بمحرك Windows RTL في صورة واحدة."""
    if max_px:
        lines = wrap_lines(text, max_px, size_pt=size_pt, dpi=dpi, family=family, bold=bold)
    else:
        lines = text.split("\n")
    imgs = [
        render_line(line, size_pt=size_pt, dpi=dpi, family=family,
                    bold=bold, fg=fg, bg=bg, pad=pad)
        for line in lines
    ]
    width = max(im.width for im in imgs)
    height = sum(im.height for im in imgs)
    out = Image.new("RGB", (width, height), bg)
    y = 0
    for line, im in zip(lines, imgs):
        right = align == "right" or (align is None and has_arabic(line))
        x = width - im.width if right else 0
        out.paste(im, (x, y))
        y += im.height
    return out


@lru_cache(maxsize=256)
def photo(
    text: str,
    size_pt: float,
    dpi: int,
    family: str,
    bold: bool,
    fg: str,
    bg: str,
    max_px: int,
    align: str,
) -> ImageTk.PhotoImage:
    img = render_text(
        text, size_pt=size_pt, dpi=dpi, family=family, bold=bold,
        fg=fg, bg=bg, max_px=max_px or None, align=align or None,
    )
    return ImageTk.PhotoImage(img)


def get_photo(
    text: str,
    *,
    size_pt: float,
    dpi: float = 96.0,
    family: str = "Segoe UI",
    bold: bool = False,
    fg: str = "#f8fafc",
    bg: str = "#111827",
    max_px: int | None = None,
    align: str | None = None,
) -> ImageTk.PhotoImage:
    return photo(text, float(size_pt), int(round(dpi)), family, bool(bold),
                 fg, bg, int(max_px or 0), align or "")


def dpi_of(widget: tk.Misc) -> float:
    try:
        return float(widget.winfo_fpixels("1i"))
    except Exception:  # noqa: BLE001
        return 96.0


def text_width(
    text: str, *, size_pt: float, dpi: float = 96.0,
    family: str = "Segoe UI", bold: bool = False,
) -> int:
    if not has_arabic(text):
        import tkinter.font as tkfont

        return tkfont.Font(family=family, size=int(round(size_pt)),
                           weight="bold" if bold else "normal").measure(text)
    return measure_line(text, size_pt=size_pt, dpi=dpi, family=family, bold=bold)


def set_image_text(
    widget: Any,
    text: str,
    *,
    size_pt: float,
    family: str = "Segoe UI",
    bold: bool = False,
    fg: str = "#e2e8f0",
    bg: str = "#0f172a",
    max_px: int | None = None,
    align: str | None = None,
) -> None:
    """عرض نص عربي داخل عنصر Tk عبر صورة مرسومة بمحرك Windows RTL."""
    if not has_arabic(text):
        widget.configure(text=text, image="")
        return
    pic = get_photo(
        text, size_pt=size_pt, dpi=dpi_of(widget), family=family,
        bold=bold, fg=fg, bg=bg, max_px=max_px, align=align,
    )
    widget._rtl_photo = pic  # منع تحرير الصورة من الذاكرة
    widget.configure(image=pic, text="")
