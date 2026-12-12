"""A viewport-wide queue of document notifications."""

from uuid import uuid4

import streamlit as st

NOTICE_CSS = """
    .upload-notice-stack {
        position: fixed; inset: .75rem 0 auto; margin: 0 auto; padding: 0;
        display: flex; flex-direction: column; align-items: center; gap: .45rem;
        width: max-content; max-width: calc(100vw - 1.5rem);
        overflow: visible; background: transparent; border: 0; pointer-events: none;
    }
    .upload-notice-stack:not(:popover-open) { display: none; }
    .bubble {
        display: flex; align-items: center; gap: .75rem; max-width: 100%;
        padding: .7rem .9rem; border: 1px solid var(--st-border-color, #777);
        border-radius: .85rem; background: var(--st-background-color, Canvas);
        color: var(--st-text-color, CanvasText); box-shadow: 0 4px 24px #0004;
        font: inherit; text-align: left; cursor: pointer; pointer-events: auto;
        transition: opacity 250ms ease;
    }
    .bubble.fade { opacity: 0; }
    .bubble.warning { border-color: light-dark(#a65d16, #daa054); }
    .bubble:focus-visible { outline: 2px solid var(--st-primary-color, Highlight); }
    .message { overflow-wrap: anywhere; }
    .close { margin-inline-start: auto; font-size: 1.25rem; line-height: 1; }
"""

NOTICE_JS = """
    export default function({ data, setTriggerValue, parentElement }) {
        const widget = window.__eduUploadNotices ??= { records: new Map(), dispose: null };
        // Streamlit can mount the replacement before removing the old component.
        widget.dispose?.();
        const { records } = widget;
        const ids = new Set(data.notices.map(notice => notice.id));
        for (const id of records.keys()) {
            if (!ids.has(id)) records.delete(id);
        }

        const stack = document.createElement('div');
        stack.className = 'upload-notice-stack';
        stack.popover = 'manual';
        stack.setAttribute('aria-label', 'Уведомления о документах');
        parentElement.append(stack);
        const timers = [];

        for (const notice of data.notices) {
            if (!records.has(notice.id)) {
                records.set(notice.id, { deadline: performance.now() + notice.duration });
            }
            const record = records.get(notice.id);
            if (record.dismissed) continue;
            const bubble = document.createElement('button');
            bubble.type = 'button';
            bubble.className = notice.warning ? 'bubble warning' : 'bubble';
            bubble.setAttribute('aria-label', `${notice.text} Закрыть уведомление`);
            const text = document.createElement('span');
            text.className = 'message';
            text.setAttribute('role', 'status');
            text.textContent = notice.text;
            const close = document.createElement('span');
            close.className = 'close';
            close.textContent = '×';
            close.setAttribute('aria-hidden', 'true');
            bubble.append(text, close);
            stack.append(bubble);

            function dismiss() {
                if (record.dismissed) return;
                record.dismissed = true;
                bubble.remove();
                if (!stack.childElementCount) stack.hidePopover();
                // Include any earlier removals that might still be in flight.
                setTriggerValue('dismissed', [...records].filter(([, state]) => state.dismissed)
                    .map(([id]) => id));
            }

            bubble.addEventListener('click', dismiss);
            const remaining = record.deadline - performance.now();
            if (remaining <= 0) bubble.classList.add('fade');
            timers.push(setTimeout(() => bubble.classList.add('fade'), Math.max(0, remaining)));
            timers.push(setTimeout(dismiss, Math.max(0, remaining + 250)));
        }
        if (stack.childElementCount) stack.showPopover();
        function dispose() {
            timers.forEach(timer => clearTimeout(timer));
            stack.remove();
            if (widget.dispose === dispose) widget.dispose = null;
        }
        widget.dispose = dispose;
        return dispose;
    }
"""


def emit_upload_notice(warning: bool, text: str) -> None:
    notice = {
        "id": str(uuid4()),
        "text": text,
        "warning": warning,
        "duration": 12_000 if warning else 5_000,
    }
    st.session_state.upload_notices = [*st.session_state.get("upload_notices", []), notice]


def render_upload_notices() -> None:
    component = st.components.v2.component("upload_notice_stack", css=NOTICE_CSS, js=NOTICE_JS)
    notices = st.session_state.get("upload_notices", [])
    state = component(
        data={"notices": notices}, key="upload_notice_stack", on_dismissed_change=lambda: None
    )
    if dismissed := state.get("dismissed"):
        st.session_state.upload_notices = [
            notice for notice in notices if notice["id"] not in dismissed
        ]
