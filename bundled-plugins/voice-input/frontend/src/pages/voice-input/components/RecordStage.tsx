import { useRef } from 'react';
import { Button, Input } from 'antd';
import { Upload } from 'lucide-react';
import { AppIcon } from '../../../components';
import type { Copy } from '../../../i18n';
import { Waveform } from './Waveform';

interface RecordStageProps {
  t: Copy;
  recording: boolean;
  transcribing: boolean;
  level: number | null;
  durationMs: number;
  transcript: string;
  transcriptMeta: string;
  hasTranscript: boolean;
  statusLine: string;
  statusError: boolean;
  onToggleRecord: () => void;
  onCancel: () => void;
  onUploadFile: (file: File) => void;
  onTranscriptChange: (text: string) => void;
  onCopy: () => void;
}

function formatMmSs(ms: number): string {
  const sec = Math.max(0, Math.floor(Number(ms || 0) / 1000));
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

/**
 * The try-it-out hero: microphone bridge controls, live waveform, and the
 * editable transcript with copy support. Mirrors the legacy vanilla UI 1:1.
 */
export function RecordStage({
  t,
  recording,
  transcribing,
  level,
  durationMs,
  transcript,
  transcriptMeta,
  hasTranscript,
  statusLine,
  statusError,
  onToggleRecord,
  onCancel,
  onUploadFile,
  onTranscriptChange,
  onCopy,
}: RecordStageProps) {
  const fileInputRef = useRef<HTMLInputElement>(null);

  return (
    <section className="vi-hero" aria-labelledby="vi-hero-heading">
      <div className="vi-hero-head">
        <div>
          <h2 id="vi-hero-heading" className="vi-hero-title">{t.heroTitle}</h2>
          <p className="vi-hero-sub">{t.heroSubtitle}</p>
        </div>
      </div>

      <div className="vi-hero-stage">
        <div className="vi-stage-card">
          <div className="vi-stage-card-head">
            <span className="vi-stage-label">{t.labelVoice}</span>
            <span className="vi-stage-meta" data-testid="voice-timer">
              {recording ? formatMmSs(durationMs) : ''}
            </span>
          </div>
          <Waveform recording={recording} level={level} />
          <div className="vi-stage-actions" role="toolbar" aria-label={t.recordStart}>
            <Button
              type="primary"
              onClick={onToggleRecord}
              disabled={transcribing}
              aria-pressed={recording ? 'true' : 'false'}
              data-testid="btn-record-toggle"
            >
              {recording ? t.recordStop : t.recordStart}
            </Button>
            {recording ? (
              <Button onClick={onCancel} data-testid="btn-record-cancel">{t.recordCancel}</Button>
            ) : null}
            <input
              ref={fileInputRef}
              type="file"
              accept="audio/*,.wav,.mp3,.m4a,.ogg,.webm,.flac"
              className="vi-sr-only"
              data-testid="audio-file-input"
              onChange={(event) => {
                const input = event.target;
                const file = input.files && input.files[0];
                input.value = '';
                if (file) onUploadFile(file);
              }}
            />
            <Button
              onClick={() => fileInputRef.current?.click()}
              disabled={transcribing || recording}
              icon={<AppIcon icon={Upload} />}
              data-testid="btn-upload-audio"
            >
              {t.uploadAudio}
            </Button>
          </div>
        </div>

        <div className="vi-stage-arrow" aria-hidden="true">→</div>

        <div className="vi-stage-card">
          <div className="vi-stage-card-head">
            <span className="vi-stage-label">{t.labelTranscript}</span>
            <div className="vi-stage-meta-group">
              <span className="vi-stage-meta" data-testid="transcript-meta">{transcriptMeta}</span>
              {hasTranscript ? (
                <Button
                  type="text"
                  variant="text"
                  color="default"
                  onClick={onCopy}
                  data-testid="btn-copy-transcript"
                >
                  {t.copy}
                </Button>
              ) : null}
            </div>
          </div>
          {hasTranscript ? (
            <Input.TextArea
              rows={3}
              value={transcript}
              placeholder={t.transcriptPlaceholder}
              onChange={(event) => onTranscriptChange(event.target.value)}
              aria-label={t.labelTranscript}
              data-testid="transcript-output"
            />
          ) : (
            <div className="vi-sample">
              <div className="vi-sample-title">{t.sampleTitle}</div>
              <p className="vi-sample-body">{t.sampleBody}</p>
              <div className="vi-sample-rule" aria-hidden="true" />
            </div>
          )}
        </div>
      </div>

      {statusLine ? (
        <p
          className={`vi-hero-status${statusError ? ' vi-hero-status--error' : ''}`}
          role="status"
          aria-live="polite"
          data-testid="hero-status"
        >
          {statusLine}
        </p>
      ) : null}
    </section>
  );
}
