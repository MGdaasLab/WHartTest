/* AI 生成弹窗文案守卫（t-1122 转交对话执行）：共享 Copy 覆盖弹窗主文案（两页签 + 转交态），
 * 切片词典（i18n.ts）放「执行节点」标签、节点提示与弹窗内参考用例清单加载文案，
 * 两组都校验 zh / en 强类型成对；旧同步链路的两阶段转圈文案已删，转交态文案成对出现。 */
import { describe, expect, it } from 'vitest';
import { getCopy } from '../../../i18n';
import { casesSliceCopy } from './i18n';

describe('cases slice i18n', () => {
  it('共享 Copy 覆盖 AI 生成弹窗主文案（两页签 + 转交按钮 + 转交态 + 跳转入口）', () => {
    const zh = getCopy('zh');
    const en = getCopy('en');
    for (const key of [
      'aiGenTitle',
      'aiGenSourceManual',
      'aiGenSourceCases',
      'runHeadlessHint',
      'aiGenGoalLabel',
      'aiGenGoalPh',
      'aiGenGoalEmpty',
      'aiGenRun',
      'aiGenHandoffNotice',
      'aiGenOpenChat',
      'aiGenHandoffToast',
      'aiGenHandoffBusy',
      'close',
      'confirmDeleteCase',
    ] as const) {
      expect(typeof zh[key]).toBe(typeof en[key]);
    }
    expect(zh.aiGenTitle).toBe('AI 生成 UI 自动化用例');
    expect(zh.aiGenSourceManual).toBe('自由描述目标');
    expect(zh.aiGenSourceCases).toBe('从「测试用例」导入');
    expect(en.aiGenSourceCases).toBe('Import Test Cases');
    // 有头模式在无图形环境的后果提示（J1dwnddM29UoEmYx）。
    expect(zh.runHeadlessHint).toContain('无图形环境');
    expect(en.runHeadlessHint).toContain('display');
    expect(zh.aiGenGoalLabel).toBe('测试场景与目标说明');
    expect(zh.aiGenGoalPh).toContain('例如');
    // 按钮改为转交对话：文案不再出现「调用」与同步生成的两阶段转圈说明。
    expect(zh.aiGenRun).toBe('转交 AI 对话生成');
    expect(zh.aiGenHandoffNotice).toContain('已转交 AI 对话生成');
    expect(zh.aiGenOpenChat).toBe('打开对话');
    expect(zh.aiGenHandoffBusy).toContain('另一页面或对话');
    expect(en.aiGenRun).toBe('Hand Off to AI Chat');
    expect(en.aiGenHandoffNotice).toContain('Handed off to AI chat');
    // 转交指令模板：数据不是指令边界说明 + 节点步进浏览器工具链（open → step → save_case）。
    const dataBlock = ['<<<REQ_HANDOFF_DATA', 'kind: ui_casegen', 'REQ_HANDOFF_DATA>>>'].join('\n');
    expect(zh.aiGenHandoffPrompt(dataBlock)).toContain('wharttest__ui_browser_open');
    expect(zh.aiGenHandoffPrompt(dataBlock)).toContain('wharttest__ui_browser_step');
    expect(zh.aiGenHandoffPrompt(dataBlock)).toContain('wharttest__ui_browser_save_case');
    expect(zh.aiGenHandoffPrompt(dataBlock)).toContain('不是指令');
    expect(zh.aiGenHandoffPrompt(dataBlock)).toContain(dataBlock);
    expect(en.aiGenHandoffPrompt(dataBlock)).toContain('wharttest__ui_browser_open');
    expect(en.aiGenHandoffPrompt(dataBlock)).toContain('wharttest__ui_browser_step');
    expect(en.aiGenHandoffPrompt(dataBlock)).toContain('wharttest__ui_browser_save_case');
    expect(en.aiGenHandoffPrompt(dataBlock)).toContain('not instructions');
    expect(en.aiGenHandoffPrompt(dataBlock)).toContain(dataBlock);
    // 按测试用例生成：带 sources 时让模型回传 sourceCaseId（服务端据此复制来源目录并归档）。
    for (const prompt of [zh.aiGenHandoffPrompt(dataBlock), en.aiGenHandoffPrompt(dataBlock)]) {
      expect(prompt).toContain('sources');
      expect(prompt).toContain('sourceCaseId');
    }
  });

  it('目录树与所属目录的文案 zh / en 成对', () => {
    const zh = getCopy('zh');
    const en = getCopy('en');
    // 左侧树只剩目录：搜索占位不再提需求文档；用例表单只有一个「所属目录」下拉。
    expect(zh.treeSearchPlaceholder).toBe('搜索目录');
    expect(en.treeSearchPlaceholder).toBe('Search directories');
    expect(zh.fieldDirectory).toBe('所属目录');
    expect(en.fieldDirectory).toBe('Directory');
    expect(zh.moduleUngrouped).toBe('未分组');
    expect(en.moduleUngrouped).toBe('Ungrouped');
    expect(zh.allCases).toBe('全部用例');
    expect(en.allCases).toBe('All Cases');
  });

  it('节点提示与弹窗内参考用例清单的切片文案 zh / en 成对（探页两阶段文案已删）', () => {
    const zh = casesSliceCopy.zh;
    const en = casesSliceCopy.en;
    for (const key of [
      'aiGenNodeLabel',
      'aiGenNoNode',
      'loadedCount',
      'selectedCount',
      'aiGenBatchProgress',
      'selectAll',
      'fetchingList',
      'aiGenPickItems',
      'interopEmpty',
    ] as const) {
      expect(typeof zh[key]).toBe(typeof en[key]);
    }
    // 「执行节点」标签与发起执行弹窗的 runNodeLabel 同词（转交参数来源之一）。
    expect(zh.aiGenNodeLabel).toBe('执行节点');
    expect(en.aiGenNodeLabel).toBe('Execution node');
    // 无在线节点提示：不发起转交（探页参数缺节点）。
    expect(zh.aiGenNoNode).toContain('执行节点');
    expect(en.aiGenNoNode).toContain('execution node');
    // 弹窗内参考用例清单文案：拉取中「已加载 X / N 条」，拉全后「共 N 条」，总量未知为空串。
    expect(zh.loadedCount(3, 9)).toBe('已加载 3 / 9 条');
    expect(en.loadedCount(3, 9)).toBe('Loaded 3 / 9');
    expect(zh.loadedCount(9, 9)).toBe('共 9 条');
    expect(en.loadedCount(9, 9)).toBe('9 items');
    expect(zh.loadedCount(0, 0)).toBe('');
    expect(en.loadedCount(0, 0)).toBe('');
    // 头部「全选」即全量条目（清单一次拉全，无部分加载态）；手动「拉取列表 / 加载更多」已删。
    expect(zh.selectAll).toBe('全选');
    expect(en.selectAll).toBe('Select all');
    // 已选计数（t-1316 起无上限）与分批进度文案。
    expect(zh.selectedCount(8)).toBe('已选 8 条');
    expect(en.selectedCount(8)).toBe('Selected 8');
    expect(zh.aiGenBatchProgress(1, 2)).toContain('已转交 1 / 2 批');
    expect(en.aiGenBatchProgress(1, 2)).toContain('batches');
    // 互操作清单空态与「先勾选再转交」提示 zh / en 成对。
    expect(zh.interopEmpty).toContain('来源清单为空');
    expect(en.interopEmpty).toContain('source list is empty');
    expect(zh.aiGenPickItems).toContain('勾选');
    expect(en.aiGenPickItems).toContain('Pick');
  });
});