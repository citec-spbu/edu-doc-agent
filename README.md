# edu-doc-agent

![CI](https://github.com/citec-spbu/edu-doc-agent/actions/workflows/ci.yml/badge.svg)

Агентная ИИ-система интеллектуального анализа, автоматизированного формирования
и проверки учебно-методических документов образовательной программы.

Система анализирует пакет документов ОП (РПД, учебный план, характеристика программы,
наборы компетенций), связывает компетенции с дисциплинами и оценочными средствами,
проверяет соответствие ФГОС ВО и профстандартам, формирует консолидированный пакет
и протокол проверки с рекомендациями.

**Заказчик:** ОЦАД СПбГУ

**Кураторы:** Коваленко Лев, Севрюков С.Ю., И.С. Блеканов

## Быстрый старт

Для локального запуска нужны Python 3.12, uv, Docker с Compose и make.
Команды ниже рассчитаны на Bash (Linux/macOS или WSL).

```bash
git clone https://github.com/citec-spbu/edu-doc-agent.git
cd edu-doc-agent

# 1. Зависимости
uv sync
uv run pre-commit install

# 2. Окружение
cp .env.example .env       # заполнить LLM_API_KEY, DATA_DIR
# В .env задайте REDIS_URL=redis://127.0.0.1:6379/0 для локальных API и worker.

# 3. Инфраструктура (БД и Redis в Docker)
# Локальное дополнение публикует Redis только на loopback-интерфейсе.
docker compose -f compose.yaml -f - up -d --wait db redis <<'YAML'
services:
  redis:
    ports:
      - "127.0.0.1:6379:6379"
YAML
```

В основном [compose.yaml](compose.yaml) порт Redis не опубликован.
Дополнение выше передаётся через stdin и не создаёт файлов в репозитории.
Дождитесь готовности инфраструктуры: API подключается к Redis при старте.
Порты 5432 и 6379 должны быть свободны. Выполните `make migrate`, чтобы применить
миграции Alembic и подготовить служебные таблицы LangGraph.

В трёх отдельных терминалах из корня проекта запустите:

```bash
make run-api     # API: http://localhost:8000/docs
make run-worker  # Фоновый воркер ARQ для обработки задач
make run-ui      # UI: http://localhost:8501
```

Проверка постановки задачи:

```bash
curl -i -X POST http://localhost:8000/api/v1/sessions/local-demo/process \
  -H "Content-Type: application/json" \
  -d '{"message": "Проверь документы"}'
```

Поле `message` обязательно: отсутствующее тело/поле, пустая или пробельная строка,
NUL и недопустимый `action` дают `422` без создания Run/Message и постановки в очередь.
Краевые пробелы сообщения удаляются. Опциональный `action` принимает `"check"`,
`"generate"`, `"qa"` или `null`; без поля сохраняется `null`.
Run и исходное сообщение пользователя фиксируются одной транзакцией до enqueue.
Ожидается `202 Accepted` с `run_id`, `session_id` и `status: queued`.
В терминале worker появится лог запуска шага графа и завершения с тем же `run_id`.
Worker запускает граф LangGraph через `GraphSessionAdapter`. Для обработки
запросов заполните `LLM_*` в `.env`.

Пока run активен, повторный POST той же сессии возвращает `409`. Статус доступен
через `GET /api/v1/sessions/{session_id}/runs/{run_id}` из PostgreSQL без Redis.
`question` заполнен при `waiting_for_input`, `reply` — последний ответ assistant
при `completed`, `error_message` — безопасная сохранённая ошибка при `failed`;
в остальных статусах эти поля равны `null`. `files` содержит доступные выходные
документы этого run независимо от статуса, в том числе после ошибки или отмены.
Список `/api/v1/sessions/{session_id}/documents` включает `kind`, `run_id` и
`derived_from`. Выходные Markdown/JSON и исправленные DOCX скачиваются через
`GET .../documents/{doc_id}`; DELETE разрешён без активного run. Удаляемые
результаты скрыты и из списка, и из `files`. Для возобновления отправьте
`{"question_id": "<UUID из question.question_id>", "answer": "…"}` в
`POST /api/v1/sessions/{session_id}/runs/{run_id}/reply`. Ответ относится именно
к указанному вопросу; сам текст вопроса при паузе также сохраняется в историю
`messages` (`role: assistant`), а выходные файлы, созданные до паузы, сразу
регистрируются в `files`. Ожидающий или стоящий в очереди запуск отменяется через
`POST /api/v1/sessions/{session_id}/runs/{run_id}/cancel`.

Удаление исходного документа обнуляет публичный `derived_from` у результата.
Повтор регистрации результата с первоначальным `derived_from` остаётся
идемпотентным и сохраняет публичную связь равной `null`; подмена исходника
при повторе не разрешается.

После терминального статуса новый POST получает `202` с другим `run_id`.
Heartbeat и Reconciler восстанавливают зависшие `running` и потерянные `queued`
по настройкам `RUN_HEARTBEAT_INTERVAL_SECONDS`, `RUN_STALE_RUNNING_SECONDS`,
`RUN_STALE_QUEUED_SECONDS` и `RUN_MAX_RECONCILE_ATTEMPTS` из [.env.example](.env.example).
Контракты владения, доставки и границы восстановления описаны в
[архитектуре backend](docs/backend-architecture.md#асинхронная-обработка-документов-api-arq).

Чтобы завершить локальный запуск, остановите API, worker и UI через `Ctrl+C`,
затем выполните `docker compose stop db redis`.

Полностью в Docker (как будет на демо), после остановки локальных процессов:

```bash
make migrate-docker && make up
```

`make migrate-docker` дожидается готовности PostgreSQL, применяет миграции
Alembic и готовит таблицы LangGraph в одноразовом контейнере из образа API.
Выполняйте её один раз перед первым запуском стека и при обновлении схемы.
При ручном развёртывании после Alembic выполните
`python -m edu_doc_agent.orchestration.init_db` в окружении приложения.

Обновление формата очереди выполняется с остановкой сервиса. Остановите API и
**все** воркеры (`docker compose stop api worker`), подготовьте БД новой версии
(`make migrate-docker`), затем запустите обновлённые сервисы (`make up`).
Предыдущая версия worker отвергает аргументы `is_resume` и `resume_seq`, которые
новый Reconciler передаёт и при восстановлении обычной задачи. Reconciler
включается при запуске worker, поэтому все потребители обновляются одновременно.

Задавайте `POSTGRES_PASSWORD` в исходном виде. Локальные команды по умолчанию
подключаются к `localhost:5432` и учитывают явно заданный `DATABASE_URL`.
Контейнеры API, worker и Alembic собирают подключение к `db:5432` из `POSTGRES_*`.

Для буквального `$NAME` в общем `.env`, который читают Compose и Pydantic,
используйте одинарные кавычки:

```dotenv
POSTGRES_PASSWORD='synthetic@pass%40$NAME'
```

Для буквального `${NAME}` передавайте пароль через окружение процесса,
поскольку Pydantic может интерполировать эту форму в `.env` даже в кавычках:

```bash
export POSTGRES_PASSWORD='synthetic@pass%40${NAME}'
```

Запускайте Compose и локальные команды из того же окружения. Пароль из
`POSTGRES_*` передаётся в `URL.create()` без ручного URL-кодирования. Явный
`DATABASE_URL` сохраняет приоритет для локальных команд; в полном DSN
спецсимволы пароля нужно URL-кодировать.

В этом режиме API и worker используют `redis://redis:6379/0`, заданный в
[compose.yaml](compose.yaml); публиковать Redis на localhost не требуется.

Локальные API и worker берут корневой каталог файлового хранилища из
`STORAGE_DIR`. По умолчанию это `./storage` относительно рабочего каталога.
В Compose оба контейнера используют `STORAGE_DIR=/app/storage` и общий bind
mount `./storage:/app/storage`.

## Команды
См. `make help`. Основное: `make test`, `make lint`, `make fmt`, `make up-db`, `make run-api`, `make run-ui`, `make up`.


## Структура репозитория

```
src/edu_doc_agent/   основной код (api, orchestration, parsing, extraction, …)
ui/                  Streamlit-интерфейс
rules/               YAML-каталог правил проверки
prompts/             промпты как файлы
docs/                документация → GitHub Pages
tests/               unit, integration, fixtures (только синтетика)
notebooks/           исследования (nbstripout вычищает выводы)
data/                реальные документы — вне git
```

## Команда

| Роль | Имя | Контакты |
| --- | --- | --- |
| PM, тестировщик | Грязнов Эдуард | @apophis142 |
| Data Science | Подтуров Павел | @clerdmy |
| Data Science | Измайлов Никита | @sskkyyrreexx |
| Data Science | | |
| Backend | Епишкин Роман | @oxxytentacion |

## Документация

- [Разбор проекта](docs/project-review.md)
- [Архитектура](docs/architecture.md)
- [Интерфейс](docs/ui.md)
- [Как мы работаем](docs/contributing.md)
- [Решения (ADR)](docs/adr/index.md)

## Лицензия

**TBD**
