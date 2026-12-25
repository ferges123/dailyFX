from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from io import BytesIO
from pathlib import Path
from subprocess import CompletedProcess

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dailyfx_agent  # noqa: E402
from dailyfx_agent.config import (  # noqa: E402
    _DEFAULT_TARGET_TIMEOUT_SECONDS,
    _TARGET_RETRY_DELAYS_SECONDS,
    _TARGET_RETRY_MIN_REMAINING_SECONDS,
)
from dailyfx_agent.workflow import (  # noqa: E402
    _provider_failure,
    _reset_iteration_status,
    _retry_delay,
)

# Verbatim shape of the agy transcript that failed for task cli-s7-60afedbd.
CAPACITY_LINE = (
    "`Unavailable (HTTP 503): No capacity available for model "
    "gemini-nano-banana-3 on the server`"
)
PERMANENT_LINE = "Error: HTTP 401 Unauthorized: invalid API key provided for this account"
HOST_METADATA = {
    "title": "Updated Title",
    "summary": "Updated final image summary.",
    "tags": ["tag1", "tag2", "tag3"],
    "metadata_source": "host_agent_final_vision",
}


def _png_bytes(color=(12, 34, 56)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (8, 8), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _manifest(task_id: str) -> dict[str, object]:
    return {
        "task_id": task_id,
        "schedule_id": 7,
        "status": "PENDING_REVIEW",
        "generation_type": "ai_claymation",
        "title": "Initial",
        "summary": "Use the image.",
        "prompt": "Use the image.",
        "source_image_path": f"/data/results/{task_id}.input.png",
        "output_path": f"/data/results/{task_id}.png",
        "source_asset_id": "asset-1",
        "target": "agy",
        "config_json": {"existing": True},
        "tags": ["old1", "old2", "old3"],
    }


def _update_manifest_like_agent(manifest_path: Path) -> None:
    """Real host agents merge metadata into the manifest, keeping technical keys."""
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload.update(HOST_METADATA)
    manifest_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _seed_foreign_brain_image(tmp_path) -> Path:
    """Generated image belonging to a different task: strict recovery must not attach it."""
    generated_root = tmp_path / ".gemini" / "antigravity-cli" / "brain" / "session-1"
    generated_root.mkdir(parents=True)
    image_path = generated_root / "cli-s7-c860fae0_pixel_rpg.jpg"
    image_path.write_bytes(_png_bytes())
    future = time.time() + 100
    os.utime(image_path, (future, future))
    return image_path


def _install_backend(monkeypatch, tmp_path, manifests: list[dict[str, object]]):
    prepared: list[list[str]] = []
    finalized: list[str] = []

    def fake_run(command, **kwargs):
        if "prepare-host" in command:
            prepared.append(list(command))
            return CompletedProcess(
                command, 0, stdout=json.dumps(manifests[len(prepared) - 1]), stderr=""
            )
        if "finalize-host" in command:
            finalized.append(str(command[-1]))
            return CompletedProcess(command, 0, stdout="", stderr="")
        return CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr("dailyfx_agent.locks.LOCKS_DIR", tmp_path / "locks")
    return prepared, finalized


def _install_target(monkeypatch, transcripts: list[object], returncodes: list[int] | None = None):
    """Stubs the target invocation offline and records attempts, timeouts and backoff sleeps."""
    attempts: list[dict[str, object]] = []
    sleeps: list[float] = []
    codes = returncodes or [0] * len(transcripts)

    def fake_spinner(command, *, prompt, task_id, labels, timeout=None, daemon_mode=False):
        index = len(attempts)
        attempts.append({"command": list(command), "timeout": timeout, "task_id": task_id})
        transcript = transcripts[min(index, len(transcripts) - 1)]
        if callable(transcript):
            transcript = transcript(Path(command[-1])) or "done"
        return CompletedProcess(command, codes[min(index, len(codes) - 1)], stdout=str(transcript), stderr=""), None

    monkeypatch.setattr("dailyfx_agent.workflow.time.sleep", lambda delay: sleeps.append(delay))
    monkeypatch.setattr("dailyfx_agent.runner._run_target_with_spinner", fake_spinner)
    return attempts, sleeps


def _status_of(stdout: str) -> dict[str, object]:
    return json.loads(stdout[stdout.index("{"):])


def _agent_main(tmp_path, *extra: str) -> int:
    return dailyfx_agent.main(
        [
            "--schedule-id", "7", "--target", "agy",
            "--project-dir", str(tmp_path), "--json-status",
            "--agy-command-template", "exec --manifest {manifest_path}",
            *extra,
        ]
    )


def test_provider_failure_detects_capacity_503_as_transient():
    failure = _provider_failure(
        "Source Vision — ukończone.\n"
        f"- **Image Generation** — niepowodzenie: {CAPACITY_LINE}\n"
        "Final Vision — pominięte."
    )
    assert failure is not None
    detail, permanent = failure
    assert permanent is False
    assert "HTTP 503" in detail
    assert "No capacity available" in detail


def test_provider_failure_detects_localized_capacity_phrasing():
    failure = _provider_failure("Błąd: serwer zwrócił brak pojemności dla modelu.")
    assert failure is not None
    assert failure[1] is False


def test_provider_failure_marks_auth_and_quota_errors_permanent():
    assert _provider_failure(PERMANENT_LINE)[1] is True
    assert _provider_failure("Error: quota exceeded, top up billing to continue")[1] is True
    assert _provider_failure("Error: model gemini-nano-banana-3 not found")[1] is True


def test_provider_failure_ignores_successful_transcript():
    assert _provider_failure("Zapisano cli-s1-abc123.png (82 KB)\nManifest zaktualizowany.") is None


def test_provider_failure_redacts_secrets_and_truncates():
    detail = _provider_failure(
        "Error: request failed with HTTP 503 using api_key=sk-ABCDEFGHIJKLMNOP " + "x" * 400
    )[0]
    assert "sk-ABCDEFGHIJKLMNOP" not in detail
    assert "[redacted]" in detail
    assert len(detail) <= 300


def test_retry_delay_is_bounded_increasing_and_skips_permanent_errors():
    transient = ("HTTP 503 no capacity available", False)
    deadline = time.time() + 10_000
    assert _TARGET_RETRY_DELAYS_SECONDS == (30.0, 90.0, 180.0)
    assert list(_TARGET_RETRY_DELAYS_SECONDS) == sorted(set(_TARGET_RETRY_DELAYS_SECONDS))
    assert _retry_delay(transient, 1, deadline, result_exists=False) == 30.0
    assert _retry_delay(transient, 2, deadline, result_exists=False) == 90.0
    assert _retry_delay(transient, 3, deadline, result_exists=False) == 180.0
    assert _retry_delay(transient, 4, deadline, result_exists=False) is None
    assert _retry_delay(transient, 1, deadline, result_exists=True) is None
    assert _retry_delay(("HTTP 401 unauthorized", True), 1, deadline, result_exists=False) is None
    assert _retry_delay(None, 1, deadline, result_exists=False) is None
    tight_deadline = time.time() + _TARGET_RETRY_MIN_REMAINING_SECONDS - 1
    assert _retry_delay(transient, 1, tight_deadline, result_exists=False) is None


def test_default_timeout_budget_fits_the_whole_retry_ladder():
    """Four agy attempts plus 300 s of waiting must fit the shipped --timeout default."""
    attempts = len(_TARGET_RETRY_DELAYS_SECONDS) + 1
    assert _DEFAULT_TARGET_TIMEOUT_SECONDS == 600
    assert _TARGET_RETRY_MIN_REMAINING_SECONDS <= 60
    # Every retry decision needs the delay plus this much remaining run time, so the shortest
    # ladder that can still be fully used is: sum(delays) + attempts * min_remaining.
    assert sum(_TARGET_RETRY_DELAYS_SECONDS) + attempts * _TARGET_RETRY_MIN_REMAINING_SECONDS <= (
        _DEFAULT_TARGET_TIMEOUT_SECONDS
    )
    # Observed agy attempts ran ~51-68 s (task cli-s7-7e84004b), so the ladder is usable in practice.
    assert _DEFAULT_TARGET_TIMEOUT_SECONDS - sum(_TARGET_RETRY_DELAYS_SECONDS) >= attempts * 70


def test_retry_ladder_spans_the_capacity_outage_length_that_defeated_the_old_policy():
    """The 0.25.0 run failed inside 105 s of waiting; a provider outage cleared after ~5 min."""
    assert sum(_TARGET_RETRY_DELAYS_SECONDS) >= 240
    assert max(_TARGET_RETRY_DELAYS_SECONDS) >= 180


def test_reset_iteration_status_clears_previous_task_result():
    status_data = {
        "schedule_id": 7,
        "target": "agy",
        "model": None,
        "task_id": "cli-s7-c860fae0",
        "stage": "completed",
        "manifest_path": "/opt/dailyFX/data/dailyfx-run-f477c291.json",
        "source_image_path": "/opt/dailyFX/data/results/cli-s7-c860fae0.input.png",
        "output_path": "/opt/dailyFX/data/results/cli-s7-c860fae0.png",
        "target_log_path": "/opt/dailyFX/data/logs/agent/old.log",
        "provider_error": "Unavailable (HTTP 503): No capacity available",
        "target_attempts": 1,
        "recovery_attempted": True,
        "recovered_from": "/brain/cli-s7-c860fae0.jpg",
        "artifact_dir": "/opt/dailyFX/data/logs/agent/tasks/cli-s7-c860fae0",
        "output_image": {"path": "/opt/dailyFX/data/results/cli-s7-c860fae0.png", "width": 1152},
        "error": None,
    }

    _reset_iteration_status(status_data)

    assert status_data["output_image"] is None
    assert status_data["recovered_from"] is None
    assert status_data["recovery_attempted"] is False
    assert status_data["task_id"] == ""
    assert status_data["stage"] == "prepare"
    assert status_data["output_path"] is None
    assert status_data["source_image_path"] is None
    assert status_data["manifest_path"] is None
    assert status_data["target_log_path"] is None
    assert status_data["artifact_dir"] is None
    assert status_data["target_attempts"] == 0
    assert status_data["provider_error"] is None
    assert status_data["error"] is None
    assert status_data["schedule_id"] == 7
    assert status_data["target"] == "agy"
    assert status_data["model"] is None


def test_capacity_503_retries_then_reports_provider_error(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _seed_foreign_brain_image(tmp_path)
    _install_backend(monkeypatch, tmp_path, [_manifest("cli-s7-60afedbd")])
    attempts, sleeps = _install_target(monkeypatch, [CAPACITY_LINE])

    exit_code = _agent_main(tmp_path)

    assert exit_code == 1
    assert len(attempts) == 1 + len(_TARGET_RETRY_DELAYS_SECONDS)
    assert sleeps == list(_TARGET_RETRY_DELAYS_SECONDS)
    captured = capsys.readouterr()
    status = _status_of(captured.out)
    assert status["stage"] == "target run"
    assert status["target_attempts"] == 1 + len(_TARGET_RETRY_DELAYS_SECONDS)
    assert "HTTP 503" in status["error"]
    assert status["provider_error"] and "HTTP 503" in status["provider_error"]
    assert "finished without creating" not in status["error"]
    assert "refusing unmatched recovery" not in status["error"]
    assert "Provider error:" in captured.err
    # Strict task_id matching is untouched: the foreign image is refused, never copied.
    assert status["recovery_attempted"] is True
    assert status["recovered_from"] is None
    assert "refusing unmatched recovery" in captured.err
    assert not (tmp_path / "data" / "results" / "cli-s7-60afedbd.png").exists()


def test_existing_result_is_neither_retried_nor_duplicated(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    output_file = tmp_path / "data" / "results" / "cli-s7-c860fae0.png"
    output_file.parent.mkdir(parents=True)
    prepared, finalized = _install_backend(monkeypatch, tmp_path, [_manifest("cli-s7-c860fae0")])

    def write_result(manifest_path: Path) -> None:
        output_file.write_bytes(_png_bytes())
        _update_manifest_like_agent(manifest_path)

    attempts, sleeps = _install_target(
        monkeypatch, [lambda manifest_path: write_result(manifest_path) or f"HTTP 503 próba, zapisano {output_file.name}"]
    )

    exit_code = _agent_main(tmp_path)

    status = _status_of(capsys.readouterr().out)
    assert exit_code == 0, status.get("error")
    assert len(attempts) == 1
    assert sleeps == []
    assert len(finalized) == 1
    assert status["stage"] == "completed"
    assert status["target_attempts"] == 1
    assert status["provider_error"] is None
    assert status["error"] is None
    assert status["output_image"]["path"] == str(output_file.resolve())


def test_target_manifest_overwritten_with_metadata_only_is_repaired(tmp_path, monkeypatch, capsys):
    """A host agent may rewrite the manifest with metadata keys only; technical keys must survive."""
    monkeypatch.chdir(tmp_path)
    output_file = tmp_path / "data" / "results" / "cli-s7-dddd4444.png"
    output_file.parent.mkdir(parents=True)
    _install_backend(monkeypatch, tmp_path, [_manifest("cli-s7-dddd4444")])
    attempts, sleeps = _install_target(
        monkeypatch,
        [
            lambda manifest_path: (
                output_file.write_bytes(_png_bytes()),
                manifest_path.write_text(json.dumps(HOST_METADATA), encoding="utf-8"),
            )[1] or "saved"
        ],
    )

    exit_code = _agent_main(tmp_path)

    status = _status_of(capsys.readouterr().out)
    assert exit_code == 0, status.get("error")
    assert len(attempts) == 1
    assert sleeps == []
    assert status["stage"] == "completed"
    assert status["task_id"] == "cli-s7-dddd4444"
    assert status["output_image"]["path"] == str(output_file.resolve())


def test_image_in_target_session_dir_prevents_retry(tmp_path, monkeypatch, capsys):
    """agy wrote only into ~/.gemini/antigravity-cli/brain while narrating an internal 503."""
    monkeypatch.chdir(tmp_path)
    task_id = "cli-s7-c860fae0"
    brain_dir = tmp_path / ".gemini" / "antigravity-cli" / "brain" / "session-9"
    brain_dir.mkdir(parents=True)
    brain_image = brain_dir / f"{task_id}_pixel_rpg.jpg"
    brain_image.write_bytes(_png_bytes())
    _install_backend(monkeypatch, tmp_path, [_manifest(task_id)])
    def narrate_internal_503(manifest_path: Path) -> str:
        _update_manifest_like_agent(manifest_path)
        return f"dwie próby zwróciły {CAPACITY_LINE}, zapisano {brain_image.name}"

    attempts, sleeps = _install_target(monkeypatch, [narrate_internal_503])

    exit_code = _agent_main(tmp_path)

    status = _status_of(capsys.readouterr().out)
    assert exit_code == 0, status.get("error")
    assert len(attempts) == 1
    assert sleeps == []
    assert status["recovered_from"] == str(brain_image.resolve())
    assert status["provider_error"] is None
    assert status["output_image"]["path"] == str(
        (tmp_path / "data" / "results" / f"{task_id}.png").resolve()
    )


def test_permanent_provider_error_is_not_retried(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _install_backend(monkeypatch, tmp_path, [_manifest("cli-s7-perm1111")])
    attempts, sleeps = _install_target(monkeypatch, [PERMANENT_LINE])

    exit_code = _agent_main(tmp_path)

    status = _status_of(capsys.readouterr().out)
    assert exit_code == 1
    assert len(attempts) == 1
    assert sleeps == []
    assert status["stage"] == "target run"
    assert "HTTP 401" in status["error"]
    assert "after 1 attempt(s)" in status["error"]


def test_target_hard_failure_still_reports_target_error(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _install_backend(monkeypatch, tmp_path, [_manifest("cli-s7-crash111")])
    attempts, sleeps = _install_target(monkeypatch, ["Fatal target error: segfault"], returncodes=[1])

    exit_code = _agent_main(tmp_path)

    status = _status_of(capsys.readouterr().out)
    assert exit_code == 1
    assert len(attempts) == 1
    assert sleeps == []
    assert "Fatal target error" in status["error"]


def test_retry_skipped_when_timeout_budget_is_too_small(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _install_backend(monkeypatch, tmp_path, [_manifest("cli-s7-tight111")])
    attempts, sleeps = _install_target(monkeypatch, [CAPACITY_LINE])

    exit_code = _agent_main(tmp_path, "--timeout", "60")

    status = _status_of(capsys.readouterr().out)
    assert exit_code == 1
    assert len(attempts) == 1
    assert 59 <= attempts[0]["timeout"] <= 60
    assert sleeps == []
    assert "HTTP 503" in status["error"]


def test_repeat_run_does_not_inherit_previous_task_output_image(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    first_id, second_id = "cli-s7-aaaa1111", "cli-s7-bbbb2222"
    first_output = tmp_path / "data" / "results" / f"{first_id}.png"
    prepared, finalized = _install_backend(monkeypatch, tmp_path, [_manifest(first_id), _manifest(second_id)])

    def write_first_result(manifest_path: Path) -> None:
        first_output.parent.mkdir(parents=True, exist_ok=True)
        first_output.write_bytes(_png_bytes())
        _update_manifest_like_agent(manifest_path)

    _install_target(
        monkeypatch,
        [
            lambda manifest_path: write_first_result(manifest_path) or f"HTTP 503 internal retry, saved {first_id}.png",
            CAPACITY_LINE,
        ],
    )

    exit_code = _agent_main(tmp_path, "--repeat", "2")

    status = _status_of(capsys.readouterr().out)
    assert len(prepared) == 2
    assert exit_code == 1
    assert status["task_id"] == second_id
    assert status["output_image"] is None
    assert status["output_path"] == str((tmp_path / "data" / "results" / f"{second_id}.png").resolve())
    assert first_id not in json.dumps(status)
    assert "HTTP 503" in status["error"]
    assert len(finalized) == 1


def test_status_json_artifact_for_failed_task_has_no_previous_image(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    status_path = tmp_path / "data" / "logs" / "agent" / "tasks" / "cli-s7-cccc3333" / "status.json"
    _install_backend(monkeypatch, tmp_path, [_manifest("cli-s7-cccc3333")])
    _install_target(monkeypatch, [CAPACITY_LINE])

    exit_code = _agent_main(tmp_path)

    assert exit_code == 1
    saved = json.loads(status_path.read_text(encoding="utf-8"))
    assert saved["task_id"] == "cli-s7-cccc3333"
    assert saved["output_image"] is None
    assert saved["output_path"].endswith("cli-s7-cccc3333.png")
    assert "HTTP 503" in saved["error"]
