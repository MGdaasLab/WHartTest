/**
 * 前端能力位常量与冻结契约对齐（docs/PERMISSION-ACTIONS.md，波0 契约片的单一事实源）。
 *
 * 按钮显隐只认操作级点（`CAP`）：这里对着契约文档逐点核对——§2 冻结清单里的操作级点一个不多、一个不少，
 * 过渡别名（§3 的旧模块级点）不得混进能力位；别名只在「完整持有」时才由服务端双发，拿它做显隐会让
 * 只拿单个按钮新点的角色看不到入口。契约文档可用 WHARTTEST_DOCS_DIR 指到别处（与 contracts 的注册表解析同口径）。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { CAP, CAPABILITY_POINTS, holds, holdsAny } from '../src/host/capabilities.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const docsDir = process.env.WHARTTEST_DOCS_DIR ?? path.resolve(__dirname, '../../../docs');
const contract = fs.readFileSync(path.join(docsDir, '操作级权限清单.md'), 'utf8');

/** 取某个二级分节（`## N.` 到下一个 `## ` 之间）里表格指定列的反引号点名。 */
function backtickedInColumn(doc: string, sectionStart: string, column: number): string[] {
  const start = doc.indexOf('\n' + sectionStart);
  const end = doc.indexOf('\n## ', start + 1);
  assert.ok(start >= 0 && end > start, 'PERMISSION-ACTIONS.md 里找不到分节 ' + sectionStart);
  const points: string[] = [];
  for (const line of doc.slice(start, end).split('\n')) {
    if (!line.startsWith('|')) continue;
    const tokens = line.split('|')[column]?.match(/`[^`]+`/g) ?? [];
    points.push(...tokens.map((token) => token.slice(1, -1)));
  }
  return points;
}

const frozenPoints = backtickedInColumn(contract, '## 2.', 2);
const aliasPoints = backtickedInColumn(contract, '## 3.', 1);

test('契约文档可读：§2 冻结清单是 80 个操作级点，§3 列出过渡别名', () => {
  assert.equal(frozenPoints.length, 80);
  assert.equal(new Set(frozenPoints).size, 80, '冻结清单里的点不应重复');
  assert.ok(aliasPoints.length >= 13, '§3 应列出过渡别名');
});

test('CAPABILITY_POINTS 与冻结清单 §2 完全一致：不自创点、不漏点', () => {
  const ours = [...CAPABILITY_POINTS].sort();
  assert.deepEqual(ours, [...frozenPoints].sort());
  // 按资源分组只是排版：分组后的扁平顺序即注册表顺序，改点先改契约文档。
  assert.deepEqual([...CAPABILITY_POINTS], frozenPoints);
});

test('能力位里没有过渡别名：别名只在完整持有时才双发，不能作为按钮显隐的依据', () => {
  for (const alias of aliasPoints) {
    assert.equal(CAPABILITY_POINTS.includes(alias), false, alias + ' 是过渡别名，不应出现在 CAP');
  }
});

test('holds / holdsAny 只读传入的 can：任一持有即为真，空参 fail-closed，不自行推断', () => {
  const held = new Set(['node.view', 'node.exec']);
  const can = (flag: string) => held.has(flag);

  assert.equal(holds(can, CAP.node.view), true);
  assert.equal(holds(can, CAP.node.edit), false);
  assert.equal(holdsAny(can, CAP.node.view, CAP.node.create, CAP.node.edit, CAP.node.delete, CAP.node.exec), true);
  assert.equal(holdsAny(can, CAP.node.create, CAP.node.edit, CAP.node.delete), false);
  assert.equal(holdsAny(can), false, '一个点都不传恒为 false');
  // 管理类动作「蕴含 view」是服务端换算，前端不替它推断：只拿到 node.edit 时 can(node.view) 仍是 false。
  held.clear();
  held.add('node.edit');
  assert.equal(holds(can, CAP.node.view), false);
  assert.equal(holds(can, CAP.node.edit), true);
});
