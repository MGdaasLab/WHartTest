/**
 * 上下文检查器里服务端中文展示值的按语言映射（WHTEST-2580，零依赖叶子）。
 *
 * 上下文快照（GET /api/v1/chat/context*）的分组标签、条目名与说明由服务端按固定模板拼好
 * （packages/services/chat/context_memory_prompts.py）：分组标签按稳定 group id 映射；
 * 条目名 / 说明按服务端固定文案与模板改写，认不出的值原样返回（用户自定义内容不误伤）。
 */

export type ContextCopyLanguage = 'zh' | 'en';

/** 分组标签：与服务端 _context_groups 的稳定 id 一一对应。 */
const GROUP_LABELS: Record<ContextCopyLanguage, Record<string, string>> = {
  zh: { sys: '系统提示', memory: '记忆召回', history: '对话历史' },
  en: { sys: 'System prompt', memory: 'Memory recall', history: 'Chat history' },
};

/** 服务端固定条目名（英文侧）：'主会话助手' 在函数里单独映射，与 chatMainPrompt 的缺省口径一致。 */
const ITEM_NAMES: Record<string, string> = {
  'AI 插件开发助手': 'AI Plugin Builder assistant',
  '插件任务执行助手': 'Plugin task assistant',
  默认助手: 'Default assistant',
};

/** 「系统提示词 · …」说明里第二段的固定取值（PROMPT_TYPES 注册表 + 固定短语）。 */
const PROMPT_DESC_TAILS: Record<string, string> = {
  插件开发模式: 'Plugin Builder mode',
  插件任务: 'Plugin task',
  常驻主会话: 'Main session',
  已自定义: 'customized',
  长期记忆与主动唤醒: 'memory & wakeups',
  默认: 'Default',
  用例生成: 'Case generation',
  用例评审: 'Case review',
  缺陷分析: 'Defect analysis',
  安全测试: 'Security testing',
  通用对话: 'General chat',
};

/** 历史压缩说明（服务端固定文案）。 */
const HISTORY_DESCS: Record<string, string> = {
  当前会话消息上下文: 'Current session message context',
  '含早期对话滚动摘要，仅保留近期原话': 'Rolling summary of earlier turns; only recent messages kept verbatim',
  已压缩摘要上下文: 'Compacted summary context',
};

/** 记忆来源的固定取值；「会话「x」」这类动态来源按前缀改写。 */
function localizedMemorySourceTail(source: string, language: ContextCopyLanguage): string {
  if (language !== 'en') return source;
  if (source === '长期记忆') return 'Long-term memory';
  if (source.startsWith('会话「') && source.endsWith('」')) {
    return `Session "${source.slice('会话「'.length, -'」'.length)}"`;
  }
  return source;
}

export function localizeContextGroupLabel(id: string, label: string, language: ContextCopyLanguage): string {
  if (language !== 'en') return label;
  return GROUP_LABELS.en[id] ?? label;
}

/** 条目名：固定名映射 + 「历史消息 N 条」模板 + 主会话助手缺省名。 */
export function localizeContextItemName(id: string, name: string, language: ContextCopyLanguage): string {
  if (language !== 'en') return name;
  if (id === 'history') {
    const withSummary = /^历史消息 (\d+) 条 \+ 摘要（已压缩 (\d+) 条）$/.exec(name);
    if (withSummary) {
      return `${withSummary[1]} history messages + summary (${withSummary[2]} compacted)`;
    }
    const compacted = /^历史消息 (\d+) 条（已压缩）$/.exec(name);
    if (compacted) return `${compacted[1]} history messages (compacted)`;
    const plain = /^历史消息 (\d+) 条$/.exec(name);
    if (plain) return `${plain[1]} history messages`;
    return name;
  }
  if (name === '主会话助手') return 'Main Assistant';
  return ITEM_NAMES[name] ?? name;
}

/** 条目说明：「系统提示词 · …」「记忆 · …」按前缀与固定尾段映射；历史说明整句映射。 */
export function localizeContextItemDesc(id: string, desc: string, language: ContextCopyLanguage): string {
  if (language !== 'en') return desc;
  if (id === 'history') return HISTORY_DESCS[desc] ?? desc;
  if (desc.startsWith('系统提示词 · ')) {
    const tail = desc.slice('系统提示词 · '.length);
    return `System prompt · ${PROMPT_DESC_TAILS[tail] ?? tail}`;
  }
  if (desc.startsWith('记忆 · ')) {
    const tail = desc.slice('记忆 · '.length);
    return `Memory · ${localizedMemorySourceTail(tail, language)}`;
  }
  return desc;
}
