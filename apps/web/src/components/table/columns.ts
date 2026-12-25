import type { TableProps } from 'antd';

export type AppTableColumns<RecordType> = NonNullable<TableProps<RecordType>['columns']>;
type AppTableColumn<RecordType> = AppTableColumns<RecordType>[number];

export const TABLE_AUTO_ELLIPSIS_CLASS = 'app-table-auto-ellipsis';
export const TABLE_AUTO_ELLIPSIS_MAX_WIDTH = 450;

/** 操作列通常承载按钮 / 下拉，不能按长文本列做 nowrap + ellipsis。 */
const ACTION_COLUMN_PATTERN = /(^|[-_])(actions?|operations?|ops)([-_]|$)/i;

function hasExplicitWidth<RecordType>(column: AppTableColumn<RecordType>): boolean {
  return column.width !== undefined && column.width !== null && column.width !== '';
}

function isActionColumn<RecordType>(column: AppTableColumn<RecordType>): boolean {
  const identifiers: unknown[] = [
    column.key,
    'dataIndex' in column ? column.dataIndex : undefined,
    typeof column.className === 'string' ? column.className : undefined,
  ];
  return identifiers.some(
    (identifier) => typeof identifier === 'string' && ACTION_COLUMN_PATTERN.test(identifier),
  );
}

function appendClassName(className: string | string[] | undefined): string {
  if (!className) {
    return TABLE_AUTO_ELLIPSIS_CLASS;
  }
  const classes = Array.isArray(className) ? className : className.split(/\s+/);
  return classes.includes(TABLE_AUTO_ELLIPSIS_CLASS) ? classes.join(' ') : [...classes, TABLE_AUTO_ELLIPSIS_CLASS].join(' ');
}

function normalizeColumn<RecordType>(column: AppTableColumn<RecordType>): AppTableColumn<RecordType> {
  let next = column;
  let useEllipsis = false;
  if (!hasExplicitWidth(next) && !isActionColumn(next)) {
    if (next.ellipsis === undefined) {
      next = { ...next, ellipsis: { showTitle: true } };
      useEllipsis = true;
    } else {
      useEllipsis = Boolean(next.ellipsis);
    }

    if (useEllipsis) {
      next = { ...next, className: appendClassName(next.className as string | string[] | undefined) };
    }
  }

  if ('children' in next && Array.isArray(next.children) && next.children.length > 0) {
    return {
      ...next,
      children: withAutoColumnEllipsis(next.children as AppTableColumns<RecordType>),
    };
  }

  return next;
}

/** 未显式设置列宽的内容列统一封顶 450px，超宽时交给 antd ellipsis。 */
export function withAutoColumnEllipsis<RecordType>(
  columns?: AppTableColumns<RecordType>,
): AppTableColumns<RecordType> | undefined {
  return columns?.map((column) => normalizeColumn<RecordType>(column));
}
