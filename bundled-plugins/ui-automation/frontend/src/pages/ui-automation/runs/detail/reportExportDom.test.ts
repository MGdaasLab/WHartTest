import { afterEach, describe, expect, it } from 'vitest';
import { installBridge, removeBridge } from '../../../../test/mockBridge';
import {
  base64ToUtf8,
  loadShotDataUrl,
  reportShotDeps,
  shotPlaceholderImage,
  utf8ByteLength,
} from './reportExportDom';
import { HOST_DOWNLOAD_MAX_BYTES } from './trace';

describe('reportExportDom（WHTEST-2238：截图字节与文本的转换、占位图）', () => {
  afterEach(() => removeBridge());

  it('base64ToUtf8 / utf8ByteLength：往返一致，按 UTF-8 字节计', () => {
    const text = '<html>执行详情 · RUN-1 🚀</html>';
    const base64 = Buffer.from(text, 'utf8').toString('base64');
    expect(base64ToUtf8(base64)).toBe(text);
    expect(utf8ByteLength('abc')).toBe(3);
    expect(utf8ByteLength('中文')).toBe(6);
    expect(utf8ByteLength(text)).toBe(Buffer.byteLength(text, 'utf8'));
  });

  it('loadShotDataUrl：按产物 MIME 拼 data URL；没有 dataBase64 回 null', async () => {
    const fixture = installBridge({
      handlers: {
        'artifacts/get': (payload: Record<string, unknown>) => {
          const artifactId = String(payload.artifactId || '');
          if (artifactId === 'art-png') {
            return { id: artifactId, mimeType: 'image/png', sizeBytes: 3, dataBase64: 'QUJD' };
          }
          if (artifactId === 'art-chunked') {
            return { id: artifactId, mimeType: 'image/png', sizeBytes: 9_000_000, chunked: true };
          }
          return { ok: false, code: 'not_found' };
        },
      },
    });
    expect(await loadShotDataUrl('art-png')).toBe('data:image/png;base64,QUJD');
    expect(await loadShotDataUrl('art-chunked')).toBeNull();
    expect(fixture.invoke.mock.calls[0]?.slice(0, 3)).toEqual([
      'artifacts/get',
      'GET',
      { artifactId: 'art-png' },
    ]);
  });

  it('reportShotDeps.load：取图抛错（not_found 等）兜成 null，不让整份导出失败', async () => {
    installBridge({ handlers: { 'artifacts/get': () => { throw new Error('boom'); } } });
    const deps = reportShotDeps('截图不可用');
    await expect(deps.load('art-x')).resolves.toBeNull();
    expect(deps.placeholder).toBe(shotPlaceholderImage('截图不可用'));
    expect(deps.thumb).toBeTypeOf('function');
  });

  it('占位图是 ASCII 的 SVG data URL：不含会撑破属性的裸引号 / 尖括号 / 井号，文案按 URL 编码', () => {
    const placeholder = shotPlaceholderImage('截图不可用 <&">');
    expect(placeholder.startsWith('data:image/svg+xml;charset=utf-8,')).toBe(true);
    // 文案先过 XML 转义再整体 URL 编码：解码后 SVG 文本节点里只有实体，没有裸的标记字符。
    const svg = decodeURIComponent(placeholder.slice('data:image/svg+xml;charset=utf-8,'.length));
    expect(svg).toContain('>截图不可用 &lt;&amp;&quot;&gt;</text>');
    // 整条 data URL 只有 URL 安全字符：放进 src="…" 不会截断属性，也不依赖 # 之后的片段语义。
    expect(placeholder).toMatch(/^data:image\/svg\+xml;charset=utf-8,[A-Za-z0-9\-_.!~*'()%]*$/);
  });

  it('占位图与其它缩略图同一宽高比（1440×900）', () => {
    const svg = decodeURIComponent(shotPlaceholderImage('x').split(',', 2)[1] || '');
    expect(svg).toContain('width="704" height="440" viewBox="0 0 704 440"');
    expect(svg).toContain('text-anchor="middle"');
  });

  it('宿主下载上限常量是 20 MiB（与 apps/web/src/host/pluginDownload.ts 同一口径）', () => {
    expect(HOST_DOWNLOAD_MAX_BYTES).toBe(20 * 1024 * 1024);
  });
});
