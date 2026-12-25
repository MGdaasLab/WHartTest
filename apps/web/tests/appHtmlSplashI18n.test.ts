import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';

const appHtml = fs.readFileSync(path.resolve(import.meta.dirname, '../app.html'), 'utf8');

// WHTEST-1546：启动屏加载态必须中英对称——aria-label 只能写死一种语言，
// 因此恢复 data-lang 双文案模式：role=status 的可访问名称来自实际显示的那条文案，
// 由首帧内联脚本写入的 data-language 属性驱动 CSS 切换。
test('splash screen loading status exposes symmetric zh/en copy via data-lang (WHTEST-1546)', () => {
  const status = appHtml.match(/<div class="app-boot-status" role="status">[\s\S]*?<\/div>/);
  assert.ok(status, '启动屏必须保留 role=status 加载态容器');
  assert.match(status[0], /<span class="loader-square-chase" aria-hidden="true"><\/span>/);
  assert.match(status[0], /<span class="app-boot-label" data-lang="zh">[^<]*<\/span>/);
  assert.match(status[0], /<span class="app-boot-label" data-lang="en">[^<]*<\/span>/);
  assert.doesNotMatch(appHtml, /aria-label="Loading"/, '不得用单一英文 aria-label 充当加载态名称');
  // 双文案必须是活标记：注释掉的 span 仍会被上面的正则命中，这里额外守住「status 区不含注释」。
  assert.doesNotMatch(status[0], /<!--/, '加载态文案不得以 HTML 注释形式下线');

  // 切换机制齐备：首帧内联脚本写入 data-language，CSS 按它显隐两条文案。
  assert.match(appHtml, /root\.setAttribute\("data-language", "en"\)/);
  assert.match(appHtml, /:root\[data-language="en"\] \.app-boot-label\[data-lang="zh"\]/);
  assert.match(appHtml, /:root\[data-language="en"\] \.app-boot-label\[data-lang="en"\]/);
});
