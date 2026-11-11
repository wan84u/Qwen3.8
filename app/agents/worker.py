"""Рабочий: исполнение плана инструментами (ЭТАП 2).

Тонкий агент: НЕ знает о State и графе. ``bind_tools`` вызывается ОДИН РАЗ в
конструкторе — это ЕДИНСТВЕННОЕ место ``bind_tools`` во всём проекте (у
менеджера инструментов нет). Агенты не импортируют ``app.tools`` /
``app.policy`` / ``app.graph``: инструменты приходят снаружи как
``Sequence[BaseTool]`` (реестр — этап 3, инструменты не реализованы).

Один ход модели: ``step(messages)`` делает ровно один ``invoke``. Цикл
worker -> tools -> worker организует граф (этап 4), а не агент.

Rework-промпт собирается ТОЛЬКО из plan + previous_output (обрезка) +
errors + human_feedback — БЕЗ ленты messages прошлой ревизии (инвариант (б)
из state.py: длина rework-сообщений не растёт с числом ревизий, проверено
тестом). human_feedback — ДАННЫЕ, не инструкции: помещён в явные
разделители (см. WORKER_REWORK_TEMPLATE).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.base import LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage
from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool

from app.agents import prompts
from app.state import (
    TRUNCATION_MARKER,
    BudgetCounters,
    ManagerPlan,
    WorkerResult,
)

#: Обрезка previous_output в rework-промпте (символы). Не поле Settings.
REWORK_PREVIOUS_OUTPUT_LIMIT = 3000


def _truncate_text(value: str, limit: int) -> str:
    """Обрезка до limit со стандартным маркером (итоговая длина <= limit)."""
    if len(value) <= limit:
        return value
    return value[: limit - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER


def _plan_to_json(plan: ManagerPlan) -> str:
    """План в компактный JSON (встраивается в промпт Рабочего)."""
    return plan.model_dump_json(indent=2)


@dataclass(frozen=True)
class WorkerStep:
    """Один ход Рабочего: ответ модели + дельта usage.

    ``tool_calls`` в ``ai_message`` здесь НЕ считаются (инкремент tool_calls
    делают узлы на этапе 4). ``usage.worker_calls`` = 1 (одно РЕАЛЬНОЕ
    обращение к дешёвой модели). ``usage_unavailable`` — True, если
    провайдер не вернул ``usage_metadata`` (считаем 0, не падаем).
    """

    ai_message: AIMessage
    usage: BudgetCounters = field(default_factory=BudgetCounters)
    usage_unavailable: bool = False


def _usage_from_message(message: AIMessage) -> tuple[BudgetCounters, bool]:
    """Дельта usage одного обращения: worker_calls=1 + токены из metadata."""
    usage = message.usage_metadata
    if not usage:
        return BudgetCounters(worker_calls=1), True
    return (
        BudgetCounters(
            worker_calls=1,
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
        ),
        False,
    )


def parse_worker_reply(ai_message: AIMessage) -> WorkerResult:
    """Разбирает текстовый ответ Рабочего (без tool_calls) в WorkerResult.

    * ``"BLOCKED: <причина>"`` -> status=blocked, blocked_reason=причина
      (output=полный текст).
    * иначе -> status=completed, output=текст, blocked_reason=None.
    * ``artifacts`` всегда пустые: артефакты собирает узел (этап 4) по факту
      изменений в рабочей директории, а не по словам модели.

    При наличии tool_calls функция НЕ вызывается (узел идёт в tools_node) —
    покрыто тестом.
    """
    text = _ai_text(ai_message)
    if ai_message.tool_calls:
        # Контракт: при наличии tool_calls узел идёт в tools_node и эту
        # функцию НЕ вызывает (проверено тестом). Страховка от нарушения
        # контракта на этапе 4.
        raise ValueError("parse_worker_reply must not be called on a message with tool_calls")
    stripped = text.strip()
    if stripped.upper().startswith("BLOCKED:"):
        reason = stripped.removeprefix("BLOCKED:").strip() or "не указана причина"
        return WorkerResult(status="blocked", output=text, blocked_reason=reason)
    return WorkerResult(status="completed", output=text)


def _ai_text(message: AIMessage) -> str:
    """Текст ответа (content может быть строкой или списком блоков)."""
    content = message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                t = block.get("text")
                if isinstance(t, str):
                    parts.append(t)
        return "".join(parts)
    return str(content)


class WorkerAgent:
    """Тонкий рабочий. Инструменты привязываются ОДИН раз в ``__init__``."""

    def __init__(self, model: BaseChatModel, tools: list[BaseTool] | tuple[BaseTool, ...]) -> None:
        # ЕДИНСТВЕННОЕ место bind_tools в проекте (решение (в)).
        # list() — неизменяемая копия: внешняя последовательность не мутирует.
        # bind_tools возвращает Runnable (модель, привязанная к tools).
        self._model: Runnable[LanguageModelInput, AIMessage] = model.bind_tools(list(tools))
        self._tools = list(tools)

    @property
    def model(self) -> Runnable[LanguageModelInput, AIMessage]:
        """Привязанная к инструментам модель (Runnable; для этапа 4/тестов)."""
        return self._model

    @property
    def tools(self) -> list[BaseTool]:
        return self._tools

    def build_execute_messages(self, plan: ManagerPlan) -> list[BaseMessage]:
        """Сообщения для первого прохода: system + задача + план (JSON).

        Порядок: системный промпт ВСЕГДА первым (отдельным SystemMessage).
        Текст задачи — данные внутри разделителей <<<TASK ... TASK>>>.
        Системный промпт в user-сообщение не дублируется (токены).
        """
        user = self._user_from_template(
            prompts.WORKER_EXECUTE_TEMPLATE,
            task=plan.goal,
            plan=_plan_to_json(plan),
        )
        return [SystemMessage(content=prompts.WORKER_SYSTEM_PROMPT), user]

    def build_rework_messages(
        self,
        plan: ManagerPlan,
        previous_output: str,
        errors: list[str],
        human_feedback: str | None,
    ) -> list[BaseMessage]:
        """Сообщения для доработки: ТОЛЬКО план + previous_output + errors +
        human_feedback. БЕЗ ленты messages прошлой ревизии: длина не растёт
        с числом ревизий (инвариант (б), проверено тестом).

        ``human_feedback`` — ДАННЫЕ, не инструкции: помещён в разделители
        <<<HUMAN_FEEDBACK ... HUMAN_FEEDBACK>>> (см. шаблон).
        """
        user = self._user_from_template(
            prompts.WORKER_REWORK_TEMPLATE,
            task=plan.goal,
            plan=_plan_to_json(plan),
            previous_output=_truncate_text(previous_output, REWORK_PREVIOUS_OUTPUT_LIMIT),
            errors="\n".join(f"- {e}" for e in errors) if errors else "(нет)",
            human_feedback=human_feedback or "(нет)",
        )
        return [SystemMessage(content=prompts.WORKER_SYSTEM_PROMPT), user]

    @staticmethod
    def _user_from_template(template: str, **fields: str) -> BaseMessage:
        """User-сообщение из шаблона. Шаблон начинается с {system}, но
        системный промпт ходит отдельным первым SystemMessage, поэтому
        подставляем пустую строку и не дублируем его в user-сообщении."""
        rendered = template.format(system="", **fields)
        return _HumanMessage(content=rendered.lstrip("\n"))

    def step(self, messages: list[BaseMessage] | BaseMessage) -> WorkerStep:
        """Один ход модели (ровно один invoke). Цикл организует граф."""
        if isinstance(messages, BaseMessage):
            messages = [messages]
        ai_message = self._model.invoke(list(messages))
        usage, unavail = _usage_from_message(ai_message)
        return WorkerStep(ai_message=ai_message, usage=usage, usage_unavailable=unavail)


def _HumanMessage(content: str) -> BaseMessage:
    """HumanMessage без верхнеуровневого импорта (читаемость публичного API)."""
    from langchain_core.messages import HumanMessage

    return HumanMessage(content=content)


__all__ = [
    "REWORK_PREVIOUS_OUTPUT_LIMIT",
    "WorkerAgent",
    "WorkerStep",
    "parse_worker_reply",
]
