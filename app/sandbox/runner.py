"""Docker-раннер песочницы (ЭТАП 6): единственная реализация ``SandboxRunner``.

Один прогон сгенерированного скрипта = один контейнер с такой изоляцией:

* ``network_mode="none"`` — сети нет вовсе (ни DNS, ни loopback-выхода);
* ``read_only=True`` — корневая ФС только для чтения, писать можно лишь в
  tmpfs ``/tmp`` (``rw,size=64m``); рабочая директория смонтирована ro;
* ``cap_drop=["ALL"]`` + ``security_opt=["no-new-privileges"]`` — без
  capabilities и без повышения привилегий;
* ``mem_limit`` / ``nano_cpus`` / ``pids_limit=256`` — лимиты памяти, CPU и
  числа процессов (защита от fork-бомбы);
* рабочая директория хоста монтируется ТОЛЬКО для чтения (``mode="ro"``),
  команда — ``["python", entrypoint]`` при ``working_dir="/work"``.

FAIL CLOSED (решение этапа 6): нет Docker-демона или нет образа локально —
:class:`SandboxUnavailableError`, а НЕ ``ok=False``. Fallback-исполнения на
хосте (subprocess, rlimits) нет и не будет: без контейнера раннер не может
гарантировать изоляцию, поэтому отказ честнее «тихой деградации». Узел графа
(``app/graph/nodes.py``) превращает отказ в ``needs_manual_review``.

Зависимости: ``app.sandbox.protocol`` (типы и контракт), stdlib
(``time``/``uuid``) и docker SDK. Ожидание завершения — ОПРОС
``Container.reload()`` с дедлайном по ``time.monotonic()``: на npipe (Windows)
``Container.wait(timeout=...)`` отдаёт ``requests.exceptions.ConnectionError``
вместо ``ReadTimeout`` (проверено реальным прогоном), поэтому определение
таймаута не должно зависеть от типа транспортного исключения.
Модуль НЕ импортирует ``config``, ``app.storage``, ``app.agents``,
``app.tools``, ``requests`` и сам пакет ``app.sandbox`` (только его
``protocol``) — иначе получился бы цикл: ``app/sandbox/__init__.py``
реэкспортирует этот модуль.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from collections.abc import Mapping
from pathlib import Path, PurePosixPath, PureWindowsPath

import docker
import docker.errors
from docker.client import DockerClient
from docker.models.containers import Container

from app.sandbox.protocol import SandboxResult, SandboxUnavailableError

__all__ = ["CONTAINER_PREFIX", "DockerRunner", "LOG_LIMIT", "WORK_DIR_IN_CONTAINER", "make_runner"]

#: Префикс имени контейнера: ``sbx-<8 hex>`` (уникальность — uuid4).
CONTAINER_PREFIX = "sbx-"

#: Точка монтирования рабочей директории внутри контейнера.
WORK_DIR_IN_CONTAINER = "/work"

#: Произвольный лимит на stdout/stderr в результате: 10 000 символов.
#: Ограничение защищает state графа (и чекпоинт) от мегабайтных логов;
#: оставляем ХВОСТ — причина падения печатается в конце вывода.
LOG_LIMIT = 10_000

#: Лимит числа процессов в контейнере (fork-бомба).
_PIDS_LIMIT = 256

#: tmpfs: единственное место, куда контейнеру разрешено писать.
_TMPFS = {"/tmp": "rw,size=64m"}

#: Сколько ждать завершения контейнера ПОСЛЕ kill (секунды).
_KILL_WAIT_SECONDS = 5

#: Интервал опроса состояния контейнера при ожидании завершения (секунды).
_POLL_INTERVAL_SECONDS = 0.2

#: 1 CPU = 1e9 nano_cpus (единица docker API).
_NANO_CPUS_PER_CPU = 1_000_000_000


def _truncate(text: str) -> str:
    """Обрезка вывода до :data:`LOG_LIMIT` символов (оставляем хвост)."""
    if len(text) <= LOG_LIMIT:
        return text
    return text[-LOG_LIMIT:]


def _as_exit_code(value: object) -> int | None:
    """Код возврата из значения docker API: только настоящий ``int``."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


class DockerRunner:
    """Реализация :class:`~app.sandbox.protocol.SandboxRunner` на Docker.

    ``image`` / ``memory_limit`` / ``cpu_limit`` / ``timeout_seconds`` приходят
    из настроек (``SANDBOX_IMAGE`` / ``SANDBOX_MEMORY_LIMIT`` /
    ``SANDBOX_CPU_LIMIT`` / ``SANDBOX_TIMEOUT_SECONDS``) через вызывающий код:
    модуль не читает ``config`` сам.
    """

    def __init__(
        self, image: str, memory_limit: str, cpu_limit: float, timeout_seconds: float
    ) -> None:
        self.image = image
        self.memory_limit = memory_limit
        self.cpu_limit = cpu_limit
        self.timeout_seconds = timeout_seconds

    def run(self, *, work_dir: Path, entrypoint: str, timeout_seconds: int) -> SandboxResult:
        """Запускает ``entrypoint`` из ``work_dir`` в контейнере и возвращает результат.

        Валидация ``work_dir``/``entrypoint`` идёт ДО подключения к docker:
        неверный аргумент — ``ValueError``, контейнер не создаётся и клиент не
        открывается. Контейнер ВСЕГДА удаляется в ``finally`` (``force=True``),
        даже если прогон упал или был убит по таймауту: иначе контейнеры
        копились бы на демоне после каждого сбоя. Клиент закрывается там же.
        """
        if not work_dir.is_absolute() or not work_dir.is_dir():
            raise ValueError("work_dir must be an absolute existing directory")
        # ХВОСТОВЫЕ/ЛИДИРУЮЩИЕ ПРОБЕЛЫ срезаем ДО валидации и до command:
        # "main.py " проходило проверки (не пустое, не абсолютное), а в
        # контейнере давало «файл не найден» — то есть отказ уже после
        # старта, вместо ValueError на входе.
        entrypoint = entrypoint.strip()
        entrypoint_parts = entrypoint.replace("\\", "/").split("/")
        is_absolute = (
            entrypoint.startswith(("/", "\\"))
            or PurePosixPath(entrypoint).is_absolute()
            or PureWindowsPath(entrypoint).is_absolute()
        )
        if (
            not entrypoint
            or entrypoint.lstrip().startswith("-")
            or is_absolute
            or ":" in entrypoint
            or ".." in entrypoint_parts
        ):
            # Абсолютный путь читает ФС контейнера мимо /work, а ".." выходит за /work.
            raise ValueError("entrypoint must stay within /work")

        resolved_work_dir = work_dir.resolve()
        client = self._connect()
        container: Container | None = None
        try:
            self._require_image(client)
            container = client.containers.create(
                image=self.image,
                command=["python", entrypoint],
                detach=True,
                volumes={str(resolved_work_dir): {"bind": WORK_DIR_IN_CONTAINER, "mode": "ro"}},
                working_dir=WORK_DIR_IN_CONTAINER,
                network_mode="none",
                mem_limit=self.memory_limit,
                nano_cpus=int(self.cpu_limit * _NANO_CPUS_PER_CPU),
                read_only=True,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges"],
                pids_limit=_PIDS_LIMIT,
                tmpfs=dict(_TMPFS),
                name=f"{CONTAINER_PREFIX}{uuid.uuid4().hex[:8]}",
            )
            container.start()
            return self._collect(container, self._effective_timeout(timeout_seconds))
        except docker.errors.DockerException as exc:
            # Любая ошибка docker API (create/start/logs) — отказ песочницы:
            # изоляцию гарантировать нельзя, поэтому fail closed.
            raise SandboxUnavailableError(
                f"Docker: прогон в песочнице не удался ({type(exc).__name__}): {exc}"
            ) from exc
        finally:
            if container is not None:
                self._remove(container)
            with contextlib.suppress(Exception):
                client.close()

    def _collect(self, container: Container, timeout: int) -> SandboxResult:
        """Ждёт завершения контейнера и собирает ``SandboxResult``."""
        timed_out, exit_code = self._wait_until_stopped(container, timeout)
        if timed_out:
            return self._timed_out(container)
        # Код не определён — трактуем как провал (fail closed), а не как успех.
        resolved_exit_code = 1 if exit_code is None else exit_code
        return SandboxResult(
            ok=resolved_exit_code == 0,
            exit_code=resolved_exit_code,
            stdout=_truncate(self._logs(container, stderr=False)),
            stderr=_truncate(self._logs(container, stderr=True)),
            timed_out=False,
        )

    @staticmethod
    def _wait_until_stopped(container: Container, timeout_seconds: int) -> tuple[bool, int | None]:
        """Ждёт остановки контейнера опросом ``reload()`` до дедлайна.

        Возврат: ``(timed_out, exit_code)`` — ``(False, State.ExitCode)``, если
        контейнер остановился сам, и ``(True, None)``, если истёк дедлайн.

        ПОЧЕМУ опрос, а не ``Container.wait(timeout=...)``: на npipe (Windows)
        ``container.wait(timeout=...)`` отдаёт
        ``requests.exceptions.ConnectionError`` (``Read timed out``), а НЕ
        ``requests.exceptions.ReadTimeout`` — проверено реальным прогоном
        (python:3.12-slim, ``pytest -m docker``): ловля одного ``ReadTimeout``
        оставляла ветку таймаута мёртвой, а исключение вылетало из ``run()``.
        Определение таймаута не должно зависеть от типа транспортного
        исключения, поэтому исход решают СОСТОЯНИЕ контейнера и дедлайн по
        ``time.monotonic()``: ``State.Running == False`` — завершился сам,
        дедлайн — наш таймаут (контейнер всё ещё жив). ``requests`` здесь не
        импортируется: это транзитивная зависимость docker, а не наша.
        """
        deadline = time.monotonic() + timeout_seconds
        while True:
            state: Mapping[str, object] | None
            try:
                container.reload()
                state = container.attrs.get("State")
            except Exception:  # noqa: BLE001 - сбой опроса не повод падать: решает дедлайн
                # npipe (Windows) отдаёт requests.exceptions.ConnectionError вместо
                # ReadTimeout — проверено реальным прогоном; продолжаем polling.
                state = None
            if isinstance(state, dict) and not state.get("Running", False):
                return False, _as_exit_code(state.get("ExitCode"))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True, None
            time.sleep(min(_POLL_INTERVAL_SECONDS, remaining))

    @staticmethod
    def _timed_out(container: Container) -> SandboxResult:
        """Таймаут: убить контейнер, коротко дождаться и вернуть ``timed_out``.

        Вывод убитого контейнера не отдаём (``stdout``/``stderr`` пустые):
        частичный вывод выглядел бы как полный результат прогона, а причина
        провала уже выражена флагом ``timed_out``. ``exit_code`` тоже ``None``:
        код убитого контейнера (137) — это сигнал docker, а не исход скрипта.
        Контейнер удалит ``run`` в своём ``finally`` (``remove(force=True)``).
        """
        # Контейнер мог завершиться сам между дедлайном и kill: ошибка kill
        # (контейнер уже остановлен) исхода не меняет — таймаут уже состоялся.
        with contextlib.suppress(Exception):
            container.kill()
        # Короткое дожидание после kill: даём docker зафиксировать остановку,
        # иначе remove(force=True) в finally гонится с демоном. Ошибка опроса
        # и исчерпание _KILL_WAIT_SECONDS таймаут НЕ отменяют.
        with contextlib.suppress(Exception):
            DockerRunner._settle_after_kill(container)
        return SandboxResult(ok=False, exit_code=None, stdout="", stderr="", timed_out=True)

    @staticmethod
    def _settle_after_kill(container: Container) -> int | None:
        """Короткое дожидание после ``kill()``: ``State.ExitCode`` или ``None``.

        Нужно, чтобы docker успел зафиксировать остановку до ``remove`` в
        ``finally``. Ошибки опроса и исчерпание :data:`_KILL_WAIT_SECONDS` не
        пробрасываются — таймаут уже состоялся, а ``remove(force=True)`` всё
        равно выполнится. Код возврата здесь только диагностический: наружу
        из ветки таймаута он не идёт (там ``exit_code=None``).
        """
        deadline = time.monotonic() + _KILL_WAIT_SECONDS
        while True:
            state: Mapping[str, object] | None
            try:
                container.reload()
                state = container.attrs.get("State")
            except Exception:  # noqa: BLE001 - см. _wait_until_stopped: решает дедлайн
                state = None
            if isinstance(state, dict) and not state.get("Running", False):
                return _as_exit_code(state.get("ExitCode"))
            if time.monotonic() >= deadline:
                return None
            time.sleep(_POLL_INTERVAL_SECONDS)

    @staticmethod
    def _logs(container: Container, *, stderr: bool) -> str:
        """Логи контейнера: docker отдаёт общий поток, поэтому читаем по частям."""
        raw = container.logs(stdout=not stderr, stderr=stderr)
        return raw.decode("utf-8", errors="replace")

    @staticmethod
    def _remove(container: Container) -> None:
        """Удаляет контейнер (``force=True``); ошибку удаления не пробрасывает.

        Иначе ``NotFound``/``APIError`` на удалении маскировал бы уже полученный
        результат прогона (и превращал бы успешный прогон в отказ песочницы).
        """
        # Ошибка удаления не должна маскировать уже полученный результат
        # прогона (NotFound/APIError на remove превратили бы успех в отказ).
        with contextlib.suppress(docker.errors.DockerException):
            container.remove(force=True)

    def _connect(self) -> DockerClient:
        """Клиент docker из окружения; недоступность демона — отказ песочницы."""
        try:
            return docker.from_env()
        except docker.errors.DockerException as exc:
            raise SandboxUnavailableError(
                f"Docker-демон недоступен ({type(exc).__name__}): {exc}"
            ) from exc

    def _require_image(self, client: DockerClient) -> None:
        """Образ обязан быть локально: pull в раннере запрещён (нет сети)."""
        try:
            client.images.get(self.image)
        except docker.errors.ImageNotFound as exc:
            raise SandboxUnavailableError(
                f"образ песочницы {self.image!r} не найден локально (pull не выполняется): {exc}"
            ) from exc
        except docker.errors.DockerException as exc:
            raise SandboxUnavailableError(
                f"Docker: не удалось получить образ {self.image!r} ({type(exc).__name__}): {exc}"
            ) from exc

    def _effective_timeout(self, timeout_seconds: int) -> int:
        """Таймаут прогона: аргумент ``run``; не положительный — дефолт конструктора.

        Два таймаута (решение этапа 6): аргумент ``run`` главнее; если он
        ``<= 0``, берётся ``timeout_seconds`` конструктора (из
        ``SANDBOX_TIMEOUT_SECONDS``) с полом 1 с — нулевой/отрицательный
        таймаут означал бы «без ожидания» и мгновенный ложный таймаут.
        """
        if timeout_seconds > 0:
            return int(timeout_seconds)
        return max(int(self.timeout_seconds), 1)


def make_runner(
    image: str, memory_limit: str, cpu_limit: float, timeout_seconds: float
) -> DockerRunner:
    """Вспомогательная фабрика: ``DockerRunner`` из значений настроек.

    Нужна вызывающему коду, который уже прочитал ``config`` (сам пакет
    ``app.sandbox`` настроек не читает).
    """
    return DockerRunner(
        image=image, memory_limit=memory_limit, cpu_limit=cpu_limit, timeout_seconds=timeout_seconds
    )
