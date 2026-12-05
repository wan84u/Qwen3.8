"""Сборка графа LangGraph (ЭТАП 4B-2).

``build_graph`` соединяет узлы (``app/graph/nodes.py``) и маршруты
(``app/graph/routes.py``) в ``CompiledStateGraph``. Настройки и зависимости
приходят АРГУМЕНТАМИ: модуль НЕ импортирует ``config`` и ``app.storage``
(сборка графа ничего не знает про окружение и БД).

ПАУЗА ЧЕЛОВЕКА (решение этапа 4): ``interrupt_before=[human_review_node]``
ставится ТОЛЬКО при ``human_review_enabled=True``. interrupt_before БЕЗ
checkpointer langgraph 1.2.20 МОЛЧА игнорирует (проверено), поэтому такая
комбинация запрещена: ``ValueError`` при сборке (fail closed) — иначе
«одобрение» стало бы фиктивным и прогон шёл бы дальше без человека.

СЧЁТ ШАГОВ (проверено по langgraph 1.2.20): один супершаг = один вызов
узла в линейной цепочке; ``recursion_limit=N`` даёт ровно N вызовов узлов,
после чего поднимается ``GraphRecursionError``. Эмпирика: цепочка a->b->c
при N=3 падает, при N=4 завершается. Дефолт библиотеки — 10007, что при
ошибке маршрутизации означало бы тысячи вызовов LLM, поэтому лимит задаётся
явно через :func:`recursion_limit_for`.
"""

from __future__ import annotations

import functools
from pathlib import Path
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.agents.manager import ManagerAgent
from app.agents.worker import WorkerAgent
from app.graph import nodes, routes
from app.sandbox.protocol import SandboxRunner
from app.state import RunState
from app.tools.registry import ToolRegistry

__all__ = ["build_graph", "recursion_limit_for", "run_config"]

#: Служебные узлы вне цикла worker<->tools и проверок: plan, human, rework,
#: static, sandbox, finalize/reject + служебные переходы. Удвоение — запас
#: «×2» из ТЗ: маршрутизация может добавить лишние супершаги (rework,
#: принудительный static по tool-cap), а цена ошибки — GraphRecursionError
#: посреди прогона.
_OVERHEAD_PER_ATTEMPT = 6
_LIMIT_SAFETY_FACTOR = 2
_LIMIT_FLOOR = 10


def recursion_limit_for(max_revisions: int, max_tool_iterations: int) -> int:
    """Консервативная верхняя оценка числа супершагов худшего прогона.

    Худший прогон = 1 основная попытка + ``max_revisions`` доработок; в каждой
    попытке до ``max_tool_iterations`` циклов worker<->tools (2 супершага на
    цикл) плюс служебные узлы (plan, human, rework, static, sandbox,
    finalize/reject), затем весь итог удваивается запасом.

    Формула::

        attempts      = 1 + max_revisions
        per_attempt   = 2 * max_tool_iterations + 6
        limit         = 2 * attempts * per_attempt
        возврат       = max(limit, 10)

    Расчёт для дефолтов проекта (MAX_REVISIONS=3, MAX_TOOL_ITERATIONS=4)::

        attempts    = 1 + 3 = 4
        per_attempt = 2 * 4 + 6 = 14
        limit       = 2 * 4 * 14 = 112

    Прежний дефолт tool-итераций (8) давал 176 — с этапа 9 их 4 (экономия).
    """

    attempts = 1 + max(int(max_revisions), 0)
    per_attempt = 2 * int(max_tool_iterations) + _OVERHEAD_PER_ATTEMPT
    return max(_LIMIT_SAFETY_FACTOR * attempts * per_attempt, _LIMIT_FLOOR)


def run_config(max_revisions: int, max_tool_iterations: int, thread_id: str) -> RunnableConfig:
    """Конфиг прогона: явный ``recursion_limit`` + ``thread_id`` чекпоинтера.

    Тип возврата — ``RunnableConfig`` (TypedDict langchain-core), А НЕ ``dict[str, object]``:
    этот словарь уходит и в ``invoke``, и в ``get_state``/``update_state``
    (``app/graph/resume.py``), которые ждут именно ``RunnableConfig``.
    Дефект аннотации найден mypy на этапе 5.
    """
    return {
        "recursion_limit": recursion_limit_for(max_revisions, max_tool_iterations),
        "configurable": {"thread_id": thread_id},
    }


def build_graph(
    *,
    manager: ManagerAgent,
    worker: WorkerAgent,
    registry: ToolRegistry,
    runner: SandboxRunner,
    work_dir: Path,
    human_review_enabled: bool,
    final_manager_review: bool,
    max_revisions: int,
    max_tool_iterations: int,
    sandbox_timeout_seconds: int,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    sandbox_enabled: bool = True,
) -> CompiledStateGraph[RunState, None, RunState, RunState]:
    """Собирает и компилирует граф прогона (9 узлов, имена — из ``routes``).

    ``sandbox_enabled=False`` НЕ убирает узел из графа (иначе разошлись бы
    ``routes.TRANSITIONS``, mermaid в README и path_map): узел остаётся, но
    ``route_after_static`` в него не ведёт, а ``finalize_node`` не даёт статус
    ``done`` — «не запускали» ≠ «проверено».
    """
    if human_review_enabled and checkpointer is None:
        raise ValueError(
            "human_review_enabled=True требует checkpointer: interrupt_before без "
            "checkpointer в langgraph игнорируется молча, и пауза стала бы фиктивной"
        )

    graph: StateGraph[RunState, None, RunState, RunState] = StateGraph(RunState)
    graph.add_node(routes.manager_plan_node, nodes.make_manager_plan_node(manager))
    graph.add_node(routes.human_review_node, nodes.human_review)
    graph.add_node(routes.worker_node, nodes.make_worker_node(worker))
    graph.add_node(routes.tools_node, nodes.make_tools_node(registry))
    graph.add_node(
        routes.static_check_node,
        nodes.make_static_check_node(work_dir, max_tool_iterations, sandbox_enabled),
    )
    graph.add_node(
        routes.sandbox_node, nodes.make_sandbox_node(runner, work_dir, sandbox_timeout_seconds)
    )
    graph.add_node(routes.rework_node, nodes.rework)
    graph.add_node(
        routes.finalize_node,
        nodes.make_finalize_node(manager, final_manager_review, sandbox_enabled),
    )
    graph.add_node(routes.reject_node, nodes.reject)

    graph.add_edge(START, routes.manager_plan_node)
    # path_map перечисляет ВСЕ цели, чтобы get_graph() показывал их все
    # (иначе рёбра условного узла видны только после прогона).
    graph.add_conditional_edges(
        routes.manager_plan_node,
        routes.route_after_plan,
        path_map=[
            routes.finalize_node,
            routes.reject_node,
            routes.human_review_node,
            routes.worker_node,
        ],
    )
    graph.add_conditional_edges(
        routes.human_review_node,
        routes.route_after_human,
        path_map=[routes.rework_node, routes.worker_node, routes.reject_node],
    )
    graph.add_conditional_edges(
        routes.worker_node,
        functools.partial(routes.route_after_worker, max_tool_iterations=max_tool_iterations),
        path_map=[routes.tools_node, routes.static_check_node, routes.finalize_node],
    )
    graph.add_conditional_edges(
        routes.static_check_node,
        functools.partial(
            routes.route_after_static, max_revisions=max_revisions, sandbox_enabled=sandbox_enabled
        ),
        path_map=[routes.sandbox_node, routes.rework_node, routes.finalize_node],
    )
    graph.add_conditional_edges(
        routes.sandbox_node,
        functools.partial(routes.route_after_sandbox, max_revisions=max_revisions),
        path_map=[routes.rework_node, routes.finalize_node],
    )
    graph.add_edge(routes.tools_node, routes.worker_node)
    graph.add_edge(routes.rework_node, routes.worker_node)
    graph.add_edge(routes.reject_node, END)
    graph.add_edge(routes.finalize_node, END)

    interrupt_before = [routes.human_review_node] if human_review_enabled else None
    return graph.compile(checkpointer=checkpointer, interrupt_before=interrupt_before)
