/** 成员候选（`GET /api/v1/projects/options` 的用户列表）里添加成员要用的最小字段。 */
export interface MemberPickCandidate {
  id: string;
  displayName: string;
  email: string;
}

export type MemberPick =
  | { kind: 'matched'; id: string; name: string }
  | { kind: 'empty' }
  | { kind: 'not-found' }
  | { kind: 'ambiguous' };

/** 候选在输入框里的唯一写法：有邮箱就是「姓名 (邮箱)」，否则就是姓名（同名用户靠邮箱区分）。 */
export function memberPickLabel(candidate: { displayName: string; email: string }): string {
  return candidate.email ? `${candidate.displayName} (${candidate.email})` : candidate.displayName;
}

/**
 * 把输入框里的文字对到候选上（WHTEST-726：只能选平台里已有的成员）。
 * 候选按「姓名 / 邮箱 /『姓名 (邮箱)』」匹配，邮箱不区分大小写（与服务端一致）；
 * 恰好一个才算选中，一个都没有是 not-found，不止一个是 ambiguous。
 */
export function resolveMemberPick(
  text: string,
  candidates: readonly MemberPickCandidate[],
): MemberPick {
  const raw = text.trim();
  if (!raw) return { kind: 'empty' };
  const lower = raw.toLowerCase();
  let matched: MemberPickCandidate | undefined;
  let matchCount = 0;
  for (const candidate of candidates) {
    const hit =
      candidate.displayName === raw ||
      candidate.email.toLowerCase() === lower ||
      memberPickLabel(candidate) === raw;
    if (!hit) continue;
    matchCount += 1;
    matched = candidate;
  }
  if (matchCount === 1 && matched) {
    return { kind: 'matched', id: matched.id, name: matched.displayName };
  }
  if (matchCount === 0) return { kind: 'not-found' };
  return { kind: 'ambiguous' };
}
