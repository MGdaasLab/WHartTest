/** 插件市场抽屉/弹窗共用的小型展示原语与提交钩子。 */
import React, { useState } from 'react';
import { useTheme } from '../../host/ThemeProvider';
import { describeError } from './PluginMarket.api';
import { Checkbox, Tag } from 'antd';


export function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="pmk-section">
      <h3 className="pmk-section-title">{title}</h3>
      {children}
    </section>
  );
}

export function KV({ rows }: { rows: Array<[string, React.ReactNode]> }) {
  return (
    <dl className="pmk-kv">
      {rows.map(([label, value]) => (
        <React.Fragment key={label}>
          <dt>{label}</dt>
          <dd>{value}</dd>
        </React.Fragment>
      ))}
    </dl>
  );
}

export function TagList({ values, empty }: { values: string[]; empty: string }) {
  if (values.length === 0) return <div className="pmk-muted">{empty}</div>;
  return (
    <div className="pmk-tag-list">
      {values.map((value) => (
        <Tag color="default" className="pmk-code-tag" key={value}>
          {value}
        </Tag>
      ))}
    </div>
  );
}

export function Note({ tone = 'info', children }: { tone?: 'info' | 'warning' | 'danger'; children: React.ReactNode }) {
  return <div className={`pmk-note pmk-note--${tone}`}>{children}</div>;
}
/** 弹窗提交：统一管理 busy / 双语错误文案，成功后关闭弹窗。 */
export function useDialogSubmit(onConfirm: () => Promise<void>, onClose: () => void) {
  const { language } = useTheme();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await onConfirm();
      onClose();
    } catch (err) {
      setError(describeError(err, language));
    } finally {
      setBusy(false);
    }
  };

  return { busy, error, submit };
}

/** 二次确认勾选项（危险操作必须显式确认）。 */
export function Agreement({
  checked,
  onChange,
  children,
  disabled,
  dataOnboarding,
}: {
  checked: boolean;
  onChange: (next: boolean) => void;
  children: React.ReactNode;
  disabled?: boolean;
  dataOnboarding?: string;
}) {
  return (
    <label className="checkbox pmk-agree" data-onboarding={dataOnboarding}>
      <Checkbox  checked={checked} disabled={disabled} onChange={(event) => onChange(event.target.checked)} />
      <span>{children}</span>
    </label>
  );
}
