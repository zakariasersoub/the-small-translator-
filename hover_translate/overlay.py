"""بطاقة ترجمة عائمة تظهر بجانب الكلمة أو الجملة المحددة دون تغطيتها."""

from __future__ import annotations

import threading
import tkinter as tk
import tkinter.font as tkfont
from typing import Callable

from .rtl import get_photo, has_arabic, text_width


BG = "#111827"
BG_INNER = "#1f2937"
BORDER = "#38bdf8"
TEXT_MAIN = "#f8fafc"
TEXT_SUB = "#94a3b8"
ACCENT = "#22d3ee"
TRANSPARENT = "#010203"  # لون شفاف على Windows

GAP = 16  # مسافة إلزامية بين البطاقة والنص حتى لا تغطيه


def _work_area() -> tuple[int, int, int, int]:
    try:
        import win32api

        return win32api.GetMonitorInfo(win32api.MonitorFromPoint((0, 0)))["Work"]
    except Exception:  # noqa: BLE001
        return (0, 0, 1920, 1040)


def _overlaps(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def place_near(rect: tuple[int, int, int, int], size: tuple[int, int]) -> tuple[int, int]:
    """اختيار أقرب موضع لا يغطي النص أبداً ولا يتجاوز حدود الشاشة."""
    l, t, r, b = rect
    w, h = size
    wx, wy, wr, wb = _work_area()
    margin = 8
    right_edge, left_edge = wr - margin, wx + margin
    top_edge, bottom_edge = wy + margin, wb - margin

    candidates = [
        (max(left_edge, min(l, right_edge - w)), b + GAP),       # أسفل النص
        (max(left_edge, min(l, right_edge - w)), t - h - GAP),   # أعلى النص
        (r + GAP, max(top_edge, min(t - 4, bottom_edge - h))),   # يمين النص
        (l - w - GAP, max(top_edge, min(t - 4, bottom_edge - h))),  # يسار النص
    ]
    for x, y in candidates:
        box = (x, y, x + w, y + h)
        if (
            left_edge <= x and x + w <= right_edge
            and top_edge <= y and y + h <= bottom_edge
            and not _overlaps(box, rect)
        ):
            return x, y

    # لا توجد مساحة كافية بأي جهة: نختار جهة فيها أكبر مساحة متاحة ونحاذيها
    spaces = [
        (bottom_edge - (b + GAP), candidates[0]),
        (t - GAP - top_edge, candidates[1]),
        (right_edge - (r + GAP), candidates[2]),
        (l - GAP - left_edge, candidates[3]),
    ]
    _, (x, y) = max(spaces, key=lambda item: item[0])
    x = max(left_edge, min(x, right_edge - w))
    y = max(top_edge, min(y, bottom_edge - h))
    return x, y


class TranslationOverlay:
    """نافذة بلا إطار دائمة الظهور تعرض الترجمة في مكانها."""

    def __init__(
        self,
        root: tk.Misc,
        on_pin_change: Callable[[bool], None] | None = None,
        on_exit: Callable[[], None] | None = None,
    ) -> None:
        self.root = root
        self.on_pin_change = on_pin_change
        self.on_exit = on_exit
        self.win = tk.Toplevel(root)
        self.win.withdraw()
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.attributes("-alpha", 0.98)
        try:
            self.win.attributes("-transparentcolor", TRANSPARENT)
        except tk.TclError:
            pass
        self.win.configure(bg=TRANSPARENT)

        self.canvas = tk.Canvas(
            self.win, bg=TRANSPARENT, highlightthickness=0, bd=0, width=260, height=110
        )
        self.canvas.pack(fill="both", expand=True)

        self.orig_font = tkfont.Font(family="Segoe UI", size=9)
        self.trans_font = tkfont.Font(family="Segoe UI Semibold", size=12)
        self.btn_font = tkfont.Font(family="Segoe UI", size=8)
        # ارتفاع السطر من مقاييس الخط الفعلية (يتغير مع تحجيم DPI) لمنع تداخل الأسطر
        self.orig_line_h = max(16, int(self.orig_font.metrics()["linespace"]))
        self.line_h = max(22, int(self.trans_font.metrics()["linespace"]) + 2)

        self._visible = False
        self._pinned = False
        self._sticky = False  # تبقى ظاهرة حتى النقر خارج التحديد
        self._hide_job: str | None = None
        self._current_rect = (0, 0, 0, 0)
        self._last_result: tuple[str, str] = ("", "")
        self._width = 260
        self._height = 110
        self.show_original = True

        self.win.bind("<Enter>", self._on_enter)
        self.win.bind("<Leave>", self._on_leave)
        self.win.bind("<Button-3>", self._on_right_click)

    def _on_right_click(self, event: tk.Event) -> None:
        menu = tk.Menu(self.win, tearoff=0)
        menu.add_command(label="إغلاق البطاقة", command=lambda: self.hide(force=True))
        if self.on_exit:
            menu.add_command(label="❌ إغلاق الأداة  (Ctrl+Alt+X)", command=self.on_exit)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    @property
    def pinned(self) -> bool:
        return self._pinned

    @property
    def sticky(self) -> bool:
        return self._sticky

    def _on_enter(self, _event: object = None) -> None:
        self._cancel_hide()

    def _on_leave(self, _event: object = None) -> None:
        if not self._pinned and not self._sticky and self._visible:
            self.schedule_hide(1200)

    def _cancel_hide(self) -> None:
        if self._hide_job:
            self.root.after_cancel(self._hide_job)
            self._hide_job = None

    def schedule_hide(self, ms: int) -> None:
        if self._pinned or self._sticky:
            return
        self._cancel_hide()
        self._hide_job = self.root.after(ms, self.hide)

    def _toggle_pin(self) -> None:
        self._pinned = not self._pinned
        if not self._pinned and not self._sticky:
            self.schedule_hide(1500)
        if self.on_pin_change:
            self.on_pin_change(self._pinned)
        self._render_card()

    def _copy(self) -> None:
        translated = self._last_result[1]
        if translated:
            self.win.clipboard_clear()
            self.win.clipboard_append(translated)
            self._render_card(copied=True)
            self.root.after(900, lambda: self._render_card())

    def _speak(self) -> None:
        text = self._last_result[1]
        if not text:
            return

        def run() -> None:
            try:
                import win32com.client

                voice = win32com.client.Dispatch("SAPI.SpVoice")
                voice.Speak(text)
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=run, daemon=True).start()

    def _wrap_pixels(
        self,
        text: str,
        font: tkfont.Font,
        max_px: int,
        max_lines: int = 8,
        rtl: bool = False,
    ) -> list[str]:
        """تقسيم النص المنطقي حسب العرض الفعلي بالبكسل، مع إبقاء ترتيب الأسطر من أعلى إلى أسفل."""
        size_pt = font.actual()["size"]
        bold = font.actual()["weight"] == "bold"
        dpi = self.canvas.winfo_fpixels("1i")
        lines: list[str] = []
        cur = ""
        for word in text.split():
            candidate = f"{cur} {word}".strip()
            measured = (
                text_width(candidate, size_pt=size_pt, dpi=dpi, bold=bold)
                if rtl else font.measure(candidate)
            )
            if cur and measured > max_px:
                lines.append(cur)
                cur = word
                if len(lines) >= max_lines:
                    break
            else:
                cur = candidate
        if cur and len(lines) < max_lines:
            lines.append(cur)
        return lines or [text[:60]]

    def _render_card(self, loading: bool = False, copied: bool = False, error: bool = False) -> None:
        c = self.canvas
        c.delete("all")
        self._photos: list[object] = []
        original, translated = self._last_result
        pad = 12
        max_w = 440
        min_w = 200
        avail_w = max_w - pad * 2

        rtl = has_arabic(translated) or loading
        orig_rtl = has_arabic(original)
        orig_display = (self._wrap_pixels(original, self.orig_font, avail_w, 2, rtl=orig_rtl)
                        if self.show_original else [])
        trans_text = "جارٍ الترجمة..." if loading else translated
        trans_lines = self._wrap_pixels(trans_text, self.trans_font, avail_w, 8, rtl=rtl)

        dpi = self.canvas.winfo_fpixels("1i")
        widest = max(
            [text_width(s, size_pt=self.orig_font.actual()["size"], dpi=dpi)
             if orig_rtl else self.orig_font.measure(s) for s in orig_display]
            + [text_width(s, size_pt=self.trans_font.actual()["size"], dpi=dpi, bold=True)
               if rtl else self.trans_font.measure(s) for s in trans_lines]
            + [120]
        )
        w = int(min(max_w, max(min_w, widest + pad * 2)))
        # إعادة التغليف على العرض النهائي للبطاقة
        inner_w = w - pad * 2
        orig_display = (self._wrap_pixels(original, self.orig_font, inner_w, 2, rtl=orig_rtl)
                        if self.show_original else [])
        trans_lines = self._wrap_pixels(trans_text, self.trans_font, inner_w, 8, rtl=rtl)

        orig_h = (self.orig_line_h * len(orig_display) + 6) if orig_display else 0
        line_h = self.line_h
        footer_h = 30
        h = 8 + orig_h + (8 if orig_display else 4) + len(trans_lines) * line_h + 6 + footer_h + 6
        self._width, self._height = w, h
        c.configure(width=w, height=h)
        self.win.geometry(f"{w}x{h}")

        def round_rect(x0: int, y0: int, x1: int, y1: int, rad: int, **kw: object) -> None:
            pts = [
                x0 + rad, y0, x1 - rad, y0, x1, y0, x1, y0 + rad,
                x1, y1 - rad, x1, y1, x1 - rad, y1, x0 + rad, y1,
                x0, y1, x0, y1 - rad, x0, y0 + rad, x0, y0,
            ]
            c.create_polygon(pts, smooth=True, **kw)

        border = "#f59e0b" if error else BORDER
        round_rect(2, 2, w - 2, h - 2, 12, fill=BG, outline=border, width=2)

        y = 8
        if orig_display:
            round_rect(8, y, w - 8, y + orig_h, 7, fill=BG_INNER, outline="")
            for i, line in enumerate(orig_display):
                cy = y + 3 + i * self.orig_line_h + self.orig_line_h // 2
                if orig_rtl:
                    pic = get_photo(
                        line, size_pt=self.orig_font.actual()["size"], dpi=dpi,
                        fg=TEXT_SUB, bg=BG_INNER,
                    )
                    self._photos.append(pic)
                    c.create_image(w - pad, cy, anchor="e", image=pic)
                else:
                    c.create_text(
                        pad, cy, anchor="w", text=line, fill=TEXT_SUB,
                        font=self.orig_font, justify="left",
                    )
            y += orig_h + 8
        else:
            y += 4

        for line in trans_lines:
            cy = y + line_h // 2
            if rtl:
                pic = get_photo(
                    line, size_pt=self.trans_font.actual()["size"], dpi=dpi,
                    family="Segoe UI", bold=True, fg=TEXT_MAIN, bg=BG,
                )
                self._photos.append(pic)
                c.create_image(w - pad, cy, anchor="e", image=pic)
            else:
                c.create_text(
                    pad, cy, anchor="w", text=line, fill=TEXT_MAIN,
                    font=self.trans_font, justify="left",
                )
            y += line_h

        # شريط الأزرار
        by = h - footer_h
        c.create_line(10, by, w - 10, by, fill="#334155", width=1)
        buttons = [
            ("copy", "✓ نسخ" if copied else "نسخ", 46),
            ("speak", "🔊 نطق", 52),
            ("pin", "📌 تثبيت" if not self._pinned else "📌 مثبّت", 64),
            ("close", "✕", 26),
        ]
        bx = 10
        for key, label, bw in buttons:
            color = ACCENT if (key == "pin" and self._pinned) else TEXT_SUB
            tag = f"btn_{key}"
            round_rect(bx, by + 5, bx + bw, h - 7, 6, fill="#1e293b", outline="", tags=tag)
            if has_arabic(label):
                pic = get_photo(
                    label, size_pt=self.btn_font.actual()["size"], dpi=dpi,
                    fg=color, bg="#1e293b",
                )
                self._photos.append(pic)
                c.create_image(bx + bw // 2, by + footer_h // 2, anchor="center",
                               image=pic, tags=tag)
            else:
                c.create_text(bx + bw // 2, by + footer_h // 2, text=label, fill=color,
                              font=self.btn_font, tags=tag)
            c.tag_bind(tag, "<Button-1>", lambda _e, k=key: self._button_action(k))
            bx += bw + 6

    def _button_action(self, key: str) -> None:
        if key == "copy":
            self._copy()
        elif key == "speak":
            self._speak()
        elif key == "pin":
            self._toggle_pin()
        elif key == "close":
            self.hide(force=True)

    def _place(self, rect: tuple[int, int, int, int]) -> None:
        x, y = place_near(rect, (self._width, self._height))
        self.win.geometry(f"{self._width}x{self._height}+{x}+{y}")

    def show_loading(
        self, rect: tuple[int, int, int, int], text: str, sticky: bool = False
    ) -> None:
        self._last_result = (text, "")
        self._current_rect = rect
        self._sticky = sticky
        self._pinned = False
        self._render_card(loading=True)
        self._place(rect)
        self.win.deiconify()
        self.win.lift()
        self._visible = True
        if not sticky:
            self.schedule_hide(6000)
        else:
            self._cancel_hide()

    def show_result(
        self,
        original: str,
        translated: str,
        rect: tuple[int, int, int, int],
        auto_hide_ms: int = 4500,
        error: bool = False,
        sticky: bool = False,
    ) -> None:
        self._last_result = (original, translated)
        self._current_rect = rect
        self._sticky = sticky
        self._render_card(error=error)
        self._place(rect)
        self.win.deiconify()
        self.win.lift()
        self._visible = True
        if sticky:
            self._cancel_hide()
        elif not self._pinned:
            self.schedule_hide(auto_hide_ms)

    def hide(self, force: bool = False) -> None:
        self._cancel_hide()
        if self._pinned and not force:
            return
        if force:
            self._pinned = False
            self._sticky = False
            if self.on_pin_change:
                self.on_pin_change(False)
        else:
            self._sticky = False
        self._visible = False
        self.win.withdraw()
