import assert from 'node:assert/strict';
import fs from 'node:fs';
import { registerHooks } from 'node:module';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';

/**
 * WHTEST-1216 回归：Skills 导入弹窗的失败 / 成功提示。
 *
 * 根因：导入是「按 ID 新建」，Skill ID 可能已被别人安装为私有的技能占用；服务端原先沿用「修改已有条目」
 * 的不可见 404（skill_not_found），前端又把一切 404 说成「技能不存在或已卸载」，正好说反。
 * 现在：服务端对导入 / 新建回 409 skill_id_taken（缺 SKILL.md 回 skill_package_missing_skill_md），
 * 前端 describeSkillImportError 按码给准确的中英提示；成功提示点明实际落下的 ID，包内目录名与 ID
 * 不一致时说明已按 ID 安装。
 */

const __dirname = path.dirname(fileURLToPath(import.meta.url));

// 与 mcpErrorCopy.test.ts 同一先例：浏览器源码用无扩展名相对 import，依赖 lib/api 的模块在钩子注册后
// 动态 import；bare 'react' 指到共享 .pnpm store 里的真实 react（只是测试环境解析垫片，不增删依赖）。
function resolveSharedReact(): string | null {
  const pnpmDir = path.resolve(__dirname, '../../../node_modules/.pnpm');
  try {
    const entry = fs.readdirSync(pnpmDir).find((n) => /^react@\d/.test(n));
    if (!entry) return null;
    return pathToFileURL(path.join(pnpmDir, entry, 'node_modules', 'react', 'index.js')).href;
  } catch {
    return null;
  }
}

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === 'react') {
      const url = resolveSharedReact();
      if (url) return { url, shortCircuit: true };
    }
    if (
      (specifier.startsWith('./') || specifier.startsWith('../')) &&
      !/\.(ts|tsx|js|jsx|mjs|cjs|css|json)$/.test(specifier) &&
      context.parentURL?.startsWith('file://')
    ) {
      const candidateTs = path.resolve(path.dirname(fileURLToPath(context.parentURL)), `${specifier}.ts`);
      if (fs.existsSync(candidateTs)) {
        return { url: pathToFileURL(candidateTs).href, shortCircuit: true };
      }
    }
    return nextResolve(specifier, context);
  },
});

const { ApiError } = await import('../src/lib/api.ts');
const { SKILLS_COPY } = await import('../src/pages/settings/panes/skills/Skills.copy.ts');
const { describeSkillError } = await import('../src/pages/settings/panes/skills/SkillsApi.ts');
const { describeSkillImportError, isSkillIdConflict } = await import(
  '../src/pages/settings/panes/skills/SkillsImportErrors.ts'
);
const { dirDiffersFromSkillId, formatImportToast, importNoticeParts } = await import(
  '../src/pages/settings/panes/skills/SkillsImportHelpers.ts'
);

const skillsDir = path.resolve(__dirname, '../src/pages/settings/panes/skills');
const read = (name: string): string => fs.readFileSync(path.join(skillsDir, name), 'utf8');
const CJK = /[\u3400-\u9fff\uff0c\u3002\uff1a]/;
const conflict = { skillId: 'work-report', collidesInstalled: false, idEditable: true };

test('1216: ID 被不可见技能占用 → 409 skill_id_taken 说「已被占用」，不说「技能不存在」', () => {
  const taken = new ApiError(
    'Skill ID「work-report」已被占用，当前账号无法覆盖，请更换 Skill ID。',
    409,
    {},
    'skill_id_taken',
  );
  const zh = describeSkillImportError(taken, 'zh', conflict);
  const en = describeSkillImportError(taken, 'en', conflict);
  assert.equal(zh.code, 'skill_id_taken');
  assert.equal(zh.status, 409);
  assert.equal(zh.message, 'Skill ID「work-report」已被占用，当前账号无法覆盖。请更换 Skill ID 后重试。');
  assert.match(en.message, /"work-report" is already taken/);
  assert.doesNotMatch(en.message, CJK);
  for (const text of [zh.message, en.message]) {
    assert.ok(!/不存在|not found/i.test(text), `must not claim the skill is missing: ${text}`);
  }
  assert.ok(isSkillIdConflict(zh));
  // 不带 ID 时句子仍通顺。
  assert.equal(
    describeSkillImportError(taken, 'zh').message,
    '该 Skill ID 已被占用，当前账号无法覆盖。请更换 Skill ID 后重试。',
  );
  assert.match(describeSkillImportError(taken, 'en').message, /^This Skill ID is already taken/);
  // 更新已有技能的包时 ID 锁定：不能叫人换 ID。
  const locked = describeSkillImportError(taken, 'zh', { ...conflict, idEditable: false });
  assert.match(locked.message, /无法更新。请关闭窗口并刷新列表。$/);
  assert.doesNotMatch(describeSkillImportError(taken, 'en', { ...conflict, idEditable: false }).message, CJK);
});

test('1216: 导入里出现 404 也不回落到「技能不存在或已卸载」', () => {
  const notFound = new ApiError('技能不存在或已卸载。', 404, {}, 'skill_not_found');
  assert.match(describeSkillError(notFound, 'zh').message, /技能不存在或已卸载/);
  const zh = describeSkillImportError(notFound, 'zh', conflict);
  const en = describeSkillImportError(notFound, 'en', conflict);
  assert.match(zh.message, /Skill ID「work-report」不可用/);
  assert.match(zh.message, /请更换 Skill ID 后重试/);
  assert.doesNotMatch(zh.message, /不存在/);
  assert.match(en.message, /"work-report" is unavailable/);
  assert.doesNotMatch(en.message, CJK);
  assert.ok(isSkillIdConflict(zh));
});

test('1216: 同名覆盖 / 公共技能占用 / 缺 SKILL.md 等分支各有准确的中英提示', () => {
  const call = (status: number, message: string, code?: string, ctx = conflict) => {
    const err = new ApiError(message, status, {}, code);
    return {
      zh: describeSkillImportError(err, 'zh', ctx).message,
      en: describeSkillImportError(err, 'en', ctx).message,
    };
  };

  // 可见技能同名、未勾覆盖 → 409 skill_already_exists：指引去勾「覆盖」。
  const exists = call(409, '同名技能 ID 已存在，勾选覆盖更新后可替换该技能包。', 'skill_already_exists');
  assert.equal(exists.zh, 'Skill ID「work-report」已存在，勾选「覆盖同名已安装技能」后可替换更新。');
  assert.match(exists.en, /"work-report" already exists\. Enable "Overwrite existing skill with same ID"/);
  assert.doesNotMatch(exists.en, CJK);

  // 覆盖已安装的公共技能但无管理权限 → 403：改可见范围没用，得说 ID 被公共技能占用。
  const installed = { ...conflict, collidesInstalled: true };
  const publicTaken = call(403, '仅管理权限持有者可创建或修改公共条目', 'public_item_forbidden', installed);
  assert.equal(publicTaken.zh, 'Skill ID「work-report」已被公共技能占用，仅管理员可覆盖。请更换 Skill ID 后重试。');
  assert.match(publicTaken.en, /belongs to a public skill; only administrators can overwrite it/);
  // 新建公共技能没权限（ID 未被占用）→ 仍是「请改为私有」。
  assert.equal(
    call(403, '仅管理权限持有者可创建或修改公共条目', 'public_item_forbidden').zh,
    '仅管理员可创建或修改公共技能，请改为私有。',
  );

  // 压缩包里没有 SKILL.md → 400 skill_package_missing_skill_md。
  const missing = call(400, '技能包内未找到 SKILL.md。', 'skill_package_missing_skill_md');
  assert.match(missing.zh, /^技能包内未找到 SKILL.md。请确认它位于压缩包或文件夹的根目录（或一级子目录）下。$/);
  assert.match(missing.en, /^No SKILL\.md found in the package\./);
  assert.doesNotMatch(missing.en, CJK);

  // 服务端文案已是具体原因的码：中文直接展示那句，英文走词典。
  const invalid = call(400, '技能包内存在同名文件与目录冲突（foo），已拒绝导入。', 'skill_package_invalid');
  assert.equal(invalid.zh, '技能包内存在同名文件与目录冲突（foo），已拒绝导入。');
  assert.match(invalid.en, /^Invalid skill package: /);
  assert.doesNotMatch(invalid.en, CJK);
  const badId = call(400, "技能 ID 'a b' 不是合法的 SkillHub slug（只允许字母、数字、点、下划线与连字符）。", 'invalid_skill_id');
  assert.match(badId.zh, /^技能 ID 'a b' 不是合法的/);
  assert.match(badId.en, /may only contain letters, digits, dots, underscores, and hyphens/);
  assert.doesNotMatch(badId.en, CJK);

  const table: Array<[string, RegExp, RegExp]> = [
    ['skill_package_unsupported_format', /^仅支持 \.zip/, /Only \.zip, \.tar\.gz, and \.tgz/],
    ['skill_package_unsafe', /安全校验/, /security check/],
    ['skill_package_too_large', /50 MB.*100 MB.*2000/, /50 MB upload, 100 MB extracted, or 2000 files/],
    ['skill_package_too_many_files', /2000/, /2000 files/],
    ['skill_package_write_failed', /写入失败/, /Failed to write the package/],
    ['skill_storage_error', /落盘失败/, /Failed to store the skill files/],
    ['invalid_skill_name', /名称不能为空/, /Skill name cannot be empty/],
    ['invalid_item_scope', /公共或私有/, /Public or Private/],
  ];
  for (const [code, zhRe, enRe] of table) {
    const { zh, en } = call(400, '占位服务端文案', code, { ...conflict, collidesInstalled: true });
    assert.match(zh, zhRe, `${code} zh`);
    assert.match(en, enRe, `${code} en`);
    assert.doesNotMatch(en, CJK, `${code} en must be English`);
  }

  // SKILL.md 格式错误：中文展示服务端给出的具体校验原因，英文走词典。
  const badMd = call(400, 'SKILL.md 格式校验失败：frontmatter 缺少 name', 'invalid_skill_markdown');
  assert.equal(badMd.zh, 'SKILL.md 格式校验失败：frontmatter 缺少 name');
  assert.match(badMd.en, /^Invalid SKILL\.md: /);
  assert.doesNotMatch(badMd.en, CJK);

  // 未知码、网络错误沿用通用 describeSkillError，不乱编原因。
  const unknown = new ApiError('稍后再试', 400, {}, 'something_new');
  assert.equal(describeSkillImportError(unknown, 'zh').message, describeSkillError(unknown, 'zh').message);
  const network = describeSkillImportError(new TypeError('boom'), 'en');
  assert.match(network.message, /Network error/);
  assert.ok(!isSkillIdConflict(network));
});

test('1216: 导入提示词典 zh / en 键形一致，英文不含中文', () => {
  const zh = SKILLS_COPY.zh.importDialog.errors;
  const en = SKILLS_COPY.en.importDialog.errors;
  const idKeys = ['idTaken', 'idTakenLocked', 'alreadyExists', 'idUnavailable', 'publicTaken'];
  assert.deepEqual(Object.keys(zh).sort(), Object.keys(en).sort());
  for (const key of Object.keys(zh) as Array<keyof typeof zh>) {
    const zhValue = zh[key];
    const enValue = en[key];
    assert.equal(typeof zhValue, typeof enValue, `type parity for ${key}`);
    const enText =
      typeof enValue === 'function' ? (enValue as (id: string) => string)('work-report') : (enValue as string);
    const zhText =
      typeof zhValue === 'function' ? (zhValue as (id: string) => string)('work-report') : (zhValue as string);
    assert.ok(!CJK.test(enText), `en.${key} must not contain Chinese: ${enText}`);
    assert.ok(zhText.length > 0 && enText.length > 0, `both languages define ${key}`);
    if (idKeys.includes(key)) {
      assert.match(zhText, /「work-report」/);
      assert.match(enText, /"work-report"/);
    }
  }
  const hintZh = SKILLS_COPY.zh.importDialog.dirMismatchHint('WORK_REPORT', 'work-report');
  const hintEn = SKILLS_COPY.en.importDialog.dirMismatchHint('WORK_REPORT', 'work-report');
  assert.match(hintZh, /目录「WORK_REPORT」与 Skill ID「work-report」不一致/);
  assert.match(hintEn, /Folder "WORK_REPORT" differs from Skill ID "work-report"/);
  assert.doesNotMatch(hintEn, CJK);
});

test('1216: 成功提示点明实际落下的 Skill ID，包内目录与 ID 不一致时说明已按 ID 安装', () => {
  const { zh, en } = SKILLS_COPY;
  // 展示名就是 ID：保持原有短提示。
  assert.equal(formatImportToast(zh.toasts, { name: 'whart-test', id: 'whart-test' }, false), '已导入 whart-test');
  // 中文名 + 随机 / 推导 ID：点明 ID。
  assert.equal(
    formatImportToast(zh.toasts, { name: '工作汇报', id: 'skill-1726a7' }, false),
    '已导入 工作汇报 · ID skill-1726a7',
  );
  // 包内目录名与 ID 不一致（WHTEST-1216「ID 与目录名不一致」分支）。
  const mismatch = { name: '工作汇报', id: 'work-report', sourceDirName: 'WORK_REPORT' };
  assert.equal(
    formatImportToast(zh.toasts, mismatch, true),
    '已更新 工作汇报 · ID work-report（包内目录「WORK_REPORT」与 ID 不一致，已按 ID 安装）',
  );
  const enText = formatImportToast(en.toasts, mismatch, false);
  assert.equal(
    enText,
    'Imported 工作汇报 · ID work-report (folder "WORK_REPORT" in the package differs from the ID; installed under the ID)',
  );
  // 目录名过长时提示里截断展示（完整路径到技能详情里看）。
  const longDir = 'd'.repeat(80);
  assert.ok(formatImportToast(zh.toasts, { name: 'x', id: 'x-id', sourceDirName: longDir }, false).endsWith(
    `（包内目录「${'d'.repeat(60)}…」与 ID 不一致，已按 ID 安装）`,
  ));
  // 只差大小写 / SKILL.md 直接在包根（sourceDirName 为空）：不算不一致。
  assert.equal(dirDiffersFromSkillId('Work-Report', 'work-report'), false);
  assert.equal(dirDiffersFromSkillId('', 'work-report'), false);
  assert.equal(dirDiffersFromSkillId(undefined, 'work-report'), false);
  assert.equal(dirDiffersFromSkillId('WORK_REPORT', ''), false);
  assert.deepEqual(importNoticeParts({ name: 'work-report', id: 'work-report', sourceDirName: 'WORK_REPORT' }), {
    showId: false,
    sourceDirMismatch: true,
  });
  assert.deepEqual(importNoticeParts({ name: '工作汇报', id: 'work_report', sourceDirName: 'WORK_REPORT' }), {
    showId: true,
    sourceDirMismatch: false,
  });
});

test('1216: 导入弹窗与页面接线走新的提示（不再用通用 describeSkillError）', () => {
  const dialog = read('SkillsImportDialog.tsx');
  const pane = read('SkillsPane.tsx');
  assert.match(dialog, /describeSkillImportError\(err, language, \{/);
  assert.match(dialog, /skillId: effectiveId/);
  assert.match(dialog, /collidesInstalled: isLockedUpdate \|\| idAlreadyInstalled/);
  assert.match(dialog, /idEditable: !isLockedUpdate/);
  assert.doesNotMatch(dialog, /describeSkillError\(/);
  assert.match(dialog, /isSkillIdConflict\(readable\) && !isLockedUpdate/);
  assert.match(dialog, /copy\.importDialog\.dirMismatchHint\(folderName, effectiveId\)/);
  assert.match(dialog, /dirDiffersFromSkillId\(folderName, effectiveId\)/);
  assert.match(pane, /formatImportToast\(copy\.toasts, skill, updated\)/);
  // 接口封装带回 sourceDirName 供成功提示使用。
  assert.match(read('SkillsApi.ts'), /export interface SkillImportResult extends SkillRecord \{\s*sourceDirName\?: string;/);
});
