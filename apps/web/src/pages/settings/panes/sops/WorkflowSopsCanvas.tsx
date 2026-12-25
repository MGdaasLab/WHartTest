import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import type { Language } from '../../../../host';
import type { SopToolAccess, WorkflowSopStep } from './WorkflowSops.api';
import {
  END_NODE_ID,
  MAX_ZOOM,
  MIN_ZOOM,
  START_NODE_ID,
  STEP_NODE_SIZE,
  TERMINAL_NODE_SIZE,
  buildEdgeGeometry,
  clampZoom,
  computeCanvasAutoLayout,
  computeFitViewport,
  type CanvasNodeBox,
  type CanvasPoint,
  type CanvasViewport,
} from './WorkflowSopsCanvas.model';
import { Button, Tag } from 'antd';


export interface WorkflowSopsCanvasProps {
  /** 当前编辑/预览的 SOP 标识（切换 SOP 时自动重新适应画布）。 */
  sopKey: string;
  language: Language;
  steps: WorkflowSopStep[];
  builtin: boolean;
  readOnly: boolean;
  busy: boolean;
  maxSteps: number;
  toolAccessLabels: Record<SopToolAccess, string>;
  selfCheckBadge: string;
  addStepLabel: string;
  movePrevLabel: string;
  moveNextLabel: string;
  editLabel: string;
  viewLabel: string;
  deleteLabel: string;
  deleteBlockedTitle: string;
  stepDisplaySubject: (step: WorkflowSopStep) => string;
  stepDisplayDescription: (step: WorkflowSopStep) => string;
  hasSelfCheck: (step: WorkflowSopStep) => boolean;
  onAddStep: (insertIndex?: number) => void;
  onInspectStep: (index: number) => void;
  onMoveStep: (index: number, delta: -1 | 1) => void;
  onRemoveStep: (index: number) => void;
}

const CANVAS_COPY: Record<
  Language,
  {
    regionAria: string;
    startTitle: string;
    startSub: string;
    endTitle: string;
    endSub: string;
    zoomIn: string;
    zoomOut: string;
    zoomReset: string;
    fitView: string;
    tidyLayout: string;
    insertHere: string;
    stepsBadge: (count: number, max: number) => string;
  }
> = {
  zh: {
    regionAria: '流程 SOP 可视化画布',
    startTitle: '任务输入',
    startSub: 'AI 分析任务匹配参考',
    endTitle: '参考完成',
    endSub: '按任务实际灵活取舍',
    zoomIn: '放大',
    zoomOut: '缩小',
    zoomReset: '重置缩放为 100%',
    fitView: '适应',
    tidyLayout: '整理',
    insertHere: '在此插入步骤',
    stepsBadge: (count, max) => `${count}/${max} 步`,
  },
  en: {
    regionAria: 'Workflow SOP canvas',
    startTitle: 'Task Input',
    startSub: 'AI matches guide on arrival',
    endTitle: 'Guide End',
    endSub: 'Adapt flexibly to the task',
    zoomIn: 'Zoom in',
    zoomOut: 'Zoom out',
    zoomReset: 'Reset zoom to 100%',
    fitView: 'Fit',
    tidyLayout: 'Tidy',
    insertHere: 'Insert step here',
    stepsBadge: (count, max) => `${count}/${max} steps`,
  },
};

type DragState =
  | {
      kind: 'pan';
      pointerId: number;
      startClientX: number;
      startClientY: number;
      originPanX: number;
      originPanY: number;
    }
  | {
      kind: 'node';
      pointerId: number;
      nodeId: string;
      stepIndex: number | null;
      startClientX: number;
      startClientY: number;
      originX: number;
      originY: number;
      moved: boolean;
    };

export function WorkflowSopsCanvas({
  sopKey,
  language,
  steps,
  readOnly,
  busy,
  maxSteps,
  toolAccessLabels,
  selfCheckBadge,
  addStepLabel,
  movePrevLabel,
  moveNextLabel,
  editLabel,
  viewLabel,
  deleteLabel,
  deleteBlockedTitle,
  stepDisplaySubject,
  stepDisplayDescription,
  hasSelfCheck,
  onAddStep,
  onInspectStep,
  onMoveStep,
  onRemoveStep,
}: WorkflowSopsCanvasProps) {
  const copy = CANVAS_COPY[language];
  const arrowId = useId();
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const dragRef = useRef<DragState | null>(null);

  const stepNodeKeys = useMemo(
    () => steps.map((step, idx) => `${step.id}__${idx}`),
    [steps],
  );

  const autoPositions = useMemo(
    () => computeCanvasAutoLayout(stepNodeKeys),
    [stepNodeKeys],
  );

  const [manualOverrides, setManualOverrides] = useState<Record<string, CanvasPoint>>({});
  const [viewport, setViewport] = useState<CanvasViewport>({ panX: 0, panY: 0, zoom: 1 });
  const [selectedStepKey, setSelectedStepKey] = useState<string | null>(null);
  const [panning, setPanning] = useState(false);
  const [draggingNodeId, setDraggingNodeId] = useState<string | null>(null);

  const nodeBoxes = useMemo<Record<string, CanvasNodeBox>>(() => {
    const map: Record<string, CanvasNodeBox> = {};
    const startPt = manualOverrides[START_NODE_ID] ?? autoPositions[START_NODE_ID];
    map[START_NODE_ID] = { id: START_NODE_ID, ...startPt, ...TERMINAL_NODE_SIZE };
    stepNodeKeys.forEach((key) => {
      const pt = manualOverrides[key] ?? autoPositions[key];
      map[key] = { id: key, ...pt, ...STEP_NODE_SIZE };
    });
    const endPt = manualOverrides[END_NODE_ID] ?? autoPositions[END_NODE_ID];
    map[END_NODE_ID] = { id: END_NODE_ID, ...endPt, ...TERMINAL_NODE_SIZE };
    return map;
  }, [autoPositions, manualOverrides, stepNodeKeys]);

  const orderedBoxList = useMemo<CanvasNodeBox[]>(() => {
    const out: CanvasNodeBox[] = [nodeBoxes[START_NODE_ID]];
    stepNodeKeys.forEach((key) => {
      if (nodeBoxes[key]) out.push(nodeBoxes[key]);
    });
    out.push(nodeBoxes[END_NODE_ID]);
    return out;
  }, [nodeBoxes, stepNodeKeys]);

  const edges = useMemo(() => {
    const chain = [START_NODE_ID, ...stepNodeKeys, END_NODE_ID];
    return chain.slice(0, -1).map((fromId, idx) => {
      const toId = chain[idx + 1];
      return buildEdgeGeometry(
        `${fromId}->${toId}`,
        nodeBoxes[fromId],
        nodeBoxes[toId],
        idx,
      );
    });
  }, [nodeBoxes, stepNodeKeys]);

  const fitToBoxes = useCallback((boxes: readonly CanvasNodeBox[]) => {
    const el = viewportRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return;
    setViewport(computeFitViewport(boxes, rect.width, rect.height));
  }, []);

  // 切换 SOP 时清空手动拖拽偏移并居中适配视口。
  useEffect(() => {
    setManualOverrides({});
    setSelectedStepKey(null);
    const freshLayout = computeCanvasAutoLayout(stepNodeKeys);
    const freshBoxes: CanvasNodeBox[] = [
      { id: START_NODE_ID, ...freshLayout[START_NODE_ID], ...TERMINAL_NODE_SIZE },
      ...stepNodeKeys.map((key) => ({ id: key, ...freshLayout[key], ...STEP_NODE_SIZE })),
      { id: END_NODE_ID, ...freshLayout[END_NODE_ID], ...TERMINAL_NODE_SIZE },
    ];
    const raf = window.requestAnimationFrame(() => fitToBoxes(freshBoxes));
    return () => window.cancelAnimationFrame(raf);
    // 仅在切换 sopKey 时自动重置视口，避免增删步骤后跳视角
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sopKey]);

  // 滚轮缩放：以指针为中心缩放，同时阻止外层容器滚动。
  useEffect(() => {
    const el = viewportRef.current;
    if (!el) return undefined;
    const onWheel = (ev: WheelEvent) => {
      ev.preventDefault();
      const rect = el.getBoundingClientRect();
      const cursorX = ev.clientX - rect.left;
      const cursorY = ev.clientY - rect.top;
      const factor = ev.deltaY < 0 ? 1.08 : 0.92;
      setViewport((prev) => {
        const nextZoom = clampZoom(prev.zoom * factor);
        if (nextZoom === prev.zoom) return prev;
        const ratio = nextZoom / prev.zoom;
        return {
          zoom: nextZoom,
          panX: Math.round(cursorX - (cursorX - prev.panX) * ratio),
          panY: Math.round(cursorY - (cursorY - prev.panY) * ratio),
        };
      });
    };
    el.addEventListener('wheel', onWheel, { passive: false });
    return () => el.removeEventListener('wheel', onWheel);
  }, []);

  const zoomAtCenter = (targetZoom: number) => {
    const el = viewportRef.current;
    const nextZoom = clampZoom(targetZoom);
    if (!el) {
      setViewport((prev) => ({ ...prev, zoom: nextZoom }));
      return;
    }
    const rect = el.getBoundingClientRect();
    const cx = rect.width / 2;
    const cy = rect.height / 2;
    setViewport((prev) => {
      if (nextZoom === prev.zoom) return prev;
      const ratio = nextZoom / prev.zoom;
      return {
        zoom: nextZoom,
        panX: Math.round(cx - (cx - prev.panX) * ratio),
        panY: Math.round(cy - (cy - prev.panY) * ratio),
      };
    });
  };

  const handleTidyLayout = () => {
    setManualOverrides({});
    const freshBoxes: CanvasNodeBox[] = [
      { id: START_NODE_ID, ...autoPositions[START_NODE_ID], ...TERMINAL_NODE_SIZE },
      ...stepNodeKeys.map((key) => ({ id: key, ...autoPositions[key], ...STEP_NODE_SIZE })),
      { id: END_NODE_ID, ...autoPositions[END_NODE_ID], ...TERMINAL_NODE_SIZE },
    ];
    fitToBoxes(freshBoxes);
  };

  const handleViewportPointerDown = (ev: React.PointerEvent<HTMLDivElement>) => {
    if (ev.button !== 0) return;
    const target = ev.target as HTMLElement | null;
    if (target?.closest('[data-canvas-interactive]')) return;
    setSelectedStepKey(null);
    dragRef.current = {
      kind: 'pan',
      pointerId: ev.pointerId,
      startClientX: ev.clientX,
      startClientY: ev.clientY,
      originPanX: viewport.panX,
      originPanY: viewport.panY,
    };
    setPanning(true);
    ev.currentTarget.setPointerCapture(ev.pointerId);
  };

  const handleNodePointerDown = (
    ev: React.PointerEvent<HTMLDivElement>,
    nodeId: string,
    stepIndex: number | null,
  ) => {
    if (ev.button !== 0) return;
    const target = ev.target as HTMLElement | null;
    if (target?.closest('button')) return;
    ev.stopPropagation();
    if (stepIndex !== null) {
      setSelectedStepKey(nodeId);
    }
    const box = nodeBoxes[nodeId];
    dragRef.current = {
      kind: 'node',
      pointerId: ev.pointerId,
      nodeId,
      stepIndex,
      startClientX: ev.clientX,
      startClientY: ev.clientY,
      originX: box.x,
      originY: box.y,
      moved: false,
    };
    setDraggingNodeId(nodeId);
    ev.currentTarget.setPointerCapture(ev.pointerId);
  };

  const handlePointerMove = (ev: React.PointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== ev.pointerId) return;
    const dx = ev.clientX - drag.startClientX;
    const dy = ev.clientY - drag.startClientY;
    if (drag.kind === 'pan') {
      setViewport((prev) => ({
        ...prev,
        panX: Math.round(drag.originPanX + dx),
        panY: Math.round(drag.originPanY + dy),
      }));
      return;
    }
    if (!drag.moved && Math.hypot(dx, dy) >= 4) {
      drag.moved = true;
    }
    if (drag.moved) {
      const nextX = Math.round(drag.originX + dx / viewport.zoom);
      const nextY = Math.round(drag.originY + dy / viewport.zoom);
      setManualOverrides((prev) => ({
        ...prev,
        [drag.nodeId]: { x: nextX, y: nextY },
      }));
    }
  };

  const endDrag = (ev: React.PointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== ev.pointerId) return;
    dragRef.current = null;
    setPanning(false);
    setDraggingNodeId(null);
    if (ev.currentTarget.hasPointerCapture(ev.pointerId)) {
      ev.currentTarget.releasePointerCapture(ev.pointerId);
    }
  };

  const canAddMore = !readOnly && !busy && steps.length < maxSteps;
  const gridStep = Math.max(12, Math.round(22 * viewport.zoom));
  const stageStyle = {
    backgroundPosition: `${viewport.panX}px ${viewport.panY}px`,
    backgroundSize: `${gridStep}px ${gridStep}px`,
  } as React.CSSProperties;

  const startBox = nodeBoxes[START_NODE_ID];
  const endBox = nodeBoxes[END_NODE_ID];

  return (
    <div className="sops-canvas-shell" role="region" aria-label={copy.regionAria}>
      <div className="sops-canvas-topbar" data-canvas-interactive>
        <Tag color="default" className="sops-pill-mini sops-pill-mini--muted">{copy.stepsBadge(steps.length, maxSteps)}</Tag>
        {!readOnly ? (
          <Button
            htmlType="button"
            className="btn btn-secondary btn-sm"
            data-onboarding="sops-add-step"
            onClick={() => onAddStep()}
            disabled={!canAddMore}
           size="small">
            + {addStepLabel}
          </Button>
        ) : null}
      </div>

      <div
        ref={viewportRef}
        className={`sops-canvas-viewport${panning ? ' is-panning' : ''}`}
        style={stageStyle}
        onPointerDown={handleViewportPointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
        onDoubleClick={(ev) => {
          if ((ev.target as HTMLElement | null)?.closest('[data-canvas-interactive]')) return;
          fitToBoxes(orderedBoxList);
        }}
      >
        <div
          className="sops-canvas-world"
          style={{
            transform: `translate(${viewport.panX}px, ${viewport.panY}px) scale(${viewport.zoom})`,
          }}
        >
          <svg className="sops-canvas-edges" aria-hidden="true">
            <defs>
              <marker
                id={arrowId}
                viewBox="0 0 10 10"
                refX="8"
                refY="5"
                markerWidth="6"
                markerHeight="6"
                orient="auto-start-reverse"
              >
                <path d="M 0 1.5 L 8 5 L 0 8.5 z" className="sops-canvas-arrow" />
              </marker>
            </defs>
            {edges.map((edge) => (
              <path
                key={edge.id}
                d={edge.path}
                className="sops-canvas-edge-path"
                markerEnd={`url(#${arrowId})`}
              />
            ))}
          </svg>

          {canAddMore
            ? edges.map((edge) =>
                edge.insertIndex !== null ? (
                  <Button
                    key={`add-${edge.id}`}
                    htmlType="button"
                    data-canvas-interactive
                    className="sops-edge-add"
                    style={{ left: edge.midX, top: edge.midY }}
                    title={copy.insertHere}
                    aria-label={copy.insertHere}
                    onClick={() => onAddStep(edge.insertIndex ?? undefined)}
                  >
                    {/* <AppIcon icon={Plus} size={14} /> */}
                    +
                  </Button>
                ) : null,
              )
            : null}

          {/* 起始节点：任务输入 */}
          <div
            data-canvas-interactive
            className={`sops-node sops-node--terminal sops-node--start${
              draggingNodeId === START_NODE_ID ? ' is-dragging' : ''
            }`}
            style={{
              left: startBox.x,
              top: startBox.y,
              width: startBox.width,
              height: startBox.height,
            }}
            onPointerDown={(ev) => handleNodePointerDown(ev, START_NODE_ID, null)}
            onPointerMove={handlePointerMove}
            onPointerUp={endDrag}
            onPointerCancel={endDrag}
          >
            <div className="sops-terminal-head">
              <span className="dot dot--success" aria-hidden="true" />
              <span className="sops-terminal-title">{copy.startTitle}</span>
            </div>
            <div className="sops-terminal-sub">{copy.startSub}</div>
            <span className="sops-port sops-port--out" aria-hidden="true" />
          </div>

          {/* 参考步骤节点 */}
          {steps.map((step, idx) => {
            const key = stepNodeKeys[idx];
            const box = nodeBoxes[key];
            const selected = selectedStepKey === key;
            const dragging = draggingNodeId === key;
            const selfChecked = hasSelfCheck(step);
            return (
              <div
                key={key}
                data-canvas-interactive
                className={`sops-node sops-node--step${selected ? ' is-selected' : ''}${
                  dragging ? ' is-dragging' : ''
                }`}
                style={{
                  left: box.x,
                  top: box.y,
                  width: box.width,
                  minHeight: box.height,
                }}
                onPointerDown={(ev) => handleNodePointerDown(ev, key, idx)}
                onPointerMove={handlePointerMove}
                onPointerUp={endDrag}
                onPointerCancel={endDrag}
                onDoubleClick={(ev) => {
                  if ((ev.target as HTMLElement | null)?.closest('button')) return;
                  onInspectStep(idx);
                }}
              >
                <span className="sops-port sops-port--in" aria-hidden="true" />
                <div className="sops-node-head">
                  <span className="sop-step-index" aria-hidden="true">
                    {idx + 1}
                  </span>
                  <Button
                    htmlType="button"
                    className="sops-node-title-btn"
                    title={stepDisplaySubject(step)}
                    onClick={() => onInspectStep(idx)}
                  >
                    {stepDisplaySubject(step)}
                  </Button>
                  <div className="sops-node-actions">
                    {!readOnly ? (
                      <>
                        <Button
                          htmlType="button"
                          className="btn btn-ghost btn-sm sops-node-icon-btn"
                          onClick={() => onMoveStep(idx, -1)}
                          disabled={idx === 0 || busy}
                          title={movePrevLabel}
                          aria-label={movePrevLabel}
                         type="text" size="small">
                          ←
                        </Button>
                        <Button
                          htmlType="button"
                          className="btn btn-ghost btn-sm sops-node-icon-btn"
                          onClick={() => onMoveStep(idx, 1)}
                          disabled={idx === steps.length - 1 || busy}
                          title={moveNextLabel}
                          aria-label={moveNextLabel}
                         type="text" size="small">
                          →
                        </Button>
                      </>
                    ) : null}
                    <Button
                      htmlType="button"
                      className="btn btn-ghost btn-sm sops-node-text-btn"
                      onClick={() => onInspectStep(idx)}
                     type="text" size="small">
                      {readOnly ? viewLabel : editLabel}
                    </Button>
                    {!readOnly ? (
                      <Button
                        htmlType="button"
                        className="btn btn-ghost btn-sm sops-node-icon-btn sops-node-del-btn"
                        onClick={() => onRemoveStep(idx)}
                        disabled={steps.length <= 1 || busy}
                        title={steps.length <= 1 ? deleteBlockedTitle : deleteLabel}
                        aria-label={deleteLabel}
                       type="text" size="small">
                        ×
                      </Button>
                    ) : null}
                  </div>
                </div>

                <p className="sops-node-desc" title={stepDisplayDescription(step) || undefined}>
                  {stepDisplayDescription(step) || '—'}
                </p>

                <div className="sops-node-foot">
                  <Tag color="default" className="sops-pill-mini sops-pill-mini--muted">{toolAccessLabels[step.toolAccess]}</Tag>
                  {selfChecked ? (
                    <Tag color="success" className="sops-pill-mini sops-pill-mini--ok">{selfCheckBadge}</Tag>
                  ) : null}
                </div>
                <span className="sops-port sops-port--out" aria-hidden="true" />
              </div>
            );
          })}

          {/* 结束节点：参考完成 */}
          <div
            data-canvas-interactive
            className={`sops-node sops-node--terminal sops-node--end${
              draggingNodeId === END_NODE_ID ? ' is-dragging' : ''
            }`}
            style={{
              left: endBox.x,
              top: endBox.y,
              width: endBox.width,
              height: endBox.height,
            }}
            onPointerDown={(ev) => handleNodePointerDown(ev, END_NODE_ID, null)}
            onPointerMove={handlePointerMove}
            onPointerUp={endDrag}
            onPointerCancel={endDrag}
          >
            <span className="sops-port sops-port--in" aria-hidden="true" />
            <div className="sops-terminal-head">
              <span className="dot" aria-hidden="true" />
              <span className="sops-terminal-title">{copy.endTitle}</span>
            </div>
            <div className="sops-terminal-sub">{copy.endSub}</div>
          </div>
        </div>
      </div>

      {/* 左下角画布视口控制条 */}
      <div className="sops-canvas-controls" data-canvas-interactive>
        <Button
          htmlType="button"
          className="btn btn-ghost btn-sm sops-canvas-ctrl-btn"
          onClick={() => zoomAtCenter(viewport.zoom - 0.12)}
          disabled={viewport.zoom <= MIN_ZOOM}
          title={copy.zoomOut}
          aria-label={copy.zoomOut}
         type="text" size="small">
          −
        </Button>
        <Button
          htmlType="button"
          className="btn btn-ghost btn-sm sops-canvas-zoom-label"
          onClick={() => zoomAtCenter(1)}
          title={copy.zoomReset}
         type="text" size="small">
          {Math.round(viewport.zoom * 100)}%
        </Button>
        <Button
          htmlType="button"
          className="btn btn-ghost btn-sm sops-canvas-ctrl-btn"
          onClick={() => zoomAtCenter(viewport.zoom + 0.12)}
          disabled={viewport.zoom >= MAX_ZOOM}
          title={copy.zoomIn}
          aria-label={copy.zoomIn}
         type="text" size="small">
          +
        </Button>
        <span className="sops-canvas-sep" aria-hidden="true" />
        <Button
          htmlType="button"
          className="btn btn-ghost btn-sm"
          onClick={() => fitToBoxes(orderedBoxList)}
         type="text" size="small">
          {copy.fitView}
        </Button>
        <Button
          htmlType="button"
          className="btn btn-ghost btn-sm"
          onClick={handleTidyLayout}
         type="text" size="small">
          {copy.tidyLayout}
        </Button>
      </div>
    </div>
  );
}
