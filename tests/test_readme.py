"""Тесты README (ЭТАП 4B-2): таблица переходов и mermaid-диаграмма.

README — документация, которая может «протухнуть» молча. Тест сверяет её с
КОДОМ: таблица «Граф переходов» парсится построчно и сравнивается с
``routes.TRANSITIONS``, а mermaid-блок обязан содержать все 9 имён узлов.
Расхождение README и графа -> падение теста.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from app.agents.manager import ManagerAgent
from app.agents.worker import WorkerAgent
from app.graph import routes
from app.graph.builder import build_graph
from app.sandbox.protocol import SandboxResult
from app.tools.defaults import build_default_registry
from tests.fakes import FakeSandboxRunner, ScriptedChatModel

README = Path(__file__).parents[1] / "README.md"

ALL_NODES = (
    routes.manager_plan_node,
    routes.human_review_node,
    routes.worker_node,
    routes.tools_node,
    routes.static_check_node,
    routes.sandbox_node,
    routes.rework_node,
    routes.finalize_node,
    routes.reject_node,
)


def _readme() -> str:
    return README.read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    """Тело раздела markdown по заголовку (до следующего заголовка)."""
    pattern = re.compile(
        rf"^{re.escape(heading)}\s*$(.*?)(?=^#{{1,3}} |\Z)", re.MULTILINE | re.DOTALL
    )
    match = pattern.search(text)
    assert match is not None, f"в README нет раздела {heading!r}"
    return match.group(1)


def _parse_edge_table(section: str) -> dict[str, tuple[str, ...]]:
    """Разбирает строки таблицы вида | `src` | `a`, `b` |."""
    parsed: dict[str, tuple[str, ...]] = {}
    for line in section.splitlines():
        line = line.strip()
        if not line.startswith("|") or set(line) <= set("|- "):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) < 2:
            continue
        source = cells[0].strip("`")
        targets = tuple(t.strip().strip("`") for t in cells[1].split(",") if t.strip())
        if not source or source.lower().startswith("источник"):
            continue
        parsed[source] = targets
    return parsed


def test_readme_edge_table_matches_transitions() -> None:
    """Таблица переходов в README == TRANSITIONS (источник -> цели)."""
    section = _section(_readme(), "### Граф переходов")
    table = _parse_edge_table(section)

    expected = {source: tuple(sorted(targets)) for source, targets in routes.TRANSITIONS.items()}
    actual = {source: tuple(sorted(targets)) for source, targets in table.items()}
    assert actual == expected


def test_readme_has_columns_source_and_targets() -> None:
    section = _section(_readme(), "### Граф переходов")
    assert "Источник" in section
    assert "Цели" in section


def test_readme_mermaid_contains_all_nodes() -> None:
    """Mermaid-блок в README содержит все 9 имён узлов."""
    text = _readme()
    assert "```mermaid" in text, "в README нет mermaid-блока"
    blocks = re.findall(r"```mermaid\n(.*?)```", text, re.DOTALL)
    assert blocks, "mermaid-блок пуст"
    mermaid = "\n".join(blocks)
    missing = [name for name in ALL_NODES if name not in mermaid]
    assert not missing, f"в mermaid README нет узлов: {missing}"


def test_readme_mermaid_matches_compiled_graph(tmp_path: Path) -> None:
    """Mermaid в README совпадает с draw_mermaid() собранного графа."""
    registry = build_default_registry(tmp_path)
    compiled = build_graph(
        manager=ManagerAgent(ScriptedChatModel(scripted=[])),
        worker=WorkerAgent(ScriptedChatModel(scripted=[]), registry.all()),
        registry=registry,
        runner=FakeSandboxRunner(result=SandboxResult(ok=True, exit_code=0, stdout="", stderr="")),
        work_dir=tmp_path,
        human_review_enabled=True,
        final_manager_review=False,
        max_revisions=3,
        max_tool_iterations=8,
        sandbox_timeout_seconds=30,
        checkpointer=InMemorySaver(),
    )
    generated = compiled.get_graph().draw_mermaid().strip()
    blocks = [block.strip() for block in re.findall(r"```mermaid\n(.*?)```", _readme(), re.DOTALL)]
    assert generated in blocks, "mermaid в README разошёлся с draw_mermaid()"


#: Фразы, которыми README мог бы пообещать НЕреализованное.
#: ЭТАП 7 закрыл CLI и SQLite, поэтому ``python -m app run``/``SQLite``
#: из списка УБРАНЫ: README вправе описывать их как готовые. В списке —
#: только то, чего в коде ДЕЙСТВИТЕЛЬНО нет (очистка старых чекпоинтов —
#: открытый пункт этапа 8, векторного поиска нет в планах вообще).
UNIMPLEMENTED_PHRASES = (
    "автоматическая очистка",
    "векторный поиск",
)
#: Признаки пометки «это будущий этап» (номер 5-8 или будущее время).
_FUTURE_MARKERS = (
    "этап 5",
    "этап 6",
    "этап 7",
    "этап 8",
    "будет",
    "появится",
)


def find_unmarked_mentions(text: str, phrases: tuple[str, ...]) -> list[str]:
    """Вхождения ``phrases`` БЕЗ пометки будущего этапа (пустой список — ок).

    Для каждой строки с фразой берётся контекст +-2 строки; вхождение
    допустимо, только если в нём есть маркер из :data:`_FUTURE_MARKERS`. Вынесено
    отдельной функцией, чтобы проверять саму проверку (негативный self-test).
    """
    lines = text.splitlines()
    offenders: list[str] = []
    for phrase in phrases:
        for i, line in enumerate(lines):
            if phrase not in line:
                continue
            context = " ".join(lines[max(0, i - 2) : i + 3]).lower()
            if not any(marker in context for marker in _FUTURE_MARKERS):
                offenders.append(f"{phrase!r}: {line.strip()!r}")
    return offenders


@pytest.mark.parametrize("phrase", UNIMPLEMENTED_PHRASES)
def test_readme_mentions_of_future_stages_are_marked(phrase: str) -> None:
    """README не выдаёт будущие этапы за готовые: каждое вхождение помечено.

    Проверка СОДЕРЖАТЕЛЬНАЯ: отсутствие фразы — тоже валидный результат
    (значит README о ней не говорит), но ЕСЛИ фраза есть, каждое её
    вхождение обязано быть рядом с «этап 5-8» или «будет/появится».
    """
    assert find_unmarked_mentions(_readme(), (phrase,)) == [], (
        f"README обещает нереализованное без пометки этапа: {phrase!r}"
    )


@pytest.mark.parametrize(
    ("text", "expected_count"),
    [
        # Негативный self-test: обещание без пометки находится.
        ("Запуск: автоматическая очистка прогонов", 1),
        # Положительные: пометка «этап 8» / «будет» в контексте.
        ("_Появится в этапе 8: автоматическая очистка._", 0),
        ("векторный поиск будет добавлен позже.", 0),
        # Фразы нет -> нечего сообщать.
        ("Просто текст без обещаний.", 0),
    ],
)
def test_find_unmarked_mentions_self_check(text: str, expected_count: int) -> None:
    """Self-test проверки: ловит обещания и не даёт ложных срабатываний."""
    found = find_unmarked_mentions(text, UNIMPLEMENTED_PHRASES)
    assert len(found) == expected_count, found
