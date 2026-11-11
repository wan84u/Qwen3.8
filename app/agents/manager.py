"""Менеджер: планирование, классификация риска, финальный обзор (ЭТАП 2).

Тонкий агент: НЕ знает о State и графе. Возвращает типизированный результат
(:class:`ManagerCall`) плюс дельту usage (:class:`BudgetCounters`); инкремент
budget делают узлы на этапе 4.

Менеджер — дорогая модель БЕЗ инструментов: ``ManagerAgent.__init__`` нигде не
вызывает ``bind_tools`` (инструменты — только у Рабочего; их наличие у
менеджера нарушило бы роль). ``tool_calls`` в ответе менеджера — нарушение
роли: ok=False, error="manager_tool_call_forbidden", repair не делаем.

Экономия токенов: менеджеру НЕ отдаётся вся лента ``messages`` и полный код.
``final_review`` получает компактный :class:`ReviewInput` (обрезки, только
последняя попытка проверок).

Два режима (``Settings.STRUCTURED_OUTPUT_MODE``):
  * ``json`` — ``model.invoke`` + ``Model.model_validate_json`` (дефолт,
    устойчив к прокси без strict structured output). Допускается ОДНА внешняя
    обёртка ```` ```json ... ``` ```` (снимаем её); ЛЮБОЙ другой текст до/после
    JSON — ошибка. При ошибке — РОВНО ОДИН repair (сводка ошибки + прошлый
    ответ, без повтора исходного контекста).
  * ``tool`` — ``with_structured_output(Model, include_raw=True)``.
    Проверяено по установленной langchain-core 1.7.6: результат — ``dict``
    с ключами ``raw`` (BaseMessage), ``parsed`` (None при ошибке),
    ``parsing_error`` (BaseException | None). Та же логика ok/error и один
    repair (repair идёт через тот же structured-ранnable).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Generic, Literal, TypeVar

from langchain_core.language_models import BaseChatModel
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from app.agents import prompts
from app.state import (
    TRUNCATION_MARKER,
    BudgetCounters,
    CheckResult,
    ManagerPlan,
    ReviewVerdict,
    add_budget,
)

T = TypeVar("T", bound=BaseModel)

# Пределы, зафиксированные ТЗ этапа 2 (НЕ поля Settings).
RAW_PREVIEW_LIMIT = 1000  # символов в ManagerCall.raw_preview
REPAIR_ERROR_LIMIT = 500  # символов сводки ошибки в repair-промпте
REPAIR_PREVIOUS_LIMIT = 1500  # символов прошлого ответа в repair-промпте
REVIEW_EXCERPT_LIMIT = 3000  # символов worker_output_excerpt в ReviewInput

MANAGER_TOOL_CALL_FORBIDDEN = "manager_tool_call_forbidden"


def _truncate_text(value: str, limit: int) -> str:
    """Обрезка до limit со стандартным маркером (итоговая длина <= limit)."""
    if len(value) <= limit:
        return value
    return value[: limit - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER


def _content_to_text(content: Any) -> str:
    """Нормализует контент ответа модели в текст.

    Провайдер возвращает строку ИЛИ список блоков
    (``[{"type": "text", "text": ...}, ...]``) — оба формата обязаны работать.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    if isinstance(content, dict):
        text = content.get("text")
        return text if isinstance(text, str) else str(content)
    return str(content)


_FENCE_RE = re.compile(r"```[a-zA-Z0-9_-]*\s*(.*?)\s*```", re.DOTALL)


def _strip_single_fence(text: str) -> str | None:
    """Возвращает содержимое, если весь текст — ровно ОДНА обёртка
    ```` ```...``` ````; иначе None (любой текст снаружи обёртки = ошибка).
    """
    stripped = text.strip()
    matches = _FENCE_RE.findall(stripped)
    if len(matches) != 1:
        return None
    remainder = _FENCE_RE.sub("", stripped).strip()
    if remainder:
        return None
    inner: str = matches[0]
    return inner


def _extract_json_object(text: str) -> str | None:
    """Точная JSON-подстрока, если весь ответ — ОДИН объект; иначе None.

    После снятия (опциональной) единственной fence-обёртки строка обязана
    начинаться с "{" и заканчиваться "}": любой посторонний текст до/после
    объекта -> None (ошибка, пойдёт в repair).
    """
    inner = _strip_single_fence(text)
    candidate = (inner if inner is not None else text).strip()
    if not (candidate.startswith("{") and candidate.endswith("}")):
        return None
    return candidate


def _validate_model_json(model_cls: type[T], raw_text: str) -> tuple[T | None, str | None]:
    """Парсит ответ в pydantic-модель. (value, None) | (None, error)."""
    candidate = _extract_json_object(raw_text)
    if candidate is None:
        return None, "response is not a single JSON object (stray text or missing braces)"
    try:
        return model_cls.model_validate_json(candidate), None
    except Exception as exc:  # noqa: BLE001 - pydantic.ValidationError и пр.
        return None, f"{type(exc).__name__}: {exc}"[:REPAIR_ERROR_LIMIT]


def _usage_from_message(message: Any) -> tuple[BudgetCounters, bool]:
    """Дельта usage одного РЕАЛЬНОГО обращения к модели (manager_calls=1).

    Токены берём из ``usage_metadata`` ответа. Если провайдер не вернул
    метаданных (None/пусто) — считаем 0 и помечаем ``usage_unavailable=True``
    (не падаем).
    """
    usage = getattr(message, "usage_metadata", None)
    if not usage:
        return BudgetCounters(manager_calls=1), True
    input_tokens = int(usage.get("input_tokens") or 0)
    output_tokens = int(usage.get("output_tokens") or 0)
    return (
        BudgetCounters(
            manager_calls=1,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        ),
        False,
    )


def _format_validation_error(value: Any) -> str:
    """Человекочитаемая сводка ошибки для repair, <= REPAIR_ERROR_LIMIT."""
    return _truncate_text(str(value), REPAIR_ERROR_LIMIT)


def _preview(text: str) -> str:
    return _truncate_text(text, RAW_PREVIEW_LIMIT)


@dataclass(frozen=True)
class ManagerCall(Generic[T]):
    """Типизированный результат вызова менеджера + дельта usage.

    (Объявлен generic'ом ``ManagerCall[T]`` для mypy: ``value: T | None``.
    pydantic.BaseModel сознательно НЕ используем: это контейнер результата, а
    не модель, валидируемая из ответа LLM; generic-модели в pydantic 2.14
    нет — ``ParametricGenericModel`` отсутствует, проверено импортом.)

    * ``value``   — ManagerPlan/ReviewVerdict или None.
    * ``ok``      — True только если ``value`` получен.
    * ``error``   — человекочитаемая причина (None при ok).
    * ``usage``   — дельта; ``manager_calls`` = число РЕАЛЬНЫХ обращений
      к модели (включая repair).
    * ``raw_preview`` — <= 1000 символов сырого ответа.
    * ``usage_unavailable`` — True, если провайдер не вернул usage_metadata.
    """

    value: T | None = None
    ok: bool = False
    error: str | None = None
    usage: BudgetCounters = field(default_factory=BudgetCounters)
    raw_preview: str = ""
    usage_unavailable: bool = False


class ReviewInput(BaseModel):
    """Компактный вход для final_review (экономия токенов).

    Менеджеру НЕ отдаются: вся лента ``messages``, полный код, история
    ревизий — только последняя попытка проверок и обрезки. ``extra="forbid"``:
    лишние поля отклоняются (тест). ``worker_output_excerpt`` обрезается до
    :data:`REVIEW_EXCERPT_LIMIT` символов автоматически (валидатор).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    goal: str = Field(description="Цель задачи (из плана).")
    acceptance_criteria: list[str] = Field(description="Критерии приёмки (из плана).")
    latest_check_results: list[CheckResult] = Field(
        description="Результаты ТОЛЬКО последней попытки (latest_attempt)."
    )
    artifact_paths: list[str] = Field(description="Пути артефактов.")
    worker_output_excerpt: str = Field(
        default="",
        description="Обрезка вывода Рабочего (<= REVIEW_EXCERPT_LIMIT).",
    )
    revision_count: int = Field(default=0, ge=0, description="Номер текущей ревизии.")

    @field_validator("worker_output_excerpt", mode="before")
    @classmethod
    def _clip_excerpt(cls, v: Any, info: ValidationInfo) -> str:
        text = v if isinstance(v, str) else ""
        return _truncate_text(text, REVIEW_EXCERPT_LIMIT)


class ManagerAgent:
    """Тонкий менеджер. ``mode`` — "json" (дефолт) или "tool"."""

    def __init__(self, model: BaseChatModel, *, mode: Literal["json", "tool"] = "json") -> None:
        # bind_tools сознательно НЕ вызывается: менеджер — модель без
        # инструментов. Нарушение роли (tool_calls в ответе) ловим и отклоняем
        # в _parse_json -> ok=False, repair не делаем.
        self._model = model
        self._mode = mode

    # -- общие примитивы ----------------------------------------------------

    def _invoke(self, prompt: str) -> tuple[Any, str | None]:
        """Один ``model.invoke``; (AIMessage, None) | (None, error). Не роняет."""
        try:
            return self._model.invoke(prompt), None
        except Exception as exc:  # noqa: BLE001 - сетевой/серверный сбой
            return None, f"{type(exc).__name__}: {exc}"

    @staticmethod
    def _text_of(message: Any) -> str:
        return _content_to_text(getattr(message, "content", message))

    def _parse_json(self, message: Any, model_cls: type[T]) -> tuple[T | None, str | None, str]:
        """Парсит сообщение; tool_calls в ответе = нарушение роли."""
        text = self._text_of(message)
        tool_calls = getattr(message, "tool_calls", None) or []
        if tool_calls:
            return None, MANAGER_TOOL_CALL_FORBIDDEN, text
        value, error = _validate_model_json(model_cls, text)
        return value, error, text

    # -- json-режим ---------------------------------------------------------

    def _run_json(
        self,
        model_cls: type[T],
        first_prompt: str,
        make_repair: Callable[[str, str], str],
    ) -> ManagerCall[T]:
        """invoke -> parse -> РОВНО ОДИН repair при parse-ошибке. Не роняет."""
        message, err = self._invoke(first_prompt)
        if message is None:
            # Сбой модели (нет «прошлого ответа»): repair бессмыслен.
            return ManagerCall(
                ok=False,
                error=err,
                usage=BudgetCounters(manager_calls=1),
                usage_unavailable=True,
            )
        usage, unavail = _usage_from_message(message)
        value, parse_err, raw_text = self._parse_json(message, model_cls)

        if parse_err is not None and parse_err != MANAGER_TOOL_CALL_FORBIDDEN:
            repair_prompt = make_repair(parse_err, raw_text)
            message2, err2 = self._invoke(repair_prompt)
            if message2 is None:
                return ManagerCall(
                    ok=False,
                    error=err2,
                    usage=usage,
                    raw_preview=_preview(raw_text),
                    usage_unavailable=True,
                )
            usage2, unavail2 = _usage_from_message(message2)
            usage = add_budget(usage, usage2)  # manager_calls: 1 + 1 = 2
            unavail = unavail and unavail2
            value, parse_err, raw_text = self._parse_json(message2, model_cls)

        if value is None:
            return ManagerCall(
                ok=False,
                error=parse_err or "unknown_error",
                usage=usage,
                raw_preview=_preview(raw_text),
                usage_unavailable=unavail,
            )
        return ManagerCall(
            value=value,
            ok=True,
            usage=usage,
            raw_preview=_preview(raw_text),
            usage_unavailable=unavail,
        )

    # -- tool-режим ---------------------------------------------------------

    def _run_tool(
        self, model_cls: type[T], first_prompt: str, make_repair: Callable[[str, str], str]
    ) -> ManagerCall[T]:
        """with_structured_output(include_raw=True) -> dict(raw/parsed/parsing_error)."""
        runnable = self._model.with_structured_output(model_cls, include_raw=True)
        try:
            out = runnable.invoke(first_prompt)
        except Exception as exc:  # noqa: BLE001
            return ManagerCall(
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
                usage=BudgetCounters(manager_calls=1),
                usage_unavailable=True,
            )
        raw_msg = out.get("raw") if isinstance(out, dict) else None
        parsed = out.get("parsed") if isinstance(out, dict) else None
        parsing_error = out.get("parsing_error") if isinstance(out, dict) else None
        raw_text = self._text_of(raw_msg) if raw_msg is not None else ""
        usage, unavail = (
            _usage_from_message(raw_msg)
            if raw_msg is not None
            else (BudgetCounters(manager_calls=1), True)
        )

        if parsed is not None:
            return ManagerCall(
                value=parsed,
                ok=True,
                usage=usage,
                raw_preview=_preview(raw_text),
                usage_unavailable=unavail,
            )
        # parsing_error (или parsed=None без error) — одна попытка repair.
        repair_prompt = make_repair(
            str(parsing_error) if parsing_error is not None else "structured_parse_failed",
            raw_text,
        )
        try:
            out2 = runnable.invoke(repair_prompt)
        except Exception as exc:  # noqa: BLE001
            return ManagerCall(
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
                usage=usage,
                raw_preview=_preview(raw_text),
                usage_unavailable=True,
            )
        raw_msg2 = out2.get("raw") if isinstance(out2, dict) else None
        parsed2 = out2.get("parsed") if isinstance(out2, dict) else None
        raw_text2 = self._text_of(raw_msg2) if raw_msg2 is not None else raw_text
        usage2, unavail2 = (
            _usage_from_message(raw_msg2)
            if raw_msg2 is not None
            else (BudgetCounters(manager_calls=1), True)
        )
        usage = add_budget(usage, usage2)
        unavail = unavail and unavail2
        if parsed2 is not None:
            return ManagerCall(
                value=parsed2,
                ok=True,
                usage=usage,
                raw_preview=_preview(raw_text2),
                usage_unavailable=unavail,
            )
        return ManagerCall(
            ok=False,
            error="structured_parse_failed",
            usage=usage,
            raw_preview=_preview(raw_text2),
            usage_unavailable=unavail,
        )

    # -- публичные методы ---------------------------------------------------

    def create_plan(self, task: str) -> ManagerCall[ManagerPlan]:
        """Создаёт план (json- или tool-режим), один repair при ошибке."""
        first = prompts.MANAGER_PLAN_TEMPLATE.format(
            system=prompts.MANAGER_SYSTEM_PROMPT,
            schema=prompts.MANAGER_PLAN_SKELETON,
            task=task,
        )
        make_repair = self._make_repair(prompts.MANAGER_PLAN_SKELETON)
        if self._mode == "tool":
            return self._run_tool(ManagerPlan, first, make_repair)
        return self._run_json(ManagerPlan, first, make_repair)

    def final_review(self, review: ReviewInput) -> ManagerCall[ReviewVerdict]:
        """Финальный обзор по компактному ReviewInput; один repair."""
        review_json = json.dumps(review.model_dump(mode="json"), ensure_ascii=False, indent=2)
        first = prompts.MANAGER_REVIEW_TEMPLATE.format(
            system=prompts.MANAGER_SYSTEM_PROMPT, review=review_json
        )
        make_repair = self._make_repair(_REVIEW_SCHEMA_NOTE)
        if self._mode == "tool":
            return self._run_tool(ReviewVerdict, first, make_repair)
        return self._run_json(ReviewVerdict, first, make_repair)

    @staticmethod
    def _make_repair(schema_note: str) -> Callable[[str, str], str]:
        """Фабрика repair-промпта: сводка ошибки + прошлый ответ, без
        повтора исходного контекста (задачи/плана/review-входа)."""

        def _make(error: str, previous: str) -> str:
            return prompts.MANAGER_REPAIR_TEMPLATE.format(
                error=_format_validation_error(error),
                previous=_truncate_text(previous, REPAIR_PREVIOUS_LIMIT),
                schema=schema_note,
            )

        return _make


_REVIEW_SCHEMA_NOTE = (
    "Answer ONLY with a JSON object with EXACTLY these top-level keys: "
    "approved (bool), summary (str), issues (list of str; non-empty when "
    "approved=false)."
)


__all__ = [
    "RAW_PREVIEW_LIMIT",
    "REPAIR_ERROR_LIMIT",
    "REPAIR_PREVIOUS_LIMIT",
    "REVIEW_EXCERPT_LIMIT",
    "MANAGER_TOOL_CALL_FORBIDDEN",
    "ManagerCall",
    "ManagerAgent",
    "ReviewInput",
    "_content_to_text",
]
