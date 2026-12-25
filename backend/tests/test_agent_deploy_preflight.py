"""Offline regression tests for the guarded deployment path (dailyfx_agent.deploy_guard).

Everything here is read-only: temporary data directories, stubbed docker calls, and short-lived
child processes. No container is restarted and no repository data is touched.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dailyfx_agent  # noqa: E402
from dailyfx_agent.deploy_guard import (  # noqa: E402
    EXIT_BLOCKED_ACTIVE,
    EXIT_BLOCKED_CONTROL,
    EXIT_CLEAR,
    _argv_is_agent,
    run_deploy_preflight,
)

AGENT_STUB = "#!/usr/bin/env python3\nimport time\n\ntime.sleep(120)\n"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(seconds_ago: float) -> str:
    return (_now() - timedelta(seconds=seconds_ago)).isoformat(timespec="seconds")


def _sources(report: dict, source: str) -> list[dict]:
    return [record for record in report["active"] + report["stale"] if record["source"] == source]


@pytest.fixture
def live_agent_pid(tmp_path):
    """A real process whose argv looks like a host CLI run, so /proc and os.kill agree."""
    script = tmp_path / "dailyfx-agent"
    script.write_text(AGENT_STUB, encoding="utf-8")
    script.chmod(0o755)
    proc = subprocess.Popen(
        [sys.executable, str(script), "--schedule-id", "7", "--target", "agy"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    yield proc.pid
    proc.terminate()
    proc.wait(timeout=10)


def _exited_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=20)
    return proc.pid


def _fake_docker(
    *, service_state="running", tasks=None, history=None, ps_rc=0, probe_rc=0, probe_stderr=""
):
    """Stand in for the two docker compose calls the preflight makes; no daemon is contacted.

    ``service_state`` mirrors the row that ``docker compose ps -a --format`` reports for the api
    service; None means the project has no container for that service at all.
    """
    calls: list[list[str]] = []
    payload = {"tasks": tasks or [], "history": history or []}

    def runner(command, **kwargs):
        calls.append(list(command))
        if "ps" in command:
            stdout = f"api|{service_state}\n" if service_state and ps_rc == 0 else ""
            return subprocess.CompletedProcess(command, ps_rc, stdout=stdout, stderr="network unreachable" if ps_rc else "")
        if probe_rc:
            return subprocess.CompletedProcess(command, probe_rc, stdout="", stderr=probe_stderr)
        return subprocess.CompletedProcess(command, 0, stdout=f"DAILYFX_PREFLIGHT_JSON={json.dumps(payload)}\n", stderr="")

    runner.calls = calls
    return runner


def test_live_host_cli_blocks_restart_even_when_scheduler_counter_is_zero(tmp_path, live_agent_pid):
    """The 0.25.0 redeploy read active_tasks_count: 0 while cli-s7-7e84004b was mid-run; that must block."""
    locks = tmp_path / "data" / "locks"
    locks.mkdir(parents=True)
    (locks / "dailyfx-s7.lock").write_text(
        json.dumps(
            {
                "pid": live_agent_pid, "parent_pid": live_agent_pid, "child_pid": None,
                "owner_role": "foreground", "started_at": _iso(40), "target": "agy",
            }
        ),
        encoding="utf-8",
    )
    report = run_deploy_preflight(project_dir=tmp_path, proc_root=Path("/proc"), runner=_fake_docker(tasks=[]))

    assert report["decision"] == "block"
    assert report["reason"] == "active-work"
    assert report["exit_code"] == EXIT_BLOCKED_ACTIVE
    assert report["restart_allowed"] is False
    held = [record for record in report["active"] if record["source"] == "locks"]
    assert held and held[0]["label"] == "schedule 7"
    assert held[0]["pid"] == live_agent_pid
    # The scheduler-side view stays empty in this scenario, which is exactly the blind spot.
    assert report["queued_backend_tasks"] == 0


def test_repeat_batch_blocks_between_iterations(tmp_path, live_agent_pid):
    queue = tmp_path / "data" / "agent-queues" / "agy"
    (queue / "running").mkdir(parents=True)
    (queue / "pending").mkdir(parents=True)
    (queue / "owner.json").write_text(
        json.dumps({"pid": live_agent_pid, "target": "agy", "job_id": "job-1", "started_at": _iso(600)}),
        encoding="utf-8",
    )
    (queue / "running" / "111-job-1.json").write_text(
        json.dumps({"job_id": "job-1", "argv": ["--schedule-id", "7", "-x", "5"], "completed_runs": 2}),
        encoding="utf-8",
    )

    report = run_deploy_preflight(project_dir=tmp_path, runner=_fake_docker(tasks=[]))

    assert report["decision"] == "block"
    assert report["remaining_repeat_runs"] == 3
    owner = _sources(report, "queue")
    assert owner and "repeat run(s) left" in owner[0]["detail"]


def test_daemon_run_recorded_only_by_pid_file_blocks(tmp_path, live_agent_pid):
    data = tmp_path / "data"
    data.mkdir()
    (data / "dailyfx-agent-agy.pid").write_text(f"{live_agent_pid}\n", encoding="utf-8")
    (data / "dailyfx-agent-agy.pid.json").write_text(
        json.dumps({"pid": live_agent_pid, "schedule_id": 7, "target": "agy", "repeat": 4, "started_at": _iso(90)}),
        encoding="utf-8",
    )

    report = run_deploy_preflight(project_dir=tmp_path, runner=_fake_docker(tasks=[]))

    assert report["decision"] == "block"
    daemon = [record for record in report["active"] if record["source"] == "pid"]
    assert daemon and "repeat=4" in daemon[0]["detail"]


def test_agent_process_without_any_runtime_record_blocks(tmp_path, live_agent_pid):
    (tmp_path / "data").mkdir()

    report = run_deploy_preflight(project_dir=tmp_path, runner=_fake_docker(tasks=[]))

    assert report["decision"] == "block"
    assert report["active"][0]["source"] == "proc"
    assert report["host_agent_processes"] >= 1


def test_dead_runtime_records_are_stale_and_allow_restart(tmp_path):
    data = tmp_path / "data"
    (data / "locks").mkdir(parents=True)
    (data / "agent-queues" / "agy" / "running").mkdir(parents=True)
    dead = _exited_pid()
    (data / "locks" / "dailyfx-s7.lock").write_text(
        json.dumps({"pid": dead, "owner_role": "foreground", "started_at": _iso(30), "target": "agy"}), encoding="utf-8"
    )
    (data / "agent-queues" / "agy" / "owner.json").write_text(
        json.dumps({"pid": dead, "target": "agy", "job_id": "job-9", "started_at": _iso(30)}), encoding="utf-8"
    )
    (data / "agent-queues" / "agy" / "running" / "222-job-9.json").write_text(
        json.dumps({"job_id": "job-9", "argv": ["-x", "2"], "completed_runs": 0}), encoding="utf-8"
    )
    (data / "dailyfx-agent-codex.pid").write_text(f"{dead}\n", encoding="utf-8")

    report = run_deploy_preflight(project_dir=tmp_path, runner=_fake_docker(tasks=[]))

    assert report["decision"] == "proceed"
    assert report["reason"] == "clean"
    assert report["exit_code"] == EXIT_CLEAR
    assert report["restart_allowed"] is True
    assert {record["source"] for record in report["stale"]} == {"locks", "queue", "pid"}


def test_fresh_backend_row_blocks_and_flags_a_missing_host_owner(tmp_path):
    (tmp_path / "data").mkdir()
    tasks = [["cli-s7-7e84004b", "running", None, "MANUAL", _iso(25)]]
    history = [["cli-s7-7e84004b", _iso(25)]]

    report = run_deploy_preflight(project_dir=tmp_path, runner=_fake_docker(tasks=tasks, history=history))

    assert report["decision"] == "block"
    assert report["reason"] == "active-work"
    assert any(record["source"] == "db" for record in report["active"])
    assert any("no host agent process" in note["detail"] for note in report["notes"])


def test_scheduler_owned_running_row_blocks(tmp_path):
    (tmp_path / "data").mkdir()
    tasks = [["sched-s3-1a2b3c4d", "running", "scheduler-412", "schedule", _iso(12)]]

    report = run_deploy_preflight(project_dir=tmp_path, runner=_fake_docker(tasks=tasks))

    assert report["decision"] == "block"
    assert report["reason"] == "active-work"
    row = _sources(report, "db")[0]
    assert "scheduler worker" in row["detail"]


def test_old_backend_rows_are_reported_as_stale_without_blocking(tmp_path):
    (tmp_path / "data").mkdir()
    tasks = [["cli-s7-old00001", "running", None, "MANUAL", _iso(7200)]]
    queued = [["cli-s7-q0000002", "queued", None, "run_now", _iso(3600)]]

    report = run_deploy_preflight(project_dir=tmp_path, runner=_fake_docker(tasks=tasks + queued))

    assert report["decision"] == "proceed"
    assert report["queued_backend_tasks"] == 1
    assert _sources(report, "db")
    assert "startup recovery" in _sources(report, "db")[0]["detail"]


def test_unparsable_row_timestamp_is_treated_as_active(tmp_path):
    (tmp_path / "data").mkdir()
    tasks = [["cli-s7-weird001", "running", None, "MANUAL", "not-a-time"]]

    report = run_deploy_preflight(project_dir=tmp_path, runner=_fake_docker(tasks=tasks))

    assert report["decision"] == "block"
    assert report["reason"] == "active-work"


def test_control_error_blocks_restart(tmp_path):
    (tmp_path / "data").mkdir()
    runner = _fake_docker(ps_rc=1)

    report = run_deploy_preflight(project_dir=tmp_path, runner=runner)

    assert report["decision"] == "block"
    assert report["reason"] == "control-error"
    assert report["exit_code"] == EXIT_BLOCKED_CONTROL
    assert report["restart_allowed"] is False
    assert report["errors"] and "cannot check whether api is running" in report["errors"][0]


def test_probe_failure_and_unreadable_records_are_control_errors(tmp_path):
    (tmp_path / "data").mkdir()
    secret_stderr = (
        "Traceback: could not connect to "
        "postgresql+psycopg://dailyfx:UltraSecretPass@postgres:5432/dailyfx api_key=sk-ABCDEFGHIJKLMNOP"
    )
    report = run_deploy_preflight(
        project_dir=tmp_path,
        runner=_fake_docker(probe_rc=1, probe_stderr=secret_stderr),
    )
    assert report["reason"] == "control-error"
    assert report["sources"]["api database"] == "error"
    assert "UltraSecretPass" not in json.dumps(report)
    assert "sk-ABCDEFGHIJKLMNOP" not in json.dumps(report)
    assert "***@" in next(error for error in report["errors"] if "backend task query" in error)

    missing_data = run_deploy_preflight(project_dir=tmp_path / "nowhere", runner=_fake_docker())
    assert missing_data["reason"] == "control-error"
    assert "data directory" in missing_data["errors"][0]


def test_unreadable_probe_output_is_a_control_error(tmp_path):
    (tmp_path / "data").mkdir()

    def runner(command, **kwargs):
        if "ps" in command:
            return subprocess.CompletedProcess(command, 0, stdout="api|running\n", stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="scheduler said hello\n", stderr="")

    report = run_deploy_preflight(project_dir=tmp_path, runner=runner)
    assert report["reason"] == "control-error"
    assert "returned no result" in report["errors"][0]


def test_unparsable_compose_output_is_not_read_as_an_absent_service(tmp_path):
    """An empty `ps` answer means no container; an answer in another shape means the state is unknown."""
    (tmp_path / "data").mkdir()
    calls: list[list[str]] = []

    def runner(command, **kwargs):
        calls.append(list(command))
        if "ps" in command:
            return subprocess.CompletedProcess(command, 0, stdout="abc123\n", stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="DAILYFX_PREFLIGHT_JSON={}\n", stderr="")

    report = run_deploy_preflight(project_dir=tmp_path, runner=runner)

    assert report["reason"] == "control-error"
    assert report["sources"]["api database"] == "error"
    assert "unexpected output from docker compose ps" in report["errors"][0]
    assert not any("exec" in call for call in calls)


def test_compose_project_without_an_api_container_skips_the_database_check(tmp_path):
    """A service that was never created has no rows to interrupt, but the skip must be stated honestly."""
    (tmp_path / "data").mkdir()

    report = run_deploy_preflight(project_dir=tmp_path, runner=_fake_docker(service_state=None))

    assert report["decision"] == "proceed"
    assert report["sources"]["api database"] == "skipped"
    assert any("no container in this compose project" in note["detail"] for note in report["notes"])
    assert not any("no backend work can be interrupted" in note["detail"] for note in report["notes"])


def test_stopped_api_container_is_a_control_error_and_is_not_probed(tmp_path):
    """`compose ps -q` hides stopped containers, so an exited api used to read as an idle stack that
    this very deploy would start — and its startup recovery owns every non-terminal backend row."""
    (tmp_path / "data").mkdir()
    runner = _fake_docker(service_state="exited")

    report = run_deploy_preflight(project_dir=tmp_path, runner=runner)

    assert report["decision"] == "block"
    assert report["reason"] == "control-error"
    assert report["exit_code"] == EXIT_BLOCKED_CONTROL
    assert report["restart_allowed"] is False
    assert report["sources"]["api database"] == "error"
    assert "state=exited" in report["errors"][0]
    assert "stuck-task recovery" in report["errors"][0]
    assert [call for call in runner.calls if "exec" in call] == []


def test_unusable_docker_cli_is_a_control_error_rather_than_an_absent_service(tmp_path):
    """A missing binary or unreachable daemon must not fall into the 'no container' branch."""
    (tmp_path / "data").mkdir()

    def runner(command, **kwargs):
        raise FileNotFoundError("docker: command not found")

    report = run_deploy_preflight(project_dir=tmp_path, runner=runner)

    assert report["reason"] == "control-error"
    assert report["sources"]["api database"] == "error"
    assert report["exit_code"] == EXIT_BLOCKED_CONTROL


def test_pending_queue_without_worker_does_not_block(tmp_path):
    pending = tmp_path / "data" / "agent-queues" / "agy" / "pending"
    pending.mkdir(parents=True)
    for index in range(2):
        (pending / f"33{index}-job.json").write_text(
            json.dumps({"job_id": f"job-{index}", "argv": ["--schedule-id", "7"]}), encoding="utf-8"
        )

    report = run_deploy_preflight(project_dir=tmp_path, runner=_fake_docker(tasks=[]))

    assert report["decision"] == "proceed"
    assert any("waiting, no worker running" in note["detail"] for note in report["notes"])


def test_preflight_reads_processes_only_from_the_proc_view(tmp_path):
    """A wrapper that only mentions the agent must not look like a run; the agent itself must."""
    assert _argv_is_agent([sys.executable, "/opt/dailyFX/dailyfx-agent", "--schedule-id", "7"]) is True
    assert _argv_is_agent(["./dailyfx-agent", "--schedule-id", "7"]) is True
    assert _argv_is_agent(["python3", "-m", "dailyfx_agent", "--status"]) is True
    assert _argv_is_agent(["timeout", "180", "./dailyfx-agent", "--preflight-deploy"]) is False
    assert _argv_is_agent(["bash", "-c", "./dailyfx-agent --schedule-id 7 -x 5"]) is False
    assert _argv_is_agent(["tail", "-f", "data/logs/agent/dailyfx-agent-agy.log"]) is False
    assert _argv_is_agent(["docker", "compose", "-f", "docker-compose.yml", "exec", "-T", "api", "python", "-"]) is False


def test_proc_root_without_process_table_is_a_control_error(tmp_path):
    (tmp_path / "data").mkdir()

    report = run_deploy_preflight(
        project_dir=tmp_path,
        proc_root=tmp_path / "missing-proc",
        runner=_fake_docker(tasks=[]),
    )

    assert report["reason"] == "control-error"
    assert report["sources"]["host processes"] == "error"


def test_preflight_never_prints_argv_prompts_or_dsn_secrets(tmp_path, tmp_path_factory):
    """The agent argv carries the augmented prompt; the report must only carry pid and labels."""
    work = tmp_path_factory.mktemp("private")
    script = work / "dailyfx-agent"
    script.write_text(AGENT_STUB, encoding="utf-8")
    script.chmod(0o755)
    proc = subprocess.Popen(
        [sys.executable, str(script), "--prompt", "PERSONAL-PROMPT-LEAK-CHECK", "api_key=sk-NESTEDSECRET123"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        locks = tmp_path / "data" / "locks"
        locks.mkdir(parents=True)
        (locks / "dailyfx-s7.lock").write_text(
            json.dumps(
                {
                    "pid": proc.pid, "owner_role": "foreground", "target": "agy",
                    "started_at": _iso(10),
                    "argv": "PERSONAL-PROMPT-LEAK-CHECK",
                }
            ),
            encoding="utf-8",
        )
        rendered = json.dumps(
            run_deploy_preflight(
                project_dir=tmp_path,
                runner=_fake_docker(
                    probe_rc=1,
                    probe_stderr="DATABASE_URL=postgresql+psycopg://dailyfx:UltraSecretPass@postgres:5432/dailyfx",
                ),
            )
        )
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    assert "PERSONAL-PROMPT-LEAK-CHECK" not in rendered
    assert "sk-NESTEDSECRET123" not in rendered
    assert "UltraSecretPass" not in rendered


def test_preflight_does_not_write_anything(tmp_path, live_agent_pid):
    data = tmp_path / "data"
    (data / "locks").mkdir(parents=True)
    (data / "locks" / "dailyfx-s7.lock").write_text(
        json.dumps({"pid": live_agent_pid, "target": "agy", "started_at": _iso(10)}), encoding="utf-8"
    )
    (data / "dailyfx-run-aaaa1111.json").write_text("{}", encoding="utf-8")
    before = {path.name: (path.stat().st_mtime_ns, path.read_bytes()) for path in sorted(data.rglob("*")) if path.is_file()}
    before_names = {path.name for path in data.rglob("*")}

    report = run_deploy_preflight(project_dir=tmp_path, runner=_fake_docker(tasks=[]))

    assert report["decision"] == "block"
    assert {path.name: (path.stat().st_mtime_ns, path.read_bytes()) for path in sorted(data.rglob("*")) if path.is_file()} == before
    assert {path.name for path in data.rglob("*")} == before_names


def test_cli_command_mode_reports_json_and_exit_codes(tmp_path, monkeypatch, capsys):
    """./dailyfx-agent --preflight-deploy must stay a standalone command mode (no schedule needed)."""
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(subprocess, "run", _fake_docker(tasks=[]))

    assert dailyfx_agent.main(["--preflight-deploy", "--project-dir", str(tmp_path), "--json-status"]) == EXIT_CLEAR
    payload = json.loads(capsys.readouterr().out)
    assert payload["decision"] == "proceed"
    assert payload["exit_code"] == EXIT_CLEAR
    assert payload["sources"]["api database"] == "ok"

    monkeypatch.setattr(subprocess, "run", _fake_docker(ps_rc=1))
    assert dailyfx_agent.main(["--preflight-deploy", "--project-dir", str(tmp_path), "--json-status"]) == EXIT_BLOCKED_CONTROL
    assert json.loads(capsys.readouterr().out)["reason"] == "control-error"


def test_text_report_names_the_verdict_and_the_next_step(tmp_path, live_agent_pid, capsys, monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_docker(tasks=[]))
    locks = tmp_path / "data" / "locks"
    locks.mkdir(parents=True)
    (locks / "dailyfx-s7.lock").write_text(
        json.dumps({"pid": live_agent_pid, "target": "agy", "owner_role": "foreground", "started_at": _iso(5)}),
        encoding="utf-8",
    )

    exit_code = dailyfx_agent.main(["--preflight-deploy", "--project-dir", str(tmp_path)])

    printed = capsys.readouterr()
    assert exit_code == EXIT_BLOCKED_ACTIVE
    assert "BLOCKED" in printed.out
    assert "schedule 7" in printed.out
    assert "--force" in printed.err


def test_deploy_script_runs_the_preflight_before_touching_docker():
    script = ROOT / "scripts" / "deploy.sh"
    assert script.is_file() and (script.stat().st_mode & 0o111), "scripts/deploy.sh must exist and be executable"
    body = script.read_text(encoding="utf-8")
    assert "--preflight-deploy" in body
    assert "deploy aborted" in body
    assert "build" in body and "up -d" in body
    # The guard has to run before any docker command in the script body.
    assert body.index("--preflight-deploy") < body.index("docker compose -f \"${COMPOSE_FILE}\" build")
    assert subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True).returncode == 0


def _run_deploy_sandbox(tmp_path, preflight_codes, *, args=(), name="run"):
    """Run the real wrapper against a throwaway project whose dailyfx-agent and docker are stubs.

    Returns the completed process plus the preflight and docker call lines the stubs recorded.
    """
    sandbox = tmp_path / name
    scripts = sandbox / "project" / "scripts"
    scripts.mkdir(parents=True)
    binaries = sandbox / "bin"
    binaries.mkdir()
    script = scripts / "deploy.sh"
    shutil.copyfile(ROOT / "scripts" / "deploy.sh", script)
    calls = sandbox / "calls.log"
    counter = sandbox / "count"
    calls.write_text("", encoding="utf-8")
    counter.write_text("0", encoding="utf-8")

    branches = "".join(f"{index + 1}) exit {code} ;; " for index, code in enumerate(preflight_codes))
    agent = sandbox / "project" / "dailyfx-agent"
    agent.write_text(
        "#!/usr/bin/env bash\n"
        f'n=$(cat "{counter}")\n'
        "n=$((n + 1))\n"
        f'echo "$n" > "{counter}"\n'
        f'echo "preflight $n $*" >> "{calls}"\n'
        f'case "$n" in {branches}*) exit 0 ;; esac\n',
        encoding="utf-8",
    )
    agent.chmod(0o755)
    docker = binaries / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "docker $*" >> "{calls}"\n'
        'echo \'{"status":"ok"}\'\n',
        encoding="utf-8",
    )
    docker.chmod(0o755)
    result = subprocess.run(
        ["bash", str(script), *args],
        capture_output=True,
        text=True,
        env=dict(os.environ, PATH=f"{binaries}{os.pathsep}{os.environ['PATH']}"),
        timeout=120,
    )
    lines = calls.read_text(encoding="utf-8").splitlines()
    preflights = [line for line in lines if line.startswith("preflight")]
    dockers = [line for line in lines if line.startswith("docker")]
    return result, preflights, dockers


def test_deploy_script_aborts_before_the_build_when_the_first_check_blocks(tmp_path):
    result, preflights, dockers = _run_deploy_sandbox(tmp_path, [3])

    assert result.returncode == EXIT_BLOCKED_ACTIVE
    assert len(preflights) == 1
    assert dockers == []
    assert "no image was built and no container was restarted" in result.stderr
    assert "the images were built" not in result.stderr


def test_deploy_script_rechecks_after_the_build_and_never_restarts(tmp_path):
    """A run can start while the images build, so the post-build verdict is what gates `up -d`."""
    result, preflights, dockers = _run_deploy_sandbox(tmp_path, [0, 3])

    assert result.returncode == EXIT_BLOCKED_ACTIVE
    assert len(preflights) == 2
    assert "docker compose -f docker-compose.yml build api web" in dockers
    assert not any("up -d" in line for line in dockers)
    # The build did run, so the abort message may not claim nothing was built.
    assert "the images were built but no container was restarted" in result.stderr
    assert "no image was built" not in result.stderr


def test_deploy_script_restarts_only_when_both_checks_clear(tmp_path):
    result, preflights, dockers = _run_deploy_sandbox(tmp_path, [0, 0])

    assert result.returncode == 0
    assert len(preflights) == 2
    assert "docker compose -f docker-compose.yml up -d api web" in dockers


def test_deploy_script_does_not_recheck_when_nothing_was_built(tmp_path):
    """`--no-build` leaves no window between the verdict and the restart, so one check is enough."""
    result, preflights, dockers = _run_deploy_sandbox(tmp_path, [0], args=("--no-build",))

    assert result.returncode == 0
    assert len(preflights) == 1
    assert not any("build" in line for line in dockers)
    assert "docker compose -f docker-compose.yml up -d api web" in dockers


def test_deploy_script_force_overrides_the_post_build_block(tmp_path):
    result, preflights, dockers = _run_deploy_sandbox(tmp_path, [0, 4], args=("--force",))

    assert result.returncode == 0
    assert len(preflights) == 2
    assert "--force overrides post-build preflight exit 4" in result.stderr
    assert "docker compose -f docker-compose.yml up -d api web" in dockers


def test_deployment_docs_point_at_the_guarded_script():
    self_hosting = (ROOT / "docs" / "self-hosting.md").read_text(encoding="utf-8")
    agents_doc = (ROOT / "docs" / "dailyfx-agent.md").read_text(encoding="utf-8")
    contributing = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "scripts/deploy.sh" in self_hosting
    assert "scripts/deploy.sh" in contributing
    assert "--preflight-deploy" in agents_doc
