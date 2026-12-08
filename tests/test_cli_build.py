# Тесты РЕАЛЬНОЙ сборки CLI (ЭТАП 7-FIX): app/cli._build_compiled БЕЗ подмены.
#
# Отличие от tests/test_cli.py: там подменяется сам шов _build_compiled, и
# логика CLI проверяется на графе из фейков. Здесь, наоборот, _build_compiled
# работает КАК ЕСТЬ, а подменяются только внешние границы: build_chat_model
# (сеть/ключ) и make_runner (Docker). Поэтому проверяется именно то, что
# раньше не проверялось: порядок «модели до БД», проброс настроек в
# build_graph/make_runner и то, что чекпоинтер — настоящий SqliteSaver.
#
# Сети, ключей и Docker нет: без ключа build_chat_model падает ДО клиента,
# а с подменённой фабрикой моделей ключ не нужен вовсе.

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph.state import CompiledStateGraph

import config
from app import cli as cli_module
from app.agents.manager import ManagerAgent
from app.cli import _build_compiled, main
from app.graph.builder import build_graph as real_build_graph
from app.sandbox.runner import DockerRunner
from app.storage import connect
from tests.fakes import ScriptedChatModel


@pytest.fixture(autouse=True)
def build_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    # Настройки через env (как в test_cli.py): WORK_DIR и RUNS_DB_PATH в tmp_path.
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("RUNS_DB_PATH", str(tmp_path / "runs.db"))
    config.reset_settings_cache()
    yield
    # Соединения CLI кэшируются — закрываем, иначе на Windows дескриптор
    # мешает pytest удалить tmp_path.
    cli_module._close_connections()
    config.reset_settings_cache()


def test_run_without_api_key_returns_three_and_creates_no_db(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # БЕЗ подмены _build_compiled: настоящий путь «ключа нет».
    # Порядок в _build_compiled (модели ДО БД) проверяется фактом отсутствия
    # файла: если бы соединение открывалось первым, runs.db уже существовал бы.
    db = tmp_path / "runs.db"
    assert not db.exists()

    code = main(["run", "--task", "t", "--db", str(db)])

    out = capsys.readouterr().out
    assert code == 3
    assert "PLUSVIBE_API_KEY" in out
    # db.exists(), а НЕ _record(): _record() сам создаёт файл и скрыл бы дефект.
    assert not db.exists(), "без ключа файл БД создаваться не должен"


def test_build_compiled_wires_settings_and_real_checkpointer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # STRUCTURED_OUTPUT_MODE=tool должен доехать до ManagerAgent, а
    # SANDBOX_TIMEOUT_SECONDS=45.5 — до make_runner как есть (float) и до
    # build_graph как int(45).
    monkeypatch.setenv("STRUCTURED_OUTPUT_MODE", "tool")
    monkeypatch.setenv("SANDBOX_TIMEOUT_SECONDS", "45.5")
    monkeypatch.setenv("SANDBOX_IMAGE", "python:3.12-slim")
    monkeypatch.setenv("SANDBOX_MEMORY_LIMIT", "256m")
    monkeypatch.setenv("SANDBOX_CPU_LIMIT", "2.0")
    config.reset_settings_cache()

    model_calls: list[tuple[str, str]] = []

    def fake_build_chat_model(settings: config.Settings, role: str) -> ScriptedChatModel:
        model_calls.append((role, settings.STRUCTURED_OUTPUT_MODE))
        return ScriptedChatModel(scripted=[])

    runner_args: list[tuple[Any, ...]] = []
    fake_runner = DockerRunner(
        image="python:3.12-slim", memory_limit="256m", cpu_limit=2.0, timeout_seconds=45.5
    )

    def fake_make_runner(*args: Any) -> DockerRunner:
        runner_args.append(args)
        return fake_runner

    graph_kwargs: dict[str, Any] = {}

    def spy_build_graph(**kwargs: Any) -> CompiledStateGraph[Any, Any, Any, Any]:
        # Обёртка запоминает kwargs и вызывает НАСТОЯЩИЙ build_graph
        # (импортирован напрямую из модуля: app.cli.__all__ = ["main"], и
        # обращение к app.cli.build_graph mypy честно считает неявным).
        graph_kwargs.update(kwargs)
        return real_build_graph(**kwargs)

    monkeypatch.setattr(cli_module, "build_chat_model", fake_build_chat_model)
    monkeypatch.setattr(cli_module, "make_runner", fake_make_runner)
    monkeypatch.setattr(cli_module, "build_graph", spy_build_graph)

    db = tmp_path / "runs.db"
    settings = config.get_settings()
    # ЭТАП 10.2: work_dir — ОБЯЗАТЕЛЬНЫЙ keyword-параметр (без отката на
    # settings.WORK_DIR): прогон всегда работает в своём каталоге.
    run_work_dir = tmp_path / "work" / "build-1"
    run_work_dir.mkdir(parents=True)
    compiled, checkpointer = _build_compiled(
        settings, db_path=db, human_review=False, work_dir=run_work_dir
    )

    # 1) Модели: обе роли, режим из настроек доехал до менеджера.
    assert [role for role, _mode in model_calls] == ["manager", "worker"]
    assert all(mode == "tool" for _role, mode in model_calls)
    manager = graph_kwargs["manager"]
    assert isinstance(manager, ManagerAgent)
    # Атрибут режима в ManagerAgent — приватный _mode (inspect по коду).
    assert manager._mode == "tool", "mode=settings.STRUCTURED_OUTPUT_MODE не передан"

    # 2) Раннер: образ/память/cpu/float-таймаут — прямо из настроек.
    assert len(runner_args) == 1
    assert runner_args[0] == ("python:3.12-slim", "256m", 2.0, 45.5)
    assert graph_kwargs["runner"] is fake_runner

    # 3) build_graph получил int(45.5) == 45 (build_graph ждёт int).
    timeout = graph_kwargs["sandbox_timeout_seconds"]
    assert timeout == 45
    assert type(timeout) is int, f"ожидался int, получен {type(timeout).__name__}"

    # 4) Чекпоинтер — НАСТОЯЩИЙ SqliteSaver на tmp_path (не InMemorySaver).
    assert isinstance(checkpointer, SqliteSaver)
    assert graph_kwargs["checkpointer"] is checkpointer
    # SANDBOX_ENABLED пробрасывается в граф (дефолт — True).
    assert graph_kwargs["sandbox_enabled"] is True
    assert db.is_file()
    # Журнал и таблицы чекпоинтера — в ОДНОМ файле (одно соединение на файл).
    side = connect(db)
    try:
        tables = {
            row["name"]
            for row in side.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    finally:
        side.close()
    assert {"runs", "checkpoints", "writes"} <= tables
    assert isinstance(compiled, CompiledStateGraph)


def test_build_compiled_does_not_create_db_without_key(tmp_path: Path) -> None:
    # Прямой вызов шва (без main): исключение есть, файла БД нет.
    from app.agents.llm import MissingApiKeyError

    db = tmp_path / "runs.db"
    with pytest.raises(MissingApiKeyError):
        _build_compiled(
            config.get_settings(),
            db_path=db,
            human_review=False,
            work_dir=tmp_path / "work" / "nokey",
        )
    assert not db.exists()
