# T0 插件示例（仅作参考，不可直接安装）

这个目录演示 T0（进程内）插件的 manifest 形状与 `setup(ctx, config)` 约定，用于 conformance / loader 单测参考。

**它不能作为离线包安装**：

- T0 只允许 `distribution: binary`，且包内不得出现 `.py` / `.pyi` / `.pyc` / `.map`（安装与重启装载都会扫描）；
- T0 包必须带平台可信公钥（`WHARTTEST_PLUGIN_TRUSTED_PUBKEYS`）可验证的 Ed25519 签名（`wharttest.plugin.sig`），未验签直接以 `unsigned_t0_forbidden` 拒绝；
- 本示例附带 `wharttest_plugin_api.py` 源码，只适合直接阅读或作为编写编译扩展的骨架；
- 在 `setup(ctx, config)` 中注册平台 MCP 工具请优先使用 `ctx.contribute("mcp.tool", tool, id=...)`（或直接调用 `register_platform_tool(tool)`，宿主会自动绑定当前插件生命周期并在停用/卸载时注销）。

要真正安装一个 T0 插件，请把入口编译成原生扩展（`.so` / `.pyd`），再按 [`docs/核心契约规范.md`](../../docs/核心契约规范.md) 的签名格式打包。
