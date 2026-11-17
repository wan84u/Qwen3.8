"""Статические тесты импортов (ЭТАП 2: агенты; ЭТАП 3: tools/policy).

Агенты тонкие: manager.py и worker.py не импортируют друг друга и не тянут
app.tools / app.policy / app.graph (инструменты приходят снаружи, реестр —
этап 3). Инструменты и policy автономны: не тянут app.agents / app.graph
(policy также не тянет app.tools). Проверяем по AST исходников, а не по
поведению в рантайме.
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


@pytest.mark.parametrize("filename", ["manager.py", "worker.py"])
def test_agents_use_shared_text_module(filename: str) -> None:
    """P3/P4: оба агента берут утилиты текста из общего app.agents._text."""
    names = _imported_names(AGENTS_DIR / filename)
    assert any(n == "app.agents._text" or n.startswith("app.agents._text.") for n in names), (
        f"{filename} не импортирует общий модуль app.agents._text"
    )


def test_text_module_is_standalone() -> None:
    """_text.py не тянет manager/worker (иначе круговая зависимость)."""
    names = _imported_names(AGENTS_DIR / "_text.py")
    leaked = sorted(
        n for n in names if n.startswith("app.agents.manager") or n.startswith("app.agents.worker")
    )
    assert not leaked, f"_text.py импортирует агентов: {leaked}"


# ---------------------------------------------------------------------------
# ЭТАП 3: инструменты и policy не тянут агентов/граф (3.6 test_static).
# ---------------------------------------------------------------------------

TOOLS_DIR = Path(__file__).parents[1] / "app" / "tools"
POLICY_DIR = Path(__file__).parents[1] / "app" / "policy"


@pytest.mark.parametrize(
    ("directory", "filename", "banned"),
    [
        (TOOLS_DIR, "fs.py", ("app.agents", "app.graph")),
        (TOOLS_DIR, "shell.py", ("app.agents", "app.graph")),
        (TOOLS_DIR, "registry.py", ("app.agents", "app.graph")),
        (POLICY_DIR, "risk.py", ("app.agents", "app.tools", "app.graph")),
    ],
)
def test_stage3_imports_are_clean(directory: Path, filename: str, banned: tuple[str, ...]) -> None:
    """fs/shell/registry не импортируют app.agents/app.graph;
    policy/risk.py — app.agents/app.tools/app.graph (полные пути, как в
    этапе 2: сегмент 'tools' ловит только 'app.tools', не langchain_core.tools)."""
    names = _imported_names(directory / filename)
    leaked = sorted(n for n in names for ban in banned if n == ban or n.startswith(ban + "."))
    assert not leaked, f"{directory.name}/{filename} импортирует запрещённое: {leaked}"


def test_policy_init_only_exports_decision() -> None:
    """app/policy/__init__.py — только реэкспорт (без агентов/графа/тулзов)."""
    names = _imported_names(POLICY_DIR / "__init__.py")
    banned = ("app.agents", "app.tools", "app.graph")
    leaked = sorted(n for n in names for ban in banned if n == ban or n.startswith(ban + "."))
    assert not leaked, f"policy/__init__.py импортирует запрещённое: {leaked}"


# ---------------------------------------------------------------------------
# ЭТАП 4A: чистое разделение graph / state / policy / agents / tools / sandbox
# ---------------------------------------------------------------------------

APP_DIR = Path(__file__).parents[1] / "app"
GRAPH_DIR = APP_DIR / "graph"
SANDBOX_DIR = APP_DIR / "sandbox"


@pytest.mark.parametrize(
    ("directory", "filename", "banned"),
    [
        # state/policy/agents/tools не смотрят на graph (единое направление).
        (APP_DIR, "state.py", ("app.graph",)),
        (POLICY_DIR, "risk.py", ("app.graph",)),
        (APP_DIR / "agents", "manager.py", ("app.graph",)),
        (APP_DIR / "agents", "worker.py", ("app.graph",)),
        (TOOLS_DIR, "registry.py", ("app.graph",)),
        (TOOLS_DIR, "defaults.py", ("app.graph", "app.agents", "app.sandbox")),
    ],
)
def test_stage4a_lower_layers_do_not_import_graph(
    directory: Path, filename: str, banned: tuple[str, ...]
) -> None:
    """Нижние слои не тянут app.graph (граф собирается над ними, 4B)."""
    names = _imported_names(directory / filename)
    leaked = sorted(n for n in names for ban in banned if n == ban or n.startswith(ban + "."))
    assert not leaked, f"{directory.name}/{filename} импортирует запрещённое: {leaked}"


@pytest.mark.parametrize(
    ("filename", "banned"),
    [
        # routes: только langchain_core.messages + app.state + stdlib.
        ("routes.py", ("app.agents", "app.tools", "app.sandbox", "app.policy", "config")),
        # static_check: stdlib + app.state (check_relative_path/Artifact).
        ("static_check.py", ("app.agents", "app.tools", "app.sandbox", "app.policy", "config")),
    ],
)
def test_graph_pure_modules_imports(filename: str, banned: tuple[str, ...]) -> None:
    """app.graph.routes / app.graph.static_check — чистые модули (4A)."""
    names = _imported_names(GRAPH_DIR / filename)
    leaked = sorted(n for n in names for ban in banned if n == ban or n.startswith(ban + "."))
    assert not leaked, f"graph/{filename} импортирует запрещённое: {leaked}"


def test_sandbox_protocol_imports_only_stdlib_and_state() -> None:
    """app.sandbox.protocol — только stdlib и app.state (без Docker-клиента)."""
    names = _imported_names(SANDBOX_DIR / "protocol.py")
    banned = (
        "app.agents",
        "app.tools",
        "app.graph",
        "app.policy",
        "config",
        "docker",
    )
    leaked = sorted(n for n in names for ban in banned if n == ban or n.startswith(ban + "."))
    assert not leaked, f"sandbox/protocol.py импортирует запрещённое: {leaked}"
