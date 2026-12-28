"""عارض PDF مدمج يربط كل كلمة بإحداثياتها على الشاشة لترجمة في مكانها."""

from __future__ import annotations

import math
import tkinter as tk
from collections import OrderedDict
from pathlib import Path
from tkinter import filedialog, font, ttk
from typing import Callable

import pymupdf as fitz  # PyMuPDF
from PIL import Image, ImageTk

from .capture import WordHit, clean_word, _valid_word
from .config import ConfigStore
from .overlay import shape_arabic


class PdfViewer(tk.Toplevel):
    def __init__(
        self,
        root: tk.Misc,
        config: ConfigStore,
        on_word_hit: Callable[[WordHit], None],
        on_translation_ready: Callable[[str, str], None] | None = None,
        pdf_path: str | None = None,
    ) -> None:
        super().__init__(root)
        self.config = config
        self.on_word_hit = on_word_hit
        self.on_translation_ready = on_translation_ready
        self.title("قارئ PDF مع ترجمة فورية بالماوس — HoverTranslate")
        self.geometry("1100x780")
        self.minsize(700, 500)
        self.configure(bg="#0f172a")

        self.doc: fitz.Document | None = None
        self.page_no = 0
        self.zoom = float(config.get().pdf_zoom)
        self.words: list[tuple[float, float, float, float, str]] = []
        self._photo: ImageTk.PhotoImage | None = None
        self._cache: OrderedDict[tuple[int, float], Image.Image] = OrderedDict()
        self._inline: dict[str, str] = {}
        self._hover_word: tuple[float, float, float, float, str] | None = None
        self._last_hit_key = ""
        self._scroll_job: str | None = None

        self._build_ui()
        self.bind("<Control-o>", lambda _e: self.open_file())
        self.bind("<plus>", lambda _e: self.set_zoom(self.zoom + 0.2))
        self.bind("<minus>", lambda _e: self.set_zoom(self.zoom - 0.2))
        self.bind("<Escape>", lambda _e: self.withdraw())
        self.protocol("WM_DELETE_WINDOW", self.withdraw)

        if pdf_path:
            self.open_file(pdf_path)
        elif config.get().last_pdf and Path(config.get().last_pdf).exists():
            self.open_file(config.get().last_pdf)

    def _build_ui(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Dark.TFrame", background="#0f172a")
        style.configure("Dark.TButton", background="#1e293b", foreground="#e2e8f0",
                        borderwidth=0, padding=(8, 5))
        style.map("Dark.TButton", background=[("active", "#334155")])
        style.configure("Dark.TLabel", background="#0f172a", foreground="#e2e8f0")

        bar = ttk.Frame(self, style="Dark.TFrame", padding=8)
        bar.pack(fill="x")

        ttk.Button(bar, text="📂 فتح PDF", style="Dark.TButton", command=self.open_file).pack(side="right", padx=3)
        ttk.Button(bar, text="−", style="Dark.TButton", width=3,
                   command=lambda: self.set_zoom(self.zoom - 0.2)).pack(side="left", padx=2)
        self.zoom_label = ttk.Label(bar, text="140%", style="Dark.TLabel", width=6, anchor="center")
        self.zoom_label.pack(side="left", padx=2)
        ttk.Button(bar, text="+", style="Dark.TButton", width=3,
                   command=lambda: self.set_zoom(self.zoom + 0.2)).pack(side="left", padx=2)
        ttk.Button(bar, text="ملاءمة العرض", style="Dark.TButton",
                   command=self.fit_width).pack(side="left", padx=6)

        self.inline_var = tk.BooleanVar(value=bool(self.config.get().inline_pdf_translation))
        ttk.Checkbutton(bar, text="ترجمة داخل الصفحة", variable=self.inline_var,
                        command=self._on_inline_toggle).pack(side="left", padx=8)

        self.hover_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="ترجمة عند التمرير", variable=self.hover_var).pack(side="left", padx=4)

        self.page_label = ttk.Label(bar, text="— / —", style="Dark.TLabel")
        self.page_label.pack(side="right", padx=6)
        ttk.Button(bar, text="▶", style="Dark.TButton", width=3,
                   command=lambda: self.go_page(self.page_no + 1)).pack(side="right", padx=2)
        ttk.Button(bar, text="◀", style="Dark.TButton", width=3,
                   command=lambda: self.go_page(self.page_no - 1)).pack(side="right", padx=2)

        self.path_label = ttk.Label(self, text="اسحب ملف PDF أو افتحه لبدء الترجمة الفورية",
                                    style="Dark.TLabel", anchor="w", padding=(12, 4))
        self.path_label.pack(fill="x")

        wrap = ttk.Frame(self, style="Dark.TFrame")
        wrap.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        self.canvas = tk.Canvas(wrap, bg="#334155", highlightthickness=0, bd=0)
        vsb = ttk.Scrollbar(wrap, orient="vertical", command=self.canvas.yview)
        hsb = ttk.Scrollbar(wrap, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        vsb.pack(side="right", fill="y")
        hsb.pack(side="bottom", fill="x")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Button-4>", lambda _e: self.canvas.yview_scroll(-1, "units"))
        self.canvas.bind("<Button-5>", lambda _e: self.canvas.yview_scroll(1, "units"))
        self.canvas.bind("<Leave>", self._on_leave)
        try:
            from tkinterdnd2 import DND_FILES

            self.canvas.drop_target_register(DND_FILES)
            self.canvas.dnd_bind("<<Drop>>", self._on_drop)
        except Exception:  # noqa: BLE001
            pass

    def _on_drop(self, event: tk.Event) -> None:
        raw = str(getattr(event, "data", "")).strip()
        if not raw:
            return
        path = raw.strip("{}").split(" ")[0] if raw.startswith("{") else raw
        if Path(path).suffix.lower() == ".pdf":
            self.open_file(path)

    def _on_inline_toggle(self) -> None:
        self.config.update(inline_pdf_translation=bool(self.inline_var.get()))
        self._draw_overlay()

    def open_file(self, path: str | None = None) -> None:
        if not path:
            path = filedialog.askopenfilename(
                title="اختر ملف PDF", filetypes=[("ملفات PDF", "*.pdf"), ("كل الملفات", "*.*")]
            )
        if not path or not Path(path).is_file():
            return
        try:
            doc = fitz.open(path)
        except Exception as exc:  # noqa: BLE001
            self.path_label.configure(text=f"تعذّر فتح الملف: {exc}")
            return
        if self.doc:
            self.doc.close()
        self.doc = doc
        self.page_no = 0
        self._inline.clear()
        self._cache.clear()
        self.config.add_recent_pdf(path)
        self.path_label.configure(text=Path(path).name + "   ·   مرّر بالماوس فوق أي كلمة لترجمتها فوراً")
        self.render_page()

    def go_page(self, n: int) -> None:
        if not self.doc:
            return
        n = max(0, min(self.doc.page_count - 1, n))
        if n != self.page_no:
            self.page_no = n
            self.render_page()

    def set_zoom(self, zoom: float) -> None:
        zoom = round(max(0.5, min(4.0, zoom)), 2)
        if abs(zoom - self.zoom) < 0.01:
            return
        self.zoom = zoom
        self.config.update(pdf_zoom=zoom)
        self.zoom_label.configure(text=f"{int(zoom * 100)}%")
        self.render_page()

    def fit_width(self) -> None:
        if not self.doc:
            return
        page = self.doc[self.page_no]
        avail = max(200, self.canvas.winfo_width() - 24)
        self.set_zoom(avail / max(1, page.rect.width))

    def render_page(self) -> None:
        if not self.doc:
            return
        self.canvas.delete("all")
        key = (self.page_no, self.zoom)
        if key in self._cache:
            img = self._cache[key]
            self._cache.move_to_end(key)
        else:
            page = self.doc[self.page_no]
            mat = fitz.Matrix(self.zoom, self.zoom)
            pix = page.get_pixmap(matrix=mat, alpha=False)
            img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            self._cache[key] = img
            while len(self._cache) > 6:
                self._cache.popitem(last=False)

        self._photo = ImageTk.PhotoImage(img)
        self.canvas.create_image(8, 8, anchor="nw", image=self._photo, tags="page")
        self.canvas.configure(scrollregion=(0, 0, img.width + 16, img.height + 16))
        self.canvas.xview_moveto(0)
        self.canvas.yview_moveto(0)

        words = self.doc[self.page_no].get_text("words")
        self.words = [
            (w[0], w[1], w[2], w[3], clean_word(w[4]))
            for w in words
            if _valid_word(clean_word(w[4]))
        ]
        self.page_label.configure(text=f"{self.page_no + 1} / {self.doc.page_count}")
        self.zoom_label.configure(text=f"{int(self.zoom * 100)}%")
        self._last_hit_key = ""
        self._draw_overlay()

    def _word_at(self, px: float, py: float):
        """إحداثيات px,py بمقياس بكسلات الصورة المعروضة (بعد الضرب في zoom)."""
        best = None
        best_d = 9.0
        for w in self.words:
            x0, y0, x1, y1, text = w
            X0, Y0, X1, Y1 = x0 * self.zoom + 8, y0 * self.zoom + 8, x1 * self.zoom + 8, y1 * self.zoom + 8
            if X0 - 3 <= px <= X1 + 3 and Y0 - 3 <= py <= Y1 + 3:
                return w
            d = math.hypot(max(X0 - px, 0, px - X1), max(Y0 - py, 0, py - Y1))
            if d < best_d:
                best_d, best = d, w
        return best

    def _on_motion(self, event: tk.Event) -> None:
        if not self.doc or not self.hover_var.get():
            return
        cx = self.canvas.canvasx(event.x)
        cy = self.canvas.canvasy(event.y)
        found = self._word_at(cx, cy)
        self.canvas.delete("highlight")
        if not found:
            self._hover_word = None
            self._last_hit_key = ""
            return
        x0, y0, x1, y1, text = found
        X0, Y0, X1, Y1 = x0 * self.zoom + 8, y0 * self.zoom + 8, x1 * self.zoom + 8, y1 * self.zoom + 8
        self.canvas.create_rectangle(
            X0 - 1, Y0 - 1, X1 + 1, Y1 + 1,
            fill="#fde047", stipple="gray50", outline="#eab308", tags="highlight",
        )
        try:
            self.canvas.tag_lower("highlight", "inline")
        except tk.TclError:
            pass
        self._hover_word = found
        key = f"{self.page_no}:{x0:.1f}:{y0:.1f}:{text}"
        if key == self._last_hit_key:
            return
        self._last_hit_key = key

        # تحويل المستطيل إلى إحداثيات الشاشة للبطاقة العائمة
        sx = self.canvas.winfo_rootx() + (X0 - self.canvas.canvasx(0))
        sy = self.canvas.winfo_rooty() + (Y0 - self.canvas.canvasy(0))
        rect = (
            int(sx),
            int(sy),
            int(sx + (X1 - X0)),
            int(sy + (Y1 - Y0)),
        )
        self.on_word_hit(WordHit(text=text, rect=rect, source="pdf", phrase=text))
        self._draw_inline_for(text)

    def _on_leave(self, _event: tk.Event = None) -> None:
        self.canvas.delete("highlight")
        self._hover_word = None
        self._last_hit_key = ""

    def _on_wheel(self, event: tk.Event) -> None:
        if event.state & 0x0004:  # Ctrl + عجلة = تكبير
            self.set_zoom(self.zoom + (0.2 if event.delta > 0 else -0.2))
        else:
            self.canvas.yview_scroll(-1 * (event.delta // 120), "units")

    def on_translation(self, word: str, translated: str) -> None:
        self._inline[word] = translated
        self._draw_overlay()

    def _draw_inline_for(self, word: str) -> None:
        if self.inline_var.get() and word in self._inline:
            self._draw_overlay()

    def _draw_overlay(self) -> None:
        self.canvas.delete("inline")
        if not self.inline_var.get() or not self._inline or not self.words:
            return
        try:
            ar_font = font.Font(family="Segoe UI", size=max(8, int(11 * self.zoom)))
        except tk.TclError:
            return
        for x0, y0, x1, y1, word in self.words:
            tr = self._inline.get(word)
            if not tr:
                continue
            X0, Y0, X1, Y1 = x0 * self.zoom + 8, y0 * self.zoom + 8, x1 * self.zoom + 8, y1 * self.zoom + 8
            text = shape_arabic(tr)
            self.canvas.create_rectangle(
                X0 - 1, Y0 - 1, X1 + 1, Y1 + 1,
                fill="#dbeafe", outline="#3b82f6", tags="inline",
            )
            self.canvas.create_text(
                (X0 + X1) / 2, (Y0 + Y1) / 2, text=text, fill="#0f172a",
                font=ar_font, tags="inline",
            )
        self.canvas.tag_raise("highlight")
