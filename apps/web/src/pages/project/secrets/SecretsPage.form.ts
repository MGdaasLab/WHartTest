/**
 * 键值对密文弹窗的表单归约（零运行时依赖，apps/web/tests 在 node 里直接驱动）。
 *
 * 一行就是一条条目：新建态全是新增行；编辑态里已有键（`existing`）的键名只读、值框留空 = 保留原值、可标记删除
 * （`removed`，与新增行不同：删除不需要输入旧值，所以不要求值），底部「添加条目」追加新增行。
 * 请求体的拼装与本地必填校验都在这里（格式与上限以服务端为准，错误码走 shared/configErrors.ts）：
 * - 新建：`{name, kind: 'kv', items}`，每行的键必填且精确去重、值必填，1–50 行；
 * - 编辑：`{name?, items?, removeKeys?}`——`items` 是有值的行（已有键的新值 / 新增行），`removeKeys` 是标记删除的已有键；
 *   名称没改、没有任何有值的行、也没有删除 → 什么都不发（`noChange`，保存按钮据此禁用）；点了「添加条目」却键值都空的
 *   新增行当作不存在。
 * 所有函数都不改输入。
 */
import type { KvCreateInput, KvItemInput, KvSecret, KvUpdateInput } from '../shared/types';

/** 与服务端一致：一个密文里最多 50 条。 */
export const KV_MAX_ROWS = 50;

/**
 * 已有行的 id 前缀。键名是用户起的任意文本（服务端只限长度与可打印性，不限字符集）：直接拿键名当行 id，已有键 `r1` 就与弹窗
 * 给新增行的 id（`r${seq}`）、已有键 `name` 就与名称字段的失败落点（弹窗里的哨兵 `name`）是同一个值，按 id 改 / 删一行会连带
 * 改到另一行。所以已有行的 id 一律带这个前缀；新增行的 id 由调用方给，不以它开头。
 */
const EXISTING_ROW_ID_PREFIX = 'existing:';

export interface KvRow {
  /** 定位用：已有键是 `existing:${键名}`，新增行由调用方给一个唯一 id（不以 `existing:` 开头）。 */
  id: string;
  /** 编辑态的已有键。 */
  existing: boolean;
  key: string;
  value: string;
  /** 值框形态：false = 密码框（单行），true = 多行文本框（证书、私钥）。 */
  multiline: boolean;
  /** 已有键被标记删除（提交进 removeKeys）。 */
  removed: boolean;
}

export interface KvForm {
  name: string;
  rows: KvRow[];
}

export type KvFormError =
  | { kind: 'nameRequired' }
  | { kind: 'tooManyRows' }
  | { kind: 'noRows' }
  | { kind: 'keyRequired'; rowId: string }
  | { kind: 'keyDuplicate'; rowId: string }
  | { kind: 'valueRequired'; rowId: string }
  | { kind: 'noChange' };

export type KvFormResult<T> = { ok: true; input: T } | { ok: false; error: KvFormError };

const trim = (text: string): string => text.trim();

export function kvCreateForm(): KvForm {
  return { name: '', rows: [newRow('r0')] };
}

/** 编辑态：按服务端给的键名逐行列出；密文解不开（`keys` 为 null）时没有行，只能改名。 */
export function kvEditForm(secret: KvSecret): KvForm {
  return {
    name: secret.name,
    rows: (secret.keys ?? []).map((key) => ({
      id: `${EXISTING_ROW_ID_PREFIX}${key}`,
      existing: true,
      key,
      value: '',
      multiline: false,
      removed: false,
    })),
  };
}

function newRow(id: string): KvRow {
  return { id, existing: false, key: '', value: '', multiline: false, removed: false };
}

export function kvSetName(form: KvForm, name: string): KvForm {
  return { ...form, name };
}

/** 追加一个新增行：`rowId` 由调用方给，表单里唯一，且不以 `existing:` 开头（那是已有行的 id）。 */
export function kvAddRow(form: KvForm, rowId: string): KvForm {
  return { ...form, rows: [...form.rows, newRow(rowId)] };
}

export function kvPatchRow(form: KvForm, rowId: string, patch: Partial<Omit<KvRow, 'id' | 'existing'>>): KvForm {
  return { ...form, rows: form.rows.map((row) => (row.id === rowId ? { ...row, ...patch } : row)) };
}

/** 新增行：直接移除；已有键：标记为删除（提交时进 removeKeys）。 */
export function kvRemoveRow(form: KvForm, rowId: string): KvForm {
  return {
    ...form,
    rows: form.rows.flatMap((row) => {
      if (row.id !== rowId) return [row];
      return row.existing ? [{ ...row, removed: true }] : [];
    }),
  };
}

/** 撤销对已有键的删除。 */
export function kvRestoreRow(form: KvForm, rowId: string): KvForm {
  return kvPatchRow(form, rowId, { removed: false });
}

/** 逐行校验：新增行的键必填且精确去重（`taken` 里已有的键也算重复）、值必填；已有键只占键名。返回第一条错误。 */
function rowError(rows: KvRow[], taken: Set<string>): KvFormError | null {
  for (const row of rows) {
    if (row.existing) {
      taken.add(trim(row.key));
      continue;
    }
    const key = trim(row.key);
    if (!key) return { kind: 'keyRequired', rowId: row.id };
    if (taken.has(key)) return { kind: 'keyDuplicate', rowId: row.id };
    if (!trim(row.value)) return { kind: 'valueRequired', rowId: row.id };
    taken.add(key);
  }
  return null;
}

export function kvCreateRequest(form: KvForm): KvFormResult<KvCreateInput> {
  if (!trim(form.name)) return { ok: false, error: { kind: 'nameRequired' } };
  if (form.rows.length > KV_MAX_ROWS) return { ok: false, error: { kind: 'tooManyRows' } };
  if (form.rows.length === 0) return { ok: false, error: { kind: 'noRows' } };
  const error = rowError(form.rows, new Set());
  if (error) return { ok: false, error };
  return {
    ok: true,
    input: {
      name: trim(form.name),
      kind: 'kv',
      items: form.rows.map((row) => ({ key: trim(row.key), value: row.value })),
    },
  };
}

export function kvEditRequest(form: KvForm, originalName: string): KvFormResult<KvUpdateInput> {
  if (!trim(form.name)) return { ok: false, error: { kind: 'nameRequired' } };
  // 点了「添加条目」又没填的新增行当作不存在（误点不该挡住保存）；填了键或值任何一项就要填全。
  const active = form.rows.filter((row) => !row.removed && (row.existing || trim(row.key) || trim(row.value)));
  if (active.length > KV_MAX_ROWS) return { ok: false, error: { kind: 'tooManyRows' } };
  // 已有键（含被标记删除的）都占着键名：新增行撞上就是重复（要改已有键的值，直接在它那一行输入新值）。
  const error = rowError(active, new Set(form.rows.filter((row) => row.existing).map((row) => trim(row.key))));
  if (error) return { ok: false, error };
  const items: KvItemInput[] = active
    .filter((row) => !row.existing || trim(row.value))
    .map((row) => ({ key: trim(row.key), value: row.value }));
  const removeKeys = form.rows.filter((row) => row.existing && row.removed).map((row) => trim(row.key));
  const name = trim(form.name);
  if (name === originalName && items.length === 0 && removeKeys.length === 0) {
    return { ok: false, error: { kind: 'noChange' } };
  }
  const input: KvUpdateInput = {};
  if (name !== originalName) input.name = name;
  if (items.length) input.items = items;
  if (removeKeys.length) input.removeKeys = removeKeys;
  return { ok: true, input };
}
