"""Сквозные тесты графа (ЭТАП 4B-2): app/graph/builder.py.

Без сети и ключей: модели — ``tests.fakes.ScriptedChatModel``, песочница —
``tests.fakes.FakeSandboxRunner``, work_dir — ``tmp_path``. Агенты настоящие
(``ManagerAgent``/``WorkerAgent``) поверх фейковых моделей, инструменты —
настоящие fs-инструменты из ``build_default_registry``.

Каждый прогон идёт с ЯВНЫМ ``run_config`` (recursion_limit + thread_id):
дефолт langgraph 10007 при ошибке маршрутизации означал бы тысячи вызовов
модели.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver

from app.agents.manager import ManagerAgent
from app.agents.worker import WorkerAgent
from app.graph import nodes as nd
from app.graph import routes
from app.graph.builder import build_graph, recursion_limit_for, run_config
from app.graph.routes import TRANSITIONS
from app.sandbox.protocol import SandboxResult, SandboxUnavailableError
from app.state import RunState, initial_state
from app.tools.defaults import build_default_registry
from tests.fakes import FakeSandboxRunner, ScriptedChatModel, ai

MAX_REVISIONS = 3
MAX_TOOL_ITERATIONS = 8
#: Число супершагов ХУДШЕГО прогона при max_revisions=3, max_tool_iterations=8.
#: Замерено вручную: stream_mode="updates" + Counter по именам узлов дал
#:   {'finalize_node': 1, 'manager_plan_node': 1, 'rework_node': 3,
#:    'static_check_node': 4, 'tools_node': 32, 'worker_node': 36}  -> 77
#: Разбивка: plan 1; попыток 4 (1 основная + 3 ревизии); в каждой попытке
#: 8 циклов worker->tools (8 tools) и 9 вызовов worker (8 с tool_calls +
#: 1 финальный текстовый); static 1 на попытку = 4 (sandbox не запускается:
#: static падает); rework 3; finalize 1.
#: Итого: 1 + 36 + 32 + 4 + 3 + 1 = 77.
WORST_CASE_SUPERSTEPS_3_8 = 77


# ---------------------------------------------------------------------------
# Помощники
# ---------------------------------------------------------------------------


def _plan_payload(
    *,
    action_type: str = "normal_execution",
    risk_class: str = "local_write",
    expected_artifacts: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "goal": "написать скрипт",
        "constraints": [],
        "steps": [{"action": "создать main.py", "expected_result": "файл есть"}],
        "acceptance_criteria": ["скрипт запускается"],
        "expected_artifacts": ["main.py"] if expected_artifacts is None else expected_artifacts,
        "suggested_tools": ["write_file"],
        "risk": {"action_type": action_type, "risk_class": risk_class, "reason": "локально"},
    }


def _plan_json(**kwargs: Any) -> str:
    return json.dumps(_plan_payload(**kwargs), ensure_ascii=False)


def _write_call(content: str = "print('hi')\n", call_id: str = "w1") -> dict[str, Any]:
    return {"name": "write_file", "args": {"path": "main.py", "content": content}, "id": call_id}


def _verdict(approved: bool = True, issues: list[str] | None = None) -> str:
    return json.dumps(
        {
            "approved": approved,
            "summary": "итог",
            "issues": issues if issues is not None else ([] if approved else ["плохо"]),
        },
        ensure_ascii=False,
    )


def _graph(
    manager_model: ScriptedChatModel,
    worker_model: ScriptedChatModel,
    runner: FakeSandboxRunner,
    work_dir: Path,
    *,
    human_review_enabled: bool = False,
    final_manager_review: bool = True,
    checkpointer: Any = None,
    max_revisions: int = MAX_REVISIONS,
    max_tool_iterations: int = MAX_TOOL_ITERATIONS,
    sandbox_enabled: bool = True,
) -> Any:
    registry = build_default_registry(work_dir)
    return build_graph(
        manager=ManagerAgent(manager_model),
        worker=WorkerAgent(worker_model, registry.all()),
        registry=registry,
        runner=runner,
        work_dir=work_dir,
        human_review_enabled=human_review_enabled,
        final_manager_review=final_manager_review,
        max_revisions=max_revisions,
        max_tool_iterations=max_tool_iterations,
        sandbox_timeout_seconds=30,
        checkpointer=checkpointer,
        sandbox_enabled=sandbox_enabled,
    )


def _initial(*, human_review_enabled: bool = False) -> RunState:
    return initial_state("написать скрипт", human_review_enabled=human_review_enabled)


def _ok_runner() -> FakeSandboxRunner:
    return FakeSandboxRunner(result=SandboxResult(ok=True, exit_code=0, stdout="hi\n", stderr=""))


# ---------------------------------------------------------------------------
# a) Счастливый путь
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("final_review", "expected_manager_calls"), [(True, 2), (False, 1)])
def test_happy_path(tmp_path: Path, final_review: bool, expected_manager_calls: int) -> None:
    """План -> tool_call write_file -> ответ -> static ok -> sandbox ok -> done."""
    manager_model = ScriptedChatModel(scripted=[_plan_json(), _verdict(True)])
    worker_model = ScriptedChatModel(scripted=[ai("", tool_calls=[_write_call()]), ai("готово")])
    compiled = _graph(
        manager_model, worker_model, _ok_runner(), tmp_path, final_manager_review=final_review
    )

    state = compiled.invoke(_initial(), run_config(MAX_REVISIONS, MAX_TOOL_ITERATIONS, "run-ok"))

    assert state["status"] == "done"
    assert state["budget"].manager_calls == expected_manager_calls
    assert state["budget"].worker_calls == 2
    assert (tmp_path / "main.py").read_text(encoding="utf-8") == "print('hi')\n"
    assert [a.path for a in state["artifacts"]] == ["main.py"]
    assert state["revision_count"] == 0
    assert state["errors"] == []
    checks = [(c.kind, c.passed) for c in state["test_results"]]
    assert checks == [("static", True), ("sandbox", True)]
    if final_review:
        assert state["final_verdict"] is not None
        assert state["final_verdict"].approved is True
        manager_model.assert_exhausted()
    else:
        assert state["final_verdict"] is None


def test_sandbox_disabled_never_runs_and_never_done(tmp_path: Path) -> None:
    """SANDBOX_ENABLED=false: раннер НЕ зовётся, статус не ``done``."""
    manager_model = ScriptedChatModel(scripted=[_plan_json()])
    worker_model = ScriptedChatModel(scripted=[ai("", tool_calls=[_write_call()]), ai("готово")])
    runner = _ok_runner()
    compiled = _graph(manager_model, worker_model, runner, tmp_path, sandbox_enabled=False)

    state = compiled.invoke(_initial(), run_config(MAX_REVISIONS, MAX_TOOL_ITERATIONS, "run-nosbx"))

    assert state["status"] == "needs_manual_review"
    assert runner.calls == [], "выключенная песочница не должна запускать скрипт"
    assert nd.SANDBOX_DISABLED_WARNING in state["warnings"]
    assert state["final_verdict"] is None
    assert [c.kind for c in state["test_results"]] == ["static"]


# ---------------------------------------------------------------------------
# b) Три доработки и всё равно провал
# ---------------------------------------------------------------------------


def _failing_static(tmp_path: Path) -> None:
    """Скрипт с запрещённым импортом: static_check падает на каждом прогоне."""
    (tmp_path / "main.py").write_text("import socket\n", encoding="utf-8")


def test_three_rework_attempts_then_manual_review(tmp_path: Path) -> None:
    """4 неудачные попытки: revision_count == 3, final_review НЕ вызван.

    Рабочий отчитывается ТЕКСТОМ (файл не создаётся), поэтому static падает
    на missing expected artifact, а Рабочий вызывается РОВНО 1 раз за попытку:
    1 + max_revisions = 4 вызова модели (по ScriptedChatModel.calls).
    """
    manager_model = ScriptedChatModel(scripted=[_plan_json()])
    worker_model = ScriptedChatModel(scripted=[ai("не смог")] * (1 + MAX_REVISIONS))
    compiled = _graph(manager_model, worker_model, _ok_runner(), tmp_path)

    state = compiled.invoke(
        _initial(), run_config(MAX_REVISIONS, MAX_TOOL_ITERATIONS, "run-revisions")
    )

    assert state["status"] == "needs_manual_review"
    assert state["budget"].manager_calls == 1, "final_review не должен вызываться"
    assert state["budget"].worker_calls == 1 + MAX_REVISIONS
    assert worker_model.calls == 1 + MAX_REVISIONS
    assert state["errors"], "на финале ошибки непустые"
    assert any("expected artifact is missing" in e for e in state["errors"])


# ---------------------------------------------------------------------------
# c) Одна доработка, затем успех
# ---------------------------------------------------------------------------


def test_one_rework_then_success(tmp_path: Path) -> None:
    """Первая попытка даёт ошибку static, вторая — успех; messages сбрасывались."""
    manager_model = ScriptedChatModel(scripted=[_plan_json(), _verdict(True)])
    # Попытка 1: пишет файл с запрещённым импортом. Попытка 2 (rework): чинит.
    # ЭТАП 10.1: оба write идут в ОДНУ рабочую директорию прогона, поэтому
    # артефакт после rework остаётся ОДИН на путь (modified, обновлённый sha256):
    # mismatch не даёт ложных ошибок на второй попытке.
    worker_model = ScriptedChatModel(
        scripted=[
            ai("", tool_calls=[_write_call("import socket\n")]),
            ai("сообщаю о результате"),
            ai("", tool_calls=[_write_call("print('hi')\n", "w2")]),
            ai("исправил"),
        ]
    )
    compiled = _graph(manager_model, worker_model, _ok_runner(), tmp_path)

    state = compiled.invoke(
        _initial(), run_config(MAX_REVISIONS, MAX_TOOL_ITERATIONS, "run-one-rework")
    )

    assert state["status"] == "done"
    assert state["revision_count"] == 1
    assert state["budget"].worker_calls == 4

    # Третий вызов модели — ПЕРВЫЙ после rework_node: это rework-промпт.
    rework_messages = worker_model.call_log[2]
    joined = "".join(str(m.content) for m in rework_messages)
    assert "forbidden import" in joined, "rework-промпт обязан нести ошибку"
    assert "PREVIOUS_OUTPUT" in joined
    # Ленты прошлой попытки в rework-промпте нет (messages сброшены).
    assert not any(isinstance(m, ToolMessage) for m in rework_messages)
    assert len(rework_messages) == 2, "system + rework-user, без истории"
    # ЭТАП 10.1: редьюсер artifacts копит обе записи (created + modified),
    # но ПОСЛЕДНЯЯ имеет action modified и sha256 фактического содержимого;
    # сверка хешей в static_check/sandbox работает по последней записи —
    # иначе rework был бы невозможен (нашёл бы mismatch старой записи).
    assert [a.path for a in state["artifacts"]] == ["main.py", "main.py"]
    assert state["artifacts"][0].action == "created"
    [latest] = state["artifacts"][-1:]
    assert latest.action == "modified"
    assert latest.sha256 is not None


# ---------------------------------------------------------------------------
# d) Tool-цикл: cap по итерациям
# ---------------------------------------------------------------------------


def test_tool_loop_cap_forces_static_check(tmp_path: Path) -> None:
    """Worker always calls a tool: after max_tool_iterations the cap fires.

    Measured with max_tool_iterations=2: final tool_iterations == 2 (not 3).
    tools_node increments once per node call (0->1, 1->2); route_after_worker
    then sees tool_iterations == 2 with tool_calls -> cap -> static_check.
    The script the worker writes here is VALID, so static and sandbox pass,
    the run reaches finalize on the first attempt (revision_count == 0) and
    tool_iterations stays at exactly 2 - the cap value, never 3.
    budget.tool_calls == 2 = one real tool call per cycle.
    """
    manager_model = ScriptedChatModel(scripted=[_plan_json()])
    worker_model = ScriptedChatModel(
        scripted=[ai("", tool_calls=[_write_call(call_id=f"c{i}")]) for i in range(20)]
    )
    compiled = _graph(manager_model, worker_model, _ok_runner(), tmp_path, max_tool_iterations=2)

    state = compiled.invoke(_initial(), run_config(MAX_REVISIONS, 2, "run-tool-cap"))

    assert any(nd.TOOL_CAP_WARNING in w for w in state["warnings"])
    assert state["tool_iterations"] == 2, "the last attempt hit the cap too"
    assert state["budget"].tool_calls == 2
    assert state["revision_count"] == 0, "script is valid: no rework needed"


# ---------------------------------------------------------------------------
# e) Policy: deny и «normal_execution не паузит»
# ---------------------------------------------------------------------------


def test_paid_plan_without_review_rejected(tmp_path: Path) -> None:
    """paid при human_review_enabled=False -> reject_node, Рабочий не вызван."""
    manager_model = ScriptedChatModel(
        scripted=[_plan_json(action_type="paid_action_review", risk_class="paid")]
    )
    worker_model = ScriptedChatModel(scripted=[])
    compiled = _graph(manager_model, worker_model, _ok_runner(), tmp_path)

    state = compiled.invoke(_initial(), run_config(MAX_REVISIONS, MAX_TOOL_ITERATIONS, "run-deny"))

    assert state["status"] == "rejected"
    assert state["action_allowed"] is False
    assert worker_model.calls == 0, "Рабочий не должен вызываться при deny"
    assert state["budget"].manager_calls == 1
    assert state["errors"]


def test_normal_execution_with_review_enabled_no_pause(tmp_path: Path) -> None:
    """human_review_enabled=True, но план normal_execution -> паузы НЕТ, done."""
    manager_model = ScriptedChatModel(scripted=[_plan_json(), _verdict(True)])
    worker_model = ScriptedChatModel(scripted=[ai("", tool_calls=[_write_call()]), ai("готово")])
    saver = InMemorySaver()
    compiled = _graph(
        manager_model,
        worker_model,
        _ok_runner(),
        tmp_path,
        human_review_enabled=True,
        checkpointer=saver,
    )

    state = compiled.invoke(
        _initial(human_review_enabled=True), run_config(MAX_REVISIONS, MAX_TOOL_ITERATIONS, "n")
    )

    assert state["status"] == "done"
    assert state["review_required"] is False
    assert worker_model.calls == 2
    snapshot = compiled.get_state(run_config(MAX_REVISIONS, MAX_TOOL_ITERATIONS, "n"))
    assert snapshot.next == (), "пауз быть не должно"


# ---------------------------------------------------------------------------
# f) Пауза и resume
# ---------------------------------------------------------------------------


def _paused_run(tmp_path: Path) -> tuple[Any, ScriptedChatModel, ScriptedChatModel, RunnableConfig]:
    """Готовит прогон, остановленный перед human_review_node (paid + review)."""
    manager_model = ScriptedChatModel(
        scripted=[_plan_json(action_type="paid_action_review", risk_class="paid"), _verdict(True)]
    )
    worker_model = ScriptedChatModel(scripted=[ai("", tool_calls=[_write_call()]), ai("готово")])
    compiled = _graph(
        manager_model,
        worker_model,
        _ok_runner(),
        tmp_path,
        human_review_enabled=True,
        checkpointer=InMemorySaver(),
    )
    config = run_config(MAX_REVISIONS, MAX_TOOL_ITERATIONS, "paused")
    compiled.invoke(_initial(human_review_enabled=True), config)
    # Пауза — общее предусловие всех тестов f: без неё Рабочий уже отработал
    # бы и resume-сценарии стали бы бессмысленными.
    snapshot = compiled.get_state(config)
    assert snapshot.next == (routes.human_review_node,), "ожидалась пауза перед human_review_node"
    assert worker_model.calls == 0, "до одобрения человека Рабочий не вызывается"
    return compiled, manager_model, worker_model, config


def test_pause_before_human_review(tmp_path: Path) -> None:
    """После первого invoke snapshot.next == (human_review_node,), Рабочий не вызван."""
    compiled, _, worker_model, config = _paused_run(tmp_path)

    snapshot = compiled.get_state(config)
    assert snapshot.next == (routes.human_review_node,)
    assert worker_model.calls == 0
    assert snapshot.values["review_required"] is True


def test_resume_with_approval_finishes_done(tmp_path: Path) -> None:
    """update_state(review_approved=True) + invoke(None) -> done."""
    compiled, manager_model, worker_model, config = _paused_run(tmp_path)

    compiled.update_state(config, {"review_approved": True}, as_node=routes.human_review_node)
    state = compiled.invoke(None, config)

    assert state["status"] == "done"
    assert worker_model.calls == 2
    assert manager_model.calls == 2


def test_resume_without_decision_rejects(tmp_path: Path) -> None:
    """Без решения (review_approved не выставлен) -> reject_node (fail closed)."""
    compiled, manager_model, _, config = _paused_run(tmp_path)

    compiled.update_state(config, {}, as_node=routes.human_review_node)
    state = compiled.invoke(None, config)

    assert state["status"] == "rejected"
    assert manager_model.calls == 1, "final_review не вызывается на отказе"


def test_resume_with_feedback_goes_rework(tmp_path: Path) -> None:
    """human_feedback -> rework_node: rework-промпт с фидбеком, revision_count=1.

    ``review_approved=True`` ставится вместе с фидбеком: без одобрения tools_node
    отклонил бы write_file (paid требует approval) — это отдельная проверка.
    """
    compiled, _, worker_model, config = _paused_run(tmp_path)

    compiled.update_state(
        config,
        {"review_approved": True, "human_feedback": "ПОПРАВЬ-ПО-ЧЕЛОВЕКУ"},
        as_node=routes.human_review_node,
    )
    state = compiled.invoke(None, config)

    assert state["status"] == "done"
    assert state["revision_count"] == 1
    rework_messages = worker_model.call_log[0]
    joined = "".join(str(m.content) for m in rework_messages)
    assert "ПОПРАВЬ-ПО-ЧЕЛОВЕКУ" in joined
    assert "HUMAN_FEEDBACK" in joined


# ---------------------------------------------------------------------------
# g) Отказ менеджера
# ---------------------------------------------------------------------------


def test_manager_plan_failure_goes_manual_review(tmp_path: Path) -> None:
    """Исчерпан repair: plan None -> finalize, needs_manual_review, Рабочий не вызван."""
    manager_model = ScriptedChatModel(scripted=["мусор", "ещё мусор"])
    worker_model = ScriptedChatModel(scripted=[])
    compiled = _graph(manager_model, worker_model, _ok_runner(), tmp_path)

    state = compiled.invoke(
        _initial(), run_config(MAX_REVISIONS, MAX_TOOL_ITERATIONS, "run-planfail")
    )

    assert state["status"] == "needs_manual_review"
    assert state["manager_plan"] is None
    assert worker_model.calls == 0
    assert state["budget"].manager_calls == 2
    assert state["errors"]


# ---------------------------------------------------------------------------
# h) SandboxUnavailableError
# ---------------------------------------------------------------------------


def test_sandbox_unavailable_manual_review_no_rework(tmp_path: Path) -> None:
    """Отказ песочницы: needs_manual_review без доработок, Рабочий вызван 1 раз."""
    manager_model = ScriptedChatModel(scripted=[_plan_json(), _verdict(True)])
    worker_model = ScriptedChatModel(scripted=[ai("", tool_calls=[_write_call()]), ai("готово")])
    runner = FakeSandboxRunner(error=SandboxUnavailableError("no docker"))
    compiled = _graph(manager_model, worker_model, runner, tmp_path)

    state = compiled.invoke(
        _initial(), run_config(MAX_REVISIONS, MAX_TOOL_ITERATIONS, "run-nodocker")
    )

    assert state["status"] == "needs_manual_review"
    assert state["revision_count"] == 0, "доработки не запускались"
    assert state["budget"].worker_calls == 2
    assert any("no docker" in e for e in state["errors"])
    assert manager_model.calls == 1, "final_review не вызывается"


# ---------------------------------------------------------------------------
# i) BLOCKED Рабочего
# ---------------------------------------------------------------------------


def test_worker_blocked_manual_review(tmp_path: Path) -> None:
    """BLOCKED: needs_manual_review, final_review не вызван."""
    manager_model = ScriptedChatModel(scripted=[_plan_json(), _verdict(True)])
    worker_model = ScriptedChatModel(scripted=[ai("BLOCKED: нет данных")])
    compiled = _graph(manager_model, worker_model, _ok_runner(), tmp_path)

    state = compiled.invoke(
        _initial(), run_config(MAX_REVISIONS, MAX_TOOL_ITERATIONS, "run-blocked")
    )

    assert state["status"] == "needs_manual_review"
    assert manager_model.calls == 1
    assert any("нет данных" in e for e in state["errors"])


# ---------------------------------------------------------------------------
# j) Worst-case recursion
# ---------------------------------------------------------------------------


def test_worst_case_recursion_within_limit(tmp_path: Path) -> None:
    """Худший случай укладывается в recursion_limit_for(3, 8) без исключения."""
    manager_model = ScriptedChatModel(scripted=[_plan_json()])
    # Рабочий ВСЕГДА зовёт инструмент; static всегда падает (import socket).
    worker_model = ScriptedChatModel(
        scripted=[ai("", tool_calls=[_write_call("import socket\n", f"w{i}")]) for i in range(200)]
    )
    compiled = _graph(manager_model, worker_model, _ok_runner(), tmp_path)
    limit = recursion_limit_for(MAX_REVISIONS, MAX_TOOL_ITERATIONS)

    state = compiled.invoke(_initial(), run_config(MAX_REVISIONS, MAX_TOOL_ITERATIONS, "run-worst"))

    assert state["status"] == "needs_manual_review"
    assert state["revision_count"] == MAX_REVISIONS
    assert limit == 176
    # tool_iterations == 8 в КОНЦЕ прогона, а не 0: последняя (4-я) попытка
    # тоже доходит до cap (8 циклов worker->tools), после чего route_after_worker
    # уводит в static_check -> static падает -> route_after_static видит
    # revision_count == 3 == max_revisions -> finalize. rework, который сбросил
    # бы счётчик в 0, на этом шаге УЖЕ НЕ ВЫЗЫВАЕТСЯ (ревизии исчерпаны),
    # поэтому счётчик остаётся на значении cap. Сброс в 0 происходит только
    # при переходе к следующей ревизии (первые три раза).
    assert state["tool_iterations"] == MAX_TOOL_ITERATIONS
    assert len(state["warnings"]) >= 1


def test_worst_case_step_count(tmp_path: Path) -> None:
    """Худший прогон: ровно 77 супершагов, и это не больше лимита (3, 8)."""
    manager_model = ScriptedChatModel(scripted=[_plan_json()])
    worker_model = ScriptedChatModel(
        scripted=[ai("", tool_calls=[_write_call("import socket\n", f"w{i}")]) for i in range(200)]
    )
    compiled = _graph(manager_model, worker_model, _ok_runner(), tmp_path)
    limit = recursion_limit_for(MAX_REVISIONS, MAX_TOOL_ITERATIONS)

    counter: Counter[str] = Counter()
    for chunk in compiled.stream(
        _initial(),
        run_config(MAX_REVISIONS, MAX_TOOL_ITERATIONS, "run-worst-steps"),
        stream_mode="updates",
    ):
        for name in chunk:
            counter[name] += 1
    assert dict(counter) == {
        "manager_plan_node": 1,
        "worker_node": 36,
        "tools_node": 32,
        "static_check_node": 4,
        "rework_node": 3,
        "finalize_node": 1,
    }
    total = sum(counter.values())
    assert total == WORST_CASE_SUPERSTEPS_3_8, f"фактически {total}, ожидалось 77"
    assert total <= limit, f"supersteps={total} > limit={limit}"


# ---------------------------------------------------------------------------
# k) Сборка: checkpointer обязателен при паузе
# ---------------------------------------------------------------------------


def test_build_requires_checkpointer_when_review_enabled(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="checkpointer"):
        _graph(
            ScriptedChatModel(scripted=[]),
            ScriptedChatModel(scripted=[]),
            _ok_runner(),
            tmp_path,
            human_review_enabled=True,
            checkpointer=None,
        )


def test_build_without_review_and_checkpointer_ok(tmp_path: Path) -> None:
    compiled = _graph(
        ScriptedChatModel(scripted=[]),
        ScriptedChatModel(scripted=[]),
        _ok_runner(),
        tmp_path,
        human_review_enabled=False,
        checkpointer=None,
    )
    assert compiled is not None


# ---------------------------------------------------------------------------
# l) Рендер и таблица переходов
# ---------------------------------------------------------------------------


def test_graph_edges_match_transitions(tmp_path: Path) -> None:
    """Множество рёбер get_graph() == множество из TRANSITIONS (+START/END)."""
    compiled = _graph(
        ScriptedChatModel(scripted=[]),
        ScriptedChatModel(scripted=[]),
        _ok_runner(),
        tmp_path,
    )
    actual = {(edge.source, edge.target) for edge in compiled.get_graph().edges}
    expected = {(source, target) for source, targets in TRANSITIONS.items() for target in targets}
    assert actual == expected


def test_graph_mermaid_contains_all_nodes(tmp_path: Path) -> None:
    compiled = _graph(
        ScriptedChatModel(scripted=[]),
        ScriptedChatModel(scripted=[]),
        _ok_runner(),
        tmp_path,
    )
    mermaid = compiled.get_graph().draw_mermaid()
    assert mermaid.strip()
    node_names = [
        routes.manager_plan_node,
        routes.human_review_node,
        routes.worker_node,
        routes.tools_node,
        routes.static_check_node,
        routes.sandbox_node,
        routes.rework_node,
        routes.finalize_node,
        routes.reject_node,
    ]
    missing = [name for name in node_names if name not in mermaid]
    assert not missing, f"в mermaid нет узлов: {missing}"


def test_recursion_limit_matches_doc_formula() -> None:
    """Верхняя оценка = 2 * (1 + max_revisions) * (2 * max_tool_iterations + 6)."""
    assert recursion_limit_for(3, 8) == 176
    assert recursion_limit_for(0, 1) == 16
    assert recursion_limit_for(1, 2) == 40
    # Известный запас: лимит строго больше суммы «прогонов» и служебных узлов.
    assert recursion_limit_for(3, 8) > (1 + 3) * (2 * 8 + 6)


def test_run_config_shape() -> None:
    config = run_config(3, 8, "thread-1")
    assert config["recursion_limit"] == 176
    assert config["configurable"] == {"thread_id": "thread-1"}
