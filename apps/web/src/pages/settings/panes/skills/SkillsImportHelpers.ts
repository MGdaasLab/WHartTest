import type { SkillsCopy } from './Skills.copy';
import type { SkillFileKind } from './SkillsApi';

export interface ClientFolderEntry {
  file: File;
  relativePath: string;
  kind: SkillFileKind;
}

/** 导入成功后用于组织提示所需的最小事实。 */
export interface ImportNoticeSkill {
  name: string;
  id: string;
  /** 服务端在导入响应里带回的包内技能根目录名（SKILL.md 直接在包根时为空）。 */
  sourceDirName?: string;
}

const IGNORED_DIRS = new Set(['__pycache__', '__MACOSX', '.git', '.svn', '.hg']);
const IGNORED_FILES = new Set(['.DS_Store', 'Thumbs.db']);
const IGNORED_SUFFIXES = ['.pyc', '.pyo'];
const SCRIPT_SUFFIXES = [
  '.py',
  '.sh',
  '.bash',
  '.zsh',
  '.ps1',
  '.js',
  '.mjs',
  '.cjs',
  '.ts',
  '.rb',
  '.pl',
  '.bat',
  '.cmd',
];

export function formatFileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export function classifyClientFileKind(relPosix: string): SkillFileKind {
  const parts = relPosix.split('/').filter(Boolean);
  const name = (parts[parts.length - 1] ?? '').toLowerCase();
  if (name === 'skill.md') return 'skill_md';
  const top = parts.length > 1 ? parts[0].toLowerCase() : '';
  if (
    top === 'scripts' ||
    top === 'script' ||
    top === 'bin' ||
    SCRIPT_SUFFIXES.some((ext) => name.endsWith(ext))
  ) {
    return 'script';
  }
  if (
    top === 'references' ||
    top === 'reference' ||
    top === 'docs' ||
    top === 'examples' ||
    name.endsWith('.md') ||
    name.endsWith('.markdown') ||
    name.endsWith('.txt') ||
    name.endsWith('.rst')
  ) {
    return 'reference';
  }
  return 'asset';
}

export function filterFolderFiles(rawFiles: File[]): {
  entries: ClientFolderEntry[];
  topFolder: string;
  totalBytes: number;
} {
  const rawPairs: Array<{ file: File; parts: string[] }> = [];
  for (const file of rawFiles) {
    const webkitRel = (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name;
    const parts = webkitRel.replace(/\\/g, '/').split('/').filter(Boolean);
    if (parts.length === 0) continue;
    if (parts.some((seg) => IGNORED_DIRS.has(seg))) continue;
    const baseName = parts[parts.length - 1];
    if (IGNORED_FILES.has(baseName)) continue;
    const lowerName = baseName.toLowerCase();
    if (IGNORED_SUFFIXES.some((ext) => lowerName.endsWith(ext))) continue;
    rawPairs.push({ file, parts });
  }

  let topFolder = '';
  if (rawPairs.length > 0 && rawPairs.every((item) => item.parts.length > 1)) {
    const candidate = rawPairs[0].parts[0];
    if (rawPairs.every((item) => item.parts[0] === candidate)) {
      topFolder = candidate;
    }
  }

  let totalBytes = 0;
  const entries: ClientFolderEntry[] = rawPairs.map(({ file, parts }) => {
    const stripped = topFolder && parts[0] === topFolder ? parts.slice(1) : parts;
    const displayPath = stripped.join('/');
    totalBytes += file.size;
    return {
      file,
      relativePath: topFolder ? `${topFolder}/${displayPath}` : displayPath,
      kind: classifyClientFileKind(displayPath),
    };
  });

  entries.sort((a, b) => {
    if (a.kind === 'skill_md' && b.kind !== 'skill_md') return -1;
    if (a.kind !== 'skill_md' && b.kind === 'skill_md') return 1;
    return a.relativePath.localeCompare(b.relativePath);
  });

  return { entries, topFolder, totalBytes };
}

export function deriveClientSkillSlug(sourceHint: string, skillName: string): string {
  const stripArchive = (raw: string): string => {
    const base = raw.replace(/\\/g, '/').split('/').pop() ?? '';
    const lower = base.toLowerCase();
    for (const suffix of ['.tar.gz', '.tgz', '.zip', '.markdown', '.md']) {
      if (lower.endsWith(suffix)) {
        const stem = base.slice(0, -suffix.length);
        return stem.toLowerCase() === 'skill' ? '' : stem;
      }
    }
    return lower === 'skill' ? '' : base;
  };

  for (const candidate of [stripArchive(sourceHint), skillName]) {
    const cleaned = candidate
      .trim()
      .replace(/[^A-Za-z0-9._-]+/g, '-')
      .replace(/^[._-]+|[._-]+$/g, '')
      .toLowerCase();
    if (cleaned && cleaned !== '.' && cleaned !== '..' && /[a-z0-9]/.test(cleaned)) {
      return cleaned.slice(0, 80);
    }
  }
  return '';
}

/** 文件夹 / 包内的目录名与将落下的 Skill ID 是否不一致（只差大小写不算）。 */
export function dirDiffersFromSkillId(dirName: string | undefined, skillId: string): boolean {
  const dir = (dirName ?? '').trim();
  const id = skillId.trim();
  return Boolean(dir && id && dir.toLowerCase() !== id.toLowerCase());
}

/**
 * 导入成功提示要补的两条事实（WHTEST-1216：ID 与目录名不一致时要有准确提示）：
 * - 实际落下的 Skill ID 与展示名不同（按压缩包名推导、随机 ID、显式指定）时点明 ID；
 * - 包内目录名与 ID 不一致时说明目录已按 ID 安装。
 */
export interface ImportNoticeParts {
  /** 实际落下的 Skill ID 与展示名不同：提示里点明 ID。 */
  showId: boolean;
  /** 包内目录名与 ID 不一致：提示里说明目录已按 ID 安装。 */
  sourceDirMismatch: boolean;
}

export function importNoticeParts(skill: ImportNoticeSkill): ImportNoticeParts {
  const id = (skill.id ?? '').trim();
  return {
    showId: Boolean(id) && id.toLowerCase() !== (skill.name ?? '').trim().toLowerCase(),
    sourceDirMismatch: dirDiffersFromSkillId(skill.sourceDirName, id),
  };
}

/** 提示里的目录名只是说明用，过长时截断展示（完整路径到技能详情里看）。 */
const MAX_NOTICE_DIR_CHARS = 60;

export function formatImportToast(
  toasts: SkillsCopy['toasts'],
  skill: ImportNoticeSkill,
  updated: boolean,
): string {
  const base = updated ? toasts.updated(skill.name) : toasts.imported(skill.name);
  const { showId, sourceDirMismatch } = importNoticeParts(skill);
  const id = showId ? skill.id : '';
  const dir = sourceDirMismatch ? (skill.sourceDirName ?? '').trim() : '';
  const sourceDirName = dir.length > MAX_NOTICE_DIR_CHARS ? `${dir.slice(0, MAX_NOTICE_DIR_CHARS)}…` : dir;
  return toasts.importedDetail(base, id, sourceDirName);
}
