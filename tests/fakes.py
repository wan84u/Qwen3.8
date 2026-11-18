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

``_structured_step`` (tool-режим) ведёт себя как ``_generate``: элемент
сценария-исключение бросает (F1), а list-вход храним в ``call_log`` копией
(F4: мутация вызовшего списка не меняет лог). ``assert_exhausted`` (F2)
падает с понятным текстом, если сценарий не довыбран. Модульная функция
``ai`` (F3) — быстрый ``AIMessage`` для сценариев (usage_metadata ставится
только при заданных токенах). ``FakeSandboxRunner`` (этап 4B-1) — раннер
песочницы без Docker: возвращает предзаписанный результат или бросает
заданное исключение и запоминает вызовы.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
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
        # F4: list-вход храним КОПИЕЙ — мутация вызовшего списка после
        # вызова не меняет call_log (str храним как есть).
        self.call_log.append(list(input) if isinstance(input, list) else input)
        item = self._consume()
        # F1: элемент сценария-исключение бросаем (как в _generate).
        if isinstance(item, BaseException):
            raise item
        return item

    def assert_exhausted(self) -> None:
        """F2: падает с понятным текстом, если сценарий не довыбран
        (calls < len(scripted)) — защита от «молча не вызвали модель"."""
        if self.calls < len(self.scripted):
            raise AssertionError(
                f"ScriptedChatModel: scripted not exhausted: {self.calls} call(s) "
                f"made, {len(self.scripted)} scripted; expected every scripted item "
                f"to be consumed (missing {len(self.scripted) - self.calls})"
            )


def ai(
    content: str = "",
    *,
    tool_calls: Any = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
) -> AIMessage:
    """F3: быстрый AIMessage для сценариев; usage_metadata ставится только
    при заданных токенах (input_tokens/output_tokens/total_tokens)."""
    kwargs: dict[str, Any] = {}
    if input_tokens is not None or output_tokens is not None:
        kwargs["usage_metadata"] = {
            "input_tokens": int(input_tokens or 0),
            "output_tokens": int(output_tokens or 0),
            "total_tokens": int(input_tokens or 0) + int(output_tokens or 0),
        }
    if tool_calls is not None:
        kwargs["tool_calls"] = tool_calls
    return AIMessage(content=content, **kwargs)


class FakeSandboxRunner:
    """Раннер песочницы без Docker (структурно соответствует SandboxRunner).

    ``result`` — что вернуть; ``error`` — что бросить (проверяется раньше
    результата); ``calls`` — журнал аргументов run(...) для проверки
    entrypoint/timeout/work_dir.
    """

    def __init__(
        self,
        *,
        result: Any = None,
        error: BaseException | None = None,
    ) -> None:
        self.result = result
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def run(self, *, work_dir: Path, entrypoint: str, timeout_seconds: int) -> Any:
        self.calls.append(
            {"work_dir": work_dir, "entrypoint": entrypoint, "timeout_seconds": timeout_seconds}
        )
        if self.error is not None:
            raise self.error
        return self.result


__all__ = ["FakeSandboxRunner", "ScriptedChatModel", "ai"]
