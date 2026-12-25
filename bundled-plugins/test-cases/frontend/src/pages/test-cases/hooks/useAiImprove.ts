import { useCallback, useEffect, useRef, useState } from 'react';
import {
  IMPROVE_FIELDS,
  aiComplete,
  aiErrorMessage,
  attachRequirementSources,
  buildAiChatPrompt,
  clearStoredImprove,
  errCode,
  loadStoredImprove,
  notifyCaseChange,
  prepare,
  read,
  resolveError,
  write,
  type StoredImproveSuggestion,
} from '../../../api';
import type { CaseStep, Language, TestCase } from '../../../types';
import type { Copy } from '../../../i18n';
import { toCaseSteps } from '../utils/steps';
import {
  caseContentFingerprint,
  isSuggestionNoop,
  suggestionBeforeValue,
} from '../utils/improveDiff';

export type AiImprovePhase = 'idle' | 'loading' | 'running' | 'ready' | 'empty' | 'error';

interface ImproveState {
  phase: AiImprovePhase;
  startedAt: number;
  error: string;
  suggestions: StoredImproveSuggestion[];
  summary: string;
  warnings: string[];
  picked: Set<string>;
}

export interface UseAiImproveOptions {
  /** The editor dialog / review drawer is open with the stored case loaded. */
  active: boolean;
  /** The AI review view (comparison) is the visible mode. */
  open: boolean;
  caseItem: TestCase | null;
  lang: Language;
  t: Copy;
  onApplied: (item: TestCase, statusBefore: string) => void;
  onExit: () => void;
  /** Called when suggestions finish while the review view is not visible. */
  onReady?: (count: number) => void;
}

export interface AiImproveController {
  phase: AiImprovePhase;
  running: boolean;
  loading: boolean;
  applying: boolean;
  elapsed: number;
  error: string;
  suggestions: StoredImproveSuggestion[];
  summary: string;
  warnings: string[];
  picked: Set<string>;
  pickedCount: number;
  toggle: (key: string, checked: boolean) => void;
  setAll: (checked: boolean) => void;
  regenerate: () => void;
  apply: (all?: boolean) => void;
  /** Drop cached advice and any in-flight run before AI runs on freshly saved content. */
  reset: () => void;
}

function freshState(): ImproveState {
  return {
    phase: 'idle',
    startedAt: 0,
    error: '',
    suggestions: [],
    summary: '',
    warnings: [],
    picked: new Set(),
  };
}

function asValue(value: unknown): string | CaseStep[] {
  if (Array.isArray(value)) return toCaseSteps(value);
  return typeof value === 'string' ? value : typeof value === 'number' ? String(value) : '';
}

function parseImproveContent(parsed: {
  suggestions?: unknown;
  summary?: unknown;
  warnings?: unknown;
}): { suggestions: StoredImproveSuggestion[]; summary: string; warnings: string[] } {
  const suggestions = (Array.isArray(parsed.suggestions) ? parsed.suggestions : [])
    .map((raw, index): StoredImproveSuggestion | null => {
      const item = raw && typeof raw === 'object' ? raw as Record<string, unknown> : null;
      const field = String(item?.field || '').toLowerCase();
      if (!IMPROVE_FIELDS.includes(field as typeof IMPROVE_FIELDS[number])) return null;
      return {
        key: `${field}:${index}`,
        field,
        reason: typeof item?.reason === 'string' ? item.reason : '',
        value: asValue(item?.value),
      };
    })
    .filter((item): item is StoredImproveSuggestion => Boolean(item));
  const summary = typeof parsed.summary === 'string' ? parsed.summary : '';
  const warnings = (Array.isArray(parsed.warnings) ? parsed.warnings : [])
    .map((item) => (typeof item === 'string' ? item : ''))
    .filter(Boolean);
  return { suggestions, summary, warnings };
}

function actionableSuggestions(
  suggestions: StoredImproveSuggestion[],
  caseItem: TestCase | null,
): StoredImproveSuggestion[] {
  return suggestions.filter((item) => !isSuggestionNoop(
    item.field,
    suggestionBeforeValue(caseItem, item.field),
    item.value,
  ));
}

/** In-flight tasks survive leaving the review view or closing the dialog; reopening reconnects. */
const improveInflight = new Map<string, number>();

export function useAiImprove({
  active,
  open,
  caseItem,
  lang,
  t,
  onApplied,
  onExit,
  onReady,
}: UseAiImproveOptions): AiImproveController {
  const [state, setState] = useState<ImproveState>(freshState);
  const [applying, setApplying] = useState(false);
  const [elapsed, setElapsed] = useState(0);

  const caseId = caseItem?.id || '';
  const currentRef = useRef<{ item: TestCase | null }>({ item: caseItem });
  currentRef.current.item = caseItem;
  const openRef = useRef(open);
  openRef.current = open;
  const callbacksRef = useRef({ lang, t, onApplied, onExit, onReady });
  callbacksRef.current = { lang, t, onApplied, onExit, onReady };

  const runSeqRef = useRef(0);
  const autoRunRef = useRef(false);

  // Load saved suggestions (or reconnect to an in-flight run) once the case detail is ready.
  useEffect(() => {
    setElapsed(0);
    setApplying(false);
    setState(freshState());
    if (!active || !caseId) return undefined;
    let cancelled = false;
    setState({ ...freshState(), phase: 'loading' });
    void (async () => {
      const stored = await loadStoredImprove(caseId);
      if (cancelled) return;
      if (stored) {
        const actionable = actionableSuggestions(stored.suggestions, currentRef.current.item);
        setState({
          ...freshState(),
          phase: actionable.length ? 'ready' : 'empty',
          suggestions: actionable,
          summary: stored.summary,
          warnings: stored.warnings,
          picked: new Set(actionable.map((item) => item.key)),
        });
        return;
      }
      const startedAt = improveInflight.get(caseId) || 0;
      if (startedAt) setState({ ...freshState(), phase: 'running', startedAt });
      else setState(freshState());
    })();
    return () => { cancelled = true; };
  }, [active, caseId]);

  const run = useCallback(async () => {
    const item = currentRef.current.item;
    const id = item?.id || '';
    if (!item || !id || improveInflight.has(id)) return;
    const startedAt = Date.now();
    const seq = runSeqRef.current + 1;
    runSeqRef.current = seq;
    const startFingerprint = caseContentFingerprint(item);
    improveInflight.set(id, startedAt);
    setState({ ...freshState(), phase: 'running', startedAt });
    try {
      const requirements = await attachRequirementSources(item.requirements || []);
      const prep = await prepare('ai/prepare-improve', { caseId: id, requirements }) as Record<string, unknown>;
      // Start from a clean draft: the model records suggestions through the plugin's
      // suggest_case_improvement tool during the turn; invalid values come back as tool errors
      // it can correct and retry in the same agent loop.
      await prepare('ai/improve-begin', { caseId: id });
      const completion = await aiComplete({
        systemPrompt: typeof prep.systemPrompt === 'string' ? prep.systemPrompt : '',
        prompt: typeof prep.prompt === 'string' ? prep.prompt : '',
        userMessage: buildAiChatPrompt(prep, {
          user: callbacksRef.current.t.chatUserPrompt,
          system: callbacksRef.current.t.chatSystemPrompt,
        }),
        sessionTitle: callbacksRef.current.t.aiImproveChatTitle(item.code || id),
        enablePluginReadTools: true,
        // One suggest call per field (at most five) plus optional lookups and room to retry
        // validation errors; hosts clamp this at 1–12.
        maxIters: 12,
      });
      if (seq !== runSeqRef.current) return;
      const current = currentRef.current.item;
      const sameCase = current?.id === id;
      if (sameCase && caseContentFingerprint(current) !== startFingerprint) {
        setState({ ...freshState(), phase: 'error', error: callbacksRef.current.t.aiImproveStale });
        return;
      }
      // Persist the recorded draft together with the model's closing summary before rendering.
      const parsed = await prepare('ai/improve-finish', {
        caseId: id,
        summary: typeof completion.text === 'string' ? completion.text : '',
      }) as {
        suggestions?: unknown;
        summary?: unknown;
        warnings?: unknown;
      };
      if (seq !== runSeqRef.current || !sameCase) return;
      const { suggestions: parsedSuggestions, summary, warnings } = parseImproveContent(parsed);
      const actionable = actionableSuggestions(parsedSuggestions, current);
      setState({
        ...freshState(),
        phase: actionable.length ? 'ready' : 'empty',
        suggestions: actionable,
        summary,
        warnings,
        picked: new Set(actionable.map((suggestion) => suggestion.key)),
      });
      if (!openRef.current && actionable.length) callbacksRef.current.onReady?.(actionable.length);
    } catch (e) {
      if (seq !== runSeqRef.current) return;
      const stopped = errCode(e) === 'plugin_ai_stopped' || errCode(e) === 'plugin_ai_cancelled';
      setState({
        ...freshState(),
        phase: 'error',
        error: stopped ? callbacksRef.current.t.aiImproveCancelled : aiErrorMessage(e, callbacksRef.current.t, callbacksRef.current.lang),
      });
    } finally {
      if (improveInflight.get(id) === startedAt) improveInflight.delete(id);
    }
  }, []);

  // Entering the review view starts a run only when there is nothing saved or in flight yet.
  useEffect(() => {
    if (!open) {
      autoRunRef.current = false;
      return;
    }
    if (!active || !caseId) return;
    if (state.phase !== 'idle' || autoRunRef.current) return;
    autoRunRef.current = true;
    void run();
  }, [open, active, caseId, state.phase, run]);

  useEffect(() => {
    if (state.phase !== 'running') {
      setElapsed(0);
      return undefined;
    }
    const startedAt = state.startedAt || Date.now();
    const tick = () => setElapsed(Math.max(0, Math.round((Date.now() - startedAt) / 1000)));
    tick();
    const handle = window.setInterval(tick, 1000);
    return () => window.clearInterval(handle);
  }, [state.phase, state.startedAt]);

  const toggle = useCallback((key: string, checked: boolean) => {
    setState((prev) => {
      const picked = new Set(prev.picked);
      if (checked) picked.add(key);
      else picked.delete(key);
      return { ...prev, picked };
    });
  }, []);

  const setAll = useCallback((checked: boolean) => {
    setState((prev) => ({
      ...prev,
      picked: checked ? new Set(prev.suggestions.map((item) => item.key)) : new Set(),
    }));
  }, []);

  const reset = useCallback(() => {
    // Invalidate any in-flight run for the current case so stale advice never lands.
    runSeqRef.current += 1;
    const id = currentRef.current.item?.id;
    if (id) improveInflight.delete(id);
    setApplying(false);
    setState(freshState());
  }, []);

  const regenerate = useCallback(() => {
    if (applying) return;
    void run();
  }, [applying, run]);

  const apply = useCallback(async (all = false) => {
    const item = currentRef.current.item;
    if (!item || applying || state.phase !== 'ready') return;
    const chosen = all
      ? state.suggestions
      : state.suggestions.filter((suggestion) => state.picked.has(suggestion.key));
    if (!chosen.length) return;
    const fields: Record<string, string | CaseStep[]> = {};
    for (const suggestion of chosen) fields[suggestion.field] = suggestion.value;
    setApplying(true);
    const statusBefore = String(item.status || '');
    try {
      let res = await write('cases/apply-improve', {
        caseId: item.id,
        fields,
        summary: state.summary || undefined,
      }) as { item?: TestCase };
      let full = res?.item;
      if (!full?.id) {
        const again = await read('cases/get', { id: item.id }) as { item?: TestCase };
        full = again.item;
      }
      if (!full?.id) throw new Error(callbacksRef.current.t.errorCodes.unknown);
      await notifyCaseChange(res);
      await clearStoredImprove(item.id);
      reset();
      callbacksRef.current.onApplied(full, statusBefore);
      callbacksRef.current.onExit();
    } catch (e) {
      setApplying(false);
      setState((prev) => ({
        ...prev,
        error: resolveError(e, callbacksRef.current.t.errorCodes, callbacksRef.current.lang),
      }));
    }
  }, [applying, state, reset]);

  const pickedCount = state.suggestions.reduce(
    (count, suggestion) => count + (state.picked.has(suggestion.key) ? 1 : 0),
    0,
  );

  return {
    phase: state.phase,
    running: state.phase === 'running',
    loading: state.phase === 'loading',
    applying,
    elapsed,
    error: state.error,
    suggestions: state.suggestions,
    summary: state.summary,
    warnings: state.warnings,
    picked: state.picked,
    pickedCount,
    toggle,
    setAll,
    regenerate,
    apply: (all = false) => { void apply(all); },
    reset,
  };
}
