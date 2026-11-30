"""Чат с графом в терминале: ручная проверка, пока воркер не вызывает граф.

    uv run python -m edu_doc_agent.orchestration.cli [файлы...] [--out ПАПКА] [--action ВИД]

Тот же вход, что у воркера (`run_turn`), но состояние — в памяти процесса: PostgreSQL и Redis
не нужны, нужен ключ LLM в `.env`. Документы копируются в локальное хранилище файлов, как
при загрузке через Documents API. На вопрос графа можно ответить номером варианта или своим
текстом. Файлы ответа (протокол проверки, исправленные документы) сохраняются в `--out`.
Команды: `/file путь` — добавить документ, `/exit` — выйти.
"""

import argparse
import asyncio
import uuid
from pathlib import Path

from langgraph.checkpoint.memory import InMemorySaver

from edu_doc_agent.orchestration.deps import GraphDeps, default_deps
from edu_doc_agent.orchestration.graph import build_graph
from edu_doc_agent.orchestration.session import Turn, run_turn
from edu_doc_agent.orchestration.state import InputFile


def render(turn: Turn) -> tuple[str, list[str]]:
    """Текст для терминала и варианты ответа (если граф задал вопрос)."""
    if turn.question is None:
        return turn.reply or "(пустой ответ)", []
    options = list(turn.question.get("options") or [])
    lines = [f"[вопрос] {turn.question['question']}"]
    lines += [f"  {i}. {option}" for i, option in enumerate(options, start=1)]
    if options:
        lines.append("  (номер варианта или свой ответ)")
    return "\n".join(lines), options


def answer_text(text: str, options: list[str]) -> str:
    """Номер варианта — сам вариант; остальное — свой ответ пользователя."""
    if text.isdigit() and 1 <= int(text) <= len(options):
        return options[int(text) - 1]
    return text


async def save_files(deps: GraphDeps, turn: Turn, out: Path, done: set[str]) -> list[Path]:
    """Новые файлы запуска в `out`; `done` — ключи уже сохранённых (запуск отдаёт файлы
    и на паузе, и в итоге)."""
    saved = []
    if deps.storage is None:
        return saved
    for file in (f for f in turn.files if f["storage_key"] not in done):
        path = out / file["filename"]
        path.write_bytes(await deps.storage.read(file["storage_key"]))
        done.add(file["storage_key"])
        saved.append(path)
    return saved


async def upload(deps: GraphDeps, session_id: str, path: Path) -> InputFile:
    """Локальный файл в хранилище сессии, как загрузка через Documents API."""
    assert deps.storage is not None
    document_id = str(uuid.uuid4())
    key = await deps.storage.save(
        session_id=session_id, doc_id=document_id, filename=path.name, content=path.read_bytes()
    )
    return {"document_id": document_id, "storage_key": key, "filename": path.name}


async def chat(files: list[Path], out: Path, action: str | None) -> None:
    deps = default_deps()
    graph = build_graph(InMemorySaver(), deps)
    session_id = f"cli-{uuid.uuid4().hex[:8]}"
    inputs = [await upload(deps, session_id, f) for f in files]
    out.mkdir(parents=True, exist_ok=True)
    print(f"Сессия {session_id}. Документов: {len(inputs)}. Файлы ответа — в {out}/.")
    run_id, resume_seq = "", 0
    turn_question = False
    done: set[str] = set()
    options: list[str] = []
    while True:
        try:
            text = (await asyncio.to_thread(input, "\n> ")).strip()
        except (EOFError, KeyboardInterrupt):
            return
        if text in ("", "/exit"):
            if text:
                return
            continue
        if text.startswith("/file "):
            path = Path(text.removeprefix("/file ").strip())
            if path.is_file():
                inputs.append(await upload(deps, session_id, path))
                print(f"Добавлен: {path.name} (обработается со следующим сообщением)")
            else:
                print(f"Нет файла: {path}")
            continue
        message = answer_text(text, options)
        if turn_question:  # ответ на вопрос графа — в том же запуске
            resume_seq += 1
        else:
            run_id, resume_seq = uuid.uuid4().hex, 0
        turn = await run_turn(
            graph,
            session_id,
            run_id,
            message,
            files=inputs,
            action=action,
            resume_seq=resume_seq,
        )
        turn_question = turn.question is not None
        reply, options = render(turn)
        print(reply)
        for path in await save_files(deps, turn, out, done):
            print(f"Файл: {path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Чат с графом оркестрации в терминале")
    parser.add_argument("files", nargs="*", type=Path, help="документы программы")
    parser.add_argument(
        "--out", type=Path, default=Path("storage/chat-output"), help="папка файлов ответа"
    )
    parser.add_argument(
        "--action",
        choices=["check", "qa", "generate"],
        help="вид запроса без оркестратора (по умолчанию оркестратор решает сам)",
    )
    args = parser.parse_args()
    asyncio.run(chat(args.files, args.out, args.action))


if __name__ == "__main__":
    main()
