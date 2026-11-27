"""Статические тесты импортов (ЭТАПЫ 2, 3, 4A и 4B: узлы и граф).

Этап 2 (агенты): ``manager.py`` и ``worker.py`` тонкие — не импортируют друг
друга и не тянут ``app.tools`` / ``app.policy`` / ``app.graph`` (инструменты
приходят снаружи как ``Sequence[BaseTool]``). Оба берут текстовые утилиты из
общего ``app.agents._text``.

Этап 3 (инструменты и policy): ``fs.py`` / ``shell.py`` / ``registry.py``
не тянут ``app.agents`` / ``app.graph``; ``policy/risk.py`` — также
``app.tools`` (policy — чистая функция от action_type/risk_class).

Этап 4A (основа графа): нижние слои (``state.py``, ``policy/risk.py``,
агенты, ``tools/*``) НЕ смотрят на ``app.graph``, а чистые модули графа
(``routes.py``, ``static_check.py``) и ``sandbox/protocol.py`` не тянут
агентов, инструменты, policy, ``config``, Docker.

Этап 4B-1 (узлы): ``app/graph/nodes.py`` — верхний слой сборки: ему
разрешены ``app.agents`` / ``app.tools`` / ``app.policy`` /
``app.sandbox.protocol`` / ``app.state`` / ``app.graph.*`` /
``langchain_core``, но НЕ ``config`` и НЕ ``app.storage`` (настройки
передаются аргументами фабрик ``make_*(...)``).

Всё проверяется по AST исходников, а не по поведению в рантайме.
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


@pytest.mark.parametrize(
    ("filename", "banned"),
    [
        # 4B-1: узлы — верхний слой, но не тянут config (настройки — аргументы
        # фабрик) и не тянут storage (SQLite — этап 7).
        ("nodes.py", ("config", "app.storage")),
    ],
)
def test_graph_nodes_do_not_import_config_or_storage(
    filename: str, banned: tuple[str, ...]
) -> None:
    """app/graph/nodes.py: зависимости передаются аргументами make_*(...)."""
    names = _imported_names(GRAPH_DIR / filename)
    leaked = sorted(n for n in names for ban in banned if n == ban or n.startswith(ban + "."))
    assert not leaked, f"graph/{filename} импортирует запрещённое: {leaked}"


def _imported_modules(path: Path) -> set[str]:
    """Только полные пути МОДУЛЕЙ из import/FromImport (без имён объектов)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            # `from . import x` даёт module=None; имя модуля не требуется.
            found.add(node.module)
    return found


def test_graph_nodes_allowed_imports_only() -> None:
    """nodes.py импортирует только разрешённые слои (см. ТЗ 4B-1)."""
    allowed_prefixes = (
        "__future__",
        "json",
        "collections",
        "pathlib",
        "typing",
        "langchain_core",
        "langgraph",
        "app.agents",
        "app.tools",
        "app.policy",
        "app.sandbox.protocol",
        "app.state",
        "app.graph.routes",
        "app.graph.static_check",
    )
    names = _imported_modules(GRAPH_DIR / "nodes.py")
    leaked = sorted(
        n for n in names if not any(n == p or n.startswith(p + ".") for p in allowed_prefixes)
    )
    assert not leaked, f"graph/nodes.py импортирует неразрешённое: {leaked}"


@pytest.mark.parametrize(
    ("filename", "banned"),
    [
        # 4B-2: сборка графа не читает config и не знает про SQLite.
        ("builder.py", ("config", "app.storage")),
    ],
)
def test_graph_builder_imports_are_clean(filename: str, banned: tuple[str, ...]) -> None:
    """build_graph принимает настройки аргументами, а не из config."""
    names = _imported_names(GRAPH_DIR / filename)
    leaked = sorted(n for n in names for ban in banned if n == ban or n.startswith(ban + "."))
    assert not leaked, f"graph/{filename} импортирует запрещённое: {leaked}"


@pytest.mark.parametrize(
    ("filename", "banned"),
    [
        # 5: фабрика checkpointer не читает config и не знает про SQLite-слой.
        ("checkpointer.py", ("config", "app.storage")),
        # 5: resume — тонкая обёртка над графом, без агентов и инструментов.
        ("resume.py", ("config", "app.storage", "app.agents", "app.tools")),
    ],
)
def test_graph_stage5_modules_imports(filename: str, banned: tuple[str, ...]) -> None:
    """checkpointer.py/resume.py: ни config, ни app.storage, ни агентов."""
    names = _imported_names(GRAPH_DIR / filename)
    leaked = sorted(n for n in names for ban in banned if n == ban or n.startswith(ban + "."))
    assert not leaked, f"graph/{filename} импортирует запрещённое: {leaked}"


# ---------------------------------------------------------------------------
# ЭТАП 6: Docker-раннер песочницы (app/sandbox/runner.py, __init__.py)
# ---------------------------------------------------------------------------


def test_sandbox_runner_imports_are_clean() -> None:
    """sandbox/runner.py — нижний слой: только protocol/stdlib/docker.

    Запрещены ``config`` (настройки приходят аргументами), ``app.storage``
    (SQLite — этап 7), ``app.agents`` / ``app.tools`` / ``app.graph`` /
    ``app.policy`` и САМ пакет ``app.sandbox``: ``app/sandbox/__init__.py``
    реэкспортирует раннер, и импорт пакета дал бы цикл. Разрешён только
    ``app.sandbox.protocol`` (контракт).
    """
    names = _imported_modules(SANDBOX_DIR / "runner.py")
    banned = ("config", "app.storage", "app.agents", "app.tools", "app.graph", "app.policy")
    leaked = sorted(n for n in names for ban in banned if n == ban or n.startswith(ban + "."))
    assert not leaked, f"sandbox/runner.py импортирует запрещённое: {leaked}"
    assert "app.sandbox" not in names, "sandbox/runner.py импортирует пакет app.sandbox (цикл)"


def test_sandbox_runner_imports_docker_and_protocol() -> None:
    """Раннер ОБЯЗАН импортировать docker (клиент/ошибки) и контракт протокола."""
    names = _imported_modules(SANDBOX_DIR / "runner.py")
    assert "docker" in names
    assert "docker.errors" in names
    assert "app.sandbox.protocol" in names


@pytest.mark.parametrize(
    ("filename", "banned"),
    [
        # 6: пакет песочницы — нижний слой, не смотрит на граф/агентов/
        # инструменты/настройки/хранилище.
        ("__init__.py", ("app.graph", "app.agents", "app.tools", "config", "app.storage")),
        ("protocol.py", ("app.graph", "app.agents", "app.tools", "config", "app.storage")),
    ],
)
def test_sandbox_package_lower_layer_imports(filename: str, banned: tuple[str, ...]) -> None:
    """app/sandbox (__init__/protocol) не тянут верхние слои и config."""
    names = _imported_names(SANDBOX_DIR / filename)
    leaked = sorted(n for n in names for ban in banned if n == ban or n.startswith(ban + "."))
    assert not leaked, f"sandbox/{filename} импортирует запрещённое: {leaked}"


def test_sandbox_init_reexports_runner_and_protocol() -> None:
    """app/sandbox/__init__.py реэкспортирует DockerRunner и контракт протокола.

    ``_imported_modules`` берёт только модульные импорты (from X import Y),
    где X — полный путь; ``__init__.py`` собирает их из runner/protocol.
    """
    # Проверяем по фактическим импортам модулей, а не по __all__: контракт
    # протокола и раннер обязаны быть видны из пакета.
    from app.sandbox import DockerRunner, SandboxResult, SandboxRunner, SandboxUnavailableError

    assert DockerRunner.__name__ == "DockerRunner"
    assert SandboxRunner.__name__ == "SandboxRunner"
    assert SandboxResult.__name__ == "SandboxResult"
    assert SandboxUnavailableError.__name__ == "SandboxUnavailableError"


# ---------------------------------------------------------------------------
# ЭТАП 7: хранилище (app/storage) и CLI (app/cli.py)
# ---------------------------------------------------------------------------

STORAGE_DIR = APP_DIR / "storage"


@pytest.mark.parametrize("filename", ["db.py", "runs.py", "__init__.py"])
def test_storage_imports_only_lower_layers(filename: str) -> None:
    """app/storage/* — НИЖНИЙ слой: ни графа, ни агентов, ни инструментов, ни config.

    Хранилище обязано быть используемым без графа (журнал читается из
    ``plusvibe list``, когда прогонов нет вовсе), поэтому путь к БД и любые
    настройки приходят аргументами.
    """
    names = _imported_names(STORAGE_DIR / filename)
    banned = ("app.graph", "app.agents", "app.tools", "config")
    leaked = sorted(n for n in names for ban in banned if n == ban or n.startswith(ban + "."))
    assert not leaked, f"storage/{filename} импортирует запрещённое: {leaked}"


def test_storage_uses_only_stdlib_pydantic_and_state() -> None:
    """app/storage/runs.py: stdlib + pydantic + app.state (ничего лишнего)."""
    allowed = (
        "__future__",
        "json",
        "sqlite3",
        "dataclasses",
        "datetime",
        "typing",
        "pydantic",
        "app.state",
    )
    names = _imported_modules(STORAGE_DIR / "runs.py")
    leaked = sorted(n for n in names if not any(n == p or n.startswith(p + ".") for p in allowed))
    assert not leaked, f"storage/runs.py импортирует неразрешённое: {leaked}"


def test_storage_db_uses_only_stdlib() -> None:
    """app/storage/db.py: только stdlib (соединение и схема)."""
    allowed = ("__future__", "sqlite3", "pathlib")
    names = _imported_modules(STORAGE_DIR / "db.py")
    leaked = sorted(n for n in names if not any(n == p or n.startswith(p + ".") for p in allowed))
    assert not leaked, f"storage/db.py импортирует неразрешённое: {leaked}"


def test_checkpointer_still_does_not_import_storage_or_config() -> None:
    """ЭТАП 7: make_sqlite_checkpointer НЕ тянет config/app.storage.

    Соединение приходит аргументом, поэтому модуль остаётся нижним слоем
    даже с SQLite-вариантом (импорт ``langgraph.checkpoint.sqlite`` разрешён).
    """
    names = _imported_names(GRAPH_DIR / "checkpointer.py")
    banned = ("config", "app.storage")
    leaked = sorted(n for n in names for ban in banned if n == ban or n.startswith(ban + "."))
    assert not leaked, f"graph/checkpointer.py импортирует запрещённое: {leaked}"


def test_cli_may_import_config_and_storage() -> None:
    """РАЗРЕШЁННОЕ ИСКЛЮЧЕНИЕ: app/cli.py — единственное место, читающее config.

    CLI собирает всё воедино (настройки, граф, журнал), поэтому ему можно
    ``config`` и ``app.storage``. Это зафиксировано как ЯВНОЕ исключение,
    чтобы будущая проверка «слои не тянут верх» не сломалась на CLI.
    """
    names = _imported_names(APP_DIR / "cli.py")
    assert "config" in names, "CLI обязан читать config (единственное место)"
    assert any(n == "app.storage" or n.startswith("app.storage.") for n in names), (
        "CLI обязан работать с журналом через app.storage"
    )


def test_only_cli_imports_config() -> None:
    """``config`` импортируют ТОЛЬКО config-потребители верхнего слоя.

    Разрешено: app/cli.py (точка сборки), app/agents/llm.py (фабрика моделей
    принимает ``config.Settings``). Нижние слои — нет.
    """
    allowed = {APP_DIR / "cli.py", APP_DIR / "agents" / "llm.py"}
    offenders: list[str] = []
    for path in APP_DIR.rglob("*.py"):
        if path in allowed:
            continue
        names = _imported_names(path)
        if any(n == "config" or n.startswith("config.") for n in names):
            offenders.append(str(path.relative_to(APP_DIR)))
    assert not offenders, f"config импортируют неразрешённые модули: {sorted(offenders)}"


def test_cli_does_not_import_docker_directly() -> None:
    """CLI не работает с docker напрямую: раннер приходит из app.sandbox.runner."""
    names = _imported_modules(APP_DIR / "cli.py")
    assert not [n for n in names if n == "docker" or n.startswith("docker.")]
    assert "app.sandbox.runner" in names
