import assert from 'node:assert/strict';
import test from 'node:test';
import {
  SilenceDetector,
  clampSilenceDurationMs,
  trimLeadingChunks,
} from '../src/lib/audioSilence.ts';
import {
  TARGET_VOICE_SAMPLE_RATE,
  downsampleFloat32,
  encodeMonoWavBase64,
  encodeMonoWavBytes,
  mergeChannelsToMono,
  uint8ArrayToBase64,
} from '../src/lib/audioWav.ts';
import {
  formatRecordingDuration,
  insertTranscriptAtSelection,
  resolveVoiceComposerSlot,
  sanitizeInternalSettingsPath,
  sanitizePluginActionPath,
} from '../src/pages/chat/chatComposerVoice.ts';
import {
  countNonVoiceComposerActions,
  parseComposerActionSlotItem,
  parseComposerStatusSlotItem,
} from '../src/pages/chat/chatComposerSlots.ts';

function readAscii(bytes: Uint8Array, start: number, len: number): string {
  return String.fromCharCode(...bytes.subarray(start, start + len));
}

test('encodeMonoWavBytes writes valid 16-bit PCM RIFF/WAVE headers and clamped samples', () => {
  const samples = new Float32Array([0, 0.5, -0.5, 1.8, -1.8]);
  const wav = encodeMonoWavBytes(samples, TARGET_VOICE_SAMPLE_RATE);
  const view = new DataView(wav.buffer, wav.byteOffset, wav.byteLength);

  assert.equal(readAscii(wav, 0, 4), 'RIFF');
  assert.equal(view.getUint32(4, true), 36 + samples.length * 2);
  assert.equal(readAscii(wav, 8, 4), 'WAVE');
  assert.equal(readAscii(wav, 12, 4), 'fmt ');
  assert.equal(view.getUint16(20, true), 1); // PCM
  assert.equal(view.getUint16(22, true), 1); // mono
  assert.equal(view.getUint32(24, true), 16000);
  assert.equal(view.getUint16(34, true), 16);
  assert.equal(readAscii(wav, 36, 4), 'data');
  assert.equal(view.getUint32(40, true), samples.length * 2);

  assert.equal(view.getInt16(44, true), 0);
  assert.equal(view.getInt16(46, true), Math.round(0.5 * 0x7fff));
  assert.equal(view.getInt16(48, true), Math.round(-0.5 * 0x8000));
  assert.equal(view.getInt16(50, true), 0x7fff);
  assert.equal(view.getInt16(52, true), -0x8000);
});

test('downsampleFloat32 converts 48kHz to 16kHz and preserves 16kHz passthrough', () => {
  const sr48 = new Float32Array(480);
  sr48.fill(0.25);
  const down = downsampleFloat32(sr48, 48000, 16000);
  assert.equal(down.length, 160);
  assert.ok(Math.abs(down[0] - 0.25) < 1e-6);

  const same = downsampleFloat32(down, 16000, 16000);
  assert.equal(same.length, 160);
  assert.notEqual(same, down);

  const up = downsampleFloat32(new Float32Array([0, 1]), 8000, 16000);
  assert.equal(up.length, 4);
});

test('mergeChannelsToMono and encodeMonoWavBase64 produce decodable WAV base64', () => {
  const ch0 = new Float32Array(1600).fill(0.4);
  const ch1 = new Float32Array(1600).fill(-0.2);
  const mono = mergeChannelsToMono([ch0, ch1]);
  assert.equal(mono.length, 1600);
  assert.ok(Math.abs(mono[0] - 0.1) < 1e-6);

  const encoded = encodeMonoWavBase64(mono, 16000, 16000);
  assert.equal(encoded.mimeType, 'audio/wav');
  assert.equal(encoded.sampleRate, 16000);
  assert.equal(encoded.durationMs, 100);
  assert.equal(encoded.byteLength, 44 + 1600 * 2);

  const decoded = Buffer.from(encoded.audioBase64, 'base64');
  assert.equal(decoded.subarray(0, 4).toString('ascii'), 'RIFF');
  assert.equal(uint8ArrayToBase64(new Uint8Array([0, 1, 2])), 'AAEC');
});

test('sanitizePluginActionPath and sanitizeInternalSettingsPath reject unsafe inputs', () => {
  assert.equal(sanitizePluginActionPath('transcribe'), 'transcribe');
  assert.equal(sanitizePluginActionPath('/api/v1/transcribe/'), 'api/v1/transcribe');
  assert.equal(sanitizePluginActionPath('../secret'), null);
  assert.equal(sanitizePluginActionPath('a/../b'), null);
  assert.equal(sanitizePluginActionPath(''), null);
  assert.equal(sanitizePluginActionPath('bad query?x=1'), null);

  assert.equal(sanitizeInternalSettingsPath('/voice-input'), '/voice-input');
  assert.equal(sanitizeInternalSettingsPath('//evil.example.com'), null);
  assert.equal(sanitizeInternalSettingsPath('https://evil.example.com'), null);
  assert.equal(sanitizeInternalSettingsPath('/voice?tab=1'), null);
});

test('resolveVoiceComposerSlot picks ordered valid voice-input contribution', () => {
  const resolved = resolveVoiceComposerSlot({
    'chat.composer.action': [
      {
        id: 'other.tool',
        label: 'Other',
        order: 1,
        data: { kind: 'other', pluginId: 'com.acme.other' },
      },
      {
        id: 'invalid.voice',
        label: 'Broken Voice',
        order: 5,
        data: {
          kind: 'voice-input',
          pluginId: 'com.acme.broken',
          transcribeAction: '../escape',
        },
      },
      {
        id: 'voice.late',
        label: 'Late Voice',
        order: 50,
        data: {
          kind: 'voice-input',
          pluginId: 'com.acme.late',
          transcribeAction: 'transcribe',
        },
      },
      {
        id: 'voice.primary',
        label: '语音输入',
        order: 20,
        data: {
          kind: 'voice-input',
          pluginId: 'com.wharttest.voice-input',
          transcribeAction: 'transcribe',
          statusAction: 'status',
          settingsPath: '/voice-input',
          maxDurationSec: 120,
        },
      },
    ],
  });

  assert.deepEqual(resolved, {
    slotId: 'voice.primary',
    pluginId: 'com.wharttest.voice-input',
    label: '语音输入',
    transcribeAction: 'transcribe',
    statusAction: 'status',
    settingsPath: '/voice-input',
    maxDurationSec: 60,
    autoStopOnSilence: true,
    silenceMs: 1500,
    autoSend: true,
    continuous: false,
  });

  const customized = resolveVoiceComposerSlot({
    'chat.composer.action': [
      {
        id: 'voice.custom',
        label: 'Custom Voice',
        data: {
          kind: 'voice-input',
          pluginId: 'com.acme.voice',
          transcribeAction: 'transcribe',
          autoStopOnSilence: false,
          autoSend: false,
          continuous: true,
          silenceMs: 9999,
        },
      },
    ],
  });
  assert.deepEqual(customized, {
    slotId: 'voice.custom',
    pluginId: 'com.acme.voice',
    label: 'Custom Voice',
    transcribeAction: 'transcribe',
    statusAction: null,
    settingsPath: null,
    maxDurationSec: 60,
    autoStopOnSilence: false,
    silenceMs: 5000,
    autoSend: false,
    continuous: true,
  });

  assert.equal(resolveVoiceComposerSlot({}), null);
  assert.equal(resolveVoiceComposerSlot(null), null);
});

test('insertTranscriptAtSelection preserves selection, cursor, CJK flow, and English word spacing', () => {
  // Append to empty
  assert.deepEqual(insertTranscriptAtSelection('', '整理本周工作要点', 0, 0), {
    value: '整理本周工作要点',
    caret: 8,
  });

  // Natural Chinese inline insertion without artificial extra ASCII spaces
  assert.deepEqual(insertTranscriptAtSelection('请帮我总结汇报', '本周进展', 3, 5), {
    value: '请帮我本周进展汇报',
    caret: 7,
  });

  // ASCII word boundary insertion adds single separating spaces
  assert.deepEqual(insertTranscriptAtSelection('Hello world', 'beautiful', 6, 6), {
    value: 'Hello beautiful world',
    caret: 15,
  });

  // No surrounding spaces when punctuation borders
  assert.deepEqual(insertTranscriptAtSelection('Check: .', 'status', 7, 7), {
    value: 'Check: status.',
    caret: 13,
  });

  // Fallback when selection bounds missing
  assert.deepEqual(insertTranscriptAtSelection('Draft', 'notes', null, null), {
    value: 'Draft notes',
    caret: 11,
  });

  assert.equal(formatRecordingDuration(0), '00:00');
  assert.equal(formatRecordingDuration(59_400), '00:59');
  assert.equal(formatRecordingDuration(61_000), '01:01');
});

test('clampSilenceDurationMs bounds invalid and out-of-range inputs', () => {
  assert.equal(clampSilenceDurationMs(undefined), 1500);
  assert.equal(clampSilenceDurationMs(null), 1500);
  assert.equal(clampSilenceDurationMs(''), 1500);
  assert.equal(clampSilenceDurationMs(false), 1500);
  assert.equal(clampSilenceDurationMs('abc'), 1500);
  assert.equal(clampSilenceDurationMs(100), 600);
  assert.equal(clampSilenceDurationMs(1800), 1800);
  assert.equal(clampSilenceDurationMs(9000), 5000);
});

test('SilenceDetector detects speech onset, tolerates brief pauses, and stops after trailing silence', () => {
  const detector = new SilenceDetector({ silenceDurationMs: 1500 });
  let now = 0;

  // Initial quiet ambiance (500ms) -> continues without confirming speech.
  for (let i = 0; i < 5; i += 1) {
    now += 100;
    const tick = detector.process(0.004, now, 100);
    assert.equal(tick.hasSpoken, false);
    assert.equal(tick.action, 'continue');
  }

  // User speaks for 400ms -> confirms speech.
  for (let i = 0; i < 4; i += 1) {
    now += 100;
    const tick = detector.process(0.06, now, 100);
    assert.equal(tick.action, 'continue');
  }

  // Brief mid-sentence pause (800ms < 1500ms) -> must NOT trigger stop yet.
  for (let i = 0; i < 8; i += 1) {
    now += 100;
    const tick = detector.process(0.004, now, 100);
    assert.equal(tick.hasSpoken, true);
    assert.equal(tick.action, 'continue');
  }

  // User resumes speaking for 300ms -> resets silence timer.
  for (let i = 0; i < 3; i += 1) {
    now += 100;
    const tick = detector.process(0.055, now, 100);
    assert.equal(tick.silenceMs, 0);
    assert.equal(tick.action, 'continue');
  }

  // Trailing silence reaches 1500ms -> triggers stop_silence.
  for (let i = 0; i < 14; i += 1) {
    now += 100;
    const tick = detector.process(0.004, now, 100);
    assert.equal(tick.action, 'continue');
  }
  now += 100;
  const finalTick = detector.process(0.004, now, 100);
  assert.equal(finalTick.action, 'stop_silence');
  assert.ok(finalTick.silenceMs >= 1500);
});

test('SilenceDetector adapts ambient noise floor and enforces no-speech / click / disabled guards', () => {
  // Noisy room steady 0.014 RMS: should NOT falsely confirm speech when user speaks louder then pauses.
  const noisy = new SilenceDetector({ silenceDurationMs: 1200, noSpeechTimeoutMs: 8000 });
  let now = 0;
  for (let i = 0; i < 10; i += 1) {
    now += 100;
    const tick = noisy.process(0.014, now, 100);
    assert.equal(tick.hasSpoken, false);
    assert.equal(tick.action, 'continue');
  }
  // Speech at 0.09 RMS for 300ms, then back to 0.014 room noise for 1200ms.
  for (let i = 0; i < 3; i += 1) {
    now += 100;
    assert.equal(noisy.process(0.09, now, 100).action, 'continue');
  }
  let stopped = false;
  for (let i = 0; i < 12; i += 1) {
    now += 100;
    const tick = noisy.process(0.014, now, 100);
    if (tick.action === 'stop_silence') stopped = true;
  }
  assert.equal(stopped, true);

  // Isolated 40ms transient click must not count as speech, eventually stops at noSpeechTimeoutMs.
  const quiet = new SilenceDetector({ silenceDurationMs: 1000, noSpeechTimeoutMs: 8000 });
  assert.equal(quiet.process(0.003, 0, 100).hasSpoken, false);
  assert.equal(quiet.process(0.08, 40, 40).hasSpoken, false);
  assert.equal(quiet.process(0.003, 140, 100).hasSpoken, false);
  assert.equal(quiet.process(0.003, 7900, 100).action, 'continue');
  assert.equal(quiet.process(0.003, 8000, 100).action, 'stop_no_speech');

  // Disabled detector never auto-stops.
  const disabled = new SilenceDetector({ enabled: false, silenceDurationMs: 600, noSpeechTimeoutMs: 1000 });
  assert.equal(disabled.process(0.08, 200, 200).action, 'continue');
  assert.equal(disabled.process(0.0, 15000, 200).action, 'continue');
});

test('parseComposerActionSlotItem handles toggle/action/navigate fail-closed and skips voice-input', () => {
  assert.equal(
    parseComposerActionSlotItem({
      id: 'com.wharttest.voice-input.composer',
      label: '语音输入',
      data: { kind: 'voice-input', pluginId: 'com.wharttest.voice-input', transcribeAction: 'transcribe' },
    }),
    null,
  );

  assert.deepEqual(
    parseComposerActionSlotItem({
      id: 'com.acme.search.toggle',
      label: '联网搜索',
      data: {
        kind: 'toggle',
        icon: 'globe',
        showLabel: true,
        toggleAction: '/api/toggle/',
        statusAction: 'status',
        activeStatusText: '已启用联网检索',
        tone: 'active',
      },
    }),
    {
      slotId: 'com.acme.search.toggle',
      pluginId: 'com.acme.search',
      label: '联网搜索',
      kind: 'toggle',
      icon: 'globe',
      showLabel: true,
      invokeAction: null,
      toggleAction: 'api/toggle',
      statusAction: 'status',
      settingsPath: null,
      activeStatusText: '已启用联网检索',
      tone: 'active',
    },
  );

  // Action item with unsafe path traversal is rejected fail-closed.
  assert.equal(
    parseComposerActionSlotItem({
      id: 'com.acme.bad.action',
      label: 'Bad Action',
      data: { kind: 'action', pluginId: 'com.acme.bad', invokeAction: '../secret' },
    }),
    null,
  );

  assert.deepEqual(
    parseComposerActionSlotItem({
      id: 'com.acme.prompts.open',
      label: '模板库',
      path: '/plugins/prompts',
      data: { icon: 'invalid-icon' },
    }),
    {
      slotId: 'com.acme.prompts.open',
      pluginId: 'com.acme.prompts',
      label: '模板库',
      kind: 'navigate',
      icon: 'plug',
      showLabel: false,
      invokeAction: null,
      toggleAction: null,
      statusAction: null,
      settingsPath: '/plugins/prompts',
      activeStatusText: null,
      tone: 'active',
    },
  );
});

test('parseComposerStatusSlotItem and countNonVoiceComposerActions enforce schema, surface, and clamps', () => {
  assert.equal(
    parseComposerStatusSlotItem({
      id: 'com.acme.ctx.hidden',
      label: 'Hidden',
      data: { text: 'Should stay hidden', hidden: true },
    }),
    null,
  );

  assert.deepEqual(
    parseComposerStatusSlotItem({
      id: 'com.acme.ctx.live',
      label: 'Knowledge',
      data: {
        pluginId: 'com.acme.ctx',
        renderMode: 'iframe',
        minHeight: 12,
        tone: 'warning',
        settingsPath: '/knowledge',
      },
    }),
    {
      slotId: 'com.acme.ctx.live',
      pluginId: 'com.acme.ctx',
      label: 'Knowledge',
      mode: 'iframe',
      text: null,
      tone: 'warning',
      statusAction: null,
      settingsPath: '/knowledge',
      actionLabel: null,
      minHeight: 32,
    },
  );

  assert.deepEqual(
    parseComposerStatusSlotItem({
      id: 'com.acme.polled.bar',
      label: 'Status',
      data: {
        pluginId: 'com.acme.polled',
        statusAction: 'composer/status',
        actionLabel: '配置',
        settingsPath: '/polled',
      },
    }),
    {
      slotId: 'com.acme.polled.bar',
      pluginId: 'com.acme.polled',
      label: 'Status',
      mode: 'polled',
      text: null,
      tone: 'active',
      statusAction: 'composer/status',
      settingsPath: '/polled',
      actionLabel: '配置',
      minHeight: 44,
    },
  );

  const slots = {
    'chat.composer.action': [
      {
        id: 'com.wharttest.voice-input.composer',
        data: { kind: 'voice-input', pluginId: 'com.wharttest.voice-input', transcribeAction: 'transcribe' },
      },
      {
        id: 'com.acme.search.toggle',
        data: { kind: 'toggle', pluginId: 'com.acme.search' },
      },
      {
        id: 'com.acme.chatonly.btn',
        data: { kind: 'action', pluginId: 'com.acme.chatonly', invokeAction: 'run', surface: 'chat' },
      },
    ],
  };
  assert.equal(countNonVoiceComposerActions(slots, 'chat'), 2);
  assert.equal(countNonVoiceComposerActions(slots, 'quickchat'), 1);
});

test('trimLeadingChunks drops oldest chunks beyond maxSamples while keeping latest chunk', () => {
  const empty: Float32Array[] = [];
  assert.equal(trimLeadingChunks(empty, 100), 0);

  const chunks = [
    new Float32Array([1, 2, 3, 4]),
    new Float32Array([5, 6, 7, 8]),
    new Float32Array([9, 10]),
  ];
  const remaining = trimLeadingChunks(chunks, 6);
  assert.equal(remaining, 6);
  assert.equal(chunks.length, 2);
  assert.deepEqual(Array.from(chunks[0]), [5, 6, 7, 8]);
  assert.deepEqual(Array.from(chunks[1]), [9, 10]);

  const singleOversized = [
    new Float32Array([1, 2, 3]),
    new Float32Array([4, 5, 6, 7, 8]),
  ];
  const kept = trimLeadingChunks(singleOversized, 2);
  assert.equal(kept, 5);
  assert.equal(singleOversized.length, 1);
  assert.deepEqual(Array.from(singleOversized[0]), [4, 5, 6, 7, 8]);
});
