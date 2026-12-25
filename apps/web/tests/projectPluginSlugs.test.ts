import assert from 'node:assert/strict';
import test from 'node:test';
import type { CompositionResponse } from '@wharttest/ui-plugin-sdk';
import {
  buildProjectPluginNavEntries,
  resolvePluginNavItemKey,
} from '../src/host/projectPluginSlugs.ts';
import { computeDashboardTokenComposition } from '../src/pages/dashboard/DashboardTokenMetrics.ts';

test('buildProjectPluginNavEntries honors explicit data.slug and disambiguates colliding plugins (WHTEST-541)', () => {
  const composition: CompositionResponse = {
    schemaVersion: 1,
    etag: 'c-1-test',
    generatedAt: '2026-01-01T00:00:00Z',
    expiresAt: '2026-01-01T00:05:00Z',
    user: { id: 'u-1', displayName: 'Admin' },
    tenant: { id: 't-1', name: 'Tenant' },
    project: { id: 'proj-1', name: 'Proj 1' },
    uiCapabilities: [],
    routes: [],
    menu: [],
    slots: {
      'project.nav.item': [
        {
          id: 'com.acme.alpha.nav',
          label: 'Alpha Cases',
          order: 10,
          contract: 'project.nav.item@1',
          path: '/cases',
          data: { pluginId: 'com.acme.alpha', slug: 'cases' },
        },
        {
          id: 'com.acme.beta.nav',
          label: 'Beta Cases',
          order: 20,
          contract: 'project.nav.item@1',
          path: '/cases',
          data: { pluginId: 'com.acme.beta', slug: 'cases' },
        },
        {
          id: 'com.acme.gamma.nav',
          label: 'Gamma Suite',
          order: 30,
          contract: 'project.nav.item@1',
          path: '/legacy',
          data: { pluginId: 'com.acme.gamma', slug: 'explicit-suite' },
        },
      ],
      'project.page.route': [
        {
          id: 'com.acme.alpha.page',
          label: 'Alpha Cases',
          order: 10,
          contract: 'project.page.route@1',
          path: '/cases',
          data: { pluginId: 'com.acme.alpha', slug: 'cases' },
        },
        {
          id: 'com.acme.beta.page',
          label: 'Beta Cases',
          order: 20,
          contract: 'project.page.route@1',
          path: '/cases',
          data: { pluginId: 'com.acme.beta', slug: 'cases' },
        },
        {
          id: 'com.acme.gamma.page',
          label: 'Gamma Suite',
          order: 30,
          contract: 'project.page.route@1',
          path: '/legacy',
          data: { pluginId: 'com.acme.gamma', slug: 'explicit-suite' },
        },
      ],
    },
  };

  const entries = buildProjectPluginNavEntries(composition, 'proj-1');
  assert.equal(entries.length, 3);
  const byPlugin = new Map(entries.map((e) => [e.pluginId, e]));

  assert.equal(byPlugin.get('com.acme.alpha')?.slug, 'cases');
  assert.equal(byPlugin.get('com.acme.alpha')?.page, 'com.acme.alpha.page');

  assert.equal(byPlugin.get('com.acme.beta')?.slug, 'beta-cases');
  assert.equal(byPlugin.get('com.acme.beta')?.page, 'com.acme.beta.page');
  assert.equal(byPlugin.get('com.acme.beta')?.path, '/projects/proj-1/p/beta-cases');

  assert.equal(byPlugin.get('com.acme.gamma')?.slug, 'explicit-suite');
  assert.equal(byPlugin.get('com.acme.gamma')?.path, '/projects/proj-1/p/explicit-suite');
});

test('buildProjectPluginNavEntries preserves multiple slugs pointing to the same project.page.route (WHTEST-609)', () => {
  const composition: CompositionResponse = {
    schemaVersion: 1,
    etag: 'c-2-test',
    generatedAt: '2026-01-01T00:00:00Z',
    expiresAt: '2026-01-01T00:05:00Z',
    user: { id: 'u-1', displayName: 'Admin' },
    tenant: { id: 't-1', name: 'Tenant' },
    project: { id: 'p1', name: 'Project 1' },
    uiCapabilities: [],
    routes: [],
    menu: [],
    slots: {
      'project.nav.item': [
        {
          id: 'com.acme.alpha.nav.cases',
          label: 'All Cases',
          order: 10,
          contract: 'project.nav.item@1',
          path: '/cases',
          data: { pluginId: 'com.acme.alpha', slug: 'cases' },
        },
        {
          id: 'com.acme.alpha.nav.recent',
          label: 'Recent Cases',
          order: 20,
          contract: 'project.nav.item@1',
          path: '/recent-cases',
          data: { pluginId: 'com.acme.alpha', slug: 'recent-cases' },
        },
        {
          id: 'com.acme.alpha.nav.dup',
          label: 'Duplicate Cases',
          order: 30,
          contract: 'project.nav.item@1',
          path: '/cases',
          data: { pluginId: 'com.acme.alpha', slug: 'cases' },
        },
      ],
      'project.page.route': [
        {
          id: 'com.acme.alpha.page',
          label: 'Alpha Cases Page',
          order: 10,
          contract: 'project.page.route@1',
          path: '/cases',
          data: { pluginId: 'com.acme.alpha', slug: 'cases' },
        },
        {
          id: 'com.acme.solo.page',
          label: 'Solo Route Only',
          order: 40,
          contract: 'project.page.route@1',
          path: '/solo-board',
          data: { pluginId: 'com.acme.solo', slug: 'solo-board' },
        },
      ],
    },
  };

  const entries = buildProjectPluginNavEntries(composition, 'p1');
  assert.equal(entries.length, 3);
  assert.deepEqual(
    entries.map((e) => e.slug),
    ['cases', 'recent-cases', 'solo-board'],
  );

  const bySlug = new Map(entries.map((e) => [e.slug, e]));
  assert.equal(bySlug.get('cases')?.page, 'com.acme.alpha.page');
  assert.equal(bySlug.get('cases')?.path, '/projects/p1/p/cases');
  assert.equal(bySlug.get('recent-cases')?.page, 'com.acme.alpha.page');
  assert.equal(bySlug.get('recent-cases')?.path, '/projects/p1/p/recent-cases');
  assert.notEqual(bySlug.get('cases')?.id, bySlug.get('recent-cases')?.id);
  assert.notEqual(
    resolvePluginNavItemKey(bySlug.get('cases')!),
    resolvePluginNavItemKey(bySlug.get('recent-cases')!),
  );
  assert.equal(bySlug.get('solo-board')?.page, 'com.acme.solo.page');
});

test('computeDashboardTokenComposition includes unsplit legacy tokens in composition denominator (WHTEST-619)', () => {
  const splitOnly = computeDashboardTokenComposition({
    total: 240,
    input: 150,
    output: 90,
    unsplit: 0,
    cacheRead: 60,
  });
  assert.equal(splitOnly.compSum, 240);
  assert.equal(splitOnly.unsplitTokens, 0);
  assert.equal(Math.round((splitOnly.uncachedPct + splitOnly.cachePct) * 10) / 10, 62.5);
  assert.equal(Math.round(splitOnly.outPct * 10) / 10, 37.5);

  const mixed = computeDashboardTokenComposition({
    total: 500_240,
    input: 150,
    output: 90,
    unsplit: 500_000,
    cacheRead: 60,
  });
  assert.equal(mixed.compSum, 500_240);
  assert.equal(mixed.unsplitTokens, 500_000);
  assert.equal(Math.round((mixed.uncachedPct + mixed.cachePct) * 10) / 10, 0.0);
  assert.equal(Math.round(mixed.outPct * 10) / 10, 0.0);
  assert.equal(Math.round(mixed.unsplitPct * 10) / 10, 100.0);
});
