"""Общие pytest-фикстуры проекта.

Герметичность (блок 0.1): ни один тест проекта не должен читать .env
разработчика через config.get_settings(). Autouse-фикстура удаляет все
переменные проекта из os.environ и перенаправляет config.DEFAULT_ENV_FILE
на несуществующий tmp-путь, поэтому даже дефолтный путь (сентинел)
файл не находит.

Фикстура с блокировкой сети НАСКОЛЬКО ВОЗМОЖНО сознательно не здесь:
она появится вместе с первым кодом, который может ходить в сеть (этап 2).
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

import pytest

import config

#: Зеркало имён полей config.Settings. Если в Settings добавлено поле,
#: его имя нужно добавить сюда же, иначе тесты могут просочиться в
#: окружение разработчика.
PROJECT_ENV_NAMES: tuple[str, ...] = (
    "PLUSVIBE_API_KEY",
    "BASE_URL",
    "MANAGER_MODEL",
    "WORKER_MODEL",
    "TEMPERATURE",
    "REQUEST_TIMEOUT_SECONDS",
    "STRUCTURED_OUTPUT_MODE",
    "FINAL_MANAGER_REVIEW",
    "HUMAN_REVIEW_ENABLED",
    "MAX_REVISIONS",
    "MAX_TOOL_ITERATIONS",
    "SANDBOX_TIMEOUT_SECONDS",
    "SANDBOX_MEMORY_LIMIT",
    "SANDBOX_CPU_LIMIT",
    "SANDBOX_IMAGE",
    "WORK_DIR",
    "RUNS_DB_PATH",
)


@pytest.fixture(autouse=True)
def hermetic_project_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterable[None]:
    """Чистое окружение на каждый тест: без переменных проекта и без .env."""
    for name in PROJECT_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    # DEFAULT_ENV_FILE подменяется на несуществующий путь: get_settings()
    # (сентинел) не может найти .env разработчика.
    monkeypatch.setattr(config, "DEFAULT_ENV_FILE", tmp_path / "nonexistent.env")
    config.reset_settings_cache()
    yield
    config.reset_settings_cache()
