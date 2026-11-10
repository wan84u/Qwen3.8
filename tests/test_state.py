"""Тесты схемы состояния (ЭТАП 1).

Без сети, без ключей. Фикстуры — tests/fixtures/*.json.
"""

from __future__ import annotations

import json
import operator
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, get_args, get_origin, get_type_hints

import pytest
from langgraph.graph.message import add_messages
from pydantic import BaseModel, TypeAdapter, ValidationError

from app.state import (
    CHECK_DETAILS_LIMIT,
    MAX_LIST_LEN,
    MAX_PLAN_STEPS,
    MAX_TEXT_LEN,
    STATE_SERDE_TYPES,
    TOOL_PREVIEW_LIMIT,
    TRUNCATION_MARKER,
    Artifact,
    BudgetCounters,
    CheckResult,
    CriticalActionType,
    HumanDecision,
    ManagerPlan,
    PlanStep,
    ReviewVerdict,
    RiskClass,
    RunState,
    RunStatus,
    ToolLogEntry,
    WorkerResult,
    add_budget,
    initial_state,
    latest_attempt,
    start_revision,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _fixture(name: str) -> dict[str, Any]:
    raw: Any = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return dict(raw)


def _valid_plan_dict() -> dict[str, Any]:
    raw: Any = json.loads(json.dumps(_fixture("valid_plan.json")))
    return dict(raw)


def _plan(**overrides: object) -> ManagerPlan:
    d = _valid_plan_dict()
    d.update(overrides)
    return ManagerPlan.model_validate(d)


# ---------------------------------------------------------------------------
# 1.1 Literal-наборы пинятся точно
# ---------------------------------------------------------------------------


def test_critical_action_type_pinned() -> None:
    assert get_args(CriticalActionType) == (
        "concept_review",
        "paid_action_review",
        "external_service_review",
        "large_code_review",
        "normal_execution",
    )


def test_risk_class_pinned() -> None:
    assert get_args(RiskClass) == ("read_only", "local_write", "external_write", "paid")


def test_run_status_pinned() -> None:
    assert get_args(RunStatus) == (
        "planning",
        "executing",
        "awaiting_review",
        "reworking",
        "done",
        "needs_manual_review",
        "rejected",
    )


def test_limit_constants() -> None:
    assert MAX_PLAN_STEPS == 12
    assert MAX_TEXT_LEN == 500
    assert MAX_LIST_LEN == 10
    assert CHECK_DETAILS_LIMIT == 4000
    assert TOOL_PREVIEW_LIMIT == 1000
    assert TRUNCATION_MARKER == "…[truncated]"


# ---------------------------------------------------------------------------
# 1.3 Валидные и невалидные планы
# ---------------------------------------------------------------------------


def test_valid_plan_fixture_parses() -> None:
    plan = ManagerPlan.model_validate(_fixture("valid_plan.json"))
    assert plan.goal
    assert len(plan.steps) == 2
    assert plan.risk.risk_class == "local_write"


def test_invalid_plan_fixture_rejected() -> None:
    with pytest.raises(ValidationError):
        ManagerPlan.model_validate(_fixture("invalid_plan.json"))


def test_string_is_not_a_plan() -> None:
    with pytest.raises(ValidationError):
        ManagerPlan.model_validate("просто строка, не JSON-объект")


def test_missing_acceptance_criteria_rejected() -> None:
    d = _valid_plan_dict()
    del d["acceptance_criteria"]
    with pytest.raises(ValidationError):
        ManagerPlan.model_validate(d)


def test_empty_steps_rejected() -> None:
    with pytest.raises(ValidationError):
        _plan(steps=[])


def test_too_many_steps_rejected() -> None:
    steps = [
        {"action": f"шаг {i}", "expected_result": "результат"} for i in range(MAX_PLAN_STEPS + 1)
    ]
    with pytest.raises(ValidationError):
        _plan(steps=steps)


def test_max_steps_ok() -> None:
    steps = [{"action": f"шаг {i}", "expected_result": "результат"} for i in range(MAX_PLAN_STEPS)]
    assert len(_plan(steps=steps).steps) == MAX_PLAN_STEPS


@pytest.mark.parametrize(
    ("bad", "why"),
    [
        ("C:foo", "диск без слеша"),
        ("a:b", "NTFS-alternate stream"),
        ("x\x00y", "NUL"),
        ("a\nb", "управляющий символ"),
    ],
)
@pytest.mark.parametrize(
    "field",
    ["expected_artifacts", "artifact.path"],
)
def test_path_forbidden_chars_rejected(bad: str, why: str, field: str) -> None:
    """S2: двоеточие (C:foo, a:b) и управляющие символы запрещены везде."""
    if field == "expected_artifacts":
        with pytest.raises(ValidationError):
            _plan(expected_artifacts=[bad])
    else:
        with pytest.raises(ValidationError):
            Artifact(path=bad, action="created", size_bytes=0)


def test_plan_step_error_contains_field_name() -> None:
    """S4: сообщение об ошибке несёт реальное имя поля (repair поймёт, что сломано)."""
    with pytest.raises(ValidationError) as excinfo:
        _plan(steps=[{"action": "", "expected_result": "ok"}])
    text = str(excinfo.value)
    assert "action" in text
    with pytest.raises(ValidationError) as excinfo2:
        _plan(constraints=[""])
    assert "constraints" in str(excinfo2.value)


def test_code_fence_in_goal_rejected() -> None:
    with pytest.raises(ValidationError, match="```"):
        _plan(goal="Код:\n```python\nprint(1)\n```")


def test_extra_key_rejected() -> None:
    with pytest.raises(ValidationError):
        _plan(unexpected_field="meh")


@pytest.mark.parametrize("bad", ["/etc/passwd", "C:\\temp\\x.txt", "C:/temp/x.txt"])
def test_absolute_artifact_path_rejected(bad: str) -> None:
    with pytest.raises(ValidationError):
        _plan(expected_artifacts=[bad])


def test_dotdot_artifact_path_rejected() -> None:
    with pytest.raises(ValidationError):
        _plan(expected_artifacts=["foo/../../bar.txt"])


@pytest.mark.parametrize("field", ["constraints", "acceptance_criteria", "suggested_tools"])
def test_empty_string_in_list_rejected(field: str) -> None:
    with pytest.raises(ValidationError):
        _plan(**{field: [""]})


def test_list_longer_than_max_rejected() -> None:
    with pytest.raises(ValidationError):
        _plan(constraints=[f"c{i}" for i in range(MAX_LIST_LEN + 1)])


def test_long_text_rejected() -> None:
    with pytest.raises(ValidationError):
        _plan(goal="x" * (MAX_TEXT_LEN + 1))


def test_normal_execution_with_paid_rejected() -> None:
    risk = {
        "action_type": "normal_execution",
        "risk_class": "paid",
        "reason": "попытка обойти review",
    }
    with pytest.raises(ValidationError, match="normal_execution"):
        _plan(risk=risk)


def test_normal_execution_with_external_write_rejected() -> None:
    risk = {
        "action_type": "normal_execution",
        "risk_class": "external_write",
        "reason": "попытка обойти review",
    }
    with pytest.raises(ValidationError):
        _plan(risk=risk)


def test_paid_action_review_with_read_only_rejected() -> None:
    risk = {
        "action_type": "paid_action_review",
        "risk_class": "read_only",
        "reason": "несогласованно",
    }
    with pytest.raises(ValidationError, match="paid_action_review"):
        _plan(risk=risk)


def test_external_service_review_with_local_write_rejected() -> None:
    """S3: внешний вызов нельзя занизить до local_write."""
    risk = {
        "action_type": "external_service_review",
        "risk_class": "local_write",
        "reason": "попытка занизить риск внешнего вызова",
    }
    with pytest.raises(ValidationError, match="external_service_review"):
        _plan(risk=risk)


@pytest.mark.parametrize(
    ("action_type", "risk_class"),
    [
        ("concept_review", "paid"),
        ("paid_action_review", "paid"),
        ("external_service_review", "external_write"),
        ("large_code_review", "local_write"),
        ("normal_execution", "read_only"),
    ],
)
def test_allowed_risk_combinations(action_type: str, risk_class: str) -> None:
    risk = {
        "action_type": action_type,
        "risk_class": risk_class,
        "reason": "сбалансированная комбинация",
    }
    plan = _plan(risk=risk)
    assert plan.risk.action_type == action_type


# ---------------------------------------------------------------------------
# 1.3 frozen
# ---------------------------------------------------------------------------


def test_models_are_frozen() -> None:
    """pydantic v2: присваивание атрибуту frozen-модели -> ValidationError."""
    with pytest.raises(ValidationError, match="[Ff]rozen"):
        PlanStep(action="a", expected_result="b").__setattr__("action", "x")
    with pytest.raises(ValidationError):
        ManagerPlan.model_validate(_fixture("valid_plan.json")).__setattr__("goal", "x")
    with pytest.raises(ValidationError):
        HumanDecision(approved=True).__setattr__("feedback", "x")


# ---------------------------------------------------------------------------
# 1.3 Обрезка длинных полей (не отклоняет)
# ---------------------------------------------------------------------------


def test_check_details_truncated_not_rejected() -> None:
    long_details = "x" * (CHECK_DETAILS_LIMIT + 500)
    cr = CheckResult(name="run", kind="sandbox", passed=True, attempt=1, details=long_details)
    assert len(cr.details) == CHECK_DETAILS_LIMIT
    assert cr.details.endswith(TRUNCATION_MARKER)


def test_tool_result_preview_truncated_not_rejected() -> None:
    t = ToolLogEntry(
        tool_name="t",
        tool_call_id="c",
        args={},
        risk_class="read_only",
        allowed=True,
        result_preview="y" * (TOOL_PREVIEW_LIMIT + 100),
        iteration=0,
    )
    assert len(t.result_preview) == TOOL_PREVIEW_LIMIT
    assert t.result_preview.endswith(TRUNCATION_MARKER)


def test_check_attempt_min_one() -> None:
    with pytest.raises(ValidationError):
        CheckResult(name="r", kind="static", passed=True, attempt=0, details="")


# ---------------------------------------------------------------------------
# 1.3 WorkerResult / ReviewVerdict / HumanDecision
# ---------------------------------------------------------------------------


def test_worker_result_completed_ok() -> None:
    wr = WorkerResult(status="completed", output="готово", blocked_reason=None)
    assert wr.blocked_reason is None


def test_worker_result_completed_with_reason_rejected() -> None:
    with pytest.raises(ValidationError):
        WorkerResult(status="completed", output="x", blocked_reason="не должно быть")


def test_worker_result_blocked_requires_reason() -> None:
    with pytest.raises(ValidationError):
        WorkerResult(status="blocked", output="x", blocked_reason=None)
    with pytest.raises(ValidationError):
        WorkerResult(status="blocked", output="x", blocked_reason="   ")


def test_worker_result_blocked_ok() -> None:
    wr = WorkerResult(status="blocked", output="x", blocked_reason="нет docker")
    assert wr.blocked_reason == "нет docker"


def test_review_verdict_approved_ok_without_issues() -> None:
    v = ReviewVerdict(approved=True, summary="всё хорошо", issues=[])
    assert v.issues == []


def test_review_verdict_rejected_requires_issues() -> None:
    with pytest.raises(ValidationError):
        ReviewVerdict(approved=False, summary="нет", issues=[])
    assert ReviewVerdict(approved=False, summary="нет", issues=["ошибка 1"]).issues


def test_human_decision_approve_xor_feedback() -> None:
    assert HumanDecision(approved=True).feedback is None
    with pytest.raises(ValidationError):
        HumanDecision(approved=True, feedback="лишняя правка")
    with pytest.raises(ValidationError):
        HumanDecision(approved=False, feedback=None)
    with pytest.raises(ValidationError):
        HumanDecision(approved=False, feedback="   ")
    assert HumanDecision(approved=False, feedback="исправь").feedback == "исправь"


def test_extra_forbid_on_models() -> None:
    with pytest.raises(ValidationError):
        WorkerResult(status="completed", output="x", extra=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        Artifact(path="a.txt", action="created", size_bytes=1, bogus=True)  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# 1.4 add_budget
# ---------------------------------------------------------------------------


def test_add_budget_sums() -> None:
    left = BudgetCounters(
        manager_calls=1, worker_calls=2, tool_calls=3, input_tokens=4, output_tokens=5
    )
    right = BudgetCounters(
        manager_calls=0, worker_calls=1, tool_calls=1, input_tokens=10, output_tokens=20
    )
    s = add_budget(left, right)
    assert s == BudgetCounters(
        manager_calls=1, worker_calls=3, tool_calls=4, input_tokens=14, output_tokens=25
    )


@pytest.mark.parametrize("left_is_none", [True, False])
@pytest.mark.parametrize("right_is_none", [True, False])
def test_add_budget_none_sides(left_is_none: bool, right_is_none: bool) -> None:
    left = BudgetCounters(manager_calls=2) if not left_is_none else None
    right = BudgetCounters(worker_calls=3) if not right_is_none else None
    s = add_budget(left, right)
    assert s.manager_calls == (2 if not left_is_none else 0)
    assert s.worker_calls == (3 if not right_is_none else 0)
    if left_is_none and right_is_none:
        assert s == BudgetCounters()


def test_add_budget_does_not_mutate_inputs() -> None:
    left = BudgetCounters(manager_calls=1)
    right = BudgetCounters(worker_calls=1)
    before = (
        left.manager_calls,
        left.worker_calls,
        right.manager_calls,
        right.worker_calls,
    )
    s = add_budget(left, right)
    assert s is not left and s is not right
    assert (
        left.manager_calls,
        left.worker_calls,
        right.manager_calls,
        right.worker_calls,
    ) == before


def test_add_budget_returns_delta_accumulated() -> None:
    """Сценарий этапа 4: узлы возвращают Дельты, редьюсер копит."""
    acc: BudgetCounters | None = None
    for delta in (
        BudgetCounters(manager_calls=1),
        BudgetCounters(worker_calls=1, input_tokens=10),
        BudgetCounters(worker_calls=1, output_tokens=5),
    ):
        acc = add_budget(acc, delta)
    assert acc == BudgetCounters(manager_calls=1, worker_calls=2, input_tokens=10, output_tokens=5)


# ---------------------------------------------------------------------------
# 1.6 Хелперы
# ---------------------------------------------------------------------------


def test_latest_attempt_returns_max_slice() -> None:
    results = [
        CheckResult(name="a", kind="static", passed=False, attempt=1, details="e1"),
        CheckResult(name="b", kind="static", passed=False, attempt=2, details="e2"),
        CheckResult(name="a", kind="static", passed=True, attempt=3, details="ok"),
        CheckResult(name="b", kind="static", passed=True, attempt=3, details="ok"),
    ]
    latest = latest_attempt(results)
    assert [r.name for r in latest] == ["a", "b"]
    assert all(r.attempt == 3 for r in latest)


def test_latest_attempt_empty() -> None:
    assert latest_attempt([]) == []


def test_start_revision_updates_both_counters_and_status() -> None:
    state = initial_state("t", human_review_enabled=False)
    state["revision_count"] = 2
    state["tool_iterations"] = 5
    state["status"] = "executing"
    snapshot = dict(state)
    update = start_revision(state)
    assert update == {"revision_count": 3, "tool_iterations": 0, "status": "reworking"}
    # state не мутирован
    assert state == snapshot


def test_start_revision_from_zero() -> None:
    state = initial_state("t", human_review_enabled=False)
    expected = {"revision_count": 1, "tool_iterations": 0, "status": "reworking"}
    assert start_revision(state) == expected


def test_initial_state_defaults() -> None:
    s = initial_state("текст задачи", human_review_enabled=True, run_id="fixed-id")
    assert s["run_id"] == "fixed-id"
    assert s["task_description"] == "текст задачи"
    assert s["manager_plan"] is None
    assert s["worker_output"] == ""
    assert s["messages"] == []
    assert s["tool_messages"] == []
    assert s["test_results"] == []
    assert s["artifacts"] == []
    assert s["warnings"] == []
    assert s["errors"] == []
    assert s["human_feedback"] is None
    assert s["review_approved"] is False
    assert s["review_required"] is False
    assert s["human_review_enabled"] is True
    assert s["action_allowed"] is True
    assert s["policy_reason"] == ""
    # S1: до менеджера тип действия отсутствует — дефолт-обход review запрещён.
    assert s["critical_action_type"] is None
    assert s["revision_count"] == 0
    assert s["tool_iterations"] == 0
    assert s["status"] == "planning"
    assert s["budget"] == BudgetCounters()
    assert s["final_verdict"] is None


def test_initial_state_run_ids_unique() -> None:
    a = initial_state("t", human_review_enabled=False)
    b = initial_state("t", human_review_enabled=False)
    assert a["run_id"] != b["run_id"]
    assert len(a["run_id"]) == 32  # uuid4().hex


# ---------------------------------------------------------------------------
# 1.5 Контракт редьюсеров 1:1
# ---------------------------------------------------------------------------


def test_reducer_contract() -> None:
    hints = get_type_hints(RunState, include_extras=True)
    expected_reducers: dict[str, Callable[..., object]] = {
        "messages": add_messages,
        "tool_messages": operator.add,
        "test_results": operator.add,
        "artifacts": operator.add,
        "warnings": operator.add,
        "budget": add_budget,
    }
    for name, reducer in expected_reducers.items():
        hint = hints[name]
        assert get_origin(hint) is Annotated, f"{name} должен быть Annotated"
        metadata = get_args(hint)[1:]
        assert reducer in metadata, f"{name}: редьюсер {reducer!r} не найден среди {metadata!r}"
    # У остальных полей редьюсеров НЕТ.
    for name in set(hints) - set(expected_reducers):
        assert get_origin(hints[name]) is not Annotated, f"{name} не должен иметь редьюсер"


def test_run_state_has_all_spec_fields() -> None:
    hints = get_type_hints(RunState, include_extras=True)
    assert set(hints) == {
        "run_id",
        "task_description",
        "manager_plan",
        "worker_output",
        "messages",
        "tool_messages",
        "test_results",
        "artifacts",
        "warnings",
        "errors",
        "human_feedback",
        "review_approved",
        "review_required",
        "human_review_enabled",
        "action_allowed",
        "policy_reason",
        "critical_action_type",
        "revision_count",
        "tool_iterations",
        "status",
        "budget",
        "final_verdict",
    }


# ---------------------------------------------------------------------------
# 1.9 TypeAdapter(RunState)
# ---------------------------------------------------------------------------


def test_type_adapter_validates_valid_state() -> None:
    ta = TypeAdapter(RunState)
    out = ta.validate_python(_fixture("valid_state.json"))
    assert isinstance(out, dict)
    assert out["run_id"] == "test-run-0001"


def test_type_adapter_rejects_wrong_types() -> None:
    ta = TypeAdapter(RunState)
    bad = _fixture("valid_state.json")
    bad["revision_count"] = "x"
    with pytest.raises(ValidationError):
        ta.validate_python(bad)
    bad2 = _fixture("valid_state.json")
    bad2["status"] = "foo"
    with pytest.raises(ValidationError):
        ta.validate_python(bad2)


# ---------------------------------------------------------------------------
# 1.9 Сериализация чекпоинтером (serde MemorySaver)
# ---------------------------------------------------------------------------


def _full_state() -> RunState:
    return RunState(
        run_id="serde-probe",
        task_description="Собрать скрипт суммирования csv",
        human_review_enabled=False,
        status="done",
        worker_output="код написан",
        manager_plan=_plan(),
        tool_messages=[
            ToolLogEntry(
                tool_name="write_file",
                tool_call_id="call_1",
                args={"path": "sum_price.py"},
                risk_class="local_write",
                allowed=True,
                result_preview="written",
                iteration=0,
            )
        ],
        test_results=[
            CheckResult(name="run", kind="sandbox", passed=True, attempt=1, details="ok")
        ],
        artifacts=[Artifact(path="sum_price.py", action="created", size_bytes=12, sha256="abc")],
        budget=BudgetCounters(manager_calls=1, worker_calls=1, tool_calls=1),
        final_verdict=ReviewVerdict(approved=True, summary="ok", issues=[]),
    )


def test_serde_roundtrip_default_memorysaver() -> None:
    """Дефолтный serde MemorySaver: типы восстанавливаются БЕЗ ПОТЕРИ.

    1.3b: наличие warning о незарегистрированных типах НЕ проверяем —
    это поведение чужой библиотеки (langgraph-checkpoint), оно меняется
    между версиями; round-trip сам по себе и есть контракт.
    """
    from langgraph.checkpoint.memory import MemorySaver

    serde = MemorySaver().serde
    state = _full_state()
    data = serde.dumps_typed(state)
    back = serde.loads_typed(data)

    # Типы восстановлены без потерь.
    assert isinstance(back["manager_plan"], ManagerPlan)
    assert back["manager_plan"] == state["manager_plan"]
    assert isinstance(back["artifacts"][0], Artifact)
    assert back["artifacts"] == state["artifacts"]
    assert isinstance(back["test_results"][0], CheckResult)
    assert back["test_results"] == state["test_results"]
    assert isinstance(back["tool_messages"][0], ToolLogEntry)
    assert back["tool_messages"] == state["tool_messages"]
    assert isinstance(back["budget"], BudgetCounters)
    assert back["budget"] == state["budget"]
    assert isinstance(back["final_verdict"], ReviewVerdict)
    assert back["final_verdict"] == state["final_verdict"]


def test_serde_roundtrip_with_allowlist_no_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Официальный механизм: JsonPlusSerializer(allowed_msgpack_modules=...).

    Показывает, КАК убрать warning (используется в checkpointing на этапе 5).
    1.3a: независимость от порядка тестов — langgraph дедуплицирует warning
    на set jsonplus._warned_unregistered_types (модульная переменная, один
    раз на процесс); сбрасываем его ПЕРЕД прогоном, чтобы «warning нет» не
    стало ложным следствием warning, выпущенного другим тестом ранее.
    """
    import logging

    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.checkpoint.serde import jsonplus as jsonplus_mod
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    # 1.3a: сброс дедуп-сетки langgraph (по исходнику jsonplus.py:
    # _warn_once пишет warning, только если ключ ещё не в _warned_unregistered_types).
    jsonplus_mod._warned_unregistered_types.clear()

    serde = JsonPlusSerializer(allowed_msgpack_modules=list(STATE_SERDE_TYPES))
    state = _full_state()
    with caplog.at_level(logging.WARNING, logger="langgraph.checkpoint.serde.jsonplus"):
        data = serde.dumps_typed(state)
        back = serde.loads_typed(data)

    assert back["manager_plan"] == state["manager_plan"]
    assert back["budget"] == state["budget"]
    assert not any("unregistered type" in r.message for r in caplog.records)

    # И через MemorySaver(serde=...) — так будет на этапе 5.
    saver = MemorySaver(serde=serde)
    data2 = saver.serde.dumps_typed(state)
    assert saver.serde.loads_typed(data2)["manager_plan"] == state["manager_plan"]


# ---------------------------------------------------------------------------
# 1.2 STATE_SERDE_TYPES покрывает все модели state.py
# ---------------------------------------------------------------------------


def test_state_serde_types_covers_all_models() -> None:
    """1.2: новая BaseModel в app.state не должна забываться в allowlist.

    Собираем ВСЕ подклассы BaseModel, объявленные в app.state (по
    __module__), и требуем точного совпадения с STATE_SERDE_TYPES:
    по контракту все модели state.py попадают в RunState (в т.ч. вложенные).
    """
    import app.state as state_mod

    declared = {
        name
        for name, obj in vars(state_mod).items()
        if not name.startswith("_")
        and isinstance(obj, type)
        and issubclass(obj, BaseModel)
        and obj is not BaseModel
        and getattr(obj, "__module__", None) == "app.state"
    }
    allowlisted = {c.__name__ for c in STATE_SERDE_TYPES}
    assert declared == allowlisted, (
        f"STATE_SERDE_TYPES рассинхронизировался: забыты {sorted(declared - allowlisted)}, "
        f"лишние {sorted(allowlisted - declared)}"
    )
