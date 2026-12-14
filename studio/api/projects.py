"""Project listing (``/v1/projects``)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from studio.api import pagination
from studio.api.deps import AuthContext, get_container, require_scope
from studio.core.container import Container

router = APIRouter(prefix="/v1", tags=["projects"])


@router.get("/projects")
def list_projects(
    limit: int = Query(25, ge=1, le=100),
    cursor: str | None = Query(None, max_length=1024),
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, object]:
    page_size = pagination.limit(limit)
    scope = {"kind": "projects", "principal": auth.principal.id}
    payload = pagination.decode(container.cursor_secret, cursor, scope=scope)
    after = str(payload.get("after", "")) if payload else ""
    memberships = sorted(auth.principal.projects)
    selected = [project_id for project_id in memberships if project_id > after]
    page = selected[: page_size + 1]
    has_more = len(page) > page_size
    page = page[:page_size]
    items = []
    for project_id in page:
        project = container.settings.project(project_id)
        if project is not None:
            items.append({"id": project.id, "name": project.name})
    next_cursor = None
    if has_more and page:
        next_cursor = pagination.encode(
            container.cursor_secret, kind="projects", principal=auth.principal.id, after=page[-1]
        )
    return {"items": items, "next_cursor": next_cursor}
