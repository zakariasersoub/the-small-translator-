"""إعدادات الأداة مع حفظ محلي بصيغة JSON."""

from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path

APP_NAME = "HoverTranslate"
APP_DIR = Path.home() / ".hover_translate"
CONFIG_PATH = APP_DIR / "config.json"
CACHE_DB = APP_DIR / "translations.sqlite3"


@dataclass
class Config:
    source_lang: str = "en"
    target_lang: str = "ar"
    enabled: bool = True
    mode: str = "selection"  # "hover" | "selection" | "both"
    dwell_ms: int = 180  # زمن ثبات الماوس قبل التقاط الكلمة
    auto_hide_ms: int = 4500  # إخفاء البطاقة تلقائياً
    ocr_enabled: bool = True  # التقاط النص من أي شاشة (PDF / صور / تطبيقات دون UIA)
    ocr_min_interval_ms: int = 350
    show_original: bool = True
    speak_on_translate: bool = False
    inline_pdf_translation: bool = False  # رسم الترجمة داخل صفحة PDF
    pdf_zoom: float = 1.4
    theme: str = "dark"
    last_pdf: str = ""
    recent_pdfs: list[str] = field(default_factory=list)

    @classmethod
    def load(cls) -> "Config":
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            defaults = asdict(cls())
            defaults.update({k: v for k, v in raw.items() if k in defaults})
            return cls(**defaults)
        except (OSError, ValueError, TypeError):
            return cls()

    def save(self) -> None:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8"
        )


class ConfigStore:
    """غلاف آمن من الخيوط حول الإعدادات."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.config = Config.load()

    def get(self) -> Config:
        with self._lock:
            return Config(**asdict(self.config))

    def update(self, **values: object) -> Config:
        with self._lock:
            for key, value in values.items():
                if hasattr(self.config, key):
                    setattr(self.config, key, value)
            self.config.save()
            return Config(**asdict(self.config))

    def add_recent_pdf(self, path: str) -> None:
        with self._lock:
            recents = [p for p in self.config.recent_pdfs if p.lower() != path.lower()]
            recents.insert(0, path)
            self.config.recent_pdfs = recents[:8]
            self.config.last_pdf = path
            self.config.save()
