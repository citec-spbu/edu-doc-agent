# Запуск и настройка

Команды рассчитаны на Bash в Linux, macOS или WSL. Выполняйте их из корня
репозитория. Скопируйте `.env.example` в `.env` и задайте параметры LLM для
сценариев с моделью и `DATA_DIR` для работы с локальным корпусом документов ОП.
Назначение переменных описано в `.env.example`.

## Запуск в Docker

Нужны Docker с Compose и `make`.

```bash
make migrate-docker && make up
```

`make migrate-docker` дожидается готовности PostgreSQL, применяет миграции
Alembic и готовит служебные таблицы LangGraph в одноразовом контейнере из
образа API. Выполняйте команду перед первым запуском и после обновления схемы
БД. При ручном развёртывании после Alembic выполните
`python -m edu_doc_agent.orchestration.init_db` в окружении приложения.

В ветке с черновиками чатов и отменой запуска поля `cancel_requested_at`,
`graph_thread_id`, `active_graph_thread_id` и `retired_graph_thread_ids` входят
в ревизию `62a0cc52b5cd`. Ветка дополняет эту ещё не слитую миграцию на месте.
Для приёмки используйте отдельную тестовую БД, созданную под текущую версию кода,
и выполните её миграции. База, уже отмеченная той же ревизией по предыдущему
варианту ветки, не получит новые поля повторным запуском Alembic: поддерживаемого
обновления такой базы на месте нет. Создайте для проверки новую тестовую БД;
существующую базу и её данные сохраните отдельно.

API и воркер в Compose подключаются к `redis://redis:6379/0`. Порт Redis
остаётся внутри сети Compose.

Откройте [интерфейс](http://localhost:8501) или [Swagger UI](http://localhost:8000/docs).
Чтобы остановить стек, выполните `make down`.

При обновлении формата задач остановите API и все воркеры, затем примените
миграции новой версии и запустите сервисы.

```bash
docker compose stop api worker
make migrate-docker && make up
```

Требование к совместимости потребителей описано в
[архитектуре бекенда](backend-architecture.md#асинхронная-обработка-документов-api--arq).

## Локальный запуск API, воркера и UI

Нужны Python 3.12, `uv`, Docker с Compose и `make`. Установите зависимости
и, если будете вносить изменения, подключите хуки Git.

```bash
uv sync
uv run pre-commit install
```

Задайте `REDIS_URL=redis://127.0.0.1:6379/0` в `.env`. Освободите порты
5432 и 6379 и запустите инфраструктуру. Дополнение к Compose поступает через
stdin и публикует Redis только на loopback-интерфейсе.

```bash
docker compose -f compose.yaml -f - up -d --wait db redis <<'YAML'
services:
  redis:
    ports:
      - "127.0.0.1:6379:6379"
YAML
make migrate
```

`make migrate` применяет миграции Alembic и готовит служебные таблицы
LangGraph. После этого запустите компоненты в трёх отдельных терминалах.

```bash
make run-api
make run-worker
make run-ui
```

Чтобы проверить постановку задачи в очередь, отправьте запрос.

```bash
curl -i -X POST http://localhost:8000/api/v1/sessions/local-demo/process \
  -H 'Content-Type: application/json' \
  -d '{"message": "Проверь документы"}'
```

Ожидаемый ответ — `202 Accepted` с `run_id`, `session_id` и `status: queued`.
Воркер запускает граф LangGraph через `GraphSessionAdapter`. Для обработки
запросов графу нужны настройки `LLM_*` в `.env`. В журнале воркера будут записи
о запуске и завершении шага с тем же `run_id`. Статус доступен через
`GET /api/v1/sessions/local-demo/runs/{run_id}`. Форматы ответов, возобновление,
отмену и работу с выходными файлами см. в
[описании API](backend-architecture.md#асинхронная-обработка-документов-api--arq).

Для остановки нажмите `Ctrl+C` в терминалах API, воркера и UI, затем выполните
`docker compose stop db redis`.

## PostgreSQL и файловое хранилище

Локальные команды по умолчанию подключаются к PostgreSQL на `localhost:5432`.
Явный `DATABASE_URL` имеет приоритет для локальных команд. API, воркер и
Alembic в Compose собирают подключение к `db:5432` из `POSTGRES_*`.

Задавайте `POSTGRES_PASSWORD` в исходном виде. При сборке подключения SQLAlchemy
получает пароль через `URL.create()`. В полном `DATABASE_URL` спецсимволы пароля
нужно URL-кодировать.

Для буквального `$NAME` в общем `.env`, который читают Compose и Pydantic,
используйте одинарные кавычки.

```dotenv
POSTGRES_PASSWORD='synthetic@pass%40$NAME'
```

Для буквального `${NAME}` задайте пароль в окружении процесса. Pydantic может
интерполировать эту форму из `.env` даже в кавычках. Запускайте Compose и
локальные команды из одного окружения.

```bash
export POSTGRES_PASSWORD='synthetic@pass%40${NAME}'
```

API и воркер хранят файлы в `STORAGE_DIR`. Локальное значение по умолчанию —
`./storage` относительно рабочего каталога. В Compose оба контейнера используют
`/app/storage` с общим bind mount `./storage:/app/storage`.
