/**
 * 剪贴板写入叶子（lib/clipboard.ts）的回归（WHTEST-691：API 密钥新增后复制不生效；
 * WHTEST-947：版本详情与复制全部不生效）：安全上下文优先 Clipboard API；不可用或被拒时
 * 回落 execCommand——回落的临时 textarea 必须挂进非 inert 的子树：优先当前焦点所在的
 * 打开弹窗（叠放时就是最上面那个），否则按 DOM 顺序取最后一个打开的 <dialog>，没有弹窗
 * 才挂 body。模态弹窗打开时 body 其余部分是 inert，挂在 body 上选不中、复制不到明文，
 * 而且 execCommand 还会返回 true（静默失败）；用完即移除、焦点还给原控件，execCommand
 * 失败 / 抛错都如实报失败。node 里没有 DOM：用最小的 document / navigator / window 桩驱动，
 * 只验挂载点、选中、清理与焦点。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import { copyText } from '../src/lib/clipboard.ts';

class FakeHTMLElement {
  tagName: string;
  children: FakeHTMLElement[] = [];
  parent: FakeHTMLElement | null = null;
  value = '';
  style: Record<string, string> = {};
  attributes: Record<string, string> = {};
  selectCalls = 0;
  focusCalls: Array<{ preventScroll?: boolean }> = [];

  constructor(tagName: string) {
    this.tagName = tagName;
  }

  append(child: FakeHTMLElement): void {
    child.parent = this;
    this.children.push(child);
  }

  remove(): void {
    if (this.parent) {
      this.parent.children = this.parent.children.filter((item) => item !== this);
      this.parent = null;
    }
  }

  closest(selector: string): FakeHTMLElement | null {
    assert.equal(selector, 'dialog[open]');
    let node: FakeHTMLElement | null = this;
    while (node) {
      if (node.tagName === 'dialog') return node;
      node = node.parent;
    }
    return null;
  }

  select(): void {
    this.selectCalls += 1;
  }

  setAttribute(name: string, value: string): void {
    this.attributes[name] = value;
  }

  focus(options?: { preventScroll?: boolean }): void {
    this.focusCalls.push(options ?? {});
  }
}

interface ExecSnapshot {
  command: string;
  /** execCommand 那一刻每个临时 textarea 的挂载点、内容与选中次数。 */
  areas: Array<{ parent: FakeHTMLElement | null; value: string; selectCalls: number }>;
}

function installDomEnv(options: {
  secureContext: boolean;
  writeText?: (text: string) => Promise<void>;
  openDialogs?: FakeHTMLElement[];
  execCommand?: (command: string) => boolean;
  activeElement?: FakeHTMLElement | null;
}) {
  const originalWindow = (globalThis as Record<string, unknown>).window;
  const originalNavigator = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  const originalDocument = (globalThis as Record<string, unknown>).document;
  const originalHTMLElement = (globalThis as Record<string, unknown>).HTMLElement;

  const body = new FakeHTMLElement('body');
  const created: FakeHTMLElement[] = [];
  const execSnapshots: ExecSnapshot[] = [];
  const written: string[] = [];
  const dialogs = options.openDialogs ?? [];

  const fakeDocument = {
    body,
    activeElement: options.activeElement ?? null,
    createElement(tagName: string): FakeHTMLElement {
      const element = new FakeHTMLElement(tagName);
      created.push(element);
      return element;
    },
    querySelectorAll(selector: string): { length: number; item: (index: number) => FakeHTMLElement | null } {
      assert.equal(selector, 'dialog[open]');
      return { length: dialogs.length, item: (index: number) => dialogs[index] ?? null };
    },
    execCommand(command: string): boolean {
      execSnapshots.push({
        command,
        areas: created.map((element) => ({
          parent: element.parent,
          value: element.value,
          selectCalls: element.selectCalls,
        })),
      });
      return (options.execCommand ?? (() => true))(command);
    },
  };

  (globalThis as Record<string, unknown>).window = { isSecureContext: options.secureContext };
  Object.defineProperty(globalThis, 'navigator', {
    configurable: true,
    value: {
      clipboard: options.writeText
        ? {
            writeText: async (text: string) => {
              written.push(text);
              await options.writeText?.(text);
            },
          }
        : undefined,
    },
  });
  (globalThis as Record<string, unknown>).document = fakeDocument;
  (globalThis as Record<string, unknown>).HTMLElement = FakeHTMLElement;

  return {
    body,
    created,
    execSnapshots,
    written,
    restore(): void {
      if (originalWindow === undefined) delete (globalThis as Record<string, unknown>).window;
      else (globalThis as Record<string, unknown>).window = originalWindow;
      if (originalNavigator) Object.defineProperty(globalThis, 'navigator', originalNavigator);
      else delete (globalThis as Record<string, unknown>).navigator;
      if (originalDocument === undefined) delete (globalThis as Record<string, unknown>).document;
      else (globalThis as Record<string, unknown>).document = originalDocument;
      if (originalHTMLElement === undefined) delete (globalThis as Record<string, unknown>).HTMLElement;
      else (globalThis as Record<string, unknown>).HTMLElement = originalHTMLElement;
    },
  };
}

test('secure context copies via the Clipboard API without touching execCommand', async () => {
  const env = installDomEnv({ secureContext: true, writeText: async () => {} });
  try {
    assert.equal(await copyText('whtok-secret'), true);
    assert.deepEqual(env.written, ['whtok-secret']);
    assert.equal(env.execSnapshots.length, 0);
    assert.equal(env.created.length, 0, 'Clipboard API 成功时不建临时 textarea');
  } finally {
    env.restore();
  }
});

test('Clipboard API rejection falls back to execCommand and still reports success', async () => {
  const env = installDomEnv({
    secureContext: true,
    writeText: async () => {
      throw new Error('denied');
    },
  });
  try {
    assert.equal(await copyText('whtok-secret'), true);
    assert.equal(env.execSnapshots.length, 1);
    assert.equal(env.execSnapshots[0].command, 'copy');
    assert.equal(env.execSnapshots[0].areas[0].parent, env.body, '没有打开的弹窗时挂 body');
    assert.equal(env.execSnapshots[0].areas[0].value, 'whtok-secret');
  } finally {
    env.restore();
  }
});

test('WHTEST-691: inside an open modal dialog the fallback textarea mounts in the dialog, not the inert body', async () => {
  const dialog = new FakeHTMLElement('dialog');
  const button = new FakeHTMLElement('button');
  const env = installDomEnv({
    secureContext: false,
    openDialogs: [dialog],
    activeElement: button,
  });
  try {
    assert.equal(await copyText('whtok-secret'), true);
    assert.equal(env.execSnapshots.length, 1);
    const snapshot = env.execSnapshots[0];
    assert.equal(snapshot.command, 'copy');
    assert.equal(snapshot.areas.length, 1);
    assert.equal(snapshot.areas[0].parent, dialog, '模态弹窗打开时 body 是 inert 的，必须挂进弹窗');
    assert.notEqual(snapshot.areas[0].parent, env.body);
    assert.equal(snapshot.areas[0].value, 'whtok-secret');
    assert.ok(snapshot.areas[0].selectCalls >= 1, 'execCommand 前必须选中');
    // 用完即移除：明文不留进任何控件，弹窗与 body 都恢复干净。
    assert.equal(env.created[0].parent, null);
    assert.deepEqual(dialog.children, []);
    assert.deepEqual(env.body.children, []);
    // 焦点还给复制按钮（textarea 选中会抢焦点），且不滚动页面。
    assert.deepEqual(button.focusCalls, [{ preventScroll: true }]);
  } finally {
    env.restore();
  }
});

test('nested sibling dialogs: the textarea mounts in the last open dialog (the topmost, non-inert one)', async () => {
  const lower = new FakeHTMLElement('dialog');
  const topmost = new FakeHTMLElement('dialog');
  const env = installDomEnv({ secureContext: false, openDialogs: [lower, topmost] });
  try {
    assert.equal(await copyText('whtok-secret'), true);
    assert.equal(env.execSnapshots[0].areas[0].parent, topmost);
    assert.deepEqual(lower.children, []);
    assert.deepEqual(topmost.children, []);
  } finally {
    env.restore();
  }
});

test('a dialog that holds the focused copy button wins over DOM order', async () => {
  const later = new FakeHTMLElement('dialog');
  const focusedDialog = new FakeHTMLElement('dialog');
  const button = new FakeHTMLElement('button');
  focusedDialog.append(button);
  const env = installDomEnv({
    secureContext: false,
    openDialogs: [focusedDialog, later],
    activeElement: button,
  });
  try {
    assert.equal(await copyText('whtok-secret'), true);
    assert.equal(
      env.execSnapshots[0].areas[0].parent,
      focusedDialog,
      '叠放的弹窗以焦点所在的那个为准，不能盲取 DOM 里的最后一个',
    );
    assert.deepEqual(button.focusCalls, [{ preventScroll: true }]);
  } finally {
    env.restore();
  }
});

test('no open dialog: the textarea mounts in body and is removed afterwards', async () => {
  const env = installDomEnv({ secureContext: false });
  try {
    assert.equal(await copyText('whtok-secret'), true);
    assert.equal(env.execSnapshots[0].areas[0].parent, env.body);
    assert.equal(env.created[0].parent, null);
    assert.deepEqual(env.body.children, []);
  } finally {
    env.restore();
  }
});

test('execCommand returning false reports failure and still cleans up and restores focus', async () => {
  const dialog = new FakeHTMLElement('dialog');
  const button = new FakeHTMLElement('button');
  const env = installDomEnv({
    secureContext: false,
    openDialogs: [dialog],
    activeElement: button,
    execCommand: () => false,
  });
  try {
    assert.equal(await copyText('whtok-secret'), false);
    assert.equal(env.created[0].parent, null);
    assert.deepEqual(dialog.children, []);
    assert.deepEqual(button.focusCalls, [{ preventScroll: true }]);
  } finally {
    env.restore();
  }
});

test('execCommand throwing reports failure without leaking the textarea or the focus', async () => {
  const dialog = new FakeHTMLElement('dialog');
  const button = new FakeHTMLElement('button');
  const env = installDomEnv({
    secureContext: false,
    openDialogs: [dialog],
    activeElement: button,
    execCommand: () => {
      throw new Error('unsupported');
    },
  });
  try {
    assert.equal(await copyText('whtok-secret'), false);
    assert.equal(env.created[0].parent, null);
    assert.deepEqual(dialog.children, []);
    assert.deepEqual(button.focusCalls, [{ preventScroll: true }]);
  } finally {
    env.restore();
  }
});

test('no focused element: the fallback still copies and cleans up without crashing', async () => {
  const env = installDomEnv({ secureContext: false, activeElement: null });
  try {
    assert.equal(await copyText('whtok-secret'), true);
    assert.equal(env.created[0].parent, null);
    assert.deepEqual(env.body.children, []);
  } finally {
    env.restore();
  }
});
