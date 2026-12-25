import io
from pathlib import Path

import pytest

# Initialize the test DB first before importing any app modules
from _contract_helpers import configure_contract_test_db
from PIL import Image

test_db = configure_contract_test_db("studio_error_reporting")

from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.config import get_settings
from app.database import SessionLocal, init_db
from app.main import app
from app.models.generation_history import GenerationHistoryModel
from app.security import require_auth
from app.services.generation.ai_budget import AIUsageLimitExceededError
from app.services.generation.ai_image import AIImageError
from app.services.generation.ai_vision import AIVisionError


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
    image = Image.new("RGB", (80, 60), color=(10, 120, 160))
    output = io.BytesIO()
    image.save(output, format="JPEG")
    return output.getvalue()


def post_preview(client: TestClient, effect_id: str, config: str = "{}", **data):
    return client.post(
        "/api/studio/preview",
        files={"file": ("sample.jpg", jpeg_upload_bytes(), "image/jpeg")},
        data={"effect_id": effect_id, "config": config, **data},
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


def output_files() -> list[Path]:
    outputs = get_settings().data_dir / "outputs"
    return sorted(outputs.iterdir()) if outputs.exists() else []


@pytest.mark.parametrize(
    ("exc", "expected_status", "expected_fragment"),
    [
        (AIUsageLimitExceededError("AI image limit exceeded: 10/10 uses in the last hour"), 429, "10/10 uses"),
        (
            AIImageError("Neon Bloom generation failed: Default AI provider is not configured"),
            409,
            "provider is not configured",
        ),
        (AIImageError("Gemini returned HTTP 503"), 502, "HTTP 503"),
        (RuntimeError("unexpected internal failure"), 500, "Studio preview failed"),
    ],
)
def test_studio_preview_maps_module_errors_to_readable_response(
    authenticated_client: TestClient,
    db_session,
    exc: Exception,
    expected_status: int,
    expected_fragment: str,
) -> None:
    rows_before = db_session.query(GenerationHistoryModel).count()
    files_before = output_files()

    with patch("app.api.routes_studio.MODULES.get", return_value=FailingModule("ai_broken", exc)):
        response = post_preview(authenticated_client, "ai_broken")

    assert response.status_code == expected_status
    assert expected_fragment in response.json()["detail"]
    assert db_session.query(GenerationHistoryModel).count() == rows_before
    assert output_files() == files_before


def test_studio_preview_truncates_provider_error_detail(authenticated_client: TestClient) -> None:
    exc = AIImageError(f"Upstream said: {'x' * 4000}")

    with patch("app.api.routes_studio.MODULES.get", return_value=FailingModule("ai_broken", exc)):
        response = post_preview(authenticated_client, "ai_broken")

    assert response.status_code == 502
    detail = response.json()["detail"]
    assert len(detail) <= 240
    assert detail.endswith("...")


@pytest.mark.parametrize(
    ("side_effect", "expected_status", "expected_fragment"),
    [
        (AIUsageLimitExceededError("AI vision limit exceeded: 30/30 uses in the last hour"), 429, "30/30 uses"),
        (AIVisionError("Unsupported AI provider: none"), 409, "Unsupported AI provider"),
        (AIVisionError("OpenAI returned HTTP 500"), 502, "HTTP 500"),
    ],
)
def test_studio_preview_maps_vision_errors_without_orphaning_output(
    authenticated_client: TestClient,
    db_session,
    side_effect: Exception,
    expected_status: int,
    expected_fragment: str,
) -> None:
    rows_before = db_session.query(GenerationHistoryModel).count()
    files_before = output_files()

    with patch("app.api.routes_studio.analyze_image", AsyncMock(side_effect=side_effect)):
        response = post_preview(authenticated_client, "pencil_sketch", ai_vision_enabled="true")

    assert response.status_code == expected_status
    assert expected_fragment in response.json()["detail"]
    assert db_session.query(GenerationHistoryModel).count() == rows_before
    # The rendered PNG must not survive a failure that happens after it was written.
    assert output_files() == files_before


def test_studio_preview_returns_config_validation_detail(authenticated_client: TestClient) -> None:
    response = post_preview(authenticated_client, "bokeh_blur", '{"blur_strength": "not-a-number"}')

    assert response.status_code == 400
    assert "'blur_strength' must be a number" in response.json()["detail"]


def test_studio_preview_returns_unknown_key_detail(authenticated_client: TestClient) -> None:
    response = post_preview(authenticated_client, "bokeh_blur", '{"nope": 1}')

    assert response.status_code == 400
    assert "config contains unknown keys: nope" in response.json()["detail"]
