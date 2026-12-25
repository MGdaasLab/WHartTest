import { describe, expect, it } from 'vitest';
import { resolveWrite } from './useHost';

/**
 * WHTEST-1483：文档行内「编辑」（版本号 + 关联项目版本）入口的写权限判定不得与
 * 顶栏版本上下文耦合——宿主在项目还没有可用版本（versionId 为空）时不再误判只读，
 * 否则「全部版本 / 无版本」项目里永远改不了关联项目版本。插件级只读（宿主下发
 * ctx.canWrite === false）仍然生效。
 */
describe('resolveWrite 写权限判定', () => {
  it('无版本上下文（versionId 为空）时不再判只读：文档编辑入口保持可用', () => {
    expect(resolveWrite({ versionId: '', projectId: 'p1' })).toEqual({
      canWrite: true,
      reasonKey: '',
    });
    expect(resolveWrite(null)).toEqual({ canWrite: true, reasonKey: '' });
  });

  it('宿主下发插件级只读时仍判只读，并保留只读原因', () => {
    expect(
      resolveWrite({ versionId: 'v1', canWrite: false, readOnlyReasonKey: 'plugin_readonly_in_project' }),
    ).toEqual({ canWrite: false, reasonKey: 'plugin_readonly_in_project' });
    expect(resolveWrite({ versionId: 'v1', canWrite: false })).toEqual({
      canWrite: false,
      reasonKey: 'plugin_readonly_in_project',
    });
  });
});
