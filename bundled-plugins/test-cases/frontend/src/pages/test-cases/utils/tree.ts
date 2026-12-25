/**
 * Groups the server's flat requirement index into document -> module -> requirement nodes.
 * Empty fallback groups sort last so real requirement coordinates stay easy to scan.
 */
import type {
  Language, TreeReqIndexNode, TreeDocNode, RequirementDocCatalog,
} from '../../../types';

export function buildRequirementTree(
  requirements: TreeReqIndexNode[],
  lang: Language,
  noDocument: string,
  noModule: string,
  documents: RequirementDocCatalog[] = [],
): TreeDocNode[] {
  const collator = new Intl.Collator(lang === 'en' ? 'en' : 'zh', { numeric: true });
  const docs = new Map<string, TreeDocNode & { __docKey: string }>();

  // Seed the catalog first: documents and functional modules (with their live requirement
  // points) of the Requirements plugin stay visible even when no test case links them yet
  // (WHTEST-2228 — the tree mirrors the requirement side, including untouched new points).
  // A seeded point merges with its linked snapshot later: the snapshot contributes the case
  // count and the notify mark, the seed contributes code / title / the revision tag. The map
  // also lets the snapshot move or retire a seeded point (requirement re-moduled / deleted).
  // Positions are never cached: every detach splices its module's array, which shifts every
  // later index, so lookups re-locate by id (WHTEST-2460 — a cached index went stale after the
  // first detach and the merge then wrote into `undefined`, white-screening the whole page).
  type SeededDoc = TreeDocNode & { __docKey: string };
  const seedLoc = new Map<string, { doc: SeededDoc; mod: TreeDocNode['modules'][number] }>();
  /** Removes a seeded point from wherever it sits; no-op for unknown ids. */
  const detachSeed = (id: string): void => {
    const loc = seedLoc.get(id);
    if (!loc) return;
    seedLoc.delete(id);
    const idx = loc.mod.requirements.findIndex((item) => item.requirementId === id);
    if (idx >= 0) loc.mod.requirements.splice(idx, 1);
    loc.mod.requirementIds = loc.mod.requirementIds.filter((item) => item !== id);
    loc.doc.requirementIds = loc.doc.requirementIds.filter((item) => item !== id);
  };
  for (const docSpec of documents) {
    const docId = docSpec.documentId;
    if (!docId) continue;
    let doc = docs.get(docId);
    if (!doc) {
      doc = {
        __docKey: docId,
        documentId: docId,
        documentName: docSpec.documentName || docId,
        modules: [],
        requirementIds: [],
      };
      docs.set(docId, doc);
    }
    for (const modSpec of docSpec.modules) {
      if (!modSpec.moduleId) continue;
      let mod = doc.modules.find((item) => item.moduleId === modSpec.moduleId);
      if (!mod) {
        mod = {
          moduleId: modSpec.moduleId,
          moduleName: modSpec.moduleName || modSpec.moduleId,
          requirements: [],
          requirementIds: [],
        };
        doc.modules.push(mod);
      }
      for (const point of modSpec.requirements || []) {
        if (!point.id || seedLoc.has(point.id)) continue;
        mod.requirements.push({
          requirementId: point.id,
          code: point.code || '',
          title: point.title || '',
          caseCount: 0,
          change: '',
          ...(point.changeTag ? { changeTag: point.changeTag } : {}),
        });
        mod.requirementIds.push(point.id);
        doc.requirementIds.push(point.id);
        seedLoc.set(point.id, { doc, mod });
      }
    }
  }

  for (const req of requirements) {
    // Deleted requirement points are never offered anywhere: a deleted node would only invite a
    // click that filters to nothing. Both the notify snapshot mark (`change`) and the live
    // requirements revision tag (`changeTag`, resolved via requirements.coords@1) count; the AI
    // picker and navigation tree share this builder, so one skip filters both; a module left
    // without live requirements disappears with them. A seeded point reported deleted (the
    // live coordinates resolved after a document revision) leaves with its seed position.
    if (req.change === 'deleted' || req.changeTag === 'deleted') {
      detachSeed(req.id);
      continue;
    }
    const docKey = req.documentId || req.documentName || '__no_document__';
    let doc = docs.get(docKey);
    if (!doc) {
      doc = {
        __docKey: docKey,
        documentId: req.documentId,
        documentName: req.documentName || req.documentId || noDocument,
        modules: [],
        requirementIds: [],
      };
      docs.set(docKey, doc);
    }

    const moduleKey = req.moduleId || req.moduleName || '__no_module__';
    let mod = doc.modules.find((item) => item.moduleId === moduleKey);
    if (!mod) {
      mod = {
        moduleId: moduleKey,
        moduleName: req.moduleName || req.moduleId || noModule,
        requirements: [],
        requirementIds: [],
      };
      doc.modules.push(mod);
    }

    // A point seeded from the catalog merges here instead of duplicating: the snapshot row is
    // the linked truth (count / notify mark) and wins per field it carries. When the snapshot
    // reports a different module, the seeded entry moves there first (its old row drops).
    const seedEntry = seedLoc.get(req.id);
    if (seedEntry && seedEntry.mod === mod) {
      const existing = seedEntry.mod.requirements.find((item) => item.requirementId === req.id);
      if (existing) {
        existing.caseCount = req.count;
        existing.change = req.change;
        if (req.changeReason) existing.changeReason = req.changeReason;
        else delete existing.changeReason;
        if (req.changeTag) existing.changeTag = req.changeTag;
        else if (!existing.changeTag) delete existing.changeTag;
        continue;
      }
      // The seed row is gone from its recorded module (impossible via this builder, defensive):
      // fall through to the plain push so a broken lookup can never crash the page.
      seedLoc.delete(req.id);
    } else if (seedEntry) {
      detachSeed(req.id);
    }

    mod.requirements.push({
      requirementId: req.id,
      code: req.code,
      title: req.title,
      caseCount: req.count,
      change: req.change,
      ...(req.changeReason ? { changeReason: req.changeReason } : {}),
      ...(req.changeTag ? { changeTag: req.changeTag } : {}),
    });
    mod.requirementIds.push(req.id);
    doc.requirementIds.push(req.id);
    if (seedEntry) seedLoc.set(req.id, { doc, mod });
  }

  const fallback = (key: string) => key.startsWith('__');
  const docsOut = [...docs.values()].sort((a, b) => {
    if (fallback(a.__docKey) !== fallback(b.__docKey)) return fallback(a.__docKey) ? 1 : -1;
    return collator.compare(a.documentName, b.documentName);
  });

  return docsOut.map(({ __docKey: _docKey, ...doc }) => ({
    ...doc,
    modules: doc.modules.sort((a, b) => {
      if (fallback(a.moduleId) !== fallback(b.moduleId)) return fallback(a.moduleId) ? 1 : -1;
      return collator.compare(a.moduleName, b.moduleName);
    }),
  }));
}
