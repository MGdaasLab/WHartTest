  'use strict';

  function esc(val) {
    return String(val === null || val === undefined ? '' : val)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function formatSize(bytes) {
    const n = Number(bytes || 0);
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  }

  /** 时间存的是 ISO 8601 UTC；没有时区标记的按 UTC 补上，再换成浏览器的本地时间显示。 */
  function formatTime(iso) {
    if (!iso) return '-';
    const raw = String(iso);
    const normalized = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/.test(raw) ? `${raw}Z` : raw;
    const d = new Date(normalized);
    if (Number.isNaN(d.getTime())) return raw.length >= 16 ? raw.slice(5, 16).replace('T', ' ') : raw;
    const pad = (n) => String(n).padStart(2, '0');
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function statusPillHtml(status, label) {
    // 文档评审只剩 未评审 / 审核中 / 已评审（WHTEST-1198）：历史库里的遗留状态由页面 displayDocStatus 归一为 approved 后再进来
    const cls = ['approved', 'pending', 'needs_improvement', 'unreviewed', 'reviewing', 'rejected', 'draft'].includes(status)
      ? status
      : 'pending';
    return `<span class="status-pill status-pill--${cls}">${esc(label)}</span>`;
  }

  function prioHtml(prio) {
    const p = ['P0', 'P1', 'P2'].includes(prio) ? prio : 'P1';
    return `<span class="prio prio--${p}">${esc(p)}</span>`;
  }

  function renderSafeMarkdown(rawText) {
    const src = String(rawText || '').replace(/\r\n/g, '\n').trim();
    if (!src) return '';
    const lines = src.split('\n');
    const out = [];
    let i = 0;
    const isTableSep = (ln) => /^\|\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?$/.test(ln.trim());
    const parseCells = (ln) =>
      ln
        .trim()
        .replace(/^\|/, '')
        .replace(/\|$/, '')
        .split(/(?<!\\)\|/)
        .map((c) => c.replace(/\\\|/g, '|').trim());

    while (i < lines.length) {
      const line = lines[i].trim();
      if (!line) {
        i += 1;
        continue;
      }
      // Embedded plugin-media image
      const imgM = line.match(/^!\[([^\]]*)\]\(plugin-media:\/\/([0-9a-f]{64})\)$/i);
      if (imgM) {
        const alt = imgM[1] || 'image';
        const sha = imgM[2].toLowerCase();
        out.push(
          `<figure class="md-figure"><img class="md-img" data-media-sha="${esc(sha)}" alt="${esc(alt)}" loading="lazy"><figcaption class="md-cap">${esc(alt)}</figcaption></figure>`,
        );
        i += 1;
        continue;
      }
      // ATX Heading
      const hM = line.match(/^(#{1,6})\s+(.+?)\s*#*$/);
      if (hM) {
        const lvl = Math.min(6, Math.max(1, hM[1].length));
        out.push(`<div class="md-h md-h-${lvl}">${esc(hM[2])}</div>`);
        i += 1;
        continue;
      }
      // Markdown Table
      if (line.startsWith('|') && i + 1 < lines.length && isTableSep(lines[i + 1])) {
        const header = parseCells(line);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].trim().startsWith('|')) {
          rows.push(parseCells(lines[i]));
          i += 1;
        }
        const isKvTable = header.length === 2 && rows.length >= 2 && !/^(?:序号|编号|名称|字段|名词)$/.test(header[0]) ? false : header.length === 2 && rows.length >= 2;
        if (isKvTable && header[0] === '名称') {
          const allRows = [header, ...rows];
          const trs = allRows
            .map(
              (r) =>
                `<tr><th scope="row" class="md-kv-k">${esc(r[0] || '')}</th><td>${esc(r[1] || '')}</td></tr>`,
            )
            .join('');
          out.push(`<div class="md-table-wrap"><table class="md-table md-table--kv"><tbody>${trs}</tbody></table></div>`);
        } else {
          const ths = header.map((h) => `<th>${esc(h)}</th>`).join('');
          const trs = rows
            .map((r) => `<tr>${header.map((_, ci) => `<td>${esc(r[ci] || '')}</td>`).join('')}</tr>`)
            .join('');
          out.push(
            `<div class="md-table-wrap"><table class="md-table"><thead><tr>${ths}</tr></thead><tbody>${trs}</tbody></table></div>`,
          );
        }
        continue;
      }
      // Bullet list
      if (/^(?:[-*+•▪●])\s+/.test(line)) {
        const items = [];
        while (i < lines.length) {
          const bm = lines[i].trim().match(/^(?:[-*+•▪●])\s+(.+)$/);
          if (!bm) break;
          items.push(`<li>${esc(bm[1])}</li>`);
          i += 1;
        }
        out.push(`<ul class="md-list">${items.join('')}</ul>`);
        continue;
      }
      // Plain paragraph
      const para = [];
      while (i < lines.length) {
        const cur = lines[i].trim();
        if (
          !cur ||
          /^#{1,6}\s+/.test(cur) ||
          /^!\[[^\]]*\]\(plugin-media:\/\//i.test(cur) ||
          /^(?:[-*+•▪●])\s+/.test(cur) ||
          (cur.startsWith('|') && i + 1 < lines.length && isTableSep(lines[i + 1]))
        ) {
          break;
        }
        para.push(esc(cur));
        i += 1;
      }
      if (para.length) out.push(`<p class="md-p">${para.join('<br>')}</p>`);
    }
    return `<div class="md-body">${out.join('')}</div>`;
  }

  function renderTree(state, t) {
    const activeAll = !state.filterDocId && !state.filterModuleId;
    const expanded = state.expandedDocs;
    let html = `
      <button class="tree-row ${activeAll ? 'active' : ''}" type="button" data-tree-all="1">
        <svg class="ic"><use href="#i-folder"></use></svg>
        <span class="tree-row-label">${esc(t.allReqs)}</span>
        <span class="tree-row-count">${state.stats.activeTotal}</span>
      </button>
      <div class="tree-group-label">${esc(t.docsLabel)}</div>
    `;

    if (!state.documents.length) {
      html += `<div class="muted-sm" style="padding:8px 10px">${esc(t.cardEmpty)}</div>`;
    } else {
      for (const doc of state.documents) {
        const isOpen = expanded.has(doc.id);
        const isDocActive = state.filterDocId === doc.id && !state.filterModuleId;
        const isDocReviewing = Boolean(state.runningDocReviews && state.runningDocReviews.has(doc.id));
        const reviewIconHtml = isDocReviewing
          ? `<progress class="loading-spinner loading-spinner--sm" aria-label="${esc(t.docStatusLabels.reviewing)}"></progress>`
          : '<svg class="ic"><use href="#i-check-circle"></use></svg>';
        // WHTEST-1314：树上文档行的评审入口也按状态改标（与文档列表行内按钮同口径）
        const docReviewed = doc.reviewStatus === 'approved' || doc.reviewStatus === 'pending_confirm' || doc.reviewStatus === 'rejected';
        // WHTEST-1326：该文档的 AI 拆解正在对话侧进行（从 page-runs 恢复）——拆分入口换成
        // 转圈 + 「AI 拆解中」，回来就能看到进行中，而不是没有任何展示。
        const splitEntry = state.restoredSplitRuns && state.restoredSplitRuns.get(doc.id);
        const isSplitRunning = Boolean(splitEntry);
        const splitHandoffId = Boolean(splitEntry && splitEntry.progress && splitEntry.progress.handoffId);
        const splitDocIconHtml = isSplitRunning
          ? `<progress class="loading-spinner loading-spinner--sm" aria-label="${esc(t.docSplitRunningLabel)}"></progress>`
          : '<svg class="ic"><use href="#i-sparkles"></use></svg>';
        // 页面转交的（带 handoffId）点徽标回宿主对话；对话直发的不可点，只给降级说明文案
        const splitDocControlHtml = isSplitRunning
          ? splitHandoffId
            ? `<button class="tree-icon-btn tree-icon-btn--running" type="button" data-open-split-chat="${esc(doc.id)}" title="${esc(t.splitHandoffOpenChatTitle)}" aria-label="${esc(t.splitHandoffOpenChatTitle)}">${splitDocIconHtml}</button>`
            : `<span class="tree-icon-btn tree-icon-btn--running tree-icon-btn--static" title="${esc(t.splitHandoffNotFromPage)}" aria-label="${esc(t.docSplitRunningLabel)}">${splitDocIconHtml}</span>`
          : `<button class="tree-icon-btn" type="button" data-split-doc="${esc(doc.id)}" title="${esc(t.treeActionSplit)}" aria-label="${esc(t.treeActionSplit)}">${splitDocIconHtml}</button>`;
        html += `
          <div class="tree-row ${isDocActive ? 'active' : ''}" data-tree-doc="${esc(doc.id)}" role="button" tabindex="0">
            <span class="tree-toggle ${isOpen ? 'open' : ''}" data-doc-toggle="${esc(doc.id)}">
              <svg class="ic"><use href="#i-chevron-right"></use></svg>
            </span>
            <span class="tree-row-label" title="${esc(doc.name)} (${esc(doc.currentVersion)})">${esc(doc.name)}</span>
            <span class="tree-doc-actions">
              <button class="tree-icon-btn" type="button" data-view-doc="${esc(doc.id)}" title="${esc(t.actionView)}" aria-label="${esc(t.actionView)}">
                <svg class="ic"><use href="#i-file-text"></use></svg>
              </button>
              <button class="tree-icon-btn ${isDocReviewing ? 'tree-icon-btn--running' : ''}" type="button" data-review-doc="${esc(doc.id)}" title="${esc(isDocReviewing ? t.docStatusLabels.reviewing : docReviewed ? t.actionReviewReport : t.treeActionReview)}" aria-label="${esc(isDocReviewing ? t.docStatusLabels.reviewing : docReviewed ? t.actionReviewReport : t.treeActionReview)}">
                ${reviewIconHtml}
              </button>
              ${splitDocControlHtml}
            </span>
            <span class="tree-row-count">${doc.requirementCount}</span>
          </div>
        `;
        if (isOpen && doc.modules && doc.modules.length) {
          html += '<div class="tree-children">';
          for (const mod of doc.modules) {
            const isModActive = state.filterModuleId === mod.id;
            const splitModIconHtml = '<svg class="ic"><use href="#i-sparkles"></use></svg>';
            html += `
              <div class="tree-row tree-mod-row ${isModActive ? 'active' : ''}" role="button" tabindex="0"
                data-tree-mod="${esc(mod.id)}" data-parent-doc="${esc(doc.id)}">
                <span class="tree-row-label" title="${esc(mod.name)}">${esc(mod.name)}</span>
                <span class="tree-doc-actions">
                  <button class="tree-icon-btn" type="button" data-split-mod="${esc(mod.id)}" data-parent-doc="${esc(doc.id)}" title="${esc(t.treeActionSplitMod)}" aria-label="${esc(t.treeActionSplitMod)}">
                    ${splitModIconHtml}
                  </button>
                  <!-- WHTEST-1345：模块行补齐编辑 / 删除入口（此前只有 AI 拆分，没有改名与删除能力） -->
                  <button class="tree-icon-btn" type="button" data-mod-edit="${esc(mod.id)}" data-parent-doc="${esc(doc.id)}" title="${esc(t.actionEdit)}" aria-label="${esc(t.actionEdit)}">
                    <svg class="ic"><use href="#i-edit"></use></svg>
                  </button>
                  <button class="tree-icon-btn" type="button" data-mod-del="${esc(mod.id)}" data-parent-doc="${esc(doc.id)}" title="${esc(t.actionDelete)}" aria-label="${esc(t.actionDelete)}">
                    <svg class="ic"><use href="#i-trash"></use></svg>
                  </button>
                </span>
                <span class="tree-row-count">${mod.requirementCount}</span>
              </div>
            `;
          }
          html += '</div>';
        }
      }
    }

    return html;
  }

  // ---------- 关联用例（跨插件读 test-cases：这条需求生成 / 关联了哪些用例） ----------

  // 测试用例插件只有待评审 / 已通过 / 已驳回（草稿态已移除）
  const CASE_STATUSES = ['pending', 'approved', 'rejected'];

  // 提供方未装 / 停用 / 项目未授权 → unavailable：整列与详情卡片都不显示（没有可看、可做的）
  function linkedCasesVisible(state) {
    return Boolean(state && state.linkedCases && state.linkedCases.status !== 'unavailable');
  }

  // 服务端响应在边界处归一化：字段定型、枚举校验
  function normalizeLinkedCase(raw) {
    const o = raw && typeof raw === 'object' ? raw : {};
    return {
      id: String(o.id || ''),
      code: String(o.code || ''),
      title: String(o.title || ''),
      module: String(o.module || ''),
      priority: ['P0', 'P1', 'P2'].includes(o.priority) ? o.priority : 'P1',
      status: CASE_STATUSES.includes(o.status) ? o.status : 'pending',
      stepsCount: Math.max(0, Number(o.stepsCount) || 0),
      versionId: String(o.versionId || ''),
      updatedAt: String(o.updatedAt || ''),
    };
  }

  // 每个传入的需求 ID 都要有一项（Map），服务端漏掉的按 0 条处理；total 不会小于已返回的条数
  function normalizeLinkedCasesResponse(res, ids) {
    const by = res && res.byRequirement && typeof res.byRequirement === 'object' ? res.byRequirement : {};
    const out = new Map();
    for (const id of ids) {
      const entry = by[id];
      const cases = Array.isArray(entry && entry.cases) ? entry.cases : [];
      out.set(id, {
        total: Math.max(cases.length, Number((entry && entry.total) || 0) || 0),
        cases: cases.map(normalizeLinkedCase),
      });
    }
    return out;
  }

  function versionNameOf(state) {
    const versions = Array.isArray(state && state.projectVersions) ? state.projectVersions : [];
    return (id) => {
      const hit = versions.find((v) => v && v.id === id);
      return hit && hit.name ? String(hit.name) : '';
    };
  }

  // 当前表格真正显示的列数：仅「关联用例」可能整列隐藏不计，「项目版本」恒显（列骨架契约，测试按它核对）
  function reqTableColumnCount(state) {
    let n = 10; // 勾选、编号、标题、模块、优先级、负责人、更新时间、文档版本、项目版本、操作
    if (linkedCasesVisible(state)) n += 1;
    return n;
  }

  function renderLinkedCasesCell(state, t, req) {
    if (!linkedCasesVisible(state)) return '';
    const lc = state.linkedCases;
    const entry = lc.byReq.get(req.id);
    if (!entry) {
      if (lc.status === 'error') {
        return `<td class="col-cases"><span class="req-cases-none" title="${esc(t.linkedCasesLoadFailed)}">—</span></td>`;
      }
      // 加载中：占位与用例数胶囊同尺寸，数字到达时不跳版
      return `<td class="col-cases"><span class="req-cases-skeleton" role="img" aria-label="${esc(t.linkedCasesLoading)}"></span></td>`;
    }
    const total = Number(entry.total) || 0;
    if (total <= 0) {
      return `<td class="col-cases"><span class="req-cases-none" title="${esc(t.linkedCasesNone)}">—</span></td>`;
    }
    // 有用例就是「跳转」入口：不在行内展开明细（明细去测试用例插件按这条需求筛过看），点了经 host.navigate 过去
    return (
      `<td class="col-cases"><button type="button" class="tag tag-btn req-cases-pill"` +
      ` data-row-cases="${esc(req.id)}"` +
      ` title="${esc(t.linkedCasesJump)}">${esc(t.linkedCasesCount(total))}</button></td>`
    );
  }

  function renderLinkedCaseItem(t, c, showVersion, versionName) {
    const meta = [
      c.module ? `<span class="req-case-module">${esc(c.module)}</span>` : '',
      prioHtml(c.priority),
      `<span>${esc(t.linkedCaseSteps(c.stepsCount))}</span>`,
    ].filter(Boolean);
    const metaHtml = meta.join('<span class="req-case-sep" aria-hidden="true">·</span>');
    const version = showVersion && c.versionId ? versionName(c.versionId) || c.versionId : '';
    const label = (t.caseStatusLabels || {})[c.status] || c.status;
    // 用例名是入口：点了经 host.navigate 跳到测试用例插件、打开这条用例（没有 id 的条目不装作可点）
    const title = c.id
      ? `<button type="button" class="req-case-title req-case-open" data-case-open="${esc(c.id)}" title="${esc(t.linkedCaseOpen)}">${esc(c.title || '-')}</button>`
      : `<span class="req-case-title">${esc(c.title || '-')}</span>`;
    return (
      '<li class="req-case-item">' +
      `<span class="req-case-code mono">${esc(c.code || '-')}</span>` +
      title +
      `<span class="req-case-meta">${metaHtml}</span>` +
      statusPillHtml(c.status, label) +
      (version ? `<span class="tag mono req-case-version">${esc(version)}</span>` : '') +
      '</li>'
    );
  }

  function renderLinkedCaseList(t, entry, showVersion, versionName) {
    const cases = Array.isArray(entry && entry.cases) ? entry.cases : [];
    const total = Math.max(cases.length, Number((entry && entry.total) || 0) || 0);
    const items = cases.map((c) => renderLinkedCaseItem(t, c, showVersion, versionName)).join('');
    const note =
      total > cases.length
        ? `<div class="muted-sm req-cases-note">${esc(t.linkedCasesTruncated(cases.length, total))}</div>`
        : '';
    return `<ul class="req-cases-list">${items}</ul>${note}`;
  }

  // 需求详情概览里的「关联用例」卡片：列表、空态提示与「生成用例」入口
  function renderDetailLinkedCases(req, t, state) {
    if (!linkedCasesVisible(state)) return '';
    const lc = state.linkedCases;
    const entry = lc.byReq.get(req.id) || null;
    let body;
    if (!entry) {
      body =
        lc.status === 'error'
          ? `<p class="muted-sm" role="alert">${esc(t.linkedCasesLoadFailed)}</p>`
          : `<p class="muted-sm" role="status">${esc(t.linkedCasesLoading)}…</p>`;
    } else if (!(Number(entry.total) > 0)) {
      body = `<p class="muted-sm">${esc(t.linkedCasesEmptyHint(req.code))}</p>`;
    } else {
      const showVersion = !(state.versionScope === 'current' && state.currentVersionId);
      body = renderLinkedCaseList(t, entry, showVersion, versionNameOf(state));
    }
    const count = entry ? Number(entry.total) || 0 : 0;
    const genBtn = req.archived
      ? ''
      : `<button class="btn" type="button" id="btnDetailGenCases" data-casegen-trigger><svg class="ic"><use href="#i-sparkles"></use></svg>${esc(t.batchGenerateCases)}</button>`;
    return `
      <div class="card-box mt-12 req-detail-cases">
        <h3 class="card-box-title">
          <span class="req-detail-cases-title">${esc(t.linkedCasesTitle)}${entry ? `<span class="tab-count">${count}</span>` : ''}</span>
          ${genBtn}
        </h3>
        ${body}
      </div>
    `;
  }

  function renderReqTableRows(state, t) {
    const items = state.requirements;
    if (!items.length) return '';
    const showCases = linkedCasesVisible(state);
    return items
      .map((req) => {
        const checked = state.selectedIds.has(req.id) ? 'checked' : '';
        const changeChip =
          req.changeTag && t.changeTags[req.changeTag]
            ? `<span class="tag ${req.changeTag === 'new' ? 'tag--accent' : req.changeTag === 'deleted' ? 'tag--deleted' : 'tag--warning'}">${esc(t.changeTags[req.changeTag])}</span>`
            : '';
        const originChip = req.originReqCode
          ? `<span class="tag mono req-origin-tag">${esc(t.splitOriginBadge(req.originReqCode))}</span>`
          : '';
        const docVerChip = req.documentVersion
          ? `<span class="tag mono">${esc(req.documentVersion)}</span>`
          : '<span class="muted-sm">-</span>';
        const verChip = req.projectVersionName
          ? `<span class="tag mono">${esc(req.projectVersionName)}</span>`
          : '<span class="muted-sm">-</span>';
        const prioCell = req.archived
          ? prioHtml(req.priority)
          : `<button class="inline-trigger" type="button" data-inline-prio="${esc(req.id)}" data-current="${esc(req.priority)}" title="${esc(t.inlinePrioTitle)}" aria-haspopup="menu">${prioHtml(req.priority)}</button>`;
        const casesCell = showCases ? renderLinkedCasesCell(state, t, req) : '';

        return `
          <tr data-row-id="${esc(req.id)}">
            <td class="col-check"><input type="checkbox" class="row-check" data-check-id="${esc(req.id)}" ${checked} aria-label="${esc(req.code)}"></td>
            <td class="col-code">${esc(req.code)}</td>
            <td class="col-title">
              <div class="req-title-cell">
                <span class="req-title-text" title="${esc(req.title)}">${esc(req.title)}</span>
                ${changeChip}${originChip}
              </div>
            </td>
            <td class="col-mod" title="${esc(req.moduleName || '-')}">${esc(req.moduleName || '-')}</td>
            <td class="col-prio">${prioCell}</td>
            ${casesCell}
            <td class="col-owner">${esc(req.owner || '-')}</td>
            <td class="col-updated">${esc(formatTime(req.updatedAt))}</td>
            <td class="col-req-docver">${docVerChip}</td>
            <td class="col-ver">${verChip}</td>
            <td class="col-actions">
              <div class="row-actions">
                <button class="btn btn-xs btn-ghost" type="button" data-row-edit="${esc(req.id)}">${esc(t.actionEdit)}</button>
                <button class="btn btn-xs btn-danger-ghost" type="button" data-row-delete="${esc(req.id)}">${esc(t.actionDelete)}</button>
              </div>
            </td>
          </tr>
        `;
      })
      .join('');
  }

  function renderEmptyState(state, t) {
    const hasNarrowFilter = Boolean(
      state.filterKeyword ||
        state.filterPriority ||
        state.filterDocVersionId ||
        state.filterChangeTag,
    );
    // When docs exist and no narrow/status filter is active, guide user directly into AI requirement split
    if (state.documents.length > 0 && !hasNarrowFilter) {
      let modName = '';
      if (state.filterModuleId) {
        for (const d of state.documents) {
          const hit = (d.modules || []).find((m) => m.id === state.filterModuleId);
          if (hit) {
            modName = hit.name;
            break;
          }
        }
      }
      const title = modName ? t.emptyNeedSplitModTitle(modName) : t.emptyNeedSplitTitle;
      return `
        <span class="empty-ic"><svg class="ic"><use href="#i-sparkles"></use></svg></span>
        <div class="empty-title">${esc(title)}</div>
        <div class="empty-desc">${esc(t.emptyNeedSplitDesc)}</div>
        <div class="row gap-8 mt-12">
          <button class="btn btn-primary" type="button" id="btnEmptyAiSplit"><svg class="ic"><use href="#i-sparkles"></use></svg>${esc(t.aiSplit)}</button>
          <button class="btn" type="button" id="btnEmptyStartReview"><svg class="ic"><use href="#i-check-circle"></use></svg>${esc(t.docReview)}</button>
          <button class="btn" type="button" id="btnEmptyNewReq">${esc(t.newReq)}</button>
        </div>
      `;
    }
    const hasFilter = Boolean(
      hasNarrowFilter ||
        state.filterDocId ||
        state.filterModuleId ||
        (state.versionScope === 'current' && state.currentVersionId),
    );
    if (hasFilter && (state.stats.activeTotal > 0 || state.documents.length > 0 || state.versionScope === 'current')) {
      return `
        <span class="empty-ic"><svg class="ic"><use href="#i-search"></use></svg></span>
        <div class="empty-title">${esc(t.emptyFilteredTitle)}</div>
        <div class="empty-desc">${esc(t.emptyFilteredDesc)}</div>
        <div class="row gap-8 mt-12">
          <button class="btn" type="button" id="btnEmptyReset">${esc(t.clearFilters)}</button>
          <button class="btn btn-primary" type="button" id="btnEmptyImport">${esc(t.importDoc)}</button>
        </div>
      `;
    }
    return `
      <span class="empty-ic"><svg class="ic"><use href="#i-file-text"></use></svg></span>
      <div class="empty-title">${esc(t.emptyTitle)}</div>
      <div class="empty-desc">${esc(t.emptyDesc)}</div>
      <div class="row gap-8 mt-12">
        <button class="btn btn-primary" type="button" id="btnEmptyImport">${esc(t.importDoc)}</button>
        <button class="btn" type="button" id="btnEmptyNewReq">${esc(t.newReq)}</button>
      </div>
    `;
  }

  function renderPager(state, t) {
    const total = state.total;
    const pages = Math.max(1, Math.ceil(total / state.pageSize));
    const page = Math.min(state.page, pages);
    const start = total === 0 ? 0 : (page - 1) * state.pageSize + 1;
    const end = Math.min(total, page * state.pageSize);
    const info = total === 0 ? '' : t.pagerSummary(start, end, total, page, pages);

    let btns = `<button class="page-btn" type="button" data-page="${page - 1}" ${page <= 1 ? 'disabled' : ''}>‹</button>`;
    const shown = new Set([1, pages, page - 1, page, page + 1].filter((p) => p >= 1 && p <= pages));
    const ordered = Array.from(shown).sort((a, b) => a - b);
    let prev = 0;
    for (const p of ordered) {
      if (prev && p - prev > 1) btns += '<span class="muted-sm">…</span>';
      btns += `<button class="page-btn ${p === page ? 'active' : ''}" type="button" data-page="${p}">${p}</button>`;
      prev = p;
    }
    btns += `<button class="page-btn" type="button" data-page="${page + 1}" ${page >= pages ? 'disabled' : ''}>›</button>`;
    return { info, btns };
  }

  // state 可选：传入时概览页签多一张「关联用例」卡片与第 4 个 KPI（跨插件读 test-cases，跟随顶栏版本范围）
  function renderDetailView(req, t, navInfo, state) {
    const showCases = linkedCasesVisible(state);
    const casesEntry = showCases ? state.linkedCases.byReq.get(req.id) || null : null;
    const casesTotal = casesEntry ? Number(casesEntry.total) || 0 : null;
    const navHtml =
      navInfo && navInfo.total > 1
        ? `<div class="detail-nav" title="${esc(t.detailShortcutHint)}">
            <span class="detail-nav-pos mono">${esc(t.detailPos(navInfo.index + 1, navInfo.total))}</span>
            <div class="detail-nav-group" role="group" aria-label="${esc(t.detailShortcutHint)}">
              <button class="detail-nav-btn" type="button" id="btnDetailPrev" ${navInfo.index <= 0 ? 'disabled' : ''}>
                <svg class="ic" aria-hidden="true"><use href="#i-chevron-left"></use></svg>
                <span>${esc(t.prevReq)}</span>
              </button>
              <button class="detail-nav-btn" type="button" id="btnDetailNext" ${navInfo.index >= navInfo.total - 1 ? 'disabled' : ''}>
                <span>${esc(t.nextReq)}</span>
                <svg class="ic" aria-hidden="true"><use href="#i-chevron-right"></use></svg>
              </button>
            </div>
          </div>`
        : '';
    const crumb = `
      <div class="detail-crumb-left">
        <button type="button" id="btnBackToList"><svg class="ic"><use href="#i-arrow-left"></use></svg>${esc(t.backToList)}</button>
        <span>/</span>
        <span>${esc(req.documentName || '-')}</span>
        <span>/</span>
        <span>${esc(req.moduleName || '-')}</span>
        <span>/</span>
        <span class="mono">${esc(req.code)}</span>
      </div>
      ${navHtml}
    `;

    const changeChip =
      req.changeTag && t.changeTags[req.changeTag]
        ? `<span class="tag ${req.changeTag === 'new' ? 'tag--accent' : req.changeTag === 'deleted' ? 'tag--deleted' : 'tag--warning'}">${esc(t.changeTags[req.changeTag])}</span>`
        : '';
    const originChip = req.originReqCode
      ? `<span class="tag mono req-origin-tag">${esc(t.splitOriginBadge(req.originReqCode))}</span>`
      : '';

    const hero = `
      <div class="detail-hero-top">
        <div>
          <div class="row gap-8">
            <span class="tag mono">${esc(req.code)}</span>
            ${prioHtml(req.priority)}
            ${req.archived ? statusPillHtml('unreviewed', t.statusLabels.archived) : ''}
            ${changeChip}${originChip}
          </div>
          <h1 class="detail-title">${esc(req.title)}</h1>
          <div class="detail-meta">
            <span class="detail-meta-item"><svg class="ic"><use href="#i-file-text"></use></svg>${esc(req.documentName || '-')} ${req.documentVersion ? `<em class="mono">${esc(req.documentVersion)}</em>` : ''}</span>
            <span class="detail-meta-item"><svg class="ic"><use href="#i-layers"></use></svg>${esc(req.moduleName || '-')}</span>
            <span class="detail-meta-item"><svg class="ic"><use href="#i-git-branch"></use></svg>${esc(req.projectVersionName || t.unassignedVersion)}</span>
            <span class="detail-meta-item"><svg class="ic"><use href="#i-clock"></use></svg>${esc(formatTime(req.updatedAt))}</span>
          </div>
        </div>
        <div class="row gap-8">
          <button class="btn" type="button" id="btnDetailEdit"><svg class="ic"><use href="#i-edit"></use></svg>${esc(t.editReq)}</button>
          <button class="btn btn-danger-ghost" type="button" id="btnDetailDelete">${esc(t.actionDelete)}</button>
        </div>
      </div>
      <div class="detail-kpis${showCases ? '' : ' detail-kpis--3'}">
        <div class="kpi-box"><div class="kpi-label">${esc(t.acceptanceTitle)}</div><div class="kpi-val">${(req.acceptanceCriteria || []).length}</div></div>
        <div class="kpi-box"><div class="kpi-label">${esc(t.colPriority)}</div><div class="kpi-val" style="font-size:15px">${prioHtml(req.priority)}</div></div>
        <div class="kpi-box"><div class="kpi-label">${esc(t.tabHistory)}</div><div class="kpi-val">${(req.history || []).length}</div></div>
        ${showCases ? `<div class="kpi-box"><div class="kpi-label">${esc(t.linkedCasesTitle)}</div><div class="kpi-val">${casesTotal === null ? '…' : casesTotal}</div></div>` : ''}
      </div>
    `;

    // Overview panel: full-width rich description (tables + prototype screenshots) + AC card
    const acHtml = (req.acceptanceCriteria || []).length
      ? `<ol class="ac-list">${req.acceptanceCriteria.map((a) => `<li>${esc(a)}</li>`).join('')}</ol>`
      : `<p class="muted-sm">${esc(t.noAcceptance)}</p>`;
    const descHtml = req.description
      ? renderSafeMarkdown(req.description)
      : `<p class="muted-sm">${esc(t.noDescription)}</p>`;
    const linkedHtml = state ? renderDetailLinkedCases(req, t, state) : '';
    const overviewHtml = `
      <div class="card-box">
        <h3 class="card-box-title">${esc(t.reqDescription)}</h3>
        ${descHtml}
      </div>
      <div class="card-box mt-12">
        <h3 class="card-box-title">${esc(t.acceptanceTitle)}</h3>
        ${acHtml}
      </div>
      ${linkedHtml}
    `;

    // History panel
    const historyHtml = (req.history || []).length
      ? `<div class="timeline">${req.history
          .map(
            (h) => `
            <div class="timeline-item">
              <div><strong>${esc(h.summary)}</strong><div class="muted-sm">${esc(h.actor)} · ${esc(h.action)}</div></div>
              <span class="muted-sm">${esc(formatTime(h.createdAt))}</span>
            </div>`,
          )
          .join('')}</div>`
      : `<div class="muted-sm">-</div>`;

    // Attributes panel
    const tagsHtml = (req.tags || []).length
      ? req.tags.map((tg) => `<span class="tag">${esc(tg)}</span>`).join(' ')
      : '<span class="muted-sm">-</span>';
    const attrsHtml = `
      <div class="attr-grid">
        <div class="attr-item"><label>${esc(t.colCode)}</label><div class="mono">${esc(req.code)}</div></div>
        <div class="attr-item"><label>${esc(t.linkedDoc)}</label><div>${esc(req.documentName || '-')} ${esc(req.documentVersion || '')}</div></div>
        <div class="attr-item"><label>${esc(t.colModule)}</label><div>${esc(req.moduleName || '-')}</div></div>
        <div class="attr-item"><label>${esc(t.projectVersion)}</label><div>${esc(req.projectVersionName || t.unassignedVersion)}</div></div>
        <div class="attr-item"><label>${esc(t.colPriority)}</label><div>${prioHtml(req.priority)}</div></div>
        <div class="attr-item"><label>${esc(t.colOwner)}</label><div>${esc(req.owner || '-')}</div></div>
        <div class="attr-item"><label>${esc(t.lblSource)}</label><div>${esc(req.sourceRef || '-')}</div></div>
        <div class="attr-item"><label>${esc(t.tagsLabel)}</label><div class="row gap-4">${tagsHtml}</div></div>
        <div class="attr-item"><label>${esc(t.lblCreated)}</label><div>${esc(formatTime(req.createdAt))}</div></div>
        <div class="attr-item"><label>${esc(t.colUpdated)}</label><div>${esc(formatTime(req.updatedAt))}</div></div>
      </div>
    `;

    return { crumb, hero, overviewHtml, historyHtml, attrsHtml };
  }

  function renderDiffHtml(diff, layout, options = {}) {
    if (!diff) return '';
    const changesOnly = Boolean(options && options.changesOnly);
    const copy = (options && options.t) || null;
    const isUnified = layout === 'unified';
    const sourceRows = isUnified ? diff.unified || [] : diff.sideBySide || [];
    const colSpan = isUnified ? 3 : 4;

    const renderRow = (r, rowIdx) => {
      if (isUnified) {
        const cls = r.kind === 'insert' ? 'diff-insert' : r.kind === 'delete' ? 'diff-delete' : '';
        const sign = r.kind === 'insert' ? '+' : r.kind === 'delete' ? '-' : ' ';
        return `<tr class="${cls}" data-diff-row="${rowIdx}"><td class="diff-ln">${r.oldLineNo ?? ''}</td><td class="diff-ln">${r.newLineNo ?? ''}</td><td>${sign} ${esc(r.text)}</td></tr>`;
      }
      const lCls = r.kind === 'delete' ? 'diff-delete' : r.kind === 'replace' ? 'diff-replace-old' : '';
      const rCls = r.kind === 'insert' ? 'diff-insert' : r.kind === 'replace' ? 'diff-replace-new' : '';
      return `<tr data-diff-row="${rowIdx}">
          <td class="diff-ln">${r.leftLineNo ?? ''}</td>
          <td class="${lCls}">${esc(r.leftText)}</td>
          <td class="diff-ln">${r.rightLineNo ?? ''}</td>
          <td class="${rCls}">${esc(r.rightText)}</td>
        </tr>`;
    };

    const htmlParts = [];
    let skipped = 0;
    let changedCount = 0;

    sourceRows.forEach((r, rowIdx) => {
      if (changesOnly && r.kind === 'equal') {
        skipped += 1;
        return;
      }
      if (changesOnly && skipped > 0 && changedCount > 0) {
        const label =
          copy && typeof copy.diffOmittedLines === 'function'
            ? copy.diffOmittedLines(skipped)
            : `··· ${skipped} unchanged ···`;
        htmlParts.push(`<tr class="diff-gap-row"><td colspan="${colSpan}">${esc(label)}</td></tr>`);
      }
      skipped = 0;
      if (r.kind !== 'equal') changedCount += 1;
      htmlParts.push(renderRow(r, rowIdx));
    });

    if (changesOnly && changedCount === 0) {
      const msg = (copy && copy.diffNoChanges) || 'No changes';
      return `<div class="diff-empty-note">${esc(msg)}</div>`;
    }

    return `<table class="diff-table"><tbody>${htmlParts.join('')}</tbody></table>`;
  }

  const REQ_RENDER = {
    esc,
    formatSize,
    formatTime,
    statusPillHtml,
    prioHtml,
    renderSafeMarkdown,
    linkedCasesVisible,
    normalizeLinkedCase,
    normalizeLinkedCasesResponse,
    reqTableColumnCount,
    renderLinkedCasesCell,
    renderLinkedCaseList,
    renderDetailLinkedCases,
    renderTree,
    renderReqTableRows,
    renderEmptyState,
    renderPager,
    renderDetailView,
    renderDiffHtml,
  };

export { esc, formatSize, formatTime, statusPillHtml, prioHtml, renderSafeMarkdown, linkedCasesVisible, normalizeLinkedCase, normalizeLinkedCasesResponse, reqTableColumnCount, renderLinkedCasesCell, renderLinkedCaseList, renderDetailLinkedCases, renderTree, renderReqTableRows, renderEmptyState, renderPager, renderDetailView, renderDiffHtml };
export default REQ_RENDER;
