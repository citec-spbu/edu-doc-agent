"""Inline attachment chips for transient chat submissions."""

from collections.abc import Callable

import streamlit as st

if __package__:
    from .archives import short_filename
else:
    from archives import short_filename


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
      .chip-name { overflow: hidden; text-overflow: ellipsis; }
      .toggle { margin-top: 0.28rem; border-color: transparent; text-decoration: underline; }
      .chip:hover, .toggle:hover { background: rgba(128,128,128,.14); }
      .chip:focus-visible, .toggle:focus-visible {
        outline: 2px solid #9aa8ff; outline-offset: 2px;
      }
"""
CHIPS_JS = """
      export default function({ data, setTriggerValue, parentElement }) {
        const root = document.createElement('div');
        const chips = document.createElement('div');
        chips.className = 'chips';
        chips.id = 'chat-attachments';
        chips.setAttribute('role', 'group');
        chips.setAttribute('aria-label', 'Прикреплённые документы');
        root.append(chips);
        parentElement.append(root);

        const nodes = [];
        for (const item of data.items) {
          const button = document.createElement('button');
          button.type = 'button';
          button.className = 'chip';
          const name = document.createElement('span');
          const suffixIndex = item.short.lastIndexOf('.');
          name.className = 'chip-name';
          name.textContent = suffixIndex > 0 ? item.short.slice(0, suffixIndex) : item.short;
          button.append(name);
          if (suffixIndex > 0) button.append(item.short.slice(suffixIndex));
          button.title = item.full;
          button.setAttribute('aria-label', `Открыть документы: ${item.full}`);
          button.addEventListener('click', () => setTriggerValue('open', true));
          chips.append(button);
          nodes.push(button);
        }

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
          // Reveal all chips while measuring their actual wrapped rows.
          for (const node of nodes) node.hidden = false;
          const tops = nodes.map(node => Math.round(node.getBoundingClientRect().top));
          const secondRow = tops.find(top => top > tops[0]);
          const firstHidden = secondRow === undefined ? -1 : tops.findIndex(top => top > secondRow);
          toggle.hidden = firstHidden < 0;
          toggle.textContent = expanded ? 'Свернуть' : 'Показать все';
          toggle.setAttribute('aria-expanded', String(expanded));
          if (!expanded && firstHidden >= 0) {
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
        return () => {
          observer.disconnect();
          cancelAnimationFrame(frame);
          root.remove();
        };
      }
"""


def render_attachment_chips(
    filenames: tuple[str, ...], *, key: str, on_open: Callable[[], None]
) -> None:
    """Render filename chips and dispatch one Streamlit trigger on chip activation."""
    component = st.components.v2.component("chat_attachment_chips", css=CHIPS_CSS, js=CHIPS_JS)
    component(
        data={"items": [{"short": short_filename(name), "full": name} for name in filenames]},
        key=key,
        on_open_change=on_open,
    )
