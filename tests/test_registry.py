"""Тесты реестра инструментов (ЭТАП 3, 3.1 / 3.6).

Проверяем контракты: add/get/all/specs, дубли и несовпадение имён,
``all() -> list[BaseTool]``, ``specs() -> list[ToolSpec]``,
``get(несуществующего) -> None``. Реестр НЕ исполняет инструменты
(исполнение — tools_node, этап 4).
"""

from __future__ import annotations

from langchain_core.tools import BaseTool

from app.state import RiskClass
from app.tools.registry import ToolRegistry, ToolSpec


class _Stub(BaseTool):
    """Минимальный BaseTool-заглушка для тестов (имя — pydantic-поле)."""

    name: str = "stub"
    description: str = "stub tool"
    risk_class: RiskClass = "read_only"
    requires_network: bool = False

    def _run(self, x: str = "") -> str:
        return f"stub:{x}"


def _make_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.add(
        ToolSpec(
            name="read_file",
            description="read",
            risk_class="read_only",
            requires_network=False,
            tool=_Stub(name="read_file"),
        )
    )
    registry.add(
        ToolSpec(
            name="write_file",
            description="write",
            risk_class="local_write",
            requires_network=False,
            tool=_Stub(name="write_file"),
        )
    )
    return registry


def test_add_get_all_specs() -> None:
    registry = _make_registry()
    assert len(registry) == 2
    spec = registry.get("read_file")
    assert spec is not None
    assert spec.name == "read_file"
    assert spec.risk_class == "read_only"
    assert spec.requires_network is False
    assert isinstance(spec.tool, BaseTool)
    assert spec.tool.name == "read_file"

    tools = registry.all()
    assert len(tools) == 2
    assert all(isinstance(t, BaseTool) for t in tools)
    assert [t.name for t in tools] == ["read_file", "write_file"]

    specs = registry.specs()
    assert len(specs) == 2
    assert all(isinstance(s, ToolSpec) for s in specs)
    assert [s.name for s in specs] == ["read_file", "write_file"]


def test_get_missing_returns_none() -> None:
    assert _make_registry().get("nonexistent") is None


def test_all_and_specs_return_copies() -> None:
    registry = _make_registry()
    a1, a2 = registry.all(), registry.specs()
    a1.append(_Stub())
    a2.append(
        ToolSpec(
            name="x",
            description="x",
            risk_class="read_only",
            requires_network=False,
            tool=_Stub(name="x"),
        )
    )
    assert len(registry.all()) == 2 and len(registry.specs()) == 2


def test_duplicate_name_rejected() -> None:
    registry = _make_registry()
    try:
        registry.add(
            ToolSpec(
                name="read_file",
                description="dup",
                risk_class="read_only",
                requires_network=False,
                tool=_Stub(name="read_file"),
            )
        )
    except ValueError as exc:
        assert "duplicate" in str(exc)
    else:
        raise AssertionError("duplicate name was accepted")


def test_name_mismatch_rejected() -> None:
    registry = ToolRegistry()
    try:
        registry.add(
            ToolSpec(
                name="read_file",
                description="mismatch",
                risk_class="read_only",
                requires_network=False,
                tool=_Stub(name="other_name"),
            )
        )
    except ValueError as exc:
        assert "does not match" in str(exc)
    else:
        raise AssertionError("name mismatch was accepted")


def test_empty_name_rejected() -> None:
    registry = ToolRegistry()
    try:
        registry.add(
            ToolSpec(
                name="",
                description="empty",
                risk_class="read_only",
                requires_network=False,
                tool=_Stub(name=""),
            )
        )
    except ValueError as exc:
        assert "non-empty" in str(exc)
    else:
        raise AssertionError("empty name was accepted")


def test_registry_does_not_execute_tools() -> None:
    """Реестр — только спецификации: у него нет execute/run/invoke."""
    registry = _make_registry()
    for attr in ("execute", "run", "invoke"):
        assert not hasattr(registry, attr)
