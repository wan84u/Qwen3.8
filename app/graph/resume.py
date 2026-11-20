"""Пауза и resume (ЭТАП 5): тонкие функции над CompiledStateGraph.

Три операции, которые нужны CLI/раннеру (этап 7) и тестам:
  * :func:`pending_review` — ждёт ли прогон решения человека;
  * :func:`submit_decision` — записать решение (approve/feedback) в state;
  * :func:`resume` — продолжить прогон с точки паузы.

``config`` — тот же словарь, что отдаёт :func:`app.graph.builder.run_config`
(``recursion_limit`` + ``configurable.thread_id``), поэтому ``thread_id``
отдельным аргументом НЕ передаётся.

ПОЧЕМУ ``as_node=human_review_node`` (проверено мини-прогоном): без него
``update_state`` пишет значения, но ``snapshot.next`` остаётся
``('human_review_node',)`` — маршрутизация происходит только на ``invoke``.
С ``as_node`` узел считается «сыгранным» и ``next`` сразу становится
``('worker_node',)``; поведение после resume одинаковое, но с ``as_node``
состояние предсказуемо ДО resume (это и проверяет тест).

``resume`` НЕ проверяет, подано ли решение: если человек его не дал,
``route_after_human`` сам отправит прогон в ``reject_node`` (fail closed).
Иной логики здесь не придумываем — она уже в графе.
"""

from __future__ import annotations

from typing import Any, cast

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph

from app.graph.routes import human_review_node
from app.state import RunState

__all__ = ["pending_review", "resume", "submit_decision"]


def pending_review(
    compiled: CompiledStateGraph[Any, Any, Any, Any], config: RunnableConfig
) -> bool:
    """True, если прогон остановлен ровно перед ``human_review_node``.

    ``snapshot.next`` — кортеж узлов, перед которыми стоит пауза (проверено:
    после паузы он равен ``('human_review_node',)``). Сравниваем с кортежем
    из одного элемента: пауза на другом узле или завершённый прогон
    (``next == ()``) — не «ждёт решения».
    """
    snapshot = compiled.get_state(config)
    return snapshot.next == (human_review_node,)


def submit_decision(
    compiled: CompiledStateGraph[Any, Any, Any, Any],
    config: RunnableConfig,
    *,
    approved: bool,
    feedback: str = "",
) -> None:
    """Записать решение человека; ``ValueError``, если паузы не было.

    Проверка ``pending_review`` — ДО ``update_state``: иначе решение молча
    легло бы в state завершённого/идущего прогона и «одобрило» не то.
    """
    if not pending_review(compiled, config):
        raise ValueError(
            "submit_decision: прогон не ждёт решения человека "
            f"(snapshot.next = {compiled.get_state(config).next!r})"
        )
    compiled.update_state(
        config,
        {"review_approved": approved, "human_feedback": feedback},
        as_node=human_review_node,
    )


def resume(compiled: CompiledStateGraph[Any, Any, Any, Any], config: RunnableConfig) -> RunState:
    """Продолжить прогон с точки паузы (``invoke(None, config)``).

    Если решение не подано, граф сам отправит прогон в ``reject_node``
    (``route_after_human`` fail closed) — это штатный путь, а не ошибка.
    """
    state = compiled.invoke(None, config)
    return cast(RunState, state)
