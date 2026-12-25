import assert from 'node:assert/strict';
import fs from 'node:fs';
import { registerHooks } from 'node:module';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';
import {
  PluginIframeAudioBridge,
  type AudioRecorderLike,
  type PluginAudioBridgeEvent,
} from '../src/host/pluginIframeAudio.ts';
import {
  parseComposerActionSlotItem,
  parseComposerStatusSlotItem,
} from '../src/pages/chat/chatComposerSlots.ts';
import {
  evaluateSendWatchdog,
  resolveVoiceComposerSlot,
  shouldBlockVoiceResumeForDraft,
  shouldPauseListeningWhenSending,
  shouldStopVoiceOnSessionChange,
} from '../src/pages/chat/chatComposerVoice.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '../../..');
const webSrc = path.resolve(__dirname, '../src');

// Allow importing browser source modules that use extensionless relative TS imports (e.g. audioCapture.ts).
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      (specifier.startsWith('./') || specifier.startsWith('../')) &&
      !path.extname(specifier) &&
      context.parentURL?.startsWith('file://')
    ) {
      const parentDir = path.dirname(fileURLToPath(context.parentURL));
      const candidateTs = path.resolve(parentDir, `${specifier}.ts`);
      if (fs.existsSync(candidateTs)) {
        return { url: pathToFileURL(candidateTs).href, shortCircuit: true };
      }
    }
    return nextResolve(specifier, context);
  },
});

interface Deferred<T> {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (err: unknown) => void;
}

function createDeferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (err: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

interface FakeTrack {
  stopped: boolean;
  stop: () => void;
}

function createFakeStream(): { stream: MediaStream; track: FakeTrack } {
  const track: FakeTrack = {
    stopped: false,
    stop() {
      this.stopped = true;
    },
  };
  const stream = {
    getTracks: () => [track],
  } as unknown as MediaStream;
  return { stream, track };
}

interface FakeAudioContextInstance {
  state: 'running' | 'suspended' | 'closed';
  sampleRate: number;
  closed: boolean;
  processor: {
    onaudioprocess: ((ev: AudioProcessingEvent) => void) | null;
    connect: () => void;
    disconnect: () => void;
  };
  resume: () => Promise<void>;
  close: () => Promise<void>;
  createMediaStreamSource: () => { connect: () => void; disconnect: () => void };
  createScriptProcessor: () => FakeAudioContextInstance['processor'];
  createGain: () => { gain: { value: number }; connect: () => void; disconnect: () => void };
  destination: Record<string, never>;
}

function installAudioEnv(options: {
  getUserMedia: () => Promise<MediaStream>;
  initialCtxState?: 'running' | 'suspended';
  onResume?: (ctx: FakeAudioContextInstance) => Promise<void>;
}) {
  const originalWindow = (globalThis as Record<string, unknown>).window;
  const originalNavigator = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  const createdContexts: FakeAudioContextInstance[] = [];

  class FakeAudioContext implements FakeAudioContextInstance {
    state: 'running' | 'suspended' | 'closed' = options.initialCtxState ?? 'running';
    sampleRate = 16_000;
    closed = false;
    destination: Record<string, never> = {};
    processor = {
      onaudioprocess: null as ((ev: AudioProcessingEvent) => void) | null,
      connect: () => {},
      disconnect: () => {},
    };

    constructor() {
      createdContexts.push(this);
    }

    async resume(): Promise<void> {
      if (options.onResume) {
        await options.onResume(this);
      }
      if (this.state === 'suspended') {
        this.state = 'running';
      }
    }

    async close(): Promise<void> {
      this.closed = true;
      this.state = 'closed';
    }

    createMediaStreamSource() {
      return { connect: () => {}, disconnect: () => {} };
    }

    createScriptProcessor() {
      return this.processor;
    }

    createGain() {
      return { gain: { value: 0 }, connect: () => {}, disconnect: () => {} };
    }
  }

  (globalThis as Record<string, unknown>).window = {
    AudioContext: FakeAudioContext,
    setTimeout: globalThis.setTimeout.bind(globalThis),
    clearTimeout: globalThis.clearTimeout.bind(globalThis),
  };
  Object.defineProperty(globalThis, 'navigator', {
    configurable: true,
    value: {
      mediaDevices: {
        getUserMedia: options.getUserMedia,
      },
    },
  });

  return {
    createdContexts,
    restore() {
      if (originalWindow === undefined) {
        delete (globalThis as Record<string, unknown>).window;
      } else {
        (globalThis as Record<string, unknown>).window = originalWindow;
      }
      if (originalNavigator) {
        Object.defineProperty(globalThis, 'navigator', originalNavigator);
      } else {
        delete (globalThis as Record<string, unknown>).navigator;
      }
    },
  };
}

test('WHTEST-655: cancel() during pending getUserMedia stops tracks, aborts start, and never fires onAutoStop', async () => {
  const { AudioCaptureError, VoiceRecorderController } = await import(
    '../src/lib/audioCapture.ts'
  );
  const gumDeferred = createDeferred<MediaStream>();
  const env = installAudioEnv({ getUserMedia: () => gumDeferred.promise });

  try {
    const controller = new VoiceRecorderController();
    let autoStopped = false;
    const startPromise = controller.start({
      maxDurationMs: 1000,
      onAutoStop: () => {
        autoStopped = true;
      },
    });

    // Cancel while getUserMedia permission prompt is still pending.
    controller.cancel();

    // User subsequently clicks "Allow" on the stale permission dialog.
    const { stream, track } = createFakeStream();
    gumDeferred.resolve(stream);

    await assert.rejects(startPromise, (err: unknown) => {
      assert.ok(err instanceof AudioCaptureError);
      assert.equal(err.code, 'CAPTURE_FAILED');
      return true;
    });

    assert.equal(track.stopped, true, 'MediaStream track must be stopped immediately');
    assert.equal(controller.isRecording(), false, 'controller must not enter recording state');
    assert.equal(env.createdContexts.length, 0, 'AudioContext must not even be allocated');
    assert.equal(autoStopped, false, 'stale onAutoStop must never fire');
  } finally {
    env.restore();
  }
});

test('WHTEST-655: cancel() during pending AudioContext.resume() stops tracks, closes AudioContext, and does not clobber a newer start()', async () => {
  const { AudioCaptureError, VoiceRecorderController } = await import(
    '../src/lib/audioCapture.ts'
  );
  const firstResume = createDeferred<void>();
  let resumeCalls = 0;
  const streams: Array<{ stream: MediaStream; track: FakeTrack }> = [];

  const env = installAudioEnv({
    initialCtxState: 'suspended',
    getUserMedia: async () => {
      const pair = createFakeStream();
      streams.push(pair);
      return pair.stream;
    },
    onResume: async () => {
      resumeCalls += 1;
      if (resumeCalls === 1) {
        await firstResume.promise;
      }
    },
  });

  try {
    const controller = new VoiceRecorderController();
    const firstStart = controller.start({ maxDurationMs: 5000 });
    // Yield so first start enters audioCtx.resume().
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(env.createdContexts.length, 1);

    // Start a second recording on the same controller while first resume() is still pending.
    const secondStart = await controller.start({ maxDurationMs: 5000 });
    assert.equal(secondStart.maxDurationMs, 5000);
    assert.equal(controller.isRecording(), true);
    assert.equal(env.createdContexts.length, 2);

    // Now the first audioCtx.resume() resolves — it must clean up ONLY its own stream/ctx.
    firstResume.resolve();
    await assert.rejects(firstStart, (err: unknown) => err instanceof AudioCaptureError);

    assert.equal(streams[0].track.stopped, true, 'superseded stream track must be stopped');
    assert.equal(env.createdContexts[0].closed, true, 'superseded AudioContext must be closed');
    assert.equal(streams[1].track.stopped, false, 'active stream track must remain live');
    assert.equal(env.createdContexts[1].closed, false, 'active AudioContext must remain open');
    assert.equal(controller.isRecording(), true, 'active recording must remain active');

    controller.cancel();
    assert.equal(streams[1].track.stopped, true);
  } finally {
    env.restore();
  }
});

test('WHTEST-657: PluginIframeAudioBridge drops stale onLevel/onAutoStop/onNoSpeech/onError from replaced recorders', async () => {
  interface ControlledRecorder extends AudioRecorderLike {
    cancelled: boolean;
    startDeferred: Deferred<{ maxDurationMs: number }>;
    callbacks: {
      onLevel?: (level: number, dur: number, max: number) => void;
      onAutoStop?: (res: {
        audioBase64: string;
        mimeType: 'audio/wav';
        sampleRate: number;
        durationMs: number;
        byteLength: number;
      }, reason: 'max_duration' | 'silence') => void;
      onNoSpeech?: () => void;
      onError?: (err: { code: 'CAPTURE_FAILED'; message: string; name: string }) => void;
    };
  }

  const recorders: ControlledRecorder[] = [];
  const events: PluginAudioBridgeEvent[] = [];
  let bridgeActive = true;

  const bridge = new PluginIframeAudioBridge({
    createRecorder: () => {
      const rec: ControlledRecorder = {
        cancelled: false,
        startDeferred: createDeferred(),
        callbacks: {},
        async start(opts) {
          this.callbacks = (opts ?? {}) as ControlledRecorder['callbacks'];
          return this.startDeferred.promise;
        },
        async stop() {
          return {
            audioBase64: 'AAA=',
            mimeType: 'audio/wav',
            sampleRate: 16000,
            durationMs: 500,
            byteLength: 44,
          };
        },
        cancel() {
          this.cancelled = true;
        },
      };
      recorders.push(rec);
      return rec;
    },
    isBridgeActive: () => bridgeActive,
    postEvent: (evt) => events.push(evt),
  });

  // First host.audio.start is still awaiting permission.
  const firstStart = bridge.start({ maxDurationMs: 10_000 });
  assert.equal(recorders.length, 1);

  // Second host.audio.start supersedes the first recorder.
  const secondStart = bridge.start({ maxDurationMs: 20_000 });
  assert.equal(recorders.length, 2);
  assert.equal(recorders[0].cancelled, true, 'replaced recorder must be cancelled');

  // Even if replaced recorder #1 resolves late and fires every callback, NONE may post to port.
  recorders[0].startDeferred.resolve({ maxDurationMs: 10_000 });
  await assert.rejects(firstStart, /cancelled or superseded/i);

  recorders[0].callbacks.onLevel?.(0.8, 500, 10_000);
  recorders[0].callbacks.onAutoStop?.(
    {
      audioBase64: 'STALE',
      mimeType: 'audio/wav',
      sampleRate: 16000,
      durationMs: 1200,
      byteLength: 100,
    },
    'max_duration',
  );
  recorders[0].callbacks.onNoSpeech?.();
  recorders[0].callbacks.onError?.({
    name: 'AudioCaptureError',
    code: 'CAPTURE_FAILED',
    message: 'stale error',
  });
  assert.equal(events.length, 0, 'stale recorder must emit zero bridge events');

  // Active recorder #2 starts and its callbacks DO emit properly.
  recorders[1].startDeferred.resolve({ maxDurationMs: 20_000 });
  assert.deepEqual(await secondStart, { recording: true, maxDurationMs: 20_000 });

  recorders[1].callbacks.onLevel?.(0.5, 250, 20_000);
  recorders[1].callbacks.onAutoStop?.(
    {
      audioBase64: 'FRESH',
      mimeType: 'audio/wav',
      sampleRate: 16000,
      durationMs: 900,
      byteLength: 88,
    },
    'silence',
  );
  assert.equal(events.length, 2);
  assert.equal(events[0].topic, 'host.audio.level');
  assert.equal(events[1].topic, 'host.audio.stopped');
  assert.equal(events[1].payload.audioBase64, 'FRESH');
  assert.equal(events[1].payload.reason, 'silence');

  // Revoked bridge suppresses events even from the owned recorder.
  const thirdStart = bridge.start({ maxDurationMs: 10_000 });
  bridgeActive = false;
  recorders[2].startDeferred.resolve({ maxDurationMs: 10_000 });
  await assert.rejects(thirdStart, /cancelled or superseded/i);
  assert.equal(recorders[2].cancelled, true);

  // Verify PluginIframe wires audio RPCs & closeBridgePort through PluginIframeAudioBridge.
  const iframeSrc = fs.readFileSync(path.join(webSrc, 'host/PluginIframe.tsx'), 'utf8');
  assert.match(iframeSrc, /new PluginIframeAudioBridge\(/);
  assert.match(iframeSrc, /audioBridgeRef\.current\?\.cancel\(\)/);
  assert.match(iframeSrc, /getAudioBridge\(\)\.start\(params\)/);
  assert.match(iframeSrc, /getAudioBridge\(\)\.stop\(\)/);
  assert.match(iframeSrc, /getAudioBridge\(\)\.cancel\(\)/);
});

test('WHTEST-659: single-character segment plugin IDs match backend PLUGIN_ID_RE across voice/action/status slots', () => {
  const validSingleCharIds = ['com.a.voice', 'io.x.ui', 'a.b', 'a.b.c', 'com.0.voice-1'];
  for (const pluginId of validSingleCharIds) {
    const voice = resolveVoiceComposerSlot({
      'chat.composer.action': [
        {
          id: `${pluginId}.mic`,
          label: 'Voice',
          data: { kind: 'voice-input', pluginId, transcribeAction: 'transcribe' },
        },
      ],
    });
    assert.equal(voice?.pluginId, pluginId, `voice slot should accept ${pluginId}`);

    const action = parseComposerActionSlotItem({
      id: `${pluginId}.toggle`,
      label: 'Toggle',
      data: { kind: 'toggle' },
    });
    assert.equal(action?.pluginId, pluginId, `action slot should accept ${pluginId}`);

    const status = parseComposerStatusSlotItem({
      id: `${pluginId}.bar`,
      label: 'Status',
      data: { text: 'Active' },
    });
    assert.equal(status?.pluginId, pluginId, `status slot should accept ${pluginId}`);
  }

  const invalidIds = [
    'single',
    'com..voice',
    '.com.voice',
    'com.voice.',
    'com.-a.voice',
    'Com.a.voice',
    'com.a/voice',
    'com.a voice',
  ];
  for (const badId of invalidIds) {
    assert.equal(
      resolveVoiceComposerSlot({
        'chat.composer.action': [
          {
            id: 'bad.voice',
            data: { kind: 'voice-input', pluginId: badId, transcribeAction: 'transcribe' },
          },
        ],
      }),
      null,
      `voice slot must reject ${badId}`,
    );
    assert.equal(
      parseComposerActionSlotItem({
        id: 'badslot',
        data: { kind: 'toggle', pluginId: badId },
      }),
      null,
      `action slot must reject explicit pluginId ${badId}`,
    );
    assert.equal(
      parseComposerActionSlotItem({
        id: badId,
        data: { kind: 'toggle' },
      }),
      null,
      `action slot must reject derived id ${badId}`,
    );
    assert.equal(
      parseComposerStatusSlotItem({
        id: 'badslot',
        data: { pluginId: badId, text: 'Active' },
      }),
      null,
      `status slot must reject explicit pluginId ${badId}`,
    );
    assert.equal(
      parseComposerStatusSlotItem({
        id: badId,
        data: { text: 'Active' },
      }),
      null,
      `status slot must reject derived id ${badId}`,
    );
  }
});

test('WHTEST-660: resolveVoiceComposerSlot filters by data.surface consistently with Slot contextData', () => {
  const dualSurfaceSlots = {
    'chat.composer.action': [
      {
        id: 'voice.quickchat',
        label: 'QuickChat Mic',
        order: 10,
        data: {
          kind: 'voice-input',
          pluginId: 'com.acme.qc-voice',
          transcribeAction: 'transcribe',
          surface: 'quickchat',
        },
      },
      {
        id: 'voice.chat',
        label: 'Chat Mic',
        order: 20,
        data: {
          kind: 'voice-input',
          pluginId: 'com.acme.chat-voice',
          transcribeAction: 'transcribe',
          surface: 'chat',
        },
      },
    ],
  };

  assert.equal(resolveVoiceComposerSlot(dualSurfaceSlots, 'chat')?.slotId, 'voice.chat');
  assert.equal(resolveVoiceComposerSlot(dualSurfaceSlots, 'quickchat')?.slotId, 'voice.quickchat');

  // Single surface contribution returns null on the non-matching surface (so voice.visible is false).
  const chatOnlySlots = {
    'chat.composer.action': [dualSurfaceSlots['chat.composer.action'][1]],
  };
  assert.equal(resolveVoiceComposerSlot(chatOnlySlots, 'chat')?.slotId, 'voice.chat');
  assert.equal(resolveVoiceComposerSlot(chatOnlySlots, 'quickchat'), null);

  // Universal contribution (no surface) matches both chat and quickchat.
  const universalSlots = {
    'chat.composer.action': [
      {
        id: 'voice.all',
        label: 'Universal Mic',
        order: 30,
        data: {
          kind: 'voice-input',
          pluginId: 'com.acme.all-voice',
          transcribeAction: 'transcribe',
        },
      },
    ],
  };
  assert.equal(resolveVoiceComposerSlot(universalSlots, 'chat')?.slotId, 'voice.all');
  assert.equal(resolveVoiceComposerSlot(universalSlots, 'quickchat')?.slotId, 'voice.all');

  // Verify both composers pass explicit surface into useChatComposerVoice.
  const chatComposerSrc = fs.readFileSync(
    path.join(webSrc, 'pages/chat/ChatPage.composer.tsx'),
    'utf8',
  );
  const quickComposerSrc = fs.readFileSync(
    path.join(webSrc, 'host/quickchat/QuickChatWidget.composer.tsx'),
    'utf8',
  );
  assert.match(chatComposerSrc, /useChatComposerVoice\(\{[\s\S]*?surface:\s*'chat'/);
  assert.match(quickComposerSrc, /useChatComposerVoice\(\{[\s\S]*?surface:\s*'quickchat'/);
});

test('WHTEST-668: continuous defaults to false (opt-in) when omitted and contract documents default', () => {
  const omitted = resolveVoiceComposerSlot({
    'chat.composer.action': [
      {
        id: 'voice.legacy',
        label: 'Legacy Voice',
        data: {
          kind: 'voice-input',
          pluginId: 'com.acme.legacy-voice',
          transcribeAction: 'transcribe',
        },
      },
    ],
  });
  assert.equal(omitted?.continuous, false, 'omitted continuous must default to false');

  const explicitFalse = resolveVoiceComposerSlot({
    'chat.composer.action': [
      {
        id: 'voice.off',
        data: {
          kind: 'voice-input',
          pluginId: 'com.acme.voice-off',
          transcribeAction: 'transcribe',
          continuous: false,
        },
      },
    ],
  });
  assert.equal(explicitFalse?.continuous, false);

  const explicitTrue = resolveVoiceComposerSlot({
    'chat.composer.action': [
      {
        id: 'voice.on',
        data: {
          kind: 'voice-input',
          pluginId: 'com.acme.voice-on',
          transcribeAction: 'transcribe',
          continuous: true,
        },
      },
    ],
  });
  assert.equal(explicitTrue?.continuous, true);

  const contractDoc = fs.readFileSync(path.join(repoRoot, 'docs/前端插件契约.md'), 'utf8');
  assert.match(contractDoc, /continuous\?`（默认 `false`/);
});

test('WHTEST-656: starting phase, recorder replacement cancel, and ownership guards prevent double-click dual recorders', () => {
  const voiceActionSrc = fs.readFileSync(
    path.join(webSrc, 'pages/chat/ChatComposerVoiceAction.tsx'),
    'utf8',
  );
  assert.match(voiceActionSrc, /starting:\s*phase === 'starting'/);
  assert.match(voiceActionSrc, /updatePhase\('starting'\)/);
  assert.match(voiceActionSrc, /if \(phaseRef\.current === 'starting'\)/);
  assert.match(voiceActionSrc, /controller\.starting \|\|/);

  // Ensure onLevel, onAutoStop, onNoSpeech, onError, .then, and .catch all verify recorderRef.current === recorder.
  const ownershipChecks = voiceActionSrc.match(/recorderRef\.current !== recorder/g) ?? [];
  assert.ok(
    ownershipChecks.length >= 6,
    `expected >= 6 recorderRef ownership guards, found ${ownershipChecks.length}`,
  );
});

test('WHTEST-665: failed send restoring draft halts continuous loop instead of resuming and concatenating next utterance', () => {
  assert.equal(shouldBlockVoiceResumeForDraft(''), false);
  assert.equal(shouldBlockVoiceResumeForDraft('   \n\t '), false);
  assert.equal(shouldBlockVoiceResumeForDraft('failed message restored'), true);

  assert.equal(
    evaluateSendWatchdog({
      sending: false,
      autoSendInFlight: false,
      draftValue: 'restored failed draft',
    }),
    'stop_draft_present',
  );
  assert.equal(
    evaluateSendWatchdog({
      sending: false,
      autoSendInFlight: false,
      draftValue: '   ',
    }),
    'resume',
  );

  // Verify ChatComposerVoiceAction checks shouldBlockVoiceResumeForDraft in waiting_reply and empty-retry timers.
  const voiceActionSrc = fs.readFileSync(
    path.join(webSrc, 'pages/chat/ChatComposerVoiceAction.tsx'),
    'utf8',
  );
  const draftGuards = voiceActionSrc.match(/shouldBlockVoiceResumeForDraft\(latestValueRef\.current\)/g) ?? [];
  assert.ok(
    draftGuards.length >= 4,
    `expected >= 4 draft-block guards (empty retry + waiting_reply), found ${draftGuards.length}`,
  );
});

test('WHTEST-666: slow createSession (>1.5s) holds watchdog and sending=true pauses listening during starting/recording', () => {
  // Watchdog must wait whenever sending OR async onAutoSend (e.g. createSession >1.5s) is in flight.
  assert.equal(
    evaluateSendWatchdog({ sending: true, autoSendInFlight: false, draftValue: '' }),
    'wait',
  );
  assert.equal(
    evaluateSendWatchdog({ sending: false, autoSendInFlight: true, draftValue: '' }),
    'wait',
  );

  // If sending arrives while continuous mode is starting or recording, mic must pause into waiting_reply.
  assert.equal(
    shouldPauseListeningWhenSending({ phase: 'recording', continuousActive: true, sending: true }),
    true,
  );
  assert.equal(
    shouldPauseListeningWhenSending({ phase: 'starting', continuousActive: true, sending: true }),
    true,
  );
  assert.equal(
    shouldPauseListeningWhenSending({ phase: 'recording', continuousActive: false, sending: true }),
    false,
  );
  assert.equal(
    shouldPauseListeningWhenSending({ phase: 'waiting_reply', continuousActive: true, sending: true }),
    false,
  );

  // Verify ChatStreamStore exposes creatingSession on SessionStreamState and notifies listeners.
  const storeSrc = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatStreamStore.ts'), 'utf8');
  assert.match(storeSrc, /creatingSession:\s*boolean/);
  assert.match(storeSrc, /this\.creatingSession = true;\s*this\.emit\(\);/);
  assert.match(storeSrc, /this\.creatingSession \? CREATING_STREAM_STATE : IDLE_STREAM_STATE/);

  // Verify ChatPage and QuickChatWidget forward creatingSession and return the send Promise from onAutoSend.
  const chatPageSrc = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatPage.tsx'), 'utf8');
  const qcSrc = fs.readFileSync(path.join(webSrc, 'host/quickchat/QuickChatWidget.tsx'), 'utf8');
  assert.match(chatPageSrc, /creatingSession=\{stream\.creatingSession\}/);
  assert.match(chatPageSrc, /onAutoSend=\{\(text\) => send\(text\)\}/);
  assert.match(qcSrc, /creatingSession=\{stream\.creatingSession\}/);
  assert.match(qcSrc, /onAutoSend=\{\(text\) => sendMessage\(text\)\}/);
});

test('WHTEST-667: switching sessions or starting new chat stops continuous voice while preserving first-message session adoption', () => {
  // No change -> stay active.
  assert.equal(
    shouldStopVoiceOnSessionChange({
      previousSessionId: 'sess-a',
      nextSessionId: 'sess-a',
      previousSwitchSeq: 1,
      nextSwitchSeq: 1,
      awaitingAutoSendFromNewSession: false,
    }),
    false,
  );

  // Switching session A -> B -> MUST stop.
  assert.equal(
    shouldStopVoiceOnSessionChange({
      previousSessionId: 'sess-a',
      nextSessionId: 'sess-b',
      previousSwitchSeq: 1,
      nextSwitchSeq: 2,
      awaitingAutoSendFromNewSession: false,
    }),
    true,
  );

  // Starting new chat A -> null -> MUST stop.
  assert.equal(
    shouldStopVoiceOnSessionChange({
      previousSessionId: 'sess-a',
      nextSessionId: null,
      previousSwitchSeq: 1,
      nextSwitchSeq: 2,
      awaitingAutoSendFromNewSession: false,
    }),
    true,
  );

  // Clicking New Chat while already on null (switchSeq incremented) -> MUST stop.
  assert.equal(
    shouldStopVoiceOnSessionChange({
      previousSessionId: null,
      nextSessionId: null,
      previousSwitchSeq: 1,
      nextSwitchSeq: 2,
      awaitingAutoSendFromNewSession: false,
    }),
    true,
  );

  // Clicking sidebar session B while listening on new chat (null -> B, not adopting auto-send) -> MUST stop.
  assert.equal(
    shouldStopVoiceOnSessionChange({
      previousSessionId: null,
      nextSessionId: 'sess-b',
      previousSwitchSeq: 1,
      nextSwitchSeq: 2,
      awaitingAutoSendFromNewSession: false,
    }),
    true,
  );

  // Explicitly clicking sidebar session B even while auto-send createSession was pending (switchSeq changed) -> MUST stop.
  assert.equal(
    shouldStopVoiceOnSessionChange({
      previousSessionId: null,
      nextSessionId: 'sess-b',
      previousSwitchSeq: 1,
      nextSwitchSeq: 2,
      awaitingAutoSendFromNewSession: true,
    }),
    true,
  );

  // Adopting newly minted session ID for the first continuous-voice message (null -> created.id, switchSeq unchanged) -> KEEP ALIVE.
  assert.equal(
    shouldStopVoiceOnSessionChange({
      previousSessionId: null,
      nextSessionId: 'sess-created',
      previousSwitchSeq: 1,
      nextSwitchSeq: 1,
      awaitingAutoSendFromNewSession: true,
    }),
    false,
  );

  // Verify ChatPage and QuickChatWidget wire sessionId + sessionSwitchSeq to their composers.
  const chatPageSrc = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatPage.tsx'), 'utf8');
  const qcSrc = fs.readFileSync(path.join(webSrc, 'host/quickchat/QuickChatWidget.tsx'), 'utf8');
  assert.match(chatPageSrc, /sessionId=\{activeId\}/);
  assert.match(chatPageSrc, /sessionSwitchSeq=\{sessionSwitchSeq\}/);
  assert.match(qcSrc, /sessionId=\{activeSessionId\}/);
  assert.match(qcSrc, /sessionSwitchSeq=\{sessionSwitchSeq\}/);
});
