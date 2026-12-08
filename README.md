# Мультиагентная система генерации и проверки скриптов

Система на **LangGraph**: по текстовой задаче пользователя дорогой
**менеджер** (только планирование и классификация риска, без инструментов)
и дешёвый **воркер** (код + инструменты) пишут и правят скрипты; результат
проверяется статически, запускается в песочнице, при необходимости
прогон останавливается на одобрение человека. Главный принцип — экономия
токенов: дорогая модель не делает рутину.

> **Статус: готовы этапы 0–8 и 10.1** — граф собран, чекпоинтер с resume есть,
> Docker-песочница работает, прогоны пишутся в SQLite, есть CLI
> (`plusvibe` / `python -m app`): `doctor`, `run`, `resume`, `list`, `show`,
> `prune`. Ждёт приёмки пользователя: живой `doctor` с реальным ключом.
>
> Этап 6: реальный Docker-прогон выполнен пользователем — 5/5
> (`SANDBOX_TEST_IMAGE` + `pytest -m docker -rs`, раздел «Тесты»).
>
> Этап 7: журнал `runs.db` + SQLite-чекпоинтер в одном файле.
> Этап 8: устойчивость CLI (код 5 при сбое выполнения), `prune`, `doctor`,
> удалена заглушка песочницы (прогон — только через `sandbox_node`).
> Этап 10.1: изоляция рабочей директории `WORK_DIR/<run_id>` и `sha256`
> артефактов (см. разделы ниже).

## Требования

- Python 3.11+ (проверено на .venv проекта).
- Docker Desktop (локальный демон + образ `python:3.12-slim`) — нужен
  песочнице; без Docker прогон завершается `needs_manual_review` (fail closed).
- Ключ PlusVibe API в `PLUSVIBE_API_KEY` (живой вызов модели).

## Установка

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e .[dev]   # Windows
# .venv/bin/pip install -e .[dev]              # Linux/macOS
copy .env.example .env                          # Windows (cp — Linux/macOS)
```

`.env` лежит в корне проекта; значения из реального окружения приоритетнее
файла. Ключ API в файл можно не писать — `doctor` и `run` скажут, если его нет.

## Быстрый старт

```bash
python -m app doctor         # 1) окружение + обе модели
python -m app models         # 2) какие ID доступны ключу
python -m app run --task "напиши скрипт hello.py" # 3) прогон (код 0/1/2/4)
python -m app resume <run_id> --approve           # 4) если была пауза
python -m app show <run_id>                       # карточка прогона
python -m app prune --keep 20                     # уборка старых прогонов
```

## Проверка окружения (`doctor`)

```bash
python -m app doctor
```

Что печатает: `BASE_URL`, `MANAGER_MODEL`, `WORKER_MODEL` (ключ НИКОГДА не
печатается — только «задан/не задан»), затем по строке OK/FAIL на каждую из
двух моделей (живой мини-вызов с промптом «reply with the single word: ok»).

Коды возврата: `0` — обе модели ответили; `3` — нет ключа/неверная
конфигурация; `5` — модель не ответила (в т.ч. 404 от прокси — тогда печатается
подсказка про суффикс `/v1` в `BASE_URL`).

Пустой `content` успехом НЕ считается: печатаются `finish_reason` и признак
`reasoning_content`, код 5. При 502/«Модель недоступна» печатается подсказка
`список доступных ID: python -m app models (GET /models)` — этот код говорит
не о ключе и не о нашем коде, а об ID, которого у ключа нет.

## Этапы

- [x] Этап 0 — каркас репозитория, `config.py`, `.env.example`, `pyproject.toml`
- [x] Этап 1 — схема состояния (`app/state.py`) и контракты
- [x] Этап 2 — агенты и разделение моделей (`app/agents/`)
- [x] Этап 3 — инструменты и политика доступа (`app/tools/`, `app/policy/`)
- [x] Этап 4 — сборка графа (`app/graph/`)
- [x] Этап 5 — checkpointer, пауза и resume (`app/graph/checkpointer.py`, `app/graph/resume.py`)
- [x] Этап 6 — песочница (`app/sandbox/runner.py`; реальный прогон выполнен пользователем: 5/5, `SANDBOX_TEST_IMAGE`)
- [x] Этап 7 — хранение прогонов и CLI (`app/storage/`, `python -m app`)
- [x] Этап 8 — `prune`/`doctor`, код 5 при сбое выполнения, уборка (заглушка песочницы удалена)

## Решения

- `WORK_DIR` и `RUNS_DB_PATH` — относительные пути разрешаются в абсолютные от корня проекта в config; имя БД совпадает с .gitignore.
- Песочница: образ `python:3.12-slim` (дефолт, переопределяется env); requires-python остаётся `>=3.11`.
- Один ключ API: `PLUSVIBE_API_KEY` (SecretStr, не попадает в repr/логи); раздельных ключей нет.
- `.env` читается из корня проекта при построении настроек (python-dotenv,  `dotenv_values`), импорт без побочных эффектов; реальный env приоритетнее файла; `build_settings(env_file=None)` отключает файл в тестах.

## Конфигурация

Все настройки читаются из переменных окружения (или файла `.env`) с
безопасными дефолтами — `import config` работает без ключей. Полный список
переменных с комментариями — в [`.env.example`](.env.example); имена
переменных совпадают 1:1 с полями `config.Settings`. Ключи только через env.

Посмотреть текущие настройки:

```bash
python -c "import config; print(config.get_settings())"
```

## Граф

Собирается `app/graph/builder.py::build_graph(...)`: 9 узлов, имена — из
`app/graph/routes.py`. Условные рёбра заданы с явным `path_map`, поэтому
`get_graph()` показывает ВСЕ цели, а не только фактически пройденные.

### Граф переходов

Источник таблицы — `routes.TRANSITIONS` (сверяется тестом
`tests/test_readme.py`). `__start__`/`__end__` — служебные узлы langgraph.

| Источник | Цели |
|---|---|
| `__start__` | `manager_plan_node` |
| `manager_plan_node` | `finalize_node`, `human_review_node`, `reject_node`, `worker_node` |
| `human_review_node` | `reject_node`, `rework_node`, `worker_node` |
| `worker_node` | `finalize_node`, `static_check_node`, `tools_node` |
| `tools_node` | `worker_node` |
| `rework_node` | `worker_node` |
| `static_check_node` | `finalize_node`, `rework_node`, `sandbox_node` |
| `sandbox_node` | `finalize_node`, `rework_node` |
| `reject_node` | `__end__` |
| `finalize_node` | `__end__` |

### Узлы

| Узел | Что делает | status после |
|---|---|---|
| `manager_plan_node` | план менеджера + `policy.decide` по плану | `executing` / `awaiting_review` / `needs_manual_review` |
| `human_review_node` | pass-through; пауза — `interrupt_before` | без изменений |
| `worker_node` | execute / rework / продолжение tool-цикла | `executing` / `needs_manual_review` |
| `tools_node` | tool_calls по одному, policy ДО исполнения | без изменений |
| `static_check_node` | `check_scripts` + `CheckResult(kind=static)` | без изменений |
| `sandbox_node` | прогон в песочнице + `CheckResult(kind=sandbox)` | `needs_manual_review` при отказе раннера |
| `rework_node` | `start_revision` + сброс `messages` одним обновлением | `reworking` |
| `finalize_node` | финальный `final_review` (или пропуск) | `done` / `needs_manual_review` |
| `reject_node` | отказ без LLM | `rejected` |

### Схема (mermaid)

Сгенерировано `compiled.get_graph().draw_mermaid()` — тест
`test_readme.py` сверяет блок с фактическим графом.

```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	manager_plan_node(manager_plan_node)
	human_review_node(human_review_node<hr/><small><em>__interrupt = before</em></small>)
	worker_node(worker_node)
	tools_node(tools_node)
	static_check_node(static_check_node)
	sandbox_node(sandbox_node)
	rework_node(rework_node)
	finalize_node(finalize_node)
	reject_node(reject_node)
	__end__([<p>__end__</p>]):::last
	__start__ --> manager_plan_node;
	human_review_node -.-> reject_node;
	human_review_node -.-> rework_node;
	human_review_node -.-> worker_node;
	manager_plan_node -.-> finalize_node;
	manager_plan_node -.-> human_review_node;
	manager_plan_node -.-> reject_node;
	manager_plan_node -.-> worker_node;
	rework_node --> worker_node;
	sandbox_node -.-> finalize_node;
	sandbox_node -.-> rework_node;
	static_check_node -.-> finalize_node;
	static_check_node -.-> rework_node;
	static_check_node -.-> sandbox_node;
	tools_node --> worker_node;
	worker_node -.-> finalize_node;
	worker_node -.-> static_check_node;
	worker_node -.-> tools_node;
	finalize_node --> __end__;
	reject_node --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```

Сплошная стрелка — безусловное ребро, пунктир — условное (`route_*`).

### Лимиты и пауза

- `recursion_limit` задаётся ЯВНО: `builder.recursion_limit_for(max_revisions,
  max_tool_iterations)` = `2 * (1 + max_revisions) * (2 * max_tool_iterations + 6)`
  (для дефолтов 3 и 4 → **112**; для 3 и 8 → 176 — прежний дефолт tool-итераций);
  дефолт langgraph 10007 при ошибке маршрутизации означал бы тысячи вызовов LLM.
  Готовый конфиг — `builder.run_config(...)`.
- `SANDBOX_ENABLED=false` НЕ удаляет узел песочницы из графа (иначе разошлись
  бы `routes.TRANSITIONS`, mermaid в README и `path_map`): `route_after_static`
  при этом ведёт в `finalize_node`, а `finalize_node` НЕ даёт статус `done` —
  «не запускали» ≠ «проверено» (status `needs_manual_review` + warning).
- Пауза (`interrupt_before`) ставится ТОЛЬКО при `human_review_enabled=True`
  и требует checkpointer: без него `build_graph` бросает `ValueError`
  (langgraph игнорирует `interrupt_before` без checkpointer молча).
- Решения политики — таблица ниже (этап 3).

### Политика доступа (этап 3) — таблица решений

`app/policy/risk.decide(action_type, risk_class, human_review_enabled)`;
решение — по `risk_class` из реестра инструментов (не по оценке менеджера).
Ячейка = `(allowed, review_required)`. Таблица совпадает 1:1 с
`tests/test_policy.py` (5 × 4 × 2 = 40 кейсов).

| action_type \ (risk_class, review) | (read_only, off) | (read_only, on) | (local_write, off) | (local_write, on) | (external_write, off) | (external_write, on) | (paid, off) | (paid, on) |
|---|---|---|---|---|---|---|---|---|
| concept_review | (True, False) | (True, True) | (True, False) | (True, True) | (False, False) | (True, True) | (False, False) | (True, True) |
| paid_action_review | (True, False) | (True, True) | (True, False) | (True, True) | (False, False) | (True, True) | (False, False) | (True, True) |
| external_service_review | (True, False) | (True, True) | (True, False) | (True, True) | (False, False) | (True, True) | (False, False) | (True, True) |
| large_code_review | (True, False) | (True, True) | (True, False) | (True, True) | (False, False) | (True, True) | (False, False) | (True, True) |
| normal_execution | (True, False) | (True, False) | (True, False) | (True, False) | (False, False) | (True, True) | (False, False) | (True, True) |

`review` = `human_review_enabled` (off/on). Правила в порядке применения:
1) `risk_class ∈ {paid, external_write}` и review=off → `(False, False)`;
2) `risk_class ∈ {paid, external_write}` и review=on → `(True, True)`,
   независимо от `action_type` (менеджер не может занизить риск);
3) `action_type=normal_execution` (read_only/local_write) → `(True, False)`;
4) иначе → `(True, review)`. Ключевой кейс: `normal_execution` +
`external_write` + review=on → `(True, True)` (покрывается тестом).

## CLI

Точки входа — `python -m app ...` и установленный скрипт `plusvibe ...`
(`[project.scripts]`). Журнал и чекпоинтеры живут в ОДНОМ файле SQLite
(`RUNS_DB_PATH`, по умолчанию `runs.db`).

```bash
python -m app run --task "..."                  # запуск прогона
python -m app run --task "..." --human-review   # с паузой на одобрение
python -m app list                              # последние прогоны
python -m app show <run_id>                     # полная карточка
python -m app resume <run_id> --approve         # одобрить и продолжить
python -m app resume <run_id> --feedback "..."  # правки -> доработка
python -m app resume <run_id> --reject          # отклонить
python -m app prune --keep 10                   # оставить 10 свежих прогонов
python -m app doctor              # проверка окружения
python -m app models              # ID, доступные моему ключу
python -m app models --grep claude              # фильтр по подстроке
```

`--json` есть у всех подкоманд; `--db PATH` — у работающих с журналом
(`run`, `list`, `show`, `resume`, `prune`). У `run`/`resume` `--json` — это
запись журнала и ключ `paused`.

`python -m app models` — ОДИН запрос `GET {BASE_URL}/models` (без LLM):
печатает ID, доступные ключу, и сверяет их с `MANAGER_MODEL`/`WORKER_MODEL`;
для отсутствующего ID — похожие варианты. Коды: `0` — оба ID из настроек
в списке, `3` — нет ключа ИЛИ ID из настроек нет в списке, `5` — запрос
`/models` не удался (сеть/HTTP/формат). Это замена угадыванию:
«502 — Не удалось прочитать ответ модели» на конкретном имени ничего не
говорит о том, какие имена у ключа есть.

`list` печатает СОКРАЩЁННЫЙ `run_id` (8 символов: полный 32-символьный
хеш делает строку таблицы нечитаемой). Поэтому `show` и `resume` принимают
не только полный `run_id`, но и УНИКАЛЬНЫЙ префикс:

```bash
python -m app list         # a24f2cf0  2026-05-04T...  done  ...
python -m app resume a24f2cf0 --approve          # префикс разрешается в полный run_id
```

Точное совпадение ВСЕГДА приоритетнее префиксного; неоднозначный префикс
не выбирает «первый попавшийся», а печатает кандидатов и возвращает код 3.

Правила, которые CLI проверяет ДО запуска (нарушение — код 3, состояние
и журнал не меняются):

- `resume` требует РОВНО ОДИН режим из трёх: `--approve`, `--reject` или
  `--feedback TEXT` (непустой после `strip`). Ни одного флага, пустой
  `--feedback` и любые пары флагов (в том числе `--reject --feedback`)
  отклоняются: «отклонить с правками» — противоречивая команда, а не
  «одобрить с правками».
- `run` с уже занятым `--thread-id` отклоняется: `run_id` = `thread_id`
  чекпоинтера, и повторный запуск перезаписал бы чужой прогон. Продолжить
  существующий прогон — `resume`.
- `prune` требует `--keep >= 1`; прогоны в статусе `awaiting_review` НЕ
  удаляются (человек ещё не принял решение) — они показываются в выводе
  как пропущенные. `--dry-run` ничего не меняет (и каталог прогона
  `WORK_DIR/<run_id>` не удаляет).
- `run` с невалидным `--thread-id` отклоняется (код 3, каталог и запись
  журнала не создаются): run_id становится ИМЕНЕМ КАТАЛОГА внутри `WORK_DIR`,
  поэтому допустим только `^[a-z0-9][a-z0-9._-]{0,63}$` без хвостовой точки
  (строчные латинские буквы, цифры, `.`, `_`, `-`; 1–64 символа),
  и НЕ зарезервированное имя устройства Windows (`con`, `prn`, `aux`, `nul`,
  `com1`–`com9`, `lpt1`–`lpt9`; часть до первой точки — `nul.txt` тоже). Без флага
  используется `uuid4().hex` — он проходит ту же проверку. `resume`
  перепроверяет run_id ИЗ ЖУРНАЛА тем же правилом; `prune` валидирует
  run_id той же проверкой перед удалением каталога — испорченная запись
  журнала не может стать `rm -rf` по произвольному имени.
- `prune --json` отдаёт: `runs` — сколько прогонов затронуто (в
  `--dry-run` — сколько БУДЕТ затронуто, в БД ничего не меняется),
  `protected` — пропущенные `awaiting_review`, `dry_run` — был ли режим
  проверки. Отдельного поля про чекпоинты НЕТ сознательно: удаление идёт
  по одному `thread_id` на прогон, поэтому такое поле всегда равнялось бы
  `runs`, а читалось бы как «число строк» — строки `checkpoints`/`writes`
  сносит `delete_thread` целиком, и их количество — внутренняя деталь
  чекпоинтера. Пример: `{"dry_run": false, "runs": 1, "protected": []}`.

### Коды возврата

| Код | Значение |
|---|---|
| 0 | `done` |
| 1 | `needs_manual_review` |
| 2 | `rejected` |
| 3 | ошибка конфигурации/инфраструктуры ДО старта (нет ключа, прогон не в `awaiting_review`, запись не найдена, неоднозначный префикс `run_id`, неверная комбинация флагов `resume`, занятый ИЛИ невалидный `run_id` (формат см. «Рабочая директория прогона»), отсутствие каталога прогона у `resume`, `prune --keep < 1`, `models`: ID из настроек нет в списке) |
| 4 | пауза: прогон ждёт решения человека -> `resume <run_id> --approve` |
| 5 | внутренняя ошибка ВЫПОЛНЕНИЯ: `invoke` бросил исключение (в т.ч. `GraphRecursionError`); прогон помечается `needs_manual_review`, трейсбек НЕ печатается; `doctor`/`models`: живой запрос не удался |

`--feedback` означает «одобряю план, но с правками»: прогон уходит в
доработку (`rework`), а `review_approved` остаётся True — иначе для
review-плана политика запретила бы Рабочему вызовы инструментов, и
исправить было бы нечего.

Подсказка про суффикс `/v1` печатается, если в `errors`/`warnings` есть
`404`/`NotFound`: менеджер ловит ошибку прокси ВНУТРИ и возвращает её
строкой, поэтому исключение с кодом 404 наружу не выходит.

### Рабочая директория прогона (ЭТАП 10.1)

Каждый прогон работает в СОБСТВЕННОМ каталоге `WORK_DIR/<run_id>`:

- `run` создаёт его ЯВНО до старта графа (ошибка создания — код 3, запись
  журнала не создаётся); инструменты, `static_check` и песочница получают
  именно его. Два прогона подряд имеют РАЗНЫЕ каталоги, поэтому артефакт
  от чужого прогона в прогон не попадает (в журнале обоих — `action=
  "created"`).
- `resume` восстанавливает каталог из `run_id` прогона (НЕ из текущего
  ввода) и НЕ очищает его: артефакты, записанные до паузы, остаются на
  месте.
- `run` с уже СУЩЕСТВУЮЩИМ каталогом `WORK_DIR/<run_id>` — код 3
  («остаток прерванного прогона»): содержимое не трогается, автоматической
  чистки нет — удалите вручную или возьмите другой `--thread-id`.
- Сбой ДО записи в журнал (нет ключа, ошибка сборки) → созданный им
  каталог убирается автоматически; после записи — не трогается (его
  уберёт `prune`).
- `resume` прогона, созданного до этапа 10 (каталога `WORK_DIR/<run_id>`
  нет), НЕВОЗМОЖЕН: код 3 «каталог прогона отсутствует», без fallback на
  корень `WORK_DIR` — перезапустите задачу новым прогоном `run`.
- `prune` удаляет каталог `WORK_DIR/<run_id>` ПОСЛЕ успешного удаления
  чекпоинтов и записи журнала, идемпотентно (нет каталога — не ошибка),
  с учётом `--dry-run`/`--json` и защиты `awaiting_review`. Если каталог
  удалить не удалось (занятый файл, права), `prune` НЕ падает: в STDERR
  печатается предупреждение «каталог … не удалён: …; удалите вручную»,
  а stdout при `--json` остаётся чистым JSON.
- `path` в артефактах остаётся ОТНОСИТЕЛЬНЫМ (`show`/`list` не печатают
  абсолютные пути).

### Целостность артефактов: sha256 (ЭТАП 10.1)

- `write_file` считает `sha256` содержимого в момент записи и возвращает
  его в результате; артефакт в журнале несёт этот хеш (`Artifact.sha256`).
- Повторная запись того же пути НЕ дублирует артефакт: запись на путь одна,
  `action` становится `"modified"`, `sha256` — от последнего содержимого.
- Перед `static_check` и перед `sandbox` хеш каждого артефакта
  ПЕРЕСЧИТЫВАЕТСЯ с диска. Несовпадение — файл подменён или исчез:
  - в `static_check` — ошибка вида `main.py: content hash mismatch
    (recorded ..., actual ...)` → обычный маршрут rework;
  - в `sandbox` — запуск НЕ выполняется (`runner.run` не вызывается),
    `CheckResult(kind=sandbox, passed=False)`, статус
    `needs_manual_review` (fail closed).
- Если инструмент не вернул хеш — `Artifact.sha256` остаётся `None` и в
  `warnings` появляется запись о невозможности проверки целостности
  (не молчать).
- Хеширование только внутри каталога прогона; путь проверяется тем же
  механизмом, что и инструменты (`check_relative_path`); symlink и выход
  за каталог — отказ (проверка невозможна = mismatch).

## Запуск

Граф собирается программно (то же делает `app.cli._build_compiled`):

```python
from app.graph.builder import build_graph, run_config

compiled = build_graph(
    manager=...,
    worker=...,
    registry=...,
    runner=...,
    work_dir=...,
    human_review_enabled=False,
    final_manager_review=False,
    max_revisions=3,
    max_tool_iterations=4,
    sandbox_timeout_seconds=30,
)
state = compiled.invoke(
    initial_state("задача", human_review_enabled=False), run_config(3, 4, "run-1")
)
```

Реальный Docker-раннер песочницы — `app/sandbox/runner.py` (`DockerRunner`):
`--network none`, read-only rootfs, `cap_drop=ALL`, лимиты памяти/CPU/pids,
рабочая директория смонтирована `ro` (писать можно только в tmpfs `/tmp`).
Нет Docker или образа локально — `SandboxUnavailableError` (fail closed,
без fallback на хост). Завершение ожидается опросом `Container.reload()` с
дедлайном; при таймауте — `kill()` и `remove(force=True)` в `finally`.
Контракт — `app.sandbox/protocol.py` (`SandboxRunner`).

## Как добавить новый инструмент

1. Создать подкласс `langchain_core.tools.BaseTool` (см. `app/tools/fs.py`):
   имя/description, pydantic-поля `work_dir`, `risk_class`,
   `requires_network`, реализация `_run(...)`; все IO — только внутри
   `work_dir` (правила путей — `app.state.check_relative_path`), ошибки —
   `ToolException`.
2. Обернуть в `ToolSpec` из `app/tools/registry.py`:
   `ToolSpec(name=..., description=..., risk_class=..., requires_network=..., tool=...)`
   — `risk_class` берётся из `app.state.RiskClass` и это ЕДИНСТВЕННЫЙ
   источник риска для policy (решение (б)).
3. Добавить в реестр: `registry.add(spec)` (дубли и несовпадение
   `spec.name != tool.name` отклоняются). Рабочий получает инструменты
   через `registry.all()` → `bind_tools`; `tools_node` (реализован в
   этапе 4) находит спеку через `registry.get(name)` и гонит каждый вызов
   через `app.policy.decide(...)` до исполнения.

Реестр НЕ исполняет инструменты — только хранит спецификации.

## Как переключить модели

Модели задаются переменными окружения `MANAGER_MODEL` / `WORKER_MODEL`
(см. `.env.example`): менеджер — дорогая модель без инструментов, Рабочий —
дешёвая модель с `bind_tools`. Смена модели — только через env, кода менять
не нужно.

## Разработка

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e .[dev]   # Windows
# venv/bin/pip install -e .[dev]                # Linux/macOS

ruff check .        # линт
mypy                # типы (strict)
pytest              # unit-тесты (без сети и без ключей; docker-тесты skipped)
pytest -m docker -rs   # Docker-тесты (нужен образ из SANDBOX_TEST_IMAGE)
```

### Docker-тесты (этап 6)

Docker-тесты помечены `@pytest.mark.docker` и требуют локально установленного
образа из `SANDBOX_TEST_IMAGE` (pull в тестах НЕ выполняется — сети нет). Без
переменной, без демона или без образа они честно skipped, поэтому обычный
`pytest` Docker не требует.

```bash
# Windows PowerShell
docker pull python:3.12-slim
$env:SANDBOX_TEST_IMAGE="python:3.12-slim"; pytest -m docker -rs
```

```bash
# Linux / macOS
SANDBOX_TEST_IMAGE=python:3.12-slim pytest -m docker -rs
```

После прогона контейнеров `sbx-` остаться не должно (`docker ps -a`) — раннер
удаляет контейнер в `finally` (`remove(force=True)`).

Полный список версий — в `requirements.lock.txt` (пересобран в stage 7 из
`pip freeze` чистого venv; регенерируется при смене зависимостей).

## Переменные окружения

| Переменная | Смысл |
|---|---|
| `PLUSVIBE_API_KEY` | единственный ключ API (`SecretStr`, в логи не попадает) |
| `BASE_URL` | адрес OpenAI-совместимого прокси PlusVibe (литерал только в `config.py`) |
| `MANAGER_MODEL`, `WORKER_MODEL` | ID моделей: дорогая для менеджера, дешёвая для Рабочего |
| `TEMPERATURE`, `REQUEST_TIMEOUT_SECONDS` | параметры вызова модели |
| `STRUCTURED_OUTPUT_MODE` | `json` (по умолчанию) или `tool` — режим структурированного вывода менеджера |
| `FINAL_MANAGER_REVIEW` | нужен ли один `final_review` менеджера в конце (дефолт `false` — экономия) |
| `HUMAN_REVIEW_ENABLED` | ставить ли паузу на одобрение человека |
| `MAX_REVISIONS`, `MAX_TOOL_ITERATIONS` | лимиты ревизий (3) и tool-итераций (4; было 8) |
| `SANDBOX_ENABLED` | запускать ли скрипт в Docker (дефолт `true`; `false` — только статическая проверка, прогон не станет `done`) |
| `WORK_DIR` | корень рабочих каталогов (абсолютный после разрешения); каждый прогон работает в `WORK_DIR/<run_id>` (этап 10.1) |
| `RUNS_DB_PATH` | файл SQLite: журнал `runs` + чекпоинты (по умолчанию `runs.db`) |
| `SANDBOX_IMAGE`, `SANDBOX_MEMORY_LIMIT`, `SANDBOX_CPU_LIMIT`, `SANDBOX_TIMEOUT_SECONDS` | параметры Docker-песочницы |
| `SANDBOX_TEST_IMAGE` | ТОЛЬКО для тестов: образ для `pytest -m docker` |

## Ограничения и известные остатки

- `/work` смонтирован `ro`: скрипт может писать только в `tmpfs` `/tmp`
  (docker-тесты `workdir_read_only` / `tmpfs_writable` это фиксируют).
  СЛЕДСТВИЕ (решение принято): песочница ПРОВЕРЯЕТ скрипт, а не производит
  артефакты — файлы результата создаются ДО запуска инструментом
  `write_file`. Скрипт, который пытается создать файл рядом с собой,
  получит `[Errno 30] Read-only file system` и ненулевой код возврата: это
  ожидаемое поведение, а не баг изоляции. Обходы через CWD/`tempfile`
  в скрипте тоже не годятся: `final_review` справедливо считает такой ход
  подменой критерия приёмки («exit 0» без записи в нужное место).
- Транспортные сбои docker-py (`requests.exceptions.ConnectionError` из
  `container.create`/`logs`/`remove`) не превращаются в
  `SandboxUnavailableError`: узел графа ловит любое исключение и переводит
  прогон в `needs_manual_review` (fail closed держится, но контракт «любая
  ошибка docker -> SandboxUnavailableError» не буквальный).
- Автоочистки чекпоинтов нет: `runs.db` растёт (~1,2 МБ на прогон), уборка —
  вручную через `prune --keep N` (прогоны в `awaiting_review` не удаляются).
- `prune` НЕ атомарен: `SqliteSaver.delete_thread` коммитит сам, поэтому общей
  транзакции на все прогоны нет. Сбой посередине оставит часть прогонов уже
  удалённой, часть — нет, и `prune` не откатит сделанное. Это безопасно:
  повторный запуск идемпотентен — он видит только оставшиеся прогоны и
  доводит дело до конца (второй `prune --keep 1` вернёт «удалено прогонов: 0»
  и код 0). Сирот при этом не возникает: чекпоинты удаляются ДО строки журнала.
- На Linux/CI фикстура `no_real_network` блокирует unix-сокет docker, поэтому
  живой Docker-прогон делается только локально (`pytest -m docker`).
- Живой вызов API с реальным ключом и проверка 404 -> подсказка про `/v1`
  остаются за пользователем (`python -m app doctor`). `doctor` считает успехом
  ТОЛЬКО непустой `content`: при пустом ответе он печатает `finish_reason`
  и наличие `reasoning_content` и возвращает код 5 (причина —
  reasoning-модели тратят бюджет на `reasoning_content`, при малом
  `max_tokens` content пуст; `_DOCTOR_MAX_TOKENS = 256`).
- `requirements.lock.txt` пересобран в этапе 7 (stage 7) и закоммичен вместе с
  ним; регенерируется командой `pip freeze` при смене зависимостей.

## Тесты

```bash
pytest                       # обычные тесты: без сети, ключей и Docker
pytest -m docker -rs         # Docker-тесты (нужен SANDBOX_TEST_IMAGE + демон)
pytest -m live               # живой вызов API (нужен реальный ключ; по умолчанию skipped)
```

Docker-тесты без переменной/демона/образа честно skipped, поэтому обычный
`pytest` Docker не требует. Живой `-m live` по умолчанию не запускается.