"""Реестр инструментов (ЭТАП 3, решение (в)).

``ToolRegistry`` хранит :class:`ToolSpec` (метаданные риска + готовый
``BaseTool``) и отдаёт ``BaseTool`` для ``bind_tools`` (Рабочий) и
спецификации — для ``tools_node`` (этап 4). Реестр НЕ исполняет
инструменты: исполнение — только через ``tools_node`` после policy
(каждый вызов проходит :func:`app.policy.risk.decide`).

Ограничения зависимостей (acyclic):
  * ``app.tools`` НЕ импортирует ``app.agents`` / ``app.graph`` —
    инструменты приходят в агента извне как ``Sequence[BaseTool]``;
  * ``app.tools`` НЕ импортирует ``app.policy`` — риск-классы приходят
    из ``app.state`` (Literal), policy смотрит на ``spec.risk_class``;
  * ``app.state`` НЕ импортирует ``app.tools`` (единое направление).
"""

from __future__ import annotations

from dataclasses import dataclass

from langchain_core.tools import BaseTool

from app.state import RiskClass

__all__ = ["ToolSpec", "ToolRegistry"]


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Один инструмент + метаданные риска (реестр, а не исполнение).

    ``name`` обязан совпадать с ``spec.tool.name``: tools_node находит
    спецификацию по имени tool_call модели (проверено в ``add``).
    ``risk_class`` / ``requires_network`` — это ЕДИНСТВЕННЫЙ источник
    риска для policy; оценка менеджера (ManagerPlan.risk) доверию НЕ
    подлежит (решение (б)).
    """

    name: str
    description: str
    risk_class: RiskClass
    requires_network: bool
    tool: BaseTool


class ToolRegistry:
    """Неизменяемый после ``add`` набор инструментов.

    ``add`` запрещает дубли имена (иначе tool_call модели стал бы
    неоднозначным) и расхождение ``spec.name != spec.tool.name``.
    """

    def __init__(self) -> None:
        self._specs: dict[str, ToolSpec] = {}

    def add(self, spec: ToolSpec) -> None:
        """Добавляет спецификацию. Пустое имя или дубль — ``ValueError``."""
        if not spec.name.strip():
            raise ValueError(f"ToolSpec.name must be non-empty, got {spec.name!r}")
        if spec.name != spec.tool.name:
            raise ValueError(
                f"ToolSpec.name {spec.name!r} does not match "
                f"tool.name {spec.tool.name!r}; tools_node находит spec по имени tool_call"
            )
        if spec.name in self._specs:
            raise ValueError(f"duplicate tool name in registry: {spec.name!r}")
        self._specs[spec.name] = spec

    def all(self) -> list[BaseTool]:
        """Все инструменты для ``bind_tools`` (копия списка)."""
        return [spec.tool for spec in self._specs.values()]

    def get(self, name: str) -> ToolSpec | None:
        """Спецификация по имени tool_call; ``None`` для неизвестного имени."""
        return self._specs.get(name)

    def specs(self) -> list[ToolSpec]:
        """Все спецификации (копия списка; порядок = порядок ``add``)."""
        return list(self._specs.values())

    def __len__(self) -> int:
        return len(self._specs)
