/**
 * page-runs 通道的最小测试夹具（t-1209 转交链路共用）：acquire（有存活行即 busy）、
 * 普通 save 合并 progress、delete 删行；complete / fail 模拟对话工具回填占位终态
 * （progress.status=done + result / status=error + error）。
 */
export interface PageRunFixture {
  rows: Map<string, Record<string, unknown>>;
  handlers: Record<string, (payload: Record<string, unknown>) => unknown>;
  complete: (result: Record<string, unknown>) => void;
  fail: (message: string) => void;
  seed: (row: Record<string, unknown>) => void;
}

export function makePageRunFixture(): PageRunFixture {
  const rows = new Map<string, Record<string, unknown>>();
  const patchAll = (progress: Record<string, unknown>) => {
    for (const row of rows.values()) {
      row.progress = { ...((row.progress || {}) as Record<string, unknown>), ...progress };
    }
  };
  return {
    rows,
    handlers: {
      'ai/page-runs': (payload) => ({
        ok: true,
        runs: [...rows.values()].filter((row) => !payload.kind || row.kind === payload.kind),
        serverNow: '2026-01-01T00:00:00Z',
      }),
      'ai/page-run-save': (payload) => {
        const key = String(payload.runKey);
        const prev = rows.get(key);
        const incoming = (payload.progress || {}) as Record<string, unknown>;
        if (payload.acquire === true && prev) {
          return { ok: true, created: false, busy: true, run: prev };
        }
        const row = {
          kind: payload.kind,
          runKey: key,
          status: 'running',
          progress: { ...(((prev?.progress || {}) as Record<string, unknown>) || {}), ...incoming },
          startedAt: '',
          updatedAt: '2026-01-01T00:00:00Z',
        };
        rows.set(key, row);
        return { ok: true, created: !prev, busy: false, run: row };
      },
      'ai/page-run-delete': (payload) => {
        rows.delete(String(payload.runKey));
        return { ok: true, deleted: true };
      },
    },
    complete: (result) => patchAll({ status: 'done', result }),
    fail: (message) => patchAll({ status: 'error', error: message }),
    seed: (row) => rows.set(String(row.runKey), row),
  };
}
