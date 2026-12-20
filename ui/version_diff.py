"""Просмотр версий в панели документов."""

from html import escape

import streamlit as st

if __package__:
    from .api_client import APIClient, APIError
    from .models import DiffRow, Document
else:
    from api_client import APIClient, APIError
    from models import DiffRow, Document


def _cell(number: int | None, text: str | None, mark: str) -> str:
    if text is None:
        return '<td colspan="2"></td>'
    color = {"−": "#ef44442b", "+": "#22c55e2b", "": "transparent"}[mark]
    return (
        f'<td style="width:5%;opacity:.75;text-align:right">{number}</td>'
        f'<td style="background:{color};white-space:pre-wrap;overflow-wrap:anywhere">'
        f"<b>{mark}</b> {escape(text)}</td>"
    )


def _table(rows: list[DiffRow], *, preview: bool = False, compact: bool = False) -> str:
    visible = set()
    if compact:
        for i, row in enumerate(rows):
            if row.left != row.right:
                visible.update(range(i - 3, i + 4))

    columns = '<col style="width:6%"><col>' * (1 if preview else 2)
    body = []
    skipping = False
    for i, row in enumerate(rows):
        if compact and i not in visible:
            if not skipping:
                body.append('<tr><td colspan="4" style="text-align:center;opacity:.6">…</td></tr>')
            skipping = True
            continue
        skipping = False
        changed = row.left != row.right
        left = _cell(row.left_number, row.left, "−" if changed else "")
        right = "" if preview else _cell(row.right_number, row.right, "+" if changed else "")
        body.append(f"<tr>{left}{right}</tr>")
    return (
        '<div style="max-height:58vh;overflow:auto">'
        '<table style="width:100%;table-layout:fixed;font-size:.9rem">'
        f"<colgroup>{columns}</colgroup>" + "".join(body) + "</table></div>"
    )


def show_versions(api: APIClient, session_id: str, doc_id: str) -> None:
    try:
        versions = api.versions(session_id, doc_id)
    except APIError as exc:
        st.dialog("Сравнение версий", width="large", on_dismiss="rerun")(_show_error)(exc)
        return
    title = versions[0].filename if len(versions) == 1 else "Сравнение версий"
    st.dialog(title, width="large", on_dismiss="rerun")(_render_versions)(
        api, session_id, doc_id, versions
    )


def _render_versions(
    api: APIClient, session_id: str, doc_id: str, versions: list[Document]
) -> None:
    try:
        if not versions:
            st.warning("Нет доступных версий.")
            return
        if len(versions) == 1:
            rows = api.diff(session_id, doc_id, doc_id)
            if rows:
                st.html(_table(rows, preview=True))
            else:
                st.info("В документе нет текста для предпросмотра.")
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
            label_visibility="collapsed",
            key=f"left_{doc_id}",
        )
        right = b.selectbox(
            "Справа",
            list(labels),
            index=len(labels) - 1,
            format_func=labels.get,
            label_visibility="collapsed",
            key=f"right_{doc_id}",
        )
        rows = api.diff(session_id, left, right)
    except APIError as exc:
        _show_error(exc)
        return
    _render_diff(rows)


def _show_error(exc: APIError) -> None:
    if exc.status == 422:
        st.warning("Не удалось прочитать содержимое версии. Проверьте формат и текстовый слой.")
    else:
        st.warning(f"Файл версии недоступен. {exc}")


@st.fragment
def _render_diff(rows: list[DiffRow]) -> None:
    changes = [r for r in rows if r.left != r.right]
    compact = st.checkbox("Скрыть неизменённые строки", value=True)
    if changes:
        added = sum(row.right is not None for row in changes)
        removed = sum(row.left is not None for row in changes)
        st.caption(f"+ {added} добавлено · − {removed} удалено · Строки извлечённого текста")
    else:
        st.info("В извлечённом тексте нет изменений.")
        if compact:
            return
    st.html(_table(rows, compact=compact))
