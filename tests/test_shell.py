"""Тесты shell-инструмента (ЭТАП 3, 3.3' / 3.6).

``RunInSandboxTool`` — заглушка: бросает ``NotImplementedError`` с
понятным текстом (реальный прогон в Docker — этап 6).

ВАЖНО — расхождение в ТЗ этапа 3, зафиксировано здесь:
  * решение 3.3' (раздел «РЕШЕНИЯ, не обсуждаются»):
    ``risk_class="local_write"``, ``requires_network=False`` — исполнение
    только в Docker с --network none / ro rootfs / лимитами, без Docker —
    fail closed, внешнего эффекта нет; external_write/paid зарезервированы
    за инструментами с реальным внешним эффектом.
  * пункт 3.6 test_shell в том же ТЗ: «risk_class external_write;
    requires_network True» — противоречит 3.3'.
Реализовано и проверено решение 3.3' (явное решение с обоснованием,
повторено в HANDOFF); противоречие поднято в отчёте.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from langchain_core.tools import BaseTool

from app.tools.shell import SHELL_STUB_REASON, RunInSandboxTool


def test_run_in_sandbox_raises_not_implemented(tmp_path: Path) -> None:
    tool = RunInSandboxTool(work_dir=tmp_path)
    with pytest.raises(NotImplementedError) as excinfo:
        tool.invoke({"command": "echo hi"})
    assert "песочниц" in str(excinfo.value)
    assert "Docker" in str(excinfo.value)
    assert "fail closed" in str(excinfo.value)


def test_stub_reason_is_clear() -> None:
    assert "песочниц" in SHELL_STUB_REASON
    assert "Docker" in SHELL_STUB_REASON
    assert "fail closed" in SHELL_STUB_REASON


def test_run_in_sandbox_risk_metadata(tmp_path: Path) -> None:
    """3.3': риск — local_write, сети нет (обоснование — в shell.py/HANDOFF)."""
    tool = RunInSandboxTool(work_dir=tmp_path)
    assert isinstance(tool, BaseTool)
    assert tool.name == "run_in_sandbox"
    assert tool.risk_class == "local_write"
    assert tool.requires_network is False
