# HANDOFF: состояние проекта

Обновлено: ЭТАП 7 СДЕЛАНО + 7-FIX, ждёт приёмки (не закоммичено).
Стартовый коммит этапа — 32aa030 "stage 6". Этап 8 НЕ НАЧАТ.

Коммиты: 9f72f34 (stage 0), ae118d5 (stage 1), 496be1d (stage 2),
009effb (stage 2 fixes), bca6756 (stage 3), 9cc35c8 (pre-stage-4 fixes),
5b593a2 (stage 4A), e5f4ec3 (stage 4B-1), 6583d2f (stage 4B-2),
1a51168 (stage 5), 32aa030 (stage 6).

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
- manager_calls за прогон: 1 на план + не более 1 на final_review;
  tool_calls у менеджера запрещены (ok=False, manager_tool_call_forbidden).
- Песочница: только Docker, без Docker отказ (fail closed).
- System ходит отдельным SystemMessage у ОБЕИХ агентов (рабочие шаблоны —
  P7, менеджерские — pre-stage-4, решение пользователя). Repair-вызов
  менеджера — ОДИН HumanMessage по MANAGER_REPAIR_TEMPLATE БЕЗ system
  (осознанно, минимальная правка).
- BLOCKED — строго заглавные 'BLOCKED:'; любой другой регистр = обычный
  вывод (status=completed) + has_blocked_lookalike() — узел этапа 4 по ней
  добавляет запись в warnings (parse_worker_reply warnings не возвращает).
- app.state.check_relative_path — ПУБЛИЧНАЯ (в __all__), единый источник
  правил путей для state.py и app/tools/fs.py.
- usage_unavailable = True, если usage_metadata отсутствовал хотя бы в одном
  из двух обращений repair-сценария (or, не and); sanitize_data идёт до
  неподвижной точки (в результате "<<<"/">>>" нет даже в строках из n
  угловых скобок).

## Статус этапов (по факту)
- Этап 0: принят, закоммичен (9f72f34 "stage 0").
- Этап 1: закрыт, закоммичен (ae118d5 "stage 1").
- Этап 2 (агенты и разделение моделей): ЗАКОММИЧЕН (496be1d); правки P1–P9
  закоммичены (009effb "stage 2 fixes").
  * Код: app/agents/llm.py (фабрика, MAX_RETRIES=1, MissingApiKeyError,
    api_key=SecretStr, timeout-алиас), app/agents/prompts.py (системные
    промпты EN, валидный скелет плана и review, шаблоны; {system} из шаблонов
    Рабочего УБРАН (P7)), app/agents/_text.py (ОБЩИЙ модуль P3/P4:
    truncate_text / content_to_text / sanitize_data), app/agents/manager.py
    (ManagerAgent, ManagerCall[T] frozen dataclass, ReviewInput extra=forbid,
    json/tool с одним repair, tool_calls forbidden; P1: упавший repair
    учитывается manager_calls=2), app/agents/worker.py (WorkerAgent bind_tools
    1 раз, WorkerStep, P2: WorkerCallError несёт usage; parse_worker_reply
    BLOCKED строго заглавными; rework без ленты истории).
  * P3 sanitize_data: '<<<'->'< <<', '>>>'->'>> >' (пробел внутри маркера);
    применяется к task, human_feedback, previous_output, errors, previous
    (repair), review JSON, JSON плана Рабочего.
  * Тесты: test_prompts (скелеты plan+review = model_fields, оба валидны,
    запреты, {system} убран), test_llm (роли, пустой ключ, утечка ключа,
    значения Settings), test_manager (json: валидный/fence/мусор/repair=x2/
    tool_calls forbidden/fence в поле/usage+repair/preview/exception/пустой
    ответ/блоки без 'text'/P1-исключения/x2 calls; tool: ok/repair/fail/
    не-dict элемент; ReviewInput: excerpt/extra/revision>=0; frozen; P3-
    инъекции task), test_worker (bind 1 раз, step+usage, P2-WorkerCallError,
    parse completed/blocked/tool_calls-raise, execute-форма, rework без
    истории+обрезка+placeholder, P3-инъекции task/feedback/previous),
    test_static_imports (AST: запрещённые полные пути; _text общий и
    автономный), test_network_guard (фикстура + live).
  * Итог после P1–P9: 216 passed, 1 skipped (live по умолчанию);
    ruff/mypy/format чисто.
- Этап 3 (инструменты и политика доступа): ЗАКРЫТ, ЗАКОММИЧЕН (bca6756 "stage 3").
  * `app/tools/registry.py`: `ToolSpec` (frozen dataclass: name,
    description, risk_class: RiskClass, requires_network, tool: BaseTool)
    и `ToolRegistry` (add/all/get/specs/__len__). add отклоняет: пустое
    имя, дубль, несовпадение spec.name != tool.name. Реестр НЕ исполняет
    инструменты (исполнение — tools_node, этап 4).
  * `app/tools/fs.py`: ReadFileTool/ListFilesTool (read_only) и
    WriteFileTool (local_write), все requires_network=False, подклассы
    BaseTool (выбор по langchain-core 1.7.6, проверено импортом: входная
    схема — из сигнатуры _run; extra-поля work_dir/risk_class/
    requires_network в схему модели НЕ попадают; ToolException
    propagates через invoke). work_dir — pydantic-поле, приходит из
    config (Settings.WORK_DIR, абсолютный). Правила путей — ЕДИНЫЙ
    источник: импорт app.state.check_relative_path, ValueError ->
    ToolException; двойная страховка resolved.is_relative_to(work_dir).
    READ_CHAR_LIMIT=64000 (обрезка с маркером READ_TRUNCATION_MARKER),
    LIST_MAX_ENTRIES=100 (count/truncated в JSON-ответе). Ответы — JSON
    (read: path/chars/truncated/content; write: path/bytes; list:
    pattern/recursive/count/truncated/files). work_dir создаётся при
    первом обращении; чтение только UTF-8 (не-UTF-8 -> ToolException,
    fail closed); write перезаписывает (рабочая директория).
  * `app/tools/shell.py`: RunInSandboxTool — ЗАГЛУШКА, всегда
    NotImplementedError(SHELL_STUB_REASON) (реальный прогон в Docker —
    этап 6). risk_class="local_write", requires_network=False (решение
    3.3': исполнение только в Docker с --network none/ro rootfs/лимитами,
    без Docker — fail closed, внешнего эффекта нет; external_write/paid
    зарезервированы за инструментами с реальным внешним эффектом; при
    смене модели изоляции в sandbox/runner.py — риск пересматривается).
  * `app/policy/risk.py`: PolicyDecision (frozen dataclass: allowed,
    review_required, reason, action_type) и decide(action_type,
    risk_class, human_review_enabled) — чистая функция, 4 правила (см.
    таблицу в README, 1:1 с tests/test_policy.py, 5x4x2=40 кейсов).
    Импорт CriticalActionType/RiskClass из app.state (циклов нет).
  * `app/policy/__init__.py`: экспорт PolicyDecision, decide.
  * Тесты: tests/test_registry.py (7), tests/test_fs.py (19, включая
    параметризацию 10 bad-путей: "..", "../secret.txt",
    "a/../../secret.txt", "/etc/passwd", "\\windows\\system32", "C:foo",
    "C:\\evil", "a.txt:stream", NUL, пробелы), tests/test_shell.py (3),
    tests/test_policy.py (47: 40 матрица + normal_execution+external_
    write->review, normal_execution+paid->deny, чистота, frozen),
    test_static_imports.py (+5: fs/shell/registry не импортируют
    app.agents/app.graph; policy/risk.py — app.agents/app.tools/app.graph;
    policy/__init__.py — то же).
  * Итог этапа 3: 297 passed, 1 skipped; ruff check/format/mypy strict
    чисто; покрытие policy/risk.py = 100% (19/19).
- pre-stage-4 fixes (ЗАКРЫТ, ЗАКОММИЧЕН 9cc35c8): A–H одним мини-коммитом:
  A sanitize rework-task; B публичный check_relative_path; C строгий
  'BLOCKED:' + has_blocked_lookalike; D SystemMessage у менеджера (repair
  без system); E fakes F1–F4 + tests/test_fakes.py; F этот HANDOFF;
  G {keys} в MANAGER_REPAIR_TEMPLATE + MANAGER_PLAN_KEYS / MANAGER_
  REVIEW_KEYS; H запасная причина BLOCKED — ровно «не указана причина».
  Плюс доработка: sanitize_data до неподвижной точки + tests/test_text.py;
  usage_unavailable = or (json и tool-ветки); 442 passed, 1 skipped.
- Этап 4 (сборка графа): 4A (основа: protocol, static_check, routes,
  defaults) закоммичен 5b593a2 "stage 4A" (приёмка 4A с правками:
  тест TRANSITIONS больше не тавтологичен (независимая EXPECTED_TRANSITIONS
  + тесты достижимости), static_check без дублей и без хвоста источника в
  SyntaxError, frozen-тест на FrozenInstanceError). Покрытие
  app.graph.routes = 100% (63 stmts, 0 missing).
  4B-1 (app/graph/nodes.py + tests/test_nodes.py) — закоммичен e5f4ec3
  "stage 4B-1" (4B-1-FIX2: 684 passed, 1 skipped, покрытие nodes.py 100%).
  4B-2 (app/graph/builder.py + tests/test_graph.py + tests/test_readme.py +
  README) — ЗАКОММИЧЕН (6583d2f "stage 4B-2").
  Итог после 4B-2-FIX: 718 passed, 1 skipped. 9 узлов, path_map на всех
  условных рёбрах, recursion_limit_for(3, 8) = 176.
  Факт худшего прогона (stream_mode="updates", Counter по узлам):
  {'finalize_node': 1, 'manager_plan_node': 1, 'rework_node': 3,
  'static_check_node': 4, 'tools_node': 32, 'worker_node': 36} = 77
  супершагов (запас к лимиту ~2.3x); разбивка: plan 1 + worker 4*9 +
  tools 4*8 + static 4 + rework 3 + finalize 1.
- Этап 5 (checkpointer и resume): СДЕЛАНО, ЗАКОММИЧЕН (1a51168 "stage 5").
  * Код: `app/graph/checkpointer.py` (`make_serde`, `make_checkpointer` —
    InMemorySaver с явным allowlist), `app/graph/resume.py`
    (`pending_review`, `submit_decision`, `resume`).
  * Тесты: tests/test_checkpointer.py (6), tests/test_resume.py (9),
    +2 теста импортов в test_static_imports.py.
  * Итог этапа 5: 735 passed, 1 skipped; ruff/format/mypy чисто;
    покрытие app.graph при прогоне тестов этапа 5 — см. отчёт.
  * Дефект аннотации (4B-2): `builder.run_config` возвращал
    `dict[str, object]`, а должен `RunnableConfig` (так его ждут
    get_state/update_state) — исправлено.
- Этап 6 (Docker-песочница): СДЕЛАНО, ЗАКОММИЧЕНО (32aa030 "stage 6").
  * Код: `app/sandbox/runner.py` (`DockerRunner`, `make_runner`, `LOG_LIMIT`,
    `CONTAINER_PREFIX`, `WORK_DIR_IN_CONTAINER`), `app/sandbox/__init__.py`
    (реэкспорт `DockerRunner`/`make_runner`/контракта протокола, docstring без
    упоминания fallback-rlimits).
  * Тесты: tests/test_sandbox_runner.py (55 юнит на mock-клиенте + 5 docker),
    tests/test_conftest_docker_env.py (3: `SANDBOX_TEST_IMAGE` не в
    `PROJECT_ENV_NAMES`, strip/пустое значение),
    tests/test_static_imports.py (+5: импорты runner/__init__/protocol —
    25 -> 30 кейсов против stage 5),
    tests/conftest.py (фикстуры `docker_client`/`sandbox_image` — graceful skip).
  * pyproject.toml: маркер `docker` в `[tool.pytest.ini_options] markers`.
  * Итог этапа 6 (после 6-FIX раунда 2): 798 passed, 6 skipped (1 live +
    5 docker без SANDBOX_TEST_IMAGE); коллекция 804; покрытие app.sandbox =
    100% (141 stmts, 0 missing); ruff check/format и mypy strict чисто.
  * Ограничения: fail closed (нет Docker/образа -> SandboxUnavailableError),
    никакого fallback на хост; pull образа НЕ выполняется (нет сети);
    stdout/stderr обрезаются до 10000 символов (хвост).
  * Известный остаток (НЕ чиним сейчас, устранять в этапе 7/8):
    (1) docker-py оборачивает в `DockerException` только HTTP-ошибки;
    транспортные сбои (`requests.exceptions.ConnectionError`) из
    `container.create`/`logs`/`remove` вылетают из `run()` как есть. Узел графа
    превращает их в `needs_manual_review` (fail closed держится), но контракт
    «любая ошибка docker -> `SandboxUnavailableError`» не буквальный.
    (2) `entrypoint` с хвостовыми пробелами проходит валидацию и даёт
    «файл не найден» уже в контейнере.
  * SandboxUnavailableError vs тихая деградация: отказ -> needs_manual_review
    (обязательная ошибка, видна в errors/test_results), а НЕ ok=False, который
    выглядел бы как «скрипт просто не сработал».
  * run_in_sandbox в реестре по-прежнему НЕ зарегистрирован (этап 8).
  * Реальный Docker-прогон выполнен пользователем (после 6-FIX раунда 2):
    `$env:SANDBOX_TEST_IMAGE="python:3.12-slim"` + `pytest -m docker -rs` ->
    5/5 passed (`test_docker_integration_timeout_kills` — 1.25 с);
    `docker ps -a` до и после прогона одинаковый, контейнеров `sbx-` нет
    (remove в `finally` отработал).
- Этап 7 (SQLite-хранилище и CLI): СДЕЛАНО + 7-FIX, ждёт приёмки
  (не закоммичено).
  * Код: `app/storage/db.py` (`connect`, `init_schema`, `SCHEMA_SQL`),
    `app/storage/runs.py` (`RunRecord`, `save_run`, `get_run`, `list_runs`),
    `app/storage/__init__.py` (реэкспорт), `app/graph/checkpointer.py`
    (+`make_sqlite_checkpointer`), `app/cli.py` (4 подкоманды),
    `app/__main__.py` (`raise SystemExit(main())`), `pyproject.toml`
    (3 пина + `[project.scripts]`).
  * Тесты: tests/test_storage.py (13), tests/test_checkpointer.py (+5),
    tests/test_cli.py (23), test_static_imports.py (+8 кейсов).
  * Итог после 7-FIX: 857 passed, 6 skipped; коллекция 863; покрытие
    app.storage = 100%; ruff check/format и mypy strict чисто.
  * Откат-проверки (1)–(5) выполнены, все ловятся (см. отчёт этапа 7).
  * Остаётся пользователю: живой вызов API с реальным ключом, проверка
    404 -> подсказка про /v1, пересборка requirements.lock.txt.
- Этап 8: НЕ НАЧАТ (по требованию ТЗ; после этапа 7 — стоп).
  * Открытые пункты этапа 8 (из 7-FIX):
    - нет try/except вокруг `invoke` в `run`/`resume` (GraphRecursionError
       оставит прогон в статусе planning, запись журнала — до старта);
    - политика очистки чекпоинтов (runs.db растёт линейно, ~1,2 МБ на прогон);
    - пересборка requirements.lock.txt (после установки langgraph-sdk
       поднялся 0.1.12 -> 0.4.14, появился langgraph-prebuilt 1.1.1);
    - страж test_readme.py слабый: UNIMPLEMENTED_PHRASES — не фразы из
       реального README;
    - прогон только через `sandbox_node`; судьба заглушки
       `RunInSandboxTool` (NotImplementedError).
  * Сделано в 7-FIX (в этапе 7, не в 8): конвертация
    `SANDBOX_TIMEOUT_SECONDS` float -> int на уровне вызывающего кода
    (`app/cli.py::_build_compiled`, `int(settings.SANDBOX_TIMEOUT_SECONDS)`).

## Решения этапа 7 (приняты)
- ОДИН файл БД (`RUNS_DB_PATH`) держит и журнал `runs`, и таблицы
  чекпоинтера `checkpoints`/`writes`. ПОЧЕМУ: прогон и его состояние не
  могут «разъехаться» между двумя файлами (нет ситуации «журнал есть,
  чекпоинта нет»), а `runs.db` — единственный артефакт для бэкапа/удаления.
- Апсерт ЦЕЛОГО состояния (`INSERT ... ON CONFLICT(run_id) DO UPDATE`):
  один прогон сохраняется дважды (до старта и после). `created_at` пишется
  ТОЛЬКО при вставке (в `excluded` его нет), `updated_at` — всегда; по нему
  и строится `list_runs`.
- Журнал — ВИТРИНА для человека, а не источник правды: JSON-колонки в
  `RunRecord` уже раскодированы (dict/list), но НЕ провалидированы pydantic.
  Реальные типы живут в чекпоинтере (allowlist `STATE_SERDE_TYPES`).
- `messages`/`tool_messages` в журнал НЕ пишутся (46% объёма state; замер
  этапа 5: 15 281 байт, из них ~90% — messages + tool_messages). Смысл уже
  разложен по `worker_output`/`artifacts`/`test_results`/`errors`/`warnings`.
- Коды возврата CLI: 0 `done`, 1 `needs_manual_review`, 2 `rejected`,
  3 ошибка конфигурации/инфраструктуры ДО старта (нет ключа, не
  `awaiting_review`, запись не найдена), 4 пауза (ждёт `resume --approve`).
- `resume` строит граф ВСЕГДА с `human_review_enabled=True`: иначе
  `interrupt_before` не встанет, `snapshot.next` окажется пустым, и
  `submit_decision` упадёт на «прогон не ждёт решения».
- `--feedback` означает «одобряю план, но с правками» (`approved=True`).
  ПОЧЕМУ не `approved=False`: `route_after_human` смотрит на feedback
  ПЕРВЫМ и уводит в rework, но `review_approved=False` заставил бы policy
  ЗАПРЕТИТЬ Рабочему вызовы инструментов — исправлять было бы нечего
  (каждая ревизия упирается в «expected artifact is missing»). Так же
  устроены тесты этапа 5.
- Подсказка про `/v1` живёт В CLI: 404 приходит НЕ исключением, а текстом в
  `state["errors"]` (менеджер ловит любую ошибку вызова внутри).
- `mode=settings.STRUCTURED_OUTPUT_MODE` прокидывается ЯВНО: дефолт
  конструктора `ManagerAgent` — "json", без явной передачи настройка молча
  игнорировалась бы.
- `_build_compiled` — ЕДИНСТВЕННОЕ место сборки (шов для тестов). Модели
  строятся ДО обращения к БД: `MissingApiKeyError` не должен создавать
  лишний `runs.db`.
- Соединения CLI кэшируются по resolved-пути и закрываются в `finally`
  `main()`: `SqliteSaver` держит ссылку на conn, а на Windows незакрытый
  дескриптор мешает удалить файл (важно для `tmp_path` в тестах).
- `make_sqlite_checkpointer` ВЫЗЫВАЕТ `setup()` явно. ПОЧЕМУ (факт API
  3.1.3): `setup()` существует идемпотентен (`if self.is_setup: return`),
  создаёт `checkpoints`/`writes` и ставит `PRAGMA journal_mode=WAL`;
  `cursor()` вызывает его лениво, то есть для работы явный вызов НЕ нужен,
  но нужен нам: таблицы обязаны существовать сразу после сборки
  (журнал и чекпоинтер в одном файле — проверяется тестом), а ошибка прав
  на файл должна вылететь при сборке, а не посреди прогона.
- `SqliteSaver` НЕ контекстный менеджер (это у `from_conn_string`):
  соединением владеет вызывающий код.
- 7-FIX: `resume` требует РОВНО ОДИН режим из трёх (`--approve`, `--reject`,
  `--feedback TEXT` непустой после strip); ни одного флага, пустой feedback
  или любая пара флагов (в т.ч. `--reject --feedback`) -> сообщение в stdout,
  код 3, состояние/журнал/чекпоинт не меняются (проверка ДО сборки графа и
  ДО чтения БД).
- 7-FIX: `run` с уже существующим run_id в журнале -> сообщение, код 3,
  без запуска графа (проверка до сборки, по существующему файлу БД).
- 7-FIX: `--reject` и `--feedback` несовместимы; раньше `--reject --feedback x`
  молча превращался в одобрение с правками (`approved=True`).

## Факты этапа 7 (импорт/inspect + мини-прогоны)
1. `SqliteSaver.__init__(conn, *, serde=None)` — принимает `sqlite3.Connection`
   и наш сериализатор; без явного `serde` библиотека возьмёт дефолтный
   `JsonPlusSerializer()` БЕЗ allowlist.
2. `setup()` идемпотентен (`is_setup`), создаёт `checkpoints`/`writes`,
   включает WAL; после него в файле живут `runs`, `checkpoints`, `writes`.
3. Версии в .venv: langgraph-checkpoint-sqlite 3.1.3, aiosqlite 0.22.1,
   sqlite-vec 0.1.9, langgraph 1.2.20.
4. ВАЖНО: при установке langgraph-sdk поднялся 0.1.12 -> 0.4.14, появился
   langgraph-prebuilt 1.1.1 (транзитивно). Существующие тесты не затронуты.
5. Объём: ~15 КБ на чекпоинт × 79 чекпоинтов ≈ 1,2 МБ на прогон (замер
   этапа 5 — 15 281 байт state). Политики очистки НЕТ — ОТКРЫТЫЙ ПУНКТ
   этапа 8 (иначе `runs.db` растёт линейно по числу прогонов).
6. `initial_state(task, *, human_review_enabled, run_id=None)` ПРИНИМАЕТ
   `run_id`, поэтому `--thread-id` служит и ключом журнала, и `thread_id`
   чекпоинтера — согласовывать ничего не пришлось.
7. `SqliteSaver` берёт свой `threading.Lock`; `check_same_thread=False`
   в `connect` всё равно нужен (соединение пересекает границу потоков).

## Решения этапа 6 (приняты)
- DockerRunner (app/sandbox/runner.py) с указанными аргументами docker run:
  network_mode="none", read_only=True, cap_drop=["ALL"],
  security_opt=["no-new-privileges"], pids_limit=256, tmpfs=/tmp rw 64m,
  mem_limit/nano_cpus из настроек, volumes {work_dir: /work ro},
  command=["python", entrypoint], working_dir="/work".
- run_in_sandbox из реестра НЕ регистрируется (tests/test_defaults.py
  :20-25 остаётся как есть). Прогон идёт только через `sandbox_node` графа;
  судьба заглушки `RunInSandboxTool` (NotImplementedError) — этап 8.
- Маркер pytest.mark.docker для интеграционных тестов; фикстура docker_client
  пропускает тест без SANDBOX_TEST_IMAGE / без демона / без образа локально.
- При недоступности Docker/образа — SandboxUnavailableError (fail closed),
  без fallback на хост (subprocess/rlimits не используются).
- ДВА таймаута: аргумент `run(timeout_seconds=...)` главнее; если он `<= 0` —
  берётся `timeout_seconds` конструктора (из `SANDBOX_TIMEOUT_SECONDS`) с полом
  1 с (`_effective_timeout`). Нулевой таймаут означал бы мгновенный ложный таймаут.
- Валидация `work_dir` (абсолютный существующий каталог) и `entrypoint`
  (непустой после strip, не начинается с "-", не абсолютный в любой нотации —
  `PurePosixPath`/`PureWindowsPath`, без ":", без ".." среди частей) идёт ДО
  подключения к docker: неверный аргумент — `ValueError`, контейнер не создаётся,
  клиент не открывается.
- Закрытие docker-клиента — в `finally` (вместе с удалением контейнера):
  иначе соединение (в т.ч. npipe-канал) висело бы до сборки мусора.
- Ожидание завершения — ОПРОС `container.reload()` с дедлайном по
  `time.monotonic()` (интервал 0.2 с), а НЕ `Container.wait(timeout=...)`.
  ПОЧЕМУ: на npipe (Windows) `container.wait(timeout=...)` отдаёт
  `requests.exceptions.ConnectionError` ("Read timed out"), а не
  `ReadTimeout` — проверено реальным прогоном (`python:3.12-slim`,
  `pytest -m docker`): ловля одного `ReadTimeout` оставляла ветку таймаута
  мёртвой, а исключение вылетало из `run()`. Определение таймаута не должно
  зависеть от типа транспортного исключения: исход решают `State.Running` и
  дедлайн. `requests` раннер НЕ импортирует (это транзитивная зависимость
  docker, не наша).
- Ветка таймаута: `container.kill()` (ошибки подавлять) + короткое дожидание/
  повторный `reload()` для `State.ExitCode`, затем `remove(force=True)` в `finally`.
  Наружу отдаются ПУСТЫЕ `stdout`/`stderr` и `exit_code=None`: частичный вывод
  выглядел бы как полный результат, а код убитого контейнера (137) — это сигнал
  docker, а не исход скрипта.
- `/work` смонтирован ro: писать можно только в tmpfs `/tmp` (это зафиксировано
  docker-тестами `workdir_read_only` и `tmpfs_writable`).

## Факты разведки этапа 6 (импорт/inspect + запуск)
1. docker SDK 7.2.0 (API 29.9.2) в .venv; типы — types-docker 7.2.0.20261102
   (py.typed через stubs), mypy strict видит Container/ContainerCollection.
2. Иерархия ошибок: ImageNotFound -> NotFound -> APIError -> DockerException
   (все — наследники docker.errors.DockerException), поэтому ImageNotFound
   ловится ПЕРВЫМ отдельной веткой.
3. Container.wait(timeout=...) на npipe (Windows) бросает
   `requests.exceptions.ConnectionError` ("Read timed out"), а НЕ `ReadTimeout`
   — проверено РЕАЛЬНЫМ прогоном пользователя (`python:3.12-slim`,
   `pytest -m docker -rs`, раунд 1: `test_docker_integration_timeout_kills`
   упал на `app/sandbox/runner.py:151` -> `docker/transport/pipesocket.py:151`
   `TimeoutError` -> `requests.exceptions.ConnectionError`). Вывод: полагаться
   на тип исключения транспорта НЕЛЬЗЯ; после 6-FIX раунда 2 `wait` не
   используется — ожидание идёт опросом `reload()` с дедлайном. Контейнер при
   транспортном сбое ПРОДОЛЖАЕТ работать, поэтому при таймауте нужен kill().
4. ContainerCollection.create — keyword-only после (image, command);
   nano_cpus = cpu_limit * 1e9 (1 CPU = 1e9).
5. Container.logs(stdout=/stderr=) отдаёт bytes — декодируем utf-8
   с errors="replace" (битый вывод не роняет раннер).
6. Container.attrs — кэш со времени create; перед чтением состояния и
   `State.ExitCode` нужен `reload()` (это же — единица опроса при ожидании).
7. Локально в демоне есть только hello-world:latest; SANDBOX_TEST_IMAGE в
   окружении не задан -> docker-тесты честно skipped (5 шт.).
8. docker-демон локально доступен (docker version 29.9.2); реальный прогон
   docker-тестов выполнил ПОЛЬЗОВАТЕЛЬ (результат — в шапке и в разделе
   «Статус этапов»); после прогона `docker ps -a` контейнеров `sbx-` не содержал.

## Решения этапа 5 (приняты)
- До этапа 7 хранилище — `InMemorySaver` (прогон живёт столько же,
  сколько процесс); в этапе 7 установлен langgraph-checkpoint-sqlite 3.1.3
  (+ aiosqlite 0.22.1, sqlite-vec 0.1.9) и добавлен `make_sqlite_checkpointer`.
- Явный allowlist ОБЯЗАТЕЛЕН: `make_serde()` всегда передаёт
  `allowed_msgpack_modules=list(STATE_SERDE_TYPES)`.
- `as_node=human_review_node` в `submit_decision` указывается ВСЕГДА:
  без него `snapshot.next` остаётся `('human_review_node',)` и
  маршрутизация случается только на `invoke(None)`.
- warning серде о "Blocked deserialization"/"unregistered type" = ПРОВАЛ
  теста (фикстура no_serde_warnings).
- `resume` не требует поданного решения: без него
  `route_after_human` даёт reject (fail closed уже в графе).

## Факты разведки этапа 5 (импорт/inspect + мини-прогоны)
1. Формат allowlist: `_normalize_module_keys` принимает КЛАССЫ ИЛИ
   кортежи `(module, name)`; классы нормализуются в
   `(cls.__module__, cls.__name__)`.
2. ТРИ режима `allowed_msgpack_modules`: `None` (только SAFE-типы),
   `True` (ДЕФОЛТ конструктора — разрешает всё с warning'ом, типы ЦЕЛЫ)
   и явный список. При явном списке БЕЗ типа ext_hook отдаёт
   сырой payload: pydantic-объект МОЛЧА становится `dict`
   (`Artifact` вне allowlist -> `type(...) is dict`), без исключения.
3. Размер state худшего прогона (3, 8): 15 281 байт целиком
   (сумма по ключам 14 986); доминируют tool_messages (7 034) и
   messages (6 481) = 90%. Порог теста — 64 КиБ.
4. Чекпоинтов в InMemorySaver для thread_id худшего прогона — 79
   (по одному на супершаг; 77 супершагов + старт + финал).
5. Счёт шагов: один супершаг = один вызов узла;
   recursion_limit=N -> GraphRecursionError после N вызовов.
6. RunState НЕ содержит pydantic-типов из других
   модулей: все BaseModel — из app.state; сообщения — SAFE-типы
   langgraph/langchain (в allowlist не нужны).

## Решения этапа 4 (приняты пользователем)
- Этап 4 делится на 4A (основа: sandbox.protocol, static_check, routes,
  defaults) и 4B (узлы, сборка графа, README).
- ОДНА пауза человека: после плана, до Рабочего (human_review_node).
  Одобрение разрешает tools с review_required; feedback человека = rework
  (тратит одну ревизию). human_review_node — pass-through; без явного
  решения route_after_human даёт reject (fail closed).
- rework_node выполняет start_revision и сброс messages ОДНИМ update.
- MAX_REVISIONS=3 = 1 основная попытка + 3 доработки (до 4 прогонов
  Рабочего); после исчерпания — finalize со status=needs_manual_review,
  final_review НЕ вызывается.
- SandboxUnavailableError -> needs_manual_review без доработок.
- final_review вызывается ВНУТРИ finalize_node; при FINAL_MANAGER_REVIEW=
  false — пропуск (manager_calls за прогон = 1).
- RunInSandboxTool не регистрируется до этапа 6; tools_node ловит ЛЮБОЕ
  исключение инструмента и возвращает ToolMessage.
- tool_iterations увеличивает tools_node; при принудительном переходе по
  tool_cap static_check добавляет запись в warnings (route-функции чистые,
  warnings не пишут).
- recursion_limit: дефолт langgraph 10007 слишком велик (ошибка
  маршрутизации = тысячи вызовов LLM) -> в 4B ЯВНЫЙ recursion_limit
  с запасом над худшим случаем + тест на worst-case без
  GraphRecursionError.
- interrupt_before без checkpointer МОЛЧА игнорируется -> build_graph при
  human_review_enabled=True без checkpointer ОБЯЗАН падать при сборке;
  плюс тест: без паузы путь на review заканчивается в reject_node,
  а не в worker_node.
- README: статус, чекбоксы и таблица переходов обновляются в коммите 4B.
- 4B-2 (сборка графа):
  (1) ``build_graph`` НЕ читает config и не импортирует app.storage —
      все настройки и зависимости приходят аргументами;
  (2) ``recursion_limit`` задаётся ЯВНО по формуле
      ``2 * (1 + max_revisions) * (2 * max_tool_iterations + 6)``
      (для 3 и 8 -> 176); ``run_config`` возвращает готовый dict;
  (3) пауза (``interrupt_before``) ставится только при
      ``human_review_enabled=True`` И при наличии checkpointer; без
      checkpointer ``build_graph`` бросает ValueError (молчаливое
      игнорирование interrupt_before = фиктивная пауза).
- 4B-1 (зафиксировано приёмке):
  (а) manager_plan_node кладёт ``critical_action_type`` из плана
      (``plan.risk.action_type``), tools_node берёт его оттуда (fallback —
      ``plan.risk.action_type`` для состояний без узла планирования);
  (б) ``Artifact.sha256=None``: WriteFileTool хэш не отдаёт, поле в state.py
      опционально — фальшивое значение не подставляем;
  (в) ``review_approved`` не сбрасывается между ревизиями: одобрение человека
      действует на весь прогон (rework его не трогает);
  (г) при policy deny status остаётся кратко ``executing`` до reject_node,
      который ставит ``rejected`` (в RunStatus нет статуса «denied»);
  (д) static_check_node и sandbox_node пишут CheckResult в ``test_results``
      (operator.add) с ``attempt = revision_count + 1``; в sandbox — во всех
      ветках, где раннер отработал или отказал; ветки без запуска (нет .py,
      невалидный путь) CheckResult НЕ пишут.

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
6. ЗАКРЫТО (pre-stage-4, решение пользователя): {system} из
   MANAGER_PLAN/REVIEW_TEMPLATE УБРАН — system ходит отдельным первым
   SystemMessage (стабильный префикс для кэша провайдера); create_plan и
   final_review отправляют [SystemMessage, HumanMessage]. Repair-вызов —
   без system (один HumanMessage по MANAGER_REPAIR_TEMPLATE, осознанно,
   минимальная правка). Рабочие шаблоны уже были на отдельном SystemMessage
   (P7).
7. Решения по итогам правок P1–P9:
   * MissingApiKeyError — свой класс (в библиотеках его нет), бросается до
     создания клиента; финально.
   * BLOCKED — ЗАКРЫТО (pre-stage-4, решение пользователя): строго
     заглавными 'BLOCKED:' (промпт фиксирует регистр); любой другой регистр
     ("blocked:"/"Blocked:") = обычный вывод (status=completed) + публичная
     has_blocked_lookalike() (app/agents/worker.py, в __all__) — узел этапа
     4 по ней добавляет запись в warnings; parse_worker_reply warnings не
     возвращает. Пустая причина -> "не указана причина".
   * P8 tool_calls в structured-ответе: в установленной версии
     with_structured_output(method function_calling) делает
     bind_tools([schema], tool_choice=tool_name) — модель ПРИНУЖДАЕТСЯ к
     вызову единственного инструмента-схемы; парсер
     PydanticToolsParser(first_tool_only=True). В raw-AIMessage любые
     tool_calls неотличимы без контекста (plain list[dict]); отличать можно
     только по имени (tool_call['name'] == tool_name схемы). Поведение не
     менялось (согласование).

## Git-факты (проверено: git log)
Коммиты: 9f72f34 ("stage 0", содержит .env.example/app+tests __init__),
ae118d5 ("stage 1", правки блока 1 и S1–S7, 137 passed), 496be1d ("stage 2",
агенты + тесты, 198 passed до P-правок), 009effb ("stage 2 fixes", правки
P1–P9), bca6756 ("stage 3", инструменты и политика), 9cc35c8
("pre-stage-4 fixes", A–H + доработка одним мини-коммитом), 5b593a2
("stage 4A"), e5f4ec3 ("stage 4B-1"), 6583d2f ("stage 4B-2"),
1a51168 ("stage 5"), 32aa030 ("stage 6" — актуальная HEAD).
Этап 7 (SQLite-хранилище и CLI + 7-FIX) — в рабочем дереве, не закоммичен.

## Проверено по langgraph 1.2.20 (импорт/inspect, без кода)
a) StateGraph(RunState) собирается: get_type_hints не падает (Annotated-
   редьюсеры + future annotations), compile() и invoke пустого графа из двух
   узлов проходят.
b) RemoveMessage и REMOVE_ALL_MESSAGES (значение '__remove_all__') — в
   langgraph.graph.message (alias — langchain_core.messages.RemoveMessage);
   add_messages(base, [RemoveMessage(id=REMOVE_ALL_MESSAGES)]) -> [] —
   список очищается (мини-прогон).
c) compile(checkpointer=..., interrupt_before=...); interrupt_before БЕЗ
   checkpointer: compile и invoke проходят, пауза МОЛЧА игнорируется;
   get_state при этом роняет ValueError: No checkpointer set (т.е. пауза
   требует checkpointer, но ошибки compile/invoke не будет).
d) langgraph.checkpoint.memory.InMemorySaver (MemorySaver — тот же класс);
   get_state(config, *, subgraphs=False) -> StateSnapshot;
   update_state(config, values, as_node=None, task_id=None) -> RunnableConfig;
   после паузы snapshot.next = ('tools',) (кортеж узлов, перед которыми
   пауза); resume через invoke(None, config) — проверено.
e) get_graph().nodes = ['__end__', '__start__', <узлы>] — START='__start__',
   END='__end__' (константы langgraph.graph.START/END) — строки сверены с
   TRANSITIONS.
f) recursion_limit: дефолт 10007 (langgraph._internal._config.
   DEFAULT_RECURSION_LIMIT, env LANGGRAPH_DEFAULT_RECURSION_LIMIT); ключ
   config — "recursion_limit"; при превышении GraphRecursionError
   (langgraph.errors); эмпирика: цикл из одного узла при лимите N падает
   после N вызовов узла (N=7 -> 7 вызовов).
   ЗАКРЫТО (4B-2, проверено мини-прогоном a->b->c): один супершаг = ровно
   один вызов узла в линейной цепочке; при recursion_limit=N поднимается
   GraphRecursionError после N вызовов (N=3 -> 3 вызова и ошибка, N=4 ->
   3 вызова и успех). Рёбра условных узлов видны в get_graph() ТОЛЬКО с
   явным path_map — без него цели появляются после прогона.
g) Эмпирика худшего прогона (4B-2, реальный граф; пересчитано в 4B-2-FIX
   сырым Counter'ом по stream_mode="updates"): max_revisions=3,
   max_tool_iterations=8, Рабочий всегда зовёт инструмент, static всегда
   падает -> {'finalize_node': 1, 'manager_plan_node': 1, 'rework_node': 3,
   'static_check_node': 4, 'tools_node': 32, 'worker_node': 36} = 77
   супершагов при лимите 176 (запас ~2.3x). Формула разбивки:
   plan 1 + worker (1+max_revisions)*(max_tool_iterations+1)=4*9=36 +
   tools 4*8=32 + static 4 + rework 3 + finalize 1 = 77.
   update_state(config, {...}, as_node="human_review_node") + invoke(None,
   config) — рабочий способ resume после паузы.

## Открытые вопросы этапа 3
1. Расхождение ТЗ: решение 3.3' (risk_class=local_write, requires_network=
   False для RunInSandboxTool, обосновано) против пункта 3.6 test_shell
   ("risk_class external_write; requires_network True"). Реализовано
   решение 3.3' (явное решение с обоснованием в разделе «РЕШЕНИЯ»);
   зафиксировано в tests/test_shell.py (docstring) и здесь. ЗАКРЫТО в этапе 6
   (решение 3.3' сохранено: risk_class=local_write, requires_network=False —
   реальная изоляция в Docker с network_mode="none"/ro-rootfs/лимитами; см.
   «Решения этапа 6»).
2. Базовая линия этапа 3: 216 passed (не 198 из коммита 496be1d) — это
   закоммиченный stage 2 + правки P1–P9 (сейчас тоже закоммичены, 009effb),
   зафиксировано в этом HANDOFF; расхождение с ТЗ этапа 3 не ошибка.
3. Примечание для этапа 4 (из решения 3.4): action_type берётся из плана
   менеджера (ManagerPlan.risk.action_type), risk_class каждого вызова —
   из реестра (registry.get(tool_name).risk_class), а НЕ из оценки
   менеджера. ToolLogEntry.risk_class заполнять из спеки.
4. ЗАКРЫТО (pre-stage-4): fs.py импортирует публичный
   app.state.check_relative_path (единый источник правил путей, решение 3.2
   «те же правила, что в state.py»); функция объявлена публичной и добавлена
   в __all__.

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
- Работа по этапам: после каждого этапа стоп и отчёт; Текущий этап: этап 7
  СДЕЛАН (не закоммичен), этап 8 НЕ НАЧАТ.
- Тесты без сети и ключей; реальный API не вызывать. Docker-тесты — только
  явно: `$env:SANDBOX_TEST_IMAGE="python:3.12-slim"; pytest -m docker -rs`;
  без `SANDBOX_TEST_IMAGE` они честно skipped (не падают).
- Новые зависимости только с согласования; сигнатуры библиотек проверять
  импортом, не по памяти.
- git commit/push делает только пользователь.
- В чат — только диффы и итоговые строки проверок, не полные файлы/логи.
