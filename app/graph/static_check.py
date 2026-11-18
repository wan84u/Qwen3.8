"""Статическая проверка скриптов Рабочего (ЭТАП 4A).

Чистые функции: без запуска кода, без LLM, без Docker. Зависимости —
только stdlib и ``app.state`` (``check_relative_path`` — единый источник
правил путей, решение 3.2).

ЧТО ЛОВИТ И ЧТО НЕТ (эвристика, не изоляция):
  * Чёрный список импортов — явно опасные модули (см. FORBIDDEN_IMPORTS).
  * СЕТИ ``requests``/``urllib`` РАЗРЕШЕНЫ (сеть отрезает песочница:
    --network none, этап 6) — их блокировать бессмысленно.
  * ``eval``/``exec``/``__import__`` НЕ ловим: их можно собрать
    динамически, статически перехватить все формы невозможно; реальная
    изоляция — Docker-песочница (этап 6). Это осознанная эвристика.

Форматы сообщений ошибок (фиксируются тестами):
  * ``"<path>: expected artifact is missing"``
  * ``"<path>: invalid path: <msg>"``        (отклонён check_relative_path)
  * ``"<path>: outside work_dir"``
  * ``"<path>: file not found"``
  * ``"<path>: not valid UTF-8"``
  * ``"<path>:<line>: SyntaxError: <msg>"``  (line = 0, если неизвестна;
    msg = ``exc.msg`` — БЕЗ хвоста ``"(<файл>, line N)"``)
  * ``"<path>:<line>: forbidden import '<top>'"``
  * ``"<path>: check error: <ExcName>: <msg>"`` (страховка: на плохом
    пользовательском коде наружу исключение НЕ уходит)

4A-fix (дубли): expected-артефакт, по которому шаг (1) уже дал ошибку
(missing / invalid path), на шаге (2) НЕ проверяется повторно — ровно
одна ошибка на путь. Для .py только из ``paths`` поведение прежнее
(``"<path>: file not found"``).
"""

from __future__ import annotations

import ast
from collections.abc import Sequence
from pathlib import Path

from app.state import Artifact, check_relative_path

__all__ = ["FORBIDDEN_IMPORTS", "check_scripts", "unique_artifact_paths"]

#: Явно опасные импорты (top-level модуль, до первой точки). Сеть
#: requests/urllib в списке НЕТ (см. модуль). Относительные импорты
#: (level > 0) в список не попадают — они не выходят за пакет.
FORBIDDEN_IMPORTS: frozenset[str] = frozenset(
    {
        "subprocess",
        "socket",
        "ctypes",
        "pty",
        "winreg",
        "msvcrt",
        "multiprocessing",
        "ftplib",
        "smtplib",
        "telnetlib",
    }
)


def unique_artifact_paths(artifacts: Sequence[Artifact]) -> list[str]:
    """Пути артефактов без дублей, порядок первого появления."""
    seen: set[str] = set()
    result: list[str] = []
    for artifact in artifacts:
        if artifact.path not in seen:
            seen.add(artifact.path)
            result.append(artifact.path)
    return result


def _validate_path(work_dir: Path, work_root: Path, path: str) -> str | None:
    """Проверка пути: check_relative_path + разрешение внутри work_dir.

    Возвращает строку ошибки (None — путь допустим).
    """
    try:
        check_relative_path("check_scripts.path", path)
    except ValueError as exc:
        return f"{path}: invalid path: {exc}"
    if not (work_dir / path).resolve().is_relative_to(work_root):
        return f"{path}: outside work_dir"
    return None


def _check_one_file(work_dir: Path, work_root: Path, path: str) -> list[str]:
    """Один .py-файл: чтение, ast.parse, запрещённые импорты."""
    error = _validate_path(work_dir, work_root, path)
    if error is not None:
        return [error]
    target = (work_dir / path).resolve()
    if not target.is_file():
        return [f"{path}: file not found"]
    try:
        source = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return [f"{path}: not valid UTF-8"]
    except OSError as exc:
        return [f"{path}: check error: {type(exc).__name__}: {exc}"]

    try:
        tree = ast.parse(source, filename=path)
    except RecursionError as exc:
        # Вложенность: lineno нет — line = 0; текст — str(exc).
        return [f"{path}:0: SyntaxError: {exc}"]
    except SyntaxError as exc:
        # 4A-fix (2b): только exc.msg (без хвоста "(<файл>, line N)").
        line = exc.lineno or 0
        return [f"{path}:{line}: SyntaxError: {exc.msg or str(exc)}"]
    except ValueError as exc:
        # 3.11: null-байты в исходнике -> ValueError (str(exc) уже информативен).
        return [f"{path}:0: SyntaxError: {exc}"]

    bad: list[tuple[int, int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top in FORBIDDEN_IMPORTS:
                    bad.append((node.lineno, node.col_offset, top))
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                continue  # относительный импорт — не выходит за пакет
            top = (node.module or "").split(".")[0]
            if top in FORBIDDEN_IMPORTS:
                bad.append((node.lineno, node.col_offset, top))
    bad.sort()
    return [f"{path}:{line}: forbidden import '{top}'" for line, _, top in bad]


def check_scripts(
    work_dir: Path,
    paths: Sequence[str],
    expected_artifacts: Sequence[str],
) -> list[str]:
    """Статическая проверка; [] — ок, иначе список ошибок. Не бросает наружу.

    Порядок: (1) каждое expected-артефакт обязан быть файлом; (2) .py-файлы
    (регистронезависимо) из объединения ``paths`` + ``expected_artifacts``
    без дублей (порядок: paths, затем expected); ошибки по файлам в порядке
    обработки, внутри файла по возрастанию line.
    """
    work_root = work_dir.resolve()
    errors: list[str] = []
    # 4A-fix (2a): expected-артефакты, уже давшие ошибку на шаге (1)
    # (invalid path / missing), НЕ проверяются повторно на шаге (2) —
    # иначе их ошибка продублируется. .py только из paths (не expected)
    # сюда не попадает и ведёт себя как раньше ("file not found").
    reported: set[str] = set()

    # (1) expected-артефакты обязаны существовать как файлы.
    for path in expected_artifacts:
        try:
            error = _validate_path(work_dir, work_root, path)
            if error is not None:
                errors.append(error)
                reported.add(path)
                continue
            if not (work_dir / path).resolve().is_file():
                errors.append(f"{path}: expected artifact is missing")
                reported.add(path)
        except Exception as exc:  # noqa: BLE001 - resolve() на экзотическом пути (OSError)
            errors.append(f"{path}: check error: {type(exc).__name__}: {exc}")
            reported.add(path)

    # (2) .py из объединения без дублей (порядок: paths, затем expected);
    # уже отчитавшиеся на (1) пропускаются (reported).
    files: list[str] = []
    seen: set[str] = set()
    for path in [*paths, *expected_artifacts]:
        if path in seen:
            continue
        seen.add(path)
        if path in reported:
            continue
        if path.lower().endswith(".py"):
            files.append(path)

    for path in files:
        try:
            errors.extend(_check_one_file(work_dir, work_root, path))
        except Exception as exc:  # noqa: BLE001 - плохой код не роняет граф
            errors.append(f"{path}: check error: {type(exc).__name__}: {exc}")
    return errors
