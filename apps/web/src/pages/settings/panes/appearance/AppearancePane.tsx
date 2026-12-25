import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Slot, useAuth, useTheme, useToasts, type Language } from '../../../../host';
import { DEFAULT_DATE_FORMAT, themeToRestore } from '../../../../host/appearancePrefs.model';
import { EmptyData } from '../../../../components/empty';
import {
  appearanceErrorMessage,
  dateFormatOptions,
  densityOptions,
  formatDateTime,
  languageOptions,
  loadAppearance,
  resetAppearance,
  resolveTheme,
  saveAppearance,
  themeOptions,
  type AppearancePrefs,
  type DensityChoice,
  type LanguageChoice,
  type ThemeChoice,
} from './Appearance.support';
import { AppearancePreview } from './Appearance.preview';
import { AppearanceSkeleton } from './Appearance.states';
import './Appearance.css';
import { Button, Segmented, Select } from 'antd';
import { RotateCcw, Save } from 'lucide-react';

export interface AppearancePaneProps {
  /**
   * 账号设置弹窗底部的动作位：分区的「恢复默认 / 保存配置」渲染到这里
   * （分区只是弹窗右侧的设置列表，自己不带标题栏与卡片）。
   */
  actionsHost?: HTMLElement | null;
}

interface PaneCopy {
  reset: string;
  save: string;
  saving: string;
  retry: string;
  themeTitle: string;
  themeAria: string;
  languageTitle: string;
  languageAria: string;
  dateTitle: string;
  dateAria: string;
  densityTitle: string;
  densityAria: string;
  previewTitle: string;
  loadFailedTitle: string;
  saved: string;
  saveFailed: (detail: string) => string;
  resetSaved: string;
  resetFailed: (detail: string) => string;
}

/** 分区文案；Record<Language, PaneCopy> 保证中英键完全对称。 */
const COPY: Record<Language, PaneCopy> = {
  zh: {
    reset: '恢复默认',
    save: '保存配置',
    saving: '保存中…',
    retry: '重试',
    themeTitle: '主题',
    themeAria: '主题',
    languageTitle: '界面语言',
    languageAria: '界面语言',
    dateTitle: '日期与时间格式',
    dateAria: '日期与时间格式',
    densityTitle: '界面密度',
    densityAria: '界面密度',
    previewTitle: '实时预览',
    loadFailedTitle: '外观设置加载失败',
    saved: '外观与语言设置已保存',
    saveFailed: (detail) => `保存失败：${detail}`,
    resetSaved: '已恢复默认外观与语言',
    resetFailed: (detail) => `恢复默认失败：${detail}`,
  },
  en: {
    reset: 'Reset to defaults',
    save: 'Save settings',
    saving: 'Saving…',
    retry: 'Retry',
    themeTitle: 'Theme',
    themeAria: 'Theme',
    languageTitle: 'Interface language',
    languageAria: 'Interface language',
    dateTitle: 'Date & time format',
    dateAria: 'Date & time format',
    densityTitle: 'Density',
    densityAria: 'Density',
    previewTitle: 'Live preview',
    loadFailedTitle: 'Could not load appearance settings',
    saved: 'Appearance settings saved',
    saveFailed: (detail) => `Save failed: ${detail}`,
    resetSaved: 'Appearance reset to defaults',
    resetFailed: (detail) => `Reset failed: ${detail}`,
  },
};

/**
 * 外观与语言（账号设置弹窗 → 外观与语言分区，契约 settings.appearance@1）。
 *
 * 右侧是一行一项的设置列表（主题 / 界面语言 / 日期与时间格式 / 界面密度 + 整宽的实时预览），
 * 「恢复默认 / 保存配置」在弹窗底部。四项都是当前登录账号的个人偏好：登录即可改，不需要任何权限点，
 * 保存只写回自己（`PUT /api/v1/me/ui-prefs/appearance`）。改动只进本地草稿并即时预览（主题直接作用到整页），
 * 「保存配置」才落库；没保存就离开分区时，预览的主题按已保存的那一份还原。
 */
export function AppearancePane({ actionsHost }: AppearancePaneProps = {}) {
  const { language, choice, setTheme, applyAppearancePrefs } = useTheme();
  const { user } = useAuth();
  const copy = COPY[language];
  const { push: toast } = useToasts();

  // ThemeProvider 的 setTheme / applyAppearancePrefs 每次渲染都会换引用，用 ref 固定，避免 load 反复触发。
  const setThemeRef = useRef(setTheme);
  useEffect(() => {
    setThemeRef.current = setTheme;
  }, [setTheme]);
  const applyRef = useRef(applyAppearancePrefs);
  useEffect(() => {
    applyRef.current = applyAppearancePrefs;
  }, [applyAppearancePrefs]);

  // 错误兜底文案按当前语言生成；用 ref 固定，避免语言变化重跑 load 冲掉未保存草稿。
  const languageRef = useRef(language);
  useEffect(() => {
    languageRef.current = language;
  }, [language]);

  /* 账号一变整个壳层会重挂，分区随之卸载：这时不能把上一个账号的主题写到新账号的预览上，
     所以记下挂载时的账号，卸载时账号已经不是它就不还原。 */
  const mountedOwnerRef = useRef(user?.id ?? '');
  const ownerRef = useRef(user?.id ?? '');
  ownerRef.current = user?.id ?? '';

  const applyTheme = useCallback((theme: ThemeChoice) => {
    setThemeRef.current(resolveTheme(theme));
  }, []);

  const [snapshot, setSnapshot] = useState<AppearancePrefs | null>(null);
  const [draft, setDraft] = useState<AppearancePrefs | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [resetting, setResetting] = useState(false);

  /* 已保存的主题：分区卸载时若还留着没保存的主题预览，按它还原（取哪一边见 themeToRestore）。
     不能在分区里另写一个初值——那不是账号的真实主题，弹窗一关闭就把整页误置回浅色（WHTEST-2573）。 */
  const savedThemeRef = useRef<ThemeChoice>(choice);
  savedThemeRef.current = themeToRestore(snapshot?.theme, choice);

  useEffect(
    () => () => {
      if (ownerRef.current !== mountedOwnerRef.current) return;
      setThemeRef.current(resolveTheme(savedThemeRef.current));
    },
    [],
  );

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const next = await loadAppearance();
      setSnapshot(next);
      setDraft(next);
      applyTheme(next.theme);
    } catch (err) {
      setLoadError(appearanceErrorMessage(err, languageRef.current));
    } finally {
      setLoading(false);
    }
  }, [applyTheme]);

  useEffect(() => {
    void load();
  }, [load]);

  /** 「跟随系统」时监听系统主题变化，并同步给宿主的 ThemeProvider。 */
  useEffect(() => {
    if (draft?.theme !== 'system') return;
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const media = window.matchMedia('(prefers-color-scheme: dark)');
    const onChange = () => setThemeRef.current(media.matches ? 'dark' : 'light');
    media.addEventListener('change', onChange);
    return () => media.removeEventListener('change', onChange);
  }, [draft?.theme]);

  const patchDraft = (patch: Partial<AppearancePrefs>) => {
    setDraft((prev) => (prev ? { ...prev, ...patch } : prev));
  };

  const chooseTheme = (theme: ThemeChoice) => {
    patchDraft({ theme });
    applyTheme(theme);
  };

  const dirty = useMemo(() => {
    if (!snapshot || !draft) return false;
    return (
      draft.theme !== snapshot.theme ||
      draft.density !== snapshot.density ||
      draft.language !== snapshot.language ||
      draft.dateFormat !== snapshot.dateFormat
    );
  }, [draft, snapshot]);

  const dateOptions = useMemo(() => {
    const value = draft?.dateFormat ?? DEFAULT_DATE_FORMAT;
    const options = dateFormatOptions(language);
    if (options.some((option) => option.value === value)) return options;
    return [...options, { value, label: formatDateTime(value) }];
  }, [draft?.dateFormat, language]);

  const save = async () => {
    if (!draft || !snapshot || saving) return;
    setSaving(true);
    try {
      const saved = await saveAppearance(draft);
      setSnapshot(saved);
      setDraft(saved);
      applyTheme(saved.theme);
      applyRef.current(saved);
      toast(copy.saved, 'success');
    } catch (err) {
      toast(copy.saveFailed(appearanceErrorMessage(err, language)), 'danger');
    } finally {
      setSaving(false);
    }
  };

  /* 恢复默认只把当前账号的主题 / 语言 / 密度 / 日期格式写回默认值，不涉及任何平台配置，随手就能再改回来，所以不再二次确认。 */
  const doReset = async () => {
    if (resetting) return;
    setResetting(true);
    try {
      const reset = await resetAppearance();
      setSnapshot(reset);
      setDraft(reset);
      applyTheme(reset.theme);
      applyRef.current(reset);
      toast(copy.resetSaved, 'success');
    } catch (err) {
      toast(copy.resetFailed(appearanceErrorMessage(err, language)), 'danger');
    } finally {
      setResetting(false);
    }
  };

  const busy = saving || resetting;

  return (
    <div className="appr" data-page="settings-appearance">
      {actionsHost
        ? createPortal(
            <div className="appr-actions">
              <Button
                htmlType="button"
                disabled={busy || loading || !snapshot}
                onClick={() => void doReset()}
              >
                <RotateCcw size={15} /> {copy.reset}
              </Button>
              <Button
                htmlType="button"
                disabled={busy || !dirty}
                onClick={() => void save()}
                type="primary"
              >
                <Save size={15} /> {saving ? copy.saving : copy.save}
              </Button>
            </div>,
            actionsHost,
          )
        : null}

      {loading ? (
        <AppearanceSkeleton />
      ) : loadError || !draft ? (
        <div className="appr-fallback">
          <EmptyData
            variant="plain"
            title={copy.loadFailedTitle}
            description={loadError ?? undefined}
          >
            <Button htmlType="button" onClick={() => void load()}>
              <RotateCcw size={15} /> {copy.retry}
            </Button>
          </EmptyData>
        </div>
      ) : (
        <div className="ps-rows">
          <div className="ps-row">
            <span className="ps-row-label">{copy.themeTitle}</span>
            <div className="ps-row-control">
              <Segmented<ThemeChoice>
                aria-label={copy.themeAria}
                value={draft.theme}
                disabled={busy}
                options={themeOptions(language)}
                onChange={(value) => chooseTheme(value)}
              />
            </div>
          </div>

          <div className="ps-row">
            <span className="ps-row-label">{copy.languageTitle}</span>
            <div className="ps-row-control">
              <Segmented<LanguageChoice>
                aria-label={copy.languageAria}
                value={draft.language}
                disabled={busy}
                options={languageOptions(language)}
                onChange={(value) => patchDraft({ language: value })}
              />
            </div>
          </div>

          <div className="ps-row">
            <span className="ps-row-label">{copy.dateTitle}</span>
            <div className="ps-row-control">
              <div className="appr-select">
                <Select
                  className="select"
                  aria-label={copy.dateAria}
                  value={draft.dateFormat}
                  disabled={busy}
                  onChange={(value) => patchDraft({ dateFormat: value })}
                >
                  {dateOptions.map((option) => (
                    <Select.Option key={option.value} value={option.value}>
                      {option.label}
                    </Select.Option>
                  ))}
                </Select>
              </div>
            </div>
          </div>

          <div className="ps-row">
            <span className="ps-row-label">{copy.densityTitle}</span>
            <div className="ps-row-control">
              <Segmented<DensityChoice>
                aria-label={copy.densityAria}
                value={draft.density}
                disabled={busy}
                options={densityOptions(language)}
                onChange={(value) => patchDraft({ density: value })}
              />
            </div>
          </div>

          {/* 实时预览是整宽的一块：标签占第一行，预览画布另起一行 */}
          <div className="ps-row">
            <span className="ps-row-label">{copy.previewTitle}</span>
            <div className="ps-row-body">
              <AppearancePreview
                theme={draft.theme}
                density={draft.density}
                language={draft.language}
                dateFormat={draft.dateFormat}
              />
            </div>
          </div>
        </div>
      )}

      <Slot id="settings.section" contextData={{ scope: 'appearance' }} />
    </div>
  );
}
