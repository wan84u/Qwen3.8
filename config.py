"""Конфигурация проекта.

Все значения читаются из переменных окружения (см. ``.env.example``)
с безопасными дефолтами, поэтому ``import config`` работает без ключей.
``import config`` не имеет побочных эффектов: файл ``.env`` читается
только при вызове :func:`build_settings` / :func:`get_settings`,
а не при импорте. Реальные переменные окружения имеют приоритет
над значениями из ``.env``. Путь к ``.env`` берётся от корня проекта
(:data:`PROJECT_ROOT`), а не от текущего каталога.

Секреты никогда не хранятся в коде литералами — только имена env-переменных.
``PLUSVIBE_API_KEY`` — :class:`pydantic.SecretStr`: значение не попадает
в ``repr``/``str``/логи; потребители вызывают ``get_secret_value()``.

Относительные пути разрешаются в абсолютные относительно корня проекта.

Валидация — pydantic-моделью :class:`Settings` (frozen).
``get_settings()`` возвращает кэшированный экземпляр;
``reset_settings_cache()`` — публичный хелпер очистки кеша для тестов.
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

__all__ = [
    "PROJECT_ROOT",
    "ENV_FILE_NAME",
    "DEFAULT_ENV_FILE",
    "StructuredOutputMode",
    "Settings",
    "build_settings",
    "get_settings",
    "reset_settings_cache",
]

# Корень проекта: родительская директория этого файла (config.py лежит в корне).
PROJECT_ROOT: Path = Path(__file__).resolve().parent

# Имя файла окружения, читаемого при построении настроек (не при импорте).
ENV_FILE_NAME = ".env"

# Файл .env по умолчанию: берётся от корня проекта, а не от cwd.
# Атрибут читается в момент вызова build_settings(), поэтому тесты могут
# подменить его (monkeypatch) на несуществующий путь — герметичность:
# ни один тест не читает .env разработчика через get_settings().
DEFAULT_ENV_FILE: Path = PROJECT_ROOT / ENV_FILE_NAME

# Режим структурированных вызовов менеджера:
#   "json" — chat.invoke() + ManagerPlan.model_validate_json (дефолт,
#            устойчив к прокси без strict structured output);
#   "tool" — with_structured_output (требуется поддержка у провайдера).
StructuredOutputMode = Literal["json", "tool"]


class _Unset:
    """Сентинел :func:`build_settings`: «читать стандартный .env в корне проекта».

    Приватный тип (а не ``object()``), чтобы параметр ``env_file`` типизировался
    честно: ``Path | str | None | _Unset`` без стирания типов. ``env_file=None``
    полностью отключает чтение файла (hermetic-тесты).
    """

    def __repr__(self) -> str:
        return "USE_PROJECT_ENV_FILE"


_UNSET_ENV_FILE = _Unset()

# Валидатор Settings: BASE_URL обязан начинаться с http(s):// и иметь хост.
_BASE_URL_RE = re.compile(r"^(https?)://(.+)$")
# Валидатор Settings: SANDBOX_MEMORY_LIMIT = цифры + суффикс b/k/m/g (без учёта регистра).
_MEMORY_LIMIT_RE = re.compile(r"\d+[bkmg]", re.IGNORECASE)


class Settings(BaseModel):
    """Валидированные настройки системы (неизменяемые).

    Имена полей совпадают 1:1 с именами env-переменных из ``.env.example``.
    Поля модели — ЕДИНСТВЕННЫЙ источник дефолтов: :func:`build_settings`
    передаёт только те значения, что реально заданы в env/``.env``.
    """

    # frozen: кэшированный экземпляр не должен мутироваться потребителями.
    # validate_default: дефолтные пути тоже проходят разрешатель
    # (превращали относительные в абсолютные) наравне с переданными значениями.
    model_config = ConfigDict(frozen=True, validate_default=True)

    # --- API (прокси PlusVibe) ---
    # Ключ API. Никогда не задается литералом в коде, только через env/``.env``.
    # SecretStr: значение отсутствует в repr/str; потребители — get_secret_value().
    # Пустой дефолт допустим: import и тесты без ключей обязаны работать.
    PLUSVIBE_API_KEY: SecretStr = Field(default=SecretStr(""))
    # Базовый URL API. Единственное место, где задается дефолтный URL.
    BASE_URL: str = "https://plusvibeapi.ru"
    # Дорогая модель: планирование, классификация риска, финальный обзор.
    # Дефолтный ID — из списка PlusVibe, присланного пользователем; фактическим
    # вызовом не проверялся. Точный выбор задаётся через ``.env``.
    # Кандидаты в рабочие модели (только для справки, без ветвлений в коде):
    #   deepseek/deepseek-v4-flash-0731
    #   qwen/qwen3.8-max
    #   qwen3.8-27b
    #   moonshotai/kimi-k3
    MANAGER_MODEL: str = "claude-sonnet-5.5"
    # Дешёвая модель: написание/правка кода, вызовы инструментов.
    # ЭТАП 9.4: прежний дефолт google/gemini-3.8-flash В КАТАЛОГЕ КЛЮЧА
    # ОТСУТСТВОВАЛ (проверено `python -m app models`) — заменён на
    # deepseek-v4.1-flash-1017: дешёвая, проверена живым вызовом (live-922
    # done), подходит на роль Рабочего. Каталог ключа — только через
    # `python -m app models` (ID перечислены в .env.example).
    WORKER_MODEL: str = "deepseek-v4.1-flash-1017"
    TEMPERATURE: float = Field(default=0.2, ge=0.0, le=2.0)
    REQUEST_TIMEOUT_SECONDS: float = Field(default=120.0, gt=0.0)
    # Режим структурированного вывода менеджера (см. StructuredOutputMode).
    STRUCTURED_OUTPUT_MODE: StructuredOutputMode = "json"
    # Финальный final_review менеджером при status=done; вызывается из
    # finalize_node (этап 4). ДЕФОЛТ false (ЭКОНОМИЯ, этап 9): один прогон
    # ИМЕЕТ ценность только если нужен вердикт дорогой модели, иначе это
    # платный повторный обзор того, что уже проверено static_check и
    # песочницей. При false — пропуск + запись в warnings (status=done без
    # вердикта НЕ должен выглядеть как проверенный).
    FINAL_MANAGER_REVIEW: bool = False

    # --- Политика и бюджеты ---
    # Вкл/выкл паузы на одобрение человека (источник правды в графе — State).
    HUMAN_REVIEW_ENABLED: bool = False
    # Максимум циклов доработки (static_check/sandbox-провал/фидбек человека).
    MAX_REVISIONS: int = Field(default=3, ge=0)
    # Максимум итераций tools_node -> worker в рамках одной ревизии.
    # ДЕФОЛТ 4 (ЭКОНОМИЯ, этап 9): на живом прогоне `a24f2cf0` Рабочий тратил
    # итерации на циклическую перезапись одного файла (17 вызовов Рабочего,
    # 23 tool-вызова) — лимит 8 всё равно упирался в rework. Меньший лимит
    # даёт ту же информацию раньше и дешевле; при необходимости поднять в .env.
    MAX_TOOL_ITERATIONS: int = Field(default=4, ge=1)

    # --- Песочница ---
    # Запускать ли скрипт в Docker (SANDBOX_ENABLED=false — ТОЛЬКО статическая
    # проверка: прогон тогда не может стать done). Нужно для окружений без
    # Docker и для дешёвой проверки графа; НЕ подменяет собой рабочий режим.
    SANDBOX_ENABLED: bool = True
    SANDBOX_TIMEOUT_SECONDS: float = Field(default=30.0, gt=0.0)
    # Лимит памяти контейнера (docker --memory / rlimit).
    SANDBOX_MEMORY_LIMIT: str = "512m"
    # Лимит CPU в ядрах (docker --cpus / rlimit CPU).
    SANDBOX_CPU_LIMIT: float = Field(default=1.0, gt=0.0)
    # Образ для изолированного запуска сгенерированных скриптов.
    SANDBOX_IMAGE: str = "python:3.12-slim"

    # --- Пути (разрешаются в абсолютные относительно PROJECT_ROOT) ---
    # Рабочая директория для генерируемых скриптов и артефактов.
    WORK_DIR: Path = Path("workspace")
    # Файл SQLite с прогонами. Имя должно совпадать с .gitignore.
    RUNS_DB_PATH: Path = Path("runs.db")

    @field_validator("WORK_DIR", "RUNS_DB_PATH", mode="before")
    @classmethod
    def _resolve_paths(cls, value: object) -> Path:
        """Относительные пути разрешает в абсолютные от корня проекта.

        Абсолютные пути (например, из env) сохраняются как есть.
        """
        path = Path(value) if isinstance(value, str) else value
        if not isinstance(path, Path):
            raise TypeError(f"expected str/Path, got {type(value).__name__}")
        return path if path.is_absolute() else (PROJECT_ROOT / path).resolve()

    @field_validator("BASE_URL")
    @classmethod
    def _validate_base_url(cls, v: str) -> str:
        """S6: схема http(s)://, хост не пуст, удаляется завершающий "/".

        Суффикс вроде "/v1" НЕ добавляется и НЕ убирается — только валидация.
        """
        m = _BASE_URL_RE.match(v)
        if m is None:
            raise ValueError("BASE_URL must start with http:// or https://")
        rest = m.group(2)
        # "https:///path": после "://" сразу слеш — хост пустой (это путь).
        if rest.startswith("/"):
            raise ValueError("BASE_URL host must not be empty")
        host = rest.rstrip("/")
        if not host:
            raise ValueError("BASE_URL host must not be empty")
        return f"{m.group(1)}://{host}"

    @field_validator("SANDBOX_MEMORY_LIMIT")
    @classmethod
    def _validate_memory_limit(cls, v: str) -> str:
        """S5: формат <число><b|k|m|g> без учёта регистра, например '512m', '1g'."""
        if _MEMORY_LIMIT_RE.fullmatch(v) is None:
            raise ValueError(
                f"SANDBOX_MEMORY_LIMIT must match ^\\d+[bkmg]$ (case-insensitive), got {v!r}"
            )
        return v


def _load_env_values(env_file: Path | None) -> dict[str, str]:
    """Разбирает ``.env`` в dict БЕЗ побочных эффектов на ``os.environ``.

    ``env_file=None`` — файл не читается вовсе (тесты). Несуществующий файл —
    пустой dict (действуют дефолты).
    """
    if env_file is None or not env_file.is_file():
        return {}
    # S7a: interpolate=False — значения вроде "ab${x}cd" не должны молча
    # искажаться подстановкой переменных python-dotenv.
    raw = dotenv_values(env_file, interpolate=False)
    # dotenv_values может вернуть None для "KEY="; пустые значения = незадано.
    return {k: v.strip() for k, v in raw.items() if v is not None and v.strip()}


def _resolve_value(name: str, dotenv: dict[str, str]) -> str | None:
    """Сырое значение переменной: сначала реальный env, затем ``.env``.

    Пустое (из пробелов) значение считается незаданным: реально заданная,
    но пустая переменная окружения не перебивает значение из ``.env``.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        raw = dotenv.get(name)
    if raw is None:
        return None
    raw = raw.strip()
    return raw or None


def build_settings(
    env_file: Path | str | None | _Unset = _UNSET_ENV_FILE,
) -> Settings:
    """Собирает настройки из реального окружения и ``.env``.

    ``env_file``:
      * сентинел (дефолт) — читать ``PROJECT_ROOT / ".env"``;
      * ``None`` — не читать файл вовсе (hermetic-тесты);
      * ``Path``/``str`` — читать указанный файл.

    Реальные переменные окружения имеют приоритет над файлом.
    Поля, не заданные нигде, получают дефолты из полей :class:`Settings`.
    """
    if env_file is _UNSET_ENV_FILE:
        target: Path | None = DEFAULT_ENV_FILE
    elif env_file is None:
        target = None
    else:
        target = Path(str(env_file))

    dotenv = _load_env_values(target)

    # Передаём только реально заданные: дефолты живут только в полях модели.
    values: dict[str, str] = {}
    for field_name in Settings.model_fields:
        raw = _resolve_value(field_name, dotenv)
        if raw is not None:
            values[field_name] = raw
    # model_validate: коэрция строк (bool/int/float/Literal/SecretStr/Path)
    # — внутреннее дело pydantic, на уровне mypy — честный вход Mapping[str, Any].
    return Settings.model_validate(values)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Кэшированный экземпляр настроек (читает стандартный ``PROJECT_ROOT/.env``).

    Перечитывает окружение только после явного :func:`reset_settings_cache`.
    """
    return build_settings()


def reset_settings_cache() -> None:
    """Очистка кеша настроек. Публичный хелпер для тестов."""
    get_settings.cache_clear()
