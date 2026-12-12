"""Inline attachment chips for persisted chat messages."""

from collections.abc import Callable

import streamlit as st

if __package__:
    from .archives import short_filename
    from .models import MessageAttachment
else:
    from archives import short_filename
    from models import MessageAttachment


CHIPS_CSS = """
      :host { display: block; min-width: 0; }
      .chips { display: flex; flex-wrap: wrap; align-items: center; gap: 0.28rem; }
      .chip, .toggle {
        box-sizing: border-box; max-width: min(15rem, 100%); min-width: 0;
        border: 1px solid var(--st-border-color, #888); border-radius: 999px;
        background: transparent;
        color: inherit; font: inherit; font-size: 0.78rem; line-height: 1.35;
        padding: 0.16rem 0.55rem; cursor: pointer;
      }
      .chip { display: inline-flex; white-space: nowrap; }
      .chip[hidden] { display: none; }
      .chip[aria-expanded]::after {
        content: ''; width: .4em; height: .4em; flex: none; margin-inline-start: .5em;
        align-self: center; border: solid currentColor; border-width: 0 1px 1px 0;
        transform: translateY(-.12em) rotate(45deg);
      }
      .chip[aria-expanded=true]::after { transform: translateY(.12em) rotate(225deg); }
      .chip-member { border-style: dashed; }
      .chip-name { overflow: hidden; text-overflow: ellipsis; }
      .toggle { margin-top: 0.28rem; border-color: transparent; text-decoration: underline; }
      .chip:hover, .toggle:hover { background: rgba(128,128,128,.14); }
      .chip:focus-visible, .toggle:focus-visible {
        outline: 2px solid #9aa8ff; outline-offset: 2px;
      }
"""
CHIPS_JS = """
      export default function({ data, setTriggerValue, parentElement }) {
        const mount = Symbol.for('edu-doc-agent.chat-attachment-chips');
        const host = parentElement.host || parentElement;
        host[mount]?.();
        const root = document.createElement('div');
        const chips = document.createElement('div');
        chips.className = 'chips';
        chips.id = 'chat-attachments';
        chips.setAttribute('role', 'group');
        chips.setAttribute('aria-label', 'Прикреплённые документы');
        root.append(chips);
        parentElement.append(root);

        function makeChip(item) {
          const button = document.createElement('button');
          button.type = 'button';
          button.className = 'chip';
          const name = document.createElement('span');
          const suffixIndex = item.short.lastIndexOf('.');
          name.className = 'chip-name';
          name.textContent = suffixIndex > 0 ? item.short.slice(0, suffixIndex) : item.short;
          button.append(name);
          if (suffixIndex > 0) button.append(item.short.slice(suffixIndex));
          button.title = item.hint || item.full;
          return button;
        }

        function documentChip(item, member = false) {
          const button = makeChip(item);
          if (member) button.classList.add('chip-member');
          button.setAttribute('aria-label', `Открыть документы: ${item.full}`);
          button.addEventListener('click', () => setTriggerValue('open', true));
          return button;
        }

        const groups = data.items.map(item => {
          const members = (item.members ?? []).map(member => documentChip(member, true));
          if (!item.members) {
            const button = documentChip(item);
            chips.append(button);
            return { button, members, open: false };
          }

          const button = makeChip(item);
          const group = { button, members, open: false };
          button.disabled = !members.length;
          button.setAttribute('aria-label', `Файлы архива: ${item.full}`);
          button.setAttribute('aria-expanded', 'false');
          button.addEventListener('click', () => {
            group.open = !group.open;
            button.setAttribute('aria-expanded', String(group.open));
            update();
          });
          chips.append(button, ...members);
          return group;
        });

        const toggle = document.createElement('button');
        toggle.type = 'button';
        toggle.className = 'toggle';
        toggle.hidden = true;
        toggle.setAttribute('aria-controls', chips.id);
        toggle.setAttribute('aria-expanded', 'false');
        root.append(toggle);
        let expanded = false;
        let frame = 0;
        let width;

        function update() {
          const nodes = [];
          let lastOpenMember = -1;
          for (const { button, members, open } of groups) {
            button.hidden = false;
            nodes.push(button);
            for (const member of members) member.hidden = !open;
            if (open) {
              nodes.push(...members);
              lastOpenMember = nodes.length - 1;
            }
          }
          const tops = nodes.map(node => Math.round(node.getBoundingClientRect().top));
          const secondRow = tops.find(top => top > tops[0]);
          const thirdRowStart = secondRow === undefined
            ? -1 : tops.findIndex(top => top > secondRow);
          // An explicitly opened archive stays visible, even if its members wrap past row two.
          const firstHidden = thirdRowStart < 0
            ? nodes.length : Math.max(thirdRowStart, lastOpenMember + 1);
          toggle.hidden = firstHidden >= nodes.length;
          toggle.textContent = expanded ? 'Свернуть' : 'Показать все';
          toggle.setAttribute('aria-expanded', String(expanded));
          if (!expanded) {
            for (const node of nodes.slice(firstHidden)) node.hidden = true;
          }
        }
        toggle.addEventListener('click', () => {
          expanded = !expanded;
          update();
        });
        const observer = new ResizeObserver(([entry]) => {
          if (width === entry.contentRect.width) return;
          width = entry.contentRect.width;
          if (frame) cancelAnimationFrame(frame);
          frame = requestAnimationFrame(update);
        });
        observer.observe(root);
        update();
        function dispose() {
          observer.disconnect();
          cancelAnimationFrame(frame);
          root.remove();
          if (host[mount] === dispose) delete host[mount];
        }
        host[mount] = dispose;
        return dispose;
      }
"""


def attachment_chips(attachments: list[MessageAttachment]) -> list[dict]:
    items = []
    for attachment in attachments:
        item = {"short": short_filename(attachment.filename), "full": attachment.filename}
        if attachment.kind == "zip":
            item["members"] = [
                {
                    "short": short_filename(member.filename),
                    "full": member.filename,
                    "hint": f"{member.filename} — {member.detail}" if member.detail else None,
                }
                for member in attachment.items
                if not (
                    member.filename == attachment.filename
                    and (
                        member.status == "rejected"
                        or "Архив заменён пользователем." in (member.detail or "")
                    )
                )
            ]
        items.append(item)
    return items


def render_attachment_chips(
    attachments: list[MessageAttachment], *, key: str, on_open: Callable[[], None]
) -> None:
    """Let archive chips expand in place and file chips open the document panel."""
    component = st.components.v2.component("chat_attachment_chips", css=CHIPS_CSS, js=CHIPS_JS)
    component(data={"items": attachment_chips(attachments)}, key=key, on_open_change=on_open)
