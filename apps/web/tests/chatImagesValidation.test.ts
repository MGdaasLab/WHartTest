import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import {
  CHAT_IMAGE_COPY,
  CHAT_IMAGES_TOTAL_MAX_BYTES,
  hasValidImageMagicBytes,
  readImageFiles,
} from '../src/pages/chat/ChatImageAttachments.validation.ts';

const PNG_HEADER = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0, 0, 0, 0]);
const JPEG_HEADER = new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 0, 0x10, 0x4a, 0x46, 0x49, 0x46, 0, 1]);
const WEBP_HEADER = new Uint8Array([
  0x52, 0x49, 0x46, 0x46, 0x24, 0, 0, 0, 0x57, 0x45, 0x42, 0x50,
]);

function makeImageFile(name: string, type: string, header: Uint8Array, totalSize: number): File {
  const payload = new Uint8Array(totalSize);
  payload.set(header.subarray(0, Math.min(header.length, totalSize)), 0);
  return new File([payload], name, { type });
}

test('WHTEST-527: hasValidImageMagicBytes validates PNG, JPEG, GIF, and WebP signatures', () => {
  assert.equal(hasValidImageMagicBytes(PNG_HEADER, 'image/png'), true);
  assert.equal(hasValidImageMagicBytes(JPEG_HEADER, 'image/jpeg'), true);
  assert.equal(hasValidImageMagicBytes(WEBP_HEADER, 'image/webp'), true);
  assert.equal(hasValidImageMagicBytes(new TextEncoder().encode('GIF89a......'), 'image/gif'), true);
  assert.equal(hasValidImageMagicBytes(new TextEncoder().encode('not-a-png-file'), 'image/png'), false);
});

test('WHTEST-527: readImageFiles rejects spoofed non-image files and enforces 16 MB cumulative budget', async () => {
  // 1. Spoofed `.png` containing plain text is rejected before send
  const spoofed = new File([new TextEncoder().encode('plain text disguised as png')], 'spoof.png', {
    type: 'image/png',
  });
  const spoofRes = await readImageFiles([spoofed], [], 'zh');
  assert.equal(spoofRes.added.length, 0);
  assert.equal(spoofRes.error, CHAT_IMAGE_COPY.zh.invalidMagic);

  // 2. Cumulative 16 MB cap across existing + newly added attachments (4 * 4.5 MB = 18 MB -> 4th rejected)
  const chunkSize = Math.floor(4.5 * 1024 * 1024);
  const f1 = makeImageFile('a.png', 'image/png', PNG_HEADER, chunkSize);
  const f2 = makeImageFile('b.jpg', 'image/jpeg', JPEG_HEADER, chunkSize);
  const f3 = makeImageFile('c.webp', 'image/webp', WEBP_HEADER, chunkSize);
  const f4 = makeImageFile('d.png', 'image/png', PNG_HEADER, chunkSize);

  const firstBatch = await readImageFiles([f1, f2], [], 'zh');
  assert.equal(firstBatch.error, null);
  assert.equal(firstBatch.added.length, 2);

  const secondBatch = await readImageFiles([f3, f4], firstBatch.added, 'zh');
  assert.equal(secondBatch.added.length, 1);
  assert.equal(secondBatch.added[0].name, 'c.webp');
  assert.equal(secondBatch.error, CHAT_IMAGE_COPY.zh.totalTooLarge);

  const totalAcceptedBytes = [...firstBatch.added, ...secondBatch.added].reduce(
    (sum, item) => sum + (item.bytes ?? 0),
    0,
  );
  assert.ok(totalAcceptedBytes <= CHAT_IMAGES_TOTAL_MAX_BYTES);

  // 3. Quota formatter displays used / remaining symmetrically in zh & en
  const zhQuota = CHAT_IMAGE_COPY.zh.quotaHint(3, totalAcceptedBytes, CHAT_IMAGES_TOTAL_MAX_BYTES - totalAcceptedBytes);
  const enQuota = CHAT_IMAGE_COPY.en.quotaHint(3, totalAcceptedBytes, CHAT_IMAGES_TOTAL_MAX_BYTES - totalAcceptedBytes);
  assert.match(zhQuota, /3\/6 · 已用 13\.5 MB \/ 剩余 2\.50 MB/);
  assert.match(enQuota, /3\/6 · 13\.5 MB used \/ 2\.50 MB left/);
});

test('WHTEST-1370: upload entry stays visible on non-vision models and explains the block instead', () => {
  const dir = path.dirname(fileURLToPath(import.meta.url));
  const webSrc = path.resolve(dir, "../src");
  const read = (rel: string) => fs.readFileSync(path.join(webSrc, rel), 'utf8');

  const button = read('pages/chat/ChatImageAttachments.tsx');
  assert.match(button, /onBlockedPick/, 'shared upload button accepts a blocked-pick fallback');

  const addMenu = read('pages/chat/ChatComposerAddMenu.tsx');
  assert.match(addMenu, /onBlockedPick/, 'shared add menu accepts a blocked-pick fallback');
  assert.match(addMenu, /if \(onBlockedPick\) \{\s*close\(true\);\s*onBlockedPick\(\);\s*return;\s*\}/);

  const composer = read('pages/chat/ChatPage.composer.tsx');
  assert.doesNotMatch(composer, /\{visionEnabled && onAddImages \? \(/, 'full chat composer must not hide the upload entry on non-vision models');
  assert.match(composer, /onBlockedPick=\{visionEnabled \? undefined : onVisionDisabledPaste\}/);

  const qcComposer = read('host/quickchat/QuickChatWidget.composer.tsx');
  assert.match(
    qcComposer,
    /<ChatComposerAddMenu[\s\S]*?onPickFiles=\{onAddImages\}[\s\S]*?onBlockedPick=\{visionEnabled \? undefined : onVisionDisabledPaste\}/,
    'quick chat composer keeps the upload entry visible inside the add menu with the same fallback',
  );
});
