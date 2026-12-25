import test from 'node:test';
import assert from 'node:assert/strict';
import {
  PLUGIN_INTEROP_ERROR_CODES,
  PluginInteropClientError,
  buildPluginInteropAvailableUrl,
  buildPluginInteropCallBody,
  isPluginInteropErrorCode,
  restorePluginInteropErrorCode,
} from '../src/host/pluginInterop.ts';

test('PLUGIN_INTEROP_ERROR_CODES covers all 14 contract error codes and rejects unknown codes', () => {
  assert.equal(PLUGIN_INTEROP_ERROR_CODES.length, 14);
  for (const code of PLUGIN_INTEROP_ERROR_CODES) {
    assert.equal(isPluginInteropErrorCode(code), true);
  }
  assert.equal(isPluginInteropErrorCode('INTERNAL_ERROR'), false);
  assert.equal(isPluginInteropErrorCode('http_500'), false);
  assert.equal(isPluginInteropErrorCode(''), false);
  assert.equal(isPluginInteropErrorCode(null), false);
});

test('restorePluginInteropErrorCode restores only allowlisted interop error codes', () => {
  const reply = { ok: false, error: { code: 'INTERNAL_ERROR', message: 'denied' } };
  const restored = restorePluginInteropErrorCode(reply, { code: 'plugin_interop_mode_mismatch' });
  assert.equal(restored?.error?.code, 'plugin_interop_mode_mismatch');

  const untouched = restorePluginInteropErrorCode(reply, {});
  assert.equal(untouched?.error?.code, 'INTERNAL_ERROR');

  const okReply = { ok: true };
  assert.deepEqual(restorePluginInteropErrorCode(okReply, { code: 'plugin_interop_timeout' }), okReply);
});

test('buildPluginInteropCallBody validates required fields and payload shape', () => {
  const valid = buildPluginInteropCallBody({
    pluginId: ' com.wharttest.requirements ',
    export: ' requirements.list@1 ',
    payload: { page: 1 },
  });
  assert.deepEqual(valid, {
    pluginId: 'com.wharttest.requirements',
    export: 'requirements.list@1',
    payload: { page: 1 },
  });

  const emptyPayload = buildPluginInteropCallBody({
    pluginId: 'com.wharttest.requirements',
    export: 'requirements.list@1',
  });
  assert.deepEqual(emptyPayload.payload, {});

  assert.throws(
    () => buildPluginInteropCallBody({ pluginId: '', export: 'requirements.list@1' }),
    (err: unknown) => err instanceof PluginInteropClientError && err.code === 'plugin_interop_invalid_payload',
  );
  assert.throws(
    () => buildPluginInteropCallBody({ pluginId: 'a.b', export: 'x.y@1', payload: [1, 2] }),
    (err: unknown) => err instanceof PluginInteropClientError && err.code === 'plugin_interop_invalid_payload',
  );
});

test('buildPluginInteropAvailableUrl appends encoded pluginId filter only when present', () => {
  assert.equal(
    buildPluginInteropAvailableUrl('/api/v1/plugins/custom.a/bridge/', {}),
    '/api/v1/plugins/custom.a/bridge/available',
  );
  assert.equal(
    buildPluginInteropAvailableUrl('/api/v1/plugins/custom.a/bridge', {
      pluginId: 'com.wharttest.requirements',
    }),
    '/api/v1/plugins/custom.a/bridge/available?pluginId=com.wharttest.requirements',
  );
});
