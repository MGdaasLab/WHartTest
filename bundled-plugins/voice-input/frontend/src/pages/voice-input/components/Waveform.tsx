import React from 'react';

const WAVEFORM_HEIGHTS = [
  12, 18, 28, 36, 22, 42, 54, 34, 48, 64, 44, 58, 70,
  58, 44, 64, 48, 34, 54, 42, 22, 36, 28, 18, 12,
];

interface WaveformProps {
  recording: boolean;
  /** Normalised microphone level from `host.audio.level`; null = idle. */
  level: number | null;
}

/**
 * Decorative voice bars. While recording they pulse with the live level around
 * a centre-weighted envelope; idle bars stay at their fixed silhouette.
 */
export function Waveform({ recording, level }: WaveformProps) {
  const bars = WAVEFORM_HEIGHTS.map((base, i) => {
    if (level === null || !recording) return base;
    const centerDist = Math.abs(i - Math.floor(WAVEFORM_HEIGHTS.length / 2)) / (WAVEFORM_HEIGHTS.length / 2);
    const envelope = 1 - centerDist * 0.65;
    const jitter = 0.72 + ((i * 37) % 10) * 0.05;
    return Math.max(8, Math.min(72, Math.round(10 + level * 64 * envelope * jitter)));
  });
  return (
    <div className={`vi-waveform${recording ? ' is-recording' : ''}`} aria-hidden="true">
      {bars.map((height, i) => (
        <span key={i} className="vi-wave-bar" style={{ height: `${height}px` }} />
      ))}
    </div>
  );
}
