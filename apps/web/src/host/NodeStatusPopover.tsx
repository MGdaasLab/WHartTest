/**
 * 项目层侧栏底部「节点」入口的在线状态浮层：仅在有在线节点时替代直接跳转。
 * 自定义固定定位浮层：触发图标在侧栏左下角，antd Popover 无论 top / right 方位都会
 * 在触发器贴住屏幕边缘时被反推到左缘或底缘（用户先后反馈「贴底」「贴左」）——
 * 改为 position: fixed 直接锚定在视口左下、触发图标的右上方：inline-start 清开侧栏宽度，
 * block-end 高于底部图标；block-end 锚定让内容变高时向上生长，任何高度 / 视口尺寸都不会贴边。
 * 面板经 portal 挂到 body：.sider 带 backdrop-filter，会把 fixed 后代变成自己的包含块。
 * 点击浮层与触发器之外的区域关闭 + Esc 关闭（antd Popover 原自带，改自定义后自行实现，
 * 与对话节点选择器同一 capture 监听写法）。
 * 面板列出当前用户可见节点（名称 + 在线/离线状态），头部是在线数量摘要，
 * 底部保留「管理节点」入口跳 /app/nodes——完整管理仍在节点管理页。
 */
import { useEffect, useRef } from 'react';
import type { ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { Button, Tag } from 'antd';
import type { NodeStatusSummary } from './nodeStatus.model';
import './NodeStatusPopover.css';

export interface NodeStatusPanelCopy {
  /** 在线数量摘要：summary(online, total)。 */
  summary: (online: number, total: number) => string;
  online: string;
  offline: string;
  manage: string;
}

interface NodeStatusPopoverProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  summary: NodeStatusSummary;
  copy: NodeStatusPanelCopy;
  /** 浮层内的「管理节点」动作：关闭浮层并跳节点管理页。 */
  onManage: () => void;
  /** 触发器：侧栏底部的节点图标入口（绿点在触发器上，aria-hidden 纯状态指示）。 */
  children: ReactNode;
}

export function NodeStatusPopover({
  open,
  onOpenChange,
  summary,
  copy,
  onManage,
  children,
}: NodeStatusPopoverProps) {
  const triggerRef = useRef<HTMLDivElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return undefined;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      event.stopPropagation();
      onOpenChange(false);
    };
    // 点击浮层与触发器之外的区域关闭：两者内部的指针按下不收起，其余一律关闭。
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target instanceof Node ? event.target : null;
      if (!target) return;
      if (panelRef.current?.contains(target) || triggerRef.current?.contains(target)) return;
      onOpenChange(false);
    };
    window.addEventListener('keydown', onKeyDown, true);
    document.addEventListener('pointerdown', onPointerDown, true);
    return () => {
      window.removeEventListener('keydown', onKeyDown, true);
      document.removeEventListener('pointerdown', onPointerDown, true);
    };
  }, [open, onOpenChange]);

  return (
    <>
      {/* 触发器包一层只为了接点击切换与外点判定；面板经 portal 挂 body 后，React 合成事件仍按
          元素树冒泡到这层，浮层内部点击须排除，不能当作触发器点击切换。 */}
      <div
        className="nodes-status-anchor"
        ref={triggerRef}
        onClick={(event) => {
          if (panelRef.current?.contains(event.target as Node)) return;
          onOpenChange(!open);
        }}
      >
        {children}
      </div>
      {open
        ? createPortal(
            <div className="nodes-status-panel" ref={panelRef}>
              <div className="nodes-status-head">
                {copy.summary(summary.onlineCount, summary.totalCount)}
              </div>
              <ul className="nodes-status-list">
                {summary.items.map((item) => (
                  <li key={item.nodeId} className="nodes-status-item">
                    <span className="nodes-status-item-name" title={item.label}>
                      {item.label}
                    </span>
                    {item.status === 'online' ? (
                      <Tag color="success" className="status status--success">
                        {copy.online}
                      </Tag>
                    ) : (
                      <Tag color="default" className="status status--default">
                        {copy.offline}
                      </Tag>
                    )}
                  </li>
                ))}
              </ul>
              <div className="nodes-status-foot">
                <Button variant="text" color="default" onClick={onManage}>
                  {copy.manage}
                </Button>
              </div>
            </div>,
            document.body,
          )
        : null}
    </>
  );
}