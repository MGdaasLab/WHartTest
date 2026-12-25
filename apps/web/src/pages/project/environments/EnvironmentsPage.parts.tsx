import type { HTMLAttributes } from 'react';
import type {
  Environment,
  EnvironmentEntry,
  EnvironmentFunction,
  EnvironmentGlobal,
  EnvironmentTestAccount,
} from '../shared/types';
import type { EnvironmentsCopy } from './EnvironmentsPage.copy';
import { outboundWarningLine } from './EnvironmentsPage.copy';
import { Button, Card, Input, Tag, Tooltip, type TableProps } from 'antd';
import { AppTable as Table, numberSorter, textSorter } from "../../../components/table";
import { AppIcon } from '../../../components/icon';
import { EmptyData } from '../../../components/empty';
import { CircleHelp, Plus, Trash2 } from 'lucide-react';


let rowSequence = 0;
const nextRowId = () => {
  rowSequence += 1;
  return rowSequence;
};

export interface KvRow {
  id: number;
  key: string;
  value: string;
}

export function entriesToRows(entries: readonly EnvironmentEntry[]): KvRow[] {
  return entries.map((entry) => ({ id: nextRowId(), key: entry.key, value: entry.value }));
}

export function rowsToEntries(rows: readonly KvRow[]): EnvironmentEntry[] {
  return rows
    .map((row) => ({ key: row.key.trim(), value: row.value }))
    .filter((row) => row.key.length > 0);
}

export interface FunctionRow extends EnvironmentFunction {
  id: number;
}

export function functionsToRows(functions: readonly EnvironmentFunction[]): FunctionRow[] {
  return functions.map((item) => ({ id: nextRowId(), ...item }));
}

export function rowsToFunctions(rows: readonly FunctionRow[]): EnvironmentFunction[] {
  return rows
    .map((row) => ({ name: row.name.trim(), description: row.description.trim(), code: row.code }))
    .filter((row) => row.name.length > 0);
}

export interface AccountRow {
  id: number;
  account: string;
  password: string;
  role: string;
}

export function accountsToRows(accounts: readonly EnvironmentTestAccount[]): AccountRow[] {
  return accounts.map((item) => ({ id: nextRowId(), ...item }));
}

export function rowsToAccounts(rows: readonly AccountRow[]): EnvironmentTestAccount[] {
  return rows
    .map((row) => ({ account: row.account.trim(), password: row.password, role: row.role.trim() }))
    .filter((row) => row.account.length > 0);
}

export function AccountsEditor({
  rows,
  onChange,
  copy,
}: {
  rows: AccountRow[];
  onChange: (rows: AccountRow[]) => void;
  copy: EnvironmentsCopy;
}) {
  const update = (id: number, patch: Partial<AccountRow>) =>
    onChange(rows.map((row) => (row.id === id ? { ...row, ...patch } : row)));
  const remove = (id: number) => onChange(rows.filter((row) => row.id !== id));
  return (
    <div className="envs-kv">
      <div className="envs-kv-head envs-accounts-head" aria-hidden="true">
        <span>{copy.form.account}</span>
        <span>{copy.form.password}</span>
        <span>{copy.form.role}</span>
        <span />
      </div>
      {rows.map((row) => (
        <div className="envs-kv-row envs-accounts-row" key={row.id}>
          <Input
            value={row.account}
            className="pc-mono"
            autoComplete="off"
            spellCheck={false}
            aria-label={copy.form.account}
            onChange={(event) => update(row.id, { account: event.target.value })}
          />
          <Input
            value={row.password}
            className="pc-mono"
            autoComplete="off"
            spellCheck={false}
            aria-label={copy.form.password}
            onChange={(event) => update(row.id, { password: event.target.value })}
          />
          <Input
            value={row.role}
            autoComplete="off"
            aria-label={copy.form.role}
            onChange={(event) => update(row.id, { role: event.target.value })}
          />
          <Button
            htmlType="button"
            type="text"
            danger
            size="small"
            className="envs-row-remove"
            icon={<Trash2 size={14} />}
            aria-label={`${copy.remove}: ${row.account || copy.form.account}`}
            onClick={() => remove(row.id)}
          />
        </div>
      ))}
      <Button
        htmlType="button"
        type="dashed"
        block
        className="envs-row-add"
        icon={<Plus size={14} />}
        onClick={() => onChange([...rows, { id: nextRowId(), account: '', password: '', role: '' }])}
      >
        {copy.form.addAccount}
      </Button>
    </div>
  );
}

export function KvEditor({
  rows,
  onChange,
  copy,
  addLabel,
  keyLabel,
  valueLabel,
  keyPlaceholder,
  valuePlaceholder,
}: {
  rows: KvRow[];
  onChange: (rows: KvRow[]) => void;
  copy: EnvironmentsCopy;
  addLabel: string;
  keyLabel: string;
  valueLabel: string;
  keyPlaceholder?: string;
  valuePlaceholder?: string;
}) {
  const update = (id: number, patch: Partial<KvRow>) =>
    onChange(rows.map((row) => (row.id === id ? { ...row, ...patch } : row)));
  const remove = (id: number) => onChange(rows.filter((row) => row.id !== id));
  return (
    <div className="envs-kv">
      <div className="envs-kv-head" aria-hidden="true">
        <span>{keyLabel}</span>
        <span>{valueLabel}</span>
        <span />
      </div>
      {rows.map((row) => (
        <div className="envs-kv-row" key={row.id}>
          <Input
            value={row.key}
            placeholder={keyPlaceholder}
            autoComplete="off"
            aria-label={keyLabel}
            onChange={(event) => update(row.id, { key: event.target.value })}
          />
          <Input
            value={row.value}
            placeholder={valuePlaceholder}
            autoComplete="off"
            aria-label={valueLabel}
            onChange={(event) => update(row.id, { value: event.target.value })}
          />
          <Button
            htmlType="button"
            type="text"
            danger
            size="small"
            className="envs-row-remove"
            icon={<Trash2 size={14} />}
            aria-label={`${copy.remove}: ${row.key || keyLabel}`}
            onClick={() => remove(row.id)}
          />
        </div>
      ))}
      <Button
        htmlType="button"
        type="dashed"
        block
        className="envs-row-add"
        icon={<Plus size={14} />}
        onClick={() => onChange([...rows, { id: nextRowId(), key: '', value: '' }])}
      >
        {addLabel}
      </Button>
    </div>
  );
}

export function FunctionsEditor({
  rows,
  onChange,
  copy,
}: {
  rows: FunctionRow[];
  onChange: (rows: FunctionRow[]) => void;
  copy: EnvironmentsCopy;
}) {
  const update = (id: number, patch: Partial<FunctionRow>) =>
    onChange(rows.map((row) => (row.id === id ? { ...row, ...patch } : row)));
  const remove = (id: number) => onChange(rows.filter((row) => row.id !== id));
  return (
    <div className="envs-functions">
      {rows.map((row) => (
        <div className="envs-function" key={row.id}>
          <div className="envs-function-head">
            <Input
              value={row.name}
              placeholder={copy.form.functionName}
              autoComplete="off"
              aria-label={copy.form.functionName}
              onChange={(event) => update(row.id, { name: event.target.value })}
            />
            <Input
              value={row.description}
              placeholder={copy.form.functionDescription}
              autoComplete="off"
              aria-label={copy.form.functionDescription}
              onChange={(event) => update(row.id, { description: event.target.value })}
            />
            <Button
              htmlType="button"
              type="text"
              danger
              size="small"
              className="envs-row-remove"
              icon={<Trash2 size={14} />}
              aria-label={`${copy.remove}: ${row.name || copy.form.functionName}`}
              onClick={() => remove(row.id)}
            />
          </div>
          <Input.TextArea
            className="envs-code"
            rows={5}
            value={row.code}
            placeholder={copy.form.functionCode}
            aria-label={copy.form.functionCode}
            onChange={(event) => update(row.id, { code: event.target.value })}
          />
        </div>
      ))}
      <Button
        htmlType="button"
        type="dashed"
        block
        className="envs-row-add"
        icon={<Plus size={14} />}
        onClick={() =>
          onChange([...rows, { id: nextRowId(), name: '', description: '', code: '' }])
        }
      >
        {copy.form.addFunction}
      </Button>
    </div>
  );
}

function DatabaseCell({ item, copy }: { item: Environment; copy: EnvironmentsCopy }) {
  if (!item.database) return <span>{copy.databaseNone}</span>;
  return (
    <span className="envs-db-cell">
      <span>{copy.databaseCount(item.database.type, item.database.host)}</span>
      <span className="envs-muted">{item.database.database}</span>
    </span>
  );
}

export function EnvironmentsTable({
  items,
  copy,
  canManage,
  onEdit,
  onRemove,
  onSetDefault,
}: {
  items: Environment[];
  copy: EnvironmentsCopy;
  canManage: boolean;
  onEdit: (item: Environment) => void;
  onRemove: (item: Environment) => void;
  onSetDefault: (item: Environment) => void;
}) {
  const columns: TableProps<Environment>['columns'] = [
    {
      title: copy.columns.name,
      key: 'name',
      className: 'envs-col-name',
      sorter: textSorter<Environment>((item) => item.name),
      render: (_, item) => (
        <span className="envs-name">
          <span className="envs-name-text" title={item.name}>
            {item.name}
          </span>
          {item.isDefault ? <Tag color="success" className="status status--success">{copy.defaultBadge}</Tag> : null}
        </span>
      ),
    },
    {
      title: copy.columns.baseUrl,
      key: 'baseUrl',
      className: 'envs-col-url',
      sorter: textSorter<Environment>((item) => item.baseUrl),
      render: (_, item) => (
        <div className="envs-url-cell">
          <span className="pc-mono envs-url" title={item.baseUrl}>
            {item.baseUrl}
          </span>
          {item.outboundWarnings?.length ? (
            <Tooltip
              trigger={['hover', 'focus']}
              title={
                <div className="envs-url-warn-tooltip">
                  {item.outboundWarnings.map((warning) => (
                    <div key={warning.code}>{outboundWarningLine(copy, warning)}</div>
                  ))}
                </div>
              }
            >
              <span
                className="envs-url-warn"
                role="status"
                tabIndex={0}
                aria-label={item.outboundWarnings
                  .map((warning) => outboundWarningLine(copy, warning))
                  .join(' ')}
              >
                <AppIcon icon={CircleHelp} size={12} />
              </span>
            </Tooltip>
          ) : null}
        </div>
      ),
    },
    {
      title: copy.columns.variables,
      key: 'variables',
      sorter: numberSorter<Environment>((item) => item.variables.length),
      render: (_, item) => item.variables.length,
    },
    {
      title: copy.columns.headers,
      key: 'headers',
      sorter: numberSorter<Environment>((item) => item.headers.length),
      render: (_, item) => item.headers.length,
    },
    {
      title: copy.columns.functions,
      key: 'functions',
      sorter: numberSorter<Environment>((item) => item.functions.length),
      render: (_, item) => item.functions.length,
    },
    {
      title: copy.columns.testAccounts,
      key: 'testAccounts',
      sorter: numberSorter<Environment>((item) => item.testAccounts.length),
      render: (_, item) => item.testAccounts.length,
    },
    {
      title: copy.columns.database,
      key: 'database',
      sorter: textSorter<Environment>((item) =>
        item.database ? `${item.database.type} ${item.database.host} ${item.database.database}` : '',
      ),
      render: (_, item) => <DatabaseCell item={item} copy={copy} />,
    },
    ...(canManage
      ? [
          {
            title: copy.columns.actions,
            key: 'actions',
            align: 'center' as const,
            className: 'envs-col-actions',
            render: (_: unknown, item: Environment) => {
              if (item.isDefault) {
                return (
                  <div className="envs-actions">
                    {/* <span className="envs-muted">{copy.alreadyDefault}</span> */}
                    <Button htmlType="button" onClick={() => onEdit(item)} variant="text" color="primary">
                      {copy.edit}
                    </Button>
                    <Button htmlType="button" className="envs-danger" onClick={() => onRemove(item)} variant="text" color="danger">
                      {copy.remove}
                    </Button>
                  </div>
                );
              }
              // AntDesign.md §4.1：3 个及以下动作直接平铺，只有超过 3 个才收进更多菜单。
              return (
                <div className="envs-actions">
                  <Button
                    htmlType="button"
                    onClick={() => onSetDefault(item)}
                    variant="text"
                    color="default"
                  >
                    {copy.setDefault}
                  </Button>
                  <Button
                    htmlType="button"
                    onClick={() => onEdit(item)}
                    variant="text"
                    color="default"
                  >
                    {copy.edit}
                  </Button>
                  <Button
                    htmlType="button"
                    onClick={() => onRemove(item)}
                    variant="text"
                    color="danger"
                  >
                    {copy.remove}
                  </Button>
                </div>
              );
            },
          },
        ]
      : []),
  ];

  return (
    <div className="table-wrap">
      <Table<Environment>
        className="table table--density envs-table"
        rowKey="id"
        columns={columns}
        dataSource={items}
        pagination={false}
        tableLayout="fixed"
        scroll={{ x: 960, y: '100%' }}
        onRow={(item) =>
          ({
            'data-environment-id': item.id,
            'data-default': item.isDefault ? 'true' : 'false',
          } as HTMLAttributes<HTMLElement>)
        }
      />
    </div>
  );
}
export function GlobalCard({
  global,
  copy,
  canManage,
  onEdit,
}: {
  global: EnvironmentGlobal;
  copy: EnvironmentsCopy;
  canManage: boolean;
  onEdit: () => void;
}) {
  return (
    <Card className="panel envs-global" aria-label={copy.globalTitle}>
      <div className="envs-global-head">
        <div>
          <h2 className="envs-global-title">{copy.globalTitle}</h2>
          <p className="envs-global-hint">{copy.globalHint}</p>
        </div>
        {canManage ? (
          <Button htmlType="button" onClick={onEdit}>
            {copy.editGlobal}
          </Button>
        ) : null}
      </div>
      <div className="envs-global-stats">
        <span>
          {copy.globalVariables} · {global.variables.length}
        </span>
        <span>
          {copy.globalHeaders} · {global.headers.length}
        </span>
      </div>
    </Card>
  );
}

export function EnvironmentsSkeleton() {
  return (
    <div className="envs-skeleton" aria-hidden="true">
      {Array.from({ length: 5 }, (_, index) => (
        <div className="envs-skeleton-row" key={index} />
      ))}
    </div>
  );
}

export function EnvironmentsError({
  message,
  retryLabel,
  onRetry,
}: {
  message: string;
  retryLabel: string;
  onRetry: () => void;
}) {
  return (
    <section className="panel envs-panel" role="alert">
      <div className="callout callout--danger">{message}</div>
      <Button htmlType="button" className="btn btn-sm" onClick={onRetry} size="small">
        {retryLabel}
      </Button>
    </section>
  );
}

export function EnvironmentsEmpty({
  copy,
  canManage,
  onCreate,
}: {
  copy: EnvironmentsCopy;
  canManage: boolean;
  onCreate: () => void;
}) {
  return (
    <section className="panel envs-panel">
      <EmptyData variant="plain" title={copy.emptyTitle} description={copy.emptyHint}>
        {canManage ? (
          <Button htmlType="button" className="btn btn-primary" onClick={onCreate} type="primary">
            <Plus size={15} /> {copy.create}
          </Button>
        ) : null}
      </EmptyData>
    </section>
  );
}
