import type { ImmichAssetExif } from '../api/types';

type JsonRecord = Record<string, unknown>;

function parseJsonRecord(value: string | null | undefined): JsonRecord | null {
  if (!value) return null;

  try {
    const parsed: unknown = JSON.parse(value);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as JsonRecord)
      : null;
  } catch {
    return null;
  }
}

export function parseGenerationExif(
  configJson: string | null | undefined,
): ImmichAssetExif | null {
  const config = parseJsonRecord(configJson);
  const exif = config?.exif;
  return exif && typeof exif === 'object' && !Array.isArray(exif)
    ? (exif as ImmichAssetExif)
    : null;
}

// Mirrors the backend Immich asset id check; Studio local uploads store synthetic
// 'studio://...' ids that must never be sent to /api/immich/assets/*.
const IMMICH_ASSET_ID_PATTERN = /^[A-Za-z0-9-]+$/;

export function parseFirstSourceAssetId(
  sourceAssetIds: string | null | undefined,
): string | null {
  if (!sourceAssetIds) return null;

  try {
    const parsed: unknown = JSON.parse(sourceAssetIds);
    const first = Array.isArray(parsed) ? parsed[0] : null;
    if (typeof first !== 'string' || first.length === 0) return null;
    return IMMICH_ASSET_ID_PATTERN.test(first) ? first : null;
  } catch {
    return null;
  }
}
