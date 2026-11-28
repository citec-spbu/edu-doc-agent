"""Temporary browser index of workspaces until the server session API exists."""

import hashlib
from pathlib import Path
from typing import Literal

import streamlit.components.v2 as components
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

if __package__:
    from .models import Project
else:
    from models import Project


class SavedProject(BaseModel):
    model_config = ConfigDict(strict=True)

    session_id: str = Field(min_length=1)
    name: str
    description: str = ""
    run_id: str | None = None
    run_uncertain: bool = False
    pending_deletes: dict[str, str] = Field(default_factory=dict)


class WorkspaceIndex(BaseModel):
    model_config = ConfigDict(strict=True)

    version: Literal[1] = 1
    selected_session: str | None = None
    projects: list[SavedProject] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_sessions(self):
        ids = [project.session_id for project in self.projects]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate session IDs")
        return self


class InvalidWorkspaceIndex(ValueError):
    """Do not overwrite an unreadable or newer browser index."""


def encode_index(projects: dict[str, Project], selected_session: str | None) -> str:
    return WorkspaceIndex(
        selected_session=selected_session,
        projects=[
            SavedProject(
                session_id=project.session_id,
                name=project.name,
                description=project.description,
                run_id=project.run_id,
                run_uncertain=project.run_uncertain,
                pending_deletes=dict(project.pending_deletes),
            )
            for project in projects.values()
        ],
    ).model_dump_json()


def restore_index(
    raw: str | None, session_id: str | None = None, run_id: str | None = None
) -> tuple[dict[str, Project], str | None]:
    try:
        saved = WorkspaceIndex.model_validate_json(raw) if raw is not None else WorkspaceIndex()
    except (ValidationError, ValueError) as exc:
        raise InvalidWorkspaceIndex(
            "Локальный список рабочих областей повреждён или несовместим."
        ) from exc
    projects = {
        item.session_id: Project(
            session_id=item.session_id,
            name=item.name,
            description=item.description,
            run_id=item.run_id,
            run_uncertain=item.run_uncertain,
            pending_deletes=dict(item.pending_deletes),
        )
        for item in saved.projects
    }
    selected = session_id or (
        saved.selected_session if saved.selected_session in projects else next(iter(projects), None)
    )
    if selected is None:
        return projects, None
    if selected not in projects:
        projects[selected] = Project(selected, f"Проект {selected[:8]}")
    if session_id and run_id:
        projects[selected].run_id = run_id
    return projects, selected


_bridge = components.component(
    "edu_doc_agent_workspace_storage",
    js=Path(__file__).with_name("browser_storage.js").read_text(encoding="utf-8"),
)


def exchange(base_url: str, snapshot: str | None) -> dict:
    # Different backends must not share an index, even at the same UI origin.
    namespace = hashlib.sha256(base_url.encode()).hexdigest()
    return _bridge(
        key="workspace_browser_storage",
        data={"storage_key": f"edu-doc-agent.workspaces.v1.{namespace}", "snapshot": snapshot},
        default={"loaded": None, "storage_error": None},
        on_loaded_change=lambda: None,
        on_storage_error_change=lambda: None,
        height=0,
    )
