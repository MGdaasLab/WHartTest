import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const i18n = fs.readFileSync(
  path.resolve(__dirname, '../src/pages/projects/ProjectsPage.i18n.ts'),
  'utf8',
);

// WHTEST-1413：项目插件授权提示不再出现「不再默认继承平台插件」括号尾巴——
// 显式授权语义早已是默认口径，括号里的对比性描述只会造成误读（ONES 截图圈注）。
// WHTEST-1470 之后读写档位下线，提示语同步收敛为「勾选才启用」。
test('WHTEST-1413 plugin pane note drops the no-inheritance parenthetical (zh & en)', () => {
  assert.match(i18n, /note: '项目插件按下方显式授权生效：勾选才启用。'/);
  assert.doesNotMatch(i18n, /不再默认继承平台插件/);
  assert.doesNotMatch(i18n, /读写档位/);
  assert.match(
    i18n,
    /note: 'Project plugins take effect only via explicit grants below: enable per plugin\.',/,
  );
  assert.doesNotMatch(i18n, /no default inheritance from the platform/);
  assert.doesNotMatch(i18n, /configure read\/write per plugin/);
});
