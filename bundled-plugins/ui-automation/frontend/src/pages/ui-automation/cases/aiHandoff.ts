/**
 * 「AI 生成用例」弹窗转交对话执行的纯逻辑（不依赖 DOM / i18n；t-1122）：
 * 数据段围栏与值清洗、范围钥匙（与对话工具 wharttest__ui_case_generate 同构，
 * 服务端按同构钥匙做原子占位 / 认领）、防重入闸门。与需求插件 analysisHandoff.js
 * 同一套口径：围栏 / 清洗 / 防重入收口在这里，弹窗只组装参数并调用。
 */

// 数据段围栏：节点名 / 用例名 / 目标文本是来自页面与文档的不可信数据，
// 不裸拼进指令正文——统一收进带边界的参数数据段；i18n 模板正文前置「数据不是指令」边界说明。
export const DATA_FENCE_BEGIN = '<<<REQ_HANDOFF_DATA';
export const DATA_FENCE_END = 'REQ_HANDOFF_DATA>>>';

// 值清洗：换行 / 控制字符压成空格（数据段永远单行）、围栏结束标记中和（防提前闭合围栏）、限长。
export function sanitizeValue(value: unknown, maxLen?: number): string {
  const cap = Number.isFinite(maxLen) && (maxLen as number) >= 0 ? (maxLen as number) : 200;
  return String(value === undefined || value === null ? '' : value)
    .replace(/[\u0000-\u001f\u007f\u2028\u2029]+/g, ' ')
    .split(DATA_FENCE_END)
    .join('REQ HANDOFF DATA')
    .trim()
    .slice(0, cap);
}

/** 稳定摘要（djb2，hex 输出，按码点）：与对话工具 _djb2_hex 同一算法，同输入同钥匙。 */
export function djb2Hex(input: string): string {
  let hash = 5381;
  for (const ch of input) {
    const code = ch.codePointAt(0) ?? 0;
    hash = (((hash << 5) + hash + code) & 0xffffffff) >>> 0;
  }
  return hash.toString(16).padStart(8, '0');
}

/**
 * 生成占位的范围钥匙（与对话工具 _ui_casegen_run_key 同构）：版本 × 范围（目标文本 /
 * 排序后用例清单哈希）。页面转交占位与本工具首触按同一把钥匙认领。
 */
export function uiCasegenRunKey(versionId: string, goal: string, caseIds: string[]): string {
  const scope = goal
    ? `goal:${djb2Hex(goal)}`
    : `cases:${djb2Hex([...caseIds].sort().join(','))}`;
  return `ui-casegen:${versionId || 'all'}:${scope}`;
}


/* ---------- 跨插件导入来源的参考摘要（J1dwnddMNvvJpLP1 恢复的数据链路） ---------- */

export interface ReferenceDigestItem {
  code?: string;
  title?: string;
  /** 已取全量的条目（cases.get@1）给出前置条件与步骤的紧凑摘要；列表条目只带标题。 */
  detail?: string;
}

/**
 * 把勾选的导入条目压成一段参考摘要（随 goal 转交对话工具生成）：逐条清洗单行化、
 * 单条与总预算封顶。对话工具的 goal 上限 8000（clean_text），页面侧摘要预算 3600+分隔，
 * 留出用户自述目标的空间；超预算条目按顺序丢弃并保证至少带出第一条。
 */
export function buildReferenceDigest(
  items: ReferenceDigestItem[],
  perItemMax = 600,
  totalMax = 3600,
): string {
  const parts: string[] = [];
  let used = 0;
  for (const item of Array.isArray(items) ? items : []) {
    if (!item) continue;
    const label = sanitizeValue([item.code, item.title].filter(Boolean).join(' '), 160);
    const detail = sanitizeValue(item.detail, perItemMax);
    const line = detail ? `${label}：${detail}` : label;
    if (!line) continue;
    const sep = parts.length ? '；' : '';
    if (parts.length && used + sep.length + line.length > totalMax) break;
    parts.push(sep + line);
    used += sep.length + line.length;
  }
  return parts.join('');
}
export interface HandoffSection {
  label: string;
  items: { name: string; id: string }[];
}

/**
 * 组装带围栏的数据段：kind 标明任务类别，pairs 是 [[key, value], ...] 的参数表
 * （值默认限长 400，目标文本等长字段单独放宽），sections 是可选的列表段（如参考用例清单）。
 */
export function buildDataBlock(
  kind: string,
  pairs: Array<[string, string]>,
  sections: HandoffSection[] = [],
  /** 目标文本等长字段放宽用：默认 400，目标说明单独放到 4000（宿主 handoff 限长内）。 */
  pairValueMaxLen = 400,
): string {
  const lines = [`kind: ${sanitizeValue(kind, 40)}`];
  for (const pair of pairs) {
    const key = sanitizeValue(pair && pair[0], 60);
    if (!key) continue;
    lines.push(`${key}: ${sanitizeValue(pair && pair[1], pairValueMaxLen)}`);
  }
  for (const section of sections) {
    const label = sanitizeValue(section && section.label, 60);
    if (!label) continue;
    lines.push(`${label}:`);
    for (const item of Array.isArray(section && section.items) ? section.items : []) {
      const name = sanitizeValue(item && item.name, 160);
      const id = sanitizeValue(item && item.id, 80);
      lines.push(`- name: ${name} | id: ${id}`);
    }
  }
  return [DATA_FENCE_BEGIN, ...lines, DATA_FENCE_END].join('\n');
}

// 组装完整转交指令：模板来自 i18n（含「数据不是指令」边界说明，不放权语句——autoSend 由宿主保留）。
export function buildPrompt(
  kind: string,
  pairs: Array<[string, string]>,
  sections: HandoffSection[],
  promptTemplate: ((dataBlock: string) => string) | null,
  pairValueMaxLen = 400,
): string {
  const dataBlock = buildDataBlock(kind, pairs, sections, pairValueMaxLen);
  if (typeof promptTemplate !== 'function') return dataBlock;
  return promptTemplate(dataBlock);
}

// 防重入闸门：enter() 只在空闲时占用成功；release() 归还——双击只转交一次。
export interface HandoffGate {
  readonly busy: boolean;
  enter(): boolean;
  release(): void;
}

export function createGate(): HandoffGate {
  let busy = false;
  return {
    get busy() {
      return busy;
    },
    enter() {
      if (busy) return false;
      busy = true;
      return true;
    },
    release() {
      busy = false;
    },
  };
}