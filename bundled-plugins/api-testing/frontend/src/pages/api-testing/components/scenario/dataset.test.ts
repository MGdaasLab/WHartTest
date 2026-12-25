import { describe, expect, it } from 'vitest';
import { normalizeScenarioDataset } from './dataset';

describe('normalizeScenarioDataset', () => {
  it('keeps columns and rows and defaults the filename', () => {
    expect(
      normalizeScenarioDataset({
        columns: ['username', 'password'],
        rows: [
          ['alice', 'pw1'],
          ['bob', 'pw2'],
        ],
      }),
    ).toEqual({
      filename: 'dataset.csv',
      columns: ['username', 'password'],
      rows: [
        ['alice', 'pw1'],
        ['bob', 'pw2'],
      ],
    });
  });

  it('rejects incomplete or ragged datasets', () => {
    expect(normalizeScenarioDataset(null)).toBeNull();
    expect(normalizeScenarioDataset({ columns: [], rows: [] })).toBeNull();
    expect(normalizeScenarioDataset({ columns: ['a'], rows: [] })).toBeNull();
    expect(normalizeScenarioDataset({ columns: ['a', ''], rows: [['1', '2']] })).toBeNull();
    expect(normalizeScenarioDataset({ columns: ['a'], rows: [['1'], ['2', '3']] })).toBeNull();
  });

  it('stringifies cells and trims header names', () => {
    expect(
      normalizeScenarioDataset({
        filename: ' accounts.csv ',
        columns: [' user ', 'count'],
        rows: [[123, 4]],
      }),
    ).toEqual({
      filename: 'accounts.csv',
      columns: ['user', 'count'],
      rows: [['123', '4']],
    });
  });
});
