import { createContext, useContext } from 'react';

/**
 * 页面 → 壳层快捷对话抽屉的通道（叶子模块，运行时只依赖 react）。
 *
 * 壳层只有一份快捷对话控制器（useQuickChatEntry）：顶栏 / 悬浮入口与插件 AI 生成（host.openChatSession）
 * 弹的是同一个抽屉——会话历史列表 + 消息区 + 输入框。页面上的「打开对话」入口（如仪表盘最近对话的
 * 「查看全部」）要弹的也是它，不在各页自拼会话抽屉。
 * 与 projectLayerContext 同一种拆法：context 放叶子，页面只 import 它；Provider 在抽屉宿主模块
 * （QuickChatPanelProvider），由 AppShell 挂在页面子树外层。页面不 import AppShell——它 import 着
 * 登记全部页面组件的路由表，会成环。
 * 前端不判权——抽屉可用与否由壳层按 ai.chat 与快捷对话配置判定后放进上下文。
 */

export interface QuickChatPanelValue {
  /** 抽屉当前可用（已启用 + 配置已就绪 + 不在完整对话页）；不可用时页面走自己的回退。 */
  available: boolean;
  /** 打开抽屉，落点与点顶栏 / 悬浮入口相同。 */
  open: () => void;
}

/** 不在壳层内（或壳层没提供）时的值：抽屉不可用，页面走回退。 */
const NO_PROVIDER: QuickChatPanelValue = {
  available: false,
  open: () => {},
};

/** Provider 在 host/quickchat/QuickChatWidget.tsx（QuickChatPanelProvider）；这里只放 context 本身，两边引的是同一个实例。 */
export const QuickChatPanelContext = createContext<QuickChatPanelValue>(NO_PROVIDER);

/** 取壳层快捷对话抽屉的开关；不在壳层内时 available 为 false。 */
export function useQuickChatPanel(): QuickChatPanelValue {
  return useContext(QuickChatPanelContext);
}

/**
 * 页面入口的落点：抽屉可用就弹抽屉，否则走调用方给的回退（进完整对话页——它同样有历史列表与输入框）。
 */
export function openChatPanel(panel: QuickChatPanelValue, fallback: () => void): void {
  if (panel.available) panel.open();
  else fallback();
}

/**
 * 带「聚焦某个会话」的打开入口（WHTEST-2576，命令面板 / 最近会话选会话）：抽屉可用就聚焦该会话弹出——
 * 与抽屉里点会话行同一条激活链路，不跳完整对话页；不可用时走调用方给的跳页回退。
 * available 由壳层从控制器取值传入（AppShell 持有 quickChatCtrl，不经上下文），本模块只做落点决策。
 */
export function openChatSessionPanel(
  available: boolean,
  focusSession: (sessionId: string) => void,
  sessionId: string,
  fallback: () => void,
): void {
  if (available) focusSession(sessionId);
  else fallback();
}
