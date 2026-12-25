import io
import json

import pytest

# Initialize the test DB first before importing any app modules
from _contract_helpers import configure_contract_test_db
from PIL import Image

test_db = configure_contract_test_db("studio_provider_selection")

from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.database import SessionLocal, init_db
from app.main import app
from app.models.generation_history import GenerationHistoryModel
from app.security import require_auth
from app.services.generation.ai_image import SUPPORTED_IMAGE_PROVIDERS
from app.services.studio.provider_selection import (
    StudioProviderSelectionError,
    apply_generation_selection,
    resolve_generation_selection,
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


def jpeg_upload_bytes() -> bytes:
    image = Image.new("RGB", (80, 60), color=(10, 120, 160))
    output = io.BytesIO()
    image.save(output, format="JPEG")
    return output.getvalue()


class RecordingModule:
    """Stand-in generation module that reports the transient settings it was handed."""

    def __init__(
        self, *, name: str = "ai_fake", provider: str = "gemini", model: str = "gemini-2.5-flash-image"
    ) -> None:
        self.name = name
        self.label = "AI Fake"
        self.description = "Fake AI module"
        self.default_weight = 1
        self.source_asset_count = 1
        self.default_config = {}
        self.config_schema = []
        self.result_provider = provider
        self.result_model = model
        self.calls: list[dict] = []

    async def run(self, page_items, config, client, settings):
        from app.services.generation.modules.base import GenerationResult

        self.calls.append(
            {
                "ai_image_provider": getattr(settings, "ai_image_provider", None),
                "ai_image_model": getattr(settings, "ai_image_model", None),
                "default_ai_provider": getattr(settings, "default_ai_provider", None),
                "config": config,
            }
        )
        return GenerationResult(
            title="AI Fake",
            summary="AI fake summary",
            image_bytes=jpeg_upload_bytes(),
            generation_type=self.name,
            provider=self.result_provider,
            model=self.result_model,
            config={},
            source_asset_ids=[page_items[0].id],
        )


def post_local_preview(client: TestClient, module: RecordingModule, data: dict):
    with patch("app.api.routes_studio.MODULES.get", return_value=module):
        return client.post(
            "/api/studio/preview",
            files={"file": ("sample.jpg", jpeg_upload_bytes(), "image/jpeg")},
            data={"effect_id": module.name, "config": "{}", **data},
        )


# --------------------------------------------------------------------------- selection rules


@pytest.mark.parametrize("provider", [None, "", "   ", "auto", "none", "NONE"])
def test_resolve_generation_selection_defaults_to_no_override(provider: str | None) -> None:
    selection = resolve_generation_selection(provider, None)

    assert selection.is_override is False
    assert (selection.provider, selection.model) == (None, None)


def test_resolve_generation_selection_normalizes_a_supported_pair() -> None:
    selection = resolve_generation_selection("  Gemini ", " gemini-3-pro-image-preview ")

    assert selection.provider == "gemini"
    assert selection.model == "gemini-3-pro-image-preview"


def test_resolve_generation_selection_omitted_model_keeps_provider_default() -> None:
    assert resolve_generation_selection("openrouter", "").model is None


def test_resolve_generation_selection_accepts_every_supported_image_provider() -> None:
    for provider in SUPPORTED_IMAGE_PROVIDERS:
        model = "any-endpoint-id" if provider in {"openrouter", "byteplus", "local"} else ""
        assert resolve_generation_selection(provider, model).provider == provider


def test_resolve_generation_selection_rejects_vision_only_provider() -> None:
    with pytest.raises(StudioProviderSelectionError) as exc:
        resolve_generation_selection("xiaomi", None)

    assert "Unsupported generation provider 'xiaomi'" in str(exc.value)
    for provider in SUPPORTED_IMAGE_PROVIDERS:
        assert provider in str(exc.value)


def test_resolve_generation_selection_rejects_model_without_provider() -> None:
    with pytest.raises(StudioProviderSelectionError, match="requires generation_provider"):
        resolve_generation_selection(None, "gpt-image-1")

    with pytest.raises(StudioProviderSelectionError, match="requires a concrete generation_provider"):
        resolve_generation_selection("none", "gpt-image-1")


def test_resolve_generation_selection_rejects_model_outside_closed_catalog() -> None:
    with pytest.raises(StudioProviderSelectionError, match="Unsupported model 'dall-e-3'"):
        resolve_generation_selection("openai", "dall-e-3")

    assert resolve_generation_selection("openai", "gpt-image-1.5").model == "gpt-image-1.5"


def test_resolve_generation_selection_requires_an_explicit_byteplus_model() -> None:
    with pytest.raises(StudioProviderSelectionError, match="generation_model is required for provider 'byteplus'"):
        resolve_generation_selection("byteplus", None)


def test_resolve_generation_selection_rejects_overlong_values() -> None:
    with pytest.raises(StudioProviderSelectionError, match="at most 100 characters"):
        resolve_generation_selection("gemini", "m" * 101)

    with pytest.raises(StudioProviderSelectionError, match="at most 100 characters"):
        resolve_generation_selection("g" * 101, None)


def test_apply_generation_selection_is_a_noop_without_override() -> None:
    settings = MagicMock(ai_image_provider="gemini", ai_image_model="gemini-2.5-flash-image")

    apply_generation_selection(settings, resolve_generation_selection(None, None))

    assert settings.ai_image_provider == "gemini"
    assert settings.ai_image_model == "gemini-2.5-flash-image"


def test_apply_generation_selection_pins_the_pair() -> None:
    settings = MagicMock(ai_image_provider="openai", ai_image_model="gpt-image-1")

    apply_generation_selection(settings, resolve_generation_selection("gemini", None))

    assert settings.ai_image_provider == "gemini"
    # An empty model leaves the provider default to ai_image._resolve_model.
    assert settings.ai_image_model == ""


# ------------------------------------------------------------------------ preview behaviour


def test_studio_preview_honours_per_generation_override(authenticated_client: TestClient, db_session) -> None:
    module = RecordingModule()

    response = post_local_preview(
        authenticated_client,
        module,
        {"generation_provider": "gemini", "generation_model": "gemini-2.5-flash-image"},
    )

    assert response.status_code == 200
    assert module.calls[0]["ai_image_provider"] == "gemini"
    assert module.calls[0]["ai_image_model"] == "gemini-2.5-flash-image"
    payload = response.json()
    assert payload["generation_provider"] == "gemini"
    assert payload["generation_model"] == "gemini-2.5-flash-image"


def test_studio_preview_override_does_not_touch_vision_settings(authenticated_client: TestClient, db_session) -> None:
    module = RecordingModule()

    response = post_local_preview(
        authenticated_client, module, {"generation_provider": "openrouter", "generation_model": "x/y"}
    )

    assert response.status_code == 200
    # Vision keeps the automatic resolution ("none" in a settings row without API keys).
    assert module.calls[0]["default_ai_provider"] == "none"


def test_studio_preview_without_fields_keeps_automatic_resolution(authenticated_client: TestClient, db_session) -> None:
    module = RecordingModule()

    response = post_local_preview(authenticated_client, module, {})

    assert response.status_code == 200
    # A settings row without API keys or schedules still resolves to "none", exactly as before.
    assert module.calls[0]["ai_image_provider"] == "none"
    assert module.calls[0]["ai_image_model"] == ""


def test_studio_preview_rejects_unsupported_provider_before_generating(
    authenticated_client: TestClient, db_session
) -> None:
    module = RecordingModule()
    before = db_session.query(GenerationHistoryModel).count()

    response = post_local_preview(authenticated_client, module, {"generation_provider": "xiaomi"})

    assert response.status_code == 422
    assert "Unsupported generation provider" in response.json()["detail"]
    assert module.calls == []
    assert db_session.query(GenerationHistoryModel).count() == before


def test_studio_preview_rejects_model_without_provider(authenticated_client: TestClient) -> None:
    module = RecordingModule()

    response = post_local_preview(authenticated_client, module, {"generation_model": "gpt-image-1"})

    assert response.status_code == 422
    assert "requires generation_provider" in response.json()["detail"]
    assert module.calls == []


def test_studio_local_effect_keeps_working_with_an_override(authenticated_client: TestClient, db_session) -> None:
    """A local, non-AI effect must render unchanged and report no generation provider."""
    response = authenticated_client.post(
        "/api/studio/preview",
        files={"file": ("sample.jpg", jpeg_upload_bytes(), "image/jpeg")},
        data={
            "effect_id": "pencil_sketch",
            "config": "{}",
            "generation_provider": "gemini",
            "generation_model": "gemini-2.5-flash-image",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["generation_provider"] is None
    assert payload["generation_model"] is None
    row = db_session.query(GenerationHistoryModel).filter_by(task_id=payload["task_id"]).one()
    assert row.generation_type == "pencil_sketch"


def test_studio_preview_override_is_not_persisted(authenticated_client: TestClient, db_session) -> None:
    module = RecordingModule()

    response = post_local_preview(
        authenticated_client,
        module,
        {"generation_provider": "gemini", "generation_model": "gemini-2.5-flash-image"},
    )
    assert response.status_code == 200

    db_session.close()
    fresh = SessionLocal()
    try:
        from sqlalchemy import text

        from app.models.settings import SettingsModel

        columns = {row[1] for row in fresh.execute(text("PRAGMA table_info(settings)"))}
        assert "ai_image_provider" not in columns
        assert "default_ai_provider" not in columns

        row = fresh.get(SettingsModel, 1)
        assert getattr(row, "ai_image_provider", "none") == "none"
        assert getattr(row, "default_ai_provider", "none") == "none"
    finally:
        fresh.close()


# ----------------------------------------------------------------------------- immich route


class MockImmichClient:
    def __init__(self) -> None:
        self.calls = 0

    async def get_asset_info(self, asset_id: str):
        self.calls += 1
        return {
            "id": asset_id,
            "originalFileName": "test-photo.jpg",
            "fileCreatedAt": "2026-06-26T00:00:00Z",
            "fileModifiedAt": "2026-06-26T00:00:00Z",
            "mimeType": "image/jpeg",
            "type": "IMAGE",
        }

    async def get_asset_data(self, asset_id: str):
        return jpeg_upload_bytes()


def post_immich_preview(client: TestClient, module: RecordingModule, payload: dict, client_mock=None):
    with (
        patch(
            "app.api.routes_studio.build_immich_client",
            return_value=client_mock or MockImmichClient(),
        ),
        patch("app.api.routes_studio.MODULES.get", return_value=module),
    ):
        return client.post(
            "/api/studio/preview/immich",
            json={"asset_id": "immich-asset-1", "effect_id": module.name, "config": {}, **payload},
        )


def test_studio_immich_preview_honours_override(authenticated_client: TestClient, db_session) -> None:
    module = RecordingModule(provider="openai", model="gpt-image-1-mini")

    response = post_immich_preview(
        authenticated_client,
        module,
        {"generation_provider": "OPENAI", "generation_model": "gpt-image-1-mini"},
    )

    assert response.status_code == 200
    assert module.calls[0]["ai_image_provider"] == "openai"
    assert module.calls[0]["ai_image_model"] == "gpt-image-1-mini"
    assert response.json()["generation_provider"] == "openai"
    row = db_session.query(GenerationHistoryModel).filter_by(task_id=response.json()["task_id"]).one()
    assert json.loads(row.source_asset_ids) == ["immich-asset-1"]


def test_studio_immich_preview_rejects_bad_pair_before_contacting_immich(
    authenticated_client: TestClient,
) -> None:
    module = RecordingModule()
    immich = MagicMock(side_effect=AssertionError("immich must not be contacted"))

    response = post_immich_preview(
        authenticated_client,
        module,
        {"generation_provider": "gemini", "generation_model": "not-a-model"},
        client_mock=immich,
    )

    assert response.status_code == 422
    assert "Unsupported model" in response.json()["detail"]
    immich.assert_not_called()
    assert module.calls == []


def test_studio_immich_preview_ignores_absent_fields(authenticated_client: TestClient, db_session) -> None:
    module = RecordingModule()

    response = post_immich_preview(authenticated_client, module, {})

    assert response.status_code == 200
    assert module.calls[0]["ai_image_provider"] == "none"


def test_studio_preview_response_shape_is_additive(authenticated_client: TestClient) -> None:
    module = RecordingModule()

    response = post_local_preview(authenticated_client, module, {})

    assert set(response.json()) == {
        "task_id",
        "history_url",
        "image_url",
        "module_name",
        "title",
        "summary",
        "generation_provider",
        "generation_model",
    }


def test_studio_preview_selection_errors_are_actionable_and_secret_free(authenticated_client: TestClient) -> None:
    module = RecordingModule()

    long_response = post_local_preview(authenticated_client, module, {"generation_provider": "z" * 140})
    assert long_response.status_code == 422
    assert "at most 100 characters" in long_response.json()["detail"]

    bogus_response = post_local_preview(
        authenticated_client, module, {"generation_provider": "sk-secret-looking-value"}
    )
    assert bogus_response.status_code == 422
    body = json.dumps(bogus_response.json())
    assert "sk-secret-looking-value" in body  # echoes the submitted value, never a stored key
    for marker in ("encrypted_", "api_key", "Bearer"):
        assert marker not in body
    assert module.calls == []
