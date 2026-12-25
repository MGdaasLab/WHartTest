/**
 * Types of the request editor / response viewer module, ported from the vanilla
 * `ui/request-editor.js` plus the wire shapes of `debug/send` (backend/worker.py).
 */
import type { HookLogRow, Language } from '../../../../types';

/** Where a documented API parameter lives (`api.params[].in`). */
export type ApiDocParamLocation = 'query' | 'path' | 'header';

/** One row of the doc tab's parameter table (also feeds the kv-table notes). */
export interface ApiDocParam {
  name: string;
  in: ApiDocParamLocation;
  type?: string;
  required?: boolean;
  example?: string;
  description?: string;
}

/** One row of the doc tab's body-field table (also renders under the body editor). */
export interface ApiDocBodyField {
  name: string;
  type?: string;
  required?: boolean;
  description?: string;
  /** Referenced data model of the same version (doc view / example builder expand it live). */
  modelId?: string;
}

/** API-definition document handed to the editor (`docFromApi` in the vanilla editor). */
export interface ApiDoc {
  summary?: string;
  description?: string;
  contentType?: string;
  bodyExample?: string;
  params: ApiDocParam[];
  bodyFields: ApiDocBodyField[];
}

/** The `request` echo of `debug/send` / run results (`preview_request`). */
export interface SendResultRequestInfo {
  method?: string;
  url?: string;
  query?: string;
  headers?: Record<string, string>;
  body?: string;
}

/** One assertion verdict row (`evaluate_assertions`): `success` is the wire field. */
export interface SendResultAssertionRow {
  id?: string;
  source?: string;
  property?: string;
  operator?: string;
  value?: string;
  success?: boolean;
  /** Older payload variant; `success` wins when both are present. */
  ok?: boolean;
  expected?: string;
  actual?: unknown;
  error?: string | null;
}

/** One extracted variable preview row (`extract_previews`). */
export interface SendResultExtractRow {
  variable?: string;
  value?: string;
}

/** Hook script console output as stored by the worker (tolerant view of `HookLogRow`). */
export type SendResultHookLog = Partial<HookLogRow> & { phase?: string; level?: string; message?: string };

/** The return shape of worker `debug/send` (also the run-result row fed to the viewer). */
export interface SendResult {
  statusCode?: number | string | null;
  statusText?: string;
  durationMs?: number;
  size?: number;
  headers?: Record<string, string> | null;
  body?: string;
  truncated?: boolean;
  error?: string | null;
  /** Banner tone class suffix (`at-banner--…`); missing reads as `warn`. */
  errorTone?: string;
  request?: SendResultRequestInfo | null;
  /** Present (possibly empty) = assertions were configured for this send. */
  assertions?: SendResultAssertionRow[];
  /** Present (possibly empty) = extracts (or post-hook variables) were configured. */
  extracts?: SendResultExtractRow[];
  hookLogs?: SendResultHookLog[];
}

export type { Language };
