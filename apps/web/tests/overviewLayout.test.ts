/**
 * 项目概览页（pages/project/overview）的布局规则，以纯函数为对象（OverviewPage.layout.ts，零依赖）：
 * - 自由网格：布局是 `{v, items: [{id, x, y, w, h}], hidden}`；`x` / `y` 是格子坐标、`w` / `h` 是跨格数，
 *   保存的坐标以 12 列方形格画布（CANVAS_COLS）为基准；v1 存档（没有 `v`，旧版 3 列 / 240px 行高）读取时横向 ×4、纵向 ×2。
 * - firstFreeSpot / overlaps / clampRect：第一个不重叠的空位（从上到下、从左到右）、矩形相交、把矩形收进画布。
 *   底座卡写死最小 1×1 与默认矩形，图表卡 2×2 / 4×2（插件概览卡已下线——图表卡由基座绘制）。
 * - mergeLayout：没有服务端布局 = 底座卡与图表卡按默认矩形追加到空位；存过的矩形原样保留，指向已不存在卡片的项
 *   读取时丢掉（已退役的底座卡 id 与已下线插件卡的 id 都不留空格）；v1 存档放大后落位，旧版 `{id, w}` 存档
 *   按旧宽高放大后落到空位；形状不对的项丢掉；同一 id 只留一条（items 与 hidden 都算，items 优先）；
 *   新出现的卡片落到第一个空位；合并完消一次重叠。
 * - arrange：标准画布按保存的矩形显示（越界按画布收）；窄屏（1 / 2 列）按阅读顺序重新打包（只影响显示）。
 * - placeAt / resizeItem / setHidden / resetLayout / isDefaultLayout：自由摆放的操作——卡片不允许重叠，落位 / 缩放撞到别的卡片时
 *   对方按阅读顺序向下让到最近的空行（数组顺序不变）；缩放钳到最小尺寸与画布列数；隐藏 / 显示（显示落到第一个空位）；
 *   默认布局与空布局互逆。
 * - isLayoutCardId：与服务端同一条卡片 id 校验（图表卡的 id 由前端生成、天然合规）；底座卡的 id 是保留字，
 *   已退役的底座卡 id（`changes`）与已下线插件卡的 id 读取时一并丢弃——一个 id 只对应一张卡。
 * - addableCards：「添加卡片」面板的候选 = hidden 里现在还存在的卡片，按默认顺序。
 * - addChartCard / chartRemoved：卡片集合（项目级共享文档）保存成功后的画布同步——新卡落到第一个空位
 *   （已隐藏的恢复显示）、被删的卡从草稿里清掉；查看态不用专门动作（合并规则本来就丢未知 id）。
 * - focusAfterHide：隐藏一张卡之后焦点交给哪张卡——原位置上的下一张可见卡片，已是最后一张就去前一张，唯一一张时没有可接的。
 * - columnsFor：窗口宽度 → 画布列数（1180 / 860 断点 = 12 / 2 / 1）。
 * - reduceLayout / committedLayout / shownLayout / layoutToSave：查看态 / 自定义态的状态机——布局落定前不渲染卡片；
 *   自定义态的改动只改本地草稿、不碰服务端那份；取消丢掉草稿；完成（PUT 成功）才把服务端那份换成刚存的；恢复默认只改草稿；
 *   点「完成」后进入保存中，这期间的编辑动作（含取消、恢复默认）一律忽略，失败解除保存中、草稿还在；
 *   指针手势的起点（`grab` / `release`）：手势里的落格都从起点重算，让位的卡片随指针离开回到原位。
 * 拖动落格 / 缩放的吸附与 FLIP 的几何在 overviewMotion.test.ts。组件只渲染这些结论；指针拖动、Toast 与 PUT 的接线在仓外
 * 浏览器冒烟里验，页面怎样接线只在这里锁几条（源码断言与样式断言）。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  addableCards,
  addChartCard,
  chartCard,
  chartCards,
  arrange,
  BASE_CARDS,
  BASE_IDS,
  CANVAS_COLS,
  clampRect,
  columnsFor,
  committedLayout,
  firstFreeSpot,
  focusAfterHide,
  isDefaultLayout,
  isLayoutCardId,
  isReservedCardId,
  LAYOUT_INITIAL,
  LAYOUT_VERSION,
  layoutToSave,
  mergeLayout,
  overlaps,
  placeAt,
  reduceLayout,
  resetLayout,
  RETIRED_BASE_IDS,
  resizeItem,
  setHidden,
  shownLayout,
  visibleItems,
  type CardDef,
  type LayoutAction,
  type LayoutState,
} from '../src/pages/project/overview/OverviewPage.layout.ts';
import type { OverviewChartConfig, OverviewLayout } from '../src/pages/project/shared/types.ts';

const ids = (layout: OverviewLayout) => layout.items.map((item) => item.id);
const rects = (layout: OverviewLayout) => layout.items.map(({ x, y, w, h }) => ({ x, y, w, h }));
/** 底座两卡 + 两个插件卡（第一个最小 2×1，第二个最小 1×2）。 */
const plugA: CardDef = { id: 'plug-a.card', minW: 2, minH: 1, defaultW: 4, defaultH: 2 };
const plugB: CardDef = { id: 'plug-b.card', minW: 1, minH: 2, defaultW: 4, defaultH: 2 };
const cards = [...BASE_CARDS, plugA, plugB];

const LINE_CHART: OverviewChartConfig = {
  id: 'chart-line-test',
  type: 'line',
  title: '样例折线',
  color: '#1677ff',
  smooth: true,
  legend: true,
  lineWidth: 3,
};

/* ---------- 卡片定义：最小尺寸与默认矩形 ---------- */

test('base cards pin their minimum and default rectangles', () => {
  // 版本 8×2 + 仓库 4×2 同处第一行（铺满 12 列）；两张都允许缩到 1×1
  assert.deepEqual(BASE_CARDS, [
    { id: 'versions', minW: 1, minH: 1, defaultW: 8, defaultH: 2 },
    { id: 'repos', minW: 1, minH: 1, defaultW: 4, defaultH: 2 },
  ]);
  assert.deepEqual([...BASE_IDS], ['versions', 'repos']);
  // 「当前版本变更」卡已退役：id 仍保留，旧存档不会把它留给同名插件卡
  assert.deepEqual([...RETIRED_BASE_IDS], ['changes']);
  assert.equal(isReservedCardId('changes'), true);
  assert.equal(isReservedCardId('versions'), true);
  assert.equal(isReservedCardId('plug-a.card'), false);
  assert.equal(CANVAS_COLS, 12);
  assert.equal(LAYOUT_VERSION, 2);
});

/* ---------- 合并：默认布局、存档、旧版迁移 ---------- */

test('without a saved layout every card opens at its default rectangle at the first free spot', () => {
  // versions 8×2 (0,0) + repos 4×2 (8,0) 铺满第一行；两张插件卡默认 4×2，依次落到第二行
  assert.deepEqual(mergeLayout(null, cards), {
    v: 2,
    items: [
      { id: 'versions', x: 0, y: 0, w: 8, h: 2 },
      { id: 'repos', x: 8, y: 0, w: 4, h: 2 },
      { id: 'plug-a.card', x: 0, y: 2, w: 4, h: 2 },
      { id: 'plug-b.card', x: 4, y: 2, w: 4, h: 2 },
    ],
    hidden: [],
  });
  assert.deepEqual(mergeLayout(undefined, cards), mergeLayout(null, cards));
});

test('a saved v2 layout keeps its rectangles, order and hidden list, and drops ids of cards that no longer exist', () => {
  const saved: OverviewLayout = {
    v: 2,
    items: [
      { id: 'plug-gone.card', x: 0, y: 0, w: 1, h: 1 },
      { id: 'repos', x: 0, y: 2, w: 1, h: 1 },
      { id: 'plug-gone.card2', x: 1, y: 2, w: 2, h: 1 },
    ],
    hidden: ['versions', 'plug-b.card', 'plug-gone-hidden.card'],
  };
  const layout = mergeLayout(saved, cards);
  // 不在场的 id（已下线插件卡的遗留）读取时丢掉、不留空格；缺的 plug-a 落到第一个空位（plug-b 在 hidden 里，不追加）
  assert.deepEqual(ids(layout), ['repos', 'plug-a.card']);
  assert.deepEqual(rects(layout), [
    { x: 0, y: 2, w: 1, h: 1 },
    { x: 0, y: 0, w: 4, h: 2 },
  ]);
  assert.deepEqual(layout.hidden, ['versions', 'plug-b.card']);
});

test('the retired changes card is dropped from a saved layout and frees its cells for the cards that still exist', () => {
  // 旧存档里「当前版本变更」卡占着第一行：读取时连 items 与 hidden 里的项一起丢掉，不留空格
  const saved: OverviewLayout = {
    v: 2,
    items: [{ id: 'changes', x: 0, y: 0, w: 8, h: 2 }],
    hidden: ['changes'],
  };
  const layout = mergeLayout(saved, BASE_CARDS);
  assert.deepEqual(ids(layout), ['versions', 'repos']);
  assert.deepEqual(rects(layout), [
    { x: 0, y: 0, w: 8, h: 2 },
    { x: 8, y: 0, w: 4, h: 2 },
  ]);
  assert.deepEqual(layout.hidden, []);
});

test('a saved rectangle outside the canvas is clamped, and overlapping rectangles are separated on load', () => {
  const saved: OverviewLayout = {
    v: 2,
    items: [
      { id: 'versions', x: 9, y: 0, w: 9, h: 1 },
      { id: 'repos', x: 2, y: 5, w: 1, h: 1 },
      { id: 'plug-gone.card', x: 2, y: 5, w: 1, h: 1 },
    ],
    hidden: [],
  };
  const layout = mergeLayout(saved, cards);
  // plug-gone.card 已不在场：读取时丢掉，不参与让位
  assert.deepEqual(rects(layout).slice(0, 2), [
    { x: 3, y: 0, w: 9, h: 1 },
    { x: 2, y: 5, w: 1, h: 1 },
  ]);
  // 缺的卡照常找空位
  assert.equal(ids(layout).includes('plug-a.card'), true);
});

test('a saved rectangle smaller than the card\'s declared minimum grows to the minimum', () => {
  // 插件升级后把 minSize 从 1×1 调到 2×1：用户存过的 1×1 不再合法，加载时就长到最小尺寸
  const saved: OverviewLayout = { v: 2, items: [{ id: 'plug-a.card', x: 0, y: 0, w: 1, h: 1 }], hidden: [] };
  assert.deepEqual(
    mergeLayout(saved, cards).items.find((item) => item.id === 'plug-a.card'),
    { id: 'plug-a.card', x: 0, y: 0, w: 2, h: 1 },
  );
  // 默认布局本身就满足最小尺寸：原样
  assert.deepEqual(
    mergeLayout(null, cards).items.find((item) => item.id === 'plug-a.card'),
    { id: 'plug-a.card', x: 0, y: 2, w: 4, h: 2 },
  );
  // 长宽时右边缘不出画布：存档在最后一列（x = 11）的 1×1 长到 2 列后横坐标收到 10
  assert.deepEqual(
    mergeLayout({ v: 2, items: [{ id: 'plug-a.card', x: 11, y: 0, w: 1, h: 1 }], hidden: [] }, cards).items.find(
      (item) => item.id === 'plug-a.card',
    ),
    { id: 'plug-a.card', x: 10, y: 0, w: 2, h: 1 },
  );
});

test('a v1 layout (no v) is scaled ×4 horizontally and ×2 vertically so positions survive the finer grid', () => {
  // 旧版自由网格：3 列、240px 行高；版本 2×1 + 仓库 1×1 第一行
  const v1: OverviewLayout = {
    items: [
      { id: 'versions', x: 0, y: 0, w: 2, h: 1 },
      { id: 'repos', x: 2, y: 0, w: 1, h: 1 },
    ],
    hidden: [],
  };
  assert.deepEqual(rects(mergeLayout(v1, BASE_CARDS)), [
    { x: 0, y: 0, w: 8, h: 2 },
    { x: 8, y: 0, w: 4, h: 2 },
  ]);
  // 保存过 v: 2 的布局不再放大
  assert.deepEqual(
    rects(mergeLayout({ v: 2, items: [{ id: 'repos', x: 2, y: 0, w: 1, h: 1 }], hidden: [] }, BASE_CARDS)).slice(0, 1),
    [{ x: 2, y: 0, w: 1, h: 1 }],
  );
});

test('legacy {id, w} entries keep their old width and height (scaled to the new grid) but get a fresh free spot', () => {
  const saved = { items: [{ id: 'plug-a.card', w: 3 }], hidden: [] } as unknown as OverviewLayout;
  const layout = mergeLayout(saved, cards);
  // 旧版的 3 列 = 整行两行高 → 新网格 12×4；位置重新落到空位；其它卡按默认矩形追加在它后面
  assert.deepEqual(ids(layout), ['plug-a.card', 'versions', 'repos', 'plug-b.card']);
  assert.deepEqual(rects(layout)[0], { x: 0, y: 0, w: 12, h: 4 });
  assert.deepEqual(rects(layout)[1], { x: 0, y: 4, w: 8, h: 2 });
  assert.deepEqual(rects(layout)[2], { x: 8, y: 4, w: 4, h: 2 });
  assert.deepEqual(rects(layout)[3], { x: 0, y: 6, w: 4, h: 2 });
  // 旧版 1 / 2 列都是一行高 → 新网格 4×2 / 8×2
  const small = { items: [{ id: 'versions', w: 2 }, { id: 'repos', w: 1 }], hidden: [] } as unknown as OverviewLayout;
  assert.deepEqual(rects(mergeLayout(small, BASE_CARDS)).slice(0, 2), [
    { x: 0, y: 0, w: 8, h: 2 },
    { x: 8, y: 0, w: 4, h: 2 },
  ]);
});

test('malformed entries are dropped and an id in both items and hidden counts as visible', () => {
  const saved = {
    v: 2,
    items: [
      { id: 'versions', x: 0, y: 0, w: 8, h: 2 },
      { id: 42, x: 0, y: 0, w: 1, h: 1 },
      { id: '', x: 0, y: 0, w: 1, h: 1 },
      { id: 'plug-gone.card', x: 0, y: 0, w: '12', h: 1 },
      'junk',
      null,
      { id: 'versions', x: 1, y: 0, w: 1, h: 1 },
    ],
    hidden: ['versions', 7, 'plug-a.card', 'plug-a.card'],
  } as unknown as OverviewLayout;
  const layout = mergeLayout(saved, cards);
  // versions 只留第一条；plug-gone 的矩形认不出、也没旧版宽度 → 丢掉；hidden 只留有效且没出现过的，缺的卡按默认矩形追加
  assert.deepEqual(ids(layout), ['versions', 'repos', 'plug-b.card']);
  assert.deepEqual(layout.hidden, ['plug-a.card']);
  // 不是数组的键按空处理
  assert.deepEqual(mergeLayout({ items: 'x', hidden: 1 } as unknown as OverviewLayout, BASE_CARDS), {
    v: 2,
    items: [
      { id: 'versions', x: 0, y: 0, w: 8, h: 2 },
      { id: 'repos', x: 8, y: 0, w: 4, h: 2 },
    ],
    hidden: [],
  });
});

test('mergeLayout keeps one entry per id even when cards itself repeats an id', () => {
  const repeated = [
    { id: 'versions', minW: 1, minH: 1, defaultW: 2, defaultH: 1 },
    { id: 'plug.card', minW: 1, minH: 1, defaultW: 1, defaultH: 1 },
    { id: 'versions', minW: 1, minH: 1, defaultW: 1, defaultH: 1 },
    { id: 'plug.card', minW: 2, minH: 1, defaultW: 2, defaultH: 1 },
  ];
  assert.deepEqual(ids(mergeLayout(null, repeated)), ['versions', 'plug.card']);
  // 存过的布局里已有这两个 id（一个可见、一个隐藏）：以存档为准，cards 里重复的不追加
  assert.deepEqual(
    mergeLayout({ v: 2, items: [{ id: 'plug.card', x: 1, y: 2, w: 1, h: 1 }], hidden: ['versions'] }, repeated),
    { v: 2, items: [{ id: 'plug.card', x: 1, y: 2, w: 1, h: 1 }], hidden: ['versions'] },
  );
});

test('visibleItems lists only the cards that exist, in layout order', () => {
  const layout: OverviewLayout = {
    items: [
      { id: 'plug-gone.card', x: 0, y: 0, w: 1, h: 1 },
      { id: 'versions', x: 1, y: 0, w: 2, h: 1 },
      { id: 'plug-x.card', x: 1, y: 1, w: 2, h: 1 },
      { id: 'repos', x: 0, y: 1, w: 1, h: 1 },
    ],
    hidden: [],
  };
  assert.deepEqual(visibleItems(layout, cards).map((item) => item.id), ['versions', 'repos']);
  const plain = mergeLayout(null, BASE_CARDS);
  assert.deepEqual(visibleItems(plain, BASE_CARDS), plain.items);
});

/* ---------- 图表卡：定义在项目级卡片集合里，布局只记位置与尺寸 ---------- */

test('mergeLayout keeps a chart card placement and ignores chart styles left in a legacy layout', () => {
  const saved: OverviewLayout = {
    v: 2,
    items: [
      { id: 'versions', x: 0, y: 0, w: 8, h: 2 },
      { id: LINE_CHART.id, x: 0, y: 2, w: 6, h: 4 },
    ],
    hidden: [],
    // 旧存档里随个人布局存的 charts 是遗留数据：新前端只认项目级卡片集合，读取时忽略。
    charts: [LINE_CHART],
  } as OverviewLayout;
  const layout = mergeLayout(saved, [...BASE_CARDS, chartCard(LINE_CHART)]);
  assert.equal('charts' in layout, false);
  assert.deepEqual(layout.items.find((item) => item.id === LINE_CHART.id), {
    id: LINE_CHART.id,
    x: 0,
    y: 2,
    w: 6,
    h: 4,
  });
  const legacy = mergeLayout(
    { items: [{ id: 'versions', x: 0, y: 0, w: 2, h: 1 }], hidden: [], charts: [LINE_CHART] } as unknown as OverviewLayout,
    BASE_CARDS,
  );
  assert.equal('charts' in legacy, false);
});

test('addChartCard places a chart card from the card set at the first free spot without moving existing cards', () => {
  const layout = mergeLayout(null, BASE_CARDS);
  const next = addChartCard(layout, LINE_CHART.id, chartCard(LINE_CHART));
  assert.deepEqual(next.items.find((item) => item.id === LINE_CHART.id), {
    id: LINE_CHART.id,
    x: 0,
    y: 2,
    w: 4,
    h: 2,
  });
  assert.deepEqual(next.items.slice(0, 2), layout.items);
  // 已在画布上的卡：原样返回（重复派发不产生第二张）
  assert.equal(addChartCard(next, LINE_CHART.id, chartCard(LINE_CHART)), next);
});

test('addChartCard restores a hidden chart card without touching other cards', () => {
  const hidden = setHidden(addChartCard(mergeLayout(null, BASE_CARDS), LINE_CHART.id, chartCard(LINE_CHART)), LINE_CHART.id, true);
  const next = addChartCard(hidden, LINE_CHART.id, chartCard(LINE_CHART));
  assert.deepEqual(ids(next).at(-1), LINE_CHART.id);
  assert.deepEqual(next.hidden, []);
});

/* ---------- 显示：标准画布 vs 窄屏重新打包 ---------- */

test('on the standard canvas arrange shows the saved rectangles (clamped), in layout order', () => {
  const layout: OverviewLayout = {
    items: [
      { id: 'repos', x: 0, y: 0, w: 9, h: 2 },
      { id: 'versions', x: 0, y: 2, w: 2, h: 1 },
    ],
    hidden: [],
  };
  const placements = arrange(layout, BASE_CARDS, 12);
  assert.deepEqual(placements, [
    { id: 'repos', x: 0, y: 0, w: 9, h: 2, minW: 1, minH: 1 },
    { id: 'versions', x: 0, y: 2, w: 2, h: 1, minW: 1, minH: 1 },
  ]);
});

test('on narrow screens arrange repacks the cards in reading order without touching the saved layout', () => {
  const layout = mergeLayout(null, BASE_CARDS);
  const snapshot = JSON.stringify(layout);
  // 2 列：versions（8×2）占满前两行，repos（4×2）落到第三行
  const two = arrange(layout, BASE_CARDS, 2);
  assert.deepEqual(
    two.map(({ id, x, y, w, h }) => [id, x, y, w, h]),
    [
      ['versions', 0, 0, 2, 2],
      ['repos', 0, 2, 2, 2],
    ],
  );
  // 1 列：全部整列、按顺序往下
  assert.deepEqual(
    arrange(layout, BASE_CARDS, 1).map(({ id, x, y, w, h }) => [id, x, y, w, h]),
    [
      ['versions', 0, 0, 1, 2],
      ['repos', 0, 2, 1, 2],
    ],
  );
  assert.equal(JSON.stringify(layout), snapshot, 'arrange only decides what to display');
  // 不在场的卡片不出现
  const withStale: OverviewLayout = {
    ...layout,
    items: [{ id: 'plug-gone.card', x: 0, y: 0, w: 1, h: 1 }, ...layout.items],
  };
  assert.equal(arrange(withStale, BASE_CARDS, 2).some((one) => one.id === 'plug-gone.card'), false);
});

test('columnsFor matches the CSS breakpoints', () => {
  assert.equal(columnsFor(1920), 12);
  assert.equal(columnsFor(1181), 12);
  assert.equal(columnsFor(1180), 2);
  assert.equal(columnsFor(1024), 2);
  assert.equal(columnsFor(861), 2);
  assert.equal(columnsFor(860), 1);
  assert.equal(columnsFor(560), 1);
});

/* ---------- 自由摆放的操作 ---------- */

test('placeAt moves the card to the given cell, keeps the array order and pushes colliding cards down', () => {
  const layout = mergeLayout(null, BASE_CARDS);
  const moved = placeAt(layout, 'versions', 2, 0);
  assert.deepEqual(ids(moved), ['versions', 'repos'], 'the array order is stable');
  assert.deepEqual(moved.items[0], { id: 'versions', x: 2, y: 0, w: 8, h: 2 });
  // 仓库卡被版本卡（x 2..10）盖住：向下让到版本卡下面
  assert.deepEqual(moved.items[1], { id: 'repos', x: 8, y: 2, w: 4, h: 2 });
  assert.equal(moved.items.some((a, i) => moved.items.slice(i + 1).some((b) => overlaps(a, b))), false);
  // 负坐标钳到 0，小数四舍五入；上限 999
  assert.deepEqual(
    placeAt(layout, 'repos', -3.2, 4.6).items.find((item) => item.id === 'repos'),
    { id: 'repos', x: 0, y: 5, w: 4, h: 2 },
  );
  assert.deepEqual(
    placeAt(layout, 'repos', 0, 5000).items.find((item) => item.id === 'repos'),
    { id: 'repos', x: 0, y: 999, w: 4, h: 2 },
  );
  // 位置没变、找不到的 id：原样返回（同一个对象）
  assert.equal(placeAt(layout, 'repos', 8, 0), layout);
  assert.equal(placeAt(layout, 'nope', 1, 1), layout);
  // hidden 不动
  assert.deepEqual(placeAt({ ...layout, hidden: ['x'] }, 'repos', 0, 0).hidden, ['x']);
});

test('resizeItem clamps to the card minimum and the canvas width, never moves the card, and pushes colliding cards down', () => {
  const layout = mergeLayout(null, cards);
  // 插件卡最小 2×1：拖到 1×1 也回到 2×1
  const shrunk = resizeItem(layout, 'plug-a.card', 1, 1, plugA, 12);
  assert.deepEqual(shrunk.items.find((item) => item.id === 'plug-a.card'), {
    id: 'plug-a.card',
    x: 0,
    y: 2,
    w: 2,
    h: 1,
  });
  assert.equal(resizeItem(shrunk, 'plug-a.card', 1, 1, plugA, 12), shrunk, 'already at the minimum: unchanged');
  const grown = resizeItem(shrunk, 'plug-a.card', 6, 4, plugA, 12);
  assert.deepEqual(grown.items.find((item) => item.id === 'plug-a.card'), {
    id: 'plug-a.card',
    x: 0,
    y: 2,
    w: 6,
    h: 4,
  });
  // 放大的卡撞到插件 B：它向下让开
  assert.deepEqual(grown.items.find((item) => item.id === 'plug-b.card'), {
    id: 'plug-b.card',
    x: 4,
    y: 6,
    w: 4,
    h: 2,
  });
  // 横坐标在最后一列（x = 11）时只剩 1 列宽；高度到 99 封顶
  const edge: OverviewLayout = { v: 2, items: [{ id: 'a', x: 11, y: 0, w: 1, h: 1 }], hidden: [] };
  assert.deepEqual(resizeItem(edge, 'a', 3, 1000, undefined, 12).items[0], { id: 'a', x: 11, y: 0, w: 1, h: 99 });
  // 找不到的 id：原样返回
  assert.equal(resizeItem(layout, 'nope', 1, 1, undefined, 12), layout);
});

test('setHidden moves a card between items and hidden; showing it lands on the first free spot with its default size', () => {
  const layout = mergeLayout(null, BASE_CARDS);
  const hidden = setHidden(layout, 'versions', true);
  assert.deepEqual(ids(hidden), ['repos']);
  assert.deepEqual(hidden.hidden, ['versions']);
  assert.equal(setHidden(hidden, 'versions', true), hidden, 'already hidden: unchanged');
  assert.equal(setHidden(layout, 'nope', true), layout);
  // 显示：版本卡按默认 8×2 落到第一个空位（第一行左边被让出来了），并追加到末尾
  const shown = setHidden(hidden, 'versions', false, BASE_CARDS[0], 12);
  assert.deepEqual(ids(shown), ['repos', 'versions']);
  assert.deepEqual(shown.items.at(-1), { id: 'versions', x: 0, y: 0, w: 8, h: 2 });
  assert.deepEqual(shown.hidden, []);
  assert.equal(setHidden(shown, 'versions', false, BASE_CARDS[0], 12), shown, 'already visible: unchanged');
  // 没给卡片定义：按 1×1 落位
  assert.deepEqual(setHidden(hidden, 'versions', false).items.at(-1), { id: 'versions', x: 0, y: 0, w: 1, h: 1 });
});

test('addableCards lists hidden cards that still exist, in default order, for the add-cards panel', () => {
  assert.deepEqual(addableCards(['plug-gone.card', 'repos', 'versions'], cards), ['versions', 'repos']);
  assert.deepEqual(addableCards([], cards), []);
  assert.deepEqual(addableCards(['versions', 'plug-a.card'], BASE_CARDS), ['versions']);
  assert.deepEqual(addableCards(['changes', 'versions', 'repos'], BASE_CARDS), ['versions', 'repos']);
});

test('resetLayout is an empty layout which merges back to the default', () => {
  const empty = resetLayout();
  assert.deepEqual(empty, { v: 2, items: [], hidden: [] });
  assert.deepEqual(mergeLayout(empty, cards), mergeLayout(null, cards));
  assert.equal(isDefaultLayout(mergeLayout(empty, cards), cards), true);
  assert.equal(isDefaultLayout(mergeLayout(null, cards), cards), true);
  assert.equal(isDefaultLayout(placeAt(mergeLayout(null, cards), 'versions', 0, 1), cards), false);
  assert.equal(isDefaultLayout(setHidden(mergeLayout(null, cards), 'versions', true), cards), false);
  // 存过的布局里留着已下线卡片的项：读取时丢弃，合并结果就是默认布局（旧档自愈，不用恢复默认）
  const stale = mergeLayout({ v: 2, items: [{ id: 'gone', x: 0, y: 0, w: 1, h: 1 }], hidden: [] }, BASE_CARDS);
  assert.equal(isDefaultLayout(stale, BASE_CARDS), true);
});

test('every operation returns a new object and never mutates its input', () => {
  const layout = mergeLayout(null, cards);
  const snapshot = JSON.stringify(layout);
  const stale: OverviewLayout = {
    items: [
      { id: 'plug-gone.card', x: 0, y: 0, w: 1, h: 1 },
      { id: 'versions', x: 1, y: 0, w: 2, h: 1 },
    ],
    hidden: [],
  };
  const staleSnapshot = JSON.stringify(stale);
  arrange(stale, cards, 2);
  visibleItems(stale, cards);
  placeAt(layout, 'versions', 1, 1);
  resizeItem(layout, 'repos', 1, 1, BASE_CARDS[1], 12);
  setHidden(layout, 'versions', true);
  mergeLayout(layout, cards);
  assert.equal(JSON.stringify(layout), snapshot);
  assert.equal(JSON.stringify(stale), staleSnapshot);
});

/* ---------- 隐藏之后的焦点：焦点原本在被隐藏的卡里时，提交后交给下一张可见卡片（规则在 focusAfterHide，页面只接线） ---------- */

test('focusAfterHide names the card that slides into the hidden card\'s place, the one before it when it was last, nothing when it was the only card', () => {
  const order = ['versions', 'repos', 'plug-a.card'];
  assert.equal(focusAfterHide(order, 'versions'), 'repos');
  assert.equal(focusAfterHide(order, 'repos'), 'plug-a.card');
  assert.equal(focusAfterHide(order, 'plug-a.card'), 'repos');
  assert.equal(focusAfterHide(['plug-a.card'], 'plug-a.card'), null);
  assert.equal(focusAfterHide(order, 'nope'), null);
  assert.equal(focusAfterHide([], 'versions'), null);
  assert.deepEqual(order, ['versions', 'repos', 'plug-a.card']);
});

/* ---------- 卡片 id 校验（与服务端同一条：1–120 个字符、^[A-Za-z0-9_.:-]+$） ---------- */

test('isLayoutCardId accepts exactly what the server accepts', () => {
  for (const id of ['versions', 'repos', 'changes', 'plug-a.card', 'a:b', 'a_b-c', 'x.y:z-w_1']) {
    assert.equal(isLayoutCardId(id), true, id);
  }
  assert.equal(isLayoutCardId('a'.repeat(120)), true, '120 chars is the limit');
  assert.equal(isLayoutCardId('a'.repeat(121)), false, '121 chars is over the limit');
  for (const id of ['', '用例统计', 'my card', '卡片.card', 'a/b', 'a\\b', 'a+b', 'a\tb', 'card\n', '中文.card', 'a b']) {
    assert.equal(isLayoutCardId(id), false, JSON.stringify(id));
  }
});

/* ---------- 保留字与旧档垃圾：布局里一个 id 只对应一张卡 ---------- */

test('ids that no longer resolve (retired base cards, retired plugin cards) are dropped from items and hidden alike', () => {
  const okCard: CardDef = { id: 'plug-ok.card', minW: 1, minH: 1, defaultW: 4, defaultH: 2 };
  const withRetired = [...BASE_CARDS, okCard];
  assert.deepEqual(ids(mergeLayout(null, withRetired)), ['versions', 'repos', 'plug-ok.card']);
  const saved: OverviewLayout = {
    v: 2,
    items: [
      { id: 'plug-ok.card', x: 0, y: 0, w: 3, h: 1 },
      { id: 'versions', x: 0, y: 1, w: 1, h: 1 },
      // 已下线插件卡的遗留 id：读取时丢掉、不留空格
      { id: 'legacy-plugin.overview-card', x: 2, y: 2, w: 4, h: 2 },
    ],
    // 已退役的 changes 与已下线插件卡留在旧存档的 hidden 里：读取时丢掉
    hidden: ['changes', 'legacy-plugin.overview-card'],
  };
  const merged = mergeLayout(saved, withRetired);
  // 缺的 repos 落到第一个空位（plug-ok 右侧）
  assert.deepEqual(ids(merged), ['plug-ok.card', 'versions', 'repos']);
  assert.deepEqual(merged.hidden, []);
  // 没存过布局的用户进自定义态改一处再「完成」：PUT 的那份里 id 不重复（重复的话服务端整份 400 invalid_layout）
  const view = run([{ type: 'loaded', layout: null }]);
  const editing = run([{ type: 'enter', current: must(committedLayout(view, withRetired)) }], view);
  const changed = run([{ type: 'place', id: 'plug-ok.card', x: 0, y: 0 }, { type: 'resize', id: 'repos', w: 3, h: 2, cards: withRetired, cols: 12 }], editing);
  const body = layoutToSave(must(changed.draft), withRetired);
  assert.equal(new Set(ids(body)).size, ids(body).length);
  // 隐藏「版本」只动这一张：布局里 versions 只有一条
  const hidden = run([{ type: 'hide', id: 'versions' }], editing);
  assert.deepEqual(ids(must(hidden.draft)).includes('versions'), false);
  assert.deepEqual(must(hidden.draft).hidden, ['versions']);
});

/* ---------- 查看态 / 自定义态：布局落定前不渲染；改动只改草稿；完成才换掉服务端那份 ---------- */

function run(actions: LayoutAction[], start: LayoutState = LAYOUT_INITIAL) {
  let state = start;
  for (const action of actions) state = reduceLayout(state, action);
  return state;
}
const L = (order: string[], hidden: string[] = []): OverviewLayout => ({
  v: 2,
  items: order.map((id, index) => ({ id, x: index % 3, y: Math.floor(index / 3), w: 1, h: 1 })),
  hidden,
});
function must<T>(value: T | null): T {
  if (value === null) throw new Error('expected a layout');
  return value;
}
/** 服务端存过的一份：仓库在前、版本隐藏。 */
const SAVED = L(['repos'], ['versions']);
const loaded = run([{ type: 'loaded', layout: SAVED }]);

test('nothing is shown before the layout GET settles; a failed GET (null) falls back to the default layout', () => {
  assert.deepEqual(LAYOUT_INITIAL, { loaded: false, saved: null, draft: null, saving: false, base: null, gesture: null });
  assert.equal(committedLayout(LAYOUT_INITIAL, BASE_CARDS), null);
  assert.equal(shownLayout(LAYOUT_INITIAL, BASE_CARDS), null);
  const fresh = run([{ type: 'loaded', layout: null }]);
  assert.deepEqual(fresh, { loaded: true, saved: null, draft: null, saving: false, base: null, gesture: null });
  assert.deepEqual(committedLayout(fresh, BASE_CARDS), mergeLayout(null, BASE_CARDS));
  assert.deepEqual(committedLayout(loaded, BASE_CARDS), mergeLayout(SAVED, BASE_CARDS));
  assert.deepEqual(must(committedLayout(loaded, BASE_CARDS)).hidden, ['versions']);
});

test('entering customize mode starts a draft from the committed layout; edits only touch the draft', () => {
  const committed = mergeLayout(SAVED, BASE_CARDS);
  const editing = run([{ type: 'enter', current: committed }], loaded);
  assert.equal(editing.draft, committed);
  assert.equal(editing.saved, SAVED, 'the server copy is untouched');
  assert.equal(shownLayout(editing, BASE_CARDS), committed);
  const moved = run([{ type: 'place', id: 'repos', x: 1, y: 0 }], editing);
  assert.deepEqual(moved.draft?.items.at(-1), { id: 'repos', x: 1, y: 0, w: 1, h: 1 });
  assert.deepEqual(committedLayout(moved, BASE_CARDS), committed, 'view layout unchanged by edits');
  assert.equal(shownLayout(moved, BASE_CARDS), moved.draft);
  // 已是自定义态再 enter：保留当前草稿
  assert.equal(reduceLayout(moved, { type: 'enter', current: committed }), moved);
});

test('a pointer gesture recomputes every move from its starting draft: colliding cards move away and come back when the card leaves', () => {
  const editing = run([{ type: 'enter', current: mergeLayout(null, BASE_CARDS) }], loaded);
  const grabbed = run([{ type: 'grab', id: 'versions' }], editing);
  assert.equal(grabbed.base, editing.draft);
  assert.equal(grabbed.gesture, 'versions');
  // 版本卡拖到仓库卡上：仓库卡向下让开
  const over = run([{ type: 'place', id: 'versions', x: 2, y: 0 }], grabbed);
  assert.deepEqual(must(over.draft).items.find((item) => item.id === 'repos'), {
    id: 'repos',
    x: 8,
    y: 2,
    w: 4,
    h: 2,
  });
  // 拖回原位：从手势起点重算，仓库卡回到第一行——不会越推越远
  const back = run([{ type: 'place', id: 'versions', x: 0, y: 0 }], over);
  assert.deepEqual(must(back.draft), must(editing.draft));
  // 松手丢掉起点：之后的编辑从当前草稿出发
  const released = run([{ type: 'release' }], back);
  assert.equal(released.base, null);
  assert.equal(released.gesture, null);
  assert.equal(released.draft, back.draft);
  // 没有手势时 release 是空操作
  assert.equal(reduceLayout(editing, { type: 'release' }), editing);
});

test('a keyboard gesture keeps the draft it started from: moving a card away and back brings displaced cards home too', () => {
  const editing = run([{ type: 'enter', current: mergeLayout(null, BASE_CARDS) }], loaded);
  // 键盘第一次按方向键：拿起这张卡（页面每次按键都会再拿一次，同一张卡不重置起点）
  const first = run([{ type: 'grab', id: 'versions' }, { type: 'place', id: 'versions', x: 2, y: 0 }], editing);
  assert.equal(first.base, editing.draft);
  assert.equal(first.gesture, 'versions');
  assert.deepEqual(must(first.draft).items.find((item) => item.id === 'repos'), {
    id: 'repos',
    x: 8,
    y: 2,
    w: 4,
    h: 2,
  });
  // 继续按键（每次都会 grab 同一张卡）：起点不变，草稿仍从起点重算
  const again = run([{ type: 'grab', id: 'versions' }, { type: 'place', id: 'versions', x: 3, y: 0 }], first);
  assert.equal(again.base, editing.draft, 'repeated grabs by the same card keep the first press as the gesture start');
  // 移回原位：从起点重算，让位的卡片回到原位——不是只向下推、回不来（WHTEST-1257）
  const back = run([{ type: 'grab', id: 'versions' }, { type: 'place', id: 'versions', x: 0, y: 0 }], again);
  assert.deepEqual(must(back.draft), must(editing.draft));
  // 焦点移到另一张卡的手柄：开始新的手势；上一张卡迟到的失焦（blur 在 pointerdown 之后）不清这次手势的起点
  const other = run([{ type: 'grab', id: 'repos' }], back);
  assert.equal(other.gesture, 'repos');
  assert.equal(other.base, back.draft);
  assert.equal(reduceLayout(other, { type: 'release', id: 'versions' }), other);
  const released = run([{ type: 'release', id: 'repos' }], other);
  assert.equal(released.base, null);
  assert.equal(released.gesture, null);
  assert.equal(released.draft, back.draft);
});

test('edit actions are ignored in view mode and before the layout has loaded', () => {
  const view = loaded;
  for (const action of [
    { type: 'place', id: 'repos', x: 0, y: 0 },
    { type: 'resize', id: 'repos', w: 3, h: 2, cards: BASE_CARDS, cols: 12 },
    { type: 'hide', id: 'repos' },
    { type: 'show', id: 'versions', cards: BASE_CARDS, cols: 12 },
    { type: 'reset', cards: BASE_CARDS },
    { type: 'grab', id: 'repos' },
    { type: 'release' },
  ] as LayoutAction[]) {
    assert.equal(reduceLayout(view, action), view, action.type);
    assert.equal(reduceLayout(LAYOUT_INITIAL, action), LAYOUT_INITIAL, `${action.type} before loaded`);
  }
  for (const action of [
    { type: 'save' },
    { type: 'saveFailed' },
    { type: 'saved', layout: SAVED },
  ] as LayoutAction[]) {
    assert.equal(reduceLayout(view, action), view, action.type);
    assert.equal(reduceLayout(LAYOUT_INITIAL, action), LAYOUT_INITIAL, `${action.type} before loaded`);
  }
  assert.equal(reduceLayout(LAYOUT_INITIAL, { type: 'enter', current: mergeLayout(null, BASE_CARDS) }), LAYOUT_INITIAL);
});

test('addChartCard edits only the customize draft after the card set is saved; reset stays chart-free', () => {
  const editing = run([{ type: 'enter', current: mergeLayout(null, BASE_CARDS) }], { ...loaded, saved: null });
  const added = run(
    [{ type: 'addChartCard', id: LINE_CHART.id, cards: [...BASE_CARDS, chartCard(LINE_CHART)], cols: 12 }],
    editing,
  );
  assert.deepEqual(must(added.draft).items.at(-1), { id: LINE_CHART.id, x: 0, y: 2, w: 4, h: 2 });
  assert.equal(added.saved, null);
  // 查看态里卡片集合保存成功（新卡对全员出现）：没有草稿可改，动作被忽略（查看态的合并规则下一次渲染自动落位）。
  assert.equal(reduceLayout(loaded, { type: 'addChartCard', id: LINE_CHART.id, cards: BASE_CARDS, cols: 12 }), loaded);
  const reset = run([{ type: 'reset', cards: BASE_CARDS }], added);
  assert.deepEqual(must(reset.draft), mergeLayout(null, BASE_CARDS));
  assert.deepEqual(layoutToSave(must(reset.draft), BASE_CARDS), resetLayout());
});

test('chartRemoved clears the deleted chart card from the draft; view mode needs no action (merge drops unknown ids)', () => {
  const editing = run(
    [
      { type: 'enter', current: mergeLayout(null, [...BASE_CARDS, chartCard(LINE_CHART)]) },
      { type: 'addChartCard', id: LINE_CHART.id, cards: [...BASE_CARDS, chartCard(LINE_CHART)], cols: 12 },
    ],
    { ...loaded, saved: null },
  );
  const hidden = run([{ type: 'hide', id: LINE_CHART.id }], editing);
  assert.deepEqual(must(hidden.draft).hidden, [LINE_CHART.id]);
  const removed = run([{ type: 'chartRemoved', id: LINE_CHART.id }], hidden);
  assert.deepEqual(must(removed.draft).items.some((item) => item.id === LINE_CHART.id), false);
  assert.deepEqual(must(removed.draft).hidden, []);
  // 不在草稿里的 id：原样返回
  assert.equal(reduceLayout(removed, { type: 'chartRemoved', id: 'nope' }), removed);
  // 查看态 / 保存中：忽略
  assert.equal(reduceLayout(loaded, { type: 'chartRemoved', id: LINE_CHART.id }), loaded);
  const started = run([{ type: 'save' }], editing);
  assert.equal(reduceLayout(started, { type: 'chartRemoved', id: LINE_CHART.id }), started);
});

test('hide moves a card into hidden and show lands it on the first free spot with its default size', () => {
  const editing = run([{ type: 'enter', current: mergeLayout(SAVED, BASE_CARDS) }], loaded);
  const hidden = run([{ type: 'hide', id: 'repos' }], editing);
  assert.deepEqual(ids(must(hidden.draft)), []);
  assert.deepEqual(must(hidden.draft).hidden, ['versions', 'repos']);
  assert.equal(reduceLayout(hidden, { type: 'hide', id: 'repos' }), hidden);
  const shown = run([{ type: 'show', id: 'versions', cards: BASE_CARDS, cols: 12 }], hidden);
  assert.deepEqual(must(shown.draft).hidden, ['repos']);
  // 栅格为空：版本卡 8×2 落到第一个空位
  assert.deepEqual(must(shown.draft).items.at(-1), { id: 'versions', x: 0, y: 0, w: 8, h: 2 });
  assert.equal(shown.saved, SAVED);
});

test('reset only replaces the draft with the default layout; the server copy is untouched', () => {
  const editing = run([{ type: 'enter', current: mergeLayout(SAVED, BASE_CARDS) }], loaded);
  const reset = run([{ type: 'reset', cards: BASE_CARDS }], editing);
  assert.deepEqual(reset.draft, mergeLayout(null, BASE_CARDS));
  assert.equal(isDefaultLayout(must(reset.draft), BASE_CARDS), true);
  assert.equal(reset.saved, SAVED);
  assert.deepEqual(must(committedLayout(reset, BASE_CARDS)).hidden, ['versions'], 'still hidden in view mode');
});

test('cancel discards the draft and the view is back to the committed layout', () => {
  const committed = mergeLayout(SAVED, BASE_CARDS);
  const back = run(
    [
      { type: 'enter', current: committed },
      { type: 'reset', cards: BASE_CARDS },
      { type: 'hide', id: 'repos' },
      { type: 'cancel' },
    ],
    loaded,
  );
  assert.deepEqual(back, loaded);
  assert.deepEqual(shownLayout(back, BASE_CARDS), committed);
  assert.equal(reduceLayout(loaded, { type: 'cancel' }), loaded);
});

test('a successful save makes the saved layout the committed one and leaves customize mode', () => {
  const committed = mergeLayout(SAVED, BASE_CARDS);
  const saved = run(
    [{ type: 'enter', current: committed }, { type: 'hide', id: 'repos' }, { type: 'save' }],
    loaded,
  );
  const draft = must(saved.draft);
  const done = run([{ type: 'saved', layout: draft }], saved);
  assert.deepEqual(done, { loaded: true, saved: draft, draft: null, saving: false, base: null, gesture: null });
  assert.deepEqual(shownLayout(done, BASE_CARDS), draft);
  assert.equal(reduceLayout(loaded, { type: 'saved', layout: draft }), loaded);
});

/* ---------- 保存中：点「完成」后 PUT 在途，编辑动作一律忽略；失败解除、草稿还在 ---------- */

const editing = (): LayoutState => run([{ type: 'enter', current: mergeLayout(SAVED, BASE_CARDS) }], loaded);
const ENTER: LayoutAction = { type: 'enter', current: mergeLayout(SAVED, BASE_CARDS) };

test('save only starts from customize mode and only once', () => {
  assert.deepEqual(reduceLayout(loaded, { type: 'save' }), loaded, 'view mode: nothing to save');
  const entered = editing();
  const started = run([{ type: 'save' }], entered);
  assert.equal(started.saving, true);
  assert.equal(started.draft, entered.draft, 'the draft is untouched by starting the save');
  assert.equal(reduceLayout(started, { type: 'save' }), started);
});

test('while saving every edit is ignored: drag / resize / hide / show / reset / cancel leave the draft as sent', () => {
  const started = run([ENTER, { type: 'place', id: 'repos', x: 0, y: 0 }, { type: 'save' }], loaded);
  const snapshot = JSON.stringify(started);
  for (const action of [
    { type: 'place', id: 'repos', x: 0, y: 0 },
    { type: 'resize', id: 'repos', w: 3, h: 3, cards: BASE_CARDS, cols: 12 },
    { type: 'hide', id: 'repos' },
    { type: 'show', id: 'versions', cards: BASE_CARDS, cols: 12 },
    { type: 'reset', cards: BASE_CARDS },
    { type: 'cancel' },
    { type: 'enter', current: mergeLayout(null, BASE_CARDS) },
  ] as LayoutAction[]) {
    assert.equal(reduceLayout(started, action), started, action.type);
  }
  assert.equal(JSON.stringify(started), snapshot);
  assert.equal(shownLayout(started, BASE_CARDS), started.draft);
});

test('a failed save unlocks editing and keeps the draft; a later edit works and saving again is possible', () => {
  const entered = run([{ type: 'enter', current: mergeLayout(null, BASE_CARDS) }], loaded);
  const started = run([{ type: 'hide', id: 'repos' }, { type: 'save' }], entered);
  const failed = run([{ type: 'saveFailed' }], started);
  assert.equal(failed.saving, false);
  assert.equal(failed.draft, started.draft, 'the draft survives the failure');
  assert.equal(failed.saved, SAVED, 'the server copy is untouched');
  const resumed = run([{ type: 'resize', id: 'versions', w: 2, h: 1, cards: BASE_CARDS, cols: 12 }, { type: 'save' }], failed);
  assert.equal(resumed.saving, true);
  assert.deepEqual(
    resumed.draft?.items.find((item) => item.id === 'versions'),
    { id: 'versions', x: 0, y: 0, w: 2, h: 1 },
  );
  assert.deepEqual(run([{ type: 'saveFailed' }, { type: 'cancel' }], started), loaded);
});

test('layoutToSave stores an empty layout when the draft is the default and the draft itself otherwise', () => {
  const dflt = mergeLayout(null, BASE_CARDS);
  assert.deepEqual(layoutToSave(dflt, BASE_CARDS), resetLayout());
  assert.deepEqual(mergeLayout(layoutToSave(dflt, BASE_CARDS), BASE_CARDS), dflt);
  const custom = setHidden(placeAt(dflt, 'repos', 0, 0), 'repos', true);
  assert.equal(layoutToSave(custom, BASE_CARDS), custom);
});

test('reduceLayout never mutates its input state', () => {
  const start: LayoutState = {
    loaded: true,
    saved: SAVED,
    draft: L(['repos', 'versions'], []),
    saving: false,
    base: null,
    gesture: null,
  };
  const snapshot = JSON.stringify(start);
  for (const action of [
    { type: 'place', id: 'repos', x: 0, y: 0 },
    { type: 'resize', id: 'repos', w: 2, h: 2, cards: BASE_CARDS, cols: 12 },
    { type: 'hide', id: 'repos' },
    { type: 'show', id: 'versions', cards: BASE_CARDS, cols: 12 },
    { type: 'grab', id: 'repos' },
    { type: 'release' },
    { type: 'reset', cards: BASE_CARDS },
    { type: 'cancel' },
    { type: 'save' },
    { type: 'saveFailed' },
    { type: 'saved', layout: must(start.draft) },
    { type: 'loaded', layout: null },
    { type: 'enter', current: must(start.draft) },
  ] as LayoutAction[]) {
    reduceLayout(start, action);
  }
  assert.equal(JSON.stringify(start), snapshot);
});

/* ---------- 页面接线（源码断言）：自由矩形、拖动 / 缩放、落点预览、保存中锁住 ---------- */

const overviewDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src/pages/project/overview');
const source = (name: string) => fs.readFileSync(path.join(overviewDir, name), 'utf8');

test('the page places cards by their rectangles and hands place / resize / show to the reducer', () => {
  const page = source('OverviewPage.tsx');
  // 显示用的矩形：arrange 把布局与窄屏打包算出来，页面按 id 查
  assert.match(page, /const placements = useMemo\(\(\) => \(layout \? arrange\(layout, cards, cols\) : \[\]\), \[layout, cards, cols\]\);/);
  assert.match(page, /const placementById = useMemo\(\(\) => \{/);
  // 拖动 / 缩放 / 添加都经 reducer（自由摆放只有这一条写路径）
  assert.match(page, /dispatch\(\{ type: 'place', id, x, y, cols: CANVAS_COLS \}\)/);
  assert.match(page, /dispatch\(\{ type: 'resize', id, w, h, cards, cols: CANVAS_COLS \}\)/);
  assert.match(page, /dispatch\(\{ type: 'show', id, cards, cols: CANVAS_COLS \}\)/);
  // 指针手势的起点 / 结束交给 reducer（落格从起点重算，让位的卡片会回来）
  assert.match(page, /\(id\) => dispatch\(\{ type: 'grab', id \}\)/);
  assert.match(page, /\(\) => dispatch\(\{ type: 'release' \}\)/);
  // 键盘的手势走同一对动作：手柄首次按键拿起（按卡 id）、失焦结束
  assert.match(page, /onGrab=\{\(\) => dispatch\(\{ type: 'grab', id \}\)\}/);
  assert.match(page, /onRelease=\{\(\) => dispatch\(\{ type: 'release', id \}\)\}/);
  // 方形格子：行高按栅格实测列宽内联给 CSS
  assert.match(page, /useSquareRowHeight\(gridRef, canPlace && layout !== null\)/);
  assert.match(page, /'--ov-row-h': `\$\{rowH\}px`/);
  // 焦点交接按显示顺序（arrange 的阅读顺序）
  assert.match(page, /const order = useMemo\(\(\) => placements\.map\(\(placement\) => placement\.id\), \[placements\]\);/);
  // 拖动 / 缩放中的落点预览：被拖卡片的矩形画一个虚线框
  assert.match(page, /dragged && canPlace \?/);
  assert.match(page, /className="ov-drop-preview"/);
  // 栅格列数内联（12 / 2 / 1），并把它交给 CSS 画格子线
  assert.match(page, /gridTemplateColumns: `repeat\(\$\{cols\}, minmax\(0, 1fr\)\)`/);
  assert.match(page, /'--ov-cols': String\(cols\)/);
});

test('hiding a card never leaves focus inside the fading ghost: the ghost is inert and focus moves to the next card or the add-cards trigger', () => {
  const shell = source('OverviewPage.cards.tsx');
  assert.match(shell, /aria-hidden=\{ghost \? true : undefined\}/);
  assert.match(shell, /\{\.\.\.\(ghost \? \{ inert: '' \} : \{\}\)\}/);
  const page = source('OverviewPage.tsx');
  assert.match(page, /findCard\(gridRef\.current, id\)\?\.contains\(document\.activeElement\)\) refocus\.current = focusAfterHide\(order, id\);/);
  assert.match(page, /useLayoutEffect\(\(\) => \{[\s\S]*?'\.ov-card-tools button:not\(:disabled\)'\)[\s\S]*?\?\.focus\(\);/);
  assert.match(page, /\(button \?\? addCardsTrigger\.current\)\?\.focus\(\);/);
  assert.match(page, /triggerRef=\{addCardsTrigger\}/);
});

test('the page locks the toolbar and cards while saving and shows a visible status', () => {
  const page = source('OverviewPage.tsx');
  assert.match(page, /const saving = layoutState\.saving;/);
  // 布局保存的状态只经 reducer；卡片集合的保存另有独立的 savingCards。
  assert.doesNotMatch(page, /setSaving\(/);
  assert.match(page, /dispatch\(\{ type: 'save' \}\);\s*overviewApi\.putLayout/);
  assert.match(page, /dispatch\(\{ type: 'saved', layout: toSave \}\)/);
  assert.match(page, /dispatch\(\{ type: 'saveFailed' \}\)/);
  assert.match(page, /<AddCardsPanel[\s\S]*?disabled=\{saving \|\| savingCards\}/);
  assert.match(page, /disabled=\{saving \|\| isDefaultLayout\(draft, cards\)\}/);
  assert.match(page, /<Button htmlType="button" disabled=\{saving\} onClick=\{cancel\}>/);
  // 「完成」按钮带新手引导锚点（data-onboarding）：断言只锁 state 锁与保存动作，属性顺序/锚点不敏感。
  assert.match(page, /<Button htmlType="button"[^>]*disabled=\{saving\} onClick=\{finish\} type="primary">/);
  assert.match(page, /\{saving \? shellCopy\(language\)\.saving : copy\.layout\.done\}/);
  assert.match(page, /locked=\{saving\}/);
  assert.match(page, /aria-busy=\{saving \|\| undefined\}/);
  assert.match(page, /\$\{saving \? ' is-saving' : ''\}/);
  const shell = source('OverviewPage.cards.tsx');
  assert.match(shell, /const interactive = customizing && !locked && canPlace;/);
  assert.match(shell, /onPointerDown=\{interactive \? \(event\) => onCardPointerDown\(event, id\) : undefined\}/);
  assert.match(shell, /onPointerDown=\{interactive \? \(event\) => onHandlePointerDown\(event, id\) : undefined\}/);
  assert.match(shell, /onPointerDown=\{interactive \? \(event\) => onResizePointerDown\(event, id, 'e'\) : undefined\}/);
  assert.match(shell, /disabled=\{locked\}/);
  // addCards 面板的「添加」在合并树里是 antd Button（htmlType 承载 type）：断言跟随源码。
  assert.match(source('OverviewPage.addCards.tsx'), /<Button htmlType="button" className="btn btn-sm" disabled=\{disabled\} onClick=\{\(\) => onAdd\(card\.id\)\}/);
});

test('the card set (project-shared chart definitions) is gated by project.overview.manage and saved with its own optimistic lock', () => {
  const page = source('OverviewPage.tsx');
  // 写入口按服务端下发的同一能力位显隐（C1：前端不判权）；没有管理权的成员看不到「添加图表组件」与删除。
  assert.match(page, /const canManageCards = can\('project\.overview\.manage'\);/);
  assert.match(page, /\{canManageCards \? \([\s\S]*?copy\.chartGallery\.addButton/);
  assert.match(page, /const deletable = !ghost && customizing && canManageCards \? chartById\.get\(id\) \?\? null : null;/);
  assert.match(page, /onDelete=\{deletable \? \(\) => setDeleteTarget\(deletable\) : undefined\}/);
  // 卡片集合走自己的资源：乐观锁 PUT（带 GET 读到的 version），成功后才让卡片进画布 / 从画布消失。
  assert.match(page, /overviewApi\.putCards\(projectId, next, cardSet\.version\)/);
  assert.match(page, /dispatch\(\{\s*type: 'addChartCard',\s*id: config\.id,\s*cards:/);
  assert.match(page, /dispatch\(\{ type: 'chartRemoved', id: target\.id \}\)/);
  // 冲突（409 cards_version_conflict）重新拉取对齐、给专门文案；删除经 AppDialog 确认框。
  assert.match(page, /configErrorCode\(error\) === 'cards_version_conflict'/);
  assert.match(page, /refreshCards\(\);/);
  assert.match(page, /<AppDialog\s+open=\{deleteTarget !== null\}/);
  // 卡片集合与布局都落定才渲染（图表卡不先空着再冒出来）。
  assert.match(page, /const ready = layoutState\.loaded && cardSet\.loaded;/);
  const shell = source('OverviewPage.cards.tsx');
  // 删除按钮只在给了 onDelete 时渲染（页面已按能力位与卡片类型算好）。
  assert.match(shell, /onDelete \? \([\s\S]*?copy\.deleteCard\(title\)/);
});

test('the page renders only base and chart cards: the retired plugin-card slot is gone from the grid', () => {
  const page = source('OverviewPage.tsx');
  assert.match(page, /\[\.\.\.BASE_CARDS, \.\.\.chartCards\(activeCharts\)\]/);
  assert.doesNotMatch(page, /id="project\.overview\.card"/);
  assert.doesNotMatch(page, /PluginCardBody|StaticCardShell/);
  // 目录取数以弹框打开为触发之一：页面还没有指标卡时弹框是目录的第一个消费者——
  // 少这一支，首次打开「添加图表组件」的下拉永远停在 loading（!842 修的加载卡死）。
  assert.match(page, /chartGalleryOpen \|\| \(activeCharts \?\? \[\]\)\.some\(\(config\) => config\.metric\)/);
});

test('a long-press drag on the card body keeps its touch once lifted, so a scroll gesture does not cut it off on touch screens', () => {
  const motion = source('OverviewPage.motion.ts');
  assert.match(motion, /addEventListener\('touchmove', onTouchMove, \{ passive: false \}\)/);
  assert.match(motion, /if \(drag\?\.lifted && event\.cancelable\) event\.preventDefault\(\);/);
  // 只挂在长按这条路上，拖动一结束就摘掉（不留常驻的非被动监听；手柄自己的手势归属靠 touch-action: none）
  assert.match(motion, /drag\.timer = window\.setTimeout\(lift, LONG_PRESS_MS\);\s*\/\/[^\n]*\n\s*if \(event\.pointerType !== 'mouse'\) grid\.addEventListener\('touchmove', onTouchMove, \{ passive: false \}\);/);
  assert.match(motion, /removeEventListener\('touchmove', onTouchMove\)/);
  const css = source('OverviewPage.css');
  assert.match(css, /\.project-overview-page \.ov-card-handle \{[^}]*touch-action: none;/);
  assert.doesNotMatch(css, /\.ov-card(?!-)[\w.\[\]'=-]* \{[^}]*touch-action/);
});

test('the card shell offers keyboard placement and resize and the grid shows its cells while customizing', () => {
  const shell = source('OverviewPage.cards.tsx');
  // 方向键移动一格、Shift+方向键缩放；边界按最小尺寸与画布列数钳
  assert.match(shell, /const onHandleKeyDown = \(event: ReactKeyboardEvent<HTMLButtonElement>\) =>/);
  assert.match(shell, /if \(event\.shiftKey\) \{/);
  assert.match(shell, /Math\.max\(placement\.minW, Math\.min\(maxW, placement\.w \+ stepX\)\)/);
  assert.match(shell, /onPlace\(/);
  // 键盘与指针共用「手势起点」：首次按方向键拿起（同一手势期间重复拿起是空操作），手柄失焦结束
  assert.match(shell, /onGrab\(\);/);
  assert.match(shell, /onBlur=\{interactive \? onRelease : undefined\}/);
  // 缩放手柄三个：右 / 下 / 右下角
  assert.match(shell, /className="ov-resize ov-resize--e"/);
  assert.match(shell, /className="ov-resize ov-resize--s"/);
  assert.match(shell, /className="ov-resize ov-resize--se"/);
  const css = source('OverviewPage.css');
  // 格子线只在自定义态显示：竖 / 横各一层伪元素，列宽 / 行距跟着内联的列数走
  assert.match(css, /\.project-overview-page\.is-customizing \.ov-grid::before \{/);
  assert.match(css, /\.project-overview-page\.is-customizing \.ov-grid::after \{/);
  assert.match(css, /background-size:\s*calc\(\(100% \+ var\(--ov-gap\)\) \/ var\(--ov-cols, 12\)\) calc\(var\(--ov-row-h\) \+ var\(--ov-gap\)\),\s*1px 100%,\s*1px 100%;/);
  // 左 / 右 / 上外边界封边：竖线层左右各一条线、横线层顶部一条线，都走同一套虚线蒙版
  assert.match(css, /background-position: 0 0, left top, right top;/);
  assert.match(css, /background-size:[^;]*1px 100%,\s*1px 100%;/);
  assert.match(css, /background-size:[^;]*,\s*100% 1px;\s*background-position: 0 0, left top;/);
  // 柔化渐隐：虚线蒙版 + 纵向淡出（两张蒙版取交集）
  assert.match(css, /repeating-linear-gradient\(to bottom, #000 0 5px, transparent 5px 11px\)/);
  assert.match(css, /repeating-linear-gradient\(to right, #000 0 5px, transparent 5px 11px\)/);
  assert.match(css, /mask-composite: intersect;/);
  // 下方多留几行空白画布供拖放；落点预览是虚线框
  assert.match(css, /padding-bottom: calc\(4 \* \(var\(--ov-row-h\) \+ var\(--ov-gap\)\)\);/);
  assert.match(css, /\.project-overview-page \.ov-drop-preview \{[^}]*border: 1px dashed var\(--accent\);/);
  // 卡片与卡体不会被内容撑高
  assert.match(css, /\.project-overview-page \.ov-card \{[^}]*min-height: 0;[^}]*overflow: hidden;/);
  assert.match(css, /\.project-overview-page \.ov-card-body \{[^}]*min-height: 0;[^}]*overflow: hidden;/);
  // 位置由内联的 grid-column / grid-row 定：固定的 data-w 占列 / 占行规则已删除
  assert.doesNotMatch(css, /grid-column: span 1;/);
  assert.doesNotMatch(css, /grid-row: span 2;/);
});

test('the chart gallery keeps its sample fallbacks and exposes type-specific shape metrics', () => {
  const gallery = source('OverviewPage.chartGallery.tsx');
  const copy = source('OverviewPage.copy.ts');
  // 折线 / 柱状图单独造形态，其余序列图共用一组；样例数据是旧样例图与预览的兜底，绑定指标的卡片走真实取数。
  // G2 v5 图例按 channel 嵌套配置；扁平 legend 会被 runtime 忽略，导致图例样式与预留空间失配。
  assert.match(gallery, /legend: compact \|\| !config\.legend\s*\? false\s*: \{\s*color: \{\s*position: 'top',/);
  assert.match(gallery, /const SAMPLE_LINE_VALUES = \[/);
  assert.match(gallery, /const SAMPLE_COLUMN_VALUES = \[/);
  assert.match(gallery, /function sampleSeriesData\(\s*language: 'zh' \| 'en',/);
  assert.match(gallery, /function sampleLineData\(language: 'zh' \| 'en'\)/);
  assert.match(gallery, /function sampleColumnData\(language: 'zh' \| 'en'\)/);
  assert.match(gallery, /config\.type === 'line'\s*\?\s*sampleLineData\(language\)/);
  assert.match(gallery, /config\.type === 'column'\s*\?\s*sampleColumnData\(language\)/);
  assert.match(gallery, /options\.yField = isScatter \? 'y' : 'value';/);
  assert.match(gallery, /function samplePieData\(language: 'zh' \| 'en'\)/);
  assert.match(gallery, /function sampleScatterData\(language: 'zh' \| 'en'\)/);
  assert.match(gallery, /const SAMPLE_GAUGE_DATA = \{ target: 72, total: 100, name: 'sample' \};/);
  assert.match(gallery, /const SAMPLE_PROGRESS_PERCENT = 0\.68;/);
  // antd Slider 承载形状参数；渲染端把配置换算成 G2 的线宽 / 柱宽比 / 点半径 / 内半径。
  assert.match(gallery, /import \{ Area, Bar, Column, Gauge, Line, Pie, Radar, Scatter, Tiny \} from '@ant-design\/charts';/);
  assert.match(gallery, /gauge: Gauge,/);
  assert.match(gallery, /progress: Tiny\.Progress,/);
  assert.match(gallery, /import \{ Button, Checkbox, ColorPicker, Input, InputNumber, Segmented, Select, Slider, Switch, Tag \} from 'antd';/);
  // 勾选指标后按数据格式与目录声明（metricTypes）列出可用类型
  assert.match(gallery, /metricTypes\.map\(/);
  assert.match(gallery, /<Slider\s+min=\{1\}\s+max=\{8\}/);
  assert.match(gallery, /<Slider\s+min=\{20\}\s+max=\{90\}/);
  assert.match(gallery, /<Slider\s+min=\{3\}\s+max=\{10\}/);
  assert.match(gallery, /<Slider\s+min=\{15\}\s+max=\{70\}/);
  assert.match(gallery, /<Slider\s+min=\{10\}\s+max=\{40\}/);
  assert.match(gallery, /<Slider\s+min=\{20\}\s+max=\{90\}/);
  assert.match(gallery, /const lineWidth = Math\.min\(8, Math\.max\(1\.6, config\.lineWidth \?\? 2\.4\)\)/);
  assert.match(gallery, /const widthRatio = Math\.min\(90, Math\.max\(20, config\.barWidth \?\? 58\)\) \/ 100/);
  assert.match(gallery, /const radius = Math\.min\(10, Math\.max\(3, config\.pointSize \?\? 5\)\)/);
  assert.match(gallery, /innerRadius = 1 - Math\.min\(70, Math\.max\(15, config\.ringWidth \?\? 38\)\) \/ 100/);
  assert.match(gallery, /innerRadius: 1 - gaugeWidth \/ 100,/);
  assert.match(gallery, /: SAMPLE_PROGRESS_PERCENT;/);
  assert.match(gallery, /selected === 'progress' \? \{ progressHeight \}/);
  assert.match(copy, /lineWidth: '线条粗细',/);
  assert.match(copy, /lineWidth: 'Line thickness',/);
  assert.match(copy, /barWidth: '柱宽（%）',/);
  assert.match(copy, /barWidth: 'Bar width \(%\)',/);
  assert.match(copy, /pointSize: '点大小（px）',/);
  assert.match(copy, /pointSize: 'Point size \(px\)',/);
  assert.match(copy, /ringWidth: '环宽（%）',/);
  assert.match(copy, /ringWidth: 'Ring width \(%\)',/);
  assert.match(copy, /gaugeWidth: '弧带厚度（%）',/);
  assert.match(copy, /gaugeWidth: 'Arc thickness \(%\)',/);
  assert.match(copy, /progressHeight: '进度条厚度（%）',/);
  assert.match(copy, /progressHeight: 'Progress thickness \(%\)',/);
  assert.match(copy, /indicator: '指标',/);
  assert.match(copy, /indicator: 'Indicators',/);
  assert.match(copy, /gauge: '仪表盘',/);
  assert.match(copy, /gauge: 'Gauge',/);
  assert.match(copy, /progress: '进度条',/);
  assert.match(copy, /progress: 'Progress',/);
  // 每类图表都提供固定示例（stat 一类一个）；示例名与布局里的 variant 双语对称。
  const variantIds = [
    'stat-basic',
    'line-basic', 'line-smooth', 'line-square', 'line-filled',
    'area-basic', 'area-gradient', 'area-percent', 'area-stack',
    'column-basic', 'column-background', 'column-value', 'column-stack',
    'bar-basic', 'bar-background', 'bar-shadow', 'bar-spacing',
    'pie-basic', 'pie-label', 'pie-quarter', 'pie-pattern',
    'donut-basic', 'donut-thick', 'donut-half', 'donut-label',
    'scatter-basic', 'scatter-bubble', 'scatter-soft', 'scatter-grid',
    'radar-basic', 'radar-points', 'radar-filled', 'radar-smooth',
    'gauge-basic', 'gauge-segment', 'gauge-gradient', 'gauge-thick',
    'progress-bar', 'progress-ring', 'progress-area', 'progress-column',
  ];
  for (const id of variantIds) {
    assert.match(gallery, new RegExp(`variant: '${id}'`));
    assert.match(copy, new RegExp(`'?${id}'?:`));
  }
  assert.match(gallery, /progress-ring.*return Tiny\.Ring/s);
  assert.match(gallery, /progress-area.*return Tiny\.Area/s);
  assert.match(gallery, /progress-column.*return Tiny\.Column/s);
  assert.match(gallery, /line-filled.*return Area/s);
  // 颜色配置按图例分类展开：序列图两项、饼 / 环图四项、指标图一项。
  assert.match(gallery, /function chartColorCount\(config: Pick<OverviewChartConfig, 'type'>\): number \{/);
  assert.match(gallery, /if \(config\.type === 'stat' \|\| config\.type === 'gauge' \|\| config\.type === 'progress'\) return 1;/);
  assert.match(gallery, /if \(config\.type === 'pie' \|\| config\.type === 'donut'\) return 4;/);
  assert.match(gallery, /return copy\.sampleSeries;/);
  assert.match(gallery, /colors\.map\(\(color, index\) =>/);
  assert.match(copy, /chartWidth: '宽度（%）',/);
  assert.match(copy, /chartHeight: '高度（%）',/);
  assert.match(copy, /chartWidth: 'Width \(%\)',/);
  assert.match(copy, /chartHeight: 'Height \(%\)',/);
  // 样式预览可拖拽右下角调宽高；右侧 InputNumber 用同一份百分比配置，卡片正文按配置缩放。
  assert.match(gallery, /const previewSurfaceRef = useRef<HTMLDivElement \| null>\(null\);/);
  assert.match(gallery, /className="ov-chart-resize"[^>]*onPointerDown=\{startPreviewResize\}/);
  assert.match(gallery, /<InputNumber\s+min=\{40\}\s+max=\{100\}/);
  assert.match(gallery, /width: `\$\{chartSizePercent\(config\.chartWidth\)\}%`,/);
  assert.match(gallery, /height: `\$\{chartSizePercent\(config\.chartHeight\)\}%`,/);
  const css = source('OverviewPage.css');
  assert.match(css, /\.ov-chart-resize \{[^}]*cursor: nwse-resize;[^}]*touch-action: none;/);
  assert.match(css, /\.ov-chart-size-grid \{[^}]*grid-template-columns: repeat\(2, minmax\(0, 1fr\)\);/);
  // 大弹窗里预览与配置并排（左预览舞台 + 右配置栏），并排除最大化态不被宽度覆盖钉住
  assert.match(css, /\.ov-chart-dialog\.app-dialog\.modal--lg:not\(\.is-maximized\) \{[^}]*width: min\(1080px, calc\(100vw - 32px\)\) !important;/);
  assert.match(css, /\.ov-chart-studio \{[^}]*grid-template-columns: minmax\(0, 1fr\) 400px;/);
  assert.match(css, /\.ov-chart-metric-list \{[^}]*max-height: 188px;[^}]*overflow-y: auto;/);
});

test('the plugin-card slot machinery is gone: no slot context is pushed and cards.tsx has no plugin iframe body', () => {
  const shell = source('OverviewPage.cards.tsx');
  assert.doesNotMatch(shell, /PluginIframe|slotContext|sizeNameOf/);
  const iframeSource = fs.readFileSync(
    path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src/host/PluginIframe.tsx'),
    'utf8',
  );
  assert.doesNotMatch(iframeSource, /slotContext|postSlotContext|host\.slot/);
  // 自由画布下插件报的 resize 不采纳（整页插件模式的契约仍在）
  assert.match(iframeSource, /if \(!fillHeightRef\.current\) \{\s*const nextHeight = clampHeight\(portData\.height, minHeight\);/);
});
