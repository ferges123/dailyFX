import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';

import { StudioPage } from '../pages/StudioPage';
import * as client from '../api/client';

vi.mock('../api/client', async () => {
  return {
    getStudioModules: vi.fn(async () => [
      {
        name: 'pencil_sketch',
        label: 'Pencil Sketch',
        description: 'Sketch effect',
        display_group: 'Artistic',
        default_weight: 1,
        default_config: {},
        config_schema: [],
      },
      {
        name: 'ai_anime',
        label: 'AI Anime',
        description: 'AI style',
        display_group: 'Illustration',
        default_weight: 1,
        default_config: {},
        config_schema: [],
      },
    ]),
    createStudioPreview: vi.fn(),
    createStudioPreviewFromImmich: vi.fn(),
    getProviderModels: vi.fn(),
    getImmichAlbums: vi.fn(async () => ({
      items: [
        {
          id: 'immich-album-1',
          album_name: 'Summer 2026',
          asset_count: 1,
          thumbnail_asset_id: 'immich-asset-1',
        },
      ],
      total: 1,
      count: 1,
      pages: 1,
      current_page: 1,
    })),
    getImmichAssets: vi.fn(async () => ({
      items: [
        {
          id: 'immich-asset-1',
          original_file_name: 'sunset.jpg',
          created_at: '2026-06-26T12:00:00Z',
          updated_at: null,
          mime_type: 'image/jpeg',
          asset_type: 'IMAGE',
          people: [],
        },
      ],
      total: 1,
      count: 1,
      next_page: null,
    })),
    getImmichAssetThumbnailUrl: vi.fn(
      (id: string) => `/api/immich/assets/${id}/thumbnail`,
    ),
    getImmichFilterOptions: vi.fn(async () => ({ albums: [], people: [] })),
    getApiUrl: (path: string) => path,
  };
});

beforeEach(() => {
  window.URL.createObjectURL = vi.fn(() => 'mock-object-url');
  window.URL.revokeObjectURL = vi.fn();
  stubProviderModels(DEFAULT_IMAGE_MODELS);
});
afterEach(() => {
  vi.clearAllMocks();
});

type ModelOption = { label: string; value: string };

// "gemini-live-image" is listed by the provider but rejected by the Studio catalog.
const DEFAULT_IMAGE_MODELS: Record<string, ModelOption[]> = {
  gemini: [
    { label: 'gemini-2.5-flash-image', value: 'gemini-2.5-flash-image' },
    {
      label: 'gemini-3-pro-image-preview',
      value: 'gemini-3-pro-image-preview',
    },
    { label: 'gemini-live-image', value: 'gemini-live-image' },
  ],
  openai: [{ label: 'gpt-image-1', value: 'gpt-image-1' }],
};

function stubProviderModels(imageModels: Record<string, ModelOption[]>) {
  vi.mocked(client.getProviderModels).mockImplementation(
    async (provider: string) => ({
      vision_models: [],
      image_models: imageModels[provider] ?? [],
    }),
  );
}

function renderStudio() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <StudioPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function dropLocalImage() {
  const dropzone = await screen.findByText('Choose image');
  const file = new File(['dummy content'], 'test-image.jpg', {
    type: 'image/jpeg',
  });
  fireEvent.drop(dropzone, { dataTransfer: { files: [file] } });
  return file;
}

function modelControl(): HTMLElement {
  return screen.getByLabelText(/^Model/);
}

function modelOptionValues(): string[] {
  return Array.from(
    (modelControl() as HTMLSelectElement).querySelectorAll('option'),
  ).map((option) => option.value);
}

function pickProvider(value: string) {
  fireEvent.change(screen.getByLabelText('Provider'), {
    target: { value },
  });
}

function createPreview() {
  fireEvent.click(screen.getByRole('button', { name: /create preview/i }));
}

describe('StudioPage image model selection', () => {
  it('defaults to auto and sends no generation fields', async () => {
    renderStudio();
    await screen.findByText('AI Anime');

    expect(screen.getByLabelText('Provider')).toHaveValue('none');
    expect(modelControl()).toBeDisabled();
    expect(screen.getByText('Auto (from settings)')).toBeInTheDocument();
    expect(vi.mocked(client.getProviderModels)).not.toHaveBeenCalled();

    await dropLocalImage();
    createPreview();

    await waitFor(() => {
      expect(client.createStudioPreview).toHaveBeenCalledWith(
        expect.any(File),
        'ai_anime',
        {},
        { aiVisionEnabled: false, promptEnrichmentEnabled: false },
      );
    });
  });

  it('lists only generation providers and loads the real model catalog', async () => {
    renderStudio();
    await screen.findByText('AI Anime');

    const providerSelect = screen.getByLabelText('Provider');
    const providerValues = Array.from(
      providerSelect.querySelectorAll('option'),
    ).map((option) => option.value);
    expect(providerValues).toEqual([
      'none',
      'gemini',
      'openai',
      'openrouter',
      'byteplus',
      'local',
    ]);

    pickProvider('gemini');
    await waitFor(() => {
      expect(client.getProviderModels).toHaveBeenCalledWith('gemini');
    });

    const modelSelect = modelControl();
    expect(modelSelect).toHaveValue('gemini-2.5-flash-image');
    await waitFor(() => {
      expect(modelOptionValues()).toEqual([
        'gemini-2.5-flash-image',
        'gemini-3-pro-image-preview',
      ]);
    });
    // The backend catalog for gemini is closed, so no free-text path is offered.
    expect(
      screen.queryByRole('button', { name: /use custom model id/i }),
    ).not.toBeInTheDocument();
  });

  it('follows the live catalog when it drops the fallback default', async () => {
    stubProviderModels({
      openai: [
        { label: 'DALL-E 3', value: 'dall-e-3' },
        { label: 'gpt-image-1.5', value: 'gpt-image-1.5' },
      ],
    });
    renderStudio();
    await screen.findByText('AI Anime');

    pickProvider('openai');
    await waitFor(() => {
      expect(modelControl()).toHaveValue('gpt-image-1.5');
    });
    expect(modelOptionValues()).toEqual(['gpt-image-1.5']);

    await dropLocalImage();
    createPreview();

    await waitFor(() => {
      expect(client.createStudioPreview).toHaveBeenCalledWith(
        expect.any(File),
        'ai_anime',
        {},
        {
          aiVisionEnabled: false,
          promptEnrichmentEnabled: false,
          generationProvider: 'openai',
          generationModel: 'gpt-image-1.5',
        },
      );
    });
  });

  it('still allows a custom model id for a free-form provider', async () => {
    renderStudio();
    await screen.findByText('AI Anime');

    pickProvider('byteplus');
    await waitFor(() => {
      expect(modelOptionValues()).toContain('__custom__');
    });
    fireEvent.click(
      screen.getByRole('button', { name: /use custom model id/i }),
    );
    fireEvent.change(modelControl(), {
      target: { value: 'my-seedream-endpoint' },
    });

    await dropLocalImage();
    createPreview();

    await waitFor(() => {
      expect(client.createStudioPreview).toHaveBeenCalledWith(
        expect.any(File),
        'ai_anime',
        {},
        {
          aiVisionEnabled: false,
          promptEnrichmentEnabled: false,
          generationProvider: 'byteplus',
          generationModel: 'my-seedream-endpoint',
        },
      );
    });
  });

  it('resets the model when the provider changes', async () => {
    renderStudio();
    await screen.findByText('AI Anime');

    pickProvider('gemini');
    await waitFor(() => {
      expect(modelControl()).toHaveValue('gemini-2.5-flash-image');
    });

    pickProvider('openai');
    await waitFor(() => {
      expect(modelControl()).toHaveValue('gpt-image-1');
    });

    pickProvider('local');
    await waitFor(() => {
      expect(modelControl()).toHaveValue('');
    });

    pickProvider('none');
    await waitFor(() => {
      expect(modelControl()).toBeDisabled();
    });
  });

  it('sends the selected provider and model for a local upload', async () => {
    renderStudio();
    await screen.findByText('AI Anime');

    pickProvider('gemini');
    await waitFor(() => {
      expect(modelOptionValues()).toContain('gemini-3-pro-image-preview');
    });
    fireEvent.change(modelControl(), {
      target: { value: 'gemini-3-pro-image-preview' },
    });

    await dropLocalImage();
    createPreview();

    await waitFor(() => {
      expect(client.createStudioPreview).toHaveBeenCalledWith(
        expect.any(File),
        'ai_anime',
        {},
        {
          aiVisionEnabled: false,
          promptEnrichmentEnabled: false,
          generationProvider: 'gemini',
          generationModel: 'gemini-3-pro-image-preview',
        },
      );
    });
  });

  it('sends only the provider when the model is left empty', async () => {
    renderStudio();
    await screen.findByText('AI Anime');

    pickProvider('openrouter');
    expect(modelControl()).toHaveValue('');

    await dropLocalImage();
    createPreview();

    await waitFor(() => {
      expect(client.createStudioPreview).toHaveBeenCalledWith(
        expect.any(File),
        'ai_anime',
        {},
        {
          aiVisionEnabled: false,
          promptEnrichmentEnabled: false,
          generationProvider: 'openrouter',
        },
      );
    });
  });

  it('keeps the picker visible but disabled for non-AI effects', async () => {
    renderStudio();
    await screen.findByText('AI Anime');

    pickProvider('gemini');
    await waitFor(() => {
      expect(modelControl()).toHaveValue('gemini-2.5-flash-image');
    });

    fireEvent.change(screen.getByLabelText('Effect'), {
      target: { value: 'pencil_sketch' },
    });

    expect(screen.getByLabelText('Provider')).toBeDisabled();
    expect(modelControl()).toBeDisabled();
    expect(
      screen.getByText(
        'This effect renders locally, so no image provider is used.',
      ),
    ).toBeInTheDocument();

    await dropLocalImage();
    createPreview();

    await waitFor(() => {
      expect(client.createStudioPreview).toHaveBeenCalledWith(
        expect.any(File),
        'pencil_sketch',
        {},
        { aiVisionEnabled: false, promptEnrichmentEnabled: false },
      );
    });
  });

  it('sends the selection for an Immich source and reports the used pair', async () => {
    vi.mocked(client.createStudioPreviewFromImmich).mockResolvedValue({
      task_id: 'studio-1',
      history_url: '/history/studio-1',
      image_url: '/api/x.png',
      module_name: 'ai_anime',
      title: 'Anime',
      summary: '',
      generation_provider: 'gemini',
      generation_model: 'gemini-2.5-flash-image',
    });

    renderStudio();
    await screen.findByText('AI Anime');

    pickProvider('gemini');
    await waitFor(() => {
      expect(modelControl()).toHaveValue('gemini-2.5-flash-image');
    });

    fireEvent.click(
      await screen.findByRole('button', { name: /browse immich/i }),
    );
    fireEvent.click(await screen.findByText('Summer 2026'));
    const assetThumb = await screen.findByAltText('sunset.jpg');
    fireEvent.click(assetThumb);
    expect(
      await screen.findByText(
        'Immich Photo (Click or drag to change to local upload)',
      ),
    ).toBeInTheDocument();

    createPreview();

    await waitFor(() => {
      expect(client.createStudioPreviewFromImmich).toHaveBeenCalledWith(
        'immich-asset-1',
        'ai_anime',
        {},
        {
          aiVisionEnabled: false,
          promptEnrichmentEnabled: false,
          generationProvider: 'gemini',
          generationModel: 'gemini-2.5-flash-image',
        },
      );
    });
    expect(
      await screen.findByText('Rendered with gemini · gemini-2.5-flash-image'),
    ).toBeInTheDocument();
  });
});
