import type { Language } from '../../../../host/ThemeProvider';
import { ApiError } from '../../../../lib/api';
import { SKILLS_COPY, type SkillsCopy } from './Skills.copy';
import { describeSkillError, type ReadableSkillError } from './SkillsApi';

/**
 * 导入技能失败时的提示（WHTEST-1216）。
 *
 * 导入是「按 ID 新建」：Skill ID 是全局唯一的，可能已被别人安装为私有的技能占用。通用的
 * describeSkillError 把一切 404 都说成「技能不存在或已卸载」，放进导入弹窗正好说反了——用户填的 ID
 * 并不是不存在，而是被占用。这里按服务端错误码给准确的中英提示；前端只取自己已知的事实
 * （将落下的 ID、是否与可见技能同名、ID 能否编辑），不判权，占用与否仍由服务端裁决。
 */

/** 描述导入失败用得上的上下文：都是前端已有的事实。 */
export interface SkillImportErrorContext {
  /** 本次将落下的 Skill ID（显式填写或推导值），让冲突提示落到具体 ID 上。 */
  skillId: string;
  /** 该 ID 是否与列表里对当前用户可见的已安装技能同名（或正在更新它）。 */
  collidesInstalled: boolean;
  /** Skill ID 输入框是否可改（更新已有技能的包时锁定）。 */
  idEditable: boolean;
}

type ImportErrorCopy = SkillsCopy['importDialog']['errors'];

/** 服务端文案已经是具体原因的码：中文界面直接展示服务端那句，英文界面走词典。 */
const SERVER_DETAIL_FIRST = new Set(['skill_package_invalid', 'invalid_skill_id', 'invalid_skill_markdown']);

/** 词典里「一码一句」的纯文案键（函数型键需要上下文，走各自的分支）。 */
type StaticErrorKey = {
  [K in keyof ImportErrorCopy]: ImportErrorCopy[K] extends string ? K : never;
}[keyof ImportErrorCopy];

/** 一码一句、不需要上下文的导入失败。 */
const STATIC_ERRORS: Record<string, StaticErrorKey> = {
  skill_package_missing_skill_md: 'missingSkillMd',
  skill_package_invalid: 'packageInvalid',
  skill_package_unsupported_format: 'packageUnsupported',
  skill_package_unsafe: 'packageUnsafe',
  skill_package_too_large: 'packageTooLarge',
  skill_package_too_many_files: 'packageTooLarge',
  skill_package_write_failed: 'packageWriteFailed',
  skill_storage_error: 'storageError',
  invalid_skill_id: 'invalidSkillId',
  invalid_skill_markdown: 'invalidMarkdown',
  invalid_skill_name: 'invalidName',
  invalid_item_scope: 'invalidScope',
};

/** Skill ID 落不下来的失败：换一个 ID 即可重试，导入弹窗据此把焦点交回 ID 输入框。 */
export function isSkillIdConflict(error: ReadableSkillError): boolean {
  return error.status === 404 || error.code === 'skill_id_taken' || error.code === 'skill_already_exists';
}

const DEFAULT_CONTEXT: SkillImportErrorContext = { skillId: '', collidesInstalled: false, idEditable: true };

export function describeSkillImportError(
  error: unknown,
  language: Language = 'zh',
  context: SkillImportErrorContext = DEFAULT_CONTEXT,
): ReadableSkillError {
  if (!(error instanceof ApiError)) return describeSkillError(error, language);
  const { code, status } = error;
  const serverMessage = error.message.trim();
  const errors = SKILLS_COPY[language].importDialog.errors;
  const skillId = context.skillId.trim();

  if (status === 404) {
    // 按条目寻址的接口对不可见技能一律 404（不泄露存在性）。在导入里它只可能是
    // 「ID 命中了你看不到的技能」：说成「技能不存在」会让人以为压缩包有问题。
    return { status, message: errors.idUnavailable(skillId), code };
  }
  if (code === 'skill_id_taken') {
    const text = context.idEditable ? errors.idTaken(skillId) : errors.idTakenLocked(skillId);
    return { status, message: text, code };
  }
  if (code === 'skill_already_exists') {
    return { status, message: errors.alreadyExists(skillId), code };
  }
  if (code === 'public_item_forbidden') {
    // 新建公共技能没有权限 → 沿用「请改为私有」；覆盖一个已安装的公共技能没有权限 →
    // 改可见范围解决不了，得说清是这个 ID 被公共技能占用。
    const text = context.collidesInstalled
      ? errors.publicTaken(skillId)
      : describeSkillError(error, language).message;
    return { status, message: text, code };
  }
  const staticKey = code ? STATIC_ERRORS[code] : undefined;
  if (!staticKey) return describeSkillError(error, language);
  const preferServerDetail = language === 'zh' && Boolean(code) && SERVER_DETAIL_FIRST.has(code ?? '');
  return {
    status,
    message: preferServerDetail && serverMessage ? serverMessage : errors[staticKey],
    code,
  };
}
