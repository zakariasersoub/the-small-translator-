"""عارض PDF مدمج: ترجمة الكلمة عند التمرير، ترجمة الجملة عند التحديد، وترجمة الصفحة بالكامل داخلها."""

from __future__ import annotations

import math
import threading
import tkinter as tk
from collections import OrderedDict, defaultdict
from pathlib import Path
from tkinter import filedialog, ttk
from typing import Callable

import pymupdf as fitz  # PyMuPDF
from PIL import Image, ImageTk

from .capture import WordHit, clean_word, _valid_word
from .config import ConfigStore
from .rtl import get_photo, set_image_text, text_width
from .translator import Translator


class PdfViewer(tk.Toplevel):
    def __init__(
        self,
        root: tk.Misc,
        config: ConfigStore,
        on_word_hit: Callable[[WordHit], None],
        on_dismiss_selection: Callable[[], None] | None = None,
        on_exit: Callable[[], None] | None = None,
        translator: Translator | None = None,
        on_translation_ready: Callable[[str, str], None] | None = None,
        pdf_path: str | None = None,
    ) -> None:
        super().__init__(root)
        self.config = config
        self.on_word_hit = on_word_hit
        self.on_dismiss_selection = on_dismiss_selection
        self.on_exit = on_exit
        self.translator = translator
        self.on_translation_ready = on_translation_ready
        self.title("قارئ PDF مع ترجمة فورية بالماوس — HoverTranslate")
        self.geometry("1100x780")
        self.minsize(700, 500)
        self.configure(bg="#0f172a")

        self.doc: fitz.Document | None = None
        self.page_no = 0
        self.zoom = float(config.get().pdf_zoom)
        self.words: list[tuple[float, float, float, float, str]] = []
        self._word_meta: list[tuple[float, float, float, float, str, int, int, int]] = []
        self.lines: list[tuple[float, float, float, float, str]] = []
        self._photo: ImageTk.PhotoImage | None = None
        self._cache: OrderedDict[tuple[int, float], Image.Image] = OrderedDict()
        self._page_trans: dict[str, str] = {}
        self._translation_seq = 0
        self._hover_word: tuple[float, float, float, float, str] | None = None
        self._last_hit_key = ""
        self._sel_start: tuple[float, float] | None = None
        self._sel_box: int | None = None
        self._selected_words: list[tuple[float, float, float, float, str, int, int, int]] = []
        self._selected_bbox: tuple[float, float, float, float] | None = None

        self._build_ui()
        self.bind("<Control-o>", lambda _e: self.open_file())
        self.bind("<plus>", lambda _e: self.set_zoom(self.zoom + 0.2))
        self.bind("<minus>", lambda _e: self.set_zoom(self.zoom - 0.2))
        self.bind("<Escape>", self._on_escape)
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
        style.configure("Dark.TCheckbutton", background="#0f172a", foreground="#e2e8f0")

        bar = ttk.Frame(self, style="Dark.TFrame", padding=8)
        bar.pack(fill="x")

        def ar_button(parent: tk.Misc, label: str, command: Callable[[], None], **kw: object) -> ttk.Button:
            btn = ttk.Button(parent, style="Dark.TButton", command=command, **kw)
            set_image_text(btn, label, size_pt=10, fg="#e2e8f0", bg="#1e293b")
            return btn

        def ar_check(parent: tk.Misc, label: str, variable: tk.BooleanVar,
                     command: Callable[[], None] | None = None) -> ttk.Checkbutton:
            chk = ttk.Checkbutton(parent, variable=variable, command=command,
                                  style="Dark.TCheckbutton")
            set_image_text(chk, label, size_pt=10)
            return chk

        ar_button(bar, "📂 فتح PDF", self.open_file).pack(side="right", padx=3)
        ttk.Button(bar, text="−", style="Dark.TButton", width=3,
                   command=lambda: self.set_zoom(self.zoom - 0.2)).pack(side="left", padx=2)
        self.zoom_label = ttk.Label(bar, text="140%", style="Dark.TLabel", width=6, anchor="center")
        self.zoom_label.pack(side="left", padx=2)
        ttk.Button(bar, text="+", style="Dark.TButton", width=3,
                   command=lambda: self.set_zoom(self.zoom + 0.2)).pack(side="left", padx=2)
        ar_button(bar, "ملاءمة العرض", self.fit_width).pack(side="left", padx=6)

        self.inline_var = tk.BooleanVar(value=bool(self.config.get().inline_pdf_translation))
        ar_check(bar, "ترجمة داخل الصفحة (الصفحة كاملة)", self.inline_var,
                 self._on_inline_toggle).pack(side="left", padx=8)

        self.hover_var = tk.BooleanVar(value=True)
        ar_check(bar, "ترجمة عند التمرير", self.hover_var).pack(side="left", padx=4)

        self.page_label = ttk.Label(bar, text="— / —", style="Dark.TLabel")
        self.page_label.pack(side="right", padx=6)
        ttk.Button(bar, text="▶", style="Dark.TButton", width=3,
                   command=lambda: self.go_page(self.page_no + 1)).pack(side="right", padx=2)
        ttk.Button(bar, text="◀", style="Dark.TButton", width=3,
                   command=lambda: self.go_page(self.page_no - 1)).pack(side="right", padx=2)

        self.path_label = ttk.Label(
            self, style="Dark.TLabel", anchor="w", padding=(12, 4),
        )
        self._set_path_label(
            "اسحب ملف PDF أو افتحه · مرّر لترجمة كلمة · اسحب لتحديد جملة · يمين للقائمة"
        )
        self.path_label.pack(fill="x")

    def _set_path_label(self, text: str) -> None:
        set_image_text(self.path_label, text, size_pt=10, bg="#0f172a", max_px=1050)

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
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Button-3>", self._on_right_click)
        self.canvas.bind("<Leave>", self._on_leave)
        try:
            from tkinterdnd2 import DND_FILES

            self.canvas.drop_target_register(DND_FILES)
            self.canvas.dnd_bind("<<Drop>>", self._on_drop)
        except Exception:  # noqa: BLE001
            pass

    # ---------------- القائمة عند الضغط بالزر الأيمن ----------------

    def _on_right_click(self, event: tk.Event) -> None:
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(
            label="✔ ترجمة كل الصفحة داخلها",
            command=lambda: (self.inline_var.set(True), self._on_inline_toggle()),
        )
        menu.add_command(
            label="إلغاء الترجمة داخل الصفحة",
            command=lambda: (self.inline_var.set(False), self._on_inline_toggle()),
        )
        menu.add_separator()
        menu.add_command(label="ترجمة النص المحدد", command=self._translate_current_selection)
        menu.add_separator()
        menu.add_command(label="إغلاق عارض PDF", command=self.withdraw)
        if self.on_exit:
            menu.add_command(label="❌ إغلاق الأداة  (Ctrl+Alt+X)", command=self.on_exit)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    # ---------------- فتح الملف وعرض الصفحة ----------------

    def _on_drop(self, event: tk.Event) -> None:
        raw = str(getattr(event, "data", "")).strip()
        if not raw:
            return
        path = raw.strip("{}").split(" ")[0] if raw.startswith("{") else raw
        if Path(path).suffix.lower() == ".pdf":
            self.open_file(path)

    def _on_inline_toggle(self) -> None:
        self.config.update(inline_pdf_translation=bool(self.inline_var.get()))
        if self.inline_var.get():
            self.translate_page()
        else:
            self._draw_overlay()

    def sync_inline(self) -> None:
        """مزامنة خيار الترجمة داخل الصفحة مع الإعدادات العامة."""
        enabled = bool(self.config.get().inline_pdf_translation)
        self.inline_var.set(enabled)
        if enabled:
            self.translate_page()
        else:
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
            self._set_path_label(f"تعذّر فتح الملف: {exc}")
            return
        if self.doc:
            self.doc.close()
        self.doc = doc
        self.page_no = 0
        self._page_trans.clear()
        self._cache.clear()
        self.dismiss_selection()
        self.config.add_recent_pdf(path)
        self._set_path_label(Path(path).name)
        self.render_page()

    def go_page(self, n: int) -> None:
        if not self.doc:
            return
        n = max(0, min(self.doc.page_count - 1, n))
        if n != self.page_no:
            self.dismiss_selection()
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

        # تجميع الكلمات في أسطر حسب (المقطع، السطر) لترجمة الصفحة كاملة بسلاسة
        by_line: dict[tuple[int, int], list[tuple[float, float, float, float, str, int, int, int]]] = defaultdict(list)
        self.words = []
        for w in self.doc[self.page_no].get_text("words"):
            text = clean_word(w[4])
            if not _valid_word(text):
                continue
            item = (w[0], w[1], w[2], w[3], text, w[5], w[6], w[7])
            by_line[(w[5], w[6])].append(item)
            self.words.append((w[0], w[1], w[2], w[3], text))
        self._word_meta = []
        self.lines = []
        for key_line in sorted(by_line):
            items = sorted(by_line[key_line], key=lambda w: w[7])
            self._word_meta.extend(items)
            self.lines.append((
                min(w[0] for w in items), min(w[1] for w in items),
                max(w[2] for w in items), max(w[3] for w in items),
                " ".join(w[4] for w in items),
            ))

        self.page_label.configure(text=f"{self.page_no + 1} / {self.doc.page_count}")
        self.zoom_label.configure(text=f"{int(self.zoom * 100)}%")
        self._last_hit_key = ""
        self._draw_overlay()
        if self.inline_var.get():
            self.translate_page()

    def _to_canvas(self, x0: float, y0: float, x1: float, y1: float) -> tuple[float, float, float, float]:
        return (x0 * self.zoom + 8, y0 * self.zoom + 8, x1 * self.zoom + 8, y1 * self.zoom + 8)

    def _to_screen(self, x0: float, y0: float, x1: float, y1: float) -> tuple[int, int, int, int]:
        X0, Y0, X1, Y1 = self._to_canvas(x0, y0, x1, y1)
        sx = self.canvas.winfo_rootx() + (X0 - self.canvas.canvasx(0))
        sy = self.canvas.winfo_rooty() + (Y0 - self.canvas.canvasy(0))
        return (int(sx), int(sy), int(sx + (X1 - X0)), int(sy + (Y1 - Y0)))

    def _word_at(self, px: float, py: float):
        """إحداثيات px,py بمقياس بكسلات اللوحة المعروضة."""
        best = None
        best_d = 9.0
        for w in self.words:
            X0, Y0, X1, Y1 = self._to_canvas(w[0], w[1], w[2], w[3])
            if X0 - 3 <= px <= X1 + 3 and Y0 - 3 <= py <= Y1 + 3:
                return w
            d = math.hypot(max(X0 - px, 0, px - X1), max(Y0 - py, 0, py - Y1))
            if d < best_d:
                best_d, best = d, w
        return best

    def _on_motion(self, event: tk.Event) -> None:
        if not self.doc or not self.hover_var.get() or self._sel_start or self._selected_words:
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
        X0, Y0, X1, Y1 = self._to_canvas(x0, y0, x1, y1)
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
        self.on_word_hit(WordHit(text=text, rect=self._to_screen(x0, y0, x1, y1), source="pdf", phrase=text))

    def _on_leave(self, _event: tk.Event = None) -> None:
        self.canvas.delete("highlight")
        self._hover_word = None
        self._last_hit_key = ""

    # ---------------- تحديد جملة بالسحب وترجمتها ----------------

    def _on_press(self, event: tk.Event) -> None:
        if event.num != 1 or not self.doc:
            return
        cx, cy = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
        if self._selected_bbox:
            X0, Y0, X1, Y1 = self._to_canvas(*self._selected_bbox)
            pad = 14
            if not (X0 - pad <= cx <= X1 + pad and Y0 - pad <= cy <= Y1 + pad):
                self.dismiss_selection()
                return
        self.canvas.delete("highlight")
        self._sel_start = (cx, cy)
        self._sel_box = self.canvas.create_rectangle(
            cx, cy, cx, cy, outline="#38bdf8", width=2, dash=(4, 3), tags="selection-box"
        )

    def _on_drag(self, event: tk.Event) -> None:
        if not self._sel_start or self._sel_box is None:
            return
        cx, cy = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
        sx, sy = self._sel_start
        self.canvas.coords(self._sel_box, sx, sy, cx, cy)
        box = (min(sx, cx), min(sy, cy), max(sx, cx), max(sy, cy))
        self.canvas.delete("selpreview")
        for w in self._word_meta:
            X0, Y0, X1, Y1 = self._to_canvas(w[0], w[1], w[2], w[3])
            if X1 > box[0] and X0 < box[2] and Y1 > box[1] and Y0 < box[3]:
                self.canvas.create_rectangle(
                    X0 - 1, Y0 - 1, X1 + 1, Y1 + 1,
                    fill="#bae6fd", stipple="gray50", outline="", tags="selpreview",
                )

    def _on_release(self, event: tk.Event) -> None:
        if not self._sel_start:
            return
        cx, cy = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
        sx, sy = self._sel_start
        self._sel_start = None
        self.canvas.delete("selection-box")
        self.canvas.delete("selpreview")
        box = (min(sx, cx), min(sy, cy), max(sx, cx), max(sy, cy))
        selected = []
        for w in self._word_meta:
            X0, Y0, X1, Y1 = self._to_canvas(w[0], w[1], w[2], w[3])
            # كلمة تُعد محددة إذا كان مركزها داخل الصندوق أو يغطيه الصندوق جزءاً معتبراً
            mx, my = (X0 + X1) / 2, (Y0 + Y1) / 2
            ix = max(0, min(X1, box[2]) - max(X0, box[0]))
            iy = max(0, min(Y1, box[3]) - max(Y0, box[1]))
            if (box[0] <= mx <= box[2] and box[1] <= my <= box[3]) or ix * iy > 0.2 * (X1 - X0) * (Y1 - Y0):
                selected.append(w)

        if not selected:
            return
        selected.sort(key=lambda w: (w[5], w[6], w[7]))
        by_line: dict[tuple[int, int], list[tuple[float, float, float, float, str, int, int, int]]] = defaultdict(list)
        for w in selected:
            by_line[(w[5], w[6])].append(w)
        parts = []
        for key_line in sorted(by_line):
            parts.append(" ".join(w[4] for w in sorted(by_line[key_line], key=lambda w: w[7])))
        text = " ".join(parts).strip()
        if not text:
            return

        self._selected_words = selected
        self._selected_bbox = (
            min(w[0] for w in selected), min(w[1] for w in selected),
            max(w[2] for w in selected), max(w[3] for w in selected),
        )
        self.canvas.delete("selword")
        for w in selected:
            X0, Y0, X1, Y1 = self._to_canvas(w[0], w[1], w[2], w[3])
            self.canvas.create_rectangle(
                X0 - 1, Y0 - 1, X1 + 1, Y1 + 1,
                fill="#bae6fd", stipple="gray50", outline="#0284c7", tags="selword",
            )
        try:
            self.canvas.tag_raise("selword", "inline")
        except tk.TclError:
            pass
        self.on_word_hit(
            WordHit(text=text[:400], rect=self._to_screen(*self._selected_bbox),
                    source="pdf-selection", phrase=text[:400])
        )

    def _translate_current_selection(self) -> None:
        if not self._selected_words:
            return
        text = " ".join(w[4] for w in self._selected_words)
        self.on_word_hit(
            WordHit(text=text[:400], rect=self._to_screen(*self._selected_bbox),
                    source="pdf-selection", phrase=text[:400])
        )

    def _on_escape(self, _event: tk.Event) -> None:
        if self._selected_words:
            self.dismiss_selection()
        else:
            self.withdraw()

    def dismiss_selection(self) -> None:
        self._selected_words = []
        self._selected_bbox = None
        self.canvas.delete("selword")
        if self.on_dismiss_selection:
            self.on_dismiss_selection()

    # ---------------- ترجمة الصفحة بالكامل داخلها ----------------

    def on_translation(self, word: str, translated: str) -> None:
        if word and translated and len(word) <= 60 and " " not in word:
            self._page_trans[word] = translated
            self._draw_overlay()

    def translate_page(self) -> None:
        """ترجمة كل أسطر الصفحة الحالية مرة واحدة وعرض العربية مكان النص الأصلي."""
        if not self.doc or self.translator is None or not self.inline_var.get():
            return
        page = self.page_no
        texts = [line[4] for line in self.lines if line[4].strip()]
        if not texts:
            return
        cfg = self.config.get()
        seq = self._translation_seq + 1
        self._translation_seq = seq

        def work() -> None:
            try:
                results = self.translator.translate_batch(texts, cfg.source_lang, cfg.target_lang)
                self.after(0, lambda: self._apply_page_trans(page, texts, results, seq))
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=work, name="pdf-page-translate", daemon=True).start()

    def _apply_page_trans(
        self, page: int, texts: list[str], results: list[str], seq: int
    ) -> None:
        if seq != self._translation_seq or page != self.page_no or not self.winfo_exists():
            return
        for src, tr in zip(texts, results):
            if tr and tr != src:
                self._page_trans[src] = tr
        self._draw_overlay()

    def _draw_overlay(self) -> None:
        self.canvas.delete("inline")
        if not self.inline_var.get() or not self._page_trans or not self.lines:
            return
        base_size = max(8, int(10 * self.zoom))
        dpi = self.canvas.winfo_fpixels("1i")
        self._inline_photos = []
        for x0, y0, x1, y1, text in self.lines:
            tr = self._page_trans.get(text)
            if not tr:
                continue
            X0, Y0, X1, Y1 = self._to_canvas(x0, y0, x1, y1)
            width = max(20, X1 - X0 - 6)
            size = base_size
            while size > 6 and text_width(tr, size_pt=size, dpi=dpi, bold=True) > width:
                size -= 1
            pic = get_photo(tr, size_pt=size, dpi=dpi, bold=True,
                            fg="#0f172a", bg="#dbeafe")
            self._inline_photos.append(pic)
            self.canvas.create_rectangle(
                X0 - 2, Y0 - 1, X1 + 2, Y1 + 1,
                fill="#dbeafe", outline="#3b82f6", tags="inline",
            )
            self.canvas.create_image(
                X1 - 2, (Y0 + Y1) / 2, anchor="e", image=pic, tags="inline",
            )
        try:
            self.canvas.tag_raise("highlight")
            self.canvas.tag_raise("selword")
        except tk.TclError:
            pass

    def _on_wheel(self, event: tk.Event) -> None:
        if event.state & 0x0004:  # Ctrl + عجلة = تكبير
            self.set_zoom(self.zoom + (0.2 if event.delta > 0 else -0.2))
        else:
            self.canvas.yview_scroll(-1 * (event.delta // 120), "units")
