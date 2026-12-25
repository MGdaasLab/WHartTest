/**
 * dev server 端口解析：项目默认端口唯一出处（5174）。
 * WHARTTEST_DEV_PORT 传非法值（非整数或超出 1–65535）时显式告警并回落 5174，
 * 不允许静默落到 vite 内置默认 5173（回归 J1dwnddMQz7fNZ6c）。
 */
export const DEFAULT_DEV_PORT = 5174;

export function resolveDevPort(raw: string | undefined): number {
  if (raw === undefined || raw.trim() === '') return DEFAULT_DEV_PORT;
  const value = Number(raw);
  if (!Number.isInteger(value) || value < 1 || value > 65535) {
    console.warn(
      `[wharttest] WHARTTEST_DEV_PORT="${raw}" 不是合法端口（需要 1–65535 的整数），回落默认 ${DEFAULT_DEV_PORT}。`,
    );
    return DEFAULT_DEV_PORT;
  }
  return value;
}
