"""Тесты Docker-раннера песочницы (ЭТАП 6).

Юнит-тесты мокают ``docker.from_env`` (unittest.mock — без демона и без сети):
проверяются аргументы ``container.create(...)``, чтение кода выхода, обрезка
вывода, ОПРЕДЕЛЕНИЕ ТАЙМАУТА (опрос ``reload()`` с дедлайном, kill, пустые
stdout/stderr), обязательное удаление контейнера в ``finally`` и
fail-closed-перевод любых ошибок docker в ``SandboxUnavailableError``.

Ожидание проверяется на управляемых часах (:class:`_Clock`): ``sleep`` двигает
``time.monotonic()``, а не реальное время, поэтому тесты таймаута мгновенные и
детерминированные. Состояние контейнера проигрывается сценарием
:func:`_container` — это позволяет проверить главный дефект раунда 1: на npipe
(Windows) ``container.wait(timeout=...)`` отдаёт
``requests.exceptions.ConnectionError`` вместо ``ReadTimeout``, поэтому раннер
НЕ должен опираться на тип транспортного исключения (``container.wait`` не
вызывается вовсе).

Интеграционные тесты (``@pytest.mark.docker``) идут на РЕАЛЬНОМ демоне и
требуют локально установленного образа из ``SANDBOX_TEST_IMAGE``; если демон/образ
недоступны или переменная не задана, фикстура ``docker_client`` их graceful
пропускает (pull в тестах не выполняется — сети нет). Команды с кириллицей в
командную строку не вставляем; в контейнеры идёт только ASCII.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from app.sandbox.protocol import SandboxResult, SandboxRunner, SandboxUnavailableError
from app.sandbox.runner import (
    CONTAINER_PREFIX,
    LOG_LIMIT,
    WORK_DIR_IN_CONTAINER,
    DockerRunner,
    make_runner,
)

IMAGE = "sandbox-image:test"
MEMORY = "512m"
CPU = 1.5
TIMEOUT = 30.0


def _runner(**overrides: Any) -> DockerRunner:
    params: dict[str, Any] = {
        "image": IMAGE,
        "memory_limit": MEMORY,
        "cpu_limit": CPU,
        "timeout_seconds": TIMEOUT,
    }
    params.update(overrides)
    return DockerRunner(
        image=str(params["image"]),
        memory_limit=str(params["memory_limit"]),
        cpu_limit=float(params["cpu_limit"]),
        timeout_seconds=float(params["timeout_seconds"]),
    )


class _Clock:
    """Управляемые монотонные часы: ``sleep`` двигает время, а не ждёт его."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _use_clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """Подменяет модуль ``time`` в раннере управляемыми часами."""
    clock = _Clock()
    monkeypatch.setattr("app.sandbox.runner.time", clock)
    return clock


def _container(
    states: Sequence[Mapping[str, object]],
    *,
    reload_error: BaseException | None = None,
    error_polls: int = 0,
    kill_error: BaseException | None = None,
    remove_error: BaseException | None = None,
    stdout: bytes = b"stdout-out\n",
    stderr: bytes = b"stderr-out\n",
) -> mock.MagicMock:
    """Фейковый контейнер: ``reload()`` проигрывает сценарий состояний.

    ``states`` — значения ``attrs["State"]``, которые отдаёт ОЧЕРЕДНОЙ
    ``reload()``; последнее значение повторяется (контейнер «залип» в нём).
    ``reload_error`` поднимается на первых ``error_polls`` опросах
    (``error_polls=-1`` — на всех): так эмулируется сбой транспорта npipe.
    """
    container = mock.MagicMock()
    container.attrs = {"State": {"Running": True}}
    queue = [dict(state) for state in states]
    assert queue, "нужен хотя бы один сценарий состояния"
    remaining_errors = error_polls

    def _reload() -> None:
        nonlocal remaining_errors
        if reload_error is not None and remaining_errors != 0:
            remaining_errors -= 1
            raise reload_error
        container.attrs = {"State": queue.pop(0) if len(queue) > 1 else dict(queue[0])}

    container.reload.side_effect = _reload
    if kill_error is not None:
        container.kill.side_effect = kill_error
    if remove_error is not None:
        container.remove.side_effect = remove_error
    container.logs.side_effect = [stdout, stderr]
    return container


def _patch_docker(monkeypatch: pytest.MonkeyPatch, container: mock.MagicMock) -> mock.MagicMock:
    """Клиент, у которого ``containers.create`` возвращает заданный контейнер."""
    client = mock.MagicMock()
    client.containers.create.return_value = container
    monkeypatch.setattr("app.sandbox.runner.docker.from_env", lambda: client)
    return client


def _mocks(
    monkeypatch: pytest.MonkeyPatch,
    *,
    image_error: BaseException | None = None,
    exit_code: int = 0,
    stdout: bytes = b"stdout-out\n",
    stderr: bytes = b"stderr-out\n",
) -> tuple[mock.MagicMock, mock.MagicMock]:
    """Фейковый docker-клиент: образ есть, контейнер создан и уже завершился."""
    container = _container(
        [{"Running": False, "ExitCode": exit_code}], stdout=stdout, stderr=stderr
    )
    client = mock.MagicMock()
    if image_error is not None:
        client.images.get.side_effect = image_error
    client.containers.create.return_value = container
    monkeypatch.setattr("app.sandbox.runner.docker.from_env", lambda: client)
    return client, container


def _docker_exc(message: str) -> Exception:
    import docker.errors

    return docker.errors.DockerException(message)


def test_make_runner_returns_docker_runner() -> None:
    runner = make_runner(IMAGE, MEMORY, CPU, 12.0)
    assert isinstance(runner, DockerRunner)
    assert (runner.image, runner.memory_limit, runner.cpu_limit, runner.timeout_seconds) == (
        IMAGE,
        MEMORY,
        CPU,
        12.0,
    )


def test_constructor_stores_params() -> None:
    runner = _runner()
    assert (runner.image, runner.memory_limit, runner.cpu_limit, runner.timeout_seconds) == (
        IMAGE,
        MEMORY,
        CPU,
        TIMEOUT,
    )


def test_create_called_with_expected_kwargs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Проверка полного набора изоляционных аргументов ``container.create``."""
    client, _container_mock = _mocks(monkeypatch)
    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)

    assert result.ok is True
    kwargs = client.containers.create.call_args.kwargs
    assert kwargs["image"] == IMAGE
    assert kwargs["command"] == ["python", "main.py"]
    assert kwargs["detach"] is True
    assert kwargs["volumes"] == {
        str(tmp_path.resolve()): {"bind": WORK_DIR_IN_CONTAINER, "mode": "ro"}
    }
    assert kwargs["working_dir"] == WORK_DIR_IN_CONTAINER
    assert kwargs["network_mode"] == "none"
    assert kwargs["mem_limit"] == MEMORY
    assert kwargs["nano_cpus"] == 1_500_000_000
    assert kwargs["read_only"] is True
    assert kwargs["cap_drop"] == ["ALL"]
    assert kwargs["security_opt"] == ["no-new-privileges"]
    assert kwargs["pids_limit"] == 256
    assert kwargs["tmpfs"] == {"/tmp": "rw,size=64m"}
    client.close.assert_called_once_with()


# ---------------------------------------------------------------------------
# Валидация аргументов ДО подключения к docker (этап 6, задача 2)
# ---------------------------------------------------------------------------


def test_relative_work_dir_is_rejected_before_docker_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = mock.Mock(side_effect=AssertionError("docker must not connect"))
    monkeypatch.setattr("app.sandbox.runner.docker.from_env", connect)
    with pytest.raises(ValueError, match="work_dir"):
        _runner().run(work_dir=Path("relative"), entrypoint="main.py", timeout_seconds=7)
    connect.assert_not_called()


def test_missing_work_dir_is_rejected_before_docker_connect(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    connect = mock.Mock(side_effect=AssertionError("docker must not connect"))
    monkeypatch.setattr("app.sandbox.runner.docker.from_env", connect)
    with pytest.raises(ValueError, match="work_dir"):
        _runner().run(work_dir=tmp_path / "missing", entrypoint="main.py", timeout_seconds=7)
    connect.assert_not_called()


@pytest.mark.parametrize(
    "entrypoint",
    [
        "",
        "   ",
        "-i",
        # Пробелы вокруг не спасают «-i»: strip до проверки.
        "   -i   ",
        # Абсолютные пути в любой нотации: posix, windows-диск, UNC, ведущий "\".
        "/etc/passwd",
        "C:/x.py",
        r"..\x.py",
        "a/../../x.py",
        r"\\srv\x.py",
        "sub/../x.py",
    ],
)
def test_invalid_entrypoint_is_rejected_before_docker_connect(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entrypoint: str
) -> None:
    """Невалидный entrypoint -> ValueError, контейнер НЕ создаётся."""
    connect = mock.Mock(side_effect=AssertionError("docker must not connect"))
    monkeypatch.setattr("app.sandbox.runner.docker.from_env", connect)
    with pytest.raises(ValueError, match="entrypoint"):
        _runner().run(work_dir=tmp_path, entrypoint=entrypoint, timeout_seconds=7)
    connect.assert_not_called()


def test_relative_entrypoint_is_allowed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client, _container_mock = _mocks(monkeypatch)
    _runner().run(work_dir=tmp_path, entrypoint="sub/x.py", timeout_seconds=7)
    client.containers.create.assert_called_once()


def test_entrypoint_surrounding_spaces_are_stripped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """«main.py » раньше проходило валидацию и давало «файл не найден» уже в контейнере."""
    client, _container_mock = _mocks(monkeypatch)

    _runner().run(work_dir=tmp_path, entrypoint="  main.py  ", timeout_seconds=7)

    assert client.containers.create.call_args.kwargs["command"] == ["python", "main.py"]


# ---------------------------------------------------------------------------
# Имя контейнера, код возврата, вывод
# ---------------------------------------------------------------------------


def test_create_container_name_has_prefix_and_uuid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, _container_mock = _mocks(monkeypatch)
    _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    name = client.containers.create.call_args.kwargs["name"]
    assert name.startswith(CONTAINER_PREFIX)
    suffix = name[len(CONTAINER_PREFIX) :]
    assert len(suffix) == 8
    assert re.fullmatch(r"[0-9a-f]{8}", suffix)


def test_exit_zero_is_ok(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _mocks(monkeypatch, exit_code=0)
    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    assert result == SandboxResult(
        ok=True, exit_code=0, stdout="stdout-out\n", stderr="stderr-out\n"
    )


def test_exit_nonzero_is_not_ok(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _mocks(monkeypatch, exit_code=3)
    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    assert result.ok is False
    assert result.exit_code == 3
    assert result.timed_out is False


def test_exit_code_reads_attrs_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _mocks(monkeypatch, exit_code=7)
    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    assert result.exit_code == 7
    assert result.ok is False


def test_stopped_state_is_detected_by_reload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Завершение определяется по ``State.Running == False`` после reload."""
    container = _container([{"Running": False, "ExitCode": 0}])
    _patch_docker(monkeypatch, container)

    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    assert result.ok is True
    assert container.reload.called


def test_missing_exit_code_in_state_is_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """State без ExitCode: неизвестный исход = провал (exit_code=1), не успех."""
    container = _container([{"Running": False}])
    _patch_docker(monkeypatch, container)

    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    assert result.exit_code == 1
    assert result.ok is False


def test_bool_exit_code_in_state_is_not_an_int(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """bool не является int-кодом (_as_exit_code) -> fail closed, exit_code=1."""
    container = _container([{"Running": False, "ExitCode": True}])
    _patch_docker(monkeypatch, container)

    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    assert result.exit_code == 1


def test_string_exit_code_in_state_is_not_an_int(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Строковый код ("0") тоже не int -> fail closed."""
    container = _container([{"Running": False, "ExitCode": "0"}])
    _patch_docker(monkeypatch, container)

    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    assert result.exit_code == 1
    assert result.ok is False


def test_stdout_is_collected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    container = _container([{"Running": False, "ExitCode": 0}], stdout=b"hello\n", stderr=b"warn\n")
    _patch_docker(monkeypatch, container)

    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    assert result.stdout == "hello\n"
    assert result.stderr == "warn\n"
    container.logs.assert_any_call(stdout=True, stderr=False)
    container.logs.assert_any_call(stdout=False, stderr=True)


def test_stdout_truncated_to_tail(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    big = b"A" * (LOG_LIMIT + 500)
    _mocks(monkeypatch, stdout=big, stderr=b"e")
    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    assert len(result.stdout) == LOG_LIMIT
    assert result.stdout == "A" * LOG_LIMIT


def test_stderr_truncated_to_tail(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    big = b"B" * (LOG_LIMIT + 100)
    _mocks(monkeypatch, stdout=b"o", stderr=big)
    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    assert len(result.stderr) == LOG_LIMIT
    assert result.stderr == "B" * LOG_LIMIT


def test_short_logs_untruncated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _mocks(monkeypatch, stdout=b"short", stderr=b"e")
    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    assert result.stdout == "short"


def test_logs_decoded_with_replace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _mocks(monkeypatch, stdout=b"\xff\xfe ok", stderr=b"")
    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    assert "\ufffd" in result.stdout


# ---------------------------------------------------------------------------
# Ожидание завершения: опрос reload() с дедлайном (дефект npipe, раунд 2)
# ---------------------------------------------------------------------------


def test_wait_returns_after_container_stops_without_kill(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """(а) Контейнер жив N опросов, затем завершился с ExitCode 0 -> ok, без kill."""
    clock = _use_clock(monkeypatch)
    container = _container(
        [{"Running": True}, {"Running": True}, {"Running": False, "ExitCode": 0}]
    )
    _patch_docker(monkeypatch, container)

    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=5)

    assert result.ok is True
    assert result.timed_out is False
    assert result.exit_code == 0
    assert result.stdout == "stdout-out\n"
    container.kill.assert_not_called()
    # Два «живых» опроса -> ровно два интервала ожидания.
    assert len(clock.sleeps) == 2


def test_wait_timeout_kills_and_returns_timed_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """(б) Контейнер жив всегда -> timed_out, kill, пустой вывод, remove."""
    _use_clock(monkeypatch)
    container = _container([{"Running": True}])
    _patch_docker(monkeypatch, container)

    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=1)

    assert result.timed_out is True
    assert result.ok is False
    assert result.exit_code is None
    assert result.stdout == ""
    assert result.stderr == ""
    container.kill.assert_called_once()
    # Логи убитого контейнера не читаем: частичный вывод не выдаём за результат.
    container.logs.assert_not_called()
    container.remove.assert_called_once_with(force=True)


def test_timeout_is_decided_by_state_not_by_exception_type(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Регресс npipe: ``container.wait`` НЕ используется для ожидания вовсе.

    На Windows-npipe ``container.wait(timeout=...)`` отдаёт
    ``requests.exceptions.ConnectionError`` вместо ``ReadTimeout`` — если
    вернуть ожидание на ``wait``, этот тест упадёт.
    """
    _use_clock(monkeypatch)
    container = _container([{"Running": True}])
    _patch_docker(monkeypatch, container)

    _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=1)

    container.wait.assert_not_called()


def test_transport_error_while_stopped_is_not_a_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """(в) Сбой транспорта при ожидании + контейнер уже не Running -> НЕ таймаут.

    Исключение (на npipe это ``requests.exceptions.ConnectionError``) не
    прерывает ожидание: исход решает ``State.Running`` после следующего
    ``reload()``, поэтому результат собирается как обычный.
    """
    _use_clock(monkeypatch)
    container = _container(
        [{"Running": False, "ExitCode": 3}],
        reload_error=ConnectionError("Read timed out."),
        error_polls=1,
    )
    _patch_docker(monkeypatch, container)

    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=5)

    assert result.timed_out is False
    assert result.ok is False
    assert result.exit_code == 3
    assert result.stdout == "stdout-out\n"
    container.kill.assert_not_called()


def test_transport_error_while_alive_ends_as_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Транспорт «мёртв» всё ожидание: дедлайн истекает -> таймаут, без исключения."""
    _use_clock(monkeypatch)
    container = _container(
        [{"Running": True}],
        reload_error=ConnectionError("Read timed out."),
        error_polls=-1,
    )
    _patch_docker(monkeypatch, container)

    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=1)

    assert result.timed_out is True
    assert result.exit_code is None
    container.kill.assert_called_once()
    container.remove.assert_called_once_with(force=True)


def test_second_wait_timeout_after_kill_still_timed_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """После kill контейнер не подтверждает остановку — таймаут остаётся таймаутом."""
    _use_clock(monkeypatch)
    container = _container([{"Running": True}])
    _patch_docker(monkeypatch, container)

    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=1)

    assert result.timed_out is True
    assert result.stdout == ""
    # kill был вызван один раз, remove всё равно выполнен.
    container.kill.assert_called_once()
    # Дожидание после kill опрашивает состояние повторно (reload вызывался много раз).
    assert container.reload.call_count > 5
    container.remove.assert_called_once_with(force=True)


def test_settle_after_kill_reads_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """Дожидание после kill: контейнер остановился -> ``State.ExitCode`` (137)."""
    _use_clock(monkeypatch)
    container = _container([{"Running": True}, {"Running": False, "ExitCode": 137}])

    assert DockerRunner._settle_after_kill(container) == 137


def test_settle_after_kill_returns_none_on_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Контейнер не подтверждает остановку: дожидание возвращает None, не висит."""
    _use_clock(monkeypatch)
    container = _container([{"Running": True}])

    assert DockerRunner._settle_after_kill(container) is None


def test_kill_error_does_not_hide_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """(г) Ошибка kill (контейнер уже остановлен) не отменяет timed_out."""
    _use_clock(monkeypatch)
    container = _container([{"Running": True}], kill_error=_docker_exc("kill failed"))
    _patch_docker(monkeypatch, container)

    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=1)

    assert result.timed_out is True
    assert result.exit_code is None
    container.kill.assert_called_once()
    container.remove.assert_called_once_with(force=True)


def test_kill_happens_at_effective_timeout_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Дедлайн = таймаут из аргумента run (он главнее таймаута конструктора)."""
    clock = _use_clock(monkeypatch)
    container = _container([{"Running": True}])
    killed_at: list[float] = []
    container.kill.side_effect = lambda: killed_at.append(clock.now)
    _patch_docker(monkeypatch, container)

    result = _runner(timeout_seconds=30.0).run(
        work_dir=tmp_path, entrypoint="main.py", timeout_seconds=9
    )

    assert result.timed_out is True
    assert killed_at == pytest.approx([9.0])


@pytest.mark.parametrize(
    ("constructor_timeout", "run_timeout", "expected"),
    [
        (30.0, 9, 9),  # аргумент run главнее
        (30.0, 0, 30),  # не положительный -> таймаут конструктора
        (0.5, -3, 1),  # пол 1 с
        (0.0, 0, 1),  # пол 1 с даже при нулевом конструкторе
        (12.7, 0, 12),  # float -> int
    ],
)
def test_effective_timeout_run_argument_wins(
    constructor_timeout: float, run_timeout: int, expected: int
) -> None:
    """Два таймаута (решение этапа 6): аргумент run главнее, пол — 1 с."""
    runner = _runner(timeout_seconds=constructor_timeout)
    assert runner._effective_timeout(run_timeout) == expected


# ---------------------------------------------------------------------------
# Удаление контейнера (finally) и маскирование ошибок удаления
# ---------------------------------------------------------------------------


def test_container_removed_after_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _client, container = _mocks(monkeypatch, exit_code=0)
    _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    container.remove.assert_called_once_with(force=True)


def test_container_removed_after_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _client, container = _mocks(monkeypatch, exit_code=2)
    _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    container.remove.assert_called_once_with(force=True)


def test_container_removed_after_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _use_clock(monkeypatch)
    container = _container([{"Running": True}])
    _patch_docker(monkeypatch, container)

    _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=1)
    container.remove.assert_called_once_with(force=True)


def test_remove_error_does_not_mask_result(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    container = _container(
        [{"Running": False, "ExitCode": 0}], remove_error=_docker_exc("remove failed")
    )
    _patch_docker(monkeypatch, container)

    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    assert result.ok is True
    assert result.exit_code == 0


def test_remove_error_after_timeout_still_timed_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_clock(monkeypatch)
    container = _container([{"Running": True}], remove_error=_docker_exc("remove failed"))
    _patch_docker(monkeypatch, container)

    result = _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=1)
    assert result.timed_out is True


# ---------------------------------------------------------------------------
# Fail closed: ошибки docker -> SandboxUnavailableError
# ---------------------------------------------------------------------------


def test_image_generic_error_raises_sandbox_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """images.get даёт не-ImageNotFound DockerException -> SandboxUnavailable."""
    client = mock.MagicMock()
    client.images.get.side_effect = _docker_exc("registry unreachable")
    monkeypatch.setattr("app.sandbox.runner.docker.from_env", lambda: client)

    with pytest.raises(SandboxUnavailableError) as excinfo:
        _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    assert "не удалось получить образ" in str(excinfo.value)


def test_daemon_unavailable_raises_sandbox_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _no_env() -> object:
        raise _docker_exc("cannot connect to the Docker daemon")

    monkeypatch.setattr("app.sandbox.runner.docker.from_env", _no_env)
    with pytest.raises(SandboxUnavailableError):
        _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)


def test_image_not_found_raises_sandbox_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import docker.errors

    client, _container_mock = _mocks(
        monkeypatch, image_error=docker.errors.ImageNotFound("no such image")
    )
    with pytest.raises(SandboxUnavailableError) as excinfo:
        _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    assert "не найден" in str(excinfo.value)
    client.close.assert_called_once_with()


def test_create_error_raises_sandbox_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import docker.errors

    client = mock.MagicMock()
    client.containers.create.side_effect = docker.errors.APIError("create failed")
    monkeypatch.setattr("app.sandbox.runner.docker.from_env", lambda: client)

    with pytest.raises(SandboxUnavailableError) as excinfo:
        _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    assert "APIError" in str(excinfo.value)
    client.close.assert_called_once_with()


def test_start_error_raises_and_container_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import docker.errors

    container = mock.MagicMock()
    container.start.side_effect = docker.errors.APIError("start failed")
    _patch_docker(monkeypatch, container)

    with pytest.raises(SandboxUnavailableError):
        _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    container.remove.assert_called_once_with(force=True)


def test_logs_error_raises_sandbox_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Ошибка docker API при чтении логов — отказ песочницы (fail closed)."""
    import docker.errors

    container = _container([{"Running": False, "ExitCode": 0}])
    container.logs.side_effect = docker.errors.APIError("logs went away")
    _patch_docker(monkeypatch, container)

    with pytest.raises(SandboxUnavailableError) as excinfo:
        _runner().run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=7)
    assert "DockerException" in str(excinfo.value) or "APIError" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Контракт/компонуемость
# ---------------------------------------------------------------------------


def test_docker_runner_is_structurally_a_sandbox_runner() -> None:
    def consume(runner: SandboxRunner) -> SandboxRunner:
        return runner

    got = consume(_runner())
    assert isinstance(got, DockerRunner)


# ---------------------------------------------------------------------------
# Docker-интеграционные (реальный демон + SANDBOX_TEST_IMAGE локально)
# ---------------------------------------------------------------------------


@pytest.mark.docker
def test_docker_integration_success(
    docker_client: object, sandbox_image: str, tmp_path: Path
) -> None:
    script = tmp_path / "main.py"
    script.write_text("print('hello from sandbox')\n", encoding="utf-8")
    runner = DockerRunner(sandbox_image, "256m", 1.0, 30.0)
    result = runner.run(work_dir=tmp_path, entrypoint="main.py", timeout_seconds=30)
    assert result.ok is True
    assert result.exit_code == 0
    assert result.timed_out is False
    assert "hello from sandbox" in result.stdout
    assert docker_client is not None


@pytest.mark.docker
def test_docker_integration_exit_nonzero(sandbox_image: str, tmp_path: Path) -> None:
    script = tmp_path / "fail.py"
    script.write_text("import sys; sys.exit(7)\n", encoding="utf-8")
    runner = DockerRunner(sandbox_image, "256m", 1.0, 30.0)
    result = runner.run(work_dir=tmp_path, entrypoint="fail.py", timeout_seconds=30)
    assert result.ok is False
    assert result.exit_code == 7


@pytest.mark.docker
def test_docker_integration_timeout_kills(sandbox_image: str, tmp_path: Path) -> None:
    script = tmp_path / "sleep.py"
    script.write_text("import time; time.sleep(60)\n", encoding="utf-8")
    runner = DockerRunner(sandbox_image, "256m", 1.0, 30.0)
    result = runner.run(work_dir=tmp_path, entrypoint="sleep.py", timeout_seconds=1)
    assert result.timed_out is True
    assert result.ok is False
    assert result.exit_code is None


@pytest.mark.docker
def test_docker_integration_workdir_read_only(sandbox_image: str, tmp_path: Path) -> None:
    script = tmp_path / "write.py"
    script.write_text("open('/work/evil.txt', 'w').close()\n", encoding="utf-8")
    runner = DockerRunner(sandbox_image, "256m", 1.0, 30.0)
    result = runner.run(work_dir=tmp_path, entrypoint="write.py", timeout_seconds=30)
    assert result.ok is False
    assert not (tmp_path / "evil.txt").exists()


@pytest.mark.docker
def test_docker_integration_tmpfs_writable(sandbox_image: str, tmp_path: Path) -> None:
    script = tmp_path / "tmp.py"
    script.write_text("open('/tmp/scratch.txt', 'w').write('x')\n", encoding="utf-8")
    runner = DockerRunner(sandbox_image, "256m", 1.0, 30.0)
    result = runner.run(work_dir=tmp_path, entrypoint="tmp.py", timeout_seconds=30)
    assert result.ok is True
