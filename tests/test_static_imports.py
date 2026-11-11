"""Статические тесты импортов агентов (ЭТАП 2, решение (в)).

Агенты тонкие: manager.py и worker.py не импортируют друг друга и не тянут
app.tools / app.policy / app.graph (инструменты приходят снаружи, реестр —
этап 3). Проверяем по AST исходников, а не по поведению в рантайме.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

AGENTS_DIR = Path(__file__).parents[1] / "app" / "agents"


def _imported_names(path: Path) -> set[str]:
    """Все имена модулей/объектов, упомянутые в import/FromImport."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                found.add(node.module)
            # `from . import prompts` / `from app.agents import prompts`
            for alias in node.names:
                found.add(alias.name)
    return found


@pytest.mark.parametrize(
    ("filename", "banned"),
    [
        ("manager.py", ("app.tools", "app.policy", "app.graph", "app.agents.worker")),
        ("worker.py", ("app.tools", "app.policy", "app.graph", "app.agents.manager")),
    ],
)
def test_agent_imports_are_clean(filename: str, banned: tuple[str, ...]) -> None:
    """Запрещены ПОЛНЫЕ пути модулей (сегмент 'tools' ловил бы langchain_core.tools)."""
    names = _imported_names(AGENTS_DIR / filename)
    leaked = sorted(n for n in names for ban in banned if n == ban or n.startswith(ban + "."))
    assert not leaked, f"{filename} импортирует запрещённое: {leaked}"


def test_fakes_do_not_import_app_modules() -> None:
    """fakes.py независим от прикладного кода (только langchain/pydantic)."""
    fakes = Path(__file__).parent / "fakes.py"
    names = _imported_names(fakes)
    leaked = sorted(n for n in names if n == "app" or n.startswith("app."))
    assert not leaked, f"fakes.py импортирует прикладное: {leaked}"
