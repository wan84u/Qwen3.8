"""Тесты фабрики LLM (ЭТАП 2): роли, пустой ключ, утечки ключа, значения Settings.

Без сети: создание ChatOpenAI не выполняет запросов.
"""

from __future__ import annotations

import pytest
from langchain_openai import ChatOpenAI

import config
from app.agents.llm import MAX_RETRIES, MissingApiKeyError, build_chat_model

KEY = "fake-key-do-not-use"


def _settings() -> config.Settings:
    """Настройки без чтения .env (герметичная autouse-фикстура уже чистит env)."""
    return config.build_settings(env_file=None)


def test_roles_pick_different_models(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLUSVIBE_API_KEY", KEY)
    settings = _settings()
    manager = build_chat_model(settings, "manager")
    worker = build_chat_model(settings, "worker")
    assert isinstance(manager, ChatOpenAI)
    assert isinstance(worker, ChatOpenAI)
    # Менеджер — дорогая модель, воркер — дешёвая (разные роли).
    assert manager.model_name == settings.MANAGER_MODEL
    assert worker.model_name == settings.WORKER_MODEL


def test_base_url_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLUSVIBE_API_KEY", KEY)
    settings = _settings()
    for role in ("manager", "worker"):
        model = build_chat_model(settings, role)
        assert model.openai_api_base == settings.BASE_URL


def test_settings_values_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLUSVIBE_API_KEY", KEY)
    model = build_chat_model(_settings(), "manager")
    assert model.temperature == 0.2
    assert model.request_timeout == 120.0
    assert model.max_retries == MAX_RETRIES
    assert MAX_RETRIES == 1


def test_empty_key_raises_before_client_created() -> None:
    settings = _settings()  # герметичная среда: PLUSVIBE_API_KEY не задан
    assert settings.PLUSVIBE_API_KEY.get_secret_value() == ""
    with pytest.raises(MissingApiKeyError, match="PLUSVIBE_API_KEY is empty"):
        build_chat_model(settings, "manager")


def test_key_not_leaked_in_repr_or_str(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLUSVIBE_API_KEY", KEY)
    model = build_chat_model(_settings(), "worker")
    assert KEY not in repr(model)
    assert KEY not in str(model)


def test_missing_key_error_message_has_no_secret_slot() -> None:
    """Текст ошибки не содержит плейсхолдера значения ключа (и самого ключа)."""
    error = MissingApiKeyError("PLUSVIBE_API_KEY is empty: set it first.")
    assert KEY not in str(error)
    assert KEY not in repr(error)
