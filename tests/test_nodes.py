"""Тесты узлов графа (ЭТАП 4B-1): app/graph/nodes.py.

Без сети и ключей: модель — ``tests.fakes.ScriptedChatModel``, песочница —
``tests.fakes.FakeSandboxRunner``, рабочая директория — ``tmp_path``.

Проверяется КОНТРАКТ узлов, а не их внутренняя реализация:
  * обновление содержит только существующие поля RunState (параметризованный
    тест ``test_update_keys_are_runstate_fields``) — все узлы;
  * бюджет — только ДЕЛЬТА (``BudgetCounters``), счётчики сверяются с
    ``ScriptedChatModel.calls`` / числом вызовов инструментов;
  * ``errors`` заменяются, ``warnings``/``artifacts``/``tool_messages`` —
    копятся (проверяется применением соответствующего редьюсера);
  * ``messages`` — только НОВЫЕ сообщения (старой истории в обновлении нет).

Откат-проверки (проверено вручную, в коде оставлено «правильное» поведение):
  (1) policy в tools_node ПОСЛЕ исполнения -> ``test_policy_denies_before_execution``
      падает (счётчик вызовов шпиона не 0);
  (2) errors в static_check_node дописываются вместо замены ->
      ``test_static_errors_are_replaced`` падает;
  (3) finalize вызывает final_review при непустых errors ->
      ``test_finalize_errors_no_final_review`` падает;
  (4) rework двумя обновлениями / без сброса tool_iterations ->
      ``test_rework_single_update`` падает.
"""

from __future__ import annotations

import ast
import hashlib
import json
import operator
from pathlib import Path
from typing import Any, get_type_hints

import pytest
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
)
from langchain_core.tools import BaseTool
from langgraph.graph.message import add_messages

from app.agents import prompts
from app.agents.manager import ManagerAgent
from app.agents.worker import WorkerAgent
from app.graph import nodes as nd
from app.graph import routes
from app.sandbox.protocol import SandboxResult, SandboxUnavailableError
from app.state import (
    Artifact,
    BudgetCounters,
    CheckResult,
    ManagerPlan,
    ReviewVerdict,
    RunState,
    ToolLogEntry,
    initial_state,
)
from app.tools.fs import WriteFileTool
from app.tools.registry import ToolRegistry, ToolSpec
from tests.fakes import FakeSandboxRunner, ScriptedChatModel, ai

#: Минимальный набор ключей RunState для проверки «ключи обновления ⊆ поля».
RUNSTATE_FIELDS: frozenset[str] = frozenset(get_type_hints(RunState))


# ---------------------------------------------------------------------------
# Хелперы: план, состояние, реестр, инструменты-шпионы
# ---------------------------------------------------------------------------


def _plan_payload(
    *,
    action_type: str = "normal_execution",
    risk_class: str = "local_write",
    expected_artifacts: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "goal": "собрать скрипт",
        "constraints": [],
        "steps": [{"action": "написать main.py", "expected_result": "файл создан"}],
        "acceptance_criteria": ["скрипт запускается"],
        "expected_artifacts": ["main.py"] if expected_artifacts is None else expected_artifacts,
        "suggested_tools": ["write_file"],
        "risk": {"action_type": action_type, "risk_class": risk_class, "reason": "локально"},
    }


def _plan(**kwargs: Any) -> ManagerPlan:
    return ManagerPlan.model_validate(_plan_payload(**kwargs))


def _plan_json(**kwargs: Any) -> str:
    return json.dumps(_plan_payload(**kwargs), ensure_ascii=False)


def _state(**over: object) -> RunState:
    state: dict[str, object] = dict(initial_state("task", human_review_enabled=False))
    state.update(over)
    return state  # type: ignore[return-value]


def _apply(current: list[str], delta: list[str]) -> list[str]:
    """Редьюсер operator.add (проверка «копятся»)."""
    merged: list[str] = operator.add(current, delta)
    return merged


class RecordingTool(BaseTool):
    """Инструмент-шпион: пишет аргументы вызовов в ``calls``, умеет падать."""

    name: str = "recording"
    description: str = "recording tool for node tests"
    calls: list[dict[str, Any]] = []
    output: str = "ok"
    fail_with: BaseException | None = None

    def _run(self, **kwargs: Any) -> str:
        self.calls.append(dict(kwargs))
        if self.fail_with is not None:
            raise self.fail_with
        return self.output


def _registry(*specs: tuple[str, str, BaseTool]) -> ToolRegistry:
    """Реестр из троек (имя, risk_class, инструмент)."""
    registry = ToolRegistry()
    for name, risk_class, tool in specs:
        registry.add(
            ToolSpec(
                name=name,
                description=tool.description,
                risk_class=risk_class,  # type: ignore[arg-type]
                requires_network=False,
                tool=tool,
            )
        )
    return registry


def _tool_call(name: str, args: dict[str, Any], call_id: str = "c1") -> dict[str, Any]:
    return {"name": name, "args": args, "id": call_id}


def _ai_with_calls(*calls: dict[str, Any]) -> AIMessage:
    return ai("", tool_calls=list(calls))


def _manager(model: ScriptedChatModel) -> ManagerAgent:
    return ManagerAgent(model)


def _worker(model: ScriptedChatModel) -> WorkerAgent:
    return WorkerAgent(model, [])


# ---------------------------------------------------------------------------
# Общий тест: ключи обновления ⊆ поля RunState (все узлы)
# ---------------------------------------------------------------------------


def _sample_updates(tmp_path: Path) -> dict[str, dict[str, Any]]:
    """По одному характерному обновлению каждого узла."""
    plan = _plan()

    plan_model = ScriptedChatModel(scripted=[_plan_json()])
    plan_node = nd.make_manager_plan_node(_manager(plan_model))
    plan_update = plan_node(_state(task_description="t"))

    worker_model = ScriptedChatModel(scripted=[ai("готово")])
    worker = nd.make_worker_node(_worker(worker_model))
    worker_update = worker(_state(manager_plan=plan))

    spy = RecordingTool()
    tools = nd.make_tools_node(_registry(("recording", "read_only", spy)))
    tools_update = tools(_state(critical_action_type="normal_execution").copy())

    static = nd.make_static_check_node(tmp_path, 8)
    static_update = static(_state(manager_plan=plan))

    runner = FakeSandboxRunner(result=SandboxResult(ok=True, exit_code=0, stdout="", stderr=""))
    sandbox = nd.make_sandbox_node(runner, tmp_path, 30)
    sandbox_update = sandbox(_state(manager_plan=plan))

    review_model = ScriptedChatModel(
        scripted=[json.dumps({"approved": True, "summary": "ok", "issues": []})]
    )
    finalize = nd.make_finalize_node(_manager(review_model), True)
    finalize_update = finalize(_state(manager_plan=plan))

    return {
        "manager_plan_node": plan_update,
        "human_review_node": nd.human_review(_state()),
        "worker_node": worker_update,
        "tools_node": tools_update,
        "static_check_node": static_update,
        "sandbox_node": sandbox_update,
        "rework_node": nd.rework(_state()),
        "finalize_node": finalize_update,
        "reject_node": nd.reject(_state(manager_plan=plan)),
    }


@pytest.fixture
def sample_updates(tmp_path: Path) -> dict[str, dict[str, Any]]:
    return _sample_updates(tmp_path)


_ALL_NODES = [
    "human_review_node",
    "manager_plan_node",
    "worker_node",
    "tools_node",
    "static_check_node",
    "sandbox_node",
    "rework_node",
    "finalize_node",
    "reject_node",
]


@pytest.mark.parametrize("node_name", _ALL_NODES)
def test_update_keys_are_runstate_fields(
    node_name: str, sample_updates: dict[str, dict[str, Any]]
) -> None:
    """Обновление любого узла содержит только поля RunState (частичное)."""
    update = sample_updates[node_name]
    assert isinstance(update, dict)
    extra = set(update) - RUNSTATE_FIELDS
    assert not extra, f"{node_name}: неизвестные поля RunState: {sorted(extra)}"


@pytest.mark.parametrize("node_name", _ALL_NODES)
def test_update_values_have_declared_types(
    node_name: str, sample_updates: dict[str, dict[str, Any]]
) -> None:
    """Типы значений обновления соответствуют объявленным в RunState."""
    update = sample_updates[node_name]
    if "budget" in update:
        assert isinstance(update["budget"], BudgetCounters)
    if "messages" in update:
        allowed_types = (AIMessage, HumanMessage, SystemMessage, RemoveMessage)
        assert all(isinstance(m, allowed_types) for m in update["messages"])
    if "errors" in update:
        assert isinstance(update["errors"], list)
        assert all(isinstance(e, str) for e in update["errors"])
    if "warnings" in update:
        assert isinstance(update["warnings"], list)
        assert all(isinstance(w, str) for w in update["warnings"])
    if "status" in update:
        assert update["status"] in get_type_hints(RunState)["status"].__args__
    if "artifacts" in update:
        assert all(isinstance(a, Artifact) for a in update["artifacts"])
    if "tool_messages" in update:
        assert all(isinstance(e, ToolLogEntry) for e in update["tool_messages"])


def test_nodes_module_has_no_duplicated_node_name_literals() -> None:
    """Имена узлов берутся из routes.py, а не дублируются строками в nodes.py.

    Проверка по AST (ast.Constant): в исходнике nodes.py не должно быть
    строковых литералов с именами узлов (иначе имя поменяли бы в двух местах
    и они разъехались бы молча).
    """
    source_path = Path(nd.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    banned = {
        "manager_plan_node",
        "worker_node",
        "tools_node",
        "human_review_node",
        "static_check_node",
        "sandbox_node",
        "finalize_node",
        "reject_node",
        "rework_node",
    }
    found = sorted(
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in banned
    )
    assert not found, f"nodes.py дублирует имена узлов литералами: {found}"
    # Имена определены в routes.py — единственном источнике для build_graph.
    assert {
        routes.manager_plan_node,
        routes.worker_node,
        routes.tools_node,
        routes.human_review_node,
        routes.static_check_node,
        routes.sandbox_node,
        routes.finalize_node,
        routes.reject_node,
        routes.rework_node,
    } == banned


# ---------------------------------------------------------------------------
# manager_plan_node
# ---------------------------------------------------------------------------


def test_manager_plan_normal_plan_allowed_no_review() -> None:
    model = ScriptedChatModel(scripted=[_plan_json()])
    update = nd.make_manager_plan_node(_manager(model))(_state(task_description="t"))

    plan = update["manager_plan"]
    assert isinstance(plan, ManagerPlan)
    assert update["action_allowed"] is True
    assert update["review_required"] is False
    assert update["status"] == "executing"
    assert update["critical_action_type"] == "normal_execution"
    assert isinstance(update["budget"], BudgetCounters)
    assert update["budget"].manager_calls == 1
    assert model.calls == 1
    assert "errors" not in update


@pytest.mark.parametrize(
    ("action_type", "risk_class"),
    [("paid_action_review", "paid"), ("external_service_review", "external_write")],
)
def test_manager_plan_restricted_denied_without_review(action_type: str, risk_class: str) -> None:
    """paid/external_write при human_review_enabled=False -> action_allowed False."""
    model = ScriptedChatModel(scripted=[_plan_json(action_type=action_type, risk_class=risk_class)])
    state = _state(task_description="t", human_review_enabled=False)
    update = nd.make_manager_plan_node(_manager(model))(state)

    assert update["action_allowed"] is False
    assert update["review_required"] is False
    assert update["policy_reason"]


@pytest.mark.parametrize(
    ("action_type", "risk_class"),
    [("paid_action_review", "paid"), ("external_service_review", "external_write")],
)
def test_manager_plan_restricted_review_enabled(action_type: str, risk_class: str) -> None:
    """Те же риски при включённом review: allowed True + review_required True."""
    model = ScriptedChatModel(scripted=[_plan_json(action_type=action_type, risk_class=risk_class)])
    state = _state(task_description="t", human_review_enabled=True)
    update = nd.make_manager_plan_node(_manager(model))(state)

    assert update["action_allowed"] is True
    assert update["review_required"] is True
    assert update["status"] == "awaiting_review"


def test_manager_plan_failure_sets_manual_review() -> None:
    """Отказ менеджера (исключение): plan None, needs_manual_review, причина в errors."""
    model = ScriptedChatModel(scripted=[RuntimeError("api down")])
    update = nd.make_manager_plan_node(_manager(model))(_state(task_description="t"))

    assert update["manager_plan"] is None
    assert update["status"] == "needs_manual_review"
    assert len(update["errors"]) == 1
    assert "RuntimeError" in update["errors"][0]
    assert update["budget"].manager_calls == 1
    assert model.calls == 1


def test_manager_plan_repair_counts_two_calls() -> None:
    """Один repair: budget.manager_calls == 2, план валиден."""
    model = ScriptedChatModel(scripted=["не JSON", _plan_json()])
    update = nd.make_manager_plan_node(_manager(model))(_state(task_description="t"))

    assert isinstance(update["manager_plan"], ManagerPlan)
    assert update["budget"].manager_calls == 2
    assert model.calls == 2


def test_manager_plan_usage_tokens_forwarded() -> None:
    """Токены из usage_metadata попадают в дельту бюджета."""
    model = ScriptedChatModel(scripted=[ai(_plan_json(), input_tokens=11, output_tokens=7)])
    update = nd.make_manager_plan_node(_manager(model))(_state(task_description="t"))

    assert update["budget"].input_tokens == 11
    assert update["budget"].output_tokens == 7


# ---------------------------------------------------------------------------
# human_review_node
# ---------------------------------------------------------------------------


def test_human_review_is_pass_through() -> None:
    assert nd.human_review(_state()) == {}


# ---------------------------------------------------------------------------
# worker_node
# ---------------------------------------------------------------------------


def test_worker_execute_branch_messages() -> None:
    """Пустые messages + revision_count == 0 -> execute-промпт (system + task)."""
    model = ScriptedChatModel(scripted=[ai("готово")])
    plan = _plan()
    update = nd.make_worker_node(_worker(model))(_state(manager_plan=plan))

    sent = model.call_log[0]
    assert isinstance(sent[0], SystemMessage)
    assert sent[0].content == prompts.WORKER_SYSTEM_PROMPT
    assert isinstance(sent[1], HumanMessage)
    assert plan.goal in str(sent[1].content)
    assert update["worker_output"] == "готово"
    assert update["status"] == "executing"
    assert update["budget"].worker_calls == 1
    assert "human_feedback" not in update


def test_worker_rework_branch_messages_and_feedback_reset() -> None:
    """Пустые messages + revision_count > 0 -> rework-промпт; feedback обнулён."""
    model = ScriptedChatModel(scripted=[ai("исправил")])
    plan = _plan()
    state = _state(
        manager_plan=plan,
        revision_count=1,
        errors=["main.py:1: SyntaxError: bad"],
        worker_output="ПРЕДЫДУЩИЙ-ВЫВОД",
        human_feedback="ФИДБЕК-ЧЕЛОВЕКА",
    )
    update = nd.make_worker_node(_worker(model))(state)

    sent_text = str(model.call_log[0][1].content)
    assert "main.py:1: SyntaxError: bad" in sent_text
    assert "ПРЕДЫДУЩИЙ-ВЫВОД" in sent_text
    assert "ФИДБЕК-ЧЕЛОВЕКА" in sent_text
    assert update["human_feedback"] is None
    assert update["worker_output"] == "исправил"


def test_worker_continue_branch_uses_history() -> None:
    """Непустые messages -> продолжение tool-цикла: история уходит в модель."""
    model = ScriptedChatModel(scripted=[ai("итог")])
    history = [
        HumanMessage(content="prompt"),
        _ai_with_calls(_tool_call("read_file", {"path": "a.py"})),
    ]
    state = _state(manager_plan=_plan(), messages=history)
    update = nd.make_worker_node(_worker(model))(state)

    assert len(model.call_log[0]) == 2
    # Только новые сообщения: обновление содержит РОВНО один ответ AI,
    # старой истории (по id) в нём нет.
    assert len(update["messages"]) == 1
    history_ids = {m.id for m in history}
    assert update["messages"][0].id not in history_ids
    assert "human_feedback" not in update


def test_worker_tool_calls_not_parsed() -> None:
    """Ответ с tool_calls: parse_worker_reply не вызывается, worker_output не растёт."""
    calls = [_tool_call("read_file", {"path": "a.py"})]
    model = ScriptedChatModel(scripted=[ai("", tool_calls=calls)])
    state = _state(manager_plan=_plan(), worker_output="СТАРЫЙ")
    update = nd.make_worker_node(_worker(model))(state)

    assert update["status"] == "executing"
    assert "worker_output" not in update
    assert "errors" not in update
    sent_calls = update["messages"][-1].tool_calls
    assert [(c["name"], c["args"], c["id"]) for c in sent_calls] == [
        ("read_file", {"path": "a.py"}, "c1")
    ]


def test_worker_blocked_sets_manual_review() -> None:
    model = ScriptedChatModel(scripted=[ai("BLOCKED: нет данных")])
    update = nd.make_worker_node(_worker(model))(_state(manager_plan=_plan()))

    assert update["status"] == "needs_manual_review"
    assert "нет данных" in update["errors"][0]


def test_worker_blocked_lookalike_warning() -> None:
    """'blocked:' в нижнем регистре — не блокировка, но warning."""
    model = ScriptedChatModel(scripted=[ai("blocked: не хочу")])
    update = nd.make_worker_node(_worker(model))(_state(manager_plan=_plan()))

    assert update["status"] == "executing"
    assert len(update["warnings"]) == 1
    assert "worker_output" in update
    assert "errors" not in update


def test_worker_model_failure_keeps_usage() -> None:
    """WorkerCallError -> needs_manual_review, дельта бюджета сохранена."""
    model = ScriptedChatModel(scripted=[RuntimeError("boom")])
    update = nd.make_worker_node(_worker(model))(_state(manager_plan=_plan()))

    assert update["status"] == "needs_manual_review"
    assert update["budget"].worker_calls == 1
    assert "RuntimeError" in update["errors"][0]


def test_worker_without_plan_is_manual_review() -> None:
    model = ScriptedChatModel(scripted=[])
    update = nd.make_worker_node(_worker(model))(_state(manager_plan=None))

    assert update["status"] == "needs_manual_review"
    assert model.calls == 0


# ---------------------------------------------------------------------------
# tools_node
# ---------------------------------------------------------------------------


def _tools_state(**over: object) -> RunState:
    """Состояние с action_type normal_execution по умолчанию."""
    base: dict[str, object] = {
        "critical_action_type": "normal_execution",
        "manager_plan": _plan(),
    }
    base.update(over)
    return _state(**base)


def test_tools_unknown_tool_refusal() -> None:
    registry = _registry(("known", "read_only", RecordingTool(name="known")))
    state = _tools_state(messages=[_ai_with_calls(_tool_call("ghost", {}))])
    update = nd.make_tools_node(registry)(state)

    [msg] = update["messages"]
    assert msg.status == "error"
    assert msg.tool_call_id == "c1"
    assert "unknown tool" in str(msg.content)
    assert update["budget"].tool_calls == 0


def test_tools_tool_exception_becomes_error_message() -> None:
    spy = RecordingTool(fail_with=RuntimeError("kaboom"))
    registry = _registry(("recording", "read_only", spy))
    state = _tools_state(messages=[_ai_with_calls(_tool_call("recording", {"x": 1}))])
    update = nd.make_tools_node(registry)(state)

    [msg] = update["messages"]
    assert msg.status == "error"
    assert "RuntimeError" in str(msg.content)
    assert "kaboom" in str(msg.content)
    assert spy.calls == [{"x": 1}]  # инструмент вызывался
    # Узел не упал и не записал артефакт.
    assert "artifacts" not in update


def test_policy_denies_before_execution() -> None:
    """Откат-проверка (1): deny при human_review_enabled=False, инструмент НЕ вызван."""
    spy = RecordingTool()
    registry = _registry(("recording", "external_write", spy))
    state = _tools_state(
        critical_action_type="external_service_review",
        human_review_enabled=False,
        messages=[_ai_with_calls(_tool_call("recording", {"a": 1}))],
    )
    update = nd.make_tools_node(registry)(state)

    assert spy.calls == [], "policy обязана проверяться ДО исполнения"
    [msg] = update["messages"]
    assert msg.status == "error"
    assert "policy denied" in str(msg.content)
    assert update["budget"].tool_calls == 0
    # Отказ тоже попадает в нормализованный лог (allowed=False).
    [entry] = update["tool_messages"]
    assert entry.allowed is False
    assert entry.tool_name == "recording"


def test_tools_review_required_without_approval_refused() -> None:
    spy = RecordingTool()
    registry = _registry(("recording", "paid", spy))
    state = _tools_state(
        critical_action_type="paid_action_review",
        human_review_enabled=True,
        review_approved=False,
        messages=[_ai_with_calls(_tool_call("recording", {}))],
    )
    update = nd.make_tools_node(registry)(state)

    assert spy.calls == []
    [msg] = update["messages"]
    assert msg.status == "error"
    assert "requires human approval" in str(msg.content)


def test_tools_review_required_with_approval_executes() -> None:
    spy = RecordingTool()
    registry = _registry(("recording", "paid", spy))
    state = _tools_state(
        critical_action_type="paid_action_review",
        human_review_enabled=True,
        review_approved=True,
        messages=[_ai_with_calls(_tool_call("recording", {"z": 2}))],
    )
    update = nd.make_tools_node(registry)(state)

    assert spy.calls == [{"z": 2}]
    [msg] = update["messages"]
    assert msg.status == "success"


def test_tools_executes_in_order() -> None:
    """Строгий порядок исполнения = порядок tool_calls."""
    first = RecordingTool(name="first")
    second = RecordingTool(name="second")
    registry = _registry(("first", "read_only", first), ("second", "read_only", second))
    state = _tools_state(
        messages=[
            _ai_with_calls(
                _tool_call("second", {"n": 2}, "c2"),
                _tool_call("first", {"n": 1}, "c1"),
            )
        ]
    )
    update = nd.make_tools_node(registry)(state)

    assert second.calls == [{"n": 2}]
    assert first.calls == [{"n": 1}]
    assert [m.tool_call_id for m in update["messages"]] == ["c2", "c1"]
    assert [m.tool_call_id for m in update["tool_messages"]] == ["c2", "c1"]


def test_tools_tool_iterations_increments_once_per_node_call() -> None:
    """(f): +1 за вызов узла, а не за каждый tool_call."""
    a = RecordingTool(name="a")
    b = RecordingTool(name="b")
    registry = _registry(("a", "read_only", a), ("b", "read_only", b))
    state = _tools_state(
        tool_iterations=3,
        messages=[_ai_with_calls(_tool_call("a", {}, "c1"), _tool_call("b", {}, "c2"))],
    )
    update = nd.make_tools_node(registry)(state)

    assert update["tool_iterations"] == 4
    assert update["budget"].tool_calls == 2


def test_tools_artifact_only_for_successful_write(tmp_path: Path) -> None:
    """Artifact — только за успешную запись файла; read-инструмент его не даёт."""
    write = WriteFileTool(work_dir=tmp_path)
    read = RecordingTool(name="read_stub")
    registry = _registry(("write_file", "local_write", write), ("read_stub", "read_only", read))
    state = _tools_state(
        messages=[
            _ai_with_calls(
                _tool_call("read_stub", {}, "c1"),
                _tool_call("write_file", {"path": "out/main.py", "content": "print(1)\n"}, "c2"),
            )
        ]
    )
    update = nd.make_tools_node(registry)(state)

    [artifact] = update["artifacts"]
    assert artifact.path == "out/main.py"
    assert artifact.action == "created"
    assert artifact.size_bytes == (tmp_path / "out" / "main.py").stat().st_size
    assert (tmp_path / "out" / "main.py").read_text(encoding="utf-8") == "print(1)\n"


def test_tools_artifact_modified_and_no_duplicates(tmp_path: Path) -> None:
    """Повторная запись -> action=modified, дублей путей в одном обновлении нет."""
    (tmp_path / "a.py").write_text("old", encoding="utf-8")
    write = WriteFileTool(work_dir=tmp_path)
    registry = _registry(("write_file", "local_write", write))
    state = _tools_state(
        messages=[
            _ai_with_calls(
                _tool_call("write_file", {"path": "a.py", "content": "new"}, "c1"),
                _tool_call("write_file", {"path": "a.py", "content": "newer"}, "c2"),
            )
        ]
    )
    update = nd.make_tools_node(registry)(state)

    [artifact] = update["artifacts"]
    assert artifact.action == "modified"
    # Дубль пути, уже известного из state, не добавляется повторно.
    assert artifact.path == "a.py"


def test_tools_known_path_gives_modified_artifact(tmp_path: Path) -> None:
    """Путь, уже известный из state, даёт ОДИН артефакт с action=modified.

    Повторная запись того же пути не должна ни дублировать запись в
    обновлении узла, ни создавать новый артефакт: сверка хешей берёт
    ПОСЛЕДНЮЮ запись на путь (`_latest_artifacts`).
    """
    write = WriteFileTool(work_dir=tmp_path)
    registry = _registry(("write_file", "local_write", write))
    known = Artifact(path="a.py", action="created", size_bytes=1)
    state = _tools_state(
        artifacts=[known],
        messages=[_ai_with_calls(_tool_call("write_file", {"path": "a.py", "content": "x"}, "c1"))],
    )
    update = nd.make_tools_node(registry)(state)

    [artifact] = update["artifacts"]
    assert artifact.action == "modified"
    assert artifact.sha256 is not None
    # Хеш соответствует фактическому содержимому файла (перезаписан).
    assert artifact.sha256 == hashlib.sha256(b"x").hexdigest()


def test_two_tools_calls_same_path_second_is_modified(tmp_path: Path) -> None:
    """Два вызова tools_node подряд по ОДНОМУ пути (ЭТАП 10.2).

    Артефакт первого вызова попадает в state (так его видит второй узел),
    поэтому второй вызов обязан дать action="modified" и НОВЫЙ хеш, а не
    второй action="created" (это была бы потеря информации о перезаписи).
    """
    write = WriteFileTool(work_dir=tmp_path)
    registry = _registry(("write_file", "local_write", write))
    node = nd.make_tools_node(registry)

    first_state = _tools_state(
        messages=[_ai_with_calls(_tool_call("write_file", {"path": "a.py", "content": "1"}, "c1"))]
    )
    first_update = node(first_state)
    [first_artifact] = first_update["artifacts"]
    assert first_artifact.action == "created"

    second_state = _tools_state(
        artifacts=list(first_update["artifacts"]),
        messages=[_ai_with_calls(_tool_call("write_file", {"path": "a.py", "content": "2"}, "c2"))],
    )
    second_update = node(second_state)

    [second_artifact] = second_update["artifacts"]
    assert second_artifact.action == "modified"
    assert second_artifact.sha256 == hashlib.sha256(b"2").hexdigest()
    assert second_artifact.sha256 != first_artifact.sha256


# ---------------------------------------------------------------------------
# ЭТАП 10.1: sha256 артефактов
# ---------------------------------------------------------------------------


def test_tools_artifact_carries_sha256(tmp_path: Path) -> None:
    """Artifact получает sha256 из ответа WriteFileTool (10.1)."""
    write = WriteFileTool(work_dir=tmp_path)
    registry = _registry(("write_file", "local_write", write))
    state = _tools_state(
        messages=[
            _ai_with_calls(
                _tool_call("write_file", {"path": "m.py", "content": "print(1)\n"}, "c1")
            )
        ]
    )
    update = nd.make_tools_node(registry)(state)

    [artifact] = update["artifacts"]
    assert artifact.sha256 == hashlib.sha256(b"print(1)\n").hexdigest()


def test_static_hash_mismatch_goes_to_errors(tmp_path: Path) -> None:
    """Несовпадение хеша -> errors с текстом формата 10.1 (rework по маршруту)."""
    (tmp_path / "main.py").write_text("print(1)\n", encoding="utf-8")
    good = hashlib.sha256(b"print(1)\n").hexdigest()
    state = _state(
        manager_plan=_plan(),
        artifacts=[Artifact(path="main.py", action="created", size_bytes=9, sha256=good)],
    )
    # Файл перезаписан ПОСЛЕ записи артефакта: содержимое уже не то.
    (tmp_path / "main.py").write_text("print(2)\n", encoding="utf-8")
    update = nd.make_static_check_node(tmp_path, 8)(state)

    assert any("content hash mismatch" in e for e in update["errors"])
    assert "recorded" in update["errors"][0] and "actual" in update["errors"][0]
    [check] = update["test_results"]
    assert check.passed is False


def test_static_matching_hash_is_clean(tmp_path: Path) -> None:
    """Хеш совпадает -> ошибок нет (артефакт не отбрасывается зря)."""
    content = "print(1)\n"
    # write_bytes, а не write_text: write_text на Windows переводит \n ->
    # \r\n, и содержимое файла перестало бы совпадать с хешем.
    (tmp_path / "main.py").write_bytes(content.encode())
    state = _state(
        manager_plan=_plan(),
        artifacts=[
            Artifact(
                path="main.py",
                action="created",
                size_bytes=len(content),
                sha256=hashlib.sha256(content.encode()).hexdigest(),
            )
        ],
    )
    update = nd.make_static_check_node(tmp_path, 8)(state)

    assert update["errors"] == []
    assert update["warnings"] == []


@pytest.mark.parametrize("expected", [["main.py"], []])
def test_static_artifact_without_hash_warns_not_errors(tmp_path: Path, expected: list[str]) -> None:
    """Артефакт без записанного хеша -> warning (не ошибка): проверять нечем.

    Параметризация по `expected_artifacts` плана (ЭТАП 10.2: сюда влито
    покрытие удалённого дубля `test_static_artifact_without_hash_warns_
    via_mismatch_helper`): warning одинаков и когда путь есть в ожиданиях
    плана, и когда ожиданий нет.
    """
    (tmp_path / "main.py").write_text("print(1)\n", encoding="utf-8")
    state = _state(
        manager_plan=_plan(expected_artifacts=expected),
        artifacts=[Artifact(path="main.py", action="created", size_bytes=9)],
    )
    update = nd.make_static_check_node(tmp_path, 8)(state)

    assert update["errors"] == []
    assert any("no recorded sha256" in w for w in update["warnings"])


def test_sandbox_hash_mismatch_skips_run(tmp_path: Path) -> None:
    """mismatch хеша в sandbox: runner.run НЕ вызывается, passed=False,
    статус needs_manual_review (решение 5 этапа 10.1)."""
    (tmp_path / "main.py").write_text("print(1)\n", encoding="utf-8")
    state = _state(
        manager_plan=_plan(),
        artifacts=[
            Artifact(
                path="main.py",
                action="created",
                size_bytes=9,
                sha256=hashlib.sha256(b"other-bytes").hexdigest(),
            )
        ],
    )
    runner = FakeSandboxRunner(result=SandboxResult(ok=True, exit_code=0, stdout="", stderr=""))
    update = nd.make_sandbox_node(runner, tmp_path, 30)(state)

    assert runner.calls == [], "запуск с подменённым файлом запрещён"
    assert update["status"] == "needs_manual_review"
    [check] = update["test_results"]
    assert check.kind == "sandbox"
    assert check.passed is False
    assert "content hash mismatch" in check.details


def test_sandbox_mismatch_returns_only_new_warnings(tmp_path: Path) -> None:
    """Ветка mismatch возвращает ТОЛЬКО новые warnings (ЭТАП 10.2).

    Раньше в update клалась КОПИЯ state['warnings'], а редьюсер — operator.add:
    после применения каждый уже существовавший warning задвоился бы.
    """
    (tmp_path / "main.py").write_text("print(1)\n", encoding="utf-8")
    old_warning = "tool iteration cap reached; forced static check"
    state = _state(
        manager_plan=_plan(),
        warnings=[old_warning],
        artifacts=[
            Artifact(
                path="main.py",
                action="created",
                size_bytes=9,
                sha256=hashlib.sha256(b"other-bytes").hexdigest(),
            )
        ],
    )
    runner = FakeSandboxRunner(result=SandboxResult(ok=True, exit_code=0, stdout="", stderr=""))
    update = nd.make_sandbox_node(runner, tmp_path, 30)(state)

    assert old_warning not in update["warnings"], "старые warnings в update попасть не должны"
    merged = operator.add(list(state["warnings"]), update["warnings"])
    assert merged.count(old_warning) == 1, f"после operator.add дублей быть не должно: {merged}"


def test_sandbox_matching_hash_runs_normally(tmp_path: Path) -> None:
    """Хеш совпадает -> runner.run вызывается как раньше (regression guard)."""
    content = "print(1)\n"
    (tmp_path / "main.py").write_bytes(content.encode())
    state = _state(
        manager_plan=_plan(),
        artifacts=[
            Artifact(
                path="main.py",
                action="created",
                size_bytes=len(content),
                sha256=hashlib.sha256(content.encode()).hexdigest(),
            )
        ],
    )
    runner = FakeSandboxRunner(result=SandboxResult(ok=True, exit_code=0, stdout="1", stderr=""))
    update = nd.make_sandbox_node(runner, tmp_path, 30)(state)

    assert len(runner.calls) == 1
    assert update["errors"] == []
    [check] = update["test_results"]
    assert check.passed is True


def test_static_missing_file_with_recorded_hash_is_mismatch(tmp_path: Path) -> None:
    """Файл исчез (или symlink/выход) -> проверка невозможна = mismatch (fail closed)."""
    state = _state(
        manager_plan=_plan(),
        artifacts=[
            Artifact(
                path="main.py",
                action="created",
                size_bytes=9,
                sha256=hashlib.sha256(b"print(1)\n").hexdigest(),
            )
        ],
    )
    update = nd.make_static_check_node(tmp_path, 8)(state)

    assert any("content hash mismatch" in e for e in update["errors"])
    # У этого пути expected-артефакт; «file not found» даёт основной шаг
    # (1) проверки, а расхождение хеша — второй (поищем среди всех ошибок).
    assert any("actual none" in e for e in update["errors"] if "hash mismatch" in e)


class _NoHashWriteTool(WriteFileTool):
    """WriteFileTool, который НЕ возвращает sha256 (имитация старого инструмента)."""

    def _run(self, path: str, content: str) -> str:  # noqa: D102
        result = super()._run(path, content)
        data = json.loads(result)
        data.pop("sha256", None)
        return json.dumps(data, ensure_ascii=False)


def test_tools_missing_hash_from_tool_is_not_silent(tmp_path: Path) -> None:
    """Инструмент не вернул хеш: ОДИН ToolMessage на вызов, а предупреждение
    о целостности даёт static_check (ЭТАП 10.2).

    До 10.2 узел добавлял ВТОРОЙ ToolMessage с тем же tool_call_id — это
    ломает контракт langchain (один ответ на один вызов) и дублирует
    предупреждение. Теперь единственный источник — warning static_check.
    """
    write = _NoHashWriteTool(work_dir=tmp_path)
    registry = _registry(("write_file", "local_write", write))
    state = _tools_state(
        messages=[_ai_with_calls(_tool_call("write_file", {"path": "m.py", "content": "x"}))]
    )
    update = nd.make_tools_node(registry)(state)

    [artifact] = update["artifacts"]
    assert artifact.sha256 is None, "хеша нет — поле остаётся None"
    # РОВНО ОДИН ToolMessage на каждый tool_call_id (не два).
    call_ids = [m.tool_call_id for m in update["messages"]]
    assert call_ids == ["c1"], f"ожидался один ответ на вызов, получено {call_ids}"

    # Целостность не проверена — об этом сообщает static_check, а не tools_node.
    static_state = _state(
        manager_plan=_plan(expected_artifacts=["m.py"]),
        artifacts=list(update["artifacts"]),
    )
    static_update = nd.make_static_check_node(tmp_path, 8)(static_state)
    assert static_update["errors"] == []
    assert any("no recorded sha256" in w for w in static_update["warnings"])


def test_tools_output_truncated() -> None:
    long_output = "a" * (nd.TOOL_OUTPUT_LIMIT + 500)
    spy = RecordingTool(output=long_output)
    registry = _registry(("recording", "read_only", spy))
    state = _tools_state(messages=[_ai_with_calls(_tool_call("recording", {}))])
    update = nd.make_tools_node(registry)(state)

    content = str(update["messages"][0].content)
    assert content.endswith(nd.TOOL_OUTPUT_TRUNCATION_MARKER)
    assert len(content) == nd.TOOL_OUTPUT_LIMIT
    assert nd.TOOL_OUTPUT_TRUNCATION_MARKER == "[truncated]"


def test_tools_short_output_not_truncated() -> None:
    spy = RecordingTool(output="short")
    registry = _registry(("recording", "read_only", spy))
    state = _tools_state(messages=[_ai_with_calls(_tool_call("recording", {}))])
    update = nd.make_tools_node(registry)(state)

    assert str(update["messages"][0].content) == "short"


def test_tools_noop_without_tool_calls() -> None:
    registry = _registry(("recording", "read_only", RecordingTool()))
    state = _tools_state(messages=[ai("просто текст")])
    update = nd.make_tools_node(registry)(state)

    assert set(update) == {"warnings"}
    assert len(update["warnings"]) == 1


def test_tools_noop_without_messages() -> None:
    registry = _registry(("recording", "read_only", RecordingTool()))
    update = nd.make_tools_node(registry)(_tools_state())

    assert set(update) == {"warnings"}


def test_tools_refusal_without_action_type() -> None:
    """Нет risk assessment в state -> fail closed (инструмент не вызван)."""
    spy = RecordingTool()
    registry = _registry(("recording", "read_only", spy))
    state = _state(messages=[_ai_with_calls(_tool_call("recording", {}))])
    update = nd.make_tools_node(registry)(state)

    assert spy.calls == []
    assert update["messages"][0].status == "error"


# ---------------------------------------------------------------------------
# static_check_node
# ---------------------------------------------------------------------------


def test_static_errors_are_replaced(tmp_path: Path) -> None:
    """Откат-проверка (2): errors ЗАМЕНЯЮТСЯ (пустой результат очищает)."""
    (tmp_path / "main.py").write_text("print(1)\n", encoding="utf-8")
    plan = _plan()
    node = nd.make_static_check_node(tmp_path, 8)

    bad_state = _state(
        manager_plan=plan,
        artifacts=[Artifact(path="main.py", action="created", size_bytes=8)],
        errors=["старая ошибка"],
    )
    (tmp_path / "main.py").write_text("import socket\n", encoding="utf-8")
    first = node(bad_state)
    assert first["errors"], "ожидалась ошибка forbidden import"
    assert "старая ошибка" not in first["errors"]

    (tmp_path / "main.py").write_text("print(1)\n", encoding="utf-8")
    second = node(bad_state)
    assert second["errors"] == []


def test_static_no_python_script_error(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")
    plan = _plan(expected_artifacts=["notes.txt"])
    state = _state(manager_plan=plan)
    update = nd.make_static_check_node(tmp_path, 8)(state)

    assert update["errors"] == [nd.NO_PYTHON_SCRIPT_ERROR]


def test_static_uppercase_py_is_python(tmp_path: Path) -> None:
    (tmp_path / "MAIN.PY").write_text("print(1)\n", encoding="utf-8")
    plan = _plan(expected_artifacts=["MAIN.PY"])
    update = nd.make_static_check_node(tmp_path, 8)(_state(manager_plan=plan))

    assert update["errors"] == []


def test_static_success_no_errors(tmp_path: Path) -> None:
    (tmp_path / "main.py").write_text("print(1)\n", encoding="utf-8")
    plan = _plan()
    update = nd.make_static_check_node(tmp_path, 8)(_state(manager_plan=plan))

    assert update["errors"] == []
    # warnings возвращается ВСЕГДА (пустой список — чисто) — его складывает
    # _static_check_warnings: tool-cap и/или выключенная песочница.
    assert update["warnings"] == []


def test_static_tool_cap_warning_accumulates(tmp_path: Path) -> None:
    """warnings КОПЯТСЯ (operator.add), а не заменяются."""
    (tmp_path / "main.py").write_text("print(1)\n", encoding="utf-8")
    plan = _plan()
    state = _state(
        manager_plan=plan,
        messages=[_ai_with_calls(_tool_call("read_file", {"path": "main.py"}))],
        tool_iterations=8,
        warnings=["предыдущее предупреждение"],
    )
    update = nd.make_static_check_node(tmp_path, 8)(state)

    # ЭТАП 10.1: узел возвращает ЧАСТИЧНОЕ обновление warnings — только
    # новые (уже существующие из state не дублируются); после применения
    # редьюсера operator.add прежнее предупреждение остаётся на месте.
    assert update["warnings"] == [nd.TOOL_CAP_WARNING]
    merged = _apply(list(state["warnings"]), update["warnings"])
    assert merged == ["предыдущее предупреждение", nd.TOOL_CAP_WARNING]


def test_static_check_sandbox_disabled_warning(tmp_path: Path) -> None:
    """Статическая проверка при sandbox=false оставляет честное предупреждение."""
    (tmp_path / "main.py").write_text("print(1)\n", encoding="utf-8")
    update = nd.make_static_check_node(tmp_path, 4, sandbox_enabled=False)(
        _state(manager_plan=_plan())
    )

    assert update["errors"] == []
    assert update["warnings"] == [nd.SANDBOX_DISABLED_WARNING]


# ---------------------------------------------------------------------------
# sandbox_node
# ---------------------------------------------------------------------------


def _sandbox_state(**over: object) -> RunState:
    base: dict[str, object] = {"manager_plan": _plan()}
    base.update(over)
    return _state(**base)


class _StubPlan:
    """Минимальный «план» для защитных веток (не ManagerPlan: пути невалидны).

    RunState — TypedDict, поэтому в рантайме в поле может оказаться объект
    из чекпоинта с иными правилами; узел обязан не упасть.
    """

    def __init__(self, **fields: object) -> None:
        self.expected_artifacts: list[str] = []
        for key, value in fields.items():
            setattr(self, key, value)


def test_sandbox_ok_clears_errors(tmp_path: Path) -> None:
    (tmp_path / "main.py").write_text("print(1)\n", encoding="utf-8")
    runner = FakeSandboxRunner(result=SandboxResult(ok=True, exit_code=0, stdout="1", stderr=""))
    update = nd.make_sandbox_node(runner, tmp_path, 30)(_sandbox_state(errors=["old"]))

    assert update["errors"] == []
    [check] = update["test_results"]
    assert (check.name, check.kind, check.passed, check.attempt) == (
        "sandbox",
        "sandbox",
        True,
        1,
    )
    assert check.details == "ok"
    assert runner.calls[0]["entrypoint"] == "main.py"
    assert runner.calls[0]["timeout_seconds"] == 30
    assert runner.calls[0]["work_dir"] == tmp_path


def test_sandbox_failure_reports_exit_code(tmp_path: Path) -> None:
    runner = FakeSandboxRunner(
        result=SandboxResult(
            ok=False, exit_code=3, stdout="", stderr="Traceback: boom", timed_out=False
        )
    )
    update = nd.make_sandbox_node(runner, tmp_path, 30)(_sandbox_state())

    [line] = update["errors"]
    assert "exit_code=3" in line
    assert "timed_out=False" in line
    assert "Traceback: boom" in line
    assert len(runner.calls) == 1  # без перезапуска


def test_sandbox_timeout_reported(tmp_path: Path) -> None:
    runner = FakeSandboxRunner(
        result=SandboxResult(ok=False, exit_code=None, stdout="", stderr="", timed_out=True)
    )
    update = nd.make_sandbox_node(runner, tmp_path, 5)(_sandbox_state())

    [line] = update["errors"]
    assert "exit_code=None" in line
    assert "timed_out=True" in line


def test_sandbox_stderr_tail_truncated(tmp_path: Path) -> None:
    """Хвост stderr — не более STDERR_TAIL_LIMIT символов (берётся конец)."""
    stderr = "X" * 5000 + "ХВОСТ"
    runner = FakeSandboxRunner(
        result=SandboxResult(ok=False, exit_code=1, stdout="", stderr=stderr)
    )
    update = nd.make_sandbox_node(runner, tmp_path, 30)(_sandbox_state())

    [line] = update["errors"]
    assert "ХВОСТ" in line
    assert line.count("X") == nd.STDERR_TAIL_LIMIT - len("ХВОСТ")
    assert nd.STDERR_TAIL_LIMIT == 2000


def test_sandbox_unavailable_sets_manual_review(tmp_path: Path) -> None:
    runner = FakeSandboxRunner(error=SandboxUnavailableError("no docker"))
    update = nd.make_sandbox_node(runner, tmp_path, 30)(_sandbox_state())

    assert update["status"] == "needs_manual_review"
    assert "no docker" in update["errors"][0]


def test_sandbox_unexpected_exception_fail_closed(tmp_path: Path) -> None:
    """Любое иное исключение раннера -> needs_manual_review (fail closed)."""
    runner = FakeSandboxRunner(error=OSError("daemon gone"))
    update = nd.make_sandbox_node(runner, tmp_path, 30)(_sandbox_state())

    assert update["status"] == "needs_manual_review"
    assert "OSError" in update["errors"][0]


def test_sandbox_entrypoint_from_expected_artifacts(tmp_path: Path) -> None:
    """Приоритет: первый .py из plan.expected_artifacts."""
    plan = _plan(expected_artifacts=["data.csv", "run.py", "other.py"])
    runner = FakeSandboxRunner(result=SandboxResult(ok=True, exit_code=0, stdout="", stderr=""))
    state = _sandbox_state(
        manager_plan=plan,
        artifacts=[Artifact(path="zzz.py", action="created", size_bytes=1)],
    )
    nd.make_sandbox_node(runner, tmp_path, 30)(state)

    assert runner.calls[0]["entrypoint"] == "run.py"


def test_sandbox_entrypoint_from_artifacts_fallback(tmp_path: Path) -> None:
    """Fallback: первый .py из artifacts, если в плане .py нет."""
    plan = _plan(expected_artifacts=["data.csv"])
    runner = FakeSandboxRunner(result=SandboxResult(ok=True, exit_code=0, stdout="", stderr=""))
    state = _sandbox_state(
        manager_plan=plan,
        artifacts=[
            Artifact(path="notes.txt", action="created", size_bytes=1),
            Artifact(path="first.py", action="created", size_bytes=1),
            Artifact(path="second.py", action="created", size_bytes=1),
        ],
    )
    nd.make_sandbox_node(runner, tmp_path, 30)(state)

    assert runner.calls[0]["entrypoint"] == "first.py"


def test_sandbox_no_python_entrypoint(tmp_path: Path) -> None:
    plan = _plan(expected_artifacts=["data.csv"])
    runner = FakeSandboxRunner(result=SandboxResult(ok=True, exit_code=0, stdout="", stderr=""))
    update = nd.make_sandbox_node(runner, tmp_path, 30)(_sandbox_state(manager_plan=plan))

    assert update["errors"] == [nd.NO_PYTHON_SCRIPT_ERROR]
    assert runner.calls == []


def test_sandbox_invalid_entrypoint_path(tmp_path: Path) -> None:
    """ValueError от check_relative_path -> errors, раннер не вызывается.

    Штатный ManagerPlan/Artifact такую строку не пропустит (валидаторы
    state.py), поэтому берём защищённый путь из «чужого» состояния
    (например, чекпоинт другого версии) — ветка защитная, но достижимая.
    """
    fake_plan = _StubPlan(expected_artifacts=["../evil.py"])
    runner = FakeSandboxRunner(result=SandboxResult(ok=True, exit_code=0, stdout="", stderr=""))
    update = nd.make_sandbox_node(runner, tmp_path, 30)(_sandbox_state(manager_plan=fake_plan))

    assert "invalid path" in update["errors"][0]
    assert runner.calls == []


# ---------------------------------------------------------------------------
# rework_node
# ---------------------------------------------------------------------------


def test_rework_single_update() -> None:
    """Откат-проверка (4): ОДНО обновление — счётчики вместе + сброс messages."""
    state = _state(revision_count=2, tool_iterations=5, errors=["e"], worker_output="вывод")
    update = nd.rework(state)

    [msg] = update["messages"]
    assert isinstance(msg, RemoveMessage)
    assert update["revision_count"] == 3
    assert update["tool_iterations"] == 0
    assert update["status"] == "reworking"
    assert "errors" not in update
    assert "worker_output" not in update


def test_rework_messages_reset_applies_to_nonempty_history() -> None:
    history: list[Any] = [HumanMessage(content="a"), ai("b")]
    update = nd.rework(_state(messages=history, revision_count=1))

    assert add_messages(history, update["messages"]) == []


# ---------------------------------------------------------------------------
# finalize_node
# ---------------------------------------------------------------------------


def _verdict(approved: bool, issues: list[str] | None = None) -> str:
    payload: dict[str, Any] = {
        "approved": approved,
        "summary": "итог",
        "issues": issues if issues is not None else ([] if approved else ["плохо"]),
    }
    return json.dumps(payload, ensure_ascii=False)


def test_finalize_status_needs_manual_review_kept() -> None:
    """Строка 1 матрицы: status уже needs_manual_review -> оставить, review НЕ звать.

    Сценарий модели НЕПУСТОЙ: пустой сценарий бросает AssertionError до
    инкремента ``calls``, поэтому вызов модели оставался бы невидимым для
    проверки ``calls == 0`` (дыра, найденная откат-проверкой).

    ЭТАП 10.2: в state лежит ПРОВАЛЕННЫЙ sandbox CheckResult (mismatch хеша)
    и непустые errors — finalize не должен ни превратить статус в ``done``,
    ни вызвать final_review.
    """
    model = ScriptedChatModel(scripted=[_verdict(True)])
    update = nd.make_finalize_node(_manager(model), True)(
        _state(
            status="needs_manual_review",
            manager_plan=_plan(),
            errors=["main.py: content hash mismatch (recorded a, actual b)"],
            test_results=[
                CheckResult(name="sandbox", kind="sandbox", passed=False, attempt=1, details="bad")
            ],
        )
    )

    assert update == {}
    assert update.get("status") != "done", "needs_manual_review не должен стать done"
    assert model.calls == 0, "final_review не должен вызываться"


def test_finalize_errors_no_final_review() -> None:
    """Откат-проверка (3): при непустых errors final_review НЕ вызывается.

    Непустой сценарий — чтобы вызов модели был виден в ``calls`` (см. выше).
    """
    model = ScriptedChatModel(scripted=[_verdict(True)])
    update = nd.make_finalize_node(_manager(model), True)(
        _state(manager_plan=_plan(), errors=["main.py:1: SyntaxError: bad"])
    )

    assert update["status"] == "needs_manual_review"
    assert update["warnings"]
    assert "budget" not in update
    assert model.calls == 0, "final_review не должен вызываться при errors"


def test_finalize_no_plan_manual_review() -> None:
    model = ScriptedChatModel(scripted=[])
    update = nd.make_finalize_node(_manager(model), True)(_state(manager_plan=None))

    assert update["status"] == "needs_manual_review"
    assert model.calls == 0


def test_finalize_review_disabled_skips_manager() -> None:
    """final_manager_review=False -> done без вызова менеджера + warning.

    Warning обязателен: ``done`` без вердикта не должен выглядеть как
    проверенный результат (экономия FINAL_MANAGER_REVIEW=false).
    """
    model = ScriptedChatModel(scripted=[_verdict(True)])
    update = nd.make_finalize_node(_manager(model), False)(_state(manager_plan=_plan()))

    assert update["status"] == "done"
    assert update["warnings"] == [nd.NO_FINAL_REVIEW_WARNING]
    assert model.calls == 0


def test_finalize_sandbox_disabled_is_not_done() -> None:
    """SANDBOX_ENABLED=false -> needs_manual_review без вызова менеджера.

    Скрипт НЕ запускался: ``done`` тут означал бы «проверено» без запуска.
    """
    model = ScriptedChatModel(scripted=[_verdict(True)])
    node = nd.make_finalize_node(_manager(model), True, sandbox_enabled=False)

    update = node(_state(manager_plan=_plan()))

    assert update["status"] == "needs_manual_review"
    assert update["warnings"] == [nd.SANDBOX_DISABLED_WARNING]
    assert model.calls == 0


def test_finalize_approved_done() -> None:
    model = ScriptedChatModel(scripted=[_verdict(True)])
    update = nd.make_finalize_node(_manager(model), True)(
        _state(manager_plan=_plan(), worker_output="сделано")
    )

    assert update["status"] == "done"
    assert isinstance(update["final_verdict"], ReviewVerdict)
    assert update["final_verdict"].approved is True
    assert update["budget"].manager_calls == 1
    # Менеджеру уходит компактный ReviewInput (не вся лента).
    sent_text = str(model.call_log[0][1].content)
    assert "сделано" in sent_text


def test_finalize_rejected_manual_review() -> None:
    model = ScriptedChatModel(scripted=[_verdict(False, ["не работает"])])
    update = nd.make_finalize_node(_manager(model), True)(_state(manager_plan=_plan()))

    assert update["status"] == "needs_manual_review"
    assert any("не работает" in w for w in update["warnings"])
    # Возврата Рабочему нет: узел не выставляет status=executing.
    assert update["status"] != "executing"


def test_finalize_manager_exception_manual_review() -> None:
    model = ScriptedChatModel(scripted=[RuntimeError("api down")])
    update = nd.make_finalize_node(_manager(model), True)(_state(manager_plan=_plan()))

    assert update["status"] == "needs_manual_review"
    assert any("RuntimeError" in w for w in update["warnings"])
    assert update["budget"].manager_calls == 1


def test_finalize_uses_latest_attempt_only() -> None:
    """ReviewInput.latest_check_results — только последняя попытка."""
    from app.state import CheckResult

    model = ScriptedChatModel(scripted=[_verdict(True)])
    results = [
        CheckResult(name="static", kind="static", passed=False, attempt=1, details="old"),
        CheckResult(name="static", kind="static", passed=True, attempt=2, details="new"),
    ]
    nd.make_finalize_node(_manager(model), True)(_state(manager_plan=_plan(), test_results=results))

    sent_text = str(model.call_log[0][1].content)
    assert "new" in sent_text
    assert '"old"' not in sent_text


# ---------------------------------------------------------------------------
# reject_node
# ---------------------------------------------------------------------------


def test_reject_uses_policy_reason() -> None:
    update = nd.reject(_state(manager_plan=_plan(), policy_reason="policy denied: paid"))

    assert update["status"] == "rejected"
    assert "paid" in update["errors"][0]


def test_reject_falls_back_to_plan_risk_reason() -> None:
    update = nd.reject(_state(manager_plan=_plan(), policy_reason=""))

    assert update["status"] == "rejected"
    assert "локально" in update["errors"][0]


def test_reject_without_plan_fail_closed() -> None:
    update = nd.reject(_state(manager_plan=None, policy_reason=""))

    assert update["status"] == "rejected"
    assert update["errors"]


# ---------------------------------------------------------------------------
# Реестр uses tool_calls последнего AIMessage; обрезка/логи проверены выше
# ---------------------------------------------------------------------------


def test_tools_reads_only_last_message() -> None:
    old = RecordingTool(name="old")
    new = RecordingTool(name="new")
    registry = _registry(("old", "read_only", old), ("new", "read_only", new))
    state = _tools_state(
        messages=[
            _ai_with_calls(_tool_call("old", {}, "c0")),
            ai("промежуточный текст"),
            _ai_with_calls(_tool_call("new", {}, "c1")),
        ]
    )
    nd.make_tools_node(registry)(state)

    assert old.calls == []
    assert new.calls == [{}]


class _ScriptedWrite(WriteFileTool):
    """WriteFileTool с заданным «ответом» (для защитных веток разбора результата).

    Позволяет проверить ветки узла, которые недостижимы с честным инструментом:
    ответ не-JSON / JSON без ``bytes`` / путь, отклонённый check_relative_path.
    """

    payload: str = "{}"

    def _run(self, path: str = "", content: str = "") -> str:
        return self.payload


@pytest.mark.parametrize(
    ("payload", "args"),
    [
        ("not json at all", {"path": "a.py", "content": "x"}),
        ("[1, 2]", {"path": "a.py", "content": "x"}),
        ('{"path": "a.py", "bytes": "3"}', {"path": "a.py", "content": "x"}),
        ('{"path": "../evil.py", "bytes": 3}', {"path": "../evil.py", "content": "x"}),
    ],
)
def test_tools_write_result_without_artifact(
    tmp_path: Path, payload: str, args: dict[str, Any]
) -> None:
    """Нет валидного размера/пути -> ToolMessage успешна, Artifact не создаётся."""
    tool = _ScriptedWrite(work_dir=tmp_path, payload=payload)
    registry = _registry(("write_file", "local_write", tool))
    state = _tools_state(messages=[_ai_with_calls(_tool_call("write_file", args, "c1"))])
    update = nd.make_tools_node(registry)(state)

    assert update["messages"][0].status == "success"
    assert "artifacts" not in update


def test_tools_write_args_without_path(tmp_path: Path) -> None:
    """args без строкового path: предварительная проверка не падает."""
    tool = _ScriptedWrite(work_dir=tmp_path, payload='{"bytes": 1}')
    registry = _registry(("write_file", "local_write", tool))
    state = _tools_state(
        messages=[_ai_with_calls(_tool_call("write_file", {"content": "x"}, "c1"))]
    )
    update = nd.make_tools_node(registry)(state)

    assert "artifacts" not in update
    assert update["messages"][0].status == "success"


# ---------------------------------------------------------------------------
# 2a) Сквозная связка «узел -> маршрут»: обновление применяется к initial_state
# ---------------------------------------------------------------------------


def _apply_update(state: RunState, update: dict[str, Any]) -> RunState:
    """Применяет частичное обновление узла к состоянию (с учётом редьюсеров).

    Нужно именно ПРИМЕНЕНИЕ, а не просмотр dict: route_after_plan читает
    поля, которых в обновлении может не быть.
    """
    merged: dict[str, Any] = dict(state)
    reducers: dict[str, Any] = {
        "messages": add_messages,
        "tool_messages": operator.add,
        "test_results": operator.add,
        "artifacts": operator.add,
        "warnings": operator.add,
    }
    for key, value in update.items():
        if key in reducers:
            merged[key] = reducers[key](merged.get(key, []), value)
        else:
            merged[key] = value
    return merged  # type: ignore[return-value]


@pytest.mark.parametrize(
    ("plan_kwargs", "human_review_enabled", "expected_route"),
    [
        # review_required=True (paid + review включён) -> пауза человека.
        ({"action_type": "paid_action_review", "risk_class": "paid"}, True, "human_review_node"),
        (
            {"action_type": "external_service_review", "risk_class": "external_write"},
            True,
            "human_review_node",
        ),
        # deny (paid + review выключен) -> отказ (приоритетнее review).
        ({"action_type": "paid_action_review", "risk_class": "paid"}, False, "reject_node"),
        # normal_execution -> сразу к Рабочему.
        ({"action_type": "normal_execution", "risk_class": "local_write"}, False, "worker_node"),
    ],
)
def test_manager_plan_status_and_route(
    plan_kwargs: dict[str, str], human_review_enabled: bool, expected_route: str
) -> None:
    """2a: status узла + route_after_plan на состоянии ПОСЛЕ применения."""
    model = ScriptedChatModel(scripted=[_plan_json(**plan_kwargs)])
    state = _state(task_description="t", human_review_enabled=human_review_enabled)
    update = nd.make_manager_plan_node(_manager(model))(state)

    applied = _apply_update(state, update)
    assert routes.route_after_plan(applied) == expected_route
    # Согласованность status с маршрутом (узел и роутер не противоречат).
    expected_status = {
        "human_review_node": "awaiting_review",
        "reject_node": "executing",
        "worker_node": "executing",
    }[expected_route]
    assert update["status"] == expected_status


# ---------------------------------------------------------------------------
# 2b) worker_node: feedback обнуляется в обновлении, но присутствует в промпте
# ---------------------------------------------------------------------------


def test_worker_rework_feedback_cleared_in_update_but_present_in_prompt() -> None:
    """2b: human_feedback в обновлении пуст, в промпте — есть (через call_log)."""
    model = ScriptedChatModel(scripted=[ai("исправил")])
    state = _state(
        manager_plan=_plan(),
        revision_count=1,
        errors=["e"],
        worker_output="вывод",
        human_feedback="ПРАВКА-ЧЕЛОВЕКА-987",
    )
    update = nd.make_worker_node(_worker(model))(state)

    assert update["human_feedback"] is None
    messages_sent = model.call_log[0]
    all_text = "".join(str(m.content) for m in messages_sent)
    assert "ПРАВКА-ЧЕЛОВЕКА-987" in all_text, "feedback обязан попасть в rework-промпт"
    assert "HUMAN_FEEDBACK" in all_text


def test_worker_execute_does_not_touch_feedback() -> None:
    """Контроль: в execute-ветке ключ human_feedback в обновлении отсутствует."""
    model = ScriptedChatModel(scripted=[ai("готово")])
    state = _state(manager_plan=_plan(), human_feedback="НЕ-ТРОГАТЬ")
    update = nd.make_worker_node(_worker(model))(state)

    assert "human_feedback" not in update


# ---------------------------------------------------------------------------
# 2c) tools_node: отказ + успешная запись в одном вызове узла
# ---------------------------------------------------------------------------


def test_tools_refusal_then_write_in_one_call(tmp_path: Path) -> None:
    """2c: порядок ToolMessage, Artifact только за второй вызов, +1 итерация."""
    spy = RecordingTool(name="denied")
    write = WriteFileTool(work_dir=tmp_path)
    registry = _registry(("denied", "external_write", spy), ("write_file", "local_write", write))
    state = _tools_state(
        critical_action_type="external_service_review",
        human_review_enabled=False,  # external_write -> deny
        tool_iterations=2,
        messages=[
            _ai_with_calls(
                _tool_call("denied", {"a": 1}, "c1"),
                _tool_call("write_file", {"path": "out.py", "content": "print(1)\n"}, "c2"),
            )
        ],
    )
    update = nd.make_tools_node(registry)(state)

    messages = update["messages"]
    assert [m.tool_call_id for m in messages] == ["c1", "c2"]
    assert messages[0].status == "error"
    assert "policy denied" in str(messages[0].content)
    assert messages[1].status == "success"
    assert spy.calls == [], "отказанный инструмент не должен вызываться"
    [artifact] = update["artifacts"]
    assert artifact.path == "out.py"
    assert artifact.action == "created"
    assert update["tool_iterations"] == 3  # +1 за вызов узла, не за tool_call
    assert update["budget"].tool_calls == 1  # один реальный вызов инструмента


# ---------------------------------------------------------------------------
# 2d) finalize_node: needs_manual_review на входе -> нет вызова и нет бюджета
# ---------------------------------------------------------------------------


def test_finalize_manual_review_no_call_no_budget() -> None:
    """2d: status needs_manual_review -> manager_calls не растёт, budget отсутствует."""
    model = ScriptedChatModel(scripted=[_verdict(True)])
    update = nd.make_finalize_node(_manager(model), True)(
        _state(status="needs_manual_review", manager_plan=_plan(), worker_output="x")
    )

    assert "budget" not in update
    assert model.calls == 0
    assert update == {}


# ---------------------------------------------------------------------------
# test_results: static_check_node / sandbox_node пишут CheckResult
# ---------------------------------------------------------------------------


def test_static_check_writes_check_result_pass(tmp_path: Path) -> None:
    """static: успех -> CheckResult(passed=True, attempt=revision_count+1)."""
    (tmp_path / "main.py").write_text("print(1)\n", encoding="utf-8")
    update = nd.make_static_check_node(tmp_path, 8)(_state(manager_plan=_plan()))

    [check] = update["test_results"]
    assert isinstance(check, CheckResult)
    assert (check.name, check.kind, check.passed, check.attempt) == (
        "static_check",
        "static",
        True,
        1,
    )
    assert check.details == "ok"


def test_static_check_writes_check_result_fail(tmp_path: Path) -> None:
    """static: ошибки -> passed=False, details = те же ошибки через '; '."""
    (tmp_path / "main.py").write_text("import socket\n", encoding="utf-8")
    state = _state(
        manager_plan=_plan(),
        artifacts=[Artifact(path="main.py", action="created", size_bytes=14)],
        revision_count=1,
    )
    update = nd.make_static_check_node(tmp_path, 8)(state)

    [check] = update["test_results"]
    assert check.passed is False
    assert check.attempt == 2
    assert check.details == "; ".join(update["errors"])
    assert "forbidden import 'socket'" in check.details


def test_static_check_attempt_grows_with_revision_count(tmp_path: Path) -> None:
    """Два вызова с разным revision_count дают attempt 1 и 2 (не растёт сам)."""
    (tmp_path / "main.py").write_text("print(1)\n", encoding="utf-8")
    node = nd.make_static_check_node(tmp_path, 8)
    first = node(_state(manager_plan=_plan(), revision_count=0))
    second = node(_state(manager_plan=_plan(), revision_count=1))

    assert first["test_results"][0].attempt == 1
    assert second["test_results"][0].attempt == 2


@pytest.mark.parametrize(
    ("ok", "exit_code", "timed_out", "stderr"),
    [
        (True, 0, False, ""),
        (False, 3, False, "Traceback: boom"),
        (False, None, True, ""),
    ],
)
def test_sandbox_writes_check_result(
    tmp_path: Path, ok: bool, exit_code: int | None, timed_out: bool, stderr: str
) -> None:
    """sandbox: ok/не ok/timed_out -> CheckResult с passed=<ok>, details из errors."""
    runner = FakeSandboxRunner(
        result=SandboxResult(
            ok=ok, exit_code=exit_code, stdout="", stderr=stderr, timed_out=timed_out
        )
    )
    update = nd.make_sandbox_node(runner, tmp_path, 30)(_sandbox_state())

    [check] = update["test_results"]
    assert isinstance(check, CheckResult)
    assert (check.name, check.kind) == ("sandbox", "sandbox")
    assert check.passed is ok
    assert check.attempt == 1
    expected_details = "; ".join(update["errors"]) if update["errors"] else "ok"
    assert check.details == expected_details


@pytest.mark.parametrize(
    ("error", "expect_status"),
    [
        (SandboxUnavailableError("no docker"), "needs_manual_review"),
        (OSError("daemon gone"), "needs_manual_review"),
    ],
)
def test_sandbox_writes_check_result_on_runner_failure(
    tmp_path: Path, error: BaseException, expect_status: str
) -> None:
    """sandbox: отказ/исключение раннера -> CheckResult(passed=False) в обновлении."""
    runner = FakeSandboxRunner(error=error)
    update = nd.make_sandbox_node(runner, tmp_path, 30)(_sandbox_state())

    assert update["status"] == expect_status
    [check] = update["test_results"]
    assert check.passed is False
    assert check.details == "; ".join(update["errors"])


def test_sandbox_attempt_uses_revision_count(tmp_path: Path) -> None:
    runner = FakeSandboxRunner(result=SandboxResult(ok=True, exit_code=0, stdout="", stderr=""))
    update = nd.make_sandbox_node(runner, tmp_path, 30)(_sandbox_state(revision_count=2))

    assert update["test_results"][0].attempt == 3


@pytest.mark.parametrize("scenario", ["no_python", "invalid_path"])
def test_sandbox_no_run_writes_no_check_result(tmp_path: Path, scenario: str) -> None:
    """Ветки БЕЗ запуска (нет .py / невалидный путь) CheckResult не добавляют."""
    if scenario == "no_python":
        state = _sandbox_state(manager_plan=_plan(expected_artifacts=["data.csv"]))
    else:
        state = _sandbox_state(manager_plan=_StubPlan(expected_artifacts=["../evil.py"]))
    runner = FakeSandboxRunner(result=SandboxResult(ok=True, exit_code=0, stdout="", stderr=""))
    update = nd.make_sandbox_node(runner, tmp_path, 30)(state)

    assert "test_results" not in update
    assert runner.calls == []


def test_static_and_sandbox_results_reach_final_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сквозной тест: static+sandbox -> редьюсеры -> finalize отдаёт их менеджеру.

    Перехватываем ReviewInput НАПРЯМУЮ (не текст промпта): проверяем, что
    review не слепой — latest_check_results содержит обе проверки.
    """
    (tmp_path / "main.py").write_text("print(1)\n", encoding="utf-8")
    state = _state(
        manager_plan=_plan(),
        artifacts=[Artifact(path="main.py", action="created", size_bytes=9)],
    )
    state = _apply_update(state, nd.make_static_check_node(tmp_path, 8)(state))

    runner = FakeSandboxRunner(result=SandboxResult(ok=True, exit_code=0, stdout="1\n", stderr=""))
    state = _apply_update(state, nd.make_sandbox_node(runner, tmp_path, 30)(state))

    # operator.add: оба результата накопились, attempt у обоих = 1.
    assert [(c.kind, c.passed, c.attempt) for c in state["test_results"]] == [
        ("static", True, 1),
        ("sandbox", True, 1),
    ]

    captured: list[Any] = []
    model = ScriptedChatModel(
        scripted=[json.dumps({"approved": True, "summary": "ok", "issues": []})]
    )
    manager = _manager(model)
    original = ManagerAgent.final_review

    def capture(self: ManagerAgent, review: Any) -> Any:
        captured.append(review)
        return original(self, review)

    monkeypatch.setattr(ManagerAgent, "final_review", capture)
    nd.make_finalize_node(manager, True)(state)

    [review_input] = captured
    results = review_input.latest_check_results
    assert [(c.kind, c.name, c.passed) for c in results] == [
        ("static", "static_check", True),
        ("sandbox", "sandbox", True),
    ]


def test_sandbox_check_result_carries_failure_details(
    tmp_path: Path,
) -> None:
    """sandbox: CheckResult провала несёт passed=False и те же details, что errors.

    Проверяется ИМЕННО CheckResult из sandbox_node (finalize здесь не
    вызывается: при непустых errors он менеджера не зовёт).
    """
    (tmp_path / "main.py").write_text("print(1)\n", encoding="utf-8")
    state = _state(
        manager_plan=_plan(),
        artifacts=[Artifact(path="main.py", action="created", size_bytes=9)],
    )
    state = _apply_update(state, nd.make_static_check_node(tmp_path, 8)(state))
    runner = FakeSandboxRunner(
        result=SandboxResult(ok=False, exit_code=7, stdout="", stderr="BOOM", timed_out=False)
    )
    sandbox_update = nd.make_sandbox_node(runner, tmp_path, 30)(state)

    [check] = sandbox_update["test_results"]
    assert check.passed is False
    assert "BOOM" in check.details
    assert check.details == "; ".join(sandbox_update["errors"])
