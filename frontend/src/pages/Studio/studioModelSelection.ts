import { getImageModelOptions } from '../Settings/AIProviderSettingsSection';

export const STUDIO_AUTO_PROVIDER = 'auto';

// Mirrors SUPPORTED_IMAGE_PROVIDERS in backend/app/services/generation/ai_image.py; "xiaomi" is
// vision-only and "none"/"auto" mean "no override", so neither belongs here.
export const STUDIO_IMAGE_PROVIDER_OPTIONS = [
  { label: 'Gemini', value: 'gemini' },
  { label: 'OpenAI', value: 'openai' },
  { label: 'OpenRouter', value: 'openrouter' },
  { label: 'BytePlus', value: 'byteplus' },
  { label: 'Local AI', value: 'local' },
];

export const STUDIO_FREE_TEXT_IMAGE_PROVIDERS = ['openrouter', 'local'];

// Mirrors IMAGE_MODEL_CATALOGS in backend/app/services/generation/ai_image.py: Studio answers 422
// for any other model of these providers, even when the provider itself lists it.
const STUDIO_CLOSED_IMAGE_MODELS: Record<string, string[]> = {
  openai: ['gpt-image-1', 'gpt-image-1-mini', 'gpt-image-1.5'],
  gemini: [
    'gemini-2.5-flash-image',
    'gemini-3.1-flash-image-preview',
    'gemini-3-pro-image-preview',
  ],
};

export type StudioModelOption = { label: string; value: string };

export function isAiStudioEffect(effectId: string) {
  return effectId.startsWith('ai_');
}

export function isStudioGenerationProvider(provider: string) {
  return STUDIO_IMAGE_PROVIDER_OPTIONS.some(
    (option) => option.value === provider,
  );
}

export function isStudioClosedModelProvider(provider: string) {
  return provider in STUDIO_CLOSED_IMAGE_MODELS;
}

export function studioImageModelOptions(
  provider: string,
  liveModels: StudioModelOption[],
): StudioModelOption[] {
  const closed = STUDIO_CLOSED_IMAGE_MODELS[provider];
  if (closed) {
    const allowed = new Set(closed);
    const listed = liveModels.filter((model) => allowed.has(model.value));
    return listed.length > 0
      ? listed
      : closed.map((value) => ({ label: value, value }));
  }
  return liveModels.length > 0 ? liveModels : getImageModelOptions(provider);
}

export function nextStudioModelForProvider(
  provider: string,
  currentModel: string,
): string {
  if (!isStudioGenerationProvider(provider)) return '';
  const options = studioImageModelOptions(provider, []);
  if (options.some((option) => option.value === currentModel)) {
    return currentModel;
  }
  return options[0]?.value ?? '';
}

export type StudioGenerationOverride = {
  generationProvider?: string;
  generationModel?: string;
};

export function buildStudioGenerationOverride({
  effectId,
  provider,
  model,
}: {
  effectId: string;
  provider: string;
  model: string;
}): StudioGenerationOverride {
  if (!isAiStudioEffect(effectId)) return {};
  if (!isStudioGenerationProvider(provider)) return {};
  const trimmedModel = model.trim();
  return {
    generationProvider: provider,
    ...(trimmedModel ? { generationModel: trimmedModel } : {}),
  };
}
