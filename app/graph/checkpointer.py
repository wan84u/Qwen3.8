"""Фабрика checkpointer (ЭТАП 5).

``make_checkpointer`` отдаёт ``InMemorySaver`` с ЯВНЫМ allowlist типов
(:data:`app.state.STATE_SERDE_TYPES`). Модуль НЕ импортирует ``config`` и
``app.storage``: настройки и путь к хранилищу придут аргументами (SQLite —
этап 7, пакет ``langgraph-checkpoint-sqlite`` пока НЕ установлен).

ПОЧЕМУ ALLOWLIST ОБЯЗАТЕЛЕН (проверено на langgraph 1.2.20 / langgraph-
checkpoint 4.3.1, мини-прогон). Есть ТРИ режима ``allowed_msgpack_modules``:
  * ``None`` — только ``SAFE_MSGPACK_TYPES``; наш тип блокируется;
  * ``True`` (дефолт конструктора!) — РАЗРЕШАЕТ любой тип, но пишет
    ``logger.warning`` «Deserializing unregistered type app.state.Artifact
    from checkpoint. This will be blocked in a future version» — типы при
    этом ЦЕЛЫ, деградации нет;
  * явный список — разрешены только перечисленные типы.
При явном списке БЕЗ нужного типа ``_check_allowed`` возвращает False, и
ext_hook отдаёт СЫРОЙ payload: pydantic-объект МОЛЧА становится ``dict``
(проверено: ``Artifact`` вне allowlist -> ``type(values["artifacts"][0]) is
``dict``), без исключения и без падения записи. Именно этот режим мы и
используем (явный allowlist), поэтому пропуск типа в allowlist — тихая
поломка после resume: у dict нет атрибутов, которых ждёт ``finalize``.
Поэтому тесты валятся на любом сообщении логгера ``langgraph.checkpoint.
serde`` со словами "Blocked deserialization" или "unregistered type".
"""

from __future__ import annotations

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from app.state import STATE_SERDE_TYPES

__all__ = ["make_checkpointer", "make_serde"]


def make_serde() -> JsonPlusSerializer:
    """Сериализатор с allowlist ВСЕХ pydantic-моделей ``app.state``.

    ``allowed_msgpack_modules`` принимает классы ИЛИ кортежи ``(module, name)``
    (jsonplus нормализует классы в ``(cls.__module__, cls.__name__)`` —
    проверено по исходнику ``_normalize_module_keys``). Передаём классы —
    так связь с моделями проверяется mypy и не рвётся при переименовании.
    """
    return JsonPlusSerializer(allowed_msgpack_modules=list(STATE_SERDE_TYPES))


def make_checkpointer() -> InMemorySaver:
    """Чекпоинтер в памяти с нашим сериализатором.

    ``InMemorySaver`` — временное решение до этапа 7 (SQLite): прогон живёт
    столько же, сколько процесс. ``serde`` передаётся явно, иначе библиотека
    возьмёт дефолтный сериализатор без нашего allowlist.
    """
    return InMemorySaver(serde=make_serde())
