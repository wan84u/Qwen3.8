"""Тесты CLI (ЭТАП 7): app/cli.py.

Граф собирается из ФЕЙКОВ (tests/fakes.py) поверх РЕАЛЬНОГО ``build_graph``
и ``InMemorySaver``: подменяется ТОЛЬКО ``app.cli._build_compiled`` — шов,
который в проде собирает модели, раннер и SQLite-чекпоинтер. Поэтому ни
сети, ни ключей, ни Docker: тестируется логика CLI (журнал, коды возврата,
печать), а не копия его сборки.

Журнал — настоящий: ``--db`` указывает на ``tmp_path``, и все проверки идут
через ``app.storage`` (get_run/list_runs), а не через поддельный стор.

Настройки задаются ЧЕРЕЗ ENV (autouse-фикстура ``cli_env``), а не патчем
``config.get_settings``: conftest в teardown зовёт
``config.reset_settings_cache()`` = ``get_settings.cache_clear()``, и
подменённая lambda сломала бы очистку.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph.state import CompiledStateGraph

import config
from app.agents.llm import MissingApiKeyError
from app.agents.manager import ManagerAgent
from app.agents.worker import WorkerAgent
from app.cli import _build_parser, _has_not_found, main
from app.graph.builder import build_graph, run_config
from app.graph.resume import pending_review
from app.sandbox.protocol import SandboxResult
from app.storage import connect, get_run, init_schema
from app.tools.defaults import build_default_registry
from tests.fakes import FakeSandboxRunner, ScriptedChatModel, ai

VERDICT = json.dumps({"approved": True, "summary": "всё хорошо", "issues": []})

NORMAL_PLAN = {
    "goal": "g",
    "constraints": [],
    "steps": [{"action": "a", "expected_result": "e"}],
    "acceptance_criteria": ["c"],
    "expected_artifacts": ["main.py"],
    "suggested_tools": ["write_file"],
    "risk": {"action_type": "normal_execution", "risk_class": "local_write", "reason": "local"},
}

PAID_PLAN = {
    **NORMAL_PLAN,
    "risk": {"action_type": "paid_action_review", "risk_class": "paid", "reason": "paid call"},
}


def _write_call(call_id: str = "c1") -> dict[str, Any]:
    return {
        "name": "write_file",
        "args": {"path": "main.py", "content": "print(1)\n"},
        "id": call_id,
    }


class _FakeFactory:
    """Собирает граф из фейков и запоминает, с какими аргументами его звали."""

    def __init__(self, *, plan: dict[str, Any], verdict: str = VERDICT) -> None:
        # Модели создаются ОДИН раз (лениво, при первом обращении) и живут
        # столько же, сколько фабрика. ПОЧЕМУ ЭТО ВАЖНО: ``resume`` собирает
        # граф заново, и ПЕРЕсозданная модель начинает сценарий С НАЧАЛА:
        # первым ответом менеджера становится JSON плана, ReviewVerdict на нём
        # не парсится, и тест «проходит» только через repair (manager_calls=2
        # вместо 1 на final_review). В жизни реальная модель между run и
        # resume не пересоздаётся — фейк обязан вести себя так же.
        self.plan = plan
        self.verdict = verdict
        self.calls: list[dict[str, Any]] = []
        self.manager_model: ScriptedChatModel | None = None
        self.worker_model: ScriptedChatModel | None = None
        self.compiled: CompiledStateGraph[Any, Any, Any, Any] | None = None
        self.saver = InMemorySaver()

    def _manager(self) -> ScriptedChatModel:
        # Модель менеджера: создаётся при ПЕРВОМ вызове и больше не меняется.
        if self.manager_model is None:
            self.manager_model = ScriptedChatModel(
                scripted=[json.dumps(self.plan), self.verdict, self.verdict, self.verdict]
            )
        return self.manager_model

    def _worker(self) -> ScriptedChatModel:
        # Модель Рабочего: создаётся при ПЕРВОМ вызове и больше не меняется.
        if self.worker_model is None:
            # До 3 прогонов Рабочего (1 основная попытка + 3 доработки) — с запасом.
            self.worker_model = ScriptedChatModel(
                scripted=[
                    ai("", tool_calls=[_write_call("c1")]),
                    ai("готово"),
                    ai("", tool_calls=[_write_call("c2")]),
                    ai("готово-2"),
                    ai("", tool_calls=[_write_call("c3")]),
                    ai("готово-3"),
                    ai("", tool_calls=[_write_call("c4")]),
                    ai("готово-4"),
                ]
            )
        return self.worker_model

    def __call__(
        self, settings: config.Settings, *, db_path: Path, human_review: bool
    ) -> tuple[CompiledStateGraph[Any, Any, Any, Any], BaseCheckpointSaver[Any]]:
        self.calls.append({"db_path": db_path, "human_review": human_review})
        registry = build_default_registry(settings.WORK_DIR)
        compiled = build_graph(
            manager=ManagerAgent(self._manager()),
            worker=WorkerAgent(self._worker(), registry.all()),
            registry=registry,
            runner=FakeSandboxRunner(
                result=SandboxResult(ok=True, exit_code=0, stdout="hi\n", stderr="")
            ),
            work_dir=settings.WORK_DIR,
            human_review_enabled=human_review,
            final_manager_review=settings.FINAL_MANAGER_REVIEW,
            max_revisions=settings.MAX_REVISIONS,
            max_tool_iterations=settings.MAX_TOOL_ITERATIONS,
            sandbox_timeout_seconds=int(settings.SANDBOX_TIMEOUT_SECONDS),
            checkpointer=self.saver,
        )
        self.compiled = compiled
        return compiled, self.saver


@pytest.fixture(autouse=True)
def cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Настройки CLI через env: WORK_DIR и RUNS_DB_PATH в tmp_path."""
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("RUNS_DB_PATH", str(tmp_path / "runs.db"))
    config.reset_settings_cache()


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "runs.db"


def _install(monkeypatch: pytest.MonkeyPatch, factory: _FakeFactory) -> _FakeFactory:
    monkeypatch.setattr("app.cli._build_compiled", factory)
    return factory


def _run(db: Path, *extra: str) -> int:
    """Подкоманда ``run`` с явным ``--db`` (журнал — настоящий, в tmp_path)."""
    return main(["run", "--db", str(db), *extra])


def _record(db: Path, run_id: str) -> Any:
    """Чтение журнала ОТДЕЛЬНЫМ соединением (как внешний наблюдатель)."""
    conn = connect(db)
    init_schema(conn)
    try:
        return get_run(conn, run_id)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------


def test_run_success_returns_zero_and_writes_journal(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Успешный прогон -> код 0 и строка журнала со status done."""
    _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))

    code = _run(db, "--task", "напиши скрипт", "--thread-id", "r-ok")

    assert code == 0
    record = _record(db, "r-ok")
    assert record is not None
    assert record.status == "done"
    assert record.task_description == "напиши скрипт"
    assert record.final_verdict == {"approved": True, "summary": "всё хорошо", "issues": []}


def test_run_pause_returns_four_with_resume_hint(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Пауза на human_review -> код 4, status awaiting_review, подсказка про resume."""
    _install(monkeypatch, _FakeFactory(plan=PAID_PLAN))

    code = _run(db, "--task", "t", "--thread-id", "r-pause", "--human-review")

    out = capsys.readouterr().out
    assert code == 4
    assert "plusvibe resume r-pause --approve" in out
    record = _record(db, "r-pause")
    assert record is not None
    assert record.status == "awaiting_review"
    assert record.review_required is True


def test_run_without_api_key_returns_three(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Нет ключа -> код 3 и понятное сообщение (в сеть не идём, БД не создаётся)."""

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise MissingApiKeyError("PLUSVIBE_API_KEY is empty")

    monkeypatch.setattr("app.cli._build_compiled", boom)

    code = _run(db, "--task", "t", "--thread-id", "r-nokey")

    assert code == 3
    assert "PLUSVIBE_API_KEY" in capsys.readouterr().out
    assert _record(db, "r-nokey") is None


def test_run_human_review_flag_overrides_settings(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Флаг ``--human-review``/``--no-human-review`` важнее настроек."""
    factory = _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))

    _run(db, "--task", "t", "--thread-id", "r-flag", "--human-review")

    assert factory.calls[0]["human_review"] is True
    assert factory.calls[0]["db_path"] == db


def test_run_uses_settings_human_review_when_flag_absent(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Без флага берётся HUMAN_REVIEW_ENABLED из настроек."""
    monkeypatch.setenv("HUMAN_REVIEW_ENABLED", "true")
    config.reset_settings_cache()
    factory = _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))

    _run(db, "--task", "t", "--thread-id", "r-env")

    assert factory.calls[0]["human_review"] is True


def test_run_with_existing_run_id_returns_three(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Повторный ``run`` с занятым ``--thread-id`` -> код 3, без запуска графа.
    #
    # Повторный запуск перезаписал бы строку журнала и чекпоинты чужого
    # прогона (run_id = thread_id), поэтому отказ ДО старта, а не «тихо
    # начать заново».
    factory = _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))
    assert _run(db, "--task", "t", "--thread-id", "r-dup") == 0
    calls_after_first = len(factory.calls)
    capsys.readouterr()

    code = _run(db, "--task", "другая", "--thread-id", "r-dup")

    out = capsys.readouterr().out
    assert code == 3
    assert "уже есть в журнале" in out
    assert len(factory.calls) == calls_after_first, "граф собирать не должны"
    record = _record(db, "r-dup")
    assert record is not None
    assert record.task_description == "t", "старая запись не перезаписана"


# ---------------------------------------------------------------------------
# resume
# ---------------------------------------------------------------------------


def _paused_run(db: Path, monkeypatch: pytest.MonkeyPatch, run_id: str) -> _FakeFactory:
    """Готовит прогон, стоящий на паузе (paid-план + human review)."""
    factory = _install(monkeypatch, _FakeFactory(plan=PAID_PLAN))
    code = _run(db, "--task", "t", "--thread-id", run_id, "--human-review")
    assert code == 4
    return factory


def test_resume_approve_returns_zero_and_marks_approved(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--approve -> код 0, status done, review_approved True в журнале."""
    factory = _paused_run(db, monkeypatch, "r-appr")

    code = main(["resume", "r-appr", "--approve", "--db", str(db)])

    assert code == 0
    record = _record(db, "r-appr")
    assert record is not None
    assert record.status == "done"
    assert record.review_approved is True
    # resume ВСЕГДА собирает граф с human_review_enabled=True (иначе пауза
    # не встанет и продолжение сломается).
    assert factory.calls[-1]["human_review"] is True
    # Бюджет: план (1) + final_review (1). Пересоздание моделей в фикстуре
    # дало бы 3 (план + сломанный парс + repair) — тест это ловит.
    assert record.budget is not None
    assert record.budget["manager_calls"] == 2


def test_resume_reject_returns_two(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """--reject -> код 2 и status rejected."""
    _paused_run(db, monkeypatch, "r-rej")

    code = main(["resume", "r-rej", "--reject", "--db", str(db)])

    assert code == 2
    record = _record(db, "r-rej")
    assert record is not None
    assert record.status == "rejected"


def test_resume_feedback_triggers_rework(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """--feedback -> rework: revision_count 1 и фидбек в промпте Рабочего."""
    factory = _paused_run(db, monkeypatch, "r-fb")

    code = main(["resume", "r-fb", "--feedback", "поправь импорт", "--db", str(db)])

    assert code == 0
    record = _record(db, "r-fb")
    assert record is not None
    assert record.status == "done"
    assert record.revision_count == 1
    assert factory.worker_model is not None
    first_prompt = "".join(str(m.content) for m in factory.worker_model.call_log[0])
    assert "поправь импорт" in first_prompt
    # Бюджет: план (1) + final_review (1); rework НЕ зовёт менеджера.
    assert record.budget is not None
    assert record.budget["manager_calls"] == 2


# ---------------------------------------------------------------------------
# resume: ровно один режим (--approve | --reject | --feedback TEXT)
# ---------------------------------------------------------------------------

RESUME_MODE_CASES = (
    # (имя, флаги resume, ожидаемый код)
    ("reject_and_feedback", ("--reject", "--feedback", "x"), 3),
    ("approve_and_feedback", ("--approve", "--feedback", "x"), 3),
    ("no_mode_flags", (), 3),
    ("empty_feedback", ("--feedback", ""), 3),
    ("blank_feedback", ("--feedback", "   "), 3),
)


@pytest.mark.parametrize(
    ("flags", "expected_code"), [(flags, code) for _name, flags, code in RESUME_MODE_CASES]
)
def test_resume_wrong_mode_returns_three_and_keeps_pause(
    db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
    expected_code: int,
) -> None:
    # Неверная комбинация флагов -> код 3, состояние/журнал/чекпоинт не меняются.
    #
    # Ключевой кейс — ``--reject --feedback x``: раньше он давал approved=True
    # (ветка ``bool(feedback)``) и ОДОБРЯЛ план вместо отклонения.
    factory = _paused_run(db, monkeypatch, "r-mode")
    capsys.readouterr()

    code = main(["resume", "r-mode", *flags, "--db", str(db)])

    out = capsys.readouterr().out
    assert code == expected_code
    assert "РОВНО ОДИН режим" in out
    record = _record(db, "r-mode")
    assert record is not None
    assert record.status == "awaiting_review", "журнал не должен меняться"
    assert record.review_approved is False, "решение не должно записываться"
    assert record.human_feedback is None
    # Чекпоинт тоже на месте: прогон всё ещё ждёт решения.
    assert factory.compiled is not None
    config_ = run_config(
        config.get_settings().MAX_REVISIONS,
        config.get_settings().MAX_TOOL_ITERATIONS,
        "r-mode",
    )
    assert pending_review(factory.compiled, config_) is True


def test_resume_json_output_is_valid_json(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # ``resume --json`` печатает валидный JSON (запись журнала + ключ paused).
    _paused_run(db, monkeypatch, "r-rjson")
    capsys.readouterr()

    code = main(["resume", "r-rjson", "--approve", "--db", str(db), "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["run_id"] == "r-rjson"
    assert payload["status"] == "done"
    assert payload["paused"] is False
    assert payload["review_approved"] is True


def test_resume_not_awaiting_review_returns_three(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Прогон не в awaiting_review -> код 3 и понятное сообщение."""
    _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))
    assert _run(db, "--task", "t", "--thread-id", "r-done") == 0
    capsys.readouterr()

    code = main(["resume", "r-done", "--approve", "--db", str(db)])

    out = capsys.readouterr().out
    assert code == 3
    assert "не ждёт решения" in out
    assert "done" in out


def test_resume_missing_run_returns_three(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Несуществующий run_id -> код 3, а не трассировка."""
    _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))

    code = main(["resume", "нет-такого", "--approve", "--db", str(db)])

    assert code == 3
    assert "не найден" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# list / show
# ---------------------------------------------------------------------------


def test_list_and_show_print_saved_run(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """list печатает строку прогона, show — полную карточку."""
    _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))
    assert _run(db, "--task", "задача-для-таблицы", "--thread-id", "r-list") == 0
    capsys.readouterr()

    assert main(["list", "--db", str(db)]) == 0
    listed = capsys.readouterr().out
    assert "r-list" in listed
    assert "done" in listed
    assert "задача-для-таблицы" in listed

    assert main(["show", "r-list", "--db", str(db)]) == 0
    shown = capsys.readouterr().out
    assert "run_id: r-list" in shown
    assert "status: done" in shown
    assert "final_verdict" in shown


def test_list_and_show_json_is_valid(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--json отдаёт валидный JSON (json.loads), а не repr объекта."""
    _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))
    assert _run(db, "--task", "t", "--thread-id", "r-json") == 0
    capsys.readouterr()

    assert main(["list", "--db", str(db), "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert isinstance(listed, list)
    assert listed[0]["run_id"] == "r-json"
    assert listed[0]["status"] == "done"

    assert main(["show", "r-json", "--db", str(db), "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["run_id"] == "r-json"
    assert shown["final_verdict"]["summary"] == "всё хорошо"
    assert "messages" not in shown
    assert "tool_messages" not in shown


def test_run_json_output_is_valid_json(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``run --json`` печатает валидный JSON с ключом paused."""
    _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))

    assert _run(db, "--task", "t", "--thread-id", "r-runjson", "--json") == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["run_id"] == "r-runjson"
    assert payload["status"] == "done"
    assert payload["paused"] is False


def test_list_empty_journal(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Пустой журнал: понятная строка, код 0 (не ошибка)."""
    _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))

    assert main(["list", "--db", str(db)]) == 0
    assert "прогонов нет" in capsys.readouterr().out


def test_show_missing_run_returns_three(db: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """show несуществующего прогона -> код 3 и сообщение."""
    assert main(["show", "нет-такого", "--db", str(db)]) == 3
    assert "не найден" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Подсказка про /v1 (404 приходит ТЕКСТОМ в state["errors"], не исключением)
# ---------------------------------------------------------------------------


def test_has_not_found_detects_404_and_notfound() -> None:
    """404/NotFound в errors ИЛИ warnings -> True."""
    assert _has_not_found({"errors": ["APIStatusError: Error code: 404 - NotFound"]}) is True
    assert _has_not_found({"warnings": ["NotFound"]}) is True
    assert _has_not_found({"errors": [], "warnings": ["404 from proxy"]}) is True


def test_has_not_found_ignores_other_errors() -> None:
    """Обычная ошибка не даёт ложного совета про /v1."""
    assert _has_not_found({"errors": ["sandbox unavailable: no docker"]}) is False
    assert _has_not_found({"errors": ["SyntaxError: invalid syntax"]}) is False
    assert _has_not_found({}) is False


def test_v1_hint_printed_on_run_when_404_in_errors(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Подсказка про /v1 появляется, если менеджер вернул 404 текстом.

    Модель «отвечает» исключением 404 — менеджер ловит его ВНУТРИ и кладёт
    строку в ``errors``; наружу исключение не выходит. Подсказка обязана
    найтись по тексту, а не по типу.
    """
    factory = _FakeFactory(plan=NORMAL_PLAN)
    _install(monkeypatch, factory)

    # Подменяем поведение модели ПОСЛЕ сборки: первый вызов падает 404-текстом.
    real_build = factory.__call__

    def build_and_break(*args: Any, **kwargs: Any) -> Any:
        compiled, saver = real_build(*args, **kwargs)
        assert factory.manager_model is not None
        factory.manager_model.scripted = [RuntimeError("Error code: 404 - NotFound")]
        factory.manager_model.calls = 0
        return compiled, saver

    monkeypatch.setattr("app.cli._build_compiled", build_and_break)

    code = _run(db, "--task", "t", "--thread-id", "r-404")

    out = capsys.readouterr().out
    assert code == 1, "менеджер не спланировал -> needs_manual_review"
    assert "суффикс /v1" in out
    record = _record(db, "r-404")
    assert record is not None
    assert any("404" in str(e) for e in record.errors)


def test_v1_hint_absent_without_404(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Без 404 в errors подсказки про /v1 нет."""
    factory = _FakeFactory(plan=NORMAL_PLAN)
    _install(monkeypatch, factory)
    real_build = factory.__call__

    def build_and_break(*args: Any, **kwargs: Any) -> Any:
        compiled, saver = real_build(*args, **kwargs)
        assert factory.manager_model is not None
        factory.manager_model.scripted = [RuntimeError("connection reset by peer")]
        factory.manager_model.calls = 0
        return compiled, saver

    monkeypatch.setattr("app.cli._build_compiled", build_and_break)

    code = _run(db, "--task", "t", "--thread-id", "r-no404")

    out = capsys.readouterr().out
    assert code == 1
    assert "суффикс /v1" not in out


# ---------------------------------------------------------------------------
# Разбор аргументов
# ---------------------------------------------------------------------------


def test_parser_requires_subcommand() -> None:
    """Без подкоманды argparse падает (required=True), а не молча ничего не делает."""
    with pytest.raises(SystemExit):
        _build_parser().parse_args([])


def test_resume_approve_and_reject_are_mutually_exclusive() -> None:
    """--approve и --reject взаимоисключающие."""
    with pytest.raises(SystemExit):
        _build_parser().parse_args(["resume", "x", "--approve", "--reject"])


def test_run_requires_task() -> None:
    """--task обязателен."""
    with pytest.raises(SystemExit):
        _build_parser().parse_args(["run"])


def test_all_subcommands_accept_db_and_json() -> None:
    """У всех четырёх подкоманд есть --db и --json."""
    parser = _build_parser()
    assert parser.parse_args(["run", "--task", "t", "--db", "x.db", "--json"]).json is True
    assert parser.parse_args(["list", "--db", "x.db", "--json"]).json is True
    assert parser.parse_args(["show", "r", "--db", "x.db", "--json"]).json is True
    assert parser.parse_args(["resume", "r", "--db", "x.db", "--json"]).json is True
