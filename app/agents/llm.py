"""Фабрика LLM-моделей (ЭТАП 2).

Единое место, где из ``config.Settings`` создаётся ``ChatOpenAI``.

Ключ API вытаскивается через ``get_secret_value()`` ТОЛЬКО здесь и никогда
не логируется и не попадает в repr/исключения. Провайдер — прокси PlusVibe
(OpenAI-совместимый): ``base_url = Settings.BASE_URL`` (в этом прокси путь
``/v1`` НЕ добавляется — см. открытые вопросы: у живого API может потребовать
``/v1``, но решение не добавлять суффикс фиксировано).

Проверено inspect по установленным версиям (langchain-openai 1.7.4,
langchain-core 1.7.6): ``model`` / ``base_url`` / ``api_key`` — алиасы полей
``model_name`` / ``openai_api_base`` / ``openai_api_key``; таймаут передаётся
в поле ``request_timeout``.
"""

from __future__ import annotations

from typing import Literal

from langchain_openai import ChatOpenAI
from pydantic import SecretStr

import config

#: Сколько раз клиент OpenAI повторяет запрос при сбое (таймаут, 5xx, 429).
#: Скрытые ретраи клиента это НЕВИДИМЫЕ расходы: они не проходят через наш
#: budget (manager_calls/worker_calls считают только invoke, а не каждый
#: сетевой retry), поэтому держим минимум.
MAX_RETRIES: int = 1


class MissingApiKeyError(RuntimeError):
    """Пустой/отсутствующий PLUSVIBE_API_KEY.

    Бросается ДО создания клиента ChatOpenAI, чтобы ошибка была понятной и не
    содержала значения ключа.

    Примечание по версиям: langchain-openai 1.7.4 / openai НЕ поставляют класса
    с таким именем — пустой ключ там роняет ``openai.OpenAIError`` при
    конструировании клиента. Класс введён проектным решением, чтобы:
      * ловить пустой ключ явно, до создания клиента (а не в глубине SDK);
      * дать тестам и узлам единый понятный тип для ветвления.
    """


def _model_id_for_role(settings: config.Settings, role: Literal["manager", "worker"]) -> str:
    """ID модели для роли: менеджер — дорогая, воркер — дешёвая."""
    return settings.MANAGER_MODEL if role == "manager" else settings.WORKER_MODEL


def build_chat_model(settings: config.Settings, role: Literal["manager", "worker"]) -> ChatOpenAI:
    """Создаёт ``ChatOpenAI`` для роли (manager/worker) из ``settings``.

    * ``model``    — ``Settings.MANAGER_MODEL`` / ``Settings.WORKER_MODEL``;
    * ``base_url`` — ``Settings.BASE_URL`` (без доп. суффикса ``/v1``);
    * ``temperature`` / ``request_timeout`` — из ``Settings``;
    * ``api_key``  — ``PLUSVIBE_API_KEY`` (SecretStr; get_secret_value()
      вызывается только здесь, в фабрике);
    * ``max_retries`` — именованная константа :data:`MAX_RETRIES`.

    Пустой ключ -> :class:`MissingApiKeyError` до создания клиента.
    """
    key = settings.PLUSVIBE_API_KEY.get_secret_value()
    if not key:
        # Сообщение без значения ключа (ключ пуст, но и в будущем не подставлять).
        raise MissingApiKeyError(
            "PLUSVIBE_API_KEY is empty: set it in the environment or .env "
            "before building chat models."
        )

    return ChatOpenAI(
        model=_model_id_for_role(settings, role),
        base_url=settings.BASE_URL,
        # openai_api_key ждёт SecretStr | Callable | None (inspect по 1.7.4):
        # передаём SecretStr, строка ключа не покидает фабрику.
        api_key=SecretStr(key),
        temperature=settings.TEMPERATURE,
        # таймаут: поле request_timeout, публичный алиас — timeout.
        timeout=settings.REQUEST_TIMEOUT_SECONDS,
        max_retries=MAX_RETRIES,
    )


__all__ = [
    "MAX_RETRIES",
    "MissingApiKeyError",
    "build_chat_model",
]
