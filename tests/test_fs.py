"""Тесты файловых инструментов (ЭТАП 3, 3.2 / 3.6).

Всё внутри ``tmp_path`` как work_dir (тесты не трогают реальный workspace).
Проверяем: чтение/запись/список, выход за корень (``..``, абсолютный путь,
``C:foo``, управляющие символы) -> ``ToolException``, обрезка размера
(READ_CHAR_LIMIT), создание поддиректорий, создание отсутствующего work_dir,
лимит LIST_MAX_ENTRIES.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

import pytest
from langchain_core.tools import ToolException

from app.tools.fs import (
    LIST_MAX_ENTRIES,
    READ_CHAR_LIMIT,
    READ_TRUNCATION_MARKER,
    ListFilesTool,
    ReadFileTool,
    WriteFileTool,
)


@pytest.fixture()
def work_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "workspace"
    directory.mkdir()
    return directory


def test_write_creates_subdirs_and_returns_size(work_dir: Path) -> None:
    tool = WriteFileTool(work_dir=work_dir)
    out = json.loads(tool.invoke({"path": "sub/dir/file.txt", "content": "hello"}))
    assert out["path"] == "sub/dir/file.txt"
    assert out["bytes"] == len(b"hello")
    assert (work_dir / "sub" / "dir" / "file.txt").read_text() == "hello"


# ---------------------------------------------------------------------------
# ЭТАП 10.1: sha256 артефакта
# ---------------------------------------------------------------------------


def test_write_returns_sha256_of_content(work_dir: Path) -> None:
    """write_file возвращает sha256 от ТОГО ЖЕ содержимого, что записал (10.1)."""
    import hashlib

    tool = WriteFileTool(work_dir=work_dir)
    out = json.loads(tool.invoke({"path": "main.py", "content": "print(1)\n"}))
    assert out["sha256"] == hashlib.sha256(b"print(1)\n").hexdigest()


def test_write_sha256_differs_for_different_content(work_dir: Path) -> None:
    """Разное содержимое — разные хеши; повторная запись обновляет хеш (10.1)."""
    import hashlib

    tool = WriteFileTool(work_dir=work_dir)
    first = json.loads(tool.invoke({"path": "a.py", "content": "one"}))
    second = json.loads(tool.invoke({"path": "a.py", "content": "two"}))
    assert first["sha256"] != second["sha256"]
    assert second["sha256"] == hashlib.sha256(b"two").hexdigest()


def test_read_returns_content(work_dir: Path) -> None:
    (work_dir / "a.txt").write_text("привет", encoding="utf-8")
    out = json.loads(ReadFileTool(work_dir=work_dir).invoke({"path": "a.txt"}))
    assert out["content"] == "привет"
    assert out["chars"] == len("привет")
    assert out["truncated"] is False


def test_read_truncates_with_marker(work_dir: Path) -> None:
    big = "x" * (READ_CHAR_LIMIT + 1000)
    (work_dir / "big.txt").write_text(big)
    out = json.loads(ReadFileTool(work_dir=work_dir).invoke({"path": "big.txt"}))
    assert out["truncated"] is True
    assert out["chars"] == len(big)
    assert len(out["content"]) == READ_CHAR_LIMIT
    assert out["content"].endswith(READ_TRUNCATION_MARKER)
    assert out["content"][:10] == "x" * 10


def test_read_missing_file_raises_tool_exception(work_dir: Path) -> None:
    with pytest.raises(ToolException, match="cannot read"):
        ReadFileTool(work_dir=work_dir).invoke({"path": "nope.txt"})


@pytest.mark.parametrize(
    "bad_path",
    [
        "..",
        "../secret.txt",
        "a/../../secret.txt",
        "/etc/passwd",
        "\\windows\\system32",
        "C:foo",
        "C:\\evil",
        "a.txt:stream",
        "a\x00b",
        "  ",
    ],
)
def test_path_escape_rejected(work_dir: Path, bad_path: str) -> None:
    """Выход за корень: ToolException с читаемым текстом (3.6)."""
    for tool in (
        ReadFileTool(work_dir=work_dir),
        WriteFileTool(work_dir=work_dir),
        ListFilesTool(work_dir=work_dir),
    ):
        try:
            if isinstance(tool, ReadFileTool):
                tool.invoke({"path": bad_path})
            elif isinstance(tool, WriteFileTool):
                tool.invoke({"path": bad_path, "content": "x"})
            else:
                tool.invoke({"pattern": bad_path})
        except ToolException as exc:
            msg = str(exc)
            assert "forbidden" in msg or "non-empty" in msg, msg
        else:
            raise AssertionError(f"{type(tool).__name__} allowed {bad_path!r}")


def test_write_outside_root_does_not_touch_outside(work_dir: Path, tmp_path: Path) -> None:
    """Даже при обходе валидатора запись вне work_dir невозможна."""
    (tmp_path / "outside.txt").write_text("x")
    tool = WriteFileTool(work_dir=work_dir)
    with contextlib.suppress(ToolException):
        tool.invoke({"path": "../outside.txt", "content": "pwned"})
    assert (tmp_path / "outside.txt").read_text() == "x"  # не перезаписано


def test_list_glob_and_recursive(work_dir: Path) -> None:
    (work_dir / "a.py").write_text("")
    (work_dir / "b.txt").write_text("")
    (work_dir / "sub").mkdir()
    (work_dir / "sub" / "c.py").write_text("")

    flat = json.loads(
        ListFilesTool(work_dir=work_dir).invoke({"pattern": "*.py", "recursive": False})
    )
    assert flat["files"] == ["a.py"]
    assert flat["count"] == 1 and flat["truncated"] is False

    rec = json.loads(
        ListFilesTool(work_dir=work_dir).invoke({"pattern": "*.py", "recursive": True})
    )
    assert sorted(rec["files"]) == ["a.py", "sub/c.py"]


def test_list_limit_and_truncation_flag(work_dir: Path) -> None:
    for i in range(LIST_MAX_ENTRIES + 5):
        (work_dir / f"f{i:03d}.txt").write_text("")
    out = json.loads(
        ListFilesTool(work_dir=work_dir).invoke({"pattern": "*.txt", "recursive": False})
    )
    assert out["count"] == LIST_MAX_ENTRIES
    assert out["truncated"] is True
    assert len(out["files"]) == LIST_MAX_ENTRIES


def test_work_dir_created_if_missing(tmp_path: Path) -> None:
    missing = tmp_path / "not_yet" / "created"
    WriteFileTool(work_dir=missing).invoke({"path": "x.txt", "content": "y"})
    assert (missing / "x.txt").read_text() == "y"


def test_tools_are_basetool_with_risk_metadata(work_dir: Path) -> None:
    """Риск-классы инструментов: read_only для чтения/списка, local_write
    для записи; requires_network=False у всех (решение 3.2)."""
    assert ReadFileTool(work_dir=work_dir).risk_class == "read_only"
    assert ListFilesTool(work_dir=work_dir).risk_class == "read_only"
    assert WriteFileTool(work_dir=work_dir).risk_class == "local_write"
    for tool in (
        ReadFileTool(work_dir=work_dir),
        WriteFileTool(work_dir=work_dir),
        ListFilesTool(work_dir=work_dir),
    ):
        assert tool.requires_network is False
        assert tool.name in ("read_file", "write_file", "list_files")
