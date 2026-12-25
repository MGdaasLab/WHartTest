import assert from 'node:assert/strict';
import test from 'node:test';
import {
  decodeHtmlEntities,
  htmlNodesToText,
  isSafeHtmlHref,
  matchHtmlElementAt,
  parseSafeHtml,
  sanitizeHtmlAttrs,
} from '../src/pages/chat/chatHtml.ts';

test('parses whitelisted inline tags and void br into a node tree', () => {
  const nodes = parseSafeHtml('hello <b>world</b> and <br> next');
  assert.equal(nodes[0].kind, 'text');
  assert.equal(nodes[1].kind, 'element');
  assert.equal(nodes[1].tag, 'b');
  assert.equal(nodes[3].tag, 'br');
  assert.equal(htmlNodesToText(nodes).replace(/\n/g, ''), 'hello world and  next');
});

test('drops script/style/iframe连同内容，保留其余文本', () => {
  const nodes = parseSafeHtml('a<script>alert(1)</script>b<style>x{}</style>c<iframe src="evil"></iframe>d');
  assert.equal(htmlNodesToText(nodes), 'abcd');
});

test('non-whitelisted tags unwrap (keep children), img/object disappear', () => {
  const nodes = parseSafeHtml('<custom>keep</custom><img src=x onerror=alert(1)><object>gone</object>');
  assert.equal(htmlNodesToText(nodes), 'keep');
});

test('strips dangerous attributes and unsafe hrefs, keeps safe href', () => {
  const nodes = parseSafeHtml(
    '<a href="javascript:alert(1)" onclick="evil()" style="color:red" class="x" id="y">bad</a>' +
    '<a href="https://ok.example" title="t">ok</a><a href="/relative">rel</a>',
  );
  assert.deepEqual(nodes[0].attrs, {});
  assert.equal(nodes[1].attrs.href, 'https://ok.example');
  assert.equal(nodes[1].attrs.title, 't');
  assert.equal(nodes[2].attrs.href, '/relative');
});

test('sanitizeHtmlAttrs keeps only numeric colspan/rowspan and ol start', () => {
  assert.deepEqual(sanitizeHtmlAttrs('td', { colspan: '2', rowspan: '3', style: 'x' }), { colspan: '2', rowspan: '3' });
  assert.deepEqual(sanitizeHtmlAttrs('td', { colspan: 'abc' }), {});
  assert.deepEqual(sanitizeHtmlAttrs('td', { colspan: '99999' }), {});
  assert.deepEqual(sanitizeHtmlAttrs('ol', { start: '5', type: 'a' }), { start: '5', type: 'a' });
  assert.deepEqual(sanitizeHtmlAttrs('span', { style: 'position:fixed', onmouseover: 'x' }), {});
});

test('isSafeHtmlHref allows http/https/relative, rejects javascript/data', () => {
  assert.equal(isSafeHtmlHref('https://a.b'), true);
  assert.equal(isSafeHtmlHref('http://a.b'), true);
  assert.equal(isSafeHtmlHref('/x'), true);
  assert.equal(isSafeHtmlHref('javascript:alert(1)'), false);
  assert.equal(isSafeHtmlHref('data:text/html,x'), false);
  assert.equal(isSafeHtmlHref(''), false);
});

test('decodes safe entities but leaves unknown ones literal', () => {
  assert.equal(decodeHtmlEntities('&lt;b&gt; &amp; &#65; &#x42; &unknown;'), '<b> & A B &unknown;');
  // 解码出的 <b> 作为纯文本节点，不会被二次解析成元素
  const nodes = parseSafeHtml('&lt;script&gt;alert(1)&lt;/script&gt;');
  assert.equal(nodes.length, 1);
  assert.equal(nodes[0].kind, 'text');
  assert.equal(nodes[0].text, '<script>alert(1)</script>');
});

test('auto-closes unclosed tags (streaming friendly) and implicit p/li close', () => {
  const nodes = parseSafeHtml('<div><p>unclosed');
  assert.equal(nodes[0].tag, 'div');
  assert.equal(nodes[0].children[0].tag, 'p');
  const ps = parseSafeHtml('<p>a<p>b</p>');
  assert.equal(ps.length, 2);
  assert.equal(ps[0].tag, 'p');
  assert.equal(ps[1].tag, 'p');
});

test('table structure with colspan survives parsing', () => {
  const nodes = parseSafeHtml('<table><tr><td colspan="2">a<br>b</td></tr></table>');
  const table = nodes[0];
  assert.equal(table.tag, 'table');
  const td = table.children[0].children[0];
  assert.equal(td.tag, 'td');
  assert.equal(td.attrs.colspan, '2');
});

test('matchHtmlElementAt returns consumed end and skips dangerous inline', () => {
  const m = matchHtmlElementAt('x<b>y</b>z', 1);
  assert.ok(m);
  assert.equal(m.node.tag, 'b');
  assert.equal(m.end, 9); // 'x<b>y</b>' length
  const skip = matchHtmlElementAt('a<script>bad</script>b', 1);
  assert.ok(skip);
  assert.equal(skip.node, null);
  assert.equal(skip.end, 'a<script>bad</script>'.length);
  assert.equal(matchHtmlElementAt('a < b', 2), null);
});

test('depth and node caps bound pathological output', () => {
  const deep = '<div>'.repeat(200) + 'x' + '</div>'.repeat(200);
  const nodes = parseSafeHtml(deep);
  // 不抛错、有界
  assert.ok(nodes.length >= 1);
  const many = '<b>x</b>'.repeat(5000);
  const capped = parseSafeHtml(many);
  assert.ok(capped.length <= 4000);
});
