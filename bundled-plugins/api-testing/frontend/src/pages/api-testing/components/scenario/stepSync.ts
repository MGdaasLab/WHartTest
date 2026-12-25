/**
 * 场景步骤的「同步」语义（纯函数，vitest 覆盖）：从源（接口定义或接口用例）重新拉取配置，
 * 只按参数名做替换——参数列表（Query / 请求头 / 路径参数）同名保留现值、缺的补上、
 * 多余的删掉；方法 / 路径 / 认证 / Content-Type / Body 类型与后置操作整体取源；
 * 前置操作保留步骤自己的（不在同步口径里，同步不覆盖，WHTEST-1975）。
 * 请求体按类型对齐：json 合并顶层键（同名保留现值）、form 按键合并行、raw / none 取源。
 */

import type { KvRow, RequestPayload } from '../../../../types';
import { collectPostOps, normalizePostOps, parseForm, serializeForm } from '../request-editor/rules';

/** 一组「按名对齐」的参数行：同名保留现值（含启停），缺的从源补；本地新增（源没有的）
 * 保留在尾部不删（WHTEST-2038）。header 通道大小写不敏感（WHTEST-2042）。 */
function mergeRowsByName(current: KvRow[], source: KvRow[], caseInsensitive = false): KvRow[] {
  const norm = (key: string) => (caseInsensitive ? key.trim().toLowerCase() : key.trim());
  const sourceByName = new Map<string, KvRow>();
  for (const row of source) {
    if (row.key.trim()) sourceByName.set(norm(row.key), row);
  }
  const kept = current.filter((row) => row.key.trim()).map((row) => ({ ...row, key: row.key.trim() }));
  const merged: KvRow[] = [];
  const usedLocal = new Set<KvRow>();
  for (const row of sourceByName.values()) {
    const local = kept.find((candidate) => norm(candidate.key) === norm(row.key) && !usedLocal.has(candidate));
    merged.push(local ?? row);
    if (local) usedLocal.add(local);
  }
  const extras = kept.filter((row) => !usedLocal.has(row));
  return [...merged, ...extras];
}

/** 路径参数（无启停位）：同名保留现值，缺的补源值；本地新增的保留在尾部（WHTEST-2038）。 */
function mergePathParams(current: RequestPayload['pathParams'], source: RequestPayload['pathParams']): RequestPayload['pathParams'] {
  const currentByName = new Map(current.map((row) => [row.name, row]));
  const merged = source.map((row) => ({ name: row.name, value: currentByName.get(row.name)?.value ?? row.value }));
  const extras = current.filter((row) => !source.some((s) => s.name === row.name));
  return [...merged, ...extras];
}

/** json 请求体按顶层键对齐：同名保留现值，缺的补源，多的删；解析不了任一侧就整体取源。 */
function mergeJsonBody(currentBody: string, sourceBody: string): string {
  if (!sourceBody.trim()) return '';
  let current: Record<string, unknown> | null = null;
  let source: Record<string, unknown> | null = null;
  try {
    const a = JSON.parse(currentBody || '{}') as unknown;
    const b = JSON.parse(sourceBody) as unknown;
    if (a && typeof a === 'object' && !Array.isArray(a) && b && typeof b === 'object' && !Array.isArray(b)) {
      current = a as Record<string, unknown>;
      source = b as Record<string, unknown>;
    }
  } catch {
    current = null;
    source = null;
  }
  if (!current || !source) return sourceBody;
  const merged: Record<string, unknown> = {};
  for (const key of Object.keys(source)) merged[key] = key in current ? current[key] : source[key];
  for (const key of Object.keys(current)) if (!(key in merged)) merged[key] = current[key]; // 本地新增键保留（WHTEST-2038）
  return JSON.stringify(merged, null, 2);
}

/** 表单请求体按键合并行（同名保留现值）；其余（raw / none）整体取源。 */
function mergeFormBody(currentBody: string, sourceBody: string): string {
  const rows = mergeRowsByName(parseForm(currentBody), parseForm(sourceBody));
  return serializeForm(rows.length ? rows : parseForm(sourceBody));
}

/**
 * 从源请求同步一份步骤副本：参数按名保留，结构与后置操作取源。
 * 返回新对象，不改入参。
 */
export function syncStepRequest(current: RequestPayload, source: RequestPayload): RequestPayload {
  const bodyType = source.bodyType;
  let body = source.body;
  if (bodyType === 'json') body = mergeJsonBody(current.body, source.body);
  else if (bodyType === 'form') body = mergeFormBody(current.body, source.body);
  return {
    method: source.method,
    path: source.path,
    contentType: source.contentType,
    query: mergeRowsByName(current.query, source.query),
    // header 大小写不敏感（WHTEST-2042）：源改 header 大小写不丢本地改值。
    headers: mergeRowsByName(current.headers, source.headers, true),
    pathParams: mergePathParams(current.pathParams, source.pathParams),
    auth: source.auth,
    bodyType,
    body,
    // 前置操作保留步骤自己的（WHTEST-1975）：同步口径只取方法 / 路径 / 认证 / 类型 /
    // 后置操作，前置不在清单里——用步骤自己的前置覆盖源值是静默改写。
    pre: current.pre,
    post: collectPostOps(normalizePostOps(source.post)),
  };
}
