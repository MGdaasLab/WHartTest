/**
 * 左侧文档 / 模块树计数移除（WHTEST-1731）：
 - 树行不再渲染任何计数（全部需求 / 文档行需求数与模块行功能点数徽标均已移除，
   数据字段 requirementCount 不动——文档管理表格的「模块数 / 需求数」列不受影响）；
 - 模块行的「已删除」徽标保持不变。
 */
import { render, screen } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { describe, expect, it, vi } from 'vitest';
import { getCopy } from '../../../i18n';
import { ReqTree } from './requirements/ReqTree';
import type { RequirementDocument } from '../../../types';

const copy = getCopy('zh');

const DOCS = [
  {
    id: 'd1',
    name: 'PRD',
    docType: 'PRD',
    currentVersion: 'V2',
    reviewStatus: 'unreviewed',
    requirementCount: 5,
    modules: [
      { id: 'm1', name: '登录鉴权', requirementCount: 3, deleted: false },
      { id: 'm2', name: '短信找回', requirementCount: 2, deleted: true, deletedAtDocVersionId: 'v2' },
    ],
  },
] as unknown as RequirementDocument[];

function renderTree() {
  return render(
    <AntdApp>
      <ReqTree
        docs={DOCS}
        filterDocId=""
        filterModuleId=""
        expanded={new Set(['d1'])}
        reviewRunningIds={new Set()}
        splitRuns={new Map()}
        copy={copy}
        onSelectAll={() => {}}
        onSelectDoc={() => {}}
        onSelectModule={() => {}}
        onToggleExpand={() => {}}
        onViewDoc={() => {}}
        onReviewDoc={() => {}}
        onSplitDoc={() => {}}
        onSplitModule={() => {}}
        onEditModule={() => {}}
        onDeleteModule={() => {}}
        onOpenSplitChat={() => {}}
      />
    </AntdApp>,
  );
}


describe('ReqTree 计数移除（WHTEST-1731）', () => {
  it('树不再渲染任何计数：全部需求与文档行的需求数展示也已移除', () => {
    renderTree();
    // 修复前全部需求 / 文档行渲染 .req-tree-count（7 / 5）；现在整树不应再出现计数
    expect(document.querySelectorAll('.req-tree-count')).toHaveLength(0);
    // 整树不含任何数字文本
    const nav = document.querySelector('[role="navigation"]');
    expect(nav).toBeTruthy();
    expect(nav?.textContent ?? '').not.toMatch(/\d/);
    // 文档行与模块行本身不受影响
    expect(screen.getByTitle('登录鉴权')).toBeTruthy();
    expect(screen.getByTitle('短信找回 · 已删除')).toBeTruthy();
  });

  it('树节点不渲染数字（回归：计数徽标移除后不得回退）', () => {
    renderTree();
    const labels = document.querySelectorAll('.req-tree-label');
    expect(labels.length).toBeGreaterThan(0);
    for (const el of Array.from(labels)) {
      expect(el.textContent ?? '').not.toMatch(/\d/);
    }
    expect(document.querySelectorAll('.req-tree-count')).toHaveLength(0);
  });
});
