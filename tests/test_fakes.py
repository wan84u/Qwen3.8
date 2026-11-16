"""Тесты фейков (tests/fakes.py): F1–F4."""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app.agents.manager import ManagerAgent
from tests.fakes import ScriptedChatModel, ai


def test_structured_call_raises_exception_from_scenario() -> None:
    """F1: structured-вызов (tool-режим) бросает исключение из сценария
    (как _generate), и менеджер учитывает обращение (manager_calls=1)."""
    fake = ScriptedChatModel(scripted=[ValueError("boom")])
    call = ManagerAgent(fake, mode="tool").create_plan("задача")
    assert not call.ok
    assert "ValueError" in (call.error or "")
    assert fake.calls == 1
    assert call.usage.manager_calls == 1


def test_assert_exhausted_fails_when_script_not_consumed() -> None:
    """F2: assert_exhausted падает при недовыбранном сценарии."""
    fake = ScriptedChatModel(scripted=["а", "б"])
    fake.invoke([HumanMessage(content="раз")])
    with pytest.raises(AssertionError, match="not exhausted"):
        fake.assert_exhausted()


def test_assert_exhausted_passes_when_fully_consumed() -> None:
    """F2: полный расход сценария — assert_exhausted проходит."""
    fake = ScriptedChatModel(scripted=["а", "б"])
    fake.invoke([HumanMessage(content="раз")])
    fake.invoke([HumanMessage(content="два")])
    fake.assert_exhausted()  # не бросает


def test_ai_without_tokens_has_no_usage_metadata() -> None:
    """F3: ai() без токенов -> usage_metadata не ставится (None)."""
    message = ai(content="готово")
    assert isinstance(message, AIMessage)
    assert message.content == "готово"
    assert message.usage_metadata is None


def test_ai_with_tokens_has_correct_usage_metadata() -> None:
    """F3: ai() с токенами -> usage_metadata с input/output/total."""
    message = ai(content="готово", input_tokens=11, output_tokens=5)
    assert message.usage_metadata is not None
    assert message.usage_metadata["input_tokens"] == 11
    assert message.usage_metadata["output_tokens"] == 5
    assert message.usage_metadata["total_tokens"] == 16


def test_call_log_stores_list_copy() -> None:
    """F4: мутация входного списка ПОСЛЕ structured-вызова не меняет call_log."""
    from langchain_core.messages import BaseMessage, SystemMessage

    scripted = [{"raw": AIMessage(content="x"), "parsed": None, "parsing_error": None}]
    fake = ScriptedChatModel(scripted=scripted)
    runnable = fake.with_structured_output(dict, include_raw=True)
    messages: list[BaseMessage] = [SystemMessage(content="sys"), HumanMessage(content="user")]
    runnable.invoke(messages)
    assert fake.call_log[0] is not messages  # это копия, а не тот же объект
    assert fake.call_log[0][0].content == "sys"
    # Мутация исходного списка после вызова:
    messages[0] = HumanMessage(content="подмена")
    assert fake.call_log[0][0].content == "sys"  # лог не изменился
