"""Fake-модели для тестов (ЭТАП 2).

``ScriptedChatModel`` — детерминированный ``BaseChatModel`` без сети:
отдаёт ответы по сценарию (строка / ``AIMessage`` / исключение), записывает
все вызовы, поддерживает ``bind_tools`` (запоминает tools) и
``with_structured_output`` (для tool-режима менеджера).

Совместимость проверена импортом и inspect по установленной версии
(langchain-core 1.7.6):
  * ``bind_tools`` в базовом классе роняет ``NotImplementedError`` — fake
    инструменты не исполняет, поэтому запоминает их и возвращает ``self``;
  * ``with_structured_output`` в базовом классе тоже ``NotImplementedError`` —
    fake возвращает ``RunnableLambda``, отдающий элементы сценария (тест
    задаёт точную форму ``dict``: ``raw``/``parsed``/``parsing_error``).

Один счётчик ``calls`` общий для ``invoke`` (json-режим) и для structured
вызовов (tool-режим), поэтому ``model.calls`` — это число РЕАЛЬНЫХ обращений
к «модели», что совпадает с тем, что менеджер складывает в ``manager_calls``.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.base import LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable, RunnableLambda
from langchain_core.tools import BaseTool
from pydantic import BaseModel


class ScriptedChatModel(BaseChatModel):
    """Скриптованная чат-модель: ответы из ``scripted``, без сети."""

    #: Сценарий ответов: str / AIMessage / Exception (в порядке вызовов).
    scripted: list[Any] = []
    #: Все входные данные каждого вызова (list[BaseMessage] для generate,
    #: str-промпт для structured) — чтобы тест проверял, ЧТО просили.
    call_log: list[Any] = []
    #: Какие tools передали в bind_tools (по одному элементу на вызов).
    tools_log: list[Sequence[Any]] = []
    #: Число реальных обращений к «модели» (invoke + structured).
    calls: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted-chat"

    def _consume(self) -> Any:
        """Берёт следующий элемент сценария; исчерпанность — понятная ошибка."""
        if self.calls >= len(self.scripted):
            raise AssertionError(
                f"ScriptedChatModel: scripted exhausted ({len(self.scripted)} items, "
                f"call #{self.calls + 1})"
            )
        item = self.scripted[self.calls]
        self.calls += 1
        return item

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.call_log.append(list(messages))
        item = self._consume()
        if isinstance(item, BaseException):
            raise item
        message = item if isinstance(item, AIMessage) else AIMessage(content=str(item))
        return ChatResult(generations=[ChatGeneration(message=message)])

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Callable[..., Any] | BaseTool],
        *,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> Runnable[LanguageModelInput, AIMessage]:
        # Инструменты fake не исполняет (это сделает tools_node на этапе 4):
        # запоминаем и возвращаем self — .invoke по-прежнему идёт через _generate.
        self.tools_log.append(list(tools))
        return self

    def with_structured_output(
        self,
        schema: dict[str, Any] | type,
        *,
        include_raw: bool = False,
        **kwargs: Any,
    ) -> Runnable[LanguageModelInput, dict[str, Any] | BaseModel]:
        # Тест задаёт в сценарии точный элемент: dict {raw, parsed,
        # parsing_error} (include_raw=True) или готовую модель. Просто
        # отдаём его, не парся в реальную схему (мы не ходим в сеть).
        return RunnableLambda(self._structured_step)

    def _structured_step(self, input: Any) -> Any:
        self.call_log.append(input)
        return self._consume()


__all__ = ["ScriptedChatModel"]
