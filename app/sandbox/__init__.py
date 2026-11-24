"""Песочница: изолированный запуск сгенерированных скриптов ТОЛЬКО в Docker.

Реализация — :class:`app.sandbox.runner.DockerRunner` (``--network none``,
read-only rootfs, лимиты памяти/CPU/pids, рабочая директория смонтирована ro).
Fallback-исполнения на хосте (subprocess + rlimits) НЕТ и не планируется:
если Docker недоступен, раннер бросает
:class:`app.sandbox.protocol.SandboxUnavailableError` (fail closed), а узел
графа переводит прогон в ``needs_manual_review`` — «тихой деградации» до
неизолированного запуска не происходит.

Контракт (``SandboxResult`` / ``SandboxRunner`` / ``SandboxUnavailableError``)
живёт в :mod:`app.sandbox.protocol` и от Docker не зависит.
"""

from __future__ import annotations

from app.sandbox.protocol import SandboxResult, SandboxRunner, SandboxUnavailableError
from app.sandbox.runner import DockerRunner, make_runner

__all__ = [
    "DockerRunner",
    "SandboxResult",
    "SandboxRunner",
    "SandboxUnavailableError",
    "make_runner",
]
