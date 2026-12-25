import json
import logging
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.immich.errors import handle_immich_errors
from app.limiter import limiter
from app.models.effect_statistics_log import EffectStatisticsLogModel
from app.models.generation_history import GenerationHistoryModel
from app.schemas.generation import GenerationModuleResponse
from app.security import require_auth
from app.services.generation.ai_budget import AIUsageLimitExceededError
from app.services.generation.ai_effects import get_seed_hidden_map
from app.services.generation.ai_image import AIImageError, is_ai_configuration_error
from app.services.generation.ai_vision import AIVisionError, analyze_image
from app.services.generation.modules import LOCAL_MODULE_GROUPS, MODULES
from app.services.generation.stream import record_history_snapshot
from app.services.immich import build_immich_client, get_or_create_settings
from app.services.local_ai import LocalAIConfigurationError
from app.services.studio.execution import run_module as run_module_off_loop
from app.services.studio.local_asset import StudioLocalAssetClient, build_studio_asset
from app.services.studio.provider_selection import (
    StudioGenerationSelection,
    StudioProviderSelectionError,
    apply_generation_selection,
    resolve_generation_selection,
)
from app.services.studio.validation import (
    create_studio_session_dir,
    read_studio_upload,
    remove_studio_session_dir,
    validate_studio_image_upload,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/studio", tags=["studio"])

STUDIO_ERROR_DETAIL_LIMIT = 240


class StudioAssetSummary:
    def __init__(self, *, id: str, original_file_name: str, created_at: str, mime_type: str) -> None:
        self.id = id
        self.original_file_name = original_file_name
        self.created_at = created_at
        self.updated_at = created_at
        self.mime_type = mime_type
        self.asset_type = "IMAGE"
        self.people = []


def _parse_config(raw: str) -> dict:
    try:
        parsed = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=422, detail="Studio config must be valid JSON") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=422, detail="Studio config must be a JSON object")
    return parsed


def _parse_bool_form(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _get_supported_module(effect_id: str):
    module = MODULES.get(effect_id)
    if module is None:
        raise HTTPException(status_code=404, detail="Studio effect not found")
    if getattr(module, "source_asset_count", 1) != 1:
        raise HTTPException(status_code=400, detail="This effect is not supported in Studio yet")
    return module


def _resolve_ai_provider_for_studio(settings, db: Session, field_prefix: str) -> tuple[str, str]:
    from app.models.schedule import ScheduleModel
    from app.security import decrypt_secret

    if field_prefix == "vision":
        schedule = (
            db.query(ScheduleModel)
            .filter(ScheduleModel.ai_vision_provider != "none")
            .order_by(ScheduleModel.enabled.desc(), ScheduleModel.id.asc())
            .first()
        )
        if schedule:
            return schedule.ai_vision_provider, schedule.ai_vision_model

        providers = ["gemini", "openai", "openrouter", "xiaomi", "local"]
        default_models = {
            "gemini": "gemini-2.5-flash",
            "openai": "gpt-4o-mini",
            "openrouter": "google/gemini-2.5-flash",
            "xiaomi": "mimo-v2.6-flash",
            "local": "",
        }
    else:  # image
        schedule = (
            db.query(ScheduleModel)
            .filter(ScheduleModel.ai_image_provider != "none")
            .order_by(ScheduleModel.enabled.desc(), ScheduleModel.id.asc())
            .first()
        )
        if schedule:
            return schedule.ai_image_provider, schedule.ai_image_model

        providers = ["gemini", "openai", "openrouter", "byteplus", "local"]
        default_models = {
            "gemini": "imagen-3.0-generate-002",
            "openai": "dall-e-3",
            "openrouter": "black-forest-labs/flux-1-schnell",
            "byteplus": "",
            "local": "",
        }

    def is_configured(val):
        if not val:
            return False
        try:
            return bool(decrypt_secret(val))
        except Exception:
            return False

    for prov in providers:
        key_attr = f"encrypted_{prov}_api_key"
        if prov == "local":
            key_attr = "encrypted_local_ai_api_key"
        val = getattr(settings, key_attr, None)
        if is_configured(val):
            return prov, default_models[prov]

    return "none", ""


class StudioImmichPreviewRequest(BaseModel):
    asset_id: str
    effect_id: str
    config: dict = Field(default_factory=dict)
    ai_vision_enabled: bool = False
    prompt_enrichment_enabled: bool = False
    generation_provider: str | None = None
    generation_model: str | None = None


def _resolve_generation_selection(provider: str | None, model: str | None) -> StudioGenerationSelection:
    """Turn optional per-preview fields into a validated selection (422 when unusable)."""
    try:
        return resolve_generation_selection(provider, model)
    except StudioProviderSelectionError as exc:
        raise HTTPException(status_code=422, detail=_studio_error_detail(str(exc))) from exc


def _studio_error_detail(message: str) -> str:
    collapsed = " ".join(message.split())
    if len(collapsed) > STUDIO_ERROR_DETAIL_LIMIT:
        return collapsed[: STUDIO_ERROR_DETAIL_LIMIT - 3].rstrip() + "..."
    return collapsed


def _studio_http_error(exc: Exception, *, effect_id: str, stage: str) -> HTTPException:
    """Classify a preview failure so the Studio UI can explain what to do next."""
    detail = _studio_error_detail(str(exc)) or "Studio preview failed"

    if isinstance(exc, AIUsageLimitExceededError):
        logger.warning("Studio %s hit the AI usage limit for effect %s: %s", stage, effect_id, exc)
        return HTTPException(status_code=429, detail=detail)

    if isinstance(exc, LocalAIConfigurationError) or (
        isinstance(exc, (AIImageError, AIVisionError)) and is_ai_configuration_error(exc)
    ):
        logger.warning("Studio %s blocked by AI configuration for effect %s: %s", stage, effect_id, exc)
        return HTTPException(status_code=409, detail=detail)

    if isinstance(exc, (AIImageError, AIVisionError)):
        logger.exception("Studio %s failed for effect %s: %s", stage, effect_id, exc)
        return HTTPException(status_code=502, detail=detail)

    logger.exception("Studio preview failed for effect %s: %s", effect_id, exc)
    return HTTPException(status_code=500, detail="Studio preview failed")


def _discard_studio_output(output_path: Path) -> None:
    """Remove a rendered file whose history row never landed."""
    for path in (output_path, output_path.with_suffix(output_path.suffix + ".thumb_400.jpg")):
        path.unlink(missing_ok=True)


async def _execute_studio_preview(
    *,
    db: Session,
    effect_id: str,
    parsed_config: dict,
    ai_vision_enabled: bool,
    prompt_enrichment_enabled: bool,
    asset_summary: Any,
    client: Any,
    source_asset_ids: list[str],
    generation_selection: StudioGenerationSelection,
) -> dict:
    settings = get_or_create_settings(db)

    # Resolve transient AI settings for Studio preview from schedules or active API keys
    if getattr(settings, "default_ai_provider", "none") == "none":
        prov, model = _resolve_ai_provider_for_studio(settings, db, "vision")
        settings.default_ai_provider = prov
        settings.default_ai_model = model

    if getattr(settings, "ai_image_provider", "none") == "none":
        prov, model = _resolve_ai_provider_for_studio(settings, db, "image")
        settings.ai_image_provider = prov
        settings.ai_image_model = model

    # An explicit per-preview choice wins over the automatic resolution.
    apply_generation_selection(settings, generation_selection)

    module = _get_supported_module(effect_id)
    from app.services.generation.config_validation import validate_module_config

    validate_module_config(effect_id, {"config": parsed_config})

    module_config = {
        **(getattr(module, "default_config", None) or {}),
        **parsed_config,
    }

    original_prompt_enrichment = getattr(settings, "ai_prompt_enrichment", False)
    settings.ai_prompt_enrichment = prompt_enrichment_enabled and effect_id.startswith("ai_")

    try:
        result = await run_module_off_loop(module, [asset_summary], module_config, client, settings)
    except HTTPException:
        raise
    except Exception as exc:
        raise _studio_http_error(exc, effect_id=effect_id, stage="generation") from exc
    finally:
        settings.ai_prompt_enrichment = original_prompt_enrichment

    task_id = f"studio-{uuid.uuid4().hex}"
    output_dir = get_settings().data_dir / "outputs"
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"{task_id}.png"
    output_path.write_bytes(result.image_bytes)

    try:
        vision_result = None
        if ai_vision_enabled:
            try:
                vision_result = await analyze_image(settings, result.image_bytes)
            except HTTPException:
                raise
            except Exception as exc:
                raise _studio_http_error(exc, effect_id=effect_id, stage="vision") from exc

        title = vision_result.title if vision_result else result.title
        summary = vision_result.summary if vision_result else result.summary
        tags = vision_result.tags if vision_result else []
        total_token_count = vision_result.token_count if vision_result else None
        provider = vision_result.provider if vision_result and vision_result.provider else result.provider
        model = vision_result.model if vision_result and vision_result.model else result.model

        row = GenerationHistoryModel(
            task_id=task_id,
            generation_type=result.generation_type or effect_id,
            status="PENDING_REVIEW",
            title=title,
            summary=summary,
            source_asset_ids=json.dumps(source_asset_ids),
            output_path=str(output_path),
            image_url=f"/api/generation/history/{task_id}/image",
            provider=provider,
            model=model,
            total_token_count=total_token_count,
            config_json=json.dumps(result.config or module_config),
            tags_json=json.dumps(tags),
        )
        db.add(row)
        db.add(EffectStatisticsLogModel(effect_id=row.generation_type, task_id=task_id))
        db.commit()
        db.refresh(row)
    except Exception:
        _discard_studio_output(output_path)
        raise

    record_history_snapshot(db, row)

    # Local effects report provider "local"; only a real image provider is a generation choice.
    used_provider = result.provider if result.provider and result.provider != "local" else None

    return {
        "task_id": task_id,
        "history_url": f"/history/{task_id}",
        "image_url": row.image_url,
        "module_name": effect_id,
        "title": row.title,
        "summary": row.summary,
        "generation_provider": used_provider,
        "generation_model": (result.model or None) if used_provider else None,
    }


@router.post("/preview")
@limiter.limit("5/minute")
async def create_studio_preview(
    file: UploadFile = File(...),
    effect_id: str = Form(...),
    config: str = Form("{}"),
    ai_vision_enabled: str | None = Form(None),
    prompt_enrichment_enabled: str | None = Form(None),
    generation_provider: str | None = Form(None),
    generation_model: str | None = Form(None),
    db: Session = Depends(get_db),
    _: None = Depends(require_auth),
    request: Request = None,
):
    parsed_config = _parse_config(config)
    selection = _resolve_generation_selection(generation_provider, generation_model)
    ai_vision = _parse_bool_form(ai_vision_enabled)
    prompt_enrichment = _parse_bool_form(prompt_enrichment_enabled)

    content = await read_studio_upload(file)
    validated = validate_studio_image_upload(
        filename=file.filename or "upload",
        content_type=file.content_type,
        content=content,
    )

    temp_root = get_settings().data_dir / "temp" / "studio"
    session_id, session_dir = create_studio_session_dir(temp_root)
    try:
        source_path = session_dir / f"source{validated.extension}"
        source_path.write_bytes(content)

        asset = build_studio_asset(
            session_id=session_id,
            path=source_path,
            original_file_name=file.filename or source_path.name,
            mime_type=validated.mime_type,
        )
        asset_summary = StudioAssetSummary(
            id=asset.id,
            original_file_name=asset.original_file_name,
            created_at=asset.created_at,
            mime_type=asset.mime_type,
        )
        local_client = StudioLocalAssetClient(temp_root=temp_root, assets={asset.id: asset})

        return await _execute_studio_preview(
            db=db,
            effect_id=effect_id,
            parsed_config=parsed_config,
            ai_vision_enabled=ai_vision,
            prompt_enrichment_enabled=prompt_enrichment,
            asset_summary=asset_summary,
            client=local_client,
            # A local upload has no Immich asset, so nothing downstream may resolve it.
            source_asset_ids=[],
            generation_selection=selection,
        )
    finally:
        remove_studio_session_dir(temp_root=temp_root, session_dir=session_dir)


@router.post("/preview/immich")
@limiter.limit("5/minute")
async def create_studio_preview_from_immich(
    payload: StudioImmichPreviewRequest,
    db: Session = Depends(get_db),
    _: None = Depends(require_auth),
    request: Request = None,
):
    selection = _resolve_generation_selection(payload.generation_provider, payload.generation_model)
    settings = get_or_create_settings(db)

    with handle_immich_errors():
        client = build_immich_client(settings)
        asset_info = await client.get_asset_info(payload.asset_id)

        # Confirm asset is an image
        asset_type = asset_info.get("type") or asset_info.get("assetType") or asset_info.get("asset_type")
        if asset_type != "IMAGE":
            raise HTTPException(status_code=400, detail="The selected Immich asset must be an image.")

        from app.immich.client import ImmichClient

        asset_summary = ImmichClient._coerce_asset_summary(asset_info)
        if not asset_summary:
            raise HTTPException(status_code=400, detail="Could not retrieve valid asset summary from Immich.")

    # Validate effect_id and retrieve module
    _ = _get_supported_module(payload.effect_id)

    return await _execute_studio_preview(
        db=db,
        effect_id=payload.effect_id,
        parsed_config=payload.config,
        ai_vision_enabled=payload.ai_vision_enabled,
        prompt_enrichment_enabled=payload.prompt_enrichment_enabled,
        asset_summary=asset_summary,
        client=client,
        source_asset_ids=[payload.asset_id],
        generation_selection=selection,
    )


@router.get("/modules", response_model=list[GenerationModuleResponse])
async def list_studio_modules(_: None = Depends(require_auth)) -> list[GenerationModuleResponse]:
    hidden_map = get_seed_hidden_map()
    modules = []
    for module in MODULES.values():
        if getattr(module, "source_asset_count", 1) != 1:
            continue
        if getattr(module, "source", None) == "builtin" and hidden_map.get(module.name, False):
            continue
        modules.append(
            GenerationModuleResponse(
                name=module.name,
                label=module.label,
                description=module.description,
                display_group=getattr(module, "display_group", None) or LOCAL_MODULE_GROUPS.get(module.name),
                default_weight=module.default_weight,
                default_config=module.default_config or {},
                config_schema=getattr(module, "config_schema", None) or [],
            )
        )
    return modules
