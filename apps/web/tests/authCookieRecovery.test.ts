import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const read = (rel: string): string => fs.readFileSync(path.join(webSrc, rel), 'utf8');

test('已有 HttpOnly cookie 时新标签页可直接恢复会话，不因缺少本地标记跳登录', () => {
  const auth = read('host/AuthProvider.tsx');
  assert.match(auth, /const \[initializing, setInitializing\] = useState\(\(\) => !getStoredSession\(\)\)/);
  assert.match(auth, /const sessionId = stored\?\.sessionId \|\| me\.sessionId/);
  assert.match(auth, /void refreshSession\(\);/);
  assert.doesNotMatch(auth, /if \(getStoredSession\(\)\) void refreshSession\(\)/);
  assert.match(auth, /sessionRef\.current \?\? stored/);

  const app = read('App.tsx');
  assert.match(app, /const \{ isAuthenticated, initializing \} = useAuth\(\)/);
  assert.match(app, /if \(initializing\) return;/);
  assert.match(app, /if \(initializing\) \{\s+return <PageLoading \/>;/);
});
