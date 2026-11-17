"""Протокол песочницы (ЭТАП 4A): результат, отказ, контракт раннера.

Без Docker: только типы и Protocol. Реальный раннер (Docker, --network none,
ro rootfs, лимиты памяти/CPU) — этап 6, ``app/sandbox/runner.py``; фиксация
контракта сейчас позволяет узлам графа (этап 4B) зависеть от протокола, а не
от реализации.

Зависимости: только stdlib. ``entrypoint`` валидирует ВЫЗЫВАЮЩИЙ через
``app.state.check_relative_path`` (единый источник правил путей).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

__all__ = ["SandboxResult", "SandboxUnavailableError", "SandboxRunner"]


class SandboxUnavailableError(RuntimeError):
    """Нет Docker/образа — отказ (fail closed), БЕЗ fallback на хосте.

    Раннер не может гарантировать изоляцию — бросает это исключение, а не
    возвращает ``ok=False``: узел графа (этап 4B) превращает его в
    ``needs_manual_review``, а не в «сценарий провалился».
    """


@dataclass(frozen=True, slots=True)
class SandboxResult:
    """Результат одного прогона скрипта в песочнице.

    ``ok=True`` только если процесс завершился с ``exit_code == 0`` и не
    ушёл в таймаут. ``timed_out=True`` при превышении ``timeout_seconds``
    (``ok=False``, ``exit_code`` может быть None).
    """

    ok: bool
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False


class SandboxRunner(Protocol):
    """Контракт раннера в песочнице (этап 4A — только контракт).

    ``entrypoint`` — относительный путь от ``work_dir``, валидируется
    вызывающим через ``app.state.check_relative_path`` (публичная функция
    app.state). При недоступности песочницы (нет Docker/образа) раннер
    бросает :class:`SandboxUnavailableError`, а не возвращает ``ok=False``.
    """

    def run(self, *, work_dir: Path, entrypoint: str, timeout_seconds: int) -> SandboxResult: ...
