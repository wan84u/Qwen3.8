"""Тесты checkpointer-фабрики (ЭТАП 5): app/graph/checkpointer.py.

Проверяется, что прогон ПЕРЕЖИВАЕТ сериализацию с ИСХОДНЫМИ типами: после
``get_state(config)`` в state лежат ``ManagerPlan``/``Artifact``/``CheckResult``/
``PlanStep``/``ToolLogEntry``/``BudgetCounters``/``ReviewVerdict``, а не dict.

Ключевая защита — фикстура ``no_serde_warnings``: любое сообщение логгера
``langgraph.checkpoint.serde`` со словами "Blocked deserialization" или
"unregistered type" ВАЛИТ тест. Библиотека при типе вне allowlist НЕ бросает
исключение, а молча отдаёт dict (проверено), поэтому warning — единственный
сигнал деградации.

Дедуп-реестры предупреждений сбрасываются перед каждым тестом: jsonplus
предупреждает один раз на процесс (``_warned_*``), иначе результат зависел бы
от порядка тестов.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde import jsonplus as jsonplus_mod
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver

from app.agents.manager import ManagerAgent
from app.agents.worker import WorkerAgent
from app.graph.builder import build_graph, run_config
from app.graph.checkpointer import make_checkpointer, make_serde, make_sqlite_checkpointer
from app.graph.resume import pending_review, resume, submit_decision
from app.sandbox.protocol import SandboxResult
from app.state import (
    STATE_SERDE_TYPES,
    Artifact,
    BudgetCounters,
    CheckResult,
    ManagerPlan,
    PlanStep,
    ReviewVerdict,
    RunState,
    ToolLogEntry,
    initial_state,
)
from app.storage import connect, get_run, init_schema, save_run
from app.tools.defaults import build_default_registry
from tests.fakes import FakeSandboxRunner, ScriptedChatModel, ai

SERDE_LOGGER = "langgraph.checkpoint.serde"
BAD_MARKERS = ("Blocked deserialization", "unregistered type")
SIZE_LIMIT_BYTES = 64 * 1024

PLAN = {
    "goal": "g",
    "constraints": [],
    "steps": [{"action": "a", "expected_result": "e"}],
    "acceptance_criteria": ["c"],
    "expected_artifacts": ["main.py"],
    "suggested_tools": ["write_file"],
    "risk": {"action_type": "normal_execution", "risk_class": "local_write", "reason": "r"},
}


def _reset_warn_registries() -> None:
    """Сброс дедупа warning'ов jsonplus (иначе тест зависит от порядка)."""
    for name in dir(jsonplus_mod):
        if name.startswith("_warned_"):
            registry = getattr(jsonplus_mod, name)
            if hasattr(registry, "clear"):
                registry.clear()


@pytest.fixture(autouse=True)
def no_serde_warnings(
    request: pytest.FixtureRequest, caplog: pytest.LogCaptureFixture
) -> Iterator[None]:
    """Любой warning о деградации типа = провал теста.

    Единственное исключение — ``test_type_outside_allowlist_degrades_to_dict``:
    он ПРОВЕРЯЕТ, что warning выдан, поэтому собирает его сам.
    """
    expect_warnings = "outside_allowlist" in request.node.name
    _reset_warn_registries()
    with caplog.at_level(logging.WARNING, logger=SERDE_LOGGER):
        yield
    # ВАЖНО: caplog.records в teardown уже относится к фазе teardown; записи
    # фазы call берём через get_records("call") (иначе проверка всегда пустая).
    records = [*caplog.get_records("setup"), *caplog.get_records("call")]
    bad = [
        record.getMessage()
        for record in records
        if any(marker in record.getMessage() for marker in BAD_MARKERS)
    ]
    _reset_warn_registries()
    if expect_warnings:
        return
    assert not bad, f"serde деградировал типы: {bad}"


def _graph(
    manager_model: ScriptedChatModel,
    worker_model: ScriptedChatModel,
    work_dir: Path,
    checkpointer: Any,
    *,
    human_review_enabled: bool = False,
) -> Any:
    registry = build_default_registry(work_dir)
    return build_graph(
        manager=ManagerAgent(manager_model),
        worker=WorkerAgent(worker_model, registry.all()),
        registry=registry,
        runner=FakeSandboxRunner(
            result=SandboxResult(ok=True, exit_code=0, stdout="hi\n", stderr="")
        ),
        work_dir=work_dir,
        human_review_enabled=human_review_enabled,
        final_manager_review=True,
        max_revisions=3,
        max_tool_iterations=8,
        sandbox_timeout_seconds=30,
        checkpointer=checkpointer,
    )


def _write_call(content: str = "print('hi')\n", call_id: str = "w1") -> dict[str, Any]:
    return {"name": "write_file", "args": {"path": "main.py", "content": content}, "id": call_id}


def _verdict() -> str:
    return json.dumps({"approved": True, "summary": "ok", "issues": []})


def _happy_state(work_dir: Path, checkpointer: Any) -> tuple[RunState, Any]:
    manager_model = ScriptedChatModel(scripted=[json.dumps(PLAN), _verdict()])
    worker_model = ScriptedChatModel(scripted=[ai("", tool_calls=[_write_call()]), ai("готово")])
    compiled = _graph(manager_model, worker_model, work_dir, checkpointer)
    config = run_config(3, 8, "happy")
    state = compiled.invoke(initial_state("t", human_review_enabled=False), config)
    return state, compiled


def _worst_state(work_dir: Path, checkpointer: Any) -> tuple[RunState, Any]:
    """Худший прогон: Рабочий всегда зовёт инструмент, static всегда падает."""
    manager_model = ScriptedChatModel(scripted=[json.dumps(PLAN)])
    worker_model = ScriptedChatModel(
        scripted=[ai("", tool_calls=[_write_call("import socket\n", f"w{i}")]) for i in range(200)]
    )
    compiled = _graph(manager_model, worker_model, work_dir, checkpointer)
    config = run_config(3, 8, "worst")
    state = compiled.invoke(initial_state("t", human_review_enabled=False), config)
    return state, compiled


# ---------------------------------------------------------------------------
# Фабрика
# ---------------------------------------------------------------------------


def test_make_serde_has_full_allowlist() -> None:
    serde = make_serde()
    assert isinstance(serde, JsonPlusSerializer)
    expected = {(c.__module__, c.__name__) for c in STATE_SERDE_TYPES}
    assert serde._allowed_msgpack_modules == expected


def test_make_checkpointer_uses_our_serde() -> None:
    saver = make_checkpointer()
    assert isinstance(saver, InMemorySaver)
    serde = cast(JsonPlusSerializer, saver.serde)
    assert serde._allowed_msgpack_modules == {(c.__module__, c.__name__) for c in STATE_SERDE_TYPES}


# ---------------------------------------------------------------------------
# Round-trip: типы сохраняются (счастливый путь)
# ---------------------------------------------------------------------------


def test_roundtrip_happy_path_keeps_types(tmp_path: Path) -> None:
    state, compiled = _happy_state(tmp_path, make_checkpointer())
    config = run_config(3, 8, "happy")

    values = compiled.get_state(config).values
    assert isinstance(values["manager_plan"], ManagerPlan)
    assert isinstance(values["manager_plan"].steps[0], PlanStep)
    assert isinstance(values["artifacts"][0], Artifact)
    assert isinstance(values["test_results"][0], CheckResult)
    assert isinstance(values["tool_messages"][0], ToolLogEntry)
    assert isinstance(values["budget"], BudgetCounters)
    assert isinstance(values["final_verdict"], ReviewVerdict)
    # Равенство с итоговым state (pydantic сравнивает по значению).
    assert values["manager_plan"] == state["manager_plan"]
    assert values["artifacts"] == state["artifacts"]
    assert values["test_results"] == state["test_results"]
    assert values["budget"] == state["budget"]
    assert values["final_verdict"] == state["final_verdict"]
    assert values["status"] == state["status"] == "done"


def test_serde_roundtrip_artifact_with_sha256(tmp_path: Path) -> None:
    """ЭТАП 10.1: Artifact с ЗАПОЛНЕННЫМ sha256 переживает round-trip."""
    import hashlib

    digest = hashlib.sha256(b"print('hi')\n").hexdigest()
    state, compiled = _happy_state(tmp_path, make_checkpointer())
    config = run_config(3, 8, "happy")

    # Прогон через write_file оставляет sha256 заполненным (этап 10.1).
    values = compiled.get_state(config).values
    assert values["artifacts"][0].sha256 == digest, "хеш из инструмента дошёл до state"

    # Прямой round-trip serde: артефакт с sha256 сохраняет его без потерь.
    artifact = Artifact(path="main.py", action="created", size_bytes=12, sha256=digest)
    serde = make_serde()
    back = serde.loads_typed(serde.dumps_typed([artifact]))
    assert isinstance(back[0], Artifact)
    assert back[0].sha256 == digest
    assert back[0] == artifact


# ---------------------------------------------------------------------------
# Round-trip: худший прогон
# ---------------------------------------------------------------------------


def test_roundtrip_worst_case_keeps_types(tmp_path: Path) -> None:
    state, compiled = _worst_state(tmp_path, make_checkpointer())
    config = run_config(3, 8, "worst")

    values = compiled.get_state(config).values
    assert values["status"] == "needs_manual_review"
    assert values["revision_count"] == 3
    assert isinstance(values["manager_plan"], ManagerPlan)
    assert isinstance(values["artifacts"][0], Artifact)
    assert all(isinstance(r, CheckResult) for r in values["test_results"])
    assert all(isinstance(e, ToolLogEntry) for e in values["tool_messages"])
    assert isinstance(values["budget"], BudgetCounters)
    assert values["tool_messages"] == state["tool_messages"]
    assert values["test_results"] == state["test_results"]
    assert values["budget"] == state["budget"]


def test_worst_case_state_size_below_limit(tmp_path: Path) -> None:
    """Размер state худшего прогона < 64 КиБ (замер: 15 281 байт).

    Порог с большим запасом: 15 КБ -> 64 КиБ (×4) — тест ловит не «плюс
    байт», а ЛАВИНООБРАЗНЫЙ рост (например, если кто-то начнёт складывать в
    state полный код/историю всех попыток).
    """
    state, _ = _worst_state(tmp_path, make_checkpointer())
    serde = make_serde()
    size = len(serde.dumps_typed(state)[1])
    assert size < SIZE_LIMIT_BYTES, f"state вырос до {size} байт"
    # Зафиксированное значение замера (порядок величины, а не точность).
    assert 10_000 < size < 25_000, size


# ---------------------------------------------------------------------------
# Негативный контроль: тип вне allowlist молча деградирует до dict
# ---------------------------------------------------------------------------


def test_type_outside_allowlist_degrades_to_dict(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Фиксирует ПОВЕДЕНИЕ библиотеки: Artifact вне allowlist -> dict + warning.

    Если новая версия langgraph начнёт бросать исключение или перестанет
    предупреждать — тест сообщит об этом.
    """
    partial = [t for t in STATE_SERDE_TYPES if t is not Artifact]
    saver = InMemorySaver(serde=JsonPlusSerializer(allowed_msgpack_modules=partial))
    _reset_warn_registries()
    # Фикстура no_serde_warnings проверяет ОТСУТСТВИЕ warning'ов, здесь они
    # ожидаемы — поэтому собираем их отдельным перехватом.
    with caplog.at_level(logging.WARNING, logger=SERDE_LOGGER):
        state, compiled = _happy_state(tmp_path, saver)
        values = compiled.get_state(run_config(3, 8, "happy")).values

    assert isinstance(state["artifacts"][0], Artifact), "до записи тип исходный"
    assert type(values["artifacts"][0]) is dict, "после чтения — деградация до dict"
    assert values["artifacts"][0]["path"] == "main.py"
    assert isinstance(values["manager_plan"], ManagerPlan), "остальные типы целы"
    messages = [
        record.getMessage()
        for record in caplog.get_records("call")
        if "Blocked deserialization" in record.getMessage()
    ]
    assert any("app.state.Artifact" in m for m in messages), messages


# ---------------------------------------------------------------------------
# ЭТАП 7: SQLite-чекпоинтер на РЕАЛЬНОМ файле
# ---------------------------------------------------------------------------


PAID_PLAN = {
    "goal": "g",
    "constraints": [],
    "steps": [{"action": "a", "expected_result": "e"}],
    "acceptance_criteria": ["c"],
    "expected_artifacts": ["main.py"],
    "suggested_tools": ["write_file"],
    "risk": {"action_type": "paid_action_review", "risk_class": "paid", "reason": "paid call"},
}


def _sqlite(tmp_path: Path, name: str = "runs.db") -> tuple[Path, Any]:
    """Открывает БД журнала и SQLite-чекпоинтер поверх неё (один файл)."""
    db_path = tmp_path / name
    conn = connect(db_path)
    init_schema(conn)
    return db_path, make_sqlite_checkpointer(conn)


def test_make_sqlite_checkpointer_uses_our_serde(tmp_path: Path) -> None:
    """SqliteSaver с нашим allowlist и УЖЕ созданными таблицами чекпоинтера.

    ``setup()`` вызывается явно: после возврата фабрики таблицы обязаны
    существовать (иначе ошибка прав на файл всплыла бы посреди прогона).
    """
    db_path, saver = _sqlite(tmp_path)
    assert isinstance(saver, SqliteSaver)
    serde = cast(JsonPlusSerializer, saver.serde)
    assert serde._allowed_msgpack_modules == {(c.__module__, c.__name__) for c in STATE_SERDE_TYPES}

    tables = {
        row[0]
        for row in saver.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ).fetchall()
    }
    assert {"checkpoints", "writes", "runs"} <= tables
    saver.conn.close()
    assert db_path.is_file()


def test_sqlite_setup_is_idempotent(tmp_path: Path) -> None:
    """Повторный make_sqlite_checkpointer на том же соединении не падает."""
    db_path, saver = _sqlite(tmp_path)
    again = make_sqlite_checkpointer(saver.conn)
    assert isinstance(again, SqliteSaver)
    assert again.is_setup is True
    saver.conn.close()
    # И на НОВОМ соединении с тем же файлом (второй запуск CLI).
    conn2 = connect(db_path)
    init_schema(conn2)
    make_sqlite_checkpointer(conn2)
    conn2.close()


def test_sqlite_roundtrip_keeps_types(tmp_path: Path) -> None:
    """Типы переживают запись в файл: ManagerPlan/PlanStep/Artifact/CheckResult."""
    _db_path, saver = _sqlite(tmp_path)
    state, compiled = _happy_state(tmp_path, saver)
    config = run_config(3, 8, "happy")

    values = compiled.get_state(config).values
    assert isinstance(values["manager_plan"], ManagerPlan)
    assert isinstance(values["manager_plan"].steps[0], PlanStep)
    assert isinstance(values["artifacts"][0], Artifact)
    assert isinstance(values["test_results"][0], CheckResult)
    assert isinstance(values["tool_messages"][0], ToolLogEntry)
    assert isinstance(values["budget"], BudgetCounters)
    assert isinstance(values["final_verdict"], ReviewVerdict)
    assert values["manager_plan"] == state["manager_plan"]
    assert values["artifacts"] == state["artifacts"]
    assert values["test_results"] == state["test_results"]
    assert values["status"] == state["status"] == "done"
    saver.conn.close()


def test_sqlite_journal_and_checkpointer_share_one_file(tmp_path: Path) -> None:
    """Журнал ``runs`` и таблицы чекпоинтера живут в ОДНОМ файле и не мешают.

    Ради этого и сделан один ``runs.db``: строка журнала и состояние прогона
    не могут разъехаться между двумя файлами.
    """
    _db_path, saver = _sqlite(tmp_path)
    state, _compiled = _happy_state(tmp_path, saver)
    save_run(saver.conn, state)

    tables = {
        row[0] for row in saver.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"runs", "checkpoints", "writes"} <= tables

    checkpoints = saver.conn.execute(
        "SELECT COUNT(*) FROM checkpoints WHERE thread_id = ?", ("happy",)
    ).fetchone()[0]
    assert checkpoints > 1, "чекпоинты записаны в файл"
    record = get_run(saver.conn, str(state["run_id"]))
    assert record is not None
    assert record.status == "done"
    saver.conn.close()


def test_sqlite_resume_survives_process_restart(tmp_path: Path) -> None:
    """ПЕРЕЗАПУСК ПРОЦЕССА по-настоящему: закрыть соединение, открыть новое.

    Сценарий CLI: ``run`` довёл прогон до паузы и процесс завершился;
    ``resume`` — другой процесс, другие объекты моделей, тот же файл БД.
    Пауза обязана пережить это, иначе resume в CLI был бы фикцией.
    """
    db_path = tmp_path / "runs.db"

    # --- «Первый процесс»: прогон до паузы ---------------------------------
    conn1 = connect(db_path)
    init_schema(conn1)
    saver1 = make_sqlite_checkpointer(conn1)
    manager1 = ScriptedChatModel(scripted=[json.dumps(PAID_PLAN)])
    worker1 = ScriptedChatModel(scripted=[])
    compiled1 = _graph(manager1, worker1, tmp_path, saver1, human_review_enabled=True)
    config = run_config(3, 8, "restart")
    paused_state = compiled1.invoke(
        initial_state("t", human_review_enabled=True, run_id="restart"), config
    )
    assert pending_review(compiled1, config) is True
    save_run(conn1, paused_state)
    conn1.close()  # процесс завершился: соединение закрыто, файл на диске

    # --- «Второй процесс»: новый conn, новый граф, те же thread_id и файл ---
    conn2 = connect(db_path)
    init_schema(conn2)
    saver2 = make_sqlite_checkpointer(conn2)
    manager2 = ScriptedChatModel(scripted=[_verdict()])
    worker2 = ScriptedChatModel(scripted=[ai("", tool_calls=[_write_call()]), ai("готово")])
    compiled2 = _graph(manager2, worker2, tmp_path, saver2, human_review_enabled=True)

    assert pending_review(compiled2, config) is True, "пауза пережила перезапуск"
    restored = compiled2.get_state(config).values
    assert isinstance(restored["manager_plan"], ManagerPlan), "типы целы после перезапуска"

    submit_decision(compiled2, config, approved=True)
    final_state = resume(compiled2, config)

    assert final_state["status"] == "done"
    assert final_state["review_approved"] is True
    assert worker2.calls == 2
    assert manager2.calls == 1, "plan был в первом процессе, здесь только final_review"
    assert isinstance(final_state["artifacts"][0], Artifact)

    save_run(conn2, final_state)
    record = get_run(conn2, "restart")
    assert record is not None
    assert record.status == "done"
    assert record.review_approved is True
    conn2.close()
