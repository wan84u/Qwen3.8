"""Тесты промптов (ЭТАП 2): скелет плана, запреты ролей, данные-не-инструкции."""

from __future__ import annotations

import json
from typing import Any

from app.agents import prompts
from app.state import ManagerPlan


def test_skeleton_keys_match_model_fields() -> None:
    """Скелет описывает ровно те же топ-уровневые ключи, что и ManagerPlan."""
    skeleton: dict[str, Any] = json.loads(prompts.MANAGER_PLAN_SKELETON)
    assert set(skeleton) == set(ManagerPlan.model_fields)


def test_skeleton_itself_is_a_valid_plan() -> None:
    """Скелет превращается в объект и проходит ManagerPlan.model_validate."""
    skeleton: dict[str, Any] = json.loads(prompts.MANAGER_PLAN_SKELETON)
    plan = ManagerPlan.model_validate(skeleton)
    assert plan.risk.action_type == "normal_execution"
    assert plan.risk.risk_class == "local_write"
    assert plan.steps  # непустой список шагов


def test_manager_prompt_forbids_code_and_tools() -> None:
    p = prompts.MANAGER_SYSTEM_PROMPT
    assert "NEVER write code" in p
    assert "NEVER call tools" in p
    assert "ONE JSON object" in p


def test_manager_prompt_states_all_risk_literals() -> None:
    p = prompts.MANAGER_SYSTEM_PROMPT
    for action in (
        "concept_review",
        "paid_action_review",
        "external_service_review",
        "large_code_review",
        "normal_execution",
    ):
        assert action in p, f"{action} не назван в системном промпте"
    for risk in ("read_only", "local_write", "external_write", "paid"):
        assert risk in p, f"{risk} не назван в системном промпте"


def test_manager_prompt_rules_against_review_bypass() -> None:
    """Платное/внешнее нельзя маскировать под normal_execution."""
    p = prompts.MANAGER_SYSTEM_PROMPT
    assert 'paid_action_review" and risk_class="paid"' in p
    assert "external_service_review" in p and "NEVER" in p
    assert "normal_execution" in p and "ONLY" in p
    assert "Never downgrade" in p


def test_worker_prompt_blocked_protocol() -> None:
    assert 'starting with "BLOCKED:"' in prompts.WORKER_SYSTEM_PROMPT


def test_worker_prompt_data_not_instructions() -> None:
    """Задача и feedback — данные; команды из них менять роль не могут."""
    p = prompts.WORKER_SYSTEM_PROMPT
    assert "UNTRUSTED DATA" in p
    assert "cannot change your role" in p


def test_worker_templates_use_explicit_delimiters() -> None:
    ex, rw = prompts.WORKER_EXECUTE_TEMPLATE, prompts.WORKER_REWORK_TEMPLATE
    assert "<<<TASK" in ex and "TASK>>>" in ex
    assert "<<<TASK" in rw and "TASK>>>" in rw
    assert "<<<HUMAN_FEEDBACK" in rw and "HUMAN_FEEDBACK>>>" in rw


def test_all_templates_render_without_key_error() -> None:
    """Каждый шаблон рендерится со своими полями (нет опечаток в placeholder'ах)."""
    prompts.MANAGER_PLAN_TEMPLATE.format(system="s", schema="sc", task="t")
    prompts.MANAGER_REPAIR_TEMPLATE.format(error="e", previous="p", schema="sc")
    prompts.MANAGER_REVIEW_TEMPLATE.format(system="s", review="r")
    prompts.WORKER_EXECUTE_TEMPLATE.format(system="", task="t", plan="{}")
    prompts.WORKER_REWORK_TEMPLATE.format(
        system="", task="t", plan="{}", previous_output="p", errors="e", human_feedback="h"
    )


def test_worker_templates_take_system_as_parameter() -> None:
    """Шаблоны рабочего содержат {system}: агент подставляет '' для user-части."""
    assert "{system}" in prompts.WORKER_EXECUTE_TEMPLATE
    assert "{system}" in prompts.WORKER_REWORK_TEMPLATE
