import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import { HostProvider, useHost } from './useHost';

function Probe() {
  const host = useHost();
  if (!host.ready) return <div>等待宿主握手</div>;
  return <div>standalone-ready:{host.lang}</div>;
}

describe('useHost 独立运行与作用域副作用', () => {
  it('独立 pnpm dev（不在 iframe 里）不等桥握手，直接进入就绪态渲染内容，页面不再永久空白', async () => {
    // jsdom 里 window.parent === window，正是「独立 pnpm dev」的运行形态；
    // 修复前 ready 永远不会置真，页面只剩一块 100vh 的空白占位。
    render(
      <HostProvider>
        <Probe />
      </HostProvider>,
    );
    expect(await screen.findByText(/standalone-ready:zh/)).toBeTruthy();
  });

  it('updateScope 副作用在 useEffect 里，不在 useMemo 渲染期执行（模板反范式回归钉住）', () => {
    const source = readFileSync(resolve(process.cwd(), 'src/hooks/useHost.tsx'), 'utf8');
    expect(source).toMatch(/useEffect\(\(\) => \{\s*updateScope\(/);
    expect(source).not.toMatch(/useMemo\(\(\) => \{\s*updateScope\(/);
  });
});
