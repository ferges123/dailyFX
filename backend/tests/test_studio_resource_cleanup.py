import asyncio
import io
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

# Initialize the test DB first before importing any app modules
from _contract_helpers import configure_contract_test_db
from PIL import Image

test_db = configure_contract_test_db("studio_resource_cleanup")

from fastapi.testclient import TestClient

from app.config import get_settings
from app.database import SessionLocal, init_db
from app.main import app
from app.models.generation_history import GenerationHistoryModel
from app.security import require_auth
from app.services.generation.ai_image import AIImageError
from app.services.retention import execute_retention, plan_retention
from app.services.studio.validation import (
    STUDIO_SESSION_MAX_AGE,
    find_stale_studio_session_dirs,
    prune_studio_temp_sessions,
    remove_studio_session_dir,
)


class FailingModule:
    label = "Failing"
    description = "Module that always fails"
    default_weight = 1
    source_asset_count = 1
    default_config: dict = {}
    config_schema: list = []

    def __init__(self, name: str, exc: Exception) -> None:
        self.name = name
        self.exc = exc

    async def run(self, page_items, config, client, settings):
        raise self.exc


@pytest.fixture
def authenticated_client():
    app.dependency_overrides[require_auth] = lambda: None
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def db_session():
    init_db()
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def jpeg_upload_bytes() -> bytes:
    image = Image.new("RGB", (60, 40), color=(200, 30, 90))
    output = io.BytesIO()
    image.save(output, format="JPEG")
    return output.getvalue()


def studio_temp_root() -> Path:
    return get_settings().data_dir / "temp" / "studio"


def studio_session_dirs() -> set[str]:
    root = studio_temp_root()
    return {path.name for path in root.iterdir() if path.is_dir()} if root.is_dir() else set()


def output_files() -> list[Path]:
    outputs = get_settings().data_dir / "outputs"
    return sorted(outputs.iterdir()) if outputs.exists() else []


def post_preview(client: TestClient, effect_id: str = "pencil_sketch") -> object:
    return client.post(
        "/api/studio/preview",
        files={"file": ("sample.jpg", jpeg_upload_bytes(), "image/jpeg")},
        data={"effect_id": effect_id, "config": "{}"},
    )


def seed_session_dir(root: Path, *, name: str, age: timedelta) -> Path:
    session_dir = root / name
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "source.jpg").write_bytes(jpeg_upload_bytes())
    stamp = (datetime.now(timezone.utc) - age).timestamp()
    os.utime(session_dir, (stamp, stamp))
    return session_dir


def test_studio_preview_removes_its_temp_session_dir(authenticated_client: TestClient) -> None:
    root = studio_temp_root()
    root.mkdir(parents=True, exist_ok=True)
    kept = seed_session_dir(root, name="kept-session", age=timedelta(minutes=5))

    before = studio_session_dirs()

    response = post_preview(authenticated_client)

    assert response.status_code == 200
    # The session directory this request created is gone; unrelated scratch is untouched.
    assert studio_session_dirs() == before
    assert kept.exists()


@pytest.mark.parametrize(
    "exc",
    [
        AIImageError("OpenAI returned HTTP 503"),
        RuntimeError("unexpected internal failure"),
    ],
)
def test_studio_preview_removes_temp_session_dir_after_error(authenticated_client: TestClient, exc: Exception) -> None:
    root = studio_temp_root()
    root.mkdir(parents=True, exist_ok=True)
    before = studio_session_dirs()

    with patch("app.api.routes_studio.MODULES.get", return_value=FailingModule("ai_broken", exc)):
        response = post_preview(authenticated_client, "ai_broken")

    assert response.status_code in {500, 502}
    assert studio_session_dirs() == before


def test_studio_preview_removes_output_when_history_row_fails(authenticated_client: TestClient, db_session) -> None:
    rows_before = db_session.query(GenerationHistoryModel).count()
    files_before = output_files()

    class BrokenHistoryRow:
        def __init__(self, **kwargs):
            raise RuntimeError("history write failed")

    with patch("app.api.routes_studio.GenerationHistoryModel", BrokenHistoryRow):
        response = post_preview(authenticated_client)

    assert response.status_code == 500
    assert db_session.query(GenerationHistoryModel).count() == rows_before
    # Nothing may be left on disk that no history row points at.
    assert output_files() == files_before


def test_startup_prunes_stale_studio_temp_sessions() -> None:
    root = studio_temp_root()
    root.mkdir(parents=True, exist_ok=True)
    stale = seed_session_dir(root, name="stale-session", age=STUDIO_SESSION_MAX_AGE + timedelta(hours=1))
    fresh = seed_session_dir(root, name="fresh-session", age=timedelta(minutes=5))

    from app.main import lifespan

    async def boot() -> None:
        async with lifespan(app):
            pass

    asyncio.run(boot())

    assert not stale.exists()
    assert fresh.exists()


def test_remove_studio_session_dir_refuses_paths_outside_temp_root(tmp_path: Path) -> None:
    temp_root = tmp_path / "temp" / "studio"
    temp_root.mkdir(parents=True)
    outside = tmp_path / "outputs" / "studio-keep"
    outside.mkdir(parents=True)
    (outside / "keep.png").write_bytes(b"png")

    assert remove_studio_session_dir(temp_root=temp_root, session_dir=outside) is False
    assert outside.exists()


def test_remove_studio_session_dir_ignores_missing_and_root_paths(tmp_path: Path) -> None:
    temp_root = tmp_path / "temp" / "studio"
    temp_root.mkdir(parents=True)

    assert remove_studio_session_dir(temp_root=temp_root, session_dir=temp_root) is False
    assert remove_studio_session_dir(temp_root=temp_root, session_dir=temp_root / "gone") is False
    assert temp_root.exists()


def test_prune_studio_temp_sessions_keeps_recent_dirs(tmp_path: Path) -> None:
    root = tmp_path / "temp" / "studio"
    root.mkdir(parents=True)
    stale = seed_session_dir(root, name="stale", age=timedelta(days=2))
    fresh = seed_session_dir(root, name="fresh", age=timedelta(minutes=1))
    stray_file = root / "stray.jpg"
    stray_file.write_bytes(jpeg_upload_bytes())

    assert [path.name for path in find_stale_studio_session_dirs(temp_root=root)] == ["stale"]
    assert prune_studio_temp_sessions(root) == 1

    assert not stale.exists()
    assert fresh.exists()
    assert stray_file.exists()


def test_prune_studio_temp_sessions_without_temp_dir(tmp_path: Path) -> None:
    assert prune_studio_temp_sessions(tmp_path / "missing") == 0


class FakeRetentionSettings:
    retention_enabled = True
    retention_rejected_files_days = 7
    retention_failed_files_days = 7
    retention_uploaded_files_days = 30
    retention_rejected_metadata_days = 90
    retention_failed_metadata_days = 90
    retention_uploaded_metadata_days = 30
    retention_task_days = 0
    retention_audit_days = 0


def test_retention_never_touches_shared_outputs_dir(db_session, tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    stale = (now - timedelta(days=8)).timestamp()
    outputs = tmp_path / "outputs"
    results = tmp_path / "results"
    outputs.mkdir()
    results.mkdir()

    kept = outputs / "studio-preview.png"
    kept.write_bytes(b"user output")
    os.utime(kept, (stale, stale))
    orphan = results / "gone.png"
    orphan.write_bytes(b"orphan")
    os.utime(orphan, (stale, stale))

    settings = FakeRetentionSettings()
    preview = plan_retention(db_session, settings, now=now, data_dir=tmp_path)
    assert not any(warning == "orphan:studio-preview.png" for warning in preview.warnings)

    result = execute_retention(db_session, settings, now=now, data_dir=tmp_path)

    # Retention stays out of data/outputs; Studio removes its own failed files in-request.
    assert kept.exists()
    assert not orphan.exists()
    assert result.orphan_files == 1
