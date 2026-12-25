import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

import {
  createStudioPreview,
  createStudioPreviewFromImmich,
} from '../api/generation';

const okResponse = () =>
  new Response(
    JSON.stringify({
      task_id: 'studio-1',
      history_url: '/history/studio-1',
      image_url: '/api/x.png',
      module_name: 'ai_anime',
      title: 'Anime',
      summary: '',
      generation_provider: 'gemini',
      generation_model: 'gemini-2.5-flash-image',
    }),
    { status: 200, headers: { 'Content-Type': 'application/json' } },
  );

beforeEach(() => {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => okResponse()),
  );
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function lastFetchBody(): { body: BodyInit | null; url: string } {
  const calls = vi.mocked(fetch).mock.calls;
  const [url, init] = calls[calls.length - 1];
  return { body: init?.body ?? null, url: String(url) };
}

describe('studio preview generation overrides', () => {
  it('omits generation fields from multipart when auto is selected', async () => {
    const file = new File(['x'], 'a.jpg', { type: 'image/jpeg' });
    await createStudioPreview(
      file,
      'ai_anime',
      {},
      { generationProvider: 'auto' },
    );

    const { body, url } = lastFetchBody();
    expect(url).toContain('/api/studio/preview');
    const form = body as FormData;
    expect(form).toBeInstanceOf(FormData);
    expect(form.get('generation_provider')).toBeNull();
    expect(form.get('generation_model')).toBeNull();
  });

  it('appends the selected provider and model to multipart', async () => {
    const file = new File(['x'], 'a.jpg', { type: 'image/jpeg' });
    await createStudioPreview(
      file,
      'ai_anime',
      {},
      {
        generationProvider: 'gemini',
        generationModel: 'gemini-2.5-flash-image',
      },
    );

    const form = lastFetchBody().body as FormData;
    expect(form.get('generation_provider')).toBe('gemini');
    expect(form.get('generation_model')).toBe('gemini-2.5-flash-image');
  });

  it('omits an empty model so the provider default applies', async () => {
    const file = new File(['x'], 'a.jpg', { type: 'image/jpeg' });
    await createStudioPreview(
      file,
      'ai_anime',
      {},
      {
        generationProvider: 'openrouter',
        generationModel: '   ',
      },
    );

    const form = lastFetchBody().body as FormData;
    expect(form.get('generation_provider')).toBe('openrouter');
    expect(form.get('generation_model')).toBeNull();
  });

  it('sends generation fields in the immich JSON body', async () => {
    await createStudioPreviewFromImmich(
      'asset-1',
      'ai_anime',
      {},
      {
        generationProvider: 'byteplus',
        generationModel: 'seedream-5-0-260128',
      },
    );

    const { body, url } = lastFetchBody();
    expect(url).toContain('/api/studio/preview/immich');
    expect(JSON.parse(String(body))).toEqual({
      asset_id: 'asset-1',
      effect_id: 'ai_anime',
      config: {},
      ai_vision_enabled: false,
      prompt_enrichment_enabled: false,
      generation_provider: 'byteplus',
      generation_model: 'seedream-5-0-260128',
    });
  });

  it('leaves generation fields out of the immich JSON when auto is selected', async () => {
    await createStudioPreviewFromImmich(
      'asset-1',
      'ai_anime',
      {},
      {
        generationProvider: 'none',
        generationModel: 'gpt-image-1',
      },
    );

    const payload = JSON.parse(String(lastFetchBody().body));
    expect('generation_provider' in payload).toBe(false);
    expect('generation_model' in payload).toBe(false);
  });
});
