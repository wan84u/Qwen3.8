"""Запуск CLI без установленного скрипта: ``python -m app``.

Тонкая обёртка: вся логика — в :func:`app.cli.main`, код возврата отдаётся
процессу через ``SystemExit`` (иначе ``python -m app run ...`` всегда
завершался бы с кодом 0 и проверки в скриптах/CI были бы бессмысленны).
"""

from __future__ import annotations

from app.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
