"""Тесты app/agents/_text.py (ЭТАП 2, правки P3/P4 + доработка sanitize_data).

sanitize_data нейтрализует маркеры разделителей (<<< -> "< <<",
>>> -> ">> >") до неподвижной точки: в результате подстроки "<<<"/">>>"
отсутствуют ВКЛЮЧАЯ строки из n одинаковых угловых скобок — за один проход
замены "<<<"/">>>" на стыках остаются (<<<<< -> "< <<<), тесты ниже это ловят.
"""

from __future__ import annotations

import pytest

from app.agents._text import sanitize_data

#: Строки из n "<" и n ">" (n = 1..9), плюс с префиксом "TASK" и суффиксом "x".
_MARKER_STRINGS: list[str] = []
for _n in range(1, 10):
    _MARKER_STRINGS.append("<" * _n)
    _MARKER_STRINGS.append(">" * _n)
    _MARKER_STRINGS.append("TASK" + "<" * _n)
    _MARKER_STRINGS.append("<" * _n + "x")
    _MARKER_STRINGS.append("TASK" + ">" * _n)
    _MARKER_STRINGS.append(">" * _n + "x")


@pytest.mark.parametrize("value", _MARKER_STRINGS)
def test_marker_runs_leave_no_marker(value: str) -> None:
    """После sanitize в строке из скобок (и с TASK/x) нет ни "<<<", ни ">>>"."""
    result = sanitize_data(value)
    assert "<<<" not in result
    assert ">>>" not in result


def test_open_run_before_word_keeps_no_opening_marker() -> None:
    """'<<<<<TASK': результат не содержит поддельного '<<<TASK'."""
    result = sanitize_data("<<<<<TASK")
    assert "<<<" not in result
    assert "<<<TASK" not in result


def test_close_run_after_word_keeps_no_closing_marker() -> None:
    """'HUMAN_FEEDBACK>>>>>': результат не содержит 'HUMAN_FEEDBACK>>>'.
    (Старый код: 'HUMAN_FEEDBACK>> >>>' — закрывающий маркер на стыке остался.)"""
    result = sanitize_data("HUMAN_FEEDBACK>>>>>")
    assert ">>>" not in result
    assert "HUMAN_FEEDBACK>>>" not in result


@pytest.mark.parametrize("value", _MARKER_STRINGS + ["<<<<<", ">>>>>", "abc<<<def>>>ghi"])
def test_idempotent(value: str) -> None:
    """sanitize_data(sanitize_data(x)) == sanitize_data(x)."""
    once = sanitize_data(value)
    assert sanitize_data(once) == once


def test_single_open_marker() -> None:
    assert sanitize_data("<<<") == "< <<"


def test_single_close_marker() -> None:
    assert sanitize_data(">>>") == ">> >"
