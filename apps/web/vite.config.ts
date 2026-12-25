import { existsSync } from 'node:fs';
import { resolveDevPort } from './vite.devPort.ts';
import { fileURLToPath, URL } from 'node:url';
import { defineConfig, type Plugin } from 'vite';

/**
 * 本地插件 UI 热更新：bundled-plugin 的 build --watch 会把产物同步到运行时插件目录。
 * Vite dev server 监听该目录；一次同步完成后让宿主整页刷新，iframe 自然加载最新资源。
 * 生产构建不启用；设 WHARTTEST_PLUGIN_UI_WATCH=off 可关闭，设为路径可只监听某个插件目录。
 */
function pluginUiHotReload(): Plugin {
  return {
    name: 'wharttest-plugin-ui-hot-reload',
    apply: 'serve',
    configureServer(server) {
      const configuredRoot = process.env.WHARTTEST_PLUGIN_UI_WATCH;
      if (configuredRoot === 'off') return;
      const watchRoot = configuredRoot || fileURLToPath(new URL('../../data/storage/plugins', import.meta.url));
      if (!existsSync(watchRoot)) return;

      let reloadTimer: NodeJS.Timeout | undefined;
      const scheduleReload = () => {
        if (reloadTimer) clearTimeout(reloadTimer);
        reloadTimer = setTimeout(() => {
          reloadTimer = undefined;
          server.ws.send({ type: 'full-reload' });
        }, 150);
      };

      const normalizedRoot = watchRoot.replace(/[\\/]+$/, '');
      void server.watcher.add(`${normalizedRoot}/**/ui/index.html`);
      void server.watcher.add(`${normalizedRoot}/**/frontend/dist/index.html`);
      // 只认「插件入口产物」这一类事件（bundled-plugin 的 ui/index.html 同步完成标记与
      // frontend/dist 构建产物）；vite dev 的 watcher 会收到全部源码 / 依赖 / 运行时目录
      // 事件，一律忽略，避免无关写入（日志、缓存、插件数据）触发整页刷新。
      const rootPrefix = normalizedRoot.replace(/\\/g, '/');
      const isSyncMarker = (file: string) => {
        const normalized = file.replace(/\\/g, '/');
        return (
          normalized.startsWith(`${rootPrefix}/`) &&
          (/\/ui\/index\.html$/.test(normalized) ||
            /\/frontend\/dist\/index\.html$/.test(normalized))
        );
      };
      server.watcher.on('change', (file) => {
        if (isSyncMarker(file)) scheduleReload();
      });
      server.watcher.on('add', (file) => {
        if (isSyncMarker(file)) scheduleReload();
      });
    },
  };
}

/**
 * dev server 的 SPA 入口回落：入口文件是 app.html（不是 index.html），
 * 而生产环境由 app.py 把 /app/* 回落成 app.html。这里给 vite dev 补同样的行为，
 * 让 /app、/app/settings/skills 这类深链在热更新调试时也能直接打开/刷新。
 */
function appHtmlFallback(): Plugin {
  return {
    name: 'wharttest-app-html-fallback',
    apply: 'serve',
    configureServer(server) {
      server.middlewares.use((req, _res, next) => {
        const [path = ''] = (req.url ?? '').split('?');
        const isFileRequest = /\.[A-Za-z0-9]+$/.test(path);
        const isToolingPath = path.startsWith('/app/@') || path.startsWith('/app/node_modules');
        if (path.startsWith('/app') && !isFileRequest && !isToolingPath && path !== '/app/app.html') {
          req.url = '/app/app.html';
        }
        next();
      });
    },
  };
}

/**
 * React 工作台构建配置（React 是唯一前端入口，旧静态页 apps/web/pages、apps/web/assets 已移除）：
 * - 入口 apps/web/app.html；
 * - base 固定 /app/，产物落 apps/web/dist，由 app.py 在 /app 下托管并做 SPA 回落；
 * - 设计 token（src/styles/_theme.scss）与 logo（src/assets/logo.svg）均随 bundle 输出。
 */

/** dev server 默认只监听本机回环（README「开发模式」口径）；局域网联调用 pnpm -C apps/web run dev:lan 或设 WHARTTEST_DEV_HOST；端口可用 WHARTTEST_DEV_PORT 覆盖（非法值回落默认 5174 并告警）。 */
const devHost = process.env.WHARTTEST_DEV_HOST || '127.0.0.1';
const devPort = resolveDevPort(process.env.WHARTTEST_DEV_PORT);
/** /api 与 /mcp 默认代理到本机控制面（AGENTS.md 常用命令的 8080）；联调远端环境用 WHARTTEST_API_TARGET 覆盖（WHTEST-1428：默认值不得指向共享 QA 环境）。 */
const apiTarget = process.env.WHARTTEST_API_TARGET || 'http://127.0.0.1:8080';

export default defineConfig({
  base: '/app/',
  plugins: [appHtmlFallback(), pluginUiHotReload()],
  resolve: {
    alias: {
      '@wharttest/ui-kit': fileURLToPath(
        new URL('../../packages/ui-kit/src/index.ts', import.meta.url),
      ),
      '@wharttest/ui-plugin-sdk': fileURLToPath(
        new URL('../../packages/ui-plugin-sdk/src/index.ts', import.meta.url),
      ),
    },
  },
  css: {
    preprocessorOptions: {
      // Vite 默认 modern compiler 在当前 Windows + sass-embedded 组合下会返回损坏响应；
      // dev 显式退回 legacy API 可稳定编译，同时关闭 legacy JS API 弃用告警。
      scss: {
        api: 'legacy',
        silenceDeprecations: ['legacy-js-api'],
      },
    },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    rollupOptions: {
      input: {
        app: fileURLToPath(new URL('./app.html', import.meta.url)),
      },
    },
  },
  server: {
    host: devHost,
    port: devPort,
    proxy: {
      '/api': {
        target: apiTarget,
        changeOrigin: true,
      },
      '/mcp': {
        target: apiTarget,
        changeOrigin: true,
      },
    },
  },
});
