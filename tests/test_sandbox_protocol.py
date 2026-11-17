"""Тесты протокола песочницы (ЭТАП 4A): SandboxResult/SandboxRunner.

Без Docker. ``FakeRunner`` реализует SandboxRunner — mypy проверяет
структурное соответствие (присваивание переменной типа SandboxRunner).
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from app.sandbox.protocol import (
    SandboxResult,
    SandboxRunner,
    SandboxUnavailableError,
)


class FakeRunner:
    """Фиксированный раннер: возвращает предзаписанный результат."""

    def run(self, *, work_dir: Path, entrypoint: str, timeout_seconds: int) -> SandboxResult:
        return SandboxResult(ok=True, exit_code=0, stdout="ok", stderr="", timed_out=False)


def test_sandbox_result_is_frozen() -> None:
    """frozen dataclass: изменение поля -> именно FrozenInstanceError.

    type: ignore[misc] НУЖЕН: mypy strict ругается на запись в read-only
    property, а setattr(...) запрещён ruff (B010) и скрывал бы намерение.
    """
    result = SandboxResult(ok=True, exit_code=0, stdout="", stderr="")
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.ok = False  # type: ignore[misc]


def test_sandbox_result_defaults() -> None:
    result = SandboxResult(ok=True, exit_code=0, stdout="s", stderr="e")
    assert result.timed_out is False


def test_fake_runner_is_a_sandbox_runner() -> None:
    """Structural subtyping: присваивание переменной типа SandboxRunner."""
    runner: SandboxRunner = FakeRunner()
    out = runner.run(work_dir=Path("."), entrypoint="main.py", timeout_seconds=5)
    assert out.ok is True
    assert out.exit_code == 0


def test_unavailable_error_is_runtime_error() -> None:
    assert issubclass(SandboxUnavailableError, RuntimeError)
    err = SandboxUnavailableError("no docker")
    assert "no docker" in str(err)


def test_result_fields_are_preserved() -> None:
    result = SandboxResult(ok=False, exit_code=1, stdout="out", stderr="err", timed_out=True)
    assert (result.ok, result.exit_code, result.stdout, result.stderr, result.timed_out) == (
        False,
        1,
        "out",
        "err",
        True,
    )
