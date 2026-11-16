"""Текстовые утилиты агентов (ЭТАП 2, правки P3/P4).

Единственный экземпляр функций, дублировавшихся в manager.py и worker.py:
обрезка, нормализация контента, нейтрализация разделителей промптов.

Не импортирует manager/worker (статический тест), знает только
константу маркера из state (маркер общий, менять его — решение этапа 1).
"""

from __future__ import annotations

from typing import Any

from app.state import TRUNCATION_MARKER

__all__ = ["content_to_text", "sanitize_data", "truncate_text"]

# ---------------------------------------------------------------------------
# Обрезка
# ---------------------------------------------------------------------------


def truncate_text(value: str, limit: int) -> str:
    """Обрезка до ``limit`` символов стандартным маркером (длина <= limit)."""
    if len(value) <= limit:
        return value
    return value[: limit - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER


# ---------------------------------------------------------------------------
# Нормализация контента модели
# ---------------------------------------------------------------------------


def content_to_text(content: Any) -> str:
    """Нормализует ``content`` ответа модели в текст.

    Провайдер возвращает строку ИЛИ список блоков
    (``[{"type": "text", "text": ...}, ...]``) — оба формата обязаны работать.
    ``None`` -> "".
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    if isinstance(content, dict):
        text = content.get("text")
        return text if isinstance(text, str) else str(content)
    return str(content)


# ---------------------------------------------------------------------------
# Защита разделителей (P3: данные не должны выглядеть инструкциями)
# ---------------------------------------------------------------------------

#: Открывающий маркер разделителя данных в промптах.
OPEN_MARKER = "<<<"
#: Закрывающий маркер разделителя данных в промптах.
CLOSE_MARKER = ">>>"

#: Нейтрализованная форма: пробел, вставленный ВНУТРЬ маркера
#: ("<<<" -> "< <<", ">>>" -> ">> >"), чтобы подстроки
#: "<<<"/">>>" больше не встречались в данных.
_OPEN_NEUTRAL = "< <<"
_CLOSE_NEUTRAL = ">> >"


def sanitize_data(value: str) -> str:
    """Нейтрализует маркеры разделителей в ДАННЫХ перед подстановкой в промпт.

    Замена: ``<<<`` -> ``< <<`` и ``>>>`` -> ``>> >`` (пробел внутри маркера),
    повторяется до неподвижной точки: в результате подстроки ``<<<`` / ``>>>``
    не встречаются НИГДЕ, в т.ч. в строках из n одинаковых угловых скобок
    (``<<<<<`` (5) -> ``< < < <<``, ``>>>>`` (4) -> ``>> >>``). Заменой за один
    проход этого не добиться: один проход даёт ``<<<<`` -> ``< <<<`` —
    ``<<<`` на стыке остаётся; до неподвижной точки: ``<<<<`` -> ``< < <<``.

    Выбор обоснован тем, что:

    * замена визуально очевидна человеку, читающему промпт/лог;
    * пробел внутри маркера в легитимных данных маловероятен и не меняет
      смысла текста, если всё же встретится.

    Применяется ко ВСЕМ данным, подставляемым в разделители: task,
    human_feedback, previous_output, errors, previous (repair), review JSON.
    """
    while "<<<" in value or ">>>" in value:
        value = value.replace(OPEN_MARKER, _OPEN_NEUTRAL).replace(CLOSE_MARKER, _CLOSE_NEUTRAL)
    return value
