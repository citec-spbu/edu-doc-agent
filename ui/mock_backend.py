"""Deterministic dialog scenarios used until the real API is available."""

from enum import StrEnum
from uuid import uuid4

if __package__:
    from .models import ChatMessage, MessageKind, MessageRole, Project, RunStatus
else:
    from models import ChatMessage, MessageKind, MessageRole, Project, RunStatus


class DemoScenario(StrEnum):
    """Explicit scenarios available from the prototype UI."""

    QUESTION = "question"
    CLARIFICATION = "clarification"
    REPORT = "report"


SCENARIO_LABELS: dict[DemoScenario, str] = {
    DemoScenario.QUESTION: "Задать вопрос об ОП",
    DemoScenario.CLARIFICATION: "Запросить проверку без документов",
    DemoScenario.REPORT: "Показать пример протокола",
}


def initial_projects() -> list[Project]:
    """Return isolated demo data for a new Streamlit session."""
    return [
        Project(
            id="applied-informatics-2026",
            name="Прикладная информатика — 2026",
            description="Демонстрационный проект образовательной программы",
            messages=[
                ChatMessage(
                    id=str(uuid4()),
                    role=MessageRole.ASSISTANT,
                    kind=MessageKind.TEXT,
                    content=(
                        "Здравствуйте! Загрузите документы или выберите демонстрационный "
                        "сценарий, чтобы начать работу с образовательной программой."
                    ),
                )
            ],
        ),
        Project(
            id="fundamental-informatics-2025",
            name="Фундаментальная информатика — 2025",
            description="Пример второго независимого проекта",
        ),
    ]


def create_project(name: str, description: str = "") -> Project:
    """Create a project for the current in-memory UI session."""
    return Project(id=str(uuid4()), name=name.strip(), description=description.strip())


def user_message(content: str, document_ids: tuple[str, ...] = ()) -> ChatMessage:
    """Build a user message with optional document references."""
    return ChatMessage(
        id=str(uuid4()),
        role=MessageRole.USER,
        kind=MessageKind.TEXT,
        content=content.strip(),
        document_ids=document_ids,
    )


def respond(project: Project, scenario: DemoScenario | None = None) -> ChatMessage:
    """Return a deterministic mock response without imitating a real LLM."""
    if scenario is DemoScenario.REPORT:
        project.run_status = RunStatus.COMPLETED
        return ChatMessage(
            id=str(uuid4()),
            role=MessageRole.ASSISTANT,
            kind=MessageKind.REPORT,
            content="Демонстрационный протокол проверки",
            payload={
                "verdict": "Есть замечания",
                "is_complete": True,
                "findings": [
                    {
                        "severity": "Высокая",
                        "title": "Не найден индикатор компетенции УК-2",
                        "source": "Учебный план, демонстрационный источник",
                    },
                    {
                        "severity": "Средняя",
                        "title": "Различается трудоёмкость дисциплины",
                        "source": "Учебный план и РПД, демонстрационный источник",
                    },
                ],
            },
        )

    if scenario is DemoScenario.CLARIFICATION:
        project.run_status = RunStatus.WAITING_FOR_INPUT
        return ChatMessage(
            id=str(uuid4()),
            role=MessageRole.ASSISTANT,
            kind=MessageKind.CLARIFICATION,
            content=(
                "Для проверки не хватает документов. Загрузите учебный план или уточните, "
                "какую часть программы нужно проверить."
            ),
        )

    project.run_status = RunStatus.COMPLETED
    return ChatMessage(
        id=str(uuid4()),
        role=MessageRole.ASSISTANT,
        kind=MessageKind.TEXT,
        content=(
            "Это демонстрационный ответ. После подключения backend здесь появится ответ "
            "Q&A-агента по модели ОП, замечаниям и нормативным документам со ссылками "
            "на источники."
        ),
    )
