/**
 * Pure helpers for the case-module directory tree: canonical path text, nested tree building from
 * the server's flat `moduleTree.modules` entries, path listing for the parent picker and subtree
 * case count for the delete confirmation.
 */
import type {
  Language, ModuleTreeEntry, RequirementDocCatalog, ReqSnapshot, TestCase,
} from '../../../types';

const collators = new Map<string, Intl.Collator>();

function collatorFor(lang: Language): Intl.Collator {
  const locale = lang === 'en' ? 'en' : 'zh';
  let collator = collators.get(locale);
  if (!collator) {
    collator = new Intl.Collator(locale, { numeric: true });
    collators.set(locale, collator);
  }
  return collator;
}

/** Canonical module path: `/`-separated segments, whitespace collapsed, joined with ` / `. */
export function normalizeModulePath(raw: unknown): string {
  const text = typeof raw === 'string' ? raw : strFallback(raw);
  return text
    .replace(/\\/g, '/')
    .split('/')
    .map((part) => part.trim().split(/\s+/).filter(Boolean).join(' '))
    .filter(Boolean)
    .join(' / ');
}

function strFallback(raw: unknown): string {
  return raw === null || raw === undefined ? '' : String(raw);
}

export interface ModuleDirNode {
  path: string;
  name: string;
  /** Cases whose module is exactly this path. */
  count: number;
  /** Cases at this path plus all descendants. */
  total: number;
  children: ModuleDirNode[];
}

interface IntermediateNode {
  path: string;
  name: string;
  count: number;
  children: Map<string, IntermediateNode>;
}

/** Builds the nested directory tree (sorted by locale); implicit parent paths are created. */
export function buildModuleDirTree(
  entries: ModuleTreeEntry[] | null | undefined,
  lang: Language,
): ModuleDirNode[] {
  const roots = new Map<string, IntermediateNode>();
  const ensure = (rawPath: unknown): IntermediateNode | null => {
    const parts = String(rawPath ?? '')
      .replace(/\\/g, '/')
      .split('/')
      .map((part) => part.trim().split(/\s+/).filter(Boolean).join(' '))
      .filter(Boolean);
    if (!parts.length) return null;
    let level = roots;
    let acc = '';
    let node: IntermediateNode | null = null;
    for (const part of parts) {
      acc = acc ? `${acc} / ${part}` : part;
      let next = level.get(part);
      if (!next) {
        next = { path: acc, name: part, count: 0, children: new Map() };
        level.set(part, next);
      }
      node = next;
      level = next.children;
    }
    return node;
  };
  for (const entry of entries || []) {
    if (!entry) continue;
    const node = ensure(entry.name);
    if (node) node.count += Number(entry.count) || 0;
  }
  const collator = collatorFor(lang);
  const finish = (nodes: Map<string, IntermediateNode>): ModuleDirNode[] =>
    [...nodes.values()]
      .sort((a, b) => collator.compare(a.name, b.name))
      .map((node) => {
        const children = finish(node.children);
        return {
          path: node.path,
          name: node.name,
          count: node.count,
          total: node.count + children.reduce((sum, child) => sum + child.total, 0),
          children,
        };
      });
  return finish(roots);
}

/** All directory paths (including implicit parents), pre-order, sorted like the tree. */
export function flattenModulePaths(tree: ModuleDirNode[]): string[] {
  const out: string[] = [];
  const walk = (nodes: ModuleDirNode[]) => {
    for (const node of nodes) {
      out.push(node.path);
      walk(node.children);
    }
  };
  walk(tree);
  return out;
}

export interface SplitModuleEntries {
  /** Entries whose path sits at or below a requirement functional module, keyed by that
   * module's normalized name: they render under the module node in the requirement tree. */
  attached: Map<string, ModuleTreeEntry[]>;
  /** Entries that stay in the 未关联需求 group. */
  rest: ModuleTreeEntry[];
}

/**
 * Splits the module-directory index by requirement functional module (WHTEST-2254). A case saved
 * with a requirement module as its `module` field (module name, or a path under it) must surface
 * under that module node in the requirement tree — not as a duplicate directory in the unlinked
 * group. A path is attached when it equals a requirement module name or starts with `name / `;
 * the longest matching module name wins so nested module names stay unambiguous.
 */
export function splitModuleEntriesByRequirementModules(
  entries: ModuleTreeEntry[] | null | undefined,
  requirementModuleNames: Iterable<string>,
): SplitModuleEntries {
  const names = Array.from(
    new Set(
      Array.from(requirementModuleNames)
        .map((name) => normalizeModulePath(name))
        .filter(Boolean),
    ),
  ).sort((a, b) => b.length - a.length);
  const attached = new Map<string, ModuleTreeEntry[]>();
  const rest: ModuleTreeEntry[] = [];
  const seen = new Set<string>();
  for (const entry of entries || []) {
    if (!entry) continue;
    const path = normalizeModulePath(entry.name);
    if (!path || seen.has(path)) continue;
    seen.add(path);
    const owner = names.find(
      (name) => path === name || path.startsWith(`${name} / `),
    );
    if (!owner) {
      rest.push({ ...entry, name: path });
      continue;
    }
    const bucket = attached.get(owner);
    if (bucket) bucket.push({ ...entry, name: path });
    else attached.set(owner, [{ ...entry, name: path }]);
  }
  return { attached, rest };
}

/** TreeSelect value prefix of a requirement-point row; the point's requirement id follows it. */
const REQUIREMENT_PREFIX = '__req__:';
/** Synthetic value of a module row that only expands: one seeded from a linked snapshot, or a
 * later document's module that shares the name of an already listed one. */
const SEEDED_MODULE_PREFIX = '__mod__:';

/** Value of the tree-select row that stands for requirement `id`. */
export function requirementPointValue(id: string): string {
  return `${REQUIREMENT_PREFIX}${id}`;
}

export function isRequirementPointValue(value: unknown): value is string {
  return typeof value === 'string' && value.startsWith(REQUIREMENT_PREFIX);
}

/** One node of the module hierarchy used by the case editor's tree select. */
export interface ModuleSelectTreeNode {
  /** TreeSelect value: the module text the case stores for a directory or a functional module
   * (full "A / B" path / module name), a synthetic key for every other row. */
  value: string;
  /** Label shown once the row is selected (`treeNodeLabelProp="path"`): the full module path of
   * a directory, the title of a requirement point. */
  path: string;
  /** Segment / category name shown in the tree row. */
  title: string;
  /** `false` on rows that only expand: documents, 未关联需求, and every directory or
   * functional module that has children — only last-level rows are selectable. */
  selectable?: boolean;
  /** The linked-requirement snapshot a requirement-point row stands for (absent on directories). */
  requirement?: ReqSnapshot;
  children?: ModuleSelectTreeNode[];
}

export interface ModuleTreeSelectExtras {
  /** Linked requirement snapshots of the case being edited. A point the catalog does not list
   * (another project version, deleted since, provider without points) is seeded from its
   * snapshot so every selected point keeps a row and a label. */
  linked?: ReqSnapshot[] | null;
  /** Fallback document / module row titles for snapshots that carry no coordinates. */
  noDocument?: string;
  noModule?: string;
}

/** A document row plus the rows directly under it, so linked points can be seeded into the
 * document and module they belong to. */
interface DocumentRow {
  node: ModuleSelectTreeNode;
  docChildren: ModuleSelectTreeNode[];
  modules: Map<string, ModuleSelectTreeNode>;
}

/**
 * Builds the nested module tree for the case editor, mirroring the sidebar hierarchy:
 * - requirement documents (from Requirements Management) as read-only categories → their
 *   functional modules → the requirement points, which are the selectable rows (a selected
 *   point is linked to the case, see `moduleSelectionPayload`);
 * - 未关联需求 category holding the scope's module directories (value = full "A / B" path,
 *   implicit parent directories included). Module paths that are already requirement functional
 *   modules are not duplicated; nested paths under one are attached below that functional module.
 * Only last-level rows are selectable: a functional module without any requirement point and a
 * directory without children are selected by their module text, parents only expand.
 */
export function buildModuleTreeSelectData(
  modules: string[] | null | undefined,
  lang: Language,
  docs: RequirementDocCatalog[] = [],
  unlinkedTitle = '',
  extras: ModuleTreeSelectExtras = {},
): ModuleSelectTreeNode[] {
  const reqNodes = new Map<string, ModuleSelectTreeNode>();
  const nodes: ModuleSelectTreeNode[] = [];
  const pointIds = new Set<string>();
  const pointNode = (requirement: ReqSnapshot): ModuleSelectTreeNode => {
    const label = requirement.title || requirement.code || requirement.id;
    return { value: requirementPointValue(requirement.id), path: label, title: label, requirement };
  };

  const docRows = new Map<string, DocumentRow>();
  for (const doc of docs || []) {
    const docId = String(doc?.documentId || '');
    const docName = String(doc?.documentName || docId || '').trim() || docId;
    const docChildren: ModuleSelectTreeNode[] = [];
    const modulesById = new Map<string, ModuleSelectTreeNode>();
    for (const mod of doc?.modules || []) {
      const title = String(mod?.moduleName || '').trim();
      const name = normalizeModulePath(title);
      if (!name) continue;
      const moduleId = String(mod?.moduleId || '');
      const children: ModuleSelectTreeNode[] = [];
      for (const point of mod?.requirements || []) {
        const id = String(point?.id || '');
        // Deleted points are never offered; the navigation tree drops them too.
        if (!id || pointIds.has(id) || point.changeTag === 'deleted') continue;
        pointIds.add(id);
        children.push(pointNode({
          id,
          code: point.code || '',
          title: point.title || '',
          documentId: docId,
          documentName: docName,
          moduleId,
          moduleName: title || name,
        }));
      }
      // Documents may share a functional-module name. The case stores that name as its module,
      // so only the first module can be selected by it; a later one still lists its requirement
      // points under a key of its own, as a row that only expands.
      const sharedName = reqNodes.has(name);
      if (sharedName && !children.length) continue;
      const node: ModuleSelectTreeNode = {
        value: sharedName ? `${SEEDED_MODULE_PREFIX}${docId || docName}:${moduleId || name}` : name,
        path: name,
        title: title || name,
        ...(children.length ? { children } : {}),
        ...(sharedName ? { selectable: false } : {}),
      };
      if (!sharedName) reqNodes.set(name, node);
      if (moduleId) modulesById.set(moduleId, node);
      docChildren.push(node);
    }
    if (!docChildren.length) continue;
    const node: ModuleSelectTreeNode = {
      value: `__doc__:${docId}`,
      path: docName,
      title: docName,
      selectable: false,
      children: docChildren,
    };
    nodes.push(node);
    if (docId) docRows.set(docId, { node, docChildren, modules: modulesById });
  }

  // A linked point the catalog does not list keeps its row — under the catalog's own document /
  // module when they exist, else under rows built from the snapshot. Without it the selection
  // would show a raw key that cannot be removed from the tree.
  const seededRows = new Map<string, DocumentRow>();
  for (const ref of extras.linked || []) {
    const id = String(ref?.id || '');
    if (!id || pointIds.has(id)) continue;
    pointIds.add(id);
    const docId = String(ref.documentId || '');
    const docName = String(ref.documentName || '').trim();
    const moduleId = String(ref.moduleId || '');
    const moduleName = String(ref.moduleName || '').trim();
    const moduleNameKey = normalizeModulePath(moduleName);
    let row = docId ? docRows.get(docId) : undefined;
    if (!row) {
      const key = docId || docName || '__no_document__';
      row = seededRows.get(key);
      if (!row) {
        const title = docName || extras.noDocument || docId;
        const docChildren: ModuleSelectTreeNode[] = [];
        row = {
          node: {
            value: `__doc__:${key}`, path: title, title, selectable: false, children: docChildren,
          },
          docChildren,
          modules: new Map<string, ModuleSelectTreeNode>(),
        };
        seededRows.set(key, row);
      }
    }
    let module = moduleId ? row.modules.get(moduleId) : undefined;
    if (!module && moduleNameKey) {
      module = [...row.modules.values()].find(
        (node) => normalizeModulePath(node.title) === moduleNameKey,
      );
    }
    if (!module) {
      const children: ModuleSelectTreeNode[] = [];
      module = {
        // Only ever expands, so the key just has to stay unique across documents.
        value: `${SEEDED_MODULE_PREFIX}${row.node.value}:${moduleId || moduleNameKey || '__no_module__'}`,
        path: moduleName,
        title: moduleName || extras.noModule || moduleId,
        selectable: false,
        children,
      };
      if (moduleId) row.modules.set(moduleId, module);
      row.docChildren.push(module);
    }
    (module.children ??= []).push(pointNode({ ...ref, id }));
  }
  nodes.push(...[...seededRows.values()].map((row) => row.node));

  const modulePaths = Array.from(
    new Set((modules || []).map((name) => normalizeModulePath(name)).filter(Boolean)),
  ).filter((path) => !reqNodes.has(path));
  const moduleSet = new Set(modulePaths);
  const dirTree = buildModuleDirTree(
    modulePaths.map((name) => ({ name, count: 0 })),
    lang,
  );
  const toUnlinkedNode = (node: ModuleDirNode): ModuleSelectTreeNode | null => {
    const path = normalizeModulePath(node.path);
    const children = node.children
      .map(toUnlinkedNode)
      .filter((item): item is ModuleSelectTreeNode => Boolean(item));
    const reqNode = reqNodes.get(path);
    if (reqNode) {
      if (children.length) reqNode.children = [...(reqNode.children || []), ...children];
      return null;
    }
    if (!moduleSet.has(path) && !children.length) return null;
    return {
      value: path,
      path,
      title: node.name,
      // A directory with children only expands: cases are filed in last-level directories.
      ...(children.length ? { selectable: false, children } : {}),
    };
  };
  const unlinkedChildren = dirTree
    .map(toUnlinkedNode)
    .filter((item): item is ModuleSelectTreeNode => Boolean(item));
  if (unlinkedChildren.length) {
    const title = unlinkedTitle || 'unlinked';
    nodes.push({
      value: '__unlinked__',
      path: title,
      title,
      selectable: false,
      children: unlinkedChildren,
    });
  }
  // A functional module holding requirement points (or attached directories) is a category
  // like a document: it expands, the rows under it are what gets selected.
  for (const node of reqNodes.values()) {
    if (node.children?.length) node.selectable = false;
  }
  return nodes;
}

/** Every requirement point of the tree by its tree-select value. */
export function collectModulePoints(nodes: ModuleSelectTreeNode[]): Map<string, ReqSnapshot> {
  const points = new Map<string, ReqSnapshot>();
  const walk = (items: ModuleSelectTreeNode[]) => {
    for (const node of items) {
      if (node.requirement) points.set(node.value, node.requirement);
      if (node.children) walk(node.children);
    }
  };
  walk(nodes);
  return points;
}

/** Lower-cased query against one row: a directory matches its path, a requirement point its
 * title, code or "module / title". */
function matchesModuleQuery(
  query: string,
  requirement: ReqSnapshot | undefined,
  path: unknown,
): boolean {
  const text = requirement
    ? [requirement.moduleName, requirement.title, requirement.code].filter(Boolean).join(' / ')
    : String(path ?? '');
  return normalizeModulePath(text).toLowerCase().includes(query);
}

/** Search match of the tree select, case-insensitive. An empty query keeps every row. */
export function matchModuleTreeNode(input: string, node?: Record<string, unknown>): boolean {
  const query = normalizeModulePath(input).toLowerCase();
  if (!query) return true;
  return matchesModuleQuery(query, node?.requirement as ReqSnapshot | undefined, node?.path);
}

/** Whether a typed search keeps at least one row of the tree. The editor swaps the dropdown for
 * its empty state when it does not: a tree whose rows are all filtered out would otherwise
 * render as a blank panel. An empty query keeps every row. */
export function moduleTreeHasMatch(nodes: ModuleSelectTreeNode[], input: string): boolean {
  const query = normalizeModulePath(input).toLowerCase();
  if (!query) return true;
  return nodes.some(function has(node: ModuleSelectTreeNode): boolean {
    return matchesModuleQuery(query, node.requirement, node.path) || (node.children ?? []).some(has);
  });
}

/** Tree-select values as strings (the form field is a list of them). */
export function moduleSelection(value: unknown): string[] {
  return (Array.isArray(value) ? value : [value])
    .filter((item): item is string => typeof item === 'string' && Boolean(item));
}

/**
 * What a tree-select selection stores on the case: every selected requirement point becomes a
 * linked requirement, and the module is the selected directory — or, when none is selected, the
 * functional module of the first selected point in tree-row order. (The component reports the
 * selection in whatever order its rows currently sit, so the array order means nothing.)
 */
export function moduleSelectionPayload(
  selection: readonly unknown[],
  points: ReadonlyMap<string, ReqSnapshot>,
): { module: string; requirements: ReqSnapshot[] } {
  const selected = new Set(moduleSelection(selection));
  let module = '';
  for (const value of selected) {
    if (!isRequirementPointValue(value)) module = value;
  }
  // Map iteration follows the tree's row order: catalog points first, seeded ones last.
  const requirements: ReqSnapshot[] = [];
  let pointModule = '';
  for (const [value, point] of points) {
    if (!selected.has(value)) continue;
    requirements.push(point);
    if (!pointModule) pointModule = point.moduleName || '';
  }
  return { module: module || pointModule, requirements };
}

/** Whether two selections hold the same rows, whatever their order. */
export function sameModuleSelection(a: unknown, b: unknown): boolean {
  const left = moduleSelection(a);
  const right = moduleSelection(b);
  return left.length === right.length && left.every((value) => right.includes(value));
}

/**
 * The tree-select selection that reproduces a stored case. A linked requirement point already
 * carries its functional module, so the stored module is a selection of its own only when no
 * linked point sits in it (a case filed in a module directory while linking requirements).
 */
export function moduleSelectionOf(item: Pick<TestCase, 'module' | 'requirements'>): string[] {
  const refs = item.requirements || [];
  const selection: string[] = [];
  for (const ref of refs) {
    if (!ref?.id) continue;
    const value = requirementPointValue(ref.id);
    if (!selection.includes(value)) selection.push(value);
  }
  // Tree rows are keyed by the canonical path, so is the selection.
  const module = normalizeModulePath(item.module);
  if (module && !refs.some((ref) => normalizeModulePath(ref?.moduleName) === module)) {
    selection.push(module);
  }
  return selection;
}

/**
 * `normalize` of the module field: requirement points accumulate, but a directory names the
 * case's single module, so picking another directory replaces the previously selected one.
 */
export function keepSingleDirectory(next: unknown, prev: readonly unknown[] = []): string[] {
  const values = moduleSelection(next);
  const directories = values.filter((value) => !isRequirementPointValue(value));
  if (directories.length <= 1) return values;
  const added = directories.find((value) => !prev.includes(value))
    ?? directories[directories.length - 1];
  return values.filter((value) => isRequirementPointValue(value) || value === added);
}

/** Cases under a directory subtree (exact path + all descendants), from the flat index. */
export function subtreeCaseCount(
  entries: ModuleTreeEntry[] | null | undefined,
  path: string,
): number {
  const prefix = `${path} / `;
  let total = 0;
  for (const entry of entries || []) {
    const name = String(entry?.name || '');
    if (name === path || name.startsWith(prefix)) {
      total += Number(entry?.count) || 0;
    }
  }
  return total;
}
