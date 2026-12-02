#!/usr/bin/env python3
"""MCP server exposing SQLite-backed memory tools."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from memory_cli import (
    DEFAULT_DB_PATH,
    connect_db,
    find_project_root,
    format_resume_block,
    op_resume_state,
    op_save_progress,
    op_find_requirements,
    op_get_task,
    op_list_projects,
    op_list_tasks,
    op_recent_code_changes,
    op_save_code_change,
    op_save_project,
    op_save_task,
    op_search_code_changes,
    op_search_projects,
    op_search_tasks,
    op_update_task,
    row_to_dict,
    utc_now_iso,
)


mcp = FastMCP("local-memory-sqlite")


def _resolve_db_path(db_path: str | None) -> Path:
    # #284: the project root's database, as the hooks use — not one under the current folder.
    return Path(db_path) if db_path else find_project_root(Path.cwd()) / DEFAULT_DB_PATH


@mcp.tool()
def save_progress(
    plan: list[dict[str, str]],
    next_action: str = "",
    task_id: int | None = None,
    session_id: str | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Save your plan for multi-step work so it can be resumed — in gu or Claude Code — if the turn
    is cut off. plan = [{"text": "...", "status": "pending" | "in_progress" | "completed"}], the
    whole list each time a step changes. Claude Code's to-do list is saved automatically; call this
    when you have no to-do tool. next_action defaults to the first step not completed."""
    path = _resolve_db_path(db_path)
    with connect_db(path) as conn:
        try:
            out = op_save_progress(conn, plan, next_action=next_action, task_id=task_id, session_id=session_id)
        except ValueError as err:
            return {"status": "error", "error": str(err)}
    return {"status": "ok", **out, "db_path": str(path)}


@mcp.tool()
def resume_task(session_id: str | None = None, db_path: str | None = None) -> dict[str, Any]:
    """Where the last unfinished work in this project stopped, whichever tool did it (Claude Code
    or gu): task, goal, plan with each step's status, last commands and results, files, next step.
    Call it when the user asks to resume or continue. session_id picks one session."""
    path = _resolve_db_path(db_path)
    with connect_db(path) as conn:
        st = op_resume_state(conn, session_id=session_id)
    return {"status": "ok", "resume": st, "block": format_resume_block(st, max_chars=6000) if st else "", "db_path": str(path)}


@mcp.tool()
def init_db(db_path: str | None = None) -> dict[str, Any]:
    """Initialize SQLite schema."""
    path = _resolve_db_path(db_path)
    with connect_db(path):
        pass
    return {"status": "ok", "command": "init-db", "db_path": str(path)}


@mcp.tool()
def save_step(
    session_id: str,
    step_number: int,
    user_goal: str,
    action_type: str,
    query_or_command: str,
    files_or_symbols: str,
    result_summary: str,
    confidence: str,
    next_hint: str,
    line_hint: str = "",
    timestamp: str | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Save one task step to memory."""
    if confidence not in {"low", "medium", "high"}:
        raise ValueError("confidence must be one of: low, medium, high")

    path = _resolve_db_path(db_path)
    created_at = timestamp or utc_now_iso()

    with connect_db(path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO steps (
                session_id,
                step_number,
                user_goal,
                action_type,
                query_or_command,
                files_or_symbols,
                line_hint,
                result_summary,
                confidence,
                next_hint,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                step_number,
                user_goal,
                action_type,
                query_or_command,
                files_or_symbols,
                line_hint or "",
                result_summary,
                confidence,
                next_hint,
                created_at,
            ),
        )
        conn.commit()

    return {
        "status": "ok",
        "command": "save-step",
        "db_path": str(path),
        "inserted_id": cursor.lastrowid,
        "session_id": session_id,
        "step_number": step_number,
    }


@mcp.tool()
def recent_steps(
    limit: int = 20,
    session_id: str | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Fetch most recent step rows."""
    path = _resolve_db_path(db_path)
    params: list[Any] = []
    where_sql = ""
    if session_id:
        where_sql = "WHERE session_id = ?"
        params.append(session_id)
    params.append(limit)

    with connect_db(path) as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM steps
            {where_sql}
            ORDER BY created_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()

    return {
        "status": "ok",
        "command": "recent-steps",
        "db_path": str(path),
        "count": len(rows),
        "rows": [row_to_dict(row) for row in rows],
    }


@mcp.tool()
def search_steps(
    query: str,
    limit: int = 20,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Search memory steps by keyword."""
    path = _resolve_db_path(db_path)
    like_query = f"%{query}%"
    with connect_db(path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM steps
            WHERE user_goal LIKE ?
               OR query_or_command LIKE ?
               OR files_or_symbols LIKE ?
               OR line_hint LIKE ?
               OR result_summary LIKE ?
               OR next_hint LIKE ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (
                like_query,
                like_query,
                like_query,
                like_query,
                like_query,
                like_query,
                limit,
            ),
        ).fetchall()

    return {
        "status": "ok",
        "command": "search-steps",
        "db_path": str(path),
        "query": query,
        "count": len(rows),
        "rows": [row_to_dict(row) for row in rows],
    }


@mcp.tool()
def line_hints(
    query: str,
    limit: int = 20,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Fetch rows with non-empty line hints matching query."""
    path = _resolve_db_path(db_path)
    like_query = f"%{query}%"
    with connect_db(path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM steps
            WHERE line_hint != ''
              AND (
                    user_goal LIKE ?
                 OR query_or_command LIKE ?
                 OR files_or_symbols LIKE ?
                 OR line_hint LIKE ?
                 OR result_summary LIKE ?
                 OR next_hint LIKE ?
              )
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (
                like_query,
                like_query,
                like_query,
                like_query,
                like_query,
                like_query,
                limit,
            ),
        ).fetchall()

    return {
        "status": "ok",
        "command": "line-hints",
        "db_path": str(path),
        "query": query,
        "count": len(rows),
        "rows": [row_to_dict(row) for row in rows],
    }


@mcp.tool()
def save_checkpoint(
    session_id: str,
    outcome: str,
    bootstrap_query: str,
    key_files: str = "none",
    key_symbols: str = "none",
    verified_line_hints: str = "none",
    open_questions: str = "none",
    user_goal: str = "session checkpoint",
    confidence: str = "high",
    timestamp: str | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Save final checkpoint for the session."""
    if outcome not in {"done", "partial", "blocked"}:
        raise ValueError("outcome must be one of: done, partial, blocked")
    if confidence not in {"low", "medium", "high"}:
        raise ValueError("confidence must be one of: low, medium, high")

    path = _resolve_db_path(db_path)
    created_at = timestamp or utc_now_iso()
    result_summary = f"Outcome: {outcome}. Open Questions: {open_questions}."
    files_or_symbols = f"files={key_files}; symbols={key_symbols}"

    with connect_db(path) as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(step_number), 0) AS max_step FROM steps WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        next_step_number = int(row["max_step"]) + 1

        cursor = conn.execute(
            """
            INSERT INTO steps (
                session_id,
                step_number,
                user_goal,
                action_type,
                query_or_command,
                files_or_symbols,
                line_hint,
                result_summary,
                confidence,
                next_hint,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                next_step_number,
                user_goal,
                "checkpoint",
                "save-checkpoint",
                files_or_symbols,
                verified_line_hints,
                result_summary,
                confidence,
                bootstrap_query,
                created_at,
            ),
        )
        conn.commit()

    return {
        "status": "ok",
        "command": "save-checkpoint",
        "db_path": str(path),
        "inserted_id": cursor.lastrowid,
        "session_id": session_id,
        "step_number": next_step_number,
    }


# ---------------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------------


@mcp.tool()
def save_project(
    name: str,
    repo_path: str = "",
    description: str = "",
    status: str = "active",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Create or update a project (upsert by unique name)."""
    path = _resolve_db_path(db_path)
    with connect_db(path) as conn:
        result = op_save_project(
            conn,
            name=name,
            repo_path=repo_path,
            description=description,
            status=status,
        )
    result["db_path"] = str(path)
    return result


@mcp.tool()
def list_projects(limit: int = 50, db_path: str | None = None) -> dict[str, Any]:
    """List projects, most recently updated first."""
    path = _resolve_db_path(db_path)
    with connect_db(path) as conn:
        rows = op_list_projects(conn, limit=limit)
    return {"status": "ok", "db_path": str(path), "count": len(rows), "rows": rows}


@mcp.tool()
def search_projects(
    query: str, limit: int = 50, db_path: str | None = None
) -> dict[str, Any]:
    """Search projects by name, repo path, or description."""
    path = _resolve_db_path(db_path)
    with connect_db(path) as conn:
        rows = op_search_projects(conn, query=query, limit=limit)
    return {
        "status": "ok",
        "db_path": str(path),
        "query": query,
        "count": len(rows),
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


@mcp.tool()
def save_task(
    project: str,
    title: str,
    description: str = "",
    requirements: str = "",
    status: str = "todo",
    process_state: str = "",
    next_action: str = "",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Create a task under a project (project auto-created by name if missing).

    `requirements` should capture what the task must satisfy; `process_state`
    records what was being done before moving to the next process.
    """
    path = _resolve_db_path(db_path)
    with connect_db(path) as conn:
        result = op_save_task(
            conn,
            project=project,
            title=title,
            description=description,
            requirements=requirements,
            status=status,
            process_state=process_state,
            next_action=next_action,
        )
    result["db_path"] = str(path)
    return result


@mcp.tool()
def update_task(
    task_id: int,
    title: str | None = None,
    description: str | None = None,
    requirements: str | None = None,
    status: str | None = None,
    process_state: str | None = None,
    next_action: str | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Update fields on a task. Use to record progress and current process state."""
    path = _resolve_db_path(db_path)
    with connect_db(path) as conn:
        result = op_update_task(
            conn,
            task_id=task_id,
            title=title,
            description=description,
            requirements=requirements,
            status=status,
            process_state=process_state,
            next_action=next_action,
        )
    result["db_path"] = str(path)
    return result


@mcp.tool()
def list_tasks(
    project: str | None = None,
    status: str | None = None,
    limit: int = 50,
    db_path: str | None = None,
) -> dict[str, Any]:
    """List tasks, optionally filtered by project and/or status."""
    path = _resolve_db_path(db_path)
    with connect_db(path) as conn:
        rows = op_list_tasks(conn, project=project, status=status, limit=limit)
    return {"status": "ok", "db_path": str(path), "count": len(rows), "rows": rows}


@mcp.tool()
def search_tasks(
    query: str, limit: int = 50, db_path: str | None = None
) -> dict[str, Any]:
    """Search tasks by title, description, requirements, process state, or next action."""
    path = _resolve_db_path(db_path)
    with connect_db(path) as conn:
        rows = op_search_tasks(conn, query=query, limit=limit)
    return {
        "status": "ok",
        "db_path": str(path),
        "query": query,
        "count": len(rows),
        "rows": rows,
    }


@mcp.tool()
def get_task(task_id: int, db_path: str | None = None) -> dict[str, Any]:
    """Get a single task (with project name) by id."""
    path = _resolve_db_path(db_path)
    with connect_db(path) as conn:
        task = op_get_task(conn, task_id=task_id)
    return {"status": "ok", "db_path": str(path), "found": task is not None, "task": task}


@mcp.tool()
def find_requirements(
    query: str, limit: int = 50, db_path: str | None = None
) -> dict[str, Any]:
    """Find related requirements from tasks and projects.

    Run this BEFORE asking the model from scratch or scanning the whole repo,
    to reuse known requirements and context and reduce token usage.
    """
    path = _resolve_db_path(db_path)
    with connect_db(path) as conn:
        result = op_find_requirements(conn, query=query, limit=limit)
    return {
        "status": "ok",
        "db_path": str(path),
        "query": query,
        "task_count": len(result["tasks"]),
        "project_count": len(result["projects"]),
        **result,
    }


# ---------------------------------------------------------------------------
# Code changes
# ---------------------------------------------------------------------------


@mcp.tool()
def save_code_change(
    file_path: str,
    project: str | None = None,
    task_id: int | None = None,
    line_start: int | None = None,
    line_end: int | None = None,
    change_type: str = "modify",
    summary: str = "",
    snippet: str = "",
    session_id: str = "",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Record a code edit (file + line range) to SQLite and a markdown backup.

    Call this whenever a line of code is modified so the file/line is captured
    for future sessions.
    """
    path = _resolve_db_path(db_path)
    with connect_db(path) as conn:
        result = op_save_code_change(
            conn,
            db_path=path,
            file_path=file_path,
            project=project,
            task_id=task_id,
            line_start=line_start,
            line_end=line_end,
            change_type=change_type,
            summary=summary,
            snippet=snippet,
            session_id=session_id,
        )
    result["db_path"] = str(path)
    return result


@mcp.tool()
def recent_code_changes(
    limit: int = 20,
    project: str | None = None,
    task_id: int | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Fetch recent code changes, optionally filtered by project/task."""
    path = _resolve_db_path(db_path)
    with connect_db(path) as conn:
        rows = op_recent_code_changes(
            conn, limit=limit, project=project, task_id=task_id
        )
    return {"status": "ok", "db_path": str(path), "count": len(rows), "rows": rows}


@mcp.tool()
def search_code_changes(
    query: str, limit: int = 20, db_path: str | None = None
) -> dict[str, Any]:
    """Search code changes by file path, summary, or snippet."""
    path = _resolve_db_path(db_path)
    with connect_db(path) as conn:
        rows = op_search_code_changes(conn, query=query, limit=limit)
    return {
        "status": "ok",
        "db_path": str(path),
        "query": query,
        "count": len(rows),
        "rows": rows,
    }


if __name__ == "__main__":
    mcp.run()
