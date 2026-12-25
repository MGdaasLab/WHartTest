/**
 * 工具审批页的数据与草稿状态。
 *
 * 只编辑实际在运行时生效的配置：全局默认策略、工具粒度策略。
 */
import { useCallback, useEffect, useMemo, useState } from 'react';
import { useTheme, type Language } from '../../../../host';
import {
  describeApprovalError,
  toolApprovalApi,
  type ApprovalSavePayload,
  type ApprovalSnapshot,
} from './ToolApproval.api';
import {
  formatDefaultPolicy,
  formatToolPolicy,
  type ApprovalConfig,
  type ToolCatalogItem,
  type ToolPolicy,
} from './ToolApproval.types';

export interface SnapshotState {
  status: 'loading' | 'error' | 'ready';
  data: ApprovalSnapshot | null;
  error: string;
  version: number;
  reloading: boolean;
}

export function useApprovalSnapshot() {
  const { language } = useTheme();
  const [state, setState] = useState<SnapshotState>({
    status: 'loading',
    data: null,
    error: '',
    version: 0,
    reloading: false,
  });

  const load = useCallback(
    async (silent = false) => {
      setState((prev) =>
        silent
          ? { ...prev, reloading: true }
          : { ...prev, status: prev.data ? 'ready' : 'loading', error: '' },
      );
      try {
        const data = await toolApprovalApi.load();
        setState((prev) => ({
          status: 'ready',
          data,
          error: '',
          version: prev.version + 1,
          reloading: false,
        }));
      } catch (error) {
        const message = describeApprovalError(error, language);
        setState((prev) =>
          prev.data
            ? { ...prev, reloading: false, error: message, status: 'ready' }
            : { status: 'error', data: null, error: message, version: prev.version, reloading: false },
        );
      }
    },
    [language],
  );

  useEffect(() => {
    void load();
  }, [load]);

  return { ...state, reload: load };
}

export interface ApprovalDraft {
  defaultPolicy: string;
  toolPolicies: Record<string, ToolPolicy>;
}

export function basePolicyOf(base: ApprovalConfig | null, key: string): ToolPolicy | '' {
  return base?.toolRules.find((rule) => rule.tool === key)?.policy ?? '';
}

function draftFrom(config: ApprovalConfig): ApprovalDraft {
  const toolPolicies: Record<string, ToolPolicy> = {};
  for (const rule of config.toolRules) toolPolicies[rule.tool] = rule.policy;
  return {
    defaultPolicy: config.defaultPolicy,
    toolPolicies,
  };
}

export interface ApprovalChange {
  label: string;
  from: string;
  to: string;
}

export function diffDraft(
  base: ApprovalConfig,
  draft: ApprovalDraft,
  language: Language = 'zh',
): ApprovalChange[] {
  const en = language === 'en';
  const inheritText = en ? 'Inherit default' : '沿用默认';
  const changes: ApprovalChange[] = [];

  if (base.defaultPolicy !== draft.defaultPolicy) {
    changes.push({
      label: en ? 'Default policy' : '默认策略',
      from: formatDefaultPolicy(base.defaultPolicy, language),
      to: formatDefaultPolicy(draft.defaultPolicy, language),
    });
  }

  const toolKeys = new Set<string>([
    ...base.toolRules.map((rule) => rule.tool),
    ...Object.keys(draft.toolPolicies),
  ]);
  for (const key of toolKeys) {
    const from = basePolicyOf(base, key);
    const to = draft.toolPolicies[key] ?? '';
    if (from === to) continue;
    changes.push({
      label: en ? `Tool ${key}` : `工具 ${key}`,
      from: from ? formatToolPolicy(from, language) : inheritText,
      to: to ? formatToolPolicy(to, language) : inheritText,
    });
  }

  return changes;
}

export function useApprovalDraft(base: ApprovalConfig | null, version: number, language: Language) {
  const [stored, setStored] = useState<{ version: number; draft: ApprovalDraft | null }>({
    version: -1,
    draft: null,
  });

  useEffect(() => {
    setStored({ version, draft: base ? draftFrom(base) : null });
  }, [base, version]);

  const draft = stored.version === version ? stored.draft : base ? draftFrom(base) : null;

  const update = useCallback(
    (updater: (prev: ApprovalDraft) => ApprovalDraft) => {
      setStored((prev) => {
        const current = prev.version === version ? prev.draft : base ? draftFrom(base) : null;
        if (!current) return prev;
        return { version, draft: updater(current) };
      });
    },
    [base, version],
  );

  const patch = useCallback(
    (next: Partial<ApprovalDraft>) => {
      update((prev) => ({ ...prev, ...next }));
    },
    [update],
  );

  const setToolPolicy = useCallback(
    (key: string, policy: ToolPolicy | '') => {
      update((prev) => {
        const toolPolicies = { ...prev.toolPolicies };
        if (!policy) {
          delete toolPolicies[key];
        } else {
          toolPolicies[key] = policy;
        }
        return { ...prev, toolPolicies };
      });
    },
    [update],
  );

  const reset = useCallback(() => {
    setStored({ version, draft: base ? draftFrom(base) : null });
  }, [base, version]);

  const changes = useMemo(
    () => (base && draft ? diffDraft(base, draft, language) : []),
    [base, draft, language],
  );

  return {
    draft,
    patch,
    setToolPolicy,
    reset,
    changes,
    dirty: changes.length > 0,
  };
}

export interface SavePlan {
  payload: ApprovalSavePayload;
  changes: ApprovalChange[];
}

export function buildSavePlan(
  base: ApprovalConfig,
  draft: ApprovalDraft,
  catalog: ToolCatalogItem[],
  language: Language = 'zh',
): SavePlan {
  const rules: Record<string, unknown>[] = [];

  for (const rule of base.toolRules) {
    const next = draft.toolPolicies[rule.tool];
    if (!next) {
      rules.push({ tool: rule.tool, policy: '' });
    } else if (next !== rule.policy) {
      rules.push({ tool: rule.tool, policy: next });
    }
  }
  for (const [key, policy] of Object.entries(draft.toolPolicies)) {
    if (!policy) continue;
    if (base.toolRules.some((rule) => rule.tool === key)) continue;
    const item = catalog.find((entry) => entry.key === key);
    rules.push({
      tool: key,
      ruleKind: 'tool',
      policy,
      category: item?.category ?? '',
      risk: item?.risk ?? '',
      lastCalled: '暂无调用',
    });
  }

  return {
    payload: {
      defaultPolicy: draft.defaultPolicy,
      rules,
    },
    changes: diffDraft(base, draft, language),
  };
}

export interface SaveVerification {
  ok: boolean;
  mismatches: string[];
}

export function verifySaved(
  saved: ApprovalConfig,
  draft: ApprovalDraft,
  base: ApprovalConfig,
  language: Language = 'zh',
): SaveVerification {
  const en = language === 'en';
  const mismatches: string[] = [];
  if (saved.defaultPolicy !== draft.defaultPolicy) {
    mismatches.push(en ? 'Default policy' : '默认策略');
  }

  for (const rule of base.toolRules) {
    if (draft.toolPolicies[rule.tool]) continue;
    if (saved.toolRules.some((s) => s.tool === rule.tool)) {
      mismatches.push(en ? `Tool ${rule.tool} reset` : `工具 ${rule.tool} 重置`);
    }
  }
  for (const [key, policy] of Object.entries(draft.toolPolicies)) {
    if (!policy) continue;
    const hit = saved.toolRules.find((rule) => rule.tool === key);
    if (!hit || hit.policy !== policy) {
      mismatches.push(en ? `Tool ${key} policy` : `工具 ${key} 策略`);
    }
  }

  return { ok: mismatches.length === 0, mismatches };
}
