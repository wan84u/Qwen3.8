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

from app.agents.manager import ManagerAgent
from app.agents.worker import WorkerAgent
from app.graph.builder import build_graph, run_config
from app.graph.checkpointer import make_checkpointer, make_serde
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
