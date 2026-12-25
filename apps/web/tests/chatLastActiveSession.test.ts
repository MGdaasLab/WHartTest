import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  LAST_ACTIVE_SESSION_STORAGE_KEY,
  loadLastActiveSessionId,
  saveLastActiveSessionId,
  type LastActiveSessionStorage,
} from '../src/pages/chat/chatLastActiveSession.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

function memoryStorage(): LastActiveSessionStorage & { dump(): Map<string, string> } {
  const store = new Map<string, string>();
  return {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => {
      store.set(key, value);
    },
    removeItem: (key: string) => {
      store.delete(key);
    },
    dump: () => store,
  };
}

test('WHTEST-994: 保存后重新加载（模拟整页刷新）能恢复最近活跃会话', () => {
  const storage = memoryStorage();
  saveLastActiveSessionId('cs-topic-994', storage);
  assert.equal(storage.dump().get(LAST_ACTIVE_SESSION_STORAGE_KEY), 'cs-topic-994');
  // 模拟刷新：新的读取方从同一存储恢复。
  assert.equal(loadLastActiveSessionId(storage), 'cs-topic-994');
});

test('WHTEST-994: null / 空串 / 纯空白清除记录', () => {
  const storage = memoryStorage();
  saveLastActiveSessionId('cs-1', storage);
  saveLastActiveSessionId(null, storage);
  assert.equal(storage.dump().has(LAST_ACTIVE_SESSION_STORAGE_KEY), false);
  assert.equal(loadLastActiveSessionId(storage), null);

  saveLastActiveSessionId('cs-1', storage);
  saveLastActiveSessionId('   ', storage);
  assert.equal(loadLastActiveSessionId(storage), null);
});

test('WHTEST-994: 无存储环境（node / SSR）按无记录处理，不抛', () => {
  assert.equal(loadLastActiveSessionId(null), null);
  assert.doesNotThrow(() => saveLastActiveSessionId('cs-1', null));
});

test('WHTEST-994: 存储抛错（隐私模式 / 站点数据被禁）时静默降级', () => {
  const hostile: LastActiveSessionStorage = {
    getItem: () => {
      throw new Error('storage denied');
    },
    setItem: () => {
      throw new Error('storage denied');
    },
    removeItem: () => {
      throw new Error('storage denied');
    },
  };
  assert.equal(loadLastActiveSessionId(hostile), null);
  assert.doesNotThrow(() => saveLastActiveSessionId('cs-1', hostile));
  assert.doesNotThrow(() => saveLastActiveSessionId(null, hostile));
});

test('WHTEST-994: ChatStreamStore 从叶子模块恢复、且所有写入都经持久化 setter', () => {
  const src = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatStreamStore.ts'), 'utf8');
  assert.match(src, /from '\.\/chatLastActiveSession'/);
  // 字段初始化即从 localStorage 恢复（整页刷新后内存为空的唯一补救点）。
  assert.match(src, /private lastActiveSessionId: string \| null = loadLastActiveSessionId\(\);/);
  // 直接赋值只允许出现在 setLastActiveSessionId 内部，其余写入点（删除会话 / 账号清理 /
  // 新建会话 / 发送 / 审批续跑）都必须走会持久化的 setter。
  const directWrites = src.match(/this\.lastActiveSessionId =(?!=)/g) ?? [];
  assert.equal(directWrites.length, 1, 'only setLastActiveSessionId may assign the field directly');
  assert.match(src, /saveLastActiveSessionId\(sessionId\);/);
});