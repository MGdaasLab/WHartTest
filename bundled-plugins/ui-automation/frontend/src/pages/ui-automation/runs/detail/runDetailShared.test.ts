import { describe, expect, it } from 'vitest';
import { sameRunPayload, sameRunRows, shotStepIndex } from './runDetailShared';

/**
 * 轮询防闪判等纯函数（WHTEST-2152）：runs/get、runs/list 每秒反序列化出全新对象，
 * 门必须按「内容」判等（引用必不等）跳过 setState；字段一变立即判不等。
 */
describe('runDetailShared poll equality (WHTEST-2152)', () => {
  it('sameRunPayload: identical content is equal regardless of object identity', () => {
    const a = { id: 'r-1', status: 'running', durationMs: 1200, results: [{ caseId: 'c-1' }] };
    const b = { id: 'r-1', status: 'running', durationMs: 1200, results: [{ caseId: 'c-1' }] };
    expect(sameRunPayload(a, b)).toBe(true);
    expect(sameRunPayload(a, a)).toBe(true);
  });

  it('sameRunPayload: any field drift breaks equality', () => {
    const a = { id: 'r-1', status: 'running', passed: 1, durationMs: 1200 };
    expect(sameRunPayload(a, { ...a, passed: 2 })).toBe(false);
    expect(sameRunPayload(a, { ...a, status: 'done' })).toBe(false);
    expect(sameRunPayload(a, { ...a, durationMs: 1300 })).toBe(false);
    expect(sameRunPayload(a, { ...a, results: [{ caseId: 'c-9' }] })).toBe(false);
  });

  it('sameRunPayload: null vs object (and null vs null) edge cases', () => {
    expect(sameRunPayload(null, null)).toBe(true);
    expect(sameRunPayload(null, { id: 'r-1' })).toBe(false);
    expect(sameRunPayload({ id: 'r-1' }, null)).toBe(false);
  });

  it('sameRunRows: same length + same row content is equal, reordered / changed rows are not', () => {
    const rows = [{ id: 'r-1', status: 'running' }, { id: 'r-2', status: 'done' }];
    expect(sameRunRows(rows, rows.map((row) => ({ ...row })))).toBe(true);
    expect(sameRunRows(rows, [{ ...rows[1] }, { ...rows[0] }])).toBe(false);
    expect(sameRunRows(rows, [rows[0]])).toBe(false);
    expect(sameRunRows(rows, [{ ...rows[0] }, { ...rows[1], status: 'cancelled' }])).toBe(false);
  });
});

/**
 * 截图归属步骤的判定（WHTEST-2238）：图注按它把截图对回步骤（「步骤 N · 步骤描述」），
 * 不再显示 whart-ui-01-step-01.jpg 这类文件名。
 */
describe('shotStepIndex (WHTEST-2238)', () => {
  it('returns the index of the step whose screenshotId is the shot', () => {
    const steps = [{ screenshotId: 'art-1' }, { screenshotId: '' }, { screenshotId: 'art-3' }];
    expect(shotStepIndex('art-1', steps)).toBe(0);
    expect(shotStepIndex('art-3', steps)).toBe(2);
  });

  it('returns -1 when no step owns the shot or the shot id is empty', () => {
    expect(shotStepIndex('art-9', [{ screenshotId: 'art-1' }])).toBe(-1);
    expect(shotStepIndex('art-1', [])).toBe(-1);
    expect(shotStepIndex('', [{ screenshotId: '' }])).toBe(-1);
    expect(shotStepIndex('art-1', [{}])).toBe(-1);
  });

  it('picks the first step when several steps reference the same shot', () => {
    expect(shotStepIndex('art-1', [{ screenshotId: 'art-1' }, { screenshotId: 'art-1' }])).toBe(0);
  });
});
