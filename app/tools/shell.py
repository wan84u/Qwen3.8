"""Shell-инструмент (ЭТАП 3): заглушка, реальный прогон — этап 6.

``RunInSandboxTool`` — подкласс ``BaseTool``, который сейчас всегда
бросает ``NotImplementedError`` с понятным текстом: реальный запуск
скриптов происходит ТОЛЬКО в Docker-песочнице (``app/sandbox/runner.py``,
этап 6), а без Docker-демона раннер отказывает (fail closed).

ОБОСНОВАНИЕ risk_class (решение 3.3', зафиксировано в HANDOFF):
  * ``risk_class="local_write"`` — исполнение идёт только в Docker с
    ``--network none`` (сегрегация от сети), read-only rootfs и лимитами
    памяти/CPU; без Docker раннер отказывает (fail closed). Внешнего
    эффекта у инструмента НЕТ: ни сети, ни записи вне песочницы.
  * ``requires_network=False`` — сеть не нужна: и вызов, и исполнение
    локальные (Docker-демон локальный).
  * ``risk_class="external_write"`` и ``"paid"`` зарезервированы за
    инструментами с реальным внешним эффектом (сеть, оплата).
  * Если ``app/sandbox/runner.py`` (этап 6) изменит модель изоляции —
    риск пересматривается.

Ограничения зависимостей (acyclic): ``app.tools.shell`` НЕ импортирует
``app.graph`` / ``app.agents`` / ``app.sandbox`` — sandbox/runner
придёт на этапе 6, и tools -> sandbox допустимо, но не сейчас.
"""

from __future__ import annotations

from pathlib import Path

from langchain_core.tools import BaseTool

from app.state import RiskClass

__all__ = ["RunInSandboxTool", "SHELL_STUB_REASON"]

#: Текст, который бросает заглушка (тест проверяет наличие этой фразы).
SHELL_STUB_REASON = (
    "RunInSandboxTool: исполнение в песочнице (Docker, --network none, ro rootfs) "
    "будет реализовано в app/sandbox/runner.py на этапе 6; без Docker раннер "
    "отказывается (fail closed). Сейчас — заглушка, external эффектов нет."
)


class RunInSandboxTool(BaseTool):
    """Заглушка: реальный прогон в Docker — этап 6.

    ``risk_class="local_write"`` / ``requires_network=False`` — см. модуль.
    """

    name: str = "run_in_sandbox"
    description: str = (
        "Execute a script inside the Docker sandbox "
        "(stage 6 stub; raises NotImplementedError for now)."
    )
    risk_class: RiskClass = "local_write"
    requires_network: bool = False
    work_dir: Path

    def _run(self, command: str, timeout: float | None = None) -> str:
        raise NotImplementedError(SHELL_STUB_REASON)
