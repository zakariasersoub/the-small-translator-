"""وحدة التحكم الرئيسية: مراقبة الماوس، اختصارات النظام، أيقونة الشريط، والإعدادات."""

from __future__ import annotations

import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Callable

import win32api
import win32con
import win32gui
import win32process

from .capture import (
    OCRReader,
    WordHit,
    extract_ocr_word,
    extract_selection,
    extract_uia_word,
    extract_win32_word,
    get_cursor_pos,
    get_selected_text,
    get_window_info,
)
from .config import APP_DIR, ConfigStore
from .overlay import TranslationOverlay
from .pdf_viewer import PdfViewer
from .rtl import set_image_text
from .translator import TranslationCache, TranslationResult, Translator

DEBUG = os.environ.get("HOVER_TRANSLATE_DEBUG") == "1"


def dbg(*args: object) -> None:
    if DEBUG:
        print("[hover-translate]", *args, flush=True)


HOTKEY_TOGGLE = 0x5401  # Ctrl+Alt+T
HOTKEY_SELECTION = 0x5402  # Ctrl+Alt+Q
HOTKEY_PDF = 0x5403  # Ctrl+Alt+P
HOTKEY_SETTINGS = 0x5404  # Ctrl+Alt+S
HOTKEY_MODE = 0x5405  # Ctrl+Alt+M
HOTKEY_EXIT = 0x5406  # Ctrl+Alt+X
TRAY_MSG = win32con.WM_USER + 101
# ثوابت Shell_NotifyIcon غير المعرّفة في pywin32
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0x0, 0x1, 0x2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x1, 0x2, 0x4, 0x10
MODE_LABELS = {
    "hover": "الترجمة عند التمرير",
    "selection": "الترجمة عند تحديد نص",
    "both": "التمرير + التحديد معاً",
}
MODE_ORDER = ("hover", "selection", "both")


def make_icon() -> str:
    from PIL import Image, ImageDraw, ImageFont

    path = APP_DIR / "icon.ico"
    if path.exists():
        return str(path)
    APP_DIR.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([2, 2, 62, 62], radius=14, fill=(14, 165, 233, 255))
    d.rounded_rectangle([8, 8, 56, 56], radius=10, fill=(15, 23, 42, 255))
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/arialbd.ttf", 34)
    except OSError:
        font = ImageFont.load_default()
    d.text((32, 30), "ت", font=font, fill=(248, 250, 252, 255), anchor="mm")
    img.save(path, format="ICO", sizes=[(64, 64), (32, 32), (16, 16)])
    return str(path)


class App:
    def __init__(self, pdf_path: str | None = None, start_hidden: bool = False) -> None:
        self.config = ConfigStore()
        self.cache = TranslationCache()
        self.translator = Translator(self.cache)
        self.ocr = OCRReader()
        self.ui_queue: queue.Queue[Callable[[], None]] = queue.Queue()

        try:
            from tkinterdnd2 import Tk as DnDTk

            self.root = DnDTk()  # يدعم سحب ملفات PDF وإفلاتها
        except ImportError:
            self.root = tk.Tk()
        self.root.withdraw()
        self.root.title("HoverTranslate")
        try:
            self.root.iconbitmap(make_icon())
        except tk.TclError:
            pass

        self.overlay = TranslationOverlay(self.root, on_exit=self.shutdown)
        self.overlay.show_original = bool(self.config.get().show_original)
        self._own_hwnds: list[int] = [int(self.overlay.win.winfo_id())]
        self.pdf_viewer: PdfViewer | None = None
        self.settings_win: SettingsWindow | None = None
        self._stop = threading.Event()
        self._tray_hwnd = 0
        self._tray_icon_id = 1
        self._last_hit_key = ""
        self._last_ocr_time = 0.0
        self._last_selection_at = 0.0
        self._current_future = None
        self._current_rect = (0, 0, 0, 0)
        self._prev_left_down = False
        self._prev_shift_down = False
        self._prev_ctrl_a = False

        if self.config.get().ocr_enabled:
            threading.Thread(target=self.ocr.warmup, name="ocr-warmup", daemon=True).start()
        self._start_mouse_thread()
        self._start_system_thread()
        self._start_ui_pump()

        if pdf_path:
            self.open_pdf(pdf_path)
        elif not start_hidden:
            self.post(self.show_settings)

        self.root.mainloop()

    def post(self, fn: Callable[[], None]) -> None:
        self.ui_queue.put(fn)

    def _start_ui_pump(self) -> None:
        def pump() -> None:
            while True:
                try:
                    fn = self.ui_queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    fn()
                except Exception as exc:  # noqa: BLE001
                    print(f"[ui] {exc}")
            self.root.after(40, pump)

        self.root.after(40, pump)

    # ---------------- مراقبة الماوس ----------------

    def _start_mouse_thread(self) -> None:
        threading.Thread(target=self._mouse_loop, name="mouse-watcher", daemon=True).start()

    def _is_own_window(self, x: int, y: int) -> bool:
        """تجاهل التمرير فوق نوافذ الأداة نفسها (المظهورة فقط)."""
        for hwnd in self._own_hwnds:
            try:
                if not win32gui.IsWindowVisible(hwnd):
                    continue
                l, t, r, b = win32gui.GetWindowRect(hwnd)
                if l <= x <= r and t <= y <= b:
                    return True
            except Exception:  # noqa: BLE001
                pass
        return False

    def _mouse_loop(self) -> None:
        prev = (-1, -1)
        moved_at = 0.0
        while not self._stop.is_set():
            x, y = get_cursor_pos()
            now = time.monotonic()
            cfg = self.config.get()

            # كشف انتهاء تحديد النص بالسحب أو بلوحة المفاتيح
            left_down = bool(win32api.GetAsyncKeyState(0x01) & 0x8000)
            shift_down = bool(win32api.GetAsyncKeyState(win32con.VK_SHIFT) & 0x8000)
            ctrl_down = bool(win32api.GetAsyncKeyState(win32con.VK_CONTROL) & 0x8000)
            a_down = bool(win32api.GetAsyncKeyState(0x41) & 0x8000)
            ctrl_a = ctrl_down and a_down
            selection_mode = cfg.enabled and cfg.mode in ("selection", "both")

            if selection_mode and not self._is_own_window(x, y):
                mouse_released = self._prev_left_down and not left_down
                keyboard_selected = (
                    (self._prev_shift_down and not shift_down)
                    or (ctrl_a and not self._prev_ctrl_a)
                )
                if mouse_released or keyboard_selected:
                    delay = 0.04 if mouse_released else 0.12
                    threading.Timer(
                        delay,
                        lambda pos=(x, y): self.post(lambda: self.handle_selection(*pos)),
                    ).start()
            # النقر خارج مساحة التحديد يُزيل البطاقة الثابتة (ويُزيل التحديد في التطبيق)
            if (
                self.overlay.sticky
                and not self._prev_left_down
                and left_down
                and not self._is_own_window(x, y)
            ):
                rect = self._current_rect
                pad = 8
                outside = not (
                    rect[0] - pad <= x <= rect[2] + pad
                    and rect[1] - pad <= y <= rect[3] + pad
                )
                if outside:
                    self.post(self._dismiss_selection_card)

            self._prev_left_down = left_down
            self._prev_shift_down = shift_down
            self._prev_ctrl_a = ctrl_a

            if (x, y) != prev:
                prev = (x, y)
                moved_at = now
                # إخفاء البطاقة عند مغادرة منطقة الكلمة في وضع التمرير فقط
                if self.overlay.pinned is False and not self.overlay.sticky:
                    rect = self._current_rect
                    if not (rect[0] - 30 <= x <= rect[2] + 30 and rect[1] - 30 <= y <= rect[3] + 30):
                        self.post(lambda: self.overlay.schedule_hide(350))
                continue

            if not cfg.enabled or cfg.mode not in ("hover", "both"):
                time.sleep(0.05)
                continue
            if (now - moved_at) * 1000 < cfg.dwell_ms:
                time.sleep(0.05)
                continue
            if self._is_own_window(x, y):
                time.sleep(0.08)
                continue

            hit = self._capture_under_cursor(x, y)
            dbg("hit", (x, y), hit)
            if hit is not None:
                key = f"{hit.text}|{hit.source}"
                if key != self._last_hit_key:
                    self._last_hit_key = key
                    self.post(lambda h=hit: self.handle_word_hit(h))
            else:
                self._last_hit_key = ""
            time.sleep(0.06)

    def handle_selection(self, x: int, y: int) -> None:
        """ترجمة الجملة/الكلمة المحددة فور إنهاء التحديد."""
        now = time.monotonic()
        if now - self._last_selection_at < 0.3:
            return
        self._last_selection_at = now

        def worker() -> None:
            hit = extract_selection(x, y)
            dbg("selection", hit)
            if hit is not None and hit.text.strip():
                self.post(lambda: self.handle_word_hit(hit))

        threading.Thread(target=worker, name="selection-reader", daemon=True).start()

    def _capture_under_cursor(self, x: int, y: int) -> WordHit | None:
        _, title, exe = get_window_info(x, y)
        # عارض PDF المدمج يتولى التقاط الكلمات بإحداثياته الدقيقة
        if "HoverTranslate" in title or "HoverTranslate" in exe:
            return None

        shift_held = bool(win32api.GetKeyState(win32con.VK_SHIFT) & 0x8000)
        dbg("window", title, exe)
        hit = extract_uia_word(x, y, whole_line=shift_held)
        dbg("uia", hit)
        if hit is None:
            hwnd = win32gui.WindowFromPoint((x, y))
            hit = extract_win32_word(hwnd, x, y)
            dbg("win32", hit)
        if hit is None and self.config.get().ocr_enabled:
            now = time.monotonic()
            interval = self.config.get().ocr_min_interval_ms / 1000.0
            if now - self._last_ocr_time >= interval:
                self._last_ocr_time = now
                hit = extract_ocr_word(x, y, self.ocr, whole_line=shift_held)
                dbg("ocr", hit)
        return hit

    def _dismiss_selection_card(self) -> None:
        self.overlay.hide(force=True)
        self._last_hit_key = ""
        self._last_selection_at = time.monotonic()

    def handle_word_hit(self, hit: WordHit) -> None:
        cfg = self.config.get()
        sticky = "selection" in hit.source
        self._current_rect = hit.rect
        self.overlay.show_loading(hit.rect, hit.text, sticky=sticky)

        future = self.translator.translate_async(hit.text, cfg.source_lang, cfg.target_lang)
        self._current_future = future

        def done() -> None:
            try:
                result: TranslationResult = future.result()
            except Exception as exc:  # noqa: BLE001
                result = TranslationResult(cfg.source_lang, cfg.target_lang, hit.text, hit.text, "error", error=str(exc))
            # تجاهل النتيجة إذا انتقل الماوس إلى كلمة أخرى
            if self._current_future is not future:
                return
            self.overlay.show_result(
                result.original,
                result.translated,
                hit.rect,
                auto_hide_ms=cfg.auto_hide_ms,
                error=bool(result.error),
                sticky=sticky,
            )
            if result.translated and self.pdf_viewer is not None:
                self.pdf_viewer.on_translation(result.original, result.translated)
            if cfg.speak_on_translate and result.translated and not result.error:
                self._speak(result.translated)

        future.add_done_callback(lambda _f: self.post(done))

    @staticmethod
    def _speak(text: str) -> None:
        def run() -> None:
            try:
                import win32com.client

                win32com.client.Dispatch("SAPI.SpVoice").Speak(text)
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=run, daemon=True).start()

    def translate_selection(self) -> None:
        x, y = get_cursor_pos()
        hit = extract_selection(x, y)
        if hit is not None and hit.text.strip():
            self.handle_word_hit(hit)

    def set_mode(self, mode: str) -> None:
        if mode not in MODE_LABELS:
            return
        self.config.update(mode=mode)
        self._last_hit_key = ""
        self._notify_balloon("HoverTranslate", "الوضع: " + MODE_LABELS[mode])
        if self.settings_win is not None and self.settings_win.winfo_exists():
            self.settings_win.refresh_mode()

    def cycle_mode(self) -> None:
        current = self.config.get().mode
        next_mode = MODE_ORDER[(MODE_ORDER.index(current) + 1) % len(MODE_ORDER)]
        self.set_mode(next_mode)

    # ---------------- أيقونة الشريط والاختصارات ----------------

    def _start_system_thread(self) -> None:
        threading.Thread(target=self._system_loop, name="tray-hotkeys", daemon=True).start()

    def _system_loop(self) -> None:
        wc = win32gui.WNDCLASS()
        wc.hInstance = win32api.GetModuleHandle(None)
        wc.lpszClassName = "HoverTranslateTray"
        wc.lpfnWndProc = self._tray_wndproc
        try:
            win32gui.RegisterClass(wc)
        except win32gui.error:
            pass
        self._tray_hwnd = win32gui.CreateWindow(
            "HoverTranslateTray", "HoverTranslate", 0, 0, 0, 0, 0,
            0, 0, wc.hInstance, None,
        )
        win32gui.ShowWindow(self._tray_hwnd, win32con.SW_HIDE)

        hotkeys = [
            (HOTKEY_TOGGLE, win32con.MOD_CONTROL | win32con.MOD_ALT, 0x54),  # T
            (HOTKEY_SELECTION, win32con.MOD_CONTROL | win32con.MOD_ALT, 0x51),  # Q
            (HOTKEY_PDF, win32con.MOD_CONTROL | win32con.MOD_ALT, 0x50),  # P
            (HOTKEY_SETTINGS, win32con.MOD_CONTROL | win32con.MOD_ALT, 0x53),  # S
            (HOTKEY_MODE, win32con.MOD_CONTROL | win32con.MOD_ALT, 0x4D),  # M
            (HOTKEY_EXIT, win32con.MOD_CONTROL | win32con.MOD_ALT, 0x58),  # X
        ]
        for hid, mods, vk in hotkeys:
            try:
                win32gui.RegisterHotKey(self._tray_hwnd, hid, mods, vk)
            except win32gui.error:
                pass

        self._add_tray_icon()
        while not self._stop.is_set():
            ret, msg = win32gui.GetMessage(self._tray_hwnd, 0, 0)
            if ret <= 0:
                break
            win32gui.TranslateMessage(msg)
            win32gui.DispatchMessage(msg)
        self._remove_tray_icon()
        for hid, _, _ in hotkeys:
            try:
                win32gui.UnregisterHotKey(self._tray_hwnd, hid)
            except win32gui.error:
                pass

    def _add_tray_icon(self) -> None:
        icon_path = make_icon()
        nid = (
            self._tray_hwnd,
            self._tray_icon_id,
            NIF_ICON | NIF_MESSAGE | NIF_TIP,
            TRAY_MSG,
            win32gui.LoadImage(0, icon_path, win32con.IMAGE_ICON, 0, 0, win32con.LR_LOADFROMFILE),
            "HoverTranslate — ترجمة فورية بالماوس",
        )
        try:
            win32gui.Shell_NotifyIcon(NIM_ADD, nid)
        except win32gui.error:
            pass

    def _remove_tray_icon(self) -> None:
        try:
            win32gui.Shell_NotifyIcon(NIM_DELETE, (self._tray_hwnd, self._tray_icon_id))
        except win32gui.error:
            pass

    def _tray_wndproc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int | None:
        if msg == TRAY_MSG and lparam in (win32con.WM_RBUTTONUP, win32con.WM_LBUTTONUP):
            self.post(self._show_tray_menu)
            return 0
        if msg == win32con.WM_HOTKEY:
            if wparam == HOTKEY_TOGGLE:
                self.post(self.toggle_enabled)
            elif wparam == HOTKEY_SELECTION:
                self.post(self.translate_selection)
            elif wparam == HOTKEY_PDF:
                self.post(self.open_pdf)
            elif wparam == HOTKEY_SETTINGS:
                self.post(self.show_settings)
            elif wparam == HOTKEY_MODE:
                self.post(self.cycle_mode)
            elif wparam == HOTKEY_EXIT:
                self.post(self.shutdown)
            return 0
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    def _show_tray_menu(self) -> None:
        menu = win32gui.CreatePopupMenu()
        cfg = self.config.get()
        win32gui.AppendMenu(menu, win32con.MF_STRING, 1, "⏸ إيقاف مؤقت" if cfg.enabled else "▶ تشغيل الترجمة")
        win32gui.AppendMenu(menu, win32con.MF_STRING, 2, "📂 فتح ملف PDF")
        win32gui.AppendMenu(menu, win32con.MF_STRING, 3, "⚙ الإعدادات")
        win32gui.AppendMenu(menu, win32con.MF_STRING, 4, "🗑 مسح ذاكرة الترجمة")
        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
        for idx, key in enumerate(MODE_ORDER):
            flags = win32con.MF_STRING | (win32con.MF_CHECKED if cfg.mode == key else 0)
            win32gui.AppendMenu(menu, flags, 10 + idx, ("● " if cfg.mode == key else "○ ") + MODE_LABELS[key])
        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
        win32gui.AppendMenu(menu, win32con.MF_STRING, 5, "❌ إغلاق الأداة  (Ctrl+Alt+X)")
        x, y = win32api.GetCursorPos()
        previous_fg = win32gui.GetForegroundWindow()
        try:
            win32gui.SetForegroundWindow(self._tray_hwnd)
        except win32gui.error:
            pass
        cmd = win32gui.TrackPopupMenu(menu, win32con.TPM_RETURNCMD, x, y, 0, self._tray_hwnd, None)
        win32gui.DestroyMenu(menu)
        if previous_fg and previous_fg != self._tray_hwnd:
            try:
                win32gui.SetForegroundWindow(previous_fg)
            except win32gui.error:
                pass
        if cmd == 1:
            self.toggle_enabled()
        elif cmd == 2:
            self.open_pdf()
        elif cmd == 3:
            self.show_settings()
        elif cmd == 4:
            n = self.cache.clear()
            messagebox.showinfo("HoverTranslate", f"تم مسح {n} ترجمة محفوظة")
        elif cmd == 5:
            self.shutdown()
        elif 10 <= cmd < 10 + len(MODE_ORDER):
            self.set_mode(MODE_ORDER[cmd - 10])

    def toggle_enabled(self) -> None:
        cfg = self.config.update(enabled=not self.config.get().enabled)
        if not cfg.enabled:
            self.overlay.hide(force=True)
            self._last_hit_key = ""
        self._notify_balloon(
            "HoverTranslate", "الترجمة الفورية مفعّلة" if cfg.enabled else "تم الإيقاف المؤقت"
        )

    def _notify_balloon(self, title: str, text: str) -> None:
        try:
            nid = (
                self._tray_hwnd, self._tray_icon_id, NIF_INFO, 0, 0,
                "HoverTranslate", title, text, 0, 2500,
            )
            win32gui.Shell_NotifyIcon(NIM_MODIFY, nid)
        except win32gui.error:
            pass

    # ---------------- النوافذ ----------------

    def open_pdf(self, path: str | None = None) -> None:
        if self.pdf_viewer is None:
            self.pdf_viewer = PdfViewer(
                self.root,
                self.config,
                on_word_hit=self.handle_word_hit,
                on_dismiss_selection=self._dismiss_selection_card,
                on_exit=self.shutdown,
                translator=self.translator,
                pdf_path=path,
            )
            self._own_hwnds.append(int(self.pdf_viewer.winfo_id()))
        else:
            if path:
                self.pdf_viewer.open_file(path)
            self.pdf_viewer.deiconify()
            self.pdf_viewer.lift()

    def show_settings(self) -> None:
        if self.settings_win is None or not self.settings_win.winfo_exists():
            self.settings_win = SettingsWindow(self)
            self._own_hwnds.append(int(self.settings_win.winfo_id()))
        else:
            self.settings_win.deiconify()
            self.settings_win.lift()

    def shutdown(self) -> None:
        self._stop.set()
        self._remove_tray_icon()
        self.root.after(0, self.root.destroy)


class SettingsWindow(tk.Toplevel):
    def __init__(self, app: App) -> None:
        super().__init__(app.root)
        self.app = app
        self.title("إعدادات HoverTranslate")
        self.geometry(f"470x{min(1010, self.winfo_screenheight() - 60)}")
        self.resizable(False, False)
        self.configure(bg="#0f172a")
        try:
            self.iconbitmap(make_icon())
        except tk.TclError:
            pass
        self.bind("<Escape>", lambda _e: self.withdraw())
        self.protocol("WM_DELETE_WINDOW", self.withdraw)
        self._build()

    def _build(self) -> None:
        cfg = self.app.config.get()
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("S.TFrame", background="#0f172a")
        style.configure("S.TLabel", background="#0f172a", foreground="#e2e8f0", font=("Segoe UI", 10))
        style.configure("S.TButton", background="#1e293b", foreground="#f8fafc", padding=(8, 6))
        style.configure("S.TCheckbutton", background="#0f172a", foreground="#e2e8f0")
        style.configure("S.TRadiobutton", background="#0f172a", foreground="#e2e8f0")
        style.configure("S.TCombobox", fieldbackground="#1e293b", foreground="#f8fafc")

        f = ttk.Frame(self, style="S.TFrame", padding=20)
        f.pack(fill="both", expand=True)
        f.columnconfigure(0, weight=1)

        title = ttk.Label(f, style="S.TLabel", font=("Segoe UI Semibold", 16))
        set_image_text(title, "أداة الترجمة الفورية بالماوس", size_pt=16, bold=True, fg="#e2e8f0")
        title.grid(row=0, column=0, sticky="w", pady=(0, 4))
        sub = ttk.Label(f, style="S.TLabel", foreground="#94a3b8")
        set_image_text(sub, "ترجمة الكلمات عند التمرير أو الجمل عند التحديد، مباشرة في نفس المكان",
                       size_pt=10, fg="#94a3b8", max_px=420)
        sub.grid(row=1, column=0, sticky="w", pady=(0, 14))

        langs = [
            ("تلقائي", "auto"), ("الإنجليزية", "en"), ("العربية", "ar"),
            ("الفرنسية", "fr"), ("الإسبانية", "es"), ("الألمانية", "de"),
            ("الإيطالية", "it"), ("التركية", "tr"), ("الروسية", "ru"),
        ]
        self.src_var = tk.StringVar(value=dict((v, k) for k, v in langs).get(cfg.source_lang, "en"))
        self.tgt_var = tk.StringVar(value=dict((v, k) for k, v in langs).get(cfg.target_lang, "ar"))
        row = ttk.Frame(f, style="S.TFrame")
        row.grid(row=2, column=0, sticky="ew", pady=4)
        src_lbl = ttk.Label(row, style="S.TLabel")
        set_image_text(src_lbl, "من:", size_pt=10)
        src_lbl.pack(side="right", padx=(0, 6))
        ttk.Combobox(row, textvariable=self.src_var, values=[k for k, _ in langs],
                     state="readonly", width=13, style="S.TCombobox").pack(side="right")
        tgt_lbl = ttk.Label(row, style="S.TLabel")
        set_image_text(tgt_lbl, "إلى:", size_pt=10)
        tgt_lbl.pack(side="right", padx=(16, 6))
        ttk.Combobox(row, textvariable=self.tgt_var, values=[k for k, _ in langs if k != "auto"],
                     state="readonly", width=13, style="S.TCombobox").pack(side="right")

        self.mode_var = tk.StringVar(value=cfg.mode)
        mode_box = ttk.Frame(f, style="S.TFrame", padding=8)
        mode_box.grid(row=3, column=0, sticky="ew", pady=(10, 4))
        mode_title = ttk.Label(mode_box, style="S.TLabel")
        set_image_text(mode_title, "طريقة الترجمة (Ctrl+Alt+M للتبديل السريع)", size_pt=10)
        mode_title.pack(anchor="w", pady=(0, 4))
        for key in MODE_ORDER:
            rb = ttk.Radiobutton(mode_box, variable=self.mode_var, value=key,
                                 command=self._apply_mode, style="S.TRadiobutton")
            set_image_text(rb, MODE_LABELS[key], size_pt=10)
            rb.pack(anchor="w", pady=2)

        self.enabled_var = tk.BooleanVar(value=cfg.enabled)
        self.ocr_var = tk.BooleanVar(value=cfg.ocr_enabled)
        self.speak_var = tk.BooleanVar(value=cfg.speak_on_translate)
        self.show_orig_var = tk.BooleanVar(value=cfg.show_original)
        self.inline_var = tk.BooleanVar(value=cfg.inline_pdf_translation)
        startup_var = tk.BooleanVar(value=self._startup_enabled())

        checks = ttk.Frame(f, style="S.TFrame")
        checks.grid(row=4, column=0, sticky="ew", pady=10)
        for text, var, cmd in [
            ("تفعيل الأداة", self.enabled_var, self._apply),
            ("التقاط النص بالـ OCR من أي شاشة (PDF / صور)", self.ocr_var, self._apply),
            ("نطق الترجمة تلقائياً", self.speak_var, self._apply),
            ("إظهار الكلمة الأصلية في البطاقة", self.show_orig_var, self._apply),
            ("رسم الترجمة داخل صفحة PDF", self.inline_var, self._apply),
            ("تشغيل الأداة مع Windows", startup_var, lambda: self._set_startup(startup_var.get())),
        ]:
            chk = ttk.Checkbutton(checks, variable=var, command=cmd, style="S.TCheckbutton")
            set_image_text(chk, text, size_pt=10)
            chk.pack(anchor="w", pady=3)

        self.dwell_var = tk.IntVar(value=cfg.dwell_ms)
        dwell_lbl = ttk.Label(f, style="S.TLabel")
        set_image_text(dwell_lbl, f"زمن ثبات الماوس قبل الترجمة: {cfg.dwell_ms} مللي ثانية",
                       size_pt=10)
        dwell_lbl.grid(row=5, column=0, sticky="w", pady=(8, 0))
        ttk.Scale(f, from_=60, to=600, variable=self.dwell_var, command=self._apply,
                  orient="horizontal").grid(row=6, column=0, sticky="ew")

        self.hide_var = tk.IntVar(value=cfg.auto_hide_ms)
        hide_lbl = ttk.Label(f, style="S.TLabel")
        set_image_text(hide_lbl, f"إخفاء البطاقة تلقائياً بعد: {cfg.auto_hide_ms // 1000} ثوانٍ",
                       size_pt=10)
        hide_lbl.grid(row=7, column=0, sticky="w", pady=(8, 0))
        ttk.Scale(f, from_=1500, to=15000, variable=self.hide_var, command=self._apply,
                  orient="horizontal").grid(row=8, column=0, sticky="ew")

        shortcuts = ttk.Label(f, style="S.TLabel", foreground="#94a3b8")
        set_image_text(
            shortcuts,
            "الاختصارات: Ctrl+Alt+M تبديل الوضع\n"
            "Ctrl+Alt+T تشغيل/إيقاف  ·  Ctrl+Alt+P فتح PDF\n"
            "Ctrl+Alt+Q ترجمة المحدد  ·  Ctrl+Alt+S الإعدادات\n"
            "Ctrl+Alt+X إغلاق الأداة  ·  Shift+تمرير لسطر\n"
            "زر الماوس الأيمن للقائمة",
            size_pt=10, fg="#94a3b8", max_px=430, align="right",
        )
        shortcuts.grid(row=9, column=0, sticky="w", pady=14)

        btns = ttk.Frame(f, style="S.TFrame")
        btns.grid(row=10, column=0, sticky="ew")
        for key, label, side in [
            ("pdf", "📂 فتح PDF", "right"),
            ("clear", "🗑 مسح الذاكرة", "right"),
            ("save", "✔ حفظ وإغلاق", "left"),
        ]:
            btn = ttk.Button(btns, style="S.TButton", command={
                "pdf": self.app.open_pdf,
                "clear": self._clear_cache,
                "save": self.withdraw,
            }[key])
            set_image_text(btn, label, size_pt=10, fg="#f8fafc", bg="#1e293b")
            btn.pack(side=side, padx=4)
        self.status = ttk.Label(f, style="S.TLabel", foreground="#38bdf8")
        self.status.grid(row=11, column=0, sticky="w", pady=10)

    def _set_status(self, text: str) -> None:
        set_image_text(self.status, text, size_pt=10, fg="#38bdf8")

    def refresh_mode(self) -> None:
        self.mode_var.set(self.app.config.get().mode)

    def _apply_mode(self) -> None:
        self.app.set_mode(self.mode_var.get())

    @staticmethod
    def _startup_enabled() -> bool:
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run"
            ) as key:
                return "HoverTranslate" in str(winreg.QueryValueEx(key, "HoverTranslate")[0])
        except OSError:
            return False

    @staticmethod
    def _set_startup(enable: bool) -> None:
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run",
                0, winreg.KEY_WRITE,
            ) as key:
                if enable:
                    exe = sys.executable
                    if exe.endswith("python.exe"):
                        script = os.path.abspath(
                            os.path.join(os.path.dirname(__file__), "..", "run.pyw")
                        )
                        cmd = f'"{exe}" "{script}" --hidden'
                    else:
                        cmd = f'"{exe}" --hidden'
                    winreg.SetValueEx(key, "HoverTranslate", 0, winreg.REG_SZ, cmd)
                else:
                    try:
                        winreg.DeleteValue(key, "HoverTranslate")
                    except FileNotFoundError:
                        pass
        except OSError:
            pass

    def _apply(self, _value: object = None) -> None:
        names = {"تلقائي": "auto", "الإنجليزية": "en", "العربية": "ar", "الفرنسية": "fr",
                 "الإسبانية": "es", "الألمانية": "de", "الإيطالية": "it", "التركية": "tr",
                 "الروسية": "ru"}
        self.app.config.update(
            source_lang=names.get(self.src_var.get(), "en"),
            target_lang=names.get(self.tgt_var.get(), "ar"),
            enabled=self.enabled_var.get(),
            ocr_enabled=self.ocr_var.get(),
            speak_on_translate=self.speak_var.get(),
            show_original=self.show_orig_var.get(),
            inline_pdf_translation=self.inline_var.get(),
            dwell_ms=int(self.dwell_var.get()),
            auto_hide_ms=int(self.hide_var.get()),
        )
        self.app.overlay.show_original = bool(self.show_orig_var.get())
        if self.app.pdf_viewer is not None and self.app.pdf_viewer.winfo_exists():
            self.app.pdf_viewer.sync_inline()
        self._set_status("تم حفظ الإعدادات")

    def _clear_cache(self) -> None:
        n = self.app.cache.clear()
        self._set_status(f"تم مسح {n} ترجمة محفوظة")
