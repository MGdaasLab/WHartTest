/**
 * 需求侧跨插件只读互操作的共享实现（唯一事实源）。
 *
 * 展示需求文档 / 功能模块名称的地方（test-cases 用例树、api-testing 用例挑选器、
 * ui-automation 导入清单树）都依赖两份需求插件数据：
 * - `requirements.coords@1`：按需求 id 批量解析**当前**坐标（文档 / 模块归属、修订标记、
 *   归档态；含归档行——目录里只有活跃需求点，所以坐标解析不能被目录替代）；
 * - `documents.list@1`：整份需求目录（文档 → 模块 →[活跃需求点]），**名称**的事实源。
 *
 * 名称的统一兜底链是「需求目录当前名 → 保存时冻结的快照名 → 原始 id（fail-soft）」：
 * 存量快照常常只存了 id（保存时未带名称），而关联需求又可能已删 / 解析不到，此前各插件
 * 各写一份解析 + 缓存 + 断路器实现且永久错误码集已经漂移。这里收口成一份：
 * 会话级探测（一次 listAvailable）、坐标批量块（200 / 块、含 miss 缓存、并发去重、
 * 永久错误断路）、目录一次拉取（含归档模块名——旧版本用例关联的文档也要能查名）。
 *
 * 本包被各插件前端以 workspace 源码依赖方式内联进各自 bundle：模块状态天然按插件
 * 隔离；`createRequirementInterop` 以注入的桥为作用域，便于测试替身与多桥共存。
 * 文案（「未关联文档」等兜底组名）不属于本包——i18n 留在各插件。
 *
 * 文件保持自包含（无相对导入）：node --test 直跑 src 做单测，ESM 解析不吃无扩展名
 * 相对导入；对外入口 index.ts 再统一 re-export。
 */

/* ---------- 互操作「永久错误」分类（唯一事实源） ---------- */

/**
 * 跨插件只读互操作是 optionalConsumes 弱依赖：一批 id 里混着永久拒绝（插件没装 /
 * 停用 / 项目未授权 / 清单未声明 / 模式或作用域不匹配）与瞬时失败（超时、网络、
 * worker 重启）。前者再试也不会成功，直接把本次会话的该导出标记为不可用（断路器），
 * 后者只跳过当前块、后续 id 照常。两族错误码来自两层：
 * - `plugin_interop_*`：互操作网关 fail-closed 门控回传的白名单错误码；
 * - 裸名（`plugin_not_found` / `export_not_declared` …）：宿主桥接层拒绝，不经 worker
 *   （前端插件契约 §9.15，宿主把 HTTP 失败包成只带 message 的错误时以码优先识别）。
 * 此前 test-cases / api-testing 各存一份子集且互不一致，这里取并集，新增错误码只改这里。
 */
const PERMANENT_INTEROP_CODES: ReadonlySet<string> = new Set([
  // 互操作网关白名单错误码
  'plugin_interop_export_not_found',
  'plugin_interop_not_declared',
  'plugin_interop_target_unavailable',
  'plugin_interop_permission_denied',
  'plugin_interop_mode_mismatch',
  'plugin_interop_scope_mismatch',
  // 宿主桥接层拒绝
  'plugin_not_found',
  'plugin_disabled',
  'export_not_declared',
  'permission_denied',
  'plugin_denied_by_project',
  'plugin_readonly_in_project',
]);

/** 该错误码是否为永久拒绝（会话内断路，不再重试该导出）。 */
export function isPermanentInteropError(code: string): boolean {
  return PERMANENT_INTEROP_CODES.has(code);
}

/** 从任意抛出的值里提取互操作错误码（宿主包错只带 message 时得到空串）。 */
export function interopErrorCode(e: unknown): string {
  if (e && typeof e === 'object' && 'code' in e) {
    return String((e as { code: unknown }).code);
  }
  return '';
}

/* ---------- 需求坐标 / 目录 / 名称映射 ---------- */

export const REQUIREMENTS_PLUGIN_ID = 'com.wharttest.requirements';
export const REQUIREMENT_COORDS_EXPORT = 'requirements.coords@1';
export const REQUIREMENT_DOCS_EXPORT = 'documents.list@1';

/** 各插件桥（window.PLUGIN_BRIDGE）的结构子集；超时参数可透传、也可缺省。 */
export interface InteropBridge {
  pluginCall(
    pluginId: string,
    exportName: string,
    params?: Record<string, unknown>,
    timeoutMs?: number,
  ): Promise<unknown>;
  listAvailable(
    pluginId?: string,
    timeoutMs?: number,
  ): Promise<Array<{ pluginId?: string; export?: string; available?: boolean }>>;
}

/** 一条需求的当前坐标（requirements.coords@1 条目；null 表示需求侧已无此 id）。 */
export interface RequirementCoords {
  documentId: string;
  documentName: string;
  moduleId: string;
  moduleName: string;
  /** 修订标记（'new' | 'modified' | 'deleted' | ''），需求插件打、供树挂角标。 */
  changeTag?: string;
  archived?: boolean;
}

/** 需求目录里一个文档（documents.list@1 条目的消费子集）。 */
export interface CatalogDoc {
  documentId: string;
  documentName: string;
  modules: CatalogModule[];
}

/** 需求目录里一个功能模块；withRequirements 时附带活跃需求点。 */
export interface CatalogModule {
  moduleId: string;
  moduleName: string;
  requirements?: CatalogPoint[];
}

/** 需求目录里的一个活跃需求点。 */
export interface CatalogPoint {
  id: string;
  code: string;
  title: string;
  changeTag: string;
}

/** 目录条目拍平后的形状（互操作清单条目 / 需求目录两源通用）。 */
export interface CatalogEntry {
  id: string;
  code: string;
  title: string;
  documentId: string;
  documentName: string;
  moduleId: string;
  moduleName: string;
  changeTag?: string;
}

/** documentId / moduleId → 当前名称（同 id 首个非空名称生效）。 */
export interface RequirementNameMaps {
  documentNames: ReadonlyMap<string, string>;
  moduleNames: ReadonlyMap<string, string>;
}

function text(value: unknown): string {
  return value === null || value === undefined ? '' : String(value).trim();
}

/** 首个非空名称入表（同 id 后来者不覆盖）。 */
function putName(map: Map<string, string>, id: string, name: string): void {
  if (id && name && !map.has(id)) map.set(id, name);
}

/**
 * 从需求目录（documents.list@1）提炼文档 / 模块当前名。纯函数，无会话状态。
 */
export function catalogNameMaps(docs: CatalogDoc[]): RequirementNameMaps {
  const documentNames = new Map<string, string>();
  const moduleNames = new Map<string, string>();
  for (const doc of docs || []) {
    if (!doc) continue;
    putName(documentNames, text(doc.documentId), text(doc.documentName));
    for (const mod of doc.modules || []) {
      if (!mod) continue;
      putName(moduleNames, text(mod.moduleId), text(mod.moduleName));
    }
  }
  return { documentNames, moduleNames };
}

/**
 * 从拍平的目录 / 清单条目（互操作 cases.list@1 的 requirements 快照、需求目录的
 * requirements.list@1 条目）提炼同样的名称映射。纯函数，无会话状态。
 */
export function requirementNameMaps(entries: CatalogEntry[]): RequirementNameMaps {
  const documentNames = new Map<string, string>();
  const moduleNames = new Map<string, string>();
  for (const entry of entries || []) {
    if (!entry) continue;
    putName(documentNames, text(entry.documentId), text(entry.documentName));
    putName(moduleNames, text(entry.moduleId), text(entry.moduleName));
  }
  return { documentNames, moduleNames };
}

/** 目录拍平成条目（文档 / 模块名下放到每条需求点），供按需求条目消费的调用方。 */
export function flattenCatalog(docs: CatalogDoc[]): CatalogEntry[] {
  const out: CatalogEntry[] = [];
  for (const doc of docs || []) {
    if (!doc) continue;
    const documentId = text(doc.documentId);
    const documentName = text(doc.documentName);
    for (const mod of doc.modules || []) {
      if (!mod) continue;
      const moduleId = text(mod.moduleId);
      const moduleName = text(mod.moduleName);
      for (const point of mod.requirements || []) {
        if (!point || !text(point.id)) continue;
        out.push({
          id: text(point.id),
          code: text(point.code),
          title: text(point.title),
          documentId,
          documentName,
          moduleId,
          moduleName,
          changeTag: text(point.changeTag),
        });
      }
    }
  }
  return out;
}

/** 一个会话作用域的需求侧互操作实例（坐标 / 目录缓存与断路器都在实例内）。 */
export interface RequirementInterop {
  /**
   * 批量解析需求的当前坐标：会话缓存（含 miss）、并发去重、200 / 块、永久错误断路。
   * 返回本次请求 id 的坐标视图——解析不到（提供方不可用 / 需求已删）为 null，从未
   * 探测到也不在表里；失败只让调用方退回快照坐标，不抛出。
   */
  resolveCoords(ids: string[]): Promise<Record<string, RequirementCoords | null>>;
  /** 读一条已解析的坐标；未解析过返回 null。 */
  getCoords(id: string): RequirementCoords | null;
  /** 坐标导出本会话是否可用（探测缓存）。 */
  coordsAvailable(): Promise<boolean>;
  /**
   * 一次拉全需求目录（documents.list@1；探测不可用返回 []，调用失败抛出由调用方
   * 决定降级方式）。`withRequirements` 决定模块是否附带活跃需求点；`projectVersionId`
   * 把目录收窄到所选项目版本——**只要名称时不传**（旧版本用例关联的文档也要能查名）。
   */
  fetchCatalog(opts?: { projectVersionId?: string; withRequirements?: boolean }): Promise<CatalogDoc[]>;
  /** 清坐标缓存（host.dataChanged 后重拉 changeTag / 归档态与文档 / 模块归属）。 */
  resetCoords(): void;
  /** 清全部会话状态（坐标 / 探测缓存与断路器）；换桥或重开页面会话时用。 */
  reset(): void;
}

const COORDS_CHUNK_SIZE = 200;

export function createRequirementInterop(bridge: InteropBridge): RequirementInterop {
  const coordsCache = new Map<string, RequirementCoords | null>();
  const probeCache = new Map<string, Promise<boolean>>();
  const broken = new Set<string>();
  let coordsInflight: Promise<void> | null = null;

  function exportAvailable(exportName: string): Promise<boolean> {
    if (broken.has(exportName)) return Promise.resolve(false);
    let probe = probeCache.get(exportName);
    if (!probe) {
      probe = bridge
        .listAvailable(REQUIREMENTS_PLUGIN_ID)
        .then((items) =>
          (items || []).some((it) => it && it.export === exportName && it.available === true),
        )
        .catch(() => false);
      probeCache.set(exportName, probe);
    }
    return probe;
  }

  function fail(code: string, message: string): never {
    const err = new Error(message || code || 'interop_failed') as Error & { code: string };
    err.code = code || 'interop_failed';
    throw err;
  }

  function asCoords(item: Record<string, unknown>): RequirementCoords {
    return {
      documentId: text(item.documentId),
      documentName: text(item.documentName),
      moduleId: text(item.moduleId),
      moduleName: text(item.moduleName),
      changeTag: text(item.changeTag),
      archived: item.archived === true,
    };
  }

  async function fetchCoordsChunk(ids: string[]): Promise<void> {
    const res = (await bridge.pluginCall(REQUIREMENTS_PLUGIN_ID, REQUIREMENT_COORDS_EXPORT, {
      requirementIds: ids,
    })) as { ok?: boolean; code?: string; message?: string; items?: unknown[]; missing?: unknown[] } | null;
    if (res && res.ok === false) {
      fail(res.code || 'coords_failed', res.message || '');
    }
    const seen = new Set<string>();
    for (const raw of Array.isArray(res?.items) ? res.items : []) {
      const item = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : null;
      const id = text(item?.id);
      if (!id || seen.has(id)) continue;
      seen.add(id);
      coordsCache.set(id, asCoords(item as Record<string, unknown>));
    }
    for (const raw of Array.isArray(res?.missing) ? res.missing : []) {
      const id = typeof raw === 'string' ? raw.trim() : '';
      if (!id || seen.has(id)) continue;
      seen.add(id);
      coordsCache.set(id, null);
    }
    // 请求里没得到答复的 id 也按 miss 落缓存：会话内不再为同批 id 重复发请求。
    for (const id of ids) {
      if (!seen.has(id)) coordsCache.set(id, null);
    }
  }

  function coordsView(ids: string[]): Record<string, RequirementCoords | null> {
    const out: Record<string, RequirementCoords | null> = {};
    for (const id of ids) out[id] = coordsCache.has(id) ? coordsCache.get(id) || null : null;
    return out;
  }

  const instance: RequirementInterop = {
    async resolveCoords(ids) {
      const wanted: string[] = [];
      const seen = new Set<string>();
      for (const raw of ids || []) {
        const id = typeof raw === 'string' ? raw.trim() : '';
        if (!id || seen.has(id)) continue;
        seen.add(id);
        wanted.push(id);
      }
      if (!wanted.length || broken.has(REQUIREMENT_COORDS_EXPORT)) return coordsView(wanted);
      if (!(await exportAvailable(REQUIREMENT_COORDS_EXPORT))) return coordsView(wanted);
      if (coordsInflight) await coordsInflight.catch(() => undefined);
      if (broken.has(REQUIREMENT_COORDS_EXPORT)) return coordsView(wanted);
      const pending = wanted.filter((id) => !coordsCache.has(id));
      if (pending.length) {
        coordsInflight = (async () => {
          for (let start = 0; start < pending.length; start += COORDS_CHUNK_SIZE) {
            try {
              await fetchCoordsChunk(pending.slice(start, start + COORDS_CHUNK_SIZE));
            } catch (e) {
              if (isPermanentInteropError(interopErrorCode(e))) {
                broken.add(REQUIREMENT_COORDS_EXPORT);
              }
              break;
            }
          }
        })();
        try {
          await coordsInflight;
        } finally {
          coordsInflight = null;
        }
      }
      return coordsView(wanted);
    },
    getCoords(id) {
      return coordsCache.get(text(id)) || null;
    },
    coordsAvailable() {
      return exportAvailable(REQUIREMENT_COORDS_EXPORT);
    },
    async fetchCatalog(opts) {
      if (broken.has(REQUIREMENT_DOCS_EXPORT)) return [];
      if (!(await exportAvailable(REQUIREMENT_DOCS_EXPORT))) return [];
      const payload: Record<string, unknown> = {};
      if (opts?.withRequirements) payload.withRequirements = true;
      if (opts?.projectVersionId) payload.projectVersionId = opts.projectVersionId;
      const res = (await bridge.pluginCall(REQUIREMENTS_PLUGIN_ID, REQUIREMENT_DOCS_EXPORT, payload)) as {
        ok?: boolean;
        code?: string;
        message?: string;
        items?: unknown[];
      } | null;
      if (res && res.ok === false) {
        fail(res.code || 'req_docs_failed', res.message || '');
      }
      const docs: CatalogDoc[] = [];
      const seenDocs = new Set<string>();
      for (const raw of Array.isArray(res?.items) ? res.items : []) {
        const item = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : null;
        const documentId = text(item?.id);
        if (!documentId || seenDocs.has(documentId)) continue;
        seenDocs.add(documentId);
        const modules: CatalogModule[] = [];
        const seenModules = new Set<string>();
        for (const modRaw of Array.isArray(item?.modules) ? item.modules : []) {
          const mod = modRaw && typeof modRaw === 'object' ? (modRaw as Record<string, unknown>) : null;
          const moduleId = text(mod?.id);
          if (!moduleId || seenModules.has(moduleId)) continue;
          seenModules.add(moduleId);
          const points: CatalogPoint[] = [];
          for (const pointRaw of Array.isArray(mod?.requirements) ? mod.requirements : []) {
            const point = pointRaw && typeof pointRaw === 'object' ? (pointRaw as Record<string, unknown>) : null;
            const pointId = text(point?.id);
            if (!pointId) continue;
            points.push({
              id: pointId,
              code: text(point?.code),
              title: text(point?.title),
              changeTag: text(point?.changeTag),
            });
          }
          modules.push({
            moduleId,
            moduleName: text(mod?.name) || moduleId,
            ...(points.length ? { requirements: points } : {}),
          });
        }
        docs.push({
          documentId,
          documentName: text(item?.name) || documentId,
          modules,
        });
      }
      return docs;
    },
    resetCoords() {
      coordsCache.clear();
    },
    reset() {
      coordsCache.clear();
      probeCache.clear();
      broken.clear();
      coordsInflight = null;
    },
  };
  return instance;
}
