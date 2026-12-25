/**
 * 项目概览的布局规则（零依赖叶子模块：apps/web/tests/overviewLayout.test.ts 由 node --test 直接执行）。
 *
 * 布局模型 `{v, items: [{id, x, y, w, h}], hidden}`（docs/PROJECT-CONFIG.md §11）：`items` 是可见卡片的矩形，
 * `x` / `y` 是格子坐标（0 起）、`w` / `h` 是跨格数，`hidden` 是隐藏的卡片 id。这里只有合并规则、几个纯操作、
 * 窄屏打包与自定义态的状态机，页面只负责接线（指针拖动 / 缩放、按钮、GET / PUT、提示）。
 *
 * 自由网格：底座提供 12 列画布（`CANVAS_COLS`），行高与列宽相等（方形格子，页面按栅格实测列宽写进 `--ov-row-h`；
 * 窄屏按固定 120px 行高显示），间距 14px（CSS 的 `--ov-gap`）；保存的坐标以它为基准。窗口窄于断点时只改变**显示**
 * （`columnsFor` → `arrange` 按阅读顺序重新打包），不写回布局。
 *
 * 位置完全由用户摆放，但**卡片不允许重叠**：拖动 / 缩放撞到别的卡片时，对方按阅读顺序（先上后下、先左后右）
 * 向下让到最近的空行（`settleAround`）——画布上每个格子只被一张卡占着。指针与键盘手势里每次落格都从手势开始时的草稿
 * 重算（`LayoutState.base`），所以把卡片拖开 / 缩回去时让位的卡片会回到原位；键盘的手势从手柄上第一次按方向键开始、
 * 焦点离开手柄时结束（同一张卡的重复拿起不重置起点）。整卡换位不再把卡片移到数组末尾（z 序不再有意义：
 * 没有重叠；拖动 / 缩放中的卡片靠 CSS 的 `data-dragging` 浮在最上层）。
 *
 * 合并规则：没有服务端布局 = 底座卡默认矩形 + 图表卡默认矩形追加到第一个空位；之后新出现的卡片同样落到第一个空位；
 * 指向已不存在卡片的项读取时丢弃（`changes`、被管理员删掉的图表卡与已下线插件卡的 id 都不留空格——
 * 卡片集合是项目级的，别人删掉的卡在自己布局里只剩引用，按旧档垃圾处理；`docs/前端插件契约.md` §4.2）。
 * 存档可能是旧版 `{id, w}`（更早的固定画布）或 v1 自由网格（3 列、240px 行高）：服务端把 `{id, w}` 归一成旧口径的矩形，
 * 前端按 v1 → v2 的比例放大（横向 ×4、纵向 ×2，旧版一行高约等于现在两行），位置信息因此不丢；
 * `hidden` 里指向已不存在卡片的 id 同样丢弃。合并完再消一次重叠（旧存档里允许叠放）。
 *
 * 最小尺寸：每张卡有 `CardDef.minW / minH`（底座卡写死 1×1，图表卡 2×2）；最大尺寸与宽高比
 * 不限制（宽度不超过画布列数）。新卡片 / 从「添加卡片」加回来的卡片用默认尺寸（`defaultW / defaultH`）：底座卡写死，
 * 图表卡 4×2。
 *
 * 卡片 id：服务端对 items / hidden 里的每个 id 都做同一条校验，任一个不过整份布局 400，重复的 id 同样 400；图表卡的
 * id 由前端生成（`chart-<type>-<rand>`），天然合规。
 * 底座卡的 id（`versions` / `repos`）是保留字：已下线插件卡与它们撞名的旧档项读取时一并丢弃——一个 id 只对应一张卡。
 * 已退役的底座卡 id（`changes`）同样如此，避免旧存档里那个 id 的位置被别的卡继承。
 *
 * 自定义态里栅格只放可见卡片，隐藏的卡片列在「添加卡片」面板里（`addableCards`），添加即落到第一个空位。
 * 隐藏一张卡之后焦点交给哪张卡也只有这一条规则（`focusAfterHide`）。
 */
import type { CardRect, OverviewChartConfig, OverviewChartType, OverviewLayout } from '../shared/types';

/** 标准画布列数：保存的坐标都以 12 列画布为基准（窄屏只影响显示，见 `arrange`）。 */
export const CANVAS_COLS = 12;
/** 格子坐标的上限：与服务端 `MAX_GRID_POS` 一致（拖动不把卡片扔到荒谬的远处）。 */
export const MAX_GRID_POS = 999;

/** 布局模型版本：v2 = 12 列方形格；存档没有 `v`（或 v1）= 旧版 3 列 / 240px 行高，读取时按比例放大。 */
export const LAYOUT_VERSION = 2;
/** 旧版自由网格的画布列数（v1）：v1 → v2 的横向倍率 = 12 / 3。 */
const V1_CANVAS_COLS = 3;
/** v1 → v2 的纵向倍率：旧版一行 240px，方形格约 113–122px，按两行算。 */
const V1_SCALE_Y = 2;

/**
 * 一张卡片的定义：最小尺寸（用户不能在它之下缩放）与默认尺寸（新出现 / 加回来时用）。
 * 底座卡写死；插件卡取贡献 `data.minSize`，没声明就是 1×1。默认尺寸不会被最小尺寸挡下。
 */
export interface CardDef {
  id: string;
  minW: number;
  minH: number;
  defaultW: number;
  defaultH: number;
}

/**
 * 底座两卡的默认布局与最小尺寸：版本 8×2 + 仓库 4×2 同处第一行（旧版 2/3 + 1/3 宽，铺满 12 列）。
 * 两张都允许缩到 1×1（方形最小格）。
 */
export const BASE_CARDS: readonly CardDef[] = [
  { id: 'versions', minW: 1, minH: 1, defaultW: 8, defaultH: 2 },
  { id: 'repos', minW: 1, minH: 1, defaultW: 4, defaultH: 2 },
];

/** 底座卡的 id：布局里的保留字（已下线插件卡与它们撞名的旧档项读取时丢弃，见 `mergeLayout`）。 */
export const BASE_IDS: ReadonlySet<string> = new Set(BASE_CARDS.map((card) => card.id));

/**
 * 已退役的卡片 id：`changes`（「当前版本变更」底座卡）已从概览移除；插件概览卡已整体下线
 * （`docs/前端插件契约.md` §4.2）。读取时丢弃——旧存档里的 items / hidden 项不留空格，
 * 也不让别的卡继承旧存档里那个 id 的位置。
 */
export const RETIRED_BASE_IDS: ReadonlySet<string> = new Set(['changes']);

/** 布局里保留的卡片 id：现有底座卡与已退役的底座卡。 */
export function isReservedCardId(id: string): boolean {
  return BASE_IDS.has(id) || RETIRED_BASE_IDS.has(id);
}

/** 与服务端同一个上限（`service_overview.MAX_CARD_ID`）。 */
const MAX_CARD_ID = 120;
/** 与服务端同一条正则（`service_overview._CARD_ID_RE`，`fullmatch`）；`+` 已保证至少 1 个字符。 */
const CARD_ID_RE = /^[A-Za-z0-9_.:-]+$/;

/**
 * 卡片 id 能否进布局：服务端对 `items` / `hidden` 里的每个 id 都做这条校验（docs/项目配置规范.md §11），
 * 任一个不过整份布局 400。图表卡的 id 由前端生成、天然合规；这里仍把一道关，挡住异常构造出的 id。
 */
export function isLayoutCardId(id: string): boolean {
  return id.length <= MAX_CARD_ID && CARD_ID_RE.test(id);
}

/**
 * 一张图表卡的定义：默认 4×2（约 1/3 宽 × 一行高），能缩到 2×2；位置与大小完全由概览画布管。
 */
/** 新图表卡的默认格数：宽坐标轴图（折线 / 面积 / 柱 / 条 / 雷达 / 散点）占 4×2；
 *  紧凑方形图（数字卡 / 仪表盘 / 进度条 / 饼 / 环）占 2×2；落卡与弹窗实时预览共用这一份。 */
export const CHART_DEFAULT_CELLS = { w: 4, h: 2 } as const;
export const CHART_COMPACT_CELLS = { w: 2, h: 2 } as const;
const COMPACT_CHART_TYPES: ReadonlySet<OverviewChartType> = new Set([
  'stat',
  'gauge',
  'progress',
  'pie',
  'donut',
]);

export function defaultChartCells(type?: OverviewChartType): { readonly w: number; readonly h: number } {
  return type && COMPACT_CHART_TYPES.has(type) ? CHART_COMPACT_CELLS : CHART_DEFAULT_CELLS;
}

export function chartCard(config: OverviewChartConfig): CardDef {
  const cells = defaultChartCells(config.type);
  return { id: config.id, minW: 2, minH: 2, defaultW: cells.w, defaultH: cells.h };
}

/** 页面当前要装配的图表卡：配置只认有 id 的那一部分。 */
export function chartCards(configs: readonly OverviewChartConfig[] | undefined): CardDef[] {
  return (configs ?? []).filter((config) => config && isLayoutCardId(config.id)).map((config) => chartCard(config));
}

function isPos(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0;
}

function isSpan(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 1;
}

/** 两个矩形是否相交（布局里不再允许重叠；合并旧存档时用它消除）。 */
export function overlaps(a: CardRect, b: CardRect): boolean {
  return a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;
}

/**
 * 第一个不重叠的空位：从上到下、从左到右逐行扫描，宽度超过列数时按列数收。
 * 所有已占矩形都在 `y = maxBottom` 之前结束，所以这一行一定有位置，扫描有界。
 */
export function firstFreeSpot(occupied: readonly CardRect[], w: number, h: number, cols: number): CardRect {
  const width = Math.min(Math.max(1, w), Math.max(1, cols));
  const height = Math.max(1, h);
  const bottom = occupied.reduce((max, rect) => Math.max(max, rect.y + rect.h), 0);
  for (let y = 0; y <= bottom; y += 1) {
    for (let x = 0; x + width <= cols; x += 1) {
      const candidate = { x, y, w: width, h: height };
      if (!occupied.some((rect) => overlaps(rect, candidate))) return candidate;
    }
  }
  return { x: 0, y: bottom, w: width, h: height };
}

/** 把矩形收进 `cols` 列画布：宽钳到 `1..cols`，横坐标让右边缘不出画布，坐标不为负。 */
export function clampRect(rect: CardRect, cols: number): CardRect {
  const w = Math.min(Math.max(1, Math.round(rect.w)), Math.max(1, cols));
  return {
    x: Math.min(Math.max(0, Math.round(rect.x)), Math.max(0, cols - w)),
    y: Math.max(0, Math.min(MAX_GRID_POS, Math.round(rect.y))),
    w,
    h: Math.max(1, Math.min(99, Math.round(rect.h))),
  };
}

/** 一张带 id 的卡片矩形（让位算法的输入）。 */
interface LayoutItem extends CardRect {
  id: string;
}

/**
 * 向下让位：从矩形当前位置起逐行下移，直到不与 `placed` 里任何矩形相交（只往下，不往上、不左右挪）。
 * 到服务端的坐标上限（`MAX_GRID_POS`）就停——极端情况下保留重叠，但布局仍能通过服务端校验（正常卡片远到不了这里）。
 */
function dropBelow(rect: CardRect, placed: readonly CardRect[]): CardRect {
  let y = rect.y;
  while (y < MAX_GRID_POS && placed.some((other) => overlaps({ ...rect, y }, other))) y += 1;
  return { ...rect, y };
}

/**
 * 让位：`activeId` 这张卡保持在它刚落的矩形上，其余卡片按阅读顺序（先上后下、先左后右、同位置按数组顺序）
 * 依次检查，与已落定矩形重叠的向下让到最近的空行；横坐标、宽高不动。数组顺序保持不变（DOM / 焦点稳定）。
 */
function settleAround(items: readonly LayoutItem[], activeId: string): LayoutItem[] {
  const active = items.find((item) => item.id === activeId);
  if (!active) return [...items];
  const placed: CardRect[] = [active];
  const byId = new Map<string, CardRect>([[active.id, active]]);
  const rest = items
    .filter((item) => item.id !== activeId)
    .map((item, index) => ({ item, index }))
    .sort((a, b) => a.item.y - b.item.y || a.item.x - b.item.x || a.index - b.index);
  for (const { item } of rest) {
    const settled = dropBelow(item, placed);
    byId.set(item.id, settled);
    placed.push(settled);
  }
  return items.map((item) => ({ ...item, ...(byId.get(item.id) as CardRect) }));
}

/** 消重叠（没有「活动卡片」时，合并旧存档用）：按阅读顺序，后面的卡片给前面的让位。 */
function settleAll(items: readonly LayoutItem[]): LayoutItem[] {
  const order = items
    .map((item, index) => ({ item, index }))
    .sort((a, b) => a.item.y - b.item.y || a.item.x - b.item.x || a.index - b.index);
  const placed: CardRect[] = [];
  const byId = new Map<string, CardRect>();
  for (const { item } of order) {
    const settled = dropBelow(item, placed);
    byId.set(item.id, settled);
    placed.push(settled);
  }
  return items.map((item) => ({ ...item, ...(byId.get(item.id) as CardRect) }));
}

/** 旧版（v1）矩形 → v2：横向 ×4（12 / 3 列）、纵向 ×2（旧版一行 ≈ 现在两行）。 */
function scaleV1Rect(rect: CardRect): CardRect {
  return {
    x: rect.x * (CANVAS_COLS / V1_CANVAS_COLS),
    y: rect.y * V1_SCALE_Y,
    w: rect.w * (CANVAS_COLS / V1_CANVAS_COLS),
    h: rect.h * V1_SCALE_Y,
  };
}

/**
 * 服务端保存的布局 + 当前存在的卡片 → 要渲染的布局。
 * 形状不对的项丢掉；同一个 id 只留第一条——`items` 与 `hidden` 都算，既在 items 又在 hidden 时以 items 为准，
 * `cards` 里重复的 id 也只留第一个。v1 存档（没有 `v`）按 12 列 / 方形格的比例放大后落位；v1 的 `{id, w}` 项
 * （更早的固定画布）同样按旧口径（3 列 = 两行高）放大、位置重新落到空位；矩形越界按画布收；
 * 指向已不存在卡片的项读取时丢弃（`RETIRED_BASE_IDS` 与已下线插件卡的 id，不留空格）。
 * 合并完消一次重叠（旧存档允许叠放）。
 * `cards` 按顺序给：底座卡在前、图表卡按 charts 顺序在后。
 */
export function mergeLayout(
  saved: OverviewLayout | null | undefined,
  cards: readonly CardDef[],
  cols: number = CANVAS_COLS,
): OverviewLayout {
  const seen = new Set<string>();
  /** 卡片定义（同 id 只留第一个）：落位按默认尺寸、存过的矩形按最小尺寸抬升都要它。 */
  const byId = new Map<string, CardDef>();
  for (const card of cards) if (!byId.has(card.id)) byId.set(card.id, card);
  /** v1 存档：显式矩形与旧版宽度都要按比例放大。 */
  const legacy = saved?.v !== LAYOUT_VERSION;
  /** 存档里留下的一项：`rect` 为 null 的等第二遍落到空位（只有旧版宽度），`legacy` 是它放大后的宽高。 */
  const rows: { id: string; rect: CardRect | null; legacy?: CardRect }[] = [];
  const explicit: CardRect[] = [];
  if (saved && Array.isArray(saved.items)) {
    for (const entry of saved.items) {
      if (!entry || typeof entry !== 'object') continue;
      const raw = entry as unknown as Record<string, unknown>;
      const id = raw.id;
      if (typeof id !== 'string' || !id || seen.has(id)) continue;
      // 已退役的底座卡 id 与已下线插件卡的 id（不在 cards 里）都读取时丢弃：不留空格，
      // 也不让别的卡继承旧存档里那个 id 的位置。
      if (RETIRED_BASE_IDS.has(id) || !byId.has(id)) continue;
      if (isPos(raw.x) && isPos(raw.y) && isSpan(raw.w) && isSpan(raw.h)) {
        seen.add(id);
        const stored = { x: raw.x, y: raw.y, w: raw.w, h: raw.h };
        const rect = clampRect(legacy ? scaleV1Rect(stored) : stored, cols);
        explicit.push(rect);
        rows.push({ id, rect });
      } else if (raw.w === 1 || raw.w === 2 || raw.w === 3) {
        // 更早的固定画布：宽度保留，旧版的 3 列是整行两行高，其余一行高；按 v1 → v2 放大，位置稍后落
        seen.add(id);
        const w = raw.w * (CANVAS_COLS / V1_CANVAS_COLS);
        rows.push({ id, rect: null, legacy: { x: 0, y: 0, w, h: (raw.w === 3 ? 2 : 1) * V1_SCALE_Y } });
      }
    }
  }
  const occupied: CardRect[] = [...explicit];
  for (const row of rows) {
    if (row.rect) continue;
    // 旧版项没带位置：按存档宽度落到第一个空位（下一项再避开它）
    const legacyRect = row.legacy ?? { x: 0, y: 0, w: 1, h: 1 };
    const spot = firstFreeSpot(occupied, legacyRect.w, legacyRect.h, cols);
    row.rect = spot;
    occupied.push(spot);
  }
  const hidden: string[] = [];
  if (saved && Array.isArray(saved.hidden)) {
    for (const id of saved.hidden) {
      if (typeof id !== 'string' || !id || seen.has(id)) continue;
      // 同一条丢弃规则也管 hidden：已退役 / 已下线的 id 不留在「添加卡片」候选里。
      if (RETIRED_BASE_IDS.has(id) || !byId.has(id)) continue;
      seen.add(id);
      hidden.push(id);
    }
  }
  for (const card of cards) {
    if (seen.has(card.id)) continue;
    seen.add(card.id);
    const spot = firstFreeSpot(occupied, card.defaultW, card.defaultH, cols);
    occupied.push(spot);
    rows.push({ id: card.id, rect: spot });
  }
  const items = rows.map((row) => ({ id: row.id, ...fitMin(row.rect as CardRect, byId.get(row.id), cols) }));
  return {
    v: LAYOUT_VERSION,
    items: settleAll(items),
    hidden,
  };
}

/** 存过的矩形小于卡片现在声明的最小尺寸 → 长到最小尺寸；宽度不超过画布列数，右边缘不出画布。 */
function fitMin(rect: CardRect, card: CardDef | undefined, cols: number): CardRect {
  if (!card) return rect;
  const w = Math.min(Math.max(rect.w, card.minW), Math.max(1, cols));
  const h = Math.min(Math.max(rect.h, card.minH), 99);
  if (w === rect.w && h === rect.h) return rect;
  return { ...rect, x: Math.min(rect.x, Math.max(0, cols - w)), w, h };
}

/** 栅格里现在显示的卡片：布局里在场的那一部分（`cards` = 当前存在的卡片，底座卡在前、图表卡在后）。 */
export function visibleItems(layout: OverviewLayout, cards: readonly CardDef[]): OverviewLayout['items'] {
  const present = new Set(cards.map((card) => card.id));
  return layout.items.filter((item) => present.has(item.id));
}

/** 显示用的矩形：带 id 与最小尺寸的卡片矩形（`arrange` 的结果，页面 / 拖动 / 外壳按 id 取）。 */
export interface Placement extends CardRect {
  id: string;
  minW: number;
  minH: number;
}

/** 窗口宽度 → 画布列数（与 CSS 的 1180 / 860 断点是同一组）：标准画布 12 列；窄屏按 2 / 1 列重新打包。 */
export function columnsFor(viewportWidth: number): number {
  if (viewportWidth <= 860) return 1;
  if (viewportWidth <= 1180) return 2;
  return CANVAS_COLS;
}

/**
 * 现在要显示的矩形（`Placement`，按布局数组顺序）：
 * - 标准画布（≥12 列）：按保存的矩形显示，越界按画布收（服务端上限比画布宽，画不了那么多列）。
 * - 窄屏（1 / 2 列）：按阅读顺序（先上后下、先左后右，同位置按数组顺序）重新打包，宽度按列数收。
 *   只影响这一次显示，不改保存的布局；拖动 / 缩放在窄屏里不可用（页面据此不给手柄）。
 */
export function arrange(
  layout: OverviewLayout,
  cards: readonly CardDef[],
  cols: number = CANVAS_COLS,
): Placement[] {
  const byId = new Map<string, CardDef>();
  for (const card of cards) if (!byId.has(card.id)) byId.set(card.id, card);
  const minOf = (id: string): { minW: number; minH: number } => {
    const card = byId.get(id);
    return { minW: card?.minW ?? 1, minH: card?.minH ?? 1 };
  };
  const items = visibleItems(layout, cards);
  if (cols >= CANVAS_COLS) {
    return items.map((item) => ({ ...minOf(item.id), id: item.id, ...clampRect(item, CANVAS_COLS) }));
  }
  const ordered = items
    .map((item, index) => ({ item, index }))
    .sort((a, b) => a.item.y - b.item.y || a.item.x - b.item.x || a.index - b.index);
  const occupied: CardRect[] = [];
  return ordered.map(({ item }) => {
    const spot = firstFreeSpot(occupied, item.w, item.h, cols);
    occupied.push(spot);
    return { ...minOf(item.id), id: item.id, ...spot };
  });
}

/**
 * 拖动落格：把卡片放到 (x, y)（横坐标让整张卡留在画布内）。位置没变原样返回；变了就落位并让别的卡片向下让开——
 * 画布上不再有重叠（`settleAround`），数组顺序保持不变。
 */
export function placeAt(layout: OverviewLayout, id: string, x: number, y: number, cols: number = CANVAS_COLS): OverviewLayout {
  const item = layout.items.find((entry) => entry.id === id);
  if (!item) return layout;
  const w = Math.min(item.w, Math.max(1, cols));
  const nextX = Math.min(
    Math.max(0, Math.min(MAX_GRID_POS, Math.round(x))),
    Math.max(0, cols - w),
  );
  const nextY = Math.max(0, Math.min(MAX_GRID_POS, Math.round(y)));
  if (item.x === nextX && item.y === nextY) return layout;
  const moved = layout.items.map((entry) => (entry.id === id ? { ...entry, x: nextX, y: nextY } : entry));
  return { ...layout, items: settleAround(moved, id) };
}

/**
 * 缩放：宽高钳到这张卡的最小尺寸与画布（宽 = 列数 - 横坐标），坐标不动；放大 / 变窄撞到别的卡片时对方向下让开。
 * 已是目标值原样返回。`cols` 是当前画布列数（标准画布 12）。
 */
export function resizeItem(
  layout: OverviewLayout,
  id: string,
  w: number,
  h: number,
  card: CardDef | undefined,
  cols: number = CANVAS_COLS,
): OverviewLayout {
  const item = layout.items.find((entry) => entry.id === id);
  if (!item) return layout;
  const minW = card?.minW ?? 1;
  const minH = card?.minH ?? 1;
  const maxW = Math.max(minW, cols - item.x);
  const nextW = Math.max(minW, Math.min(maxW, Math.round(w)));
  const nextH = Math.max(minH, Math.min(99, Math.round(h)));
  if (item.w === nextW && item.h === nextH) return layout;
  const items = layout.items.map((entry) => (entry.id === id ? { ...entry, w: nextW, h: nextH } : entry));
  return { ...layout, items: settleAround(items, id) };
}

/**
 * 隐藏：从 items 移出、进 hidden；显示：从 hidden 移出、按默认尺寸落到第一个空位并追加到末尾。
 * 已是目标状态原样返回。
 */
export function setHidden(
  layout: OverviewLayout,
  id: string,
  hidden: boolean,
  card?: CardDef,
  cols: number = CANVAS_COLS,
): OverviewLayout {
  if (hidden) {
    if (!layout.items.some((item) => item.id === id) || layout.hidden.includes(id)) return layout;
    return { ...layout, items: layout.items.filter((item) => item.id !== id), hidden: [...layout.hidden, id] };
  }
  if (!layout.hidden.includes(id)) return layout;
  const spot = firstFreeSpot(layout.items, card?.defaultW ?? 1, card?.defaultH ?? 1, cols);
  return { ...layout, items: [...layout.items, { id, ...spot }], hidden: layout.hidden.filter((entry) => entry !== id) };
}

/**
 * 卡片集合里新出现的图表卡进画布：已显示不动；已隐藏按默认尺寸落回第一个空位；都没有就落到第一个空位。
 * 图表卡的定义在项目级卡片集合里（保存卡片集合成功后由页面派发本动作），布局草稿只记它的位置。
 */
export function addChartCard(
  layout: OverviewLayout,
  id: string,
  card: CardDef | undefined,
  cols: number = CANVAS_COLS,
): OverviewLayout {
  if (layout.items.some((item) => item.id === id)) return layout;
  const spot = firstFreeSpot(layout.items, card?.defaultW ?? 1, card?.defaultH ?? 1, cols);
  return {
    ...layout,
    items: [...layout.items, { id, ...spot }],
    hidden: layout.hidden.filter((entry) => entry !== id),
  };
}

/** 当前布局是否就是默认布局（自定义态的「恢复默认」据此禁用）。 */
export function isDefaultLayout(layout: OverviewLayout, cards: readonly CardDef[]): boolean {
  const grid = { v: layout.v, items: layout.items, hidden: layout.hidden };
  return JSON.stringify(grid) === JSON.stringify(mergeLayout(null, cards));
}

/**
 * 「添加卡片」面板的候选：hidden 里现在还存在的卡片（已下线 / 已删除的 id 已在合并时丢弃），按默认顺序。
 * 页面据它决定面板列什么；添加（`setHidden(…, false)`）把卡片落到第一个空位。
 */
export function addableCards(hidden: readonly string[], cards: readonly CardDef[]): string[] {
  const hiddenSet = new Set(hidden);
  return cards.filter((card) => hiddenSet.has(card.id)).map((card) => card.id);
}

/**
 * 「恢复默认」存的那份：服务端只有 PUT 没有 DELETE，清不掉那一行，就存一份空布局——
 * 合并规则下空布局与「从没存过」渲染结果相同（全部按默认矩形显示）。摆放偏好是个人文档，
 * 不携带图表卡定义（那些在项目级卡片集合里）。
 */
export function resetLayout(): OverviewLayout {
  return { v: LAYOUT_VERSION, items: [], hidden: [] };
}

/* ---------- 自定义态：查看态只读服务端那份，自定义态只改本地草稿，「完成」才 PUT 一次 ---------- */

/**
 * 布局状态（`reduceLayout` 推进，页面只接线）。
 * - `loaded`：挂载时 GET /overview/layout 已落定（成功或失败）。落定前不渲染任何卡片——否则已隐藏的卡会先按默认布局
 *   出现、带着加载骨架再消失（用户反馈的「刷新时已关闭的卡片闪加载态」）。
 * - `saved`：服务端确认的那份（原始）；null = 从没存过或读失败 → 默认布局。
 * - `draft`：自定义态的本地草稿（已与现有卡片合并）；null = 查看态。
 * - `saving`：「完成」的 PUT 在途。保存期间所有编辑动作（含取消、恢复默认）一律忽略——请求体已经发出去了，
 *   这期间的改动在成功回到查看态时必然丢掉，所以干脆不让改（页面上卡片操作与工具条同时全部禁用并显示「保存中」）。
 * - `base` / `gesture`：手势（拖动 / 缩放）开始时的草稿与那张卡的 id。手势期间每次落格都从 `base` 重算草稿，
 *   让位的卡片会跟着指针离开而回到原位（而不是越推越远）；松手 / 手柄失焦清掉这两项，草稿就是最终结果。
 *   指针与键盘共用这套语义：键盘的手势从手柄上第一次按方向键开始、焦点离开手柄时结束（见 `grab` / `release`）。
 */
export interface LayoutState {
  loaded: boolean;
  saved: OverviewLayout | null;
  draft: OverviewLayout | null;
  saving: boolean;
  base: OverviewLayout | null;
  gesture: string | null;
}

export const LAYOUT_INITIAL: LayoutState = {
  loaded: false,
  saved: null,
  draft: null,
  saving: false,
  base: null,
  gesture: null,
};

export type LayoutAction =
  /** 挂载时 GET 落定：layout 为 null = 没存过或读失败，回落默认布局。 */
  | { type: 'loaded'; layout: OverviewLayout | null }
  /** 进入自定义态：草稿从当前显示的布局（查看态那份）出发。 */
  | { type: 'enter'; current: OverviewLayout }
  /** 手势开始（拿起卡片 / 按下缩放手柄 / 键盘首次按键）：记下这次手势的起点草稿；同一张卡的重复拿起不重置起点。 */
  | { type: 'grab'; id: string }
  /** 手势结束（松手 / 中断 / 手柄失焦）：丢掉起点，落定的草稿就是最终结果；带 id 时只清掉这次手势的起点。 */
  | { type: 'release'; id?: string }
  /** 拖动落格：卡片移到 (x, y)（拖动途中每换一格发一次）。 */
  | { type: 'place'; id: string; x: number; y: number; cols?: number }
  /** 缩放手柄落格：宽高变化（钳到这张卡的最小尺寸与画布列数）。 */
  | { type: 'resize'; id: string; w: number; h: number; cards: readonly CardDef[]; cols: number }
  | { type: 'hide'; id: string }
  /** 显示一张已隐藏的卡片：落到第一个空位。 */
  | { type: 'show'; id: string; cards: readonly CardDef[]; cols: number }
  /** 卡片集合保存成功后让新图表卡进画布：落到第一个空位（已隐藏则恢复显示）。 */
  | { type: 'addChartCard'; id: string; cards: readonly CardDef[]; cols: number }
  /** 卡片集合保存成功后移掉被删除的图表卡：草稿里指向它的项一并清掉（查看态由合并规则丢弃）。 */
  | { type: 'chartRemoved'; id: string }
  /** 恢复默认：草稿换成默认布局（全部可见、默认位置与尺寸）。 */
  | { type: 'reset'; cards: readonly CardDef[] }
  /** 取消：丢掉草稿回查看态。 */
  | { type: 'cancel' }
  /** 点「完成」：进入保存中（PUT 发出去之前），之后的编辑动作一律忽略。 */
  | { type: 'save' }
  /** 「完成」的 PUT 成功：服务端那份换成刚存的那份，回查看态。 */
  | { type: 'saved'; layout: OverviewLayout }
  /** 「完成」的 PUT 失败：留在自定义态、解除保存中（草稿还在，页面提示）。 */
  | { type: 'saveFailed' };

/**
 * 自定义态的改动只改草稿、不碰 `saved`：查看态显示的始终是服务端最后一次确认的那份，
 * 「取消」丢掉草稿即可，「完成」失败时留在自定义态（页面提示）、什么都不用回滚。
 * 查看态里的编辑动作一律忽略；布局没到之前不能进入自定义态（没有可出发的基线）；保存中一律忽略编辑（见 LayoutState.saving）。
 * 手势里的落格从 `base` 重算（见 LayoutState.base）；隐藏 / 添加 / 恢复默认与手势互斥，执行时一并清掉起点。
 */
export function reduceLayout(state: LayoutState, action: LayoutAction): LayoutState {
  switch (action.type) {
    case 'loaded':
      return { ...state, loaded: true, saved: action.layout };
    case 'enter':
      return state.draft || !state.loaded ? state : { ...state, draft: action.current };
    case 'grab': {
      if (!state.draft || state.saving) return state;
      // 同一张卡重复拿起（键盘手势期间的每次按键、指针接手键盘手势）保持最初的起点；换了一张卡才重新开始手势。
      if (state.gesture === action.id) return state;
      return { ...state, base: state.draft, gesture: action.id };
    }
    case 'release':
      // 带 id 的结束（手柄失焦）只清自己那次手势：焦点移到另一张卡的手柄时，对方刚建立的起点不能被这次失焦清掉。
      if (state.base === null || (action.id !== undefined && state.gesture !== action.id)) return state;
      return { ...state, base: null, gesture: null };
    case 'place':
    case 'resize': {
      if (!state.draft || state.saving) return state;
      const from = state.base && state.gesture === action.id ? state.base : state.draft;
      const draft = applyToDraft(from, action);
      return draft === state.draft ? state : { ...state, draft };
    }
    case 'hide':
    case 'show':
    case 'addChartCard':
    case 'reset': {
      if (!state.draft || state.saving) return state;
      const draft = applyToDraft(state.draft, action);
      if (draft === state.draft && state.base === null) return state;
      return { ...state, draft, base: null, gesture: null };
    }
    case 'chartRemoved': {
      // 被删的图表卡从草稿里清掉（items 与 hidden 两处）；查看态的合并规则本来就丢未知 id，无需专门处理。
      if (!state.draft || state.saving) return state;
      const draft = {
        ...state.draft,
        items: state.draft.items.filter((item) => item.id !== action.id),
        hidden: state.draft.hidden.filter((entry) => entry !== action.id),
      };
      if (draft.items.length === state.draft.items.length && draft.hidden.length === state.draft.hidden.length) {
        return state;
      }
      return { ...state, draft, base: null, gesture: null };
    }
    case 'cancel':
      return state.draft && !state.saving ? { ...state, draft: null, base: null, gesture: null } : state;
    case 'save':
      return state.draft && !state.saving ? { ...state, saving: true } : state;
    case 'saved':
      return state.draft
        ? { ...state, saved: action.layout, draft: null, saving: false, base: null, gesture: null }
        : state;
    case 'saveFailed':
      return state.draft ? { ...state, saving: false } : state;
  }
}

function applyToDraft(
  draft: OverviewLayout,
  action: Exclude<
    LayoutAction,
    { type: 'loaded' | 'enter' | 'grab' | 'release' | 'cancel' | 'save' | 'saved' | 'saveFailed' | 'chartRemoved' }
  >,
): OverviewLayout {
  switch (action.type) {
    case 'place':
      return placeAt(draft, action.id, action.x, action.y, action.cols ?? CANVAS_COLS);
    case 'resize': {
      const card = action.cards.find((entry) => entry.id === action.id);
      return resizeItem(draft, action.id, action.w, action.h, card, action.cols);
    }
    case 'hide':
      return setHidden(draft, action.id, true);
    case 'show': {
      const card = action.cards.find((entry) => entry.id === action.id);
      return setHidden(draft, action.id, false, card, action.cols);
    }
    case 'addChartCard': {
      const card = action.cards.find((entry) => entry.id === action.id);
      return addChartCard(draft, action.id, card, action.cols);
    }
    case 'reset':
      // 画布上回默认网格（全部按默认位置与尺寸显示）；摆放偏好不携带图表卡定义。
      return mergeLayout(null, action.cards);
  }
}

/** 查看态显示的布局（服务端那份与现有卡片合并后）；布局没到之前为 null。 */
export function committedLayout(state: LayoutState, cards: readonly CardDef[]): OverviewLayout | null {
  return state.loaded ? mergeLayout(state.saved, cards) : null;
}

/** 现在要显示的布局：自定义态是草稿，否则是查看态那份；布局没到之前为 null（页面据此不渲染卡片）。 */
export function shownLayout(state: LayoutState, cards: readonly CardDef[]): OverviewLayout | null {
  return state.draft ?? committedLayout(state, cards);
}

/** 「完成」要 PUT 的那份：草稿就是默认布局时存空布局（与「恢复默认」同一份；服务端没有 DELETE）。 */
export function layoutToSave(draft: OverviewLayout, cards: readonly CardDef[]): OverviewLayout {
  return isDefaultLayout(draft, cards) ? resetLayout() : draft;
}

/* ---------- 隐藏之后的焦点：被隐藏的卡里原来有焦点时，交给哪张卡 ---------- */

/**
 * 自定义态里隐藏一张卡片之后键盘焦点该交给哪张卡（页面在这次提交后把焦点放到那张卡的第一个可用按钮上）：
 * 原位置上的下一张可见卡片——隐藏后滑到它位置上的那一张；它已是最后一张就去前一张。
 * 没有可接的（它是唯一一张，或不在 `visible` 里）返回 null，页面把焦点交给工具条的「添加卡片」——隐藏的卡现在列在那里面。
 * 不转走的话焦点就落在淡出的 ghost 里（已 aria-hidden）或随它一起掉到 body 上。
 * `visible` 是隐藏**之前**的显示顺序（按 `arrange` 的阅读顺序）。
 */
export function focusAfterHide(visible: readonly string[], id: string): string | null {
  const at = visible.indexOf(id);
  if (at < 0) return null;
  return visible[at + 1] ?? visible[at - 1] ?? null;
}
