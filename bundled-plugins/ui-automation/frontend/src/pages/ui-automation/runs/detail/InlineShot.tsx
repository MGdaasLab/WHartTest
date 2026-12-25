import { useEffect, useState } from 'react';
import { artifactDataUrl, errorMessage } from '../../../../api';
import { useHost } from '../../../../hooks/useHost';

/**
 * whart-ui 内嵌截图（旧 ui/runs.js whartUiInlineShotsHtml / fillWhartUiShot 的 React 版移植）：
 * 任务日志（输出）渲染之后直接铺图，免点「查看截图」按钮。每张一个 figure（占位 img +
 * 下方图注小字），挂载后异步 artifacts/get 拉 data URL 填 src；
 * 单图失败只换本图 ua-wu-shot-err 占位、不拖垮其它图；同一 img 保留 data-r-shot 标记，
 * 点击走宿主 showShot 灯箱放大。
 */

// artifactId → data URL 内存缓存：执行中详情 1s 轮询整块重渲染，避免同一截图反复 artifacts/get。
const wuShotCache = new Map<string, string>();

/** 测试专用：清空内嵌截图缓存（模块级缓存会跨用例残留）。 */
export function clearWhartUiShotCache(): void {
  wuShotCache.clear();
}

interface WuInlineShotProps {
  artifactId: string;
  /** 无图注时回落「查看截图」（旧口径 alt = name || copy.runViewShot）。 */
  alt: string;
  /** 图注（对得回步骤的是「步骤 N · 步骤描述」，否则是 screenshotNames 对应项）；为空不渲染空 figcaption。 */
  caption: string;
  onOpen: (artifactId: string) => void;
}

export function WuInlineShot({ artifactId, alt, caption, onOpen }: WuInlineShotProps) {
  const host = useHost();
  const [src, setSrc] = useState<string>(() => wuShotCache.get(artifactId) || '');
  const [error, setError] = useState('');

  useEffect(() => {
    let alive = true;
    setError('');
    const cached = wuShotCache.get(artifactId);
    if (cached) {
      setSrc(cached);
      return undefined;
    }
    setSrc('');
    void (async () => {
      try {
        // 复用既有 artifacts/get 调用方式（与 showShot 灯箱同口径）：mimeType + base64 拼 data URL。
        const url = await artifactDataUrl(artifactId);
        if (wuShotCache.size > 30) wuShotCache.clear();
        wuShotCache.set(artifactId, url);
        if (alive) setSrc(url);
      } catch (err) {
        // 单张失败只换本图占位错误文案，不拖垮其它图。
        if (alive) setError(errorMessage(err, host.lang));
      }
    })();
    return () => { alive = false; };
  }, [artifactId, host.lang]);

  if (error) {
    return (
      <figure className="ua-wu-shot ua-wu-shot--error">
        <div className="ua-wu-shot-err" role="alert">{error}</div>
      </figure>
    );
  }
  return (
    <figure className="ua-wu-shot">
      {/* 执行中逐秒轮询会不断补进新截图（WHTEST-2152）：data URL 未就绪时不渲染空 src 的
          img（浏览器按破损图占位、数据到达后整块跳一下），先给同尺寸的占位块，加载完
          一次成型，不再出现「空框 → 破图 → 成图」的闪烁。 */}
      {src ? (
        <img
          className="ua-wu-shot-img"
          src={src}
          alt={alt}
          data-r-shot={artifactId}
          onClick={() => onOpen(artifactId)}
        />
      ) : (
        <div className="ua-wu-shot-img ua-wu-shot-img--loading" aria-hidden="true" />
      )}
      {/* 图注单行省略（css）：title 补全文，等分后格子窄时悬停可看全（t-1392）。 */}
      {caption ? <figcaption className="ua-wu-shot-cap" title={caption}>{caption}</figcaption> : null}
    </figure>
  );
}
