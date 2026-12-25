/**
 * 数据库凭证弹窗的表单归约（零运行时依赖，apps/web/tests 在 node 里直接驱动）。
 *
 * 新建：名称 + 用户名 + 密码都必填；密码字段名沿用 `secret`（与令牌同一口径，命中操作日志键名脱敏的双保险）。
 * 编辑：密码留空 = 保留原值；名称、用户名、密码都没改时不发请求（保存按钮据此禁用）。
 * 所有函数都不改输入。
 */
import type {
  DatabaseSecret,
  DatabaseSecretInput,
  DatabaseSecretUpdateInput,
} from '../shared/types';

export interface DatabaseFormState {
  name: string;
  username: string;
  password: string;
}

export type DatabaseFormError = 'nameRequired' | 'usernameRequired' | 'passwordRequired' | 'noChange';

export type DatabaseFormResult<T> = { ok: true; input: T } | { ok: false; error: DatabaseFormError };

const trim = (text: string): string => text.trim();

export function databaseCreateInput(form: DatabaseFormState): DatabaseFormResult<DatabaseSecretInput> {
  const name = trim(form.name);
  if (!name) return { ok: false, error: 'nameRequired' };
  const username = trim(form.username);
  if (!username) return { ok: false, error: 'usernameRequired' };
  if (!trim(form.password)) return { ok: false, error: 'passwordRequired' };
  return { ok: true, input: { name, kind: 'database', username, secret: form.password } };
}

export function databaseUpdateInput(
  form: DatabaseFormState,
  original: Pick<DatabaseSecret, 'name' | 'username'>,
): DatabaseFormResult<DatabaseSecretUpdateInput> {
  const name = trim(form.name);
  if (!name) return { ok: false, error: 'nameRequired' };
  const username = trim(form.username);
  if (!username) return { ok: false, error: 'usernameRequired' };
  const input: DatabaseSecretUpdateInput = {};
  if (name !== original.name) input.name = name;
  if (username !== original.username) input.username = username;
  if (trim(form.password)) input.secret = form.password;
  if (Object.keys(input).length === 0) return { ok: false, error: 'noChange' };
  return { ok: true, input };
}
