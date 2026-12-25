import { errCode, formatAiError, listAvailable, navigateToPlugin } from '../../../../api';
import type { Copy } from '../../../../i18n';
import { REQUIREMENT_CHANGE_EXPORT, TEST_CASES_PLUGIN_ID } from '../../api';
import type { Requirement, RequirementDocument } from '../../../../types';

/* ---------- 文档版本摘要（versionsSummary 由服务端随文档列表下发，走索引签名） ---------- */

export interface DocVersionSummary {
  id: string;
  versionLabel: string;
  projectVersionName: string;
}

export function docVersionSummaries(doc: RequirementDocument | null | undefined): DocVersionSummary[] {
  const raw = doc && Array.isArray(doc.versionsSummary) ? doc.versionsSummary : [];
  const out: DocVersionSummary[] = [];
  for (const item of raw) {
    const o = (item && typeof item === 'object' ? item : {}) as Record<string, unknown>;
    const id = asText(o.id);
    if (!id) continue;
    out.push({
      id,
      versionLabel: asText(o.versionLabel) || id,
      projectVersionName: asText(o.projectVersionName),
    });
  }
  return out;
}

export function modulesOf(doc: RequirementDocument | null | undefined): RequirementDocModules {
  return Array.isArray(doc?.modules) ? doc.modules : [];
}

type RequirementDocModules = NonNullable<RequirementDocument['modules']>;
/* ---------- 模块树版本联动（t-1120）---------- */

/**
 * 按所选文档修订版过滤模块集合，与服务端 list_documents 同一口径：
 * - 不带 docVersionId = 「全部文档版本」并集：全部模块（含已删除，带标记）原样返回；
 * - 带 docVersionId = 该修订版当时可见集合：模块首次出现修订版（firstDocVersionId，缺失的
 *   旧数据视为最早存在）不晚于所选修订版，且未被删除、或其删除发生在更晚修订版
 *   （deletedAtDocVersionId 晚于所选，表示所选时点尚未删除）。
 * 修订版先后顺序按文档 versionsSummary（服务端按 created_at DESC 下发，下标 0 最新）。
 */
export function visibleModulesOf(
  doc: RequirementDocument | null | undefined,
  docVersionId: string,
): RequirementDocModules {
  const mods = modulesOf(doc);
  const wanted = (docVersionId || '').trim();
  if (!wanted) return mods;
  const versions = docVersionSummaries(doc);
  const rankOf = (vid: string): number | null => {
    const idx = versions.findIndex((v) => v.id === vid);
    return idx >= 0 ? idx : null;
  };
  const selectedRank = rankOf(wanted);
  if (selectedRank === null) return [];
  return mods.filter((mod) => {
    const o = (mod && typeof mod === 'object' ? mod : {}) as Record<string, unknown>;
    const born = rankOf(asText(o.firstDocVersionId) || asText(o.docVersionId));
    if (born !== null && born < selectedRank) return false;
    if (!o.deleted) return true;
    const deletedRank = rankOf(asText(o.deletedAtDocVersionId));
    return deletedRank !== null && deletedRank < selectedRank;
  });
}

/* ---------- 基础值清洗 ---------- */

export function asText(value: unknown): string {
  if (typeof value === 'string') return value;
  if (typeof value === 'number' && Number.isFinite(value)) return String(value);
  return '';
}

/* ---------- 关联用例（跨插件读 test-cases）的边界归一化 ---------- */

const CASE_STATUSES = ['pending', 'approved', 'rejected'] as const;

export type LinkedCaseStatus = (typeof CASE_STATUSES)[number];

export interface LinkedCaseRow {
  id: string;
  code: string;
  title: string;
  module: string;
  priority: 'P0' | 'P1' | 'P2';
  status: LinkedCaseStatus;
  stepsCount: number;
  versionId: string;
  updatedAt: string;
}

export interface LinkedCasesBucket {
  total: number;
  cases: LinkedCaseRow[];
}

export function normalizeLinkedCase(raw: unknown): LinkedCaseRow {
  const o = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>;
  const status = asText(o.status);
  return {
    id: asText(o.id),
    code: asText(o.code),
    title: asText(o.title),
    module: asText(o.module),
    priority: o.priority === 'P0' || o.priority === 'P2' ? o.priority : 'P1',
    status: (CASE_STATUSES as readonly string[]).includes(status)
      ? (status as LinkedCaseStatus)
      : 'pending',
    stepsCount: Math.max(0, Number(o.stepsCount) || 0),
    versionId: asText(o.versionId),
    updatedAt: asText(o.updatedAt),
  };
}

/** 每个传入的需求 ID 都要有一项；服务端漏掉的按 0 条处理，total 不会小于已返回条数。 */
export function normalizeLinkedCasesResponse(res: unknown, ids: string[]): Map<string, LinkedCasesBucket> {
  const o = (res && typeof res === 'object' ? res : {}) as Record<string, unknown>;
  const by = (o.byRequirement && typeof o.byRequirement === 'object'
    ? o.byRequirement
    : {}) as Record<string, unknown>;
  const out = new Map<string, LinkedCasesBucket>();
  for (const id of ids) {
    const entry = (by[id] && typeof by[id] === 'object' ? by[id] : {}) as Record<string, unknown>;
    const cases = Array.isArray(entry.cases) ? entry.cases.map(normalizeLinkedCase) : [];
    out.set(id, { total: Math.max(cases.length, Number(entry.total) || 0), cases });
  }
  return out;
}

/* ---------- 关联用例第二组（跨插件读 ui-automation）的边界归一化 ---------- */

export interface UiLinkedCaseRow {
  id: string;
  code: string;
  /** ui-automation 的用例名字段是 name；展示与功能用例同一槽位。 */
  title: string;
  module: string;
  priority: 'P0' | 'P1' | 'P2';
  stepsCount: number;
  versionId: string;
  updatedAt: string;
  /** 最近一次执行结局（passed / failed / error；空串 = 从未执行，不显示结局药丸）。 */
  execStatus: string;
}

export interface UiCasesBucket {
  total: number;
  cases: UiLinkedCaseRow[];
}

export function normalizeUiLinkedCase(raw: unknown): UiLinkedCaseRow {
  const o = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>;
  return {
    id: asText(o.id),
    code: asText(o.code),
    title: asText(o.name),
    module: asText(o.module),
    priority: o.priority === 'P0' || o.priority === 'P2' ? o.priority : 'P1',
    stepsCount: Math.max(0, Number(o.stepCount) || 0),
    versionId: asText(o.versionId),
    updatedAt: asText(o.updatedAt),
    execStatus: asText((o.latestExec && typeof o.latestExec === 'object'
      ? (o.latestExec as Record<string, unknown>).status
      : undefined)),
  };
}

/**
 * cases.list@1 按 requirementIds 返回命中任一需求的扁平分页列表：按每条用例自带的需求
 * 快照（requirements）拆回「每条需求一组」。列表行只带前几条需求预览，超出预览窗口的
 * 归属不计入（页面只做展示，不做数据裁决）；每个传入 ID 都有一项（0 条 = 空组）。
 */
export function normalizeUiLinkedCasesResponse(res: unknown, ids: string[]): Map<string, UiCasesBucket> {
  const o = (res && typeof res === 'object' ? res : {}) as Record<string, unknown>;
  const items = Array.isArray(o.items) ? o.items : [];
  const wanted = new Set(ids);
  const out = new Map<string, UiCasesBucket>();
  for (const id of ids) out.set(id, { total: 0, cases: [] });
  for (const raw of items) {
    const refs = Array.isArray((raw as Record<string, unknown>)?.requirements)
      ? ((raw as Record<string, unknown>).requirements as unknown[])
      : [];
    const hitIds = new Set<string>();
    for (const ref of refs) {
      const rid = asText(ref && typeof ref === 'object' ? (ref as Record<string, unknown>).id : undefined);
      if (rid && wanted.has(rid)) hitIds.add(rid);
    }
    if (!hitIds.size) continue;
    const row = normalizeUiLinkedCase(raw);
    for (const rid of hitIds) {
      const bucket = out.get(rid);
      if (!bucket) continue;
      bucket.cases.push(row);
      bucket.total += 1;
    }
  }
  return out;
}

/* ---------- 跨插件互操作的结局码 → 可读文案 ---------- */

export function interopErrText(err: unknown, copy: Copy): string {
  const code = errCode(err);
  if (code === 'plugin_interop_not_declared' || code === 'plugin_interop_scope_mismatch') {
    return copy.caseGenErrNotDeclared;
  }
  if (code === 'plugin_interop_permission_denied' || code === 'plugin_interop_readonly_in_project') {
    return copy.caseGenErrPermission;
  }
  if (code === 'plugin_interop_rate_limited') return copy.caseGenErrRate;
  if (code === 'plugin_interop_target_unavailable') return copy.caseGenErrUnavailable;
  if (
    code === 'plugin_interop_invalid_payload' ||
    code === 'plugin_interop_export_not_found' ||
    code === 'plugin_interop_mode_mismatch' ||
    code === 'plugin_interop_payload_too_large'
  ) {
    return copy.caseGenErrPayload;
  }
  return formatAiError(err, copy);
}

export interface ExportProbe {
  available: boolean;
  reason: string;
  /** 探测本身失败（桥断 / 超时）是瞬态：不能当成「提供方不存在」把列藏掉。 */
  transient: boolean;
}

/** 可用性由网关按「消费声明 × 目标插件状态 × 项目策略」决定，页面只显示结果、不本地推断。 */
export async function probePluginExportFor(
  pluginId: string,
  exportName: string,
  copy: Copy,
): Promise<ExportProbe> {
  try {
    const items = await listAvailable(pluginId);
    const hit = (items || []).find((it) => it && it.export === exportName);
    if (!hit) return { available: false, reason: copy.caseGenUnavailable, transient: false };
    if (hit.available !== true) {
      return { available: false, reason: asText(hit.reason) || copy.caseGenUnavailable, transient: false };
    }
    return { available: true, reason: '', transient: false };
  } catch (err) {
    return { available: false, reason: interopErrText(err, copy), transient: true };
  }
}

export async function probePluginExport(exportName: string, copy: Copy): Promise<ExportProbe> {
  return probePluginExportFor(TEST_CASES_PLUGIN_ID, exportName, copy);
}

/* ---------- 编辑保存后的内容变更判定（决定是否通知用例侧） ---------- */

const CONTENT_KEYS = ['title', 'description', 'priority', 'documentId', 'moduleId', 'docVersionId'] as const;

export function requirementContentChanged(
  before: Requirement | null | undefined,
  after: Requirement | null | undefined,
): boolean {
  if (!before || !after) return true;
  for (const key of CONTENT_KEYS) {
    if (asText(before[key]) !== asText(after[key])) return true;
  }
  return JSON.stringify(before.acceptanceCriteria || []) !== JSON.stringify(after.acceptanceCriteria || []);
}

/* ---------- 跳转测试用例插件（路由与目标页由宿主 host.navigate 决定） ---------- */

export async function navigateToTestCases(query: Record<string, string>): Promise<void> {
  await navigateToPlugin(TEST_CASES_PLUGIN_ID, query);
}

/* ---------- 「AI 拆解中」恢复条目（page-runs split_job → 树上徽标） ---------- */

export interface SplitRunEntry {
  docId: string;
  runKey?: string;
  updatedAtMs?: number;
  /** 页面转交的占位带 handoffId：徽标可点回宿主对话；对话直发的没有，只给降级说明。 */
  progress?: { handoffId?: string };
}

export function splitHandoffIdOf(entry: SplitRunEntry | null | undefined): string {
  return asText(entry && entry.progress ? entry.progress.handoffId : '');
}
