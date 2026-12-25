/**
 * Pure helpers for the multipart/form-data body.
 *
 * The request payload keeps `body` as a string (like `json` / `raw` / `form`): a JSON array of
 * parts `{key, type: text|file, value | fileId+filename, enabled}`. File bytes live in the
 * plugin's file store, keyed by `fileId`; the body only carries the reference and the display
 * filename. Row ids are page-local and never serialized (the submission stays deterministic).
 */
import { uid } from '../../../../utils/format';
import type { MultipartField } from '../../../../types';

const str = (value: unknown): string => (value === null || value === undefined ? '' : String(value));

export function newMultipartField(): MultipartField {
  return {
    id: uid('mp'),
    key: '',
    type: 'text',
    value: '',
    fileId: '',
    filename: '',
    enabled: true,
  };
}

export function parseMultipart(raw: unknown): MultipartField[] {
  let loaded: unknown = raw;
  if (typeof raw === 'string') {
    const text = raw.trim();
    if (!text) return [];
    try {
      loaded = JSON.parse(text) as unknown;
    } catch {
      return [];
    }
  }
  if (loaded && typeof loaded === 'object' && !Array.isArray(loaded)) {
    loaded = Object.entries(loaded as Record<string, unknown>).map(([key, value]) => ({
      key,
      type: 'text',
      value,
    }));
  }
  if (!Array.isArray(loaded)) return [];
  return loaded
    .filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object')
    .map((item) => {
      const key = str(item.key ?? item.name).trim();
      const type: MultipartField['type'] = str(item.type).trim().toLowerCase() === 'file' ? 'file' : 'text';
      return {
        id: uid('mp'),
        key,
        type,
        value: type === 'text' ? str(item.value) : '',
        fileId: type === 'file' ? str(item.fileId) : '',
        filename: type === 'file' ? str(item.filename) : '',
        enabled: item.enabled !== false,
      };
    })
    .filter((row) => row.key !== '');
}

export function serializeMultipart(rows: MultipartField[]): string {
  return JSON.stringify(
    rows
      .filter((row) => row.key.trim() !== '')
      .map((row) => {
        const key = row.key.trim();
        if (row.type === 'file') {
          return {
            key,
            type: 'file',
            fileId: row.fileId,
            filename: row.filename,
            enabled: row.enabled !== false,
          };
        }
        return { key, type: 'text', value: row.value, enabled: row.enabled !== false };
      }),
  );
}

export function isMultipartContentType(raw: unknown): boolean {
  return str(raw).toLowerCase().includes('multipart/form-data');
}

/** Canonical multipart body out of an imported API definition's example / content type. */
export function multipartBodyFromDefinition(bodyExample: unknown): string {
  return serializeMultipart(parseMultipart(bodyExample));
}
