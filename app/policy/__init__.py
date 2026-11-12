"""Политика доступа: классификация риска и решение о human review.

Экспорт (ЭТАП 3): :class:`PolicyDecision` и :func:`decide` — единственная
точка входа; детали (таблица правил, обоснование risk_class) — в
:mod:`app.policy.risk`.
"""

from app.policy.risk import PolicyDecision, decide

__all__ = ["PolicyDecision", "decide"]
