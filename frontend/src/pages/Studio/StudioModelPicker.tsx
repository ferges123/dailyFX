import { useEffect, useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';

import { getProviderModels } from '../../api/client';
import { ProviderModelField } from '../../components/FormUI';
import {
  isAiStudioEffect,
  isStudioClosedModelProvider,
  isStudioGenerationProvider,
  nextStudioModelForProvider,
  studioImageModelOptions,
  STUDIO_AUTO_PROVIDER,
  STUDIO_FREE_TEXT_IMAGE_PROVIDERS,
  STUDIO_IMAGE_PROVIDER_OPTIONS,
} from './studioModelSelection';

export type StudioGenerationChoice = {
  provider: string;
  model: string;
};

export const autoStudioGenerationChoice: StudioGenerationChoice = {
  provider: STUDIO_AUTO_PROVIDER,
  model: '',
};

export function StudioModelPicker({
  effectId,
  value,
  onChange,
}: {
  effectId: string;
  value: StudioGenerationChoice;
  onChange: (next: StudioGenerationChoice) => void;
}) {
  const usesAi = isAiStudioEffect(effectId);
  const provider = isStudioGenerationProvider(value.provider)
    ? value.provider
    : 'none';
  const modelsQuery = useQuery({
    queryKey: ['provider-models', provider],
    queryFn: () => getProviderModels(provider),
    enabled: usesAi && provider !== 'none',
    staleTime: 5 * 60 * 1000,
    retry: false,
  });

  const modelOptions = useMemo(
    () =>
      studioImageModelOptions(provider, modelsQuery.data?.image_models ?? []),
    [modelsQuery.data, provider],
  );
  const closedCatalog = isStudioClosedModelProvider(provider);

  useEffect(() => {
    // A live catalog can drop the model chosen from the fallback list; a closed provider has no
    // custom id to fall back on, so keep the selection on something the backend accepts.
    if (!usesAi || !closedCatalog || modelOptions.length === 0) return;
    if (modelOptions.some((option) => option.value === value.model)) return;
    onChange({ provider: value.provider, model: modelOptions[0].value });
  }, [
    usesAi,
    closedCatalog,
    modelOptions,
    onChange,
    value.provider,
    value.model,
  ]);

  return (
    <ProviderModelField
      label="Image model"
      note={
        usesAi
          ? undefined
          : 'This effect renders locally, so no image provider is used.'
      }
      disabled={!usesAi}
      provider={provider}
      noneLabel="Auto (from settings)"
      providerOptions={STUDIO_IMAGE_PROVIDER_OPTIONS}
      onProviderChange={(next) =>
        onChange({
          provider: next === 'none' ? STUDIO_AUTO_PROVIDER : next,
          model: nextStudioModelForProvider(next, value.model),
        })
      }
      model={value.model}
      modelOptions={modelOptions}
      allowCustom={!closedCatalog}
      onModelChange={(model) => onChange({ provider: value.provider, model })}
      freeTextProviders={STUDIO_FREE_TEXT_IMAGE_PROVIDERS}
      providerHelp="Overrides the image provider for this preview only."
      modelPlaceholder="e.g. your-local-model"
    />
  );
}
