/// <reference types="vitest/config" />
import { cpSync, mkdirSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { defineConfig } from 'vite';
import type { Plugin } from 'vite';
import react from '@vitejs/plugin-react';

/**
 * 本地联调专用：`WHARTTEST_PLUGIN_DEV_UI_TARGET` 指向后端已同步插件版本目录里的
 * `frontend/dist/`。`vite build --watch` 每次产出后把它覆盖过去，插件页刷新即可加载新资源；
 * 不设置该变量时保持普通构建，不写入任何运行时目录。
 */
function syncLocalPluginUi(target?: string): Plugin {
  return {
    name: 'wharttest-local-plugin-ui-sync',
    apply: 'build',
    closeBundle() {
      if (!target?.trim()) return;
      const destination = resolve(target.trim());
      mkdirSync(destination, { recursive: true });
      // Host watches ui/index.html as the sync-complete marker. Assets publish first,
      // then the final index publishes last, so reloads never race half-written files.
      cpSync(resolve(__dirname, 'dist'), destination, {
        recursive: true,
        force: true,
        filter: (source) => !source.endsWith('index.html'),
      });
      cpSync(resolve(__dirname, 'dist/index.html'), resolve(destination, 'index.html'), {
        force: true,
      });
      console.log(`[ui-automation] synced UI assets -> ${destination}`);
    },
  };
}

export default defineConfig({
  plugins: [
    react(),
    syncLocalPluginUi(process.env.WHARTTEST_PLUGIN_DEV_UI_TARGET),
  ],
  base: './',
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    // Local watch sync is for iteration only; skip minification so file saves become usable quickly.
    minify: process.env.WHARTTEST_PLUGIN_DEV_UI_TARGET ? false : 'esbuild',
    reportCompressedSize: false,
    rollupOptions: {
      output: {
        entryFileNames: 'assets/[name].[hash].js',
        chunkFileNames: 'assets/[name].[hash].js',
        assetFileNames: 'assets/[name].[hash].[ext]',
      },
    },
  },
  resolve: { alias: { '@': resolve(__dirname, 'src') } },
  test: {
    environment: 'jsdom',
    include: ['src/**/*.test.{ts,tsx}'],
    setupFiles: ['src/test/setup.ts'],
  },
});
