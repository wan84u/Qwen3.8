"""Файловые инструменты Рабочего (ЭТАП 3): только внутри ``work_dir``.

``ReadFileTool`` / ``WriteFileTool`` / ``ListFilesTool`` — подклассы
``langchain_core.tools.BaseTool`` (выбор по установленной версии
langchain-core 1.7.6: сигнатура subclass/``_run`` + pydantic-поля
``work_dir``/``risk_class``/``requires_network`` проверены импортом;
входная схема строится только из сигнатуры ``_run``).

Правила путей — ЕДИНЫЙ источник: ``app.state.check_relative_path``
(импортируем, не дублируем): относительный путь; не абсолютный
(``/``, ``\\``); без ``".."``-сегментов; без двоеточий (ловит ``C:foo``,
NTFS-alternate streams); без управляющих символов (ord < 32).
``ValueError`` хелпера конвертируется в ``ToolException`` — для модели
ошибка вызова инструментов, а не крах графа. Корень ``work_dir`` приходит
из ``config`` (абсолютный путь, резолвится в ``Settings._resolve_paths``).

``work_dir`` создаётся при первом обращении, если отсутствует.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from langchain_core.tools import BaseTool, ToolException

from app.state import RiskClass, check_relative_path

__all__ = [
    "READ_CHAR_LIMIT",
    "LIST_MAX_ENTRIES",
    "ReadFileTool",
    "WriteFileTool",
    "ListFilesTool",
]

# ---------------------------------------------------------------------------
# Константы лимитов (не поля Settings: это свойства ИСПОЛНЕНИЯ, а не
# конфигурации прогона; настраиваются только кодом — осознанно).
# ---------------------------------------------------------------------------

#: Максимум символов, возвращаемых ReadFileTool (с маркером обрезки).
READ_CHAR_LIMIT = 64000
#: Маркер обрезки содержимого при превышении READ_CHAR_LIMIT.
READ_TRUNCATION_MARKER = "…[truncated]"
#: Максимум записей, возвращаемых ListFilesTool.
LIST_MAX_ENTRIES = 100
#: Риск-классы файловых инструментов (решение (б) / 3.2):
#: чтение/список — read_only; запись — local_write. Сети нет у всех.
_FS_READ_RISK: RiskClass = "read_only"
_FS_WRITE_RISK: RiskClass = "local_write"


def _validate_relative_path(name: str, value: str) -> str:
    """Правила ``app.state.check_relative_path`` (единый источник).

    ``ValueError`` хелпера конвертируется в :class:`ToolException`:
    для модели это читаемый отказ вызова, а не исключение графа.
    """
    try:
        return check_relative_path(name, value)
    except ValueError as exc:
        raise ToolException(str(exc)) from exc


def _resolve_in_work_dir(work_dir: Path, name: str, value: str) -> Path:
    """Проверяет путь (см. :func:`_validate_relative_path`) и резолвит от work_dir.

    Создаёт work_dir, если его нет (тест «work_dir не существует -> создаётся»).
    """
    _validate_relative_path(name, value)
    work_dir.mkdir(parents=True, exist_ok=True)
    resolved = (work_dir / value).resolve()
    # Двойная страховка (символические ссылки / экзотные формы):
    # итоговый путь обязан лежать внутри work_dir.
    if not resolved.is_relative_to(work_dir.resolve()):
        raise ToolException(f"{name}: resolved path escapes work_dir: {value!r}")
    return resolved


class ReadFileTool(BaseTool):
    """Читает файл из ``work_dir`` и возвращает содержимое (с обрезкой)."""

    name: str = "read_file"
    description: str = (
        "Read a text file from the working directory and return its content "
        f"(max {READ_CHAR_LIMIT} chars, truncated with a marker)."
    )
    risk_class: RiskClass = _FS_READ_RISK
    requires_network: bool = False
    work_dir: Path

    def _run(self, path: str) -> str:
        target = _resolve_in_work_dir(self.work_dir, "read_file.path", path)
        try:
            content = target.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            # fail closed: только UTF-8, бинарного режима нет
            raise ToolException(f"read_file: {path!r} is not valid UTF-8: {exc}") from exc
        except OSError as exc:
            raise ToolException(f"read_file: cannot read {path!r}: {exc}") from exc
        total = len(content)
        if total > READ_CHAR_LIMIT:
            content = (
                content[: READ_CHAR_LIMIT - len(READ_TRUNCATION_MARKER)] + READ_TRUNCATION_MARKER
            )
        return json.dumps(
            {
                "path": path,
                "chars": total,
                "truncated": total > READ_CHAR_LIMIT,
                "content": content,
            },
            ensure_ascii=False,
        )


class WriteFileTool(BaseTool):
    """Пишет файл в ``work_dir`` (создаёт поддиректории, перезаписывает)."""

    name: str = "write_file"
    description: str = (
        "Write text content to a file inside the working directory; "
        "parent directories are created; existing files are overwritten."
    )
    risk_class: RiskClass = _FS_WRITE_RISK
    requires_network: bool = False
    work_dir: Path

    def _run(self, path: str, content: str) -> str:
        target = _resolve_in_work_dir(self.work_dir, "write_file.path", path)
        if target.is_dir():
            raise ToolException(f"write_file: {path!r} is a directory, not a file")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Хеш считаем от ТОГО ЖЕ содержимого, что пишем (этап 10.1):
            # это снимок содержимого в момент записи, а не перечитывание файла.
            data = content.encode("utf-8")
            digest = hashlib.sha256(data).hexdigest()
            target.write_bytes(data)
        except OSError as exc:
            raise ToolException(f"write_file: cannot write {path!r}: {exc}") from exc
        size = target.stat().st_size
        return json.dumps({"path": path, "bytes": size, "sha256": digest}, ensure_ascii=False)


class ListFilesTool(BaseTool):
    """Список файлов в ``work_dir`` по glob (не более ``LIST_MAX_ENTRIES``)."""

    name: str = "list_files"
    description: str = (
        "List files inside the working directory matching a glob pattern "
        f"(up to {LIST_MAX_ENTRIES} entries, relative POSIX paths)."
    )
    risk_class: RiskClass = _FS_READ_RISK
    requires_network: bool = False
    work_dir: Path
    max_entries: int = LIST_MAX_ENTRIES

    def _run(self, pattern: str, recursive: bool = False) -> str:
        _validate_relative_path("list_files.pattern", pattern)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        base = self.work_dir.resolve()
        glob_pattern = ("**/" + pattern if pattern else "**/*") if recursive else pattern
        try:
            matches = list(base.glob(glob_pattern))
        except (OSError, ValueError) as exc:
            raise ToolException(f"list_files: bad pattern {pattern!r}: {exc}") from exc
        files = sorted(p for p in matches if p.is_file())
        truncated = len(files) > self.max_entries
        shown = files[: self.max_entries]
        return json.dumps(
            {
                "pattern": pattern,
                "recursive": recursive,
                "count": len(shown),
                "truncated": truncated,
                "files": [p.relative_to(base).as_posix() for p in shown],
            },
            ensure_ascii=False,
        )
