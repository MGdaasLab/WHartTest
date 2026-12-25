import { describe, expect, it } from 'vitest';
import {
  isMultipartContentType,
  multipartBodyFromDefinition,
  newMultipartField,
  parseMultipart,
  serializeMultipart,
} from './multipart';

describe('multipart helpers', () => {
  it('serializes canonical parts, dropping blank-key rows and row ids', () => {
    const rows = [
      {
        ...newMultipartField(),
        key: ' file ',
        type: 'file' as const,
        fileId: 'fl-1',
        filename: 'a.png',
      },
      { ...newMultipartField(), key: 'note', type: 'text' as const, value: 'hi' },
      { ...newMultipartField(), key: 'off', type: 'text' as const, value: 'x', enabled: false },
      { ...newMultipartField(), key: '   ', type: 'text' as const, value: 'ignored' },
    ];
    const body = serializeMultipart(rows);
    expect(JSON.parse(body)).toEqual([
      { key: 'file', type: 'file', fileId: 'fl-1', filename: 'a.png', enabled: true },
      { key: 'note', type: 'text', value: 'hi', enabled: true },
      { key: 'off', type: 'text', value: 'x', enabled: false },
    ]);
    const parsed = parseMultipart(body);
    expect(parsed).toHaveLength(3);
    expect(parsed[0]).toMatchObject({
      key: 'file',
      type: 'file',
      fileId: 'fl-1',
      filename: 'a.png',
      enabled: true,
    });
    expect(parsed[0].id).not.toBe(parsed[1].id);
    expect(serializeMultipart(parsed)).toBe(body);
  });

  it('tolerates legacy object examples and invalid text', () => {
    expect(parseMultipart('{"a":"1","b":"2"}')).toMatchObject([
      { key: 'a', type: 'text', value: '1', enabled: true },
      { key: 'b', type: 'text', value: '2', enabled: true },
    ]);
    expect(parseMultipart('not json')).toEqual([]);
    expect(parseMultipart('')).toEqual([]);
    expect(parseMultipart('[{"key":"","type":"text"}]')).toEqual([]);
  });

  it('detects multipart content type and canonicalizes imported definitions', () => {
    expect(isMultipartContentType('Multipart/Form-Data; boundary=x')).toBe(true);
    expect(isMultipartContentType('application/json')).toBe(false);
    expect(
      multipartBodyFromDefinition(
        '[{"key":"file","type":"file","filename":"a.txt"},{"key":"note","type":"text","value":"hi"}]',
      ),
    ).toBe(
      '[{"key":"file","type":"file","fileId":"","filename":"a.txt","enabled":true},{"key":"note","type":"text","value":"hi","enabled":true}]',
    );
  });
});
