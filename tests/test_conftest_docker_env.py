"""Тесты фикстур ``tests/conftest.py`` для docker-интеграции (этап 6).

``SANDBOX_TEST_IMAGE`` — переменная ТОЛЬКО тестов, а не настройка проекта:
её нет в ``PROJECT_ENV_NAMES``, иначе autouse-фикстура вычищала бы её из
окружения и docker-тесты молча теряли бы образ.
"""

from __future__ import annotations

import pytest

import tests.conftest as conftest


def test_sandbox_test_image_is_not_project_env() -> None:
    assert "SANDBOX_TEST_IMAGE" not in conftest.PROJECT_ENV_NAMES


def test_test_image_reads_and_strips_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANDBOX_TEST_IMAGE", " img:1 ")
    assert conftest._test_image() == "img:1"


def test_test_image_is_empty_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SANDBOX_TEST_IMAGE", raising=False)
    assert conftest._test_image() == ""
