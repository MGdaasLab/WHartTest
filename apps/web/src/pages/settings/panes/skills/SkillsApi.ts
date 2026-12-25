import type { Language } from '../../../../host/ThemeProvider';
import { ApiError, api } from '../../../../lib/api';

/**
 * Skills 设置页的接口封装（settings.skills@1）。
 */

export type SkillCategory = 'generation' | 'review' | 'analysis' | 'report' | 'knowledge';
export type SkillFileKind = 'skill_md' | 'script' | 'reference' | 'asset';

export const SKILL_CATEGORIES: SkillCategory[] = [
  'generation',
  'review',
  'analysis',
  'report',
  'knowledge',
];

export interface SkillCategoryOption {
  id: string;
  label: string;
  count: number;
}

/** 技能可见范围：公共对全员可见；严格私有——只有创建者本人可见（管理员也看不到）。 */
export type ItemScope = 'public' | 'private';
export type ItemScopeFilter = 'all' | ItemScope;

/** 平台侧自有分类的双语标签：命名空间 slug 与「无命名空间」的 other（WHTEST-2580）。 */
const CATEGORY_LABELS: Record<Language, Record<string, string>> = {
  zh: {
    other: '其它',
    generation: '生成',
    review: '评审',
    analysis: '分析',
    report: '报告',
    knowledge: '知识',
  },
  en: {
    other: 'Other',
    generation: 'Generation',
    review: 'Review',
    analysis: 'Analysis',
    report: 'Report',
    knowledge: 'Knowledge',
  },
};

/**
 * 分类显示名：平台自有分类（other 与历史 5 分类）按界面语言出双语；
 * SkillHub 命名空间的显示名是市场侧元数据（如「智能测试」），原样展示、缺省回分类 id。
 */
export function localizedSkillCategoryLabel(
  categoryId: string,
  serverLabel: string | undefined,
  language: Language,
): string {
  const known = CATEGORY_LABELS[language][categoryId];
  if (known) return known;
  return serverLabel || categoryId || CATEGORY_LABELS[language].other;
}

/** 已安装技能（GET /api/v1/ai/skills 的 items[]）。 */
export interface SkillRecord {
  id: string;
  name: string;
  category: SkillCategory | string;
  categoryLabel?: string;
  version: string;
  enabled: boolean;
  description: string;
  tags: string[];
  calls: number;
  source?: 'local' | 'skillhub' | string;
  packageName?: string;
  fileCount?: number;
  scriptCount?: number;
  scope: ItemScope;
  /** 私有项的创建者；公共项为 null。 */
  ownerUserId: string | null;
}

/** 导入接口的返回：技能记录，另带包内技能根目录名（SKILL.md 直接在包根时为空串），只用于成功提示。 */
export interface SkillImportResult extends SkillRecord {
  sourceDirName?: string;
}

export interface SkillFileEntry {
  path: string;
  sizeBytes: number;
  kind: SkillFileKind;
  isText: boolean;
}

export interface SkillDetailRecord extends SkillRecord {
  markdown: string;
  files: SkillFileEntry[];
  fileCount: number;
  scriptCount: number;
  referenceCount: number;
  totalBytes: number;
}

export interface SkillFileContent {
  path: string;
  sizeBytes: number;
  kind: SkillFileKind;
  isBinary: boolean;
  truncated: boolean;
  content: string;
}

export interface SkillsPage {
  items: SkillRecord[];
  total: number;
  categories?: SkillCategoryOption[];
}

export interface SkillStoreRecord {
  id: string;
  name: string;
  category: SkillCategory | string;
  categoryLabel?: string;
  version: string;
  author: string;
  description: string;
  tags: string[];
  downloads: number;
  installed: boolean;
}

export interface SkillStorePage {
  items: SkillStoreRecord[];
  total: number;
  categories?: SkillCategoryOption[];
}

export type SkillStoreSettingsSource = 'settings' | 'env' | 'none';

export interface SkillStoreSettings {
  baseUrl: string;
  hasToken: boolean;
  maskedToken: string;
  source: SkillStoreSettingsSource | string;
  updatedAt: string | null;
}

export const DEFAULT_STORE_BASE_URL = 'https://skillhub.mgdaas.com';

export interface SkillStoreConnection {
  ok: boolean;
  baseUrl: string;
  displayName: string;
  email: string;
  skills: number;
}

export const STORE_CONFIG_ERROR_CODES = [
  'skillhub_not_configured',
  'skillhub_unauthorized',
] as const;

export function needsStoreConfig(code?: string | null): boolean {
  if (!code) return false;
  return (STORE_CONFIG_ERROR_CODES as readonly string[]).includes(code);
}

export interface SkillQuery {
  category?: string;
  keyword?: string;
  /** 可见范围筛选；缺省 / all 由服务端回当前用户可见集合（公共 + 本人私有）。 */
  scope?: ItemScopeFilter;
}

export interface SkillImportInput {
  id?: string;
  name: string;
  version: string;
  category: string;
  description: string;
  tags: string[];
  markdown?: string;
  overwrite?: boolean;
  scope?: ItemScope;
}

export interface SkillArchiveImportInput {
  file: File;
  skillId?: string;
  overwrite?: boolean;
  scope?: ItemScope;
}

export interface SkillFolderImportInput {
  files: Array<{ file: File; relativePath: string }>;
  folderName?: string;
  skillId?: string;
  overwrite?: boolean;
  scope?: ItemScope;
}

export function buildQuery(query: SkillQuery = {}): string {
  const params = new URLSearchParams();
  const category = query.category?.trim();
  if (category && category !== 'all') params.set('category', category);
  const keyword = query.keyword?.trim();
  if (keyword) params.set('keyword', keyword);
  if (query.scope && query.scope !== 'all') params.set('scope', query.scope);
  const search = params.toString();
  return search ? `?${search}` : '';
}

export function fetchSkills(query: SkillQuery = {}): Promise<SkillsPage> {
  return api.request<SkillsPage>(`/api/v1/ai/skills${buildQuery(query)}`);
}

export function fetchSkillDetail(skillId: string): Promise<SkillDetailRecord> {
  return api.request<SkillDetailRecord>(`/api/v1/ai/skills/${encodeURIComponent(skillId)}`);
}

export function fetchSkillFileContent(
  skillId: string,
  relPath: string,
): Promise<SkillFileContent> {
  const params = new URLSearchParams({ path: relPath });
  return api.request<SkillFileContent>(
    `/api/v1/ai/skills/${encodeURIComponent(skillId)}/files?${params.toString()}`,
  );
}

export function fetchSkillStore(query: SkillQuery = {}): Promise<SkillStorePage> {
  return api.request<SkillStorePage>(`/api/v1/ai/skills/store${buildQuery(query)}`);
}

export function fetchStoreSettings(): Promise<SkillStoreSettings> {
  return api.request<SkillStoreSettings>('/api/v1/ai/skills/store/settings');
}

export function saveStoreSettings(input: SkillStoreSettingsInput): Promise<SkillStoreSettings> {
  const body: SkillStoreSettingsInput = { baseUrl: input.baseUrl };
  if (input.token !== undefined) body.token = input.token;
  return api.request<SkillStoreSettings>('/api/v1/ai/skills/store/settings', {
    method: 'PUT',
    json: body,
  });
}

export function testStoreConnection(
  input: { baseUrl?: string; token?: string } = {},
): Promise<SkillStoreConnection> {
  const body: { baseUrl?: string; token?: string } = {};
  if (input.baseUrl) body.baseUrl = input.baseUrl;
  if (input.token !== undefined) body.token = input.token;
  return api.request<SkillStoreConnection>('/api/v1/ai/skills/store/settings/test', {
    method: 'POST',
    json: body,
  });
}

export function toggleSkill(skillId: string, enabled: boolean): Promise<SkillRecord> {
  return api.request<SkillRecord>(`/api/v1/ai/skills/${encodeURIComponent(skillId)}/toggle`, {
    method: 'POST',
    json: { enabled },
  });
}

/** 切换技能可见范围（公共 ⇄ 私有），返回更新后的技能记录；公共项 / 非管理者改公共项由服务端裁决（403 public_item_forbidden）。 */
export function setSkillScope(skillId: string, scope: ItemScope): Promise<SkillRecord> {
  return api.request<SkillRecord>(`/api/v1/ai/skills/${encodeURIComponent(skillId)}/scope`, {
    method: 'POST',
    json: { scope },
  });
}

export function installStoreSkill(skillId: string): Promise<SkillRecord> {
  return api.request<SkillRecord>(`/api/v1/ai/skills/store/${encodeURIComponent(skillId)}/install`, {
    method: 'POST',
  });
}

export function createSkill(input: SkillImportInput): Promise<SkillRecord> {
  return api.request<SkillRecord>('/api/v1/ai/skills', { method: 'POST', json: input });
}

export function importSkillArchive(input: SkillArchiveImportInput): Promise<SkillImportResult> {
  const form = new FormData();
  form.set('file', input.file);
  if (input.skillId?.trim()) form.set('skillId', input.skillId.trim());
  if (input.overwrite) form.set('overwrite', 'true');
  if (input.scope) form.set('scope', input.scope);
  return api.request<SkillRecord>('/api/v1/ai/skills/import', {
    method: 'POST',
    body: form,
  });
}

export function importSkillFolder(input: SkillFolderImportInput): Promise<SkillImportResult> {
  const form = new FormData();
  const paths: string[] = [];
  for (const entry of input.files) {
    form.append('files', entry.file, entry.file.name);
    paths.push(entry.relativePath);
  }
  form.set('pathsJson', JSON.stringify(paths));
  if (input.folderName?.trim()) form.set('folderName', input.folderName.trim());
  if (input.skillId?.trim()) form.set('skillId', input.skillId.trim());
  if (input.overwrite) form.set('overwrite', 'true');
  if (input.scope) form.set('scope', input.scope);
  return api.request<SkillRecord>('/api/v1/ai/skills/import', {
    method: 'POST',
    body: form,
  });
}

export function deleteSkill(skillId: string): Promise<{ deleted: string; removed: boolean }> {
  return api.request<{ deleted: string; removed: boolean }>(
    `/api/v1/ai/skills/${encodeURIComponent(skillId)}`,
    { method: 'DELETE' },
  );
}

export interface SkillStoreSettingsInput {
  baseUrl: string;
  token?: string;
}

export interface ReadableSkillError {
  status: number;
  message: string;
  code?: string;
}

/** 行内可见范围开关被拒（403 public_item_forbidden）的双语提示；无管理权限那一行的禁用 title 用同一句。 */
export const SKILL_SCOPE_FORBIDDEN_COPY = {
  zh: '仅管理员可修改可见范围',
  en: 'Only administrators can change visibility',
} satisfies Record<Language, string>;

const SKILL_ERROR_COPY = {
  publicItemForbidden: {
    zh: '仅管理员可创建或修改公共技能，请改为私有。',
    en: 'Only administrators can create or modify public skills. Choose Private instead.',
  },
  scopeForbidden: SKILL_SCOPE_FORBIDDEN_COPY,
  notFound: {
    zh: '技能不存在或已卸载，请刷新后重试。',
    en: 'Skill not found or already uninstalled. Refresh and try again.',
  },
} satisfies Record<string, Record<Language, string>>;

export function describeSkillError(error: unknown, language: Language = 'zh'): ReadableSkillError {
  if (error instanceof ApiError) {
    const code = error.code;
    if (code === 'public_item_forbidden') {
      return { status: error.status, message: SKILL_ERROR_COPY.publicItemForbidden[language], code };
    }
    if (error.status === 403) {
      return {
        status: 403,
        message:
          language === 'en'
            ? 'Insufficient permission to manage skills.'
            : '当前账号没有技能管理权限，请联系平台管理员。',
        code,
      };
    }
    if (error.status === 404) {
      return { status: 404, message: SKILL_ERROR_COPY.notFound[language], code };
    }
    return { status: error.status, message: error.message, code };
  }
  if (error instanceof TypeError) {
    return {
      status: 0,
      message:
        language === 'en'
          ? 'Network error. Please check your connection.'
          : '网络异常，请检查连接后重试。',
    };
  }
  const fallback = language === 'en' ? 'Request failed. Please try again.' : '请求失败，请稍后重试。';
  const message = error instanceof Error ? error.message : fallback;
  return { status: 0, message };
}

/** 行内可见范围开关的失败文案：public_item_forbidden 说「仅管理员可修改可见范围」（不带「请改为私有」），其余沿用 describeSkillError。 */
export function describeSkillScopeError(error: unknown, language: Language = 'zh'): ReadableSkillError {
  if (error instanceof ApiError && error.code === 'public_item_forbidden') {
    return { status: error.status, message: SKILL_ERROR_COPY.scopeForbidden[language], code: error.code };
  }
  return describeSkillError(error, language);
}
