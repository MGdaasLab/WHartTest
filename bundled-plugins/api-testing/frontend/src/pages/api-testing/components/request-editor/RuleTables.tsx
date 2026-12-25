/**
 * Row editors of the unified post-operation list (断言 / 变量提取). Source drives the
 * operator list and the disabled state of property / value; rows are controlled by the
 * parent. Hooks render through RequestEditor's own hook-row renderer.
 */
import React from 'react';
import { Checkbox, Input, Select } from 'antd';
import { ASSERT_SOURCES, EXTRACT_SOURCES, OPERATORS } from '../../../../constants';
import { useHost } from '../../../../hooks/useHost';
import { getCopy } from '../../../../i18n';
import type { Assertion, VariableExtract } from '../../../../types';
import { ruleNeedsProperty, ruleNeedsValue, rulePropertyPlaceholder } from './rules';

/** 一条「断言」后置操作的行内编辑器（含启停开关；删除由外层的操作行统一处理）。 */
export function AssertionRowEditor({
  row,
  onChange,
  disabled = false,
  showToggle = true,
  toggleLabel = '',
}: {
  row: Assertion;
  onChange: (next: Partial<Assertion>) => void;
  disabled?: boolean;
  showToggle?: boolean;
  toggleLabel?: string;
}) {
  const host = useHost();
  const t = getCopy(host.lang);
  const operators = OPERATORS[row.source] || [];
  const operator = operators.includes(row.operator) ? row.operator : (operators[0] ?? row.operator);
  const sourceOptions = ASSERT_SOURCES.map((s) => ({ value: s, label: t.sourceLabels[s] || s }));
  return (
    <>
      {showToggle ? (
        <Checkbox
          className="at-hook-toggle"
          name="enabled"
          data-f="enabled"
          checked={row.enabled !== false}
          aria-label={toggleLabel || t.toggleEnabledTitle}
          title={toggleLabel || t.toggleEnabledTitle}
          disabled={disabled}
          onChange={(e) => onChange({ enabled: e.target.checked })}
        />
      ) : null}
      <Select
        value={row.source}
        options={sourceOptions}
        aria-label={t.colSource}
        disabled={disabled}
        onChange={(source) => {
          const ops = OPERATORS[source] || [];
          onChange({ source, operator: ops.includes(row.operator) ? row.operator : (ops[0] ?? row.operator) });
        }}
      />
      <Input
        className="at-mono"
        name="property"
        data-f="property"
        value={row.property}
        placeholder={rulePropertyPlaceholder(row.source)}
        aria-label={t.colProperty}
        spellCheck={false}
        autoComplete="off"
        disabled={disabled || !ruleNeedsProperty(row.source)}
        onChange={(e) => onChange({ property: e.target.value })}
      />
      <Select
        value={operator}
        options={operators.map((op) => ({
          value: op,
          label: (t.operatorLabels as Record<string, string>)[op] || op,
        }))}
        aria-label={t.colOperator}
        disabled={disabled}
        onChange={(op) => onChange({ operator: op })}
      />
      <Input
        className="at-mono"
        name="value"
        data-f="value"
        value={row.value}
        aria-label={t.colValue}
        spellCheck={false}
        autoComplete="off"
        disabled={disabled || !ruleNeedsValue(operator)}
        onChange={(e) => onChange({ value: e.target.value })}
      />
    </>
  );
}

/** 一条「变量提取」后置操作的行内编辑器（含启停开关；删除由外层的操作行统一处理）。 */
export function ExtractRowEditor({
  row,
  onChange,
  disabled = false,
  showToggle = true,
  toggleLabel = '',
}: {
  row: VariableExtract;
  onChange: (next: Partial<VariableExtract>) => void;
  disabled?: boolean;
  showToggle?: boolean;
  toggleLabel?: string;
}) {
  const host = useHost();
  const t = getCopy(host.lang);
  const sourceOptions = EXTRACT_SOURCES.map((s) => ({ value: s, label: t.sourceLabels[s] || s }));
  return (
    <>
      {showToggle ? (
        <Checkbox
          className="at-hook-toggle"
          name="enabled"
          data-f="enabled"
          checked={row.enabled !== false}
          aria-label={toggleLabel || t.toggleEnabledTitle}
          title={toggleLabel || t.toggleEnabledTitle}
          disabled={disabled}
          onChange={(e) => onChange({ enabled: e.target.checked })}
        />
      ) : null}
      <Input
        className="at-mono"
        name="variable"
        data-f="variable"
        value={row.variable}
        placeholder="token"
        aria-label={t.colVariable}
        spellCheck={false}
        autoComplete="off"
        disabled={disabled}
        onChange={(e) => onChange({ variable: e.target.value })}
      />
      <Select
        value={row.source}
        options={sourceOptions}
        aria-label={t.colSource}
        disabled={disabled}
        onChange={(source) => onChange({ source })}
      />
      <Input
        className="at-mono"
        name="property"
        data-f="property"
        value={row.property}
        placeholder={rulePropertyPlaceholder(row.source)}
        aria-label={t.colProperty}
        spellCheck={false}
        autoComplete="off"
        disabled={disabled || !ruleNeedsProperty(row.source)}
        onChange={(e) => onChange({ property: e.target.value })}
      />
    </>
  );
}
