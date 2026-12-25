import type { Language } from '../../../../host/ThemeProvider';

/**
 * SKILL.md 结构校验（与 packages/ai 的 parse_skill_markdown 对齐）：
 * 必须以 `---` 包裹 YAML frontmatter，声明 name（及可选 description / version / category / tags）并附带说明正文。
 */

export interface ParsedSkillMarkdown {
  name: string;
  version: string;
  category: string;
  description: string;
  tags: string[];
  instructionLines: number;
}

export interface SkillParseResult {
  ok: boolean;
  error?: string;
  value?: ParsedSkillMarkdown;
}

const CATEGORY_ALIASES: Record<string, string> = {
  生成: 'generation',
  评审: 'review',
  分析: 'analysis',
  报告: 'report',
  知识: 'knowledge',
};

function stripQuotes(value: string): string {
  const trimmed = value.trim();
  if (trimmed.length >= 2) {
    const first = trimmed[0];
    const last = trimmed[trimmed.length - 1];
    if ((first === '"' && last === '"') || (first === "'" && last === "'")) {
      return trimmed.slice(1, -1).trim();
    }
  }
  return trimmed;
}

function parseFrontmatter(text: string): Record<string, string | string[]> {
  const meta: Record<string, string | string[]> = {};
  let listKey: string | null = null;
  let blockKey: string | null = null;
  let blockLines: string[] = [];

  const flushBlock = () => {
    if (blockKey) {
      meta[blockKey] = blockLines.join(' ').trim();
      blockKey = null;
      blockLines = [];
    }
  };

  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.replace(/\t/g, '  ');
    if (blockKey) {
      if (/^\s{2,}\S/.test(line)) {
        blockLines.push(line.trim());
        continue;
      }
      if (!line.trim()) continue;
      flushBlock();
    }
    if (!line.trim() || line.trim().startsWith('#')) continue;
    const listItem = /^\s*-\s+(.*)$/.exec(line);
    if (listItem && listKey) {
      const bucket = meta[listKey];
      if (Array.isArray(bucket)) bucket.push(stripQuotes(listItem[1]));
      continue;
    }
    const pair = /^([A-Za-z0-9_-]+)\s*:\s*(.*)$/.exec(line);
    if (!pair) continue;
    const key = pair[1];
    const value = pair[2].trim();
    if (value === '|' || value === '>' || value === '|-' || value === '>-') {
      blockKey = key;
      blockLines = [];
      listKey = null;
    } else if (!value) {
      meta[key] = [];
      listKey = key;
    } else if (value.startsWith('[') && value.endsWith(']')) {
      meta[key] = value
        .slice(1, -1)
        .split(',')
        .map(stripQuotes)
        .filter(Boolean);
      listKey = null;
    } else {
      meta[key] = stripQuotes(value);
      listKey = null;
    }
  }
  flushBlock();
  return meta;
}

function readText(meta: Record<string, string | string[]>, key: string): string {
  const value = meta[key];
  if (typeof value === 'string') return value.trim();
  if (Array.isArray(value)) return value[0]?.trim() ?? '';
  return '';
}

function readList(meta: Record<string, string | string[]>, key: string): string[] {
  const value = meta[key];
  if (Array.isArray(value)) return value.map((item) => item.trim()).filter(Boolean);
  if (typeof value === 'string' && value.trim()) {
    return value
      .split(',')
      .map((item) => item.trim())
      .filter(Boolean);
  }
  return [];
}

function normalizeCategory(raw: string): string {
  const value = raw.trim();
  if (!value) return 'other';
  return CATEGORY_ALIASES[value] ?? value.toLowerCase();
}

export function parseSkillMarkdown(raw: string, language: Language = 'zh'): SkillParseResult {
  const en = language === 'en';
  const text = raw.replace(/^\uFEFF/, '').replace(/\r\n/g, '\n');
  if (!text.trim()) {
    return {
      ok: false,
      error: en ? 'Paste SKILL.md content or choose a file.' : '请粘贴 SKILL.md 内容或选择文件。',
    };
  }
  if (!text.startsWith('---')) {
    return {
      ok: false,
      error: en
        ? 'SKILL.md must begin with YAML frontmatter delimiter ---.'
        : 'SKILL.md 必须以 YAML frontmatter 分隔符 --- 开头。',
    };
  }
  const close = /\n---[ \t]*(?=\n|$)/.exec(text.slice(3));
  if (!close) {
    return {
      ok: false,
      error: en
        ? 'Frontmatter is missing closing delimiter ---.'
        : 'frontmatter 缺少结束分隔符 ---。',
    };
  }
  const frontmatter = text.slice(3, 3 + close.index);
  const body = text.slice(3 + close.index + close[0].length).trim();
  const meta = parseFrontmatter(frontmatter);

  const name = readText(meta, 'name');
  if (!name) {
    return {
      ok: false,
      error: en ? 'Frontmatter must declare name.' : 'frontmatter 必须声明 name。',
    };
  }

  const description = readText(meta, 'description');
  if (!description) {
    return {
      ok: false,
      error: en ? 'Frontmatter must declare description.' : 'frontmatter 必须声明 description。',
    };
  }

  const version = readText(meta, 'version') || '1.0.0';
  const category = normalizeCategory(readText(meta, 'category'));

  if (!body) {
    return {
      ok: false,
      error: en
        ? 'SKILL.md requires instruction content after frontmatter.'
        : 'frontmatter 之后需要技能说明正文。',
    };
  }

  return {
    ok: true,
    value: {
      name,
      version,
      category,
      description,
      tags: readList(meta, 'tags'),
      instructionLines: body.split('\n').length,
    },
  };
}
