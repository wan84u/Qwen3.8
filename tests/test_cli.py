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
import shutil
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph.state import CompiledStateGraph

import config
from app.agents.llm import MissingApiKeyError
from app.agents.manager import ManagerAgent
from app.agents.models import ModelList, ModelsError
from app.agents.worker import WorkerAgent
from app.cli import _build_parser, _has_not_found, main
from app.graph.builder import build_graph, run_config
from app.graph.checkpointer import make_sqlite_checkpointer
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
        self.saver: BaseCheckpointSaver[Any] = InMemorySaver()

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
        self,
        settings: config.Settings,
        *,
        db_path: Path,
        human_review: bool,
        work_dir: Path,
    ) -> tuple[CompiledStateGraph[Any, Any, Any, Any], BaseCheckpointSaver[Any]]:
        self.calls.append({"db_path": db_path, "human_review": human_review})
        # ЭТАП 10.2: work_dir — ОБЯЗАТЕЛЬНЫЙ (без None и без отката на
        # settings.WORK_DIR): прогон всегда работает в WORK_DIR/<run_id>.
        self.calls[-1]["work_dir"] = work_dir
        registry = build_default_registry(work_dir)
        compiled = build_graph(
            manager=ManagerAgent(self._manager()),
            worker=WorkerAgent(self._worker(), registry.all()),
            registry=registry,
            runner=FakeSandboxRunner(
                result=SandboxResult(ok=True, exit_code=0, stdout="hi\n", stderr="")
            ),
            work_dir=work_dir,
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
    """Настройки CLI через env: WORK_DIR и RUNS_DB_PATH в tmp_path.

    ``FINAL_MANAGER_REVIEW=true`` ВКЛЮЧЁН ЯВНО: дефолт проекта теперь false
    (экономия), а CLI-тесты про сквозное поведение должны проверять ветку
    С вердиктом; дефолт-экономия проверяется отдельным тестом ниже.
    """
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("RUNS_DB_PATH", str(tmp_path / "runs.db"))
    monkeypatch.setenv("FINAL_MANAGER_REVIEW", "true")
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


# ------------
# show/resume по ПРЕФИКСУ run_id (list печатает только run_id[:8])
# ------------

#: Полный run_id (как uuid4().hex — 32 символа) и его префикс: ровно то,
#: что видит человек в выводе ``list``.
FULL_ID = "a24f2cf0" + "0" * 24


def test_show_accepts_unique_run_id_prefix(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """show <префикс из8 символов> печатает карточку с ПОЛНЫМ run_id.

    Регрессия: ``list`` печатает ``run_id[:8]``, а ``show`` искал только
    точное значение — скопированный из ``list`` идентификатор давал
    «прогон не найден».
    """
    _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))
    assert _run(db, "--task", "t", "--thread-id", FULL_ID) == 0
    capsys.readouterr()

    assert main(["list", "--db", str(db)]) == 0
    listed = capsys.readouterr().out
    assert FULL_ID[:8] in listed
    assert FULL_ID not in listed, "в таблице — только сокращённый идентификатор"

    assert main(["show", FULL_ID[:8], "--db", str(db)]) == 0
    shown = capsys.readouterr().out
    assert f"run_id: {FULL_ID}" in shown
    assert "status: done" in shown


def test_resume_accepts_unique_run_id_prefix(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """resume <префикс> --approve доводит прогон по ПОЛНОМУ run_id."""
    _paused_run(db, monkeypatch, FULL_ID)

    code = main(["resume", FULL_ID[:8], "--approve", "--db", str(db)])

    assert code == 0
    record = _record(db, FULL_ID)
    assert record is not None
    assert record.status == "done"
    assert record.review_approved is True


def test_show_exact_run_id_wins_over_prefix_match(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Точное совпадение приоритетнее префиксного (run_id "ab" и "abc")."""
    _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))
    assert _run(db, "--task", "первый", "--thread-id", "ab") == 0
    # Новая фабрика на второй прогон: сценарий ScriptedChatModel не бесконечен
    # (план, вердикт, вердикт, вердикт), а план обязан быть ПЕРВЫМ ответом.
    _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))
    assert _run(db, "--task", "второй", "--thread-id", "abc") == 0
    capsys.readouterr()

    assert main(["show", "ab", "--db", str(db)]) == 0
    shown = capsys.readouterr().out
    assert "run_id: ab" in shown
    assert "task_description: первый" in shown


def test_show_ambiguous_prefix_returns_three_and_lists_candidates(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Неоднозначный префикс -> код 3 и список кандидатов, а не первый попавшийся."""
    _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))
    assert _run(db, "--task", "t", "--thread-id", "r-shared-a") == 0
    _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))
    assert _run(db, "--task", "t", "--thread-id", "r-shared-b") == 0
    capsys.readouterr()

    code = main(["show", "r-shared", "--db", str(db)])

    out = capsys.readouterr().out
    assert code == 3
    assert "неоднозначен" in out
    assert "r-shared-a" in out
    assert "r-shared-b" in out
    assert "run_id:" not in out, "карточку не печатаем: прогон не выбран"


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


# ---------------------------------------------------------------------------
# prune (ЭТАП 8): удаление старых прогонов и их чекпоинтов
# ---------------------------------------------------------------------------


class _SqliteFactory(_FakeFactory):
    """Фабрика с НАСТОЯЩИМ SqliteSaver на том же файле, что и журнал.

    Нужна для prune: удаление прогона обязано уносить и его чекпоинты, а
    проверять это можно только когда чекпоинты реально лежат в SQLite.
    """

    def __call__(
        self,
        settings: config.Settings,
        *,
        db_path: Path,
        human_review: bool,
        work_dir: Path,
    ) -> tuple[CompiledStateGraph[Any, Any, Any, Any], BaseCheckpointSaver[Any]]:
        import app.cli as cli_module

        self.calls.append({"db_path": db_path, "human_review": human_review})
        # ЭТАП 10.2: work_dir обязателен (см. _FakeFactory).
        self.calls[-1]["work_dir"] = work_dir
        saver = make_sqlite_checkpointer(cli_module._open_db(db_path))
        registry = build_default_registry(work_dir)
        compiled = build_graph(
            manager=ManagerAgent(self._manager()),
            worker=WorkerAgent(self._worker(), registry.all()),
            registry=registry,
            runner=FakeSandboxRunner(
                result=SandboxResult(ok=True, exit_code=0, stdout="hi\n", stderr="")
            ),
            work_dir=work_dir,
            human_review_enabled=human_review,
            final_manager_review=settings.FINAL_MANAGER_REVIEW,
            max_revisions=settings.MAX_REVISIONS,
            max_tool_iterations=settings.MAX_TOOL_ITERATIONS,
            sandbox_timeout_seconds=int(settings.SANDBOX_TIMEOUT_SECONDS),
            checkpointer=saver,
        )
        self.saver = saver
        self.compiled = compiled
        return compiled, saver


def _checkpoint_rows(db: Path, run_id: str) -> int:
    """Сколько записей чекпоинтера принадлежит ``thread_id`` (= run_id).

    Считаем по ФАКТИЧЕСКИМ таблицам SqliteSaver (проверено sqlite_master:
    ``checkpoints`` и ``writes``, ключ — ``thread_id``): у самого
    ``SqliteSaver`` нет метода ``get_state`` (он у скомпилированного графа).
    """
    conn = connect(db)
    init_schema(conn)
    try:
        total = 0
        for table in ("checkpoints", "writes"):
            row = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE thread_id = ?", (run_id,)
            ).fetchone()
            total += int(row[0])
        return total
    finally:
        conn.close()


def _three_done(db: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Три успешных прогона подряд (порядок вставки = порядок updated_at).

    Фабрика — НОВАЯ на каждый прогон: сценарий модели конечен (план + 3
    verdict'а), и общая фабрика отдала бы второму прогону verdict вместо
    плана — это проверяет отдельный тест про resume, а здесь не нужно.
    """
    ids = ["r-old", "r-mid", "r-new"]
    for run_id in ids:
        _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))
        assert _run(db, "--task", "t", "--thread-id", run_id) == 0
    return ids


def test_prune_keep_more_than_runs_deletes_nothing(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """keep больше числа прогонов -> 0 удалений, журнал не тронут."""
    ids = _three_done(db, monkeypatch)
    capsys.readouterr()

    assert main(["prune", "--keep", "5", "--db", str(db)]) == 0

    out = capsys.readouterr().out
    assert "0" in out
    assert all(_record(db, run_id) is not None for run_id in ids)


def test_prune_keep_one_deletes_all_but_freshest(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """keep=1 -> удалены все, кроме самого свежего."""
    ids = _three_done(db, monkeypatch)
    capsys.readouterr()

    assert main(["prune", "--keep", "1", "--db", str(db)]) == 0

    assert _record(db, "r-new") is not None
    assert _record(db, "r-old") is None
    assert _record(db, "r-mid") is None
    # В журнале остался ровно один прогон (читаем отдельным соединением).
    from app.storage import list_runs as _list_runs

    conn = connect(db)
    init_schema(conn)
    try:
        assert [row.run_id for row in _list_runs(conn)] == ["r-new"]
    finally:
        conn.close()
    assert len(ids) == 3


def test_prune_dry_run_changes_nothing(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--dry-run: и журнал, и чекпоинты остаются на месте."""
    # Своя фабрика на каждый прогон: сценарий модели конечен.
    for run_id in ("r-old", "r-new"):
        _install(monkeypatch, _SqliteFactory(plan=NORMAL_PLAN))
        assert _run(db, "--task", "t", "--thread-id", run_id) == 0
    capsys.readouterr()

    assert main(["prune", "--keep", "1", "--dry-run", "--db", str(db)]) == 0

    out = capsys.readouterr().out
    assert "r-old" in out
    assert _record(db, "r-old") is not None, "dry-run не удаляет журнал"
    assert _checkpoint_rows(db, "r-old") > 0, "dry-run не удаляет чекпоинты"


def test_prune_removes_checkpoints_and_keeps_fresh_run(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """После prune: у удалённого прогона нет ни строки, ни чекпоинта; свежий жив.

    Это главная проверка ПОРЯДКА: сначала чекпоинты, потом строка журнала.
    Обратный порядок оставил бы сирот — записи `checkpoints`/`writes` с
    thread_id уже несуществующего прогона.
    """
    for run_id in ("r-old", "r-new"):
        _install(monkeypatch, _SqliteFactory(plan=NORMAL_PLAN))
        assert _run(db, "--task", "t", "--thread-id", run_id) == 0
    assert _checkpoint_rows(db, "r-old") > 0
    capsys.readouterr()

    assert main(["prune", "--keep", "1", "--db", str(db)]) == 0

    assert _record(db, "r-old") is None
    assert _checkpoint_rows(db, "r-old") == 0, "у удалённого прогона остались чекпоинты"
    assert _record(db, "r-new") is not None
    assert _checkpoint_rows(db, "r-new") > 0, "чекпоинт оставшегося прогона пропал"


def test_prune_skips_awaiting_review(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """awaiting_review-прогон НЕ удаляется: человек ещё не принял решение."""
    # Старый ждущий прогон + два свежих завершённых.
    _install(monkeypatch, _FakeFactory(plan=PAID_PLAN))
    assert _run(db, "--task", "t", "--thread-id", "r-wait", "--human-review") == 4
    for run_id in ("r-a", "r-b"):
        _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))
        assert _run(db, "--task", "t", "--thread-id", run_id) == 0
    capsys.readouterr()

    assert main(["prune", "--keep", "1", "--db", str(db)]) == 0

    out = capsys.readouterr().out
    assert _record(db, "r-wait") is not None, "прогон в awaiting_review удалять нельзя"
    assert _record(db, "r-a") is None
    assert _record(db, "r-b") is not None
    assert "пропущено" in out and "r-wait" in out


def test_prune_invalid_keep_returns_three(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """keep <= 0 -> код 3, журнал не меняется."""
    _three_done(db, monkeypatch)
    capsys.readouterr()

    assert main(["prune", "--keep", "0", "--db", str(db)]) == 3
    assert _record(db, "r-old") is not None
    assert main(["prune", "--keep", "-1", "--db", str(db)]) == 3
    assert _record(db, "r-old") is not None


# ---------------------------------------------------------------------------
# ЭТАП 10.1: валидация run_id и изоляция рабочей директории WORK_DIR/<run_id>
# ---------------------------------------------------------------------------


def test_run_creates_and_uses_run_work_dir(
    db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Рабочая директория прогона = WORK_DIR/<run_id> (решение (б))."""
    factory = _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))

    assert _run(db, "--task", "t", "--thread-id", "r-dir") == 0

    expected = tmp_path / "work" / "r-dir"
    assert expected.is_dir(), "каталог прогона создан явно до старта графа"
    assert factory.calls[0]["work_dir"] == expected, "граф получил каталог прогона"


def test_two_runs_use_different_dirs_and_both_artifacts_created(
    db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Два прогона подряд: РАЗНЫЕ каталоги; в обоих action == "created"."""
    for run_id in ("r-first", "r-second"):
        _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))
        assert _run(db, "--task", "t", "--thread-id", run_id) == 0
        record = _record(db, run_id)
        assert record is not None
        artifacts = record.artifacts or []
        assert len(artifacts) == 1
        assert artifacts[0]["action"] == "created", (
            f"{run_id}: изоляция каталогов — артефакт не чужой (10.1)"
        )
        assert artifacts[0]["sha256"] is not None, "sha256 заполнен из ответа инструмента"
    assert (tmp_path / "work" / "r-first").is_dir()
    assert (tmp_path / "work" / "r-second").is_dir()


def test_run_generated_uuid4_run_id_passes_validation(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Автоматический run_id (uuid4().hex) проходит валидацию этапа 10.1."""
    import uuid as uuid_mod

    factory = _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))

    code = _run(db, "--task", "t")  # без --thread-id

    assert code == 0
    records = json.loads(_main_json_list(db))
    [record] = records
    run_id = record["run_id"]
    assert len(run_id) == 32
    # НАСТОЯЩИЙ assert (до 10.2 здесь стояло голое выражение-кортеж,
    # которое ничего не проверяло): hex без дефисов совпадает с run_id.
    assert uuid_mod.UUID(run_id).hex == run_id, "run_id — валидный hex uuid4"
    assert factory.calls[0]["work_dir"].name == run_id, "каталог прогона = WORK_DIR/<run_id>"


def _main_json_list(db: Path) -> str:
    """(помощник) список прогонов через ``list --json`` (stdout как строка)."""
    import contextlib
    import io

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        assert main(["list", "--db", str(db), "--json"]) == 0
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("bad_id", "why"),
    [
        ("..", "родительский каталог"),
        ("../x", "выход за WORK_DIR"),
        ("A", "заглавные: коллизии Windows"),
        ("x:", "двоеточие: NTFS streams"),
        ("x.", "хвостовая точка"),
        ("", "пустая строка"),
        ("a" * 65, "длиннее 64 символов"),
        ("con", "устройство Windows"),
        ("nul", "устройство Windows"),
        ("aux", "устройство Windows"),
        ("com1", "устройство Windows"),
        ("lpt1", "устройство Windows"),
        ("con.txt", "устройство Windows с расширением"),
    ],
)
def test_run_invalid_run_id_returns_three_and_creates_nothing(
    db: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_id: str,
    why: str,
) -> None:
    """Невалидный run_id -> код 3: каталог и запись журнала НЕ создаются."""
    factory = _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))

    code = _run(db, "--task", "t", "--thread-id", bad_id)

    out = capsys.readouterr().out
    assert code == 3, why
    assert "недопустимый --thread-id" in out
    assert "допустимы" in out, "сообщение содержит допустимый формат"
    # ДО создания каталога и записи журнала: граф НЕ собирался вовсе.
    assert factory.calls == [], "граф не должен собираться при невалидном run_id"
    assert _record(db, bad_id) is None, "записи журнала нет"
    # WORK_DIR либо не существует, либо ПУСТ: каталога прогона нет.
    work_root = tmp_path / "work"
    assert not work_root.exists() or list(work_root.iterdir()) == [], (
        f"каталог прогона создан для {bad_id!r}"
    )


@pytest.mark.parametrize("good_id", ["r-1", "a.b_c-d", "0", "a" * 64])
def test_run_id_is_valid_accepts_good_ids(good_id: str) -> None:
    """Прямая проверка `_run_id_is_valid`: допустимые формы проходят."""
    from app.cli import _run_id_is_valid

    assert _run_id_is_valid(good_id) is True


def test_run_id_is_valid_accepts_uuid4_hex() -> None:
    """Автоматический run_id (uuid4().hex) — валиден по прямому вызову."""
    import uuid as uuid_mod

    from app.cli import _run_id_is_valid

    for _ in range(20):
        assert _run_id_is_valid(uuid_mod.uuid4().hex) is True


def test_resume_uses_same_dir_and_does_not_clean_it(
    db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """resume: каталог ТОТ ЖЕ, содержимое НЕ очищается (тест-страж)."""
    factory = _paused_run(db, monkeypatch, "r-keep")
    run_dir = tmp_path / "work" / "r-keep"
    assert run_dir.is_dir()
    sentinel = run_dir / "sentinel.txt"
    sentinel.write_text("не удалять", encoding="utf-8")

    code = main(["resume", "r-keep", "--approve", "--db", str(db)])

    assert code == 0
    assert factory.calls[-1]["work_dir"] == run_dir, "тот же каталог того же run_id"
    assert sentinel.read_text(encoding="utf-8") == "не удалять", "resume НЕ очищает каталог"


def test_resume_run_without_dir_returns_three_no_fallback(
    db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Прогон без каталога WORK_DIR/<run_id> -> код 3, БЕЗ fallback на WORK_DIR."""
    _paused_run(db, monkeypatch, "r-nodir")
    shutil.rmtree(tmp_path / "work" / "r-nodir")
    capsys.readouterr()

    code = main(["resume", "r-nodir", "--approve", "--db", str(db)])

    out = capsys.readouterr().out
    assert code == 3
    assert "каталог прогона отсутствует" in out
    assert "до этапа 10" in out


def test_show_list_do_not_print_absolute_paths(
    db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """path в артефактах остаётся ОТНОСИТЕЛЬНЫМ: show/list не печатают абсолютные пути."""
    _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))
    assert _run(db, "--task", "t", "--thread-id", "r-relpath") == 0
    capsys.readouterr()

    assert main(["show", "r-relpath", "--db", str(db), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    [artifact] = payload["artifacts"]
    assert artifact["path"] == "main.py", "path — относительный, без WORK_DIR"
    assert str(tmp_path) not in json.dumps(payload), "абсолютных путей в карточке нет"


# ---------------------------------------------------------------------------
# ЭТАП 10.1: prune удаляет каталог прогона
# ---------------------------------------------------------------------------


def _sqlite_three_done(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for run_id in ("r-old", "r-new"):
        _install(monkeypatch, _SqliteFactory(plan=NORMAL_PLAN))
        assert _run(db, "--task", "t", "--thread-id", run_id) == 0


def test_prune_deletes_run_directory(
    db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """prune удаляет WORK_DIR/<run_id> вместе с записью журнала."""
    _sqlite_three_done(db, monkeypatch)
    old_dir = tmp_path / "work" / "r-old"
    assert old_dir.is_dir()
    capsys.readouterr()

    assert main(["prune", "--keep", "1", "--db", str(db)]) == 0

    assert not old_dir.exists(), "каталог удалён вместе с записью"
    assert (tmp_path / "work" / "r-new").is_dir(), "свежий прогон не тронут"


def test_prune_is_idempotent_for_missing_directory(
    db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Нет каталога — НЕ ошибка (идемпотентность удаления каталога)."""
    _sqlite_three_done(db, monkeypatch)
    # Каталог r-old «потерян» вручную (или прогон создан до этапа 10).
    shutil.rmtree(tmp_path / "work" / "r-old")
    capsys.readouterr()

    assert main(["prune", "--keep", "1", "--db", str(db)]) == 0

    assert _record(db, "r-old") is None


def test_prune_dry_run_does_not_delete_directory(
    db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--dry-run НЕ удаляет каталог (и журнал)."""
    _sqlite_three_done(db, monkeypatch)
    old_dir = tmp_path / "work" / "r-old"
    capsys.readouterr()

    assert main(["prune", "--keep", "1", "--dry-run", "--db", str(db)]) == 0

    assert old_dir.is_dir(), "dry-run каталог не трогает"
    assert _record(db, "r-old") is not None


def test_prune_json_dry_run_keeps_directory(
    db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--dry-run --json: runs считает, каталог остаётся."""
    _sqlite_three_done(db, monkeypatch)
    old_dir = tmp_path / "work" / "r-old"
    capsys.readouterr()

    assert main(["prune", "--keep", "1", "--dry-run", "--json", "--db", str(db)]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert old_dir.is_dir()


def test_prune_skips_awaiting_review_directory(
    db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Защищённый статус (awaiting_review): каталог НЕ удаляется."""
    _install(monkeypatch, _FakeFactory(plan=PAID_PLAN))
    assert _run(db, "--task", "t", "--thread-id", "r-wait", "--human-review") == 4
    _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))
    assert _run(db, "--task", "t", "--thread-id", "r-b") == 0
    wait_dir = tmp_path / "work" / "r-wait"
    assert wait_dir.is_dir()
    capsys.readouterr()

    assert main(["prune", "--keep", "1", "--db", str(db)]) == 0

    assert wait_dir.is_dir(), "защищённый прогон: каталог на месте"
    assert _record(db, "r-wait") is not None


def test_prune_ignores_corrupted_run_id_in_journal(
    db: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Испорченная запись журнала (run_id вне формата): каталог НЕ удаляется."""
    # Прямая вставка «злой» строки в журнал (мимо CLI): имитация испорченной БД.
    from app.state import initial_state as _initial
    from app.storage import save_run as _save

    conn = connect(db)
    init_schema(conn)

    state = _initial("t", human_review_enabled=False, run_id="EVIL/../x")
    _save(conn, state)
    conn.close()
    # И одна обычная пара прогонов, чтобы r-old попал под prune.
    _sqlite_three_done(db, monkeypatch)
    # ДВА каталога-стража: вне WORK_DIR (выход через "..") и внутри WORK_DIR
    # с именем испорченного run_id (если бы имя взялось как есть).
    outside = tmp_path / "x"
    outside.mkdir()
    outside_file = outside / "guard.txt"
    outside_file.write_text("вне WORK_DIR", encoding="utf-8")
    inside = tmp_path / "work" / "EVIL"
    inside.mkdir()
    inside_file = inside / "guard.txt"
    inside_file.write_text("внутри WORK_DIR", encoding="utf-8")
    capsys.readouterr()

    assert main(["prune", "--keep", "1", "--db", str(db)]) == 0

    # Оба стража на месте: по испорченному имени не ходим по ФС.
    assert outside_file.is_file(), "каталог ВНЕ WORK_DIR не должен быть затронут"
    assert inside_file.is_file(), "каталог с именем испорченного run_id не должен удаляться"
    assert (tmp_path / "work" / "r-new").is_dir()
    # ФАКТ (проверено этим тестом): строка журнала с невалидным run_id
    # УДАЛЯЕТСЯ — prune сносит её ДО валидации имени каталога
    # (чекпоинты -> delete_run -> проверка имени -> удаление каталога).
    assert _record(db, "EVIL/../x") is None


# ---------------------------------------------------------------------------
# Код 5: исключение из invoke (ЭТАП 8)
# ---------------------------------------------------------------------------


class _RaisingGraph:
    """Обёртка над собранным графом: ``invoke`` бросает заданное исключение.

    Всё остальное делегируется настоящему графу (``get_state`` нужен для
    ``pending_review``), поэтому обёртка не ломает остальную логику CLI.
    """

    def __init__(self, compiled: CompiledStateGraph[Any, Any, Any, Any], exc: BaseException):
        self._compiled = compiled
        self._exc = exc

    def invoke(self, *_args: Any, **_kwargs: Any) -> Any:
        raise self._exc

    def __getattr__(self, name: str) -> Any:
        return getattr(self._compiled, name)


def _install_raising(
    monkeypatch: pytest.MonkeyPatch, factory: _FakeFactory, exc: BaseException
) -> None:
    real_build = factory.__call__

    def build_and_raise(*args: Any, **kwargs: Any) -> Any:
        compiled, saver = real_build(*args, **kwargs)
        return _RaisingGraph(compiled, exc), saver

    monkeypatch.setattr("app.cli._build_compiled", build_and_raise)


def test_run_invoke_exception_returns_five_without_traceback(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """GraphRecursionError -> код 5, status needs_manual_review, БЕЗ трейсбека."""
    from langgraph.errors import GraphRecursionError

    factory = _FakeFactory(plan=NORMAL_PLAN)
    _install_raising(monkeypatch, factory, GraphRecursionError("recursion limit reached"))

    code = _run(db, "--task", "t", "--thread-id", "r-rec")

    out = capsys.readouterr().out
    assert code == 5
    assert "GraphRecursionError" in out
    assert "Traceback" not in out, "CLI не должен печатать трейсбек"
    record = _record(db, "r-rec")
    assert record is not None
    assert record.status == "needs_manual_review"
    assert any("GraphRecursionError" in str(err) for err in record.errors)


def test_run_runtime_error_returns_five(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Любое иное исключение -> тот же код 5 и запись в журнале."""
    factory = _FakeFactory(plan=NORMAL_PLAN)
    _install_raising(monkeypatch, factory, RuntimeError("boom in node"))

    code = _run(db, "--task", "t", "--thread-id", "r-rt")

    out = capsys.readouterr().out
    assert code == 5
    assert "RuntimeError" in out and "boom in node" in out
    assert "Traceback" not in out
    record = _record(db, "r-rt")
    assert record is not None
    assert record.status == "needs_manual_review"
    assert record.errors == ["RuntimeError: boom in node"]


def test_resume_invoke_exception_returns_five(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Исключение в resume -> код 5, прогон помечен needs_manual_review."""
    from langgraph.errors import GraphRecursionError

    factory = _paused_run(db, monkeypatch, "r-res-rec")
    capsys.readouterr()
    _install_raising(monkeypatch, factory, GraphRecursionError("recursion limit reached"))

    code = main(["resume", "r-res-rec", "--approve", "--db", str(db)])

    out = capsys.readouterr().out
    assert code == 5
    assert "GraphRecursionError" in out
    assert "Traceback" not in out
    record = _record(db, "r-res-rec")
    assert record is not None
    assert record.status == "needs_manual_review"
    assert any("GraphRecursionError" in str(err) for err in record.errors)


# ---------------------------------------------------------------------------
# doctor (ЭТАП 8): проверка окружения + ЖИВОЙ мини-вызов ОБЕИХ моделей
# ---------------------------------------------------------------------------


class _FakeChat:
    """Минимальный «чат»: bind(...).invoke(...) -> AIMessage с metadata.

    HOTFIX (reasoning-модели): поддерживает finish_reason и
    reasoning_content — именно по ним doctor отделяет «модель не отвечает»
    от «reasoning съел бюджет».
    """

    def __init__(
        self,
        *,
        reply: str | None = None,
        exc: BaseException | None = None,
        finish_reason: str = "stop",
        reasoning_content: str | None = None,
    ) -> None:
        self.reply = reply
        self.exc = exc
        self.finish_reason = finish_reason
        self.reasoning_content = reasoning_content
        self.prompts: list[str] = []
        self.bind_calls: list[dict[str, Any]] = []

    def bind(self, **kwargs: Any) -> _FakeChat:
        self.bind_calls.append(kwargs)
        return self

    def invoke(self, prompt: str) -> Any:
        self.prompts.append(prompt)
        if self.exc is not None:
            raise self.exc
        additional: dict[str, Any] = {}
        if self.reasoning_content is not None:
            additional["reasoning_content"] = self.reasoning_content
        return AIMessage(
            content=self.reply or "",
            additional_kwargs=additional,
            response_metadata={"finish_reason": self.finish_reason},
        )


def _doctor_env(monkeypatch: pytest.MonkeyPatch, model: _FakeChat) -> list[str]:
    """Подменяет build_chat_model в CLI; возвращает список ролей."""
    roles: list[str] = []

    def fake_build(settings: config.Settings, role: str) -> _FakeChat:
        roles.append(role)
        return model

    monkeypatch.setattr("app.cli.build_chat_model", fake_build)
    return roles


def test_doctor_without_key_returns_three_and_never_calls_models(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Нет ключа -> код 3, строка FAIL, модели НЕ дёргаются."""
    model = _FakeChat(reply="ok")
    roles = _doctor_env(monkeypatch, model)

    code = main(["doctor"])

    out = capsys.readouterr().out
    assert code == 3
    assert "PLUSVIBE_API_KEY" in out and "НЕ задан" in out
    assert roles == [], "без ключа живые вызовы не делаются"
    assert model.prompts == []


def test_doctor_success_returns_zero_and_lists_models(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Обе модели ответили -> код 0, ключ НЕ печатается (только «задан»)."""
    monkeypatch.setenv("PLUSVIBE_API_KEY", "secret-key-value")
    config.reset_settings_cache()
    model = _FakeChat(reply="ok")
    roles = _doctor_env(monkeypatch, model)

    code = main(["doctor"])

    out = capsys.readouterr().out
    assert code == 0
    assert roles == ["manager", "worker"]
    assert "secret-key-value" not in out, "значение ключа печатать нельзя"
    assert "задан" in out
    assert "manager: OK" in out and "worker: OK" in out
    assert model.bind_calls and all(call["max_tokens"] > 0 for call in model.bind_calls)
    assert model.prompts == ["reply with the single word: ok", "reply with the single word: ok"]


def test_doctor_model_404_prints_v1_hint_and_returns_five(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """404 от прокси -> FAIL по модели, подсказка про /v1, код 5."""
    monkeypatch.setenv("PLUSVIBE_API_KEY", "secret-key-value")
    config.reset_settings_cache()
    model = _FakeChat(exc=RuntimeError("Error code: 404 - NotFound"))
    _doctor_env(monkeypatch, model)

    code = main(["doctor"])

    out = capsys.readouterr().out
    assert code == 5
    assert "manager: FAIL" in out
    assert "суффикс /v1" in out
    assert "secret-key-value" not in out


def test_doctor_502_prints_models_hint_and_returns_five(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Живой кейс (claude-sonnet-5.5): 502 -> FAIL + подсказка про models, код 5."""
    _keyed_env(monkeypatch)
    model = _FakeChat(exc=RuntimeError("Error code: 502 - Не удалось прочитать ответ модели"))
    _doctor_env(monkeypatch, model)

    code = main(["doctor"])

    out = capsys.readouterr().out
    assert code == 5
    assert "manager: FAIL" in out
    assert "502" in out
    assert "python -m app models" in out, "502 -> подсказка про список доступных ID"


def test_prune_json_output(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``prune --json``: ``runs`` — сколько прогонов удалено; ``threads`` убран.

    Почему убран: прогон = один thread_id, поэтому ``threads`` ВСЕГДА был
    равен ``runs`` — второе поле ничего не добавляло, но читалось как «число
    строк чекпоинтера». Строки доказываются отдельно — через БД.
    """
    for run_id in ("r-old", "r-new"):
        _install(monkeypatch, _SqliteFactory(plan=NORMAL_PLAN))
        assert _run(db, "--task", "t", "--thread-id", run_id) == 0
    old_rows = _checkpoint_rows(db, "r-old")
    assert old_rows > 1, "строк чекпоинтов больше, чем тредов (1): доказываем именно СТРОКИ"
    capsys.readouterr()

    assert main(["prune", "--keep", "1", "--db", str(db), "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["runs"] == 1
    assert payload["dry_run"] is False
    assert payload["protected"] == []
    # Поля, вводившие в заблуждение, отсутствуют: ни threads, ни checkpoints.
    assert "threads" not in payload
    assert "checkpoints" not in payload
    # Главное доказательство удаления — САМА БД: у r-old было много СТРОК
    # чекпоинтера (> 1, проверено выше), после prune — ни одной; строки
    # журнала тоже нет, а у r-new чекпоинт жив.
    assert _checkpoint_rows(db, "r-old") == 0, f"было {old_rows} строк, должно стать 0"
    assert _record(db, "r-old") is None
    assert _checkpoint_rows(db, "r-new") > 0


def test_prune_json_dry_run(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``prune --dry-run --json``: ``runs`` — сколько прогонов БУДЕТ затронуто
    (0 читалось бы как «удалять нечего»); в БД без изменений."""
    _three_done(db, monkeypatch)
    capsys.readouterr()

    assert main(["prune", "--keep", "1", "--dry-run", "--db", str(db), "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["runs"] == 2
    assert "threads" not in payload
    assert _record(db, "r-old") is not None


def test_resume_without_key_returns_three(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """resume без ключа -> код 3 и сообщение (граф не собирается)."""
    _paused_run(db, monkeypatch, "r-rnokey")
    capsys.readouterr()

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise MissingApiKeyError("PLUSVIBE_API_KEY is empty")

    monkeypatch.setattr("app.cli._build_compiled", boom)

    code = main(["resume", "r-rnokey", "--approve", "--db", str(db)])

    assert code == 3
    assert "PLUSVIBE_API_KEY" in capsys.readouterr().out


def test_resume_without_checkpoint_pause_returns_three(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Запись есть, а паузы в чекпоинте нет -> код 3 с понятным сообщением."""
    _paused_run(db, monkeypatch, "r-nopause")
    capsys.readouterr()
    # Свежая фабрика: состояние чекпоинтера для этого thread_id не построено.
    _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))

    code = main(["resume", "r-nopause", "--approve", "--db", str(db)])

    out = capsys.readouterr().out
    assert code == 3
    assert "не стоит на паузе" in out


def test_run_summary_truncates_long_error_list(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Больше ``_ERRORS_HEAD`` ошибок -> печатается хвост «errors total»."""
    from app.cli import _print_run_summary

    errors = [f"e{n}" for n in range(7)]
    _print_run_summary({"status": "needs_manual_review", "errors": errors})

    out = capsys.readouterr().out
    assert "errors total: 7" in out
    assert "error: e4" in out and "error: e5" not in out


def test_report_invoke_failure_creates_missing_journal_row(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Падение ДО первого save_run: строка журнала создаётся минимально."""
    from app.cli import _report_invoke_failure

    conn = connect(db)
    init_schema(conn)
    try:
        code = _report_invoke_failure(conn, "r-early", "задача", RuntimeError("early boom"))
    finally:
        conn.close()
    capsys.readouterr()

    assert code == 5
    record = _record(db, "r-early")
    assert record is not None
    assert record.status == "needs_manual_review"
    assert record.errors == ["RuntimeError: early boom"]
    assert record.task_description == "задача"


def test_doctor_json_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``doctor --json``: base_url/api_key_set/models, ключ не печатается."""
    monkeypatch.setenv("PLUSVIBE_API_KEY", "secret-key-value")
    config.reset_settings_cache()
    model = _FakeChat(reply="ok")
    _doctor_env(monkeypatch, model)

    code = main(["doctor", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["api_key_set"] is True
    assert payload["models"]["manager"]["ok"] is True
    assert payload["models"]["worker"]["ok"] is True
    assert "secret-key-value" not in json.dumps(payload)


def test_doctor_factory_missing_key_reports_fail_returns_five(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """MissingApiKeyError из фабрики -> модель FAIL с сообщением про ключ, код 5."""
    monkeypatch.setenv("PLUSVIBE_API_KEY", "secret-key-value")
    config.reset_settings_cache()

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise MissingApiKeyError("PLUSVIBE_API_KEY is empty")

    monkeypatch.setattr("app.cli.build_chat_model", boom)

    code = main(["doctor"])

    out = capsys.readouterr().out
    assert code == 5
    assert "PLUSVIBE_API_KEY не задан" in out


def test_resume_that_pauses_again_returns_four(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Если после resume прогон снова на паузе -> код 4 (ветка EXIT_PAUSED)."""
    _paused_run(db, monkeypatch, "r-again")
    capsys.readouterr()
    # Пауза «после resume»: подменяем ТОЛЬКО чтение паузы, сам граф настоящий.
    monkeypatch.setattr("app.cli.pending_review", lambda *_a, **_k: True)

    code = main(["resume", "r-again", "--approve", "--db", str(db)])

    out = capsys.readouterr().out
    assert code == 4
    assert "снова ждёт решения" in out


def test_doctor_without_key_json_returns_three(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``doctor --json`` без ключа -> код 3 и валидный JSON с api_key_set=false."""
    model = _FakeChat(reply="ok")
    _doctor_env(monkeypatch, model)

    code = main(["doctor", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 3
    assert payload["api_key_set"] is False
    assert payload["models"] == {}
    assert model.prompts == []


def test_prune_deletes_checkpoints_before_journal_row(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """ПОРЯДОК: к моменту удаления строки журнала чекпоинтов уже нет.

    Проверка идёт изнутри ``delete_run``: если поменять порядок (сначала
    журнал, потом чекпоинты), на момент вызова чекпоинты ещё лежат в БД и
    тест падает — то есть сироты ловятся ДО того, как их увидит человек.
    """
    for run_id in ("r-old", "r-new"):
        _install(monkeypatch, _SqliteFactory(plan=NORMAL_PLAN))
        assert _run(db, "--task", "t", "--thread-id", run_id) == 0
    capsys.readouterr()

    # Берём имя из app.storage (публичный API), а не из app.cli: у cli
    # `__all__ = ["main"]`, и прямое обращение mypy считает неявным экспортом.
    from app.storage import delete_run as real_delete

    order: list[tuple[str, int]] = []

    def spy_delete(conn: Any, run_id: str) -> None:
        order.append((run_id, _checkpoint_rows(db, run_id)))
        real_delete(conn, run_id)

    monkeypatch.setattr("app.cli.delete_run", spy_delete)

    assert main(["prune", "--keep", "1", "--db", str(db)]) == 0

    assert order == [("r-old", 0)], "чекпоинты обязаны удаляться ДО строки журнала"


def test_prune_is_idempotent_and_second_run_deletes_nothing(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Повторный prune --keep 1 -> 0 к удалению, без ошибок.

    prune НЕ атомарен (delete_thread коммитит сам), поэтому сбой посередине
    оставит часть прогонов удалённой. Повторный запуск должен быть безопасен:
    он видит только оставшиеся прогоны и просто доводит дело до конца.
    """
    for run_id in ("r-old", "r-mid", "r-new"):
        _install(monkeypatch, _SqliteFactory(plan=NORMAL_PLAN))
        assert _run(db, "--task", "t", "--thread-id", run_id) == 0
    capsys.readouterr()

    assert main(["prune", "--keep", "1", "--db", str(db)]) == 0
    first_out = capsys.readouterr().out
    assert "удалено прогонов: 2" in first_out

    # Второй прогон: удалять нечего, код 0, никаких исключений.
    assert main(["prune", "--keep", "1", "--db", str(db)]) == 0
    second_out = capsys.readouterr().out
    assert "удалено прогонов: 0" in second_out

    # Третий (--json) для машиночитаемого подтверждения: runs == 0.
    assert main(["prune", "--keep", "1", "--db", str(db), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["runs"] == 0
    assert payload["protected"] == []

    # Свежий прогон на месте вместе с чекпоинтами.
    assert _record(db, "r-new") is not None
    assert _checkpoint_rows(db, "r-new") > 0


# ---------------------------------------------------------------------------
# HOTFIX: reasoning-модели при малом max_tokens -> пустой content, finish=length
# (бюджет съеден reasoning_content). doctor обязан отделять это от «модель не
# отвечает» и давать точную причину, а не ложный FAIL.
# ---------------------------------------------------------------------------


def _keyed_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ключ задан (конфигурация валидна) — проверяется сама модель."""
    monkeypatch.setenv("PLUSVIBE_API_KEY", "secret-key-value")
    config.reset_settings_cache()


def test_doctor_empty_content_finish_length_is_fail_with_reason_not_config(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """content='' + finish='length' -> FAIL с ТОЧНОЙ причиной, код 5 (не 3).

    Плюс проверка САМОГО лимита: doctor зовёт модель с max_tokens=256 —
    ровно этот лимит возвращается в bind() (при 8 reasoning-модели отдают
    пустой content с finish='length', см. факт живой проверки в HANDOFF).
    """
    _keyed_env(monkeypatch)
    model = _FakeChat(reply="", finish_reason="length", reasoning_content="думал")
    _doctor_env(monkeypatch, model)

    code = main(["doctor"])

    out = capsys.readouterr().out
    assert code == 5, "это не ошибка конфигурации: ключ есть, модель ответила"
    assert "пустой content, finish=length, reasoning=да" in out
    assert "увеличьте max_tokens или смените модель" in out
    assert "PLUSVIBE_API_KEY" not in out.split("PLUSVIBE_API_KEY:")[1][:40], (
        "значение ключа не печатается"
    )
    # Лимит, с которым doctor зовёт модель: 256 (8 хватит только non-reasoning).
    assert all(call == {"max_tokens": 256} for call in model.bind_calls)


def test_doctor_ok_prints_content_and_finish(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """content='ok' -> OK с текстом и finish=stop; код 0."""
    _keyed_env(monkeypatch)
    model = _FakeChat(reply="ok", finish_reason="stop", reasoning_content="думал")
    _doctor_env(monkeypatch, model)

    code = main(["doctor"])

    out = capsys.readouterr().out
    assert code == 0
    assert "manager: OK -> 'ok' (finish=stop)" in out
    assert "worker: OK -> 'ok' (finish=stop)" in out


def test_doctor_json_contains_content_finish_reasoning_and_is_valid(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--json: в каждой модели content/finish_reason/reasoning (bool), JSON валиден."""
    _keyed_env(monkeypatch)
    model = _FakeChat(reply="ok", finish_reason="stop", reasoning_content="думал")
    _doctor_env(monkeypatch, model)

    code = main(["doctor", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    for role in ("manager", "worker"):
        entry = payload["models"][role]
        assert entry["content"] == "ok"
        assert entry["finish_reason"] == "stop"
        assert entry["reasoning"] is True
        assert entry["ok"] is True


def test_doctor_json_empty_content_reasoning_fields(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--json при FAIL: content='', finish_reason='length', reasoning=True, код 5."""
    _keyed_env(monkeypatch)
    model = _FakeChat(reply="", finish_reason="length", reasoning_content="думал")
    _doctor_env(monkeypatch, model)

    code = main(["doctor", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 5
    entry = payload["models"]["manager"]
    assert entry["content"] == ""
    assert entry["finish_reason"] == "length"
    assert entry["reasoning"] is True


# ------------
# models: список моделей ключа (GET /models)
# ------------

MANAGER_ID = "claude-sonnet-5.5"
WORKER_ID = "deepseek-v4.1-flash-1017"


def _models_env(
    monkeypatch: pytest.MonkeyPatch, models: tuple[str, ...], *, exc: BaseException | None = None
) -> list[dict[str, Any]]:
    """Подмена сети в ``app.cli.fetch_models``: список ID или ошибка.

    env выставляется здесь же: тесты не должны зависеть от .env машины.
    """
    monkeypatch.setenv("PLUSVIBE_API_KEY", "secret-key-value")
    monkeypatch.setenv("MANAGER_MODEL", MANAGER_ID)
    monkeypatch.setenv("WORKER_MODEL", WORKER_ID)
    config.reset_settings_cache()
    calls: list[dict[str, Any]] = []

    def fake_fetch(**kwargs: Any) -> ModelList:
        calls.append(kwargs)
        if exc is not None:
            raise exc
        return ModelList(
            url=kwargs["base_url"].rstrip("/") + "/models",
            models=models,
            manager=kwargs["manager"],
            worker=kwargs["worker"],
        )

    monkeypatch.setattr("app.cli.fetch_models", fake_fetch)
    return calls


def test_models_prints_list_and_confirms_configured_ids(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Оба ID настроек в списке -> код 0, ключ не печатается."""
    calls = _models_env(monkeypatch, ("aaa-model", MANAGER_ID, WORKER_ID))

    code = main(["models"])

    out = capsys.readouterr().out
    assert code == 0
    assert "моделей 3" in out
    assert "  aaa-model" in out
    assert f"MANAGER_MODEL {MANAGER_ID}: найден в списке" in out
    assert f"WORKER_MODEL {WORKER_ID}: найден в списке" in out
    assert "secret-key-value" not in out
    # Сеть не дёргается напрямую: вызов идёт через подменённый fetch_models.
    assert len(calls) == 1
    assert calls[0]["manager"] == MANAGER_ID and calls[0]["worker"] == WORKER_ID


def test_models_missing_configured_id_returns_three_with_suggestions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """ID из настроек нет в списке -> код 3 и похожие варианты (живой кейс 502)."""
    _models_env(monkeypatch, ("anthropic/claude-opus-5", WORKER_ID))

    code = main(["models"])

    out = capsys.readouterr().out
    assert code == 3
    assert f"MANAGER_MODEL {MANAGER_ID}: НЕ НАЙДЕН" in out
    assert "anthropic/claude-opus-5" in out
    assert "FAIL: ID из настроек нет в списке" in out


def test_models_grep_filters_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--grep фильтрует печатаемые ID, но сверка настроек идёт по ПОЛНОМУ списку."""
    _models_env(monkeypatch, (MANAGER_ID, WORKER_ID, "glm-5.3-flash:free"))

    code = main(["models", "--grep", "GLM"])

    out = capsys.readouterr().out
    assert code == 0, "сверка по полному списку: оба ID на месте"
    assert "подходит 1" in out
    assert "  glm-5.3-flash:free" in out
    assert f"  {WORKER_ID}" not in out, "несовпавший ID в списке не печатается"


def test_models_json_is_valid_and_machine_readable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--json: ok/count/models/roles/shown; код 0 когда всё нашлось."""
    _models_env(monkeypatch, (MANAGER_ID, WORKER_ID))

    code = main(["models", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["ok"] is True
    assert payload["count"] == 2
    assert payload["roles"]["manager"]["found"] is True
    assert payload["shown"] == [MANAGER_ID, WORKER_ID]
    assert payload["grep"] is None


def test_models_json_missing_id_is_not_ok(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--json при отсутствующем ID: ok=false, found=false, код 3."""
    _models_env(monkeypatch, (WORKER_ID,))

    code = main(["models", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 3
    assert payload["ok"] is False
    assert payload["roles"]["manager"] == {"id": MANAGER_ID, "found": False}


def test_models_without_key_returns_three(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Нет ключа -> код 3 и никакого сетевого вызова."""
    calls = _models_env(monkeypatch, (MANAGER_ID,))
    monkeypatch.delenv("PLUSVIBE_API_KEY", raising=False)
    config.reset_settings_cache()

    code = main(["models"])

    assert code == 3
    assert "PLUSVIBE_API_KEY" in capsys.readouterr().out
    assert calls == [], "без ключа список не запрашивается"


# ------------
# Экономия: final_review по умолчанию выключен
# ------------


def test_run_with_final_review_disabled_skips_manager(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """FINAL_MANAGER_REVIEW=false -> done без вердикта, manager_calls == 1.

    Дефолт проекта теперь false (экономия): CLI обязан не звать менеджера в
    конце и не писать ложный final_verdict; причина видна в warnings.
    """
    monkeypatch.setenv("FINAL_MANAGER_REVIEW", "false")
    config.reset_settings_cache()
    _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))

    code = _run(db, "--task", "t", "--thread-id", "r-noreview")

    assert code == 0
    record = _record(db, "r-noreview")
    assert record is not None
    assert record.status == "done"
    assert record.final_verdict is None, "вердикта не должно быть"
    assert record.budget is not None
    assert record.budget["manager_calls"] == 1, "только планирование"
    assert "final review disabled: no verdict recorded" in record.warnings


def test_models_network_failure_returns_five_with_v1_hint(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Сбой запроса -> код 5; при 404 — подсказка про /v1."""
    _models_env(monkeypatch, (), exc=ModelsError("HTTP 404 на .../models: Not Found"))

    code = main(["models"])

    out = capsys.readouterr().out
    assert code == 5
    assert "FAIL: HTTP 404" in out
    assert "суффикс /v1" in out


def test_models_json_network_failure_returns_five(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--json при сбое: только JSON с ok=false и error, код 5."""
    _models_env(monkeypatch, (), exc=ModelsError("сеть недоступна (URLError: timed out)"))

    code = main(["models", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 5
    assert payload["ok"] is False
    assert "сеть недоступна" in payload["error"]


# ---------------------------------------------------------------------------
# ЭТАП 10.2: каталог прогона уже существует / уборка при отказе до save_run
# ---------------------------------------------------------------------------


def test_run_existing_run_dir_returns_three_and_keeps_content(
    db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Каталог WORK_DIR/<run_id> уже есть -> код 3, содержимое НЕ трогается."""
    factory = _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))
    run_dir = tmp_path / "work" / "r-taken"
    run_dir.mkdir(parents=True)
    sentinel = run_dir / "old.txt"
    sentinel.write_text("ostatok", encoding="utf-8")

    code = _run(db, "--task", "t", "--thread-id", "r-taken")

    out = capsys.readouterr().out
    assert code == 3
    assert "уже существует" in out
    assert "удалите его вручную" in out
    assert sentinel.read_text(encoding="utf-8") == "ostatok", "содержимое не тронуто"
    assert factory.calls == [], "граф не собирается при занятом каталоге"
    assert _record(db, "r-taken") is None, "записи журнала нет"


def test_run_without_key_removes_created_dir(
    db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Сбой ДО save_run (нет ключа) -> созданный каталог убран, журнала нет."""

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise MissingApiKeyError("PLUSVIBE_API_KEY is empty")

    monkeypatch.setattr("app.cli._build_compiled", boom)

    code = _run(db, "--task", "t", "--thread-id", "r-clean")

    assert code == 3
    assert not (tmp_path / "work" / "r-clean").exists(), "каталог убран за собой"
    assert _record(db, "r-clean") is None


def test_run_build_failure_removes_dir_and_propagates(
    db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Любой другой сбой сборки -> каталог убран, исключение проброшено."""

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("build failed")

    monkeypatch.setattr("app.cli._build_compiled", boom)

    with pytest.raises(RuntimeError):
        _run(db, "--task", "t", "--thread-id", "r-boom")

    assert not (tmp_path / "work" / "r-boom").exists()
    assert _record(db, "r-boom") is None


def test_run_keeps_dir_after_save_run(
    db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """После save_run каталог НЕ удаляется (его уберёт prune)."""
    _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))

    assert _run(db, "--task", "t", "--thread-id", "r-keep2") == 0

    assert (tmp_path / "work" / "r-keep2").is_dir()
    assert _record(db, "r-keep2") is not None


def test_resume_invalid_run_id_in_journal_returns_three(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Испорченный run_id в журнале -> resume отказывает кодом 3, граф НЕ собран."""
    from app.state import initial_state as _initial
    from app.storage import save_run as _save

    factory = _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))
    conn = connect(db)
    init_schema(conn)
    state = _initial("t", human_review_enabled=True, run_id="EVIL/../x")
    state["status"] = "awaiting_review"
    _save(conn, state)
    conn.close()
    capsys.readouterr()

    code = main(["resume", "EVIL/../x", "--approve", "--db", str(db)])

    out = capsys.readouterr().out
    assert code == 3
    assert "недопустимый run_id в журнале" in out
    assert factory.calls == [], "граф не должен собираться для испорченного run_id"


def test_resume_upper_run_id_in_journal_returns_three(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Заглавный run_id в журнале -> тот же отказ (код 3), граф не собран."""
    from app.state import initial_state as _initial
    from app.storage import save_run as _save

    factory = _install(monkeypatch, _FakeFactory(plan=NORMAL_PLAN))
    conn = connect(db)
    init_schema(conn)
    state = _initial("t", human_review_enabled=True, run_id="UPPER")
    state["status"] = "awaiting_review"
    _save(conn, state)
    conn.close()
    capsys.readouterr()

    code = main(["resume", "UPPER", "--approve", "--db", str(db)])

    assert code == 3
    assert "недопустимый run_id в журнале" in capsys.readouterr().out
    assert factory.calls == []


def test_prune_warns_on_stderr_when_directory_not_removed(
    db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Сбой удаления каталога: предупреждение в stderr, код 0, stdout — чистый JSON."""
    import shutil as shutil_mod

    _sqlite_three_done(db, monkeypatch)
    old_dir = tmp_path / "work" / "r-old"
    assert old_dir.is_dir()
    capsys.readouterr()

    def fake_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
        # Ничего не удаляем: имитация занятого файла/нет прав.
        return None

    monkeypatch.setattr(shutil_mod, "rmtree", fake_rmtree)

    assert main(["prune", "--keep", "1", "--db", str(db), "--json"]) == 0

    captured = capsys.readouterr()
    assert old_dir.is_dir(), "каталог остался (имитация сбоя)"
    assert "не удалён" in captured.err, "предупреждение обязано попасть в stderr"
    assert "удалите вручную" in captured.err
    assert "не удалён" not in captured.out, "stdout остаётся чистым"
    payload = json.loads(captured.out)  # stdout — валидный JSON
    assert payload["runs"] == 1
