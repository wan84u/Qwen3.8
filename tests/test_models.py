"""Тесты ``app/agents/models.py``: список моделей ``GET {BASE_URL}/models``.

Сети НЕТ: ``fetch_models`` принимает ``opener`` — подменяем его фейком с той же
сигнатурой. Проверяется то, что видно снаружи: URL, заголовок авторизации,
разбор обеих форм ответа, точные тексты ошибок и — отдельно — что значение
ключа НИКОГДА не попадает в текст ошибки.
"""

from __future__ import annotations

import io
import json
import urllib.error
from collections.abc import Callable
from email.message import Message
from typing import Any

import pytest

from app.agents.models import (
    LIST_TIMEOUT_SECONDS,
    ModelList,
    ModelsError,
    _error_body,
    fetch_models,
    models_url,
    parse_model_ids,
    suggestions,
)

KEY = "secret-key-value"
BASE = "https://proxy.example/v1"
MANAGER = "claude-sonnet-5.5"
WORKER = "deepseek-v4.1-flash-1017"


class _Response:
    """Минимальный ответ для фейкового opener (контекстный менеджер + read)."""

    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self) -> Any:
        return self._payload


def _opener(payload: Any, calls: list[dict[str, Any]] | None = None) -> Callable[..., Any]:
    """Фейковый urlopen: запоминает запрос/таймаут, отдаёт заданный payload."""

    def open_url(request: Any, timeout: float = 0.0) -> _Response:
        if calls is not None:
            calls.append({"request": request, "timeout": timeout})
        return _Response(payload)

    return open_url


def _http_error(code: int, reason: str, body: bytes | None) -> urllib.error.HTTPError:
    """HTTPError с корректными типами (hdrs обязателен — mypy strict)."""
    return urllib.error.HTTPError(
        "https://proxy.example/v1/models",
        code,
        reason,
        Message(),
        io.BytesIO(body) if body is not None else None,
    )


def _listing(models: tuple[str, ...] = (MANAGER, WORKER), *, base: str = BASE) -> ModelList:
    return ModelList(url=models_url(base), models=models, manager=MANAGER, worker=WORKER)


# ------------
# models_url
# ------------


def test_models_url_appends_models_and_keeps_v1() -> None:
    """BASE_URL + /models; суффикс /v1 не добавляется и не убирается."""
    assert models_url("https://proxy.example/v1") == "https://proxy.example/v1/models"
    assert models_url("https://proxy.example") == "https://proxy.example/models"


def test_models_url_does_not_double_slash() -> None:
    """Завершающий слеш не даёт «//models»."""
    assert models_url("https://proxy.example/v1/") == "https://proxy.example/v1/models"


# ------------
# parse_model_ids
# ------------


def test_parse_model_ids_openai_shape() -> None:
    """Форма {'object': 'list', 'data': [{'id': ...}]}: ID сортируются."""
    raw = json.dumps(
        {"object": "list", "data": [{"id": "b-model"}, {"id": "a-model", "object": "model"}]}
    ).encode()
    assert parse_model_ids(raw) == ("a-model", "b-model")


def test_parse_model_ids_accepts_bare_list_and_strings() -> None:
    """Голый список принимается; строки вместо объектов — тоже."""
    raw = json.dumps([{"id": "x"}, "y-model", {"id": "x"}]).encode()
    assert parse_model_ids(raw) == ("x", "y-model")


def test_parse_model_ids_skips_empty_and_non_string_ids() -> None:
    """Пустые/нестроковые id пропускаются; пробелы вокруг id срезаются."""
    raw = json.dumps({"data": [{"id": " ok-model "}, {"id": ""}, {"id": 5}, {}, {"id": None}]})
    assert parse_model_ids(raw) == ("ok-model",)


def test_parse_model_ids_rejects_broken_json() -> None:
    """:class:`ModelsError` (а не молчаливый пустой список) на битом JSON."""
    with pytest.raises(ModelsError, match="не JSON"):
        parse_model_ids(b"{not json")


@pytest.mark.parametrize("payload", ["42", '{"object": "list"}', '{"data": "x"}'])
def test_parse_model_ids_rejects_unexpected_shape(payload: str) -> None:
    """Нет списка 'data' -> ModelsError с явным текстом."""
    with pytest.raises(ModelsError, match="формат ответа"):
        parse_model_ids(payload)


def test_parse_model_ids_rejects_no_ids() -> None:
    """Список из пустых id — не «моделей нет», а ошибка формата."""
    with pytest.raises(ModelsError, match="ни одного непустого id"):
        parse_model_ids(b'{"data": [{"id": ""}]}')


# ------------
# fetch_models: запрос, разбор, ошибки
# ------------


def test_fetch_models_sends_authorized_get_and_returns_listing() -> None:
    """URL, Bearer-заголовок, таймаут из аргумента и сверка ID из настроек."""
    calls: list[dict[str, Any]] = []
    raw = json.dumps({"data": [{"id": WORKER}, {"id": MANAGER}, {"id": "zzz"}]}).encode()

    listing = fetch_models(
        base_url=BASE,
        api_key=KEY,
        manager=MANAGER,
        worker=WORKER,
        timeout=7.5,
        opener=_opener(raw, calls),
    )

    assert listing.url == "https://proxy.example/v1/models"
    assert listing.models == (MANAGER, WORKER, "zzz")
    assert listing.manager == MANAGER
    assert listing.worker == WORKER
    request = calls[0]["request"]
    assert calls[0]["timeout"] == 7.5
    assert request.get_method() == "GET"
    assert request.full_url == "https://proxy.example/v1/models"
    assert request.get_header("Authorization") == f"Bearer {KEY}"


def test_fetch_models_uses_default_timeout() -> None:
    """По умолчанию — LIST_TIMEOUT_SECONDS, а не бесконечное ожидание."""
    calls: list[dict[str, Any]] = []
    raw = json.dumps({"data": [{"id": MANAGER}]}).encode()

    fetch_models(
        base_url=BASE,
        api_key=KEY,
        manager=MANAGER,
        worker=WORKER,
        opener=_opener(raw, calls),
    )

    assert calls[0]["timeout"] == LIST_TIMEOUT_SECONDS


def test_fetch_models_http_error_has_no_key_in_message() -> None:
    """HTTP-ошибка -> ModelsError с кодом и телом, но БЕЗ значения ключа."""

    def open_url(request: Any, timeout: float = 0.0) -> _Response:
        raise _http_error(401, "Unauthorized", b'{"error": "invalid api key"}')

    with pytest.raises(ModelsError) as excinfo:
        fetch_models(base_url=BASE, api_key=KEY, manager=MANAGER, worker=WORKER, opener=open_url)

    message = str(excinfo.value)
    assert "HTTP 401" in message
    assert "invalid api key" in message
    assert KEY not in message, "значение ключа не должно попадать в текст ошибки"
    assert "https://proxy.example/v1/models" in message


def test_fetch_models_http_error_body_is_truncated_and_single_line() -> None:
    """Тело ошибки сжимается в одну строку и обрезается (не заливает консоль)."""
    body = ("первая строка\nвторая строка " + "x" * 500).encode()

    def open_url(request: Any, timeout: float = 0.0) -> _Response:
        raise _http_error(502, "Bad Gateway", body)

    with pytest.raises(ModelsError) as excinfo:
        fetch_models(base_url=BASE, api_key=KEY, manager=MANAGER, worker=WORKER, opener=open_url)

    message = str(excinfo.value)
    assert "\n" not in message
    assert len(message) < 500
    assert "[Errno" not in message and "Errno 126" not in message


def test_fetch_models_http_error_without_readable_body() -> None:
    """Тело может быть недоступно (fp=None) — код и reason всё равно есть."""

    def open_url(request: Any, timeout: float = 0.0) -> _Response:
        raise _http_error(404, "Not Found", None)

    with pytest.raises(ModelsError) as excinfo:
        fetch_models(base_url=BASE, api_key=KEY, manager=MANAGER, worker=WORKER, opener=open_url)

    message = str(excinfo.value)
    assert "HTTP 404" in message
    assert "Not Found" in message


def test_error_body_survives_unreadable_body() -> None:
    """Тело уже прочитано/закрыто -> пустая строка, а не падение раннера."""

    class _BrokenError(urllib.error.HTTPError):
        def read(self, n: int = -1) -> bytes:
            raise OSError("stream closed")

    exc = _BrokenError("https://proxy.example/v1/models", 500, "Server Error", Message(), None)

    assert _error_body(exc) == ""


def test_fetch_models_network_failure() -> None:
    """URLError/таймаут (наследник OSError) -> ModelsError «сеть недоступна»."""

    def open_url(request: Any, timeout: float = 0.0) -> _Response:
        raise urllib.error.URLError("timed out")

    with pytest.raises(ModelsError, match="сеть недоступна"):
        fetch_models(base_url=BASE, api_key=KEY, manager=MANAGER, worker=WORKER, opener=open_url)


def test_fetch_models_rejects_non_bytes_payload() -> None:
    """Ответ не bytes/str -> понятная ошибка типа, а не падение в json.loads."""
    with pytest.raises(ModelsError, match="неожиданный тип ответа"):
        fetch_models(
            base_url=BASE,
            api_key=KEY,
            manager=MANAGER,
            worker=WORKER,
            opener=_opener(object()),
        )


# -------------------
# ModelList: сверка настроек и подсказки
# ------------


def test_model_list_reports_missing_ids() -> None:
    """missing — только те ID из настроек, которых в списке НЕТ."""
    assert _listing().missing == ()
    assert _listing((WORKER, "other")).missing == (MANAGER,)
    assert _listing(("other",)).missing == (MANAGER, WORKER)


def test_model_list_has_is_exact_match() -> None:
    """Точное совпадение, регистр значим (ID так и передаётся в API)."""
    listing = _listing((MANAGER,))
    assert listing.has(MANAGER) is True
    assert listing.has(MANAGER.upper()) is False


def test_model_list_to_json_contains_roles_and_count() -> None:
    """--json: url/count/models/roles с флагом found; ключа API здесь нет."""
    payload = _listing().to_json()
    assert payload["url"] == "https://proxy.example/v1/models"
    assert payload["count"] == 2
    assert payload["models"] == [MANAGER, WORKER]
    assert payload["roles"]["manager"] == {"id": MANAGER, "found": True}
    assert payload["roles"]["worker"] == {"id": WORKER, "found": True}
    assert KEY not in json.dumps(payload)


def test_suggestions_match_by_first_fragment() -> None:
    """«claude-sonnet-5.5» -> похожие ID каталога по фрагменту «claude»."""
    models = ("anthropic/claude-opus-5", "deepseek-v4.1-flash-1017", "anthropic/claude-haiku-4")

    assert suggestions("claude-sonnet-5.5", models) == (
        "anthropic/claude-opus-5",
        "anthropic/claude-haiku-4",
    )


def test_suggestions_fall_back_to_second_fragment() -> None:
    """Первый фрагмент не нашёлся — пробуем следующий («sonnet»)."""
    models = ("vendor/sonnet-x", "other/model")
    assert suggestions("claude-sonnet-5.5", models) == ("vendor/sonnet-x",)


def test_suggestions_respect_limit_and_return_empty() -> None:
    """Ограничение количества и пустой результат, когда похожих нет."""
    many = tuple(f"claude-{n}" for n in range(20))
    assert len(suggestions("claude-sonnet-5.5", many)) == 8
    assert suggestions("glm-5.3-flash:free", ("deepseek-v4",)) == ()
    # Короткие фрагменты (< 3 символов) подсказок не дают: они цепляют всё.
    assert suggestions("ab-cd", ("zzz",)) == ()

    short = ("zzz",)
    assert suggestions("a-b", short) == ()


def test_model_list_suggestions_delegates() -> None:
    """ModelList.suggestions — та же эвристика, применённая к своим ID."""
    listing = _listing(("anthropic/claude-opus-5",))
    assert listing.suggestions(MANAGER) == ("anthropic/claude-opus-5",)
