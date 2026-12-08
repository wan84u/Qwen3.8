"""CLI проекта (ЭТАПЫ 7 и 8): ``plusvibe`` / ``python -m app``.

Шесть подкоманд: ``run``, ``list``, ``show``, ``resume``, ``prune``, ``doctor``.
Это ЕДИНСТВЕННОЕ место, читающее ``config.get_settings()``: граф-модули и
``app.storage`` настройки не импортируют (они получают их аргументами),
поэтому CLI и собирает всё воедино.

КОДЫ ВОЗВРАТА (зафиксированы тестами и README):
  0 — ``done``;
  1 — ``needs_manual_review``;
  2 — ``rejected``;
  3 — ошибка конфигурации/инфраструктуры ДО старта (нет ключа, прогон не в
      состоянии ``awaiting_review``, битая запись журнала, неверная
      комбинация флагов ``resume``, повторный ``run`` с занятым ``run_id``,
      неверный ``--keep`` у ``prune``);
  4 — пауза: прогон остановлен перед ``human_review_node`` и ждёт
      ``plusvibe resume <run_id> --approve``;
  5 — внутренняя ошибка ВЫПОЛНЕНИЯ: ``compiled.invoke`` бросил исключение
      (в т.ч. ``GraphRecursionError``); прогон помечается в журнале как
      ``needs_manual_review`` с текстом ошибки.

ТРИ ГРАНИЦЫ БЕЗ СЕТИ: ``run``/``resume`` не ловят ``KeyboardInterrupt`` и
``SystemExit`` (это не ошибки прогона), а ловят всё остальное (``Exception``)
и печатают ОДНУ строку без трейсбека — трейсбек в CLI выглядит как падение
инструмента, а не как результат прогона.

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
import re
import shutil
import sqlite3
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph

import config
from app.agents._text import content_to_text
from app.agents.llm import MissingApiKeyError, build_chat_model
from app.agents.manager import ManagerAgent
from app.agents.models import ModelsError, fetch_models, suggestions
from app.agents.worker import WorkerAgent
from app.graph.builder import build_graph, run_config
from app.graph.checkpointer import make_sqlite_checkpointer
from app.graph.resume import pending_review, resume, submit_decision
from app.sandbox.runner import make_runner
from app.state import RunState, initial_state
from app.storage import (
    RunRecord,
    connect,
    delete_run,
    find_run_ids,
    get_run,
    init_schema,
    list_old_run_ids,
    list_protected_run_ids,
    list_runs,
    mark_failed,
    save_run,
)
from app.tools.defaults import build_default_registry

__all__ = ["main"]

#: Коды возврата (см. docstring модуля).
EXIT_DONE = 0
EXIT_NEEDS_REVIEW = 1
EXIT_REJECTED = 2
EXIT_CONFIG_ERROR = 3
EXIT_PAUSED = 4
EXIT_INTERNAL_ERROR = 5

#: Статус, в котором прогон ждёт решения человека.
AWAITING_REVIEW = "awaiting_review"

#: Признаки того, что прокси ответил 404 (BASE_URL без нужного суффикса).
_NOT_FOUND_MARKERS = ("404", "NotFound")

_V1_HINT = "проверьте BASE_URL: возможно, нужен суффикс /v1"

#: Признаки того, что модель недоступна ключу/каталогу (5xx прокси или текст
#: провайдера). Живой факт: claude-sonnet-5.5 отвечал «502 - Не удалось
#: прочитать ответ модели» при рабочем deepseek-v4.1-flash-1017.
_UNAVAILABLE_MARKERS = ("502", "503", "Модель недоступна")

#: Подсказка при недоступной модели: список ID берётся не из головы, а из API.
_MODELS_HINT = "список доступных ID: python -m app models (GET /models)"

_ERRORS_HEAD = 5
_TASK_PREVIEW = 60
#: Текст ошибки «режим resume выбран неверно» (код 3, ничего не меняем).
_RESUME_MODE_ERROR = "resume требует РОВНО ОДИН режим: --approve, --reject или --feedback TEXT"

#: Валидный run_id (ЭТАП 10.1): run_id становится ИМЕНЕМ КАТАЛОГА внутри
#: WORK_DIR, поэтому: строчные буквы/цифры/`._-`, не длиннее 64, НЕ
#: оканчивается точкой. Что это защищает:
#: * ``..``/``/``/``\\``/абсолютные формы — не проходят (выход за WORK_DIR);
#: * ``:`` — NTFS alternate streams и коллизии Windows;
#: * заглавные и точка в конце — коллизии/регистронезависимость Windows;
#: * длина > 64 — РАЗУМНАЯ ДЛИНА ПУТИ на Windows: WORK_DIR плюс 64 символа
#:   укладываются в MAX_PATH (260) без длинных префиксов; про «резервные
#:   имена» длина НИЧЕГО не говорит — они запрещены отдельно, см. ниже.
_RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

#: Зарезервированные имена устройств Windows (ЭТАП 10.2): каталог с таким
#: именем создать нельзя — ФС отказывает или отдаёт ЧУЖОЕ устройство.
#: Проверяется часть ДО первой точки в нижнем регистре: ``nul.txt`` тоже
#: зарезервировано. Отказываем явно, не полагаясь на OSError от mkdir.
_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{n}" for n in range(1, 10)}
    | {f"lpt{n}" for n in range(1, 10)}
)


def _run_id_is_valid(run_id: str) -> bool:
    """run_id как имя каталога: regex, без хвостовой точки, не устройство Windows."""
    if not _RUN_ID_RE.fullmatch(run_id) or run_id.endswith("."):
        return False
    return run_id.split(".", 1)[0] not in _RESERVED_NAMES


def _run_dir(settings: config.Settings, run_id: str) -> Path:
    """Каталог прогона: WORK_DIR/<run_id> (ЭТАП 10.1, решение (б))."""
    return settings.WORK_DIR / run_id


def _discard_run_dir(run_dir: Path, work_root: Path) -> None:
    """Убрать каталог прогона, созданный ЭТИМ запуском (ЭТАП 10.2).

    Вызывается только при отказе ДО ``save_run``: записи в журнале ещё нет,
    прогона не существует, и оставленный каталог — мусор, из-за которого
    повторный ``run`` с тем же ``--thread-id`` упрётся в «каталог уже
    существует».

    Удаляется ИМЕННО ``run_dir`` (не родители) и только внутри ``work_root``;
    OSError подавляется: уборка НЕ должна подменять исходную ошибку. После
    записи в журнал каталог НЕ удаляется — его уберёт prune.
    """
    try:
        if not run_dir.is_dir():
            return
        if not run_dir.resolve().is_relative_to(work_root.resolve()):
            return
        shutil.rmtree(run_dir, ignore_errors=True)
    except OSError:  # pragma: no cover - экзотическая ФС
        pass


def _remove_run_dir(run_dir: Path) -> None:
    """Удалить каталог прогона в ``prune``, НЕ МОЛЧА при сбое (ЭТАП 10.2).

    Раньше стояло ``rmtree(..., ignore_errors=True)``: ошибка ФС (занятый
    файл, права) проглатывалась и человек видел «удалено прогонов: N»,
    хотя каталог оставался. Теперь ошибки собираются, и если каталог
    всё ещё существует — в STDERR печатается причина и совет удалить вручную.

    ``prune`` при этом НЕ падает (код возврата не меняется), а stdout
    остаётся чистым: при ``--json`` его парсят машиной, предупреждения
    туда попасть не должны.

    Коллбек выбирается по версии: ``onexc`` появился в Python 3.12, а проект
    заявляет ``requires-python >= 3.11`` — на 3.11 используется ``onerror``
    (сигнатура с ``exc_info``).
    """
    errors: list[str] = []

    def _record(path: str, exc: BaseException) -> None:
        errors.append(f"{path}: {exc}")

    if sys.version_info >= (3, 12):
        shutil.rmtree(run_dir, onexc=lambda _f, path, exc: _record(path, exc))
    else:  # pragma: no cover - проверено на 3.12, ветка для 3.11
        shutil.rmtree(
            run_dir,
            onerror=lambda _f, path, exc_info: _record(path, exc_info[1]),
        )
    if run_dir.exists():
        reason = "; ".join(errors) if errors else "каталог не пуст или занят"
        print(
            f"каталог {run_dir} не удалён: {reason}; удалите вручную",
            file=sys.stderr,
        )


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
    settings: config.Settings,
    *,
    db_path: Path,
    human_review: bool,
    work_dir: Path,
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

    ``work_dir`` (ЭТАП 10.1, с 10.2 — ОБЯЗАТЕЛЬНЫЙ): рабочая директория
    ПРЕДУСТАНОВЛЕННОГО прогона (WORK_DIR/<run_id>). Значения по умолчанию
    НЕТ и отката на ``settings.WORK_DIR`` НЕТ: прогон без своего каталога
    нарушил бы изоляцию (решение (б) — этап 10.1).
    """
    manager = ManagerAgent(
        build_chat_model(settings, "manager"), mode=settings.STRUCTURED_OUTPUT_MODE
    )
    registry = build_default_registry(work_dir)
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
        work_dir=work_dir,
        human_review_enabled=human_review,
        final_manager_review=settings.FINAL_MANAGER_REVIEW,
        max_revisions=settings.MAX_REVISIONS,
        max_tool_iterations=settings.MAX_TOOL_ITERATIONS,
        # build_graph ждёт int: SANDBOX_TIMEOUT_SECONDS — float (см. HANDOFF,
        # конвертация на уровне вызывающего кода).
        sandbox_timeout_seconds=int(settings.SANDBOX_TIMEOUT_SECONDS),
        checkpointer=checkpointer,
        sandbox_enabled=settings.SANDBOX_ENABLED,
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


def _report_invoke_failure(
    conn: sqlite3.Connection, run_id: str, task: str, exc: BaseException
) -> int:
    """Упавший ``invoke``: ОДНА строка без трейсбека + запись в журнале.

    Трейсбек печатать НЕЛЬЗЯ: он выглядит как падение инструмента, а не как
    результат прогона, и не попадает в журнал (человек читает ``show``).
    Если записи ещё нет (упало раньше первого ``save_run``) — создаём
    минимальную: ``needs_manual_review`` + текст ошибки в ``errors``.
    """
    message = f"{type(exc).__name__}: {exc}"
    print(f"ошибка выполнения прогона {run_id}: {message}")
    if get_run(conn, run_id) is None:
        minimal = initial_state(task, human_review_enabled=False, run_id=run_id)
        minimal["status"] = "needs_manual_review"
        minimal["errors"] = [message]
        save_run(conn, minimal)
    else:
        mark_failed(conn, run_id, message)
    return EXIT_INTERNAL_ERROR


def _cmd_run(args: argparse.Namespace, settings: config.Settings) -> int:
    db_path = Path(args.db)
    human_review = settings.HUMAN_REVIEW_ENABLED if args.human_review is None else args.human_review
    # ЭТАП 10.1: флаг НЕ задан (None) -> uuid4; ПУСТАЯ строка НЕ подменяется
    # сгенерированным идентификатором (раньше ``or`` её проглатывал) — она
    # обязана уйти в валидацию и дать код 3, а не тихий чужой run_id.
    thread_id = args.thread_id if args.thread_id is not None else uuid.uuid4().hex
    # ЭТАП 10.1 (валидация run_id, ДО создания каталога и записи в журнал):
    # run_id станет именем каталога внутри WORK_DIR — недопустимый формат
    # может вывести каталог за WORK_DIR или дать коллизии Windows.
    # Сгенерированный uuid4.hex тоже проходит проверку (см. тест).
    if not _run_id_is_valid(thread_id):
        print(
            f"недопустимый --thread-id {thread_id!r}: допустимы строчные латинские "
            "буквы, цифры, '.', '_', '-' (1..64 символа, начинается с буквы/цифры, "
            "не оканчивается точкой) — run_id становится именем каталога внутри WORK_DIR"
        )
        return EXIT_CONFIG_ERROR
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

    # ЭТАП 10.1 (решение (б)): рабочий каталог прогона = WORK_DIR/<run_id>.
    # Создаётся ЯВНО до сборки графа; ошибка создания -> код 3, запись в
    # журнал НЕ создаётся.
    run_work_dir = _run_dir(settings, thread_id)
    try:
        run_work_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        print(
            f"каталог прогона уже существует: {run_work_dir} "
            "(остаток прерванного прогона: удалите его вручную "
            "или возьмите другой --thread-id)"
        )
        return EXIT_CONFIG_ERROR
    except OSError as exc:
        print(f"не удалось создать рабочий каталог {run_work_dir}: {exc}")
        return EXIT_CONFIG_ERROR

    try:
        compiled, _checkpointer = _build_compiled(
            settings, db_path=db_path, human_review=human_review, work_dir=run_work_dir
        )
        conn = _open_db(db_path)
        # initial_state принимает run_id -> --thread-id и ключ журнала
        # совпадают (run_id он же thread_id чекпоинтера; так же устроен RunState).
        state = initial_state(args.task, human_review_enabled=human_review, run_id=thread_id)
        save_run(conn, state)
    except MissingApiKeyError:
        # Pre-flight: ключа нет -> в сеть не идём вовсе. Docker заранее НЕ
        # проверяем: без ключа прогон не начнётся, а лишняя проверка среды
        # только запутала бы диагностику. Каталог убираем: прогона НЕТ.
        _discard_run_dir(run_work_dir, settings.WORK_DIR)
        print("PLUSVIBE_API_KEY не задан")
        return EXIT_CONFIG_ERROR
    except BaseException:
        # ЛЮБОЙ сбой ДО save_run (сборка графа, открытие БД): каталог создали
        # МЫ, записи в журнале нет -> убираем за собой и пробрасываем ошибку
        # дальше (прежнее поведение для неожиданных исключений сохранено).
        _discard_run_dir(run_work_dir, settings.WORK_DIR)
        raise

    graph_config = run_config(
        settings.MAX_REVISIONS, settings.MAX_TOOL_ITERATIONS, str(state["run_id"])
    )
    try:
        final_state = cast(RunState, compiled.invoke(state, graph_config))
    except Exception as exc:  # noqa: BLE001 - CLI: любая ошибка выполнения = код 5
        # В т.ч. GraphRecursionError: без этой ветки прогон оставался бы в
        # журнале в статусе planning и выглядел бы «живым».
        return _report_invoke_failure(conn, str(state["run_id"]), args.task, exc)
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


def _lookup_run(conn: sqlite3.Connection, raw: str) -> tuple[RunRecord | None, list[str]]:
    """Запись журнала по ПОЛНОМУ ``run_id`` или по УНИКАЛЬНОМУ префиксу.

    ``list`` печатает ``run_id[:8]`` (полный 32-символьный хеш делает строку
    таблицы нечитаемой), и человек копирует в ``show``/``resume`` именно
    префикс — раньше такой вызов отвечал «прогон не найден» при том, что
    ``list`` его показывал.

    Возвращает ``(record, candidates)``:
    * найдено (точное совпадение ВСЕГДА приоритетнее префиксов) ->
      ``(record, [resolved_run_id])``;
    * префикс неоднозначен -> ``(None, [кандидаты])`` — решает вызывающий;
    * ничего не найдено -> ``(None, [])``.
    """
    record = get_run(conn, raw)
    if record is not None:
        return record, [raw]
    matches = find_run_ids(conn, raw)
    if len(matches) == 1:
        return get_run(conn, matches[0]), matches
    return None, matches


def _report_unresolved(raw: str, candidates: list[str]) -> None:
    """Строка для человека: «не найден» либо список неоднозначных кандидатов."""
    if len(candidates) > 1:
        print(f"префикс {raw} неоднозначен, подходит прогонов: {len(candidates)}")
        for run_id in candidates:
            print(f"  {run_id}")
        return
    print(f"прогон {raw} не найден")


def _cmd_show(args: argparse.Namespace, _settings: config.Settings) -> int:
    conn = _open_db(Path(args.db))
    record, candidates = _lookup_run(conn, args.run_id)
    if record is None:
        _report_unresolved(args.run_id, candidates)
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
    record, candidates = _lookup_run(conn, args.run_id)
    if record is None:
        _report_unresolved(args.run_id, candidates)
        return EXIT_CONFIG_ERROR
    # Дальше всё идёт по ПОЛНОМУ run_id: префикс был только вводом человека.
    run_id = record.run_id
    # ЭТАП 10.2: run_id из ЗАПИСИ ЖУРНАЛА тоже проверяется — испорченная
    # запись (ручная правка БД, старый прогон) не должна стать именем
    # каталога, по которому мы ходим по ФС. Без fallback: только отказ.
    if not _run_id_is_valid(run_id):
        print(
            f"недопустимый run_id в журнале: {run_id!r} "
            "(ожидается формат: строчные латинские буквы, цифры, '.', '_', '-'; "
            "1..64 символа, не оканчивается точкой, не имя устройства Windows)"
        )
        return EXIT_CONFIG_ERROR
    if record.status != AWAITING_REVIEW:
        print(
            f"прогон {run_id} не ждёт решения: status={record.status} "
            f"(resume возможен только для {AWAITING_REVIEW})"
        )
        return EXIT_CONFIG_ERROR

    # ЭТАП 10.1: рабочий каталог восстанавливается из run_id прогона
    # (НЕ из текущего ввода), НЕ очищается: артефакты, записанные до паузы,
    # остаются на месте. Старый прогон без каталога (создан до этапа 10)
    # -> явная ошибка код 3, БЕЗ fallback на корень WORK_DIR.
    run_work_dir = _run_dir(settings, run_id)
    if not run_work_dir.is_dir():
        print(
            f"каталог прогона отсутствует: {run_work_dir} "
            "(прогон создан до этапа 10: перезапустите задачу новым прогоном run)"
        )
        return EXIT_CONFIG_ERROR

    try:
        # ВСЕГДА human_review_enabled=True: иначе interrupt_before не встанет,
        # snapshot.next окажется пустым, и submit_decision упадёт на «прогон не
        # ждёт решения» — продолжение сломается, хотя пауза была.
        compiled, _checkpointer = _build_compiled(
            settings, db_path=db_path, human_review=True, work_dir=run_work_dir
        )
    except MissingApiKeyError:
        print("PLUSVIBE_API_KEY не задан")
        return EXIT_CONFIG_ERROR

    graph_config = run_config(settings.MAX_REVISIONS, settings.MAX_TOOL_ITERATIONS, run_id)
    if not pending_review(compiled, graph_config):
        print(f"прогон {run_id} не стоит на паузе (состояние чекпоинтера не найдено)")
        return EXIT_CONFIG_ERROR

    submit_decision(compiled, graph_config, approved=approved, feedback=feedback)
    try:
        final_state = resume(compiled, graph_config)
    except Exception as exc:  # noqa: BLE001 - CLI: любая ошибка выполнения = код 5
        task = record.task_description
        return _report_invoke_failure(conn, run_id, task, exc)
    save_run(conn, final_state)

    paused = pending_review(compiled, graph_config)
    _print_outcome(
        json_output=bool(args.json),
        conn=conn,
        run_id=run_id,
        state=final_state,
        paused=paused,
        resume_hint=(f"пауза: прогон снова ждёт решения -> plusvibe resume {run_id} --approve"),
    )
    if paused:
        return EXIT_PAUSED
    return _status_exit_code(str(final_state.get("status", "")))


# ---------------------------------------------------------------------------
# prune
# ---------------------------------------------------------------------------


def _cmd_prune(args: argparse.Namespace, _settings: config.Settings) -> int:
    if args.keep < 1:
        print("--keep должен быть >= 1 (сколько свежих прогонов оставить)")
        return EXIT_CONFIG_ERROR
    conn = _open_db(Path(args.db))
    old = list_old_run_ids(conn, args.keep)
    protected = list_protected_run_ids(conn, args.keep)
    # ``threads`` — сколько прогонов реально обработано (один thread_id на
    # прогон). В JSON поля НЕТ: оно ТОЖДЕСТВЕННО ``runs`` (threads нарастает
    # ровно один раз на каждый run_id), а такое поле только вводит в
    # заблуждение — его легко прочитать как число строк чекпоинтера.
    threads = 0
    work_root = _settings.WORK_DIR
    if not args.dry_run and old:
        saver = make_sqlite_checkpointer(conn)
        for run_id in old:
            # delete_thread КОММИТИТ САМ (SqliteSaver.cursor(transaction=True)
            # -> conn.commit() в finally), поэтому общей транзакции на все
            # прогоны нет; порядок «чекпоинты, затем журнал» гарантирует
            # отсутствие сирот лишь до момента удаления строки журнала.
            saver.delete_thread(run_id)
            threads += 1
            delete_run(conn, run_id)
            conn.commit()
            # ЭТАП 10.1: каталог прогона WORK_DIR/<run_id> удаляется ПОСЛЕ
            # успешного удаления чекпоинтов и записи журнала. Идемпотентно
            # (нет каталога — не ошибка); run_id валидируется по тому же
            # regex, что и при run: защита от испорченной записи журнала
            # (нельзя rm -rf по произвольному имени).
            if not _run_id_is_valid(run_id):
                continue
            run_dir = _run_dir(_settings, run_id)
            try:
                if run_dir.is_dir() and run_dir.resolve().is_relative_to(work_root.resolve()):
                    _remove_run_dir(run_dir)
            except OSError:
                # Удаление каталога не влияет на корректность журнала; при
                # сбое ФС каталог остаётся на ручную уборку (не роняем prune).
                pass
    if args.json:
        _print_json(
            {
                "dry_run": bool(args.dry_run),
                "runs": len(old),
                "protected": protected,
            }
        )
    else:
        if args.dry_run:
            print(f"прогонов к удалению: {len(old)}")
        else:
            print(f"удалено прогонов: {len(old)}, чекпоинтов-тредов: {threads}")
        for run_id in old:
            print(f"  {run_id}")
        if protected:
            print(f"пропущено (status={AWAITING_REVIEW}, человек ещё не решил): {len(protected)}")
            for run_id in protected:
                print(f"  {run_id}")
    return EXIT_DONE


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------

#: Минимальный prompt живой проверки: одна команда, один короткий ответ.
_DOCTOR_PROMPT = "reply with the single word: ok"
#: Потолок ответа доктора. Через bind: сам build_chat_model max_tokens не задаёт
#: (и llm.py менять нельзя — hotfix только читает). ДОЛЖЕН быть заметно больше
#: 16: reasoning-модели тратят бюджет на reasoning_content, при малом лимите
#: content пустой и finish_reason='length' — нельзя отличить от «модель не отвечает»
#: (факт живой проверки, HANDOFF «Живая проверка API (факт)»).
_DOCTOR_MAX_TOKENS = 256

#: Точная причина пустого content (собирается в _probe_model).
_EMPTY_CONTENT_HINT = "увеличьте max_tokens или смените модель"


@dataclass(frozen=True)
class _ProbeResult:
    """Итог живого мини-вызова одной модели (БЕЗ сырых секретов).

    ``ok`` — ответ получен И content непустой после strip. ``error_text`` —
    строка для человека (тип исключения или точная причина пустого content);
    значение ключа API сюда не попадает никогда.
    """

    ok: bool
    content: str = ""
    finish_reason: str = ""
    has_reasoning: bool = False
    error_text: str = ""

    @property
    def detail(self) -> str:
        """Однострочный вывод для человека (успех или точная причина FAIL)."""
        if self.ok:
            return f"{self.content[:_TASK_PREVIEW]!r} (finish={self.finish_reason})"
        return self.error_text


def _probe_model(settings: config.Settings, role: str) -> _ProbeResult:
    """Живой мини-вызов одной модели: полный результат с полями.

    УСПЕХ — только «ответ получен И content непустой». Ответ получен, но
    content пуст (reasoning съел бюджет при малом max_tokens) — это FAIL
    с ТОЧНОЙ причиной (finish_reason, был ли reasoning) и подсказкой, а
    не «модель не отвечает».
    """
    try:
        model = build_chat_model(settings, role)  # type: ignore[arg-type]
        reply = model.bind(max_tokens=_DOCTOR_MAX_TOKENS).invoke(_DOCTOR_PROMPT)
    except MissingApiKeyError:
        return _ProbeResult(ok=False, error_text="PLUSVIBE_API_KEY не задан")
    except Exception as exc:  # noqa: BLE001 - doctor: любой сбой = FAIL строкой
        return _ProbeResult(ok=False, error_text=f"{type(exc).__name__}: {exc}")

    content = content_to_text(getattr(reply, "content", "")).strip()
    if content:
        kwargs = getattr(reply, "response_metadata", {}) or {}
        return _ProbeResult(
            ok=True,
            content=content[:_TASK_PREVIEW],
            finish_reason=str(kwargs.get("finish_reason") or ""),
            has_reasoning=bool(getattr(reply, "additional_kwargs", {}).get("reasoning_content")),
        )
    # Пустой content: отделяем «reasoning съел бюджет» от «модель не отвечает».
    kwargs = getattr(reply, "response_metadata", {}) or {}
    finish = str(kwargs.get("finish_reason") or "")
    has_reasoning = bool(getattr(reply, "additional_kwargs", {}).get("reasoning_content"))
    return _ProbeResult(
        ok=False,
        content="",
        finish_reason=finish,
        has_reasoning=has_reasoning,
        error_text=(
            f"пустой content, finish={finish or '?'}, reasoning={'да' if has_reasoning else 'нет'}"
            f" — {_EMPTY_CONTENT_HINT}"
        ),
    )


def _probe_role(
    settings: config.Settings, role: str, results: dict[str, dict[str, Any]]
) -> _ProbeResult:
    """Живой вызов одной роли + запись результата для ``--json``."""
    probe = _probe_model(settings, role)
    results[role] = {
        "ok": probe.ok,
        "content": probe.content,
        "finish_reason": probe.finish_reason,
        "reasoning": probe.has_reasoning,
        "detail": probe.detail,
    }
    return probe


def _print_probe_line(role: str, probe: _ProbeResult) -> None:
    """Строка результата + подсказка ПРИЧИНЫ: 404 -> /v1, 502 -> список ID.

    502/«Модель недоступна» — это не наш код и не ключ: чаще всего такого ID
    нет в каталоге у ключа. Точный перечень доступных ID отдаёт GET /models.
    """
    print(f"{role}: {'OK' if probe.ok else 'FAIL'} -> {probe.detail}")
    if probe.ok:
        return
    if any(marker in probe.error_text for marker in _NOT_FOUND_MARKERS):
        print(_V1_HINT)
    elif any(marker in probe.error_text for marker in _UNAVAILABLE_MARKERS):
        print(_MODELS_HINT)


def _cmd_doctor(args: argparse.Namespace, settings: config.Settings) -> int:
    """Проверка окружения: ключ, BASE_URL, модели и живой мини-вызов ОБЕИХ.

    Ключ НЕ печатается никогда — только «задан/не задан». Живой вызов делается
    напрямую через ``build_chat_model`` (без графа и песочницы): doctor ценен
    именно тем, что отделяет прокси/ключ от логики графа.
    """
    key_set = bool(settings.PLUSVIBE_API_KEY.get_secret_value())
    # --json отдаёт ТОЛЬКО JSON (машиночитаемый вывод не должен мешаться с
    # человеческими строками) — поэтому все print ниже под условием.
    if not args.json:
        print(f"BASE_URL: {settings.BASE_URL}")
        print(f"MANAGER_MODEL: {settings.MANAGER_MODEL}")
        print(f"WORKER_MODEL: {settings.WORKER_MODEL}")
        print(f"PLUSVIBE_API_KEY: {'задан' if key_set else 'НЕ задан'}")
    if not key_set:
        if args.json:
            _print_json(
                {
                    "base_url": settings.BASE_URL,
                    "api_key_set": False,
                    "models": {},
                }
            )
        else:
            print("FAIL: задайте PLUSVIBE_API_KEY в окружении или в .env")
        return EXIT_CONFIG_ERROR

    results: dict[str, dict[str, Any]] = {}
    ok_all = True
    for role in ("manager", "worker"):
        probe = _probe_role(settings, role, results)
        if not args.json:
            _print_probe_line(role, probe)
        if not probe.ok:
            ok_all = False

    if args.json:
        _print_json({"base_url": settings.BASE_URL, "api_key_set": True, "models": results})
    if not ok_all:
        return EXIT_INTERNAL_ERROR
    if not args.json:
        print("все проверки пройдены")
    return EXIT_DONE


# -------------------
# models
# ------------


def _role_line(role: str, model_id: str, listing_models: tuple[str, ...]) -> str:
    """Строка сверки одного ID настроек со списком (плюс похожие варианты)."""
    name = role.upper() + "_MODEL"
    if model_id in listing_models:
        return f"{name} {model_id}: найден в списке"
    similar = suggestions(model_id, listing_models)
    hint = ", ".join(similar) if similar else "нет похожих"
    return f"{name} {model_id}: НЕ НАЙДЕН в списке (похожие: {hint})"


def _cmd_models(args: argparse.Namespace, settings: config.Settings) -> int:
    """Список моделей, РЕАЛЬНО доступных ключу: ``GET {BASE_URL}/models``.

    ЗАЧЕМ: 502/404 на конкретном ID ничего не говорят о том, какие ID у ключа
    есть (доки провайдера: полный перечень отдаёт ``GET /v1/models``). Печатаем
    ID, сверяем с ``MANAGER_MODEL``/``WORKER_MODEL``, а для ненайденного ID
    даём похожие варианты — вместо перебора имён наугад.

    Коды: 0 — запрос удался И оба ID из настроек в списке; 3 — нет ключа ИЛИ
    ID из настроек нет в списке (это и есть проверка «настройки = реальность»);
    5 — запрос не удался (сеть/HTTP/формат).
    """
    key = settings.PLUSVIBE_API_KEY.get_secret_value()
    if not key:
        print("PLUSVIBE_API_KEY не задан")
        return EXIT_CONFIG_ERROR
    try:
        listing = fetch_models(
            base_url=settings.BASE_URL,
            api_key=key,
            manager=settings.MANAGER_MODEL,
            worker=settings.WORKER_MODEL,
            timeout=settings.REQUEST_TIMEOUT_SECONDS,
        )
    except ModelsError as exc:
        if args.json:
            _print_json({"ok": False, "error": str(exc)})
        else:
            print(f"FAIL: {exc}")
            if any(marker in str(exc) for marker in _NOT_FOUND_MARKERS):
                print(_V1_HINT)
        return EXIT_INTERNAL_ERROR

    needle = (args.grep or "").strip().lower()
    shown = tuple(m for m in listing.models if not needle or needle in m.lower())
    missing = listing.missing
    if args.json:
        payload = listing.to_json()
        payload["grep"] = needle or None
        payload["shown"] = list(shown)
        payload["ok"] = not missing
        _print_json(payload)
        return EXIT_CONFIG_ERROR if missing else EXIT_DONE

    print(f"GET {listing.url}: моделей {len(listing.models)}")
    if needle:
        print(f"подстрока {args.grep!r}: подходит {len(shown)}")
    for model_id in shown:
        print(f"  {model_id}")
    print(_role_line("manager", listing.manager, listing.models))
    print(_role_line("worker", listing.worker, listing.models))
    if missing:
        print(
            "FAIL: ID из настроек нет в списке — отредактируйте .env "
            "(MANAGER_MODEL/WORKER_MODEL) по выводу выше"
        )
        return EXIT_CONFIG_ERROR
    print("оба ID из настроек есть в списке")
    return EXIT_DONE


# ---------------------------------------------------------------------------
# argparse
# ---------------------------------------------------------------------------


def _default_db() -> str:
    """Путь БД по умолчанию из настроек (читается при разборе аргументов)."""
    return str(config.get_settings().RUNS_DB_PATH)


def _build_parser() -> argparse.ArgumentParser:
    """Парсер аргументов: шесть подкоманд (db/json — где они осмысленны)."""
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

    prune_parser = subparsers.add_parser("prune", help="удалить старые прогоны и их чекпоинты")
    prune_parser.add_argument(
        "--keep", type=int, required=True, help="сколько самых свежих прогонов оставить (>= 1)"
    )
    prune_parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="только показать, что было бы удалено",
    )
    prune_parser.add_argument(
        "--db", default=None, help="путь к SQLite (по умолчанию RUNS_DB_PATH)"
    )
    prune_parser.add_argument("--json", action="store_true", help="машиночитаемый вывод")

    doctor_parser = subparsers.add_parser(
        "doctor", help="проверка окружения и живого доступа к API"
    )
    doctor_parser.add_argument("--json", action="store_true", help="машиночитаемый вывод")

    models_parser = subparsers.add_parser(
        "models", help="список моделей, доступных ключу (GET /models)"
    )
    models_parser.add_argument(
        "--grep", default=None, help="показать только ID, содержащие подстроку"
    )
    models_parser.add_argument("--json", action="store_true", help="машиночитаемый вывод")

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
        "prune": _cmd_prune,
        "doctor": _cmd_doctor,
        "models": _cmd_models,
    }
    try:
        return handlers[str(args.command)](args, settings)
    finally:
        # Соединения (журнал + чекпоинтер в одном файле) закрываются здесь:
        # на Windows незакрытый дескриптор мешает удалить файл БД.
        _close_connections()


if __name__ == "__main__":  # pragma: no cover - запуск через python -m app
    sys.exit(main())
