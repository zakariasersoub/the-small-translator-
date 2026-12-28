"""التقاط الكلمة الموجودة تحت مؤشر الماوس من أي تطبيق أو ملف PDF.

الاستراتيجية بالترتيب:
1. خريطة كلمات PDF المدمج (إحداثيات دقيقة).
2. Windows UI Automation TextPattern (تحديد الكلمة نفسها ومستطيلها).
3. قراءة نصوص عناصر Win32 القديمة.
4. OCR للشاشة داخل نطاق صغير حول الماوس (يعمل مع أي عارض PDF أو صورة أو تطبيق).
"""

from __future__ import annotations

import math
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

import psutil
import win32clipboard
import win32con
import win32gui
import win32process
from PIL import Image, ImageGrab

try:
    import uiautomation as auto
except ImportError:  # pragma: no cover
    auto = None  # type: ignore[assignment]

WORD_RE = re.compile(r"[^\s]+", re.UNICODE)


@dataclass(frozen=True)
class WordHit:
    text: str
    rect: tuple[int, int, int, int]  # (left, top, right, bottom) بإحداثيات الشاشة
    source: str
    phrase: str = ""


def get_cursor_pos() -> tuple[int, int]:
    return win32gui.GetCursorPos()


def get_window_info(x: int, y: int) -> tuple[int, str, str]:
    """يعيد (مق_handle، عنوان النافذة، اسم البرنامج) للنافذة تحت النقطة."""
    try:
        hwnd = win32gui.WindowFromPoint((x, y))
        root = win32gui.GetAncestor(hwnd, win32con.GA_ROOT) or hwnd
        title = win32gui.GetWindowText(root) or ""
        _, pid = win32process.GetWindowThreadProcessId(root)
        exe = psutil.Process(pid).name() if pid else ""
        return root, title, exe
    except Exception:  # noqa: BLE001
        return 0, "", ""


def clean_word(text: str) -> str:
    text = text.replace("\u00ad", "").strip()
    # إزالة علامات الترقيم المحيطة بالكلمة مع الإبقاء على الأرقام والرموز الداخلية
    text = text.strip("“”\"'«»()[]{}.,;:!؟?،؛◄►•·")
    return text


def _valid_word(text: str) -> bool:
    if not text or len(text) > 60:
        return False
    # تجاهل النصوص التي لا تحتوي على حروف أو أرقام
    return bool(re.search(r"[\w\u0600-\u06ff]", text))


def word_at_char_offset(text: str, offset: int) -> tuple[str, int, int] | None:
    """يعيد (الكلمة، موضع البداية، موضع النهاية) لأقرب كلمة إلى موضع حرفي."""
    matches = list(WORD_RE.finditer(text))
    if not matches:
        return None
    for m in matches:
        if m.start() <= offset < m.end():
            return clean_word(m.group()), m.start(), m.end()
    # أقرب كلمة إذا كان المؤشر على مسافة
    nearest = min(matches, key=lambda m: min(abs(offset - m.start()), abs(offset - m.end())))
    return clean_word(nearest.group()), nearest.start(), nearest.end()


def _char_weight(ch: str) -> float:
    if ch in "ilI1|.,;:!'":
        return 0.45
    if ch in "mwMW@":
        return 1.35
    if ch in " ":
        return 0.5
    return 1.0


def word_from_line_by_rect(
    line: str, rect: tuple[float, float, float, float], x: float, y: float
) -> WordHit | None:
    """تقدير الكلمة تحت المؤشر من سطر نص ومستطيله (عند غياب حدود الكلمات)."""
    left, top, right, bottom = rect
    width = right - left
    if width <= 2 or not line:
        return None
    weights = [_char_weight(c) for c in line]
    total = sum(weights) or 1.0
    offset = max(0.0, min(1.0, (x - left) / width)) * total
    acc = 0.0
    idx = len(line) - 1
    for i, w in enumerate(weights):
        acc += w
        if acc >= offset:
            idx = i
            break
    found = word_at_char_offset(line, idx)
    if not found or not _valid_word(found[0]):
        return None
    word, start, end = found
    start_x = left + (sum(weights[:start]) / total) * width
    end_x = left + (sum(weights[:end]) / total) * width
    return WordHit(
        text=word,
        rect=(int(start_x), int(top), int(max(start_x + 8, end_x)), int(bottom)),
        source="estimate",
        phrase=line,
    )


def _rect_from_uia(rect: Any) -> tuple[int, int, int, int] | None:
    try:
        l, t, r, b = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        if r > l and b > t:
            return (l, t, r, b)
    except Exception:  # noqa: BLE001
        pass
    return None


def extract_uia_word(x: int, y: int, whole_line: bool = False) -> WordHit | None:
    """استخدام UI Automation للحصول على الكلمة الدقيقة تحت المؤشر."""
    if auto is None:
        return None
    try:
        with auto.UIAutomationInitializerInThread():
            return _extract_uia_word_inner(x, y, whole_line)
    except Exception:  # noqa: BLE001
        return None


def _extract_uia_word_inner(x: int, y: int, whole_line: bool = False) -> WordHit | None:
    ctrl = None
    try:
        ctrl = auto.ControlFromPoint(x, y)
    except Exception:  # noqa: BLE001
        return None

    visited = 0
    fallback: WordHit | None = None
    while ctrl is not None and visited < 10:
        visited += 1
        try:
            pattern = ctrl.GetPattern(auto.PatternId.TextPattern)
            if pattern is not None:
                try:
                    rng = pattern.RangeFromPoint(x, y)
                except Exception:  # noqa: BLE001
                    rng = None
                if rng is not None:
                    try:
                        if whole_line:
                            rng.ExpandToEnclosingUnit(auto.TextUnit.Line)
                        else:
                            rng.ExpandToEnclosingUnit(auto.TextUnit.Word)
                        text = rng.GetText(-1) or ""
                        word = clean_word(text)
                        rects = rng.GetBoundingRectangles() or []
                        rect = _rect_from_uia(rects[0]) if rects else _rect_from_uia(
                            ctrl.BoundingRectangle
                        )
                        if _valid_word(word) and rect is not None:
                            # توسيع المستطيل قليلاً ليطابق الكلمة ظاهرياً
                            pad = 2
                            return WordHit(
                                text=word,
                                rect=(
                                    rect[0] - pad,
                                    rect[1] - pad,
                                    rect[2] + pad,
                                    rect[3] + pad,
                                ),
                                source="uia",
                            )
                    except Exception:  # noqa: BLE001
                        pass

                # بديل: نص العنصر مع تقدير موضع الكلمة من مستطيل العنصر
                if fallback is None:
                    name = (ctrl.Name or "").strip()
                    rect = _rect_from_uia(ctrl.BoundingRectangle)
                    if name and rect and rect[0] <= x <= rect[2] + 20 and not whole_line and (
                        len(name) < 300 or "\n" not in name
                    ):
                        fallback = word_from_line_by_rect(name, rect, x, y)
                        if fallback:
                            fallback = WordHit(fallback.text, fallback.rect, "uia-estimate", name)
        except Exception:  # noqa: BLE001
            pass
        try:
            ctrl = ctrl.GetParentControl()
        except Exception:  # noqa: BLE001
            break
    return fallback


def extract_win32_word(hwnd: int, x: int, y: int) -> WordHit | None:
    """قراءة نص عناصر Win32 الكلاسيكية عبر WM_GETTEXT."""
    if not hwnd:
        return None
    try:
        cls = win32gui.GetClassName(hwnd)
        if not cls.startswith(("Edit", "Static", "RichEdit")):
            return None
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        if b - t > 120 or r - l > 1400:
            return None
        length = win32gui.SendMessage(hwnd, win32con.WM_GETTEXTLENGTH, 0, 0)
        if 0 < length < 4096:
            buf = win32gui.PyMakeBuffer(2 * (length + 1))
            win32gui.SendMessage(hwnd, win32con.WM_GETTEXT, length + 1, buf)
            text = bytes(buf)[: 2 * length].decode("utf-16-le", errors="ignore").rstrip("\x00").strip()
            rect = win32gui.GetWindowRect(hwnd)
            # قياس عرض النص الفعلي بخط العنصر لتقدير موضع الكلمة بدقة
            try:
                dc = win32gui.GetDC(hwnd)
                hfont = win32gui.SendMessage(hwnd, win32con.WM_GETFONT, 0, 0)
                if hfont:
                    win32gui.SelectObject(dc, hfont)
                tw, th = win32gui.GetTextExtentPoint32(dc, text)
                win32gui.ReleaseDC(hwnd, dc)
                rect = (rect[0], rect[1], rect[0] + min(tw, rect[2] - rect[0]), rect[1] + max(th, 10))
            except Exception:  # noqa: BLE001
                pass
            return word_from_line_by_rect(text, rect, x, y)
    except Exception:  # noqa: BLE001
        pass
    return None


class OCRReader:
    """قارئ OCR كسول الخلق يعمل محلياً دون إنترنت (RapidOCR ثم Tesseract)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._engine: Any = None
        self._engine_name = ""
        self._failed = False

    def _init_engine(self) -> Any:
        if self._failed:
            return None
        try:
            from rapidocr_onnxruntime import RapidOCR

            self._engine = RapidOCR()
            self._engine_name = "rapidocr"
            return self._engine
        except Exception:  # noqa: BLE001
            pass
        try:
            import pytesseract

            if pytesseract.get_tesseract_version():
                self._engine = pytesseract
                self._engine_name = "tesseract"
                return self._engine
        except Exception:  # noqa: BLE001
            pass
        self._failed = True
        return None

    @staticmethod
    def _rapidocr_boxes(engine: Any, image: Image.Image) -> list[tuple[list[tuple[float, float]], str, float]]:
        import numpy as np

        arr = np.array(image.convert("RGB"))
        result, _ = engine(arr)
        items: list[tuple[list[tuple[float, float]], str, float]] = []
        for box, text, score in result or []:
            pts = [(float(p[0]), float(p[1])) for p in box]
            items.append((pts, str(text).strip(), float(score)))
        return items

    @staticmethod
    def _tesseract_boxes(engine: Any, image: Image.Image) -> list[tuple[list[tuple[float, float]], str, float]]:
        import pytesseract

        data = engine.image_to_data(image, config="--oem 3 --psm 6", output_type=pytesseract.Output.DICT)
        items: list[tuple[list[tuple[float, float]], str, float]] = []
        n = len(data.get("text", []))
        for i in range(n):
            text = str(data["text"][i]).strip()
            try:
                conf = float(data["conf"][i])
            except (TypeError, ValueError):
                conf = -1
            if text and conf > 30:
                l, t, w, h = data["left"][i], data["top"][i], data["width"][i], data["height"][i]
                items.append(
                    ([(l, t), (l + w, t), (l + w, t + h), (l, t + h)], text, conf / 100.0)
                )
        return items

    def read(self, image: Image.Image) -> list[tuple[list[tuple[float, float]], str, float]]:
        with self._lock:
            engine = self._engine or self._init_engine()
            if engine is None:
                return []
            try:
                if self._engine_name == "rapidocr":
                    return self._rapidocr_boxes(engine, image)
                return self._tesseract_boxes(engine, image)
            except Exception:  # noqa: BLE001
                return []

    def warmup(self) -> None:
        """تحميل نموذج OCR مسبقاً في الخلفية لتفادي التأخير عند أول تمرير."""
        with self._lock:
            if self._engine is None:
                self._init_engine()

    @property
    def available(self) -> bool:
        return self._engine is not None


def _split_line_to_words(
    pts: list[tuple[float, float]], line_text: str, ox: int, oy: int, scale: float
) -> list[tuple[str, tuple[int, int, int, int]]]:
    """تقسيم سطر OCR إلى كلمات مع مستطيل تقديري لكل كلمة بإحداثيات الشاشة."""
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    left, right, top, bottom = min(xs), max(xs), min(ys), max(ys)
    width = right - left
    if width <= 1 or not line_text:
        return []
    tokens = [t for t in re.split(r"(\s+)", line_text) if t]
    weights = [sum(_char_weight(c) for c in t) for t in tokens]
    total = sum(weights) or 1.0
    words: list[tuple[str, tuple[int, int, int, int]]] = []
    acc = 0.0
    for token, w in zip(tokens, weights):
        x0 = left + (acc / total) * width
        acc += w
        x1 = left + (acc / total) * width
        clean = clean_word(token)
        if not clean or not _valid_word(clean):
            continue
        rect = (
            int(ox + x0 / scale),
            int(oy + top / scale),
            int(ox + x1 / scale),
            int(oy + bottom / scale),
        )
        words.append((clean, rect))
    return words


def extract_ocr_word(
    x: int,
    y: int,
    reader: OCRReader,
    whole_line: bool = False,
    half_w: int = 240,
    half_h: int = 70,
) -> WordHit | None:
    """التقاط الكلمة من صورة الشاشة حول المؤشر (يعمل في أي برنامج)."""
    try:
        screen = ImageGrab.grab()
        sw, sh = screen.size
        x0 = max(0, x - half_w)
        y0 = max(0, y - half_h)
        x1 = min(sw, x + half_w)
        y1 = min(sh, y + half_h)
        crop = screen.crop((x0, y0, x1, y1))
        # تكبير الصورة يحسّن دقة التعرف على الكلمات الصغيرة
        scale = 2.0
        crop_big = crop.resize((int(crop.width * scale), int(crop.height * scale)), Image.Resampling.LANCZOS)
        items = reader.read(crop_big)
    except Exception:  # noqa: BLE001
        return None

    candidates: list[WordHit] = []
    for pts, text, score in items:
        if score < 0.45:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        line_rect = (
            int(x0 + min(xs) / scale),
            int(y0 + min(ys) / scale),
            int(x0 + max(xs) / scale),
            int(y0 + max(ys) / scale),
        )
        if whole_line:
            clean_line = text.strip()
            if _valid_word(clean_line):
                candidates.append(WordHit(clean_line, line_rect, "ocr-line"))
            continue
        for word, rect in _split_line_to_words(pts, text, x0, y0, scale):
            # تفضيل الكلمات التي يحتويها مؤشر الماوس مباشرة
            pad = 4
            if rect[0] - pad <= x <= rect[2] + pad and rect[1] - pad <= y <= rect[3] + pad:
                return WordHit(word, rect, "ocr")
            candidates.append(WordHit(word, rect, "ocr"))

    if not candidates:
        return None

    def dist(hit: WordHit) -> float:
        cx = max(hit.rect[0], min(x, hit.rect[2]))
        cy = max(hit.rect[1], min(y, hit.rect[3]))
        return math.hypot(x - cx, y - cy)

    nearest = min(candidates, key=dist)
    if dist(nearest) <= 22:
        return nearest
    return None


def _uia_selection_inner(x: int, y: int) -> WordHit | None:
    try:
        ctrl = auto.ControlFromPoint(x, y)
    except Exception:  # noqa: BLE001
        return None
    for _ in range(10):
        if ctrl is None:
            break
        try:
            pattern = ctrl.GetPattern(auto.PatternId.TextPattern)
            if pattern is not None:
                ranges = pattern.GetSelection() or []
                parts: list[str] = []
                boxes: list[tuple[int, int, int, int]] = []
                for rng in ranges:
                    try:
                        t = rng.GetText(-1) or ""
                        if t.strip():
                            parts.append(t)
                        for r in rng.GetBoundingRectangles() or []:
                            box = _rect_from_uia(r)
                            if box:
                                boxes.append(box)
                    except Exception:  # noqa: BLE001
                        continue
                text = " ".join(" ".join(parts).split()).strip()
                if text and boxes:
                    rect = (
                        min(b[0] for b in boxes),
                        min(b[1] for b in boxes),
                        max(b[2] for b in boxes),
                        max(b[3] for b in boxes),
                    )
                    return WordHit(text=text[:400], rect=rect, source="selection-uia", phrase=text[:400])
        except Exception:  # noqa: BLE001
            pass
        try:
            ctrl = ctrl.GetParentControl()
        except Exception:  # noqa: BLE001
            break
    return None


def extract_selection(x: int, y: int) -> WordHit | None:
    """التقاط النص المحدد بالماوس: UIA أولاً ثم الحافظة كبديل عام."""
    if auto is not None:
        try:
            with auto.UIAutomationInitializerInThread():
                hit = _uia_selection_inner(x, y)
            if hit:
                return hit
        except Exception:  # noqa: BLE001
            pass
    foreground = win32gui.GetForegroundWindow()
    text = get_selected_text(require_hwnd=foreground)
    if not text:
        return None
    return WordHit(text=text[:400], rect=(x, y, x + 10, y + 10), source="selection")


def get_selected_text(require_hwnd: int | None = None) -> str:
    """قراءة النص المحدد حالياً دون تعديل الحافظة."""
    if require_hwnd is not None and win32gui.GetForegroundWindow() != require_hwnd:
        return ""
    original: tuple[int, bytes] | None = None
    try:
        win32clipboard.OpenClipboard()
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                original = (win32con.CF_UNICODETEXT, win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT))
        finally:
            win32clipboard.CloseClipboard()
    except Exception:  # noqa: BLE001
        original = None

    text = ""
    try:
        # محاكاة Ctrl+C لنسخ الكلمة/النص المحدد ثم استعادة الحافظة
        import win32api

        win32api.keybd_event(win32con.VK_CONTROL, 0, 0, 0)
        win32api.keybd_event(0x43, 0, 0, 0)  # C
        time.sleep(0.06)
        win32api.keybd_event(0x43, 0, win32con.KEYEVENTF_KEYUP, 0)
        win32api.keybd_event(win32con.VK_CONTROL, 0, win32con.KEYEVENTF_KEYUP, 0)
        time.sleep(0.08)
        win32clipboard.OpenClipboard()
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                text = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT).strip()
        finally:
            win32clipboard.CloseClipboard()
    except Exception:  # noqa: BLE001
        pass
    finally:
        if original is not None and text != original[1]:
            try:
                win32clipboard.OpenClipboard()
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(original[0], original[1])
                win32clipboard.CloseClipboard()
            except Exception:  # noqa: BLE001
                pass
    return text
