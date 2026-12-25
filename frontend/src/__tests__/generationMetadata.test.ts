import { describe, expect, it } from 'vitest';
import {
  parseFirstSourceAssetId,
  parseGenerationExif,
} from '../utils/generationMetadata';

describe('generation metadata parsing', () => {
  it('parses EXIF data from a generation config', () => {
    expect(parseGenerationExif('{"exif":{"make":"Nikon"}}')).toEqual({
      make: 'Nikon',
    });
  });

  it('returns the first source asset id', () => {
    expect(parseFirstSourceAssetId('["asset-1", "asset-2"]')).toBe('asset-1');
  });

  it('returns null for missing or malformed metadata', () => {
    expect(parseGenerationExif('{"exif":null}')).toBeNull();
    expect(parseGenerationExif('{bad json')).toBeNull();
    expect(parseFirstSourceAssetId('{"id":"asset-1"}')).toBeNull();
    expect(parseFirstSourceAssetId('[42]')).toBeNull();
    expect(parseFirstSourceAssetId('[]')).toBeNull();
    expect(parseFirstSourceAssetId('[""]')).toBeNull();
  });

  it('ignores Studio placeholder ids that Immich cannot resolve', () => {
    // Local Studio uploads used to store 'studio://<uuid>/source.jpg', which History
    // then requested from /api/immich/assets, producing 404s for thumbnails and EXIF.
    expect(parseFirstSourceAssetId('["studio://6f2a9c/source.jpg"]')).toBeNull();
    expect(parseFirstSourceAssetId('["studio://6f2a9c/source.jpg", "real-asset"]')).toBeNull();
  });

  it('keeps real Immich asset ids', () => {
    expect(parseFirstSourceAssetId('["0d9f2c34-1e0a-4c1b-9a7f-6d2b0c4e8a11"]')).toBe(
      '0d9f2c34-1e0a-4c1b-9a7f-6d2b0c4e8a11',
    );
  });
});
