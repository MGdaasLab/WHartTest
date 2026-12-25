import { describe, expect, it } from 'vitest';
import {
  handoffFailureReason,
  handoffTerminalFailure,
} from './handoffRefresh';

/**
 * 转交失败态判定（需码对照失败仍显示「核对中」的修复）：对话侧工具失败不落产物、不派
 * dataChanged，失败只能按占位行的终态收敛——行终态 failed 带可读错误，调用方清占位给
 * 「失败 + 重试」；running / done / 畸形行都不是失败。
 */
describe('handoffFailureReason（终态 failed 才算失败）', () => {
  it('failed 行返回 progress.error', () => {
    expect(handoffFailureReason({ status: 'failed', progress: { error: '模型调用超时' } })).toBe('模型调用超时');
  });

  it('failed 行没有 error 时给空串（调用方落到自己的兜底文案）', () => {
    expect(handoffFailureReason({ status: 'failed', progress: { handoffPending: true } })).toBe('');
    expect(handoffFailureReason({ status: 'failed' })).toBe('');
  });

  it('running / done / cancelled 行不是失败', () => {
    expect(handoffFailureReason({ status: 'running', progress: { error: 'x' } })).toBe('');
    expect(handoffFailureReason({ status: 'done', progress: { error: 'x' } })).toBe('');
    expect(handoffFailureReason({ status: 'cancelled', progress: { error: 'x' } })).toBe('');
  });

  it('畸形输入按非失败处理', () => {
    expect(handoffFailureReason(null)).toBe('');
    expect(handoffFailureReason(undefined)).toBe('');
    expect(handoffFailureReason('failed')).toBe('');
    expect(handoffFailureReason({ progress: { error: 'x' } })).toBe('');
  });
});

describe('handoffTerminalFailure（failed / cancelled 都算没跑成，WHTEST-2399）', () => {
  it('failed 行：reason 取 progress.error，缺省落到调用方默认文案', () => {
    expect(handoffTerminalFailure({ status: 'failed', progress: { error: '模型调用超时' } }, '兜底')).toEqual({
      status: 'failed',
      reason: '模型调用超时',
    });
    expect(handoffTerminalFailure({ status: 'failed' }, '兜底文案')).toEqual({ status: 'failed', reason: '兜底文案' });
  });

  it('cancelled 行（回合被停止 / 超时取消，工具回写）也算没跑成', () => {
    expect(
      handoffTerminalFailure({ status: 'cancelled', progress: { error: '对话已中断，本次分析未完成，可重新发起。' } }, '兜底'),
    ).toEqual({ status: 'cancelled', reason: '对话已中断，本次分析未完成，可重新发起。' });
    expect(handoffTerminalFailure({ status: 'cancelled' }, '兜底')).toEqual({ status: 'cancelled', reason: '兜底' });
  });

  it('running / done / 畸形行返回 null（done 走产物回读，不是失败）', () => {
    expect(handoffTerminalFailure({ status: 'running', progress: { error: 'x' } }, '兜底')).toBeNull();
    expect(handoffTerminalFailure({ status: 'done', progress: { error: 'x' } }, '兜底')).toBeNull();
    expect(handoffTerminalFailure(null, '兜底')).toBeNull();
    expect(handoffTerminalFailure('cancelled', '兜底')).toBeNull();
  });
});