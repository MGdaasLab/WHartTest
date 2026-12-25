'use strict';

  // 末位去重展示视图的纯逻辑（WHTEST-1394）：主条目保留、来源条目隐藏；
  // 严重度取组内最高、位置与维度取并集。派生口径与 worker 侧 ai_prompts.apply_doc_dedupe_view
  // 完全一致（按编号合成，不经手落库内容）；历史 run 没有去重结果（review.dedupe 为空）时按

  const SEV_RANK = { high: 0, medium: 1, low: 2 };

  function buildDedupeIssueView(data) {
    const raw = (data && data.issues) || [];
    const dedupe = data && data.review ? data.review.dedupe : null;
    if (!dedupe || !Array.isArray(dedupe.groups) || !dedupe.groups.length) {
      return { issues: raw, mergedTotal: 0 };
    }
    const byCode = new Map();
    for (const iss of raw) {
      const code = String((iss && iss.code) || '').trim();
      if (code) byCode.set(code, iss);
    }
    if (!byCode.size) return { issues: raw, mergedTotal: 0 };
    const mainSet = new Set();
    for (const g of dedupe.groups) {
      const main = String((g && g.main) || '').trim();
      if (main && byCode.has(main)) mainSet.add(main);
    }
    const built = new Map();
    const consumed = new Set();
    for (const g of dedupe.groups) {
      if (!g || typeof g !== 'object') continue;
      const main = String(g.main || '').trim();
      if (!main || !byCode.has(main) || built.has(main)) continue;
      const sources = Array.isArray(g.sources) ? g.sources : [];
      const eff = [];
      for (const s of sources) {
        const sc = String(s || '').trim();
        if (sc && byCode.has(sc) && sc !== main && !mainSet.has(sc) && !eff.includes(sc)) eff.push(sc);
      }
      if (!eff.length) continue;
      const pool = [byCode.get(main), ...eff.map((c) => byCode.get(c))];
      // 初始 best 取主条目自身的 rank（不是固定 medium）：全 low 组保持 low（WHTEST-1394），
      // 与 worker 侧 min(rank) 口径一致；更严格的来源条目仍然抬升组严重度。
      const mainSev = String(byCode.get(main).severity || 'medium').trim();
      let severity = SEV_RANK[mainSev] === undefined ? 'medium' : mainSev;
      let best = SEV_RANK[severity];
      for (const p of pool) {
        const sv = String(p.severity || 'medium').trim();
        const rank = SEV_RANK[sv] === undefined ? 1 : SEV_RANK[sv];
        if (rank < best) {
          best = rank;
          severity = sv;
        }
      }
      const locations = [];
      for (const p of pool) {
        const lv = String(p.location || '').trim();
        if (lv && !locations.includes(lv)) locations.push(lv);
      }
      const mainDim = String(byCode.get(main).checkItem || '').trim();
      const extraDims = [];
      for (const c of eff) {
        const d = String(byCode.get(c).checkItem || '').trim();
        if (d && d !== mainDim && !extraDims.includes(d)) extraDims.push(d);
      }
      built.set(main, {
        ...byCode.get(main),
        severity,
        allLocations: locations,
        allCheckItems: [...(mainDim ? [mainDim] : []), ...extraDims],
        extraDims,
        mergedFrom: eff,
        mergedCount: eff.length,
        mergeReason: String(g.reason || '').trim(),
        isDedupeMain: true,
      });
      for (const c of eff) consumed.add(c);
    }
    if (!built.size) return { issues: raw, mergedTotal: 0 };
    const out = [];
    for (const iss of raw) {
      const code = String((iss && iss.code) || '').trim();
      if (built.has(code)) out.push(built.get(code));
      else if (!consumed.has(code)) out.push(iss);
    }
    return { issues: out, mergedTotal: consumed.size };
  }

  const api = { SEV_RANK, buildDedupeIssueView };

export default api;
