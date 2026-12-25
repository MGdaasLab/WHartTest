/**
 * WHTEST-1245：顶栏版本下拉「选中即收起 + 点下拉外面任何地方都收起」。
 *
 * 根因：项目层内容区（含插件自己弹出的文档查看抽屉）在 `sandbox="allow-scripts"` 的插件 iframe 里，iframe 文档内的
 * pointerdown / focusin / keydown 只派发给它自己的 document，宿主 document 上的外部点击监听一个都收不到。
 * 焦点进入 iframe 时宿主唯一能观测到的是 window 的 blur（此刻 activeElement 已经是那个 <iframe>）。
 * 收起判定与绑定在零依赖的 host/versionSwitcherDismiss.ts，这里用假的 EventTarget 按真实派发直接驱动；
 * 组件本体（VersionSwitcher.tsx）读源码做文本守卫。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  bindVersionSwitcherDismiss,
  isFocusTakenByFrame,
  isOutsideRoot,
  type DismissRoot,
} from '../src/host/versionSwitcherDismiss.ts';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const read = (rel: string) => fs.readFileSync(path.join(webSrc, rel), 'utf8');

/* ---------- 假的 document / window：记录注册方式，派发走 Node 自带的 EventTarget ---------- */

/**
 * 叶子按 DOM 惯例用布尔 capture 注册 / 解绑；Node 自带的 EventTarget 解绑时不认布尔 true（只在测试环境成立），
 * 这里统一折成对象写法再交给它。
 */
const asOptions = (capture?: boolean) => ({ capture: Boolean(capture) });

class FakeDocument extends EventTarget {
  activeElement: Element | null = null;
  readonly added: Array<[string, boolean | undefined]> = [];
  readonly removed: Array<[string, boolean | undefined]> = [];

  addEventListener(type: string, listener: (event: Event) => void, capture?: boolean): void {
    this.added.push([type, capture]);
    super.addEventListener(type, listener, asOptions(capture));
  }

  removeEventListener(type: string, listener: (event: Event) => void, capture?: boolean): void {
    this.removed.push([type, capture]);
    super.removeEventListener(type, listener, asOptions(capture));
  }
}

class FakeWindow extends EventTarget {
  readonly added: Array<[string, boolean | undefined]> = [];
  readonly removed: Array<[string, boolean | undefined]> = [];

  addEventListener(type: string, listener: (event: Event) => void, capture?: boolean): void {
    this.added.push([type, capture]);
    super.addEventListener(type, listener, asOptions(capture));
  }

  removeEventListener(type: string, listener: (event: Event) => void, capture?: boolean): void {
    this.removed.push([type, capture]);
    super.removeEventListener(type, listener, asOptions(capture));
  }
}

/** 事件目标由测试指定（真实浏览器里 target 是被点的那个节点）。 */
class TargetedEvent extends Event {
  #target: EventTarget | null;

  constructor(type: string, target: EventTarget | null) {
    super(type);
    this.#target = target;
  }

  get target(): EventTarget | null {
    return this.#target;
  }
}

class FakeKeyboardEvent extends Event {
  key: string;
  stopped = false;

  constructor(key: string) {
    super('keydown');
    this.key = key;
  }

  stopPropagation(): void {
    this.stopped = true;
  }
}

const element = (tagName: string): Element => ({ tagName }) as Element;

function setup() {
  const document = new FakeDocument();
  const window = new FakeWindow();
  const trigger = new EventTarget();
  const option = new EventTarget();
  const inside = new Set<EventTarget>([trigger, option]);
  const env = { document, window };
  let root: DismissRoot | null = { contains: (node) => node !== null && inside.has(node) };
  const calls = { dismiss: 0, escape: 0 };
  const unbind = bindVersionSwitcherDismiss(
    {
      root: () => root,
      dismiss: () => {
        calls.dismiss += 1;
      },
      escape: () => {
        calls.escape += 1;
      },
    },
    env,
  );
  return {
    document,
    window,
    trigger,
    option,
    calls,
    unbind,
    /** 点在宿主页面里：pointerdown 到达宿主 document（真实浏览器里下落即收起，随后的 focusin 已无面板可关）。 */
    clickHost: (target: EventTarget | null) => {
      document.dispatchEvent(new TargetedEvent('pointerdown', target));
    },
    /** 焦点进出（Tab / programmatic focus），没有指针事件。 */
    focus: (target: EventTarget | null) => {
      document.dispatchEvent(new TargetedEvent('focusin', target));
    },
    dropRoot: () => {
      root = null;
    },
  };
}

test('纯判定：下拉之外算外部（根节点取不到也算），焦点落进 <iframe> 算进了插件页', () => {
  const inside = new EventTarget();
  const root = { contains: (node: Node | null) => node === inside };
  assert.equal(isOutsideRoot(root, inside), false);
  assert.equal(isOutsideRoot(root, new EventTarget()), true);
  assert.equal(isOutsideRoot(root, null), true);
  assert.equal(isOutsideRoot(null, inside), true);

  assert.equal(isFocusTakenByFrame(element('IFRAME')), true);
  assert.equal(isFocusTakenByFrame(element('BUTTON')), false);
  assert.equal(isFocusTakenByFrame(element('BODY')), false);
  assert.equal(isFocusTakenByFrame(null), false);
});

test('监听合同：document 捕获阶段的 pointerdown / focusin、window 的 blur 与捕获阶段的 keydown，解绑逐项对上', () => {
  const rig = setup();
  assert.deepEqual(rig.document.added, [
    ['pointerdown', true],
    ['focusin', true],
  ]);
  assert.deepEqual(rig.window.added, [
    ['blur', undefined],
    ['keydown', true],
  ]);
  assert.deepEqual(rig.document.removed, []);
  assert.deepEqual(rig.window.removed, []);

  rig.unbind();
  assert.deepEqual(rig.document.removed, rig.document.added);
  assert.deepEqual(rig.window.removed, rig.window.added);
});

test('宿主内：点下拉外面、Tab 走出下拉都收起；点触发器 / 选项、焦点在下拉里不动', () => {
  const rig = setup();
  const pageButton = new EventTarget();
  const searchInput = new EventTarget();

  rig.clickHost(rig.trigger);
  rig.clickHost(rig.option);
  rig.focus(rig.option);
  assert.equal(rig.calls.dismiss, 0, '切换器内部的点击与焦点不收起');

  rig.clickHost(pageButton);
  assert.equal(rig.calls.dismiss, 1, '点宿主页面里的其它控件收起');
  rig.clickHost(null);
  assert.equal(rig.calls.dismiss, 2, '点不到具体节点也算外部');

  rig.focus(searchInput);
  assert.equal(rig.calls.dismiss, 3, 'Tab 从下拉里走出去收起');
  assert.equal(rig.calls.escape, 0, '点外部不动 Esc 回调');
});

test('WHTEST-1245：点进插件页（含插件里的文档查看抽屉）收起——宿主收不到 pointerdown，只靠 window 失焦补判', () => {
  const rig = setup();
  const pluginDocument = new EventTarget();
  const drawerBody = new EventTarget();
  let pluginPointerDowns = 0;
  pluginDocument.addEventListener('pointerdown', () => {
    pluginPointerDowns += 1;
  });

  // 用户点开顶栏版本下拉：触发器拿到焦点。
  rig.clickHost(rig.trigger);
  rig.document.activeElement = element('BUTTON');
  assert.equal(rig.calls.dismiss, 0);

  // 再点插件 iframe 里的抽屉：pointerdown 只派发给插件自己的 document，宿主 document 上什么都没有。
  pluginDocument.dispatchEvent(new TargetedEvent('pointerdown', drawerBody));
  assert.equal(pluginPointerDowns, 1);
  assert.equal(rig.calls.dismiss, 0, '此刻宿主还没收到任何信号——这正是修复前下拉一直挂着的原因');

  // 焦点进了 iframe：宿主只收到 window 的 blur，activeElement 已经是那个 <iframe>。
  rig.document.activeElement = element('IFRAME');
  rig.window.dispatchEvent(new Event('blur'));
  assert.equal(rig.calls.dismiss, 1, 'window 失焦且焦点在 <iframe> 上 → 收起');
  assert.equal(rig.calls.escape, 0, '点外部不抢焦点');
});

test('切到别的窗口 / 标签页不收起：window 失焦但焦点仍留在切换器里（既有行为不变）', () => {
  const rig = setup();
  rig.clickHost(rig.trigger);
  for (const active of [element('BUTTON'), element('BODY'), null]) {
    rig.document.activeElement = active;
    rig.window.dispatchEvent(new Event('blur'));
  }
  assert.equal(rig.calls.dismiss, 0);
});

test('Esc：收起并把焦点交回触发按钮的回调，事件就地截断；其它按键不动作', () => {
  const rig = setup();
  const tab = new FakeKeyboardEvent('Tab');
  rig.window.dispatchEvent(tab);
  assert.equal(rig.calls.escape, 0);
  assert.equal(rig.calls.dismiss, 0);

  const escape = new FakeKeyboardEvent('Escape');
  rig.window.dispatchEvent(escape);
  assert.equal(rig.calls.escape, 1);
  assert.equal(rig.calls.dismiss, 0, 'Esc 走 escape 回调（多一步把焦点放回按钮），不重复计 dismiss');
  assert.equal(escape.stopped, true, 'Esc 不再往下传给页面上别的 Esc 处理');
});

test('解绑后四路信号都不再动作（下拉已收起 / 组件卸载）；根节点取不到时宿主内的点击一律算外部', () => {
  const rig = setup();
  rig.unbind();
  rig.clickHost(new EventTarget());
  rig.focus(new EventTarget());
  rig.document.activeElement = element('IFRAME');
  rig.window.dispatchEvent(new Event('blur'));
  rig.window.dispatchEvent(new FakeKeyboardEvent('Escape'));
  assert.deepEqual(rig.calls, { dismiss: 0, escape: 0 });

  const fresh = setup();
  fresh.dropRoot();
  fresh.clickHost(fresh.trigger);
  assert.equal(fresh.calls.dismiss, 1, '根节点没了（已卸载）→ 不再认「切换器内部」');
});

test('收起判定是零依赖叶子：不 import React / 其它模块，node:test 才能直接驱动', () => {
  assert.doesNotMatch(read('host/versionSwitcherDismiss.ts'), /^import /m);
  assert.doesNotMatch(read('host/versionSwitcherDismiss.ts'), /:\s*any\b|as any\b|@ts-ignore|@ts-expect-error/);
});

/**
 * 顶栏两个切换器（版本 / 项目）同一根因、同一份修法：打开期间把收起判定整份交给叶子，组件里不留一套只挂在
 * document 上的旧监听（那一套收不到插件 iframe 里的点击）。
 */
function assertSwitcherBindsDismissLeaf(rel: string): void {
  const source = read(rel);
  assert.match(source, /import \{ bindVersionSwitcherDismiss \} from '\.\/versionSwitcherDismiss';/, rel);
  assert.match(
    source,
    /useEffect\(\(\) => \{\s*if \(!open\) return;\s*return bindVersionSwitcherDismiss\(\{\s*root: \(\) => rootRef\.current,\s*dismiss: \(\) => setOpen\(false\),\s*escape: \(\) => \{\s*setOpen\(false\);\s*triggerRef\.current\?\.focus\(\);\s*\},\s*\}\);\s*\}, \[open\]\);/,
    rel + ' 打开期间绑定收起叶子，Esc / 点外部各走各的回调',
  );
  assert.doesNotMatch(source, /addEventListener\('(pointerdown|focusin|blur|keydown)'/, rel + ' 不再自带一套外部点击 / Esc 监听');
  // 键盘可达性不变：触发器是带 aria-expanded / aria-controls 的按钮，Esc 与选中的焦点回归都指向它。
  assert.match(source, /ref=\{triggerRef\}[\s\S]*?aria-expanded=\{open\}\s+aria-controls=\{open \? menuId : undefined\}/, rel);
  // 路由变化（前进 / 后退 / 切换成功后的跳转）照旧收起。
  assert.match(source, /useEffect\(\(\) => \{\s*setOpen\(false\);[^}]*\}, \[path\]\);/, rel);
}

test('VersionSwitcher：打开期间绑定收起叶子，选中即收起并把焦点放回按钮', () => {
  assertSwitcherBindsDismissLeaf('host/VersionSwitcher.tsx');
  const source = read('host/VersionSwitcher.tsx');
  // 选中即收起：单个版本与「全部版本」都是切换后关面板、焦点回按钮。
  assert.match(
    source,
    /const choose = \(id: string\) => \{\s*setCurrent\(id\);\s*setOpen\(false\);\s*triggerRef\.current\?\.focus\(\);\s*\};/,
  );
  assert.match(
    source,
    /const chooseAll = \(\) => \{\s*setAllVersions\(\);\s*setOpen\(false\);\s*triggerRef\.current\?\.focus\(\);\s*\};/,
  );
  assert.match(source, /aria-current=\{allSelected \? 'true' : undefined\}\s+title=\{t\.allVersions\}\s+onClick=\{chooseAll\}/);
  assert.match(source, /title=\{item\.name\}\s+onClick=\{\(\) => choose\(item\.id\)\}/);
});

test('ProjectSwitcher：同一根因同一修法——打开期间绑定收起叶子，切换流程与失败提示不变', () => {
  assertSwitcherBindsDismissLeaf('host/ProjectSwitcher.tsx');
  const source = read('host/ProjectSwitcher.tsx');
  // 选中当前项目 / 没有可去的模块：直接收起。
  assert.match(source, /if \(target\.id === projectId \|\| \(!moduleId && !pluginSlug\)\) \{\s*setOpen\(false\);\s*return;\s*\}/);
  // 同步失败留在当前项目：下拉保持打开并给出可读的原因（点外部 / 焦点进了插件页才收起）。
  assert.match(source, /setSwitchError\(describeError\(result\.error, language\)\);/);
  assert.match(source, /<div className="dropdown-note" role="alert">/);
  // 触发器与选项仍是可 Tab 到的按钮，开关由 click 切换。
  assert.match(source, /onClick=\{\(\) => setOpen\(\(current\) => !current\)\}/);
  assert.match(source, /aria-current=\{current \? 'true' : undefined\}\s+onClick=\{\(\) => void choose\(item\)\}/);
});

test('收起叶子的说明与使用方对得上：两个切换器都从它取收起判定', () => {
  const leaf = read('host/versionSwitcherDismiss.ts');
  assert.match(leaf, /顶栏两个切换器下拉（项目 \/ 版本）共用/);
  const hosts = ['host/VersionSwitcher.tsx', 'host/ProjectSwitcher.tsx'].filter((rel) =>
    /bindVersionSwitcherDismiss\(/.test(read(rel)),
  );
  assert.deepEqual(hosts, ['host/VersionSwitcher.tsx', 'host/ProjectSwitcher.tsx']);
});
