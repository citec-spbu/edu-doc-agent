from ui.mock_backend import DemoScenario, create_project, respond, user_message
from ui.models import MessageKind, MessageRole, RunStatus


def test_create_project_normalizes_user_input() -> None:
    project = create_project("  Прикладная математика — 2026  ", "  Черновик  ")

    assert project.name == "Прикладная математика — 2026"
    assert project.description == "Черновик"
    assert project.run_status is RunStatus.IDLE


def test_report_scenario_returns_structured_completed_result() -> None:
    project = create_project("Тестовая ОП")

    message = respond(project, DemoScenario.REPORT)

    assert message.role is MessageRole.ASSISTANT
    assert message.kind is MessageKind.REPORT
    assert message.payload["is_complete"] is True
    assert len(message.payload["findings"]) == 2
    assert project.run_status is RunStatus.COMPLETED


def test_clarification_scenario_waits_for_user_input() -> None:
    project = create_project("Тестовая ОП")

    message = respond(project, DemoScenario.CLARIFICATION)

    assert message.kind is MessageKind.CLARIFICATION
    assert project.run_status is RunStatus.WAITING_FOR_INPUT


def test_user_message_keeps_document_references() -> None:
    message = user_message("  Проверь документы  ", ("document-1",))

    assert message.content == "Проверь документы"
    assert message.document_ids == ("document-1",)
