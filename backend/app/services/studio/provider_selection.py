"""Per-preview generation provider/model selection for Studio previews.

Studio resolves a provider automatically from schedules and configured keys when the persisted
settings say "none"; this module lets a single preview override that choice without touching
the global settings row.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.services.generation.ai_image import IMAGE_MODEL_CATALOGS, SUPPORTED_IMAGE_PROVIDERS

GENERATION_FIELD_MAX_LENGTH = 100

# Spellings that mean "no explicit choice, keep the automatic resolution". Schedules and the
# settings payloads use "none" for an unset provider, and the UI default option is "auto".
AUTO_PROVIDER_VALUES = frozenset({"auto", "none"})

# Providers that address a deployment-specific endpoint and cannot render from a bare provider id.
MODEL_REQUIRED_PROVIDERS = frozenset({"byteplus"})


class StudioProviderSelectionError(ValueError):
    """The requested generation provider/model pair cannot render a Studio preview."""


@dataclass(frozen=True)
class StudioGenerationSelection:
    provider: str | None
    model: str | None

    @property
    def is_override(self) -> bool:
        return self.provider is not None


def resolve_generation_selection(provider: str | None, model: str | None) -> StudioGenerationSelection:
    """Validate a per-preview provider/model pair, or return the no-op selection."""
    requested_provider = (provider or "").strip().lower()
    requested_model = (model or "").strip()

    if len(requested_provider) > GENERATION_FIELD_MAX_LENGTH or len(requested_model) > GENERATION_FIELD_MAX_LENGTH:
        raise StudioProviderSelectionError(
            f"generation_provider and generation_model must be at most {GENERATION_FIELD_MAX_LENGTH} characters"
        )

    if not requested_provider:
        if requested_model:
            raise StudioProviderSelectionError("generation_model requires generation_provider")
        return StudioGenerationSelection(None, None)

    if requested_provider in AUTO_PROVIDER_VALUES:
        if requested_model:
            raise StudioProviderSelectionError(
                f"generation_model requires a concrete generation_provider, not '{requested_provider}'"
            )
        return StudioGenerationSelection(None, None)

    if requested_provider not in SUPPORTED_IMAGE_PROVIDERS:
        raise StudioProviderSelectionError(
            f"Unsupported generation provider '{requested_provider}'. "
            f"Supported providers: {', '.join(SUPPORTED_IMAGE_PROVIDERS)}."
        )

    catalog = IMAGE_MODEL_CATALOGS.get(requested_provider)
    if catalog is not None and requested_model and requested_model not in catalog[1]:
        raise StudioProviderSelectionError(
            f"Unsupported model '{requested_model}' for provider '{requested_provider}'. "
            f"Supported models: {', '.join(sorted(catalog[1]))}."
        )

    if requested_provider in MODEL_REQUIRED_PROVIDERS and not requested_model:
        raise StudioProviderSelectionError(f"generation_model is required for provider '{requested_provider}'")

    return StudioGenerationSelection(requested_provider, requested_model or None)


def apply_generation_selection(settings, selection: StudioGenerationSelection) -> None:
    """Pin the transient image settings of this request to the selected pair.

    ``ai_image_provider``/``ai_image_model`` are unmapped attributes, so this only affects the
    current preview; an empty model keeps the provider default resolved in ``ai_image``.
    """
    if not selection.is_override:
        return
    settings.ai_image_provider = selection.provider
    settings.ai_image_model = selection.model or ""
