#!/usr/bin/env python3
"""Claude Code hooks for automatic memory persistence and context injection.

Reads hook JSON from stdin. Writes JSON to stdout only for events that support
additionalContext (SessionStart, UserPromptSubmit).
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

# memory_cli.py sits one folder up, wherever the runtime is installed
_HOOK_DIR = Path(__file__).resolve().parent
_MEMORY_ROOT = _HOOK_DIR.parent
sys.path.insert(0, str(_MEMORY_ROOT))

from memory_cli import (  # noqa: E402
    connect_db,
    find_project_root,
    mask_secrets,
    memory_root,
    normalize_plan,
    format_resume_block,
    op_resume_state,
    op_session_get,
    op_session_update,
    op_set_task_progress,
    plan_progress,
    op_find_requirements,
    op_list_tasks,
    op_recent_code_changes,
    op_recent_steps,
    NEW_TASK_REQUEST,
    op_resolve_current_task_id,
    op_resolve_project_for_cwd,
    op_save_code_change,
    op_save_project,
    op_save_step,
    utc_now_iso,
    write_checkpoint_backup_md,
)

MAX_CONTEXT_CHARS = 3200
STATE_FILE = ".hook_state.json"
DB_REL = Path(".claude-memory/index/steps.db")
# gu runs this same hook (dialect "claude") and sets GU_HOOK_EVENT; Claude Code does not.
# Codex and Gemini CLI are told apart from the payload, in main() (see normalize_payload).
TOOL = "gu" if os.environ.get("GU_HOOK_EVENT") else "claude"
# The event name as the calling tool knows it: an answer has to name it back.
NATIVE_EVENT = ""

GEMINI_EVENTS = {"BeforeAgent": "UserPromptSubmit", "AfterTool": "PostToolUse", "AfterAgent": "Stop"}
GEMINI_TOOLS = {
    "run_shell_command": "Bash", "replace": "Edit", "write_file": "Write", "read_file": "Read",
    "search_file_content": "Grep", "grep_search": "Grep", "glob": "Glob", "write_todos": "TodoWrite",
}
PATCH_FILE = re.compile(r"^\*\*\* (Add|Update) File: (.+?)\s*$")


def detect_tool(payload: dict[str, Any]) -> str:
    if os.environ.get("GU_HOOK_EVENT"):
        return "gu"
    event = str(payload.get("hook_event_name", ""))
    if event in GEMINI_EVENTS or os.environ.get("GEMINI_SESSION_ID"):
        return "gemini"
    transcript = str(payload.get("transcript_path") or "").replace("\\", "/")
    if "turn_id" in payload or "/.codex/" in transcript:
        return "codex"
    return "claude"


def patch_edits(patch: str) -> list[tuple[str, dict[str, Any]]]:
    """Codex's apply_patch → one Edit or Write per file it adds or updates."""
    out: list[tuple[str, dict[str, Any]]] = []
    kind, path, added = "", "", []

    def flush() -> None:
        if not path:
            return
        text = "\n".join(added)
        if kind == "Add":
            out.append(("Write", {"file_path": path, "content": text}))
        else:
            out.append(("Edit", {"file_path": path, "new_string": text}))

    for line in patch.splitlines():
        m = PATCH_FILE.match(line)
        if m:
            flush()
            kind, path, added = m.group(1), m.group(2), []
        elif line.startswith("*** Move to: ") and path:
            path = line[len("*** Move to: "):].strip()
        elif line.startswith("*** "):
            flush()
            kind, path, added = "", "", []
        elif path and line.startswith("+"):
            added.append(line[1:])
        elif path and kind == "Update" and added:
            flush()  # the first run of new lines is what locates the edit in the file
            path = ""
    flush()
    return out


def normalize_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The payloads to handle, in Claude Code's vocabulary. Claude Code's and gu's pass through."""
    event = str(payload.get("hook_event_name", ""))
    if TOOL == "gemini":
        p = {**payload, "hook_event_name": GEMINI_EVENTS.get(event, event)}
        if event == "AfterAgent":
            p["last_assistant_message"] = payload.get("prompt_response") or ""
        if event == "AfterTool":
            name = str(payload.get("tool_name", ""))
            p["tool_name"] = GEMINI_TOOLS.get(name, name)
            resp = payload.get("tool_response")
            if isinstance(resp, dict) and "llmContent" in resp:
                body = resp.get("llmContent")
                if isinstance(body, list):
                    body = "\n".join(str(x.get("text", "")) if isinstance(x, dict) else str(x) for x in body)
                err = resp.get("error")
                p["tool_response"] = {"stdout": str(body or ""), "stderr": str(err or "")}
            if p["tool_name"] == "TodoWrite":
                todos = (payload.get("tool_input") or {}).get("todos") or []
                p["tool_input"] = {"todos": [{"content": t.get("description") or t.get("content") or "", "status": t.get("status", "pending")}
                                             for t in todos if isinstance(t, dict)]}
        return [p]
    if TOOL == "codex" and event == "PostToolUse" and payload.get("tool_name") == "apply_patch":
        patch = str((payload.get("tool_input") or {}).get("command", ""))
        return [{**payload, "tool_name": name, "tool_input": ti} for name, ti in patch_edits(patch)]
    return [payload]


def where(payload: dict[str, Any]) -> tuple[Path, Path, Path]:
    """→ (shell folder, project root, database). Records always go to the project root's
    database, wherever the shell has cd'd to (#284)."""
    cwd = Path(payload.get("cwd") or ".").resolve()
    root = find_project_root(cwd)
    return cwd, root, root / DB_REL


def read_payload() -> dict[str, Any]:
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    return json.loads(raw)


def state_path(cwd: Path) -> Path:
    return memory_root(cwd / ".claude-memory/index/steps.db") / STATE_FILE


def load_state(cwd: Path) -> dict[str, Any]:
    path = state_path(cwd)
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def save_state(cwd: Path, state: dict[str, Any]) -> None:
    path = state_path(cwd)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=True, indent=2), encoding="utf-8")


def rel_path(cwd: Path, file_path: str | None) -> str:
    if not file_path:
        return ""
    try:
        return str(Path(file_path).resolve().relative_to(cwd.resolve()))
    except ValueError:
        return file_path


def first_meaningful_line(text: str, limit: int = 120) -> str:
    for raw in text.splitlines():
        line = raw.strip()
        if line:
            return line[:limit]
    return ""


def edit_line_range(file_abs: Path, new_string: str) -> tuple[int | None, int | None]:
    """Locate `new_string` in the post-edit file to recover its line range."""
    if not new_string:
        return None, None
    try:
        content = file_abs.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None, None
    idx = content.find(new_string)
    if idx == -1:
        return None, None
    line_start = content.count("\n", 0, idx) + 1
    line_end = line_start + new_string.count("\n")
    return line_start, line_end


def write_line_range(content: str) -> tuple[int, int]:
    lines = content.splitlines()
    return 1, max(1, len(lines))


def stringify_response(resp: Any) -> str:
    if resp is None:
        return ""
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict):
        for key in ("stdout", "content", "output", "result", "text"):
            value = resp.get(key)
            if isinstance(value, str) and value.strip():
                return value
        try:
            return json.dumps(resp, ensure_ascii=True)
        except (TypeError, ValueError):
            return str(resp)
    if isinstance(resp, list):
        return "\n".join(str(item) for item in resp)
    return str(resp)


def summarize_response(tool_name: str, resp: Any, limit: int = 200) -> str:
    text = stringify_response(resp).strip()
    if not text:
        return f"{tool_name}: no output captured"
    line_count = text.count("\n") + 1
    head = first_meaningful_line(text, limit=limit)
    return f"{tool_name}: {line_count} lines, {len(text)} chars; {head}"


OUTCOME_KEYWORDS = {
    "blocked": (
        "blocked",
        "cannot proceed",
        "can't proceed",
        "stuck",
        "need input",
        "waiting on",
        "needs approval",
        "failed",
    ),
    "partial": (
        "next step",
        "next action",
        "remaining",
        "still need",
        "not yet",
        "follow-up",
        "follow up",
        "todo",
        "in progress",
        "partially",
    ),
    "done": (
        "done",
        "complete",
        "completed",
        "implemented",
        "fixed",
        "added",
        "working",
        "passing",
        "success",
        "all set",
    ),
}


def detect_outcome(text: str) -> str:
    low = text.lower()
    for kw in OUTCOME_KEYWORDS["blocked"]:
        if kw in low:
            return "blocked"
    for kw in OUTCOME_KEYWORDS["partial"]:
        if kw in low:
            return "partial"
    for kw in OUTCOME_KEYWORDS["done"]:
        if kw in low:
            return "done"
    return "partial"


GENERIC_HEADERS = {
    "summary",
    "recap",
    "overview",
    "changes",
    "what changed",
    "test plan",
    "next steps",
    "next step",
    "notes",
    "details",
    "results",
    "what was wrong",
    "what it does now",
}


def extract_recap_points(text: str, max_points: int = 8, limit: int = 160) -> list[str]:
    """Pull bullets and numbered items from Claude's message, skipping headers."""
    points: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            continue  # section header, not content
        if line[:2] in ("- ", "* ", "• "):
            cleaned = line[2:].strip()
        elif len(line) > 2 and line[0].isdigit() and line[1] in ").":
            cleaned = line[2:].strip()
        else:
            continue
        cleaned = cleaned.strip("`*_ ")
        if not cleaned or cleaned.lower().rstrip(":") in GENERIC_HEADERS:
            continue
        if cleaned not in points:
            points.append(cleaned[:limit])
        if len(points) >= max_points:
            break
    return points


def extract_next_action(text: str, limit: int = 200) -> str:
    """Find an explicit next-step/next-action line in Claude's message."""
    prefixes = ("next step", "next action", "next:", "todo:", "to do:", "remaining:")
    for raw in text.splitlines():
        line = raw.strip().lstrip("-*• ").strip("`*_ ")
        low = line.lower()
        for prefix in prefixes:
            if low.startswith(prefix):
                value = line[len(prefix):].lstrip(":-— ").strip()
                return (value or line)[:limit]
    return ""


def session_activity(conn, session_id: str) -> dict[str, Any]:
    """Aggregate this session's recorded edits and lookups from the DB."""
    changes = conn.execute(
        """
        SELECT file_path, line_start, line_end, change_type, summary
        FROM code_changes
        WHERE session_id = ?
        ORDER BY created_at ASC
        """,
        (session_id,),
    ).fetchall()
    lookups = conn.execute(
        """
        SELECT query_or_command
        FROM steps
        WHERE session_id = ? AND action_type = 'lookup'
        ORDER BY created_at ASC
        """,
        (session_id,),
    ).fetchall()

    files: list[str] = []
    for row in changes:
        label = row["file_path"]
        if row["line_start"] is not None:
            label += f":{row['line_start']}"
            if row["line_end"] and row["line_end"] != row["line_start"]:
                label += f"-{row['line_end']}"
        if label not in files:
            files.append(label)

    return {
        "changes": [dict(r) for r in changes],
        "files": files,
        "lookup_count": len(lookups),
        "change_count": len(changes),
    }


def next_step_number(cwd: Path, session_id: str) -> int:
    state = load_state(cwd)
    key = f"step_{session_id}"
    n = int(state.get(key, 0)) + 1
    state[key] = n
    save_state(cwd, state)
    return n


def get_session_task_id(cwd: Path, session_id: str) -> int | None:
    value = load_state(cwd).get(f"task_{session_id}")
    return int(value) if value is not None else None


def set_session_task_id(cwd: Path, session_id: str, task_id: int | None) -> None:
    state = load_state(cwd)
    key = f"task_{session_id}"
    if task_id is None:
        state.pop(key, None)
    else:
        state[key] = task_id
    save_state(cwd, state)


def resolve_project_and_task(
    cwd: Path,
    session_id: str,
    prompt: str = "",
) -> tuple[str, int | None]:
    """Resolve project + task for this repo/session and persist task in hook state."""
    db_path = cwd / ".claude-memory/index/steps.db"
    session_task_id = get_session_task_id(cwd, session_id)
    with connect_db(db_path) as conn:
        project_id, project_name = op_resolve_project_for_cwd(conn, cwd)
        if not prompt and session_task_id is None:
            # GH #584: the rest of a turn that asked for a NEW task (its tool steps, its Stop) stays without
            # one until the agent saves it — never the project's newest task by default.
            sess = op_session_get(conn, session_id) or {}
            if NEW_TASK_REQUEST.search(str(sess.get("goal") or "")):
                return project_name, None
        task_id = op_resolve_current_task_id(
            conn,
            project=project_name,
            project_id=project_id,
            cwd=cwd,
            prompt=prompt,
            session_task_id=session_task_id,
        )
    if task_id is not None or (prompt and NEW_TASK_REQUEST.search(prompt)):
        # GH #584: a request for a NEW task also drops the task the session had, until one is saved.
        set_session_task_id(cwd, session_id, task_id)
    return project_name, task_id


def is_short_reply(text: str) -> bool:
    return len(text) <= 24 and len(text.split()) <= 4 and "#" not in text


RESUME_WORDS = re.compile(r"(?i)\b(resume|continue|carry on|pick up|where (?:were|was) (?:we|i)|tiếp tục|làm tiếp)\b")


def resume_block(root: Path, session_id: str) -> str:
    """#285: the latest unfinished work in this project, from any tool, other than this session.
    The session it is shown to is remembered as the one taking that work over."""
    with connect_db(root / DB_REL) as conn:
        st = op_resume_state(conn, exclude_session=session_id)
    if not st:
        return ""
    link_takeover(root, session_id, st["session_id"])
    return format_resume_block(st)


def link_takeover(root: Path, session_id: str, from_session: str) -> None:
    state = load_state(root)
    state[f"resumes_{session_id}"] = from_session
    save_state(root, state)


def close_taken_over(root: Path, conn: Any, session_id: str, plan: list[dict[str, str]]) -> None:
    """A session that was shown another's unfinished work and then ends a turn with no open steps
    of its own has carried that work on: the other session is no longer offered (10-27: after a
    resumed Claude finished all five steps, the cut-off session was still offered at step 3)."""
    state = load_state(root)
    other = state.get(f"resumes_{session_id}")
    if not other or any(p.get("status") != "completed" for p in plan):
        return
    op_session_update(conn, str(other), outcome=f"continued in {session_id}", finished=1)
    state.pop(f"resumes_{session_id}", None)
    save_state(root, state)


def compact_memory_snapshot(cwd: Path, query: str = "", resume: str = "") -> str:
    db_path = cwd / ".claude-memory/index/steps.db"
    lines: list[str] = ([resume, ""] if resume else []) + ["## Memory snapshot (auto-loaded)"]

    with connect_db(db_path) as conn:
        project_id, project = op_resolve_project_for_cwd(conn, cwd)
        op_save_project(conn, name=project, repo_path=str(cwd.resolve()))

        if query.strip():
            found = op_find_requirements(conn, query=query, limit=5)
            for task in found["tasks"][:3]:
                lines.append(
                    f"- Task #{task['id']} [{task.get('project_name','?')}]: "
                    f"{task['title']} ({task['status']}) — {task.get('process_state') or 'no state'}"
                )
                if task.get("requirements"):
                    lines.append(f"  reqs: {task['requirements'][:200]}")
            for proj in found["projects"][:2]:
                if proj["name"] != project:
                    lines.append(f"- Project: {proj['name']} — {proj.get('description','')[:120]}")

        if project_id is not None:
            tasks = op_list_tasks(conn, project=project, status="in_progress", limit=3)
            if tasks and not query.strip():
                lines.append(f"Project: {project}")
                for task in tasks:
                    lines.append(
                        f"- In progress #{task['id']}: {task['title']} — "
                        f"{task.get('process_state') or 'no state'}"
                    )

        changes = op_recent_code_changes(conn, limit=3, project=project)
        for change in changes:
            hint = change["file_path"]
            if change.get("line_start") is not None:
                hint += f":{change['line_start']}"
                if change.get("line_end") is not None:
                    hint += f"-{change['line_end']}"
            lines.append(f"- Recent edit: {hint} — {change.get('summary','')[:100]}")

        if query.strip():
            steps = op_recent_steps(conn, limit=2)
            for step in steps:
                if step.get("line_hint"):
                    lines.append(f"- Prior hint: {step['line_hint']}")

    text = "\n".join(lines)
    return text[:MAX_CONTEXT_CHARS]


def emit_context(event: str, context: str) -> None:
    if not context.strip():
        return
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": NATIVE_EVENT or event,
                    "additionalContext": context,
                }
            },
            ensure_ascii=True,
        )
    )


def handle_session_start(payload: dict[str, Any]) -> None:
    _cwd, root, db_path = where(payload)
    session_id = str(payload.get("session_id", "unknown"))
    with connect_db(db_path) as conn:
        op_session_update(conn, session_id, tool=TOOL)
    resolve_project_and_task(root, session_id)
    emit_context("SessionStart", compact_memory_snapshot(root, resume=resume_block(root, session_id)))


def handle_user_prompt_submit(payload: dict[str, Any]) -> None:
    _cwd, root, db_path = where(payload)
    session_id = str(payload.get("session_id", "unknown"))
    prompt = str(payload.get("prompt", "")).strip()
    if len(prompt) < 3:
        return
    project, task_id = resolve_project_and_task(root, session_id, prompt=prompt)
    # The request is the turn's goal: saved now, so even a turn that is cut off says what it was for.
    goal = mask_secrets(" ".join(prompt.split()))[:500]
    with connect_db(db_path) as conn:
        before = op_session_get(conn, session_id) or {}
        # "yes", "go", "ok do it" answer the last turn: the goal is still the one before them.
        keep = before.get("goal") if is_short_reply(goal) else None
        op_session_update(conn, session_id, tool=TOOL, task_id=task_id, goal=keep or goal, finished=0, ended=0, last_action="request")
        op_save_step(
            conn, db_path=db_path, session_id=session_id, step_number=next_step_number(root, session_id),
            user_goal=goal[:200], action_type="request", query_or_command=goal[:300], files_or_symbols=project,
            result_summary="", confidence="medium", next_hint="", project=project, task_id=task_id, tool=TOOL,
        )
    # Only a short request the user typed: a pasted log or a background-task notice that happens
    # to contain "/resume" is not a request to resume (10-27).
    asked = len(prompt) <= 200 and not prompt.lstrip().startswith(("<", "[")) and RESUME_WORDS.search(prompt)
    resume = resume_block(root, session_id) if asked else ""
    if "## Resume" in prompt and not resume:
        # gu's /resume sends the block itself as the request: the work it names is taken over.
        with connect_db(db_path) as conn:
            st = op_resume_state(conn, exclude_session=session_id)
        if st:
            link_takeover(root, session_id, st["session_id"])
    context = compact_memory_snapshot(root, query=prompt[:500], resume=resume)
    if resume or "Task #" in context or "Recent edit:" in context or "reqs:" in context:
        emit_context("UserPromptSubmit", context)


# ---- commands (#284) ---------------------------------------------------------------------------

# A command whose first word is one of these only looks: counted as a look-up, never as "the last result".
LOOK_ONLY = {
    "ls", "cat", "head", "tail", "less", "grep", "rg", "ugrep", "find", "fd", "wc", "pwd", "which", "echo",
    "file", "stat", "tree", "du", "df", "type", "env", "printenv", "date", "diff", "cmp", "jq",
}
GIT_LOOK_ONLY = {"status", "log", "diff", "show", "branch", "remote", "rev-parse", "ls-files", "blame"}
RESULT_LINE = re.compile(
    r"(?i)(\b\d+\s+(?:passed|failed|passing|failing|tests?|errors?)\b|ℹ (?:pass|fail|tests) \d+|^(?:FAIL|PASS|OK)\b|"
    r"✓ built|\berror\b|\bfailed\b|^Ran \d+ tests|exit(?:ed)? (?:code )?-?\d+)"
)
PATH_TOKEN = re.compile(r"(?<![\w$@:/.-])(?:\.{1,2}/|/)?[\w@+-][\w@+./-]*\.[A-Za-z0-9]{1,8}(?![\w/-])")
SKIP_PARTS = {".claude-memory", "node_modules", ".git", "dist", "build", "__pycache__", ".venv"}


def first_command(cmd: str) -> list[str]:
    """The words of the command that does the work: leading `cd x &&` / `cd x;` and env
    assignments are skipped."""
    for part in re.split(r"&&|\|\||;|\n", cmd):
        words = part.strip().split()
        while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
            words = words[1:]
        if not words or words[0] == "cd":
            continue
        return words
    return []


def is_look_only(cmd: str) -> bool:
    words = first_command(cmd)
    if not words or ">" in cmd.replace("2>&1", "").replace("2>/dev/null", "").replace(">/dev/null", ""):
        return False
    head = os.path.basename(words[0])
    if head == "sed":
        return "-i" not in words
    if head == "git":
        return len(words) > 1 and words[1] in GIT_LOOK_ONLY
    return head in LOOK_ONLY


def exit_code(resp: Any, text: str) -> int | None:
    if isinstance(resp, dict):
        for key in ("exit_code", "exitCode", "returncode", "code"):
            if isinstance(resp.get(key), int):
                return int(resp[key])
        if resp.get("interrupted"):
            return 130
    m = re.search(r"(?i)\bexit(?:ed)?(?: with)?(?: code)?[ :]+(-?\d+)", text[-400:])
    return int(m.group(1)) if m else None


def result_line(text: str, code: int | None) -> str:
    """One line that says how a command went: a test/build summary line if there is one, else
    the last line of output."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    pick = next((ln for ln in reversed(lines) if RESULT_LINE.search(ln)), lines[-1] if lines else "")
    pick = mask_secrets(pick)[:160]
    if code not in (None, 0):
        return f"exit {code}: {pick}" if pick else f"exit {code}"
    return pick or ("ok" if code == 0 else "no output")


def last_event_time(root: Path, session_id: str) -> float | None:
    value = load_state(root).get(f"last_event_{session_id}")
    return float(value) if isinstance(value, (int, float)) else None


def mark_event_done(root: Path, session_id: str) -> None:
    """When this session's last hook event finished. A command that comes next can only have
    written files changed after this moment (PostToolUse does not say when a command started)."""
    state = load_state(root)
    state[f"last_event_{session_id}"] = time.time()
    save_state(root, state)


def files_written_by(cmd: str, cwd: Path, root: Path, since: float | None = None, window_s: float = 180) -> list[str]:
    """Files a command named that changed while it ran — how a scripted edit (sed -i, a python
    heredoc, a code generator) shows up as an edit, not as nothing. "While it ran" = after the
    session's previous hook event; without one, the last few minutes. A file written by Write
    just before and then run (`node pack.mjs`) is not credited to the command."""
    out: list[str] = []
    now = time.time()
    floor = since if since is not None else now - window_s
    for token in PATH_TOKEN.findall(cmd):
        p = Path(token)
        p = p if p.is_absolute() else cwd / p
        try:
            p = p.resolve()
            rel = p.relative_to(root)
            if not p.is_file() or SKIP_PARTS & set(rel.parts) or p.stat().st_mtime <= floor:
                continue
        except (ValueError, OSError):
            continue
        if rel.as_posix() not in out:
            out.append(rel.as_posix())
        if len(out) >= 10:
            break
    return out


def handle_command(payload: dict[str, Any], cwd: Path, root: Path, db_path: Path, project: str, task_id: int | None) -> None:
    session_id = str(payload.get("session_id", "unknown"))
    tool_input = payload.get("tool_input") or {}
    cmd = str(tool_input.get("command", "")).strip()
    if not cmd:
        return
    resp = payload.get("tool_response")
    if isinstance(resp, dict) and ("stdout" in resp or "stderr" in resp):
        # Bash's reply: its output only — never the reply itself as JSON (10-27: an empty
        # background run showed up as '{"stdout": "", ... "backgroundTaskId": ...}').
        text = "\n".join(str(resp.get(k) or "") for k in ("stdout", "stderr")).strip()
    else:
        text = stringify_response(resp)
    shown = mask_secrets(" ".join(cmd.split()))
    desc = mask_secrets(str(tool_input.get("description", "")).strip())[:120]
    look = is_look_only(cmd)
    code = exit_code(resp, text)
    line = result_line(text, code)
    if isinstance(resp, dict) and resp.get("backgroundTaskId") and not text:
        line = "running in the background"
    elif isinstance(resp, dict) and resp.get("interrupted"):
        line = f"interrupted: {line}" if text else "interrupted"
    with connect_db(db_path) as conn:
        op_save_step(
            conn, db_path=db_path, session_id=session_id, step_number=next_step_number(root, session_id),
            user_goal=desc or "auto hook", action_type="lookup" if look else "command",
            query_or_command=f"Bash: {shown[:300]}", files_or_symbols="", result_summary=line,
            confidence="medium", next_hint="continue", project=project, task_id=task_id, tool=TOOL,
        )
        if look:
            op_session_update(conn, session_id, tool=TOOL, count_step=True, finished=0)
            return
        written = files_written_by(cmd, cwd, root, since=last_event_time(root, session_id))
        for rel in written:
            op_save_code_change(
                conn, db_path=db_path, file_path=rel, project=project, task_id=task_id,
                change_type="modify", summary=f"Bash wrote {rel}" + (f" — {desc}" if desc else ""),
                snippet="", session_id=session_id, tool=TOOL,
            )
            op_session_update(conn, session_id, add_file=rel)
        op_session_update(
            conn, session_id, tool=TOOL, count_step=True, finished=0,
            last_action=f"$ {shown[:200]}" if not desc else f"{desc} ($ {shown[:120]})", last_result=line,
        )


TASK_TOOLS = ("TaskCreate", "TaskUpdate")


def plan_after_task_tool(before: list[dict[str, str]], tool_name: str, tool_input: dict[str, Any], tool_response: Any) -> list[dict[str, str]]:
    """Claude Code 2.1+ keeps its to-do list with TaskCreate (one step per call) and TaskUpdate
    (by id) instead of TodoWrite's whole list (10-27: a live run saved an empty plan). Rebuild the
    same [{text, status, id}] plan from them."""
    plan = [dict(p) for p in before]
    resp = tool_response if isinstance(tool_response, dict) else {}
    if tool_name == "TaskCreate":
        task = resp.get("task") if isinstance(resp.get("task"), dict) else {}
        subject = str(tool_input.get("subject") or task.get("subject") or "").strip()
        desc = " ".join(str(tool_input.get("description") or "").split())
        # The description says what the step means ("upper.sh prints names.txt in upper case");
        # the subject alone ("Create upper.sh") left a resumed agent guessing (10-27).
        text = desc if desc and len(desc) <= 160 and len(desc) > len(subject) else subject or desc
        if not text:
            return plan
        if isinstance(tool_response, str) and not task:
            m = re.search(r"Task #(\w+) created", tool_response)
            task = {"id": m.group(1)} if m else {}
        sid = str(task.get("id") or len(plan) + 1)
        if not any(p.get("id") == sid for p in plan):
            plan.append({"text": text, "status": "pending", "id": sid})
        return plan
    sid = str(tool_input.get("taskId") or resp.get("taskId") or "")
    status = str(tool_input.get("status") or (resp.get("statusChange") or {}).get("to") or "").lower()
    for p in plan:
        if p.get("id") == sid:
            if status == "deleted":
                plan.remove(p)
                break
            if status:
                p["status"] = status
            if tool_input.get("subject"):
                p["text"] = str(tool_input["subject"])
            break
    return plan


def handle_plan(payload: dict[str, Any], root: Path, db_path: Path, project: str, task_id: int | None) -> None:
    """Claude's to-do list, saved whole on every change: the per-step state a resume needs."""
    session_id = str(payload.get("session_id", "unknown"))
    tool_name = str(payload.get("tool_name", ""))
    if tool_name in TASK_TOOLS:
        with connect_db(db_path) as conn:
            before = (op_session_get(conn, session_id) or {}).get("plan") or []
        raw = plan_after_task_tool(before, tool_name, payload.get("tool_input") or {}, payload.get("tool_response"))
    else:
        raw = (payload.get("tool_input") or {}).get("todos")
    plan = normalize_plan(raw)
    if not plan:
        return
    state, nxt = plan_progress(plan)
    marks = {"completed": "✓", "in_progress": "→", "pending": "○"}
    with connect_db(db_path) as conn:
        op_session_update(conn, session_id, tool=TOOL, plan=plan, next_action=nxt, count_step=True, finished=0, last_action=f"plan: {state}")
        op_set_task_progress(conn, task_id, state, nxt)
        op_save_step(
            conn, db_path=db_path, session_id=session_id, step_number=next_step_number(root, session_id),
            user_goal="plan", action_type="plan", query_or_command=state,
            files_or_symbols="", result_summary=" | ".join(f"{marks[p['status']]} {p['text']}" for p in plan)[:2000],
            confidence="medium", next_hint=nxt or "continue", project=project, task_id=task_id, tool=TOOL,
        )


def handle_post_tool_use(payload: dict[str, Any]) -> None:
    cwd, root, db_path = where(payload)
    session_id = str(payload.get("session_id", "unknown"))
    tool_name = str(payload.get("tool_name", ""))
    tool_input = payload.get("tool_input") or {}
    tool_response = payload.get("tool_response")
    project, task_id = resolve_project_and_task(root, session_id)

    if tool_name == "TodoWrite" or tool_name in TASK_TOOLS or isinstance(tool_input.get("todos"), list):
        handle_plan(payload, root, db_path, project, task_id)
        return

    if tool_name == "Bash":
        handle_command(payload, cwd, root, db_path, project, task_id)
        return

    if tool_name in {"Edit", "Write", "NotebookEdit"}:
        raw_path = (
            tool_input.get("file_path")
            or tool_input.get("notebook_path")
            or tool_input.get("path")
        )
        if not raw_path:
            return
        file_abs = Path(raw_path) if Path(raw_path).is_absolute() else cwd / raw_path
        file_abs = file_abs.resolve()
        file_path = rel_path(root, str(file_abs))

        line_start: int | None = None
        line_end: int | None = None
        snippet = ""
        if tool_name == "Edit":
            new_string = str(tool_input.get("new_string", ""))
            snippet = first_meaningful_line(new_string, limit=200)
            line_start, line_end = edit_line_range(file_abs, new_string)
        elif tool_name == "Write":
            content = str(tool_input.get("content", ""))
            snippet = first_meaningful_line(content, limit=200)
            if content:
                line_start, line_end = write_line_range(content)
        else:  # NotebookEdit — cell based, no stable line range
            snippet = first_meaningful_line(str(tool_input.get("new_source", "")), limit=200)
        snippet = mask_secrets(snippet)

        change_type = "modify" if tool_name == "Edit" else "add"
        range_label = ""
        if line_start is not None:
            range_label = f":{line_start}" + (
                f"-{line_end}" if line_end and line_end != line_start else ""
            )
        summary = f"{tool_name} {file_path}{range_label}".strip()
        if snippet:
            summary += f" — {snippet}"

        with connect_db(db_path) as conn:
            op_save_code_change(
                conn, db_path=db_path, file_path=file_path, project=project, task_id=task_id,
                line_start=line_start, line_end=line_end, change_type=change_type,
                summary=summary[:300], snippet=snippet, session_id=session_id, tool=TOOL,
            )
            op_session_update(conn, session_id, tool=TOOL, add_file=file_path, count_step=True, finished=0, last_action=summary[:200])
        return

    if tool_name in {"Read", "Grep", "Glob", "SemanticSearch"}:
        target = ""
        if tool_name == "Read":
            raw = tool_input.get("file_path")
            target = rel_path(root, str((cwd / raw).resolve())) if raw else ""
        elif tool_name == "Grep":
            target = str(tool_input.get("pattern", ""))[:120]
        elif tool_name in {"Glob", "SemanticSearch"}:
            target = str(tool_input.get("pattern") or tool_input.get("query", ""))[:120]
        if not target:
            return
        result_summary = mask_secrets(summarize_response(tool_name, tool_response))
        with connect_db(db_path) as conn:
            op_save_step(
                conn, db_path=db_path, session_id=session_id, step_number=next_step_number(root, session_id),
                user_goal="auto hook", action_type="lookup", query_or_command=f"{tool_name}: {target}",
                files_or_symbols=target, result_summary=result_summary[:500], confidence="medium",
                next_hint="continue", project=project, task_id=task_id, tool=TOOL,
            )
            op_session_update(conn, session_id, tool=TOOL, count_step=True, finished=0)


# GH #584: gu stopped the turn itself before it was done — its free-model allowance pause ("Paused — this
# month's …", before 1.0.940 "Paused: …"). Work was cut off, so it is resumable, like a session that ended
# without a finish.
PAUSED_ANSWER = re.compile(r"^\s*Paused\s*[—:-]")


def handle_stop(payload: dict[str, Any]) -> None:
    if payload.get("stop_hook_active"):
        return
    _cwd, root, db_path = where(payload)
    session_id = str(payload.get("session_id", "unknown"))
    full_msg = str(payload.get("last_assistant_message", "")).strip()
    step_n = next_step_number(root, session_id)
    project, task_id = resolve_project_and_task(root, session_id)

    paused = bool(PAUSED_ANSWER.match(full_msg))
    outcome = "paused" if paused else detect_outcome(full_msg) if full_msg else "partial"
    recap_points = [mask_secrets(p) for p in extract_recap_points(full_msg)] if full_msg else []
    headline = mask_secrets(first_meaningful_line(full_msg, limit=200)) if full_msg else "turn completed"

    with connect_db(db_path) as conn:
        activity = session_activity(conn, session_id)
        sess = op_session_get(conn, session_id) or {}

    files = activity["files"]
    change_count = activity["change_count"]
    lookup_count = activity["lookup_count"]

    # The plan knows the next step better than a pattern match on the last message does.
    plan = sess.get("plan") or []
    plan_state, plan_next = plan_progress(plan)
    next_action = mask_secrets(extract_next_action(full_msg)) if full_msg else ""
    next_action = next_action or plan_next

    summary_parts = [f"[{outcome}] {headline}"]
    if plan_state:
        summary_parts.append(f"Plan: {plan_state}")
    if change_count:
        summary_parts.append(f"Edits ({change_count}): {', '.join(files[:6])}")
    if lookup_count:
        summary_parts.append(f"Lookups: {lookup_count}")
    if sess.get("last_result"):
        summary_parts.append(f"Last command: {sess.get('last_action', '')[:120]} → {sess['last_result']}")
    if recap_points:
        summary_parts.append("Recap: " + " | ".join(recap_points))
    result_summary = "\n".join(summary_parts)

    with connect_db(db_path) as conn:
        op_save_step(
            conn, db_path=db_path, session_id=session_id, step_number=step_n,
            user_goal="session stop checkpoint", action_type="checkpoint",
            query_or_command=f"Stop hook ({outcome})", files_or_symbols="; ".join(files) if files else project,
            result_summary=result_summary[:2000], confidence="medium",
            next_hint=next_action or "resume from memory on next session", project=project, task_id=task_id, tool=TOOL,
        )
        op_session_update(
            conn, session_id, tool=TOOL, task_id=task_id, outcome=outcome, **({"finished": 0, "ended": 1} if paused else {"finished": 1}),
            recap=" | ".join([headline, *recap_points])[:1500], next_action=next_action,
        )
        close_taken_over(root, conn, session_id, plan)
        # A task with no plan still gets a progress line — but never over one someone wrote.
        if task_id is not None and not plan_state:
            conn.execute(
                "UPDATE tasks SET process_state = ? WHERE id = ? AND process_state = ''",
                (f"[{outcome}] {headline}"[:300], task_id),
            )
            conn.commit()

    write_checkpoint_backup_md(
        db_path,
        {
            "session_id": session_id,
            "task_id": task_id,
            "outcome": outcome,
            "files": files,
            "recap_points": ([f"Plan: {plan_state}"] if plan_state else []) + recap_points,
            "next_action": next_action or "resume from memory on next session",
            "lookup_count": lookup_count,
            "change_count": change_count,
            "updated_at": utc_now_iso(),
        },
    )


def handle_session_end(payload: dict[str, Any]) -> None:
    """The session closed. If its last turn never finished (Esc / Ctrl+C: Claude Code fires no
    Stop then), say so in the backup note, with where it was."""
    _cwd, root, db_path = where(payload)
    session_id = str(payload.get("session_id", "unknown"))
    with connect_db(db_path) as conn:
        sess = op_session_get(conn, session_id)
        if not sess:
            return
        op_session_update(conn, session_id, ended=1)
        if sess.get("finished"):
            return
        activity = session_activity(conn, session_id)
    plan_state, plan_next = plan_progress(sess.get("plan") or [])
    write_checkpoint_backup_md(
        db_path,
        {
            "session_id": session_id,
            "task_id": sess.get("task_id"),
            "outcome": "interrupted",
            "files": activity["files"],
            "recap_points": [x for x in (f"Goal: {sess.get('goal', '')[:200]}", f"Plan: {plan_state}" if plan_state else "", f"Last: {sess.get('last_action', '')} → {sess.get('last_result', '')}") if x],
            "next_action": sess.get("next_action") or plan_next or "resume from memory on next session",
            "lookup_count": activity["lookup_count"],
            "change_count": activity["change_count"],
            "updated_at": utc_now_iso(),
        },
    )


def main() -> None:
    global TOOL, NATIVE_EVENT
    try:
        raw = read_payload()
        TOOL = detect_tool(raw)
        NATIVE_EVENT = str(raw.get("hook_event_name", ""))
        for payload in normalize_payload(raw):
            event = str(payload.get("hook_event_name", ""))
            if event == "SessionStart":
                handle_session_start(payload)
            elif event == "UserPromptSubmit":
                handle_user_prompt_submit(payload)
            elif event == "PostToolUse":
                handle_post_tool_use(payload)
            elif event == "Stop":
                handle_stop(payload)
            elif event == "SessionEnd":
                handle_session_end(payload)
        payload = raw
        if payload.get("session_id"):
            _cwd, root, _db = where(payload)
            mark_event_done(root, str(payload["session_id"]))
    except Exception as exc:  # noqa: BLE001 — hooks must fail open
        print(f"memory_hook warning: {exc}", file=sys.stderr)
    sys.exit(0)


if __name__ == "__main__":
    main()
