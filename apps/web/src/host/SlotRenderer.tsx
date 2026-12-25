import React from 'react';
import { sortSlotItems } from '@wharttest/ui-kit';
import type { SlotId, SlotItem } from '@wharttest/ui-plugin-sdk';
import { useComposition } from './CompositionProvider';
import { PluginBoundary } from './PluginBoundary';
import { PluginIframe } from './PluginIframe';

export interface SlotProps {
  id: SlotId;
  /**
   * 上下文过滤（第 1 条需求）：只渲染 item.data 中与 contextData 同名字段一致的贡献项。
   * - item 无 data，或 data 里缺少某个同名 key -> 视为通用贡献，照常渲染；
   * - 同名 key 存在但值不一致 -> 过滤掉（例如 data.scope === 'orgs' 的贡献项
   *   不会出现在 contextData.scope === 'users' 的用户设置页）；
   * - 不做权限/角色判定，contextData 只是数据范围匹配（CONTRACTS-v1 C1）。
   */
  contextData?: Record<string, unknown>;
  renderItem?: (item: SlotItem) => React.ReactNode;
}

/** 贡献项 id 形如 插件id.名称（PLUGIN-ARCHITECTURE 5.4），取首段作为插件归属。 */
export function pluginIdOfContribution(contributionId: string): string {
  const idx = contributionId.indexOf('.');
  return (idx > 0 ? contributionId.slice(0, idx) : contributionId).trim();
}

export function pluginIdFromSlotItem(item: SlotItem): string {
  const raw = item.data?.pluginId;
  if (typeof raw === 'string' && raw.trim()) return raw.trim();
  return pluginIdOfContribution(item.id);
}

export function apiAllowlistOf(item?: SlotItem | null): string[] {
  const data = item?.data;
  if (!data || typeof data !== 'object') return [];
  const client = data.client;
  if (client && typeof client === 'object') {
    const raw = (client as Record<string, unknown>).apiAllowlist;
    if (Array.isArray(raw)) return raw.filter((v): v is string => typeof v === 'string');
  }
  const direct = data.apiAllowlist;
  if (Array.isArray(direct)) return direct.filter((v): v is string => typeof v === 'string');
  return [];
}

export function bridgeTokenOf(item?: SlotItem | null): string | undefined {
  const data = item?.data;
  if (!data || typeof data !== 'object') return undefined;
  const client = data.client;
  if (client && typeof client === 'object') {
    const token = (client as Record<string, unknown>).bridgeToken;
    if (typeof token === 'string' && token.length > 0) return token;
  }
  const direct = data.bridgeToken;
  if (typeof direct === 'string' && direct.length > 0) return direct;
  return undefined;
}

function isSameFieldValue(actual: unknown, expected: unknown): boolean {
  if (actual === expected) return true;
  if (actual === null || expected === null) return actual === expected;
  if (typeof actual === 'object' || typeof expected === 'object') {
    try {
      return JSON.stringify(actual) === JSON.stringify(expected);
    } catch {
      return false;
    }
  }
  return false;
}

/**
 * data 与 contextData 的同名字段比对（第 1 条需求）。
 * contextData 里的 undefined/null 视为「不约束」。
 */
export function matchSlotItemContext(
  item: SlotItem,
  contextData?: Record<string, unknown>,
): boolean {
  if (!contextData) return true;
  const data = item.data;
  if (!data) return true;
  for (const [key, expected] of Object.entries(contextData)) {
    if (expected === undefined || expected === null) continue;
    if (!(key in data)) continue;
    if (!isSameFieldValue(data[key], expected)) return false;
  }
  return true;
}

/** 取贡献项的 T2 iframe 地址（data.iframeUrl 或 data.client.runtime === 'iframe' 的 entry/url）。 */
export function iframeUrlOf(item: SlotItem): string | null {
  const data: Record<string, unknown> = item.data ?? {};
  const direct = data.iframeUrl;
  if (typeof direct === 'string' && direct) return direct;
  const client = data.client;
  if (client && typeof client === 'object') {
    const record = client as Record<string, unknown>;
    if (record.runtime === 'iframe') {
      const entry = record.entry ?? record.url;
      if (typeof entry === 'string' && entry) return entry;
    }
  }
  if (data.runtime === 'iframe' && typeof data.url === 'string' && data.url) return data.url;
  return null;
}

/**
 * Deterministic Slot renderer (PLUGIN-ARCHITECTURE 5.4).
 * Consumes pre-filtered server composition slots, filters contributions by
 * contextData (same-named data fields must match), sorts deterministically by
 * order -> id, wraps each contribution in <PluginBoundary />, and isolates
 * Stage B T2 iframe plugins with sandbox="allow-scripts" (never allow-same-origin).
 */
export function Slot({ id, contextData, renderItem }: SlotProps) {
  const { composition } = useComposition();
  const rawItems = composition?.slots?.[id] ?? [];
  const items = sortSlotItems(rawItems).filter((item) => matchSlotItemContext(item, contextData));

  if (items.length === 0) {
    return null;
  }

  return (
    <div className="wh-slot" data-slot-id={id}>
      {items.map((item) => {
        const iframeUrl = iframeUrlOf(item);
        const ownerId = pluginIdFromSlotItem(item);
        return (
          <PluginBoundary key={item.id} pluginId={ownerId} slotId={id}>
            <div data-slot-item={item.id} data-contract={item.contract}>
              {renderItem ? (
                renderItem(item)
              ) : iframeUrl ? (
                <PluginIframe
                  pluginId={ownerId}
                  src={iframeUrl}
                  title={item.label || item.id}
                  apiAllowlist={apiAllowlistOf(item)}
                  bridgeToken={bridgeTokenOf(item)}
                  minHeight={240}
                />
              ) : (
                <div className="panel" style={{ padding: '10px 12px' }}>
                  <strong>{item.label || item.id}</strong>
                </div>
              )}
            </div>
          </PluginBoundary>
        );
      })}
    </div>
  );
}
