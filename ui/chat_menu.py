"""Actions for a sidebar chat row."""

import streamlit as st

MENU_CSS = """
    :host { display: block; color: var(--st-text-color, inherit); }
    .chat-menu-trigger {
        display: grid; place-items: center; width: 1.9rem; height: 2rem;
        padding: 0; border: 0; border-radius: .35rem;
        color: inherit; background: transparent; cursor: pointer;
    }
    .chat-menu-dots {
        width: 3px; height: 3px; border-radius: 50%; background: currentColor;
        box-shadow: -5px 0 currentColor, 5px 0 currentColor;
    }
    .chat-menu-trigger:not(:focus-visible, [aria-expanded=true]) {
        opacity: var(--chat-menu-trigger-opacity, 0);
    }
    .chat-menu {
        position: fixed; inset: auto; margin: 0; padding: .25rem;
        width: max-content; max-width: calc(100vw - 1rem);
        border: 1px solid var(--st-border-color, #808080); border-radius: .5rem;
        color: var(--st-text-color, inherit); background: var(--st-background-color, Canvas);
        box-shadow: 0 .25rem .9rem rgb(0 0 0 / 28%);
        list-style: none;
    }
    .chat-menu:popover-open:not([data-positioned]) { visibility: hidden; }
    .chat-menu-action {
        display: flex; align-items: center; gap: .55rem; width: 100%;
        padding: .35rem .55rem; border: 0; border-radius: .3rem; background: transparent;
        color: inherit; font: inherit; font-size: .9rem; text-align: left;
        white-space: nowrap; cursor: pointer;
    }
    .chat-menu-action:hover:not(:disabled) { background: rgb(128 128 128 / 14%); }
    .chat-menu-action.danger { color: light-dark(#a91d26, #ff9a9e); }
    .chat-menu-action:disabled { opacity: .5; cursor: default; }
    .chat-menu-icon { font: 1.1rem/1 "Material Symbols Rounded"; }
    button:focus-visible {
        outline: 2px solid var(--st-primary-color, Highlight); outline-offset: -2px;
    }
"""

MENU_JS = """
    const mountedMenus = new WeakMap();

    export default function({ data, parentElement, setTriggerValue }) {
        // A Streamlit rerun can invoke the renderer again in the same shadow root.
        mountedMenus.get(parentElement)?.();
        const row = (parentElement.host || parentElement).closest('[class*="st-key-project_row_"]');
        const trigger = document.createElement('button');
        trigger.type = 'button';
        trigger.className = 'chat-menu-trigger';
        trigger.setAttribute('aria-label', 'Управление чатом');
        trigger.setAttribute('aria-haspopup', 'menu');
        trigger.setAttribute('aria-controls', 'chat-menu');
        trigger.setAttribute('aria-expanded', 'false');
        const dots = document.createElement('span');
        dots.className = 'chat-menu-dots';
        trigger.append(dots);

        const menu = document.createElement('ul');
        menu.id = 'chat-menu';
        menu.className = 'chat-menu';
        menu.popover = 'auto';
        menu.setAttribute('role', 'menu');
        menu.setAttribute('aria-label', 'Действия с чатом');
        trigger.popoverTargetElement = menu;
        trigger.popoverTargetAction = 'toggle';

        for (const action of data.actions) {
            const row = document.createElement('li');
            row.setAttribute('role', 'none');
            const option = document.createElement('button');
            option.type = 'button';
            option.className = 'chat-menu-action';
            option.classList.toggle('danger', action.id === 'delete');
            option.disabled = action.disabled;
            option.tabIndex = -1;
            option.setAttribute('role', 'menuitem');
            const icon = document.createElement('span');
            icon.className = 'chat-menu-icon';
            icon.setAttribute('aria-hidden', 'true');
            icon.textContent = action.icon;
            option.append(icon, action.label);
            option.addEventListener('click', () => {
                menu.hidePopover();
                setTriggerValue('action', action.id);
            });
            row.append(option);
            menu.append(row);
        }
        parentElement.append(trigger, menu);

        const isOpen = () => menu.matches(':popover-open');
        const options = () => [...menu.querySelectorAll('button:not(:disabled)')];

        function position() {
            if (!isOpen()) return;
            const anchor = trigger.getBoundingClientRect();
            const { width, height } = menu.getBoundingClientRect();
            const below = anchor.bottom + 4;
            const top = below + height <= innerHeight - 8 ? below : anchor.top - height - 4;
            const left = Math.max(8, Math.min(anchor.right - width, innerWidth - width - 8));
            menu.style.left = `${left}px`;
            menu.style.top = `${Math.max(8, top)}px`;
            menu.setAttribute('data-positioned', '');
        }

        function open(last = false) {
            if (!isOpen()) menu.showPopover({ source: trigger });
            position();
            options().at(last ? -1 : 0)?.focus({ preventScroll: true });
        }

        trigger.addEventListener('keydown', event => {
            if (!['ArrowDown', 'ArrowUp'].includes(event.key)) return;
            event.preventDefault();
            open(event.key === 'ArrowUp');
        });
        menu.addEventListener('beforetoggle', event => {
            if (event.newState === 'open') menu.removeAttribute('data-positioned');
        });
        menu.addEventListener('toggle', () => {
            trigger.setAttribute('aria-expanded', String(isOpen()));
            if (!isOpen()) return;
            position();
            if (!menu.contains(parentElement.activeElement)) {
                options()[0]?.focus({ preventScroll: true });
            }
        });
        menu.addEventListener('keydown', event => {
            if (event.key === 'Escape') {
                event.preventDefault();
                event.stopPropagation();
                menu.hidePopover();
                trigger.focus({ preventScroll: true });
                return;
            }
            if (event.key === 'Tab') {
                menu.hidePopover();
                trigger.focus({ preventScroll: true });
                return;
            }
            if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
            event.preventDefault();
            const items = options();
            const index = items.indexOf(event.target);
            const last = items.length - 1;
            const next = { ArrowDown: index + 1, ArrowUp: index - 1, Home: 0, End: last };
            items[(next[event.key] + items.length) % items.length]?.focus({ preventScroll: true });
        });
        window.addEventListener('resize', position);
        window.addEventListener('scroll', position, true);
        function keepPinFocusForKeyboard(event) {
            const button = event.target.closest('button');
            if (button?.closest('[class*="st-key-pin_"]')) event.preventDefault();
        }
        row?.addEventListener('mousedown', keepPinFocusForKeyboard);
        function dispose() {
            window.removeEventListener('resize', position);
            window.removeEventListener('scroll', position, true);
            row?.removeEventListener('mousedown', keepPinFocusForKeyboard);
            trigger.remove();
            menu.remove();
            if (mountedMenus.get(parentElement) === dispose) mountedMenus.delete(parentElement);
        }
        mountedMenus.set(parentElement, dispose);
        return dispose;
    }
"""


def chat_menu(session_id: str, *, archived: bool, active: bool) -> str | None:
    if archived:
        actions = [
            {"id": "restore", "label": "Восстановить", "icon": "unarchive", "disabled": active}
        ]
    else:
        actions = [
            {"id": "edit", "label": "Редактировать", "icon": "edit", "disabled": False},
            {"id": "archive", "label": "Архивировать", "icon": "archive", "disabled": active},
        ]
    actions.append(
        {"id": "delete", "label": "Удалить", "icon": "delete", "disabled": active and not archived}
    )
    component = st.components.v2.component("sidebar_chat_menu", css=MENU_CSS, js=MENU_JS)
    state = component(
        key=f"project_menu_{session_id}", data={"actions": actions}, on_action_change=lambda: None
    )
    return state.get("action")
