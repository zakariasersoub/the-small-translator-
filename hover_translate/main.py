"""نقطة الدخول لتشغيل أداة الترجمة الفورية بالماوس."""

from __future__ import annotations

import argparse
import ctypes


def _enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # Per-monitor DPI aware
    except Exception:  # noqa: BLE001
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass


def main(argv: list[str] | None = None) -> None:
    _enable_dpi_awareness()
    parser = argparse.ArgumentParser(description="ترجمة فورية للكلمات عند التمرير بالماوس في أي تطبيق أو PDF")
    parser.add_argument("--pdf", help="فتح ملف PDF مباشرة عند التشغيل")
    parser.add_argument("--hidden", action="store_true", help="التشغيل في الخلفية دون إظهار الإعدادات")
    parser.add_argument("--clear-cache", action="store_true", help="مسح ذاكرة الترجمات المحلية")
    parser.add_argument("--version", action="store_true")
    args = parser.parse_args(argv)

    if args.version:
        from . import __version__

        print(f"HoverTranslate {__version__}")
        return

    if args.clear_cache:
        from .translator import TranslationCache

        print("تم مسح", TranslationCache().clear(), "ترجمة محفوظة")
        return

    from .app import App

    App(pdf_path=args.pdf, start_hidden=args.hidden)


if __name__ == "__main__":
    main()
