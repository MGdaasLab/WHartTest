/**
 * whart-ui 任务日志切分（旧 ui/runs.js parseWhartUiTaskLog 的 React 版移植）。
 *
 * 引擎按固定顺序落盘（whart_ui_engine.py execute_cases_whart_ui）：命令行 → 结论行 →
 * --out 可观测段（模型执行步骤 / 最终页面 URL / 模型侧耗时 / --out 告警，可缺）→ 目标 → 输出。
 * 这里按段落前缀顺序切分成块供分区渲染；各字段允许为空（旧记录可能缺部分段落），可观测段里的
 * 未知行收进 notes 不丢内容。切不出任何已知段落标记（旧记录纯提示行 / 异常格式）时
 * fallback=true，调用方整块回退为原始 message 单块渲染，保证旧记录零回归。
 */

export interface WhartUiTaskLog {
  command: string;
  verdict: string;
  stepsBlock: string;
  stepsCount: number;
  finalUrl: string;
  elapsedMs: string;
  goal: string;
  output: string;
  notes: string[];
  fallback: boolean;
}

const VERDICT_RE = /^whart-ui 执行(?:成功|失败|超时)/;

export function parseWhartUiTaskLog(message: unknown): WhartUiTaskLog {
  const result: WhartUiTaskLog = {
    command: '', verdict: '', stepsBlock: '', stepsCount: 0, finalUrl: '',
    elapsedMs: '', goal: '', output: '', notes: [], fallback: false,
  };
  const raw = typeof message === 'string' ? message : '';
  if (!raw.trim()) {
    result.fallback = true;
    return result;
  }
  let zone = '';
  let sawMarker = false;
  const steps: string[] = [];
  const goal: string[] = [];
  const output: string[] = [];
  for (const line of raw.split('\n')) {
    if (!sawMarker && line.startsWith('命令：')) {
      result.command = line.slice('命令：'.length).trim();
      sawMarker = true;
      continue;
    }
    if (VERDICT_RE.test(line)) {
      result.verdict = line;
      zone = '';
      sawMarker = true;
      continue;
    }
    if (line.startsWith('模型执行步骤')) {
      const m = line.match(/（(\d+)\s*步）/);
      result.stepsCount = m ? Number(m[1]) : 0;
      zone = 'steps';
      sawMarker = true;
      continue;
    }
    if (line.startsWith('最终页面 URL：')) {
      result.finalUrl = line.slice('最终页面 URL：'.length).trim();
      zone = '';
      sawMarker = true;
      continue;
    }
    if (line.startsWith('模型侧耗时')) {
      result.elapsedMs = line.slice('模型侧耗时'.length).trim();
      zone = '';
      sawMarker = true;
      continue;
    }
    if (line.startsWith('目标：')) {
      result.goal = line.slice('目标：'.length);
      zone = 'goal';
      sawMarker = true;
      continue;
    }
    if (line.startsWith('输出：')) {
      result.output = line.slice('输出：'.length);
      zone = 'output';
      sawMarker = true;
      continue;
    }
    // 一个已知段落标记都还没见到：旧记录 / 异常文本，整块回退
    if (!sawMarker) {
      result.fallback = true;
      return result;
    }
    if (zone === 'steps') steps.push(line);
    else if (zone === 'goal') goal.push(line);
    else if (zone === 'output') output.push(line);
    else result.notes.push(line);
  }
  result.stepsBlock = steps.join('\n').replace(/\n+$/, '');
  result.goal = (result.goal + (goal.length ? `\n${goal.join('\n')}` : '')).replace(/\n+$/, '');
  result.output = (result.output + (output.length ? `\n${output.join('\n')}` : '')).replace(/\n+$/, '');
  return result;
}
