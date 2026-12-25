/// <reference types="vitest/config" />
import { cpSync, mkdirSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { defineConfig } from 'vite';
import type { Plugin } from 'vite';
import react from '@vitejs/plugin-react';

/**
 * Optional local iteration helper:
 *   WHARTTEST_PLUGIN_DEV_UI_TARGET=<installed plugin>/frontend/dist pnpm build --watch
 * The scaffold stays a normal Vite project when the variable is omitted.
 */
function syncLocalPluginUi(target?: string): Plugin {
  return {
    name: 'wharttest-plugin-ui-sync',
    apply: 'build',
    closeBundle() {
      if (!target?.trim()) return;
      const destination = resolve(target.trim());
      mkdirSync(destination, { recursive: true });
      cpSync(resolve(__dirname, 'dist'), destination, {
        recursive: true,
        force: true,
        filter: (source) => !source.endsWith('index.html'),
      });
      cpSync(
        resolve(__dirname, 'dist/index.html'),
        resolve(destination, 'index.html'),
        { force: true },
      );
      console.log(`[plugin-scaffold] synced UI assets -> ${destination}`);
    },
  };
}

export default defineConfig({
  plugins: [react(), syncLocalPluginUi(process.env.WHARTTEST_PLUGIN_DEV_UI_TARGET)],
  base: './',
  build: {
    outDir: 'dist',
    emptyOutDir: true,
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
