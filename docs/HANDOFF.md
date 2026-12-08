# HANDOFF: состояние проекта

Обновлено: ЭТАП 10.3 (только документация) поверх коммита a13a105
("stage 10.1+10.2"). HEAD = a13a105; этапы 10.1 и 10.2 ЗАКОММИЧЕНЫ.
Разделы: «ЭТАП 10.1 — изоляция рабочей директории и sha256 артефактов
(факт)», «ЭТАП 10.2 — фиксы поверх незакоммиченного 10.1» и
«Живая приёмка 10.1 (live-a1, live-a2)». Этап 8 и hotfix после него
закоммичены: 308f914 ("stage 8"), 0c5af90 (hotfix: doctor empty-content,
blocked on reasoning truncation, run_id prefix, entrypoint strip),
9f2f02f (docs: решение (в) по ro `/work`). Стартовый коммит этапа 9 —
9f2f02f.

Коммиты: 9f72f34 (stage 0), ae118d5 (stage 1), 496be1d (stage 2),
009effb (stage 2 fixes), bca6756 (stage 3), 9cc35c8 (pre-stage-4 fixes),
5b593a2 (stage 4A), e5f4ec3 (stage 4B-1), 6583d2f (stage 4B-2),
1a51168 (stage 5), 32aa030 (stage 6), fe9f419 (stage 7), 308f914 (stage 8),
0c5af90 (hotfix после stage 8), 9f2f02f (docs: решение (в) — ro `/work`),
8178fab (stage 9), f7edb34 (stage 9.2), 0731bea (stage 9.4),
a13a105 (stage 10.1+10.2) — HEAD.
ЭТАП 10.3 (только этот документ) — в рабочем дереве, коммит выполняет
пользователь.

## Правило ведения HANDOFF (9.4)
Любой раздел, описывающий СОСТОЯНИЕ репозитория или тестов, обязан
содержать строку «актуально на коммит <hash>». При расхождении раздела
и кода ВЕРИТЬ КОДУ И GIT, А НЕ РАЗДЕЛУ: раздел может устареть (это
штатно — код меняется, HANDOFF — историческая хроника), а повторяющиеся
ложные выводы («файл не парсится») в отчётах 9.1/9.2 выросли именно из
чтения устаревшего раздела как текущего.

## Как продолжить работу
- Точки входа: `app/cli.py` (7 подкоманд: run/list/show/resume/prune/doctor/
  models, коды возврата 0-5) — ЕДИНСТВЕННОЕ место, читающее
  `config.get_settings()`.
- Граф: `app/graph/builder.py` (`build_graph`, `run_config`),
  `app/graph/routes.py` (имена узлов + `TRANSITIONS`),
  `app/graph/nodes.py` (9 узлов), `app/graph/static_check.py`,
  `app/graph/checkpointer.py` (`make_sqlite_checkpointer`),
  `app/graph/resume.py` (`pending_review`/`submit_decision`/`resume`).
- Хранилище: `app/storage/db.py` (схема/WAL) и `app/storage/runs.py`
  (`save_run`/`get_run`/`list_runs`/`list_old_run_ids`/`delete_run`/`mark_failed`).
- Тесты: `.venv\Scripts\python.exe -m pytest` (без сети/ключей/Docker);
  `-m docker` — с `SANDBOX_TEST_IMAGE`; `-m live` — живой вызов API.
  ВНИМАНИЕ (приёмка 9.1): УСТАРЕЛО, актуально на коммит 9f2f02f; текущее
  состояние — раздел «Приёмка этапа 9.1» ниже. Тогда `tests/test_cli.py`
  в рабочем дереве НЕ ПАРСИЛСЯ (в строке 1 лишние байты `С С` перед
  открывающим `"""`), и `pytest`/`ruff`/`mypy` падали на СИНТАКСИСЕ.
  Дефект устранён пользователем (коммит 8178fab: полный прогон
  `943 passed, 6 skipped`), сейчас файл ВАЛИДЕН.
- Известные остатки — раздел «Открытые пункты после проекта» ниже.
- При 404: сначала `python -m app doctor` (печатает BASE_URL и OK/FAIL по
  обеим моделям); подсказка «возможно, нужен суффикс /v1» печатается и в
  `run`/`resume`, и в `doctor`. При 502 подсказка другая:
  `python -m app models` (какие ID реально доступны ключу). Факты живой
  проверки API — раздел «Живая проверка API (факт)» ниже.

## Живая проверка API (факт)
Выполнена пользователем ПОСЛЕ stage 8 (308f914): сырой POST
`BASE_URL + "/chat/completions"` (без langchain), 12 моделей × 3 попытки.
- HTTP 502 (стабильно, 3/3) — сторона провайдера, наш код ни при чём:
  claude-sonnet-5.5, deepseek-v4.1-flash, deepseek-v4-pro-0813, glm-5.4.
- HTTP 200: deepseek-v4.1-flash-1017, deepseek-v4-flash-0731:free,
  glm-5.3-flash:free. При max_tokens=256 — content='ok', finish='stop',
  reasoning=True; при max_tokens=16 — finish='length' и пустой content:
  ВСЕ доступные модели — reasoning (reasoning_content), им нужен max_tokens
  заметно больше 16 (поэтому `_DOCTOR_MAX_TOKENS = 256`).
- ID БЕЗ префикса провайдера: слеш -> 400 «Модель недоступна для этого
  API-ключа».
- BASE_URL — с суффиксом `/v1` (фактом подтверждено; решение «не добавлять
  суффикс в код» сохранено).
- ФАКТ этапа 9 (живой `python -m app models`, т.е. `GET {BASE_URL}/models`):
  claude-sonnet-5.5 ПРИСУТСТВУЕТ в каталоге этого ключа. Значит 502 —
  сбой канала/провайдера, а НЕ следствие неверного имени модели. Прежняя
  формулировка «точные ID неизвестны» (как и «ID живым вызовом не
  проверены») УСТАРЕЛА: имена известны из каталога, а доступность
  конкретного ID проверяется командой `models` (код 3 — ID из настроек нет
  в списке). В прогоне приёмки 9.1 живой вызов НЕ повторялся (без сети).
- Открытые пункты: повторная проверка 502 у провайдера; вернуть менеджера
  на claude-sonnet-5.5, когда маршрут оживёт; оценить бюджет
  reasoning-менеджера по полю budget в журнале.
- ДОПОЛНЕНИЕ пользователя (после hotfix): на stage 8 (без hotfix) doctor
  на deepseek-v4.1-flash-1017 печатал «manager: OK ->» и «worker: OK ->»
  с ПУСТЫМ содержимым после стрелки, код 0, «все проверки пройдены» —
  ложный положительный результат, воспроизведён. Это и есть причина
  п.1c: в hotfix doctor печатает только при непустом content (repr с
  кавычками), а пустой content даёт FAIL с точной причиной. Требуется
  живая перепроверка `python -m app doctor` ПОСЛЕ этого hotfix.

## Hotfix после stage 8 (рабочее дерево — коммит выполняет пользователь)
Три независимые правки, все с тестами:
1. `doctor` НЕ считает пустой content успехом. `_probe_model` возвращает
   `_ProbeResult` (ok/content/finish_reason/has_reasoning/error_text),
   успех = «ответ получен И content непустой после strip»; пустой content
   даёт FAIL с точной причиной вида «пустой content, finish=length,
   reasoning=да — увеличьте max_tokens или смените модель» и код 5 (не 3:
   ключ есть, модель ответила). `--json` отдаёт те же поля:
   `content`/`finish_reason`/`reasoning`/`ok`/`detail`. Лимит вызова
   поднят `_DOCTOR_MAX_TOKENS = 256` (при 16 reasoning-модели отдают
   пустой content, см. раздел выше).
2. `parse_worker_reply` (app/agents/worker.py): пустой content ВМЕСТЕ с
   признаками обрезки reasoning-модели (`finish_reason == 'length'` ИЛИ
   непустой `reasoning_content`) -> `status='blocked'` + причина
   «модель вернула пустой ответ (finish=length): увеличьте бюджет токенов
   или смените модель». Раньше это было `completed` с пустым
   `worker_output` — человек видел «задача выполнена» без работы.
   `WorkerStatus` НЕ расширяется (Literal["completed","blocked"]); пустой
   content БЕЗ признаков обрезки остаётся `completed` (прежнее поведение
   зафиксировано тестом). Узел worker_node на `blocked` и раньше ставил
   `needs_manual_review`, `route_after_worker` уводит в `finalize_node` —
   петли из пустых ответов не будет.
3. `show`/`resume` принимают УНИКАЛЬНЫЙ ПРЕФИКС `run_id`. ПРИЧИНА (реальный
   инцидент): `list` печатает `run_id[:8]`, человек копировал эти 8 символов
   в `show` и получал «прогон не найден» при том, что `list` его показывал —
   `get_run` искал ТОЛЬКО точное значение. Теперь:
   `app/storage/runs.py:find_run_ids(conn, prefix, limit=10)` (LIKE с
   ESCAPE, `%`/`_` — литералы; пустой префикс и `limit<=0` -> `[]`) +
   `app/cli.py:_lookup_run` (точное совпадение ВСЕГДА первым, один
   кандидат -> он, несколько -> список кандидатов и код 3). `resume`
   дальше работает по ПОЛНОМУ `run_id` (префикс — только ввод человека).
   Вывод `list` НЕ менялся: 8 символов + полный `run_id` в `--json`.
   ПРОВЕРЕНО НА РЕАЛЬНОМ ЖУРНАЛЕ (без сети): `python -m app list --limit 5`
   -> `a24f2cf0`; `python -m app show a24f2cf0` находит прогон
   `a24f2cf0402d43bcbbf6836f389abff8` (до hotfix отвечал «не найден»).

3. `DockerRunner.run` срезает пробелы вокруг `entrypoint` ДО валидации и до
   `command`: раньше `"main.py "` проходило проверки и давало «файл не
   найден» УЖЕ В КОНТЕЙНЕРЕ (отказ после старта вместо `ValueError`).
   Закрывает открытый пункт 3 из списка ниже; `"   -i   "` теперь тоже
   отклоняется.

Факт после hotfix: 903 passed, 6 skipped (1 live + 5 docker).
ruff check / ruff format --check / mypy (strict) чисто.

## Приёмка этапа 9.1 (факт)
УСТАРЕЛО, актуально на коммит 9f2f02f; текущее состояние — раздел ниже.
ЗДЕСЬ фиксировался реальный байтовый дефект `tests/test_cli.py` и способ
его устранения (вырезание 5 байт в строке 1); пользователь устранил его
и закоммичил (8178fab, полный прогон 943 passed, 6 skipped).
- Содержимое тестов этапа 9 СОВПАЛО с ожиданием: **943 passed,
  6 skipped** (1 live + 5 docker). Число получено прогоном
  `python -m pytest -q --no-header -p no:cacheprovider` на КОПИИ
  репозитория с починенной строкой 1 `tests/test_cli.py`.
- В САМОМ рабочем дереве тот же прогон падает на сборке:
  `ERROR tests/test_cli.py` / `Interrupted: 1 error during collection`
  -> `871 passed, 6 skipped, 1 error` (с `--continue-on-collection-errors`).
  ПРИЧИНА — 5 лишних байт в начале файла: `d0 a1 20 d0 a1` (= `С С`)
  перед открывающими `22 22 22` (= `"""`). Дальше файл цел:
  68 test-функций, ast после среза префикса — OK, прогон — 943 passed.
- `ruff check .` -> `invalid-syntax` (только `tests\test_cli.py:1`),
  `ruff format --check .` -> те же 2 ошибки синтаксиса,
  `mypy` -> `1 error in 1 file (errors prevented further checking)`.
  На копии без лишних байтов: ruff check «All checks passed!», mypy
  «Success: no issues found in 62 source files», ruff format — единственное
  замечание: `tests\test_cli.py:1118` — `_FakeChat(...)` в 3 строки вместо 1
  (`test_doctor_502_prints_models_hint_and_returns_five`).
- Точечно `tests/test_cli.py -k "doctor"` -> 11 passed; `-k "models"` ->
  11 passed; объединение 19 тестов -> **19 passed** (на копии; в рабочем
  дереве тот же выбор падает на сборке).
- ФАЙЛ `tests/test_cli.py` НЕ правился: правило этапа — `tests/**`
  только доклад о расхождении. Починка — отдельное решение пользователя.

## Живой прогон live-922 (факт; этап 9.2)
ВТОРОЙ живой прогон пользователя, ПЕРВЫЙ ЗА ВСЮ ИСТОРИЮ ПРОЕКТА со
статусом `done`.
- Задача: «Напиши на Python файл main.py, который вычисляет и печатает
  сумму чисел от 1 до 100 и завершается с кодом 0. Скрипт сохрани через
  write_file. Других файлов не создавай.»
- Результат (проверенный): status=done, revision_count=0;
  test_results: static_check passed attempt 1, sandbox passed attempt 1
  (Docker отработал, скрипт РЕАЛЬНО исполнен); artifacts: main.py,
  249 байт; policy_reason: normal_execution + risk_class=local_write,
  без review; budget: manager_calls 2, worker_calls 5, tool_calls 4,
  input_tokens 8169, output_tokens 1232.
- ДОКАЗЫВАЕТ (1): полный конвейер `write_file -> static_check ->
  sandbox -> done` РАБОТАЕТ end-to-end, включая реальный Docker-прогон.
- ДОКАЗЫВАЕТ (2): `final_review` ФАКТИЧЕСКИ выполнился (manager_calls 2,
  final_verdict заполнен), ХОТЯ дефолт `config.py` теперь False. ПРИЧИНА:
  `.env` содержит `FINAL_MANAGER_REVIEW=true` и перекрывает дефолт
  (env > .env > поле модели). ДЕФОЛТ поменялся, фактическая настройка —
  нет. ОТКРЫТЫЙ ПУНКТ (решение пользователя): либо поставить false в
  .env, либо оставить true осознанно (тогда .env — источник правды, а
  дефолт в config.py — только для окружений без .env).

### ФАКТИЧЕСКИЕ НАСТРОЙКИ ПОЛЬЗОВАТЕЛЯ (9.2-FIX; показан локальный .env)
ПРИОРИТЕТ: env > .env > дефолты `config.py`. Новые дефолты этапа 9
(`FINAL_MANAGER_REVIEW=false`, `MAX_TOOL_ITERATIONS=4`) у пользователя
ФАКТИЧЕСКИ НЕ ДЕЙСТВУЮТ — их перекрывает .env. Это не баг, а штатный
приоритет; при чтении HANDOFF считаться с фактическими числами:
- `FINAL_MANAGER_REVIEW=true` (дефолт false перекрыт) — поэтому
  final_review реально вызывался (live-922, manager_calls 2);
- `MAX_TOOL_ITERATIONS=8` (дефолт 4 перекрыт) — фактический лимит Рабочего;
- `WORKER_MODEL=deepseek-v4.1-flash-1017` (дефолт
  `google/gemini-3.8-flash` перекрыт — модель реально работает через
  прокси; ЭТАП 9.4: дефолт в config.py ПРИВЕДЁН к этому же ID —
  google/gemini-3.8-flash в каталоге ключа отсутствовал);
- `BASE_URL=https://gw.plusvibeapi.ru/v1`, `MANAGER_MODEL=
  claude-sonnet-5.5`, `TEMPERATURE=0.2`,
  `REQUEST_TIMEOUT_SECONDS=120`, `STRUCTURED_OUTPUT_MODE=json`,
  `HUMAN_REVIEW_ENABLED=false`, `MAX_REVISIONS=3`,
  `SANDBOX_TIMEOUT_SECONDS=30`, `SANDBOX_MEMORY_LIMIT=512m`,
  `SANDBOX_CPU_LIMIT=1.0`, `SANDBOX_IMAGE=python:3.12-slim`,
  `WORK_DIR=workspace`, `RUNS_DB_PATH=runs.db`;
- `SANDBOX_ENABLED` в .env ОТСУТСТВУЕТ — действует дефолт True.
Следствие: ДЕФОЛТЫ ЭТАПА 9 ПРОВЕРЕНЫ ТЕСТАМИ, НО НА РЕАЛЬНЫХ ПРОГОНАХ
НЕ НАБЛЮДАЛИСЬ (кроме SANDBOX_ENABLED).
- ДОКАЗЫВАЕТ (3, ИСПРАВЛЕНО 9.2-FIX): в .env стоит `MAX_TOOL_ITERATIONS=8`
  (перекрывает дефолт 4), т.е. фактический лимит — 8. tool_calls=4 — Рабочий
  остановился САМ, потолок НЕ достигнут. Лишние итерации — его собственное
  решение искать run_python, а НЕ принудительный обрыв лимитом. Формулировка
  «упёрся в лимит 4» из первого дополнения НЕВЕРНА — удалена.
  Подтверждает задачу 3 (правка промпта Рабочего: исполнение кода делает
  sandbox_node, у Рабочего его нет).
- ДОКАЗЫВАЕТ (4): третья выдумка менеджера ПОДРЯД:
  suggested_tools = ["write_file", "run_python"] (прежде:
  ["text_editor", "shell", "filesystem"] и ["python"]). Статное
  поведение (tools_node отклоняет неизвестный инструмент как ToolMessage),
  но подтверждает задачу 2 (правка промпта менеджера: предлагать ТОЛЬКО
  инструменты реального реестра).

### Сравнение цены живых прогонов (экономия токенов)
| Прогон | Итог | manager | worker | tool | in_tokens | out_tokens |
|---|---|---|---|---|---|---|
| `a24f2cf0` | needs_manual_review, 2 ревизии | 2 | 17 | 23 | 44128 | 9909 |
| `live-921` | BLOCKED (невыполнимое ТЗ) | 1 | 1 | 0 | 1619 | 994 |
| `live-922` | **done**, 1 попытка | 2 | 5 | 4 | 8169 | 1232 |

Вывод: понятная выполнимая задача + сработавшие подсказки hotfix = в
~5 раз меньше токенов на прогон, чем первый (44128 -> 8169 input), при
ПОЛНОМ цикле (включая реальный Docker-запуск скрипта). Первый прогон
оставил бы след даже при исправимом ТЗ: циклическая перезапись одного
файла съела бы лимит итераций.

## Живой прогон live-20261206-180533 (факт; этап 9.4 — ДОКАЗАТЕЛЬСТВО ЭКОНОМИИ)
Третий живой прогон пользователя, та же задача, ЧТО И live-922, но с
env-переопределением: `FINAL_MANAGER_REVIEW=false`, `MAX_TOOL_ITERATIONS=4`
(в .env остались true и 8) — т.е. НОВЫЕ ДЕФОЛТЫ ЭТАПА 9 ВПЕРВЫЕ
НАБЛЮДЕНЫ НА РЕАЛЬНОМ ПРОГОНЕ.
- Задача: «Напиши на Python файл main.py, который вычисляет и печатает
  сумму чисел от 1 до 100 и завершается с кодом 0. Скрипт сохрани через
  write_file. Других файлов не создавай.»
- Результат (проверено пользователем): status=done, revision_count=0;
  artifacts 1 (main.py, 27 байт); test_results: static_check passed
  attempt 1, sandbox passed attempt 1; warnings:
  ["final review disabled: no verdict recorded"], final_verdict null;
  budget: manager_calls 1, worker_calls 3, tool_calls 2,
  input_tokens 4389, output_tokens 556.
- Подтверждение правок промптов 9.2: suggested_tools = ["write_file"] —
  выдуманных инструментов больше НЕТ (история: ["text_editor","shell",
  "filesystem"], ["python"], ["write_file","run_python"]), и Рабочий
  больше НЕ пытается запускать код сам (tool_calls 2 вместо 4).

### Сравнение цены живых прогонов (экономия токенов)
| Прогон | Итог | manager | worker | tool | in_tokens | out_tokens |
|---|---|---|---|---|---|---|
| `a24f2cf0` | needs_manual_review, 2 ревизии | 2 | 17 | 23 | 44128 | 9909 |
| `live-922` | done, 1 попытка | 2 | 5 | 4 | 8169 | 1232 |
| `live-20261206-180533` | **done**, 1 попытка | 1 | 3 | 2 | 4389 | 556 |

Итог: тот же класс задачи дешевле `a24f2cf0` примерно В 11 РАЗ
(44128 -> 4389 input, 9909 -> 556 output) при полном цикле
(static_check + реальный Docker-запуск).

### Два новых дефекта (9.4, ОТКРЫТЫЕ ПУНКТЫ — КОД НЕ МЕНЯТЬ)
13. **WORK_DIR не очищается между прогонами** (9.4).
    В live-20261206-180533 `artifacts[0].action = "modified"`, а не
    "created" (main.py остался от live-922, размер 27 байт против 249).
    СЛЕДСТВИЕ: если Рабочий ничего не запишет, static_check и sandbox
    прогонят СТАРЫЙ файл и прогон может стать done на ЧУЖОМ артефакте.
    Варианты на будущее (отдельный этап): чистить WORK_DIR перед
    прогоном, либо снимать снимок каталога до старта и сравнивать.
14. **artifacts[].sha256 = null**: журнал не хранит хеш содержимого,
    поэтому ПОДМЕНА файла между write_file и запуском не видна.
    Кандидат: считать sha256 в write_file и хранить в артефакте.
    Материал отдельного этапа; в 9.4 только текст HANDOFF.

## ЭТАП 10.1 — изоляция рабочей директории и sha256 артефактов (факт)

Актуально на коммит 0731bea (правки этапа 10.1 в рабочем дереве, коммит
выполняет пользователь).

ПРИМЕЧАНИЕ: план этапа 10 был написан против HEAD f7edb34, но работа велась
на 0731bea ("stage 9.4"); правки 9.4 уже закоммичены, дерево на старте этапа
10.1 содержало незакоммиченную реализацию этого же этапа (след прерванной
попытки) — она проверена, дополнена и доведена до конца (см. отчёт).

### Решение по изоляции — вариант (б)

Каждый прогон работает в СОБСТВЕННОМ каталоге `WORK_DIR/<run_id>`:

- `run` создаёт каталог явно (`mkdir(parents=True, exist_ok=True)`) ДО старта
  графа; ошибка создания -> код 3, запись журнала НЕ создаётся.
- Вариант (а) (чистка WORK_DIR перед прогоном) и вариант (в) (снимок
  каталога) НЕ реализованы — решение пользователя.
- `resume` восстанавливает каталог из run_id прогона (НЕ из текущего ввода)
  и НЕ очищает его. Отсутствие каталога -> код 3 «каталог прогона отсутствует
  (прогон создан до этапа 10)», БЕЗ fallback на корень WORK_DIR (решение 3).
- `build_default_registry`/`build_graph` получают ГОТОВЫЙ каталог;
  `app/graph/builder.py` не менялся.
- `path` в артефактах остаётся относительным; `show`/`list` абсолютные пути
  не печатают (закреплено тестом).
- `prune` удаляет `WORK_DIR/<run_id>` вместе с записью журнала: ПОСЛЕ
  успешного удаления чекпоинтов (прежний порядок сохранён), идемпотентно
  (нет каталога — не ошибка), с учётом `--dry-run`/`--json`, не трогая
  защищённые статусы, и валидируя run_id тем же regex (защита от испорченной
  записи журнала: нельзя `rmtree` по произвольному имени).

### Решения по run_id (обязательная валидация)

- Допустимый формат: `^[a-z0-9][a-z0-9._-]{0,63}$` И не оканчивается точкой.
  Причина: run_id становится ИМЕНЕМ каталога; иначе `--thread-id "..\\..\\x"`
  выводит каталог за пределы WORK_DIR, а `:`, заглавные буквы и хвостовая
  точка дают коллизии/потоки NTFS на Windows, длина > 64 — резервные имена.
- Невалидный run_id -> код 3 ДО создания каталога и записи журнала; сообщение
  содержит допустимый формат. ПУСТАЯ строка тоже отклоняется: раньше
  `args.thread_id or uuid4().hex` молча подменял её сгенерированным идентифи-
  катором — теперь `or` заменён на явную проверку `is not None`.
- Автоматический run_id (`uuid4().hex`) проходит ту же валидацию (тест).

### sha256 артефактов

- `WriteFileTool._run` считает `sha256` от ТОГО ЖЕ содержимого, что пишет
  (снимок в момент записи), и возвращает `{path, bytes, sha256}`.
- `_artifact_for_write` заполняет `Artifact.sha256` из ответа инструмента;
  если хеша нет — поле остаётся None, и НЕ МОЛЧАТЬ: в `messages` добавляется
  ToolMessage «result has no sha256; content integrity will not be verified».
- Повторная запись того же пути: артефакт на путь ОДИН (`action="modified"`,
  sha256 последней записи); внутри одного вызова узла заменяется на месте,
  между вызовами сверка хешей идёт по ПОСЛЕДНЕЙ записи на путь
  (`_latest_artifacts`). Двух записей одного пути в списке артефактов одного
  вызова узла быть не может (тест-страж).
- `static_check` перед `check_scripts` пересчитывает хеши с диска;
  несовпадение -> errors формата `<path>: content hash mismatch
  (recorded <r>, actual <a>)` -> rework по обычному маршруту.
- `sandbox` сверяет хеши ДО `runner.run`; несовпадение -> запуск НЕ
  выполняется, `CheckResult(kind=sandbox, passed=False)`, статус
  `needs_manual_review` (решение 5, fail closed).
- Хеширование только внутри каталога прогона: путь проверяется
  `check_relative_path` + resolve-страховка; symlink/выход за каталог/исчезший
  файл -> проверка невозможна = mismatch (fail closed). Артефакт БЕЗ
  записанного хеша проверять нечем — это warning, а не ошибка.
- Схема `RunState`/`Artifact` не менялась: `sha256` уже существовал, только
  заполняется.

### Фактические числа проверок (этап 10.1)

- `pytest` (без сети/ключей/Docker): **974 passed, 6 skipped**
  (1 live + 5 docker). До этапа 10.1 было 952 passed, 6 skipped.
  (Историческая цифра 10.1; фактическое состояние — раздел 10.2: 994.)
- `ruff check .`: чисто (только замечания к временным файлам вне репозитория,
  удалённым после проверок).
- `ruff format --check .`: чисто после форматирования.
- `mypy` (strict): `Success: no issues found in 62 source files`.

### Дефекты 13–14 из 9.4: ЗАКРЫТЫ этим этапом

13. «WORK_DIR не очищается между прогонами» — закрыт вариантом (б): каждый
    прогон в своём каталоге, артефакт чужого прогона в прогон не попадает.
14. «artifacts[].sha256 = null» — закрыт: хеш считается в write_file,
    хранится в артефакте и сверяется перед static_check и sandbox.

### ЭТАП 10.2 — фиксы поверх незакоммиченного 10.1

Актуально на коммит a13a105.

- **WriteFileTool пишет БАЙТЫ UTF-8 без перевода строк Windows**: содержимое
  кодируется в UTF-8 (`content.encode("utf-8")`), хеш считается ОТ ЭТИХ ЖЕ
  байт и пишется через `write_bytes` — `\n` НЕ превращается в `\r\n`.
  Следствие: `bytes` в ответе инструмента равно числу хешируемых байт и
  совпадает с `len(content.encode("utf-8"))`.
- **`run` при существующем каталоге `WORK_DIR/<run_id>` -> код 3.** Каталог
  создаётся с `exist_ok=False`: `FileExistsError` обрабатывается ОТДЕЛЬНО
  от прочих `OSError` — печатается «каталог прогона уже существует …
  (остаток прерванного прогона: удалите его вручную или возьмите другой
  --thread-id)». Содержимое каталога НЕ трогается, граф не собирается,
  журнал не пишется (автоочистки нет — решение этапа 10.1).
- **Запрет зарезервированных имён Windows в run_id**: часть имени ДО первой
  точки (в нижнем регистре) не может быть `con`, `prn`, `aux`, `nul`,
  `com1..com9`, `lpt1..lpt9` — в т.ч. `nul.txt`, `con.txt`, `lpt9.log`.
  Отказ ЯВНЫЙ (код 3), а не через `OSError` от `mkdir`.
- **Уборка пустого каталога при отказе до записи в журнал**: каталог
  создан НАМИ -> любой сбой ДО `save_run` (`MissingApiKeyError`, любой
  другой сбой `_build_compiled`, `_open_db`) удаляет ТОЛЬКО этот каталог
  внутри `WORK_DIR` (`_discard_run_dir`, `OSError` подавляется). После
  `save_run` каталог НЕ удаляется — его уберёт `prune`.
- **`_build_compiled`: `work_dir` — ОБЯЗАТЕЛЬНЫЙ keyword-параметр** `Path`,
  без `None` и без отката на `settings.WORK_DIR`.
- **`resume` валидирует run_id ИЗ ЗАПИСИ ЖУРНАЛА** (до `_run_dir`):
  испорченная запись -> сообщение + код 3, без fallback.
- **`tools_node`: ровно ОДИН `ToolMessage` на `tool_call_id`.** Второй
  ответ с текстом про отсутствующий sha256 УБРАН (нарушал контракт
  langchain); предупреждение о непроверенной целостности даёт `static_check`
  (`no recorded sha256` -> `warnings`).
- **`sandbox_node` в ветке mismatch возвращает ТОЛЬКО новые warnings**
  (фильтр по уже существующим, как в `static_check_node`): раньше там
  лежала копия `state["warnings"]`, и редьюсер `operator.add` её удваивал.
- **`prune` НЕ МОЛЧИТ при сбое удаления каталога**: `rmtree` собирает
  ошибки (`onexc` на 3.12+, `onerror` на 3.11), и если каталог так и
  остался — в STDERR печатается «каталог <path> не удалён: <причина>;
  удалите вручную». Код возврата не меняется, stdout при `--json` — чистый
  JSON.
- **ФАКТ по `prune` + испорченной записи журнала**: строка журнала с
  невалидным run_id УДАЛЯЕТСЯ, а каталог — НЕТ: порядок «чекпоинты ->
  `delete_run` -> проверка имени -> удаление каталога»
  (закреплено тестом с двумя каталогами-стражами).

### Фактические числа проверок (этап 10.2)

- `pytest` (без сети/ключей/Docker): **994 passed, 6 skipped**
  (1 live + 5 docker). До этапа 10.2 было 974 passed, 6 skipped.
- `ruff check .`: `All checks passed!`
- `ruff format --check .`: `64 files already formatted`.
- `mypy` (strict): `Success: no issues found in 62 source files`.

### ПОДТВЕРЖДЁННАЯ БАЗА на коммите a13a105

Числа подтверждены повторным прогоном на a13a105 (этап 10.3 ничего не
менял в коде): `pytest` — **994 passed, 6 skipped** (1 live + 5 docker);
`ruff check .` — чисто (`All checks passed!`);
`ruff format --check .` — `64 files already formatted`;
`mypy` (без точки) — `62 source files` без ошибок.

### Живая приёмка 10.1 (live-a1, live-a2) — ФАКТ

Выполнена пользователем после коммита a13a105.

- Оба прогона завершились **status=done**.
- `live-a2`: `artifacts[].action == "created"`, `sha256 != null`, `path`
  ОТНОСИТЕЛЬНЫЙ (`main.py` — без абсолютного пути в журнале).
- Каталоги `workspace/<run_id>` у прогонов РАЗНЫЕ — изоляция (б) работает.
- `prune --keep 1` удалил `live-a1` ВМЕСТЕ с его каталогом; `live-a2`
  остался (и запись журнала, и каталог).
- Бюджет `live-a2`: manager/worker/tool = **1/3/2**, input/output =
  **6328/2238**.
- ОГОВОРКА: `show live-a1` ДО prune не снимался — карточка первого прогона
  после удаления недоступна; сведения о нём — только из вывода prune.

### Известные НЕЗАКРЫТЫЕ пункты

1. Ветка `onerror` в `_remove_run_dir` (Python 3.11) НЕ проверена тестами:
   маркер `# pragma: no cover`, прогон шёл только на 3.12 (там ветка
   `onexc`).
2. Docstring модуля `app/cli.py` говорит «Шесть подкоманд», хотя их СЕМЬ
   (`run`, `list`, `show`, `resume`, `prune`, `doctor`, `models`).
3. После `_discard_run_dir` сам каталог `WORK_DIR` (его создаёт
   `mkdir(parents=True)` вместе с `WORK_DIR/<run_id>`) остаётся — пустой,
   но на месте; автоудаления корня нет.

## Принятые решения (не пересматривать без согласования)
- Архитектура: Менеджер планирует/классифицирует риск/один final_review;
  Рабочий исполняет. Экономия токенов — приоритет.
- Один ключ PLUSVIBE_API_KEY (SecretStr); BASE_URL литерал только в config.py.
- Модели по умолчанию (ЭТАП 9.4, приведены к каталогу ключа):
  MANAGER_MODEL=claude-sonnet-5.5, WORKER_MODEL=deepseek-v4.1-flash-1017.
  Оба ЕСТЬ в каталоге ключа (`python -m app models`), Рабочая модель
  проверена живым вызовом (live-922, live-20261206-180533 — done).
  Прежний дефолт Рабочего google/gemini-3.8-flash В КАТАЛОГЕ ОТСУТСТВОВАЛ
  (мёртвый дефолт — см. открытый пункт 12).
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
- Лимиты: MAX_REVISIONS=3, MAX_TOOL_ITERATIONS=4 (этап 9; было 8),
  FINAL_MANAGER_REVIEW=false (этап 9; было True), счётчики раздельные.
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
  * Заглушка песочницы удалена в этапе 8; прогон только через
    `sandbox_node` (tests/test_defaults.py проверяет, что такого
    инструмента в реестре НЕТ).
  * `app/policy/risk.py`: PolicyDecision (frozen dataclass: allowed,
    review_required, reason, action_type) и decide(action_type,
    risk_class, human_review_enabled) — чистая функция, 4 правила (см.
    таблицу в README, 1:1 с tests/test_policy.py, 5x4x2=40 кейсов).
    Импорт CriticalActionType/RiskClass из app.state (циклов нет).
  * `app/policy/__init__.py`: экспорт PolicyDecision, decide.
  * Тесты: tests/test_registry.py (7), tests/test_fs.py (19, включая
    параметризацию 10 bad-путей: "..", "../secret.txt",
    "a/../../secret.txt", "/etc/passwd", "\\windows\\system32", "C:foo",
    "C:\\evil", "a.txt:stream", NUL, пробелы), (tests/test_shell.py удалён
    в этапе 8 вместе с заглушкой),
    tests/test_policy.py (47: 40 матрица + normal_execution+external_
    write->review, normal_execution+paid->deny, чистота, frozen),
    test_static_imports.py (+5: fs/registry не импортируют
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
  * Инструмент песочницы в реестре НЕ зарегистрирован (заглушка удалена в
    этапе 8).
  * Реальный Docker-прогон выполнен пользователем (после 6-FIX раунда 2):
    `$env:SANDBOX_TEST_IMAGE="python:3.12-slim"` + `pytest -m docker -rs` ->
    5/5 passed (`test_docker_integration_timeout_kills` — 1.25 с);
    `docker ps -a` до и после прогона одинаковый, контейнеров `sbx-` нет
    (remove в `finally` отработал).
- Этап 7 (SQLite-хранилище и CLI): СДЕЛАНО + 7-FIX + 7-FIX-2,
  закоммичено как stage 7.
  * Код: `app/storage/db.py` (`connect`, `init_schema`, `SCHEMA_SQL`),
    `app/storage/runs.py` (`RunRecord`, `save_run`, `get_run`, `list_runs`,
    `list_old_run_ids`, `list_protected_run_ids`, `delete_run`, `mark_failed`),
    `app/storage/__init__.py` (реэкспорт), `app/graph/checkpointer.py`
    (+`make_sqlite_checkpointer`), `app/cli.py` (6 подкоманд),
    `app/__main__.py` (`raise SystemExit(main())`), `pyproject.toml`
    (3 пина + `[project.scripts]`).
  * Тесты: tests/test_storage.py, tests/test_checkpointer.py (+5),
    tests/test_cli.py, tests/test_cli_build.py, test_static_imports.py.
  * Итог на конец этапа 7: 858 passed, 6 skipped; коллекция 864; покрытие
    app.storage = 100%; ruff check/format и mypy strict чисто.
  * Откат-проверки (1)–(5) выполнены, все ловятся (см. отчёт этапа 7).
  * Остаётся пользователю: живой вызов API с реальным ключом, проверка
    404 -> подсказка про /v1, пересборка requirements.lock.txt.
- Этап 8 (уборка, prune, устойчивость CLI, документация): СДЕЛАНО;
  коммит выполняет пользователь (stage 8).
  * Код: `app/cli.py` — подкоманды `prune` (`--keep >= 1`, `--dry-run`,
    `--json`: `runs`/`protected`/`dry_run`; поля про чекпоинты НЕТ — см.
    «Решения этапа 8») и `doctor`
    (ключ/BASE_URL/модели + живой мини-вызов ОБЕИХ),
    код возврата 5 и `try/except Exception` вокруг `invoke`/`resume`
    (`_report_invoke_failure`: одна строка без трейсбека);
    `app/storage/runs.py` — `list_old_run_ids`, `list_protected_run_ids`,
    `delete_run`, `mark_failed`, `PROTECTED_STATUSES`, `list_runs` с
    `limit <= 0 -> []`.
  * Удалено: `app/tools/shell.py` и `tests/test_shell.py` — заглушка
    удалена в этапе 8, прогон только через `sandbox_node`.
  * Тесты: tests/test_storage.py (+6: prune/delete/mark_failed);
    tests/test_cli.py (+24: prune ×10, doctor ×6, код 5 ×3, resume без
    ключа/паузы ×3, отчёт об ошибке и хвост errors ×2, включая
    `test_prune_is_idempotent_and_second_run_deletes_nothing` — повторный
    `prune --keep 1` отдаёт «удалено прогонов: 0» и код 0);
    tests/test_readme.py (содержательный страж: обязательные разделы вместо
    декоративных фраз).
  * Итог этапа 8: 884 passed, 6 skipped; коллекция 890 (текущий прогон);
    покрытие app.cli = 100%, app.storage = 100%; ruff check/format и
    mypy strict чисто. 6 skipped = 1 live (нужен реальный ключ,
    `pytest -m live`) + 5 docker (нужен `SANDBOX_TEST_IMAGE` и локальный
    демон, `pytest -m docker`).
  * Откаты проверены: порядок «чекпоинты до журнала» и защита
    awaiting_review ловятся тестами (см. отчёт этапа 8).
- Этап 9 (экономия токенов, команда `models`, `SANDBOX_ENABLED`): КОД В
  РАБОЧЕМ ДЕРЕВЕ, ЖДЁТ КОММИТА (коммит выполняет пользователь).
  * ПРАВКИ 9.2 (промпты, без кода): см. «Живой прогон live-922» —
    MANAGER_SYSTEM_PROMPT: предлагать ТОЛЬКО инструменты реального
    реестра; WORKER_SYSTEM_PROMPT: у Рабочего НЕТ исполнения кода, его
    делает sandbox_node (ЗАДАЧА 3 — устранить попытки самозапуска).
  * НОВЫЕ ДЕФОЛТЫ (`config.py`, `Settings`):
    - `FINAL_MANAGER_REVIEW = False` (было True): `final_review` в `done`
      НЕ вызывается, `manager_calls` за прогон = 1 (только план), в
      `warnings` — `final review disabled: no verdict recorded`;
    - `MAX_TOOL_ITERATIONS = 4` (было 8): живой прогон `a24f2cf0` показал,
      что лимит 8 упирался в rework всё равно (17 вызовов Рабочего,
      23 tool-вызова); следствие — `recursion_limit_for(3, 4) = 112`
      (было 176 при 8);
    - `SANDBOX_ENABLED = True` — НОВОЕ поле: при `false` узел песочницы
      остаётся в графе, но `route_after_static` в него не ведёт, а
      `finalize_node` даёт `needs_manual_review` + warning «sandbox
      disabled: script was not executed»; `done` без запуска НЕ ставится.
    ВСЕГО полей `Settings`: 18 (17 прежних + `SANDBOX_ENABLED`).
  * НОВАЯ ПОДКОМАНДА `models` (`app/agents/models.py` + `app/cli.py`):
    `GET {BASE_URL}/models` — список ID, реально доступных ключу.
    Коды возврата: 0 — запрос удался И оба ID из настроек в списке;
    3 — нет ключа ИЛИ ID из настроек нет в списке (проверка «настройки =
    реальность»); 5 — запрос не удался (сеть/HTTP/формат). Флаги:
    `--grep` (фильтр только вывода; сверка идёт по ПОЛНОМУ списку) и
    `--json` (`url`/`count`/`models`/`roles`/`grep`/`shown`/`ok`/
    `error`).
  * `doctor` при 502/503/«Модель недоступна» печатает подсказку
    «список доступных ID: python -m app models (GET /models)»; при
    404/NotFound — прежнюю «возможно, нужен суффикс /v1» (ветки
    взаимоисключающие: 404 проверяется ПЕРВЫМ).
  * Тесты этапа 9: `tests/test_models.py` (новый) + правки
    test_cli/test_cli_build/test_config/test_graph/test_nodes/test_routes.
    `cli_env` ВКЛЮЧАЕТ `FINAL_MANAGER_REVIEW=true` явно (сквозные CLI-тесты
    проверяют ветку с вердиктом), а дефолт-экономия закреплена отдельным
    `test_run_with_final_review_disabled_skips_manager`.
  * ФАКТ приёмки 9.1 (без сети, без ключей): содержимое тестов этапа 9
    даёт `943 passed, 6 skipped` (1 live + 5 docker) — ожидание совпало.
    ОДНАКО в рабочем дереве `tests/test_cli.py` НЕ ПАРСИТСЯ: первые байты
    файла — `d0 a1 20 d0 a1` (= «С С») перед `22 22 22` ("""), то есть в
    строке 1 пять лишних байт (в HEAD та же строка без них), из-за
    чего `python -m pytest` падает на сборке
    (`Interrupted: 1 error during collection`, 871 passed, 6 skipped,
    1 error) и ruff/mypy дают invalid-syntax. Логика тестов не задета.
    НЕ исправлено (правило этапа: tests/** не менять) — файл нужно
    починить отдельным решением пользователя.

## Решения этапа 8 (приняты)
- `prune` удаляет ЧЕКПОИНТЫ, потом строку журнала (`delete_thread` ->
  `delete_run`): обратный порядок оставил бы сирот (`checkpoints`/`writes`
  с `thread_id` несуществующего прогона). ЕДИНОЙ ТРАНЗАКЦИИ на все прогоны
  НЕТ и быть не может: `SqliteSaver.delete_thread` коммитит сам — его
  `cursor(transaction=True)` делает `self.conn.commit()` в `finally`
  (langgraph-checkpoint-sqlite 3.1.3, `__init__.py`:188-208 и 498-515).
  Гарантия — не атомарность, а ПОРЯДОК: к моменту удаления строки журнала
  чекпоинтов треда уже нет; каждая пара шагов коммитится отдельно.
  Порядок закреплён тестом через spy на `delete_run`.
- `prune` НЕ АТОМАРЕН (следствие предыдущего): сбой посередине оставит часть
  прогонов уже удалённой, часть — нет, и `prune` ничего не откатит. Это
  осознанно и безопасно: повторный запуск ИДЕМПОТЕНТЕН — он видит только
  оставшиеся прогоны и доводит дело до конца (второй `prune --keep 1` отдаёт
  «удалено прогонов: 0», код 0), а сирот не возникает, потому что чекпоинты
  удаляются ДО строки журнала. Закреплено тестом
  `test_prune_is_idempotent_and_second_run_deletes_nothing`.
- `prune --json` = `{dry_run, runs, protected}`. Отдельного поля про
  чекпоинты НЕТ СОЗНАТЕЛЬНО: удаление идёт по одному `thread_id` на прогон,
  поэтому такое поле ВСЕГДА равнялось бы `runs` (в т.ч. в `--dry-run`), а
  читалось бы как «число строк `checkpoints`» — источник путаницы (в
  прошлой версии там было 1 при 64 удалённых строках). Строки сносит
  `delete_thread` целиком — это внутренняя деталь чекпоинтера.
  Человеческий вывод про чекпоинты сохранён: «удалено прогонов: N,
  чекпоинтов-тредов: N» (там подпись честно говорит «тредов», а не «строк»).
- `prune` НЕ удаляет прогоны в `awaiting_review` (`PROTECTED_STATUSES`):
  человек ещё не принял решение; такие прогоны печатаются как
  «пропущено», и их видно в `--json` (`protected`).
- `prune --keep < 1` -> код 3: `--keep 0` означал бы «удалить всё», а
  случайный ноль в скрипте не должен стирать журнал. `--dry-run` считает,
  но не меняет ничего.
- Код 5 (внутренняя ошибка ВЫПОЛНЕНИЯ) отделён от кода 3 (ошибка ДО
  старта): 5 возвращается, когда `invoke`/`resume` бросил исключение
  (в т.ч. `GraphRecursionError`). Печатается ОДНА строка без трейсбека:
  трейсбек в CLI читается как падение инструмента, а не как результат.
- При падении прогон НЕ остаётся в `planning`: `mark_failed` ставит
  `needs_manual_review` + текст ошибки в `errors`. Новых статусов НЕ
  вводим ( `RunStatus` не расширяется). Если запись ещё не создана (упало
  до первого `save_run`) — создаётся минимальная.
- `except Exception`, а НЕ `BaseException`: `KeyboardInterrupt`/`SystemExit`
  — не ошибки прогона, их глотать нельзя.
- `doctor` делает ЖИВОЙ мини-вызов ОБЕИХ моделей напрямую через
  `build_chat_model` (без графа и песочницы): смысл команды — отделить
  прокси/ключ от логики графа. `max_tokens` ставится через `bind(...)`
  (сам `build_chat_model` его не задаёт). Ключ печатается только как
  «задан/не задан». Коды: 0 — обе модели OK, 3 — нет ключа, 5 — модель не
  ответила (404 -> подсказка про `/v1`).
- `doctor --json` печатает ТОЛЬКО JSON (человеческие строки подавлены):
  иначе вывод не парсится.
- Заглушка инструмента песочницы УДАЛЕНА (`app/tools/shell.py`,
  `tests/test_shell.py`): реальный прогон — только `sandbox_node`;
  заглушка в реестре только тратила бы tool-итерации на гарантированный
  сбой. Тест-страж «инструмента песочницы нет в реестре» оставлен.
- Страж README переписан с «декоративных фраз» (`автоматическая очистка`,
  `векторный поиск` — их в README всё равно нет) на ПРОВЕРЯЕМОЕ:
  обязательные разделы (`_REQUIRED_SECTIONS`) и запрет обещаний
  будущих этапов (`_FUTURE_STAGE_PHRASES`), плюс self-test самой проверки.
- `list_runs(limit <= 0) -> []`: SQLite трактует `LIMIT -1` как «без
  ограничения», а `--limit -5` не должен показывать весь журнал.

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
- Инструмент песочницы из реестра НЕ регистрируется. Прогон идёт только
  через `sandbox_node` графа; заглушка удалена в этапе 8.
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
- Инструмент песочницы в реестре НЕ регистрируется; tools_node ловит ЛЮБОЕ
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

## Открытые пункты после проекта (кратко)
0. **Менеджер ВРЕМЕННО на deepseek-v4.1-flash-1017** из-за 502 у
   claude-sonnet-5.5 (см. «Живая проверка API (факт)»); вернуть при
   восстановлении маршрута.
1. Автоочистки чекпоинтов НЕТ: `runs.db` растёт линейно (~1,2 МБ на прогон),
   уборка — вручную `prune --keep N` (прогоны в `awaiting_review`
   не удаляются). Политику автоочистки (по возрасту/размеру) надо
   согласовать до внедрения. Сам `prune` НЕ атомарен (см. «Решения этапа 8»),
   но идемпотентен: безопасно перезапустить после сбоя.
2. Транспортные сбои docker-py (`requests.exceptions.ConnectionError`) не
   превращаются в `SandboxUnavailableError`: узел графа ловит любое
   исключение и даёт `needs_manual_review` (fail closed держится, но
   контракт не буквальный).
3. ЗАКРЫТО в hotfix после stage 8: `entrypoint` с пробелами вокруг
   срезается до валидации (`DockerRunner.run`), `"   -i   "` отклоняется.
4. Покрытие `app/cli.py` — 100% в текущем прогоне; держать его дальше
   придётся вместе с новыми ветками (каждая новая ветка = новый тест).
5. `requirements.lock.txt` пересобран и закоммичен в stage 7 (5 новых
   строк: aiosqlite, langgraph-checkpoint-sqlite, langgraph-prebuilt,
   langgraph-sdk, sqlite-vec); регенерируется `pip freeze` при смене
   зависимостей.
6. Живой вызов API с реальным ключом и проверка 404 -> подсказка про `/v1`
   остаются за пользователем (`python -m app doctor`). После hotfix
   `doctor` нужно прогнать живьём ещё раз: он теперь печатает
   `manager: OK -> '<content>' (finish=stop)` либо точную причину FAIL.
7. Инцидент `show <8 символов> -> «не найден»` ЗАКРЫТ в hotfix после
   stage 8 (префиксный поиск `find_run_ids` + `_lookup_run`); если снова
   понадобится — берите `run_id` из `python -m app list` и можно вводить
   любое уникальное начало.
8. РЕШЕНО ПОЛЬЗОВАТЕЛЕМ — вариант (в): оставляем как есть. Найдено по
   реальному прогону `a24f2cf0` (`show` прочитан целиком): задача
   «записать hello.txt РЯДОМ СО СКРИПТОМ» в песочнице невыполнима —
   `/work` смонтирован ro, писаться можно только в tmpfs `/tmp`, скрипт
   падает с `[Errno 30] Read-only file system` (exit 1). Рабочий обошёл
   это fallback-ами на CWD/tempfile, и `final_review` СПРАВЕДЛИВО
   завернул работу: «exit 0 больше не означает, что файл записан в
   нужное место».
   ПРИНЯТО: песочница ПРОВЕРЯЕТ скрипт, а не производит артефакты;
   файлы результата создаются ДО запуска инструментом `write_file`
   (`/work` ro этим и объясняется). Отклонённые варианты (НЕ реализовывать
   без НОВОГО решения): (а) writable-монтирование `/out`;
   (б) копия `work_dir` во временный каталог. Зафиксировано в README
   («Ограничения и известные остатки») — изоляция этапа 6 НЕ меняется.
9. ЗАКРЫТО в 9.2 (правка промпта менеджера): было три подряд
   предложенных несуществующих инструмента:
   ["text_editor", "shell", "filesystem"], ["python"],
   ["write_file", "run_python"] (live-922). Теперь MANAGER_SYSTEM_PROMPT
   требует предлагать ТОЛЬКО из реального реестра (read_file / list_files /
   write_file — см. app/tools/defaults.py; заглушка удалена в этапе 8).
   Проверить по следующему живому прогону.
10. ОТКРЫТЫЙ ПУНКТ 9.2 (решение пользователя): в .env стоит
   `FINAL_MANAGER_REVIEW=true` и перекрывает новый дефолт False — поэтому
   final_review РЕАЛЬНО вызывался (manager_calls 2, final_verdict
   заполнен), т.е. дефолт в config.py НЕ влияет на реальные прогоны с
   этим .env. Либо пользователь ставит false в .env (экономия), либо
   оставляет true осознанно.
11. ИСПРАВЛЕНО В 9.2-FIX (факт показанного .env): ФАКТИЧЕСКИЙ лимит
   `MAX_TOOL_ITERATIONS` у пользователя — 8 (в .env стоит 8; дефолт 4
   не действует), а в live-921 manager_calls=1 объясняется НЕ дефолтом,
   а логикой этапа 4 (finalize_node не зовёт менеджера при непустых
   errors). Старая запись «tool_calls=4 ровно при лимите 4» — УДАЛЕНА:
   в live-922 Рабочий остановился сам при фактическом лимите 8.
12. КАТАЛОГ МОДЕЛЕЙ КЛЮЧА (проверено `python -m app models`, 9.2-FIX —
   закрытый перечень): anthropic/claude-sonnet-5.5, claude-sonnet-5.5,
   deepseek-v4-flash-0731:free, deepseek-v4-pro-0813,
   deepseek-v4.1-flash, deepseek-v4.1-flash-1017, glm-5.3-flash:free,
   glm-5.4. НЕТ в каталоге (ранее числившиеся кандидатами):
   deepseek/deepseek-v4-flash-0731, qwen/qwen3.8-max, qwen3.8-27b,
   moonshotai/kimi-k3, google/gemini-3.8-flash. .env.example обновлён.

## Git-факты (проверено: git log)
Коммиты: 9f72f34 ("stage 0", содержит .env.example/app+tests __init__),
ae118d5 ("stage 1", правки блока 1 и S1–S7, 137 passed), 496be1d ("stage 2",
агенты + тесты, 198 passed до P-правок), 009effb ("stage 2 fixes", правки
P1–P9), bca6756 ("stage 3", инструменты и политика), 9cc35c8
("pre-stage-4 fixes", A–H + доработка одним мини-коммитом), 5b593a2
("stage 4A"), e5f4ec3 ("stage 4B-1"), 6583d2f ("stage 4B-2"),
1a51168 ("stage 5"), 32aa030 ("stage 6"), fe9f419 ("stage 7" —
этап 7 + 7-FIX + 7-FIX-2), 308f914 ("stage 8"), 0c5af90 ("hotfix: doctor
empty-content, blocked on reasoning truncation, run_id prefix, entrypoint
strip" — 11 файлов, 642 insertions/37 deletions; было 903 passed, 6 skipped),
9f2f02f ("docs: record decision (в) for read-only /work, entrypoint fix,
doctor empty-content").
**Этап 9 — ЖДЁТ КОММИТА (коммит выполняет пользователь).** До коммита в
рабочем дереве: `app/agents/models.py` (новый), `tests/test_models.py`
(новый), `app/cli.py`, `app/graph/builder.py`, `app/graph/nodes.py`,
`app/graph/routes.py`, `config.py`, `.env.example`, `README.md`,
`docs/HANDOFF.md` и правки test_cli/test_cli_build/test_config/test_graph/
test_nodes/test_routes. Новых файлов в корне и `workspace/_fix_*` в дереве
НЕТ (проверено `git status --porcelain --untracked-files=all`).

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
   False для инструмента песочницы, обосновано) против пункта 3.6
   ("risk_class external_write; requires_network True"). Реализовано
   решение 3.3' (явное решение с обоснованием в разделе «РЕШЕНИЯ»);
   зафиксировано в docstring тестов и здесь. ЗАКРЫТО в этапе 6
   (решение 3.3' сохранено: risk_class=local_write, requires_network=False —
   реальная изоляция в Docker с network_mode="none"/ro-rootfs/лимитами; см.
   «Решения этапа 6»). Сам инструмент удалён в этапе 8.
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
- Работа по этапам: этапы 0–8 закоммичены; этап 9 — код в рабочем дереве,
  коммит выполняет пользователь. Остаток: починить первые байты
  `tests/test_cli.py` (решение пользователя) — без этого полный прогон
  падает на сборке. Дальше — только по новому ТЗ.
- Тесты без сети и ключей; реальный API не вызывать. Docker-тесты — только
  явно: `$env:SANDBOX_TEST_IMAGE="python:3.12-slim"; pytest -m docker -rs`;
  без `SANDBOX_TEST_IMAGE` они честно skipped (не падают).
- Новые зависимости только с согласования; сигнатуры библиотек проверять
  импортом, не по памяти.
- git commit/push делает только пользователь.
- В чат — только диффы и итоговые строки проверок, не полные файлы/логи.
