import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { clearAccountScopedState, onAccountCleared } from '../src/host/accountScope.ts';
import {
  clearChatReturnPath,
  getChatReturnPath,
  isChatRoutePath,
  isReturnableAppPath,
  rememberChatReturnPath,
} from '../src/pages/chat/chatReturnTarget.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

function withMockSessionStorage(run: (store: Map<string, string>) => void) {
  const store = new Map<string, string>();
  const prevWindow = globalThis.window;
  Object.defineProperty(globalThis, 'window', {
    configurable: true,
    value: {
      sessionStorage: {
        getItem: (key: string) => store.get(key) ?? null,
        setItem: (key: string, value: string) => {
          store.set(key, value);
        },
        removeItem: (key: string) => {
          store.delete(key);
        },
      },
    },
  });
  try {
    clearChatReturnPath();
    run(store);
  } finally {
    clearChatReturnPath();
    if (prevWindow === undefined) {
      delete (globalThis as { window?: unknown }).window;
    } else {
      Object.defineProperty(globalThis, 'window', { configurable: true, value: prevWindow });
    }
  }
}

test('isChatRoutePath identifies /chat and legacy /langgraph-chat routes', () => {
  assert.equal(isChatRoutePath('/app/chat'), true);
  assert.equal(isChatRoutePath('/app/chat?session=s1'), true);
  assert.equal(isChatRoutePath('/chat'), true);
  assert.equal(isChatRoutePath('/app/langgraph-chat'), true);
  assert.equal(isChatRoutePath('/app/langgraph-chat/sessions'), true);
  assert.equal(isChatRoutePath('/app/projects'), false);
  assert.equal(isChatRoutePath('/app/projects/demo/overview'), false);
});

test('isReturnableAppPath rejects chat, login, and external URLs', () => {
  assert.equal(isReturnableAppPath('/app/projects/demo/p/requirements?doc=1'), true);
  assert.equal(isReturnableAppPath('/settings/models'), true);
  assert.equal(isReturnableAppPath('/app/chat'), false);
  assert.equal(isReturnableAppPath('/app/langgraph-chat'), false);
  assert.equal(isReturnableAppPath('/app/login'), false);
  assert.equal(isReturnableAppPath('https://evil.example/phish'), false);
  assert.equal(isReturnableAppPath('//evil.example/phish'), false);
  assert.equal(isReturnableAppPath('javascript:alert(1)'), false);
  assert.equal(isReturnableAppPath(''), false);
});

test('rememberChatReturnPath keeps last non-chat path with query and survives reload via sessionStorage', () => {
  withMockSessionStorage((store) => {
    assert.equal(getChatReturnPath(), '/app/projects');

    assert.equal(rememberChatReturnPath('/app/projects/proj-1/p/requirements?doc=9'), true);
    assert.equal(getChatReturnPath(), '/app/projects/proj-1/p/requirements?doc=9');
    assert.equal(store.get('wharttest.chat.returnTo'), '/app/projects/proj-1/p/requirements?doc=9');

    // Entering full chat or hitting login must not overwrite the saved return target.
    assert.equal(rememberChatReturnPath('/app/chat?session=abc'), false);
    assert.equal(rememberChatReturnPath('/app/login'), false);
    assert.equal(getChatReturnPath(), '/app/projects/proj-1/p/requirements?doc=9');

    // Moving to another page later updates the return target.
    assert.equal(rememberChatReturnPath('/app/settings/models'), true);
    assert.equal(getChatReturnPath(), '/app/settings/models');
  });
});

test('AppShell registers clearChatReturnPath with accountScope and ChatPage wires onBack', () => {
  const appShell = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');
  assert.match(appShell, /onAccountCleared\(\s*clearChatReturnPath,?\s*\)/);
  assert.match(appShell, /rememberChatReturnPath\(path\)/);

  const chatPage = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatPage.tsx'), 'utf8');
  assert.match(chatPage, /onBack=\{\(\) => navigate\(getChatReturnPath\(\)\)\}/);

  withMockSessionStorage((store) => {
    const off = onAccountCleared(clearChatReturnPath);
    try {
      rememberChatReturnPath('/app/projects/secret-proj/overview');
      assert.equal(getChatReturnPath(), '/app/projects/secret-proj/overview');
      assert.ok(store.has('wharttest.chat.returnTo'));

      clearAccountScopedState();
      assert.equal(store.has('wharttest.chat.returnTo'), false);
      assert.equal(getChatReturnPath(), '/app/projects');
    } finally {
      off();
    }
  });
});
