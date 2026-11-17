"""Дефолтный реестр инструментов (ЭТАП 4A).

``build_default_registry`` регистрирует ТОЛЬКО три fs-инструмента
(app/tools/fs.py): read_file / list_files (read_only) и write_file
(local_write); risk_class и requires_network — из самих классов (реестр
берёт их из ToolSpec, а тот — единственная точка, где они фиксируются).

RunInSandboxTool НЕ регистрируется до этапа 6: это заглушка, всегда
бросающая NotImplementedError (app/tools/shell.py) — в графе она только
тратила бы tool-итерации на гарантированный сбой; реальный прогон в
Docker появляется в app/sandbox/runner.py (этап 6), и к тому моменту
реестр будет дополнен.
"""

from __future__ import annotations

from pathlib import Path

from app.tools.fs import ListFilesTool, ReadFileTool, WriteFileTool
from app.tools.registry import ToolRegistry, ToolSpec

__all__ = ["build_default_registry"]


def build_default_registry(work_dir: Path) -> ToolRegistry:
    """Реестр с тремя fs-инструментами; ``work_dir`` — корень их IO.

    Имена/риск-классы/сеть берутся из классов инструментов (``.name`` /
    ``.risk_class`` / ``.requires_network``): реестр не дублирует их
    литералами (``ToolRegistry.add`` сверяет ``spec.name == tool.name``).
    """
    tools = (
        ReadFileTool(work_dir=work_dir),
        ListFilesTool(work_dir=work_dir),
        WriteFileTool(work_dir=work_dir),
    )
    registry = ToolRegistry()
    for tool in tools:
        registry.add(
            ToolSpec(
                name=tool.name,
                description=tool.description,
                risk_class=tool.risk_class,
                requires_network=tool.requires_network,
                tool=tool,
            )
        )
    return registry
