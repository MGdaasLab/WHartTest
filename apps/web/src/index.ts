/**
 * `@wharttest/web` 包入口：宿主壳层、页面、API 客户端与路由能力。
 *
 * 基座不内置任何模块插件前端产物（12 个官方模块 UI 插件已随后端一并移除），
 * 插件页面与扩展点只来自服务端 /api/ui/composition。
 */
export { fetchComposition } from './registry.generated';
export * from './host';
export * from './pages';
export * from './lib/api';
export { App } from './App';
