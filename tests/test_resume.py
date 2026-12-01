"""Тесты паузы и resume (ЭТАП 5): app/graph/resume.py.

Сценарии: пауза на плане с review_required -> решение человека ->
продолжение. Проверяется и «перезапуск процесса»: второй ``build_graph``
поверх ТОГО ЖЕ checkpointer и того же ``thread_id`` видит паузу и доводит
прогон до конца — именно так будет работать CLI этапа 7.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from langchain_core.runnables import RunnableConfig

from app.agents.manager import ManagerAgent
from app.agents.worker import WorkerAgent
from app.graph.builder import build_graph, run_config
from app.graph.checkpointer import make_checkpointer
from app.graph.resume import pending_review, resume, submit_decision
from app.graph.routes import human_review_node
from app.sandbox.protocol import SandboxResult
from app.state import initial_state
from app.tools.defaults import build_default_registry
from tests.fakes import FakeSandboxRunner, ScriptedChatModel, ai

PAID_PLAN = {
    "goal": "g",
    "constraints": [],
    "steps": [{"action": "a", "expected_result": "e"}],
    "acceptance_criteria": ["c"],
    "expected_artifacts": ["main.py"],
    "suggested_tools": ["write_file"],
    "risk": {"action_type": "paid_action_review", "risk_class": "paid", "reason": "paid call"},
}

NORMAL_PLAN = dict(PAID_PLAN)
NORMAL_PLAN["risk"] = {
    "action_type": "normal_execution",
    "risk_class": "local_write",
    "reason": "local",
}

APPROVED = json.dumps({"approved": True, "summary": "ok", "issues": []})


def _graph(
    manager_model: ScriptedChatModel,
    worker_model: ScriptedChatModel,
    work_dir: Path,
    checkpointer: Any,
    *,
    human_review_enabled: bool = True,
) -> Any:
    registry = build_default_registry(work_dir)
    return build_graph(
        manager=ManagerAgent(manager_model),
        worker=WorkerAgent(worker_model, registry.all()),
        registry=registry,
        runner=FakeSandboxRunner(result=SandboxResult(ok=True, exit_code=0, stdout="", stderr="")),
        work_dir=work_dir,
        human_review_enabled=human_review_enabled,
        final_manager_review=True,
        max_revisions=3,
        max_tool_iterations=8,
        sandbox_timeout_seconds=30,
        checkpointer=checkpointer,
    )


def _models(*, plan: dict[str, Any] | None = None) -> tuple[ScriptedChatModel, ScriptedChatModel]:
    manager_model = ScriptedChatModel(scripted=[json.dumps(plan or PAID_PLAN), APPROVED])
    worker_model = ScriptedChatModel(
        scripted=[
            ai(
                "",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"path": "main.py", "content": "print(1)\n"},
                        "id": "c1",
                    }
                ],
            ),
            ai("готово"),
        ]
    )
    return manager_model, worker_model


def _paused(
    work_dir: Path, *, checkpointer: Any = None, thread_id: str = "run-1"
) -> tuple[Any, Any, ScriptedChatModel, RunnableConfig]:
    """Прогон, остановленный перед human_review_node (paid + review включён)."""
    manager_model, worker_model = _models()
    saver = checkpointer if checkpointer is not None else make_checkpointer()
    compiled = _graph(manager_model, worker_model, work_dir, saver)
    config = run_config(3, 8, thread_id)
    compiled.invoke(initial_state("t", human_review_enabled=True), config)
    return compiled, manager_model, worker_model, config


# ---------------------------------------------------------------------------
# pending_review
# ---------------------------------------------------------------------------


def test_pending_review_true_after_pause(tmp_path: Path) -> None:
    compiled, _, worker_model, config = _paused(tmp_path)

    assert pending_review(compiled, config) is True
    assert compiled.get_state(config).next == (human_review_node,)
    assert worker_model.calls == 0, "до решения человека Рабочий не вызывается"


def test_pending_review_false_after_completion(tmp_path: Path) -> None:
    manager_model, worker_model = _models(plan=NORMAL_PLAN)
    compiled = _graph(
        manager_model, worker_model, tmp_path, make_checkpointer(), human_review_enabled=False
    )
    config = run_config(3, 8, "run-done")
    compiled.invoke(initial_state("t", human_review_enabled=False), config)

    assert pending_review(compiled, config) is False


# ---------------------------------------------------------------------------
# submit_decision + resume
# ---------------------------------------------------------------------------


def test_approve_then_resume_done(tmp_path: Path) -> None:
    compiled, manager_model, worker_model, config = _paused(tmp_path)

    submit_decision(compiled, config, approved=True)
    state = resume(compiled, config)

    assert state["status"] == "done"
    assert state["review_approved"] is True
    assert worker_model.calls == 2
    assert manager_model.calls == 2
    assert pending_review(compiled, config) is False


def test_reject_then_resume_rejected(tmp_path: Path) -> None:
    """approved=False без feedback: решение подано, но маршрут -> reject_node.

    route_after_human: непустой feedback -> rework; иначе approved -> worker;
    иначе reject. ``approved=False`` и пустой feedback дают reject.
    """
    compiled, manager_model, worker_model, config = _paused(tmp_path)

    submit_decision(compiled, config, approved=False)
    state = resume(compiled, config)

    assert state["status"] == "rejected"
    assert worker_model.calls == 0
    assert manager_model.calls == 1, "final_review на отказе не вызывается"


def test_feedback_then_resume_rework(tmp_path: Path) -> None:
    """feedback -> rework_node: одна ревизия, Рабочий получает фидбек."""
    compiled, _, worker_model, config = _paused(tmp_path)

    submit_decision(compiled, config, approved=True, feedback="ПОПРАВЬ-ЭТО")
    state = resume(compiled, config)

    assert state["status"] == "done"
    assert state["revision_count"] == 1
    first_rework_prompt = "".join(str(m.content) for m in worker_model.call_log[0])
    assert "ПОПРАВЬ-ЭТО" in first_rework_prompt
    assert "HUMAN_FEEDBACK" in first_rework_prompt


def test_resume_without_decision_rejects(tmp_path: Path) -> None:
    """Без решения resume всё равно выполняется: route_after_human -> reject."""
    compiled, _, worker_model, config = _paused(tmp_path)

    state = resume(compiled, config)

    assert state["status"] == "rejected"
    assert worker_model.calls == 0


def test_submit_decision_without_pause_raises(tmp_path: Path) -> None:
    """Нет паузы -> ValueError, состояние не изменилось."""
    manager_model, worker_model = _models(plan=NORMAL_PLAN)
    compiled = _graph(
        manager_model, worker_model, tmp_path, make_checkpointer(), human_review_enabled=False
    )
    config = run_config(3, 8, "run-nopause")
    before = compiled.invoke(initial_state("t", human_review_enabled=False), config)

    with pytest.raises(ValueError, match="не ждёт решения"):
        submit_decision(compiled, config, approved=True)

    after = compiled.get_state(config).values
    assert after["review_approved"] is False, "состояние не должно меняться"
    assert after["human_feedback"] is None
    assert after["status"] == before["status"]


def test_submit_decision_sets_next_to_worker(tmp_path: Path) -> None:
    """as_node=human_review_node: next становится ('worker_node',) ДО resume.

    Откат-проверка: без as_node next остался бы ('human_review_node',) —
    маршрутизация случилась бы только на invoke(None).
    """
    compiled, _, _worker, config = _paused(tmp_path)
    assert compiled.get_state(config).next == (human_review_node,)

    submit_decision(compiled, config, approved=True)

    assert compiled.get_state(config).next == ("worker_node",)
    assert compiled.get_state(config).values["review_approved"] is True


# ---------------------------------------------------------------------------
# Перезапуск процесса: другой compiled, тот же checkpointer и thread_id
# ---------------------------------------------------------------------------


def test_resume_from_second_compiled_instance_in_same_process(tmp_path: Path) -> None:
    """Resume работает через ВТОРОЙ compiled в том же процессе.

    Настоящий перезапуск процесса (файл БД открывается заново) проверяется
    в tests/test_checkpointer.py::test_sqlite_resume_survives_process_restart
    на реальном SqliteSaver.
    """
    """Имитация перезапуска: новый build_graph поверх того же checkpointer."""
    saver = make_checkpointer()
    compiled, _, _worker, config = _paused(tmp_path, checkpointer=saver, thread_id="shared")
    assert pending_review(compiled, config) is True

    # Новый «процесс»: другие модели и другой CompiledStateGraph.
    manager_model, worker_model = _models()
    restarted = _graph(manager_model, worker_model, tmp_path, saver)

    assert pending_review(restarted, config) is True, "пауза пережила пересборку"
    submit_decision(restarted, config, approved=True)
    state = resume(restarted, config)

    assert state["status"] == "done"
    assert worker_model.calls == 2
