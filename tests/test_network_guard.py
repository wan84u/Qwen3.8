"""Тесты сетевой герметичности (ЭТАП 2, п. 2.6): сам тест фикстур."""

from __future__ import annotations

import socket

import pytest


def test_network_is_blocked_in_default_tests() -> None:
    """Autouse no_real_network: DNS-решение падает с понятной ошибкой."""
    with pytest.raises(AssertionError, match="no_real_network"):
        socket.getaddrinfo("example.invalid", 443)


def test_tcp_connect_is_blocked() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(AssertionError, match="no_real_network"):
            sock.connect(("127.0.0.1", 1))
    finally:
        sock.close()


@pytest.mark.live
def test_live_marker_disables_guard() -> None:
    """Тест с маркером live не блокируется; по умолчанию пропускается."""
    # localhost резолвится без сети (hosts-файл) — этого достаточно, чтобы
    # убедиться, что заглушка не активна.
    info = socket.getaddrinfo("localhost", 0, socket.AF_INET, socket.SOCK_STREAM)
    assert info
