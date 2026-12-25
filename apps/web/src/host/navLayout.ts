/**
 * 侧栏宽度 / 分组顺序持久化，平台层与项目层共用：
 * - 主菜单固定收起为 58px 图标列（不再支持展开）；
 * - 子菜单列宽与隐藏状态按层分桶持久化在 localStorage.wharttest.navWidth
 *   （`{ platform: { sider, siderExpanded, subnav, subnavHidden }, project: { … } }`）；
 * - 分组顺序按层分桶持久化在 localStorage.wharttest.navOrder（`platform` / `project`：分组 key 数组）；
 * - 分组内条目顺序与分组数组并存于同一个 navOrder 存储（`platformItems` / `projectItems`：
 *   { [groupKey]: 条目 id 数组 }），老数据只有分组数组时条目按默认顺序。
 *
 * 首帧不能闪烁：读取全部是同步函数，调用方在组件初始化（首次 render 前）读取，
 * 并把结果直接写进壳层的内联 CSS 变量 --sider-w / --subnav-w。
 */

export const NAV_WIDTH_KEY = 'wharttest.navWidth';
export const NAV_ORDER_KEY = 'wharttest.navOrder';
/** 旧版只记「是否收起」的键：同步写入 1，防止旧读取逻辑误判展开。 */
export const LEGACY_COLLAPSE_KEY = 'wharttest.ui.sidebarCollapsed';

/** 侧栏记忆的层：平台层与项目层各自记宽度、分组顺序与条目顺序。 */
export type NavLayer = 'platform' | 'project';

/** 主菜单固定收起宽度（58px 图标列）。 */
export const NAV_SIDER_MIN = 58;
/** 历史常量保留，避免外部引用断裂。 */
export const NAV_SIDER_SNAP = 72;
export const NAV_SIDER_DEFAULT = NAV_SIDER_MIN;
export const NAV_SIDER_MAX = NAV_SIDER_MIN;

/** 子菜单列：贴合右侧内容区成一卡，默认 196px 保证中英文标签完整展示。 */
export const NAV_SUBNAV_MIN = 156;
export const NAV_SUBNAV_DEFAULT = 196;
export const NAV_SUBNAV_MAX = 320;
const LEGACY_SUBNAV_DEFAULT = 144;

export interface NavWidths {
  sider: number;
  siderExpanded: number;
  subnav: number;
  subnavHidden: boolean;
}

export function clampWidth(value: number, min: number, max: number): number {
  if (!Number.isFinite(value)) return min;
  return Math.min(max, Math.max(min, Math.round(value)));
}

function readStore(): Record<string, unknown> | null {
  try {
    const parsed = JSON.parse(localStorage.getItem(NAV_WIDTH_KEY) || 'null');
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

function numberOr(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback;
}

/** 同步读取某一层的宽度：主菜单恒为 58px 收起态，子菜单沿用记忆并平滑升级旧 144px 默认宽。 */
export function readNavWidths(layer: NavLayer = 'platform'): NavWidths {
  const store = readStore();
  const stored =
    store && typeof store[layer] === 'object' && store[layer] !== null
      ? (store[layer] as Record<string, unknown>)
      : layer === 'platform' && store && typeof store.subnav === 'number'
        ? store
        : null;
  const rawSubnav = numberOr(stored?.subnav, NAV_SUBNAV_DEFAULT);
  const subnav = clampWidth(
    rawSubnav === LEGACY_SUBNAV_DEFAULT ? NAV_SUBNAV_DEFAULT : rawSubnav,
    NAV_SUBNAV_MIN,
    NAV_SUBNAV_MAX,
  );
  const subnavHidden = stored?.subnavHidden === true;
  return { sider: NAV_SIDER_MIN, siderExpanded: NAV_SIDER_MIN, subnav, subnavHidden };
}

/** 写某一层的宽度：保留其它层的桶；主菜单恒写为收起态。 */
export function writeNavWidths(widths: NavWidths, layer: NavLayer = 'platform'): void {
  try {
    const store = readStore() ?? {};
    store[layer] = {
      sider: NAV_SIDER_MIN,
      siderExpanded: NAV_SIDER_MIN,
      subnav: widths.subnav,
      subnavHidden: widths.subnavHidden,
    };
    localStorage.setItem(NAV_WIDTH_KEY, JSON.stringify(store));
    if (layer === 'platform') {
      localStorage.setItem(LEGACY_COLLAPSE_KEY, '1');
    }
  } catch {
    /* storage 不可用时只影响记忆，不影响使用 */
  }
}

function readOrderStore(): Record<string, unknown> | null {
  try {
    const parsed = JSON.parse(localStorage.getItem(NAV_ORDER_KEY) || 'null');
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

/* ---------- 顺序存储的服务端同步（见 host/navOrderSync.ts） ---------- */

/** 顺序被本地写入（拖拽 / 键盘换序）后的回调登记：navOrderSync 用它把变更推到服务端。 */
let orderWriteListener: (() => void) | null = null;

export function setNavOrderWriteListener(listener: (() => void) | null): void {
  orderWriteListener = listener;
}

function notifyOrderWritten(): void {
  try {
    orderWriteListener?.();
  } catch {
    /* 同步回调抛错只影响推送，不影响本地记忆 */
  }
}

/** 读取顺序存储的原始 JSON（不归一）：服务端同步用它整体搬运，缺失时回 null。 */
export function readRawNavOrderStore(): unknown {
  const store = readOrderStore();
  return store === null ? null : { ...store };
}

/** 整体导入服务端下发的顺序存储（宽松校验：只保留已知的四个桶，其余丢弃），写入本地缓存。
 * 不触发写监听——这是服务端回灌而非用户改动，再推回去会形成自环；壳层刷新由调用方（navOrderSync）负责。 */
export function importNavOrderStore(raw: unknown): boolean {
  if (raw === null || typeof raw !== 'object' || Array.isArray(raw)) return false;
  const source = raw as Record<string, unknown>;
  const store: Record<string, unknown> = {};
  for (const layer of ['platform', 'project'] as const) {
    const list = stringList(source[layer]);
    if (list.length > 0) store[layer] = list;
    const items = source[`${layer}Items`];
    if (items && typeof items === 'object' && !Array.isArray(items)) {
      const buckets: Record<string, string[]> = {};
      let filled = false;
      for (const [groupKey, value] of Object.entries(items as Record<string, unknown>)) {
        const list = stringList(value);
        if (list.length > 0 && groupKey !== '__proto__') {
          buckets[groupKey] = list;
          filled = true;
        }
      }
      if (filled) store[`${layer}Items`] = buckets;
    }
  }
  if (Object.keys(store).length === 0) return false;
  try {
    localStorage.setItem(NAV_ORDER_KEY, JSON.stringify(store));
  } catch {
    return false;
  }
  return true;
}

/** 分组顺序与条目顺序共用的归一：只记录已知 key（分组 key / 条目 id），缺失的按默认顺序补到它应在的位置，已下线的忽略。 */
export function normalizeOrder(order: readonly string[], keys: readonly string[]): string[] {
  const known = new Set(keys);
  const seen = new Set<string>();
  const result: string[] = [];
  for (const key of order) {
    if (!known.has(key) || seen.has(key)) continue;
    seen.add(key);
    result.push(key);
  }
  // 新增的分组（老用户持久化的顺序里还没有它）插到默认顺序里排在它后面的第一个已有分组之前，
  // 而不是一律追加到末尾——否则后加的「安全」会跑到「系统管理」后面。
  keys.forEach((key, index) => {
    if (seen.has(key)) return;
    seen.add(key);
    const successor = keys.slice(index + 1).find((candidate) => result.includes(candidate));
    result.splice(successor ? result.indexOf(successor) : result.length, 0, key);
  });
  return result;
}

/** 同步读取某一层的分组顺序。 */
export function readNavOrder(keys: readonly string[], layer: NavLayer = 'platform'): string[] {
  const store = readOrderStore();
  const list = store?.[layer];
  return normalizeOrder(stringList(list), keys);
}

/** 写某一层的分组顺序（保留其它层）。 */
export function writeNavOrder(order: readonly string[], layer: NavLayer = 'platform'): void {
  try {
    const store = readOrderStore() ?? {};
    store[layer] = [...order];
    localStorage.setItem(NAV_ORDER_KEY, JSON.stringify(store));
  } catch {
    /* storage 不可用时只影响记忆，不影响使用 */
  }
  notifyOrderWritten();
}

/* ---------- 分组内条目顺序（与分组数组并存于同一个 navOrder 存储） ---------- */

/** 条目顺序桶的键：`${layer}Items` → { [groupKey]: string[] }，与同层的分组数组互不干扰。 */
function itemBucketKey(layer: NavLayer): string {
  return `${layer}Items`;
}

function readItemBuckets(store: Record<string, unknown> | null, layer: NavLayer): Record<string, unknown> {
  const bucket = store?.[itemBucketKey(layer)];
  return bucket && typeof bucket === 'object' && !Array.isArray(bucket)
    ? (bucket as Record<string, unknown>)
    : {};
}

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((key): key is string => typeof key === 'string' && key !== '') : [];
}

/** 同步读取某一层某个分组内的条目顺序：老数据（只有分组数组）按默认顺序，缺失条目补位、已下线条目忽略。 */
export function readNavItemOrder(
  groupKey: string,
  itemIds: readonly string[],
  layer: NavLayer = 'platform',
): string[] {
  return normalizeOrder(stringList(readItemBuckets(readOrderStore(), layer)[groupKey]), itemIds);
}

/** 写某一层某个分组内的条目顺序：保留其它分组、另一层与分组数组。 */
export function writeNavItemOrder(
  order: readonly string[],
  groupKey: string,
  layer: NavLayer = 'platform',
): void {
  try {
    const store = readOrderStore() ?? {};
    const bucket = readItemBuckets(store, layer);
    store[itemBucketKey(layer)] = { ...bucket, [groupKey]: [...order] };
    localStorage.setItem(NAV_ORDER_KEY, JSON.stringify(store));
  } catch {
    /* storage 不可用时只影响记忆，不影响使用 */
  }
  notifyOrderWritten();
}

/* ---------- 拖拽幽灵警戒线（列宽拖拽时的阈值提示，样式见 theme.css .nav-drag-guide） ---------- */

let dragGuide: HTMLDivElement | null = null;
let dragGuideLabel: HTMLSpanElement | null = null;

export function showDragGuide(
  clientX: number,
  top: number,
  height: number,
  width: number,
  warning: boolean,
  threshold: number,
  /** 越过阈值后的行为说明（双语，由调用方按当前语言传入，如「自动隐藏」/「Auto hide」）。 */
  hint: string,
  clientY = top + height / 2,
): void {
  if (!dragGuide) {
    dragGuide = document.createElement('div');
    dragGuide.className = 'nav-drag-guide';
    dragGuide.setAttribute('aria-hidden', 'true');
    dragGuideLabel = document.createElement('span');
    dragGuideLabel.className = 'nav-drag-guide__label';
    dragGuide.appendChild(dragGuideLabel);
    document.body.appendChild(dragGuide);
  }
  dragGuide.classList.add('is-visible');
  dragGuide.classList.toggle('is-warning', warning);
  dragGuide.style.left = `${clientX}px`;
  dragGuide.style.top = `${top}px`;
  dragGuide.style.height = `${height}px`;
  if (dragGuideLabel) {
    /* 标签贴着指针纵向位置，clamp 在拖拽区域内 */
    dragGuideLabel.style.top = `${Math.min(Math.max(clientY - top, 0), Math.max(0, height))}px`;
    dragGuideLabel.textContent = warning
      ? `≤ ${threshold}px ${hint}`
      : `${Math.round(width)}px`;
  }
}

export function hideDragGuide(): void {
  if (!dragGuide) return;
  dragGuide.classList.remove('is-visible', 'is-warning');
}
