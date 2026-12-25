/** 默认模型与系统提示词（只读）：数据来自模块路由与模型池接口；作为对话形象分区里的一个设置行。 */
import { useTheme, type Language } from '../../../../host';
import { useQuickChatModelInfo } from './QuickChat.hooks';
import './QuickChat.model.css';
import { Button, Tag } from 'antd';
import { EmptyData } from '../../../../components/empty';


const MODEL_COPY: Record<
  Language,
  {
    title: string;
    retry: string;
    emptyTitle: string;
    emptyDesc: string;
    moduleRoute: string;
    effectiveModel: string;
    systemPrompt: string;
    promptFallback: string;
  }
> = {
  zh: {
    title: '默认模型与提示词',
    retry: '重试',
    emptyTitle: '尚未配置模型',
    emptyDesc:
      '快捷对话沿用「LLM 对话」模块路由；请先到「模型配置」新增模型并填写 Base URL 与 API Key，这里会自动显示生效模型与系统提示词。',
    moduleRoute: '模块路由',
    effectiveModel: '生效模型',
    systemPrompt: '系统提示词',
    promptFallback: '未单独设置，使用平台默认提示词',
  },
  en: {
    title: 'Default model & prompt',
    retry: 'Retry',
    emptyTitle: 'No model configured',
    emptyDesc:
      'Quick chat inherits the "LLM Chat" module route. Add a model with Base URL and API Key in Model Config to see it here.',
    moduleRoute: 'Module route',
    effectiveModel: 'Active model',
    systemPrompt: 'System prompt',
    promptFallback: 'Not set; uses the platform default prompt',
  },
};

export function QuickChatModelCard() {
  const { language } = useTheme();
  const copy = MODEL_COPY[language] ?? MODEL_COPY.zh;
  const { info, loading, error, reload } = useQuickChatModelInfo(language);

  return (
    <div className="ps-row">
      <div className="ps-row-label">{copy.title}</div>
      <div className="ps-row-body">
        {loading ? (
          <div className="qc-model-body" aria-hidden="true">
            <span className="skeleton qc-skel-line" style={{ width: '72%' }} />
            <span className="skeleton qc-skel-line" style={{ width: '54%' }} />
            <span className="skeleton qc-skel-line" style={{ width: '86%' }} />
          </div>
        ) : error ? (
          <div className="qc-model-error">
            <span>{error}</span>
            <Button htmlType="button" className="btn btn-sm btn-ghost" onClick={reload} type="text" size="small">
              {copy.retry}
            </Button>
          </div>
        ) : info && !info.configured ? (
          <EmptyData variant="plain" title={copy.emptyTitle} description={copy.emptyDesc} />
        ) : info ? (
          <>
            <dl className="qc-kv">
              <dt>{copy.moduleRoute}</dt>
              <dd>{info.moduleName}</dd>
              <dt>{copy.effectiveModel}</dt>
              <dd>
                {info.effectiveModel}
                <Tag color="default" className="tag tag--outline qc-kv-tag">{info.source}</Tag>
              </dd>
              <dt>{copy.systemPrompt}</dt>
              <dd className="qc-prompt" title={info.prompt}>
                {info.prompt || copy.promptFallback}
              </dd>
            </dl>
          </>
        ) : null}
      </div>
    </div>
  );
}
