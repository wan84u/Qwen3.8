"""Журнал прогонов в SQLite (ЭТАП 7): upsert целого состояния и чтение.

Журнал — это ВИТРИНА для человека (`plusvibe list` / `show`), а не источник
правды: настоящие типы живут в чекпоинтере (``SqliteSaver`` с allowlist
``STATE_SERDE_TYPES``). Поэтому JSON-колонки в :class:`RunRecord` уже
РАСКОДИРОВАНЫ в python-объекты (dict/list), но НЕ провалидированы pydantic:
запись не должна падать из-за одного неожиданного поля — читать её будет
человек или скрипт, а не граф.

ЧЕГО В ЖУРНАЛЕ НЕТ И НЕ БУДЕТ: ``messages`` и ``tool_messages``. Это
транспорт Рабочего (лента сообщений langchain и сырые ToolMessage) — 46%
объёма state (замер этапа 5: 15 281 байт целиком, из них ~90% — messages +
tool_messages). Журнал от этого не теряет ничего: содержательные факты уже
разложены по ``worker_output``/``artifacts``/``test_results``/``errors``/
``warnings``, а полная лента при необходимости читается из чекпоинтера.

Списки pydantic-моделей сериализуются ПОЭЛЕМЕНТНО через
``model_dump(mode="json")``: ``json.dumps`` не умеет в pydantic-объекты, а
``default=str`` тихо превратил бы модели в их repr (невалидный JSON-объект).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel

from app.state import RunState

__all__ = [
    "PROTECTED_STATUSES",
    "RunRecord",
    "delete_run",
    "find_run_ids",
    "get_run",
    "list_old_run_ids",
    "list_protected_run_ids",
    "list_runs",
    "mark_failed",
    "save_run",
]

#: Колонки журнала в порядке схемы (используется и в INSERT, и в SELECT).
_COLUMNS: tuple[str, ...] = (
    "run_id",
    "task_description",
    "status",
    "created_at",
    "updated_at",
    "revision_count",
    "policy_reason",
    "critical_action_type",
    "review_required",
    "review_approved",
    "human_feedback",
    "manager_plan",
    "worker_output",
    "artifacts",
    "test_results",
    "errors",
    "warnings",
    "budget",
    "final_verdict",
)

#: JSON-колонки: в БД — TEXT, в RunRecord — раскодированные python-объекты.
_JSON_COLUMNS: tuple[str, ...] = (
    "manager_plan",
    "artifacts",
    "test_results",
    "errors",
    "warnings",
    "budget",
    "final_verdict",
)


@dataclass(frozen=True, slots=True)
class RunRecord:
    """Одна строка журнала (scalar-поля + раскодированные JSON-блоки).

    ``manager_plan``/``budget``/``final_verdict`` — ``dict | None``: модели
    разложены через ``model_dump(mode="json")``, обратной сборки в pydantic
    здесь СОЗНАТЕЛЬНО нет (журнал не валидирует). Списки
    (``artifacts``/``test_results``/``errors``/``warnings``) — ``list``,
    пустой список читается как ``[]``, а не как ``None``.
    """

    run_id: str
    task_description: str
    status: str
    created_at: str
    updated_at: str
    revision_count: int
    policy_reason: str | None
    critical_action_type: str | None
    review_required: bool
    review_approved: bool
    human_feedback: str | None
    manager_plan: dict[str, Any] | None
    worker_output: str | None
    artifacts: list[Any]
    test_results: list[Any]
    errors: list[Any]
    warnings: list[Any]
    budget: dict[str, Any] | None
    final_verdict: dict[str, Any] | None


def _utc_now() -> str:
    """UTC ISO-8601 с микросекундами и смещением (сортируется лексикографически)."""
    return datetime.now(UTC).isoformat()


def _json_value(value: Any) -> Any:
    """pydantic-модель -> dict, список -> список (поэлементно), остальное как есть."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, list | tuple):
        return [_json_value(item) for item in value]
    return value


def _encode(value: Any) -> str | None:
    """Значение -> TEXT колонки (None остаётся None, а не строкой "null")."""
    if value is None:
        return None
    return json.dumps(_json_value(value), ensure_ascii=False)


def _decode(raw: str | None, *, default: Any) -> Any:
    """TEXT колонки -> python-объект; NULL -> ``default``."""
    if raw is None:
        return default
    return json.loads(raw)


def save_run(conn: sqlite3.Connection, state: RunState) -> None:
    """Вставляет строку прогона или обновляет её (по ``run_id``).

    ``created_at`` пишется ТОЛЬКО при вставке (``excluded`` в ON CONFLICT его
    не перезаписывает), ``updated_at`` — всегда: по нему строится
    ``list_runs``. Один и тот же прогон сохраняется дважды (до запуска и
    после), поэтому upsert, а не insert.

    ``messages``/``tool_messages`` в журнал НЕ попадают — см. docstring
    модуля. Всё остальное раскладывается по колонкам через
    ``_json_value``/``_encode``.
    """
    now = _utc_now()
    row: dict[str, Any] = {
        "run_id": str(state.get("run_id", "")),
        "task_description": str(state.get("task_description", "")),
        "status": str(state.get("status", "")),
        "created_at": now,
        "updated_at": now,
        "revision_count": int(state.get("revision_count", 0)),
        "policy_reason": state.get("policy_reason") or None,
        "critical_action_type": state.get("critical_action_type"),
        "review_required": int(bool(state.get("review_required", False))),
        "review_approved": int(bool(state.get("review_approved", False))),
        "human_feedback": state.get("human_feedback"),
        "manager_plan": _encode(state.get("manager_plan")),
        "worker_output": state.get("worker_output"),
        "artifacts": _encode(list(state.get("artifacts") or [])),
        "test_results": _encode(list(state.get("test_results") or [])),
        "errors": _encode(list(state.get("errors") or [])),
        "warnings": _encode(list(state.get("warnings") or [])),
        "budget": _encode(state.get("budget")),
        "final_verdict": _encode(state.get("final_verdict")),
    }

    placeholders = ", ".join(f":{name}" for name in _COLUMNS)
    updates = ", ".join(
        f"{name} = excluded.{name}" for name in _COLUMNS if name not in ("run_id", "created_at")
    )
    sql = (
        f"INSERT INTO runs ({', '.join(_COLUMNS)}) VALUES ({placeholders}) "
        f"ON CONFLICT(run_id) DO UPDATE SET {updates}"
    )
    with conn:
        conn.execute(sql, row)


def _row_to_record(row: sqlite3.Row) -> RunRecord:
    """Строка БД -> :class:`RunRecord` (JSON-колонки раскодируются)."""
    decoded: dict[str, Any] = {}
    for name in _JSON_COLUMNS:
        # Списки в схеме всегда сохраняются списком, модели — объектом или NULL.
        default: Any = [] if name in ("artifacts", "test_results", "errors", "warnings") else None
        decoded[name] = _decode(row[name], default=default)
    return RunRecord(
        run_id=row["run_id"],
        task_description=row["task_description"],
        status=row["status"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        revision_count=int(row["revision_count"]),
        policy_reason=row["policy_reason"],
        critical_action_type=row["critical_action_type"],
        review_required=bool(row["review_required"]),
        review_approved=bool(row["review_approved"]),
        human_feedback=row["human_feedback"],
        manager_plan=decoded["manager_plan"],
        worker_output=row["worker_output"],
        artifacts=decoded["artifacts"],
        test_results=decoded["test_results"],
        errors=decoded["errors"],
        warnings=decoded["warnings"],
        budget=decoded["budget"],
        final_verdict=decoded["final_verdict"],
    )


def get_run(conn: sqlite3.Connection, run_id: str) -> RunRecord | None:
    """Запись журнала по ``run_id`` или ``None``, если такого прогона нет."""
    row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        return None
    return _row_to_record(row)


def list_runs(conn: sqlite3.Connection, limit: int = 20) -> list[RunRecord]:
    """Последние прогоны: сортировка ``updated_at`` DESC, не больше ``limit``.

    Порядок по ``updated_at``, а не по ``created_at``: только что завершённый
    прогон должен быть сверху, даже если он начался раньше других.
    ``limit <= 0`` -> ``[]``: SQLite трактует ``LIMIT -1`` как "без
    ограничения", а ``--limit -5`` не должен показывать весь журнал.
    """
    if limit <= 0:
        return []
    rows = conn.execute(
        "SELECT * FROM runs ORDER BY updated_at DESC, run_id DESC LIMIT ?",
        (int(limit),),
    ).fetchall()
    return [_row_to_record(row) for row in rows]


#: Статусы, прогоны в которых удалять НЕЛЬЗЯ: человек ещё не принял решение
#: (prune обязан их пропускать, а не стирать вместе с чекпоинтами).
PROTECTED_STATUSES: tuple[str, ...] = ("awaiting_review",)


def _like_pattern(prefix: str) -> str:
    """Префикс -> шаблон ``LIKE`` (``%``, ``_`` и сам ``\\`` экранируются).

    Экранируем ОБРАТНЫЙ СЛЕШ ПЕРВЫМ: иначе добавленные позже ``\\%`` и ``\\_``
    снова попали бы под экранирование.
    """
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "%"


def find_run_ids(conn: sqlite3.Connection, prefix: str, limit: int = 10) -> list[str]:
    """``run_id`` журнала, начинающиеся с ``prefix`` (точное совпадение — первым).

    Нужно CLI: ``list`` печатает СОКРАЩЁННЫЙ ``run_id`` (8 символов — полный
    хеш делает строку таблицы нечитаемой), и человек копирует в ``show`` /
    ``resume`` именно префикс. Раньше это давало «прогон не найден» при том,
    что ``list`` его показывал.

    ``LIKE`` в SQLite для ASCII РЕГИСТРОНЕЗАВИСИМ (``case_sensitive_like`` по
    умолчанию off): ``ABC`` и ``abc`` — один префикс. Порядок «точное
    совпадение первым» оставляет приоритет за настоящим ``run_id``, а
    неоднозначность разбирает вызывающий (см. ``app.cli._lookup_run``).

    Пустой префикс и ``limit <= 0`` -> ``[]``: пустой префикс не должен
    превращаться в «весь журнал».
    """
    if not prefix or limit <= 0:
        return []
    rows = conn.execute(
        "SELECT run_id FROM runs WHERE run_id LIKE ? ESCAPE '\\' "
        "ORDER BY (run_id = ?) DESC, run_id LIMIT ?",
        (_like_pattern(prefix), prefix, int(limit)),
    ).fetchall()
    return [str(row["run_id"]) for row in rows]


def _rows_by_age(conn: sqlite3.Connection, keep: int) -> list[sqlite3.Row]:
    """Строки журнала от САМЫХ СТАРЫХ к свежим, кроме ``keep`` самых свежих.

    Единая точка для prune: порядок свежести — тот же, что у :func:`list_runs`
    (``updated_at`` DESC), поэтому «свежесть» одна на весь журнал; наружу
    отдаём от старых к свежим (так читается вывод ``prune``).
    """
    if keep < 0:
        keep = 0
    rows = conn.execute(
        "SELECT run_id, status FROM runs ORDER BY updated_at DESC, run_id DESC"
    ).fetchall()
    return list(reversed(list(rows)[int(keep) :]))


def list_old_run_ids(conn: sqlite3.Connection, keep: int) -> list[str]:
    """``run_id`` всех прогонов, кроме ``keep`` самых свежих.

    Прогоны в :data:`PROTECTED_STATUSES` НЕ возвращаются (awaiting_review —
    человек ещё не решил; удалять их — терять незавершённую работу).
    ``len(runs) <= keep`` -> ``[]``.
    """
    return [
        str(row["run_id"])
        for row in _rows_by_age(conn, keep)
        if row["status"] not in PROTECTED_STATUSES
    ]


def list_protected_run_ids(conn: sqlite3.Connection, keep: int) -> list[str]:
    """``run_id`` прогонов, которые prune ПРОПУСКАЕТ (awaiting_review)."""
    return [
        str(row["run_id"])
        for row in _rows_by_age(conn, keep)
        if row["status"] in PROTECTED_STATUSES
    ]


def delete_run(conn: sqlite3.Connection, run_id: str) -> None:
    """Удалить строку журнала по ``run_id`` (транзакция — на вызывающем)."""
    conn.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))


def mark_failed(conn: sqlite3.Connection, run_id: str, error: str) -> None:
    """Пометить прогон как упавший: ``status=needs_manual_review`` + ошибка.

    Используется CLI, когда ``invoke`` бросил исключение (в т.ч.
    ``GraphRecursionError``): прогон нельзя оставлять в ``planning`` — человек
    должен увидеть, что он завершился аварийно. ``errors`` — JSON-список из
    ОДНОЙ строки (как и обычные ошибки прогона).

    ``RunStatus`` в ``app.state`` НЕ расширяется: ``needs_manual_review`` —
    существующий валидный статус.
    """
    with conn:
        conn.execute(
            "UPDATE runs SET errors = ?, status = 'needs_manual_review', updated_at = ? "
            "WHERE run_id = ?",
            (_encode([error]), _utc_now(), run_id),
        )
