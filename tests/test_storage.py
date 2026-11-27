"""Тесты журнала прогонов в SQLite (ЭТАП 7): app/storage/.

Проверяется ПОВЕДЕНИЕ на реальном файле в ``tmp_path`` (не мок): схема,
идемпотентность, upsert (created_at не переписывается, updated_at растёт),
round-trip кириллицы, пустых списков и NULL-полей, WAL, создание каталога.

Отдельная проверка — НАБОР КОЛОНОК таблицы: ``messages``/``tool_messages`` в
журнал не пишутся (это транспорт Рабочего, 46% объёма state). Проверяется по
фактической схеме и по набору ключей JSON, а не «на глаз».
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

import app.storage.runs
from app.state import (
    Artifact,
    BudgetCounters,
    CheckResult,
    ManagerPlan,
    PlanStep,
    ReviewVerdict,
    RiskAssessment,
    RunState,
    initial_state,
)
from app.storage import RunRecord, connect, get_run, init_schema, list_runs, save_run

#: Колонки, которых в журнале быть НЕ ДОЛЖНО.
FORBIDDEN_COLUMNS = ("messages", "tool_messages")

PLAN = ManagerPlan(
    goal="цель",
    constraints=["ограничение"],
    steps=[PlanStep(action="a", expected_result="e")],
    acceptance_criteria=["критерий"],
    expected_artifacts=["main.py"],
    suggested_tools=["write_file"],
    risk=RiskAssessment(action_type="normal_execution", risk_class="local_write", reason="r"),
)


def _state(task: str = "задача", *, run_id: str = "run-1") -> RunState:
    """Стартовое состояние прогона (все поля — из initial_state)."""
    return initial_state(task, human_review_enabled=False, run_id=run_id)


def _filled_state(run_id: str = "run-1") -> RunState:
    """Состояние с заполненными JSON-колонками (модели + списки моделей)."""
    state = _state(run_id=run_id)
    state["status"] = "done"
    state["manager_plan"] = PLAN
    state["worker_output"] = "готово"
    state["revision_count"] = 2
    state["policy_reason"] = "policy ok"
    state["critical_action_type"] = "normal_execution"
    state["review_required"] = True
    state["review_approved"] = True
    state["human_feedback"] = "правки"
    state["artifacts"] = [Artifact(path="main.py", action="created", size_bytes=10)]
    state["test_results"] = [
        CheckResult(name="static", kind="static", passed=True, attempt=1, details="ok")
    ]
    state["errors"] = ["ошибка"]
    state["warnings"] = ["предупреждение"]
    state["budget"] = BudgetCounters(manager_calls=1, worker_calls=2)
    state["final_verdict"] = ReviewVerdict(approved=True, summary="принято")
    # Транспорт Рабочего: в журнал попасть НЕ должен.
    state["messages"] = ["сообщение-1", "сообщение-2"]  # type: ignore[list-item]
    state["tool_messages"] = []
    return state


def _conn(tmp_path: Path) -> sqlite3.Connection:
    conn = connect(tmp_path / "runs.db")
    init_schema(conn)
    return conn


# ---------------------------------------------------------------------------
# Схема и соединение
# ---------------------------------------------------------------------------


def test_init_schema_is_idempotent(tmp_path: Path) -> None:
    """Два вызова подряд: без ошибок, таблица одна, данные на месте."""
    conn = _conn(tmp_path)
    save_run(conn, _state())

    init_schema(conn)  # второй раз — ничего не ломает

    tables = {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    assert "runs" in tables
    assert len(list_runs(conn)) == 1


def test_indexes_created(tmp_path: Path) -> None:
    """Индексы по created_at и status существуют (по ним идут list/show)."""
    conn = _conn(tmp_path)
    names = {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
    }
    assert {"idx_runs_created_at", "idx_runs_status"} <= names


def test_wal_enabled(tmp_path: Path) -> None:
    """PRAGMA journal_mode == "wal" (читатель не блокируется писателем)."""
    conn = _conn(tmp_path)
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"


def test_db_file_created_in_missing_directory(tmp_path: Path) -> None:
    """Путь с несуществующими каталогами: connect создаёт их сам."""
    db_path = tmp_path / "a" / "b" / "runs.db"
    assert not db_path.parent.exists()

    conn = connect(db_path)
    init_schema(conn)
    save_run(conn, _state())

    assert db_path.is_file()
    assert get_run(conn, "run-1") is not None


def test_messages_and_tool_messages_are_not_stored(tmp_path: Path) -> None:
    """В журнале НЕТ колонок messages/tool_messages (транспорт Рабочего)."""
    conn = _conn(tmp_path)
    save_run(conn, _filled_state())

    columns = {row["name"] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
    assert not (set(FORBIDDEN_COLUMNS) & columns)

    # И в самих данных этих ключей нет ни в одной JSON-колонке.
    raw = conn.execute("SELECT * FROM runs WHERE run_id = ?", ("run-1",)).fetchone()
    for column in ("manager_plan", "artifacts", "test_results", "errors", "warnings", "budget"):
        payload = raw[column]
        assert payload is not None
        assert "messages" not in json.loads(payload)


# ---------------------------------------------------------------------------
# save_run / get_run
# ---------------------------------------------------------------------------


def test_save_run_inserts_and_get_run_reads(tmp_path: Path) -> None:
    """Вставка + чтение: скаляры, модели (dict) и списки моделей (list[dict])."""
    conn = _conn(tmp_path)
    save_run(conn, _filled_state())

    record = get_run(conn, "run-1")
    assert isinstance(record, RunRecord)
    assert record.run_id == "run-1"
    assert record.status == "done"
    assert record.task_description == "задача"
    assert record.revision_count == 2
    assert record.policy_reason == "policy ok"
    assert record.critical_action_type == "normal_execution"
    assert record.review_required is True
    assert record.review_approved is True
    assert record.human_feedback == "правки"
    assert record.worker_output == "готово"
    # JSON-колонки — уже раскодированные python-объекты, без pydantic.
    assert record.manager_plan == PLAN.model_dump(mode="json")
    assert record.manager_plan["steps"][0]["action"] == "a"
    assert record.artifacts == [
        {"path": "main.py", "action": "created", "size_bytes": 10, "sha256": None}
    ]
    assert record.test_results[0]["name"] == "static"
    assert record.errors == ["ошибка"]
    assert record.warnings == ["предупреждение"]
    assert record.budget == BudgetCounters(manager_calls=1, worker_calls=2).model_dump(mode="json")
    assert record.final_verdict == {"approved": True, "summary": "принято", "issues": []}


def test_save_run_updates_updated_at_but_not_created_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Второй save_run обновляет поля и updated_at, created_at остаётся прежним."""
    # ДЕТЕРМИНИРОВАННО: _utc_now подменён счётчиком. Раньше тест сравнивал
    # реальные datetime и был тавтологичным: два вызова подряд легко
    # попадают в одну микросекунду, и нестрогое >= прошло бы даже при
    # сломанном upsert. Со счётчиком проверка СТРОГАЯ (>).
    stamps = iter([f"2026-01-01T00:00:0{n}+00:00" for n in range(1, 10)])
    monkeypatch.setattr(app.storage.runs, "_utc_now", lambda: next(stamps))

    conn = _conn(tmp_path)
    state = _state()
    save_run(conn, state)
    first = get_run(conn, "run-1")
    assert first is not None
    assert first.created_at == "2026-01-01T00:00:01+00:00"
    assert first.updated_at == "2026-01-01T00:00:01+00:00"

    state["status"] = "done"
    state["revision_count"] = 3
    save_run(conn, state)
    second = get_run(conn, "run-1")
    assert second is not None

    assert second.status == "done"
    assert second.revision_count == 3
    assert second.created_at == first.created_at, "created_at пишется только при вставке"
    assert second.updated_at == "2026-01-01T00:00:02+00:00"
    assert second.updated_at > first.updated_at, "updated_at обязан СТРОГО расти"


def test_save_run_is_upsert_not_duplicate(tmp_path: Path) -> None:
    """Повторный save_run не создаёт вторую строку (PK run_id)."""
    conn = _conn(tmp_path)
    state = _state()
    save_run(conn, state)
    save_run(conn, state)
    save_run(conn, state)

    total = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    assert total == 1


def test_get_run_missing_returns_none(tmp_path: Path) -> None:
    """Несуществующий run_id -> None (а не исключение)."""
    conn = _conn(tmp_path)
    assert get_run(conn, "нет-такого") is None


def test_cyrillic_task_survives_roundtrip(tmp_path: Path) -> None:
    """Кириллица в task_description не портится (ensure_ascii=False + UTF-8)."""
    conn = _conn(tmp_path)
    task = "Напиши скрипт: считай файлы и выведи «итого» — ёжик, Ёлка"
    save_run(conn, _state(task))

    record = get_run(conn, "run-1")
    assert record is not None
    assert record.task_description == task


def test_empty_lists_and_none_fields_read_back(tmp_path: Path) -> None:
    """Пустые списки -> [], None-поля (manager_plan/final_verdict) -> None."""
    conn = _conn(tmp_path)
    save_run(conn, _state())  # initial_state: пустые списки, модели = None

    record = get_run(conn, "run-1")
    assert record is not None
    assert record.artifacts == []
    assert record.test_results == []
    assert record.errors == []
    assert record.warnings == []
    assert record.manager_plan is None
    assert record.final_verdict is None
    assert record.human_feedback is None
    assert record.worker_output == ""
    assert record.review_approved is False
    assert record.review_required is False


# ---------------------------------------------------------------------------
# list_runs
# ---------------------------------------------------------------------------


def test_list_runs_sorts_by_updated_at_desc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Свежий по updated_at — первым (не по created_at). ДЕТЕРМИНИРОВАНО."""
    # Три вставки берут время из счётчика: реальная разница между вызовами
    # _utc_now — микросекунды, порядок "a, c, b" на ней не держится.
    stamps = iter(f"2026-01-0{day}T00:00:00+00:00" for day in range(1, 10))
    monkeypatch.setattr(app.storage.runs, "_utc_now", lambda: next(stamps))

    conn = _conn(tmp_path)
    for run_id in ("a", "b", "c"):
        save_run(conn, _state(run_id=run_id))

    # Прогон "a" обновляется последним (2999) -> он должен оказаться сверху.
    conn.execute(
        "UPDATE runs SET updated_at = ? WHERE run_id = ?",
        ("2999-01-01T00:00:00+00:00", "a"),
    )
    conn.commit()

    assert [r.run_id for r in list_runs(conn)] == ["a", "c", "b"]


def test_list_runs_zero_or_negative_limit_returns_empty(tmp_path: Path) -> None:
    """limit <= 0 -> []: SQLite трактует LIMIT -1 как "без ограничения"."""
    conn = _conn(tmp_path)
    save_run(conn, _state())

    assert list_runs(conn, limit=0) == []
    assert list_runs(conn, limit=-1) == []
    # Существующие кейсы не меняются: limit=1 отдаёт одну запись.
    assert len(list_runs(conn, limit=1)) == 1


def test_list_runs_respects_limit(tmp_path: Path) -> None:
    """limit ограничивает число записей (и не падает на пустой таблице)."""
    conn = _conn(tmp_path)
    assert list_runs(conn, limit=5) == []

    for run_id in ("a", "b", "c", "d"):
        save_run(conn, _state(run_id=run_id))

    assert len(list_runs(conn, limit=2)) == 2
    assert len(list_runs(conn, limit=10)) == 4
