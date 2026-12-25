/**
 * 模型 / 推理等级配置胶囊：内容自适应的触发器 + portal 到 body 的 fixed 配置卡片。
 * 快捷对话抽屉与完整对话页共用（触发器都位于发送键左侧）；交互：主视图显示模型与推理等级两行，
 * 点进子视图列表选择，Esc / 面板外点击收起，选择后回焦触发器。
 * 弹层不使用组件内 absolute 定位，避免被 composer 输入区裁剪遮挡。
 * 模型子视图是单层平铺列表（替代 WHTEST-1262 的两级选型）：顶部「搜索模型」按模型名过滤
 * （大小写不敏感，无结果给 EmptyData 空态提示），模型按服务商分节平铺——服务商只是浅灰小节
 * 标题行，不再是嵌套子级。可用与否由服务端判定并下发，这里只装配；项目策略限制了可选范围时，
 * 在列表底部给一句说明和「策略配置」入口，而不是静默少掉几项。
 */
import { Fragment, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import type { Language } from '../../host/ThemeProvider';
import { AppCheckMark, AppSearch, EmptyData } from '../../components';
import { providerKeyLabel } from '../settings/panes/models/ProviderCopy';
import { ChatChevronIcon } from './ChatPage.icons';
import type { ChatModelPolicy } from './ChatPage.types';
import { chatModelSubtitle, filterChatModelGroups, groupChatModelsByProvider } from './chatModelGroups';
import { computeAnchoredPopoverPosition } from './chatContextRing';
import './ChatConfigPopover.css';
import { Button, Tag } from 'antd';


const PICKER_TEXT: Record<
  Language,
  {
    projectGroup: string;
    searchModels: string;
    noModels: string;
    /** 项目策略只开放了部分模型：入参为未开放模型的名称清单与数量。 */
    policyRestricted: (names: string, count: number) => string;
    policyOpen: string;
  }
> = {
  zh: {
    projectGroup: '项目私有模型',
    searchModels: '搜索模型…',
    noModels: '没有匹配的模型',
    policyRestricted: (names, count) =>
      '项目策略只开放了部分模型，另有 ' + count + ' 个未开放：' + names + '。',
    policyOpen: '去策略配置',
  },
  en: {
    projectGroup: 'Project models',
    searchModels: 'Search models…',
    noModels: 'No matching models',
    policyRestricted: (names, count) =>
      'The project policy allows only some models; ' + count + ' not available here: ' + names + '.',
    policyOpen: 'Open policy settings',
  },
};

export interface ChatConfigLabels {
  trigger: string;
  model: string;
  reasoningLevel: string;
  noModel: string;
  selectModel: string;
  selectReasoningLevel: string;
  levelLabels: Record<string, string>;
}

export interface ChatConfigPopoverProps {
  /** 服务端下发的可用模型；带服务商归属（providerId / providerName）时按服务商分节平铺展示。 */
  models: Array<{
    id: string;
    name: string;
    scope?: 'platform' | 'project';
    providerId?: string | null;
    providerName?: string | null;
    provider?: string;
    modelId?: string;
  }>;
  selectedModelId: string;
  onModelChange: (modelId: string) => void;
  thinkingOptions: string[];
  thinkingLevel: string;
  onThinkingLevelChange: (level: string) => void;
  labels: ChatConfigLabels;
  /** 触发器最大宽度（CSS 长度表达式），默认 320px */
  maxWidth?: string;
  /** 弹出面板最大宽度（CSS 长度表达式），默认 calc(100vw - 32px) */
  panelMaxWidth?: string;
  /** 外部禁用（例如发送中）；无模型时始终禁用 */
  disabled?: boolean;
  /** 英文模式下项目模型标签 */
  language?: Language;
  /** 当前项目的大模型策略（服务端下发）：custom 且有未开放模型时，列表底部给说明与策略配置入口。 */
  policy?: ChatModelPolicy | null;
  /** 「去策略配置」：调用方按能力位决定是否提供（页面不判权，没有入口时只留说明文字）。 */
  onOpenPolicy?: () => void;
}

type ConfigView = 'main' | 'model' | 'reasoning';

export function ChatConfigPopover({
  models,
  selectedModelId,
  onModelChange,
  thinkingOptions,
  thinkingLevel,
  onThinkingLevelChange,
  labels,
  maxWidth,
  panelMaxWidth,
  disabled = false,
  language = 'zh',
  policy = null,
  onOpenPolicy,
}: ChatConfigPopoverProps) {
  const [open, setOpen] = useState(false);
  const [view, setView] = useState<ConfigView>('main');
  /** 模型列表顶部的搜索词：输入即按模型名过滤（大小写不敏感），清空恢复全量。 */
  const [modelQuery, setModelQuery] = useState('');
  /** 弹层 fixed 坐标；未测量完成时为 null（首帧隐藏，避免跳动） */
  const [pos, setPos] = useState<{ top: number; left: number } | null>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);

  const reposition = useCallback(() => {
    const trigger = triggerRef.current;
    const panel = panelRef.current;
    if (!trigger || !panel) return;
    const rect = trigger.getBoundingClientRect();
    const viewportWidth = window.innerWidth;
    const viewportHeight = window.innerHeight;
    const gap = 8;
    const viewportEdge = 16;
    /* 宽度以实测为准（CSS min(320px, 100vw-32px) 与会话抽屉的 panelMaxWidth 都可能收窄） */
    const menuWidth = panel.offsetWidth || Math.min(320, viewportWidth - viewportEdge * 2);
    const menuHeight = panel.offsetHeight;

    /* 水平：以触发器中心居中，贴边时保持 16px 视口安全边距；垂直：默认向上，上方不足时翻至下方 */
    const next = computeAnchoredPopoverPosition(
      rect,
      menuWidth,
      menuHeight,
      viewportWidth,
      viewportHeight,
      gap,
      viewportEdge,
    );
    setPos((prev) => (prev && prev.top === next.top && prev.left === next.left ? prev : next));
  }, []);

  const pickerText = PICKER_TEXT[language] ?? PICKER_TEXT.zh;
  // 按服务商分节：分组键是服务商 id，同名服务商不会被并成一组（规则与用例在 chatModelGroups.ts）；
  // 平铺视图里每组先渲染一行服务商小节标题，再把该组模型平铺其下，顺序与两级视图一致。
  const modelGroups = useMemo(
    () =>
      groupChatModelsByProvider(models, (key) => providerKeyLabel(key, language), pickerText.projectGroup),
    [models, language, pickerText.projectGroup],
  );
  // 搜索词按模型名过滤（大小写不敏感）：无命中的分组整组隐藏，清空恢复全量（规则与用例在 chatModelGroups.ts）。
  const visibleGroups = useMemo(() => filterChatModelGroups(modelGroups, modelQuery), [modelGroups, modelQuery]);
  const searching = modelQuery.trim().length > 0;
  const visibleCount = useMemo(
    () => visibleGroups.reduce((sum, group) => sum + group.models.length, 0),
    [visibleGroups],
  );
  const restrictedNames = (policy?.restrictedModels ?? []).map((item) => item.name).filter(Boolean);
  const policyRestricted =
    policy?.mode === 'custom' && restrictedNames.length > 0
      ? pickerText.policyRestricted(restrictedNames.join('、'), restrictedNames.length)
      : '';

  const selectedModel = models.find((m) => m.id === selectedModelId) ?? null;
  const activeLevel = thinkingOptions.includes(thinkingLevel) ? thinkingLevel : thinkingOptions[0];
  const levelLabel = (level: string | undefined) =>
    level ? labels.levelLabels[level] || level : '';

  const subviewAria = view === 'model' ? labels.selectModel : labels.selectReasoningLevel;

  const close = (restoreFocus: boolean) => {
    setOpen(false);
    setView('main');
    setModelQuery('');
    setPos(null);
    if (restoreFocus) triggerRef.current?.focus();
  };

  /* 面板打开时 Esc 优先收起面板并回焦触发器，不再继续冒泡关闭外层 */
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      event.stopPropagation();
      event.stopImmediatePropagation();
      close(true);
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => window.removeEventListener('keydown', onKeyDown, true);
  }, [open]);

  /* 点击面板与触发器之外的位置时收起 */
  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target instanceof Node ? event.target : null;
      if (!target) return;
      if (panelRef.current?.contains(target) || triggerRef.current?.contains(target)) return;
      close(false);
    };
    document.addEventListener('pointerdown', onPointerDown, true);
    return () => document.removeEventListener('pointerdown', onPointerDown, true);
  }, [open]);

  const toggle = () => {
    if (open) {
      close(false);
      return;
    }
    setView('main');
    setModelQuery('');
    setPos(null);
    setOpen(true);
  };

  /* 打开 / 切视图后先在本帧测量定位（绘制前完成，避免首帧跳动），
     再在下一次绘制前复测一次，修正字体、滚动条等引起的首帧高度偏差 */
  useLayoutEffect(() => {
    if (!open) return;
    reposition();
    const raf = window.requestAnimationFrame(() => reposition());
    return () => window.cancelAnimationFrame(raf);
  }, [open, view, reposition]);

  /* 视口缩放、页面滚动、触发器尺寸变化（抽屉拖动改宽、composer 换行）时跟随重算 */
  useEffect(() => {
    if (!open) return;
    const onReflow = () => reposition();
    window.addEventListener('resize', onReflow);
    window.addEventListener('scroll', onReflow, true);
    return () => {
      window.removeEventListener('resize', onReflow);
      window.removeEventListener('scroll', onReflow, true);
    };
  }, [open, reposition]);

  /* 观察触发器与弹层自身尺寸：尺寸一变立刻重定位，避免位置停在旧坐标 */
  useEffect(() => {
    if (!open) return;
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(() => reposition());
    if (triggerRef.current) observer.observe(triggerRef.current);
    if (panelRef.current) observer.observe(panelRef.current);
    return () => observer.disconnect();
  }, [open, view, reposition]);

  return (
    <div className="qc-config" style={maxWidth ? { maxWidth } : undefined}>
      <Button
        ref={triggerRef}
        className="qc-config-trigger"
        htmlType="button"
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-label={labels.trigger}
        title={labels.trigger}
        disabled={disabled || models.length === 0}
        onClick={toggle}
      >
        <span className="qc-config-model">{selectedModel?.name || labels.noModel}</span>
        <span className="qc-config-level">{levelLabel(activeLevel)}</span>
        <span className="qc-config-caret" aria-hidden="true">
          <ChatChevronIcon />
        </span>
      </Button>

      {open
        ? createPortal(
            <div
              ref={panelRef}
              className="qc-config-menu"
              role="dialog"
              aria-label={labels.trigger}
              style={{
                position: 'fixed',
                left: pos ? pos.left : 0,
                top: pos ? pos.top : 0,
                zIndex: 'var(--z-inline-overlay)',
                visibility: pos ? 'visible' : 'hidden',
                ...(panelMaxWidth ? { maxWidth: panelMaxWidth } : null),
              }}
            >
              {view === 'main' ? (
                <>
                  {/* 菜单行必须是真按钮：div+onClick 让键盘用户进不了模型 / 推理等级子视图 */}
                  <Button
                    className="qc-config-menu-row"
                    onClick={() => setView('model')}
                  >
                    <span className="qc-config-menu-label">{labels.model}</span>
                    <span className="qc-config-menu-value">
                      {selectedModel?.name || labels.noModel}
                    </span>
                    <ChatChevronIcon />
                  </Button>
                  <Button
                    className="qc-config-menu-row"
                    htmlType="button"
                    onClick={() => setView('reasoning')}
                  >
                    <span className="qc-config-menu-label">{labels.reasoningLevel}</span>
                    <span className="qc-config-menu-value">{levelLabel(activeLevel)}</span>
                    <ChatChevronIcon />
                  </Button>
                </>
              ) : (
                <>
                  {view === 'model' ? (
                    <div className="qc-config-search">
                      {/* 搜索框固定在列表上方、不随列表滚动；输入即按模型名过滤，清空恢复全量。 */}
                      <AppSearch
                        block
                        type="search"
                        value={modelQuery}
                        placeholder={pickerText.searchModels}
                        aria-label={pickerText.searchModels}
                        onChange={(event) => setModelQuery(event.target.value)}
                      />
                    </div>
                  ) : null}
                  <div className="qc-config-menu-list" role="group" aria-label={subviewAria}>
                    {view === 'model'
                      ? visibleGroups.map((group) => (
                          <Fragment key={group.key}>
                            {/* 服务商只是小节标题行：不可点、不进子级，把模型按服务商分开。 */}
                            <div className="qc-config-group-label" title={group.label}>
                              {group.label}
                            </div>
                            {group.models.map((model) => {
                              const selected = model.id === selectedModelId;
                              const subtitle = chatModelSubtitle(model);
                              return (
                                <Button
                                  className={`qc-config-option${selected ? ' is-selected' : ''}`}
                                  htmlType="button"
                                  key={model.id}
                                  aria-current={selected ? 'true' : undefined}
                                  onClick={() => {
                                    onModelChange(model.id);
                                    close(true);
                                  }}
                                >
                                  <span className="qc-config-option-copy">
                                    <span className="qc-config-option-label">{model.name}</span>
                                    {subtitle ? (
                                      <span className="qc-config-option-sub" title={subtitle}>
                                        {subtitle}
                                      </span>
                                    ) : null}
                                  </span>
                                  {model.scope === 'project' ? (
                                    <Tag color="default" className="qc-config-scope-tag">
                                      {language === 'en' ? 'Project' : '项目私有'}
                                    </Tag>
                                  ) : null}
                                  {selected ? (
                                    <span className="qc-config-check" aria-hidden="true">
                                      <AppCheckMark />
                                    </span>
                                  ) : null}
                                </Button>
                              );
                            })}
                          </Fragment>
                        ))
                      : null}
                    {view === 'model' && searching && visibleCount === 0 ? (
                      <EmptyData variant="plain" title={pickerText.noModels} description="" />
                    ) : null}
                    {view === 'reasoning'
                      ? thinkingOptions.map((level) => {
                        const selected = level === activeLevel;
                        return (
                          <Button
                            className={`qc-config-option${selected ? ' is-selected' : ''}`}
                            htmlType="button"
                            key={level}
                            aria-current={selected ? 'true' : undefined}
                            onClick={() => {
                              onThinkingLevelChange(level);
                              close(true);
                            }}
                          >
                            <span className="qc-config-option-label">{levelLabel(level)}</span>
                            {selected ? (
                              <span className="qc-config-check" aria-hidden="true">
                                <AppCheckMark />
                              </span>
                            ) : null}
                          </Button>
                        );
                      })
                      : null}
                    {view === 'model' && policyRestricted ? (
                      <div className="qc-config-policy-note" role="note">
                        <span>{policyRestricted}</span>
                        {onOpenPolicy ? (
                          <button
                            className="qc-config-policy-link"
                            type="button"
                            onClick={() => {
                              close(false);
                              onOpenPolicy();
                            }}
                          >
                            {pickerText.policyOpen}
                          </button>
                        ) : null}
                      </div>
                    ) : null}
                  </div>
                </>
              )}
            </div>,
            document.body,
          )
        : null}
    </div>
  );
}
