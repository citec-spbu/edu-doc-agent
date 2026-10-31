from pathlib import Path

from streamlit.testing.v1 import AppTest

APP_FILE = Path(__file__).parents[3] / "ui" / "app.py"


def test_chat_input_accepts_files_and_sends_text_message() -> None:
    app = AppTest.from_file(APP_FILE).run()

    chat_input = app.chat_input[0]
    assert chat_input.proto.accept_file == 2
    assert list(chat_input.proto.file_type) == [".pdf", ".docx", ".xlsx"]

    chat_input.set_value("Проверь документы").run()

    project = app.session_state["projects"][0]
    user_messages = [message for message in project.messages if message.role.value == "user"]
    assert not app.exception
    assert user_messages[-1].content == "Проверь документы"
    assert user_messages[-1].document_ids == ()
    assert not any(button.label == "Отправить документы без сообщения" for button in app.button)


def test_project_buttons_switch_active_workspace() -> None:
    app = AppTest.from_file(APP_FILE).run()

    project_button = next(
        button for button in app.button if button.label == "Фундаментальная информатика — 2025"
    )
    project_button.click().run()

    assert not app.exception
    assert app.session_state["selected_project_id"] == "fundamental-informatics-2025"
    assert any(title.value == "Фундаментальная информатика — 2025" for title in app.title)
