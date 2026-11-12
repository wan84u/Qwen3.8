"""Тесты политики доступа (ЭТАП 3, 3.4 / 3.6).

Полная матрица 5 action_type x 4 risk_class x 2 human_review_enabled = 40
кейсов; таблица решений в README совпадает с этим файлом 1:1.
Плюс: normal_execution + external_write при review=True -> review_required
(менеджер не занизит риск, решение (б)); чистота функции (два вызова ->
равный результат, аргументы не мутируются).
"""

from __future__ import annotations

import itertools

import pytest

from app.policy import PolicyDecision, decide
from app.state import CriticalActionType, RiskClass

ACTION_TYPES: tuple[CriticalActionType, ...] = (
    "concept_review",
    "paid_action_review",
    "external_service_review",
    "large_code_review",
    "normal_execution",
)
RISK_CLASSES: tuple[RiskClass, ...] = ("read_only", "local_write", "external_write", "paid")


def _expected(
    action_type: CriticalActionType, risk_class: RiskClass, human_review_enabled: bool
) -> tuple[bool, bool]:
    """Ожидаемая пара (allowed, review_required) — 4 правила решения 3.4."""
    restricted = risk_class in ("paid", "external_write")
    if restricted and not human_review_enabled:
        return (False, False)  # правило 1
    if restricted:
        return (True, True)  # правило 2 (независимо от action_type)
    if action_type == "normal_execution":
        return (True, False)  # правило 3
    return (True, human_review_enabled)  # правило 4


@pytest.mark.parametrize(
    ("action_type", "risk_class", "human_review_enabled"),
    list(itertools.product(ACTION_TYPES, RISK_CLASSES, (False, True))),
    ids=lambda v: str(v).replace("False", "F").replace("True", "T"),
)
def test_policy_matrix_40_cases(
    action_type: CriticalActionType, risk_class: RiskClass, human_review_enabled: bool
) -> None:
    """40 кейсов: таблица 1:1 с README."""
    decision = decide(action_type, risk_class, human_review_enabled)
    allowed, review_required = _expected(action_type, risk_class, human_review_enabled)
    assert decision.allowed is allowed
    assert decision.review_required is review_required
    assert decision.action_type == action_type
    assert isinstance(decision.reason, str) and decision.reason


def test_normal_execution_external_write_requires_review() -> None:
    """Ключевой кейс (б): normal_execution + external_write, review=True ->
    allowed=True, review_required=True (менеджер не занизил риск)."""
    d = decide("normal_execution", "external_write", True)
    assert d.allowed is True
    assert d.review_required is True


def test_normal_execution_paid_denied_without_review() -> None:
    """normal_execution + paid при review=False -> deny по risk_class."""
    d = decide("normal_execution", "paid", False)
    assert d.allowed is False
    assert d.review_required is False


def test_normal_execution_local_write_never_needs_review() -> None:
    d_off = decide("normal_execution", "local_write", False)
    d_on = decide("normal_execution", "local_write", True)
    assert (d_off.allowed, d_off.review_required) == (True, False)
    assert (d_on.allowed, d_on.review_required) == (True, False)


@pytest.mark.parametrize("human_review_enabled", [False, True], ids=["F", "T"])
def test_critical_types_follow_review_flag(
    human_review_enabled: bool,
) -> None:
    """Правило 4: non-normal action_type с read_only/local_write ->
    review_required = human_review_enabled (не зависит от флага при
    read_only/local_write только через это правило)."""
    for action_type in ("concept_review", "large_code_review"):
        for risk_class in ("read_only", "local_write"):
            d = decide(action_type, risk_class, human_review_enabled)
            assert d.allowed is True
            assert d.review_required is human_review_enabled


def test_decide_is_pure() -> None:
    """Чистая функция: два вызова с одинаковыми аргументами -> равный
    результат; PolicyDecision frozen (мутация невозможна)."""
    args: tuple[tuple[CriticalActionType, RiskClass, bool], ...] = (
        ("external_service_review", "paid", True),
        ("normal_execution", "read_only", False),
        ("large_code_review", "local_write", True),
    )
    for action_type, risk_class, flag in args:
        first = decide(action_type, risk_class, flag)
        second = decide(action_type, risk_class, flag)
        assert first == second
        assert first is not second  # новый объект, а не кэш
    d = decide("paid_action_review", "paid", True)
    with pytest.raises(AttributeError):
        d.allowed = False  # type: ignore[misc]  # frozen: mypy знает, но мы проверяем runtime


def test_policy_decision_is_frozen_and_typed() -> None:
    d = decide("concept_review", "read_only", True)
    assert isinstance(d, PolicyDecision)
    assert d.action_type == "concept_review"
    fields = type(d).__dataclass_fields__
    assert set(fields) == {"allowed", "review_required", "reason", "action_type"}
