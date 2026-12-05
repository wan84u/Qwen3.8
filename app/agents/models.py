"""Список моделей прокси: ``GET {BASE_URL}/models`` (hotfix после stage 8).

ЗАЧЕМ ЭТОТ МОДУЛЬ. ID моделей в проекте не угадываются, а берутся из списка:
доки провайдера прямо говорят, что полный перечень доступных ID отдаёт
``GET /v1/models``, и что при неверном/недоступном ID запрос падает. Живой
``doctor`` показал ровно такую ситуацию (502 у ``claude-sonnet-5.5`` при
рабочем ``deepseek-v4.1-flash-1017``), поэтому CLI даёт команду ``models``:
«что мой ключ реально может вызвать» — вместо перебора имён наугад.

ГРАНИЦЫ. Модуль нижний: только stdlib (``urllib``/``json``), без config, без
langchain, без ``app.graph``/``app.storage``. Базовый URL, ключ и таймаут
приходят аргументами — его можно использовать без графа и без настроек.
Ключ попадает ТОЛЬКО в заголовок ``Authorization`` и никогда не возвращается
в тексте ошибки (см. :class:`ModelsError`).

ФОРМАТ ОТВЕТА ``GET /v1/models`` (OpenAI-совместимый): ``{"object": "list",
"data": [{"id": "...", "object": "model", ...}, ...]}``. Парсер принимает и
голый список ``[{"id": ...}]``: провайдер — прокси, форматы у него уже
менялись, а падать из-за лишней обёртки незачем. Строки вместо объектов и
пустые ``id`` пропускаются: список — для человека, а не для валидации.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

__all__ = [
    "LIST_TIMEOUT_SECONDS",
    "ModelList",
    "ModelsError",
    "fetch_models",
    "models_url",
    "parse_model_ids",
    "suggestions",
]

#: Таймаут запроса списка (секунды). Список — лёгкий ответ, но прокси бывает
#: медленным; 20 с — компромисс между «не вешаться» и «не отвалиться зря».
LIST_TIMEOUT_SECONDS: float = 20.0

#: Сколько символов тела HTTP-ошибки показывать в сообщении.
_ERROR_BODY_LIMIT = 300

#: Сколько ближайших ID предлагать, если модель из настроек не найдена.
_SUGGESTION_LIMIT = 8


class ModelsError(RuntimeError):
    """Не удалось получить список моделей (сеть, HTTP, формат ответа).

    Текст ошибки собирается БЕЗ значения ключа: в него попадают только тип
    исключения, HTTP-код и обрезанное тело ответа.
    """


@dataclass(frozen=True, slots=True)
class ModelList:
    """Результат запроса списка: URL, ID моделей и роли-настройки.

    ``manager``/``worker`` — ID из настроек (для сверки: есть ли они в списке).
    """

    url: str
    models: tuple[str, ...]
    manager: str
    worker: str

    def has(self, model_id: str) -> bool:
        """Есть ли точный ID в списке (регистр значим — ID так и передаются)."""
        return model_id in self.models

    def suggestions(self, model_id: str) -> tuple[str, ...]:
        """Похожие ID, если точного нет (см. :func:`suggestions`)."""
        return suggestions(model_id, self.models)

    @property
    def missing(self) -> tuple[str, ...]:
        """ID из настроек, которых в списке НЕТ (пустой кортеж — всё на месте)."""
        return tuple(m for m in (self.manager, self.worker) if m not in self.models)

    def to_json(self) -> dict[str, Any]:
        """Машиночитаемый вид для ``--json`` (ключ API сюда не попадает)."""
        roles = {"manager": self.manager, "worker": self.worker}
        return {
            "url": self.url,
            "count": len(self.models),
            "models": list(self.models),
            "roles": {
                role: {"id": model_id, "found": model_id in self.models}
                for role, model_id in roles.items()
            },
        }


def models_url(base_url: str) -> str:
    """URL списка: ``BASE_URL`` + ``/models`` (BASE_URL уже содержит ``/v1``).

    Двойной слэш не создаём: ``rstrip("/")``. Суффикс ``/v1`` НЕ добавляется и
    НЕ убирается — решение по BASE_URL фиксировано (валидатор в config.py).
    """
    return base_url.rstrip("/") + "/models"


def _error_body(exc: urllib.error.HTTPError) -> str:
    """Тело HTTP-ошибки одной строкой (обрезано, без падений на битом UTF-8)."""
    try:
        raw = exc.read()
    except Exception:  # noqa: BLE001 - тело может быть уже прочитано/закрыто
        return ""
    text = raw.decode("utf-8", errors="replace").strip()
    # Переводы строк -> пробел: сообщение должно оставаться одной строкой.
    return " ".join(text.split())[:_ERROR_BODY_LIMIT]


def parse_model_ids(raw: bytes | str) -> tuple[str, ...]:
    """Разобрать ответ ``/models`` -> отсортированные уникальные ID.

    Принимаются обе формы: ``{"data": [{"id": ...}]}`` и голый список.
    :class:`ModelsError` — если JSON битый или форма не распознана: пустой
    список молча означал бы «моделей нет», а это ложный вывод.
    """
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ModelsError(f"ответ не JSON: {exc}") from exc

    if isinstance(payload, dict):
        entries = payload.get("data")
    elif isinstance(payload, list):
        entries = payload
    else:
        entries = None
    if not isinstance(entries, list):
        raise ModelsError("неожиданный формат ответа: нет списка 'data'")

    ids: set[str] = set()
    for entry in entries:
        model_id = entry.get("id") if isinstance(entry, dict) else entry
        if isinstance(model_id, str) and model_id.strip():
            ids.add(model_id.strip())
    if not ids:
        raise ModelsError("в ответе нет ни одного непустого id модели")
    return tuple(sorted(ids))


def fetch_models(
    *,
    base_url: str,
    api_key: str,
    manager: str,
    worker: str,
    timeout: float = LIST_TIMEOUT_SECONDS,
    opener: Callable[..., Any] | None = None,
) -> ModelList:
    """Запросить список моделей и свернуть с ID из настроек.

    ``opener`` — точка подмены для тестов (по умолчанию
    ``urllib.request.urlopen``): в тестах сети НЕТ, подставляется фейк с той же
    сигнатурой ``opener(request, timeout=...)``.
    """
    url = models_url(base_url)
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        method="GET",
    )
    open_url = opener or urllib.request.urlopen
    try:
        response = open_url(request, timeout=timeout)
        with response as handle:
            raw = handle.read()
    except urllib.error.HTTPError as exc:
        # 401/403 -- ключ, 404 -- BASE_URL/суффикс, 5xx -- сторона провайдера.
        body = _error_body(exc)
        suffix = f": {body}" if body else ""
        raise ModelsError(f"HTTP {exc.code} на {url}: {exc.reason}{suffix}") from exc
    except OSError as exc:  # URLError наследует OSError; таймаут — тоже
        raise ModelsError(f"сеть недоступна ({type(exc).__name__}: {exc})") from exc

    if not isinstance(raw, bytes | str):
        raise ModelsError(f"неожиданный тип ответа: {type(raw).__name__}")
    return ModelList(url=url, models=parse_model_ids(raw), manager=manager, worker=worker)


def suggestions(
    model_id: str, models: tuple[str, ...], limit: int = _SUGGESTION_LIMIT
) -> tuple[str, ...]:
    """Похожие ID для «не нашлось»: по ПЕРВОМУ смысловому фрагменту имени.

    Эвристика нужна ровно для одной ситуации: в настройках написано
    ``claude-sonnet-5.5``, а ключу доступен ``anthropic/claude-opus-5``.
    Берём первый фрагмент между ``/`` и ``.:`` (``claude``) и ищем его в ID
    без учёта регистра; при пустом результате — те же фрагменты из второго
    слова (``sonnet``). Список всегда ограничен ``limit``.
    """
    tokens = [part for part in _fragments(model_id) if len(part) >= 3]
    for token in tokens:
        needle = token.lower()
        matches = tuple(m for m in models if needle in m.lower())
        if matches:
            return matches[:limit]
    return ()


def _fragments(model_id: str) -> list[str]:
    """Фрагменты имени для подсказок: ``vendor/claude-sonnet-5.5`` -> claude, sonnet."""
    tail = model_id.rsplit("/", 1)[-1]
    for separator in (":", "."):
        tail = tail.split(separator, 1)[0]
    return [part for part in tail.replace("_", "-").split("-") if part]
