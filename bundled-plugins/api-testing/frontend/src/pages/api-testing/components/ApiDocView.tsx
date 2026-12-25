/**
 * 接口文档视图（调试台顶层的「文档」模式）：把接口定义渲染成人读的文档——
 * 标题区（方法 + 路径 + 名称 + 编号）、摘要 / 说明，以及路径参数 / Query 参数 / 请求头 /
 * 请求体四个分区，有则显示、无则隐藏，参数表格化（名称 / 类型 / 必填 / 示例 / 说明）。
 * 请求体字段行引用数据模型时，类型列显示模型名、行下缩进展开模型的字段表（随取随新——
 * 模型改名 / 改字段，文档视图下一帧就是新的）。只读：编辑在「文档」分段里的表单里做，
 * 两边共享同一份 docsDraft。
 */
import React from 'react';
import { AppIcon } from '../../../components/icon/AppIcon';
import { AppTable, numberSorter, textSorter } from '../../../components/table';
import { EmptyData } from '../../../components/empty';
import { MethodBadge } from '../../../components/badges';
import { useHost } from '../../../hooks/useHost';
import { getCopy } from '../../../i18n';
import { asText } from './request-editor/rules';
import { expandDocFieldRows } from './apiModelRefs';
import type { ApiModelRow } from './apiModelRefs';
import type { ApiDoc, ApiDocBodyField, ApiDocParam, ApiDocParamLocation } from './request-editor/types';

export interface ApiDocContext {
  method?: unknown;
  path?: unknown;
  name?: unknown;
  code?: unknown;
}

function DocTable({
  headLabel,
  rows,
  showExample,
}: {
  headLabel: string;
  rows: Array<Record<string, unknown>>;
  showExample?: boolean;
}) {
  const host = useHost();
  const t = getCopy(host.lang);
  if (!rows.length) return null;
  const columns = [
    {
      title: headLabel,
      dataIndex: 'name',
      sorter: textSorter<Record<string, unknown>>((row) => row.name),
      render: (v: unknown, row?: Record<string, unknown>) => {
        // 引用展开的派生行按 depth 缩进、带子项指示；普通行原样。
        const depth = Number(row?.depth) || 0;
        return (
          <span
            className="at-mono"
            style={depth ? { paddingLeft: depth * 16 } : undefined}
            title={asText(v)}
          >
            {row?.refChild ? '↳ ' : ''}
            {asText(v)}
          </span>
        );
      },
    },
    {
      title: t.colType,
      dataIndex: 'type',
      sorter: textSorter<Record<string, unknown>>((row) =>
        row.refName ? asText(row.refName) : asText(row.type),
      ),
      // 引用行显示模型名（type 文本只在引用失效时兜底显示）。
      render: (v: unknown, row?: Record<string, unknown>) =>
        row?.refName ? (
          <span className="at-mono at-doc-refname" title={asText(row.refName)}>
            {asText(row.refName)}
          </span>
        ) : (
          asText(v)
        ),
    },
    {
      title: t.colRequired,
      dataIndex: 'required',
      width: 72,
      sorter: numberSorter<Record<string, unknown>>((row) => (row.required ? 1 : 0)),
      render: (v: unknown) => (v ? t.colRequired : ''),
    },
    ...(showExample
      ? [
          {
            title: t.colExample,
            dataIndex: 'example',
            sorter: textSorter<Record<string, unknown>>((row) => asText(row.example)),
            render: (v: unknown) => <span className="at-mono">{asText(v)}</span>,
          },
        ]
      : []),
    {
      title: t.colDescription,
      dataIndex: 'description',
      sorter: textSorter<Record<string, unknown>>((row) => asText(row.description)),
      render: (v: unknown) => <span title={asText(v)}>{asText(v)}</span>,
    },
  ];
  return (
    <div className="at-table-wrap--inner">
      <AppTable<Record<string, unknown>>
        rowKey={(row, index) => `${asText(row.name)}:${index}`}
        columns={columns}
        dataSource={rows}
        pagination={false}
        scroll={{ x: 'max-content' }}
      />
    </div>
  );
}

export function ApiDocView({
  doc,
  context,
  modelMap,
}: {
  doc: ApiDoc | null;
  context?: ApiDocContext | null;
  modelMap?: Record<string, ApiModelRow> | null;
}) {
  const host = useHost();
  const t = getCopy(host.lang);
  const params = ((doc && Array.isArray(doc.params) ? doc.params : []) as ApiDocParam[]).filter(
    (p) => p && asText(p.name).trim(),
  );
  const fields = ((doc && Array.isArray(doc.bodyFields) ? doc.bodyFields : []) as ApiDocBodyField[]).filter((f) =>
    asText(f && f.name).trim(),
  );
  const summary = asText(doc?.summary).trim();
  const description = asText(doc?.description).trim();
  const contentType = asText(doc?.contentType).trim();
  const example = asText(doc?.bodyExample).trim();
  const method = asText(context?.method);
  const path = asText(context?.path);
  const name = asText(context?.name);
  const code = asText(context?.code);

  const groups: Array<[ApiDocParamLocation, ApiDocParam[]]> = [
    ['path', params.filter((p) => (p.in || 'query') === 'path')],
    ['query', params.filter((p) => (p.in || 'query') === 'query')],
    ['header', params.filter((p) => (p.in || 'query') === 'header')],
  ];
  const sectionLabels: Record<ApiDocParamLocation, string> = {
    path: t.pathParams,
    query: t.docSectionQuery,
    header: t.docSectionHeaders,
  };
  const bodyVisible = Boolean(contentType || fields.length || example);
  const nothing = !summary && !description && !groups.some(([, rows]) => rows.length) && !bodyVisible && !name;

  return (
    <div className="at-apidoc" data-surface="doc">
      <div className="at-apidoc-head">
        {method || path ? (
          <div className="at-apidoc-line">
            {method ? <MethodBadge method={method} /> : null}
            <span className="at-mono at-ellipsis at-apidoc-path" title={path}>
              {path || '—'}
            </span>
            {code ? <span className="at-code">{code}</span> : null}
          </div>
        ) : null}
        {name ? <div className="at-apidoc-name">{name}</div> : null}
        {summary ? <div className="at-apidoc-summary">{summary}</div> : null}
        {description ? <div className="at-apidoc-desc">{description}</div> : null}
      </div>
      {nothing ? (
        <EmptyData variant="plain" module="default" title={t.docEmpty} />
      ) : (
        <>
          {groups.map(
            ([loc, rows]) =>
              rows.length ? (
                <section className="at-pane-section" key={loc}>
                  <div className="at-section-title">{sectionLabels[loc]}</div>
                  <DocTable headLabel={t.colName} rows={rows as unknown as Array<Record<string, unknown>>} showExample />
                </section>
              ) : null,
          )}
          {bodyVisible ? (
            <section className="at-pane-section">
              <div className="at-section-title">{t.docBodySection}</div>
              {contentType ? <div className="at-docview-ct at-mono">{contentType}</div> : null}
              {/* 字段表按引用展开（模型字段缩进跟随）；模型缺失的行保内联类型文本兜底。 */}
              <DocTable
                headLabel={t.colField}
                rows={expandDocFieldRows(fields, modelMap) as unknown as Array<Record<string, unknown>>}
              />
              {example ? <pre className="at-docview-pre">{example}</pre> : null}
            </section>
          ) : null}
        </>
      )}
    </div>
  );
}
