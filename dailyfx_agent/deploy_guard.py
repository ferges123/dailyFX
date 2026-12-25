"""Read-only deployment preflight for host-driven DailyFX work.

The scheduler's ``active_tasks_count`` only covers tasks spawned inside the api process, so a host
CLI run (``dailyfx-agent --schedule-id ... --repeat ...``) is invisible to it. Restarting the stack
anyway flips that run's ``generation_tasks`` row to FAILED through the startup recovery, which is
exactly the surprise a redeploy should avoid. This module answers one question beforehand: is any
DailyFX work still in flight? Every source it reads is a host file, /proc, or a SELECT.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from dailyfx_agent.config import (
    _DEPLOY_COMPOSE_PS_TIMEOUT,
    _DEPLOY_DB_ACTIVE_SECONDS,
    _DEPLOY_DB_PROBE_TIMEOUT,
)

EXIT_CLEAR = 0
EXIT_BLOCKED_ACTIVE = 3
EXIT_BLOCKED_CONTROL = 4

HOST_SOURCES = {"locks", "queue", "pid", "proc"}

# Only argv positions that can name the executable are matched, so unrelated commands that merely
# mention a dailyfx path (log tailing, editors, backups) are not mistaken for a running agent.
_ENTRY_NAMES = {"dailyfx-agent", "dailyfx-agent.py", "dailyfx_agent"}
_INTERPRETERS = {"python", "python3", "python3.13", "py", "pypy", "pypy3"}
_ENTRY_ARGV_WINDOW = 4

_URL_USERINFO_RE = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)(?:[^/@\s]*@)")
_SECRET_RE = re.compile(
    r"(?i)(sk-[A-Za-z0-9_\-]{4,}|AIza[A-Za-z0-9_\-]{4,}|gh[pousr]_[A-Za-z0-9]{4,}"
    r"|bearer\s+[A-Za-z0-9._\-]{4,}|api[_ -]?key[\"']?\s*[:=]\s*[^\s,]+|password\s*[=:]\s*[^\s,]+)"
)
_LOCK_NAME_RE = re.compile(r"dailyfx-s(?P<schedule>.+)\.lock")
_PROBE_MARKER = "DAILYFX_PREFLIGHT_JSON="
_PS_FORMAT = "{{.Service}}|{{.State}}"
_MAX_DETAIL_CHARS = 200

# Runs inside the api container so the connection string never reaches the host. SELECT only:
# the guard must not change anything, not even by creating a scratch file.
_DB_PROBE_SCRIPT = """
import json
from sqlalchemy import text
from app.database import get_db

session = next(get_db())
try:
    tasks = session.execute(text(
        "SELECT task_id, status, worker_id, source, updated_at FROM generation_tasks "
        "WHERE status IN ('running', 'queued') ORDER BY updated_at DESC LIMIT 200"
    )).fetchall()
    history = session.execute(text(
        "SELECT task_id, updated_at FROM generation_history WHERE status = 'RUNNING' "
        "ORDER BY updated_at DESC LIMIT 50"
    )).fetchall()
    print("DAILYFX_PREFLIGHT_JSON=" + json.dumps(
        {
            "tasks": [[str(part) for part in row] for row in tasks],
            "history": [[str(part) for part in row] for row in history],
        },
        default=str,
    ))
finally:
    session.close()
"""


def _sanitize(value: object) -> str:
    """Collapse a raw tool message into something safe to print: no DSN password, no argv, no prompt."""
    cleaned = _URL_USERINFO_RE.sub(r"\1***@", str(value))
    cleaned = _SECRET_RE.sub("[redacted]", " ".join(cleaned.split()))
    return cleaned[:_MAX_DETAIL_CHARS]


def _parse_timestamp(value: object, now: datetime) -> float | None:
    """Age in seconds; None when the value is missing or unparsable (treated as fresh by callers)."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip().replace("T", " ").replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0.0, (now - parsed.astimezone(timezone.utc)).total_seconds())


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_argv(pid: int, proc_root: Path) -> list[str] | None:
    """Read a process argv for classification only; it is never returned, printed or stored."""
    try:
        raw = (proc_root / str(pid) / "cmdline").read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        return []
    return [item for item in raw.decode(errors="replace").split("\0") if item]


def _proc_cwd(pid: int, proc_root: Path) -> Path | None:
    try:
        return (proc_root / str(pid) / "cwd").resolve()
    except (OSError, RuntimeError):
        return None


def _argv_is_agent(argv: list[str]) -> bool:
    """True only for an argv that actually launches the agent, so wrappers and log tailers do not match.

    ``timeout 180 ./dailyfx-agent ...`` or ``bash -c './dailyfx-agent ...'`` name a launcher, not
    python, and the preflight's own argv is excluded separately.
    """
    if not argv:
        return False
    first = Path(argv[0]).name
    if first in _ENTRY_NAMES:
        return True
    if first not in _INTERPRETERS:
        return False
    return any(Path(token).name in _ENTRY_NAMES for token in argv[1:1 + _ENTRY_ARGV_WINDOW])


def _pid_is_agent(pid: int, proc_root: Path, project_root: Path) -> bool:
    """Reject a recycled PID; a daemon child is identified by its multiprocessing spawn plus project cwd."""
    argv = _read_argv(pid, proc_root)
    if argv is None or not argv:
        # The record was written by the agent and the process is alive, but /proc gives nothing back.
        return True
    if _argv_is_agent(argv):
        return True
    if any("multiprocessing" in token for token in argv):
        cwd = _proc_cwd(pid, proc_root)
        return cwd is None or cwd == project_root.resolve()
    return False


def _live_agent_pids(pids: list[int], proc_root: Path, project_root: Path) -> list[int]:
    """Live agent processes behind runtime records; the preflight never writes such a record itself."""
    live: list[int] = []
    for pid in dict.fromkeys(pids):
        if pid <= 0 or pid == os.getpid() or not _pid_alive(pid):
            continue
        if _pid_is_agent(pid, proc_root, project_root):
            live.append(pid)
    return live


def _scan_host_agent_pids(proc_root: Path = Path("/proc")) -> tuple[list[int], str | None]:
    """Catch agent processes that left no runtime record behind (detached run, between --repeat)."""
    if not proc_root.is_dir():
        return [], f"process table is not readable: {proc_root}"
    try:
        entries = [entry.name for entry in proc_root.iterdir() if entry.name.isdigit()]
    except OSError as exc:
        return [], f"process table is not readable: {_sanitize(exc)}"
    found: list[int] = []
    for name in entries:
        pid = int(name)
        if pid == os.getpid() or not _pid_alive(pid):
            continue
        argv = _read_argv(pid, proc_root)
        if argv and _argv_is_agent(argv):
            found.append(pid)
    return found, None


def _repeat_from_argv(argv: object) -> int:
    tokens = [str(item) for item in argv] if isinstance(argv, list) else []
    for index, token in enumerate(tokens):
        if token in {"--repeat", "-x"} and index + 1 < len(tokens):
            try:
                return max(1, int(tokens[index + 1]))
            except ValueError:
                return 1
    return 1


def _record(source: str, label: str, *, pid: int | None = None, detail: str = "", age: float | None = None) -> dict:
    return {
        "source": source,
        "label": label,
        "pid": pid,
        "detail": _sanitize(detail),
        "age_seconds": None if age is None else round(age),
    }


def _json_object(path: Path) -> dict | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        return {"_error": _sanitize(exc)}
    return payload if isinstance(payload, dict) else {"_error": "record is not a JSON object"}


def _as_int(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _lock_records(locks_dir: Path, now: datetime, proc_root: Path, project_root: Path) -> tuple[list[dict], list[dict]]:
    active: list[dict] = []
    stale: list[dict] = []
    for path in sorted(locks_dir.glob("*.lock")):
        payload = _json_object(path)
        if payload is None:
            continue
        match = _LOCK_NAME_RE.fullmatch(path.name)
        label = f"schedule {match.group('schedule')}" if match else path.name
        if "_error" in payload:
            stale.append(_record("locks", label, detail=f"unreadable lock file: {payload['_error']}"))
            continue
        pids = [_as_int(payload.get(key)) for key in ("pid", "child_pid", "parent_pid")]
        age = _parse_timestamp(payload.get("started_at"), now)
        target = payload.get("target") or "?"
        live = _live_agent_pids([pid for pid in pids if pid > 0], proc_root, project_root)
        if live:
            active.append(
                _record(
                    "locks", label, pid=live[0],
                    detail=f"agent holds the run lock (target={target}, role={payload.get('owner_role') or 'foreground'})",
                    age=age,
                )
            )
        else:
            stale.append(
                _record(
                    "locks", label, pid=next((pid for pid in pids if pid > 0), None),
                    detail=f"lock left behind by an exited agent (target={target})", age=age,
                )
            )
    return active, stale


def _queue_records(
    queue_root: Path, now: datetime, proc_root: Path, project_root: Path
) -> tuple[list[dict], list[dict], list[dict], int]:
    active: list[dict] = []
    stale: list[dict] = []
    notes: list[dict] = []
    remaining_runs = 0
    for target_dir in sorted(path for path in queue_root.iterdir() if path.is_dir()) if queue_root.is_dir() else []:
        target = target_dir.name
        pending = len(list((target_dir / "pending").glob("*.json")))
        running = sorted((target_dir / "running").glob("*.json"))
        owner = _json_object(target_dir / "owner.json") or {}
        owner_pid = _as_int(owner.get("pid"))
        for path in running:
            payload = _json_object(path)
            if payload is None or "_error" in payload:
                continue
            try:
                completed = _as_int(payload.get("completed_runs"))
            except (TypeError, ValueError):
                completed = 0
            remaining_runs += max(0, _repeat_from_argv(payload.get("argv")) - completed)
        live_owner = _live_agent_pids([owner_pid], proc_root, project_root)
        summary = f"{len(running)} running and {pending} pending job(s), {remaining_runs} repeat run(s) left"
        if live_owner:
            active.append(
                _record(
                    "queue", f"target {target}", pid=live_owner[0],
                    detail=f"queue worker alive with {summary}",
                    age=_parse_timestamp(owner.get("started_at"), now),
                )
            )
        elif owner_pid or running:
            stale.append(
                _record("queue", f"target {target}", pid=owner_pid or None, detail=f"queue worker exited with {summary}")
            )
        elif pending:
            notes.append(_record("queue", f"target {target}", detail=f"{pending} job(s) waiting, no worker running"))
    return active, stale, notes, remaining_runs


def _pid_file_records(data_dir: Path, now: datetime, proc_root: Path, project_root: Path) -> tuple[list[dict], list[dict]]:
    active: list[dict] = []
    stale: list[dict] = []
    for path in sorted(data_dir.glob("dailyfx-agent-*.pid")):
        try:
            pid = _as_int(path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            continue
        if pid <= 0:
            continue
        metadata = _json_object(path.with_name(f"{path.name}.json")) or {}
        label = f"daemon {path.stem.removeprefix('dailyfx-agent-')}"
        age = _parse_timestamp(metadata.get("started_at"), now)
        live = _live_agent_pids([pid], proc_root, project_root)
        if live:
            active.append(
                _record(
                    "pid", label, pid=live[0],
                    detail=(
                        f"daemon alive (schedule={metadata.get('schedule_id', '?')}, "
                        f"target={metadata.get('target', '?')}, repeat={_as_int(metadata.get('repeat')) or 1})"
                    ),
                    age=age,
                )
            )
        else:
            reason = "PID file points at an exited process" if _pid_alive(pid) is False else "PID was recycled by another process"
            stale.append(_record("pid", label, pid=pid, detail=reason, age=age))
    return active, stale


def _service_states(stdout: str, service: str) -> list[str]:
    """States compose reports for one service; empty means no container was ever created for it."""
    states: list[str] = []
    for line in stdout.splitlines():
        name, _, state = line.partition("|")
        if name.strip() == service:
            states.append(state.strip().lower())
    return states


def _db_payload(
    *, compose_file: str, service: str, project_dir: Path, runner: Callable
) -> tuple[dict | None, str, str | None]:
    """(payload, state, error) where state is 'queried', 'absent' (no such container), 'stopped'
    (a container exists but is not running) or 'failed'."""
    try:
        listed = runner(
            ["docker", "compose", "-f", compose_file, "ps", "-a", "--format", _PS_FORMAT, service],
            cwd=str(project_dir), check=False, capture_output=True, text=True,
            timeout=_DEPLOY_COMPOSE_PS_TIMEOUT,
        )
    except Exception as exc:
        return None, "failed", f"cannot check whether {service} is running: {_sanitize(exc)}"
    if listed.returncode != 0:
        detail = _sanitize(listed.stderr or listed.stdout or f"exit code {listed.returncode}")
        return None, "failed", f"cannot check whether {service} is running: {detail}"
    rows = [line for line in (listed.stdout or "").splitlines() if line.strip()]
    if rows and not any("|" in line for line in rows):
        # Empty output means "no container"; output in some other shape means the state is unknown,
        # and an unknown state must never be reported as a service that is simply not there.
        return None, "failed", f"cannot check whether {service} is running: unexpected output from docker compose ps"
    states = _service_states(listed.stdout or "", service)
    if not states:
        return None, "absent", None
    if "running" not in states:
        # `up -d` starts this container, the probe cannot run against it, and the startup recovery
        # still owns every non-terminal row: a stopped api is an unreadable state, not an idle stack.
        detail = _sanitize(", ".join(sorted(set(states))))
        return None, "stopped", (
            f"{service} has a container that is not running (state={detail}); its backend tables were "
            "not read and starting it would run the stuck-task recovery"
        )

    try:
        probe = runner(
            ["docker", "compose", "-f", compose_file, "exec", "-T", service, "python", "-"],
            cwd=str(project_dir), input=_DB_PROBE_SCRIPT, check=False, capture_output=True,
            text=True, timeout=_DEPLOY_DB_PROBE_TIMEOUT,
        )
    except Exception as exc:
        return None, "failed", f"backend task query did not complete: {_sanitize(exc)}"
    if probe.returncode != 0:
        detail = _sanitize(probe.stderr or probe.stdout or f"exit code {probe.returncode}")
        return None, "failed", f"backend task query failed: {detail}"
    line = next((item for item in (probe.stdout or "").splitlines() if item.startswith(_PROBE_MARKER)), None)
    if line is None:
        return None, "failed", "backend task query returned no result"
    try:
        return json.loads(line[len(_PROBE_MARKER):]), "queried", None
    except json.JSONDecodeError as exc:
        return None, "failed", f"backend task query returned unreadable data: {_sanitize(exc)}"


def _db_records(payload: dict, now: datetime) -> tuple[list[dict], list[dict], int]:
    active: list[dict] = []
    stale: list[dict] = []
    queued = 0
    for row in payload.get("tasks") or []:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            stale.append(_record("db", "task row", detail="unexpected shape from the backend query"))
            continue
        task_id, status, worker_id, source, updated_at = row[:5]
        if status == "queued":
            queued += 1
            continue
        age = _parse_timestamp(updated_at, now)
        owner = "scheduler worker" if str(worker_id or "").startswith("scheduler-") else f"host CLI (source={source or '?'})"
        detail = f"status={status}, owned by {owner}"
        if age is None or age <= _DEPLOY_DB_ACTIVE_SECONDS:
            active.append(_record("db", f"task {task_id}", detail=detail, age=age))
        else:
            stale.append(_record("db", f"task {task_id}", detail=f"{detail}; startup recovery already owns it", age=age))
    for row in payload.get("history") or []:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        task_id, updated_at = row[:2]
        age = _parse_timestamp(updated_at, now)
        if age is None or age <= _DEPLOY_DB_ACTIVE_SECONDS:
            active.append(_record("db", f"history {task_id}", detail="status=RUNNING", age=age))
        else:
            stale.append(_record("db", f"history {task_id}", detail="status=RUNNING without an owner", age=age))
    return active, stale, queued


def run_deploy_preflight(
    *,
    project_dir: Path | str,
    compose_file: str = "docker-compose.yml",
    service: str = "api",
    data_dir: Path | None = None,
    proc_root: Path = Path("/proc"),
    runner: Callable = subprocess.run,
    now: datetime | None = None,
) -> dict:
    """Collect every host-visible signal of in-flight DailyFX work. Reads only, never writes."""
    moment = now or datetime.now(timezone.utc)
    root = Path(project_dir)
    data = Path(data_dir) if data_dir else root / "data"

    active: list[dict] = []
    stale: list[dict] = []
    notes: list[dict] = []
    errors: list[str] = []
    sources: dict[str, str] = {}
    remaining_runs = 0

    try:
        if not data.is_dir():
            raise OSError(f"data directory is not readable: {data.name}")
        lock_active, lock_stale = _lock_records(data / "locks", moment, proc_root, root)
        queue_active, queue_stale, queue_notes, remaining_runs = _queue_records(
            data / "agent-queues", moment, proc_root, root
        )
        pid_active, pid_stale = _pid_file_records(data, moment, proc_root, root)
        active.extend(lock_active)
        active.extend(queue_active)
        active.extend(pid_active)
        stale.extend(lock_stale)
        stale.extend(queue_stale)
        stale.extend(pid_stale)
        notes.extend(queue_notes)
        manifests = [path for path in data.glob("dailyfx-run-*.json") if path.is_file()]
        if manifests:
            notes.append(
                _record("runtime records", "temp manifests", detail=f"{len(manifests)} dailyfx-run-*.json file(s) in data/")
            )
        sources.update({"locks": "ok", "queue": "ok", "pid files": "ok"})
    except OSError as exc:
        errors.append(f"runtime records could not be read: {_sanitize(exc)}")
        sources["runtime records"] = "error"

    host_pids, proc_error = _scan_host_agent_pids(proc_root)
    if proc_error:
        errors.append(proc_error)
        sources["host processes"] = "error"
    else:
        sources["host processes"] = "ok"
        for pid in host_pids:
            if any(record.get("pid") == pid for record in active):
                continue
            active.append(_record("proc", f"agent pid {pid}", pid=pid, detail="alive without a live runtime record"))

    payload, state, probe_error = _db_payload(
        compose_file=compose_file, service=service, project_dir=root, runner=runner
    )
    queued_tasks = 0
    if state == "queried" and payload is not None:
        db_active, db_stale, queued_tasks = _db_records(payload, moment)
        active.extend(db_active)
        stale.extend(db_stale)
        sources[f"{service} database"] = "ok"
    elif state == "absent":
        notes.append(
            _record(
                "db", service,
                detail=(
                    f"{service} has no container in this compose project, so the backend tables were not read; "
                    "this decision rests on the host runtime records and the process table"
                ),
            )
        )
        sources[f"{service} database"] = "skipped"
    elif state == "stopped":
        errors.append(probe_error or f"{service} is not running and its backend tables could not be read")
        sources[f"{service} database"] = "error"
    else:
        errors.append(probe_error or "backend task query failed")
        sources[f"{service} database"] = "error"

    host_work = [record for record in active if record["source"] in HOST_SOURCES]
    orphan_rows = [record for record in active if record["source"] == "db"]
    if orphan_rows and not host_work and not errors:
        notes.append(
            _record(
                "db", "orphan guard",
                detail=(
                    f"{len(orphan_rows)} backend row(s) are still fresh but no host agent process was found; "
                    "the last run may be finishing"
                ),
            )
        )

    if errors:
        reason, exit_code = "control-error", EXIT_BLOCKED_CONTROL
    elif active:
        reason, exit_code = "active-work", EXIT_BLOCKED_ACTIVE
    else:
        reason, exit_code = "clean", EXIT_CLEAR

    return {
        "decision": "block" if errors or active else "proceed",
        "reason": reason,
        "exit_code": exit_code,
        "restart_allowed": not errors and not active,
        "active": active,
        "stale": stale,
        "notes": notes,
        "errors": errors,
        "sources": sources,
        "active_count": len(active),
        "stale_count": len(stale),
        "host_agent_processes": len(host_pids),
        "remaining_repeat_runs": remaining_runs,
        "queued_backend_tasks": queued_tasks,
        "active_window_seconds": int(_DEPLOY_DB_ACTIVE_SECONDS),
        "checked_at": moment.isoformat(timespec="seconds"),
    }


def _print_report(report: dict) -> None:
    if report["reason"] == "clean":
        print("deploy preflight: PROCEED — no DailyFX work in flight, a restart interrupts nothing")
        if any(state == "skipped" for state in report["sources"].values()):
            print("  caveat: a source could not be read, so the verdict rests on the remaining ones")
    elif report["reason"] == "control-error":
        print(
            f"deploy preflight: BLOCKED — the check could not be completed "
            f"({len(report['errors'])} error(s)), restart refused"
        )
    else:
        print(f"deploy preflight: BLOCKED — {report['active_count']} active work item(s), restart would interrupt them")

    def dump(title: str, rows: list[dict]) -> None:
        if not rows:
            return
        print(f"  {title}:")
        for row in rows:
            suffix = f" (pid={row['pid']})" if row["pid"] else ""
            age = "" if row["age_seconds"] is None else f", age {row['age_seconds']}s"
            print(f"    - [{row['source']}] {row['label']}: {row['detail']}{suffix}{age}")

    dump("active", report["active"])
    dump("stale (not blocking)", report["stale"])
    dump("notes", report["notes"])
    for error in report["errors"]:
        sys.stderr.write(f"  error: {error}\n")
    if report["decision"] == "block":
        sys.stderr.write("  next: wait for the run to finish, or pass --force to redeploy anyway\n")


def handle_preflight_deploy(args) -> int:
    report = run_deploy_preflight(
        project_dir=Path(args.project_dir),
        compose_file=args.compose_file,
        service=args.service,
        runner=subprocess.run,
    )
    if getattr(args, "json_status", False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_report(report)
    return int(report["exit_code"])
