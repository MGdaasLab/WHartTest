/**
 * 会话所属项目状态的说明文案（WHTEST-1250，零依赖叶子）：apps/web/tests 直接驱动。
 *
 * 长任务会话所属的项目被删除（或隔天点「继续」）时，此前上下文接口直接 404，面板只能显示「加载失败 + 重试」。
 * 现在服务端随会话详情 / 流式收尾 / 上下文接口下发 projectContext.state，面板按状态给一句准确的说明；
 * 没有这个字段的旧服务端保持原行为（返回 null，不显示）。
 */

export type ChatProjectNoticeLanguage = 'zh' | 'en';

export type ChatProjectContextStateLike = 'active' | 'archived' | 'deleted' | 'revoked';

export interface ChatProjectContextNotice {
  /** revoked 属于无法继续的阻断；归档 / 删除只是告知。 */
  tone: 'warning' | 'danger';
  text: string;
}

const PROJECT_CONTEXT_TEXT: Record<
  ChatProjectContextStateLike,
  Record<ChatProjectNoticeLanguage, string>
> = {
  active: { zh: '', en: '' },
  archived: { zh: '项目已归档', en: 'Project archived' },
  deleted: {
    zh: '项目已删除，该会话不再绑定项目，可继续对话',
    en: 'Project deleted. This conversation is no longer bound to a project; you can keep chatting.',
  },
  revoked: {
    zh: '你已无权访问该会话所属项目，无法继续对话',
    en: 'You no longer have access to the project this conversation belongs to, so you cannot continue.',
  },
};

/** 按项目状态给出说明；active 与未知 / 缺省（旧服务端）不显示任何说明。 */
export function projectContextNotice(
  state: ChatProjectContextStateLike | null | undefined,
  language: ChatProjectNoticeLanguage = 'zh',
): ChatProjectContextNotice | null {
  if (state !== 'archived' && state !== 'deleted' && state !== 'revoked') return null;
  return {
    tone: state === 'revoked' ? 'danger' : 'warning',
    text: PROJECT_CONTEXT_TEXT[state][language],
  };
}

/**
 * 上下文请求失败时还要不要显示「加载失败 + 重试」。
 * 已无权（revoked）时失败是必然的，重试也没有用，只留说明；其它情况照常给重试。
 */
export function shouldShowContextLoadError(error: string | null | undefined, notice: ChatProjectContextNotice | null): boolean {
  return Boolean(error) && !(notice && notice.tone === 'danger');
}
