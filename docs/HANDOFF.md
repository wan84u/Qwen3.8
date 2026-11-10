# HANDOFF: состояние проекта

Обновлено: разведка после смены агента (этап 1, закрытие правок).

## Цель
Мультиагент на LangGraph: Менеджер (дорогая модель, без tools) планирует,
классифицирует риск и делает один final_review; Рабочий (дешёвая модель,
bind_tools только у него) исполняет. Human review опционален и решается
политикой. Главная цель — экономия токенов.

## Принятые решения (не пересматривать без согласования)
- Архитектура: Менеджер планирует/классифицирует риск/один final_review;
  Рабочий исполняет. Экономия токенов — приоритет.
- Один ключ PLUSVIBE_API_KEY (SecretStr); BASE_URL литерал только в config.py.
- Модели по умолчанию: MANAGER_MODEL=claude-sonnet-5.5,
  WORKER_MODEL=google/gemini-3.8-flash. ID живым вызовом не проверены,
  API не вызывать.
- Пауза: статический interrupt_before + условное ребро; динамический
  interrupt() не используем. Resume через update_state + invoke(None);
  сигнатуры проверить по установленной версии (langgraph 1.2.20) до этапа 5.
- Собственный tools_node, без prebuilt ToolNode; каждый tool_call проходит
  policy до исполнения, отказ возвращается как ToolMessage.
- Policy: PolicyDecision(allowed, review_required, reason, action_type);
  смотрит на risk_class, не доверяет action_type.
- Отдельного classify_action нет: риск приходит в ManagerPlan.risk.
- Структурированный вывод менеджера: режим json по умолчанию, один repair.
- Сериализация чекпоинтера: allowlist STATE_SERDE_TYPES.
- Лимиты: MAX_REVISIONS=3, MAX_TOOL_ITERATIONS=8, счётчики раздельные.
- manager_calls за прогон: 1 на план + не более 1 на final_review.
- Песочница: только Docker, без Docker отказ (fail closed).

## Статус этапов (по факту разведки)
- Этап 0: принят, закоммичен (9f72f34 "stage 0").
- Этап 1: код есть (config.py, app/state.py, tests/*), правки блока 1 и S1–S7
  закрыты; проверки чистые (см. отчёт ниже). НЕ закоммичено — commit делает
  пользователь.
- Этапы 2–8: не начаты (ожидают «дальше»).

## Git-факты (проверено: git ls-files, git show --stat HEAD)
Коммит 9f72f34 ("stage 0") СОДЕРЖИТ `.env.example`, `app/__init__.py`,
`tests/__init__.py` (create mode 100644, 15 files, 803 insertions). В
`git status` они не видны, потому что отслеживаются и не изменены.

Сейчас в рабочем дереве не отслеживаются (untracked): `app/state.py`,
`tests/conftest.py`, `tests/test_state.py`, `tests/fixtures/*`, `docs/`.
Изменены: `config.py`, `tests/test_config.py`. Коммит/пуш делает
пользователь.

## Правки блока 1 — статус
- 1.1 git: расхождения нет — `.env.example`, `app/__init__.py`,
  `tests/__init__.py` есть в коммите stage 0 (раздел «Git-факты»); в
  `git status` их нет, т.к. отслеживаются и не изменены. `.git/config`
  руками не правим.
- 1.2 `STATE_SERDE_TYPES` + тест полноты — сделано: `STATE_SERDE_TYPES` в
  `app/state.py`, `test_state_serde_types_covers_all_models` сверяет все
  BaseModel из `app.state` с allowlist.
- 1.3 serde-тесты: независимость от порядка — сделано (сброс
  `jsonplus._warned_unregistered_types` перед прогоном); отсутствие warning у
  дефолтного serde НЕ проверяется — сделано (проверяется только round-trip).
- 1.4 `WorkerResult` frozen=True — сделано.
- 1.5 `examples/` — каталога нет в репозитории, удалять нечего.

## Правки S1–S7 — статус
- S1 `critical_action_type: CriticalActionType | None = None` — сделано.
- S2 пути: запрет ":", NUL, символов < 32 (Artifact.path и
  ManagerPlan.expected_artifacts), параметризованные тесты — сделано.
- S3 `external_service_review` допускает только read_only/external_write/paid —
  сделано (+ тест).
- S4 валидаторы списков: имя поля и индекс элемента в тексте ошибки — сделано.
- S5 `SANDBOX_MEMORY_LIMIT` шаблон `^\d+[bkmg]$` без учёта регистра — сделано.
- S6 `BASE_URL`: http(s)://, срез завершающего "/", непустой хост, "/v1"
  не добавляется и не убирается — сделано.
- S7 `dotenv_values(interpolate=False)` + честная типизация `env_file`
  (сентинел `_Unset`, без `object`) — сделано.

## Правила работы
- Работа по этапам: после каждого этапа стоп и отчёт; этап 2 не начинать без
  «дальше».
- Тесты без сети и ключей; реальный API не вызывать.
- Новые зависимости только с согласования; сигнатуры библиотек проверять
  импортом, не по памяти.
- git commit/push делает только пользователь.
- В чат — только диффы и итоговые строки проверок, не полные файлы/логи.
