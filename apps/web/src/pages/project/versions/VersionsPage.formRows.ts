/**
 * 新建 / 编辑弹窗锚点表的纯函数（设计稿 §8.5）：表里有哪些行、404 repo_not_found 之后哪些锚点仓库算被解除关联、
 * 「当前提交」列按所选引用取哪个 SHA、这次编辑保存带哪个修订号与哪些字段（editPayload：只带改过的字段）。
 * 弹窗（VersionsPage.dialogs.tsx）只按这里的结论渲染与提交；零运行时依赖，apps/web/tests 在 node 里直接驱动。
 */
import type { Anchor, RefsRow, Repo, Version, VersionInput } from '../shared/types';

export interface FormRepo {
  id: string;
  name: string;
  url: string;
}

/** 提交那一刻勾选的锚点仓库（带名字：服务端的 404 里不带是哪个仓库，点名只能靠它）。 */
export interface SubmittedAnchor {
  repoId: string;
  repoName: string;
}

export interface AnchorRowsInput {
  /** 仓库列表；null = 还没到货（在途或整单失败）。 */
  repos: readonly Repo[] | null;
  /** 编辑时版本打开那一刻的锚点；新建为 null。 */
  anchors: readonly Anchor[] | null;
  /** 已确认解除关联的仓库（detachedAnchors 的结论）：锚点行不再保留。 */
  detached: readonly SubmittedAnchor[];
}

/**
 * 锚点表的行 = 仓库列表的顺序，加上编辑时版本已锚定、却不在列表里的仓库（排在列表之后）。
 * 编辑时版本已锚定的仓库一定在表里：仓库列表还没到货（含失败后的重试）时表里就是它们，保持勾选与原引用——
 * 这时保存提交的才是用户看到的表，而不是一张空表。列表到货后仍不在列表里的锚点仓库先留着，由保存时的服务端校验报出来，
 * 不在前端静默摘除；报出来（404 repo_not_found）之后，重取的列表里也没有它的才不再保留（detached）——留着它，每次保存都会再撞一次 404。
 *
 * 行只认仓库列表这一个事实源：实时解析（POST /repos/refs）只给已在表里的仓库填「当前提交」与引用建议，解析结果里多出来的仓库
 * 不出行——它是另一次请求，404 之后重取时列表已经没有那个被解除关联的仓库、解析结果却还带着它（打开期间新关联的仓库同理），
 * 按解析结果补行会把刚移出的行补回表里、保持勾选，再存又 404。
 */
export function anchorRows({ repos, anchors, detached }: AnchorRowsInput): FormRepo[] {
  const base: FormRepo[] = (repos ?? []).map((repo) => ({
    id: repo.id,
    name: repo.name,
    url: repo.url,
  }));
  const known = new Set(base.map((repo) => repo.id));
  const gone = new Set(detached.map((item) => item.repoId));
  // 进行中版本的锚点恒有 repoId（§2.3）；并发残留的 null 行不进编辑表。
  for (const anchor of anchors ?? []) {
    if (anchor.repoId && !known.has(anchor.repoId) && !gone.has(anchor.repoId)) {
      known.add(anchor.repoId);
      base.push({ id: anchor.repoId, name: anchor.repoName, url: anchor.repoUrl });
    }
  }
  return base;
}

/**
 * 404 repo_not_found 之后仓库列表重取到货：已不在项目里的锚点仓库就是被解除关联的——
 * - 提交那一刻勾选的锚点里不在列表里的（新建与编辑同一条规则）；
 * - 编辑时版本打开那一刻的锚点（anchors）里不在列表里的：撞过一次 404 之后这份快照不再可信（服务端解除关联时已把进行中版本的该锚点移除）。
 *   只看这一次提交的话，前一次移出的仓库会被快照补回表里、保持勾选，再存又带上它——每存一次来回摆一次。
 * 列表没到货不下结论；被解除关联的仓库不再出现在锚点表里，再保存时提交的锚点也就不含它们。
 */
export function detachedAnchors(
  submitted: readonly SubmittedAnchor[] | null,
  repos: readonly Pick<Repo, 'id'>[] | null,
  anchors: readonly Anchor[] | null = null,
): SubmittedAnchor[] {
  if (!submitted || !repos) return [];
  const known = new Set(repos.map((repo) => repo.id));
  const gone = new Map<string, SubmittedAnchor>();
  for (const anchor of anchors ?? []) {
    if (anchor.repoId && !known.has(anchor.repoId)) gone.set(anchor.repoId, { repoId: anchor.repoId, repoName: anchor.repoName });
  }
  for (const item of submitted) {
    if (!known.has(item.repoId)) gone.set(item.repoId, item);
  }
  return [...gone.values()];
}

const HEADS = 'refs/heads/';
const TAGS = 'refs/tags/';

/**
 * 所选引用在远端的当前提交（「当前提交」列）：取实时解析结果里 `commits` 的那个（POST /repos/refs 按建议里的每个引用给出，
 * 附注标签取剥离后的提交），不是行的 `sha`（那是默认分支的）。解析规则与服务端一致（`_ref_input` + `Advertisement.resolve`）：
 * 完整名 `refs/tags/<x>` 只看标签；`refs/heads/<x>` 与短名 `<x>` 同一规则——先分支、没有再看标签；其它 `refs/*` 不给值。
 * 解析结果里没有的引用（手输的、不存在的、超出建议上限的）、结果没到货或旧服务端没有 `commits`：返回 null，由调用方显示无值，
 * 不回退到默认分支的 SHA。
 */
export function refSha(row: Pick<RefsRow, 'commits'> | undefined, ref: string): string | null {
  const commits = row?.commits;
  if (!commits) return null;
  const value = ref.trim();
  if (!value) return null;
  let candidates: string[];
  if (value.startsWith(HEADS)) candidates = [value, TAGS + value.slice(HEADS.length)];
  else if (value.startsWith(TAGS)) candidates = [value];
  else if (value.startsWith('refs/')) return null;
  else candidates = [HEADS + value, TAGS + value];
  for (const full of candidates) {
    const commit = commits.find((item) => item.ref === full);
    if (commit) return commit.sha;
  }
  return null;
}

const anchorKey = (anchor: { repoId: string | null; ref: string }): string => `${anchor.repoId}\t${anchor.ref}`;
const usable = (anchors: readonly { repoId: string | null; ref: string }[]): { repoId: string | null; ref: string }[] =>
  anchors.filter((anchor) => anchor.repoId);
const sameRefs = (
  a: readonly { repoId: string | null; ref: string }[],
  b: readonly { repoId: string | null; ref: string }[],
): boolean => {
  const left = usable(a).map(anchorKey).sort();
  const right = usable(b).map(anchorKey).sort();
  return left.length === right.length && left.every((key, index) => key === right[index]);
};

/**
 * 编辑保存该不该带锚点：``(repoId, ref)`` 多重集相同，且每个带 ``sha`` 的表单项都能在 opened 里找到
 * repoId + ref 相同、sha 也相同的那一项——显式选了与库里不同的提交算改动；选了与库里相同的提交不算
 * （不带 ``sha`` 的表单项不看这一条，只参与多重集比较）。
 */
export function sameAnchors(opened: readonly Anchor[], form: readonly { repoId: string; ref: string; sha?: string }[]): boolean {
  if (!sameRefs(opened, form)) return false;
  const stored = new Map<string, string>();
  for (const anchor of opened) {
    if (anchor.repoId) stored.set(anchorKey(anchor), anchor.sha);
  }
  return form.every((item) => !item.sha || stored.get(anchorKey(item)) === item.sha);
}

/**
 * 引用输入变化后该行的 ``sha``（WHTEST-1079）：解析后的引用仍是库里那条锚点的引用 → 原样保留（「保持当前锚点」的空串 /
 * 已显式选的提交都还在，`main` → `mai` → `main` 的往返不把下拉打空）；解析后的引用真的变了 → 清空（= 分支顶端）。
 */
export function shaAfterRefInput(anchor: Anchor | undefined, resolvedRef: string, currentSha: string): string {
  return anchor !== undefined && anchor.ref === resolvedRef ? currentSha : '';
}

/**
 * 悄悄换基线的唯一情形：列表重拉到货的最新版本恰好等于「打开那一刻的快照去掉已解除关联的锚点」——名称、备注、状态相同，
 * 锚点（按 `repoId + ref`，不看 sha、不看顺序）只少了 `detached` 里的那些。
 *
 * 服务端每写一次版本行 `rev` 就 + 1。解除关联移出锚点正是这种写：内容没被别人改过，只是「锚点仓库被解除关联 → 404 → 行移出 →
 * 不改再存」这条流程会带着过期的 `rev`。锚点 SHA 随同步前移同理。其余任何差异——别人改了名称 / 备注、加了 / 删了 / 改了锚点、状态变了——
 * 都不在这里替用户换：保存撞 409 `version_stale`，由提示交给用户决定（「载入最新内容」或「保留我的修改」）。
 */
export function baselineIntact(latest: Version, opened: Version, detached: readonly SubmittedAnchor[]): boolean {
  if (latest.status !== opened.status || latest.name !== opened.name || latest.note !== opened.note) return false;
  const gone = new Set(detached.map((item) => item.repoId));
  // repoId 为 null 的锚点（并发解除关联的残留）没有仓库可对，两边都不计。
  return sameRefs(
    (opened.anchors ?? []).filter((anchor) => anchor.repoId && !gone.has(anchor.repoId)),
    latest.anchors ?? [],
  );
}

/**
 * 编辑保存该带的修订号：`baseline` 是打开那一刻的 `rev`（或用户点过「保留我的修改」之后换成的最新修订号）；列表重拉到货的最新版本
 * 恰好等于「打开那一刻去掉已解除关联的锚点」（baselineIntact）且比打开那一刻新时，是它的——用户下一次点保存就直接成功。
 * 结论不落成 state，每次保存按表单此刻的 `detached` 现算。
 */
export function saveRev(
  latest: Version | null | undefined,
  opened: Version,
  baseline: number,
  detached: readonly SubmittedAnchor[],
): number {
  if (!latest || latest.rev <= opened.rev) return baseline;
  return baselineIntact(latest, opened, detached) ? latest.rev : baseline;
}

/** 编辑弹窗此刻的表单（锚点已解析成要提交的完整引用名；显式选的提交随行带在 ``sha``，空 = 不带；名称 / 备注原样，比较与上送前 trim——库里存的是 trim 过的）。 */
export interface EditForm {
  name: string;
  note: string;
  anchors: readonly { repoId: string; ref: string; sha?: string }[];
}

/**
 * 编辑保存的请求体（服务端是部分合并）：只带这次真正要写的字段。名称、备注与打开那一刻的那份不同才带——「改没改」只认用户打开时
 * 看到的那份，不认换过的基线：别人改了备注、我只改锚点时，备注不随这次保存写回去，不会把别人的改动当成我动的。
 * 锚点只在勾选 / 引用 / 显式选的提交与打开那一刻不同时带（带 `anchors` 才出网解析；`sameAnchors`）；`rev` 总是带（整行修订号）。
 * 没动过的行不带 `sha`（WHTEST-1078）：服务端按「引用相同 → 沿用此刻库里的提交」兜住，编辑期间的同步前移不会被保存回退。
 */
export function editPayload(opened: Version, form: EditForm, rev: number): VersionInput {
  const payload: VersionInput = {};
  const name = form.name.trim();
  const note = form.note.trim();
  if (name !== opened.name) payload.name = name;
  if (note !== opened.note) payload.note = note;
  // 只发 wire 上的字段：入参带着的仓名 / 地址不上送；sha 只在显式选了提交时带（空 = 不带：引用没改 → 服务端沿用此刻库里的提交，引用改过 → 分支顶端）。
  if (!sameAnchors(opened.anchors ?? [], form.anchors)) {
    payload.anchors = form.anchors.map(({ repoId, ref, sha }) => (sha ? { repoId, ref, sha } : { repoId, ref }));
  }
  payload.rev = rev;
  return payload;
}
