/**
 * Edge 给 input[type="password"] 自带原装「显示密码」眼睛（Chromium Edge 仍渲染 ::-ms-reveal），
 * 与各处组件自己的显隐钮（antd Input.Password、登录页 .login-eye、模型密钥的自定义眼睛）并排
 * 成两只（WHTEST-2618）。8 份共享 _ant.scss（宿主、五个插件、脚手架与 create-plugin 模板）各带
 * 同款规则把原装眼睛与清除按钮全局隐藏；任何一份回退，那个包里的密码框就重新出现双眼睛。
 * 这里逐份钉住：规则在、内容一致。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');

/** Every copy of the shared ant override: the host, the five bundled plugins, the scaffold and
 * the template create-plugin packages. */
const SHARED_ANT_SHEETS = [
  'apps/web/src/styles/_ant.scss',
  'bundled-plugins/api-testing/frontend/src/_ant.scss',
  'bundled-plugins/requirements/frontend/src/_ant.scss',
  'bundled-plugins/test-cases/frontend/src/_ant.scss',
  'bundled-plugins/ui-automation/frontend/src/_ant.scss',
  'bundled-plugins/voice-input/frontend/src/_ant.scss',
  'plugin-devkit/frontend-scaffold/src/_ant.scss',
  'plugin-devkit/create-plugin/templates/frontend/src/_ant.scss',
];

const REVEAL_SELECTOR = "input[type='password']::-ms-reveal";
const CLEAR_SELECTOR = "input[type='password']::-ms-clear";

for (const sheet of SHARED_ANT_SHEETS) {
  test(`${sheet}: Edge's native password reveal/clear buttons are hidden (WHTEST-2618)`, () => {
    const css = fs.readFileSync(path.join(repoRoot, sheet), 'utf8');

    const start = css.indexOf(REVEAL_SELECTOR);
    assert.notEqual(start, -1, '缺少隐藏 Edge 原装密码眼睛的规则');
    const braceOpen = css.indexOf('{', start);
    assert.notEqual(braceOpen, -1, '原装密码眼睛规则缺少规则块');
    let depth = 0;
    for (let i = braceOpen; i < css.length; i += 1) {
      if (css[i] === '{') depth += 1;
      else if (css[i] === '}') {
        depth -= 1;
        if (depth === 0) {
          const block = css.slice(start, i + 1);
          assert.match(block, /display:\s*none;/, '原装密码眼睛必须 display: none');
          assert.ok(block.includes(CLEAR_SELECTOR), '同一规则块应一并覆盖清除按钮 ::-ms-clear');
          return;
        }
      }
    }
    throw new Error('Unclosed CSS block for "' + REVEAL_SELECTOR + '"');
  });
}
