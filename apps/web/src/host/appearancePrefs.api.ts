/**
 * 个人外观与语言偏好接口（GET / PUT `/api/v1/me/ui-prefs/appearance`）：登录即可，只读写自己的，
 * 不需要权限点。与侧栏菜单顺序（nav-order）走同一个用户偏好端点。
 */
import { api } from '../lib/api';
import {
  APPEARANCE_PREF_PATH,
  normalizeAppearancePrefs,
  type AppearancePrefs,
} from './appearancePrefs.model';

export const appearancePrefsApi = {
  /** 该账号存过的偏好；没存过回 null。 */
  get: async (): Promise<AppearancePrefs | null> => {
    const payload = await api.request<{ value?: unknown } | null>(APPEARANCE_PREF_PATH, {
      authRedirect: false,
    });
    return normalizeAppearancePrefs(payload?.value);
  },
  /**
   * 整份覆盖写。 readOnly：纯个人偏好写，不让通知中心等全局监听者白刷一轮；
   * 写成功后 lib/api 照常派发偏好变更事件，ThemeProvider 重新读一次对齐。
   */
  save: async (prefs: AppearancePrefs): Promise<AppearancePrefs> => {
    await api.request(APPEARANCE_PREF_PATH, {
      method: 'PUT',
      json: { value: prefs },
      authRedirect: false,
      keepalive: true,
      readOnly: true,
    });
    return prefs;
  },
};
