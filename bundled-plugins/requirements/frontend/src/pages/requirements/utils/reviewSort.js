// 评审报告问题清单排序（WHTEST-1440）的纯逻辑：严重度优先于文档拆分后的模块顺序，
// 两者都相同（或定位不到模块）时保持原有次序。与 dedupeView / pageRuns 一样零依赖，
// app.js 经 boot.ts 挂到 window.REQ_REVIEW_SORT，Node 回归测试直接加载本文件运行真实实现。

const SEVERITY_RANK = { high: 3, medium: 2, low: 1 };

/** 归一化用于匹配的文本：去空白、去括注、大小写折叠。 */
function normalizeText(value) {
  return String(value == null ? '' : value)
    .replace(/\s+/g, '')
    .replace(/（[^）]*）/g, '')
    .replace(/\([^)]*\)/g, '')
    .toLowerCase();
}

/** 模块名的章节号前缀（如 "4.4 消息通知模块" → "4.4"），没有数字前缀时返回空串。 */
function chapterPrefix(value) {
  const match = /^\s*((?:\d+)(?:\.\d+)*)/.exec(String(value == null ? '' : value).trim());
  return match ? match[1] : '';
}

/** 转义正则元字符（章节号会拿去拼子串匹配）。 */
function escapeRegExp(value) {
  return String(value).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

/**
 * 一条问题落到的模块次序：依次尝试模块名全文、去编号模块名、章节号前缀（4.4.1 归入 4.4），
 * 取命中的最小序号；定位不到任何模块时返回 Infinity（同严重度内排到最后，保持原次序）。
 */
function moduleOrderOf(location, moduleNames) {
  const raw = String(location == null ? '' : location);
  const loc = normalizeText(raw);
  if (!loc) return Number.POSITIVE_INFINITY;
  let best = Number.POSITIVE_INFINITY;
  (moduleNames || []).forEach((name, idx) => {
    if (idx >= best) return;
    const normalized = normalizeText(name);
    const stripped = normalized.replace(/^\d+(?:\.\d+)*/, '');
    const prefix = chapterPrefix(name);
    let hit = false;
    if (normalized && loc.includes(normalized)) hit = true;
    else if (stripped && loc.includes(stripped)) hit = true;
    else if (prefix) {
      const re = new RegExp('(?:^|[^\\d.])' + escapeRegExp(prefix) + '(?=\\.|[^\\d.]|$)');
      hit = re.test(raw);
    }
    if (hit) best = idx;
  });
  return best;
}

/**
 * 排序评审问题：severity 降序（严重度 > 模块顺序）→ 模块次序升序 → 原有次序。
 * 不改传入数组，返回新数组；moduleNames 传文档拆分后的模块名（按树 / 详情的展示顺序）。
 */
function sortReviewIssues(issues, moduleNames) {
  const list = Array.isArray(issues) ? issues : [];
  return list
    .map((issue, index) => ({ issue, index }))
    .sort((a, b) => {
      const sevA = SEVERITY_RANK[a.issue && a.issue.severity] || 0;
      const sevB = SEVERITY_RANK[b.issue && b.issue.severity] || 0;
      if (sevA !== sevB) return sevB - sevA;
      const modA = moduleOrderOf(a.issue && a.issue.location, moduleNames);
      const modB = moduleOrderOf(b.issue && b.issue.location, moduleNames);
      if (modA !== modB) return modA - modB;
      return a.index - b.index;
    })
    .map((entry) => entry.issue);
}

export default { SEVERITY_RANK, sortReviewIssues, moduleOrderOf };
