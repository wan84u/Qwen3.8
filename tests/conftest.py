"""Общие pytest-фикстуры проекта.

Герметичность (блок 0.1): ни один тест проекта не должен читать .env
разработчика через config.get_settings(). Autouse-фикстура удаляет все
переменные проекта из os.environ и перенаправляет config.DEFAULT_ENV_FILE
на несуществующий tmp-путь, поэтому даже дефолтный путь (сентинел)
файл не находит.

Сетевая герметичность (этап 2): autouse-фикстура ``no_real_network``
запрещает любой реальный выход в сеть (socket.connect / getaddrinfo /
create_connection / http.client), поэтому ни один тест не сможет молча
закликать реальный API. Исключение — тесты с маркером ``live``
(регистрация в pyproject; по умолчанию пропускаются, включаются явно:
``pytest -m live``).

Docker-интеграционные тесты (этап 6): маркер ``docker`` + фикстура
``docker_client``. Фикстура пропускает тест (graceful skip), если не задан
``SANDBOX_TEST_IMAGE``, недоступен Docker-демон или образа нет локально. Поэтому
обычный ``pytest`` не требует Docker, а юнит-тесты раннера работают на
mock-клиенте.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import NoReturn

import docker
import docker.errors
import pytest
from docker.client import DockerClient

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

_NETWORK_BLOCKED = (
    "Реальная сеть запрещена в тестах (autouse no_real_network): "
    "тесты без ключей не ходят в сеть; для реального API используйте "
    "маркер @pytest.mark.live."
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


@pytest.fixture(autouse=True)
def skip_live_by_default(request: pytest.FixtureRequest) -> Iterable[None]:
    """Тесты ``@pytest.mark.live`` (реальная сеть/API) пропускаются по умолчанию.

    Включаются явно: ``pytest -m live``. Тогда autouse-фикстура срабатывает
    только на live-тесты, и ``-m live`` их уже отфильтровал — противоречия нет.
    """
    if request.node.get_closest_marker("live") is not None:
        pytest.skip("live-тест: реальный сетевой вызов; запускается только через pytest -m live")
    yield


@pytest.fixture(autouse=True)
def no_real_network(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterable[None]:
    """Запрет реальной сети на каждый тест, кроме помеченных ``@pytest.mark.live``.

    Перекрывает основные точки выхода: DNS-решение (getaddrinfo), TCP-
    соединение (socket.connect и socket.create_connection) и http.client.
    Тесты с маркером ``live`` не блокируются; они по умолчанию не
    запускаются (см. pyproject: live-маркер + addopts).
    """
    if request.node.get_closest_marker("live") is not None:
        yield
        return

    import http.client as http_client
    import socket

    def _guard(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError(_NETWORK_BLOCKED)

    monkeypatch.setattr(socket, "create_connection", _guard)
    monkeypatch.setattr(socket, "getaddrinfo", _guard)
    monkeypatch.setattr(socket.socket, "connect", _guard)
    monkeypatch.setattr(http_client.HTTPConnection, "connect", _guard)
    yield


_SANDBOX_TEST_IMAGE_ENV = "SANDBOX_TEST_IMAGE"


def _test_image() -> str:
    return os.environ.get(_SANDBOX_TEST_IMAGE_ENV, "").strip()


@pytest.fixture
def docker_client() -> Iterator[DockerClient]:
    """Реальный Docker-клиент для ``@pytest.mark.docker``; иначе skip.

    Пропуск (а не падение) в трёх случаях: не задан ``SANDBOX_TEST_IMAGE``,
    Docker-демон недоступен или образа нет локально (pull в тестах не
    выполняется — сети нет). Так обычный ``pytest`` не требует Docker:
    юнит-тесты раннера работают на mock-клиенте, а docker-тесты честно
    помечаются skipped.
    """
    image = _test_image()
    if not image:
        pytest.skip(f"docker-тест: {_SANDBOX_TEST_IMAGE_ENV} не задан")
    try:
        client = docker.from_env()
    except docker.errors.DockerException as exc:
        pytest.skip(f"docker-тест: демон недоступен ({type(exc).__name__})")
    try:
        client.images.get(image)
    except docker.errors.ImageNotFound:
        pytest.skip(f"docker-тест: образа {image!r} нет локально")
    except docker.errors.DockerException as exc:
        pytest.skip(f"docker-тест: docker API недоступен ({type(exc).__name__})")
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def sandbox_image() -> str:
    """Образ песочницы из окружения теста (нужен docker-тестам).

    Значение приходит из ``SANDBOX_TEST_IMAGE``; отсутствие переменной —
    не ошибка конфигурации, а повод пропустить docker-тест (см.
    ``docker_client``), поэтому здесь только чтение.
    """
    image = _test_image()
    if not image:
        pytest.skip(f"docker-тест: {_SANDBOX_TEST_IMAGE_ENV} не задан")
    return image
