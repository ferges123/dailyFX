import io
import json
from pathlib import Path

import pytest

# Initialize the test DB first before importing any app modules
from _contract_helpers import configure_contract_test_db
from PIL import Image

test_db = configure_contract_test_db("studio_routes")

from fastapi.testclient import TestClient

from app.database import SessionLocal, init_db
from app.main import app
from app.models.generation_history import GenerationHistoryModel
from app.security import require_auth
from app.services.studio.validation import (
    MAX_STUDIO_UPLOAD_BYTES,
    StudioUploadValidationError,
    validate_studio_image_upload,
)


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


def write_image(path: Path, fmt: str = "JPEG") -> bytes:
    image = Image.new("RGB", (64, 48), color=(120, 40, 90))
    image.save(path, format=fmt)
    return path.read_bytes()


def test_validate_studio_image_upload_accepts_jpeg(tmp_path: Path) -> None:
    path = tmp_path / "sample.jpg"
    content = write_image(path, "JPEG")

    result = validate_studio_image_upload(
        filename="sample.jpg",
        content_type="image/jpeg",
        content=content,
    )

    assert result.extension == ".jpg"
    assert result.mime_type == "image/jpeg"


def test_validate_studio_image_upload_rejects_large_file() -> None:
    content = b"x" * (MAX_STUDIO_UPLOAD_BYTES + 1)

    with pytest.raises(StudioUploadValidationError, match="25 MB"):
        validate_studio_image_upload(
            filename="large.jpg",
            content_type="image/jpeg",
            content=content,
        )


def test_validate_studio_image_upload_rejects_unsupported_type() -> None:
    with pytest.raises(StudioUploadValidationError, match="Unsupported"):
        validate_studio_image_upload(
            filename="sample.webp",
            content_type="image/webp",
            content=b"not-an-image",
        )


def test_validate_studio_image_upload_rejects_invalid_image_bytes() -> None:
    with pytest.raises(StudioUploadValidationError, match="valid image"):
        validate_studio_image_upload(
            filename="sample.jpg",
            content_type="image/jpeg",
            content=b"not-an-image",
        )


def jpeg_upload_bytes() -> bytes:
    image = Image.new("RGB", (80, 60), color=(10, 120, 160))
    output = io.BytesIO()
    image.save(output, format="JPEG")
    return output.getvalue()


def test_studio_preview_requires_auth_when_auth_enabled() -> None:
    client = TestClient(app)
    response = client.post("/api/studio/preview")
    assert response.status_code in {401, 422}


def test_studio_preview_rejects_unknown_effect(authenticated_client: TestClient) -> None:
    response = authenticated_client.post(
        "/api/studio/preview",
        files={"file": ("sample.jpg", jpeg_upload_bytes(), "image/jpeg")},
        data={"effect_id": "does-not-exist", "config": "{}"},
    )
    assert response.status_code == 404
    assert "effect" in response.json()["detail"].lower()


def test_studio_preview_creates_history_entry(authenticated_client: TestClient, db_session) -> None:
    response = authenticated_client.post(
        "/api/studio/preview",
        files={"file": ("sample.jpg", jpeg_upload_bytes(), "image/jpeg")},
        data={"effect_id": "pencil_sketch", "config": "{}"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["task_id"]
    assert payload["image_url"] == f"/api/generation/history/{payload['task_id']}/image"
    assert payload["history_url"] == f"/history/{payload['task_id']}"

    row = db_session.query(GenerationHistoryModel).filter_by(task_id=payload["task_id"]).one()
    assert row.status == "PENDING_REVIEW"
    assert row.generation_type == "pencil_sketch"
    assert row.output_path
    assert Path(row.output_path).exists()
    # A local upload has no Immich asset; History must not try to resolve one.
    assert json.loads(row.source_asset_ids) == []


from unittest.mock import AsyncMock, patch

from app.services.generation.ai_vision import AIVisionResult


def test_studio_preview_ai_vision_updates_history_metadata(
    authenticated_client: TestClient,
    db_session,
) -> None:
    vision_result = AIVisionResult(
        title="Vision Studio Title",
        summary="Vision summary for the generated preview.",
        tags=["studio", "vision", "preview"],
        token_count=42,
        provider="openai",
        model="gpt-4o-mini",
    )

    with patch(
        "app.api.routes_studio.analyze_image",
        AsyncMock(return_value=vision_result),
    ) as analyze_mock:
        response = authenticated_client.post(
            "/api/studio/preview",
            files={"file": ("sample.jpg", jpeg_upload_bytes(), "image/jpeg")},
            data={
                "effect_id": "pencil_sketch",
                "config": "{}",
                "ai_vision_enabled": "true",
            },
        )

    assert response.status_code == 200
    row = db_session.query(GenerationHistoryModel).filter_by(task_id=response.json()["task_id"]).one()
    assert row.title == "Vision Studio Title"
    assert row.summary == "Vision summary for the generated preview."
    assert json.loads(row.tags_json) == ["studio", "vision", "preview"]
    assert row.total_token_count == 42
    assert row.provider == "openai"
    assert row.model == "gpt-4o-mini"
    analyze_mock.assert_awaited_once()


def test_studio_preview_prompt_enrichment_is_request_scoped(
    authenticated_client: TestClient,
    db_session,
) -> None:
    captured = {}

    class FakeAIModule:
        name = "ai_fake"
        label = "AI Fake"
        description = "Fake AI module"
        default_weight = 1
        source_asset_count = 1
        default_config = {}
        config_schema = []

        async def run(self, page_items, config, client, settings):
            captured["ai_prompt_enrichment"] = getattr(settings, "ai_prompt_enrichment", False)
            from app.services.generation.modules.base import GenerationResult

            return GenerationResult(
                title="AI Fake",
                summary="AI fake summary",
                image_bytes=jpeg_upload_bytes(),
                generation_type="ai_fake",
                provider="local",
                model="fake",
                config={"prompt_enrichment_context": {"context_hint": "local source context"}},
                source_asset_ids=[page_items[0].id],
            )

    with patch("app.api.routes_studio.MODULES.get", return_value=FakeAIModule()):
        response = authenticated_client.post(
            "/api/studio/preview",
            files={"file": ("sample.jpg", jpeg_upload_bytes(), "image/jpeg")},
            data={
                "effect_id": "ai_fake",
                "config": "{}",
                "prompt_enrichment_enabled": "true",
            },
        )

    assert response.status_code == 200
    assert captured["ai_prompt_enrichment"] is True
    row = db_session.query(GenerationHistoryModel).filter_by(task_id=response.json()["task_id"]).one()
    assert json.loads(row.config_json)["prompt_enrichment_context"]["context_hint"] == "local source context"


def test_studio_modules_include_ai_and_exclude_multisource(authenticated_client: TestClient) -> None:
    response = authenticated_client.get("/api/studio/modules")

    assert response.status_code == 200
    data = response.json()
    assert len(data) > 0
    names = {item["name"] for item in data}
    assert "collage" not in names
    assert any(name.startswith("ai_") for name in names)
    for item in data:
        assert "display_group" in item


def test_studio_preview_ai_vision_resolves_provider_from_schedule(
    authenticated_client: TestClient,
    db_session,
) -> None:
    from app.models.schedule import ScheduleModel
    from app.services.generation.ai_vision import AIVisionResult

    # Enable a schedule with xiaomi vision provider
    schedule = ScheduleModel(
        name="Test Vision Schedule",
        enabled=True,
        people_preset_id=1,
        effect_preset_id=1,
        ai_vision_provider="xiaomi",
        ai_vision_model="mimo-v2.5",
    )
    db_session.add(schedule)
    db_session.commit()

    vision_result = AIVisionResult(
        title="Vision Title",
        summary="Vision summary.",
        tags=[],
        token_count=10,
        provider="xiaomi",
        model="mimo-v2.5",
    )

    with patch(
        "app.api.routes_studio.analyze_image",
        AsyncMock(return_value=vision_result),
    ) as analyze_mock:
        response = authenticated_client.post(
            "/api/studio/preview",
            files={"file": ("sample.jpg", jpeg_upload_bytes(), "image/jpeg")},
            data={
                "effect_id": "pencil_sketch",
                "config": "{}",
                "ai_vision_enabled": "true",
            },
        )

    assert response.status_code == 200
    passed_settings = analyze_mock.call_args[0][0]
    assert passed_settings.default_ai_provider == "xiaomi"
    assert passed_settings.default_ai_model == "mimo-v2.5"


def test_studio_preview_immich_requires_auth_when_auth_enabled(monkeypatch) -> None:
    from app.config import get_settings

    monkeypatch.setenv("APP_ACCESS_TOKEN", "test-access-token")
    get_settings.cache_clear()

    try:
        client = TestClient(app)
        response = client.post("/api/studio/preview/immich", json={"asset_id": "asset-1", "effect_id": "pencil_sketch"})
        assert response.status_code == 401
    finally:
        get_settings.cache_clear()


def test_studio_preview_immich_succeeds(authenticated_client: TestClient, db_session) -> None:
    class MockImmichClient:
        async def get_asset_info(self, asset_id: str):
            assert asset_id == "immich-asset-1"
            return {
                "id": "immich-asset-1",
                "originalFileName": "test-photo.jpg",
                "fileCreatedAt": "2026-06-26T00:00:00Z",
                "fileModifiedAt": "2026-06-26T00:00:00Z",
                "mimeType": "image/jpeg",
                "type": "IMAGE",
            }

        async def get_asset_data(self, asset_id: str):
            assert asset_id == "immich-asset-1"
            return jpeg_upload_bytes()

    with patch("app.api.routes_studio.build_immich_client", return_value=MockImmichClient()):
        response = authenticated_client.post(
            "/api/studio/preview/immich",
            json={
                "asset_id": "immich-asset-1",
                "effect_id": "pencil_sketch",
                "config": {},
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["task_id"]
    assert payload["image_url"] == f"/api/generation/history/{payload['task_id']}/image"
    assert payload["history_url"] == f"/history/{payload['task_id']}"

    row = db_session.query(GenerationHistoryModel).filter_by(task_id=payload["task_id"]).one()
    assert row.status == "PENDING_REVIEW"
    assert row.generation_type == "pencil_sketch"
    assert row.output_path
    assert Path(row.output_path).exists()
    assert json.loads(row.source_asset_ids) == ["immich-asset-1"]


def test_studio_preview_immich_rejects_non_image(authenticated_client: TestClient) -> None:
    class MockImmichClient:
        async def get_asset_info(self, asset_id: str):
            return {
                "id": "immich-asset-1",
                "originalFileName": "test-video.mp4",
                "fileCreatedAt": "2026-06-26T00:00:00Z",
                "fileModifiedAt": "2026-06-26T00:00:00Z",
                "mimeType": "video/mp4",
                "type": "VIDEO",
            }

    with patch("app.api.routes_studio.build_immich_client", return_value=MockImmichClient()):
        response = authenticated_client.post(
            "/api/studio/preview/immich",
            json={
                "asset_id": "immich-asset-1",
                "effect_id": "pencil_sketch",
                "config": {},
            },
        )

    assert response.status_code == 400
    assert "image" in response.json()["detail"].lower()


def test_studio_preview_immich_rejects_unsupported_effect(authenticated_client: TestClient) -> None:
    class MockImmichClient:
        async def get_asset_info(self, asset_id: str):
            return {
                "id": "immich-asset-1",
                "originalFileName": "test-photo.jpg",
                "fileCreatedAt": "2026-06-26T00:00:00Z",
                "fileModifiedAt": "2026-06-26T00:00:00Z",
                "mimeType": "image/jpeg",
                "type": "IMAGE",
            }

    with patch("app.api.routes_studio.build_immich_client", return_value=MockImmichClient()):
        response = authenticated_client.post(
            "/api/studio/preview/immich",
            json={
                "asset_id": "immich-asset-1",
                "effect_id": "collage",
                "config": {},
            },
        )

    assert response.status_code == 400
    assert "not supported" in response.json()["detail"].lower()


def test_studio_local_preview_does_not_reach_immich_integrations(
    authenticated_client: TestClient,
    db_session,
) -> None:
    from app.models.asset_usage import AssetUsageModel
    from app.services.generation.asset_usage import backfill_asset_usage

    response = authenticated_client.post(
        "/api/studio/preview",
        files={"file": ("sample.jpg", jpeg_upload_bytes(), "image/jpeg")},
        data={"effect_id": "pencil_sketch", "config": "{}"},
    )

    assert response.status_code == 200
    row = db_session.query(GenerationHistoryModel).filter_by(task_id=response.json()["task_id"]).one()
    assert row.source_asset_ids == "[]"

    backfill_asset_usage(db_session)

    assert db_session.query(AssetUsageModel).filter(AssetUsageModel.task_id == row.task_id).all() == []
    assert db_session.query(AssetUsageModel).filter(AssetUsageModel.asset_id.like("studio://%")).all() == []
