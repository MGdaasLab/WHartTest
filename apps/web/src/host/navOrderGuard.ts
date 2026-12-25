/**
 * 侧栏顺序同步的回灌守卫（WHTEST-1624）：零依赖叶子，接线在 host/navOrderSync.ts。
 *
 * 服务端回灌（GET）落地前必须确认「GET 发起之后没有新的本地改动」，否则旧服务端值会盖掉
 * 更新的本地拖拽。判定依据是单调递增的本地写序号，而不是时间戳——时间戳只有毫秒精度，
 * 同毫秒内「先发起 GET、又拖拽落位」会被漏判成「没有新改动」，旧服务端值照样落地。
 */

let localWriteSeq = 0;

/** 本地顺序写落定（拖拽 / 键盘换序经 navLayout 写监听触发）：序号自增。 */
export function noteLocalNavOrderWrite(): void {
  localWriteSeq += 1;
}

/** GET 发起时刻的序号快照；与当前序号一起交给 navOrderServerValueMayApply 判定。 */
export function navOrderWriteSeqSnapshot(): number {
  return localWriteSeq;
}

/** 回灌守卫：序号未变（GET 发起后没有任何本地写）才允许服务端值覆盖本地缓存。 */
export function navOrderServerValueMayApply(seqAtGetStart: number): boolean {
  return localWriteSeq === seqAtGetStart;
}
