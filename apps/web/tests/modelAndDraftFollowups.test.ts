import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  MAX_MODEL_CONCURRENCY,
  MAX_MODEL_SYSTEM_PROMPT_CHARS,
  MAX_MODEL_TIMEOUT_SECONDS,
  MAX_OUTPUT_TOKENS_CEILING,
  formatMaxOutputTokens,
  parseMaxOutputTokens,
  resolveDraftMaxOutputCeiling,
} from '../src/pages/settings/panes/models/ModelConfigLimits.ts';
import { MODEL_EDITOR_COPY } from '../src/pages/settings/panes/models/ModelConfigEditorCopy.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

test('model output ceiling tracks contextWindow without stale provider/model caps', () => {
  // 1M context window (e.g. qwen4-max / deepseek-v4.1-flash) allows up to 1M output regardless of provider
  assert.equal(resolveDraftMaxOutputCeiling({ contextWindow: '1m' }), 1_000_000);
  assert.equal(resolveDraftMaxOutputCeiling({ contextWindow: '128K' }), 128_000);
  assert.equal(resolveDraftMaxOutputCeiling({ contextWindow: '2M' }), 2_000_000);
  // Empty / unparseable or huge context windows bound to the 10M global sanity cap
  assert.equal(resolveDraftMaxOutputCeiling({ contextWindow: '' }), MAX_OUTPUT_TOKENS_CEILING);
  assert.equal(resolveDraftMaxOutputCeiling({ contextWindow: '20M' }), MAX_OUTPUT_TOKENS_CEILING);
  assert.equal(formatMaxOutputTokens(resolveDraftMaxOutputCeiling({ contextWindow: '1m' })), '1M');

  // Modern high maxOutput values parse cleanly; invalid / above-ceiling values are rejected
  assert.equal(parseMaxOutputTokens('128000'), 128_000);
  assert.equal(parseMaxOutputTokens('128K'), 128_000);
  assert.equal(parseMaxOutputTokens('131072'), 131_072);
  assert.equal(parseMaxOutputTokens('1M'), 1_000_000);
  assert.equal(parseMaxOutputTokens('10M'), 10_000_000);
  assert.equal(parseMaxOutputTokens('0'), null);
  assert.equal(parseMaxOutputTokens('20M'), null);

  // Extended modern limits & symmetric bilingual error copy stay aligned
  assert.equal(MAX_OUTPUT_TOKENS_CEILING, 10_000_000);
  assert.equal(MAX_MODEL_TIMEOUT_SECONDS, 3600);
  assert.equal(MAX_MODEL_CONCURRENCY, 1024);
  assert.equal(MAX_MODEL_SYSTEM_PROMPT_CHARS, 100_000);
  assert.match(MODEL_EDITOR_COPY.zh.errMaxOutput, /10,000,000/);
  assert.match(MODEL_EDITOR_COPY.en.errMaxOutput, /10,000,000/);
  assert.match(MODEL_EDITOR_COPY.zh.errTimeout, /3,600/);
  assert.match(MODEL_EDITOR_COPY.en.errTimeout, /3,600/);
  assert.match(MODEL_EDITOR_COPY.zh.errConcurrency, /1,024/);
  assert.match(MODEL_EDITOR_COPY.en.errConcurrency, /1,024/);
  assert.match(MODEL_EDITOR_COPY.zh.errSystemPromptLength, /100,000/);
  assert.match(MODEL_EDITOR_COPY.en.errSystemPromptLength, /100,000/);
});

test('WHTEST-597 & WHTEST-599: ChatPluginDraftCard files effect avoids loadingFiles dependency cycle and reenable calls /enable directly', () => {
  const cardSource = fs.readFileSync(
    path.join(webSrc, 'pages/chat/ChatPluginDraftCard.tsx'),
    'utf-8',
  );
  // WHTEST-597: loadingFiles must NOT appear in the files-tab useEffect dependency array
  assert.match(cardSource, /loadingFilesRef\.current/);
  assert.doesNotMatch(cardSource, /\},\s*\[tab,\s*contents,\s*loadingFiles\b/);

  // WHTEST-599: re-enabling an already-installed disabled plugin hits /api/v1/plugins/:id/enable
  assert.match(cardSource, /\/api\/v1\/plugins\/\$\{encodeURIComponent\(targetPluginId\)\}\/enable/);
  assert.match(cardSource, /handleReenable\(preview\.pluginId,\s*currentInstalledVersion\)/);
});
