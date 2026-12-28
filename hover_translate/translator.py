"""محرك ترجمة مجاني مع ذاكرة تخزين محلية (SQLite) وطلبات غير متزامنة."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, Future
from dataclasses import dataclass
from pathlib import Path

import requests

from .config import APP_DIR, CACHE_DB


@dataclass(frozen=True)
class TranslationResult:
    source: str
    target: str
    original: str
    translated: str
    engine: str
    cached: bool = False
    error: str = ""


class TranslationCache:
    def __init__(self, db_path: Path = CACHE_DB) -> None:
        self.db_path = db_path
        self._local = threading.local()
        self._write_lock = threading.Lock()
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), timeout=10, check_same_thread=False)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS translations ("
                "src TEXT, tgt TEXT, text TEXT, result TEXT, engine TEXT, ts REAL, "
                "PRIMARY KEY (src, tgt, text))"
            )
            self._local.conn = conn
        return conn

    def _init_db(self) -> None:
        self._conn()

    def get(self, src: str, tgt: str, text: str) -> tuple[str, str] | None:
        try:
            row = self._conn().execute(
                "SELECT result, engine FROM translations WHERE src=? AND tgt=? AND text=?",
                (src, tgt, text),
            ).fetchone()
            return (row[0], row[1]) if row else None
        except sqlite3.Error:
            return None

    def put(self, src: str, tgt: str, text: str, result: str, engine: str) -> None:
        with self._write_lock:
            try:
                self._conn().execute(
                    "INSERT OR REPLACE INTO translations VALUES (?,?,?,?,?,?)",
                    (src, tgt, text, result, engine, time.time()),
                )
                self._conn().commit()
            except sqlite3.Error:
                pass

    def clear(self) -> int:
        with self._write_lock:
            try:
                cur = self._conn().execute("DELETE FROM translations")
                self._conn().commit()
                return cur.rowcount
            except sqlite3.Error:
                return 0


class Translator:
    """Google Translate العام (بدون مفتاح) مع بديل MyMemory، وكلاهما مجاني."""

    def __init__(self, cache: TranslationCache | None = None) -> None:
        self.cache = cache or TranslationCache()
        self.session = requests.Session()
        self.session.headers.update(
            {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) HoverTranslate/1.0"}
        )
        self._executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="translator")
        self._pending: dict[tuple[str, str, str], Future[TranslationResult]] = {}
        self._pending_lock = threading.Lock()

    @staticmethod
    def _clean(text: str) -> str:
        return " ".join(text.replace("\u00ad", "").split()).strip()

    def _google_chunks(self, text: str, src: str, tgt: str) -> list[str]:
        params = {
            "client": "gtx",
            "sl": src,
            "tl": tgt,
            "dt": "t",
            "q": text,
        }
        url = "https://translate.googleapis.com/translate_a/single?" + urllib.parse.urlencode(params)
        resp = self.session.get(url, timeout=8)
        resp.raise_for_status()
        data = resp.json()
        chunks = data[0] if isinstance(data, list) and data else []
        return [str(part[0]).strip() for part in chunks if part and part[0]]

    def _google(self, text: str, src: str, tgt: str) -> str:
        translated = "".join(self._google_chunks(text, src, tgt))
        if not translated:
            raise ValueError("استجابة ترجمة فارغة")
        return translated.strip()

    def translate_batch(
        self, texts: list[str], src: str = "en", tgt: str = "ar"
    ) -> list[str]:
        """ترجمة عدة أسطر في طلبات قليلة مع استخدام الذاكرة المحلية، بنفس الترتيب."""
        cleaned = [self._clean(t) for t in texts]
        out = [""] * len(cleaned)
        todo: list[int] = []
        for i, text in enumerate(cleaned):
            if not text:
                continue
            cached = self.cache.get(src, tgt, text)
            if cached:
                out[i] = cached[0]
            else:
                todo.append(i)

        # تجميع الأسطر غير المحفوظة في مجموعات صغيرة (يُفصل بينها بسطر جديد)
        groups: list[list[int]] = []
        current: list[int] = []
        length = 0
        for i in todo:
            extralen = len(cleaned[i]) + 1
            if current and (length + extralen > 900 or len(current) >= 15):
                groups.append(current)
                current, length = [], 0
            current.append(i)
            length += extralen
        if current:
            groups.append(current)

        for group in groups:
            joined = "\n".join(cleaned[i] for i in group)
            chunks: list[str] = []
            try:
                chunks = self._google_chunks(joined, src, tgt)
            except Exception:  # noqa: BLE001 - يعود للترجمة الفردية مع البديل
                chunks = []
            if len(chunks) == len(group):
                for i, tr in zip(group, chunks):
                    if tr:
                        out[i] = tr
                        self.cache.put(src, tgt, cleaned[i], tr, "Google")
                continue
            for i in group:
                res = self.translate_sync(cleaned[i], src, tgt)
                out[i] = res.translated if not res.error else cleaned[i]
        return out

    def _mymemory(self, text: str, src: str, tgt: str) -> str:
        langpair = f"{src}|{tgt}"
        if src == "auto":
            langpair = f"autodetect|{tgt}"
        resp = self.session.get(
            "https://api.mymemory.translated.net/get",
            params={"q": text, "langpair": langpair},
            timeout=6,
        )
        resp.raise_for_status()
        data = resp.json()
        translated = (data.get("responseData") or {}).get("translatedText", "")
        if not translated or "MYMEMORY WARNING" in translated.upper():
            raise ValueError("استجابة MyMemory غير صالحة")
        return translated.strip()

    def translate_sync(self, text: str, src: str = "en", tgt: str = "ar") -> TranslationResult:
        text = self._clean(text)
        if not text:
            return TranslationResult(src, tgt, "", "", "none")
        if len(text) > 400:
            text = text[:400]

        # تجنّب استدعاء الشبكة إذا كان النص عربياً أصلاً والهدف عربي
        arabic_chars = sum("\u0600" <= ch <= "\u06ff" for ch in text)
        if src == tgt or (tgt == "ar" and arabic_chars >= max(1, len(text) * 0.3)):
            return TranslationResult(src, tgt, text, text, "نفس اللغة", cached=True)

        cached = self.cache.get(src, tgt, text)
        if cached:
            return TranslationResult(src, tgt, text, cached[0], cached[1], cached=True)

        errors: list[str] = []
        for name, fn in (("Google", self._google), ("MyMemory", self._mymemory)):
            try:
                translated = fn(text, src, tgt)
                self.cache.put(src, tgt, text, translated, name)
                return TranslationResult(src, tgt, text, translated, name)
            except Exception as exc:  # noqa: BLE001 - نجرب البديل التالي
                errors.append(f"{name}: {exc}")

        return TranslationResult(src, tgt, text, text, "error", error=" | ".join(errors))

    def translate_async(
        self, text: str, src: str = "en", tgt: str = "ar"
    ) -> Future[TranslationResult]:
        """يمنع إرسال نفس الطلب عدة مرات أثناء ثبات الماوس على الكلمة."""
        key = (src, tgt, self._clean(text))
        with self._pending_lock:
            existing = self._pending.get(key)
            if existing and not existing.done():
                return existing
            future = self._executor.submit(self.translate_sync, text, src, tgt)
            self._pending[key] = future
            # تنظيف القاموس من الطلبات القديمة
            if len(self._pending) > 60:
                for k, fut in list(self._pending.items()):
                    if fut.done():
                        self._pending.pop(k, None)
            return future

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
