/**
 * 对话输入栏 · 执行节点选择器：与插件开发开关 / 系统提示词触发器视觉统一，
 * 复用 ChatConfigPopover 同款向上展开 portal 卡片与暗/浅主题 Token，替代原生 <select>。
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { computeAnchoredPopoverPosition } from './chatContextRing';
import type { ExecutionNode } from '../nodes/Nodes.types';
import './ChatConfigPopover.css';
import './ChatNodePicker.css';
import { Button } from 'antd';
import { AppCheckMark } from '../../components';
// 与平台层左侧菜单「执行节点」（host/NavIcon.tsx nodes 键）同款 Tabler filled 图标，保持入口一致
import { IconDeviceDesktopFilled } from '@tabler/icons-react';


interface NodeOptionItem {
  value: string;
  label: string;
  meta?: string;
  status: 'none' | 'online' | 'offline';
}

export interface ChatNodePickerProps {
  onlineNodes: ExecutionNode[];
  selectedNodeId: string;
  onChange: (nodeId: string) => void;
  disabled?: boolean;
  ariaLabel: string;
  noneLabel: string;
  /** 离线节点展示：优先名称（WHTEST-1052），无名称时回落 id。 */
  offlineLabel: (id: string, name: string | null) => string;
  menuTitle: string;
  /** nodeId → 名称（含离线节点），供离线时显示名称而非 id。 */
  nodeNames?: ReadonlyMap<string, string>;
}

export function ChatNodePicker({
  onlineNodes,
  selectedNodeId,
  onChange,
  disabled = false,
  ariaLabel,
  noneLabel,
  offlineLabel,
  menuTitle,
  nodeNames,
}: ChatNodePickerProps) {
  const [open, setOpen] = useState(false);
  const [pos, setPos] = useState<{ top: number; left: number } | null>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  const selectedOnline = onlineNodes.find((n) => n.nodeId === selectedNodeId) ?? null;
  const hasOnlineNode = onlineNodes.length > 0;

  const options = useMemo<NodeOptionItem[]>(() => {
    const list: NodeOptionItem[] = [{ value: '', label: noneLabel, status: 'none' }];
    if (selectedNodeId && !selectedOnline) {
      list.push({
        value: selectedNodeId,
        label: offlineLabel(selectedNodeId, nodeNames?.get(selectedNodeId) ?? null),
        status: 'offline',
      });
    }
    for (const node of onlineNodes) {
      list.push({
        value: node.nodeId,
        label: node.name,
        meta: node.osName === 'nt' ? 'Windows' : 'Linux',
        status: 'online',
      });
    }
    return list;
  }, [onlineNodes, selectedNodeId, selectedOnline, noneLabel, offlineLabel, nodeNames]);

  const activeItem =
    options.find((item) => item.value === selectedNodeId) ?? options[0];

  const close = useCallback((restoreFocus: boolean) => {
    setOpen(false);
    setPos(null);
    if (restoreFocus) triggerRef.current?.focus();
  }, []);

  const reposition = useCallback(() => {
    const trigger = triggerRef.current;
    const menu = menuRef.current;
    if (!trigger || !menu) return;
    const rect = trigger.getBoundingClientRect();
    const gap = 8;
    const viewportEdge = 16;
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const mw = menu.offsetWidth || Math.min(260, vw - viewportEdge * 2);
    const mh = menu.offsetHeight;
    const next = computeAnchoredPopoverPosition(rect, mw, mh, vw, vh, gap, viewportEdge);
    setPos((prev) => (prev && prev.top === next.top && prev.left === next.left ? prev : next));
  }, []);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        close(true);
        return;
      }
      if (!menuRef.current) return;
      const items = Array.from(menuRef.current.querySelectorAll<HTMLButtonElement>('[role="option"]'));
      if (items.length === 0) return;
      const idx = items.indexOf(document.activeElement as HTMLButtonElement);
      if (event.key === 'ArrowDown') {
        event.preventDefault();
        items[(idx + 1 + items.length) % items.length]?.focus();
      } else if (event.key === 'ArrowUp') {
        event.preventDefault();
        items[(idx - 1 + items.length) % items.length]?.focus();
      } else if (event.key === 'Home') {
        event.preventDefault();
        items[0]?.focus();
      } else if (event.key === 'End') {
        event.preventDefault();
        items[items.length - 1]?.focus();
      }
    };
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target instanceof Node ? event.target : null;
      if (!target) return;
      if (menuRef.current?.contains(target) || triggerRef.current?.contains(target)) return;
      close(false);
    };
    window.addEventListener('keydown', onKeyDown, true);
    document.addEventListener('pointerdown', onPointerDown, true);
    return () => {
      window.removeEventListener('keydown', onKeyDown, true);
      document.removeEventListener('pointerdown', onPointerDown, true);
    };
  }, [open, close]);

  useLayoutEffect(() => {
    if (!open) return;
    reposition();
    const raf = window.requestAnimationFrame(() => {
      reposition();
      const selected = menuRef.current?.querySelector<HTMLButtonElement>('[aria-selected="true"]');
      selected?.focus();
    });
    return () => window.cancelAnimationFrame(raf);
  }, [open, reposition]);

  useEffect(() => {
    if (!open) return;
    const onReflow = () => reposition();
    window.addEventListener('resize', onReflow);
    window.addEventListener('scroll', onReflow, true);
    return () => {
      window.removeEventListener('resize', onReflow);
      window.removeEventListener('scroll', onReflow, true);
    };
  }, [open, reposition]);

  const toggle = () => {
    if (disabled) return;
    if (open) {
      close(false);
    } else {
      setPos(null);
      setOpen(true);
    }
  };

  const selectOption = (value: string) => {
    onChange(value);
    close(true);
  };

  const triggerAccessibleName = selectedNodeId ? `${ariaLabel}：${activeItem.label}` : ariaLabel;

  return (
    <div className="chat-node-picker">
      {/* 纯图标触发器：与添加 / 语音同款 28px 方形图标按钮；存在在线节点时右上角显示小绿点，
          节点名与详细状态在菜单里呈现 */}
      <Button
        ref={triggerRef}
        htmlType="button"
        className="chat-toolbar-btn chat-toolbar-btn--icon chat-node-trigger"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-label={triggerAccessibleName}
        title={triggerAccessibleName}
        disabled={disabled}
        onClick={toggle}
      >
        <span className="chat-tool-icon" aria-hidden="true">
          <IconDeviceDesktopFilled size={16} />
        </span>
        {hasOnlineNode ? (
          <span className="chat-node-dot chat-node-trigger-dot is-online" aria-hidden="true" />
        ) : null}
      </Button>

      {open
        ? createPortal(
            <div
              ref={menuRef}
              className="qc-config-menu chat-node-menu"
              role="listbox"
              aria-label={ariaLabel}
              style={{
                position: 'fixed',
                left: pos ? pos.left : 0,
                top: pos ? pos.top : 0,
                zIndex: 'var(--z-inline-overlay)',
                visibility: pos ? 'visible' : 'hidden',
              }}
            >
              <div className="chat-node-menu-head">{menuTitle}</div>
              <div className="qc-config-menu-list">
                {options.map((item) => {
                  const selected = item.value === selectedNodeId;
                  return (
                    // 选项必须是可聚焦按钮：方向键导航靠 querySelectorAll('[role="option"]').focus()
                    <Button
                      htmlType="button"
                      key={item.value || '__none__'}
                      role="option"
                      aria-selected={selected}
                      className={`qc-config-option chat-node-option${selected ? ' is-selected' : ''}`}
                      title={item.label}
                      onClick={() => selectOption(item.value)}
                    >
                      <span className="chat-node-option-main">
                        {item.status === 'online' ? (
                          <span className="chat-node-dot is-online" aria-hidden="true" />
                        ) : item.status === 'offline' ? (
                          <span className="chat-node-dot is-offline" aria-hidden="true" />
                        ) : (
                          <span className="chat-node-dot is-none" aria-hidden="true" />
                        )}
                        <span className="qc-config-option-label">{item.label}</span>
                        {item.meta ? <span className="chat-node-meta">{item.meta}</span> : null}
                        {selected ? (
                          <span className="qc-config-check" aria-hidden="true">
                            <AppCheckMark />
                          </span>
                        ) : null}
                      </span>
                    </Button>
                  );
                })}
              </div>
            </div>,
            document.body,
          )
        : null}
    </div>
  );
}
