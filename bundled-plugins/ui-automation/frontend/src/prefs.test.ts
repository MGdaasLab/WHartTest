import { beforeEach, describe, expect, it, vi } from 'vitest';
import { updateScope } from './api';
import * as prefs from './prefs';
import { installBridge, removeBridge, type BridgeFixture } from './test/mockBridge';

let fixture: BridgeFixture;

describe('prefs (plugin.store backed)', () => {
  beforeEach(() => {
    removeBridge();
    fixture = installBridge({
      rpcHandlers: {
        'plugin.store.get': () => ({ found: true, value: { envId: 'saved-env' } }),
      },
    });
    updateScope({ projectId: 'p-1' });
  });

  it('hydrates the per-project key once and merges saved server values', async () => {
    await prefs.ready();
    expect(fixture.rpc).toHaveBeenCalledWith(
      'plugin.store.get',
      { namespace: 'prefs', key: 'run.p-1' },
      15000,
    );
    expect(prefs.get('envId')).toBe('saved-env');
    await prefs.ready();
    expect(fixture.rpc).toHaveBeenCalledTimes(1);
  });

  it('re-hydrates when the project changes', async () => {
    await prefs.ready();
    fixture.rpc.mockClear();
    updateScope({ projectId: 'p-2' });
    await prefs.ready();
    expect(fixture.rpc).toHaveBeenCalledWith(
      'plugin.store.get',
      { namespace: 'prefs', key: 'run.p-2' },
      15000,
    );
  });

  it('writes through plugin.store.put and keeps the value in session memory', async () => {
    await prefs.ready();
    prefs.set('nodeId', 'n1');
    expect(fixture.rpc).toHaveBeenCalledWith(
      'plugin.store.put',
      expect.objectContaining({ namespace: 'prefs', key: 'run.p-1', value: { envId: 'saved-env', nodeId: 'n1' } }),
      15000,
    );
    expect(prefs.get('nodeId')).toBe('n1');
  });

  it('falls back to session memory when storage read/write fails', async () => {
    fixture.rpc.mockRejectedValue(new Error('denied'));
    updateScope({ projectId: 'p-fail' });
    await expect(prefs.ready()).resolves.toEqual({});
    expect(() => prefs.set('envId', 'env-a')).not.toThrow();
    expect(prefs.get('envId')).toBe('env-a');
  });
});
