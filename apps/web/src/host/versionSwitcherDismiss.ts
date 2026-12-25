/**
 * 顶栏两个切换器下拉（项目 / 版本）共用的收起判定与监听绑定（零依赖叶子：不 import React，node:test 用假的 EventTarget 直接驱动）。
 *
 * WHTEST-1245 根因：项目层的内容区——连同插件自己弹出的文档查看抽屉——整个跑在 `sandbox="allow-scripts"` 的插件 iframe 里。
 * 跨源 iframe 文档内的 pointerdown / focusin / keydown 只派发给它自己的 document，永远到不了宿主 document，
 * 所以只挂在 document 上的「点外部收起」在插件页上一个事件都收不到：点页面任意位置下拉都挂着
 * （与抽屉是不是原生 modal <dialog> 无关，点插件页空白处同样不收）。
 *
 * 焦点进入页面内 <iframe> 的瞬间，宿主唯一能观测到的信号是 window 的 blur：此时 document.activeElement 已经是那个
 * <iframe>，宿主元素上不会再有 focusin（Chromium 实测）。所以 window 失焦后再按「焦点是否落进了 <iframe>」补判一次点外部。
 * 切到别的窗口 / 标签页时 activeElement 仍是切换器里的按钮——不算外部，下拉照旧保持打开（既有行为不变）。
 *
 * Esc 只有焦点在宿主文档里才收得到：iframe 文档里的按键同样到不了宿主（焦点进了 iframe 时下拉已经随上面的规则收起）。
 */

/** 下拉根节点（触发器 + 面板）：点在它之外、或焦点落到它之外，都算「外部」。 */
export interface DismissRoot {
  contains(node: Node | null): boolean;
}

export interface VersionSwitcherDismissTarget {
  /** 下拉根节点；组件已卸载或根节点取不到时返回 null，此时一律按外部处理。 */
  root: () => DismissRoot | null;
  /** 收起下拉，不动焦点：点外部、焦点移出、焦点进了插件 iframe。 */
  dismiss: () => void;
  /** Esc：收起下拉并把焦点放回触发按钮。 */
  escape: () => void;
}

/** 挂监听的两个事件源；默认取浏览器全局，测试传入假的 EventTarget。 */
export interface VersionSwitcherDismissEnvironment {
  document: {
    readonly activeElement: Element | null;
    addEventListener(type: string, listener: (event: Event) => void, capture?: boolean): void;
    removeEventListener(type: string, listener: (event: Event) => void, capture?: boolean): void;
  };
  window: {
    addEventListener(type: string, listener: (event: Event) => void, capture?: boolean): void;
    removeEventListener(type: string, listener: (event: Event) => void, capture?: boolean): void;
  };
}

/** 事件目标是否在下拉之外（与旧实现同一口径：根节点取不到也算外部）。 */
export function isOutsideRoot(root: DismissRoot | null, target: EventTarget | null): boolean {
  return !root?.contains(target as Node | null);
}

/** window 失焦后焦点是否落进了页面内的 <iframe>（插件页 / 插件卡片 / 预览）：这类点击宿主收不到 pointerdown。 */
export function isFocusTakenByFrame(activeElement: Element | null): boolean {
  return activeElement !== null && activeElement.tagName === 'IFRAME';
}

/**
 * 下拉打开期间绑定四路收起信号，返回解绑函数（组件在 effect 清理里调用）：
 * document 捕获阶段的 pointerdown / focusin（宿主内的点外部与焦点移出）、window 的 blur（焦点进了 iframe）、
 * window 捕获阶段的 Esc。
 */
export function bindVersionSwitcherDismiss(
  target: VersionSwitcherDismissTarget,
  env: VersionSwitcherDismissEnvironment = { document, window },
): () => void {
  const onOutside = (event: Event) => {
    if (isOutsideRoot(target.root(), event.target)) target.dismiss();
  };
  const onWindowBlur = () => {
    if (isFocusTakenByFrame(env.document.activeElement)) target.dismiss();
  };
  const onKeyDown = (event: Event) => {
    // 事件源只按 Event 声明；key 是键盘事件特有的字段。
    if ((event as KeyboardEvent).key !== 'Escape') return;
    event.stopPropagation();
    target.escape();
  };

  env.document.addEventListener('pointerdown', onOutside, true);
  env.document.addEventListener('focusin', onOutside, true);
  env.window.addEventListener('blur', onWindowBlur);
  env.window.addEventListener('keydown', onKeyDown, true);
  return () => {
    env.document.removeEventListener('pointerdown', onOutside, true);
    env.document.removeEventListener('focusin', onOutside, true);
    env.window.removeEventListener('blur', onWindowBlur);
    env.window.removeEventListener('keydown', onKeyDown, true);
  };
}
