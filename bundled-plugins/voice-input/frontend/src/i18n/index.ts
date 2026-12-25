import type { Language } from '../types';

/**
 * zh / en copy pairs for the voice-input page. The `Copy` interface makes a
 * missing translation a compile error in either language.
 */
export interface Copy {
  pageTitle: string;
  badge: string;
  subtitle: string;
  masterSwitchAria: string;
  heroTitle: string;
  heroSubtitle: string;
  labelVoice: string;
  labelTranscript: string;
  sampleTitle: string;
  sampleBody: string;
  recordStart: string;
  recordStop: string;
  recordCancel: string;
  uploadAudio: string;
  copy: string;
  copied: string;
  transcriptPlaceholder: string;
  componentsTitle: string;
  componentsCount: (total: number, enabled: number) => string;
  statusLabels: Record<'ready' | 'needs_setup' | 'disabled', string>;
  configureBtn: string;
  collapseBtn: string;
  providerSensevoice: string;
  providerSensevoiceDesc: string;
  providerOpenai: string;
  providerOpenaiDesc: string;
  activeProviderBadge: (provider: string) => string;
  depTitle: string;
  depReady: (version?: string) => string;
  depMissing: string;
  depHint: string;
  copyPkgBtn: string;
  copyPkgDone: string;
  modelTitle: string;
  modelReady: (sizeMb: number) => string;
  modelBundledBadge: (sizeMb: number) => string;
  modelMissing: string;
  autoSetupInstallingTitle: string;
  autoSetupInstallingDesc: string;
  autoSetupDownloadingTitle: string;
  autoSetupFailedTitle: string;
  autoSetupRetryBtn: string;
  autoSetupCompletedBanner: string;
  modelDownloadBtn: string;
  modelRedownloadBtn: string;
  modelDeleteBtn: string;
  modelUrlLabel: string;
  modelDirLabel: string;
  svLangLabel: string;
  svThreadsLabel: string;
  svItnLabel: string;
  saveBtn: string;
  testBtn: string;
  oaBaseUrlLabel: string;
  oaModelLabel: string;
  oaLangLabel: string;
  oaKeyLabel: string;
  oaKeySaved: (masked: string) => string;
  oaKeyClear: string;
  apiEndpointLabel: string;
  apiTimeoutLabel: string;
  composerHint: string;
  composerStripTags: string;
  composerAutoStop: string;
  composerAutoSend: string;
  composerContinuous: string;
  composerSilenceMs: string;
  silenceOptionLabel: (ms: number) => string;
  recordingActive: string;
  recordingAutoStopHint: string;
  noSpeechStopped: string;
  transcribing: string;
  decodingFile: string;
  savedOk: string;
  emptyAudioErr: string;
  loadStatusFailed: string;
  saveConfigFailed: string;
  downloadFailed: string;
  deleteFailed: string;
  retrySetupFailed: string;
  recordStartFailed: string;
  micError: string;
  transcribeFailed: string;
  audioReadFailed: string;
  audioDecodeFailed: string;
  audioContextUnavailable: string;
  providerLabelSensevoice: string;
  providerLabelOpenai: string;
}

const ZH: Copy = {
  pageTitle: '语音输入',
  badge: '实验性',
  subtitle: '在本机使用 SenseVoice 离线转写录音，启用后自动准备所需依赖与模型。',
  masterSwitchAria: '启用或停用语音输入功能',
  heroTitle: '说出来，记下来',
  heroSubtitle: '在本机把语音变成文字',
  labelVoice: '语音',
  labelTranscript: '转写结果',
  sampleTitle: '项目速记',
  sampleBody: '整理本周的工作要点，记录接下来的安排。',
  recordStart: '试录识别',
  recordStop: '停止转写',
  recordCancel: '取消',
  uploadAudio: '上传音频',
  copy: '复制',
  copied: '已复制',
  transcriptPlaceholder: '识别结果将显示在这里，可自由编辑…',
  componentsTitle: '包含的组件',
  componentsCount: (total, enabled) => `共 ${total} 个 · ${enabled} 已启用`,
  statusLabels: { ready: '已启用', needs_setup: '待配置', disabled: '已关闭' },
  configureBtn: '配置',
  collapseBtn: '收起',
  providerSensevoice: 'SenseVoice 本地识别',
  providerSensevoiceDesc: '基于 sherpa-onnx ONNX Runtime 本地离线转写，隐私不出本机',
  providerOpenai: 'OpenAI 兼容远程 STT',
  providerOpenaiDesc: '调用 /audio/transcriptions（兼容 Whisper / SiliconFlow / OneAPI 等）',
  activeProviderBadge: (p) => (p === 'sensevoice' ? '当前引擎：SenseVoice 本地' : '当前引擎：OpenAI 兼容远程'),
  depTitle: '1. Python 运行时依赖（sherpa-onnx）',
  depReady: (ver) => `已安装 ${ver || 'sherpa-onnx'}`,
  depMissing: '未检测到 sherpa-onnx',
  depHint: '请前往「系统设置 → 环境依赖」(/app/settings/runtime) 初始化插件环境并安装 sherpa-onnx，然后在此插件重启或停用再启用即可。',
  copyPkgBtn: '复制包名',
  copyPkgDone: '已复制包名：sherpa-onnx',
  modelTitle: '2. SenseVoice INT8 模型权重',
  modelReady: (mb) => `模型已就绪（约 ${mb} MB）`,
  modelBundledBadge: (mb) => `插件内置模型 · 开箱即用（${mb} MB）`,
  modelMissing: '尚未下载模型',
  autoSetupInstallingTitle: '正在自动安装语音引擎依赖（sherpa-onnx）…',
  autoSetupInstallingDesc: '首次启用插件自动配置运行环境，请稍候（完成后自动重启工作进程）。',
  autoSetupDownloadingTitle: '正在后台自动下载 SenseVoice 本地模型…',
  autoSetupFailedTitle: '自动安装未能完成',
  autoSetupRetryBtn: '一键重试安装',
  autoSetupCompletedBanner: '依赖与 SenseVoice 模型已自动就绪，现在可以直接录音识别！',
  modelDownloadBtn: '一键下载模型 (~155 MB)',
  modelRedownloadBtn: '重新下载模型',
  modelDeleteBtn: '删除缓存模型',
  modelUrlLabel: '模型下载地址（支持镜像）',
  modelDirLabel: '自定义本地模型目录（可选，留空使用托管目录）',
  svLangLabel: '识别语言',
  svThreadsLabel: 'CPU 线程数',
  svItnLabel: '启用逆文本正则化 (ITN，自动数字与标点)',
  saveBtn: '保存配置',
  testBtn: '检查就绪状态',
  oaBaseUrlLabel: 'Base URL（如 https://api.openai.com/v1）',
  oaModelLabel: '模型名称',
  oaLangLabel: '指定语言（可选，如 zh / en，留空自动）',
  oaKeyLabel: 'API Key（留空表示保留已保存密钥）',
  oaKeySaved: (masked) => `已保存密钥：${masked}`,
  oaKeyClear: '清除密钥',
  apiEndpointLabel: '浏览器语音转写接口',
  apiTimeoutLabel: 'T1 RPC 超时上限',
  composerHint: '在「LLM 对话」和「快捷对话」输入框工具栏显示麦克风按钮；默认转写后先填入输入框编辑，可按需开启自动发送与持续语音对话。',
  composerStripTags: '自动清理 SenseVoice 情感与语种标签（如 <|zh|>）',
  composerAutoStop: '停止讲话后自动结束录音',
  composerAutoSend: '转写完成后自动发送消息',
  composerContinuous: '持续语音对话（回复完成后自动继续聆听）',
  composerSilenceMs: '停顿判定时长',
  silenceOptionLabel: (ms) => (ms === 1000 ? '1.0 秒（较快）' : ms === 1500 ? '1.5 秒（推荐）' : ms === 2000 ? '2.0 秒' : '3.0 秒（容忍长停顿）'),
  recordingActive: '正在通过宿主安全通道录音…',
  recordingAutoStopHint: '正在聆听，停止讲话后自动转写…',
  noSpeechStopped: '未检测到说话，已自动停止录音',
  transcribing: '正在转写音频…',
  decodingFile: '正在浏览器内解码音频文件为 16 kHz WAV…',
  savedOk: '配置已保存',
  emptyAudioErr: '未能从录音或音频文件中获取到有效语音',
  loadStatusFailed: '语音插件状态加载失败',
  saveConfigFailed: '配置更新失败',
  downloadFailed: '模型下载失败',
  deleteFailed: '模型删除失败',
  retrySetupFailed: '重试安装失败',
  recordStartFailed: '录音启动失败',
  micError: '麦克风错误',
  transcribeFailed: '转写失败',
  audioReadFailed: '读取所选文件失败',
  audioDecodeFailed: '无法解码音频文件',
  audioContextUnavailable: '当前浏览器不支持 AudioContext',
  providerLabelSensevoice: 'SenseVoice',
  providerLabelOpenai: 'OpenAI',
};

const EN: Copy = {
  pageTitle: 'Voice Input',
  badge: 'Experimental',
  subtitle: 'Transcribe speech offline with SenseVoice; dependencies and weights provision automatically on enable.',
  masterSwitchAria: 'Enable or disable Voice Input features',
  heroTitle: 'Speak it, jot it down',
  heroSubtitle: 'Turn voice into text right on your machine',
  labelVoice: 'Voice',
  labelTranscript: 'Transcript',
  sampleTitle: 'Project Quick Note',
  sampleBody: 'Summarize key progress for this week and capture next action items.',
  recordStart: 'Test Mic',
  recordStop: 'Stop & Transcribe',
  recordCancel: 'Cancel',
  uploadAudio: 'Upload Audio',
  copy: 'Copy',
  copied: 'Copied',
  transcriptPlaceholder: 'Transcribed text will appear here for editing…',
  componentsTitle: 'Included Components',
  componentsCount: (total, enabled) => `${total} total · ${enabled} enabled`,
  statusLabels: { ready: 'Ready', needs_setup: 'Setup Needed', disabled: 'Disabled' },
  configureBtn: 'Configure',
  collapseBtn: 'Collapse',
  providerSensevoice: 'SenseVoice Local ASR',
  providerSensevoiceDesc: 'Offline CPU inference via sherpa-onnx ONNX Runtime',
  providerOpenai: 'OpenAI-Compatible Remote STT',
  providerOpenaiDesc: 'Calls /audio/transcriptions (OpenAI Whisper, SiliconFlow, etc.)',
  activeProviderBadge: (p) => (p === 'sensevoice' ? 'Active Engine: SenseVoice Local' : 'Active Engine: OpenAI-Compatible'),
  depTitle: '1. Python Dependency (sherpa-onnx)',
  depReady: (ver) => `Installed ${ver || 'sherpa-onnx'}`,
  depMissing: 'sherpa-onnx not installed',
  depHint: 'Open Settings → Runtime Env (/app/settings/runtime) to initialize the plugin venv and install "sherpa-onnx", then re-enable this plugin.',
  copyPkgBtn: 'Copy Name',
  copyPkgDone: 'Copied: sherpa-onnx',
  modelTitle: '2. SenseVoice INT8 Model Weights',
  modelReady: (mb) => `Model ready (~${mb} MB)`,
  modelBundledBadge: (mb) => `Bundled in package · Ready (${mb} MB)`,
  modelMissing: 'Model not downloaded',
  autoSetupInstallingTitle: 'Installing speech dependency (sherpa-onnx) automatically…',
  autoSetupInstallingDesc: 'Provisioning isolated runtime dependencies on first enable.',
  autoSetupDownloadingTitle: 'Downloading SenseVoice model automatically…',
  autoSetupFailedTitle: 'Automatic setup incomplete',
  autoSetupRetryBtn: 'Retry Auto-Setup',
  autoSetupCompletedBanner: 'Voice engine and SenseVoice model are ready to use!',
  modelDownloadBtn: 'Download Model (~155 MB)',
  modelRedownloadBtn: 'Re-download Model',
  modelDeleteBtn: 'Delete Cached Model',
  modelUrlLabel: 'Model Download URL (mirrors supported)',
  modelDirLabel: 'Custom Local Model Directory (optional)',
  svLangLabel: 'Language',
  svThreadsLabel: 'CPU Threads',
  svItnLabel: 'Enable Inverse Text Normalization (numbers & punctuation)',
  saveBtn: 'Save Settings',
  testBtn: 'Verify Readiness',
  oaBaseUrlLabel: 'Base URL (e.g. https://api.openai.com/v1)',
  oaModelLabel: 'Model Name',
  oaLangLabel: 'Language Hint (optional, e.g. zh / en)',
  oaKeyLabel: 'API Key (leave blank to keep saved key)',
  oaKeySaved: (masked) => `Saved key: ${masked}`,
  oaKeyClear: 'Clear Key',
  apiEndpointLabel: 'Browser Transcription Endpoint',
  apiTimeoutLabel: 'T1 RPC Timeout Limit',
  composerHint: 'Adds a mic button to Chat & QuickChat composers. Inserts transcripts into the input box by default; auto-send and continuous chat can be enabled optionally.',
  composerStripTags: 'Automatically strip SenseVoice inline tags (<|zh|>, etc.)',
  composerAutoStop: 'Auto-stop recording when speech pauses',
  composerAutoSend: 'Auto-send message after transcription',
  composerContinuous: 'Continuous voice chat (auto-listen after each reply)',
  composerSilenceMs: 'Silence pause threshold',
  silenceOptionLabel: (ms) => (ms === 1000 ? '1.0 s (Fast)' : ms === 1500 ? '1.5 s (Recommended)' : ms === 2000 ? '2.0 s' : '3.0 s (Longer pauses)'),
  recordingActive: 'Recording securely via host microphone bridge…',
  recordingAutoStopHint: 'Listening — will transcribe when you pause…',
  noSpeechStopped: 'No speech detected — recording stopped',
  transcribing: 'Transcribing audio…',
  decodingFile: 'Decoding audio into 16 kHz mono WAV…',
  savedOk: 'Configuration saved',
  emptyAudioErr: 'No speech audio captured from microphone or file',
  loadStatusFailed: 'Failed to load voice plugin status',
  saveConfigFailed: 'Failed to update configuration',
  downloadFailed: 'Download failed',
  deleteFailed: 'Delete failed',
  retrySetupFailed: 'Retry setup failed',
  recordStartFailed: 'Failed to start recording',
  micError: 'Microphone error',
  transcribeFailed: 'Transcription failed',
  audioReadFailed: 'Failed to read selected file',
  audioDecodeFailed: 'Unable to decode audio file',
  audioContextUnavailable: 'AudioContext unavailable in this browser',
  providerLabelSensevoice: 'SenseVoice',
  providerLabelOpenai: 'OpenAI',
};

const COPY: Record<Language, Copy> = { zh: ZH, en: EN };

export function getCopy(lang: Language): Copy {
  return COPY[lang] ?? COPY.zh;
}
