import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { ConfirmModal } from '../components/ConfirmModal';
import { ConfirmDeleteModal } from '../pages/History/ConfirmDeleteModal';
import { LightboxModal } from '../pages/History/LightboxModal';
import { UploadModal } from '../pages/History/UploadModal';
import { type GenerationHistoryEntry } from '../api/client';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

describe('ConfirmModal', () => {
  it('renders title, description, and triggers callbacks', () => {
    const onConfirm = vi.fn();
    const onClose = vi.fn();
    render(
      <ConfirmModal
        isOpen={true}
        title="Confirm action"
        description="Are you sure?"
        onConfirm={onConfirm}
        onClose={onClose}
      />,
    );

    expect(screen.getByText('Confirm action')).toBeInTheDocument();
    expect(screen.getByText('Are you sure?')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }));
    expect(onConfirm).toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(onClose).toHaveBeenCalled();
  });
});

describe('ConfirmDeleteModal', () => {
  it('renders and handles confirmation click', () => {
    const onConfirm = vi.fn();
    const onClose = vi.fn();

    render(
      <ConfirmDeleteModal
        isOpen={true}
        onClose={onClose}
        onConfirm={onConfirm}
        variant="rejected"
        isPending={false}
      />,
    );

    expect(screen.getByText('Delete rejected items?')).toBeInTheDocument();

    const deleteBtn = screen.getByRole('button', { name: 'Delete Rejected' });
    fireEvent.click(deleteBtn);
    expect(onConfirm).toHaveBeenCalled();

    const cancelBtn = screen.getByRole('button', { name: 'Cancel' });
    fireEvent.click(cancelBtn);
    expect(onClose).toHaveBeenCalled();
  });
});

describe('LightboxModal', () => {
  it('replaces the effect with the original image instead of layering both', () => {
    const mockEntry = {
      task_id: 'task-123',
      title: 'Test Lightbox Title',
      source_asset_ids: JSON.stringify(['source-asset-123']),
    } as unknown as GenerationHistoryEntry;

    render(
      <QueryClientProvider client={new QueryClient()}>
        <LightboxModal
          isOpen={true}
          imageUrl="http://test.com/effect.png"
          entry={mockEntry}
          exif={null}
          onClose={vi.fn()}
        />
      </QueryClientProvider>,
    );

    expect(screen.getByAltText('Preview')).toBeInTheDocument();
    expect(screen.queryByAltText('Original Preview')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Show Original' }));

    expect(screen.queryByAltText('Preview')).not.toBeInTheDocument();
    expect(screen.getByAltText('Original Preview')).toHaveAttribute(
      'src',
      '/api/immich/assets/source-asset-123/thumbnail?size=preview',
    );
  });

  it('does not request an Immich original for a local Studio preview', () => {
    const mockEntry = {
      task_id: 'studio-123',
      title: 'Studio Pencil Sketch',
      source_asset_ids: JSON.stringify(['studio://6f2a9c/source.jpg']),
    } as unknown as GenerationHistoryEntry;

    render(
      <QueryClientProvider client={new QueryClient()}>
        <LightboxModal
          isOpen={true}
          imageUrl="http://test.com/effect.png"
          entry={mockEntry}
          exif={null}
          onClose={vi.fn()}
        />
      </QueryClientProvider>,
    );

    expect(screen.queryByRole('button', { name: 'Show Original' })).not.toBeInTheDocument();
    expect(screen.queryByAltText('Original Preview')).not.toBeInTheDocument();
  });

  it('renders image preview and details correctly', () => {
    const onClose = vi.fn();
    const mockEntry = {
      task_id: 'task-123',
      title: 'Test Lightbox Title',
      summary: 'A beautiful sunset',
      created_at: '2026-06-19T12:00:00Z',
      output_format: 'jpg',
      source_asset_ids: null,
    } as unknown as GenerationHistoryEntry;

    const mockExif = {
      make: 'Apple',
      model: 'iPhone 15 Pro',
      fileSizeInByte: 2048,
      latitude: 52.2297,
      longitude: 21.0122,
      city: 'Warsaw',
      state: 'Masovian Voivodeship',
      country: 'Poland',
    };

    const queryClient = new QueryClient();
    render(
      <QueryClientProvider client={queryClient}>
        <LightboxModal
          isOpen={true}
          imageUrl="http://test.com/img.png"
          entry={mockEntry}
          exif={mockExif}
          onClose={onClose}
        />
      </QueryClientProvider>,
    );

    expect(screen.getByAltText('Preview')).toBeInTheDocument();
    expect(screen.getByText('Test Lightbox Title')).toBeInTheDocument();
    expect(screen.getByText('A beautiful sunset')).toBeInTheDocument();
    expect(screen.getByText('Apple iPhone 15 Pro')).toBeInTheDocument();
    expect(
      screen.getByText('Warsaw, Masovian Voivodeship, Poland'),
    ).toBeInTheDocument();
    expect(screen.queryByText('52.22970, 21.01220')).not.toBeInTheDocument();

    const closeBtn = screen.getByRole('button', { name: 'Close' });
    fireEvent.click(closeBtn);
    expect(onClose).toHaveBeenCalled();
  });

  it('renders full screen toggle button and handles toggle and Escape key correctly', () => {
    const onClose = vi.fn();
    const mockEntry = {
      task_id: 'task-123',
      title: 'Test Lightbox Title',
      source_asset_ids: null,
    } as unknown as GenerationHistoryEntry;

    const requestFullscreenMock = vi.fn().mockResolvedValue(undefined);
    const exitFullscreenMock = vi.fn().mockResolvedValue(undefined);

    const origRequestFs = HTMLElement.prototype.requestFullscreen;
    const origExitFs = document.exitFullscreen;

    HTMLElement.prototype.requestFullscreen = requestFullscreenMock;
    document.exitFullscreen = exitFullscreenMock;

    try {
      render(
        <QueryClientProvider client={new QueryClient()}>
          <LightboxModal
            isOpen={true}
            imageUrl="http://test.com/img.png"
            entry={mockEntry}
            exif={null}
            onClose={onClose}
          />
        </QueryClientProvider>,
      );

      const fullScreenBtn = screen.getByRole('button', {
        name: 'Toggle full screen',
      });
      expect(fullScreenBtn).toBeInTheDocument();

      // Click full screen button
      fireEvent.click(fullScreenBtn);
      expect(requestFullscreenMock).toHaveBeenCalled();

      // Simulate fullscreenchange event entering fullscreen
      Object.defineProperty(document, 'fullscreenElement', {
        configurable: true,
        value: document.body,
      });
      fireEvent(document, new Event('fullscreenchange'));

      // Details panel should be hidden in fullscreen mode
      expect(screen.queryByText('Image Metadata')).not.toBeInTheDocument();

      // Test Escape key when IN full screen: should NOT call onClose
      fireEvent.keyDown(window, { key: 'Escape' });
      expect(onClose).not.toHaveBeenCalled();

      // Simulate exiting fullscreen
      Object.defineProperty(document, 'fullscreenElement', {
        configurable: true,
        value: null,
      });
      fireEvent(document, new Event('fullscreenchange'));

      // Test Escape key when NOT in full screen: should call onClose
      fireEvent.keyDown(window, { key: 'Escape' });
      expect(onClose).toHaveBeenCalledTimes(1);
    } finally {
      HTMLElement.prototype.requestFullscreen = origRequestFs;
      document.exitFullscreen = origExitFs;
    }
  });

  it('navigates with horizontal touch swipes and ignores invalid gestures', () => {
    const onPrev = vi.fn();
    const onNext = vi.fn();
    const mockEntry = {
      task_id: 'task-123',
      title: 'Test Lightbox Title',
      source_asset_ids: null,
    } as unknown as GenerationHistoryEntry;

    render(
      <QueryClientProvider client={new QueryClient()}>
        <LightboxModal
          isOpen={true}
          imageUrl="http://test.com/img.png"
          entry={mockEntry}
          exif={null}
          onClose={vi.fn()}
          onPrev={onPrev}
          onNext={onNext}
          hasPrev={true}
          hasNext={true}
        />
      </QueryClientProvider>,
    );

    const preview = screen.getByAltText('Preview');
    fireEvent.pointerDown(preview, {
      pointerId: 1,
      pointerType: 'touch',
      isPrimary: true,
      clientX: 220,
      clientY: 200,
    });
    fireEvent.pointerUp(preview, {
      pointerId: 1,
      pointerType: 'touch',
      isPrimary: true,
      clientX: 140,
      clientY: 205,
    });
    expect(onNext).toHaveBeenCalledTimes(1);

    fireEvent.pointerDown(preview, {
      pointerId: 2,
      pointerType: 'touch',
      isPrimary: true,
      clientX: 140,
      clientY: 200,
    });
    fireEvent.pointerUp(preview, {
      pointerId: 2,
      pointerType: 'touch',
      isPrimary: true,
      clientX: 220,
      clientY: 200,
    });
    expect(onPrev).toHaveBeenCalledTimes(1);

    fireEvent.pointerDown(preview, {
      pointerId: 3,
      pointerType: 'touch',
      isPrimary: true,
      clientX: 220,
      clientY: 200,
    });
    fireEvent.pointerUp(preview, {
      pointerId: 3,
      pointerType: 'touch',
      isPrimary: true,
      clientX: 190,
      clientY: 250,
    });
    expect(onNext).toHaveBeenCalledTimes(1);

    fireEvent.pointerDown(preview, {
      pointerId: 4,
      pointerType: 'mouse',
      isPrimary: true,
      clientX: 220,
      clientY: 200,
    });
    fireEvent.pointerUp(preview, {
      pointerId: 4,
      pointerType: 'mouse',
      isPrimary: true,
      clientX: 120,
      clientY: 200,
    });
    expect(onNext).toHaveBeenCalledTimes(1);
  });

  it('keeps portrait previews contained on desktop and when showing the original', () => {
    const mockEntry = {
      task_id: 'task-portrait',
      title: 'Portrait image',
      source_asset_ids: '["source-123"]',
    } as unknown as GenerationHistoryEntry;

    render(
      <QueryClientProvider client={new QueryClient()}>
        <LightboxModal
          isOpen={true}
          imageUrl="http://test.com/portrait.png"
          entry={mockEntry}
          exif={null}
          onClose={vi.fn()}
        />
      </QueryClientProvider>,
    );

    expect(screen.getByAltText('Preview')).toHaveClass(
      'h-full',
      'w-full',
      'object-contain',
    );

    fireEvent.click(screen.getByRole('button', { name: 'Show Original' }));
    expect(screen.getByAltText('Original Preview')).toHaveClass(
      'h-full',
      'w-full',
      'object-contain',
    );
  });

  describe('LightboxModal sharing', () => {
    const originalShare = navigator.share;
    const originalCanShare = navigator.canShare;
    const originalFetch = window.fetch;

    beforeEach(() => {
      window.fetch = vi.fn().mockResolvedValue({
        ok: true,
        blob: vi.fn().mockResolvedValue(new Blob(['fake-image'], { type: 'image/webp' })),
      } as unknown as Response);
    });

    afterEach(() => {
      Object.defineProperty(navigator, 'share', {
        value: originalShare,
        configurable: true,
        writable: true,
      });
      Object.defineProperty(navigator, 'canShare', {
        value: originalCanShare,
        configurable: true,
        writable: true,
      });
      window.fetch = originalFetch;
      vi.restoreAllMocks();
    });

    it('shares the image file with matching extension when file sharing is supported', async () => {
      const shareMock = vi.fn().mockResolvedValue(undefined);
      const canShareMock = vi.fn().mockReturnValue(true);

      Object.defineProperty(navigator, 'share', {
        value: shareMock,
        configurable: true,
        writable: true,
      });
      Object.defineProperty(navigator, 'canShare', {
        value: canShareMock,
        configurable: true,
        writable: true,
      });

      const mockEntry = {
        task_id: 'task-share-123',
        title: 'Fancy Image Title',
        output_format: 'webp',
      } as unknown as GenerationHistoryEntry;

      render(
        <QueryClientProvider client={new QueryClient()}>
          <LightboxModal
            isOpen={true}
            imageUrl="http://test.com/effect.webp"
            entry={mockEntry}
            exif={null}
            onClose={vi.fn()}
          />
        </QueryClientProvider>,
      );

      const shareBtn = screen.getByRole('button', { name: 'Share image' });
      fireEvent.click(shareBtn);

      await waitFor(() => {
        expect(shareMock).toHaveBeenCalledTimes(1);
      });

      const callArgs = shareMock.mock.calls[0][0];
      expect(callArgs.files).toHaveLength(1);
      const sharedFile = callArgs.files[0] as File;
      expect(sharedFile.name).toBe('Fancy-Image-Title.webp');
      expect(sharedFile.type).toBe('image/webp');
      expect(callArgs.title).toBe('Fancy Image Title');
      expect(callArgs.url).toBeUndefined();
    });

    it('falls back to direct file download when canShare returns false', async () => {
      const shareMock = vi.fn();
      const canShareMock = vi.fn().mockReturnValue(false);

      Object.defineProperty(navigator, 'share', {
        value: shareMock,
        configurable: true,
        writable: true,
      });
      Object.defineProperty(navigator, 'canShare', {
        value: canShareMock,
        configurable: true,
        writable: true,
      });

      const clickMock = vi.fn();
      const origCreateElement = document.createElement.bind(document);
      vi.spyOn(document, 'createElement').mockImplementation((tagName: string) => {
        const el = origCreateElement(tagName);
        if (tagName === 'a') {
          el.click = clickMock;
        }
        return el;
      });
      window.URL.createObjectURL = vi.fn().mockReturnValue('blob:mock-url');
      window.URL.revokeObjectURL = vi.fn();

      const mockEntry = {
        task_id: 'task-share-fallback',
        title: 'Fallback Download Image',
        output_format: 'png',
      } as unknown as GenerationHistoryEntry;

      render(
        <QueryClientProvider client={new QueryClient()}>
          <LightboxModal
            isOpen={true}
            imageUrl="http://test.com/effect.png"
            entry={mockEntry}
            exif={null}
            onClose={vi.fn()}
          />
        </QueryClientProvider>,
      );

      const shareBtn = screen.getByRole('button', { name: 'Share image' });
      fireEvent.click(shareBtn);

      await waitFor(() => {
        expect(clickMock).toHaveBeenCalledTimes(1);
      });

      expect(shareMock).not.toHaveBeenCalled();
      expect(screen.getByText('Downloaded!')).toBeInTheDocument();
    });

    it('handles AbortError silently when user cancels the share dialog', async () => {
      const shareMock = vi.fn().mockRejectedValue({ name: 'AbortError' });
      const canShareMock = vi.fn().mockReturnValue(true);

      Object.defineProperty(navigator, 'share', {
        value: shareMock,
        configurable: true,
        writable: true,
      });
      Object.defineProperty(navigator, 'canShare', {
        value: canShareMock,
        configurable: true,
        writable: true,
      });

      const clickMock = vi.fn();
      const origCreateElement = document.createElement.bind(document);
      vi.spyOn(document, 'createElement').mockImplementation((tagName: string) => {
        const el = origCreateElement(tagName);
        if (tagName === 'a') {
          el.click = clickMock;
        }
        return el;
      });

      const mockEntry = {
        task_id: 'task-share-abort',
        title: 'Abort Image Title',
        output_format: 'png',
      } as unknown as GenerationHistoryEntry;

      render(
        <QueryClientProvider client={new QueryClient()}>
          <LightboxModal
            isOpen={true}
            imageUrl="http://test.com/effect.png"
            entry={mockEntry}
            exif={null}
            onClose={vi.fn()}
          />
        </QueryClientProvider>,
      );

      const shareBtn = screen.getByRole('button', { name: 'Share image' });
      fireEvent.click(shareBtn);

      await waitFor(() => {
        expect(shareMock).toHaveBeenCalledTimes(1);
      });

      // No fallback download triggered when user dismissed
      expect(clickMock).not.toHaveBeenCalled();
      expect(screen.queryByText('Downloaded!')).not.toBeInTheDocument();
    });
  });
});

describe('UploadModal', () => {
  it('renders album options and handles confirming', () => {
    const onClose = vi.fn();
    const onConfirm = vi.fn();
    const mockEntry = {
      id: 'task-1',
      title: 'Test Generation',
      album_name: 'AI Photos',
    } as unknown as GenerationHistoryEntry;
    const mockAlbums = [
      { id: 'album-1', album_name: 'AI Photos', asset_count: 5 },
    ];

    render(
      <UploadModal
        isOpen={true}
        onClose={onClose}
        entry={mockEntry}
        albums={mockAlbums}
        onConfirm={onConfirm}
        isPending={false}
      />,
    );

    expect(screen.getByText('Upload Destination Album')).toBeInTheDocument();

    const confirmBtn = screen.getByRole('button', { name: 'Confirm Upload' });
    fireEvent.click(confirmBtn);
    expect(onConfirm).toHaveBeenCalledWith({
      create_album: false,
      album_name: 'AI Photos',
      album_id: 'album-1',
    });
  });
});
