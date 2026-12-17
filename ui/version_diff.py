"""Просмотр версий в панели документов."""

from html import escape

import streamlit as st

if __package__:
    from .api_client import APIClient, APIError
    from .models import DiffRow
else:
    from api_client import APIClient, APIError
    from models import DiffRow


def _cell(number: int | None, text: str | None, mark: str) -> str:
    if text is None:
        return '<td colspan="2"></td>'
    color = {"−": "#ef44442b", "+": "#22c55e2b", "": "transparent"}[mark]
    return (
        f'<td style="width:5%;opacity:.75;text-align:right">{number}</td>'
        f'<td style="background:{color};white-space:pre-wrap;overflow-wrap:anywhere">'
        f"<b>{mark}</b> {escape(text)}</td>"
    )


def _table(rows: list[DiffRow]) -> str:
    body = []
    for row in rows:
        changed = row.left != row.right
        left = _cell(row.left_number, row.left, "−" if changed else "")
        right = _cell(row.right_number, row.right, "+" if changed else "")
        body.append(f"<tr>{left}{right}</tr>")
    return (
        '<div style="max-height:58vh;overflow:auto">'
        '<table style="width:100%;table-layout:fixed;font-size:.9rem">'
        '<colgroup><col style="width:6%"><col><col style="width:6%"><col></colgroup>'
        + "".join(body)
        + "</table></div>"
    )


@st.dialog("Сравнение версий", width="large")
def show_versions(api: APIClient, session_id: str, doc_id: str) -> None:
    try:
        versions = api.versions(session_id, doc_id)
        if len(versions) < 2:
            st.info("У документа пока нет предыдущих версий.")
            return
        labels = {
            doc.id: f"№{i} · {doc.filename} · {doc.created_at.astimezone():%d.%m.%Y %H:%M}"
            for i, doc in enumerate(versions, 1)
        }
        a, b = st.columns(2)
        left = a.selectbox(
            "Слева",
            list(labels),
            index=len(labels) - 2,
            format_func=labels.get,
            key=f"left_{doc_id}",
        )
        right = b.selectbox(
            "Справа",
            list(labels),
            index=len(labels) - 1,
            format_func=labels.get,
            key=f"right_{doc_id}",
        )
        rows = api.diff(session_id, left, right)
    except APIError as exc:
        if exc.status == 422:
            st.warning("Не удалось прочитать содержимое версии. Проверьте формат и текстовый слой.")
        else:
            st.warning(f"Файл версии недоступен. {exc}")
        return
    changes = [r for r in rows if r.left != r.right]
    if changes:
        added = sum(row.right is not None for row in changes)
        removed = sum(row.left is not None for row in changes)
        st.caption(f"+ {added} добавлено · − {removed} удалено · Строки извлечённого текста")
    else:
        st.info("В извлечённом тексте нет изменений.")
    st.html(_table(rows))
