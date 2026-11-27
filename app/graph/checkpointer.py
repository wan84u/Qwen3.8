"""Фабрики checkpointer (ЭТАПЫ 5 и 7).

``make_checkpointer`` отдаёт ``InMemorySaver`` с ЯВНЫМ allowlist типов
(:data:`app.state.STATE_SERDE_TYPES`), ``make_sqlite_checkpointer`` —
``SqliteSaver`` поверх переданного снаружи ``sqlite3.Connection``. Модуль НЕ
импортирует ``config`` и ``app.storage``: настройки и путь к хранилищу
приходят аргументами (соединение открывает вызывающий).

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

import sqlite3

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver

from app.state import STATE_SERDE_TYPES

__all__ = ["make_checkpointer", "make_serde", "make_sqlite_checkpointer"]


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


def make_sqlite_checkpointer(conn: sqlite3.Connection) -> SqliteSaver:
    """Чекпоинтер поверх ПЕРЕДАННОГО соединения SQLite (этап 7).

    Соединение открывает вызывающий (``app.storage.connect``): путь, WAL и
    ``check_same_thread`` — его забота, а модуль по-прежнему не знает ни
    ``config``, ни ``app.storage``.

    ПОЧЕМУ ``setup()`` ВЫЗЫВАЕТСЯ ЯВНО (проверено по API 3.1.3):
    ``SqliteSaver.setup(self) -> None`` существует идемпотентен (выход по
    ``if self.is_setup: return``), создаёт ``checkpoints``/``writes``
    (``CREATE TABLE IF NOT EXISTS``) и включает ``PRAGMA journal_mode=WAL``.
    Библиотека вызывает его САМА из ``cursor()`` при первой операции, то есть
    явный вызов не обязателен для работы, но нужен нам: таблицы должны
    существовать сразу после сборки чекпоинтера (журнал ``runs`` и таблицы
    чекпоинтера живут в одном файле — проверяется тестом), а ошибка прав на
    файл должна вылететь при сборке, а не посреди прогона.

    ``serde`` передаётся явно по той же причине, что и в
    :func:`make_checkpointer`: дефолтный ``JsonPlusSerializer`` создаётся БЕЗ
    нашего allowlist, и pydantic-модели после resume молча деградировали бы
    до ``dict``.
    """
    saver = SqliteSaver(conn, serde=make_serde())
    saver.setup()
    return saver
