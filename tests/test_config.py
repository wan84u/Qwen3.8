"""Hermetic-тесты конфигурации: без сети, без ключей, без .env разработчика.

Все проверки строят настройки через ``config.build_settings(env_file=...)``
с явным temp-файлом или ``None`` — настоящий ``.env`` разработчика не читается.
Герметичность для get_settings() обеспечивает autouse-фикстура
``hermetic_project_env`` в tests/conftest.py.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

import config

# Все переменные проекта, которые тесты обязаны контролировать.
# (Герметичность os.environ — в tests/conftest.py, фикстура autouse.)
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
# WORKER_MODEL (этап 9.4): дефолт google/gemini-3.8-flash В КАТАЛОГЕ
# КЛЮЧА ОТСУТСТВОВАЛ — заменён на deepseek-v4.1-flash-1017 (дешёвая,
# проверена живым вызовом live-922; каталог — `python -m app models`).
_DEFAULT_MANAGER_MODEL = "claude-sonnet-5.5"
_DEFAULT_WORKER_MODEL = "deepseek-v4.1-flash-1017"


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
    # ЭКОНОМИЯ (этап 9): final_review по умолчанию ВЫКЛЮЧЕН (было True).
    assert s.FINAL_MANAGER_REVIEW is False
    assert s.HUMAN_REVIEW_ENABLED is False
    assert s.MAX_REVISIONS == 3
    # ЭКОНОМИЯ (этап 9): tool-итераций 4 вместо 8 (было 8).
    assert s.MAX_TOOL_ITERATIONS == 4
    assert s.SANDBOX_ENABLED is True
    assert s.SANDBOX_TIMEOUT_SECONDS == 30.0
    assert s.SANDBOX_MEMORY_LIMIT == "512m"
    assert s.SANDBOX_CPU_LIMIT == 1.0
    assert s.SANDBOX_IMAGE == "python:3.12-slim"
    assert s.WORK_DIR == config.PROJECT_ROOT / "workspace"
    assert s.RUNS_DB_PATH == config.PROJECT_ROOT / "runs.db"


def test_all_eighteen_fields_present() -> None:
    # 18 = 17 прежних + SANDBOX_ENABLED (этап 9).
    assert len(config.Settings.model_fields) == 18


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
# S6: валидация BASE_URL (http(s)://, хост не пуст, срез "/", "/v1" не трогаем)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://plusvibeapi.ru", "https://plusvibeapi.ru"),
        ("http://plusvibeapi.ru", "http://plusvibeapi.ru"),
        ("https://plusvibeapi.ru/", "https://plusvibeapi.ru"),
        ("https://plusvibeapi.ru///", "https://plusvibeapi.ru"),
        # "/v1" не добавляется и не убирается: срезается только завершающий "/".
        ("https://plusvibeapi.ru/v1", "https://plusvibeapi.ru/v1"),
        ("https://plusvibeapi.ru/v1/", "https://plusvibeapi.ru/v1"),
    ],
)
def test_base_url_valid(monkeypatch: pytest.MonkeyPatch, raw: str, expected: str) -> None:
    monkeypatch.setenv("BASE_URL", raw)
    assert _build().BASE_URL == expected


@pytest.mark.parametrize(
    "raw",
    [
        "plusvibeapi.ru",  # без схемы
        "ftp://plusvibeapi.ru",  # не http(s)
        "https://",  # пустой хост
        "https:///",  # пустой хост после слешей
        "//plusvibeapi.ru",  # без схемы, со слешами
    ],
)
def test_base_url_invalid(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("BASE_URL", raw)
    with pytest.raises(ValueError, match="BASE_URL"):
        _build()


# ---------------------------------------------------------------------------
# S5: валидация SANDBOX_MEMORY_LIMIT (число + b/k/m/g, без учёта регистра)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["512m", "1g", "64K", "100b", "512M", "1G", "1024b", "2k"])
def test_memory_limit_valid(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("SANDBOX_MEMORY_LIMIT", raw)
    assert _build().SANDBOX_MEMORY_LIMIT == raw


@pytest.mark.parametrize("raw", ["lots", "512", "m", "1.5g", "512mb", "-1m", "abc", "1 g", "1.5m"])
def test_memory_limit_invalid(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("SANDBOX_MEMORY_LIMIT", raw)
    with pytest.raises(ValueError, match="SANDBOX_MEMORY_LIMIT"):
        _build()


def test_memory_limit_empty_env_is_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Расхождение (докладываем, не подгоняем): пустое ENV-значение = незадано.

    config._resolve_value считает пустое значение незаданным (действует
    дефолт) — поведение, зафиксированное в
    test_empty_env_value_falls_back_to_default; до валидатора оно не
    доходит. Сам валидатор пустую строку ОТКЛОНЯЕТ: если кто-то передаст
    "" в обход env-уровня, защита сработает.
    """
    monkeypatch.setenv("SANDBOX_MEMORY_LIMIT", "")
    assert _build().SANDBOX_MEMORY_LIMIT == "512m"
    # уровень валидатора: "" не проходит шаблон ^\\d+[bkmg]$.
    with pytest.raises(ValueError, match="SANDBOX_MEMORY_LIMIT"):
        config.Settings.model_validate({"SANDBOX_MEMORY_LIMIT": ""})


# ---------------------------------------------------------------------------
# S7: dotenv_values(interpolate=False) и честный тип env_file (Path | str)
# ---------------------------------------------------------------------------


def test_env_file_no_interpolation(tmp_path: Path) -> None:
    """${...} в значениях .env не подставляется: значение читается дословно."""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "WORKER_MODEL=real-worker\n"
        "MANAGER_MODEL=ab${WORKER_MODEL}cd\n",  # интерполяции быть не должно
        encoding="utf-8",
    )
    s = config.build_settings(env_file=env_file)
    assert s.WORKER_MODEL == "real-worker"
    assert s.MANAGER_MODEL == "ab${WORKER_MODEL}cd"


def test_env_file_accepts_str_path(tmp_path: Path) -> None:
    """env_file: str работает наравне с Path (сигнатура без object)."""
    env_file = tmp_path / ".env"
    env_file.write_text("MANAGER_MODEL=model-from-str-path\n", encoding="utf-8")
    s = config.build_settings(env_file=str(env_file))
    assert s.MANAGER_MODEL == "model-from-str-path"


def test_env_file_unset_uses_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Сентинел: env_file не передан -> читается DEFAULT_ENV_FILE.

    Подставляем DEFAULT_ENV_FILE на tmp-файл с известным значением: если
    ветка сентинела не сработает, значения из файла не будет. (Кейс
    env_file=None -> файл не читается вовсе — покрыт
    test_env_file_none_skips_file_read.)
    """
    env_file = tmp_path / "default.env"
    env_file.write_text("MANAGER_MODEL=model-from-default-env\n", encoding="utf-8")
    monkeypatch.setattr(config, "DEFAULT_ENV_FILE", env_file)
    s = config.build_settings()  # env_file не передан — сентинел
    assert s.MANAGER_MODEL == "model-from-default-env"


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
    secret = "fake-key-do-not-use"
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
