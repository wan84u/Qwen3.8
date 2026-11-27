"""Соединение и схема журнала прогонов (ЭТАП 7).

ОДИН файл БД (``Settings.RUNS_DB_PATH``) держит ДВЕ независимые группы таблиц:

* журнал ``runs`` (этот модуль + :mod:`app.storage.runs`) — плоская строка на
  прогон, читается человеком через ``plusvibe list|show``;
* таблицы чекпоинтера ``checkpoints``/``writes`` (``SqliteSaver``) — реальные
  типы состояния, живые объекты ``ManagerPlan``/``Artifact`` и т.д.

Так сделано осознанно: прогон и его состояние не могут «разъехаться» между
двумя файлами (нет ситуации «журнал есть, чекпоинта нет»), а ``runs.db`` —
единственный артефакт, который нужно бэкапить/удалять.

Зависимости: ТОЛЬКО stdlib. Модуль не импортирует ``config``, ``app.graph``,
``app.agents``, ``app.tools`` (путь БД приходит аргументом).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

__all__ = ["SCHEMA_SQL", "connect", "init_schema"]

#: DDL журнала. ``IF NOT EXISTS`` — идемпотентность (init_schema зовут на
#: каждом запуске CLI). JSON-колонки хранят текст (``json.dumps``), чтобы
#: запись оставалась читаемой глазами и через ``sqlite3`` CLI.
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    task_description TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    revision_count INTEGER NOT NULL,
    policy_reason TEXT,
    critical_action_type TEXT,
    review_required INTEGER NOT NULL,
    review_approved INTEGER NOT NULL,
    human_feedback TEXT,
    manager_plan TEXT,
    worker_output TEXT,
    artifacts TEXT,
    test_results TEXT,
    errors TEXT,
    warnings TEXT,
    budget TEXT,
    final_verdict TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_created_at ON runs (created_at);
CREATE INDEX IF NOT EXISTS idx_runs_status ON runs (status);
"""


def connect(path: Path) -> sqlite3.Connection:
    """Открыть соединение с журналом, создав каталог и файл при необходимости.

    * родительский каталог создаётся (``parents=True, exist_ok=True``) — БД в
      несуществующем каталоге это нормальный сценарий первого запуска;
    * ``check_same_thread=False`` — соединение пересекает границу потоков
      (``SqliteSaver`` берёт свой ``threading.Lock``, CLI пишет журнал из
      того же потока, но блокировка на уровне sqlite всё равно нужна);
    * ``row_factory = sqlite3.Row`` — доступ по имени колонки;
    * ``PRAGMA journal_mode=WAL`` — читатель не блокирует писателя (журнал
      читают ``list``/``show``, пока идёт прогон); ``PRAGMA foreign_keys=ON`` —
      целостность на будущее (в схеме этапа 7 внешних ключей нет, но
      поведение фиксируем сразу, а не «когда понадобится»).

    Закрывать соединение — обязанность вызывающего (``try/finally`` в CLI).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # PRAGMA journal_mode возвращает строку: выполняем, а не просто шлём.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """Создать таблицу ``runs`` и индексы; идемпотентно (``IF NOT EXISTS``).

    ``executescript`` сам коммитит перед выполнением, поэтому вызывать
    ``commit()`` отдельно не нужно.
    """
    conn.executescript(SCHEMA_SQL)
