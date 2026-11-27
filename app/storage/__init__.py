"""Хранение прогонов в SQLite (ЭТАП 7).

Пакет — НИЖНИЙ слой: только stdlib + pydantic + ``app.state``. Он не
импортирует ``app.graph`` / ``app.agents`` / ``app.tools`` / ``config``
(проверяется ``tests/test_static_imports.py``): путь к БД и настройки
приходят аргументами, поэтому хранилище можно использовать без графа.

Один файл БД (``RUNS_DB_PATH``) содержит и журнал ``runs``, и таблицы
чекпоинтера langgraph — см. :mod:`app.storage.db`.
"""

from __future__ import annotations

from app.storage.db import connect, init_schema
from app.storage.runs import RunRecord, get_run, list_runs, save_run

__all__ = [
    "RunRecord",
    "connect",
    "get_run",
    "init_schema",
    "list_runs",
    "save_run",
]
