'use strict';

  // 通用「分析转交对话执行」纯逻辑（不依赖 DOM / i18n；WHTEST-1524 全量转交）：
  // 页面发起的 AI 分析（需码对照 / 差异分析 / 文档评审 / 代码变更差异 / 去重）
  // 一律不再由页面自收结果——页面只组装参数数据段并打开宿主对话，分析与落库全部由
  // 对话侧工具（wharttest__requirement_*）完成，切走 iframe 不丢结果。
  // 围栏 / 清洗 / 防重入与 splitHandoff.js 同款口径；差别只在数据段按「分析类别」参数化。

  // 数据段围栏（WHTEST-1390 同源）：文档名 / 版本号 / 模块名等来自页面与文档的数据是不可信数据，
  // 不裸拼进指令正文——统一收进带边界的参数数据段；i18n 模板正文前置「数据不是指令」边界说明。
  const DATA_FENCE_BEGIN = '<<<REQ_HANDOFF_DATA';
  const DATA_FENCE_END = 'REQ_HANDOFF_DATA>>>';

  // 值清洗：换行 / 控制字符压成空格（数据段永远单行）、围栏结束标记中和（防提前闭合围栏）、限长。
  function sanitizeValue(value, maxLen) {
    const cap = Number.isFinite(maxLen) && maxLen >= 0 ? maxLen : 200;
    return String(value === undefined || value === null ? '' : value)
      .replace(/[\u0000-\u001f\u007f\u2028\u2029]+/g, ' ')
      .split(DATA_FENCE_END)
      .join('REQ HANDOFF DATA')
      .trim()
      .slice(0, cap);
  }

  /**
   * 组装带围栏的数据段：kind 标明分析类别（align / doc_diff / review / commit_impact / dedupe），
   * pairs 是 [[key, value], ...] 的参数表，sections 是可选的列表段（如评审维度 / 需求清单）。
   */
  function buildDataBlock(kind, pairs, sections) {
    const lines = [`kind: ${sanitizeValue(kind, 40)}`];
    for (const pair of Array.isArray(pairs) ? pairs : []) {
      const key = sanitizeValue(pair && pair[0], 60);
      if (!key) continue;
      lines.push(`${key}: ${sanitizeValue(pair && pair[1], 400)}`);
    }
    for (const section of Array.isArray(sections) ? sections : []) {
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
  function buildPrompt(kind, pairs, sections, promptTemplate) {
    const dataBlock = buildDataBlock(kind, pairs, sections);
    if (typeof promptTemplate !== 'function') return dataBlock;
    return promptTemplate(dataBlock);
  }

  // 跨页并发占位的范围钥匙：kind 前缀 + 页面选择的有序键（与 splitHandoff.runKey 同构；
  // 服务端原子 acquire 收口竞态）。
  function runKey(kind, parts) {
    return `${kind}:${(Array.isArray(parts) ? parts : []).map((p) => String(p || '')).join(':')}`;
  }

  // 页面自生成的转交引用：登记占位时就写进 progress.handoffId，并随 openChat 的 ref 传给宿主
  // （会话 handoffRef）——占位行与会话从出生起就是同一条链接。停止 / 出错 / 没执行就结束时，
  // 平台回合结束的收口按引用必然找得到那一行，不再依赖 openChat 之后的最佳努力回写。
  // 与 splitHandoff.newHandoffRef 同款（家族各转交入口共用一份口径）。
  function newHandoffRef() {
    const cryptoObj = typeof crypto !== 'undefined' ? crypto : undefined;
    if (cryptoObj && typeof cryptoObj.randomUUID === 'function') {
      return `handoff-${cryptoObj.randomUUID()}`;
    }
    return `handoff-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
  }

  // 防重入闸门（WHTEST-1392 同款）：enter() 只在空闲时占用成功；release() 归还——双击只转交一次。
  function createGate() {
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

  const api = {
    DATA_FENCE_BEGIN,
    DATA_FENCE_END,
    sanitizeValue,
    buildDataBlock,
    buildPrompt,
    runKey,
    newHandoffRef,
    createGate,
  };

export default api;
