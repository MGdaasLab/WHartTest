import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  clampContextPercent,
  computeHoverCardPosition,
  formatCacheRate,
  formatCompactTokens,
  formatContextSummary,
  formatDurationMs,
  formatTokenSpeed,
  mergeLiveUsageIntoContext,
  resolveContextRingTone,
  resolveTelemetrySnapshot,
} from '../src/pages/chat/chatContextRing.ts';
import { reduceTurnFinished, reduceTurnStart, reduceTurnUsage } from '../src/pages/chat/chatTurnEvents.ts';
import { computeHorizontalViewportShift } from '../src/host/dropdownPosition.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

function readText(relPath: string): string {
  return fs.readFileSync(path.join(webSrc, relPath), 'utf8');
}

test('chatContextRing clamps percentages, resolves semantic tones, and formats ratio text', () => {
  assert.equal(clampContextPercent(undefined), 0);
  assert.equal(clampContextPercent(Number.NaN), 0);
  assert.equal(clampContextPercent(-12), 0);
  assert.equal(clampContextPercent(42.6), 43);
  assert.equal(clampContextPercent(140), 100);

  assert.equal(resolveContextRingTone(0), 'normal');
  assert.equal(resolveContextRingTone(69), 'normal');
  assert.equal(resolveContextRingTone(70), 'warn');
  assert.equal(resolveContextRingTone(84), 'warn');
  assert.equal(resolveContextRingTone(85), 'danger');
  assert.equal(resolveContextRingTone(100), 'danger');

  const empty = formatContextSummary(null);
  assert.equal(empty.hasContext, false);
  assert.equal(empty.percent, 0);
  assert.equal(empty.tone, 'normal');

  const mid = formatContextSummary({
    capacityK: 128,
    capacityLabel: '128K',
    usedTokensK: 28.1,
    percent: 22,
    enabledCount: 2,
    totalCount: 3,
    historyCompressed: false,
    autoTrim: true,
    groups: [],
  });
  assert.equal(mid.hasContext, true);
  assert.equal(mid.percent, 22);
  assert.equal(mid.tone, 'normal');
  assert.equal(mid.ratioText, '28.1K / 128K');

  const high = formatContextSummary({
    capacityK: 1000,
    capacityLabel: '1M',
    usedTokensK: 880,
    percent: 88,
    enabledCount: 4,
    totalCount: 4,
    historyCompressed: true,
    autoTrim: false,
    groups: [],
  });
  assert.equal(high.tone, 'danger');
  assert.equal(high.ratioText, '880K / 1M');
});

test('computeHoverCardPosition centers horizontally on ring, clamps near edges, and flips below when top lacks room', () => {
  // Plenty of horizontal room: centers above the circular button
  const centered = computeHoverCardPosition(
    { top: 700, right: 819, bottom: 738, left: 781 },
    304,
    220,
    1440,
    900,
  );
  assert.equal(centered.left, 800 - 152);
  assert.equal(centered.top, 700 - 10 - 220);

  // Near right edge (e.g. right-docked QuickChat drawer): clamps to 16px viewport right safe margin
  const nearRight = computeHoverCardPosition(
    { top: 700, right: 1180, bottom: 738, left: 1142 },
    304,
    140,
    1200,
    800,
  );
  assert.equal(nearRight.left, 1200 - 304 - 16);
  assert.equal(nearRight.top, 700 - 10 - 140);

  // Near top edge: flips below anchor while staying centered
  const below = computeHoverCardPosition(
    { top: 40, right: 519, bottom: 78, left: 481 },
    304,
    140,
    1200,
    800,
  );
  assert.equal(below.top, 78 + 10);
  assert.equal(below.left, 500 - 152);

  // Near left edge: clamps to 16px safe viewport margin
  const clamped = computeHoverCardPosition(
    { top: 500, right: 100, bottom: 538, left: 62 },
    304,
    120,
    1200,
    800,
  );
  assert.equal(clamped.left, 16);
});

test('ChatSendWithContextRing follows progress-ring guidance and mounts in both ChatPage and QuickChat', () => {
  const css = readText('pages/chat/ChatSendWithContextRing.css');
  const tsx = readText('pages/chat/ChatSendWithContextRing.tsx');
  const chatComposer = readText('pages/chat/ChatPage.composer.tsx');
  const qcComposer = readText('host/quickchat/QuickChatWidget.composer.tsx');

  // AntD Progress owns the ring drawing; the wrapper only owns grid layering and token sizing.
  assert.match(css, /\.chat-send-ring-progress\.ant-progress\s*\{[\s\S]*?width:\s*var\(--ctx-ring-size\);[\s\S]*?height:\s*var\(--ctx-ring-size\);/);
  assert.match(css, /\.chat-send-ring-progress\.ant-progress \.ant-progress-body\s*\{[\s\S]*?height:\s*100%;/);

  // WHTEST-1447 回归：光环必须真实渲染可见（元素有宽高 + stroke 有解析出的可见色值）。
  // 1) 环色 Token 在 wrap 上定义（rc-progress 以 style.stroke 消费 var(--ctx-ring-fill/--ctx-ring-track)，
  //    未定义时 stroke 回退 none —— 修复前光环因此整体不可见）；
  assert.match(css, /\.chat-send-ring-wrap\s*\{[\s\S]*?--ctx-ring-track:\s*var\(--border-strong\);[\s\S]*?--ctx-ring-fill:\s*var\(--text-2\);/);
  assert.match(css, /\.chat-send-ring-wrap\[data-tone='warn'\]\s*\{[\s\S]*?--ctx-ring-fill:\s*var\(--warning\);/);
  assert.match(css, /\.chat-send-ring-wrap\[data-tone='danger'\]\s*\{[\s\S]*?--ctx-ring-fill:\s*var\(--danger\);/);
  // 2) wrap 用 inline-grid 叠放环与发送键，并给环自身宽高（36px compact / 38px 默认档）；
  assert.match(css, /\.chat-send-ring-wrap\s*\{[\s\S]*?display:\s*inline-grid;[\s\S]*?width:\s*var\(--ctx-ring-size\);[\s\S]*?height:\s*var\(--ctx-ring-size\);/);
  assert.match(css, /\.chat-send-ring-wrap\s*\{[\s\S]*?--ctx-ring-size:\s*38px;/);
  assert.match(css, /\.chat-send-ring-wrap--compact\s*\{[\s\S]*?--ctx-ring-size:\s*36px;/);
  // 发送键比环小一档（2026-12-20 用户裁决：发送按钮小一点）：28px 默认 / 26px compact；
  // 环尺寸保持 36/38px 不变，按钮与环同 grid 单元居中（同心），antd 钉宽规则跟随令牌不写死像素。
  assert.match(css, /\.chat-send-ring-wrap\s*\{[\s\S]*?--ctx-send-size:\s*28px;/);
  assert.match(css, /\.chat-send-ring-wrap--compact\s*\{[\s\S]*?--ctx-send-size:\s*26px;/);
  // 3) 历史缺陷（138ec982 引入的视觉打磨残留）：同选择器第二条 width/height:0 把整个 Progress 压成
  //    零尺寸 —— 禁止回归；注释先剥掉，只看真实声明块。
  const cssCode = css.replace(/\/\*[\s\S]*?\*\//g, '');
  assert.doesNotMatch(cssCode, /\.chat-send-ring-progress\.ant-progress\s*\{[^}]*\bwidth:\s*0\b/);
  assert.doesNotMatch(cssCode, /\.chat-send-ring-progress\.ant-progress\s*\{[^}]*\bheight:\s*0\b/);
  // 4) strokeWidth 按 viewBox(100) 单位声明，5 在 36/38px 下实际绘制 ≈1.8/1.9px（对齐原 2px 环厚）。
  assert.match(tsx, /strokeWidth=\{5\}/);
  assert.match(css, /@media \(prefers-reduced-motion:\s*no-preference\)\s*\{[\s\S]*?transition:/);
  assert.match(
    css,
    /\.chat-send-circle-btn\s*\{[\s\S]*?grid-area:\s*1 \/ 1;[\s\S]*?width:\s*var\(--ctx-send-size\);[\s\S]*?padding:\s*var\(--ctx-send-inset\);[\s\S]*?border-radius:\s*50%;[\s\S]*?background-clip:\s*content-box;/,
  );
  assert.match(
    css,
    /\.chat-send-ring-wrap \.chat-send-circle-btn\.ant-btn\s*\{[\s\S]*?width:\s*var\(--ctx-send-size\);[\s\S]*?min-width:\s*var\(--ctx-send-size\);[\s\S]*?height:\s*var\(--ctx-send-size\);/,
  );
  assert.match(css, /\.chat-send-circle-btn:not\(\[aria-disabled='true'\]\):hover\s*\{[\s\S]*?background-color:\s*var\(--btn-primary-hover\);/);
  assert.doesNotMatch(css, /\.chat-send-circle-btn:not\(\[aria-disabled='true'\]\):hover\s*\{[^}]*\bbackground\s*:/);

  // AntD semantic Progress, read-only portal tooltip hovercard (no duplicate manual compress button),
  // Escape dismiss, telemetry block, and dual-surface wiring
  assert.match(tsx, /<Progress\s+className="chat-send-ring-progress"\s+type="circle"\s+percent=\{summary\.percent\}[\s\S]*?showInfo=\{false\}[\s\S]*?strokeColor="var\(--ctx-ring-fill\)"\s+railColor="var\(--ctx-ring-track\)"/);
  assert.match(tsx, /createPortal\(/);
  assert.match(tsx, /role="tooltip"/);
  assert.doesNotMatch(tsx, /chat-ctx-hovercard-compress/);
  assert.match(tsx, /event\.key !== 'Escape'/);
  assert.match(tsx, /chat-ctx-telemetry/);
  assert.match(tsx, /chat-ctx-metrics/);
  // WHTEST-850: keyboard reachability — focus opens / blur closes the card, and the send button
  // exposes expanded state instead of hover-only disclosure
  assert.match(tsx, /onFocus=\{scheduleOpen\}/);
  assert.match(tsx, /onBlur=\{scheduleClose\}/);
  assert.match(tsx, /aria-expanded=\{cardOpen\}/);
  // WHTEST-984: the card is a read-only tooltip, not a dialog — aria-haspopup has no tooltip token,
  // so declaring dialog misannounces both keys; disclosure stays aria-expanded + aria-describedby only
  // (strip comments first: the fix's own comment names the removed attribute)
  assert.doesNotMatch(tsx.replace(/\/\*[\s\S]*?\*\//g, ''), /aria-haspopup/);
  assert.match(chatComposer, /<ChatSendWithContextRing\b/);
  assert.match(qcComposer, /<ChatSendWithContextRing\b/);
  // All composer trigger popovers share centered-with-viewport-clamp positioning
  const configPopover = readText('pages/chat/ChatConfigPopover.tsx');
  const nodePicker = readText('pages/chat/ChatNodePicker.tsx');
  assert.match(configPopover, /computeAnchoredPopoverPosition\(/);
  assert.match(nodePicker, /computeAnchoredPopoverPosition\(/);

  // Manual history compression fallback stays strictly in the collapsible right context panel,
  // which uses a native ARIA tablist / tab / tabpanel trio and a native <progress> meter
  // while keeping until-find panel syncing.
  const ctxPanel = readText('pages/chat/ChatPage.context.tsx');
  const ctxCss = readText('pages/chat/ChatPage.context.css');
  assert.match(ctxPanel, /onCompress/);
  assert.match(ctxPanel, /role="tablist"[\s\S]*?role="tab"\s+aria-selected=\{activeTab === 'context'\}/);
  assert.match(ctxPanel, /role="tabpanel"/);
  assert.match(ctxPanel, /beforematch/);
  assert.match(ctxPanel, /hidden=\{activeTab !== 'context'\}/);
  assert.match(ctxPanel, /<progress\s+className="ctx-progress"\s+value=\{percent\}\s+max=\{100\}\s+aria-label=/);
  assert.match(ctxCss, /progress\.ctx-progress\s*\{[\s\S]*?height: 6px;/);
  assert.match(ctxCss, /progress\.ctx-progress::-webkit-progress-value\s*\{/);
  assert.match(ctxCss, /progress\.ctx-progress::-moz-progress-bar\s*\{/);
});

test('WHTEST-983: idle empty-input send key stays focusable via aria-disabled and blocked activation hints input', () => {
  const tsx = readText('pages/chat/ChatSendWithContextRing.tsx');
  const css = readText('pages/chat/ChatSendWithContextRing.css');

  // 原缺陷：原生 disabled 让空闲态发送键被 Tab 跳过，onFocus 永不触发、悬浮卡打不开。
  // 组件内不得再出现原生 disabled 属性，禁用态一律 aria-disabled（保持可聚焦）。
  assert.doesNotMatch(tsx, /\sdisabled=\{/);
  assert.match(tsx, /aria-disabled=\{!canSend\}/);

  // 焦点开卡链路保持：wrap 级 focusin/focusout 仍驱动悬浮卡（WHTEST-850 不回退）。
  assert.match(tsx, /onFocus=\{scheduleOpen\}/);
  assert.match(tsx, /onBlur=\{scheduleClose\}/);

  // 禁用态点击 / 回车：先守卫 canSend 再谈发送，给出输入提示而不是静默无响应或误发送。
  const sendBtn = tsx.slice(tsx.indexOf('aria-disabled={!canSend}'));
  assert.match(
    sendBtn,
    /onClick=\{\(\) => \{\s*if \(!canSend\) \{[\s\S]*?closeImmediately\(\);\s*showBlockedHint\(\);\s*return;\s*\}\s*closeImmediately\(\);\s*onSend\(\);/,
  );
  // 提示双语对称、读屏可播报（role="status"），且只在真正被阻塞时渲染。
  assert.match(tsx, /blockedHint: '输入内容后即可发送'/);
  assert.match(tsx, /blockedHint: 'Type a message to send'/);
  assert.match(tsx, /className="chat-send-blocked-hint" role="status"/);
  assert.match(tsx, /blockedHint && !canSend && !sending && !cardOpen/);
  // 提示定时器随卸载清理，不泄漏。
  assert.match(tsx, /window\.clearTimeout\(hintTimerRef\.current\)/);

  // 禁用视觉跟随 aria-disabled：实灰底 + 白图标；提示气泡复用悬浮卡表面 Token，不引入硬编码色值。
  assert.match(
    css,
    /\.chat-send-circle-btn\[aria-disabled='true'\]\s*\{[\s\S]*?background-color:\s*var\(--border-strong\);[\s\S]*?color:\s*var\(--on-accent\);[\s\S]*?cursor:\s*not-allowed;/,
  );
  assert.doesNotMatch(css, /\.chat-send-circle-btn:disabled/);
  assert.match(css, /\.chat-send-blocked-hint\s*\{[\s\S]*?background:\s*var\(--surface\);[\s\S]*?color:\s*var\(--text-2\);/);
});

test('WHTEST-984: send/stop keys keep tooltip-consistent disclosure semantics (no aria-haspopup dialog)', () => {
  const tsx = readText('pages/chat/ChatSendWithContextRing.tsx');
  // 原缺陷：两个按钮都声明 aria-haspopup="dialog"，而悬浮卡实际是 role="tooltip" 的只读提示；
  // 停止键的动作是停止生成，读屏却播报「可打开对话框」。tooltip 不是 aria-haspopup 的合法枚举值。
  // 注释里会提到被移除的属性名：负向断言先剥掉块注释，只看真实 JSX。
  assert.doesNotMatch(tsx.replace(/\/\*[\s\S]*?\*\//g, ''), /aria-haspopup/);
  assert.match(tsx, /role="tooltip"/);
  // 两个按钮都保留标准 disclosure 语义：aria-expanded 跟随开卡，开卡时 aria-describedby 关联卡片。
  // dev_ui 视觉打磨后两键收敛到 antd Button（停止键 className="is-stopping"，发送键渲染 Send 图标），
  // 切片标记跟随新结构；语义断言（disclosure + 停止动作）不变。
  // 用户裁决：时钟按钮（chat-clock-btn / lucide Clock / toggleMetricsCard）已删除——
  // 悬浮卡只经外圈光环容器的 hover / focus 打开（WHTEST-850/983 口径不变），不再有独立的调用指标按钮。
  // 负向断言先剥掉块注释，只看真实代码。
  const tsxCode = tsx.replace(/\/\*[\s\S]*?\*\//g, '');
  assert.doesNotMatch(tsxCode, /chat-clock-btn/);
  assert.doesNotMatch(tsxCode, /<Clock\b/);
  assert.doesNotMatch(tsxCode, /toggleMetricsCard/);
  const stopBtn = tsx.slice(tsx.indexOf('className="is-stopping"'), tsx.indexOf('<StopIcon />'));
  const sendBtn = tsx.slice(tsx.indexOf('title={sendLabel}'), tsx.indexOf('<Send size={14} />'));
  assert.ok(stopBtn.length > 0 && sendBtn.length > 0 && !sendBtn.includes('<Clock'));
  for (const btn of [stopBtn, sendBtn]) {
    assert.match(btn, /aria-expanded=\{cardOpen\}/);
    assert.match(btn, /aria-describedby=\{cardOpen \? cardId : undefined\}/);
  }
  // 停止键仍是停止动作，不被改成弹窗触发器。
  assert.match(stopBtn, /onStop\(\)/);
});

test('telemetry formatters and resolveTelemetrySnapshot handle speed, cache, latency, and fallback stats', () => {
  assert.equal(formatCompactTokens(0), '0');
  assert.equal(formatCompactTokens(264), '264');
  assert.equal(formatCompactTokens(15950), '16K');
  assert.equal(formatCompactTokens(10048), '10K');
  assert.equal(formatCompactTokens(5427), '5.4K');
  assert.equal(formatCompactTokens(1_048_576), '1.05M');

  assert.equal(formatTokenSpeed(null), '—');
  assert.equal(formatTokenSpeed(0), '—');
  assert.equal(formatTokenSpeed(28.9), '28.9 tok/s');
  assert.equal(formatTokenSpeed(112.4), '112 tok/s');

  assert.equal(formatDurationMs(null), '—');
  assert.equal(formatDurationMs(879), '879 ms');
  assert.equal(formatDurationMs(9149), '9.1 s');
  assert.equal(formatDurationMs(86295), '1m 26s');

  assert.equal(formatCacheRate(0), '0%');
  assert.equal(formatCacheRate(63.0), '63%');
  assert.equal(formatCacheRate(78.4), '78.4%');
  assert.equal(formatCacheRate(100), '100%');

  const empty = resolveTelemetrySnapshot(null);
  assert.equal(empty.visible, false);

  const rich = resolveTelemetrySnapshot({
    requests: 2,
    okRequests: 2,
    errorRequests: 0,
    inputTokens: 26048,
    uncachedInputTokens: 16000,
    outputTokens: 6593,
    cacheReadTokens: 10048,
    cacheWriteTokens: 1200,
    totalTokens: 32641,
    cacheHitRate: 38.6,
    avgDurationMs: 43800,
    avgTtftMs: 1200,
    avgOutputTps: 77.6,
    toolCalls: 3,
    lastCall: {
      modelName: 'glm-5.3-flash',
      status: 'ok',
      inputTokens: 15950,
      uncachedInputTokens: 5902,
      outputTokens: 3775,
      cacheReadTokens: 10048,
      cacheWriteTokens: 0,
      totalTokens: 19725,
      cacheHitRate: 63.0,
      ttftMs: 879,
      durationMs: 38766,
      outputTps: 97.4,
    },
  });
  assert.equal(rich.visible, true);
  assert.equal(rich.requests, 2);
  assert.equal(rich.toolCalls, 3);
  assert.equal(rich.speedPrimary, '97.4 tok/s');
  assert.equal(rich.speedAvg, 77.6);
  assert.equal(rich.cacheRateText, '38.6%');
  assert.equal(rich.cacheHit, true);
  assert.equal(rich.cacheReadText, '10K');
  assert.equal(rich.cacheWriteText, '1.2K');
  assert.equal(rich.ttftText, '879 ms');
  assert.equal(rich.durationText, '38.8 s');
  assert.equal(rich.inOutText, '26K / 6.6K');
  assert.equal(rich.uncachedTokensText, '16K');

  // Legacy session fallback (tokens from session stats, no speed/latency)
  const fallback = resolveTelemetrySnapshot({
    requests: 0,
    okRequests: 0,
    errorRequests: 0,
    inputTokens: 12000,
    uncachedInputTokens: 12000,
    outputTokens: 1500,
    cacheReadTokens: 0,
    cacheWriteTokens: 0,
    totalTokens: 13500,
    cacheHitRate: 0,
    avgDurationMs: null,
    avgTtftMs: null,
    avgOutputTps: null,
    lastCall: null,
  });
  assert.equal(fallback.visible, true);
  assert.equal(fallback.speedPrimary, '—');
  assert.equal(fallback.ttftText, '—');
  assert.equal(fallback.durationText, null);
  assert.equal(fallback.cacheRateText, '0%');
  assert.equal(fallback.cacheHit, false);
  assert.equal(fallback.inOutText, '12K / 1.5K');
  assert.equal(fallback.totalTokensText, '13.5K');
});

test('downward button dropdowns center via CSS translate and clamp cleanly inside viewport edges', () => {
  // Centered with plenty of room -> 0 shift
  assert.equal(computeHorizontalViewportShift(194, 474, 1920), 0);
  // Overflows left edge -> positive shift right to keep 16px breathing margin
  assert.equal(computeHorizontalViewportShift(-20, 220, 1024), 36);
  // Overflows right edge -> negative shift left to keep 16px breathing margin
  assert.equal(computeHorizontalViewportShift(860, 1040, 1024), -32);
  // Panel wider than safe viewport -> centered in viewport
  assert.equal(computeHorizontalViewportShift(0, 400, 360), -20);

  const appCss = readText('styles/app.scss');
  const overviewCss = readText('pages/project/overview/OverviewPage.css');
  const llmCss = readText('pages/security/LlmLogsPane.css');
  assert.match(appCss, /\.project-dropdown\s*\{[\s\S]*?left:\s*50%;[\s\S]*?translate:\s*calc\(-50%\s*\+\s*var\(--popover-shift-x,\s*0px\)\)\s*0;/);
  assert.match(overviewCss, /\.ov-add-panel\s*\{[\s\S]*?left:\s*50%;[\s\S]*?translate:\s*calc\(-50%\s*\+\s*var\(--popover-shift-x,\s*0px\)\)\s*0;/);
  assert.match(llmCss, /\.llml-col-popover\s*\{[\s\S]*?inset-inline-start:\s*50%;[\s\S]*?translate:\s*calc\(-50%\s*\+\s*var\(--popover-shift-x,\s*0px\)\)\s*0;/);

  for (const rel of [
    'host/ProjectSwitcher.tsx',
    'host/VersionSwitcher.tsx',
    'pages/project/overview/OverviewPage.addCards.tsx',
    'pages/security/LlmLogsPane.tsx',
  ]) {
    assert.match(readText(rel), /useCenteredDropdownClamp\(/);
  }
});

test('live SSE usage updates context ring in real time without subagent overwrite', () => {
  const baseContext = {
    capacityK: 128,
    capacityLabel: '128K',
    usedTokensK: 1.2,
    percent: 1,
    enabledCount: 2,
    totalCount: 2,
    historyCompressed: false,
    autoTrim: true,
    groups: [],
    telemetry: {
      requests: 1,
      okRequests: 1,
      errorRequests: 0,
      inputTokens: 1200,
      uncachedInputTokens: 1200,
      outputTokens: 300,
      cacheReadTokens: 0,
      cacheWriteTokens: 0,
      totalTokens: 1500,
      cacheHitRate: 0,
      avgDurationMs: 1000,
      avgTtftMs: 200,
      avgOutputTps: 30,
      lastCall: null,
      toolCalls: 0,
    },
  };

  let state: {
    sending: boolean;
    pendingUser: null;
    streamingMessage: null;
    completedSession: null;
    completedSeq: number;
    liveUsage?: ReturnType<typeof reduceTurnUsage>['liveUsage'];
  } = {
    sending: true,
    pendingUser: null,
    streamingMessage: null,
    completedSession: null,
    completedSeq: 0,
    liveUsage: null,
  };

  // Step 1: 主会话模型调用完成（48K / 128K = 38%）
  state = reduceTurnUsage(state, {
    source: 'main',
    inputTokens: 48000,
    outputTokens: 600,
    cacheReadTokens: 12000,
    totalTokens: 48600,
    contextUsedTokens: 48000,
    contextUsedTokensK: 48,
    contextCapacityK: 128,
    contextCapacityLabel: '128K',
    contextPercent: 38,
  });
  // Step 2: 子智能体小请求（3K）只累加遥测，绝不覆盖主会话 48K 上下文占用
  state = reduceTurnUsage(state, {
    source: 'subagent',
    inputTokens: 3000,
    outputTokens: 400,
    totalTokens: 3400,
    contextUsedTokensK: 3,
    contextPercent: 2,
  });

  const merged = mergeLiveUsageIntoContext(baseContext, state.liveUsage);
  assert.ok(merged);
  assert.equal(merged.usedTokensK, 48);
  assert.equal(merged.percent, 38);
  assert.equal(merged.telemetry?.requests, 3);
  assert.equal(merged.telemetry?.inputTokens, 1200 + 48000 + 3000);
  assert.equal(merged.telemetry?.outputTokens, 300 + 600 + 400);

  // 回合结束或新回合开始（非 keepPartial）清空 liveUsage
  const finished = reduceTurnFinished(state, null);
  assert.equal(finished.liveUsage, null);
  const started = reduceTurnStart(state, { id: 'u1', role: 'user', content: 'hi' }, { id: 'a1', role: 'assistant', content: '' });
  assert.equal(started.liveUsage, null);
});
