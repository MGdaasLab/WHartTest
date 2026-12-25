import { useCallback, useEffect, useRef, useState } from 'react';
import { errCode, pluginCall } from '../../../../api';
import type { Copy } from '../../../../i18n';
import { CASES_LIST_EXPORT, TEST_CASES_PLUGIN_ID, UI_AUTOMATION_PLUGIN_ID, UI_CASES_LIST_EXPORT } from '../../api';
import {
  interopErrText,
  normalizeLinkedCasesResponse,
  normalizeUiLinkedCasesResponse,
  probePluginExport,
  probePluginExportFor,
  type LinkedCasesBucket,
  type UiCasesBucket,
} from './shared';

export type LinkedCasesStatus = 'idle' | 'loading' | 'ready' | 'unavailable' | 'error';

/** 提供方未装 / 停用 / 项目未授权 → unavailable：整列与详情卡片都不显示（没有可看、可做的）。 */
const LINKED_CASES_UNAVAILABLE_CODES = new Set([
  'plugin_interop_target_unavailable',
  'plugin_interop_not_declared',
  'plugin_interop_export_not_found',
]);

export interface LinkedCasesState {
  status: LinkedCasesStatus;
  reason: string;
  byReq: Map<string, LinkedCasesBucket>;
  /** UI 自动化用例组：独立取数；提供方未装 / 停用 / 项目未授权时静默保持空（不报错、不显示空组头）。 */
  uiByReq: Map<string, UiCasesBucket>;
  visible: boolean;
  /** 取回一组需求的关联用例（幂等，列表与详情共用；scope 变化时自动清空重取）。 */
  ensure: (ids: string[]) => void;
  /** 这些需求的关联用例数已变（生成 / 写入后）：丢掉旧值，下次取数重取。 */
  invalidate: (ids: string[]) => void;
}

export function useLinkedCases(scopeKey: string, pvId: string, copy: Copy): LinkedCasesState {
  const [status, setStatus] = useState<LinkedCasesStatus>('idle');
  const [reason, setReason] = useState('');
  const [byReq, setByReq] = useState<Map<string, LinkedCasesBucket>>(() => new Map());
  const [uiByReq, setUiByReq] = useState<Map<string, UiCasesBucket>>(() => new Map());

  const statusRef = useRef<LinkedCasesStatus>('idle');
  const scopeRef = useRef(scopeKey);
  const byReqRef = useRef(byReq);
  const pendingRef = useRef<Set<string>>(new Set());
  byReqRef.current = byReq;

  const setStatusBoth = useCallback((next: LinkedCasesStatus) => {
    statusRef.current = next;
    setStatus(next);
  }, []);

  const reset = useCallback(() => {
    pendingRef.current.clear();
    setByReq(new Map());
    setUiByReq(new Map());
    setReason('');
    setStatusBoth('idle');
  }, [setStatusBoth]);

  // 范围（项目 × 顶栏版本范围）变了就整体重置：旧范围的数据一条都不留。
  useEffect(() => {
    if (scopeRef.current !== scopeKey) {
      scopeRef.current = scopeKey;
      reset();
    }
  }, [scopeKey, reset]);

  const ensure = useCallback((ids: string[]) => {
    if (scopeRef.current !== scopeKey) {
      scopeRef.current = scopeKey;
      reset();
    }
    if (statusRef.current === 'unavailable') return;
    const wanted = ids.filter((id) => id && !byReqRef.current.has(id) && !pendingRef.current.has(id));
    if (!wanted.length) return;
    const scopeAtStart = scopeRef.current;
    for (const id of wanted) pendingRef.current.add(id);
    void (async () => {
      try {
        const probe = await probePluginExport(CASES_LIST_EXPORT, copy);
        if (scopeRef.current !== scopeAtStart) return;
        if (!probe.available) {
          setStatusBoth(probe.transient ? 'error' : 'unavailable');
          setReason(probe.reason);
          return;
        }
        setStatusBoth('loading');
        const res = await pluginCall<unknown>(TEST_CASES_PLUGIN_ID, CASES_LIST_EXPORT, {
          requirementIds: wanted,
          projectVersionId: pvId || undefined,
        });
        if (scopeRef.current !== scopeAtStart) return;
        const entries = normalizeLinkedCasesResponse(res, wanted);
        setByReq((prev) => {
          const next = new Map(prev);
          for (const [id, bucket] of entries) next.set(id, bucket);
          return next;
        });
        setStatusBoth('ready');
        setReason('');
      } catch (err) {
        if (scopeRef.current !== scopeAtStart) return;
        setStatusBoth(LINKED_CASES_UNAVAILABLE_CODES.has(errCode(err)) ? 'unavailable' : 'error');
        setReason(interopErrText(err, copy));
      } finally {
        for (const id of wanted) pendingRef.current.delete(id);
      }
    })();
    // 第二组：UI 自动化用例（同一次批量 requirementIds，独立探测）。这组的任何失败都静默
    // 降级——只隐藏 UI 组，不影响功能用例组的可用性与整列显示（降级口径：不报错、不显示空组头）。
    void (async () => {
      try {
        const probe = await probePluginExportFor(UI_AUTOMATION_PLUGIN_ID, UI_CASES_LIST_EXPORT, copy);
        if (scopeRef.current !== scopeAtStart) return;
        if (!probe.available) {
          setUiByReq((prev) => (prev.size ? new Map<string, UiCasesBucket>() : prev));
          return;
        }
        const res = await pluginCall<unknown>(UI_AUTOMATION_PLUGIN_ID, UI_CASES_LIST_EXPORT, {
          requirementIds: wanted,
          projectVersionId: pvId || undefined,
          pageSize: 200,
        });
        if (scopeRef.current !== scopeAtStart) return;
        const entries = normalizeUiLinkedCasesResponse(res, wanted);
        setUiByReq((prev) => {
          const next = new Map(prev);
          for (const [id, bucket] of entries) next.set(id, bucket);
          return next;
        });
      } catch {
        // UI 组取数失败不冒泡：功能用例组照常展示，UI 组留空等下次刷新重试。
        if (scopeRef.current !== scopeAtStart) return;
        setUiByReq((prev) => (prev.size ? new Map<string, UiCasesBucket>() : prev));
      }
    })();
  }, [scopeKey, pvId, copy, reset, setStatusBoth]);

  const invalidate = useCallback((ids: string[]) => {
    setByReq((prev) => {
      const next = new Map(prev);
      for (const id of ids || []) next.delete(id);
      return next;
    });
    setUiByReq((prev) => {
      if (!prev.size) return prev;
      const next = new Map(prev);
      for (const id of ids || []) next.delete(id);
      return next;
    });
  }, []);

  return { status, reason, byReq, uiByReq, visible: status !== 'unavailable', ensure, invalidate };
}
