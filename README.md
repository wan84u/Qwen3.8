# Мультиагентная система генерации и проверки скриптов

Система на **LangGraph**: по текстовой задаче пользователя дорогой
**менеджер** (только планирование и классификация риска, без инструментов)
и дешёвый **воркер** (код + инструменты) пишут и правят скрипты; результат
проверяется статически, запускается в песочнице, при необходимости
прогон останавливается на одобрение человека. Главный принцип — экономия
токенов: дорогая модель не делает рутину.

> **Статус: ЭТАП 0** — каркас репозитория и конфигурация. Узлы графа,
> агенты, инструменты, песочница и хранилище появятся в следующих этапах.

## Этапы

- [x] Этап 0 — каркас репозитория, `config.py`, `.env.example`, `pyproject.toml`
- [ ] Этап 1 — схема состояния (`app/state.py`) и контракты
- [ ] Этап 2 — агенты и разделение моделей (`app/agents/`)
- [ ] Этап 3 — инструменты и политика доступа (`app/tools/`, `app/policy/`)
- [ ] Этап 4 — сборка графа (`app/graph/`)
- [ ] Этап 5 — checkpointer, пауза и resume (`app/runner.py`)
- [ ] Этап 6 — песочница (`app/sandbox/runner.py`)
- [ ] Этап 7 — хранение прогонов и CLI (`app/storage/`, `python -m app`)
- [ ] Этап 8 — тесты и README

## Решения

- `WORK_DIR` и `RUNS_DB_PATH` — относительные пути разрешаются в абсолютные от корня проекта в config; имя БД совпадает с .gitignore.
- Песочница: образ `python:3.12-slim` (дефолт, переопределяется env); requires-python остаётся `>=3.11`.
- Один ключ API: `PLUSVIBE_API_KEY` (SecretStr, не попадает в repr/логи); раздельных ключей нет.
- `.env` читается из корня проекта при построении настроек (python-dotenv, `dotenv_values`), импорт без побочных эффектов; реальный env приоритетнее файла; `build_settings(env_file=None)` отключает файл в тестах.

## Конфигурация

Все настройки читаются из переменных окружения (или файла `.env`) с
безопасными дефолтами — `import config` работает без ключей. Полный список
переменных с комментариями — в [`.env.example`](.env.example); имена
переменных совпадают 1:1 с полями `config.Settings`. Ключи только через env.

Посмотреть текущие настройки:

```bash
python -c "import config; print(config.get_settings())"
```

## Схема графа (mermaid)

_Появится в этапе 4 (сборка графа) + таблица правил политики — в этапе 3,
1:1 с тестами._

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

## Запуск

_Появится в этапе 7: `python -m app run|list|show|resume`._

## Как добавить новый инструмент

1. Создать подкласс `langchain_core.tools.BaseTool` (см. `app/tools/fs.py`):
   имя/description, pydantic-поля `work_dir`, `risk_class`,
   `requires_network`, реализация `_run(...)`; все IO — только внутри
   `work_dir` (правила путей — `app.state._check_relative_path`), ошибки —
   `ToolException`.
2. Обернуть в `ToolSpec` из `app/tools/registry.py`:
   `ToolSpec(name=..., description=..., risk_class=..., requires_network=..., tool=...)`
   — `risk_class` берётся из `app.state.RiskClass` и это ЕДИНСТВЕННЫЙ
   источник риска для policy (решение (б)).
3. Добавить в реестр: `registry.add(spec)` (дубли и несовпадение
   `spec.name != tool.name` отклоняются). Рабочий получает инструменты
   через `registry.all()` → `bind_tools`; `tools_node` (этап 4) находит
   спеку через `registry.get(name)` и гонит каждый вызов через
   `app.policy.decide(...)` до исполнения.

Реестр НЕ исполняет инструменты — только хранит спецификации.

## Как переключить модели

_Появится в этапе 2: env `MANAGER_MODEL` / `WORKER_MODEL`._

## Разработка

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e .[dev]   # Windows
# venv/bin/pip install -e .[dev]                # Linux/macOS

ruff check .        # линт
mypy                # типы (strict)
pytest              # unit-тесты (без сети и без ключей)
pytest -m integration   # интеграционные (нужен Docker)
```

Полный список версий — в `requirements.lock.txt` (формировался из
`pip freeze` чистого venv).
