/**
 * 项目概览自定义态的动效几何，以纯函数为对象（OverviewPage.geom.ts，零依赖）：
 * - flipDelta：FLIP 的反向位移 / 缩放（只动 transform，原点左上）；完全一致不用动画。
 * - FlipBook：FLIP 的账——布局对象换了一个才算一次布局变化（停旧动画、从旧格子滑到新格子、新出现的放大淡入）；没放完又变一次
 *   以卡片此刻看到的位置为起点，已放完的不再当在途；布局对象没变的提交（拿起 / 松手、保存状态、卡片数据到货引起的重渲染）
 *   只换基线、在途的过渡照常放完，只停被拿起来拖的那一张上的；减少动效、栅格改宽、停掉全部的边界。
 *   在跟指针 / 落位中的卡片（dragging）照样量：格子进基线（落位动画放完只摘标记、不触发重渲染，漏了它，下一次布局变化就把它
 *   当成新出现的卡片淡入），但永不做过渡——过渡会盖掉直接写在它身上的位移 / 落位动画。
 * - 接线（源码断言）：拖动 / 落位中的卡片也量，量到的原样交给 FlipBook；拖动落格走 snapPlacement、缩放走 snapSize。
 * - 自由网格的吸附：cellMetricsOf 从一张卡的盒子与跨格数反推格子尺寸（方形格也一样）；snapPlacement 把卡片左上角的视觉
 *   位置吸附到最近的格子（横坐标不离画布、纵坐标不为负）；snapSize 把指针决定的宽 / 高换算成跨格数（不小于最小尺寸、
 *   宽不超过画布剩余列数）。吸附只算被拖的那一张；撞到的卡片由布局规则（OverviewPage.layout.ts 的 settleAround）让开。
 * - 时长常量落在规格要求的 150–250ms。
 * 指针事件的挂 / 摘、FLIP 的量与放、ghost 的淡出在 OverviewPage.motion.ts / OverviewPage.tsx 的接线里，仓外浏览器冒烟验。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  cellMetricsOf,
  EASE_OUT,
  flipDelta,
  FlipBook,
  FLIP_MS,
  snapPlacement,
  snapSize,
  LIFT_SCALE,
  LONG_PRESS_MS,
  LONG_PRESS_SLOP,
  type Box,
  type FlipEnv,
  type FlipMove,
  type FlipSlot,
} from '../src/pages/project/overview/OverviewPage.geom.ts';

interface Slot {
  id: string;
  box: Box;
}

/** 3 列栅格（列宽 300、间距 14）：版本 2 列 + 仓库 1 列同一行，变更 3 列独占第二行（默认布局）。 */
const versions: Box = { left: 0, top: 0, width: 614, height: 120 };
const repos: Box = { left: 628, top: 0, width: 300, height: 100 };
/** 第三张卡（测试夹具）：整行宽，用来验证大跨度的重排；产品里没有这张卡。 */
const wideCard: Box = { left: 0, top: 134, width: 928, height: 200 };
const GRID: Slot[] = [
  { id: 'versions', box: versions },
  { id: 'repos', box: repos },
  { id: 'wide.card', box: wideCard },
];
/** 整行宽的卡被拖到第一行之后，栅格重排成：它独占第一行，版本 + 仓库在第二行。 */
const SWAPPED: Slot[] = [
  { id: 'wide.card', box: { left: 0, top: 0, width: 928, height: 200 } },
  { id: 'versions', box: { left: 0, top: 214, width: 614, height: 120 } },
  { id: 'repos', box: { left: 628, top: 214, width: 300, height: 100 } },
];

/* ---------- flipDelta ---------- */

test('flipDelta is null when the box did not move or resize', () => {
  assert.equal(flipDelta(versions, { ...versions }), null);
});

test('flipDelta inverts a move into a translate and a resize into a scale from the top-left corner', () => {
  // 仓库卡从第一行末尾滑到第二行末尾：左移 628、下移 214，尺寸不变
  assert.deepEqual(flipDelta(repos, { left: 0, top: 214, width: 300, height: 100 }), { dx: 628, dy: -214, sx: 1, sy: 1 });
  // 版本卡 2 列变 1 列（宽 614 → 300）、内容高度随之变化：新盒子是 300 宽，先横向缩到 614 / 300 再放开
  assert.deepEqual(flipDelta(versions, { left: 0, top: 0, width: 300, height: 90 }), { dx: 0, dy: 0, sx: 614 / 300, sy: 120 / 90 });
  // 又移又变
  assert.deepEqual(flipDelta({ left: 10, top: 20, width: 100, height: 50 }, { left: 40, top: 5, width: 200, height: 100 }), {
    dx: -30,
    dy: 15,
    sx: 0.5,
    sy: 0.5,
  });
});

test('flipDelta never divides by a zero-sized last box', () => {
  // 目标盒子尺寸为 0（量的时候元素还没布局）：缩放按 1 算，不会得到 Infinity / NaN
  assert.equal(flipDelta({ left: 0, top: 0, width: 0, height: 0 }, { left: 0, top: 0, width: 0, height: 0 }), null);
  assert.deepEqual(flipDelta(versions, { left: 10, top: 0, width: 0, height: 0 }), { dx: -10, dy: 0, sx: 1, sy: 1 });
});

/* ---------- FlipBook：FLIP 的账（哪次提交停 / 起哪些过渡） ---------- */

/** 假的卡片元素（同一个 id 每次拿到同一个对象 = 同一个 DOM 节点）。 */
interface El {
  id: string;
}

/** 假的动画句柄。 */
interface Fake {
  playState: 'idle' | 'running' | 'finished';
  stopped: boolean;
  cancel(): void;
}

const fake = (): Fake => {
  const anim: Fake = {
    playState: 'running',
    stopped: false,
    cancel: () => {
      anim.stopped = true;
      anim.playState = 'idle';
    },
  };
  return anim;
};

interface Started {
  id: string;
  move: FlipMove<El>;
  anim: Fake;
}

/** 一张卡片与它的格子（宽 300、高 100）。 */
const s = (id: string, top: number, left = 0): Slot => ({ id, box: { left, top, width: 300, height: 100 } });

/** 测试用的栅格：commit = 一次提交（布局对象 + 这次量到的卡片），返回这次起的过渡。 */
const rig = () => {
  const started: Started[] = [];
  /** 被问过「此刻看到的位置」的卡片（只该问还在放的）。 */
  const asked: El[] = [];
  /** 各卡片此刻看到的位置（在途动画进行中时由用例摆好）；没摆过的返回一个明显错位的格子，交给后面的断言去发现。 */
  const seen = new Map<El, Box>();
  const els = new Map<string, El>();
  const el = (id: string): El => {
    const found = els.get(id);
    if (found) return found;
    const made: El = { id };
    els.set(id, made);
    return made;
  };
  const env: FlipEnv<El, Fake> = {
    visual: (target) => {
      asked.push(target);
      return seen.get(target) ?? { left: -9999, top: -9999, width: 0, height: 0 };
    },
    play: (move) => {
      const anim = fake();
      started.push({ id: move.el.id, move, anim });
      return anim;
    },
  };
  const book = new FlipBook<El, Fake>();
  /**
   * 一次提交：`cards` 是这次量到的卡片（没列的 = 这回量不到：淡出中、已卸载），
   * `dragging` 是其中在跟指针 / 落位中的那几张（页面里元素带 data-dragging）；返回这次起的过渡。
   */
  const commit = (layout: unknown, cards: readonly Slot[], reduced = false, dragging: readonly string[] = []): Started[] => {
    const slots = new Map<string, FlipSlot<El>>();
    for (const { id, box } of cards) slots.set(id, { el: el(id), box, dragging: dragging.includes(id) });
    book.commit(layout, slots, env, reduced);
    return started.splice(0);
  };
  return { book, commit, asked, seen, el };
};

const DEFAULT_LAYOUT = { items: ['versions', 'repos', 'wide.card'] };
const SWAPPED_LAYOUT = { items: ['wide.card', 'versions', 'repos'] };
/** 拖动越过行界那一刻栅格里的卡片，按整行宽的卡量不到来摆（页面自 WHTEST-680 起连在拖的卡片也量，那种摆法见下面 dragging 的用例）；版本 / 仓库让位到第二行。 */
const DISPLACED: Slot[] = SWAPPED.slice(1);
const midway = (from: Box, to: Box): Box => ({ left: from.left, top: from.top + (to.top - from.top) / 2, width: from.width, height: from.height });

test('FlipBook: an unrelated re-render (the same layout object) leaves the in-flight transitions alone', () => {
  const r = rig();
  r.commit(DEFAULT_LAYOUT, GRID);
  // 拖动越过行界：版本 / 仓库让位，各起一段 200ms 的滑动
  const [va, vb] = r.commit(SWAPPED_LAYOUT, DISPLACED);
  assert.deepEqual(
    [va, vb].map((one) => [one.id, one.move.enter, one.move.enter ? null : one.move.delta]),
    [
      ['versions', false, flipDelta(versions, SWAPPED[1].box)],
      ['repos', false, flipDelta(repos, SWAPPED[2].box)],
    ],
  );
  // 紧接着松手（setDragId(null)）：布局对象没变的重渲染，滑动才放了几十毫秒——不该停，也不该重起
  assert.deepEqual(r.commit(SWAPPED_LAYOUT, DISPLACED), [], 'nothing new starts');
  assert.equal(va.anim.stopped, false, 'the card that is still sliding must not be stopped halfway');
  assert.equal(vb.anim.stopped, false, 'the card that is still sliding must not be stopped halfway');
  assert.equal(va.anim.playState, 'running');
  assert.deepEqual(r.asked, [], 'nothing is asked where it is: no animation is replaced');
});

test('FlipBook: a card that is no longer measured on such a commit (picked up to drag) is released; the others keep sliding', () => {
  const r = rig();
  r.commit(DEFAULT_LAYOUT, GRID);
  const [vc, vs, vr] = r.commit(SWAPPED_LAYOUT, SWAPPED);
  // 三张都在半路时整行宽的卡被拿起来拖（这里按它这回量不到来摆；它照样量得到的情形见下面 dragging 的用例）；这一下重渲染布局对象没变
  assert.deepEqual(r.commit(SWAPPED_LAYOUT, DISPLACED), []);
  assert.equal(vc.anim.stopped, true, 'the dragged card must follow the pointer at once, not be held by a transition');
  assert.equal(vs.anim.stopped, false, 'the other cards keep sliding');
  assert.equal(vr.anim.stopped, false, 'the other cards keep sliding');
});

test('FlipBook: after such a release the next layout change picks up from where each card is seen at that moment', () => {
  const r = rig();
  r.commit(DEFAULT_LAYOUT, GRID);
  r.commit(SWAPPED_LAYOUT, DISPLACED);
  // 紧接着松手：布局对象没变，在途的滑动没停
  r.commit(SWAPPED_LAYOUT, DISPLACED);
  // 松手后马上又把整行宽的卡拖回第二行：版本 / 仓库回第一行，而它们还在半路
  const versionsSeen = midway(versions, SWAPPED[1].box);
  const reposSeen = midway(repos, SWAPPED[2].box);
  r.seen.set(r.el('versions'), versionsSeen);
  r.seen.set(r.el('repos'), reposSeen);
  const moves = r.commit(DEFAULT_LAYOUT, [GRID[0], GRID[1]]);
  assert.deepEqual(
    moves.map((one) => [one.id, one.move.enter]),
    [
      ['versions', false],
      ['repos', false],
    ],
  );
  // 从半路滑回去，而不是从头滑（否则先跳回起点）
  assert.deepEqual(
    moves.map((one) => (one.move.enter ? null : one.move.delta)),
    [flipDelta(versionsSeen, versions), flipDelta(reposSeen, repos)],
  );
});

test('FlipBook: a layout change stops the old animation and slides on from where the card is seen right now; a card that did not move gets nothing', () => {
  const r = rig();
  const a0 = s('a', 0);
  const a1 = s('a', 134);
  const a2 = s('a', 268);
  r.commit({}, [a0, s('b', 0, 314)]);
  const [va] = r.commit({}, [a1, s('b', 0, 314)]);
  // b 没动：没有过渡
  assert.deepEqual([va.id, va.move.enter, va.move.enter ? null : va.move.delta], ['a', false, flipDelta(a0.box, a1.box)]);
  const half = midway(a1.box, a2.box);
  r.seen.set(r.el('a'), half);
  const [next] = r.commit({}, [a2]);
  assert.equal(va.anim.stopped, true, 'the old animation is stopped');
  assert.deepEqual(r.asked, [r.el('a')]);
  assert.equal(next.move.enter, false);
  if (!next.move.enter) assert.deepEqual(next.move.delta, flipDelta(half, a2.box));
});

test('FlipBook: a finished animation is not in flight: the next layout change starts from the settled box and never asks where the card is', () => {
  const r = rig();
  const a1 = s('a', 134);
  r.commit({}, [s('a', 0)]);
  const [va] = r.commit({}, [a1]);
  va.anim.playState = 'finished';
  const [next] = r.commit({}, [s('a', 268)]);
  assert.deepEqual(r.asked, []);
  assert.equal(next.move.enter, false);
  // 从布局落定后的位置（134）滑到 268：若拿此刻量到的位置当起点，就成了从 268「动画」到 268——卡片直接跳过去
  if (!next.move.enter) assert.deepEqual(next.move.delta, flipDelta(a1.box, s('a', 268).box));
});

test('FlipBook: a new card scales in; the very first commit on a grid starts nothing', () => {
  const r = rig();
  assert.deepEqual(r.commit({}, [s('a', 0)]), []);
  const moves = r.commit({}, [s('a', 0), s('c', 134)]);
  assert.deepEqual(
    moves.map((one) => [one.id, one.move.enter]),
    [['c', true]],
  );
});

test('FlipBook: reduced motion stops what is in flight on a layout change and starts nothing', () => {
  const r = rig();
  const first = {};
  const second = {};
  assert.deepEqual(r.commit(first, [s('a', 0)], true), []);
  const [va] = r.commit(second, [s('a', 134)]);
  assert.deepEqual(r.commit({}, [s('a', 268)], true), []);
  assert.equal(va.anim.stopped, true);
});

test('FlipBook: a grid resize only moves the starting point', () => {
  const r = rig();
  r.commit({}, [s('a', 0)]);
  // 窗口 / 侧栏改宽：卡片变窄（300 → 200），位置没变；不做动画
  r.book.rebase(new Map([['a', { el: r.el('a'), box: { left: 0, top: 0, width: 200, height: 100 }, dragging: false }]]));
  assert.deepEqual(r.asked, []);
  const [next] = r.commit({}, [{ id: 'a', box: { left: 0, top: 0, width: 100, height: 100 } }]);
  assert.equal(next.move.enter, false);
  if (!next.move.enter) assert.deepEqual(next.move.delta, { dx: 0, dy: 0, sx: 2, sy: 1 });
});

test('FlipBook: stop cancels every transition in flight', () => {
  const r = rig();
  r.commit({}, [s('a', 0), s('b', 0, 314)]);
  const started = r.commit({}, [s('a', 134), s('b', 134, 314)]);
  r.book.stop();
  assert.deepEqual(
    started.map((one) => one.anim.stopped),
    [true, true],
  );
});

/* ---------- FlipBook：在跟指针 / 落位中的卡片（dragging）照样量——格子进基线，永不做过渡 ---------- */

/** 一组过渡的摘要：卡片 id、是不是淡入。 */
const ledger = (moves: Started[]): (string | boolean)[][] => moves.map((one) => [one.id, one.move.enter]);

/** 仓库卡（1 列）被拖到版本卡前面：仓库卡在跟指针 / 落位中，版本卡往右让；整行宽的卡不动。 */
const reposFirst: Box = { left: 0, top: 0, width: 300, height: 100 };
const REORDERED: Slot[] = [
  { id: 'repos', box: reposFirst },
  { id: 'versions', box: { left: 314, top: 0, width: 614, height: 120 } },
  GRID[2],
];
const REORDERED_LAYOUT = { items: ['repos', 'versions', 'wide.card'] };
/** 行间距；版本卡（高 120）藏起来之后第一行只剩仓库卡（高 100），整行宽的卡上移到它下面。 */
const ROW_GAP = 14;
const wideUnderRepos: Box = { ...wideCard, top: reposFirst.height + ROW_GAP };

test('FlipBook: a card that is dragging or settling is measured: nothing ever starts on it, and its slot goes into the baseline', () => {
  const r = rig();
  r.commit(DEFAULT_LAYOUT, GRID);
  // 拖动仓库卡越过版本卡：让位重排换了布局对象。版本卡往右滑；仓库卡在跟指针，它身上的位移是直接写在元素上的——不给它做过渡
  const moves = r.commit(REORDERED_LAYOUT, REORDERED, false, ['repos']);
  assert.deepEqual(ledger(moves), [['versions', false]], 'only the card that makes way slides');
  // 松手：落位动画要放 200ms 才摘标记，摘的时候不触发重渲染——基线就停在这一次提交（仓库卡还在落位中）
  assert.deepEqual(r.commit(REORDERED_LAYOUT, REORDERED, false, ['repos']), [], 'nothing starts on the drop');
  assert.equal(moves[0].anim.stopped, false, 'the card that is making way keeps sliding through the drop');
  // 落位动画放完（标记摘掉、没有提交）之后隐藏版本卡：布局变了，仓库卡的格子没动——它在基线里，既不滑也不被当成新出现的卡片淡入
  assert.deepEqual(ledger(r.commit({}, [REORDERED[0], { id: 'wide.card', box: wideUnderRepos }])), [['wide.card', false]]);
});

test('FlipBook: a card that has just been dropped is moved by the next layout change, not faded in as newly added', () => {
  const r = rig();
  r.commit(DEFAULT_LAYOUT, GRID);
  // 拖动换位 → 松手（落位中，标记还在；布局对象没变，没有过渡起在它身上）
  r.commit(REORDERED_LAYOUT, REORDERED, false, ['repos']);
  r.commit(REORDERED_LAYOUT, REORDERED, false, ['repos']);
  // 落位动画放完之后点「取消」：回到服务端那份布局（另一个对象），仓库卡回行尾——从松手时记下的格子滑回去
  const moves = r.commit({ items: ['versions', 'repos', 'wide.card'] }, GRID);
  assert.deepEqual(
    ledger(moves),
    [
      ['versions', false],
      ['repos', false],
    ],
    'the dropped card slides back; nothing is faded in',
  );
  const back = moves.find((one) => one.id === 'repos');
  assert.equal(back?.move.enter, false, 'the dropped card must slide, not fade in');
  if (back && !back.move.enter) assert.deepEqual(back.move.delta, flipDelta(reposFirst, repos));
  // 它身上从来没有过渡在放：不会去问它此刻看到的位置
  assert.equal(r.asked.includes(r.el('repos')), false, 'nothing is in flight on the dropped card, so it is never asked where it is');
});

test('FlipBook: only a card missing from the baseline scales in (never a dragging card); an unfinished transition carries on from where the card is seen', () => {
  const r = rig();
  r.commit(DEFAULT_LAYOUT, [GRID[2]]);
  // 版本卡新出现（基线里没有它）→ 放大淡入。仓库卡同样不在基线里，但它在跟指针 → 什么都不做
  assert.deepEqual(ledger(r.commit(REORDERED_LAYOUT, [REORDERED[1], REORDERED[0], GRID[2]], false, ['repos'])), [['versions', true]]);
  // 版本卡的淡入还没放完，布局又变：以它此刻看到的位置为起点，不跳；仓库卡落位了（不再 dragging），从记下的格子出发
  const seen: Box = { left: 314, top: 60, width: 614, height: 120 };
  const versionsNext: Box = { left: 0, top: 214, width: 614, height: 120 };
  r.seen.set(r.el('versions'), seen);
  const next = r.commit({}, [
    { id: 'versions', box: versionsNext },
    { id: 'repos', box: repos },
    GRID[2],
  ]);
  assert.deepEqual(
    next.map((one) => [one.id, one.move.enter ? null : one.move.delta]),
    [
      ['versions', flipDelta(seen, versionsNext)],
      ['repos', flipDelta(reposFirst, repos)],
    ],
  );
});

test('FlipBook: a dragging card never gets a transition: picked up while sliding it is released at once, and a layout change mid-drag starts nothing on it but remembers its new slot', () => {
  const r = rig();
  r.commit(DEFAULT_LAYOUT, GRID);
  const [vc, vs, vr] = r.commit(SWAPPED_LAYOUT, SWAPPED);
  // 三张都在半路时整行宽的卡被拿起来拖：它照样量得到（dragging）。拿起的卡片要跟指针走，不能被没放完的过渡按住——
  // 拿起那一下就放开它自己那段，别的照常滑
  assert.deepEqual(r.commit(SWAPPED_LAYOUT, SWAPPED, false, ['wide.card']), []);
  assert.equal(vc.anim.stopped, true, 'the dragged card must follow the pointer at once, not be held by a transition');
  assert.equal(vs.anim.stopped, false, 'the other cards keep sliding');
  assert.equal(vr.anim.stopped, false, 'the other cards keep sliding');
  // 拖动中整行宽的卡被拖回第二行：让位的两张往回滑（还在半路，从此刻看到的位置接上）；它自己不起过渡，新格子记进基线
  const versionsSeen = midway(SWAPPED[1].box, versions);
  const reposSeen = midway(SWAPPED[2].box, repos);
  r.seen.set(r.el('versions'), versionsSeen);
  r.seen.set(r.el('repos'), reposSeen);
  assert.deepEqual(
    ledger(r.commit(DEFAULT_LAYOUT, GRID, false, ['wide.card'])),
    [
      ['versions', false],
      ['repos', false],
    ],
  );
  // 松手、落位动画放完之后版本卡被隐藏：整行宽的卡上移——从拖动中途记下的格子（第二行）出发，不是被当成新卡
  r.commit(DEFAULT_LAYOUT, GRID, false, ['wide.card']);
  const hidden = r.commit({}, [
    { id: 'repos', box: reposFirst },
    { id: 'wide.card', box: wideUnderRepos },
  ]);
  assert.deepEqual(
    hidden.map((one) => [one.id, one.move.enter, one.move.enter ? null : one.move.delta]),
    [
      ['repos', false, flipDelta(reposSeen, reposFirst)],
      ['wide.card', false, flipDelta(wideCard, wideUnderRepos)],
    ],
  );
});

/* ---------- 接线（源码断言）：拖动 / 落位中的卡片也量，量到的原样交给 FlipBook ---------- */

const motionSource = fs.readFileSync(
  path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src/pages/project/overview/OverviewPage.motion.ts'),
  'utf8',
);

test('the wiring measures dragging cards too and hands what it measured to the FlipBook', () => {
  const measure = motionSource.slice(motionSource.indexOf('function measure('), motionSource.indexOf('export function findCard('));
  // 量的时候只跳过淡出中的；拖动 / 落位中的带 dragging 标记一起量（曾经在这里就被跳过，基线漏掉落位中的卡片）
  assert.match(measure, /if \(!id \|\| el\.hasAttribute\('data-leaving'\)\) continue;/);
  assert.match(measure, /dragging: el\.hasAttribute\('data-dragging'\)/);
  // 量到的原样交进去：每次提交与栅格改宽两处都走同一个 measure，中间不再筛一遍
  assert.match(motionSource, /book\.current\?\.commit\(layout, measure\(grid\), flipEnv\(grid\), reducedMotion\(\)\);/);
  assert.match(motionSource, /book\.current\?\.rebase\(measure\(grid\)\)/);
});

/* ---------- 自由网格的吸附：cellMetricsOf / snapPlacement / snapSize ---------- */

/** 3 列画布（列宽 300、行高 240、间距 14）：一张 1×1 卡的盒子是 300×240，2 列卡是 614 宽、2 行卡是 494 高。 */
const METRICS = { cellW: 300, rowH: 240, gap: 14 };

test('cellMetricsOf inverts the box formula for any span', () => {
  // 盒子 = 跨格数 × 格子 + (跨格数 - 1) × 间距
  assert.deepEqual(cellMetricsOf({ left: 0, top: 0, width: 300, height: 240 }, 1, 1, 14), METRICS);
  assert.deepEqual(cellMetricsOf({ left: 0, top: 0, width: 614, height: 240 }, 2, 1, 14), METRICS);
  assert.deepEqual(cellMetricsOf({ left: 0, top: 0, width: 614, height: 494 }, 2, 2, 14), METRICS);
  // 退化输入（量的时候还没布局）：跨格数按至少 1 算，不除零
  assert.deepEqual(cellMetricsOf({ left: 0, top: 0, width: 300, height: 240 }, 0, 0, 14), METRICS);
});

test('snapPlacement rounds the visual top-left to the nearest cell', () => {
  // 起点在格子里：原地
  assert.deepEqual(snapPlacement({ left: 0, top: 0, w: 1, cols: 3, metrics: METRICS }), { x: 0, y: 0 });
  assert.deepEqual(snapPlacement({ left: 628, top: 254, w: 1, cols: 3, metrics: METRICS }), { x: 2, y: 1 });
  // 越过半格才换：314 / 2 = 157 是 0 与 1 的分界
  assert.deepEqual(snapPlacement({ left: 156, top: 126, w: 1, cols: 3, metrics: METRICS }), { x: 0, y: 0 });
  assert.deepEqual(snapPlacement({ left: 157, top: 127, w: 1, cols: 3, metrics: METRICS }), { x: 1, y: 1 });
  // 拖出画布左 / 上边缘：钳回 0；往下拖出新行不受限
  assert.deepEqual(snapPlacement({ left: -400, top: -900, w: 1, cols: 3, metrics: METRICS }), { x: 0, y: 0 });
  assert.deepEqual(snapPlacement({ left: 100, top: 5000, w: 1, cols: 3, metrics: METRICS }), { x: 0, y: 20 });
});

test('snapPlacement keeps the whole card inside the canvas: x is clamped to cols - w', () => {
  // 1 列卡最多到第 3 列（x = 2）；2 列卡最多到第 2 列（x = 1）；3 列卡只能 x = 0
  assert.deepEqual(snapPlacement({ left: 5000, top: 0, w: 1, cols: 3, metrics: METRICS }), { x: 2, y: 0 });
  assert.deepEqual(snapPlacement({ left: 5000, top: 0, w: 2, cols: 3, metrics: METRICS }), { x: 1, y: 0 });
  assert.deepEqual(snapPlacement({ left: 5000, top: 0, w: 3, cols: 3, metrics: METRICS }), { x: 0, y: 0 });
  // 窄屏（2 列）同理：1 列卡 x ≤ 1、2 列卡 x = 0
  const narrow = { cellW: 450, rowH: 240, gap: 14 };
  assert.deepEqual(snapPlacement({ left: 5000, top: 0, w: 1, cols: 2, metrics: narrow }), { x: 1, y: 0 });
  assert.deepEqual(snapPlacement({ left: 5000, top: 0, w: 2, cols: 2, metrics: narrow }), { x: 0, y: 0 });
});

test('snapPlacement never throws a card past the server-side coordinate cap', () => {
  assert.deepEqual(snapPlacement({ left: 0, top: 999 * 254 + 100, w: 1, cols: 3, metrics: METRICS }), { x: 0, y: 999 });
});

test('snapSize turns the pointer-driven width and height into grid spans', () => {
  // 宽 / 高 = 跨格数 × 格子 + (跨格数 - 1) × 间距：300 = 1 格、614 = 2 格、928 = 3 格
  assert.deepEqual(snapSize({ width: 300, height: 240, minW: 1, minH: 1, maxW: 3, metrics: METRICS }), { w: 1, h: 1 });
  assert.deepEqual(snapSize({ width: 614, height: 494, minW: 1, minH: 1, maxW: 3, metrics: METRICS }), { w: 2, h: 2 });
  assert.deepEqual(snapSize({ width: 928, height: 748, minW: 1, minH: 1, maxW: 3, metrics: METRICS }), { w: 3, h: 3 });
  // 四舍五入到最近的跨格数
  assert.deepEqual(snapSize({ width: 450, height: 360, minW: 1, minH: 1, maxW: 3, metrics: METRICS }), { w: 1, h: 1 });
  assert.deepEqual(snapSize({ width: 470, height: 380, minW: 1, minH: 1, maxW: 3, metrics: METRICS }), { w: 2, h: 2 });
});

test('snapPlacement works with metrics derived from the dragged card itself', () => {
  // 一张 2×2 的卡（盒子 614×494）反推出来的格子尺寸与别的卡一致
  const metrics = cellMetricsOf({ left: 314, top: 254, width: 614, height: 494 }, 2, 2, 14);
  assert.deepEqual(snapPlacement({ left: 0, top: 0, w: 2, cols: 3, metrics }), { x: 0, y: 0 });
  assert.deepEqual(snapPlacement({ left: 314, top: 508, w: 2, cols: 3, metrics }), { x: 1, y: 2 });
});

test('snapSize rounds half a cell up to the larger span', () => {
  // 跨 1 与 2 格的中点是 457（宽）/ 367（高）：正好一半算 2，差一点还是 1
  assert.deepEqual(snapSize({ width: 457, height: 367, minW: 1, minH: 1, maxW: 3, metrics: METRICS }), { w: 2, h: 2 });
  assert.deepEqual(snapSize({ width: 456, height: 366, minW: 1, minH: 1, maxW: 3, metrics: METRICS }), { w: 1, h: 1 });
});

test('snapSize respects the card minimum and the canvas remaining width', () => {
  // 插件声明最小 2×1：拖得再小也回到 2 列
  assert.deepEqual(snapSize({ width: 100, height: 100, minW: 2, minH: 1, maxW: 3, metrics: METRICS }), { w: 2, h: 1 });
  // 最小高度同理
  assert.deepEqual(snapSize({ width: 300, height: 100, minW: 1, minH: 2, maxW: 3, metrics: METRICS }), { w: 1, h: 2 });
  // 横坐标在第 2 列时只剩 2 列宽（3 - 1）
  assert.deepEqual(snapSize({ width: 928, height: 240, minW: 1, minH: 1, maxW: 2, metrics: METRICS }), { w: 2, h: 1 });
  // 高度到服务端上限 99 封顶
  assert.deepEqual(snapSize({ width: 300, height: 99999, minW: 1, minH: 1, maxW: 3, metrics: METRICS }), { w: 1, h: 99 });
});

test('the drag wiring snaps the card top-left to the grid and dispatches only when the cell changes', () => {
  assert.match(motionSource, /snapPlacement\(\{/);
  assert.match(motionSource, /if \(snapped\.x !== placement\.x \|\| snapped\.y !== placement\.y\) onPlaceRef\.current\(drag\.id, snapped\.x, snapped\.y\);/);
  assert.match(motionSource, /snapSize\(\{/);
  assert.match(motionSource, /if \(size\.w !== placement\.w \|\| size\.h !== placement\.h\) onResizeRef\.current\(drag\.id, size\.w, size\.h\);/);
  // 缩放从右 / 下 / 右下角的海柄按下即开始（不用长按），拖动才走长按
  assert.match(motionSource, /if \(mode === 'resize' \|\| !longPress\) \{/);
  assert.match(motionSource, /onHandlePointerDown: \(event, id\) => drag\.begin\(event, id, 'move', null, false\)/);
  assert.match(motionSource, /drag\.begin\(event, id, 'move', null, true\)/);
  // 手势起点先进 reducer（落格从起点重算），松手 / 中断再丢掉起点
  assert.match(motionSource, /onGrabRef\.current\(drag\.id\);\s*\n\s*place\(\);/);
  assert.match(motionSource, /onReleaseRef\.current\(\);/);
});

/* ---------- 常量在规格范围内 ---------- */

test('durations are within the 150–250ms the spec asks for and the long press is about 250ms', () => {
  assert.ok(FLIP_MS >= 150 && FLIP_MS <= 250, `FLIP_MS=${FLIP_MS}`);
  assert.equal(LONG_PRESS_MS, 250);
  assert.ok(LONG_PRESS_SLOP >= 4 && LONG_PRESS_SLOP <= 10, `LONG_PRESS_SLOP=${LONG_PRESS_SLOP}`);
  assert.ok(LIFT_SCALE > 1 && LIFT_SCALE <= 1.08, `LIFT_SCALE=${LIFT_SCALE}`);
  assert.equal(typeof EASE_OUT, 'string');
});
