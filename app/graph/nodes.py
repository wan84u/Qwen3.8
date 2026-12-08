"""Узлы графа (ЭТАП 4B-1): тонкие обёртки над агентами/инструментами/проверками.

Узел — функция ``RunState -> dict`` с ЧАСТИЧНЫМ обновлением (только изменённые
ключи). Узлы с зависимостями — фабрики ``make_*(...)``; зависимости и значения
настроек передаются АРГУМЕНТАМИ (``nodes.py`` НЕ импортирует ``config``), лимиты
``max_*`` — тоже аргументы (в ``build_graph`` их свяжет ``functools.partial``,
этап 4B-2).

Бюджет: узлы возвращают в ``budget`` только ДЕЛЬТУ (``BudgetCounters``);
редьюсер ``add_budget`` суммирует. ``errors`` — replace (ошибки ТЕКУЩЕЙ
попытки), ``warnings``/``artifacts``/``tool_messages``/``test_results`` —
operator.add (копятся), ``messages`` — add_messages (узел возвращает ТОЛЬКО
новые сообщения, не всю историю).

Санитизация данных промптов: узлы передают сырые данные в агентов, а
``sanitize_data`` применяется ВНУТРИ агентов (``create_plan``,
``build_execute_messages``, ``build_rework_messages``, ``final_review``) —
единая точка, не дублируем и не обходим.

Разрешённые импорты: ``app.agents``, ``app.tools``, ``app.policy``,
``app.sandbox.protocol``, ``app.state``, ``app.graph.routes/static_check``,
``langchain_core``. ``config`` и ``app.storage`` НЕ импортируются.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal, Protocol

from langchain_core.messages import AIMessage, BaseMessage, RemoveMessage, ToolMessage
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from app.agents._text import truncate_text
from app.agents.manager import ManagerAgent, ReviewInput
from app.agents.worker import (
    WorkerAgent,
    WorkerCallError,
    has_blocked_lookalike,
    parse_worker_reply,
)
from app.graph.routes import tool_cap_reached
from app.graph.static_check import check_scripts, unique_artifact_paths
from app.policy.risk import decide
from app.sandbox.protocol import SandboxRunner, SandboxUnavailableError
from app.state import (
    Artifact,
    ArtifactAction,
    BudgetCounters,
    CheckKind,
    CheckResult,
    CriticalActionType,
    RunState,
    ToolLogEntry,
    check_relative_path,
    latest_attempt,
    start_revision,
)
from app.tools.fs import WriteFileTool
from app.tools.registry import ToolRegistry, ToolSpec

__all__ = [
    "TOOL_OUTPUT_LIMIT",
    "TOOL_OUTPUT_TRUNCATION_MARKER",
    "STDERR_TAIL_LIMIT",
    "MANAGER_ERROR_LIMIT",
    "NO_PYTHON_SCRIPT_ERROR",
    "TOOL_CAP_WARNING",
    "NodeFn",
    "human_review",
    "make_finalize_node",
    "make_manager_plan_node",
    "make_sandbox_node",
    "make_static_check_node",
    "make_tools_node",
    "make_worker_node",
    "reject",
    "rework",
]

#: Обрезка вывода инструмента (символы) + маркер.
TOOL_OUTPUT_LIMIT = 8000
TOOL_OUTPUT_TRUNCATION_MARKER = "[truncated]"
#: Хвост stderr в ошибке песочницы (символы).
STDERR_TAIL_LIMIT = 2000
#: Предел текста ошибки менеджера в ``errors`` (без сырых данных).
MANAGER_ERROR_LIMIT = 500

#: Ошибка узла static_check: не произведено ни одного .py (правило УЗЛА).
NO_PYTHON_SCRIPT_ERROR = "no Python script was produced"
#: Запись в warnings при принудительном переходе по tool-cap.
TOOL_CAP_WARNING = "tool iteration cap reached; forced static check"
#: Песочница выключена (SANDBOX_ENABLED=false): скрипт НЕ запускался.
SANDBOX_DISABLED_WARNING = "sandbox disabled: script was not executed"
#: final_review выключен (FINAL_MANAGER_REVIEW=false): вердикта нет.
NO_FINAL_REVIEW_WARNING = "final review disabled: no verdict recorded"

#: Обновление состояния, которое возвращает узел (частичное).
NodeUpdate = dict[str, Any]


class NodeFn(Protocol):
    """Функция-узел графа: ``RunState -> частичное обновление``.

    Именно Protocol, а не ``Callable[[RunState], dict[str, Any]]``: mypy strict
    в langgraph 1.2.20 НЕ принимает Callable в add_node — ожидается named-
    callable (_Node/…). Protocol совместим со всеми вариантами перегрузки
    (проверено mypy на минимальном примере).
    """

    def __call__(self, state: RunState) -> NodeUpdate: ...


# ---------------------------------------------------------------------------
# Хелперы
# ---------------------------------------------------------------------------


def _is_python(path: str) -> bool:
    """Регистронезависимая проверка расширения .py."""
    return path.lower().endswith(".py")


def _first_python(paths: list[str]) -> str | None:
    """Первый .py из списка (порядок сохраняется); None — нет .py."""
    for path in paths:
        if _is_python(path):
            return path
    return None


def _expected_artifacts(state: RunState) -> list[str]:
    """expected_artifacts плана (пусто, если плана нет)."""
    plan = state.get("manager_plan")
    return list(plan.expected_artifacts) if plan is not None else []


def _truncate_tool_output(text: str) -> str:
    """Обрезка вывода инструмента до TOOL_OUTPUT_LIMIT с маркером."""
    if len(text) <= TOOL_OUTPUT_LIMIT:
        return text
    head = TOOL_OUTPUT_LIMIT - len(TOOL_OUTPUT_TRUNCATION_MARKER)
    return text[:head] + TOOL_OUTPUT_TRUNCATION_MARKER


def _refusal(tool_call_id: str, name: str | None, reason: str) -> ToolMessage:
    """ToolMessage-отказ (инструмент не вызывался)."""
    return ToolMessage(
        content=f"tool call refused: {reason}",
        tool_call_id=tool_call_id,
        name=name,
        status="error",
    )


def _tool_error(tool_call_id: str, name: str | None, reason: str) -> ToolMessage:
    """ToolMessage с ошибкой исполнения (узел не падает)."""
    return ToolMessage(
        content=f"tool call failed: {reason}",
        tool_call_id=tool_call_id,
        name=name,
        status="error",
    )


def _write_target_exists(spec: ToolSpec, args: dict[str, Any]) -> bool:
    """Существовал ли файл ДО вызова write-инструмента (created/modified)."""
    tool = spec.tool
    if not isinstance(tool, WriteFileTool):
        return False
    path = args.get("path")
    if not isinstance(path, str):
        return False
    try:
        check_relative_path("write_file.path", path)
    except ValueError:
        return False
    try:
        return (tool.work_dir / path).is_file()
    except OSError:  # pragma: no cover - экзотическая ФС
        return False


def _bytes_from_write_result(result: str) -> int | None:
    """Размер файла из JSON-ответа WriteFileTool ({"path": ..., "bytes": n})."""
    value = _write_result_field(result, "bytes", int)
    return value if isinstance(value, int) else None


def _sha256_from_write_result(result: str) -> str | None:
    """sha256 из JSON-ответа WriteFileTool (этап 10.1); None — поле отсутствует."""
    value = _write_result_field(result, "sha256", str)
    return value if isinstance(value, str) else None


def _write_result_field(result: str, key: str, expected: type[int] | type[str]) -> int | str | None:
    """Поле из JSON-ответа инструмента; None — ответ не JSON / поле не того типа."""
    try:
        data = json.loads(result)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get(key)
    if expected is int and isinstance(value, int) and value >= 0:
        return value
    if expected is str and isinstance(value, str) and value:
        return value
    return None


def _actual_sha256(work_dir: Path, path: str) -> str | None:
    """Фактический sha256 файла в рабочей директории прогона (этап 10.1).

    Путь проверяется тем же механизмом, что и инструменты
    (``check_relative_path`` + resolve-страховка); symlink/выход за каталог —
    None (проверка невозможна, вызывающий решает, что с этим делать).
    """
    try:
        check_relative_path("artifact.hash", path)
    except ValueError:
        return None
    try:
        target = (work_dir / path).resolve()
    except OSError:  # pragma: no cover - экзотическая ФС
        return None
    try:
        if not target.is_relative_to(work_dir.resolve()) or not target.is_file():
            return None
        return hashlib.sha256(target.read_bytes()).hexdigest()
    except OSError:
        return None


def _artifact_for_write(
    spec: ToolSpec,
    args: dict[str, Any],
    result: str,
    *,
    existed: bool,
    known_paths: set[str],
) -> Artifact | None:
    """Artifact за УСПЕШНУЮ запись файла; path — как его принял инструмент.

    Этап 10.1: sha256 приходит от WriteFileTool (хеш снимка содержимого в
    момент записи). Если инструмент его не отдал — None + НЕ МОЛЧАТЬ:
    вызывающий добавляет warning о невозможности проверки целостности.

    Повторная запись того же пути: артефакт ОБНОВЛЯЕТСЯ (action=modified,
    sha256 последней записи); ``known_paths`` здесь больше не блокирует —
    он нужен только вызывающему, чтобы знать, какие пути уже учтены.
    """
    if not isinstance(spec.tool, WriteFileTool):
        return None
    path = args.get("path")
    if not isinstance(path, str):
        return None
    size = _bytes_from_write_result(result)
    if size is None:
        return None
    try:
        check_relative_path("artifact.path", path)
    except ValueError:
        return None
    action: ArtifactAction = "modified" if existed or path in known_paths else "created"
    return Artifact(
        path=path, action=action, size_bytes=size, sha256=_sha256_from_write_result(result)
    )


def _latest_artifacts(artifacts: list[Artifact]) -> list[Artifact]:
    """Последняя запись на каждый путь (этап 10.1).

    ``artifacts`` копится через operator.add, поэтому при повторной записи
    пути в списке остаются и старая, и новая записи. Для сверки хешей важна
    только ПОСЛЕДНЯЯ (она отражает фактическое содержимое на диске).
    """
    latest: dict[str, Artifact] = {}
    for artifact in artifacts:
        latest[artifact.path] = artifact
    return list(latest.values())


def _hash_mismatch_error(path: str, recorded: str | None, actual: str | None) -> str:
    """Единый текст ошибки расхождения хеша (формат зафиксирован тестами)."""
    return (
        f"{path}: content hash mismatch "
        f"(recorded {recorded if recorded else 'none'}, actual {actual if actual else 'none'})"
    )


def _hash_mismatches(work_dir: Path, artifacts: list[Artifact], warnings: list[str]) -> list[str]:
    """Сверка записанного и фактического sha256 (этап 10.1).

    Артефакт с записанным хешем, который не удаётся проверить (файл исчез,
    путь вне work_dir, symlink), также даёт mismatch — fail closed: проверки
    должны работать с ТЕМ, что записали. Артефакты без записанного хеша
    проверять нечем — это warning, а не ошибка.
    """
    errors: list[str] = []
    for artifact in artifacts:
        if artifact.sha256 is None:
            warning = (
                f"{artifact.path}: artifact has no recorded sha256; content integrity not verified"
            )
            if warning not in warnings:
                warnings.append(warning)
            continue
        actual = _actual_sha256(work_dir, artifact.path)
        if actual != artifact.sha256:
            errors.append(_hash_mismatch_error(artifact.path, artifact.sha256, actual))
    return errors


def _action_type(state: RunState) -> CriticalActionType | None:
    """action_type для policy: из state (critical_action_type), иначе из плана.

    Оба источника — одно и то же значение (manager_plan_node кладёт
    ``plan.risk.action_type`` в ``critical_action_type``); fallback нужен для
    состояний, собранных без узла планирования (тесты/ручной resume).
    """
    action_type = state.get("critical_action_type")
    if action_type is not None:
        return action_type
    plan = state.get("manager_plan")
    return plan.risk.action_type if plan is not None else None


def _check_result(
    name: str,
    kind: CheckKind,
    passed: bool,
    state: RunState,
    errors: list[str],
) -> CheckResult:
    """CheckResult текущей попытки: ``attempt = revision_count + 1``.

    ``details`` — та же строка, что в ``errors`` (склеенная через '; '); при
    успехе — "ok". Модель сама обрежет длинный details (CHECK_DETAILS_LIMIT).
    """
    return CheckResult(
        name=name,
        kind=kind,
        passed=passed,
        attempt=int(state.get("revision_count", 0)) + 1,
        details="; ".join(errors) if errors else "ok",
    )


def _policy_refusal(
    action_type: CriticalActionType | None,
    spec: ToolSpec,
    human_review_enabled: bool,
    review_approved: bool,
) -> str | None:
    """Причина отказа policy (None — исполнять) — ДО исполнения инструмента."""
    if action_type is None:
        return "no manager plan risk assessment in state"
    decision = decide(action_type, spec.risk_class, human_review_enabled)
    if not decision.allowed:
        return f"policy denied: {decision.reason}"
    if decision.review_required and review_approved is not True:
        return "requires human approval"
    return None


# ---------------------------------------------------------------------------
# 1) manager_plan_node
# ---------------------------------------------------------------------------


def make_manager_plan_node(manager: ManagerAgent) -> NodeFn:
    """Узел планирования: ``manager.create_plan`` + policy по ПЛАНУ."""

    def manager_plan_node(state: RunState) -> NodeUpdate:
        call = manager.create_plan(state.get("task_description", ""))
        update: NodeUpdate = {"budget": call.usage}
        plan = call.value
        if plan is None:
            update["manager_plan"] = None
            update["status"] = "needs_manual_review"
            reason = truncate_text(call.error or "unknown_error", MANAGER_ERROR_LIMIT)
            update["errors"] = [f"manager plan failed: {reason}"]
            return update
        decision = decide(
            plan.risk.action_type,
            plan.risk.risk_class,
            bool(state.get("human_review_enabled", False)),
        )
        update["manager_plan"] = plan
        update["action_allowed"] = decision.allowed
        update["review_required"] = decision.review_required
        update["policy_reason"] = decision.reason
        update["critical_action_type"] = plan.risk.action_type
        status: Literal["awaiting_review", "executing"] = (
            "awaiting_review" if decision.review_required else "executing"
        )
        update["status"] = status
        return update

    return manager_plan_node


# ---------------------------------------------------------------------------
# 2) human_review_node — pass-through
# ---------------------------------------------------------------------------


def human_review(state: RunState) -> NodeUpdate:
    """Pass-through: пауза — статический ``interrupt_before``, решение
    приходит через ``update_state``. Никаких ``interrupt()``."""
    return {}


# ---------------------------------------------------------------------------
# 3) worker_node
# ---------------------------------------------------------------------------


def make_worker_node(worker: WorkerAgent) -> NodeFn:
    """Узел Рабочего: execute / rework / continuation tool-цикла."""

    def worker_node(state: RunState) -> NodeUpdate:
        plan = state.get("manager_plan")
        if plan is None:
            return {
                "status": "needs_manual_review",
                "errors": ["worker: manager_plan is missing"],
            }
        history = list(state.get("messages") or [])
        new_messages: list[BaseMessage]
        update: NodeUpdate = {}
        if not history:
            if int(state.get("revision_count", 0)) > 0:
                new_messages = worker.build_rework_messages(
                    plan,
                    state.get("worker_output", ""),
                    list(state.get("errors") or []),
                    state.get("human_feedback"),
                )
                # feedback использован ровно один раз (нужен только rework-промпту).
                update["human_feedback"] = None
            else:
                new_messages = worker.build_execute_messages(plan)
        else:
            new_messages = []
        try:
            step = worker.step([*new_messages, *history])
        except WorkerCallError as exc:
            update["status"] = "needs_manual_review"
            update["errors"] = [
                truncate_text(exc.args[0] if exc.args else "worker failed", MANAGER_ERROR_LIMIT)
            ]
            update["budget"] = exc.usage
            return update

        # В messages — ТОЛЬКО новые сообщения (промпты на старте + ответ AI).
        update["messages"] = [*new_messages, step.ai_message]
        update["budget"] = step.usage

        if step.ai_message.tool_calls:
            # Продолжение tool-цикла: ничего не парсим.
            update["status"] = "executing"
            return update

        result = parse_worker_reply(step.ai_message)
        update["worker_output"] = result.output
        if result.status == "blocked":
            update["status"] = "needs_manual_review"
            update["errors"] = [
                f"worker blocked: {truncate_text(result.blocked_reason or '', MANAGER_ERROR_LIMIT)}"
            ]
            return update
        update["status"] = "executing"
        if has_blocked_lookalike(result.output):
            update["warnings"] = [
                "worker reply looks like 'blocked:' but the protocol requires 'BLOCKED:'"
            ]
        return update

    return worker_node


# ---------------------------------------------------------------------------
# 4) tools_node — кастомный (не prebuilt ToolNode)
# ---------------------------------------------------------------------------


def make_tools_node(registry: ToolRegistry) -> NodeFn:
    """Узел исполнения tool_calls ПО ОДНОМУ, строго по порядку, с policy ДО вызова."""

    def tools_node(state: RunState) -> NodeUpdate:
        history = list(state.get("messages") or [])
        last = history[-1] if history else None
        if not isinstance(last, AIMessage) or not last.tool_calls:
            return {
                "warnings": ["tools_node: last message is not an AIMessage with tool_calls; no-op"]
            }

        action_type = _action_type(state)
        human_review_enabled = bool(state.get("human_review_enabled", False))
        review_approved = state.get("review_approved") is True
        iteration = int(state.get("tool_iterations", 0))
        known_paths = {a.path for a in state.get("artifacts") or []}

        tool_messages: list[ToolMessage] = []
        logs: list[ToolLogEntry] = []
        artifacts: list[Artifact] = []
        tool_calls = 0

        for call in last.tool_calls:
            call_id = str(call.get("id") or "")
            name = call.get("name")
            args = call.get("args") or {}
            spec = registry.get(name) if isinstance(name, str) else None
            if spec is None:
                # (a) неизвестный инструмент.
                tool_messages.append(_refusal(call_id, name, f"unknown tool {name!r}"))
                continue
            # (b) policy ДО исполнения.
            refusal = _policy_refusal(action_type, spec, human_review_enabled, review_approved)
            if refusal is not None:
                tool_messages.append(_refusal(call_id, spec.name, refusal))
                logs.append(
                    ToolLogEntry(
                        tool_name=spec.name,
                        tool_call_id=call_id,
                        args=args,
                        risk_class=spec.risk_class,
                        allowed=False,
                        result_preview=refusal,
                        iteration=iteration,
                    )
                )
                continue

            existed = _write_target_exists(spec, args)
            tool_calls += 1
            try:
                raw = spec.tool.invoke(args)
            except Exception as exc:  # noqa: BLE001 - (c) инструмент не роняет узел
                reason = f"{type(exc).__name__}: {exc}"
                tool_messages.append(_tool_error(call_id, spec.name, reason))
                logs.append(
                    ToolLogEntry(
                        tool_name=spec.name,
                        tool_call_id=call_id,
                        args=args,
                        risk_class=spec.risk_class,
                        allowed=True,
                        result_preview=reason,
                        iteration=iteration,
                    )
                )
                continue

            text = raw if isinstance(raw, str) else str(raw)
            tool_messages.append(
                ToolMessage(
                    content=_truncate_tool_output(text),
                    tool_call_id=call_id,
                    name=spec.name,
                    status="success",
                )
            )
            logs.append(
                ToolLogEntry(
                    tool_name=spec.name,
                    tool_call_id=call_id,
                    args=args,
                    risk_class=spec.risk_class,
                    allowed=True,
                    result_preview=text,
                    iteration=iteration,
                )
            )
            artifact = _artifact_for_write(
                spec, args, text, existed=existed, known_paths=known_paths
            )
            if artifact is not None:
                # ЭТАП 10.1: повторная запись того же пути В ОДНОМ вызове узла —
                # артефакт на путь остаётся ОДИН (заменяем на месте).
                replaced = False
                for index, existing in enumerate(artifacts):
                    if existing.path == artifact.path:
                        artifacts[index] = artifact
                        replaced = True
                        break
                if not replaced:
                    artifacts.append(artifact)
                known_paths.add(artifact.path)
                # ЭТАП 10.2: ВТОРОГО ToolMessage на тот же tool_call_id быть не
                # должно (контракт langchain: один ответ на один вызов).
                # Предупреждение о неполном хеше даёт static_check
                # («no recorded sha256»), и оно попадает в state['warnings'].

        update: NodeUpdate = {
            "messages": tool_messages,
            "tool_messages": logs,
            "tool_iterations": iteration + 1,  # (f) +1 за ОДИН вызов узла
            "budget": BudgetCounters(tool_calls=tool_calls),
        }
        if artifacts:
            update["artifacts"] = artifacts
        return update

    return tools_node


# ---------------------------------------------------------------------------
# 5) static_check_node
# ---------------------------------------------------------------------------


def _static_check_warnings(
    state: RunState, max_tool_iterations: int, sandbox_enabled: bool
) -> list[str]:
    """Warnings static_check: сработавший tool-cap и выключенная песочница."""
    warnings: list[str] = []
    if tool_cap_reached(state, max_tool_iterations):
        warnings.append(TOOL_CAP_WARNING)
    if not sandbox_enabled:
        warnings.append(SANDBOX_DISABLED_WARNING)
    return warnings


def make_static_check_node(
    work_dir: Path, max_tool_iterations: int, sandbox_enabled: bool = True
) -> NodeFn:
    """Узел статической проверки: ``errors`` ЗАМЕНЯЮТСЯ на каждом вызове.

    Пишет CheckResult в ``test_results`` (оператор.add): без этого
    ``finalize_node`` строил бы ``ReviewInput.latest_check_results`` из пустого
    списка и review был бы слепым. ``attempt = revision_count + 1``.
    """

    def static_check_node(state: RunState) -> NodeUpdate:
        artifacts = _latest_artifacts(list(state.get("artifacts") or []))
        paths = unique_artifact_paths(artifacts)
        expected = _expected_artifacts(state)
        errors = check_scripts(work_dir, paths, expected)
        # Этап 10.1: проверяем, что на диске именно ТО, что записал Рабочий,
        # ДО основной проверки. Несовпадение -> errors -> rework по обычному
        # маршруту (route_after_static).
        hash_warnings: list[str] = []
        errors = [*errors, *_hash_mismatches(work_dir, artifacts, hash_warnings)]
        if not any(_is_python(p) for p in [*paths, *expected]):
            errors = [*errors, NO_PYTHON_SCRIPT_ERROR]
        update: NodeUpdate = {
            "errors": errors,
            "test_results": [_check_result("static_check", "static", not errors, state, errors)],
        }
        # Warnings: tool-cap, выключенная песочница, артефакты без хеша.
        # НЕ дублируем те, что уже есть в state (узел возвращает частичное
        # обновление; редьюсер operator.add сложит дубли).
        existing = set(state.get("warnings") or [])
        update["warnings"] = [
            w
            for w in [
                *_static_check_warnings(state, max_tool_iterations, sandbox_enabled),
                *hash_warnings,
            ]
            if w not in existing
        ]
        return update

    return static_check_node


# ---------------------------------------------------------------------------
# 6) sandbox_node
# ---------------------------------------------------------------------------


def make_sandbox_node(runner: SandboxRunner, work_dir: Path, timeout_seconds: int) -> NodeFn:
    """Узел прогона в песочнице: fail closed при любом сбое раннера."""

    def sandbox_node(state: RunState) -> NodeUpdate:
        artifacts = _latest_artifacts(list(state.get("artifacts") or []))
        entrypoint = _first_python(_expected_artifacts(state))
        if entrypoint is None:
            entrypoint = _first_python(unique_artifact_paths(artifacts))
        if entrypoint is None:
            # Ветки БЕЗ запуска: CheckResult не добавляется (проверки не было).
            return {"errors": [NO_PYTHON_SCRIPT_ERROR]}
        try:
            check_relative_path("sandbox.entrypoint", entrypoint)
        except ValueError as exc:
            return {"errors": [f"{entrypoint}: invalid path: {exc}"]}
        # Этап 10.1: «запускаем именно то, что записали» — сверка хешей ДО
        # runner.run. Несовпадение -> запуск НЕ выполняется, CheckResult
        # (kind=sandbox, passed=False), статус needs_manual_review (fail closed).
        # ЭТАП 10.2: в update отдаём ТОЛЬКО НОВЫЕ warnings. Копия
        # state['warnings'] была ошибкой: редьюсер operator.add сложил бы её
        # с уже имеющимся списком и каждый warning задвоился бы. Фильтр —
        # тот же, что в static_check_node.
        existing = set(state.get("warnings") or [])
        new_warnings: list[str] = []
        mismatches = _hash_mismatches(work_dir, artifacts, new_warnings)
        if mismatches:
            return {
                "status": "needs_manual_review",
                "errors": mismatches,
                "warnings": [w for w in new_warnings if w not in existing],
                "test_results": [_check_result("sandbox", "sandbox", False, state, mismatches)],
            }
        try:
            result = runner.run(
                work_dir=work_dir, entrypoint=entrypoint, timeout_seconds=timeout_seconds
            )
        except SandboxUnavailableError as exc:
            line = f"sandbox unavailable: {exc}"
            return {
                "status": "needs_manual_review",
                "errors": [line],
                "test_results": [_check_result("sandbox", "sandbox", False, state, [line])],
            }
        except Exception as exc:  # noqa: BLE001 - fail closed: любой сбой раннера
            line = f"sandbox runner failed: {type(exc).__name__}"
            return {
                "status": "needs_manual_review",
                "errors": [line],
                "test_results": [_check_result("sandbox", "sandbox", False, state, [line])],
            }
        if result.ok:
            return {
                "errors": [],
                "test_results": [_check_result("sandbox", "sandbox", True, state, [])],
            }
        stderr_tail = result.stderr[-STDERR_TAIL_LIMIT:] if result.stderr else ""
        line = (
            f"sandbox run failed: exit_code={result.exit_code}, "
            f"timed_out={result.timed_out}, stderr: {stderr_tail}"
        )
        return {
            "errors": [line],
            "test_results": [_check_result("sandbox", "sandbox", False, state, [line])],
        }

    return sandbox_node


# ---------------------------------------------------------------------------
# 7) rework_node
# ---------------------------------------------------------------------------


def rework(state: RunState) -> NodeUpdate:
    """ОДНО обновление: ``start_revision`` (revision_count+1, tool_iterations=0)
    + сброс ``messages``. ``errors``/``worker_output`` не трогаем: они нужны
    rework-промпту."""
    update: NodeUpdate = dict(start_revision(state))
    update["messages"] = [RemoveMessage(id=REMOVE_ALL_MESSAGES)]
    return update


# ---------------------------------------------------------------------------
# 8) finalize_node
# ---------------------------------------------------------------------------


def _finalize_skip(final_manager_review: bool, sandbox_enabled: bool) -> NodeUpdate:
    """Итог finalize БЕЗ вызова менеджера (экономия по настройкам).

    * песочница выключена -> ``needs_manual_review``: скрипт НЕ запускался,
      и ``done`` читался бы как «проверено»;
    * иначе (выключен только final_review) -> ``done`` + warning: вердикта нет.
    """
    if not sandbox_enabled:
        return {"status": "needs_manual_review", "warnings": [SANDBOX_DISABLED_WARNING]}
    return {"status": "done", "warnings": [NO_FINAL_REVIEW_WARNING]}


def make_finalize_node(
    manager: ManagerAgent, final_manager_review: bool, sandbox_enabled: bool = True
) -> NodeFn:
    """Узел завершения: порядок решений фиксирован (см. ТЗ 4B-1, п. 8)."""

    def finalize_node(state: RunState) -> NodeUpdate:
        if state.get("status") == "needs_manual_review":
            return {}
        errors = list(state.get("errors") or [])
        if errors:
            return {
                "status": "needs_manual_review",
                "warnings": [
                    "revision limit reached with unresolved errors; final review is not called"
                ],
            }
        plan = state.get("manager_plan")
        if plan is None:
            return {
                "status": "needs_manual_review",
                "warnings": ["no manager plan at finalize; final review is not called"],
            }
        if not final_manager_review or not sandbox_enabled:
            return _finalize_skip(final_manager_review, sandbox_enabled)

        review_input = ReviewInput(
            goal=plan.goal,
            acceptance_criteria=list(plan.acceptance_criteria),
            latest_check_results=latest_attempt(list(state.get("test_results") or [])),
            artifact_paths=unique_artifact_paths(list(state.get("artifacts") or [])),
            worker_output_excerpt=state.get("worker_output", ""),
            revision_count=int(state.get("revision_count", 0)),
        )
        call = manager.final_review(review_input)
        update: NodeUpdate = {"budget": call.usage}
        verdict = call.value
        if verdict is None:
            update["status"] = "needs_manual_review"
            reason = truncate_text(call.error or "unknown_error", MANAGER_ERROR_LIMIT)
            update["warnings"] = [f"final review failed: {reason}"]
            return update
        update["final_verdict"] = verdict
        if verdict.approved:
            update["status"] = "done"
            return update
        update["status"] = "needs_manual_review"
        update["warnings"] = [f"final review rejected: {issue}" for issue in verdict.issues]
        return update

    return finalize_node


# ---------------------------------------------------------------------------
# 9) reject_node
# ---------------------------------------------------------------------------


def reject(state: RunState) -> NodeUpdate:
    """Отказ без вызовов LLM: причина из policy/плана."""
    plan = state.get("manager_plan")
    reason = (state.get("policy_reason") or "").strip()
    if not reason and plan is not None:
        reason = plan.risk.reason
    reason = reason or "no policy decision (fail closed)"
    return {
        "status": "rejected",
        "errors": [f"run rejected: {truncate_text(reason, MANAGER_ERROR_LIMIT)}"],
    }
