# edu-doc-agent

Проект для ОЦАД СПбГУ. Система анализирует документы образовательной программы,
сверяет их между собой и с нормативами, формирует пакет документов и протокол проверки.

[Документация на GitHub Pages](https://citec-spbu.github.io/edu-doc-agent/)

## Быстрый старт

Нужны Git, Docker с Compose и `make`.

```bash
git clone https://github.com/citec-spbu/edu-doc-agent.git
cd edu-doc-agent
cp .env.example .env
make migrate-docker && make up
```

Откройте [интерфейс](http://localhost:8501) или [Swagger UI](http://localhost:8000/docs).
Подробнее в [руководстве по запуску](docs/setup.md).

## Команды Make

| Команда | Назначение |
| --- | --- |
| `make help` | Все доступные команды |
| `make migrate-docker` | Применить миграции в Docker |
| `make up` / `make down` | Запустить или остановить стек в Docker |
| `make up-db` / `make migrate` | Запустить БД в Docker или применить миграции локально |
| `make run-api` / `make run-worker` / `make run-ui` | Запустить компоненты локально |
| `make test` | Запустить юнит-тесты |
| `make lint` / `make fmt` | Проверить или отформатировать код |

## Структура репозитория

```text
src/edu_doc_agent/   основной код (api, orchestration, parsing, extraction, …)
ui/                  Streamlit-интерфейс
rules/               YAML-каталог правил проверки
docs/                документация → GitHub Pages
tests/               unit, integration, fixtures (только синтетика)
data/                реальные документы — вне git
```

## Команда

| Роль | Имя |
| --- | --- |
| PM, тестировщик | Грязнов Эдуард |
| Data Science | Подтуров Павел |
| Data Science | Измайлов Никита |
| Data Science | Мухсин Карим |
| Backend | Епишкин Роман |

## Документация

- [Разбор проекта](docs/project-review.md)
- [Архитектура](docs/architecture.md)
- [Интерфейс](docs/ui.md)
- [Как мы работаем](docs/contributing.md)
- [Решения (ADR)](docs/adr/index.md)

## Лицензия

Код и документация проекта распространяются под лицензией [MIT](LICENSE).
Основания выбора описаны в [ADR-0001](docs/adr/0001-license.md).
