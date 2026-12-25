/**
 * 流式回合实时耗时（秒）：从开始时间起每秒递增，供「耗时 Ns」计时显示。
 * 回合结束后由调用方切回服务端落盘时间戳算出的最终耗时。
 */
import { useEffect, useRef, useState } from 'react';
import { computeElapsedSeconds } from './chatActivity';

/** 每 500ms 刷新一次时钟，保证整秒边界及时跳动且渲染开销很小。 */
const LIVE_ELAPSED_TICK_MS = 500;

export function useLiveElapsedSeconds(
  active: boolean,
  startedAtMs: number | null,
): number | null {
  const [nowMs, setNowMs] = useState(() => Date.now());
  const fallbackStartRef = useRef<number | null>(null);

  useEffect(() => {
    if (!active) {
      fallbackStartRef.current = null;
      return undefined;
    }
    if (fallbackStartRef.current === null) fallbackStartRef.current = Date.now();
    setNowMs(Date.now());
    const timer = window.setInterval(() => setNowMs(Date.now()), LIVE_ELAPSED_TICK_MS);
    return () => window.clearInterval(timer);
  }, [active]);

  if (!active) return null;
  const startMs = startedAtMs ?? fallbackStartRef.current ?? nowMs;
  return computeElapsedSeconds(startMs, nowMs);
}
