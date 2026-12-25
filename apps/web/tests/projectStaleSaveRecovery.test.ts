import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const dir = path.resolve(__dirname, '../src/pages/projects');
const api = fs.readFileSync(path.join(dir, 'ProjectsPage.api.ts'), 'utf8');
const page = fs.readFileSync(path.join(dir, 'ProjectsPage.tsx'), 'utf8');
const i18n = fs.readFileSync(path.join(dir, 'ProjectsPage.i18n.ts'), 'utf8');

// WHTEST-1478：创建项目后立刻配置插件 / 工具策略保存报「Project 'proj-…' not found in
// tenant 't-1'」——复现证明代码路径本身正常，故障来自服务重启 / 快照回放丢失后前端还
// 挂着过期项目行。产品级修复 = 404 project_not_found 映射双语可读提示 + 保存失败时自动
// 刷新项目列表（过期行消失），而不是回显服务端英文技术文案。
test('WHTEST-1478 describeError maps project_not_found to bilingual copy', () => {
  assert.match(api, /error\.code === 'project_not_found'\) return copy\.projectMissing/);
  assert.match(i18n, /projectMissing: '项目不存在或已被删除（可能因服务重启或被其他成员删除），项目列表已刷新，请重试。'/);
  assert.match(
    i18n,
    /projectMissing: 'Project not found or already deleted \(e\.g\. after a server restart or by another member\)\./,
  );
});

test('WHTEST-1478 save handlers refresh the stale list before rethrowing', () => {
  const handlers = ['updateProject', 'replaceMembers', 'updatePolicy'];
  for (const name of handlers) {
    const start = page.indexOf(`const ${name} = async`);
    assert.notEqual(start, -1, `${name} 必须存在`);
    const block = page.slice(start, page.indexOf('\n  };', start));
    assert.match(
      block,
      /err instanceof ApiError && err\.code === 'project_not_found'/,
      `${name} 必须识别 project_not_found`,
    );
    assert.match(block, /dropCachedProject\(id\)/, `${name} 必须清掉项目缓存`);
    assert.match(block, /await reload\(\)/, `${name} 必须刷新列表`);
    assert.match(block, /throw err/, `${name} 不吞错：抽屉仍展示映射后的提示`);
  }
});
