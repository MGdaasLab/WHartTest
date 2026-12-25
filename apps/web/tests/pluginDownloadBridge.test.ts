/**
 * `host.download`（插件页面经 T2 桥接导出文件）的回归。
 *
 * 插件页面在 `sandbox="allow-scripts"` 里不能自己触发下载，文件由宿主页面替它写盘。
 * 校验与限频都在零依赖叶子 `apps/web/src/host/pluginDownload.ts` 里，这里用 node --test 直接执行它，
 * 同时钉住 SDK 的白名单函数（只有清单里精确声明 `host.download` 才放行）与 `PluginIframe` 的接线顺序。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { getT2IframeSandboxAttr } from '../../../packages/ui-kit/src/index.ts';
import {
  isT2MethodAllowed,
  validateAndHandleT2Message,
} from '../../../packages/ui-plugin-sdk/src/iframe-bridge.ts';
import {
  DOWNLOAD_DANGEROUS_EXTENSIONS,
  DOWNLOAD_MAX_BYTES,
  DOWNLOAD_MAX_FILENAME_CHARS,
  DOWNLOAD_MIME_EXTENSIONS,
  DOWNLOAD_RATE_LIMIT,
  DOWNLOAD_RATE_WINDOW_MS,
  DOWNLOAD_REVOKE_DELAY_MS,
  PluginDownloadError,
  PluginDownloadRateLimiter,
  decodeDownloadBytes,
  preparePluginDownload,
  resolveDownloadMimeType,
  restorePluginDownloadErrorCode,
  sanitizeDownloadFilename,
  type PluginDownloadErrorCode,
} from '../src/host/pluginDownload.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '../../..');
const webSrc = path.resolve(__dirname, '../src');
const MIB = 1024 * 1024;
const XLSX_MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';
const DOCX_MIME = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document';

function rejectionCode(fn: () => unknown): PluginDownloadErrorCode {
  try {
    fn();
  } catch (err) {
    assert.ok(err instanceof PluginDownloadError, `expected PluginDownloadError, got ${String(err)}`);
    return err.code;
  }
  throw new Error('expected the call to throw PluginDownloadError');
}

function rejectionMessage(fn: () => unknown): string {
  try {
    fn();
  } catch (err) {
    assert.ok(err instanceof PluginDownloadError, `expected PluginDownloadError, got ${String(err)}`);
    return err.message;
  }
  throw new Error('expected the call to throw PluginDownloadError');
}

test('host.download 只认清单里的精确方法名：host:read / host:write / 其它作用域都不隐含它', () => {
  assert.equal(isT2MethodAllowed('host.download', ['host.download']), true);
  assert.equal(isT2MethodAllowed('host.download', ['host.context', 'host.download', 'plugin.invoke']), true);
  // 第三个参数（params）对它没有影响。
  assert.equal(isT2MethodAllowed('host.download', ['host.download'], { filename: 'a.csv' }), true);

  const notEnough = [
    [],
    ['host:read'],
    ['host:write'],
    ['host:ai'],
    ['host:audio'],
    ['audio:read'],
    ['ai:write'],
    ['plugin:read'],
    ['plugin:write'],
    ['store:read'],
    ['store:write'],
    ['data:store:read'],
    ['x:write'],
    ['host:download'],
    ['download:write'],
    ['host:*'],
    ['*download'],
    ['*'],
    // 精确匹配就是精确匹配：多一个空格、换个大小写、变个体裁复数都不算。
    ['host.download '],
    [' host.download'],
    ['HOST.DOWNLOAD'],
    ['host.downloads'],
  ];
  for (const allowlist of notEnough) {
    assert.equal(isT2MethodAllowed('host.download', allowlist), false, `must reject ${JSON.stringify(allowlist)}`);
  }
  // 反过来，声明了 host.download 也不会顺带放出别的方法。
  for (const method of ['host.downloads', 'host.download.csv', 'host.notify', 'host.plugin.setup', 'host.context']) {
    assert.equal(isT2MethodAllowed(method, ['host.download']), false, `must reject ${method}`);
  }

  // 其它宿主方法的作用域语义不变。
  assert.equal(isT2MethodAllowed('host.context', ['host:read']), true);
  assert.equal(isT2MethodAllowed('host.notify', ['host:write']), true);
  assert.equal(isT2MethodAllowed('host.ai.complete', ['host:write']), true);
  assert.equal(isT2MethodAllowed('host.plugin.setup', ['host:write']), false);
  assert.equal(isT2MethodAllowed('host.audio.start', ['host:write']), false);
  // 项目环境选项：精确名授权，host:read / project:read 不隐含。
  assert.equal(isT2MethodAllowed('host.project.environments', ['host.project.environments']), true);
  assert.equal(isT2MethodAllowed('host.project.environments', ['host:read', 'project:read']), false);
});

test('host.download 照常走桥的会话校验与白名单：没声明回 FORBIDDEN 且不进宿主处理器', async () => {
  const win = { tag: 'iframe-window' };
  const sessionToken = 'bridge-tok:nonce-1';
  const calls: Array<{ method: string; params: Record<string, unknown> }> = [];
  const hostHandler = async (method: string, params: Record<string, unknown>) => {
    calls.push({ method, params });
    return { ok: true };
  };
  const request = (data: Record<string, unknown>, apiAllowlist: string[]) =>
    validateAndHandleT2Message(
      { origin: 'null', source: win, data: { v: 2, kind: 'req', id: 'r-1', method: 'host.download', ...data } },
      { pluginId: 'com.acme.exporter', pluginOrigin: 'null', apiAllowlist, expectedSource: win, sessionToken, hostHandler },
    );
  const params = { filename: 'cases.csv', mimeType: 'text/csv', content: 'a,b\n' };

  // 只声明了 host:write：不放行，也不会去触发下载。
  for (const apiAllowlist of [['host:write'], ['host:read'], []]) {
    const reply = await request({ params, token: sessionToken }, apiAllowlist);
    assert.equal(reply?.ok, false);
    assert.equal(reply?.error?.code, 'FORBIDDEN');
  }
  assert.deepEqual(calls, []);

  // 没带或带错会话令牌，一样到不了宿主处理器（外链 entry、被吊销的桥都是这条路）。
  for (const token of [undefined, 'wrong-token']) {
    const reply = await request({ params, ...(token === undefined ? {} : { token }) }, ['host.download']);
    assert.equal(reply?.ok, false);
    assert.equal(reply?.error?.code, 'SESSION_MISMATCH');
  }
  assert.deepEqual(calls, []);

  // 精确声明 + 正确的令牌：进宿主处理器，params 原样交过去。
  const okReply = await request({ params, token: sessionToken }, ['host.download']);
  assert.deepEqual(okReply, { v: 2, kind: 'res', id: 'r-1', ok: true, result: { ok: true } });
  assert.deepEqual(calls, [{ method: 'host.download', params }]);
});

test('文件名清洗：去路径、去非法与不可见字符、折叠空白、去末尾的点；没有扩展名按 MIME 补', () => {
  const kept: Array<[unknown, string, string]> = [
    ['cases.csv', 'text/csv', 'cases.csv'],
    ['reports/2026/cases.csv', 'text/csv', 'cases.csv'],
    ['C:\\Users\\me\\cases.csv', 'text/csv', 'cases.csv'],
    ['..\\..\\etc\\passwd', 'text/plain', 'passwd.txt'],
    ['  用例  导出\t2026.csv  ', 'text/csv', '用例 导出 2026.csv'],
    ['a<b>:c"|d?e*.csv', 'text/csv', 'abcde.csv'],
    ['report\u0000\u001f\u007f.csv', 'text/csv', 'report.csv'],
    // 右到左覆盖 U+202E、零宽空格 U+200B：肉眼看不出来，会让磁盘上的名字与显示的不一致，去掉。
    ['invoice\u202Efdp.csv', 'text/csv', 'invoicefdp.csv'],
    ['report\u200B.csv', 'text/csv', 'report.csv'],
    // 末尾的点与空白在 Windows 上会被系统去掉，校验按落盘后的名字算。
    ['report.', 'text/csv', 'report.csv'],
    ['report. . .', 'text/csv', 'report.csv'],
    // 开头的点不算扩展名分隔符（`.gitignore` 是没有扩展名的隐藏文件）。
    ['.gitignore', 'text/plain', '.gitignore.txt'],
    ['数据导出', 'text/csv', '数据导出.csv'],
    ['README', 'text/markdown', 'README.md'],
    // 扩展名的大小写与正文原样保留。
    ['Report.XLSX', XLSX_MIME, 'Report.XLSX'],
  ];
  for (const [raw, mimeType, expected] of kept) {
    assert.equal(sanitizeDownloadFilename(raw, mimeType), expected, JSON.stringify(raw));
  }

  // 每一种认得的 MIME 都有自己的默认后缀（对照表的第一项）。
  for (const [mimeType, [defaultExtension]] of DOWNLOAD_MIME_EXTENSIONS) {
    assert.equal(sanitizeDownloadFilename('export', mimeType), `export.${defaultExtension}`, mimeType);
  }

  // 不是字符串，或者洗完什么都不剩：拒绝。
  for (const raw of [undefined, null, 42, {}, ['cases.csv'], '', '   ', '/', '\\', 'reports/', '.', '..', '...', ' . ', '<>:', '\u0000']) {
    assert.equal(rejectionCode(() => sanitizeDownloadFilename(raw, 'text/csv')), 'download_filename_invalid', String(raw));
  }
});

test('文件名长度：洗完之后（含补上的扩展名）最多 120 个码点，超了就拒绝而不是截断', () => {
  assert.equal(DOWNLOAD_MAX_FILENAME_CHARS, 120);
  assert.equal(sanitizeDownloadFilename('a'.repeat(116) + '.csv', 'text/csv').length, 120);
  assert.equal(rejectionCode(() => sanitizeDownloadFilename('a'.repeat(117) + '.csv', 'text/csv')), 'download_filename_invalid');
  // 补上默认扩展名之后才超的，同样拒绝：交出去的名字永远在上限内。
  assert.equal(sanitizeDownloadFilename('a'.repeat(116), 'text/csv').length, 120);
  assert.equal(rejectionCode(() => sanitizeDownloadFilename('a'.repeat(117), 'text/csv')), 'download_filename_invalid');
  // 按码点计：一个 emoji 算一个字符。
  assert.equal(sanitizeDownloadFilename('😀'.repeat(116) + '.txt', 'text/plain').length > 120, true);
  assert.equal([...sanitizeDownloadFilename('😀'.repeat(116) + '.txt', 'text/plain')].length, 120);
  assert.equal(rejectionCode(() => sanitizeDownloadFilename('😀'.repeat(117) + '.txt', 'text/plain')), 'download_filename_invalid');
});

test('危险扩展名一律拒绝：不分大小写，末尾加点 / 加空白 / 夹零宽字符 / 前面再套一层后缀都挡得住', () => {
  // 名单本身就是契约，少一个都不行。
  assert.deepEqual(
    [...DOWNLOAD_DANGEROUS_EXTENSIONS],
    ['exe', 'bat', 'cmd', 'com', 'msi', 'scr', 'js', 'mso', 'vbs', 'vbe', 'jse', 'ws', 'wsf', 'ps1', 'psm1', 'sh', 'hta', 'jar', 'lnk', 'reg', 'inf'],
  );
  for (const extension of DOWNLOAD_DANGEROUS_EXTENSIONS) {
    const upper = extension.toUpperCase();
    for (const name of [
      `report.${extension}`,
      `report.${upper}`,
      `REPORT.${extension}`,
      `report.${extension}.`,
      `report.${extension} `,
      `report.${extension}\u200B`,
      `report.csv.${extension}`,
      `导出.${extension}`,
    ]) {
      assert.equal(rejectionCode(() => sanitizeDownloadFilename(name, 'text/plain')), 'download_filename_invalid', name);
    }
  }

  // 与 MIME 对得上的扩展名照常放行（对照规则见下一个用例）。
  for (const [name, mimeType] of [
    ['report.pdf', 'application/pdf'],
    ['report.zip', 'application/zip'],
    ['report.xlsx', XLSX_MIME],
    ['report.xls', 'application/vnd.ms-excel'],
    ['report.html', 'text/html'],
    ['report.json', 'application/json'],
    ['report.md', 'text/markdown'],
    ['report.xml', 'application/xml'],
    ['report.txt', 'text/plain'],
    ['app.log', 'text/plain'],
    ['report.csv', 'text/csv'],
  ]) {
    assert.equal(sanitizeDownloadFilename(name, mimeType), name, name);
  }

  // 危险名单在对照表之后已经多余（没有任何一种 MIME 接受它们），留作纵深防御；两份名单不能悄悄重叠。
  for (const extension of DOWNLOAD_DANGEROUS_EXTENSIONS) {
    for (const [mimeType, accepted] of DOWNLOAD_MIME_EXTENSIONS) {
      assert.equal(accepted.includes(extension), false, `${mimeType} must not accept ${extension}`);
    }
  }

  // 危险扩展名的报错是静态文案：把规则（附完整名单）说清楚，但不回显插件给的文件名——文件名可能带业务信息。
  assert.equal(
    rejectionMessage(() => sanitizeDownloadFilename('内部项目-客户A-导出.exe', 'text/plain')),
    `filename must not end with a dangerous extension (${[...DOWNLOAD_DANGEROUS_EXTENSIONS].join(', ')})`,
  );
});

test('扩展名必须与声明的 MIME 对应：对照表之外的一律拒绝（不分大小写）；没有扩展名补该 MIME 的第一项', () => {
  // 对照表本身就是契约。
  assert.deepEqual([...DOWNLOAD_MIME_EXTENSIONS], [
    ['text/plain', ['txt', 'log']],
    ['text/csv', ['csv']],
    ['text/markdown', ['md', 'markdown']],
    ['text/html', ['html', 'htm']],
    ['application/json', ['json', 'jsonl', 'ndjson']],
    ['application/xml', ['xml']],
    ['text/xml', ['xml']],
    ['application/pdf', ['pdf']],
    ['application/zip', ['zip']],
    [XLSX_MIME, ['xlsx']],
    [DOCX_MIME, ['docx']],
    ['application/vnd.ms-excel', ['xls']],
  ]);

  // 每种 MIME 接受自己的全部扩展名（大写也行，正文原样保留），拒绝别的 MIME 的扩展名和表外的扩展名。
  const listedExtensions = [...new Set([...DOWNLOAD_MIME_EXTENSIONS.values()].flat())];
  // 旧版二进制 Word（.doc）与带宏的 Word（.docm）不在表里：放开的只有不含宏的 .docx。
  const foreignExtensions = ['dll', 'bin', 'yaml', 'ts', 'svg', 'doc', 'docm', 'json5', '3', 'gz'];
  for (const [mimeType, accepted] of DOWNLOAD_MIME_EXTENSIONS) {
    for (const extension of listedExtensions) {
      const sanitize = (): string => sanitizeDownloadFilename(`report.${extension}`, mimeType);
      if (accepted.includes(extension)) assert.equal(sanitize(), `report.${extension}`, `${mimeType} accepts .${extension}`);
      else assert.equal(rejectionCode(sanitize), 'download_filename_invalid', `${mimeType} rejects .${extension}`);
    }
    for (const extension of foreignExtensions) {
      // 大小写不改变结论：对照表比的是小写扩展名。
      for (const spelled of [extension, extension.toUpperCase()]) {
        const sanitize = (): string => sanitizeDownloadFilename(`report.${spelled}`, mimeType);
        assert.equal(rejectionCode(sanitize), 'download_filename_invalid', `${mimeType} rejects .${spelled}`);
      }
    }
    // 自己接受的扩展名大写也行，正文不被改写。
    for (const extension of accepted) {
      assert.equal(sanitizeDownloadFilename(`report.${extension.toUpperCase()}`, mimeType), `report.${extension.toUpperCase()}`);
    }
  }

  // 具体几种常见错配。
  assert.equal(rejectionCode(() => sanitizeDownloadFilename('evil.dll', 'text/plain')), 'download_filename_invalid');
  assert.equal(rejectionCode(() => sanitizeDownloadFilename('report.txt', 'text/csv')), 'download_filename_invalid');
  assert.equal(rejectionCode(() => sanitizeDownloadFilename('report.csv', 'text/plain')), 'download_filename_invalid');
  assert.equal(rejectionCode(() => sanitizeDownloadFilename('report.xlsx', 'application/vnd.ms-excel')), 'download_filename_invalid');
  // Word 只放开 .docx：声明成别的 MIME 不行，.docx 的 MIME 也不接受别的扩展名。
  assert.equal(rejectionCode(() => sanitizeDownloadFilename('需求规格说明书.docx', 'text/plain')), 'download_filename_invalid');
  assert.equal(rejectionCode(() => sanitizeDownloadFilename('需求规格说明书.docx', 'application/pdf')), 'download_filename_invalid');
  assert.equal(rejectionCode(() => sanitizeDownloadFilename('report.pdf', DOCX_MIME)), 'download_filename_invalid');
  assert.equal(rejectionCode(() => sanitizeDownloadFilename('report.doc', DOCX_MIME)), 'download_filename_invalid');
  assert.equal(rejectionCode(() => sanitizeDownloadFilename('report.docm', DOCX_MIME)), 'download_filename_invalid');
  // 没给 mimeType 就是纯文本：CSV 文件得自己声明 text/csv。
  assert.equal(rejectionCode(() => preparePluginDownload({ filename: 'report.csv', content: 'a\n' })), 'download_filename_invalid');

  // 没有扩展名：补该 MIME 的第一项。
  assert.equal(sanitizeDownloadFilename('report', 'application/json'), 'report.json');
  assert.equal(sanitizeDownloadFilename('report', XLSX_MIME), 'report.xlsx');
  assert.equal(sanitizeDownloadFilename('report', DOCX_MIME), 'report.docx');
  assert.equal(sanitizeDownloadFilename('report', 'application/vnd.ms-excel'), 'report.xls');
  assert.equal(sanitizeDownloadFilename('report', 'text/markdown'), 'report.md');

  // 大写扩展名照常通过，名字不被改写。
  assert.equal(sanitizeDownloadFilename('report.CSV', 'text/csv'), 'report.CSV');
  assert.equal(sanitizeDownloadFilename('report.Html', 'text/html'), 'report.Html');

  // 需求管理「下载原文」的 Word 文档（WHTEST-942）：文件名原样保留，字节一个不改地交给宿主写盘。
  const docxBytes = Uint8Array.from([0x50, 0x4b, 0x03, 0x04, 0x00, 0xff, 0x10, 0x00]);
  const docxExport = preparePluginDownload({
    filename: '用户中心 2.0 需求规格说明书.DOCX',
    mimeType: DOCX_MIME,
    contentBase64: Buffer.from(docxBytes).toString('base64'),
  });
  assert.equal(docxExport.filename, '用户中心 2.0 需求规格说明书.DOCX');
  assert.equal(docxExport.mimeType, DOCX_MIME);
  assert.deepEqual(docxExport.bytes, docxBytes);

  // MIME 参数先去掉再查表：插件导出 CSV 时最常见的就是这种写法。
  const fromCsv = preparePluginDownload({ filename: 'report.csv', mimeType: 'text/csv; charset=utf-8', content: 'a\n' });
  assert.equal(fromCsv.filename, 'report.csv');
  assert.equal(fromCsv.mimeType, 'text/csv');
  assert.equal(
    rejectionCode(() => preparePluginDownload({ filename: 'report.txt', mimeType: 'text/csv; charset=utf-8', content: 'a\n' })),
    'download_filename_invalid',
  );

  // 报错说清楚是哪个扩展名不被哪个 MIME 接受（附该 MIME 接受的清单）；扩展名是文件名里唯一会回显的部分。
  assert.equal(
    rejectionMessage(() => sanitizeDownloadFilename('report.txt', 'text/csv')),
    'filename extension "txt" is not accepted for text/csv; accepted: csv',
  );
  assert.equal(
    rejectionMessage(() => sanitizeDownloadFilename('evil.dll', 'text/plain')),
    'filename extension "dll" is not accepted for text/plain; accepted: txt, log',
  );
  // 不回显文件名正文。
  assert.equal(
    rejectionMessage(() => sanitizeDownloadFilename('内部项目-客户A.dll', 'text/plain')),
    'filename extension "dll" is not accepted for text/plain; accepted: txt, log',
  );
  // 扩展名再长也只留开头 20 个字符。
  const longExtension = rejectionMessage(() => sanitizeDownloadFilename(`report.${'x'.repeat(500)}`, 'text/plain'));
  assert.equal(longExtension, 'filename extension "xxxxxxxxxxxxxxxxxxxx…" is not accepted for text/plain; accepted: txt, log');
  // 回显的是清洗之后的扩展名：控制字符、不可见字符已经去掉，不会顺着报错进入插件的界面或日志。
  assert.equal(
    rejectionMessage(() => sanitizeDownloadFilename('report.d\u0000l\u200Bl', 'text/plain')),
    'filename extension "dll" is not accepted for text/plain; accepted: txt, log',
  );
});

test('MIME 只认白名单：去掉参数并转小写后比对，缺省 text/plain，其余一律拒绝', () => {
  assert.deepEqual(
    [...DOWNLOAD_MIME_EXTENSIONS.keys()],
    [
      'text/plain',
      'text/csv',
      'text/markdown',
      'text/html',
      'application/json',
      'application/xml',
      'text/xml',
      'application/pdf',
      'application/zip',
      'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
      'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
      'application/vnd.ms-excel',
    ],
  );
  for (const mimeType of DOWNLOAD_MIME_EXTENSIONS.keys()) {
    assert.equal(resolveDownloadMimeType(mimeType), mimeType, mimeType);
  }

  // `text/csv; charset=utf-8` 是插件导出 CSV 时最常见的写法。
  assert.equal(resolveDownloadMimeType('text/csv; charset=utf-8'), 'text/csv');
  assert.equal(resolveDownloadMimeType('  Text/CSV ; charset=UTF-8'), 'text/csv');
  assert.equal(resolveDownloadMimeType('text/html;charset=utf-8'), 'text/html');
  assert.equal(resolveDownloadMimeType('text/csv;'), 'text/csv');
  // 没给就是纯文本。
  assert.equal(resolveDownloadMimeType(undefined), 'text/plain');
  assert.equal(resolveDownloadMimeType(null), 'text/plain');
  assert.equal(resolveDownloadMimeType(''), 'text/plain');
  assert.equal(resolveDownloadMimeType('   '), 'text/plain');

  for (const raw of [
    'application/octet-stream',
    'text/javascript',
    'application/javascript',
    'text/x-python',
    'application/x-sh',
    'image/svg+xml',
    'text/html5',
    // Word 只放开 .docx 那一种 MIME：旧版二进制 .doc 与带宏的 .docm 不在白名单里。
    'application/msword',
    'application/vnd.ms-word.document.macroEnabled.12',
    'text/csvr',
    'xcsv',
    'csv',
    'text',
    'text/csv base64',
    'data:text/csv;base64,',
    123,
    true,
    {},
    ['text/csv'],
  ]) {
    assert.equal(rejectionCode(() => resolveDownloadMimeType(raw)), 'download_mime_not_allowed', String(raw));
  }
  // 错误消息只列白名单，不回显被拒的值（字符串与非字符串同一个说法）。
  const mimeMessage = `mimeType must be one of: ${[...DOWNLOAD_MIME_EXTENSIONS.keys()].join(', ')}`;
  assert.equal(rejectionMessage(() => resolveDownloadMimeType('application/octet-stream')), mimeMessage);
  assert.equal(rejectionMessage(() => resolveDownloadMimeType(123)), mimeMessage);

  // 认不出的 MIME 直接传给清洗函数：不会拿来补扩展名，也不放行任何文件名。
  assert.equal(rejectionCode(() => sanitizeDownloadFilename('export', 'application/octet-stream')), 'download_mime_not_allowed');
  assert.equal(rejectionCode(() => sanitizeDownloadFilename('export.csv', 'application/octet-stream')), 'download_mime_not_allowed');
});

test('内容二选一：contentBase64 与 content 同时给或都不给都拒绝；空串合法；显式 null 当没给', () => {
  const invalid = (params: Record<string, unknown>) => rejectionCode(() => decodeDownloadBytes(params));

  assert.equal(invalid({}), 'download_content_invalid');
  assert.equal(invalid({ filename: 'a.txt' }), 'download_content_invalid');
  assert.equal(
    invalid({ contentBase64: 'QUJD', content: 'ABC' }),
    'download_content_invalid',
  );
  assert.equal(invalid({ contentBase64: 123, content: 456 }), 'download_content_invalid');
  assert.equal(invalid({ contentBase64: 123 }), 'download_content_invalid');
  assert.equal(invalid({ content: 123 }), 'download_content_invalid');
  assert.equal(invalid({ contentBase64: {} }), 'download_content_invalid');
  assert.equal(invalid({ content: [] }), 'download_content_invalid');

  // 空文件是合法的导出结果。
  assert.deepEqual(decodeDownloadBytes({ content: '' }), new Uint8Array(0));
  assert.deepEqual(decodeDownloadBytes({ contentBase64: '' }), new Uint8Array(0));
  // JS 里常见的 `content: text ?? null`：显式 null 当没给。
  assert.deepEqual(decodeDownloadBytes({ content: null, contentBase64: 'QUJD' }), Uint8Array.from([65, 66, 67]));
  assert.deepEqual(decodeDownloadBytes({ contentBase64: null, content: 'ABC' }), Uint8Array.from([65, 66, 67]));
});

test('contentBase64 必须是标准 base64（带填充）：data URL 前缀、URL-safe 字母表、残缺的填充都拒绝；按行折开的合法', () => {
  const invalid = (contentBase64: unknown) => rejectionCode(() => decodeDownloadBytes({ contentBase64 }));

  for (const bad of [
    'A',
    'AAAA=',
    'QUJD====',
    '====',
    'not base64!',
    '=QUJ',
    'QU=J',
    'data:text/plain;base64,QUJD',
    '-_==',
    '_w==',
    'QUJD\u00a0',
  ]) {
    assert.equal(invalid(bad), 'download_content_invalid', String(bad));
  }

  assert.deepEqual(decodeDownloadBytes({ contentBase64: 'QUJD' }), Uint8Array.from([65, 66, 67]));
  assert.deepEqual(decodeDownloadBytes({ contentBase64: 'QQ==' }), Uint8Array.from([65]));
  assert.deepEqual(decodeDownloadBytes({ contentBase64: 'QUE=' }), Uint8Array.from([65, 65]));
  assert.deepEqual(decodeDownloadBytes({ contentBase64: '//8=' }), Uint8Array.from([255, 255]));
  // atob 认的空白（折行）不算内容。
  assert.deepEqual(decodeDownloadBytes({ contentBase64: 'QUJD\r\nREVG' }), Uint8Array.from([65, 66, 67, 68, 69, 70]));
  assert.deepEqual(decodeDownloadBytes({ contentBase64: 'QUJD REVG\tR0hJ\n' }), Uint8Array.from([65, 66, 67, 68, 69, 70, 71, 72, 73]));

  // 0x00–0xFF 全部字节原样还原，不破坏二进制内容。
  const allBytes = Buffer.alloc(256);
  for (let i = 0; i < 256; i += 1) allBytes[i] = i;
  assert.deepEqual(Buffer.from(decodeDownloadBytes({ contentBase64: allBytes.toString('base64') })), allBytes);

  // 超长或古怪的输入不改变报错：消息是静态文案，不含入参内容。
  const huge = `${'QUJD'.repeat(10_000)}!`;
  assert.equal(rejectionMessage(() => decodeDownloadBytes({ contentBase64: huge })), 'contentBase64 is not valid base64');
  assert.equal(
    rejectionMessage(() => decodeDownloadBytes({ contentBase64: 'QUJD\n\u0007\u202Esecret' })),
    'contentBase64 is not valid base64',
  );
});

test('content 按 UTF-8 编码：中文、emoji、BOM 都按字节原样落盘', () => {
  for (const text of ['编号,标题\n', '\ufeff编号,标题\r\n', '用例 ✓ 😀', 'a'.repeat(1000), '']) {
    assert.deepEqual(Buffer.from(decodeDownloadBytes({ content: text })), Buffer.from(text, 'utf8'), JSON.stringify(text.slice(0, 20)));
  }
});

test('大小上限 20 MiB：按解码后的字节数算，超一字节就拒绝；超限的 base64 根本不去解码', () => {
  assert.equal(DOWNLOAD_MAX_BYTES, 20 * MIB);

  // 正好 20 MiB：放行。
  const exactBytes = Buffer.alloc(DOWNLOAD_MAX_BYTES, 0x61);
  assert.equal(decodeDownloadBytes({ contentBase64: exactBytes.toString('base64') }).byteLength, DOWNLOAD_MAX_BYTES);
  assert.equal(decodeDownloadBytes({ content: 'a'.repeat(DOWNLOAD_MAX_BYTES) }).byteLength, DOWNLOAD_MAX_BYTES);

  // 多一个字节：拒绝。base64 长度还没过线，靠解码后的字节数挡。
  const oneOver = Buffer.alloc(DOWNLOAD_MAX_BYTES + 1, 0x61);
  assert.equal(
    rejectionCode(() => decodeDownloadBytes({ contentBase64: oneOver.toString('base64') })),
    'download_too_large',
  );
  assert.equal(rejectionCode(() => decodeDownloadBytes({ content: 'a'.repeat(DOWNLOAD_MAX_BYTES + 1) })), 'download_too_large');

  // 按字节而不是按字符算：7 × 1024 × 1024 个汉字只有七百多万个字符，却是两千二百多万字节。
  assert.equal(
    rejectionCode(() => decodeDownloadBytes({ content: '中'.repeat(7 * MIB) })),
    'download_too_large',
  );

  // base64 本身已经超过上限长度：不解码直接拒绝（解码会再分配一份同样大的内存）。
  const farOver = Buffer.alloc(DOWNLOAD_MAX_BYTES + 3, 0x61).toString('base64');
  const originalAtob = globalThis.atob;
  let atobCalls = 0;
  globalThis.atob = () => {
    atobCalls += 1;
    throw new Error('atob must not be called for oversized content');
  };
  try {
    assert.equal(rejectionCode(() => decodeDownloadBytes({ contentBase64: farOver })), 'download_too_large');
    assert.equal(atobCalls, 0);
    // 桩确实生效：没超限的照常走 atob（所以上面那次是「没去解码」，不是「没走到」）。
    assert.throws(() => decodeDownloadBytes({ contentBase64: 'QUJD' }), /atob must not be called/);
    assert.equal(atobCalls, 1);
  } finally {
    globalThis.atob = originalAtob;
  }
});

test('preparePluginDownload：清洗后的文件名 + 归一后的 MIME + 字节，三样一起交出去', () => {
  const fromText = preparePluginDownload({
    filename: 'reports/用例导出',
    mimeType: 'text/csv; charset=utf-8',
    content: '编号,标题\n',
  });
  assert.deepEqual(
    { filename: fromText.filename, mimeType: fromText.mimeType, text: Buffer.from(fromText.bytes).toString('utf8') },
    { filename: '用例导出.csv', mimeType: 'text/csv', text: '编号,标题\n' },
  );

  const csvWithBom = Buffer.from('\ufeff编号,标题\n', 'utf8');
  const fromBase64 = preparePluginDownload({
    filename: 'cases.csv',
    mimeType: 'text/csv',
    contentBase64: csvWithBom.toString('base64'),
  });
  assert.equal(fromBase64.filename, 'cases.csv');
  assert.equal(fromBase64.mimeType, 'text/csv');
  assert.deepEqual(Buffer.from(fromBase64.bytes), csvWithBom);

  // 任何一项不合法，整次都不产出。
  assert.equal(
    rejectionCode(() => preparePluginDownload({ filename: 'a.exe', mimeType: 'text/csv', contentBase64: 'QUJD' })),
    'download_filename_invalid',
  );
  assert.equal(
    rejectionCode(() => preparePluginDownload({ filename: 'a.csv', mimeType: 'application/octet-stream', contentBase64: 'QUJD' })),
    'download_mime_not_allowed',
  );
  assert.equal(
    rejectionCode(() => preparePluginDownload({ filename: 'a.csv', mimeType: 'text/csv' })),
    'download_content_invalid',
  );
});

test('限频：同一个 iframe 实例 60 秒滑动窗口内最多 20 次，实例之间互不影响', () => {
  assert.equal(DOWNLOAD_RATE_LIMIT, 20);
  assert.equal(DOWNLOAD_RATE_WINDOW_MS, 60_000);
  let now = 1_000;
  const limiter = new PluginDownloadRateLimiter({ now: () => now });

  for (let i = 0; i < 20; i += 1) limiter.acquire();
  assert.equal(rejectionCode(() => limiter.acquire()), 'download_rate_limited');
  // 再怎么连点也一样。
  assert.equal(rejectionCode(() => limiter.acquire()), 'download_rate_limited');

  // 差 1 毫秒满 60 秒：窗口里还是 20 次。
  now = 60_999;
  assert.equal(rejectionCode(() => limiter.acquire()), 'download_rate_limited');
  // 整 60 秒：最早那 20 次出窗。
  now = 61_000;
  limiter.acquire();
  for (let i = 0; i < 19; i += 1) limiter.acquire();
  assert.equal(rejectionCode(() => limiter.acquire()), 'download_rate_limited');

  // 滑动窗口，不是整分钟清零的固定桶：后 10 次还在窗内，就只放出前 10 次的名额。
  now = 10_000;
  const sliding = new PluginDownloadRateLimiter({ now: () => now });
  for (let i = 0; i < 10; i += 1) sliding.acquire();
  now = 40_000;
  for (let i = 0; i < 10; i += 1) sliding.acquire();
  assert.equal(rejectionCode(() => sliding.acquire()), 'download_rate_limited');
  now = 70_000;
  for (let i = 0; i < 10; i += 1) sliding.acquire();
  assert.equal(rejectionCode(() => sliding.acquire()), 'download_rate_limited');

  // 另一个 iframe 实例有自己的名额。
  const other = new PluginDownloadRateLimiter({ now: () => now });
  other.acquire();
  assert.equal(rejectionCode(() => sliding.acquire()), 'download_rate_limited');
});

test('PluginIframe 的 host.download 分支：先限频、再校验、最后触发下载；ObjectURL 延后释放；沙箱属性不变', () => {
  const iframeSrc = fs.readFileSync(path.join(webSrc, 'host/PluginIframe.tsx'), 'utf8');
  const branch = /if \(method === 'host\.download'\) \{([\s\S]*?)\r?\n {10}\}/.exec(iframeSrc);
  assert.ok(branch, 'PluginIframe 缺少 host.download 分支');
  const body = branch[1];
  const order = [
    /downloadLimiterRef\.current \?\?= new PluginDownloadRateLimiter\(\)/,
    /downloadLimiterRef\.current\.acquire\(\)/,
    /preparePluginDownload\(params\)/,
    /savePluginFile\(prepared\)/,
  ].map((pattern) => body.search(pattern));
  assert.ok(order.every((index) => index >= 0), `branch is missing a step:\n${body}`);
  assert.deepEqual([...order].sort((a, b) => a - b), order, 'must rate-limit first, then validate, then save');
  // 完全在宿主页面里处理，不走服务端。
  assert.doesNotMatch(body, /requestWithBridgeAuth|fetch\(|api\.request/);
  // 限频在调用本身上，不在结果上：一进分支就先占名额，中间没有任何条件判断。
  assert.match(
    body,
    /try \{\s*downloadLimiterRef\.current\.acquire\(\);\s*const prepared = preparePluginDownload\(params\);\s*return \{ ok: true, filename: prepared\.filename, bytes: savePluginFile\(prepared\) \};/,
  );
  // 只有 PluginDownloadError 的码会被记下来；DOM 之类的意外错误照旧留给桥记成 INTERNAL_ERROR。
  assert.match(
    body,
    /catch \(err\) \{\s*if \(err instanceof PluginDownloadError\) downloadFailure\.code = err\.code;\s*throw err;\s*\}/,
  );

  // 记录失败码的对象只属于这一次 RPC，应答发回插件之前把码补回去。
  assert.match(
    iframeSrc,
    /const downloadFailure: PluginDownloadFailure = \{\};[\s\S]{0,120}?const interopFailure: PluginInteropFailure = \{\};[\s\S]{0,240}?return validateAndHandleT2Message\(/,
  );
  assert.match(
    iframeSrc,
    /\)\.then\(\(reply\) =>\s*(?:restorePluginAiErrorCode\(\s*)?restorePluginInteropErrorCode\(\s*restorePluginDownloadErrorCode\(\s*(?:restorePluginFileUploadErrorCode\(reply, fileUploadFailure\),\s*)?downloadFailure,\s*\),\s*interopFailure,\s*\)(?:,\s*aiFailure,\s*\))?,?\s*\);/,
  );

  // 限频器跟着插件 iframe 实例走：重载、换令牌都不重置。
  assert.match(iframeSrc, /const downloadLimiterRef = useRef<PluginDownloadRateLimiter \| null>\(null\)/);
  assert.doesNotMatch(iframeSrc, /downloadLimiterRef\.current = null/);

  const save = /function savePluginFile\([\s\S]*?\r?\n\}/.exec(iframeSrc);
  assert.ok(save, 'PluginIframe 缺少 savePluginFile');
  const saveOrder = [
    /URL\.createObjectURL\(new Blob\(\[bytes\], \{ type: mimeType \}\)\)/,
    /anchor\.href = url/,
    /anchor\.download = filename/,
    /document\.body\.appendChild\(anchor\)/,
    /anchor\.click\(\)/,
    /anchor\.remove\(\)/,
    /window\.setTimeout\(\(\) => URL\.revokeObjectURL\(url\), DOWNLOAD_REVOKE_DELAY_MS\)/,
  ].map((pattern) => save[0].search(pattern));
  assert.ok(saveOrder.every((index) => index >= 0), `savePluginFile is missing a step:\n${save[0]}`);
  assert.deepEqual([...saveOrder].sort((a, b) => a - b), saveOrder, 'create → attach → click → detach → revoke later');
  // 立刻 revoke 会让部分浏览器下到空文件。
  assert.ok(DOWNLOAD_REVOKE_DELAY_MS > 0);

  // 让宿主替插件触发下载，靠的不是放宽沙箱。
  assert.equal(getT2IframeSandboxAttr(), 'allow-scripts');
  assert.match(iframeSrc, /sandbox=\{getT2IframeSandboxAttr\(\)\}/);
  assert.doesNotMatch(iframeSrc, /\ballow-downloads\b/);
});

test('失败码回到插件：桥把宿主处理器的错误一律记成 INTERNAL_ERROR，只有 PluginDownloadError 的码会被补回应答', async () => {
  const win = { tag: 'iframe-window' };
  const sessionToken = 'bridge-tok:nonce-2';
  const callBridge = (
    hostHandler: (method: string, params: Record<string, unknown>) => Promise<unknown>,
  ) =>
    validateAndHandleT2Message(
      {
        origin: 'null',
        source: win,
        data: { v: 2, kind: 'req', id: 'r-9', method: 'host.download', params: {}, token: sessionToken },
      },
      {
        pluginId: 'com.acme.exporter',
        pluginOrigin: 'null',
        apiAllowlist: ['host.download'],
        expectedSource: win,
        sessionToken,
        hostHandler,
      },
    );

  // SDK 的桥对宿主处理器抛出的任何错误都只回 INTERNAL_ERROR——这是现状，别的宿主方法依赖它，所以没有动它。
  const replyFromBridge = await callBridge(async () => {
    throw new PluginDownloadError('download_too_large', 'content exceeds the 20 MiB limit');
  });
  assert.equal(replyFromBridge?.ok, false);
  assert.equal(replyFromBridge?.error?.code, 'INTERNAL_ERROR');

  // 补回之后，插件端 err.code 就是具体的码，消息不变，原应答对象不被改动。
  const repaired = restorePluginDownloadErrorCode(replyFromBridge, { code: 'download_too_large' });
  assert.deepEqual(repaired, {
    v: 2,
    kind: 'res',
    id: 'r-9',
    ok: false,
    error: { code: 'download_too_large', message: 'content exceeds the 20 MiB limit' },
  });
  assert.equal(replyFromBridge?.error?.code, 'INTERNAL_ERROR');

  // 没记到码（意外错误、或根本没进 download 分支）：原样交回，同一个对象。
  assert.equal(restorePluginDownloadErrorCode(replyFromBridge, {}), replyFromBridge);

  // 宿主处理器抛的普通错误（DOM 之类）：插件看到的仍是 INTERNAL_ERROR，消息照桥的规则原样带出。
  const plainReply = await callBridge(async () => {
    throw new Error('boom');
  });
  assert.equal(plainReply?.error?.code, 'INTERNAL_ERROR');
  assert.equal(plainReply?.error?.message, 'boom');
  assert.equal(restorePluginDownloadErrorCode(plainReply, {}), plainReply);

  // 成功应答与空应答不受影响。
  const okReply = { v: 2 as const, kind: 'res' as const, id: 'r-10', ok: true, result: { ok: true, filename: 'a.csv', bytes: 2 } };
  assert.equal(restorePluginDownloadErrorCode(okReply, { code: 'download_rate_limited' }), okReply);
  assert.equal(restorePluginDownloadErrorCode(null, { code: 'download_rate_limited' }), null);
});

test('契约文档写明 host.download 的声明方式与错误码', () => {
  const contractDoc = fs.readFileSync(path.join(repoRoot, 'docs/前端插件契约.md'), 'utf8');
  const start = contractDoc.indexOf('`host.download`');
  assert.ok(start >= 0, 'FRONTEND-PLUGIN-CONTRACT.md §5 没有 host.download');
  const section = contractDoc.slice(start);
  for (const token of [
    'host.download',
    'client.apiAllowlist',
    'contentBase64',
    'download_filename_invalid',
    'download_mime_not_allowed',
    'download_content_invalid',
    'download_too_large',
    'download_rate_limited',
  ]) {
    assert.ok(section.includes(token), `contract is missing ${token}`);
  }
});
