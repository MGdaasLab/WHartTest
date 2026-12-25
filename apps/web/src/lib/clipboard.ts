/**
 * 剪贴板写入（零依赖叶子，全前端唯一实现）：优先 Clipboard API，不可用或失败时回落
 * `execCommand('copy')`。内网 http 下 `window.isSecureContext` 为假、`navigator.clipboard`
 * 不可用，回落是必需的；回落用透明 textarea，不把明文留进任何输入控件，用完即移除。
 *
 * 回落的 textarea 必须落在非 inert 的子树里：模态弹窗打开时 body 其余部分是 inert，
 * 挂在 body 上 `select()` 与 `execCommand` 会「返回 true 但剪贴板没有任何变化」——静默失败
 * （WHTEST-691 API 密钥、WHTEST-947 版本详情与复制全部）。所以优先挂进「当前焦点所在的
 * 打开弹窗」（叠放时就是最上面那个），焦点不在弹窗里再按 DOM 顺序取最后一个打开的
 * <dialog>，都没有才挂 body。
 */
export async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    /* 继续走回落 */
  }
  return legacyCopy(text);
}

function legacyCopy(text: string): boolean {
  const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  let area: HTMLTextAreaElement | null = null;
  try {
    area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.opacity = '0';
    copyHost(previousFocus).append(area);
    area.select();
    return document.execCommand('copy');
  } catch {
    return false;
  } finally {
    area?.remove();
    previousFocus?.focus({ preventScroll: true });
  }
}

/** 非 inert 的挂载点：焦点所在弹窗 > 最后一个打开的弹窗 > body。 */
function copyHost(focused: HTMLElement | null): Element {
  const inDialog = focused?.closest('dialog[open]');
  if (inDialog) return inDialog;
  const dialogs = document.querySelectorAll('dialog[open]');
  return dialogs.item(dialogs.length - 1) ?? document.body;
}
