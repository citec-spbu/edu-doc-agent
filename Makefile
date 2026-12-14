.PHONY: help sync lint fmt test test-llm cov run-api run-ui run-worker up up-db \
	up-ollama init-ollama load-regulations load-regulations-docker \
	migrate migrate-down migrate-docker down logs clean

help:  ## Показать список целей
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

sync:  ## Установить/обновить зависимости
	uv sync

lint:  ## Проверить стиль без правок
	uv run ruff check .
	uv run ruff format --check .

fmt:  ## Автоформатирование
	uv run ruff check . --fix
	uv run ruff format .

test:  ## Юнит-тесты (без LLM)
	uv run pytest

test-llm:  ## Тесты с настоящей LLM (нужен LLM_API_KEY)
	uv run pytest --run-llm

cov:  ## Тесты с покрытием
	uv run pytest --cov=edu_doc_agent --cov-report=term-missing

run-api:  ## API локально с автоперезагрузкой
	uv run uvicorn edu_doc_agent.main:app --reload

run-ui:  ## UI локально
	uv run streamlit run ui/app.py --server.address=0.0.0.0 --server.port=8501

run-worker:  ## ARQ-воркер локально
	uv run arq edu_doc_agent.worker.settings.WorkerSettings

up:  ## Вся система в Docker
	docker compose up --build

up-db:  ## Только база в Docker (для локальной разработки)
	docker compose up -d db

up-ollama:  ## Запустить Ollama в Docker и дождаться готовности
	docker compose --profile local-llm up -d --wait --wait-timeout 90 ollama

init-ollama: up-ollama  ## Первый запуск Ollama и загрузка bge-m3
	docker compose --profile local-llm exec -T ollama ollama pull bge-m3

load-regulations:  ## Загрузить корпус нормативов с хоста
	uv run python -m edu_doc_agent.retrieval.corpus.load \
		data/regulations/manifest.yaml --overrides data/regulations/overrides.yaml

load-regulations-docker:  ## Загрузить корпус нормативов через Compose
	docker compose run --rm --no-deps -T \
		-v "$(CURDIR)/data/regulations:/app/data/regulations:ro" \
		worker python -m edu_doc_agent.retrieval.corpus.load \
		data/regulations/manifest.yaml --overrides data/regulations/overrides.yaml

migrate:  ## Применить все миграции к БД
	uv run alembic upgrade head
	uv run python -m edu_doc_agent.orchestration.init_db

migrate-down:  ## Откатить последнюю миграцию на один шаг назад
	uv run alembic downgrade -1

migrate-docker:  ## Применить миграции и подготовить таблицы LangGraph из Docker-образа API
	docker compose up -d --wait db
	docker compose run --rm --no-deps --build api sh -c 'alembic upgrade head && python -m edu_doc_agent.orchestration.init_db'

down:  ## Остановить Docker
	docker compose down

logs:  ## Логи api
	docker compose logs -f api

clean:  ## Почистить кэши
	rm -rf .pytest_cache .ruff_cache .coverage htmlcov
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
