"""Тесты дефолтного реестра (ЭТАП 4A): build_default_registry."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.tools.defaults import build_default_registry
from app.tools.registry import ToolRegistry


def test_registry_contains_exactly_three_fs_tools(tmp_path: Path) -> None:
    registry: ToolRegistry = build_default_registry(tmp_path)
    names = {spec.name for spec in registry.specs()}
    assert names == {"read_file", "list_files", "write_file"}
    assert len(registry) == 3


def test_run_in_sandbox_not_registered(tmp_path: Path) -> None:
    """RunInSandboxTool НЕ регистрируется до этапа 6 (заглушка тратила бы
    tool-итерации на гарантированный NotImplementedError)."""
    registry = build_default_registry(tmp_path)
    names = {spec.name for spec in registry.specs()}
    assert "run_in_sandbox" not in names


@pytest.mark.parametrize(
    "name,expected_risk",
    [
        ("read_file", "read_only"),
        ("list_files", "read_only"),
        ("write_file", "local_write"),
    ],
)
def test_risk_classes(tmp_path: Path, name: str, expected_risk: str) -> None:
    registry = build_default_registry(tmp_path)
    spec = registry.get(name)
    assert spec is not None
    assert spec.risk_class == expected_risk
    assert spec.requires_network is False


def test_all_tools_share_work_dir(tmp_path: Path) -> None:
    """work_dir — pydantic-поле fs-инструментов (у BaseTool его нет в типах)."""
    registry = build_default_registry(tmp_path)
    for tool in registry.all():
        assert tool.work_dir == tmp_path  # type: ignore[attr-defined]


def test_registry_is_fresh_each_call(tmp_path: Path) -> None:
    a = build_default_registry(tmp_path)
    b = build_default_registry(tmp_path)
    assert a is not b
    assert {s.name for s in a.specs()} == {s.name for s in b.specs()}


@pytest.mark.parametrize("name", ["read_file", "list_files", "write_file"])
def test_spec_name_matches_tool_name(tmp_path: Path, name: str) -> None:
    registry = build_default_registry(tmp_path)
    spec = registry.get(name)
    assert spec is not None
    assert spec.name == spec.tool.name
    assert registry.get("nope") is None
