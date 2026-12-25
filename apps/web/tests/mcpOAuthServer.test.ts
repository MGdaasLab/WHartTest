import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  normalizePlatformMcpGrantList,
  normalizePlatformMcpState,
} from '../src/pages/settings/panes/mcp/McpServers.types.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

test('normalizePlatformMcpState exposes oauthClientConfig alongside Bearer clientConfig', () => {
  const state = normalizePlatformMcpState({
    enabled: true,
    endpoint: 'http://127.0.0.1:8080/mcp',
    transport: 'Streamable HTTP',
    authType: 'OAuth 2.1 / Bearer Token',
    rateLimitPerMin: 60,
    scope: '当前工作区',
    maskedToken: 'wht_live_••••••••abcd',
    clientConfig: {
      mcpServers: {
        wharttest: {
          type: 'streamable-http',
          url: 'http://127.0.0.1:8080/mcp',
          headers: { Authorization: 'Bearer wht_live_••••••••abcd' },
        },
      },
    },
    oauthClientConfig: {
      mcpServers: {
        wharttest: {
          type: 'streamable-http',
          url: 'http://127.0.0.1:8080/mcp',
        },
      },
    },
    tools: [],
  });

  assert.equal(state.authType, 'OAuth 2.1 / Bearer Token');
  assert.match(state.clientConfig, /Authorization/);
  assert.doesNotMatch(state.oauthClientConfig, /Authorization/);
  assert.match(state.oauthClientConfig, /http:\/\/127\.0\.0\.1:8080\/mcp/);
});

test('normalizePlatformMcpGrantList parses grant items, scope, and activeCount safely', () => {
  const list = normalizePlatformMcpGrantList({
    items: [
      {
        id: 'mcpg_1',
        clientId: 'mcpc_1',
        clientName: 'Cursor Desktop',
        authType: 'oauth',
        scope: 'mcp:read',
        userId: 'u-admin',
        userName: '段先生',
        userEmail: 'owner@example.com',
        tokenPrefix: 'wht_mcp_at_1234',
        status: 'active',
        createdAt: '2026-12-02T00:00:00Z',
        lastUsedAt: '',
        expiresAt: '2027-01-01T00:00:00Z',
      },
      { id: '' },
    ],
    canManageAll: true,
    activeCount: 1,
    scope: 'all',
  });

  assert.equal(list.items.length, 1);
  assert.equal(list.items[0].clientName, 'Cursor Desktop');
  assert.equal(list.items[0].scope, 'mcp:read');
  assert.equal(list.canManageAll, true);
  assert.equal(list.activeCount, 1);
  assert.equal(list.scope, 'all');
});

test('MCP OAuth consent page and Authorized Clients row list preserve semantics and tokenized CSS', () => {
  const consentTsx = fs.readFileSync(
    path.join(webSrc, 'pages/oauth/McpOAuthAuthorizePage.tsx'),
    'utf8',
  );
  assert.match(consentTsx, /import \{[^}]*\bRadio\b[^}]*\} from 'antd';/);
  assert.match(consentTsx, /<Form\b/);
  assert.match(consentTsx, /<fieldset\b/);
  assert.match(consentTsx, /<legend\b/);
  assert.match(consentTsx, /<Radio\b/);
  assert.match(consentTsx, /htmlType="submit"/);
  assert.match(consentTsx, /\/api\/v1\/ai\/mcp\/platform\/oauth\/decision/);

  const consentCss = fs
    .readFileSync(path.join(webSrc, 'pages/oauth/McpOAuthAuthorizePage.css'), 'utf8')
    .replace(/\/\*[\s\S]*?\*\//g, '');
  assert.doesNotMatch(consentCss, /#[0-9a-fA-F]{3,8}\b/, 'McpOAuthAuthorizePage.css must not hardcode hex colors');
  assert.doesNotMatch(consentCss, /\brgba?\s*\(/i, 'McpOAuthAuthorizePage.css must not hardcode rgb/rgba');
  assert.match(consentCss, /accent-color:\s*var\(--accent\)/);

  // WHTEST-2621：授权列表是弹窗宽度的行卡（<ul> 行卡 + EmptyData），不再用固定 760px 最小宽的表格横滚。
  const grantsTsx = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/mcp/McpServers.GrantsPanel.tsx'),
    'utf8',
  );
  assert.match(grantsTsx, /className="mcp-grant-list"/);
  assert.match(grantsTsx, /className="mcp-grant-row"/);
  assert.match(grantsTsx, /<EmptyData variant="plain"/);
  assert.doesNotMatch(grantsTsx, /<Table<PlatformMcpGrant>/, '授权列表不再用固定最小宽的表格（WHTEST-2621）');
  assert.doesNotMatch(grantsTsx, /scroll=\{\{ x:/);

  const mcpCss = fs
    .readFileSync(path.join(webSrc, 'pages/settings/panes/mcp/McpServersPane.css'), 'utf8')
    .replace(/\/\*[\s\S]*?\*\//g, '');
  assert.match(mcpCss, /\.mcp-grant-row \{/);
  assert.match(mcpCss, /\.mcp-grant-row \+ \.mcp-grant-row \{/);
  assert.doesNotMatch(mcpCss, /#[0-9a-fA-F]{3,8}\b/);
  assert.doesNotMatch(mcpCss, /\brgba?\s*\(/i);
});
