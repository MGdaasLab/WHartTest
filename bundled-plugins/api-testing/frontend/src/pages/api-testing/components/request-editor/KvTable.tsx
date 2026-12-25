/**
 * Key/value table shared by Query / Headers / the form body. Rows are controlled by the
 * parent; a trailing blank row is always present — typing or toggling in it turns it into a
 * real entry; a real entry that stays blank is dropped when the focus leaves it.
 */
import React, { useRef } from 'react';
import { Button, Checkbox, Input } from 'antd';
import { X } from 'lucide-react';
import { useHost } from '../../../../hooks/useHost';
import { getCopy } from '../../../../i18n';
import { uid } from '../../../../utils/format';
import type { KvRow } from '../../../../types';
import { docNoteOf, findDocParam } from './rules';
import type { KvDocNote } from './rules';
import type { ApiDoc } from './types';
import { AppIcon } from '../../../../components/icon/AppIcon';

export type KvDocResolver = (entry: KvRow) => ReturnType<typeof findDocParam>;

export interface KvNoteProps {
  note: KvDocNote | null;
  requiredLabel: string;
}

/**
 * The "说明" cell rendered in the same grid row as name / value: type · required ·
 * description on one line. Always renders the wrapper so the grid column stays aligned
 * even when there is nothing to show.
 */
export function KvNote({ note, requiredLabel }: KvNoteProps) {
  const parts = [
    note && note.type ? <span key="type" className="at-kv-note-type">{note.type}</span> : null,
    note && note.required ? <span key="req" className="at-kv-note-req">{requiredLabel}</span> : null,
    note && note.description ? (
      <span key="desc" className="at-kv-note-desc" title={note.description}>
        {note.description}
      </span>
    ) : null,
  ].filter(Boolean);
  return (
    <div className="at-kv-note">
      {parts.map((part, i) => (
        <React.Fragment key={i}>
          {i > 0 ? (
            <span className="at-kv-note-sep" aria-hidden="true">
              ·
            </span>
          ) : null}
          {part}
        </React.Fragment>
      ))}
    </div>
  );
}

export interface KvTableProps {
  value: KvRow[];
  onChange: (next: KvRow[]) => void;
  enabledToggle?: boolean;
  secretToggle?: boolean;
  head?: [string, string] | [string, string, string] | null;
  keyPlaceholder?: string;
  valuePlaceholder?: string;
  className?: string;
  docFor?: KvDocResolver;
  descLabel?: string;
  disabled?: boolean;
}

export function blankKvRow(id: string, secretToggle: boolean): KvRow {
  const entry: KvRow = { id, key: '', value: '', enabled: true };
  if (secretToggle) {
    entry.secret = false;
    entry.hasValue = false;
  }
  return entry;
}

export function collectKv(rows: KvRow[]): KvRow[] {
  return rows.filter((entry) => entry.key.trim() !== '').map((entry) => ({ ...entry, key: entry.key.trim() }));
}

export function unflaggedBlankKeys(rows: KvRow[]): string[] {
  return rows
    .filter((entry) => entry.hasValue && !entry.secret && !entry.value.trim())
    .map((entry) => entry.key.trim());
}

export function KvTable({
  value,
  onChange,
  enabledToggle = false,
  secretToggle = false,
  head = null,
  keyPlaceholder = '',
  valuePlaceholder = '',
  className = '',
  docFor,
  descLabel = '',
  disabled = false,
}: KvTableProps) {
  const host = useHost();
  const t = getCopy(host.lang);
  const pendingIdRef = useRef(uid('kv'));

  const removeById = (id: string) => onChange(value.filter((entry) => entry.id !== id));

  const updateById = (id: string, patch: Partial<KvRow>) =>
    onChange(value.map((entry) => (entry.id === id ? { ...entry, ...patch } : entry)));

  const materialize = (entry: KvRow) => {
    onChange([...value, entry]);
    pendingIdRef.current = uid('kv');
  };

  const noteOf = (entry: KvRow | null) => {
    if (typeof docFor !== 'function' || !entry) return null;
    return docNoteOf(docFor(entry));
  };

  const hasDocs = typeof docFor === 'function';

  const headRow = head ? (
    <div className="at-kv-head" role="row">
      <span>{head[0]}</span>
      <span>{head[1]}</span>
      {enabledToggle || secretToggle ? <span className="at-kv-head-toggle">{head[2] || ''}</span> : null}
      {hasDocs ? <span>{descLabel}</span> : null}
      <span aria-hidden="true" />
    </div>
  ) : null;

  const renderValueBox = (entry: KvRow | null) => {
    const masked = Boolean(entry && entry.secret);
    const savedSecret = Boolean(entry && entry.hasValue);
    const placeholder = secretToggle && savedSecret ? (entry && entry.secret ? t.secretKept : t.secretRetype) : valuePlaceholder;
    return (
      <Input
        className={masked ? 'at-mono' : undefined}
        type={masked ? 'password' : 'text'}
        name="value"
        data-f="value"
        value={entry ? entry.value : ''}
        placeholder={placeholder}
        aria-label={head ? head[1] : valuePlaceholder}
        spellCheck={false}
        autoComplete="off"
        disabled={disabled}
        onChange={(e) => {
          if (entry) updateById(entry.id, { value: e.target.value });
          else materialize({ ...blankKvRow(pendingIdRef.current, secretToggle), value: e.target.value });
        }}
      />
    );
  };

  const hasToggle = enabledToggle || secretToggle;

  const renderRow = (entry: KvRow, isBlank: boolean) => (
    <div
      key={isBlank ? pendingIdRef.current : entry.id}
      className="at-kv-row"
      role="row"
      data-idx={isBlank ? value.length : undefined}
      onBlur={(e) => {
        if (isBlank) return;
        const related = e.relatedTarget as Node | null;
        if (related && e.currentTarget.contains(related)) return;
        if (entry.key.trim() || entry.value.trim() || entry.hasValue) return;
        removeById(entry.id);
      }}
    >
      <Input
        name="key"
        data-f="key"
        value={entry.key}
        placeholder={keyPlaceholder}
        aria-label={head ? head[0] : keyPlaceholder}
        spellCheck={false}
        autoComplete="off"
        disabled={disabled}
        onChange={(e) => {
          if (!isBlank) updateById(entry.id, { key: e.target.value });
          else materialize({ ...blankKvRow(pendingIdRef.current, secretToggle), key: e.target.value });
        }}
      />
      {renderValueBox(isBlank ? null : entry)}
      {enabledToggle ? (
        <span className="at-kv-check">
          <Checkbox
            name="enabled"
            data-f="enabled"
            checked={entry.enabled !== false}
            aria-label={t.toggleEnabledTitle}
            title={t.toggleEnabledTitle}
            disabled={disabled}
            onChange={(e) => {
              if (!isBlank) updateById(entry.id, { enabled: e.target.checked });
              else materialize({ ...blankKvRow(pendingIdRef.current, secretToggle), enabled: e.target.checked });
            }}
          />
        </span>
      ) : null}
      {secretToggle ? (
        <span className="at-kv-check">
          <Checkbox
            name="secret"
            data-f="secret"
            checked={Boolean(entry.secret)}
            aria-label={t.secretToggleTitle}
            title={t.secretToggleTitle}
            disabled={disabled}
            onChange={(e) => {
              if (!isBlank) updateById(entry.id, { secret: e.target.checked });
              else materialize({ ...blankKvRow(pendingIdRef.current, secretToggle), secret: e.target.checked });
            }}
          />
        </span>
      ) : null}
      {hasDocs ? <KvNote note={isBlank ? null : noteOf(entry)} requiredLabel={t.colRequired} /> : null}
      <Button
        variant="text"
        color="danger"
        className="at-kv-del"
        data-act="del"
        icon={<AppIcon icon={X} size={14} />}
        title={t.actionRemove}
        aria-label={t.actionRemove}
        disabled={disabled}
        onClick={() => {
          if (isBlank) return;
          removeById(entry.id);
        }}
      />
    </div>
  );

  const cls = ['at-kv', hasDocs ? 'at-kv--docs' : '', !hasToggle ? 'at-kv--plain' : '', className]
    .filter(Boolean)
    .join(' ');

  return (
    <div className={cls}>
      {headRow}
      {value.map((entry) => renderRow(entry, false))}
      {renderRow(blankKvRow(pendingIdRef.current, secretToggle), true)}
    </div>
  );
}

export function kvDocResolver(location: 'query' | 'header', docs: ApiDoc | null | undefined): KvDocResolver {
  return (entry) => findDocParam(docs, location, entry);
}
