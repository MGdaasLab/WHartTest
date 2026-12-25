/**
 * 登录页「页签 × 错误提示」的纯状态机（零依赖叶子，node 测试直接驱动；接线在 LoginPage.tsx）。
 *
 * WHTEST-1214：账号 / SSO 两个面板曾共用一份组件级 error，切页签不清——账号页签提交失败后切到
 * 「企业统一身份」，上一页签的错误条原样出现在 SSO 面板里（反向同理）。所以错误提示带上发起它的页签：
 * - 面板只渲染属于自己页签的错误（errorForTab）；
 * - 切页签一律清空，回到原页签也不会再见上一次的提示；
 * - 提交即清掉已有提示（再次提交不残留上一次的失败）；
 * - 请求在途时用户已切走的迟到失败落回原页签名下，不会串进当前面板。
 */

export type LoginTab = 'account' | 'sso';

/** 属于某个页签的错误提示：只有该页签的面板渲染它。 */
export interface LoginTabError {
  readonly tab: LoginTab;
  readonly message: string;
}

export interface LoginPanelState {
  readonly tab: LoginTab;
  readonly error: LoginTabError | null;
}

export type LoginPanelAction =
  | { readonly type: 'switch-tab'; readonly tab: LoginTab }
  | { readonly type: 'submit' }
  | { readonly type: 'fail'; readonly tab: LoginTab; readonly message: string };

export const LOGIN_PANEL_INITIAL: LoginPanelState = { tab: 'account', error: null };

export function loginPanelReducer(state: LoginPanelState, action: LoginPanelAction): LoginPanelState {
  switch (action.type) {
    // 切页签即清掉上一页签的错误提示；点当前页签同样算一次切换。
    case 'switch-tab':
      return state.tab === action.tab && state.error === null ? state : { tab: action.tab, error: null };
    case 'submit':
      return state.error === null ? state : { ...state, error: null };
    // 失败归属发起请求的页签，而不是失败落定那一刻恰好显示的页签。
    case 'fail':
      return { ...state, error: { tab: action.tab, message: action.message } };
    default:
      return state;
  }
}

/** 面板只渲染属于自己页签的错误提示。 */
export function errorForTab(error: LoginTabError | null, tab: LoginTab): string | null {
  return error !== null && error.tab === tab ? error.message : null;
}
