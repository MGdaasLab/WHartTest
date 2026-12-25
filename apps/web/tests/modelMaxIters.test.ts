import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  DEFAULT_MODEL_MAX_ITERS,
  MAX_MODEL_MAX_ITERS,
  MIN_MODEL_MAX_ITERS,
  parseModelMaxIters,
} from '../src/pages/settings/panes/models/ModelConfigLimits.ts';
import { MODEL_EDITOR_COPY } from '../src/pages/settings/panes/models/ModelConfigEditorCopy.ts';
import { PROVIDER_COPY } from '../src/pages/settings/panes/models/ProviderCopy.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const modelsDir = path.resolve(__dirname, '../src/pages/settings/panes/models');

test('maxIters (max steps per turn): 1–100,000 integers, blank follows the system default', () => {
  // Mirrors the server contract: range 1–100000 (ai_gateway.common._parse_model_max_iters), default MAX_AGENT_ITERS = 10000
  // (WHTEST-1218 replaced the WHTEST-1050 default 80 / range 1–200)
  assert.equal(DEFAULT_MODEL_MAX_ITERS, 10_000);
  assert.equal(MIN_MODEL_MAX_ITERS, 1);
  assert.equal(MAX_MODEL_MAX_ITERS, 100_000);
  // Blank is valid and means "follow the default" (submitted as null, echoed as an empty input)
  assert.deepEqual(parseModelMaxIters(''), { value: null, valid: true });
  assert.deepEqual(parseModelMaxIters('  '), { value: null, valid: true });
  assert.deepEqual(parseModelMaxIters('20'), { value: 20, valid: true });
  assert.deepEqual(parseModelMaxIters(' 12 '), { value: 12, valid: true });
  assert.deepEqual(parseModelMaxIters('1'), { value: 1, valid: true });
  // The WHTEST-1050 default / ceiling stay valid explicit values now that the range was widened
  assert.deepEqual(parseModelMaxIters('80'), { value: 80, valid: true });
  assert.deepEqual(parseModelMaxIters('200'), { value: 200, valid: true });
  assert.deepEqual(parseModelMaxIters('10000'), { value: 10_000, valid: true });
  assert.deepEqual(parseModelMaxIters('100000'), { value: 100_000, valid: true });
  for (const bad of ['0', '-1', '100001', '8.5', 'abc', '1e2', '12K', '1.0', '10,000', '1000000']) {
    assert.deepEqual(parseModelMaxIters(bad), { value: null, valid: false }, bad);
  }
});

test('maxIters draft submit / echo / validation / copy stay symmetric zh & en', () => {
  const apiSrc = fs.readFileSync(path.join(modelsDir, 'ModelConfigApi.ts'), 'utf-8');
  // Submit: blank -> null (server stores null, the turn falls back to MAX_AGENT_ITERS); embedding models never carry it
  assert.match(apiSrc, /maxIters: isEmbedding \? null : parseModelMaxIters\(draft\.maxIters\)\.value/);
  // Echo: number -> string, null / missing -> blank so the placeholder shows the default
  assert.match(apiSrc, /maxIters: typeof record\.maxIters === 'number' \? String\(record\.maxIters\) : ''/);
  assert.match(apiSrc, /maxIters\?: number \| null;/);
  assert.match(apiSrc, /maxIters: '',/);
  // Client-side validation mirrors the server rule and focuses the field inside the collapsed advanced section
  assert.match(apiSrc, /fieldId: 'mcfg-max-iters', inAdvanced: true/);

  const sectionSrc = fs.readFileSync(path.join(modelsDir, 'ModelConfigAdvancedSection.tsx'), 'utf-8');
  assert.match(sectionSrc, /name="maxIters"/);
  assert.match(
    sectionSrc,
    /type="number"[\s\S]*?min=\{MIN_MODEL_MAX_ITERS\}[\s\S]*?max=\{MAX_MODEL_MAX_ITERS\}[\s\S]*?step=\{1\}/,
  );
  assert.match(sectionSrc, /placeholder=\{copy\.maxItersPlaceholder\(DEFAULT_MODEL_MAX_ITERS\)\}/);
  // No helper text under the steps input: it shares a row with timeout / concurrency, which carry none
  assert.doesNotMatch(sectionSrc, /mcfg-max-iters-hint|copy\.maxItersHint/);

  // Layout: maxIters is the first field of the runtime grid (steps / timeout / concurrency share one row),
  // and no longer lives in the sampling grid (temperature / Top-P / max output).
  const samplingGridSrc = sectionSrc.slice(
    sectionSrc.indexOf('mcfg-sampling-grid'),
    sectionSrc.indexOf('mcfg-advanced-grid'),
  );
  assert.doesNotMatch(samplingGridSrc, /name="maxIters"/);
  assert.match(
    sectionSrc,
    /mcfg-advanced-grid[\s\S]*?name="maxIters"[\s\S]*?name="timeout"[\s\S]*?name="concurrency"/,
  );
  // Embedding models have no turn steps: the field is gated on chat models inside the shared runtime fieldset
  assert.match(sectionSrc, /\{isChat \? \([\s\S]*?name="maxIters"[\s\S]*?\) : null\}/);
  // The runtime grid shares the sampling grid's 3-column rule and collapses with it under 680px
  const paneCss = fs.readFileSync(path.join(modelsDir, 'ModelConfigPane.css'), 'utf-8');
  assert.match(
    paneCss,
    /\.mcfg-sampling-grid,\s*\.mcfg-advanced-grid\s*\{\s*display:\s*grid;\s*grid-template-columns:\s*repeat\(3,\s*minmax\(0,\s*1fr\)\);/,
  );
  assert.match(
    paneCss,
    /@media \(max-width: 680px\)\s*\{[\s\S]*?\.mcfg-advanced-grid,\s*\.mcfg-cap-grid\s*\{\s*grid-template-columns:\s*minmax\(0,\s*1fr\);/,
  );
  assert.equal(MODEL_EDITOR_COPY.zh.runtimeLegend, '步数、超时与并发');
  assert.equal(MODEL_EDITOR_COPY.en.runtimeLegend, 'Steps, timeout & concurrency');
  // WHTEST-1051: embedding models have no steps input, so their runtime legend must not mention steps
  assert.equal(MODEL_EDITOR_COPY.zh.runtimeLegendEmbedding, '超时与并发');
  assert.equal(MODEL_EDITOR_COPY.en.runtimeLegendEmbedding, 'Timeout & concurrency');
  assert.match(sectionSrc, /\{isChat \? copy\.runtimeLegend : copy\.runtimeLegendEmbedding\}/);

  for (const lang of ['zh', 'en'] as const) {
    const copy = MODEL_EDITOR_COPY[lang];
    assert.ok(copy.maxIters.length > 0);
    assert.ok(
      copy.maxItersPlaceholder(DEFAULT_MODEL_MAX_ITERS).includes(String(DEFAULT_MODEL_MAX_ITERS)),
      `${lang} placeholder must show the default (${DEFAULT_MODEL_MAX_ITERS})`,
    );
    assert.ok(!('maxItersHint' in copy), 'maxItersHint copy was removed together with the hint');
  }
  // WHTEST-1218: the range in the error copy (editor + provider, zh & en) follows the mirrored constants
  const maxText = MAX_MODEL_MAX_ITERS.toLocaleString('en-US');
  assert.match(MODEL_EDITOR_COPY.zh.errMaxIters, new RegExp(`须为 ${MIN_MODEL_MAX_ITERS} – ${maxText} 的整数`));
  assert.match(MODEL_EDITOR_COPY.en.errMaxIters, new RegExp(`between ${MIN_MODEL_MAX_ITERS} and ${maxText};`));
  assert.match(PROVIDER_COPY.zh.errMaxIters, new RegExp(`须为 ${MIN_MODEL_MAX_ITERS} – ${maxText} 的整数`));
  assert.match(PROVIDER_COPY.en.errMaxIters, new RegExp(`between ${MIN_MODEL_MAX_ITERS} and ${maxText};`));
  assert.equal(MODEL_EDITOR_COPY.zh.maxIters, '每轮最大步数');
  assert.equal(MODEL_EDITOR_COPY.en.maxIters, 'Max steps per turn');
});
