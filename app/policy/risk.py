"""Политика доступа (ЭТАП 3): решение о разрешении и human review.

Единый источник истины: :func:`app.policy.risk.decide`. Policy смотрит
на ``risk_class`` (из реестра инструментов, НЕ из оценки менеджера —
решение (б)) в первую очередь, ``action_type`` — вторично.
``human_review_enabled`` — из config/CLI (однажды на прогон).

Ограничения зависимостей (acyclic):
  * ``app.policy.risk`` импортирует ``CriticalActionType`` / ``RiskClass``
    из ``app.state`` (Literal-типы, без pydantic-моделей);
  * НЕ импортирует ``app.agents`` / ``app.tools`` / ``app.graph`` —
    policy чистая функция от (action_type, risk_class, human_review_enabled);
    узлы графа (этап 4) вызывают её.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.state import CriticalActionType, RiskClass

__all__ = ["PolicyDecision", "decide"]

#: Риск-классы, которые всегда требуют human review (если включён) или
#: отказ (если выключен), НЕЗАВИСИМО от action_type (решение 3.4, правило 1/2).
_RESTRICTED_RISK_CLASSES: frozenset[RiskClass] = frozenset({"paid", "external_write"})


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """Результат :func:`decide`.

    ``allowed=False`` -> tools_node НЕ исполняет tool_call и возвращает
    ToolMessage с отказом (этап 4). ``review_required=True`` -> граф
    останавливается на ``human_review_node`` (этап 4/5).
    """

    allowed: bool
    review_required: bool
    reason: str
    action_type: CriticalActionType


def decide(
    action_type: CriticalActionType,
    risk_class: RiskClass,
    human_review_enabled: bool,
) -> PolicyDecision:
    """Решение политики (чистая функция, 4 правила в порядке применения).

    Правила (решение 3.4, таблица в README, тесты 5x4x2=40):
      1) risk_class in {paid, external_write} и human_review_enabled=False
         -> allowed=False, review_required=False.
      2) risk_class in {paid, external_write} и human_review_enabled=True
         -> allowed=True, review_required=True (НЕЗАВИСИМО от action_type,
         включая normal_execution — менеджер не может занизить риск).
      3) action_type=normal_execution (risk_class read_only/local_write)
         -> allowed=True, review_required=False.
      4) иначе: allowed=True, review_required=human_review_enabled.

    Чистота: две одинаковые пары аргументов дают равный результат;
    аргументы не мутируются (Literal/bool — неизменяемые).
    """
    if risk_class in _RESTRICTED_RISK_CLASSES and not human_review_enabled:
        return PolicyDecision(
            allowed=False,
            review_required=False,
            reason=f"risk_class={risk_class} запрещён при human_review_enabled=False",
            action_type=action_type,
        )
    if risk_class in _RESTRICTED_RISK_CLASSES:
        return PolicyDecision(
            allowed=True,
            review_required=True,
            reason=f"risk_class={risk_class} требует human review (action_type={action_type})",
            action_type=action_type,
        )
    if action_type == "normal_execution":
        return PolicyDecision(
            allowed=True,
            review_required=False,
            reason=f"normal_execution + risk_class={risk_class}: без review",
            action_type=action_type,
        )
    return PolicyDecision(
        allowed=True,
        review_required=human_review_enabled,
        reason=f"action_type={action_type}, risk_class={risk_class}, "
        f"human_review_enabled={human_review_enabled}",
        action_type=action_type,
    )
