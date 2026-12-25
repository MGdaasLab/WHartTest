/**
 * Grouping rules of the shared test-case picker, ported from the vanilla `ui/casegroups.js`:
 * candidates are grouped by the source document → module of their linked requirements. Coordinates
 * prefer the live requirements-plugin values resolved by the page (see `resolveRequirementCoords`
 * in api.ts — page-session cache, permanent-error breaker), fall back to the case's requirement
 * snapshot, then to the case's own module field, and finally to the "no document" /
 * "unassigned module" buckets, which always sort last. Group names additionally resolve through
 * the requirements catalog's name maps (`api.ts loadRequirementNameMaps`) when the winning
 * coordinates carry no name — id-only snapshots used to render the raw `doc-…` id.
 */
import { getCopy } from '../../../../i18n';
import type { Language } from '../../../../types';
import type { RequirementNameMaps } from '../../../../api';

export const NO_DOC_KEY = '__no_doc__';
export const NO_MOD_KEY = '__no_module__';

/** One raw row of `cases.list@1`; only the fields the picker uses are typed. */
export interface RawCase {
  id: unknown;
  code?: unknown;
  title?: unknown;
  module?: unknown;
  priority?: unknown;
  status?: unknown;
  requirements?: unknown;
  /** 所属项目版本（全部版本范围下行内标版本名，版本范围挑选口径）。 */
  versionId?: unknown;
  versionName?: unknown;
}

export interface CaseRequirementRef {
  id?: unknown;
  documentId?: unknown;
  documentName?: unknown;
  moduleId?: unknown;
  moduleName?: unknown;
}

/** Coordinates of one requirement; null means the requirements side has no such requirement. */
export interface ReqCoords {
  documentId: string;
  documentName: string;
  moduleId: string;
  moduleName: string;
}

export type CoordMap = Record<string, ReqCoords | null>;

export interface ModuleGroup {
  key: string;
  name: string;
  items: RawCase[];
}

export interface DocGroup {
  key: string;
  name: string;
  modules: ModuleGroup[];
  items: RawCase[];
}

/** Same semantics as the vanilla `AT.str`: null/undefined read as ''. */
export function strOf(value: unknown): string {
  return value === null || value === undefined ? '' : String(value);
}

function requirementRefsOf(item: RawCase): CaseRequirementRef[] {
  return Array.isArray(item.requirements)
    ? (item.requirements as unknown[]).filter(
        (ref): ref is CaseRequirementRef => Boolean(ref) && typeof ref === 'object',
      )
    : [];
}

/** Requirement ids linked to one case, deduplicated and order-stable (drives the batch resolve). */
export function requirementIdsOf(item: RawCase): string[] {
  const ids: string[] = [];
  const seen = new Set<string>();
  for (const ref of requirementRefsOf(item)) {
    const id = strOf(ref.id).trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    ids.push(id);
  }
  return ids;
}

/** Coordinates for one requirement ref: page-resolved live values first, snapshot as fallback. */
function reqCoordsOf(ref: CaseRequirementRef, coords: CoordMap): ReqCoords {
  const live = coords[strOf(ref.id)] ?? null;
  const pick = (key: keyof ReqCoords): string =>
    strOf(live ? live[key] : '').trim() || strOf(ref[key]).trim();
  return {
    documentId: pick('documentId'),
    documentName: pick('documentName'),
    moduleId: pick('moduleId'),
    moduleName: pick('moduleName'),
  };
}

/**
 * Which document / module group one case belongs to: the first requirement with document
 * coordinates wins (module falls back to the case's own module field when no requirement gives
 * one); no requirement coordinates at all → the "no document" / "unassigned module" buckets.
 * Names prefer the live coordinates, then the requirements catalog (`documents.list@1` — the
 * display-name source of truth, which still knows a document after its linked requirement was
 * deleted or never resolved), then the snapshot, and only a group that nothing can name keeps
 * the raw id (fail-soft).
 */
export function groupOf(
  item: RawCase,
  coords: CoordMap,
  lang: Language,
  names?: RequirementNameMaps,
): { docKey: string; docName: string; modKey: string; modName: string } {
  const copy = getCopy(lang);
  let primary: ReqCoords | null = null;
  let fallback: ReqCoords | null = null;
  for (const ref of requirementRefsOf(item)) {
    const c = reqCoordsOf(ref, coords);
    const hasDoc = Boolean(c.documentId || c.documentName);
    const hasMod = Boolean(c.moduleId || c.moduleName);
    if (!primary && hasDoc) primary = c;
    if (!fallback && (hasDoc || hasMod)) fallback = c;
  }
  const c = primary || fallback;
  const docKey =
    c && (c.documentId || c.documentName) ? c.documentId || c.documentName : NO_DOC_KEY;
  const docName =
    c && (c.documentId || c.documentName)
      ? c.documentName || names?.documentNames.get(c.documentId) || c.documentId
      : copy.noDocument;
  const caseModule = strOf(item.module).trim();
  const modKey = (c && (c.moduleId || c.moduleName)) || caseModule || NO_MOD_KEY;
  const modName =
    (c && (c.moduleId || c.moduleName)
      ? c.moduleName || names?.moduleNames.get(c.moduleId) || c.moduleId
      : '') ||
    caseModule ||
    copy.noCaseModule;
  return { docKey, docName, modKey, modName };
}

/** Split candidates into document → module → cases; documents and modules sort by name, buckets last. */
export function buildTree(items: RawCase[], coords: CoordMap, lang: Language, names?: RequirementNameMaps): DocGroup[] {
  const collator = new Intl.Collator(lang === 'en' ? 'en' : 'zh', {
    numeric: true,
    sensitivity: 'base',
  });
  const docs = new Map<string, DocGroup>();
  for (const item of items) {
    const g = groupOf(item, coords, lang, names);
    let doc = docs.get(g.docKey);
    if (!doc) {
      doc = { key: g.docKey, name: g.docName, modules: [], items: [] };
      docs.set(g.docKey, doc);
    }
    doc.items.push(item);
    let mod = doc.modules.find((m) => m.key === g.modKey);
    if (!mod) {
      mod = { key: g.modKey, name: g.modName, items: [] };
      doc.modules.push(mod);
    }
    mod.items.push(item);
  }
  const byName = (a: { key: string; name: string }, b: { key: string; name: string }, emptyKey: string) => {
    if ((a.key === emptyKey) !== (b.key === emptyKey)) return a.key === emptyKey ? 1 : -1;
    return collator.compare(a.name, b.name);
  };
  const list = [...docs.values()];
  list.sort((a, b) => byName(a, b, NO_DOC_KEY));
  for (const doc of list) {
    doc.modules.sort((a, b) => byName(a, b, NO_MOD_KEY));
  }
  return list;
}
