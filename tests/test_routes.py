"""Тесты маршрутизации (ЭТАП 4A): ветки route_* + сверка с TRANSITIONS.

Состояния собираются через ``initial_state`` + dict-обновления; сообщения —
``AIMessage`` из ``tests.fakes.ai``. Лимиты — аргументами (не config).
Каждая ветка каждой функции покрыта; дополнительно (4A-fix):
  * ``TRANSITIONS`` сверяется с НЕЗАВИСИМОЙ константой ``EXPECTED_TRANSITIONS``
    (набранной вручную строками, НЕ из констант routes.py) — точное равенство;
  * достижимость: для каждой route-функции множество ФАКТИЧЕСКИ возвращённых
    значений (по набору состояний, покрывающих все ветки) ==
    set(EXPECTED_TRANSITIONS[источник]) — ловит и лишние цели в Literal,
    и недостижимые.
"""

from __future__ import annotations

import pytest
from langchain_core.messages import HumanMessage

from app.graph.routes import (
    TRANSITIONS,
    finalize_node,
    human_review_node,
    reject_node,
    rework_node,
    route_after_human,
    route_after_plan,
    route_after_sandbox,
    route_after_static,
    route_after_worker,
    sandbox_node,
    static_check_node,
    tool_cap_reached,
    tools_node,
    worker_node,
)
from app.state import ManagerPlan, RunState, initial_state
from tests.fakes import ai


def _plan() -> ManagerPlan:
    return ManagerPlan.model_validate(
        {
            "goal": "g",
            "steps": [{"action": "a", "expected_result": "e"}],
            "acceptance_criteria": ["c"],
            "risk": {"action_type": "normal_execution", "risk_class": "local_write", "reason": "r"},
        }
    )


def _state(**over: object) -> RunState:
    base = initial_state("task", human_review_enabled=False)
    state: dict[str, object] = dict(base)
    state.update(over)
    return state  # type: ignore[return-value]


def _state_missing(keys: tuple[str, ...], **over: object) -> RunState:
    """Копия _state без указанных ключей (тесты удалённых полей)."""
    state: dict[str, object] = dict(_state(**over))
    for key in keys:
        state.pop(key, None)
    return state  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# tool_cap_reached
# ---------------------------------------------------------------------------


def test_tool_cap_no_messages() -> None:
    assert tool_cap_reached(_state(), 8) is False


def test_tool_cap_last_not_ai() -> None:
    assert tool_cap_reached(_state(messages=[HumanMessage(content="x")]), 8) is False


def test_tool_cap_ai_without_tool_calls() -> None:
    assert tool_cap_reached(_state(messages=[ai("done")]), 8) is False


@pytest.mark.parametrize("iters", [7, 8])
def test_tool_cap_boundary(iters: int) -> None:
    """Граница: tool_iterations = max-1 -> False, = max -> True."""
    msg = ai("", tool_calls=[{"name": "write_file", "args": {"path": "a"}, "id": "1"}])
    assert tool_cap_reached(_state(messages=[msg], tool_iterations=iters), 8) is (iters >= 8)


# ---------------------------------------------------------------------------
# route_after_plan
# ---------------------------------------------------------------------------


def test_plan_none_to_finalize() -> None:
    assert route_after_plan(_state(manager_plan=None)) == finalize_node


def test_plan_absent_to_finalize() -> None:
    state = _state()
    del state["manager_plan"]
    assert route_after_plan(state) == finalize_node


def test_deny_beats_review() -> None:
    """deny приоритетнее review: action_allowed=False + review_required=True."""
    state = _state(manager_plan=_plan(), action_allowed=False, review_required=True)
    assert route_after_plan(state) == reject_node


def test_plan_without_action_allowed_key_to_reject() -> None:
    """План есть, но ключ action_allowed удалён: fail closed -> reject_node."""
    state = _state_missing(("action_allowed",), manager_plan=_plan(), review_required=False)
    assert route_after_plan(state) == reject_node


def test_review_without_deny_to_human() -> None:
    state = _state(manager_plan=_plan(), action_allowed=True, review_required=True)
    assert route_after_plan(state) == human_review_node


def test_normal_to_worker() -> None:
    state = _state(manager_plan=_plan(), action_allowed=True, review_required=False)
    assert route_after_plan(state) == worker_node


# ---------------------------------------------------------------------------
# route_after_human
# ---------------------------------------------------------------------------


def test_human_feedback_beats_approved() -> None:
    """feedback + approved оба -> rework_node (feedback первичен)."""
    state = _state(human_feedback="правка", review_approved=True)
    assert route_after_human(state) == rework_node


def test_human_blank_feedback_is_empty() -> None:
    state = _state(human_feedback="   \t\n ", review_approved=True)
    assert route_after_human(state) == worker_node


def test_human_approved_to_worker() -> None:
    state = _state(human_feedback=None, review_approved=True)
    assert route_after_human(state) == worker_node


def test_human_no_decision_to_reject() -> None:
    """Нет решения = fail closed."""
    state = _state(human_feedback=None, review_approved=False)
    assert route_after_human(state) == reject_node


def test_human_no_review_approved_key_to_reject() -> None:
    """Ключ review_approved удалён, feedback пуст: fail closed -> reject_node."""
    state = _state_missing(("review_approved",), human_feedback="")
    assert route_after_human(state) == reject_node


# ---------------------------------------------------------------------------
# route_after_worker
# ---------------------------------------------------------------------------


def test_worker_blocked_to_finalize() -> None:
    state = _state(status="needs_manual_review")
    assert route_after_worker(state, max_tool_iterations=8) == finalize_node


def test_worker_blocked_even_with_tool_calls() -> None:
    msg = ai("", tool_calls=[{"name": "t", "args": {}, "id": "1"}])
    state = _state(status="needs_manual_review", messages=[msg], tool_iterations=9)
    assert route_after_worker(state, max_tool_iterations=8) == finalize_node


@pytest.mark.parametrize("iters,expected", [(7, tools_node), (8, static_check_node)])
def test_worker_tool_cap_boundary(iters: int, expected: str) -> None:
    """Граница: iterations = max-1 -> tools_node, = max -> static_check_node."""
    msg = ai("", tool_calls=[{"name": "t", "args": {}, "id": "1"}])
    state = _state(messages=[msg], tool_iterations=iters)
    assert route_after_worker(state, max_tool_iterations=8) == expected


def test_worker_tool_calls_under_cap_to_tools() -> None:
    msg = ai("", tool_calls=[{"name": "t", "args": {}, "id": "1"}])
    state = _state(messages=[msg], tool_iterations=0)
    assert route_after_worker(state, max_tool_iterations=8) == tools_node


def test_worker_plain_answer_to_static() -> None:
    state = _state(messages=[ai("done")])
    assert route_after_worker(state, max_tool_iterations=8) == static_check_node


def test_worker_empty_messages_to_static() -> None:
    assert route_after_worker(_state(), max_tool_iterations=8) == static_check_node


# ---------------------------------------------------------------------------
# route_after_static
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rev,expected", [(2, rework_node), (3, finalize_node)])
def test_static_errors_revision_boundary(rev: int, expected: str) -> None:
    """Граница: revision_count = max-1 -> rework_node, = max -> finalize_node."""
    state = _state(errors=["e"], revision_count=rev)
    assert route_after_static(state, max_revisions=3) == expected


def test_static_no_errors_to_sandbox() -> None:
    assert route_after_static(_state(errors=[], revision_count=5), max_revisions=3) == sandbox_node


def test_static_no_errors_sandbox_disabled_to_finalize() -> None:
    """SANDBOX_ENABLED=false: без запуска -> finalize (не sandbox_node)."""
    state = _state(errors=[], revision_count=0)

    assert route_after_static(state, max_revisions=3, sandbox_enabled=False) == finalize_node


def test_static_errors_still_rework_when_sandbox_disabled() -> None:
    """Выключенная песочница НЕ отменяет доработку по статическим ошибкам."""
    state = _state(errors=["SyntaxError"], revision_count=1)

    assert route_after_static(state, max_revisions=3, sandbox_enabled=False) == rework_node


# ---------------------------------------------------------------------------
# route_after_sandbox
# ---------------------------------------------------------------------------


def test_sandbox_infra_failure_to_finalize() -> None:
    state = _state(status="needs_manual_review", errors=["no docker"], revision_count=0)
    assert route_after_sandbox(state, max_revisions=3) == finalize_node


@pytest.mark.parametrize("rev,expected", [(2, rework_node), (3, finalize_node)])
def test_sandbox_errors_revision_boundary(rev: int, expected: str) -> None:
    state = _state(errors=["traceback"], revision_count=rev)
    assert route_after_sandbox(state, max_revisions=3) == expected


def test_sandbox_success_to_finalize() -> None:
    assert (
        route_after_sandbox(_state(errors=[], revision_count=0), max_revisions=3) == finalize_node
    )


# ---------------------------------------------------------------------------
# Сверка TRANSITIONS с РУЧНОЙ таблицей (не тавтология: константы routes.py
# НЕ используются — строки набраны независимо)
# ---------------------------------------------------------------------------

#: Независимая (набранная вручную) карта рёбер; порядок кортежей отсортирован.
EXPECTED_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "__start__": ("manager_plan_node",),
    "manager_plan_node": (
        "finalize_node",
        "human_review_node",
        "reject_node",
        "worker_node",
    ),
    "human_review_node": ("reject_node", "rework_node", "worker_node"),
    "worker_node": ("finalize_node", "static_check_node", "tools_node"),
    "tools_node": ("worker_node",),
    "rework_node": ("worker_node",),
    "static_check_node": ("finalize_node", "rework_node", "sandbox_node"),
    "sandbox_node": ("finalize_node", "rework_node"),
    "reject_node": ("__end__",),
    "finalize_node": ("__end__",),
}


def test_transitions_match_expected_table() -> None:
    """Точное равенство: TRANSITIONS == вручную набранная таблица."""
    assert TRANSITIONS == EXPECTED_TRANSITIONS


# ---------------------------------------------------------------------------
# Достижимость: каждое множество фактически возвращённых значений route_==
# EXPECTED_TRANSITIONS[источник] (ловит и лишние цели в Literal, и недостижимые)
# ---------------------------------------------------------------------------


def test_reach_after_plan() -> None:
    seen = {
        route_after_plan(s)
        for s in (
            _state(manager_plan=None),
            _state_missing(("manager_plan",)),
            _state(manager_plan=_plan(), action_allowed=False),
            _state_missing(("action_allowed",), manager_plan=_plan()),
            _state(manager_plan=_plan(), action_allowed=True, review_required=True),
            _state(manager_plan=_plan(), action_allowed=True, review_required=False),
        )
    }
    assert seen == set(EXPECTED_TRANSITIONS["manager_plan_node"]), seen


def test_reach_after_human() -> None:
    seen = {
        route_after_human(s)
        for s in (
            _state(human_feedback="правка"),
            _state(human_feedback="правка", review_approved=True),
            _state(human_feedback=None, review_approved=True),
            _state(human_feedback="   ", review_approved=True),
            _state(human_feedback=None, review_approved=False),
            _state_missing(("review_approved",), human_feedback=""),
        )
    }
    assert seen == set(EXPECTED_TRANSITIONS["human_review_node"]), seen


def test_reach_after_worker() -> None:
    with_calls = ai("", tool_calls=[{"name": "t", "args": {}, "id": "1"}])
    seen = {
        route_after_worker(s, max_tool_iterations=8)
        for s in (
            _state(status="needs_manual_review"),
            _state(status="needs_manual_review", messages=[with_calls], tool_iterations=8),
            _state(messages=[with_calls], tool_iterations=7),
            _state(messages=[with_calls], tool_iterations=8),
            _state(messages=[with_calls], tool_iterations=9),
            _state(messages=[ai("done")]),
            _state(),
        )
    }
    assert seen == set(EXPECTED_TRANSITIONS["worker_node"]), seen


def test_reach_after_static() -> None:
    seen = {
        route_after_static(s, max_revisions=3)
        for s in (
            _state(errors=["e"], revision_count=3),
            _state(errors=["e"], revision_count=2),
            _state(errors=[], revision_count=0),
        )
    }
    assert seen == set(EXPECTED_TRANSITIONS["static_check_node"]), seen


def test_reach_after_sandbox() -> None:
    seen = {
        route_after_sandbox(s, max_revisions=3)
        for s in (
            _state(status="needs_manual_review", errors=["e"], revision_count=2),
            _state(errors=["e"], revision_count=3),
            _state(errors=["e"], revision_count=2),
            _state(errors=[], revision_count=0),
        )
    }
    assert seen == set(EXPECTED_TRANSITIONS["sandbox_node"]), seen
