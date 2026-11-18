"""Тесты статической проверки (ЭТАП 4A): check_scripts/unique_artifact_paths.

Чистый tmp_path, без сети и запуска кода. Форматы сообщений ошибок — 1:1 с
app/graph/static_check.py (зафиксированы в его докстринге).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.graph.static_check import FORBIDDEN_IMPORTS, check_scripts, unique_artifact_paths
from app.state import Artifact

CLEAN = "print('ok')\n"


def _write(work_dir: Path, name: str, content: str | bytes) -> None:
    data = content.encode("utf-8") if isinstance(content, str) else content
    target = work_dir / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def test_clean_script_no_errors(tmp_path: Path) -> None:
    _write(tmp_path, "a.py", CLEAN)
    assert check_scripts(tmp_path, ["a.py"], []) == []


def test_syntax_error_reports_line(tmp_path: Path) -> None:
    _write(tmp_path, "bad.py", "def f(:\n")
    errors = check_scripts(tmp_path, ["bad.py"], [])
    assert len(errors) == 1
    assert errors[0].startswith("bad.py:1: SyntaxError:")


def test_syntax_error_has_no_source_tail(tmp_path: Path) -> None:
    """4A-fix (2b): в сообщении нет хвоста '(<файл>, line N)' (только exc.msg)."""
    _write(tmp_path, "bad.py", "def f(:\n")
    errors = check_scripts(tmp_path, ["bad.py"], [])
    assert len(errors) == 1
    msg = errors[0]
    assert msg.startswith("bad.py:1: SyntaxError:")
    assert "(bad.py" not in msg
    assert ", line " not in msg


def test_null_byte_in_source(tmp_path: Path) -> None:
    # Имя без резервированного на Windows base-name 'nul' (nul.py — это
    # устройство NUL, is_file() == False). nullbyte.py — обычный файл.
    # Номер строки НЕ фиксируем: 3.11 — ValueError (line=0), 3.12 —
    # SyntaxError (line=1). Тест валиден для обоих.
    _write(tmp_path, "nullbyte.py", "x = 1\0\n")
    errors = check_scripts(tmp_path, ["nullbyte.py"], [])
    assert len(errors) == 1
    msg = errors[0]
    assert msg.startswith("nullbyte.py:")
    assert "SyntaxError:" in msg
    assert "null bytes" in msg


def test_ast_parse_recursion_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """RecursionError от ast.parse -> '<path>:0: SyntaxError: ...'."""
    _write(tmp_path, "r.py", CLEAN)

    def boom(*args: object, **kwargs: object) -> object:
        raise RecursionError("too deep")

    # Строковая форма: mypy strict не видит неявный экспорт sc.ast.
    monkeypatch.setattr("app.graph.static_check.ast.parse", boom)
    assert check_scripts(tmp_path, ["r.py"], []) == ["r.py:0: SyntaxError: too deep"]


def test_ast_parse_unexpected_error_does_not_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Любое иное исключение (RuntimeError) -> 'check error', наружу не уходит."""
    _write(tmp_path, "r.py", CLEAN)

    def boom(*args: object, **kwargs: object) -> object:
        raise RuntimeError("kaboom")

    monkeypatch.setattr("app.graph.static_check.ast.parse", boom)
    assert check_scripts(tmp_path, ["r.py"], []) == ["r.py: check error: RuntimeError: kaboom"]


def test_expected_missing_py_reported_once(tmp_path: Path) -> None:
    """4A-fix (2a): missing expected .py -> ровно одна ошибка (нет 'file not found')."""
    assert check_scripts(tmp_path, [], ["gone.py"]) == ["gone.py: expected artifact is missing"]


def test_expected_invalid_path_reported_once(tmp_path: Path) -> None:
    """4A-fix (2a): invalid expected path -> ровно одна ошибка (нет дубля)."""
    errors = check_scripts(tmp_path, [], ["../x.py"])
    assert len(errors) == 1
    assert errors[0].startswith("../x.py: invalid path:")


@pytest.mark.parametrize("mod", sorted(FORBIDDEN_IMPORTS))
@pytest.mark.parametrize(
    "form",
    ["import {m}", "import {m}.sub", "from {m} import f", "from {m}.sub import f"],
)
def test_forbidden_import_forms(tmp_path: Path, mod: str, form: str) -> None:
    src = form.format(m=mod)
    _write(tmp_path, "x.py", src + "\n")
    errors = check_scripts(tmp_path, ["x.py"], [])
    assert errors == [f"x.py:1: forbidden import '{mod}'"]


@pytest.mark.parametrize("mod", ["requests", "urllib.request", "os", "pathlib"])
def test_allowed_imports_pass(tmp_path: Path, mod: str) -> None:
    _write(tmp_path, "ok.py", f"import {mod}\n")
    assert check_scripts(tmp_path, ["ok.py"], []) == []


@pytest.mark.parametrize("src", ["from . import helper\n", "from .helper import f\n"])
def test_relative_imports_skipped(tmp_path: Path, src: str) -> None:
    _write(tmp_path, "pkg/mod.py", src)
    assert check_scripts(tmp_path, ["pkg/mod.py"], []) == []


def test_missing_expected_artifact(tmp_path: Path) -> None:
    errors = check_scripts(tmp_path, [], ["missing.txt"])
    assert errors == ["missing.txt: expected artifact is missing"]


def test_expected_artifact_present_is_ok(tmp_path: Path) -> None:
    _write(tmp_path, "out.txt", "data")
    assert check_scripts(tmp_path, [], ["out.txt"]) == []


def test_non_py_not_parsable_is_skipped(tmp_path: Path) -> None:
    _write(tmp_path, "data.txt", "\xff\x00 not python")
    assert check_scripts(tmp_path, ["data.txt"], []) == []


def test_non_py_expected_artifact_still_required(tmp_path: Path) -> None:
    assert check_scripts(tmp_path, [], ["nope.txt"]) == ["nope.txt: expected artifact is missing"]


def test_uppercase_py_checked(tmp_path: Path) -> None:
    _write(tmp_path, "UPPER.PY", "def f(:\n")
    errors = check_scripts(tmp_path, ["UPPER.PY"], [])
    assert len(errors) == 1 and errors[0].startswith("UPPER.PY:1: SyntaxError:")


def test_not_valid_utf8(tmp_path: Path) -> None:
    _write(tmp_path, "bin.py", b"\xff\xfe\x00\x01")
    assert check_scripts(tmp_path, ["bin.py"], []) == ["bin.py: not valid UTF-8"]


@pytest.mark.parametrize("path", ["../evil.py", "/etc/passwd.py", "C:foo.py", "a.txt:stream.py"])
def test_invalid_path_rejected(tmp_path: Path, path: str) -> None:
    """check_relative_path отклоняет путь ДО проверки существования."""
    errors = check_scripts(tmp_path, [path], [])
    assert len(errors) == 1
    assert errors[0].startswith(path + ": invalid path:")


def test_dotdot_path_invalid(tmp_path: Path) -> None:
    errors = check_scripts(tmp_path, ["../evil.py"], [])
    assert len(errors) == 1
    assert errors[0].startswith("../evil.py: invalid path:")


def test_outside_work_dir_via_resolve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Вторая страховка: путь, прошедший check_relative_path, но выходящий из
    work_dir по resolve (monkeypatch отключает только первую проверку)."""
    import app.graph.static_check as sc

    monkeypatch.setattr(sc, "check_relative_path", lambda name, value: value)
    errors = check_scripts(tmp_path, ["../evil.py"], [])
    assert errors == ["../evil.py: outside work_dir"]


def test_expected_artifact_resolve_oserror_does_not_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0.2: шаг (1) обёрнут в try — OSError из resolve() -> 'check error',
    наружу исключение НЕ уходит."""
    original_resolve = Path.resolve

    def boom(self: Path, **kwargs: object) -> Path:
        if self.name == "weird.txt":
            raise OSError("boom-resolve")
        return original_resolve(self, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "resolve", boom)
    errors = check_scripts(tmp_path, [], ["weird.txt"])
    assert errors == ["weird.txt: check error: OSError: boom-resolve"]


def test_file_not_found(tmp_path: Path) -> None:
    """Файл был в paths, но отсутствует на диске."""
    assert check_scripts(tmp_path, ["gone.py"], []) == ["gone.py: file not found"]


def test_file_deleted_after_listing(tmp_path: Path) -> None:
    _write(tmp_path, "tmp.py", CLEAN)
    target = tmp_path / "tmp.py"
    target.unlink()
    assert check_scripts(tmp_path, ["tmp.py"], []) == ["tmp.py: file not found"]


def test_error_order_files_then_lines(tmp_path: Path) -> None:
    """Ошибки по файлам в порядке paths; внутри файла — по возрастанию line."""
    _write(tmp_path, "b.py", "import socket\nprint(1)\nimport subprocess\n")
    _write(tmp_path, "a.py", "import socket\n")
    errors = check_scripts(tmp_path, ["b.py", "a.py"], [])
    assert errors == [
        "b.py:1: forbidden import 'socket'",
        "b.py:3: forbidden import 'subprocess'",
        "a.py:1: forbidden import 'socket'",
    ]


def test_union_paths_then_expected_no_dupes(tmp_path: Path) -> None:
    """Проверяются .py из объединения paths + expected без дублей."""
    _write(tmp_path, "dup.py", "import socket\n")
    errors = check_scripts(tmp_path, ["dup.py"], ["dup.py"])
    assert errors == ["dup.py:1: forbidden import 'socket'"]


def test_unique_artifact_paths_dedup_keeps_order() -> None:
    arts = [
        Artifact(path="a.py", action="created", size_bytes=1),
        Artifact(path="b.py", action="created", size_bytes=1),
        Artifact(path="a.py", action="modified", size_bytes=2),
    ]
    assert unique_artifact_paths(arts) == ["a.py", "b.py"]


def test_unique_artifact_paths_empty() -> None:
    assert unique_artifact_paths([]) == []


def test_forbidden_imports_is_exact_set() -> None:
    assert FORBIDDEN_IMPORTS == frozenset(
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
    # Сеть разрешена: requests/urllib в чёрном списке НЕТ.
    assert "requests" not in FORBIDDEN_IMPORTS
    assert "urllib" not in FORBIDDEN_IMPORTS
