"""Схема состояния мультиагентного пайплайна (контракт).

Здесь живут:
  * все Literal-типы (общие для policy/agents/graph),
  * pydantic-модели (v2) с жёсткой валидацией (extra="forbid"),
  * RunState — TypedDict (typing_extensions) с редьюсерами LangGraph,
  * чистые хелперы (initial_state, latest_attempt, start_revision, add_budget).

Ограничения зависимостей (важно для acyclic-структуры проекта):
state.py НЕ импортирует app.policy, app.agents, app.tools, app.graph
и config. PolicyDecision появится в app/policy/risk.py (этап 3) и
импортирует CriticalActionType/RiskClass отсюда.

ИНВАРИАНТЫ ДЛЯ ЭТАПА 4 (зафиксированы здесь, проверяются тестами):
  (а) revision_count += 1 и tool_iterations = 0 всегда меняются ОДНИМ
      update (см. start_revision). Это исключает рассинхрон счётчиков
      при пересоздании чекпоинта.
  (б) rework-промпт Рабочего собирается из manager_plan + worker_output +
      актуальных errors/feedback, а НЕ из всей ленты messages. Иначе
      каждая доработка платит токенами за всю историю. В начале ревизии
      messages сбрасывается (детали реализации — этап 4).

КОНТРАКТ FINALIZE (этап 4, решение заранее):
  если final_review менеджера вернул approved=False, finalize ставит
  status=needs_manual_review и НЕ возвращает задачу Рабочему (иначе
  непредсказуемый рост расходов; manager_calls за прогон ограничен
  двумя: plan + final_review).

Поле tool_messages — это НОРМАЛИЗОВАННЫЙ лог (list[ToolLogEntry]) для
отчётов и тестов; сырые ToolMessage ходят в транспорт messages
(list[AnyMessage] с редьюсером add_messages).

Поле warnings — служебные события (cap tool_iterations, repair-retry,
scope_drift), append-семантика; errors — только ошибки ТЕКУЩЕЙ попытки
(заменяются на каждом прогоне static_check/sandbox).
"""

from __future__ import annotations

import operator
import re
import uuid
from collections.abc import Sequence
from typing import Annotated, Any, Literal

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator
from typing_extensions import TypedDict

__all__ = [
    "MAX_PLAN_STEPS",
    "MAX_TEXT_LEN",
    "MAX_LIST_LEN",
    "CHECK_DETAILS_LIMIT",
    "TOOL_PREVIEW_LIMIT",
    "TRUNCATION_MARKER",
    "CriticalActionType",
    "RiskClass",
    "RunStatus",
    "ArtifactAction",
    "CheckKind",
    "WorkerStatus",
    "PlanStep",
    "RiskAssessment",
    "ManagerPlan",
    "Artifact",
    "CheckResult",
    "ToolLogEntry",
    "BudgetCounters",
    "WorkerResult",
    "ReviewVerdict",
    "HumanDecision",
    "RunState",
    "STATE_SERDE_TYPES",
    "add_budget",
    "check_relative_path",
    "initial_state",
    "latest_attempt",
    "start_revision",
]

# ---------------------------------------------------------------------------
# Литеральные типы (общие для всего проекта; пинятся тестами через get_args)
# ---------------------------------------------------------------------------

CriticalActionType = Literal[
    "concept_review",
    "paid_action_review",
    "external_service_review",
    "large_code_review",
    "normal_execution",
]

RiskClass = Literal["read_only", "local_write", "external_write", "paid"]

RunStatus = Literal[
    "planning",
    "executing",
    "awaiting_review",
    "reworking",
    "done",
    "needs_manual_review",
    "rejected",
]

ArtifactAction = Literal["created", "modified"]
CheckKind = Literal["static", "sandbox"]
WorkerStatus = Literal["completed", "blocked"]

# ---------------------------------------------------------------------------
# Константы лимитов (именованные; план встраивается в промпт — платим токенами)
# ---------------------------------------------------------------------------

MAX_PLAN_STEPS = 12
MAX_TEXT_LEN = 500  # goal, constraint, criterion, action, expected_result
MAX_LIST_LEN = 10  # constraints, acceptance_criteria, expected_artifacts, suggested_tools
CHECK_DETAILS_LIMIT = 4000
TOOL_PREVIEW_LIMIT = 1000
TRUNCATION_MARKER = "…[truncated]"


def check_relative_path(name: str, value: str) -> str:
    """Относительный путь: не абсолютный, без '..'-сегментов, без двоеточий,
    без управляющих символов.

    Платформонезависимо: проверяем и POSIX, и Windows формы.
    Двоеточие запрещено вообще: ловит и 'C:foo' (диск без слеша),
    и NTFS-alternate streams вида 'file.txt:stream'.
    S2: NUL и управляющие символы (ord < 32) запрещены.
    """
    if not value.strip():
        raise ValueError(f"{name}: path must be non-empty")
    if value.startswith(("/", "\\")):
        raise ValueError(f"{name}: absolute path is forbidden: {value!r}")
    if ":" in value:
        raise ValueError(f"{name}: ':' is forbidden (no drive letters / NTFS streams): {value!r}")
    if any(ord(ch) < 32 for ch in value):
        raise ValueError(f"{name}: control characters are forbidden: {value!r}")
    if ".." in re.split(r"[/\\]+", value):
        raise ValueError(f"{name}: '..' segment is forbidden: {value!r}")
    return value


def _check_plan_text(name: str, value: str) -> str:
    """Текст плана: непустой, ≤ MAX_TEXT_LEN, без кодовых ограждений ```."""
    if not value.strip():
        raise ValueError(f"{name}: must be non-empty")
    if len(value) > MAX_TEXT_LEN:
        raise ValueError(f"{name}: longer than {MAX_TEXT_LEN} chars")
    if "```" in value:
        raise ValueError(f"{name}: code fences are forbidden in a plan (no code)")
    return value


def _check_plan_text_list(name: str, values: list[str]) -> list[str]:
    """Список текстов плана: ≤ MAX_LIST_LEN, каждый — через _check_plan_text."""
    if len(values) > MAX_LIST_LEN:
        raise ValueError(f"{name}: more than {MAX_LIST_LEN} items")
    for i, item in enumerate(values):
        _check_plan_text(f"{name}[{i}]", item)
    return values


def _truncate(name: str, value: Any, limit: int) -> Any:
    """Обрезка длинного текста маркером; итоговая длина ≤ limit. Не отклоняет."""
    if isinstance(value, str) and len(value) > limit:
        return value[: limit - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER
    return value


# ---------------------------------------------------------------------------
# Модели плана
# ---------------------------------------------------------------------------


class PlanStep(BaseModel):
    """Один шаг плана: действие + ожидаемый результат (без кода)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    action: str = Field(description="Что сделать (без кода).")
    expected_result: str = Field(description="Ожидаемый результат шага.")

    @field_validator("action", "expected_result")
    @classmethod
    def _text(cls, v: str, info: ValidationInfo) -> str:
        # S4: реальное имя поля из ValidationInfo — repair-вызов поймёт,
        # какое именно поле сломано.
        return _check_plan_text(str(info.field_name or "step"), v)


class RiskAssessment(BaseModel):
    """Оценка риска менеджером.

    needs_human сознательно НЕ вводим: решение о review принимает
    policy.decide(action_type, risk_class, human_review_enabled) —
    единый источник истины.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    action_type: CriticalActionType = Field(description="Тип действия (для policy).")
    risk_class: RiskClass = Field(description="Риск-класс инструментов.")
    reason: str = Field(description="Почему такая оценка.")

    @model_validator(mode="after")
    def _consistency(self) -> RiskAssessment:
        # normal_execution не может маскировать paid/external_write,
        # чтобы обойти review. paid_action_review обязан быть paid.
        if self.action_type == "normal_execution" and self.risk_class not in (
            "read_only",
            "local_write",
        ):
            raise ValueError(
                "normal_execution допускает только risk_class read_only/local_write, "
                f"получено: {self.risk_class}"
            )
        if self.action_type == "paid_action_review" and self.risk_class != "paid":
            raise ValueError(
                f"paid_action_review требует risk_class=paid, получено: {self.risk_class}"
            )
        # S3: external_service_review — только read_only/external_write/paid.
        # Запрет local_write не даёт менеджеру занизить риск внешнего вызова
        # до локальной записи и обойти deny/review при HUMAN_REVIEW_ENABLED=false.
        if self.action_type == "external_service_review" and self.risk_class not in (
            "read_only",
            "external_write",
            "paid",
        ):
            raise ValueError(
                "external_service_review допускает только risk_class "
                f"read_only/external_write/paid, получено: {self.risk_class}"
            )
        return self


class ManagerPlan(BaseModel):
    """Структурированный план менеджера (ключ экономии токенов).

    Схема встраивается в промпт в json-режиме, поэтому описания полей
    короткие, а лимиты жёсткие. План НЕ содержит кода.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    goal: str = Field(description="Цель одной фразой.")
    constraints: list[str] = Field(default_factory=list, description="Ограничения.")
    steps: list[PlanStep] = Field(min_length=1, description="Шаги (1..12).")
    acceptance_criteria: list[str] = Field(
        min_length=1, description="Критерии приёмки (минимум 1)."
    )
    expected_artifacts: list[str] = Field(
        default_factory=list, description="Ожидаемые артефакты (относительные пути)."
    )
    suggested_tools: list[str] = Field(default_factory=list, description="Подсказка инструментов.")
    risk: RiskAssessment = Field(description="Оценка риска.")

    @field_validator("goal")
    @classmethod
    def _goal(cls, v: str, info: ValidationInfo) -> str:
        return _check_plan_text(str(info.field_name or "goal"), v)

    @field_validator("constraints", "acceptance_criteria", "suggested_tools")
    @classmethod
    def _text_lists(cls, v: list[str], info: ValidationInfo) -> list[str]:
        # S4: передаём реальное имя поля, а не "list".
        return _check_plan_text_list(str(info.field_name or "list"), v)

    @field_validator("steps")
    @classmethod
    def _steps_bound(cls, v: list[PlanStep]) -> list[PlanStep]:
        if len(v) > MAX_PLAN_STEPS:
            raise ValueError(f"steps: more than {MAX_PLAN_STEPS} steps")
        return v

    @field_validator("expected_artifacts")
    @classmethod
    def _artifacts(cls, v: list[str]) -> list[str]:
        if len(v) > MAX_LIST_LEN:
            raise ValueError(f"expected_artifacts: more than {MAX_LIST_LEN} items")
        for i, p in enumerate(v):
            check_relative_path(f"expected_artifacts[{i}]", p)
        return v


# ---------------------------------------------------------------------------
# Артефакты, проверки, лог инструментов
# ---------------------------------------------------------------------------


class Artifact(BaseModel):
    """Созданный/изменённый файл рабочей директории."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str = Field(description="Относительный путь от рабочей директории.")
    action: ArtifactAction = Field(description="Создан или изменён.")
    size_bytes: int = Field(ge=0, description="Размер, байты.")
    sha256: str | None = Field(default=None, description="Хеш содержимого (если известен).")

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        return check_relative_path("artifact.path", v)


class CheckResult(BaseModel):
    """Результат одной проверки (статической или прогона в песочнице).

    attempt — номер попытки (ревизии); latest_attempt берёт максимум.
    details длиннее CHECK_DETAILS_LIMIT обрезается маркером, а не отклоняется.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(description="Имя проверки.")
    kind: CheckKind = Field(description="Статический анализ или прогон.")
    passed: bool = Field(description="Прошла ли проверка.")
    attempt: int = Field(ge=1, description="Номер попытки (с 1).")
    details: str = Field(default="", description="Детали (обрезаются до 4000).")

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("check name must be non-empty")
        return v

    @field_validator("details", mode="before")
    @classmethod
    def _truncate_details(cls, v: Any) -> Any:
        return _truncate("details", v, CHECK_DETAILS_LIMIT)


class ToolLogEntry(BaseModel):
    """Нормализованная запись лога одного вызова инструмента.

    Сырые ToolMessage идут в транспорт messages; это — структурированный
    лог для отчётов (SQLite) и тестов.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_name: str = Field(description="Имя инструмента.")
    tool_call_id: str = Field(description="ID вызова (из tool_calls).")
    args: dict[str, Any] = Field(description="Аргументы вызова.")
    risk_class: RiskClass = Field(description="Риск-класс инструмента.")
    allowed: bool = Field(description="Допустила ли policy.")
    result_preview: str = Field(default="", description="Превью результата (до 1000).")
    iteration: int = Field(ge=0, description="Итерация tools_node (с 0).")

    @field_validator("result_preview", mode="before")
    @classmethod
    def _truncate_preview(cls, v: Any) -> Any:
        return _truncate("result_preview", v, TOOL_PREVIEW_LIMIT)


# ---------------------------------------------------------------------------
# Бюджет, результаты агентов, вердикты
# ---------------------------------------------------------------------------


class BudgetCounters(BaseModel):
    """Счётчики экономии. Узлы возвращают в budget только ДЕЛЬТУ,
    а редьюсер add_budget суммирует — защита KPI от потери/дублирования."""

    model_config = ConfigDict(extra="forbid")

    manager_calls: int = Field(default=0, ge=0, description="Вызовы дорогой модели.")
    worker_calls: int = Field(default=0, ge=0, description="Вызовы дешёвой модели.")
    tool_calls: int = Field(default=0, ge=0, description="Вызовы инструментов.")
    input_tokens: int = Field(default=0, ge=0, description="Входящие токены.")
    output_tokens: int = Field(default=0, ge=0, description="Исходящие токены.")


def add_budget(left: BudgetCounters | None, right: BudgetCounters | None) -> BudgetCounters:
    """Редьюсер бюджета: поэлементная сумма, None трактуется как нули.

    Чистая функция: возвращает новый объект, входные не мутирует.
    """
    left_c = left if left is not None else BudgetCounters()
    right_c = right if right is not None else BudgetCounters()
    return BudgetCounters(
        manager_calls=left_c.manager_calls + right_c.manager_calls,
        worker_calls=left_c.worker_calls + right_c.worker_calls,
        tool_calls=left_c.tool_calls + right_c.tool_calls,
        input_tokens=left_c.input_tokens + right_c.input_tokens,
        output_tokens=left_c.output_tokens + right_c.output_tokens,
    )


class WorkerResult(BaseModel):
    """Результат Рабочего за один проход (execute или rework).

    frozen: узлам нужен другой вариант — model_copy(update=...), а не мутация.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: WorkerStatus = Field(description="Завершил или заблокирован.")
    output: str = Field(description="Текст результата (что сделано).")
    artifacts: list[Artifact] = Field(default_factory=list, description="Затронутые файлы.")
    blocked_reason: str | None = Field(
        default=None, description="Почему заблокирован (только status=blocked)."
    )

    @model_validator(mode="after")
    def _blocked_rules(self) -> WorkerResult:
        reason = (self.blocked_reason or "").strip()
        if self.status == "blocked" and not reason:
            raise ValueError("status=blocked требует непустой blocked_reason")
        if self.status == "completed" and reason:
            raise ValueError("status=completed запрещает непустой blocked_reason")
        return self


class ReviewVerdict(BaseModel):
    """Финальный вердикт менеджера (только на успешном финале)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    approved: bool = Field(description="Принимает ли результат.")
    summary: str = Field(description="Краткое резюме.")
    issues: list[str] = Field(
        default_factory=list, description="Проблемы (обязательны при approved=False)."
    )

    @model_validator(mode="after")
    def _issues_required_when_rejected(self) -> ReviewVerdict:
        if not self.approved and not self.issues:
            raise ValueError("approved=False требует непустой issues")
        return self


class HumanDecision(BaseModel):
    """Решение человека на human_review_node (CLI: --approve | --feedback).

    «Одобрить» и «дать правки» взаимоисключающие: approved=True запрещает
    непустой feedback; approved=False требует непустой feedback.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    approved: bool = Field(description="Одобрить без правок.")
    feedback: str | None = Field(default=None, description="Правки (только если approved=False).")

    @model_validator(mode="after")
    def _decision_rules(self) -> HumanDecision:
        fb = (self.feedback or "").strip()
        if self.approved and fb:
            raise ValueError("approved=True запрещает непустой feedback (approve ИЛИ feedback)")
        if not self.approved and not fb:
            raise ValueError("approved=False требует непустой feedback")
        return self


# ---------------------------------------------------------------------------
# RunState — состояние графа
# ---------------------------------------------------------------------------


class RunState(TypedDict, total=False):
    """Состояние одного прогона (thread_id = run_id).

    Редьюсеры (Annotated):
      messages     — add_messages (транспорт Рабочего; merge по id);
      tool_messages— operator.add (нормализованный лог инструментов);
      test_results — operator.add (все проверки всех попыток);
      artifacts    — operator.add (дедупликация по path только в finalize);
      warnings     — operator.add (служебные события: cap tool_iterations,
                     repair-retry, scope_drift);
      budget       — add_budget (узел возвращает ДЕЛЬТУ, не накопленное).
    Остальные поля — replace.

    Поля, добавленные против исходного ТЗ (согласовано):
      run_id, messages, tool_iterations, warnings, action_allowed,
      policy_reason, final_verdict.

    errors — replace: ошибки ТЕКУЩЕЙ попытки; полный актуальный список
    возвращают и static_check_node, и sandbox_node (события не идут сюда,
    они — в warnings).
    human_feedback — replace: только последний комментарий; история —
    в SQLite (этап 7).
    """

    run_id: str  # replace; он же thread_id чекпоинтера и ключ в SQLite
    task_description: str  # replace
    manager_plan: ManagerPlan | None  # replace
    worker_output: str  # replace
    messages: Annotated[list[AnyMessage], add_messages]  # транспорт Рабочего
    tool_messages: Annotated[list[ToolLogEntry], operator.add]
    test_results: Annotated[list[CheckResult], operator.add]
    artifacts: Annotated[list[Artifact], operator.add]
    warnings: Annotated[list[str], operator.add]
    errors: list[str]  # replace: ошибки текущей попытки
    human_feedback: str | None  # replace
    review_approved: bool  # replace
    review_required: bool  # replace
    human_review_enabled: bool  # replace; один раз из config/CLI
    action_allowed: bool  # replace; False, если policy вернула deny
    policy_reason: str  # replace
    # S1: Optional — до решения менеджера значение отсутствует. Дефолт
    # "normal_execution" сознательно НЕ ставится: роутер, прочитавший его
    # до менеджера, пропустил бы review.
    critical_action_type: CriticalActionType | None  # replace; None до менеджера
    revision_count: int  # replace
    tool_iterations: int  # replace; лимит на ОДНУ ревизию
    status: RunStatus  # replace
    budget: Annotated[BudgetCounters, add_budget]
    final_verdict: ReviewVerdict | None  # replace


# ---------------------------------------------------------------------------
# Чистые хелперы
# ---------------------------------------------------------------------------


def initial_state(
    task: str,
    *,
    human_review_enabled: bool,
    run_id: str | None = None,
) -> RunState:
    """Создаёт стартовое состояние прогона (единственное место дефолтов).

    run_id по умолчанию — uuid4().hex; он же thread_id чекпоинтера
    и ключ записи в SQLite.
    """
    return RunState(
        run_id=run_id or uuid.uuid4().hex,
        task_description=task,
        manager_plan=None,
        worker_output="",
        messages=[],
        tool_messages=[],
        test_results=[],
        artifacts=[],
        warnings=[],
        errors=[],
        human_feedback=None,
        review_approved=False,
        review_required=False,
        human_review_enabled=human_review_enabled,
        action_allowed=True,
        policy_reason="",
        # S1: None, а не "normal_execution" — дефолт-обход review запрещён.
        critical_action_type=None,
        revision_count=0,
        tool_iterations=0,
        status="planning",
        budget=BudgetCounters(),
        final_verdict=None,
    )


def latest_attempt(results: Sequence[CheckResult]) -> list[CheckResult]:
    """Только результаты с максимальным attempt (пополнительный срез).

    Пусто, если список пуст. Используется узлами для «что говорит
    последняя попытка», не трогая историю в test_results.
    """
    if not results:
        return []
    max_attempt = max(r.attempt for r in results)
    return [r for r in results if r.attempt == max_attempt]


def start_revision(state: RunState) -> dict[str, object]:
    """Update для начала новой ревизии (инвариант (а)):

    revision_count += 1 и tool_iterations = 0 — ОДНИМ update,
    status -> reworking. State не мутирует.
    """
    current = int(state.get("revision_count", 0))
    return {"revision_count": current + 1, "tool_iterations": 0, "status": "reworking"}


# 1.2: все pydantic-модели state.py, которые попадают в RunState (включая
# вложенные: PlanStep/RiskAssessment внутри ManagerPlan, Artifact внутри
# WorkerResult/RunState). Используется как allowlist для serde на этапе 5
# (JsonPlusSerializer(allowed_msgpack_modules=STATE_SERDE_TYPES)).
# Тест test_state_serde_types_covers_all_models бьёт, если новая модель
# объявлена в state.py, но не добавлена сюда.
STATE_SERDE_TYPES: tuple[type[BaseModel], ...] = (
    PlanStep,
    RiskAssessment,
    ManagerPlan,
    Artifact,
    CheckResult,
    ToolLogEntry,
    BudgetCounters,
    WorkerResult,
    ReviewVerdict,
    HumanDecision,
)
