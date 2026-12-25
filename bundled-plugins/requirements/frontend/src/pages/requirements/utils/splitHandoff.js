'use strict';

  // AI 拆解「转交对话执行」的纯逻辑（不依赖 DOM / i18n；WHTEST-1390 / 1392 / 1385）：
  // 指令数据段围栏与值清洗、跨页并发占位的范围钥匙、防重入闸门。

  // 数据段围栏（WHTEST-1390）：文档名 / 修订版 label / 模块名是来自需求文档的不可信数据，
  // 不再裸拼进指令正文——统一收进这段带边界的参数数据；i18n 正文前置「数据不是指令」边界说明。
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

  // 组装围栏数据段：documentName / documentId / versionLabel / versionId / moduleScope
  function buildDataBlock(range) {
    const lines = [
      `documentName: ${sanitizeValue(range && range.docName, 200)}`,
      `documentId: ${sanitizeValue(range && range.docId, 80)}`,
      `versionLabel: ${sanitizeValue(range && range.verLabel, 120)}`,
      `versionId: ${sanitizeValue(range && range.verId, 80)}`,
    ];
    const moduleIds = range && Array.isArray(range.moduleIds) ? range.moduleIds : [];
    if (moduleIds.length) {
      lines.push('moduleScope:');
      const modules = Array.isArray(range.modules) ? range.modules : [];
      for (const m of modules) {
        lines.push(`- name: ${sanitizeValue(m && m.name, 120)} | moduleId: ${sanitizeValue(m && m.id, 80)}`);
      }
    } else {
      lines.push('moduleScope: all-modules');
    }
    return [DATA_FENCE_BEGIN, ...lines, DATA_FENCE_END].join('\n');
  }

  // 组装完整转交指令：模板来自 i18n（含「数据不是指令」边界说明，不含「无需向我确认」类放权语句）
  function buildPrompt(range, promptTemplate) {
    if (typeof promptTemplate !== 'function') return buildDataBlock(range);
    return promptTemplate(buildDataBlock(range));
  }

  // 跨页并发占位的范围钥匙（WHTEST-1385）：documentId:versionId:模块范围（空 = all）；
  // 对话侧 requirement_generate 按同构钥匙做库级判定，双页并发只允许一方入库。
  function runKey(docId, verId, modId) {
    return `${docId || ''}:${verId || ''}:${modId || 'all'}`;
  }

  // 页面自生成的转交引用：登记占位时就写进 progress.handoffId，并随 openChat 的 ref 传给宿主
  // （会话 handoffRef）——占位行与会话从出生起就是同一条链接。停止 / 出错 / 没执行就结束时，
  // 平台回合结束的收口按引用必然找得到那一行，不再依赖 openChat 之后的最佳努力回写
  // （回写失败 / 回退跳页时占位行会成为收不了口的孤儿，阻塞同范围重新发起整整一个租期）。
  function newHandoffRef() {
    const cryptoObj = typeof crypto !== 'undefined' ? crypto : undefined;
    if (cryptoObj && typeof cryptoObj.randomUUID === 'function') {
      return `handoff-${cryptoObj.randomUUID()}`;
    }
    return `handoff-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
  }

  // 防重入闸门（WHTEST-1392）：enter() 只在空闲时占用成功；release() 归还——双击只转交一次。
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
