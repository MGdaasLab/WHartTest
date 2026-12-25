/**
 * Chat document attachment validation and T2 `host.files.*` bridge leaf tests.
 *
 * The chat UI accepts Word (.docx) and Markdown (.md / .markdown) only, up to 3 files and
 * 8 MiB each; plugin file uploads share the same 8 MiB cap and exact-match allowlist rules.
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { isT2MethodAllowed } from '../../../packages/ui-plugin-sdk/src/iframe-bridge.ts';
import {
  CHAT_DOCUMENT_ACCEPT,
  CHAT_DOCUMENT_COPY,
  CHAT_DOCUMENT_LIMIT,
  CHAT_DOCUMENT_MAX_BYTES,
  inferChatDocumentKind,
} from '../src/pages/chat/ChatDocumentAttachments.validation.ts';
import {
  PLUGIN_FILE_UPLOAD_MAX_BYTES,
  PLUGIN_FILE_UPLOAD_MAX_FILENAME_CHARS,
  PluginFileUploadError,
  preparePluginFileUpload,
  restorePluginFileUploadErrorCode,
  type PluginFileUploadErrorCode,
} from '../src/host/pluginFileUpload.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '../../..');
const MIB = 1024 * 1024;
const BASE64_LIMIT_CHARS = Math.ceil(PLUGIN_FILE_UPLOAD_MAX_BYTES / 3) * 4;

function uploadRejectionCode(fn: () => unknown): PluginFileUploadErrorCode {
  try {
    fn();
  } catch (err) {
    assert.ok(err instanceof PluginFileUploadError, `expected PluginFileUploadError, got ${String(err)}`);
    return err.code;
  }
  throw new Error('expected the call to throw PluginFileUploadError');
}

test('chat document kind accepts Word / Markdown only and constants match backend limits', () => {
  assert.equal(inferChatDocumentKind({ name: 'guide.docx', type: '' }), 'docx');
  assert.equal(inferChatDocumentKind({ name: 'GUIDE.DOCX', type: '' }), 'docx');
  assert.equal(inferChatDocumentKind({ name: 'notes.md', type: 'text/markdown' }), 'markdown');
  assert.equal(inferChatDocumentKind({ name: 'notes.markdown', type: '' }), 'markdown');
  assert.equal(inferChatDocumentKind({ name: 'a.docx.md', type: '' }), 'markdown');
  const rejected = ['a.pdf', 'a.doc', 'a.txt', 'a.csv', '', 'docx'];
  for (const name of rejected) {
    assert.equal(inferChatDocumentKind({ name, type: '' }), null, `must reject ${name}`);
  }
  assert.equal(CHAT_DOCUMENT_ACCEPT, '.docx,.md,.markdown');
  assert.equal(CHAT_DOCUMENT_MAX_BYTES, 8 * MIB);
  assert.equal(CHAT_DOCUMENT_LIMIT, 3);
  assert.equal(CHAT_DOCUMENT_COPY.zh.label, '文件');
  assert.equal(CHAT_DOCUMENT_COPY.en.label, 'File');
  assert.match(CHAT_DOCUMENT_COPY.zh.tooManyDocuments, /3/);
  assert.match(CHAT_DOCUMENT_COPY.en.tooManyDocuments, /3/);
});

test('preparePluginFileUpload validates filename / base64 / size and defaults MIME', () => {
  const contentBase64 = Buffer.from('hello').toString('base64');
  const prepared = preparePluginFileUpload({
    filename: '  notes.md  ',
    contentBase64: ` ${contentBase64.slice(0, 4)}\n${contentBase64.slice(4)} `,
    purpose: 'api-testing',
  });
  assert.deepEqual(prepared, {
    filename: 'notes.md',
    mimeType: 'application/octet-stream',
    contentBase64,
    purpose: 'api-testing',
  });
  const typed = preparePluginFileUpload({
    filename: 'a.docx',
    contentType: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    contentBase64,
  });
  assert.equal(
    typed.mimeType,
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  );
  assert.equal(typed.purpose, undefined);

  assert.equal(
    uploadRejectionCode(() => preparePluginFileUpload({ filename: '', contentBase64 })),
    'file_upload_filename_invalid',
  );
  assert.equal(
    uploadRejectionCode(() =>
      preparePluginFileUpload({
        filename: 'a'.repeat(PLUGIN_FILE_UPLOAD_MAX_FILENAME_CHARS + 1),
        contentBase64,
      }),
    ),
    'file_upload_filename_invalid',
  );
  assert.equal(
    uploadRejectionCode(() => preparePluginFileUpload({ filename: 'a.md', contentBase64: '' })),
    'file_upload_content_invalid',
  );
  assert.equal(
    uploadRejectionCode(() => preparePluginFileUpload({ filename: 'a.md', contentBase64: '???' })),
    'file_upload_content_invalid',
  );
  assert.equal(
    uploadRejectionCode(() =>
      preparePluginFileUpload({ filename: 'a.bin', contentBase64: 'A'.repeat(BASE64_LIMIT_CHARS + 4) }),
    ),
    'file_upload_too_large',
  );
  assert.equal(PLUGIN_FILE_UPLOAD_MAX_BYTES, 8 * MIB);
});

test('restorePluginFileUploadErrorCode restores failure code only for failed replies', () => {
  const failure = { code: 'file_upload_too_large' };
  const failed = {
    ok: false,
    error: { code: 'INTERNAL_ERROR', message: 'bridge failed' },
  };
  assert.deepEqual(restorePluginFileUploadErrorCode(failed, failure)?.error, {
    code: 'file_upload_too_large',
    message: 'bridge failed',
  });
  assert.equal(restorePluginFileUploadErrorCode(failed, {}), failed);
  const ok = { ok: true };
  assert.equal(restorePluginFileUploadErrorCode(ok, failure), ok);
  assert.equal(restorePluginFileUploadErrorCode(null, failure), null);
});

test('host.files.upload / delete are exact-match only in SDK allowlist', () => {
  for (const method of ['host.files.upload', 'host.files.delete']) {
    assert.equal(isT2MethodAllowed(method, [method]), true);
    assert.equal(isT2MethodAllowed(method, ['host.context', method]), true);
    for (const allowlist of [
      [],
      ['host:read'],
      ['host:write'],
      ['plugin:read'],
      ['plugin:write'],
      ['store:write'],
      ['data:store:write'],
      ['host:*'],
      ['*'],
      [`${method} `],
      [method.toUpperCase()],
    ]) {
      assert.equal(isT2MethodAllowed(method, allowlist), false, `${method} must reject ${JSON.stringify(allowlist)}`);
    }
  }
  assert.equal(isT2MethodAllowed('host.notify', ['host.files.upload']), false);
});

test('plugins request both host.files.* methods and host renders them through the bridge', () => {
  for (const plugin of ['api-testing', 'ui-automation']) {
    const manifest = fs.readFileSync(
      path.join(repoRoot, 'bundled-plugins', plugin, 'wharttest.plugin.yaml'),
      'utf8',
    );
    assert.match(manifest, /^\s*-\s+host\.files\.upload\s*$/m, `${plugin} must declare upload`);
    assert.match(manifest, /^\s*-\s+host\.files\.delete\s*$/m, `${plugin} must declare delete`);
  }
  const iframe = fs.readFileSync(path.join(repoRoot, 'apps/web/src/host/PluginIframe.tsx'), 'utf8');
  assert.match(iframe, /restorePluginFileUploadErrorCode/);
  assert.match(iframe, /\/files\/upload/);
  assert.match(iframe, /\/files\/delete/);
  const apiTestingApi = fs.readFileSync(
    path.join(repoRoot, 'bundled-plugins/api-testing/frontend/src/api.ts'),
    'utf8',
  );
  assert.match(apiTestingApi, /'host\.files\.upload'/);
  const uiApi = fs.readFileSync(
    path.join(repoRoot, 'bundled-plugins/ui-automation/frontend/src/api.ts'),
    'utf8',
  );
  assert.match(uiApi, /'host\.files\.upload'/);
});
