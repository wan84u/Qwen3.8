"""Hermetic-тесты конфигурации: без сети, без ключей, без .env разработчика.

Все проверки строят настройки через ``config.build_settings(env_file=...)``
с явным temp-файлом или ``None`` — настоящий ``.env`` разработчика не читается.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

import config

# Все переменные проекта, которые тесты обязаны контролировать.
_PROJECT_ENV_NAMES: tuple[str, ...] = (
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

# Единственное место в тестах, где сверяются конкретные имена моделей.
# Остальные тесты не зависят от имён (проверяют только непустые строки).
# При смене дефолтов в config меняется только эта пара констант.
_DEFAULT_MANAGER_MODEL = "claude-sonnet-5.5"
_DEFAULT_WORKER_MODEL = "google/gemini-3.8-flash"


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch: pytest.MonkeyPatch) -> Iterable[None]:
    """Сбрасывает ВСЕ переменные проекта и кеш настроек на время каждого теста."""
    monkeypatch.delenv("PLUSVIBE_API_KEY", raising=False)
    for name in _PROJECT_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    config.reset_settings_cache()
    yield
    config.reset_settings_cache()


def _build() -> config.Settings:
    """Настройки без чтения какого-либо .env (только env + дефолты)."""
    return config.build_settings(env_file=None)


# ---------------------------------------------------------------------------
# Дефолты всех полей
# ---------------------------------------------------------------------------


def test_defaults_all_fields() -> None:
    s = _build()
    assert s.PLUSVIBE_API_KEY.get_secret_value() == ""
    assert s.BASE_URL == "https://plusvibeapi.ru"
    assert s.MANAGER_MODEL == _DEFAULT_MANAGER_MODEL
    assert s.WORKER_MODEL == _DEFAULT_WORKER_MODEL
    assert s.TEMPERATURE == 0.2
    assert s.REQUEST_TIMEOUT_SECONDS == 120.0
    assert s.STRUCTURED_OUTPUT_MODE == "json"
    assert s.FINAL_MANAGER_REVIEW is True
    assert s.HUMAN_REVIEW_ENABLED is False
    assert s.MAX_REVISIONS == 3
    assert s.MAX_TOOL_ITERATIONS == 8
    assert s.SANDBOX_TIMEOUT_SECONDS == 30.0
    assert s.SANDBOX_MEMORY_LIMIT == "512m"
    assert s.SANDBOX_CPU_LIMIT == 1.0
    assert s.SANDBOX_IMAGE == "python:3.12-slim"
    assert s.WORK_DIR == config.PROJECT_ROOT / "workspace"
    assert s.RUNS_DB_PATH == config.PROJECT_ROOT / "runs.db"


def test_all_seventeen_fields_present() -> None:
    assert len(config.Settings.model_fields) == 17


# ---------------------------------------------------------------------------
# Разбор булевых и ошибки на мусоре
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("true", True),
        ("True", True),
        ("1", True),
        ("yes", True),
        ("on", True),
        ("false", False),
        ("False", False),
        ("0", False),
        ("no", False),
        ("off", False),
    ],
)
def test_bool_parsing(monkeypatch: pytest.MonkeyPatch, raw: str, expected: bool) -> None:
    monkeypatch.setenv("HUMAN_REVIEW_ENABLED", raw)
    assert _build().HUMAN_REVIEW_ENABLED is expected


@pytest.mark.parametrize("raw", ["maybe", "2", "TRUEB"])
def test_bool_garbage_raises(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("HUMAN_REVIEW_ENABLED", raw)
    with pytest.raises(ValueError, match="HUMAN_REVIEW_ENABLED"):
        _build()


def test_non_numeric_max_revisions_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_REVISIONS", "три")
    with pytest.raises(ValueError, match="MAX_REVISIONS"):
        _build()


@pytest.mark.parametrize("raw", ["xml", "auto", "1"])
def test_structured_output_mode_out_of_set_raises(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("STRUCTURED_OUTPUT_MODE", raw)
    with pytest.raises(ValueError, match="STRUCTURED_OUTPUT_MODE"):
        _build()


def test_empty_env_value_falls_back_to_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пустое значение (KEY=) считается незаданным — действует дефолт."""
    monkeypatch.setenv("STRUCTURED_OUTPUT_MODE", "")
    assert _build().STRUCTURED_OUTPUT_MODE == "json"


@pytest.mark.parametrize("raw", ["json", "tool"])
def test_structured_output_mode_valid(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("STRUCTURED_OUTPUT_MODE", raw)
    s = _build()
    assert s.STRUCTURED_OUTPUT_MODE == raw


# ---------------------------------------------------------------------------
# Пути — абсолютные
# ---------------------------------------------------------------------------


def test_paths_are_absolute() -> None:
    s = _build()
    assert s.WORK_DIR.is_absolute()
    assert s.RUNS_DB_PATH.is_absolute()
    assert str(s.WORK_DIR).startswith(str(config.PROJECT_ROOT))


def test_absolute_env_path_preserved(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    custom = tmp_path / "custom-work"
    monkeypatch.setenv("WORK_DIR", str(custom))
    s = _build()
    assert s.WORK_DIR == custom


# ---------------------------------------------------------------------------
# Кеш и перечитывание
# ---------------------------------------------------------------------------


def test_reset_settings_cache_reloads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    config.reset_settings_cache()
    first = config.get_settings()
    assert first.MAX_REVISIONS == 3

    monkeypatch.setenv("MAX_REVISIONS", "7")
    # Без сброса кеша — всё ещё дефолт (кэш).
    assert config.get_settings().MAX_REVISIONS == 3

    config.reset_settings_cache()
    second = config.get_settings()
    assert second.MAX_REVISIONS == 7
    assert first is not second


def test_get_settings_cached_until_reset() -> None:
    config.reset_settings_cache()
    assert config.get_settings() is config.get_settings()


# ---------------------------------------------------------------------------
# SecretStr: ключ не виден в repr/str
# ---------------------------------------------------------------------------


def test_api_key_not_in_repr_or_str(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "sk-super-secret-12345"
    monkeypatch.setenv("PLUSVIBE_API_KEY", secret)
    s = _build()
    assert s.PLUSVIBE_API_KEY.get_secret_value() == secret
    assert secret not in repr(s)
    assert secret not in str(s)
    # model_dump(mode='json') маскирует SecretStr до '**********'.
    dumped: dict[str, Any] = s.model_dump(mode="json")
    assert dumped["PLUSVIBE_API_KEY"] == "**********"


# ---------------------------------------------------------------------------
# .env: чтение файла и приоритет реального окружения
# ---------------------------------------------------------------------------


def test_env_file_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "MANAGER_MODEL=model-from-file\nMAX_REVISIONS=5\n",
        encoding="utf-8",
    )
    # Никакого .env в реальном окружении.
    s = config.build_settings(env_file=env_file)
    assert s.MANAGER_MODEL == "model-from-file"
    assert s.MAX_REVISIONS == 5
    # Непривязанное поле осталось дефолтным (непустая строка, не файл).
    assert s.WORKER_MODEL == _DEFAULT_WORKER_MODEL


def test_real_env_overrides_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("MANAGER_MODEL=model-from-file\n", encoding="utf-8")
    monkeypatch.setenv("MANAGER_MODEL", "model-from-real-env")
    s = config.build_settings(env_file=env_file)
    assert s.MANAGER_MODEL == "model-from-real-env"


def test_missing_env_file_falls_back_to_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = config.build_settings(env_file=tmp_path / "no-such-file.env")
    assert s.MANAGER_MODEL == _DEFAULT_MANAGER_MODEL


def test_env_file_none_skips_file_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Даже если в корне лежит .env, env_file=None его игнорирует.
    (tmp_path / ".env").write_text("MAX_REVISIONS=99\n", encoding="utf-8")
    # build_settings(env_file=None) не знает про tmp_path вообще:
    s = config.build_settings(env_file=None)
    assert s.MAX_REVISIONS == 3


def test_empty_value_in_env_file_is_ignored(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("MANAGER_MODEL=\nWORKER_MODEL=worker-from-file\n", encoding="utf-8")
    s = config.build_settings(env_file=env_file)
    # Пустое значение = незадано -> дефолт.
    assert s.MANAGER_MODEL == _DEFAULT_MANAGER_MODEL
    assert s.WORKER_MODEL == "worker-from-file"


def test_import_config_has_no_env_side_effects() -> None:
    """import config не читает .env и не трогает os.environ (dotenv_values, не load_dotenv)."""
    # Если бы кто-то использовал load_dotenv при импорте, переменные проекта
    # появились бы в os.environ — проверяем, что этого не произошло.
    for name in _PROJECT_ENV_NAMES:
        assert os.environ.get(name) is None, f"{name} попал в os.environ после импорта"
