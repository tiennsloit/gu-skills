#!/usr/bin/env python3
"""Local SQLite memory CLI for session step persistence.

Stores cross-session memory for working with Claude across multiple projects:
- steps: granular investigation/edit steps (memory-first workflow)
- projects: the repositories/products being worked on
- tasks: units of work per project, including requirements and process state
- code_changes: file/line edits (also mirrored to markdown backup files)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DEFAULT_DB_PATH = Path(".claude-memory/index/steps.db")

PROJECT_STATUSES = ("active", "paused", "done", "archived")
TASK_STATUSES = ("todo", "in_progress", "blocked", "done", "cancelled")
CHANGE_TYPES = ("add", "modify", "delete", "rename", "move")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    step_number INTEGER NOT NULL,
    user_goal TEXT NOT NULL,
    action_type TEXT NOT NULL,
    query_or_command TEXT NOT NULL,
    files_or_symbols TEXT NOT NULL,
    line_hint TEXT NOT NULL DEFAULT '',
    result_summary TEXT NOT NULL,
    confidence TEXT NOT NULL CHECK (confidence IN ('low', 'medium', 'high')),
    next_hint TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_steps_session_step
ON steps(session_id, step_number);

CREATE INDEX IF NOT EXISTS idx_steps_created_at
ON steps(created_at DESC);

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    repo_path TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_projects_name ON projects(name);
CREATE INDEX IF NOT EXISTS idx_projects_status ON projects(status);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    requirements TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'todo',
    process_state TEXT NOT NULL DEFAULT '',
    next_action TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(id)
);

CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_updated ON tasks(updated_at DESC);

CREATE TABLE IF NOT EXISTS code_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER,
    task_id INTEGER,
    session_id TEXT NOT NULL DEFAULT '',
    file_path TEXT NOT NULL,
    line_start INTEGER,
    line_end INTEGER,
    change_type TEXT NOT NULL DEFAULT 'modify',
    summary TEXT NOT NULL DEFAULT '',
    snippet TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(id),
    FOREIGN KEY (task_id) REFERENCES tasks(id)
);

CREATE INDEX IF NOT EXISTS idx_code_changes_project ON code_changes(project_id);
CREATE INDEX IF NOT EXISTS idx_code_changes_task ON code_changes(task_id);
CREATE INDEX IF NOT EXISTS idx_code_changes_file ON code_changes(file_path);
CREATE INDEX IF NOT EXISTS idx_code_changes_created ON code_changes(created_at DESC);

-- #284: one row per session, updated after EVERY recorded tool call (not only at the end of a
-- turn), so an interrupted turn still says what was being done and what comes next.
CREATE TABLE IF NOT EXISTS session_state (
    session_id TEXT PRIMARY KEY,
    tool TEXT NOT NULL DEFAULT 'claude',
    project_id INTEGER,
    task_id INTEGER,
    goal TEXT NOT NULL DEFAULT '',
    plan TEXT NOT NULL DEFAULT '[]',
    last_action TEXT NOT NULL DEFAULT '',
    last_result TEXT NOT NULL DEFAULT '',
    files TEXT NOT NULL DEFAULT '[]',
    step_count INTEGER NOT NULL DEFAULT 0,
    finished INTEGER NOT NULL DEFAULT 0,
    ended INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT '',
    recap TEXT NOT NULL DEFAULT '',
    next_action TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_session_state_updated ON session_state(updated_at DESC);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate(conn: sqlite3.Connection) -> None:
    """Apply additive migrations to pre-existing databases."""
    step_cols = _table_columns(conn, "steps")
    if "project_id" not in step_cols:
        conn.execute("ALTER TABLE steps ADD COLUMN project_id INTEGER")
    if "task_id" not in step_cols:
        conn.execute("ALTER TABLE steps ADD COLUMN task_id INTEGER")
    # #284: which tool did the step — "claude" (Claude Code) or "gu".
    if "tool" not in step_cols:
        conn.execute("ALTER TABLE steps ADD COLUMN tool TEXT NOT NULL DEFAULT 'claude'")
    if "tool" not in _table_columns(conn, "code_changes"):
        conn.execute("ALTER TABLE code_changes ADD COLUMN tool TEXT NOT NULL DEFAULT 'claude'")


def connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=5)
    conn.row_factory = sqlite3.Row
    # Claude Code and gu can write at the same moment: WAL lets a reader and a writer overlap,
    # and the timeout waits out a short lock instead of failing the hook.
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError:
        pass
    conn.executescript(SCHEMA_SQL)
    _migrate(conn)
    conn.commit()
    return conn


def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [row_to_dict(row) for row in rows]


def print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=True, indent=2))


def memory_root(db_path: Path) -> Path:
    """Return the `.claude-memory` root given the DB path."""
    parent = db_path.parent
    if parent.name == "index":
        return parent.parent
    return parent


# ---------------------------------------------------------------------------
# Shared core operations (used by BOTH the CLI and the MCP server)
# ---------------------------------------------------------------------------


def resolve_project_id(
    conn: sqlite3.Connection,
    project: str | None,
    create: bool = False,
    now: str | None = None,
) -> int | None:
    """Resolve a project reference (numeric id or name) to a project id.

    If `create` is True and a name is not found, the project is created.
    """
    if project is None or str(project).strip() == "":
        return None

    project = str(project).strip()
    if project.isdigit():
        row = conn.execute(
            "SELECT id FROM projects WHERE id = ?", (int(project),)
        ).fetchone()
        return int(row["id"]) if row else None

    row = conn.execute(
        "SELECT id FROM projects WHERE name = ?", (project,)
    ).fetchone()
    if row:
        return int(row["id"])

    if create:
        now = now or utc_now_iso()
        cursor = conn.execute(
            """
            INSERT INTO projects (name, repo_path, description, status, created_at, updated_at)
            VALUES (?, '', '', 'active', ?, ?)
            """,
            (project, now, now),
        )
        return int(cursor.lastrowid)

    return None


def op_save_project(
    conn: sqlite3.Connection,
    name: str,
    repo_path: str = "",
    description: str = "",
    status: str = "active",
    now: str | None = None,
) -> dict[str, Any]:
    """Insert or update a project (upsert by unique name)."""
    if status not in PROJECT_STATUSES:
        raise ValueError(f"status must be one of: {', '.join(PROJECT_STATUSES)}")
    now = now or utc_now_iso()

    existing = conn.execute(
        "SELECT id FROM projects WHERE name = ?", (name,)
    ).fetchone()

    if existing:
        conn.execute(
            """
            UPDATE projects
            SET repo_path = ?, description = ?, status = ?, updated_at = ?
            WHERE id = ?
            """,
            (repo_path, description, status, now, existing["id"]),
        )
        project_id = int(existing["id"])
        action = "updated"
    else:
        cursor = conn.execute(
            """
            INSERT INTO projects (name, repo_path, description, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (name, repo_path, description, status, now, now),
        )
        project_id = int(cursor.lastrowid)
        action = "created"

    conn.commit()
    return {"status": "ok", "action": action, "project_id": project_id, "name": name}


def op_list_projects(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM projects ORDER BY updated_at DESC LIMIT ?", (limit,)
    ).fetchall()
    return rows_to_dicts(rows)


def op_search_projects(
    conn: sqlite3.Connection, query: str, limit: int = 50
) -> list[dict[str, Any]]:
    like = f"%{query}%"
    rows = conn.execute(
        """
        SELECT * FROM projects
        WHERE name LIKE ? OR repo_path LIKE ? OR description LIKE ?
        ORDER BY updated_at DESC
        LIMIT ?
        """,
        (like, like, like, limit),
    ).fetchall()
    return rows_to_dicts(rows)


def op_save_task(
    conn: sqlite3.Connection,
    project: str,
    title: str,
    description: str = "",
    requirements: str = "",
    status: str = "todo",
    process_state: str = "",
    next_action: str = "",
    now: str | None = None,
) -> dict[str, Any]:
    if status not in TASK_STATUSES:
        raise ValueError(f"status must be one of: {', '.join(TASK_STATUSES)}")
    now = now or utc_now_iso()
    project_id = resolve_project_id(conn, project, create=True, now=now)
    if project_id is None:
        raise ValueError("a project name or id is required")

    cursor = conn.execute(
        """
        INSERT INTO tasks (
            project_id, title, description, requirements,
            status, process_state, next_action, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            project_id,
            title,
            description,
            requirements,
            status,
            process_state,
            next_action,
            now,
            now,
        ),
    )
    conn.commit()
    return {
        "status": "ok",
        "action": "created",
        "task_id": int(cursor.lastrowid),
        "project_id": project_id,
    }


def op_update_task(
    conn: sqlite3.Connection,
    task_id: int,
    title: str | None = None,
    description: str | None = None,
    requirements: str | None = None,
    status: str | None = None,
    process_state: str | None = None,
    next_action: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    if status is not None and status not in TASK_STATUSES:
        raise ValueError(f"status must be one of: {', '.join(TASK_STATUSES)}")
    now = now or utc_now_iso()

    existing = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not existing:
        raise ValueError(f"task id {task_id} not found")

    fields = {
        "title": title,
        "description": description,
        "requirements": requirements,
        "status": status,
        "process_state": process_state,
        "next_action": next_action,
    }
    set_parts: list[str] = []
    params: list[Any] = []
    for column, value in fields.items():
        if value is not None:
            set_parts.append(f"{column} = ?")
            params.append(value)

    set_parts.append("updated_at = ?")
    params.append(now)
    params.append(task_id)

    conn.execute(f"UPDATE tasks SET {', '.join(set_parts)} WHERE id = ?", params)
    conn.commit()
    return {"status": "ok", "action": "updated", "task_id": task_id}


def op_list_tasks(
    conn: sqlite3.Connection,
    project: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    where: list[str] = []
    params: list[Any] = []
    if project is not None and str(project).strip() != "":
        project_id = resolve_project_id(conn, project, create=False)
        where.append("t.project_id = ?")
        params.append(project_id if project_id is not None else -1)
    if status is not None and str(status).strip() != "":
        where.append("t.status = ?")
        params.append(status)
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    params.append(limit)

    rows = conn.execute(
        f"""
        SELECT t.*, p.name AS project_name
        FROM tasks t
        LEFT JOIN projects p ON p.id = t.project_id
        {where_sql}
        ORDER BY t.updated_at DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    return rows_to_dicts(rows)


def op_search_tasks(
    conn: sqlite3.Connection, query: str, limit: int = 50
) -> list[dict[str, Any]]:
    like = f"%{query}%"
    rows = conn.execute(
        """
        SELECT t.*, p.name AS project_name
        FROM tasks t
        LEFT JOIN projects p ON p.id = t.project_id
        WHERE t.title LIKE ?
           OR t.description LIKE ?
           OR t.requirements LIKE ?
           OR t.process_state LIKE ?
           OR t.next_action LIKE ?
        ORDER BY t.updated_at DESC
        LIMIT ?
        """,
        (like, like, like, like, like, limit),
    ).fetchall()
    return rows_to_dicts(rows)


def op_get_task(conn: sqlite3.Connection, task_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT t.*, p.name AS project_name
        FROM tasks t
        LEFT JOIN projects p ON p.id = t.project_id
        WHERE t.id = ?
        """,
        (task_id,),
    ).fetchone()
    return row_to_dict(row) if row else None


def op_find_requirements(
    conn: sqlite3.Connection, query: str, limit: int = 50
) -> dict[str, Any]:
    """Find requirements relevant to a query from tasks and projects.

    This is the memory-first lookup the skill must run before scanning a repo.
    """
    like = f"%{query}%"
    task_rows = conn.execute(
        """
        SELECT t.id, t.title, t.requirements, t.description, t.status,
               t.process_state, t.next_action, p.name AS project_name
        FROM tasks t
        LEFT JOIN projects p ON p.id = t.project_id
        WHERE t.requirements LIKE ?
           OR t.title LIKE ?
           OR t.description LIKE ?
        ORDER BY t.updated_at DESC
        LIMIT ?
        """,
        (like, like, like, limit),
    ).fetchall()
    project_rows = conn.execute(
        """
        SELECT id, name, description, repo_path, status
        FROM projects
        WHERE description LIKE ? OR name LIKE ?
        ORDER BY updated_at DESC
        LIMIT ?
        """,
        (like, like, limit),
    ).fetchall()
    return {
        "tasks": rows_to_dicts(task_rows),
        "projects": rows_to_dicts(project_rows),
    }


def append_code_change_md(db_path: Path, change: dict[str, Any]) -> str:
    """Append a code-change record to a dated markdown backup file (SQLite is source of truth)."""
    root = memory_root(db_path)
    cc_dir = root / "code-changes"
    cc_dir.mkdir(parents=True, exist_ok=True)
    date = str(change.get("created_at", utc_now_iso()))[:10]
    md_path = cc_dir / f"{date}.md"

    line_range = ""
    if change.get("line_start") is not None:
        line_range = str(change["line_start"])
        if change.get("line_end") is not None:
            line_range += f"-{change['line_end']}"

    block = (
        f"\n## {change.get('created_at')} - {change.get('change_type', 'modify')}\n"
        f"- File: {change.get('file_path', '')}"
        + (f":{line_range}" if line_range else "")
        + "\n"
        f"- Project: {change.get('project_name', change.get('project_id', 'none'))}\n"
        f"- Task: {change.get('task_id', 'none')}\n"
        f"- Session: {change.get('session_id', '')}\n"
        f"- Summary: {change.get('summary', '')}\n"
    )
    snippet = change.get("snippet", "")
    if snippet:
        block += f"\n```\n{snippet}\n```\n"

    if not md_path.exists():
        md_path.write_text(f"# Code Changes {date}\n", encoding="utf-8")
    with md_path.open("a", encoding="utf-8") as handle:
        handle.write(block)

    return str(md_path)


def op_save_code_change(
    conn: sqlite3.Connection,
    db_path: Path,
    file_path: str,
    project: str | None = None,
    task_id: int | None = None,
    line_start: int | None = None,
    line_end: int | None = None,
    change_type: str = "modify",
    summary: str = "",
    snippet: str = "",
    session_id: str = "",
    now: str | None = None,
    tool: str = "claude",
) -> dict[str, Any]:
    if change_type not in CHANGE_TYPES:
        raise ValueError(f"change_type must be one of: {', '.join(CHANGE_TYPES)}")
    now = now or utc_now_iso()
    cwd = memory_root(db_path).parent
    project_id, _resolved_name = op_resolve_project_for_cwd(
        conn, cwd, name_hint=project, create=True, now=now
    )

    if task_id is None and project_id is not None:
        task_id = op_pick_task_for_project(conn, project_id)

    cursor = conn.execute(
        """
        INSERT INTO code_changes (
            project_id, task_id, session_id, file_path,
            line_start, line_end, change_type, summary, snippet, created_at, tool
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            project_id,
            task_id,
            session_id,
            file_path,
            line_start,
            line_end,
            change_type,
            summary,
            snippet,
            now,
            tool,
        ),
    )
    conn.commit()
    change_id = int(cursor.lastrowid)

    project_name = None
    if project_id is not None:
        prow = conn.execute(
            "SELECT name FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        project_name = prow["name"] if prow else None

    md_path = append_code_change_md(
        db_path,
        {
            "created_at": now,
            "change_type": change_type,
            "file_path": file_path,
            "line_start": line_start,
            "line_end": line_end,
            "project_id": project_id,
            "project_name": project_name,
            "task_id": task_id,
            "session_id": session_id,
            "summary": summary,
            "snippet": snippet,
        },
    )

    return {
        "status": "ok",
        "action": "created",
        "change_id": change_id,
        "project_id": project_id,
        "task_id": task_id,
        "markdown_backup": md_path,
    }


def op_recent_code_changes(
    conn: sqlite3.Connection,
    limit: int = 20,
    project: str | None = None,
    task_id: int | None = None,
) -> list[dict[str, Any]]:
    where: list[str] = []
    params: list[Any] = []
    if project is not None and str(project).strip() != "":
        project_id = resolve_project_id(conn, project, create=False)
        where.append("c.project_id = ?")
        params.append(project_id if project_id is not None else -1)
    if task_id is not None:
        where.append("c.task_id = ?")
        params.append(task_id)
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    params.append(limit)

    rows = conn.execute(
        f"""
        SELECT c.*, p.name AS project_name
        FROM code_changes c
        LEFT JOIN projects p ON p.id = c.project_id
        {where_sql}
        ORDER BY c.created_at DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    return rows_to_dicts(rows)


def op_search_code_changes(
    conn: sqlite3.Connection, query: str, limit: int = 20
) -> list[dict[str, Any]]:
    like = f"%{query}%"
    rows = conn.execute(
        """
        SELECT c.*, p.name AS project_name
        FROM code_changes c
        LEFT JOIN projects p ON p.id = c.project_id
        WHERE c.file_path LIKE ?
           OR c.summary LIKE ?
           OR c.snippet LIKE ?
        ORDER BY c.created_at DESC
        LIMIT ?
        """,
        (like, like, like, limit),
    ).fetchall()
    return rows_to_dicts(rows)


TASK_ID_RE = re.compile(
    r"\b(?:task|resume|continue|load|mark)\s*#?\s*(\d+)\b",
    re.IGNORECASE,
)


def parse_task_id_from_text(text: str) -> int | None:
    match = TASK_ID_RE.search(text)
    if match:
        return int(match.group(1))
    return None


def op_resolve_project_for_cwd(
    conn: sqlite3.Connection,
    cwd: Path,
    name_hint: str | None = None,
    create: bool = True,
    now: str | None = None,
) -> tuple[int | None, str]:
    """Resolve the working project for a repo directory.

    Folder names and registered project names often differ (e.g. cwd
    ``claude1-test1`` vs project ``test1``). Prefer ``repo_path``, then the
  project that actually has tasks, then name hints.
    """
    now = now or utc_now_iso()
    cwd_str = str(cwd.resolve())

    def bind_repo_path(project_id: int) -> None:
        conn.execute(
            """
            UPDATE projects
            SET repo_path = ?, updated_at = ?
            WHERE id = ? AND (repo_path = '' OR repo_path IS NULL)
            """,
            (cwd_str, now, project_id),
        )
        conn.commit()

    row = conn.execute(
        """
        SELECT p.id, p.name
        FROM projects p
        JOIN tasks t ON t.project_id = p.id
        WHERE p.repo_path = ?
        ORDER BY t.updated_at DESC
        LIMIT 1
        """,
        (cwd_str,),
    ).fetchone()
    if row:
        return int(row["id"]), str(row["name"])

    row = conn.execute(
        "SELECT id, name FROM projects WHERE repo_path = ? ORDER BY updated_at DESC LIMIT 1",
        (cwd_str,),
    ).fetchone()
    if row:
        return int(row["id"]), str(row["name"])

    row = conn.execute(
        """
        SELECT p.id, p.name
        FROM projects p
        JOIN tasks t ON t.project_id = p.id
        WHERE p.name = ?
        ORDER BY t.updated_at DESC
        LIMIT 1
        """,
        (cwd.name,),
    ).fetchone()
    if row:
        bind_repo_path(int(row["id"]))
        return int(row["id"]), str(row["name"])

    row = conn.execute(
        """
        SELECT p.id, p.name
        FROM tasks t
        JOIN projects p ON p.id = t.project_id
        ORDER BY t.updated_at DESC
        LIMIT 1
        """
    ).fetchone()
    if row:
        bind_repo_path(int(row["id"]))
        return int(row["id"]), str(row["name"])

    for name in (name_hint, cwd.name):
        if name and str(name).strip():
            pid = resolve_project_id(conn, str(name).strip(), create=False)
            if pid is not None:
                bind_repo_path(pid)
                prow = conn.execute(
                    "SELECT name FROM projects WHERE id = ?", (pid,)
                ).fetchone()
                return pid, str(prow["name"]) if prow else str(name)

    if create:
        name = (name_hint or cwd.name).strip() or "unknown"
        result = op_save_project(conn, name=name, repo_path=cwd_str)
        return int(result["project_id"]), name

    return None, cwd.name


def _ts(value: Any) -> datetime:
    """A stored time, whichever way it was written ("…T…+00:00" by the hooks, "… …" by SQLite's
    datetime('now')): compared as strings the two sort wrong within a day."""
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _trusted_ts(value: Any) -> datetime:
    """A time more than 5 minutes ahead of the clock was typed, not measured (10-27: #442 was
    "updated" 53 min in the future and outranked the task being worked on) — it counts as oldest."""
    dt = _ts(value)
    if (dt - datetime.now(timezone.utc)).total_seconds() > 300:
        return datetime.min.replace(tzinfo=timezone.utc)
    return dt


def op_pick_task_for_project(
    conn: sqlite3.Connection, project_id: int
) -> int | None:
    """Pick the best task id to attach edits to for a project."""
    row = conn.execute(
        """
        SELECT id FROM tasks
        WHERE project_id = ? AND status = 'in_progress'
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        (project_id,),
    ).fetchone()
    if row:
        return int(row["id"])

    row = conn.execute(
        """
        SELECT id FROM tasks
        WHERE project_id = ? AND status IN ('todo', 'in_progress', 'blocked')
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        (project_id,),
    ).fetchone()
    if row:
        return int(row["id"])

    row = conn.execute(
        """
        SELECT id FROM tasks
        WHERE project_id = ?
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        (project_id,),
    ).fetchone()
    return int(row["id"]) if row else None


def op_backfill_code_change_task_ids(
    conn: sqlite3.Connection, db_path: Path
) -> int:
    """Fill NULL task_id on code_changes using project/task resolution for this repo."""
    cwd = memory_root(db_path).parent
    default_project_id, _ = op_resolve_project_for_cwd(conn, cwd, create=False)
    default_task_id = (
        op_pick_task_for_project(conn, default_project_id)
        if default_project_id is not None
        else None
    )

    rows = conn.execute(
        """
        SELECT id, project_id
        FROM code_changes
        WHERE task_id IS NULL
        """
    ).fetchall()
    updated = 0
    for row in rows:
        task_id = None
        if row["project_id"] is not None:
            task_id = op_pick_task_for_project(conn, int(row["project_id"]))
        if task_id is None:
            task_id = default_task_id
        if task_id is None:
            continue
        conn.execute(
            "UPDATE code_changes SET task_id = ? WHERE id = ?",
            (task_id, int(row["id"])),
        )
        updated += 1
    conn.commit()
    return updated


NEW_TASK_REQUEST = re.compile(r"(?i)\b(?:create|make|open|start|add)\s+(?:a\s+)?(?:new\s+)?(?:local\s+)?task\b")


def op_resolve_current_task_id(
    conn: sqlite3.Connection,
    project: str | None = None,
    project_id: int | None = None,
    cwd: Path | None = None,
    prompt: str = "",
    session_task_id: int | None = None,
) -> int | None:
    """Pick the active task id for hook/MCP auto-association."""
    if cwd is not None and project_id is None:
        project_id, project = op_resolve_project_for_cwd(
            conn, cwd, name_hint=project, create=False
        )

    # #284: a task named in the request wins over the one the session picked earlier — the old
    # order kept a whole session on its first task (10-27: work for #446 was filed under #438).
    named = op_task_from_text(conn, prompt, project_id)
    if named is not None:
        return named
    # "create a task and work on …" is NEW work. Filing it under whichever task happened to be open makes
    # "where were we" name the wrong task, so there is no task until the agent saves its own.
    if NEW_TASK_REQUEST.search(prompt or ""):
        return None

    if session_task_id is not None:
        row = conn.execute(
            "SELECT id, project_id, status, updated_at FROM tasks WHERE id = ?",
            (session_task_id,),
        ).fetchone()
        if (
            row
            and row["status"] not in ("done", "cancelled")
            and (project_id is None or int(row["project_id"]) == project_id)
        ):
            # #285: a task whose progress was written after the session's own was is the one being
            # worked on now (10-27: a session stuck to #442 while all its updates went to #449).
            # Sorted in Python: the two stored time formats do not sort right as text.
            live = conn.execute(
                "SELECT id, updated_at FROM tasks WHERE project_id = ? AND status = 'in_progress'",
                (int(row["project_id"]),),
            ).fetchall()
            newest = max(live, key=lambda r: _trusted_ts(r["updated_at"]), default=None)
            if newest is not None and _trusted_ts(newest["updated_at"]) > _trusted_ts(row["updated_at"]):
                return int(newest["id"])
            return int(row["id"])

    if project_id is not None:
        return op_pick_task_for_project(conn, project_id)

    if project:
        pid = resolve_project_id(conn, project, create=False)
        if pid is not None:
            return op_pick_task_for_project(conn, pid)

    return None


# ---- #284: project root, secrets, task references, session state, plan ------------------------

def find_project_root(cwd: Path, env: dict[str, str] | None = None) -> Path:
    """The folder whose .claude-memory holds this project's memory.

    Not the shell's current folder: Claude's shell moves with `cd`, and filing records under
    wherever it happens to be split one session over six databases (10-27). Claude Code passes
    CLAUDE_PROJECT_DIR to hooks and gu passes GU_PROJECT_DIR; without either, the git root,
    else the folder itself.
    """
    env = os.environ if env is None else env
    for key in ("CLAUDE_PROJECT_DIR", "GU_PROJECT_DIR"):
        value = (env.get(key) or "").strip()
        if value and Path(value).is_dir():
            return Path(value).resolve()
    here = cwd.resolve()
    for folder in (here, *here.parents):
        if (folder / ".git").exists():
            return folder
    return here


SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bgu1\.[A-Za-z0-9_-]{40,}\.[A-Za-z0-9_-]{40,}"),
    re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{24,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\bwk_[A-Za-z0-9]{16,}"),
    re.compile(r"(?<=://)[^\s/:@'\"]+:[^\s@'\"]+(?=@)"),  # user:password@ in a URL
    re.compile(r"(?i)\b([A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD)[A-Z0-9_]*)\s*[=:]\s*(['\"]?)[^\s'\"]{6,}\2"),
]


def mask_secrets(text: str) -> str:
    """Text with anything shaped like a secret replaced by «secret». Memory is local, but it is
    shown back to models and copied between machines, so a key never goes in."""
    out = str(text or "")
    for pat in SECRET_PATTERNS:
        if pat.groups:
            out = pat.sub(lambda m: f"{m.group(1)}=«secret»", out)
        else:
            out = pat.sub("«secret»", out)
    return out


TASK_REF_RE = re.compile(r"\btask\s*#?\s*(\d+)\b", re.IGNORECASE)
GH_REF_RE = re.compile(r"(?:\b(?:gh|issue)\s*#?\s*|github\.com/[^\s/]+/[^\s/]+/issues/)(\d+)\b", re.IGNORECASE)
BARE_REF_RE = re.compile(r"(?<![\w/&])#(\d{1,6})\b")


def op_task_from_text(conn: sqlite3.Connection, text: str, project_id: int | None) -> int | None:
    """A task the text names → its id, else None.

    "task #446" is a local task id. "GH #282", "issue 282" or a GitHub issue link is matched to
    the task whose title carries "GH #282" (how tasks are titled). A bare "#282" tries the GitHub
    form first, then the id. Tasks of another project are ignored.
    """
    text = str(text or "")
    if not text:
        return None

    def by_id(n: int) -> int | None:
        row = conn.execute("SELECT id, project_id FROM tasks WHERE id = ?", (n,)).fetchone()
        if row and (project_id is None or int(row["project_id"]) == project_id):
            return int(row["id"])
        return None

    def by_gh(n: int) -> int | None:
        rows = conn.execute(
            "SELECT id, project_id, title FROM tasks WHERE title LIKE ? OR title LIKE ? ORDER BY updated_at DESC",
            (f"%GH #{n}%", f"%GH {n}%"),
        ).fetchall()
        for row in rows:
            # "GH #28" must not match a title that says "GH #282".
            if not re.search(rf"GH #?{n}(?!\d)", row["title"]):
                continue
            if project_id is None or int(row["project_id"]) == project_id:
                return int(row["id"])
        return None

    m = TASK_REF_RE.search(text)
    if m and (hit := by_id(int(m.group(1)))) is not None:
        return hit
    m = GH_REF_RE.search(text)
    if m and (hit := by_gh(int(m.group(1)))) is not None:
        return hit
    m = BARE_REF_RE.search(text)
    if m:
        n = int(m.group(1))
        return by_gh(n) if by_gh(n) is not None else by_id(n)
    return None


PLAN_STATUSES = ("pending", "in_progress", "completed")


def normalize_plan(todos: Any) -> list[dict[str, str]]:
    """Claude's to-do list (TodoWrite's `todos`) → [{text, status}] with known statuses only."""
    out: list[dict[str, str]] = []
    for item in todos if isinstance(todos, list) else []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("content") or item.get("text") or item.get("subject") or "").strip()
        if not text:
            continue
        status = str(item.get("status") or "pending").strip().lower()
        if status in ("done", "complete"):
            status = "completed"
        if status not in PLAN_STATUSES:
            status = "pending"
        step = {"text": mask_secrets(text)[:200], "status": status}
        if item.get("id") not in (None, ""):
            step["id"] = str(item["id"])  # TaskCreate/TaskUpdate address steps by id
        out.append(step)
    return out[:30]


def plan_progress(plan: list[dict[str, str]]) -> tuple[str, str]:
    """→ (process_state, next_action) from a plan. ("3/5 done · now: wire the page", "wire the page")."""
    if not plan:
        return "", ""
    done = sum(1 for p in plan if p["status"] == "completed")
    current = next((p["text"] for p in plan if p["status"] == "in_progress"), "")
    upcoming = next((p["text"] for p in plan if p["status"] == "pending"), "")
    nxt = current or upcoming
    state = f"{done}/{len(plan)} done"
    if current:
        state += f" · now: {current}"
    elif upcoming:
        state += f" · next: {upcoming}"
    else:
        state += " · all steps done"
    return state[:300], nxt[:200]


def op_session_get(conn: sqlite3.Connection, session_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM session_state WHERE session_id = ?", (session_id,)).fetchone()
    if not row:
        return None
    out = row_to_dict(row)
    for key in ("plan", "files"):
        try:
            out[key] = json.loads(out.get(key) or "[]")
        except (TypeError, ValueError):
            out[key] = []
    return out


def op_session_update(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    add_file: str | None = None,
    count_step: bool = False,
    now: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Create or change this session's live state. `plan` / `files` are lists; `add_file` appends
    one file (deduplicated, newest last, at most 40); `count_step` adds one to step_count."""
    now = now or utc_now_iso()
    cur = op_session_get(conn, session_id)
    if cur is None:
        conn.execute(
            "INSERT INTO session_state (session_id, started_at, updated_at) VALUES (?, ?, ?)",
            (session_id, now, now),
        )
        cur = op_session_get(conn, session_id) or {}
    files = list(cur.get("files") or [])
    if add_file:
        if add_file in files:
            files.remove(add_file)
        files.append(add_file)
        fields["files"] = files[-40:]
    if count_step:
        fields["step_count"] = int(cur.get("step_count") or 0) + 1
    allowed = {
        "tool", "project_id", "task_id", "goal", "plan", "last_action", "last_result", "files",
        "step_count", "finished", "ended", "outcome", "recap", "next_action",
    }
    sets, values = ["updated_at = ?"], [now]
    for key, value in fields.items():
        if key not in allowed:
            raise ValueError(f"unknown session_state field: {key}")
        if key in ("plan", "files"):
            value = json.dumps(value, ensure_ascii=False)
        sets.append(f"{key} = ?")
        values.append(value)
    values.append(session_id)
    conn.execute(f"UPDATE session_state SET {', '.join(sets)} WHERE session_id = ?", values)
    conn.commit()
    return op_session_get(conn, session_id) or {}


def op_set_task_progress(conn: sqlite3.Connection, task_id: int | None, process_state: str, next_action: str, now: str | None = None) -> None:
    """Write a task's progress from its plan, so process_state is never left empty."""
    if task_id is None or not process_state:
        return
    conn.execute(
        "UPDATE tasks SET process_state = ?, next_action = ?, updated_at = ? WHERE id = ?",
        (process_state, next_action, now or utc_now_iso(), task_id),
    )
    conn.commit()


# ---- #284: merge the per-folder databases an older hook created --------------------------------

FRAGMENT_SKIP = {"node_modules", ".git", ".venv", "venv", "dist", "build", "__pycache__"}


def find_fragments(root: Path) -> list[Path]:
    """steps.db files under `root` other than root's own: memory filed under a subfolder."""
    out: list[Path] = []
    own = (root / ".claude-memory" / "index" / "steps.db").resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in FRAGMENT_SKIP]
        if Path(dirpath).name == "index" and Path(dirpath).parent.name == ".claude-memory" and "steps.db" in filenames:
            p = (Path(dirpath) / "steps.db").resolve()
            if p != own:
                out.append(p)
    return sorted(out)


def op_merge_fragment(conn: sqlite3.Connection, root: Path, fragment: Path, dry_run: bool = False) -> dict[str, Any]:
    """Copy one subfolder database into the root one. File paths get the subfolder in front, so
    `src/App.css` recorded from web-v2 becomes `web-v2/src/App.css`. Tasks and projects are
    matched by title/name, else copied with new ids. The fragment is renamed to
    steps.db.merged-<date>, never deleted."""
    sub = fragment.parent.parent.parent.resolve().relative_to(root.resolve()).as_posix()
    src = sqlite3.connect(fragment)
    src.row_factory = sqlite3.Row
    counts = {"subfolder": sub, "projects": 0, "tasks": 0, "steps": 0, "code_changes": 0}
    try:
        src.executescript(SCHEMA_SQL)
        _migrate(src)
        root_project_id, _ = op_resolve_project_for_cwd(conn, root, create=not dry_run)
        project_map: dict[int, int | None] = {}
        for row in src.execute("SELECT * FROM projects").fetchall():
            hit = conn.execute("SELECT id FROM projects WHERE name = ?", (row["name"],)).fetchone()
            # A project named after the subfolder is the root project seen from too deep.
            if hit is None and row["name"] == fragment.parent.parent.parent.name:
                project_map[int(row["id"])] = root_project_id
                continue
            if hit is None:
                counts["projects"] += 1
                if not dry_run:
                    cur = conn.execute(
                        "INSERT INTO projects (name, repo_path, description, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (row["name"], row["repo_path"], row["description"], row["status"], row["created_at"], row["updated_at"]),
                    )
                    project_map[int(row["id"])] = int(cur.lastrowid)
            else:
                project_map[int(row["id"])] = int(hit["id"])
        task_map: dict[int, int] = {}
        for row in src.execute("SELECT * FROM tasks").fetchall():
            pid = project_map.get(int(row["project_id"]), root_project_id) or root_project_id
            hit = conn.execute("SELECT id FROM tasks WHERE title = ? AND project_id = ?", (row["title"], pid)).fetchone()
            if hit:
                task_map[int(row["id"])] = int(hit["id"])
                continue
            counts["tasks"] += 1
            if not dry_run:
                cur = conn.execute(
                    """INSERT INTO tasks (project_id, title, description, requirements, status, process_state, next_action, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (pid, row["title"], row["description"], row["requirements"], row["status"], row["process_state"], row["next_action"], row["created_at"], row["updated_at"]),
                )
                task_map[int(row["id"])] = int(cur.lastrowid)
        prefix = lambda path: path if (not path or path.startswith("/") or path.startswith(sub + "/")) else f"{sub}/{path}"  # noqa: E731
        for row in src.execute("SELECT * FROM steps").fetchall():
            counts["steps"] += 1
            if dry_run:
                continue
            conn.execute(
                """INSERT INTO steps (session_id, step_number, user_goal, action_type, query_or_command, files_or_symbols,
                   line_hint, result_summary, confidence, next_hint, created_at, project_id, task_id, tool)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (row["session_id"], row["step_number"], row["user_goal"], row["action_type"], row["query_or_command"],
                 # only a Read names a file; a Grep/Glob pattern is left as it was
                 prefix(row["files_or_symbols"]) if str(row["query_or_command"]).startswith("Read:") else row["files_or_symbols"],
                 row["line_hint"], row["result_summary"], row["confidence"], row["next_hint"], row["created_at"],
                 project_map.get(row["project_id"], root_project_id) if row["project_id"] is not None else root_project_id,
                 task_map.get(row["task_id"]) if row["task_id"] is not None else None, row["tool"]),
            )
        for row in src.execute("SELECT * FROM code_changes").fetchall():
            counts["code_changes"] += 1
            if dry_run:
                continue
            conn.execute(
                """INSERT INTO code_changes (project_id, task_id, session_id, file_path, line_start, line_end, change_type,
                   summary, snippet, created_at, tool) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (project_map.get(row["project_id"], root_project_id) if row["project_id"] is not None else root_project_id,
                 task_map.get(row["task_id"]) if row["task_id"] is not None else None, row["session_id"], prefix(row["file_path"]),
                 row["line_start"], row["line_end"], row["change_type"], row["summary"], row["snippet"], row["created_at"], row["tool"]),
            )
        if not dry_run:
            conn.commit()
    finally:
        src.close()
    if not dry_run:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        for suffix in ("", "-wal", "-shm"):
            part = Path(str(fragment) + suffix)
            if part.exists():
                part.rename(Path(str(fragment) + suffix + f".merged-{stamp}"))
    return counts



# ---- #285: resume ------------------------------------------------------------------------------

TOOL_LABEL = {"claude": "Claude Code", "gu": "gu"}
PLAN_MARK = {"completed": "✓", "in_progress": "→", "pending": "○"}


def _plan_open(plan: list[dict[str, str]]) -> bool:
    return any(p.get("status") != "completed" for p in plan)


def op_resume_state(
    conn: sqlite3.Connection,
    exclude_session: str | None = None,
    session_id: str | None = None,
    max_age_days: int = 14,
) -> dict[str, Any] | None:
    """The work to pick up → the latest session (not `exclude_session`) that never finished its
    last turn, or whose plan still has open steps — whichever tool wrote it. `session_id` asks
    for one session. None when there is nothing to resume."""
    if session_id:
        rows = conn.execute("SELECT session_id FROM session_state WHERE session_id = ?", (session_id,)).fetchall()
    else:
        rows = conn.execute(
            """SELECT session_id FROM session_state
               WHERE (goal != '' OR plan != '[]') AND session_id != ? AND updated_at >= datetime('now', ?)
               ORDER BY updated_at DESC, rowid DESC LIMIT 25""",
            (exclude_session or "", f"-{int(max_age_days)} days"),
        ).fetchall()
    for row in rows:
        st = op_session_get(conn, row["session_id"])
        if not st:
            continue
        # Offered only with evidence of unfinished work: plan steps left, or an end without a
        # finish (SessionEnd after no Stop). A plan-less session that simply went quiet was most
        # likely replaced (a compacted conversation, a closed window) — 10-27.
        if not session_id and not _plan_open(st.get("plan") or []) and not (st.get("ended") and not st.get("finished")):
            continue
        if not session_id and str(st.get("outcome") or "").startswith("continued in "):
            continue
        task = op_get_task(conn, int(st["task_id"])) if st.get("task_id") is not None else None
        if task and task.get("status") in ("done", "cancelled") and not session_id:
            continue
        cmds = conn.execute(
            """SELECT query_or_command, result_summary FROM steps
               WHERE session_id = ? AND action_type = 'command' ORDER BY id DESC LIMIT 5""",
            (st["session_id"],),
        ).fetchall()
        st["commands"] = [{"command": r["query_or_command"].removeprefix("Bash: "), "result": r["result_summary"]} for r in reversed(cmds)]
        st["task"] = {k: task.get(k) for k in ("id", "title", "status", "process_state", "next_action")} if task else None
        st["interrupted"] = not st.get("finished")
        return st
    return None


def _task_project(conn: sqlite3.Connection, task_id: int | None) -> int | None:
    row = conn.execute("SELECT project_id FROM tasks WHERE id = ?", (task_id,)).fetchone() if task_id is not None else None
    return int(row["project_id"]) if row else None


def op_save_progress(
    conn: sqlite3.Connection,
    plan: Any,
    next_action: str = "",
    task_id: int | None = None,
    session_id: str | None = None,
    tool: str = "gu",
) -> dict[str, Any]:
    """#286: the plan of a tool without a to-do list (gu), saved the way Claude's TodoWrite is.
    The session is `session_id`, else the one whose hooks fired last in this project (the turn
    being worked on), else a new one."""
    items = normalize_plan(plan)
    if not items:
        raise ValueError("plan: give at least one {text, status} step (status: pending, in_progress, completed)")
    if not session_id:
        row = conn.execute(
            "SELECT session_id FROM session_state WHERE updated_at >= datetime('now', '-6 hours') ORDER BY updated_at DESC, goal != '' DESC LIMIT 1"
        ).fetchone()
        session_id = row["session_id"] if row else f"progress-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}"
    before = op_session_get(conn, session_id) or {}
    if task_id is None and before.get("task_id") is not None:
        task_id = int(before["task_id"])
    state, nxt = plan_progress(items)
    nxt = mask_secrets(next_action.strip())[:300] or nxt
    op_session_update(
        conn, session_id, tool=before.get("tool") or tool, task_id=task_id, plan=items, next_action=nxt,
        count_step=True, finished=0, last_action=f"plan: {state}",
    )
    op_set_task_progress(conn, task_id, state, nxt)
    marks = {"completed": "✓", "in_progress": "→", "pending": "○"}
    n = conn.execute("SELECT COALESCE(MAX(step_number), 0) + 1 FROM steps WHERE session_id = ?", (session_id,)).fetchone()[0]
    conn.execute(
        """INSERT INTO steps (session_id, step_number, user_goal, action_type, query_or_command, files_or_symbols,
           line_hint, result_summary, confidence, next_hint, created_at, project_id, task_id, tool)
           VALUES (?, ?, 'plan', 'plan', ?, '', '', ?, 'medium', ?, ?, ?, ?, ?)""",
        (session_id, n, state, " | ".join(f"{marks[p['status']]} {p['text']}" for p in items)[:2000], nxt or "continue", utc_now_iso(),
         before.get("project_id") or _task_project(conn, task_id), task_id, before.get("tool") or tool),
    )
    conn.commit()
    return {"session_id": session_id, "task_id": task_id, "progress": state, "next_action": nxt, "plan": items}


def _local_time(iso: str) -> str:
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone()
        today = datetime.now().astimezone().date()
        return local.strftime("%H:%M") if local.date() == today else local.strftime("%d %b %H:%M")
    except (TypeError, ValueError):
        return str(iso)


def format_resume_block(st: dict[str, Any], max_chars: int = 2400) -> str:
    """The short "where we were" block shown at the start of a session."""
    task = st.get("task") or {}
    who = TOOL_LABEL.get(st.get("tool") or "", st.get("tool") or "?")
    # ended without finishing = cut off; neither = still running, or closed without a word.
    how = "stopped" if st.get("finished") else "interrupted" if st.get("ended") else "unfinished"
    head = f"## Resume — task #{task['id']}" if task.get("id") else "## Resume"
    lines = [f"{head} ({who}, {how} {_local_time(st.get('updated_at', ''))})"]
    if task.get("title"):
        lines.append(f"Task: {task['title'][:140]}")
    if st.get("goal"):
        # 10-27: cut at 300, a resumed Claude had to guess what step 4 meant.
        lines.append(f"Goal: {st['goal'][:900]}")
    plan = st.get("plan") or []
    if plan:
        at = next((i for i, p in enumerate(plan) if p.get("status") != "completed"), None)
        where_at = f" (step {at + 1} of {len(plan)})" if at is not None else " (all done)"
        lines.append(f"Plan{where_at}: " + "  ".join(f"{PLAN_MARK.get(p['status'], '○')} {p['text'][:60]}" for p in plan))
    if st.get("commands"):
        last = st["commands"][-1]
        cmd = last["command"].strip().splitlines()[0] if last["command"].strip() else ""
        cmd = re.sub(r"^\s*cd\s+(?:\"[^\"]*\"|'[^']*'|\S+)\s*(?:;|&&)\s*", "", cmd)
        lines.append(f"Last command: {cmd[:120]} → {last['result'][:120]}")
    if st.get("files"):
        lines.append("Files: " + ", ".join(st["files"][-6:]))
    nxt = st.get("next_action") or plan_progress(plan)[1]
    if nxt:
        lines.append(f"Next: {nxt[:200]}")
    lines.append("If the user wants to continue this, carry on from Next / the first open plan step; say so in one line.")
    text = "\n".join(lines)
    return text if len(text) <= max_chars else text[: max_chars - 1] + "…"


def cmd_resume(args: argparse.Namespace) -> None:
    root = find_project_root(Path.cwd())
    db_path = Path(args.db) if args.db else root / ".claude-memory" / "index" / "steps.db"
    with connect_db(db_path) as conn:
        st = op_resume_state(conn, session_id=args.session or None)
    if args.json:
        print_json({"status": "ok", "command": "resume", "db_path": str(db_path), "resume": st, "block": format_resume_block(st) if st else ""})
    else:
        print(format_resume_block(st, max_chars=6000) if st else "Nothing to resume: every recent session finished its plan.")



# ---- GH #595: the task the NEXT message is recorded under, shown in gu's bar; /task switches it ----

HOOK_STATE_FILE = ".hook_state.json"


def _hook_state_path(root: Path) -> Path:
    return root / ".claude-memory" / HOOK_STATE_FILE


def _read_hook_state(root: Path) -> dict[str, Any]:
    try:
        return json.loads(_hook_state_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def op_current_task(root: Path, session_id: str = "") -> dict[str, Any] | None:
    """What a message with no task named in it would be recorded under, for this session.
    None when the project has no memory yet (nothing is created to answer)."""
    db_path = root / ".claude-memory" / "index" / "steps.db"
    if not db_path.is_file():
        return None
    st = _read_hook_state(root)
    raw = st.get(f"task_{session_id}") if session_id else None
    session_task_id = int(raw) if raw is not None else None
    with connect_db(db_path) as conn:
        project_id, project = op_resolve_project_for_cwd(conn, root, create=False)
        task_id = op_resolve_current_task_id(conn, project=project, project_id=project_id, cwd=root,
                                             session_task_id=session_task_id)
        task = op_get_task(conn, task_id) if task_id is not None else None
        open_tasks = []
        if project_id is not None:
            open_tasks = [dict(r) for r in conn.execute(
                "SELECT id, title, status, updated_at FROM tasks WHERE project_id = ? AND status IN ('todo','in_progress','blocked') "
                "ORDER BY updated_at DESC LIMIT 30", (project_id,)).fetchall()]
    return {
        "project": project,
        "task": ({"id": task["id"], "title": task.get("title", ""), "status": task.get("status", "")} if task else None),
        # why: so the bar can say "this session's" vs "the project's newest" — the second is the one that misfiles
        "chosen": bool(session_task_id is not None and task and int(task["id"]) == session_task_id),
        "open": open_tasks,
    }


def op_set_session_task(root: Path, session_id: str, task_id: int) -> dict[str, Any]:
    """Record `task_id` as this session's task — the hook files the next steps under it — and mark it
    as the one being worked on now (so the newest-in-progress rule (#285) does not move it away)."""
    db_path = root / ".claude-memory" / "index" / "steps.db"
    with connect_db(db_path) as conn:
        task = op_get_task(conn, task_id)
        if not task:
            raise SystemExit(f"no task #{task_id} in this project's memory")
        conn.execute("UPDATE tasks SET updated_at = ?, status = CASE WHEN status = 'todo' THEN 'in_progress' ELSE status END WHERE id = ?",
                     (utc_now_iso(), task_id))
        conn.commit()
    st = _read_hook_state(root)
    st[f"task_{session_id}"] = int(task_id)
    path = _hook_state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(st, ensure_ascii=True, indent=2), encoding="utf-8")
    return {"id": task["id"], "title": task.get("title", "")}


def cmd_current_task(args: argparse.Namespace) -> None:
    root = find_project_root(Path(args.cwd or Path.cwd()))
    print_json({"status": "ok", "command": "current-task", "root": str(root), "current": op_current_task(root, args.session)})


def cmd_set_task(args: argparse.Namespace) -> None:
    root = find_project_root(Path(args.cwd or Path.cwd()))
    print_json({"status": "ok", "command": "set-task", "task": op_set_session_task(root, args.session, int(args.task))})


def write_checkpoint_backup_md(db_path: Path, checkpoint: dict[str, Any]) -> str:
    """Write human-readable checkpoint backup (SQLite remains source of truth)."""
    root = memory_root(db_path)
    path = root / "index" / "latest-checkpoint.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    recap_points = checkpoint.get("recap_points") or []
    recap_md = "\n".join(f"  - {p}" for p in recap_points) or "  - (none captured)"
    files = checkpoint.get("files") or []
    files_md = ", ".join(files) if files else "none"
    task_id = checkpoint.get("task_id")
    task_line = f"- Task ID: {task_id}\n" if task_id is not None else ""
    path.write_text(
        "# Latest Checkpoint (backup)\n\n"
        f"- Session ID: {checkpoint.get('session_id', '')}\n"
        f"{task_line}"
        f"- Outcome: {checkpoint.get('outcome', 'partial')}\n"
        f"- Edits this session: {checkpoint.get('change_count', 0)}\n"
        f"- Lookups this session: {checkpoint.get('lookup_count', 0)}\n"
        f"- Key Files: {files_md}\n"
        f"- Next Action: {checkpoint.get('next_action', '')}\n"
        f"- Updated At: {checkpoint.get('updated_at', utc_now_iso())}\n"
        f"- Recap:\n{recap_md}\n",
        encoding="utf-8",
    )
    return str(path)


def op_save_step(
    conn: sqlite3.Connection,
    db_path: Path,
    session_id: str,
    step_number: int,
    user_goal: str,
    action_type: str,
    query_or_command: str,
    files_or_symbols: str,
    result_summary: str,
    confidence: str,
    next_hint: str,
    project: str | None = None,
    task_id: int | None = None,
    line_hint: str = "",
    now: str | None = None,
    tool: str = "claude",
) -> dict[str, Any]:
    now = now or utc_now_iso()
    cursor = conn.execute(
        """
        INSERT INTO steps (
            session_id, step_number, user_goal, action_type,
            query_or_command, files_or_symbols, line_hint,
            result_summary, confidence, next_hint, created_at,
            project_id, task_id, tool
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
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
            now,
            resolve_project_id(conn, project, create=True, now=now),
            task_id,
            tool,
        ),
    )
    conn.commit()
    return {
        "status": "ok",
        "action": "created",
        "inserted_id": int(cursor.lastrowid),
        "session_id": session_id,
        "step_number": step_number,
        "db_path": str(db_path),
    }


def op_recent_steps(
    conn: sqlite3.Connection,
    limit: int = 20,
    session_id: str | None = None,
) -> list[dict[str, Any]]:
    params: list[Any] = []
    where_sql = ""
    if session_id:
        where_sql = "WHERE session_id = ?"
        params.append(session_id)
    params.append(limit)
    rows = conn.execute(
        f"""
        SELECT * FROM steps
        {where_sql}
        ORDER BY created_at DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    return rows_to_dicts(rows)


# ---------------------------------------------------------------------------
# CLI command handlers
# ---------------------------------------------------------------------------


def add_db_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--db",
        default=str(DEFAULT_DB_PATH),
        help=f"SQLite DB path (default: {DEFAULT_DB_PATH})",
    )


def cmd_init_db(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    with connect_db(db_path):
        pass
    print_json({"status": "ok", "command": "init-db", "db_path": str(db_path)})


def cmd_save_step(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    created_at = args.timestamp or utc_now_iso()
    line_hint = args.line_hint or ""
    with connect_db(db_path) as conn:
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
                created_at,
                project_id,
                task_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                args.session_id,
                args.step_number,
                args.user_goal,
                args.action_type,
                args.query_or_command,
                args.files_or_symbols,
                line_hint,
                args.result_summary,
                args.confidence,
                args.next_hint,
                created_at,
                resolve_project_id(conn, args.project, create=True, now=created_at),
                args.task_id,
            ),
        )
        conn.commit()

    print_json(
        {
            "status": "ok",
            "command": "save-step",
            "db_path": str(db_path),
            "inserted_id": cursor.lastrowid,
            "session_id": args.session_id,
            "step_number": args.step_number,
        }
    )


def cmd_save_checkpoint(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    created_at = args.timestamp or utc_now_iso()
    files = args.key_files or "none"
    symbols = args.key_symbols or "none"
    line_hints = args.verified_line_hints or "none"
    open_questions = args.open_questions or "none"
    user_goal = args.user_goal or "session checkpoint"
    confidence = args.confidence or "high"
    result_summary = f"Outcome: {args.outcome}. Open Questions: {open_questions}."
    files_or_symbols = f"files={files}; symbols={symbols}"

    with connect_db(db_path) as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(step_number), 0) AS max_step FROM steps WHERE session_id = ?",
            (args.session_id,),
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
                args.session_id,
                next_step_number,
                user_goal,
                "checkpoint",
                "save-checkpoint",
                files_or_symbols,
                line_hints,
                result_summary,
                confidence,
                args.bootstrap_query,
                created_at,
            ),
        )
        conn.commit()

    print_json(
        {
            "status": "ok",
            "command": "save-checkpoint",
            "db_path": str(db_path),
            "inserted_id": cursor.lastrowid,
            "session_id": args.session_id,
            "step_number": next_step_number,
        }
    )


def cmd_recent_steps(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    params: list[Any] = []
    where_sql = ""
    if args.session_id:
        where_sql = "WHERE session_id = ?"
        params.append(args.session_id)
    params.append(args.limit)

    with connect_db(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM steps
            {where_sql}
            ORDER BY created_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()

    print_json(
        {
            "status": "ok",
            "command": "recent-steps",
            "db_path": str(db_path),
            "count": len(rows),
            "rows": rows_to_dicts(rows),
        }
    )


def cmd_search_steps(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    like_query = f"%{args.query}%"
    with connect_db(db_path) as conn:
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
                args.limit,
            ),
        ).fetchall()

    print_json(
        {
            "status": "ok",
            "command": "search-steps",
            "db_path": str(db_path),
            "query": args.query,
            "count": len(rows),
            "rows": rows_to_dicts(rows),
        }
    )


def cmd_line_hints(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    like_query = f"%{args.query}%"
    with connect_db(db_path) as conn:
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
                args.limit,
            ),
        ).fetchall()

    print_json(
        {
            "status": "ok",
            "command": "line-hints",
            "db_path": str(db_path),
            "query": args.query,
            "count": len(rows),
            "rows": rows_to_dicts(rows),
        }
    )


def cmd_save_project(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    with connect_db(db_path) as conn:
        result = op_save_project(
            conn,
            name=args.name,
            repo_path=args.repo_path or "",
            description=args.description or "",
            status=args.status,
        )
    result["command"] = "save-project"
    result["db_path"] = str(db_path)
    print_json(result)


def cmd_list_projects(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    with connect_db(db_path) as conn:
        rows = op_list_projects(conn, limit=args.limit)
    print_json(
        {
            "status": "ok",
            "command": "list-projects",
            "db_path": str(db_path),
            "count": len(rows),
            "rows": rows,
        }
    )


def cmd_search_projects(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    with connect_db(db_path) as conn:
        rows = op_search_projects(conn, query=args.query, limit=args.limit)
    print_json(
        {
            "status": "ok",
            "command": "search-projects",
            "db_path": str(db_path),
            "query": args.query,
            "count": len(rows),
            "rows": rows,
        }
    )


def cmd_save_task(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    with connect_db(db_path) as conn:
        result = op_save_task(
            conn,
            project=args.project,
            title=args.title,
            description=args.description or "",
            requirements=args.requirements or "",
            status=args.status,
            process_state=args.process_state or "",
            next_action=args.next_action or "",
        )
    result["command"] = "save-task"
    result["db_path"] = str(db_path)
    print_json(result)


def cmd_update_task(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    with connect_db(db_path) as conn:
        result = op_update_task(
            conn,
            task_id=args.task_id,
            title=args.title,
            description=args.description,
            requirements=args.requirements,
            status=args.status,
            process_state=args.process_state,
            next_action=args.next_action,
        )
    result["command"] = "update-task"
    result["db_path"] = str(db_path)
    print_json(result)


def cmd_list_tasks(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    with connect_db(db_path) as conn:
        rows = op_list_tasks(
            conn, project=args.project, status=args.status, limit=args.limit
        )
    print_json(
        {
            "status": "ok",
            "command": "list-tasks",
            "db_path": str(db_path),
            "count": len(rows),
            "rows": rows,
        }
    )


def cmd_search_tasks(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    with connect_db(db_path) as conn:
        rows = op_search_tasks(conn, query=args.query, limit=args.limit)
    print_json(
        {
            "status": "ok",
            "command": "search-tasks",
            "db_path": str(db_path),
            "query": args.query,
            "count": len(rows),
            "rows": rows,
        }
    )


def cmd_get_task(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    with connect_db(db_path) as conn:
        task = op_get_task(conn, task_id=args.task_id)
    print_json(
        {
            "status": "ok",
            "command": "get-task",
            "db_path": str(db_path),
            "found": task is not None,
            "task": task,
        }
    )


def cmd_find_requirements(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    with connect_db(db_path) as conn:
        result = op_find_requirements(conn, query=args.query, limit=args.limit)
    print_json(
        {
            "status": "ok",
            "command": "find-requirements",
            "db_path": str(db_path),
            "query": args.query,
            "task_count": len(result["tasks"]),
            "project_count": len(result["projects"]),
            **result,
        }
    )


def cmd_save_code_change(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    with connect_db(db_path) as conn:
        result = op_save_code_change(
            conn,
            db_path=db_path,
            file_path=args.file,
            project=args.project,
            task_id=args.task_id,
            line_start=args.line_start,
            line_end=args.line_end,
            change_type=args.change_type,
            summary=args.summary or "",
            snippet=args.snippet or "",
            session_id=args.session_id or "",
        )
    result["command"] = "save-code-change"
    result["db_path"] = str(db_path)
    print_json(result)


def cmd_recent_code_changes(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    with connect_db(db_path) as conn:
        rows = op_recent_code_changes(
            conn, limit=args.limit, project=args.project, task_id=args.task_id
        )
    print_json(
        {
            "status": "ok",
            "command": "recent-code-changes",
            "db_path": str(db_path),
            "count": len(rows),
            "rows": rows,
        }
    )


def cmd_search_code_changes(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    with connect_db(db_path) as conn:
        rows = op_search_code_changes(conn, query=args.query, limit=args.limit)
    print_json(
        {
            "status": "ok",
            "command": "search-code-changes",
            "db_path": str(db_path),
            "query": args.query,
            "count": len(rows),
            "rows": rows,
        }
    )


def cmd_backfill_code_change_tasks(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    with connect_db(db_path) as conn:
        updated = op_backfill_code_change_task_ids(conn, db_path)
    print_json(
        {
            "status": "ok",
            "command": "backfill-code-change-tasks",
            "db_path": str(db_path),
            "updated_rows": updated,
        }
    )


def cmd_merge_fragments(args: argparse.Namespace) -> None:
    """#284: fold subfolder databases (made when the shell had cd'd away) into the project's."""
    root = find_project_root(Path(args.root) if args.root else Path.cwd())
    db_path = root / ".claude-memory" / "index" / "steps.db"
    skip = [x.strip("/") for x in (args.skip or []) if x.strip("/")]
    # --skip a/b leaves out a/b and everything under it (a copy of a folder, say).
    fragments = [
        f for f in find_fragments(root)
        if not any((sub := f.parent.parent.parent.relative_to(root).as_posix()) == x or sub.startswith(x + "/") for x in skip)
    ]
    results = []
    with connect_db(db_path) as conn:
        for frag in fragments:
            results.append(op_merge_fragment(conn, root, frag, dry_run=args.dry_run))
    print_json({"status": "ok", "command": "merge-fragments", "root": str(root), "dry_run": args.dry_run, "fragments": results})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SQLite memory CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_db_parser = subparsers.add_parser("init-db", help="Initialize SQLite DB schema")
    add_db_argument(init_db_parser)
    init_db_parser.set_defaults(func=cmd_init_db)

    save_step_parser = subparsers.add_parser("save-step", help="Save one memory step")
    add_db_argument(save_step_parser)
    save_step_parser.add_argument("--session-id", required=True)
    save_step_parser.add_argument("--step-number", required=True, type=int)
    save_step_parser.add_argument("--user-goal", required=True)
    save_step_parser.add_argument("--action-type", required=True)
    save_step_parser.add_argument("--query-or-command", required=True)
    save_step_parser.add_argument("--files-or-symbols", required=True)
    save_step_parser.add_argument("--line-hint", default="")
    save_step_parser.add_argument("--result-summary", required=True)
    save_step_parser.add_argument(
        "--confidence", required=True, choices=["low", "medium", "high"]
    )
    save_step_parser.add_argument("--next-hint", required=True)
    save_step_parser.add_argument("--project", help="Project name or id (auto-created)")
    save_step_parser.add_argument("--task-id", type=int)
    save_step_parser.add_argument("--timestamp")
    save_step_parser.set_defaults(func=cmd_save_step)

    recent_steps_parser = subparsers.add_parser(
        "recent-steps", help="Fetch recent step rows"
    )
    add_db_argument(recent_steps_parser)
    recent_steps_parser.add_argument("--limit", type=int, default=20)
    recent_steps_parser.add_argument("--session-id")
    recent_steps_parser.set_defaults(func=cmd_recent_steps)

    search_steps_parser = subparsers.add_parser(
        "search-steps", help="Search steps by keyword"
    )
    add_db_argument(search_steps_parser)
    search_steps_parser.add_argument("--query", required=True)
    search_steps_parser.add_argument("--limit", type=int, default=20)
    search_steps_parser.set_defaults(func=cmd_search_steps)

    line_hints_parser = subparsers.add_parser(
        "line-hints", help="Fetch rows with line hints"
    )
    add_db_argument(line_hints_parser)
    line_hints_parser.add_argument("--query", required=True)
    line_hints_parser.add_argument("--limit", type=int, default=20)
    line_hints_parser.set_defaults(func=cmd_line_hints)

    save_checkpoint_parser = subparsers.add_parser(
        "save-checkpoint", help="Save final checkpoint row"
    )
    add_db_argument(save_checkpoint_parser)
    save_checkpoint_parser.add_argument("--session-id", required=True)
    save_checkpoint_parser.add_argument(
        "--outcome", required=True, choices=["done", "partial", "blocked"]
    )
    save_checkpoint_parser.add_argument("--key-files", default="none")
    save_checkpoint_parser.add_argument("--key-symbols", default="none")
    save_checkpoint_parser.add_argument("--verified-line-hints", default="none")
    save_checkpoint_parser.add_argument("--open-questions", default="none")
    save_checkpoint_parser.add_argument("--bootstrap-query", required=True)
    save_checkpoint_parser.add_argument("--user-goal")
    save_checkpoint_parser.add_argument(
        "--confidence", choices=["low", "medium", "high"], default="high"
    )
    save_checkpoint_parser.add_argument("--timestamp")
    save_checkpoint_parser.set_defaults(func=cmd_save_checkpoint)

    # --- Projects ---
    save_project_parser = subparsers.add_parser(
        "save-project", help="Create or update a project"
    )
    add_db_argument(save_project_parser)
    save_project_parser.add_argument("--name", required=True)
    save_project_parser.add_argument("--repo-path", default="")
    save_project_parser.add_argument("--description", default="")
    save_project_parser.add_argument(
        "--status", choices=list(PROJECT_STATUSES), default="active"
    )
    save_project_parser.set_defaults(func=cmd_save_project)

    list_projects_parser = subparsers.add_parser(
        "list-projects", help="List projects (recent first)"
    )
    add_db_argument(list_projects_parser)
    list_projects_parser.add_argument("--limit", type=int, default=50)
    list_projects_parser.set_defaults(func=cmd_list_projects)

    search_projects_parser = subparsers.add_parser(
        "search-projects", help="Search projects by keyword"
    )
    add_db_argument(search_projects_parser)
    search_projects_parser.add_argument("--query", required=True)
    search_projects_parser.add_argument("--limit", type=int, default=50)
    search_projects_parser.set_defaults(func=cmd_search_projects)

    # --- Tasks ---
    save_task_parser = subparsers.add_parser(
        "save-task", help="Create a task under a project"
    )
    add_db_argument(save_task_parser)
    save_task_parser.add_argument("--project", required=True, help="Name or id")
    save_task_parser.add_argument("--title", required=True)
    save_task_parser.add_argument("--description", default="")
    save_task_parser.add_argument("--requirements", default="")
    save_task_parser.add_argument(
        "--status", choices=list(TASK_STATUSES), default="todo"
    )
    save_task_parser.add_argument("--process-state", default="")
    save_task_parser.add_argument("--next-action", default="")
    save_task_parser.set_defaults(func=cmd_save_task)

    update_task_parser = subparsers.add_parser(
        "update-task", help="Update fields on a task (process state, status, etc.)"
    )
    add_db_argument(update_task_parser)
    update_task_parser.add_argument("--task-id", required=True, type=int)
    update_task_parser.add_argument("--title")
    update_task_parser.add_argument("--description")
    update_task_parser.add_argument("--requirements")
    update_task_parser.add_argument("--status", choices=list(TASK_STATUSES))
    update_task_parser.add_argument("--process-state")
    update_task_parser.add_argument("--next-action")
    update_task_parser.set_defaults(func=cmd_update_task)

    list_tasks_parser = subparsers.add_parser(
        "list-tasks", help="List tasks (optionally by project/status)"
    )
    add_db_argument(list_tasks_parser)
    list_tasks_parser.add_argument("--project", help="Name or id")
    list_tasks_parser.add_argument("--status", choices=list(TASK_STATUSES))
    list_tasks_parser.add_argument("--limit", type=int, default=50)
    list_tasks_parser.set_defaults(func=cmd_list_tasks)

    search_tasks_parser = subparsers.add_parser(
        "search-tasks", help="Search tasks by keyword"
    )
    add_db_argument(search_tasks_parser)
    search_tasks_parser.add_argument("--query", required=True)
    search_tasks_parser.add_argument("--limit", type=int, default=50)
    search_tasks_parser.set_defaults(func=cmd_search_tasks)

    get_task_parser = subparsers.add_parser("get-task", help="Get one task by id")
    add_db_argument(get_task_parser)
    get_task_parser.add_argument("--task-id", required=True, type=int)
    get_task_parser.set_defaults(func=cmd_get_task)

    find_requirements_parser = subparsers.add_parser(
        "find-requirements",
        help="Find related requirements from tasks/projects (query before scanning repo)",
    )
    add_db_argument(find_requirements_parser)
    find_requirements_parser.add_argument("--query", required=True)
    find_requirements_parser.add_argument("--limit", type=int, default=50)
    find_requirements_parser.set_defaults(func=cmd_find_requirements)

    # --- Code changes ---
    save_code_change_parser = subparsers.add_parser(
        "save-code-change", help="Record a file/line edit (also backs up to markdown)"
    )
    add_db_argument(save_code_change_parser)
    save_code_change_parser.add_argument("--file", required=True)
    save_code_change_parser.add_argument("--project", help="Name or id")
    save_code_change_parser.add_argument("--task-id", type=int)
    save_code_change_parser.add_argument("--line-start", type=int)
    save_code_change_parser.add_argument("--line-end", type=int)
    save_code_change_parser.add_argument(
        "--change-type", choices=list(CHANGE_TYPES), default="modify"
    )
    save_code_change_parser.add_argument("--summary", default="")
    save_code_change_parser.add_argument("--snippet", default="")
    save_code_change_parser.add_argument("--session-id", default="")
    save_code_change_parser.set_defaults(func=cmd_save_code_change)

    recent_code_changes_parser = subparsers.add_parser(
        "recent-code-changes", help="Fetch recent code changes"
    )
    add_db_argument(recent_code_changes_parser)
    recent_code_changes_parser.add_argument("--limit", type=int, default=20)
    recent_code_changes_parser.add_argument("--project", help="Name or id")
    recent_code_changes_parser.add_argument("--task-id", type=int)
    recent_code_changes_parser.set_defaults(func=cmd_recent_code_changes)

    search_code_changes_parser = subparsers.add_parser(
        "search-code-changes", help="Search code changes by file/summary/snippet"
    )
    add_db_argument(search_code_changes_parser)
    search_code_changes_parser.add_argument("--query", required=True)
    search_code_changes_parser.add_argument("--limit", type=int, default=20)
    search_code_changes_parser.set_defaults(func=cmd_search_code_changes)

    backfill_parser = subparsers.add_parser(
        "backfill-code-change-tasks",
        help="Fill NULL task_id on existing code_changes rows",
    )
    add_db_argument(backfill_parser)
    backfill_parser.set_defaults(func=cmd_backfill_code_change_tasks)

    resume_parser = subparsers.add_parser("resume", help="Where the last unfinished session stopped (any tool)")
    resume_parser.add_argument("--db", default="", help="database (default: the project root's)")
    resume_parser.add_argument("--session", default="", help="one session id")
    resume_parser.add_argument("--json", action="store_true", help="print JSON")
    resume_parser.set_defaults(func=cmd_resume)

    cur_parser = subparsers.add_parser("current-task", help="The task the next message would be recorded under (GH #595)")
    cur_parser.add_argument("--cwd", default="", help="folder (default: the current one); its project root is used")
    cur_parser.add_argument("--session", default="", help="the session id the hooks are given")
    cur_parser.set_defaults(func=cmd_current_task)

    set_parser = subparsers.add_parser("set-task", help="Record this session's work under a task (GH #595)")
    set_parser.add_argument("--cwd", default="", help="folder (default: the current one)")
    set_parser.add_argument("--session", required=True, help="the session id the hooks are given")
    set_parser.add_argument("--task", required=True, help="task id")
    set_parser.set_defaults(func=cmd_set_task)

    merge_parser = subparsers.add_parser(
        "merge-fragments",
        help="Move memory filed under subfolders into the project root's database",
    )
    merge_parser.add_argument("--root", default="", help="project folder (default: the git root of the current folder)")
    merge_parser.add_argument("--dry-run", action="store_true", help="count what would move; change nothing")
    merge_parser.add_argument("--skip", action="append", default=[], help="a subfolder to leave alone, with everything under it (repeatable)")
    merge_parser.set_defaults(func=cmd_merge_fragments)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
