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

## Статус этапов (по факту)
- Этап 0: принят, закоммичен (9f72f34 "stage 0").
- Этап 1: закрыт, закоммичен (ae118d5 "stage 1").
- Этап 2 (агенты и разделение моделей): КОД И ТЕСТЫ ГОТОВЫ, не закоммичен.
  * Код: app/agents/llm.py (фабрика, MAX_RETRIES=1, MissingApiKeyError,
    api_key=SecretStr, timeout-алиас), app/agents/prompts.py (системные
    промпты EN, валидный скелет, шаблоны с <<<TASK/FEEDBACK>>>),
    app/agents/manager.py (ManagerAgent, ManagerCall[T] frozen dataclass,
    ReviewInput extra=forbid, json/tool с одним repair, tool_calls forbidden),
    app/agents/worker.py (WorkerAgent bind_tools 1 раз, WorkerStep,
    parse_worker_reply, rework без ленты истории).
  * Инфраструктура тестов: tests/fakes.py (ScriptedChatModel: сценарий,
    call_log, tools_log, calls; bind_tools -> self; with_structured_output ->
    RunnableLambda), tests/conftest.py (no_real_network: socket.connect /
    socket.socket.connect / getaddrinfo / http.client падают с понятной
    ошибкой; skip_live_by_default; маркер live в pyproject).
  * Тесты: test_prompts (скелет = model_fields, скелет валиден, запреты),
    test_llm (роли, пустой ключ, утечка ключа, значения Settings), test_manager
    (json: валидный/fence/мусор вокруг/repair=x2/tool_calls forbidden/fence в
    поле плана/usage+repair/preview/exception; tool: ok/repair/double fail;
    ReviewInput: excerpt/extra/revision>=0; frozen), test_worker (bind 1 раз,
    step+usage, parse completed/blocked/tool_calls-raise, execute-форма,
    rework без истории+обрезка+placeholder, injection), test_static_imports
    (AST: запрещённые полные пути), test_network_guard (фикстура + live).
  * Итог: 198 passed, 1 skipped (live по умолчанию); ruff/mypy/format чисто.
- Этапы 3–8: не начаты.

### Открытые вопросы этапа 2 (проверено импортом, langchain-openai 1.7.4 /
langchain-core 1.7.6, pydantic 2.14)
1. `MissingApiKeyError` в langchain-openai/openai НЕ СУЩЕСТВУЕТ: пустой ключ
   роняет openai.OpenAIError при конструировании клиента. Введено свой класс
   (app/agents/llm.py), бросается до создания клиента. Вариант-альтернатива:
   ловить openai.OpenAIError — хуже (нет явного типа, создаём клиента
   впустую). Рекомендация: оставить свой класс.
2. `ParametricGenericModel` в pydantic 2.14 отсутствует: ManagerCall — frozen
   dataclass Generic[T], не pydantic-модель (контейнер результата).
3. `with_structured_output(include_raw=True)` у ChatOpenAI возвращает dict
   {"raw": BaseMessage, "parsed": T|None, "parsing_error": Exception|None}.
   usage лежит в `usage_metadata` ответа (TypedDict input/output/total_tokens),
   при отсутствии — None (не additional_kwargs).
4. Базовый BaseChatModel.bind_tools/with_structured_output бросают
   NotImplementedError — ScriptedChatModel переопределяет оба.
5. Риск для живой проверки: BASE_URL без "/v1" может не сработать у PlusVibe
   (решение: суффикс НЕ добавлять, только валидация).

## Git-факты (проверено: git ls-files, git show --stat)
Коммит 9f72f34 ("stage 0") СОДЕРЖИТ `.env.example`, `app/__init__.py`,
`tests/__init__.py` (create mode 100644, 15 files, 803 insertions). В
`git status` они не видны, потому что отслеживаются и не изменены.
Коммит ae118d5 ("stage 1") — правки блока 1 и S1–S7, config.py, тесты
config/state (137 passed).

Сейчас в рабочем дереве (untracked): `app/agents/llm.py`,
`app/agents/manager.py`, `app/agents/prompts.py`, `app/agents/worker.py`,
`tests/fakes.py`, `docs/HANDOFF.md`; изменены: `tests/conftest.py`,
`pyproject.toml`. Коммит/пуш делает пользователь.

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
