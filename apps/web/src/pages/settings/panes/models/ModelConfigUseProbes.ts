import { useCallback, useEffect, useRef, useState } from 'react';
import {
  describeModelError,
  fetchRemoteModels,
  lookupModelCatalog,
  pullReasoningLevels,
  testDraftModel,
  type AiModelDraft,
  type FetchModelsResult,
  type ModelTestResult,
  type ReasoningPreset,
} from './ModelConfigApi';
import type { ModelCatalogRecommendation } from './ModelConfigLimits';

/** 编辑弹窗内的"测试连接"：草稿态直接打真实接口，不落库。 */
export function useModelDraftTest(
  draft: AiModelDraft,
  testFn: (draft: AiModelDraft) => Promise<ModelTestResult> = testDraftModel,
) {
  const [testing, setTesting] = useState(false);
  const [result, setResult] = useState<ModelTestResult | null>(null);
  const [error, setError] = useState<string | null>(null);

  const run = useCallback(async () => {
    setTesting(true);
    setResult(null);
    setError(null);
    try {
      setResult(await testFn(draft));
    } catch (err) {
      setError(describeModelError(err));
    } finally {
      setTesting(false);
    }
  }, [draft, testFn]);

  const reset = useCallback(() => {
    setResult(null);
    setError(null);
    setTesting(false);
  }, []);

  return { testing, result, error, run, reset };
}

/** 从服务商侧拉取模型 ID 列表（GET /models），失败原因原样回显。 */
export function useRemoteModels(
  draft: AiModelDraft,
  fetchFn: (draft: AiModelDraft) => Promise<FetchModelsResult> = fetchRemoteModels,
) {
  const [busy, setBusy] = useState(false);
  const [models, setModels] = useState<string[]>([]);
  const [hint, setHint] = useState<string | null>(null);

  const load = useCallback(async () => {
    setBusy(true);
    setHint(null);
    try {
      const result = await fetchFn(draft);
      setModels(result.models);
      setHint(result.message);
    } catch (err) {
      setModels([]);
      setHint(describeModelError(err));
    } finally {
      setBusy(false);
    }
  }, [draft, fetchFn]);

  const reset = useCallback(() => {
    setModels([]);
    setHint(null);
    setBusy(false);
  }, []);

  return { busy, models, hint, load, reset };
}

export interface ProviderPresetOutcome {
  preset: ReasoningPreset | null;
  error: string | null;
}

/** 切换服务商时拉取默认 Base URL 与推理档位。 */
export async function loadProviderPreset(provider: string, modelId: string): Promise<ProviderPresetOutcome> {
  try {
    return { preset: await pullReasoningLevels(provider, modelId), error: null };
  } catch (err) {
    return { preset: null, error: describeModelError(err) };
  }
}

/**
 * 根据当前 `modelId` 与 `provider` 防抖查询 `models.dev` 推荐规格。
 * 离线、超时或未命中时完全静默返回 null，绝不打断输入或阻止保存。
 */
export function useModelCatalogLookup(open: boolean, modelId: string, provider: string) {
  const [recommendation, setRecommendation] = useState<ModelCatalogRecommendation | null>(null);
  const seqRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);

  const reset = useCallback(() => {
    seqRef.current += 1;
    abortRef.current?.abort();
    abortRef.current = null;
    setRecommendation(null);
  }, []);

  useEffect(() => {
    const trimmedModel = modelId.trim();
    if (!open || trimmedModel.length < 2) {
      reset();
      return;
    }

    const seq = ++seqRef.current;
    const timer = window.setTimeout(() => {
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      void lookupModelCatalog(trimmedModel, provider, controller.signal)
        .then((res) => {
          if (seqRef.current !== seq) return;
          setRecommendation(res.found ? res : null);
        })
        .catch(() => {
          if (seqRef.current !== seq) return;
          setRecommendation(null);
        });
    }, 320);

    return () => {
      window.clearTimeout(timer);
    };
  }, [open, modelId, provider, reset]);

  useEffect(
    () => () => {
      abortRef.current?.abort();
    },
    [],
  );

  return { recommendation, reset };
}
