"""Маршрутизация графа (ЭТАП 4A): чистые функции от RunState.

Без LLM, без IO: каждая функция — ``(state, *лимиты) -> имя узла``.
Лимиты передаются АРГУМЕНТАМИ (не читают config): в build_graph (этап 4B)
они свяжутся через ``functools.partial``.

Имена узлов — константы ``Final`` (инференс: ``Final = "имя"``). ВАЖНО:
``Final[str]`` НЕ подходит — mypy strict (2.4.1) запрещает константу в
``Literal[...]`` ("Parameter 1 of Literal is invalid", проверено), поэтому
константы без явной аннотации (тип — ``Literal["имя"]``), а в аннотациях
возврата — строковые литералы (тоже mypy-clean вариант; значения совпадают
с константами — сверка в tests/test_routes.py через get_type_hints).
Таблица :data:`TRANSITIONS` — полная карта рёбер будущего графа
(источник -> отсортированные цели); строки ``__start__``/``__end__`` —
фактические имена langgraph 1.2.20 (проверено импортом).

Семантика MAX_REVISIONS (фиксирована): 1 основная попытка + max_revisions
доработок — при max_revisions=3 до 4 прогонов Рабочего (route_* сравнивает
``revision_count >= max_revisions``, где revision_count — число уже
начатых доработок).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final, Literal, get_type_hints

from langchain_core.messages import AIMessage

from app.state import RunState

__all__ = [
    "manager_plan_node",
    "worker_node",
    "tools_node",
    "static_check_node",
    "sandbox_node",
    "human_review_node",
    "finalize_node",
    "reject_node",
    "rework_node",
    "tool_cap_reached",
    "route_after_plan",
    "route_after_human",
    "route_after_worker",
    "route_after_static",
    "route_after_sandbox",
    "TRANSITIONS",
]

# Имена узлов (константы, единый источник; значения совпадают с аннотациями
# возврата route_* — сверка через get_type_hints в tests/test_routes.py).
manager_plan_node: Final = "manager_plan_node"
worker_node: Final = "worker_node"
tools_node: Final = "tools_node"
static_check_node: Final = "static_check_node"
sandbox_node: Final = "sandbox_node"
human_review_node: Final = "human_review_node"
finalize_node: Final = "finalize_node"
reject_node: Final = "reject_node"
rework_node: Final = "rework_node"


def tool_cap_reached(state: RunState, max_tool_iterations: int) -> bool:
    """Лимит итераций: последнее сообщение — AIMessage с непустым tool_calls
    И ``tool_iterations >= max_tool_iterations``.

    Пустой ``messages`` / не-AIMessage / нет tool_calls -> False (лимит не
    сработал — нечего ограничивать).
    """
    messages = state.get("messages") or []
    last = messages[-1] if messages else None
    if not isinstance(last, AIMessage) or not last.tool_calls:
        return False
    return int(state.get("tool_iterations", 0)) >= max_tool_iterations


def route_after_plan(
    state: RunState,
) -> Literal["finalize_node", "reject_node", "human_review_node", "worker_node"]:
    """После manager_plan. Порядок проверок (фиксирован):

    1. ``manager_plan`` None/отсутствует -> finalize_node (узел доложил
       неудачу планирования: status уже стоит; Рабочему возвращать нечего).
    2. ``not action_allowed`` -> reject_node (deny policy — приоритетнее
       review: даже при review_required действие запрещено).
    3. ``review_required`` -> human_review_node.
    4. иначе -> worker_node.
    """
    if state.get("manager_plan") is None:
        return finalize_node
    if not state.get("action_allowed", False):
        return reject_node
    if state.get("review_required", False):
        return human_review_node
    return worker_node


def route_after_human(state: RunState) -> Literal["rework_node", "worker_node", "reject_node"]:
    """После human_review. Порядок (фиксирован):

    1. ``human_feedback`` непустой после strip -> rework_node (правки
       первичны: даже при approved=True — правим).
    2. ``review_approved`` True -> worker_node (одобрено, идём дальше).
    3. иначе -> reject_node (нет решения = fail closed).
    """
    feedback = (state.get("human_feedback") or "").strip()
    if feedback:
        return rework_node
    if state.get("review_approved", False):
        return worker_node
    return reject_node


def route_after_worker(
    state: RunState, *, max_tool_iterations: int
) -> Literal["tools_node", "static_check_node", "finalize_node"]:
    """После worker (один ход). Порядок (фиксирован):

    1. ``status == "needs_manual_review"`` -> finalize_node (worker
       заблокирован/сдался: доработка или ручное рассмотрение).
    2. последнее сообщение — AIMessage с tool_calls:
       * ``tool_cap_reached`` -> static_check_node (принудительно: лимит
         итераций исчерпан, дальше к проверкам, не в tools_node);
       * иначе -> tools_node.
    3. во всех остальных случаях -> static_check_node (worker отчитался
       текстом — проверять результат).
    """
    if state.get("status") == "needs_manual_review":
        return finalize_node
    if tool_cap_reached(state, max_tool_iterations):
        return static_check_node
    messages = state.get("messages") or []
    last = messages[-1] if messages else None
    if isinstance(last, AIMessage) and last.tool_calls:
        return tools_node
    return static_check_node


def route_after_static(
    state: RunState, *, max_revisions: int, sandbox_enabled: bool = True
) -> Literal["sandbox_node", "rework_node", "finalize_node"]:
    """После static_check_node. ``errors`` — ошибки ТЕКУЩЕЙ попытки (replace).

    1. errors непустые и ``revision_count >= max_revisions`` -> finalize_node
       (доработки исчерпаны: 1 основная попытка + max_revisions доработок).
    2. errors непустые (и ревизии есть) -> rework_node.
    3. ошибок нет и ``sandbox_enabled`` -> sandbox_node.
    4. ошибок нет, но песочница выключена -> finalize_node (запуска не будет;
       finalize сам не даст статус ``done``: «не запускали» != «проверено»).
    """
    if state.get("errors"):
        if int(state.get("revision_count", 0)) >= max_revisions:
            return finalize_node
        return rework_node
    if not sandbox_enabled:
        return finalize_node
    return sandbox_node


def route_after_sandbox(
    state: RunState, *, max_revisions: int
) -> Literal["rework_node", "finalize_node"]:
    """После sandbox_node. ``errors`` — ошибки ТЕКУЩЕЙ попытки (replace).

    1. ``status == "needs_manual_review"`` -> finalize_node (инфраструктурный
       отказ песочницы: доработкой не исправить).
    2. errors непустые и ``revision_count >= max_revisions`` -> finalize_node.
    3. errors непустые (и ревизии есть) -> rework_node.
    4. иначе (успех) -> finalize_node (final_review -> завершение).
    """
    if state.get("status") == "needs_manual_review":
        return finalize_node
    if state.get("errors"):
        if int(state.get("revision_count", 0)) >= max_revisions:
            return finalize_node
        return rework_node
    return finalize_node


def _route_targets(func: Callable[..., str]) -> frozenset[str]:
    """Множество целей, которые может вернуть route-функция (из Literal).

    Возвращаемый ``Literal`` — строковые литералы, поэтому ``get_type_hints``
    + ``__args__`` даёт ровно допустимые цели (используется TRANSITIONS ниже
    и сверкой в tests/test_routes.py).
    """
    return frozenset(get_type_hints(func)["return"].__args__)


#: ПОЛНАЯ таблица рёбер будущего графа: источник -> отсортированные цели.
#: Условные рёбра вычисляются из Literal route_*-функций (сверка — тесты);
#: безусловные фиксированы. ``__start__``/``__end__`` — фактические имена
#: langgraph 1.2.20 (get_graph().nodes, проверено импортом).
TRANSITIONS: dict[str, tuple[str, ...]] = {
    "__start__": (manager_plan_node,),
    manager_plan_node: tuple(sorted(_route_targets(route_after_plan))),
    human_review_node: tuple(sorted(_route_targets(route_after_human))),
    worker_node: tuple(sorted(_route_targets(route_after_worker))),
    tools_node: (worker_node,),
    rework_node: (worker_node,),
    static_check_node: tuple(sorted(_route_targets(route_after_static))),
    sandbox_node: tuple(sorted(_route_targets(route_after_sandbox))),
    reject_node: ("__end__",),
    finalize_node: ("__end__",),
}
