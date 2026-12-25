/**
 * 版本控制页写请求失败后的处置（新建 / 编辑保存与行内动作共用：先按 HTTP 状态分类，404 / 409 再按错误码细分）：
 *
 * - 409：服务端的状态和弹窗打开那一刻不一样了（版本状态已变化、仓库地址被改、重名…）。弹窗保持打开并显示原因，
 *   同时立刻重拉一次版本列表——用户关掉弹窗看到的就是此刻的真实状态，不必自己找刷新入口。
 * - 409 version_stale（打开弹窗之后版本被别人改过）：与冲突同一类——弹窗保持打开、已填内容不丢、列表立刻重拉。
 *   编辑保存带了打开那一刻的 rev、库里已经不是它，或落库的条件写入撞上并发的改动；迁移（锁定 / 解锁 / 发布 / 归档）的条件写入撞上
 *   「仍是这个状态、只是被别人改过」也按这个码报（服务端重读这一行按真实原因分类）。另按 kind `stale` 给「载入最新内容」（用重拉到的
 *   最新版本重建表单）与「保留我的修改」（以最新修订号为基线、表单原样保留，再点保存即覆盖）；锁定核对与确认框换成它们自己的说法。
 *   绝不自动再存；重拉失败时弹窗里给「重试」。
 * - 404 repo_not_found：锚点里的仓库被解除关联了。与冲突同一类：弹窗保持打开（已填的版本号、备注、锚点选择不丢）、
 *   列表立刻重拉。原因由弹窗放在锚点字段下，并重取仓库列表——那个仓库从锚点表里消失，改完就能再存。
 * - 404 version_not_found：这个版本本身已经不在（被删）。继续操作不可能再成功：关闭弹窗、列表立刻重拉、给一条可读提示。
 * - 其它（校验、权限、网络、5xx，以及不知道什么不在了的 404）：只显示原因，不动列表——重拉既不会带来新信息，
 *   也只会再失败一次；不确定目标已不在时，不替用户丢掉已填的内容。
 *
 * 零依赖：只按错误对象上的 `status` 与 `code` 判断（ApiError 有这两个字段；行内错误没有 → 其它），便于 node:test 直接驱动。
 * 提示文案由调用方按 notice 的落点生成（弹窗内沿用 configErrorMessage；Toast 见 VersionsPage.copy.ts）。
 */

export type SaveFailureKind = 'conflict' | 'stale' | 'gone' | 'other';

export interface SaveFailurePlan {
  kind: SaveFailureKind;
  /** 关闭弹窗（目标已不在）。 */
  closeDialog: boolean;
  /** 立刻重拉版本列表（取消写成功事件留下的去抖）。 */
  refetch: boolean;
  /** 原因显示在哪里：弹窗内，或关闭弹窗后的一条 Toast。 */
  notice: 'dialog' | 'toast';
}

const CONFLICT: SaveFailurePlan = { kind: 'conflict', closeDialog: false, refetch: true, notice: 'dialog' };
const STALE: SaveFailurePlan = { kind: 'stale', closeDialog: false, refetch: true, notice: 'dialog' };
const GONE: SaveFailurePlan = { kind: 'gone', closeDialog: true, refetch: true, notice: 'toast' };
const OTHER: SaveFailurePlan = { kind: 'other', closeDialog: false, refetch: false, notice: 'dialog' };

function statusOf(error: unknown): number | undefined {
  if (typeof error !== 'object' || error === null) return undefined;
  const status = (error as { status?: unknown }).status;
  return typeof status === 'number' ? status : undefined;
}

function codeOf(error: unknown): string | undefined {
  if (typeof error !== 'object' || error === null) return undefined;
  const code = (error as { code?: unknown }).code;
  return typeof code === 'string' ? code : undefined;
}

export function planSaveFailure(error: unknown): SaveFailurePlan {
  const status = statusOf(error);
  const code = codeOf(error);
  if (status === 409) return code === 'version_stale' ? STALE : CONFLICT;
  if (status === 404) {
    if (code === 'version_not_found') return GONE;
    if (code === 'repo_not_found') return CONFLICT;
  }
  return OTHER;
}
