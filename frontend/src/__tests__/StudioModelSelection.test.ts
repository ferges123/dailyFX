import { describe, expect, it } from 'vitest';

import { getImageModelOptions } from '../pages/Settings/AIProviderSettingsSection';
import {
  buildStudioGenerationOverride,
  isStudioClosedModelProvider,
  isStudioGenerationProvider,
  nextStudioModelForProvider,
  studioImageModelOptions,
  STUDIO_IMAGE_PROVIDER_OPTIONS,
} from '../pages/Studio/studioModelSelection';

describe('studio generation override selection', () => {
  it('offers only providers that can generate images', () => {
    expect(STUDIO_IMAGE_PROVIDER_OPTIONS.map((option) => option.value)).toEqual(
      ['gemini', 'openai', 'openrouter', 'byteplus', 'local'],
    );
    expect(isStudioGenerationProvider('xiaomi')).toBe(false);
    expect(isStudioGenerationProvider('auto')).toBe(false);
  });

  it('never sends an override for local effects or auto provider', () => {
    expect(
      buildStudioGenerationOverride({
        effectId: 'pencil_sketch',
        provider: 'gemini',
        model: 'gemini-2.5-flash-image',
      }),
    ).toEqual({});
    expect(
      buildStudioGenerationOverride({
        effectId: 'ai_anime',
        provider: 'auto',
        model: 'gemini-2.5-flash-image',
      }),
    ).toEqual({});
  });

  it('sends the provider and trims the model', () => {
    expect(
      buildStudioGenerationOverride({
        effectId: 'ai_anime',
        provider: 'gemini',
        model: '  gemini-3-pro-image-preview ',
      }),
    ).toEqual({
      generationProvider: 'gemini',
      generationModel: 'gemini-3-pro-image-preview',
    });
  });

  it('drops an empty model so the provider default applies', () => {
    expect(
      buildStudioGenerationOverride({
        effectId: 'ai_anime',
        provider: 'local',
        model: '',
      }),
    ).toEqual({ generationProvider: 'local' });
  });

  it('resets the model to a value valid for the new provider', () => {
    expect(nextStudioModelForProvider('openai', 'gemini-2.5-flash-image')).toBe(
      'gpt-image-1',
    );
    expect(
      nextStudioModelForProvider('gemini', 'gemini-3-pro-image-preview'),
    ).toBe('gemini-3-pro-image-preview');
    expect(nextStudioModelForProvider('local', 'gpt-image-1')).toBe('');
    expect(nextStudioModelForProvider('auto', 'gpt-image-1')).toBe('');
  });
});

describe('studio image model catalog', () => {
  it('keeps only the models the Studio backend accepts for a closed provider', () => {
    const live = [
      { label: 'DALL-E 3', value: 'dall-e-3' },
      { label: 'gpt-image-1.5', value: 'gpt-image-1.5' },
    ];
    expect(studioImageModelOptions('openai', live)).toEqual([
      { label: 'gpt-image-1.5', value: 'gpt-image-1.5' },
    ]);
    expect(isStudioClosedModelProvider('openai')).toBe(true);
    expect(isStudioClosedModelProvider('byteplus')).toBe(false);
  });

  it('falls back to the accepted catalog when the live list has none of them', () => {
    expect(
      studioImageModelOptions('gemini', [
        { label: 'Imagen 3', value: 'imagen-3.0-generate-002' },
      ]),
    ).toEqual([
      {
        label: 'gemini-2.5-flash-image',
        value: 'gemini-2.5-flash-image',
      },
      {
        label: 'gemini-3.1-flash-image-preview',
        value: 'gemini-3.1-flash-image-preview',
      },
      {
        label: 'gemini-3-pro-image-preview',
        value: 'gemini-3-pro-image-preview',
      },
    ]);
  });

  it('leaves free-form providers on the live list or its fallback', () => {
    const live = [{ label: 'Flux', value: 'black-forest-labs/flux-1-schnell' }];
    expect(studioImageModelOptions('openrouter', live)).toEqual(live);
    expect(studioImageModelOptions('openrouter', [])).toEqual([]);
    expect(studioImageModelOptions('byteplus', [])).toEqual(
      getImageModelOptions('byteplus'),
    );
  });
});
