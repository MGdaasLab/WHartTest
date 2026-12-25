import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import App from '../../App';
import { HostProvider } from '../../hooks/useHost';
import {
  BridgeMock,
  installBridge,
  makeStatusHandler,
  sampleSetup,
  sampleStatus,
  type RpcHandler,
} from '../../test/bridgeMock';
import type { VoiceStatus } from '../../types';

vi.mock('../../audio', async () => ({
  ...(await vi.importActual<Record<string, unknown>>('../../audio')),
  decodeAudioFileToWavBase64: vi.fn().mockResolvedValue({ audioBase64: 'QUJD', durationMs: 500 }),
}));

let bridge: BridgeMock;
let handler: RpcHandler;

function renderPage() {
  // Same composition as main.tsx: the provider feeds App through real bridge RPCs.
  return render(
    <HostProvider>
      <App />
    </HostProvider>,
  );
}

beforeEach(() => {
  handler = makeStatusHandler(sampleStatus(), sampleSetup());
  bridge = installBridge(new BridgeMock({ rpcHandler: (method, params) => handler(method, params) }));
});

afterEach(() => cleanup());

async function renderReady() {
  renderPage();
  await screen.findByText('说出来，记下来');
  await screen.findByTestId('components-summary');
}

function configUpdates(): Record<string, unknown>[] {
  return bridge.invokeCalls.filter((c) => c.action === 'config/update').map((c) => c.payload);
}

describe('VoiceInputPage — status rendering', () => {
  it('renders header, master switch and all four components', async () => {
    await renderReady();
    expect(screen.getByRole('heading', { level: 1, name: '语音输入' })).toBeTruthy();
    expect(screen.getByText('com.wharttest.voice-input')).toBeTruthy();
    expect(screen.getByText('v0.1.0')).toBeTruthy();
    expect(((screen.getByTestId('master-switch')) as HTMLElement).getAttribute('aria-checked')).toBe('true');
    expect(((screen.getByTestId('components-summary')) as HTMLElement).textContent).toContain('共 4 个 · 4 已启用');
    expect(screen.getByText('SenseVoice 本地识别')).toBeTruthy();
    expect(screen.getByText('语音转写接口')).toBeTruthy();
    expect(screen.getByText('录音输入')).toBeTruthy();
  });

  it('maps needs_setup status to the 待配置 badge', async () => {
    const status = sampleStatus();
    if (status.components) status.components[0] = { ...status.components[0], status: 'needs_setup' };
    handler = makeStatusHandler(status, sampleSetup());
    await renderReady();
    expect(((screen.getByTestId('comp-status-speech-to-text')) as HTMLElement).textContent).toContain('待配置');
  });
});

describe('VoiceInputPage — master switch & component toggles', () => {
  it('toggles the master switch via config/update', async () => {
    await renderReady();
    fireEvent.click(screen.getByTestId('master-switch'));
    await waitFor(() => expect(configUpdates()).toContainEqual({ enabled: false }));
  });

  it('toggles a single component via its config key', async () => {
    await renderReady();
    fireEvent.click(screen.getByTestId('comp-switch-speech-to-text'));
    await waitFor(() =>
      expect(configUpdates()).toContainEqual({ components: { speechToText: false } }),
    );
  });

  it('keeps status.components an array after a component toggle (config/update mock parity)', async () => {
    // 回归（J1dwnddM9JLbTq3X）：config/update 响应里的 components 一旦被 mock 展开成对象，
    // 页面 enabledCount 的 .filter 会抛 TypeError，整个套件以 unhandled error 退出 1。
    await renderReady();
    fireEvent.click(screen.getByTestId('comp-switch-speech-to-text'));
    await waitFor(() =>
      expect(screen.getByTestId('components-summary').textContent).toContain('3 已启用'),
    );
    expect(screen.getByText('语音识别')).toBeTruthy();
    expect(screen.getByTestId('comp-switch-speech-to-text').getAttribute('aria-checked')).toBe('false');
  });
});

describe('VoiceInputPage — english context', () => {
  it('renders language-aware component titles in English', async () => {
    // 回归（J1dwnddMSABe4y4k）：title 变量已按 lang 计算，但卡片标题此前仍渲染 comp.title。
    const base = makeStatusHandler(sampleStatus(), sampleSetup());
    handler = (method, params) => {
      if (method === 'host.context') return { mode: 'light', language: 'en' };
      return base(method, params);
    };
    renderPage();
    await screen.findByText('Speak it, jot it down');
    await screen.findByTestId('components-summary');
    expect(screen.getByRole('heading', { level: 1, name: 'Voice Input' })).toBeTruthy();
    expect(screen.getByText('Speech Recognition')).toBeTruthy();
    expect(screen.getByText('SenseVoice Local ASR')).toBeTruthy();
    expect(screen.getByText('Speech-to-Text API')).toBeTruthy();
    expect(screen.getByText('Composer Voice Input')).toBeTruthy();
    expect(screen.queryByText('语音识别')).toBeNull();
  });
});

describe('VoiceInputPage — speech-to-text provider panel', () => {
  async function expandStt() {
    await renderReady();
    fireEvent.click(screen.getByTestId('btn-expand-speech-to-text'));
    await screen.findByTestId('panel-speech-to-text');
  }

  it('shows provider cards and switches the active engine', async () => {
    await expandStt();
    expect(((screen.getByTestId('provider-card-sensevoice')) as HTMLElement).getAttribute('aria-pressed')).toBe('true');
    fireEvent.click(screen.getByTestId('provider-card-openai'));
    await waitFor(() => expect(configUpdates()).toContainEqual({ activeProvider: 'openai' }));
  });

  it('saves the OpenAI-compatible settings and clears the stored key', async () => {
    await expandStt();
    expect(((screen.getByTestId('oa-key-note')) as HTMLElement).textContent).toContain('sk-***abcd');
    fireEvent.change(screen.getByLabelText('Base URL（如 https://api.openai.com/v1）'), { target: { value: 'https://api.siliconflow.cn/v1' } });
    fireEvent.change(screen.getByLabelText('模型名称'), { target: { value: 'FunAudioLLM/SenseVoiceSmall' } });
    fireEvent.change(screen.getByLabelText('指定语言（可选，如 zh / en，留空自动）'), { target: { value: 'zh' } });
    fireEvent.change(screen.getByLabelText('API Key（留空表示保留已保存密钥）'), { target: { value: 'sk-new' } });
    const saveButtons = screen.getAllByTestId('panel-save');
    fireEvent.click(saveButtons[0]);
    await waitFor(() =>
      expect(configUpdates()).toContainEqual({
        openai: {
          baseUrl: 'https://api.siliconflow.cn/v1',
          model: 'FunAudioLLM/SenseVoiceSmall',
          language: 'zh',
          apiKey: 'sk-new',
        },
      }),
    );
    fireEvent.click(screen.getByTestId('btn-clear-oa-key'));
    await waitFor(() =>
      expect(configUpdates()).toContainEqual({ openai: { clearApiKey: true } }),
    );
  });
});

describe('VoiceInputPage — SenseVoice panel', () => {
  async function expandSv() {
    await renderReady();
    fireEvent.click(screen.getByTestId('btn-expand-speech-to-text-sensevoice'));
    await screen.findByTestId('panel-sensevoice');
  }

  it('renders dependency and model checklist', async () => {
    await expandSv();
    expect(((screen.getByTestId('dep-pill')) as HTMLElement).textContent).toContain('已安装 1.10.42');
    expect(((screen.getByTestId('model-pill')) as HTMLElement).textContent).toContain('模型已就绪（约 155 MB）');
    expect(((screen.getByTestId('model-dir')) as HTMLElement).textContent).toContain('plugin-data/voice/models');
  });

  it('copies the sherpa-onnx package name', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    await expandSv();
    fireEvent.click(screen.getByTestId('btn-copy-pkg'));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('sherpa-onnx'));
    expect(((await screen.findByTestId('banner')) as HTMLElement).textContent).toContain('已复制包名：sherpa-onnx');
  });

  it('downloads the model with a custom mirror URL', async () => {
    await expandSv();
    fireEvent.change(screen.getByLabelText('模型下载地址（支持镜像）'), { target: { value: 'https://hf-mirror.com/model.zip' } });
    fireEvent.click(screen.getByTestId('btn-model-download'));
    await waitFor(() => expect(bridge.invokeCalls.some((c) => c.action === 'model/download' && c.payload.url === 'https://hf-mirror.com/model.zip')).toBe(true));
  });

  it('deletes the cached model and refreshes status', async () => {
    await expandSv();
    fireEvent.click(screen.getByTestId('btn-model-delete'));
    await waitFor(() => expect(bridge.invokeCalls.some((c) => c.action === 'model/delete')).toBe(true));
  });

  it('toggles ITN and saves local ASR settings', async () => {
    await expandSv();
    fireEvent.click(screen.getByTestId('sv-itn-switch'));
    await waitFor(() => expect(configUpdates()).toContainEqual({ sensevoice: { useItn: false } }));
    fireEvent.change(screen.getByLabelText('CPU 线程数'), { target: { value: '4' } });
    fireEvent.change(screen.getByLabelText('自定义本地模型目录（可选，留空使用托管目录）'), { target: { value: 'models/custom' } });
    const saveButtons = screen.getAllByTestId('panel-save');
    fireEvent.click(saveButtons.find((el) => el.closest('[data-testid="panel-sensevoice"]'))!);
    await waitFor(() =>
      expect(configUpdates()).toContainEqual({
        sensevoice: {
          language: 'auto',
          numThreads: 4,
          downloadUrl: '',
          customModelDir: 'models/custom',
        },
      }),
    );
  });
});

describe('VoiceInputPage — api endpoint panel', () => {
  it('shows the endpoint contract and tests readiness', async () => {
    await renderReady();
    fireEvent.click(screen.getByTestId('btn-expand-api-speech-to-text'));
    await screen.findByTestId('panel-api-speech-to-text');
    expect(((screen.getByTestId('api-endpoint')) as HTMLElement).textContent).toContain('/api/v1/x/com.wharttest.voice-input/transcribe');
    expect(((screen.getByTestId('api-timeout')) as HTMLElement).textContent).toContain('90s');
    fireEvent.click(screen.getByRole('button', { name: '检查就绪状态' }));
    await waitFor(() => expect(bridge.invokeCalls.some((c) => c.action === 'provider/test')).toBe(true));
  });
});

describe('VoiceInputPage — composer panel', () => {
  it('toggles composer switches', async () => {
    await renderReady();
    fireEvent.click(screen.getByTestId('btn-expand-chat-voice-input'));
    await screen.findByTestId('panel-chat-voice-input');
    expect(((screen.getByTestId('composer-switch-autoSend')) as HTMLElement).getAttribute('aria-checked')).toBe('false');
    fireEvent.click(screen.getByTestId('composer-switch-autoSend'));
    await waitFor(() => expect(configUpdates()).toContainEqual({ composer: { autoSend: true } }));
    fireEvent.click(screen.getByTestId('composer-switch-continuous'));
    await waitFor(() => expect(configUpdates()).toContainEqual({ composer: { continuous: true } }));
  });

  it('changes the silence threshold via the select', async () => {
    await renderReady();
    fireEvent.click(screen.getByTestId('btn-expand-chat-voice-input'));
    await screen.findByTestId('panel-chat-voice-input');
    // antd v6 renders the Select surface as `.ant-select-content` (no -selector).
    const selectRoot = screen.getByTestId('composer-silence');
    fireEvent.mouseDown(selectRoot.querySelector('.ant-select-content') || selectRoot);
    fireEvent.click(await screen.findByText('2.0 秒'));
    await waitFor(() => expect(configUpdates()).toContainEqual({ composer: { silenceMs: 2000 } }));
  });
});

describe('VoiceInputPage — recording & transcription', () => {
  it('starts capture through the host bridge with composer settings', async () => {
    await renderReady();
    const rpcSpy = vi.spyOn(bridge, 'rpc');
    rpcSpy.mockImplementation(async (method: string) => {
      if (method === 'host.audio.start') return {};
      return handler(method, {});
    });
    fireEvent.click(screen.getByTestId('btn-record-toggle'));
    await waitFor(() => expect(rpcSpy).toHaveBeenCalledWith('host.audio.start',
      { maxDurationSec: 60, autoStopOnSilence: true, silenceMs: 1500 },
      15000,
    ));
  });

  it('shows the live timer and waveform while recording', async () => {
    await renderReady();
    vi.spyOn(bridge, 'rpc').mockImplementation(async (method: string) => {
      if (method === 'host.audio.start') return {};
      return handler(method, {});
    });
    fireEvent.click(screen.getByTestId('btn-record-toggle'));
    await waitFor(() => expect(screen.getByTestId('btn-record-cancel')).toBeTruthy());
    bridge.pushAudio('host.audio.level', { level: 0.6, durationMs: 3000 });
    await waitFor(() => expect(((screen.getByTestId('voice-timer')) as HTMLElement).textContent).toContain('00:03'));
    expect(document.querySelector('.vi-waveform.is-recording')).not.toBeNull();
  });

  it('cancels an active recording through the host bridge', async () => {
    await renderReady();
    const rpcSpy = vi.spyOn(bridge, 'rpc');
    rpcSpy.mockImplementation(async (method: string) => {
      if (method === 'host.audio.start') return {};
      if (method === 'host.audio.cancel') return {};
      return handler(method, {});
    });
    fireEvent.click(screen.getByTestId('btn-record-toggle'));
    await waitFor(() => expect(screen.getByTestId('btn-record-cancel')).toBeTruthy());
    fireEvent.click(screen.getByTestId('btn-record-cancel'));
    await waitFor(() => expect(rpcSpy).toHaveBeenCalledWith('host.audio.cancel', {}, 5000));
    await waitFor(() => expect(screen.queryByTestId('btn-record-cancel')).toBeNull());
  });

  it('transcribes the stopped capture and shows the editable result', async () => {
    await renderReady();
    vi.spyOn(bridge, 'rpc').mockImplementation(async (method: string) => {
      if (method === 'host.audio.start') return {};
      if (method === 'host.audio.stop') return { audioBase64: 'QUJD', durationMs: 1500 };
      return handler(method, {});
    });
    fireEvent.click(screen.getByTestId('btn-record-toggle'));
    await waitFor(() => expect(screen.getByTestId('btn-record-cancel')).toBeTruthy());
    fireEvent.click(screen.getByTestId('btn-record-toggle'));
    expect(((await screen.findByTestId('transcript-output')) as HTMLTextAreaElement).value).toBe('会议纪要：确认发布窗口。');
    expect(((screen.getByTestId('transcript-meta')) as HTMLElement).textContent).toContain('SenseVoice · zh · 123ms');
    expect(bridge.invokeCalls.some((c) => c.action === 'transcribe' && c.method === 'POST')).toBe(true);
  });

  it('copies the transcript via the clipboard bridge', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    await renderReady();
    vi.spyOn(bridge, 'rpc').mockImplementation(async (method: string) => {
      if (method === 'host.audio.start') return {};
      return handler(method, {});
    });
    bridge.pushAudio('host.audio.stopped', { audioBase64: 'QUJD', durationMs: 1500 });
    await screen.findByTestId('transcript-output');
    fireEvent.click(screen.getByTestId('btn-copy-transcript'));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('会议纪要：确认发布窗口。'));
    expect(((await screen.findByTestId('banner')) as HTMLElement).textContent).toContain('已复制');
  });

  it('surfaces the no-speech stop reason', async () => {
    await renderReady();
    bridge.pushAudio('host.audio.stopped', { reason: 'no_speech' });
    expect(((await screen.findByTestId('hero-status')) as HTMLElement).textContent).toContain('未检测到说话，已自动停止录音');
  });

  it('surfaces microphone errors', async () => {
    await renderReady();
    bridge.pushAudio('host.audio.error', { message: '麦克风被占用' });
    expect(((await screen.findByTestId('hero-status')) as HTMLElement).textContent).toContain('麦克风被占用');
  });

  it('expands the SenseVoice panel when transcribe reports needsSetup', async () => {
    const status: VoiceStatus = sampleStatus();
    handler = (method) => {
      if (method === 'invoke:transcribe') return { ok: false, message: '模型未就绪', needsSetup: true };
      return makeStatusHandler(status, sampleSetup())(method, {});
    };
    await renderReady();
    bridge.pushAudio('host.audio.stopped', { audioBase64: 'QUJD', durationMs: 100 });
    await screen.findByTestId('panel-sensevoice');
    expect(((screen.getByTestId('hero-status')) as HTMLElement).textContent).toContain('模型未就绪');
    expect(((screen.getByTestId('btn-expand-speech-to-text-sensevoice')) as HTMLElement).getAttribute('aria-expanded')).toBe('true');
  });

  it('reports empty transcripts as 无有效语音', async () => {
    handler = (method) => {
      if (method === 'invoke:transcribe') return { ok: true, text: '   ' };
      return makeStatusHandler(sampleStatus(), sampleSetup())(method, {});
    };
    await renderReady();
    bridge.pushAudio('host.audio.stopped', { audioBase64: 'QUJD', durationMs: 100 });
    expect(((await screen.findByTestId('hero-status')) as HTMLElement).textContent).toContain('未能从录音或音频文件中获取到有效语音');
  });

  it('transcribes uploaded audio files after browser decoding', async () => {
    await renderReady();
    const input = screen.getByTestId('audio-file-input') as HTMLInputElement;
    fireEvent.change(input, { target: { files: [new File(['x'], 'clip.mp3', { type: 'audio/mpeg' })] } });
    await waitFor(() => expect(bridge.invokeCalls.some((c) => c.action === 'transcribe')).toBe(true));
    expect(((await screen.findByTestId('transcript-output')) as HTMLTextAreaElement).value).toBe('会议纪要：确认发布窗口。');
  });
});

describe('VoiceInputPage — auto provisioning', () => {
  it('renders the installing card while provisioning runs', async () => {
    handler = makeStatusHandler(sampleStatus(), sampleSetup({ state: 'installing', message: '正在安装 sherpa-onnx…' }));
    await renderReady();
    expect(((await screen.findByTestId('setup-title')) as HTMLElement).textContent).toContain('正在自动安装语音引擎依赖（sherpa-onnx）…');
    // The installing phase shows no retry button (only the failed phase does).
    expect(screen.queryByTestId('btn-retry-setup')).toBeNull();
  });

  it('offers retry on failure and shows the completion banner once settled', async () => {
    const failedStatus = sampleStatus();
    failedStatus.sensevoice = {
      ...failedStatus.sensevoice,
      download: { state: 'error', percent: 0, error: '下载失败' },
    };
    handler = makeStatusHandler(failedStatus, sampleSetup({ state: 'failed', error: '安装失败' }));
    await renderReady();
    expect(((await screen.findByTestId('setup-title')) as HTMLElement).textContent).toContain('自动安装未能完成');
    // Retry succeeds: the environment settles and the completion banner shows.
    handler = makeStatusHandler(sampleStatus(), sampleSetup());
    fireEvent.click(screen.getByTestId('btn-retry-setup'));
    expect(((await screen.findByTestId('banner')) as HTMLElement).textContent).toContain('依赖与 SenseVoice 模型已自动就绪，现在可以直接录音识别！');
    await waitFor(() => expect(screen.queryByTestId('setup-title')).toBeNull());
  });
});

describe('VoiceInputPage — bilingual copy', () => {
  it('renders the English surface when the host pushes en', async () => {
    await renderReady();
    bridge.pushContext({ language: 'en' });
    expect(await screen.findByText('Speak it, jot it down')).toBeTruthy();
    expect(((screen.getByTestId('components-summary')) as HTMLElement).textContent).toContain('4 total · 4 enabled');
    expect(screen.getByRole('button', { name: 'Test Mic' })).toBeTruthy();
    expect(((screen.getByTestId('comp-status-speech-to-text')) as HTMLElement).textContent).toContain('Ready');
  });
});
