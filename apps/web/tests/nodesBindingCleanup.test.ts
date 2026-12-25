import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { nodesCopy } from '../src/pages/nodes/Nodes.copy.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

function read(rel: string): string {
  return fs.readFileSync(path.join(webSrc, rel), 'utf8');
}

// WHTEST-1019：节点项目绑定下线后，NodesTabPane 组件与配套文案/类型不得残留导出
//（服务端 /projects/options 的 nodes 恒为空，挂回即坏）。
test('node project-binding UI leftovers are fully removed (WHTEST-1019)', () => {
  const panes = read('pages/projects/ProjectsPage.drawer.panes.tsx');
  assert.doesNotMatch(panes, /NodesTabPane/);
  assert.doesNotMatch(panes, /copy\.drawer\.nodes/);
  assert.doesNotMatch(panes, /allowedNodeIds/);

  const drawer = read('pages/projects/ProjectsPage.drawer.tsx');
  assert.doesNotMatch(drawer, /NodesTabPane/);

  const copySrc = read('pages/nodes/Nodes.copy.ts');
  assert.doesNotMatch(copySrc, /boundProjectsPrefix|unboundProject/);
  const typesSrc = read('pages/nodes/Nodes.types.ts');
  assert.doesNotMatch(typesSrc, /BoundProjectRef|boundProjects/);

  // 既有节点页文案不受影响：双语词典其余键保持完整。
  for (const lang of ['zh', 'en'] as const) {
    const copy = nodesCopy(lang);
    assert.ok(copy.title.length > 0);
    assert.ok(copy.emptyTitle.length > 0);
    assert.ok(!('boundProjectsPrefix' in copy));
    assert.ok(!('unboundProject' in copy));
  }
});
