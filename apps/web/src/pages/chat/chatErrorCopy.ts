/**
 * 接口错误 → 给用户看的一句话（零依赖叶子）：apps/web/tests 直接驱动，ChatPage.api.describeError 只做适配。
 *
 * WHTEST-1250：长任务会话所属的项目被删除 / 已无权时，服务端回 session_project_unavailable（404）并带具体原因。
 * 此前所有 404 一律显示「对象不存在或已被删除（HTTP 404）」，网络层失败则把浏览器原文「Failed to fetch」直接给用户。
 * 现在：项目类错误码转述服务端文案；网络错误与 404 分开提示；其余 404 / 403 / 405 文案保持不变。
 */

export interface ChatErrorFacts {
  /** HTTP 状态码；请求没发出去 / 没收到响应（网络层失败）为 null。 */
  status: number | null;
  /** 服务端错误码（响应体 code）。 */
  code?: string;
  /** 服务端返回的文案；响应体没有文案时是「HTTP 404」这类占位。 */
  message?: string;
}

export type ChatErrorLanguage = 'zh' | 'en';

/** 项目类错误码：服务端给了具体原因，原样转述，不再一律显示「对象不存在或已被删除」。 */
export const PROJECT_ERROR_CODES: ReadonlySet<string> = new Set([
  'session_project_unavailable',
  'project_not_found',
]);

export const CHAT_ERROR_COPY: Record<
  ChatErrorLanguage,
  {
    network: string;
    unknown: string;
    methodNotAllowed: string;
    modelNotFound: string;
    notFound: string;
    forbidden: string;
    requestFailed: (status: number) => string;
    projectUnavailable: string;
  }
> = {
  zh: {
    network: '网络异常，请稍后重试',
    unknown: '请求失败，请稍后重试',
    methodNotAllowed: '当前后端未提供该接口（HTTP 405），改动未保存',
    modelNotFound: '所选模型在当前作用域不可用，请切换模型后重试',
    notFound: '对象不存在或已被删除（HTTP 404）',
    forbidden: '服务端拒绝访问（HTTP 403）',
    requestFailed: (status) => '请求失败（HTTP ' + status + '）',
    projectUnavailable: '会话所属项目不可用（已删除或无权访问），无法继续对话',
  },
  en: {
    network: 'Network error, please try again later',
    unknown: 'Request failed, please try again later',
    methodNotAllowed: 'This backend does not provide the API (HTTP 405); changes were not saved',
    modelNotFound: 'The selected model is unavailable in this scope; switch models and retry',
    notFound: 'Object not found or deleted (HTTP 404)',
    forbidden: 'Access denied by the server (HTTP 403)',
    requestFailed: (status) => 'Request failed (HTTP ' + status + ')',
    projectUnavailable:
      'The project this conversation belongs to is unavailable (deleted or no access); you cannot continue',
  },
};

/** lib/api 的 extractMessage 在响应体没有文案时的占位（「HTTP 404」），不算服务端给的原因。 */
const PLACEHOLDER_MESSAGE = /^HTTP \d{3}$/;

/** 网络层失败：请求没发出去或连接中断，浏览器抛的是 TypeError（Failed to fetch / Load failed / NetworkError…）。 */
export function isNetworkTransportError(name: string, message: string): boolean {
  return name === 'TypeError' && /fetch|network|load failed/i.test(message);
}

export function describeChatError(facts: ChatErrorFacts, language: ChatErrorLanguage = 'zh'): string {
  const copy = CHAT_ERROR_COPY[language];
  if (facts.status === null) return copy.network;
  const serverMessage = (facts.message || '').trim();
  const hasServerMessage = Boolean(serverMessage) && !PLACEHOLDER_MESSAGE.test(serverMessage);
  if (facts.status === 405) return copy.methodNotAllowed;
  if (facts.status === 404 && facts.code === 'model_not_found') return copy.modelNotFound;
  if (facts.code && PROJECT_ERROR_CODES.has(facts.code)) {
    return hasServerMessage ? serverMessage : copy.projectUnavailable;
  }
  if (facts.status === 404) return copy.notFound;
  if (facts.status === 403) return copy.forbidden;
  return hasServerMessage ? serverMessage : copy.requestFailed(facts.status);
}
