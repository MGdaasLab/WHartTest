/**
 * 插件前端共享套件：跨插件只读互操作的公共实现。各插件前端以 workspace 源码依赖
 * 内联进各自 bundle（T2 iframe 之间不共享运行时，一份源码多处构建即一份逻辑）。
 * requirements.ts 自包含（错误分类 + 需求坐标 / 目录 / 名称映射），node --test 直跑。
 */
export * from './requirements';
