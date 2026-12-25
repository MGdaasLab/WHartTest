import { forwardRef } from 'react';
import type { ReactNode } from 'react';
import type { Copy } from '../../../../i18n';
import type { DiffLayout, DocDiffData } from './types';

/**
 * 行级差异表（renderDiffHtml 的 React 移植）：左右对比 / 上下对比、只看变更时折叠未变更行。
 * 行上保留 data-diff-row 序号，供章节徽标「定位到该章节变更」按行号滚动 + 闪烁。
 */

interface DiffViewProps {
  diff: DocDiffData;
  layout: DiffLayout;
  changesOnly: boolean;
  copy: Copy;
}

export const DiffView = forwardRef<HTMLDivElement, DiffViewProps>(function DiffView(
  { diff, layout, changesOnly, copy },
  ref,
) {
  const isUnified = layout === 'unified';
  const sourceRows: Array<DocDiffData["unified"][number] | DocDiffData["sideBySide"][number]> =
    isUnified ? diff.unified : diff.sideBySide;
  const colSpan = isUnified ? 3 : 4;

  const parts: ReactNode[] = [];
  let skipped = 0;
  let changedCount = 0;

  sourceRows.forEach((row, rowIdx) => {
    const kind = String(row.kind || '');
    if (changesOnly && kind === "equal") {
      skipped += 1;
      return;
    }
    if (changesOnly && skipped > 0 && changedCount > 0) {
      parts.push(
        <tr key={"gap-" + rowIdx} className="diff-gap-row">
          <td colSpan={colSpan}>{copy.diffOmittedLines(skipped)}</td>
        </tr>,
      );
    }
    skipped = 0;
    if (kind !== "equal") changedCount += 1;
    if (isUnified) {
      const u = row as DocDiffData["unified"][number];
      const cls = kind === "insert" ? "diff-insert" : kind === "delete" ? "diff-delete" : "";
      const sign = kind === 'insert' ? '+' : kind === 'delete' ? '-' : ' ';
      parts.push(
        <tr key={rowIdx} className={cls} data-diff-row={rowIdx}>
          <td className="diff-ln">{String(u.oldLineNo ?? "")}</td>
          <td className="diff-ln">{String(u.newLineNo ?? "")}</td>
          <td>{sign + " " + String(u.text ?? "")}</td>
        </tr>,
      );
    } else {
      const s = row as DocDiffData["sideBySide"][number];
      const lCls = kind === "delete" ? "diff-delete" : kind === "replace" ? "diff-replace-old" : "";
      const rCls = kind === "insert" ? "diff-insert" : kind === "replace" ? "diff-replace-new" : "";
      parts.push(
        <tr key={rowIdx} data-diff-row={rowIdx}>
          <td className="diff-ln">{String(s.leftLineNo ?? "")}</td>
          <td className={lCls}>{String(s.leftText ?? "")}</td>
          <td className="diff-ln">{String(s.rightLineNo ?? "")}</td>
          <td className={rCls}>{String(s.rightText ?? "")}</td>
        </tr>,
      );
    }
  });

  if (changesOnly && changedCount === 0) {
    return (
      <div ref={ref} className="diff-view compare-diff-view" tabIndex={0}>
        <div className="diff-empty-note">{copy.diffNoChanges}</div>
      </div>
    );
  }

  return (
    <div ref={ref} className="diff-view compare-diff-view" tabIndex={0}>
      <table className="diff-table">
        <tbody>{parts}</tbody>
      </table>
    </div>
  );
});
