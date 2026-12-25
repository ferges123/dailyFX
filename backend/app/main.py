import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

logger = logging.getLogger(__name__)
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from app.api.routes_ai_effects import router as ai_effects_router
from app.api.routes_audit import router as audit_router
from app.api.routes_debug import router as debug_router
from app.api.routes_generation import router as generation_router
from app.api.routes_generation_actions import router as generation_actions_router
from app.api.routes_generation_stats import router as generation_stats_router
from app.api.routes_health import router as health_router
from app.api.routes_immich import router as immich_router
from app.api.routes_metrics import router as metrics_router
from app.api.routes_presets import router as presets_router
from app.api.routes_push import router as push_router
from app.api.routes_queue import router as queue_router
from app.api.routes_schedules import router as schedules_router
from app.api.routes_settings import router as settings_router
from app.api.routes_studio import router as studio_router
from app.config import get_settings
from app.database import init_db
from app.limiter import limiter
from app.observability.logging import setup_logging
from app.version import APP_VERSION

setup_logging()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    from app.database import SessionLocal
    from app.services.generation.tasks import reset_stuck_tasks_on_startup
    from app.services.studio.validation import prune_studio_temp_sessions

    db = SessionLocal()
    try:
        reset_stuck_tasks_on_startup(db, reason="Interrupted by system restart")
    except Exception:
        db.rollback()
    finally:
        db.close()

    try:
        pruned_sessions = prune_studio_temp_sessions(get_settings().data_dir / "temp" / "studio")
        if pruned_sessions:
            logger.info("Pruned %d stale Studio scratch session(s)", pruned_sessions)
    except Exception:
        logger.exception("Failed to prune Studio scratch sessions")

    yield


app = FastAPI(
    title="DailyFX for Immich",
    description="Self-hosted creative companion for Immich. Transform your photo library with 40+ built-in effects and AI-generated styles.",
    version=APP_VERSION,
    license_info={
        "name": "PolyForm Noncommercial License 1.0.0",
        "url": "https://polyformproject.org/licenses/noncommercial/1.0.0/",
    },
    openapi_tags=[
        {"name": "health", "description": "API and component health checks"},
        {"name": "settings", "description": "Application settings and provider connection tests"},
        {"name": "immich", "description": "Immich asset search, thumbnails, EXIF metadata, and filter options"},
        {"name": "generation", "description": "Image generation pipeline, history, accept/reject, and SSE stream"},
        {"name": "ai-effects", "description": "Manage AI effect definitions (CRUD, import/export)"},
        {"name": "presets", "description": "Filter, effect, and notification presets"},
        {"name": "schedules", "description": "Automation schedules for recurring generation"},
        {"name": "studio", "description": "Manual effect preview on uploaded images"},
        {"name": "notifications", "description": "Web Push subscriptions and VAPID key"},
        {"name": "metrics", "description": "Prometheus-style metrics endpoint"},
        {"name": "debug", "description": "Debug endpoints (logs, scheduler state)"},
    ],
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
    swagger_ui_parameters={"persistAuthorization": True},
    lifespan=lifespan,
)


def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi

    openapi_schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
        tags=app.openapi_tags,
        license_info=app.license_info,
    )
    openapi_schema.setdefault("components", {})["securitySchemes"] = {
        "HTTPBearer": {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "Token",
            "description": "Enter your APP_ACCESS_TOKEN here.",
        }
    }
    app.openapi_schema = openapi_schema
    return app.openapi_schema


app.openapi = custom_openapi
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)

from fastapi import Request
from fastapi.responses import JSONResponse

from app.services.generation.config_validation import ConfigValidationError
from app.services.local_ai import LocalAIConfigurationError
from app.services.studio.validation import StudioUploadValidationError


@app.exception_handler(StudioUploadValidationError)
async def studio_upload_validation_handler(request: Request, exc: StudioUploadValidationError):
    logger.exception("Studio upload validation error: %s", exc)
    return JSONResponse(status_code=415, content={"detail": "Invalid studio upload payload"})


@app.exception_handler(LocalAIConfigurationError)
async def local_ai_configuration_handler(request: Request, exc: LocalAIConfigurationError):
    logger.exception("Local AI configuration error: %s", exc)
    return JSONResponse(status_code=400, content={"detail": "Local AI configuration error"})


@app.exception_handler(ConfigValidationError)
async def config_validation_handler(request: Request, exc: ConfigValidationError):
    # The message names the offending field and its limits, which is what the UI needs
    # to let a user correct an effect configuration.
    logger.warning("Config validation error: %s", exc)
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError):
    logger.exception("Value error occurred: %s", exc)
    return JSONResponse(status_code=400, content={"detail": "Invalid request value"})


app.add_middleware(
    CORSMiddleware,
    allow_origins=get_settings().cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health_router)
app.include_router(immich_router)
app.include_router(settings_router)
app.include_router(generation_router)
app.include_router(generation_actions_router)
app.include_router(generation_stats_router)
app.include_router(push_router)
app.include_router(debug_router)
app.include_router(presets_router)
app.include_router(ai_effects_router)
app.include_router(schedules_router)
app.include_router(studio_router)
app.include_router(metrics_router)
app.include_router(audit_router)
app.include_router(queue_router)
