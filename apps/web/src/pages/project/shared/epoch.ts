/**
 * epoch 秒 → ISO（`formatOperationTs` 只认 ISO）。对比详情的提交 / 文件表用它。
 *
 * 全函数：不是有限的秒数、或者越出 JS `Date` 的范围（±8.64e15 毫秒，即 ±8.64e12 秒）都给空串，渲染成无值而不是 1970。
 * 越界的秒数是有限数，`Number.isFinite` 拦不住；`new Date(秒 * 1000)` 得到的是 Invalid Date，直接 `toISOString` 会抛 RangeError。
 * 服务端现已把越界的时间戳判成协议错，但变更集缓存里可能留有此前的值，这一层要兜住。
 */
export function epochIso(seconds: number): string {
  if (!Number.isFinite(seconds)) return '';
  const date = new Date(seconds * 1000);
  return Number.isNaN(date.getTime()) ? '' : date.toISOString();
}
