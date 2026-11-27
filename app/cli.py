"""CLI проекта (ЭТАП 7): ``plusvibe`` / ``python -m app``.

Четыре подкоманды: ``run``, ``list``, ``show``, ``resume``. Это ЕДИНСТВЕННОЕ
место, читающее ``config.get_settings()``: граф-модули и ``app.storage``
настройки не импортируют (они получают их аргументами), поэтому CLI и
собирает всё воедино.

КОДЫ ВОЗВРАТА (зафиксированы тестами и README):
  0 — ``done``;
  1 — ``needs_manual_review``;
  2 — ``rejected``;
  3 — ошибка конфигурации/инфраструктуры ДО старта (нет ключа, прогон не в
      состоянии ``awaiting_review``, битая запись журнала, неверная
      комбинация флагов ``resume``, повторный ``run`` с занятым ``run_id``);
  4 — пауза: прогон остановлен перед ``human_review_node`` и ждёт
      ``plusvibe resume <run_id> --approve``.

ПОЧЕМУ ``_build_compiled`` ОТДЕЛЬНАЯ ФУНКЦИЯ: это единственная точка сборки
графа, и тесты подменяют её (``monkeypatch``) графом на фейках — без сети,
ключей и Docker. Вся остальная логика CLI (журнал, коды возврата, печать)
тестируется как есть.

ПРОКСИ И ``/v1``: 404 приходит НЕ исключением, а текстом в ``state["errors"]``
— менеджер ловит ЛЮБУЮ ошибку вызова внутри и возвращает её строкой. Поэтому
подсказка про суффикс ``/v1`` печатается по факту упоминания "404"/"NotFound"
в ``errors``/``warnings``, а не по типу исключения.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph

import config
from app.agents.llm import MissingApiKeyError, build_chat_model
from app.agents.manager import ManagerAgent
from app.agents.worker import WorkerAgent
from app.graph.builder import build_graph, run_config
from app.graph.checkpointer import make_sqlite_checkpointer
from app.graph.resume import pending_review, resume, submit_decision
from app.sandbox.runner import make_runner
from app.state import RunState, initial_state
from app.storage import RunRecord, connect, get_run, init_schema, list_runs, save_run
from app.tools.defaults import build_default_registry

__all__ = ["main"]

#: Коды возврата (см. docstring модуля).
EXIT_DONE = 0
EXIT_NEEDS_REVIEW = 1
EXIT_REJECTED = 2
EXIT_CONFIG_ERROR = 3
EXIT_PAUSED = 4

#: Статус, в котором прогон ждёт решения человека.
AWAITING_REVIEW = "awaiting_review"

#: Признаки того, что прокси ответил 404 (BASE_URL без нужного суффикса).
_NOT_FOUND_MARKERS = ("404", "NotFound")

_V1_HINT = "проверьте BASE_URL: возможно, нужен суффикс /v1"

_ERRORS_HEAD = 5
_TASK_PREVIEW = 60
#: Текст ошибки «режим resume выбран неверно» (код 3, ничего не меняем).
_RESUME_MODE_ERROR = "resume требует РОВНО ОДИН режим: --approve, --reject или --feedback TEXT"

#: Открытые CLI соединения с БД: ОДНО на файл (ключ — resolved путь).
#: Кэш, а не «открыть-закрыть в каждой функции», потому что соединение нужно
#: жить столько же, сколько ``SqliteSaver``: чекпоинтер держит ссылку на conn
#: и закрывать его сразу после сборки графа нельзя. Закрывает всё ``main()``
#: в ``finally`` — процесс короткий, но висящий дескриптор на Windows ещё и
#: блокировал бы удаление файла БД в тестах (tmp_path).
_CONNECTIONS: dict[str, sqlite3.Connection] = {}


def _open_db(db_path: Path) -> sqlite3.Connection:
    """Соединение с журналом из кэша (создаётся при первом обращении).

    Схема создаётся сразу: и журнал, и таблицы чекпоинтера должны
    существовать в одном файле, а ``init_schema`` идемпотентна.
    """
    key = str(Path(db_path).resolve())
    conn = _CONNECTIONS.get(key)
    if conn is None:
        conn = connect(Path(db_path))
        init_schema(conn)
        _CONNECTIONS[key] = conn
    return conn


def _close_connections() -> None:
    """Закрыть все открытые CLI-соединения (вызывается из ``main`` в finally)."""
    while _CONNECTIONS:
        _key, conn = _CONNECTIONS.popitem()
        conn.close()


def _build_compiled(
    settings: config.Settings, *, db_path: Path, human_review: bool
) -> tuple[CompiledStateGraph[RunState, None, RunState, RunState], BaseCheckpointSaver[Any]]:
    """Собирает граф и SQLite-чекпоинтер — ЕДИНСТВЕННОЕ место сборки.

    Тесты подменяют эту функцию: подменять по отдельности модели, раннер и
    чекпоинтер означало бы, что тестируется не CLI, а копия его сборки.

    ``mode=settings.STRUCTURED_OUTPUT_MODE`` передаётся ЯВНО: дефолт
    конструктора — "json", и без явной передачи настройка молча игнорировалась
    бы (все создания менеджера шли бы с дефолтом).

    ПОРЯДОК ВАЖЕН: модели строятся ДО обращения к БД. ``build_chat_model``
    бросает :class:`MissingApiKeyError` до сети, и если бы соединение
    открывалось первым, на этом пути создавался бы лишний файл ``runs.db``.
    """
    manager = ManagerAgent(
        build_chat_model(settings, "manager"), mode=settings.STRUCTURED_OUTPUT_MODE
    )
    registry = build_default_registry(settings.WORK_DIR)
    worker = WorkerAgent(build_chat_model(settings, "worker"), registry.all())
    runner = make_runner(
        settings.SANDBOX_IMAGE,
        settings.SANDBOX_MEMORY_LIMIT,
        settings.SANDBOX_CPU_LIMIT,
        settings.SANDBOX_TIMEOUT_SECONDS,
    )

    conn = _open_db(db_path)
    checkpointer = make_sqlite_checkpointer(conn)

    compiled = build_graph(
        manager=manager,
        worker=worker,
        registry=registry,
        runner=runner,
        work_dir=settings.WORK_DIR,
        human_review_enabled=human_review,
        final_manager_review=settings.FINAL_MANAGER_REVIEW,
        max_revisions=settings.MAX_REVISIONS,
        max_tool_iterations=settings.MAX_TOOL_ITERATIONS,
        # build_graph ждёт int: SANDBOX_TIMEOUT_SECONDS — float (см. HANDOFF,
        # конвертация на уровне вызывающего кода).
        sandbox_timeout_seconds=int(settings.SANDBOX_TIMEOUT_SECONDS),
        checkpointer=checkpointer,
    )
    return compiled, checkpointer


def _status_exit_code(status: str) -> int:
    """Код возврата по итоговому статусу прогона."""
    if status == "done":
        return EXIT_DONE
    if status == "rejected":
        return EXIT_REJECTED
    return EXIT_NEEDS_REVIEW


def _has_not_found(state: RunState) -> bool:
    """Есть ли в errors/warnings признаки ответа 404 от прокси."""
    texts = [*(state.get("errors") or []), *(state.get("warnings") or [])]
    return any(marker in str(text) for text in texts for marker in _NOT_FOUND_MARKERS)


def _print_not_found_hint(state: RunState) -> None:
    if _has_not_found(state):
        print(_V1_HINT)


def _print_run_summary(state: RunState) -> None:
    """Короткая сводка прогона: status, ревизии, артефакты, первые ошибки."""
    artifacts = state.get("artifacts") or []
    print(f"status: {state.get('status', '')}")
    print(f"revision_count: {int(state.get('revision_count', 0))}")
    print(f"artifacts: {len(artifacts)}")
    errors = list(state.get("errors") or [])
    for line in errors[:_ERRORS_HEAD]:
        print(f"error: {line}")
    if len(errors) > _ERRORS_HEAD:
        print(f"... errors total: {len(errors)}")
    if state.get("status") == "done":
        verdict = state.get("final_verdict")
        if verdict is not None:
            print(f"final_verdict.summary: {verdict.summary}")
    _print_not_found_hint(state)


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _print_outcome(
    *,
    json_output: bool,
    conn: sqlite3.Connection,
    run_id: str,
    state: RunState,
    paused: bool,
    resume_hint: str,
) -> None:
    """Единый вывод итога: одна функция для ``run`` и ``resume``.

    ``--json`` отдаёт ту же запись журнала, что ``show --json``, плюс ключ
    ``paused``: машиночитаемый вывод подкоманд не должен расходиться по
    формату (этап 7-FIX: раньше ``resume`` печатал только текст, хотя
    ``--json`` у него был объявлен).
    """
    if json_output:
        record = get_run(conn, run_id)
        payload: dict[str, Any] = (
            dict(_record_as_dict(record)) if record is not None else {"run_id": run_id}
        )
        payload["paused"] = paused
        _print_json(payload)
        return
    _print_run_summary(state)
    if paused:
        print(resume_hint)


def _record_as_dict(record: RunRecord) -> dict[str, Any]:
    """RunRecord -> dict для ``--json`` (порядок колонок — как в dataclass)."""
    return {
        "run_id": record.run_id,
        "task_description": record.task_description,
        "status": record.status,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "revision_count": record.revision_count,
        "policy_reason": record.policy_reason,
        "critical_action_type": record.critical_action_type,
        "review_required": record.review_required,
        "review_approved": record.review_approved,
        "human_feedback": record.human_feedback,
        "manager_plan": record.manager_plan,
        "worker_output": record.worker_output,
        "artifacts": record.artifacts,
        "test_results": record.test_results,
        "errors": record.errors,
        "warnings": record.warnings,
        "budget": record.budget,
        "final_verdict": record.final_verdict,
    }


def _short_task(task: str, limit: int = _TASK_PREVIEW) -> str:
    """Однострочная обрезка задачи для таблицы (переводы строк -> пробел)."""
    flat = " ".join(task.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------


def _run_id_taken(db_path: Path, run_id: str) -> bool:
    # Есть ли уже такой прогон в журнале. Файла нет -> журнала нет -> False:
    # проверка НЕ должна создавать ``runs.db`` (путь «нет ключа»).
    if not Path(db_path).exists():
        return False
    return get_run(_open_db(db_path), run_id) is not None


def _cmd_run(args: argparse.Namespace, settings: config.Settings) -> int:
    db_path = Path(args.db)
    human_review = settings.HUMAN_REVIEW_ENABLED if args.human_review is None else args.human_review
    thread_id = args.thread_id or uuid.uuid4().hex
    # Занятый run_id — ДО сборки графа и ДО запуска: повторный run перезаписал
    # бы и строку журнала, и чекпоинты чужого прогона (run_id = thread_id).
    # Проверка смотрит на СУЩЕСТВУЮЩИЙ файл и ничего не создаёт — иначе
    # путь «нет ключа» оставлял бы пустой runs.db (см. тест).
    if _run_id_taken(db_path, thread_id):
        print(
            f"прогон {thread_id} уже есть в журнале: --thread-id должен быть "
            "уникальным (продолжить существующий прогон — plusvibe resume)"
        )
        return EXIT_CONFIG_ERROR

    try:
        compiled, _checkpointer = _build_compiled(
            settings, db_path=db_path, human_review=human_review
        )
    except MissingApiKeyError:
        # Pre-flight: ключа нет -> в сеть не идём вовсе. Docker заранее НЕ
        # проверяем: без ключа прогон не начнётся, а лишняя проверка среды
        # только запутала бы диагностику.
        print("PLUSVIBE_API_KEY не задан")
        return EXIT_CONFIG_ERROR

    conn = _open_db(db_path)
    # initial_state принимает run_id -> --thread-id и ключ журнала совпадают
    # (run_id он же thread_id чекпоинтера; так же устроен RunState).
    state = initial_state(args.task, human_review_enabled=human_review, run_id=thread_id)
    save_run(conn, state)

    graph_config = run_config(
        settings.MAX_REVISIONS, settings.MAX_TOOL_ITERATIONS, str(state["run_id"])
    )
    final_state = cast(RunState, compiled.invoke(state, graph_config))
    save_run(conn, final_state)

    paused = pending_review(compiled, graph_config)
    _print_outcome(
        json_output=bool(args.json),
        conn=conn,
        run_id=str(state["run_id"]),
        state=final_state,
        paused=paused,
        resume_hint=(
            f"пауза: прогон ждёт решения человека -> plusvibe resume {state['run_id']} --approve"
        ),
    )
    if paused:
        return EXIT_PAUSED
    return _status_exit_code(str(final_state.get("status", "")))


# ---------------------------------------------------------------------------
# list / show
# ---------------------------------------------------------------------------


def _cmd_list(args: argparse.Namespace, _settings: config.Settings) -> int:
    conn = _open_db(Path(args.db))
    records = list_runs(conn, limit=args.limit)
    if args.json:
        _print_json([_record_as_dict(record) for record in records])
        return EXIT_DONE
    if not records:
        print("прогонов нет")
        return EXIT_DONE
    for record in records:
        print(
            f"{record.run_id[:8]}  {record.created_at}  {record.status:<20}  "
            f"rev={record.revision_count}  {_short_task(record.task_description)}"
        )
    return EXIT_DONE


def _cmd_show(args: argparse.Namespace, _settings: config.Settings) -> int:
    conn = _open_db(Path(args.db))
    record = get_run(conn, args.run_id)
    if record is None:
        print(f"прогон {args.run_id} не найден")
        return EXIT_CONFIG_ERROR
    if args.json:
        _print_json(_record_as_dict(record))
        return EXIT_DONE
    print(f"run_id: {record.run_id}")
    print(f"status: {record.status}")
    print(f"created_at: {record.created_at}")
    print(f"updated_at: {record.updated_at}")
    print(f"revision_count: {record.revision_count}")
    print(f"task_description: {record.task_description}")
    print(f"policy_reason: {record.policy_reason}")
    print(f"critical_action_type: {record.critical_action_type}")
    print(f"review_required: {record.review_required}")
    print(f"review_approved: {record.review_approved}")
    print(f"human_feedback: {record.human_feedback}")
    print(f"worker_output: {record.worker_output}")
    for name in ("manager_plan", "artifacts", "test_results", "errors", "warnings", "budget"):
        print(f"{name}:")
        _print_json(getattr(record, name))
    print("final_verdict:")
    _print_json(record.final_verdict)
    return EXIT_DONE


# ---------------------------------------------------------------------------
# resume
# ---------------------------------------------------------------------------


def _resume_decision(args: argparse.Namespace) -> tuple[bool, str] | None:
    # Режим resume: (approved, feedback) | None; None = режим выбран неверно.
    #
    # Правило: РОВНО ОДИН режим из трёх — ``--approve``, ``--reject`` или
    # ``--feedback TEXT`` (непустой после strip). Ни одного флага, либо
    # ``--reject`` вместе с ``--feedback``, либо ``--approve`` вместе с
    # ``--feedback``, либо пустой/пробельный ``--feedback`` — ошибка.
    #
    # ПОЧЕМУ ЯВНАЯ ПРОВЕРКА, А НЕ «approved = approve or bool(feedback)»:
    # ``--reject --feedback x`` раньше попадал в ветку ``bool(feedback)`` и
    # давал ``approved=True`` — то есть ОТКЛОНЕНИЕ человека молча
    # превращалось в одобрение с правками. Решение человека — не «флаг ИЛИ
    # текст», а ровно один из трёх взаимоисключающих режимов.
    feedback_given = args.feedback is not None
    modes = (bool(args.approve), bool(args.reject), feedback_given)
    if sum(modes) != 1:
        return None
    feedback = (args.feedback or "").strip()
    if feedback_given and not feedback:
        # Пустой/пробельный --feedback: это не «одобрить молча» и не «отклонить».
        return None
    if args.approve:
        return True, ""
    if args.reject:
        return False, ""
    # --feedback ОЗНАЧАЕТ «одобряю план, но с правками». Почему не approved=False:
    # ``route_after_human`` смотрит на feedback ПЕРВЫМ, и прогон уйдёт в rework,
    # но ``review_approved`` остался бы False — а для review_required-плана
    # tools_node тогда ЗАПРЕЩАЕТ вызовы (policy), и Рабочий не сможет ничего
    # исправить: каждая ревизия упирается в «expected artifact is missing».
    # Так же устроены тесты этапа 5 (submit_decision(approved=True, feedback=...)).
    return True, feedback


def _cmd_resume(args: argparse.Namespace, settings: config.Settings) -> int:
    # Проверка режима — ДО сборки графа и ДО чтения БД: неверная комбинация
    # флагов не должна ни открывать соединение, ни менять состояние, журнал
    # или чекпоинт (тест проверяет, что прогон остался на паузе).
    decision = _resume_decision(args)
    if decision is None:
        print(_RESUME_MODE_ERROR)
        return EXIT_CONFIG_ERROR
    approved, feedback = decision
    db_path = Path(args.db)
    conn = _open_db(db_path)
    record = get_run(conn, args.run_id)
    if record is None:
        print(f"прогон {args.run_id} не найден")
        return EXIT_CONFIG_ERROR
    if record.status != AWAITING_REVIEW:
        print(
            f"прогон {args.run_id} не ждёт решения: status={record.status} "
            f"(resume возможен только для {AWAITING_REVIEW})"
        )
        return EXIT_CONFIG_ERROR

    try:
        # ВСЕГДА human_review_enabled=True: иначе interrupt_before не встанет,
        # snapshot.next окажется пустым, и submit_decision упадёт на «прогон не
        # ждёт решения» — продолжение сломается, хотя пауза была.
        compiled, _checkpointer = _build_compiled(settings, db_path=db_path, human_review=True)
    except MissingApiKeyError:
        print("PLUSVIBE_API_KEY не задан")
        return EXIT_CONFIG_ERROR

    graph_config = run_config(settings.MAX_REVISIONS, settings.MAX_TOOL_ITERATIONS, args.run_id)
    if not pending_review(compiled, graph_config):
        print(f"прогон {args.run_id} не стоит на паузе (состояние чекпоинтера не найдено)")
        return EXIT_CONFIG_ERROR

    submit_decision(compiled, graph_config, approved=approved, feedback=feedback)
    final_state = resume(compiled, graph_config)
    save_run(conn, final_state)

    paused = pending_review(compiled, graph_config)
    _print_outcome(
        json_output=bool(args.json),
        conn=conn,
        run_id=args.run_id,
        state=final_state,
        paused=paused,
        resume_hint=(
            f"пауза: прогон снова ждёт решения -> plusvibe resume {args.run_id} --approve"
        ),
    )
    if paused:
        return EXIT_PAUSED
    return _status_exit_code(str(final_state.get("status", "")))


# ---------------------------------------------------------------------------
# argparse
# ---------------------------------------------------------------------------


def _default_db() -> str:
    """Путь БД по умолчанию из настроек (читается при разборе аргументов)."""
    return str(config.get_settings().RUNS_DB_PATH)


def _build_parser() -> argparse.ArgumentParser:
    """Парсер аргументов: четыре подкоманды, у каждой ``--db`` и ``--json``."""
    parser = argparse.ArgumentParser(prog="plusvibe", description="PlusVibe: прогоны графа.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="запустить прогон")
    run_parser.add_argument("--task", required=True, help="текст задачи")
    run_parser.add_argument(
        "--human-review",
        dest="human_review",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="пауза на одобрение человека (по умолчанию — из настроек)",
    )
    run_parser.add_argument(
        "--thread-id", default=None, help="run_id/thread_id (uuid4 по умолчанию)"
    )
    run_parser.add_argument("--db", default=None, help="путь к SQLite (по умолчанию RUNS_DB_PATH)")
    run_parser.add_argument("--json", action="store_true", help="машиночитаемый вывод")

    list_parser = subparsers.add_parser("list", help="последние прогоны")
    list_parser.add_argument("--limit", type=int, default=20, help="сколько записей показать")
    list_parser.add_argument("--db", default=None, help="путь к SQLite (по умолчанию RUNS_DB_PATH)")
    list_parser.add_argument("--json", action="store_true", help="машиночитаемый вывод")

    show_parser = subparsers.add_parser("show", help="карточка прогона")
    show_parser.add_argument("run_id", help="идентификатор прогона")
    show_parser.add_argument("--db", default=None, help="путь к SQLite (по умолчанию RUNS_DB_PATH)")
    show_parser.add_argument("--json", action="store_true", help="машиночитаемый вывод")

    resume_parser = subparsers.add_parser("resume", help="продолжить прогон после паузы")
    resume_parser.add_argument("run_id", help="идентификатор прогона")
    decision = resume_parser.add_mutually_exclusive_group()
    decision.add_argument("--approve", action="store_true", help="одобрить план")
    decision.add_argument("--reject", action="store_true", help="отклонить план")
    resume_parser.add_argument("--feedback", default=None, help="правки человека (rework)")
    resume_parser.add_argument(
        "--db", default=None, help="путь к SQLite (по умолчанию RUNS_DB_PATH)"
    )
    resume_parser.add_argument("--json", action="store_true", help="машиночитаемый вывод")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа CLI: разбор аргументов -> подкоманда -> код возврата."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    # --db по умолчанию берётся из настроек: путь разрешается относительно
    # корня проекта (config._resolve_paths), поэтому cwd не важен.
    if getattr(args, "db", None) is None:
        args.db = _default_db()

    settings = config.get_settings()
    handlers = {
        "run": _cmd_run,
        "list": _cmd_list,
        "show": _cmd_show,
        "resume": _cmd_resume,
    }
    try:
        return handlers[str(args.command)](args, settings)
    finally:
        # Соединения (журнал + чекпоинтер в одном файле) закрываются здесь:
        # на Windows незакрытый дескриптор мешает удалить файл БД.
        _close_connections()


if __name__ == "__main__":  # pragma: no cover - запуск через python -m app
    sys.exit(main())
