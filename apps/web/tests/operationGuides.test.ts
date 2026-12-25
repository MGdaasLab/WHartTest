import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { CAPABILITY_POINTS } from '../src/host/capabilities.ts';
import {
  CORE_OPERATION_GUIDE_IDS,
  GUIDE_CATEGORY_LABELS,
  GUIDE_CATEGORY_ORDER,
  GUIDE_ICONS,
  OPERATION_GUIDES,
  canStartOperationGuide,
  filterAvailableOperationGuides,
  getOperationGuide,
  isCoreOperationGuideId,
  orderedCategoriesForLayer,
  nextOperationGuideInQueue,
  resolveFullOperationStartGuide,
  resolveGuidePath,
} from '../src/host/onboarding/operationGuides.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

function collectSourceFiles(dir: string): string[] {
  const results: string[] = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      results.push(...collectSourceFiles(full));
    } else if (entry.name.endsWith('.ts') || entry.name.endsWith('.tsx')) {
      results.push(full);
    }
  }
  return results;
}

const allSrcText = collectSourceFiles(webSrc)
  .map((file) => fs.readFileSync(file, 'utf8'))
  .join('\n');

test('all 15 operation guides have unique ids, valid categories, valid icons, and valid CAP points', () => {
  assert.equal(OPERATION_GUIDES.length, 15);
  const capSet = new Set<string>(CAPABILITY_POINTS);
  const navIconSource = fs.readFileSync(path.join(webSrc, 'host/NavIcon.tsx'), 'utf8');
  const seenIds = new Set<string>();

  for (const guide of OPERATION_GUIDES) {
    assert.match(guide.id, /^[a-z][a-zA-Z0-9]*$/);
    assert.equal(seenIds.has(guide.id), false, `duplicate id: ${guide.id}`);
    seenIds.add(guide.id);
    assert.equal(GUIDE_CATEGORY_ORDER.includes(guide.category), true, guide.id);
    assert.ok(GUIDE_CATEGORY_LABELS[guide.category].zh.length > 0);
    assert.ok(GUIDE_CATEGORY_LABELS[guide.category].en.length > 0);

    const icon = GUIDE_ICONS[guide.id];
    assert.ok(icon, `missing icon for ${guide.id}`);
    assert.equal(
      navIconSource.includes(`'${icon}'`) || navIconSource.includes(`${icon}:`),
      true,
      `unknown NavIcon key ${icon} for ${guide.id}`,
    );

    for (const point of guide.requiresAll ?? []) {
      assert.equal(capSet.has(point), true, `invalid requiresAll CAP ${point} in ${guide.id}`);
    }
    for (const point of guide.requiresAny ?? []) {
      assert.equal(capSet.has(point), true, `invalid requiresAny CAP ${point} in ${guide.id}`);
    }
    for (const nextId of guide.nextGuides ?? []) {
      assert.ok(getOperationGuide(nextId), `unknown nextGuide ${nextId} in ${guide.id}`);
    }
  }
});

test('declarative operation guides satisfy copy budgets, bilingual symmetry, and real page selectors', () => {
  for (const guide of OPERATION_GUIDES) {
    assert.ok(guide.title.zh.length > 0 && guide.title.zh.length <= 16, `${guide.id} zh title too long: ${guide.title.zh}`);
    assert.ok(guide.title.en.length > 0, `${guide.id} en title empty`);
    assert.ok(guide.summary.zh.length > 0, `${guide.id} zh summary empty`);
    assert.ok(guide.summary.en.length > 0, `${guide.id} en summary empty`);

    if (CORE_OPERATION_GUIDE_IDS.has(guide.id)) {
      assert.equal(guide.engine, 'core', guide.id);
      assert.equal(isCoreOperationGuideId(guide.id), true);
      continue;
    }

    assert.equal(guide.engine, 'declarative', guide.id);
    assert.equal(isCoreOperationGuideId(guide.id), false);
    assert.ok(guide.steps.length >= 3, `${guide.id} should have at least 3 steps`);

    for (const step of guide.steps) {
      assert.ok(step.title.zh.length > 0 && step.title.zh.length <= 12, `${guide.id}.${step.id} zh title too long`);
      assert.ok(step.title.en.length > 0, `${guide.id}.${step.id} en title empty`);
      assert.ok(step.description.zh.length > 0 && step.description.zh.length <= 80, `${guide.id}.${step.id} zh desc too long`);
      assert.ok(step.description.en.length > 0, `${guide.id}.${step.id} en desc empty`);

      if (step.target) {
        const pageMatches = [...step.target.matchAll(/\[data-page="([^"]+)"\]/g)];
        for (const match of pageMatches) {
          const pageId = match[1];
          // Dynamic overview uses data-page={moduleId}; all static pages declare data-page="<id>".
          if (pageId === 'project-overview') {
            assert.equal(allSrcText.includes('data-page={moduleId}'), true);
            continue;
          }
          if (pageId.startsWith('project-policy-')) {
            assert.equal(allSrcText.includes('prj-pane-stack'), true);
            continue;
          }
          assert.equal(
            allSrcText.includes(`data-page="${pageId}"`),
            true,
            `missing data-page="${pageId}" referenced by ${guide.id}.${step.id}`,
          );
        }
      }
    }
  }
});

test('operation guides filter cleanly by layer, projectId, and permissions', () => {
  const allowAll = () => true;
  const allowNone = () => false;

  assert.deepEqual(orderedCategoriesForLayer('platform'), [
    'quickstart',
    'ai',
    'project',
    'governance',
  ]);
  assert.deepEqual(orderedCategoriesForLayer('project'), [
    'project',
    'quickstart',
    'ai',
    'governance',
  ]);

  const platformAll = filterAvailableOperationGuides(allowAll, 'platform', null);
  assert.equal(platformAll.length, 12);
  assert.equal(platformAll.every((guide) => guide.layer === 'platform'), true);

  const projectAll = filterAvailableOperationGuides(allowAll, 'project', 'demo-1');
  assert.equal(projectAll.length, 3);
  assert.equal(projectAll.every((guide) => guide.layer === 'project'), true);
  assert.equal(projectAll[0].category, 'project');

  assert.equal(filterAvailableOperationGuides(allowAll, 'project', null).length, 0);

  // Without any permissions, logged-in users still get self-service quickchatEntry + firstChat + approvalRules on platform.
  const platformNone = filterAvailableOperationGuides(allowNone, 'platform', null);
  assert.deepEqual(
    platformNone.map((guide) => guide.id),
    ['quickchatEntry', 'firstChat', 'approvalRules'],
  );

  // Project-layer guides all depend on a project capability, so no-permission users get none.
  const projectNone = filterAvailableOperationGuides(allowNone, 'project', 'p-1');
  assert.deepEqual(projectNone.map((guide) => guide.id), []);

  assert.equal(
    resolveGuidePath('/projects/:projectId/repos', 'demo 1'),
    '/projects/demo%201/repos',
  );
  assert.equal(resolveGuidePath('/projects/:projectId/repos', null), null);
  assert.equal(resolveGuidePath('/chat', null), '/chat');
  assert.equal(
    canStartOperationGuide(getOperationGuide('projectRepos')!, allowAll, 'platform', 'demo-1'),
    false,
  );

  // Full-flow queue covers every available guide in the current layer (12 on platform, 3 on project).
  assert.equal(
    resolveFullOperationStartGuide(platformAll, {
      llmModel: 'completed',
      quickchatEntry: 'completed',
      projectCreation: 'completed',
    }),
    'firstChat',
  );
  assert.equal(nextOperationGuideInQueue(platformAll, 'quickchatEntry'), 'firstChat');
  assert.equal(nextOperationGuideInQueue(platformAll, 'firstChat'), 'mcpSetup');
  assert.equal(nextOperationGuideInQueue(platformAll, 'rbacSetup'), null);
  assert.equal(nextOperationGuideInQueue(projectAll, 'projectRepos'), 'projectVersions');
  assert.equal(nextOperationGuideInQueue(projectAll, 'projectVersions'), 'projectPolicy');
  assert.equal(nextOperationGuideInQueue(projectAll, 'projectPolicy'), null);

  // firstChat guides the user through the right-side Quick Chat drawer instead of full-screen /chat.
  const firstChat = getOperationGuide('firstChat')!;
  assert.equal(firstChat.steps.length, 4);
  assert.equal(firstChat.steps.some((step) => step.path === '/chat'), false);
  assert.equal(
    firstChat.steps[0].target,
    '[data-onboarding="quickchat-topbar-entry"], [data-onboarding="quickchat-floating-entry"]',
  );
  assert.equal(firstChat.steps[0].advanceOnAppear, '.qc-popover');
  assert.equal(firstChat.steps[1].action, 'openQuickChatDrawer');
  assert.equal(firstChat.steps[1].target, '[data-onboarding="quickchat-main-session"]');
  assert.equal(firstChat.steps[1].placement, 'leftTop');
  assert.equal(firstChat.steps[2].id, 'chat-composer');
  assert.equal(firstChat.steps[2].target, '[data-onboarding="quickchat-composer"]');
  assert.equal(firstChat.steps[2].placement, 'top');
  assert.equal(firstChat.steps[2].draftPrompt?.zh, '你好，介绍一下你能做什么');
  assert.equal(firstChat.steps[2].draftPrompt?.en, 'Hi, tell me what you can do.');
  assert.equal(firstChat.steps[2].description.zh.includes('已自动填入'), true);
  assert.equal(firstChat.steps[2].description.en.includes('sample prompt'), true);
  assert.equal(firstChat.steps[2].primaryLabel?.zh, '下一步');
  assert.equal(firstChat.steps[3].id, 'chat-send');
  assert.equal(firstChat.steps[3].action, 'openQuickChatDrawer');
  assert.equal(firstChat.steps[3].target, '.qc-popover .chat-send-circle-btn');
  assert.equal(firstChat.steps[3].placement, 'top');
  assert.equal(firstChat.steps[3].triggerTargetOnComplete, true);
  assert.equal(firstChat.steps[3].description.zh.includes('点击高亮发送按钮'), true);
  assert.equal(firstChat.steps[3].description.en.includes('send button'), true);
  assert.equal(firstChat.steps[3].primaryLabel?.zh, '发送');
  assert.equal(allSrcText.includes('id="qc-session-sidebar"'), true);
  assert.equal(allSrcText.includes('data-onboarding="quickchat-main-session"'), true);
  const quickComposerSource = fs.readFileSync(
    path.join(webSrc, 'host/quickchat/QuickChatWidget.composer.tsx'),
    'utf8',
  );
  assert.equal(quickComposerSource.includes('data-onboarding="quickchat-composer"'), true);
  const tourSource = fs.readFileSync(
    path.join(webSrc, 'host/onboarding/OperationGuideTour.tsx'),
    'utf8',
  );
  assert.equal(tourSource.includes('placement: step.placement'), true);
  assert.equal(tourSource.includes('toggle.getAttribute(\'aria-expanded\') === \'false\''), true);
  assert.equal(tourSource.includes('TARGET_WAIT_GRACE_MS'), true);
  assert.equal(tourSource.includes('if (!activeStep || waitForTarget) return null;'), false);
  assert.equal(tourSource.includes('onFillQuickChatDraft'), true);
  assert.equal(tourSource.includes("addEventListener('click', handleTargetClick, true)"), true);
  assert.equal(tourSource.includes('targetEl.click()'), true);
  assert.equal(tourSource.includes('activeStep?.advanceOnClick'), true);
  assert.equal(tourSource.includes("document.addEventListener('click', handleDocumentClick, true)"), true);
  assert.equal(tourSource.includes('!event.isTrusted'), true);
  assert.equal(tourSource.includes('findAdvanceClickTarget'), true);
  assert.equal(tourSource.includes("node.closest('a')"), true);
  assert.equal(tourSource.includes('clickTarget?.click()'), true);
  assert.equal(tourSource.includes('candidate.disabled'), true);
  assert.equal(tourSource.includes("'button, [role=\"button\"], [role=\"menuitem\"], [data-nav-group]'"), true);
  assert.equal(tourSource.includes("'button, a, [role=\"button\"], [role=\"menuitem\"], [data-nav-group]'"), true);
  const appShellSource = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');
  assert.equal(appShellSource.includes('openWithDraft(prompt)'), true);
  const onboardingGuideSource = fs.readFileSync(
    path.join(webSrc, 'host/onboarding/OnboardingGuide.tsx'),
    'utf8',
  );
  assert.equal(onboardingGuideSource.includes('onFillQuickChatDraft={onFillQuickChatDraft}'), true);
});

test('clickable declarative steps advance on click, while panel steps do not', () => {
  const expected = [
    'mcpSetup.mcp-head',
    'mcpSetup.mcp-add',
    'skillsImport.skills-page',
    'skillsImport.skills-import',
    'sopAuthor.sop-head',
    'sopAuthor.sop-create',
    'nodeConnect.nodes-head',
    'nodeConnect.nodes-action',
    'approvalRules.approvals-entry',
    'approvalRules.approvals-open',
    'approvalRules.approvals-section',
    'projectRepos.repo-secrets-head',
    'projectRepos.repo-secrets-add',
    'projectRepos.repo-page',
    'projectRepos.repo-add',
    'projectVersions.ver-head',
    'projectVersions.ver-create',
    'pluginEnable.plugin-head',
    'pluginEnable.plugin-install',
    'notificationSetup.ntf-head',
    'notificationSetup.ntf-action',
    'rbacSetup.rbac-users',
    'rbacSetup.rbac-roles',
  ];
  const actual = OPERATION_GUIDES.flatMap((guide) =>
    guide.steps.filter((step) => step.advanceOnClick).map((step) => `${guide.id}.${step.id}`),
  );
  assert.deepEqual(actual.sort(), [...expected].sort());

  for (const guide of OPERATION_GUIDES) {
    if (CORE_OPERATION_GUIDE_IDS.has(guide.id)) continue;
    for (const step of guide.steps) {
      const isClickTarget = Boolean(
        step.target &&
          (/\.(ant-btn-primary|sops-create-btn|page-actions)\b/.test(step.target) ||
            /^\[data-nav="[^"]+"\]$/.test(step.target)),
      );
      if (isClickTarget) {
        assert.equal(step.advanceOnClick, true, `${guide.id}.${step.id} must advanceOnClick`);
      }
    }
  }

  for (const guideId of ['projectPolicy', 'firstChat'] as const) {
    const guide = getOperationGuide(guideId)!;
    for (const step of guide.steps) {
      assert.equal(step.advanceOnClick, undefined, `${guideId}.${step.id} should not advanceOnClick`);
    }
  }
});

test('page-entry declarative steps highlight the matching sidebar nav item', () => {
  const navTargets: Record<string, string> = {
    'mcpSetup.mcp-head': '[data-nav="settings-mcp"]',
    'skillsImport.skills-page': '[data-nav="settings-skills"]',
    'sopAuthor.sop-head': '[data-nav="settings-sops"]',
    'nodeConnect.nodes-head': '[data-nav-group="nodes"]',
    'approvalRules.approvals-entry': '[data-nav="account-menu"]',
    'approvalRules.approvals-open': '[data-nav="account-settings"]',
    'approvalRules.approvals-section': '[data-ps-section="approvals"]',
    'projectRepos.repo-secrets-head': '[data-nav="project-secrets"]',
    'projectRepos.repo-page': '[data-nav="project-repos"]',
    'projectVersions.ver-head': '[data-nav="project-versions"]',
    'pluginEnable.plugin-head': '[data-nav-group="plugin-market"]',
    'notificationSetup.ntf-head': '[data-nav="notifications"]',
    'rbacSetup.rbac-users': '[data-nav="settings-users"]',
    'rbacSetup.rbac-roles': '[data-nav="settings-roles"]',
  };
  for (const [ref, selector] of Object.entries(navTargets)) {
    const [guideId, stepId] = ref.split('.');
    const guide = getOperationGuide(guideId)!;
    const step = guide.steps.find((item) => item.id === stepId);
    assert.ok(step, `missing step ${ref}`);
    assert.equal(step.target, selector, `${ref} should highlight the sidebar nav target`);
    assert.equal(step.target.includes('.page-head'), false, `${ref} must not highlight .page-head`);
    assert.equal(step.advanceOnClick, true, `${ref} should advance after clicking the nav item`);
  }
  for (const [ref, groupId] of Object.entries({
    'pluginEnable.plugin-head': 'plugin-market',
    'nodeConnect.nodes-head': 'nodes',
  })) {
    const [guideId, stepId] = ref.split('.');
    const step = getOperationGuide(guideId)!.steps.find((item) => item.id === stepId);
    assert.ok(step, `missing step ${ref}`);
    assert.equal(
      step.target,
      `[data-nav-group="${groupId}"]`,
      `${ref} should use the single-entry nav group target`,
    );
    assert.equal(step.advanceOnClick, true, `${ref} should advance after clicking the nav group`);
  }
  const projectPolicy = getOperationGuide('projectPolicy')!;
  for (const step of projectPolicy.steps) {
    assert.equal(step.advanceOnClick, undefined, `projectPolicy.${step.id} keeps its content target`);
    assert.equal(Boolean(step.target?.includes('prj-pane-stack')), true, `projectPolicy.${step.id}`);
  }
});

test('mcpSetup walks through MCP add dialog fields and ends on the save step', () => {
  const mcpSetup = getOperationGuide('mcpSetup')!;
  assert.deepEqual(
    mcpSetup.steps.map((step) => step.id),
    [
      'mcp-head',
      'mcp-add',
      'mcp-name',
      'mcp-transport',
      'mcp-url',
      'mcp-token',
      'mcp-scope',
      'mcp-save',
    ],
  );
  assert.equal(
    mcpSetup.steps.some((step) => step.id === 'mcp-done'),
    false,
    'mcpSetup must end on the save button step',
  );
  const byId = new Map(mcpSetup.steps.map((step) => [step.id, step]));
  assert.equal(byId.get('mcp-add')?.advanceOnClick, true);
  assert.equal(byId.get('mcp-name')?.target, '[data-onboarding="mcp-add-name-field"]');
  assert.equal(byId.get('mcp-transport')?.target, '[data-onboarding="mcp-add-transport-field"]');
  assert.equal(byId.get('mcp-url')?.target, '[data-onboarding="mcp-add-url-field"]');
  assert.equal(byId.get('mcp-token')?.target, '[data-onboarding="mcp-add-token-field"]');
  assert.equal(byId.get('mcp-scope')?.target, '[data-onboarding="mcp-add-scope-field"]');
  const lastStep = mcpSetup.steps[mcpSetup.steps.length - 1];
  assert.equal(lastStep.id, 'mcp-save');
  assert.equal(lastStep.target, '[data-onboarding="mcp-add-save"]');
  assert.equal(lastStep.advanceOnDisappear, true);
  assert.equal(lastStep.advanceOnClick, undefined);
  assert.equal(lastStep.primaryLabel?.zh, '完成');
  assert.equal(lastStep.primaryLabel?.en, 'Done');
  assert.equal(lastStep.description.zh.includes('直接点「完成」'), true);
  assert.equal(lastStep.description.en.includes('click Done'), true);

  for (const step of mcpSetup.steps) {
    assert.ok(step.title.zh.length > 0 && step.title.zh.length <= 12, `${step.id} zh title budget`);
    assert.ok(
      step.description.zh.length > 0 && step.description.zh.length <= 80,
      `${step.id} zh desc budget`,
    );
    assert.ok(step.title.en.length > 0 && step.description.en.length > 0, `${step.id} en copy`);
  }

  const addDialogSource = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/mcp/McpServers.AddServerDialog.tsx'),
    'utf8',
  );
  for (const marker of [
    'mcp-add-name-field',
    'mcp-add-transport-field',
    'mcp-add-url-field',
    'mcp-add-token-field',
    'mcp-add-scope-field',
    'mcp-add-save',
  ]) {
    assert.equal(addDialogSource.includes(`data-onboarding="${marker}"`), true, `missing ${marker}`);
  }

  const tourSource = fs.readFileSync(
    path.join(webSrc, 'host/onboarding/OperationGuideTour.tsx'),
    'utf8',
  );
  assert.equal(tourSource.includes('activeStep?.advanceOnDisappear'), true);
  assert.equal(tourSource.includes('onCompleteRef.current(guide.id)'), true);
  assert.equal(tourSource.includes("closest('.ant-modal')"), true);
  assert.equal(tourSource.includes('zIndex={targetInModal ? 1040 : undefined}'), true);
  assert.equal(tourSource.includes("Boolean(targetEl?.closest('[popover]'))"), true);
  assert.equal(tourSource.includes('showSpotlight && !targetInPopover && spotlightRect'), true);
  assert.equal(tourSource.includes('wh-onboarding-mask--popover'), true);
});

test('skillsImport walks through the import dialog and ends on the submit step', () => {
  const skillsImport = getOperationGuide('skillsImport')!;
  assert.deepEqual(
    skillsImport.steps.map((step) => step.id),
    ['skills-page', 'skills-import', 'skills-mode', 'skills-upload', 'skills-options', 'skills-submit'],
  );
  assert.equal(
    skillsImport.steps.some((step) => step.id === 'skills-done'),
    false,
    'skillsImport must end on the import dialog submit step',
  );
  const byId = new Map(skillsImport.steps.map((step) => [step.id, step]));
  assert.equal(byId.get('skills-page')?.target, '[data-nav="settings-skills"]');
  assert.equal(byId.get('skills-page')?.advanceOnClick, true);
  assert.equal(byId.get('skills-import')?.target, '[data-page="settings-skills"] .ant-btn-primary');
  assert.equal(byId.get('skills-import')?.advanceOnClick, true);
  assert.equal(byId.get('skills-mode')?.target, '.skl-import-tabs .ant-tabs-nav');
  assert.equal(byId.get('skills-mode')?.advanceOnClick, undefined);
  assert.equal(byId.get('skills-upload')?.target, '.skl-import-tabs .ant-tabs-body-holder');
  assert.equal(byId.get('skills-upload')?.advanceOnClick, undefined);
  assert.equal(byId.get('skills-options')?.target, '[data-onboarding="skills-import-options"]');
  assert.equal(byId.get('skills-options')?.advanceOnClick, undefined);
  const lastStep = skillsImport.steps[skillsImport.steps.length - 1];
  assert.equal(lastStep.id, 'skills-submit');
  assert.equal(lastStep.target, '[data-onboarding="skills-import-submit"]');
  assert.equal(lastStep.advanceOnDisappear, true);
  assert.equal(lastStep.advanceOnClick, undefined);
  assert.equal(lastStep.primaryLabel?.zh, '完成');
  assert.equal(lastStep.primaryLabel?.en, 'Done');
  assert.equal(lastStep.description.zh.includes('直接点「完成」'), true);
  assert.equal(lastStep.description.en.includes('click Done'), true);

  for (const step of skillsImport.steps) {
    assert.ok(step.title.zh.length > 0 && step.title.zh.length <= 12, `${step.id} zh title budget`);
    assert.ok(
      step.description.zh.length > 0 && step.description.zh.length <= 80,
      `${step.id} zh desc budget`,
    );
    assert.ok(step.title.en.length > 0 && step.description.en.length > 0, `${step.id} en copy`);
  }

  const importDialogSource = fs.readFileSync(
    path.join(webSrc, 'pages/settings/panes/skills/SkillsImportDialog.tsx'),
    'utf8',
  );
  for (const marker of ['skills-import-options', 'skills-import-submit']) {
    assert.equal(
      importDialogSource.includes(`data-onboarding="${marker}"`),
      true,
      `missing ${marker}`,
    );
  }
});

test('remaining declarative guides cover their dialogs, forms, and final submit steps', () => {
  const expectGuide = (guideId: string, ids: string[]) => {
    const guide = getOperationGuide(guideId)!;
    assert.deepEqual(guide.steps.map((step) => step.id), ids, guideId);
    const last = guide.steps[guide.steps.length - 1];
    assert.equal(last.primaryLabel?.zh, '完成', `${guideId}.${last.id} zh primaryLabel`);
    assert.equal(last.primaryLabel?.en, 'Done', `${guideId}.${last.id} en primaryLabel`);
    return new Map(guide.steps.map((step) => [step.id, step]));
  };
  const expectMarkers = (relPath: string, markers: string[]) => {
    const source = fs.readFileSync(path.join(webSrc, relPath), 'utf8');
    for (const marker of markers) {
      assert.equal(
        source.includes(`data-onboarding="${marker}"`),
        true,
        `${relPath} missing data-onboarding="${marker}"`,
      );
    }
  };

  const nodes = expectGuide('nodeConnect', [
    'nodes-head',
    'nodes-action',
    'nodes-name',
    'nodes-ttl',
    'nodes-scope',
    'nodes-submit',
  ]);
  assert.equal(nodes.get('nodes-name')?.target, '[data-onboarding="node-connect-label-field"]');
  assert.equal(nodes.get('nodes-ttl')?.target, '[data-onboarding="node-connect-ttl-field"]');
  assert.equal(nodes.get('nodes-scope')?.target, '[data-onboarding="node-connect-scope-field"]');
  assert.equal(nodes.get('nodes-submit')?.target, '[data-onboarding="node-connect-submit"]');
  assert.equal(nodes.get('nodes-submit')?.advanceOnDisappear, true);
  expectMarkers('pages/nodes/ConnectNodeDialog.tsx', [
    'node-connect-label-field',
    'node-connect-ttl-field',
    'node-connect-scope-field',
    'node-connect-submit',
  ]);

  const sops = expectGuide('sopAuthor', ['sop-head', 'sop-create', 'sop-meta', 'sop-canvas', 'sop-save']);
  assert.equal(sops.get('sop-meta')?.target, '[data-onboarding="sops-meta-row"]');
  assert.equal(sops.get('sop-canvas')?.target, '[data-onboarding="sops-add-step"]');
  assert.equal(sops.get('sop-save')?.target, '[data-onboarding="sops-save"]');
  expectMarkers('pages/settings/panes/sops/WorkflowSopsPane.tsx', ['sops-meta-row', 'sops-save']);
  expectMarkers('pages/settings/panes/sops/WorkflowSopsCanvas.tsx', ['sops-add-step']);

  const approvals = expectGuide('approvalRules', [
    'approvals-entry',
    'approvals-open',
    'approvals-section',
  ]);
  assert.equal(approvals.get('approvals-open')?.target, '[data-nav="account-settings"]');
  assert.equal(approvals.get('approvals-section')?.target, '[data-ps-section="approvals"]');
  assert.equal(approvals.get('approvals-section')?.advanceOnClick, true);

  const plugins = expectGuide('pluginEnable', [
    'plugin-head',
    'plugin-install',
    'plugin-upload',
    'plugin-meta',
    'plugin-auto-enable',
    'plugin-submit',
  ]);
  assert.equal(plugins.get('plugin-install')?.advanceOnClick, true);
  assert.equal(plugins.get('plugin-install')?.target, '[data-onboarding="plugin-install-file"]');
  assert.equal(plugins.get('plugin-upload')?.target, '[data-onboarding="plugin-install-upload"]');
  assert.equal(plugins.get('plugin-meta')?.target, '[data-onboarding="plugin-install-meta"]');
  assert.equal(plugins.get('plugin-auto-enable')?.target, '[data-onboarding="plugin-install-auto-enable"]');
  assert.equal(plugins.get('plugin-submit')?.target, '[data-onboarding="plugin-install-submit"]');
  assert.equal(plugins.get('plugin-submit')?.advanceOnDisappear, true);
  expectMarkers('pages/plugin-market/PluginMarket.parts.tsx', ['plugin-install-file']);
  expectMarkers('pages/plugin-market/PluginMarket.dialogs.tsx', [
    'plugin-install-upload',
    'plugin-install-meta',
    'plugin-install-submit',
  ]);
  const pluginDialogs = fs.readFileSync(path.join(webSrc, 'pages/plugin-market/PluginMarket.dialogs.tsx'), 'utf8');
  assert.equal(pluginDialogs.includes('dataOnboarding="plugin-install-auto-enable"'), true);
  const pluginUi = fs.readFileSync(path.join(webSrc, 'pages/plugin-market/PluginMarket.ui.tsx'), 'utf8');
  assert.equal(pluginUi.includes('data-onboarding={dataOnboarding}'), true);

  const notifications = expectGuide('notificationSetup', [
    'ntf-head',
    'ntf-action',
    'ntf-kind',
    'ntf-name',
    'ntf-config',
    'ntf-enabled',
    'ntf-save',
  ]);
  assert.equal(notifications.get('ntf-action')?.advanceOnClick, true);
  assert.equal(notifications.get('ntf-action')?.target, '[data-onboarding="ntf-add-channel"]');
  assert.equal(notifications.get('ntf-kind')?.target, '[data-onboarding="ntf-channel-kind-field"]');
  assert.equal(notifications.get('ntf-name')?.target, '[data-onboarding="ntf-channel-name-field"]');
  assert.equal(notifications.get('ntf-config')?.target, '[data-onboarding="ntf-channel-config"]');
  assert.equal(notifications.get('ntf-enabled')?.target, '[data-onboarding="ntf-channel-enabled"]');
  assert.equal(notifications.get('ntf-save')?.target, '[data-onboarding="ntf-channel-save"]');
  assert.equal(notifications.get('ntf-save')?.advanceOnDisappear, true);
  expectMarkers('pages/notifications/ChannelsTab.tsx', ['ntf-add-channel']);
  expectMarkers('pages/notifications/ChannelDialog.tsx', [
    'ntf-channel-kind-field',
    'ntf-channel-name-field',
    'ntf-channel-config',
    'ntf-channel-enabled',
    'ntf-channel-save',
  ]);

  const repos = expectGuide('projectRepos', [
    'repo-secrets-head',
    'repo-secrets-add',
    'repo-kind',
    'repo-secret-name',
    'repo-secret-submit',
    'repo-page',
    'repo-add',
    'repo-url',
    'repo-name',
    'repo-credential',
    'repo-submit',
  ]);
  assert.equal(repos.get('repo-kind')?.target, '[data-onboarding="secret-kind-list"]');
  assert.equal(repos.get('repo-kind')?.advanceOnDisappear, true);
  assert.equal(repos.get('repo-secret-name')?.target, '[data-onboarding="secret-name-input"]');
  assert.equal(repos.get('repo-secret-submit')?.target, '[data-onboarding="secret-submit"]');
  assert.equal(repos.get('repo-secret-submit')?.advanceOnDisappear, true);
  assert.equal(repos.get('repo-url')?.target, '[data-onboarding="repo-url-input"]');
  assert.equal(repos.get('repo-name')?.target, '[data-onboarding="repo-name-input"]');
  assert.equal(repos.get('repo-credential')?.target, '[data-onboarding="repo-credential-select"]');
  assert.equal(repos.get('repo-submit')?.target, '[data-onboarding="repo-submit"]');
  assert.equal(repos.get('repo-submit')?.advanceOnDisappear, true);
  expectMarkers('pages/project/secrets/SecretsPage.kv.tsx', [
    'secret-kind-list',
    'secret-name-input',
    'secret-submit',
  ]);
  expectMarkers('pages/project/secrets/SecretsPage.dialogs.tsx', ['secret-name-input', 'secret-submit']);
  expectMarkers('pages/project/secrets/SecretsPage.database.tsx', ['secret-name-input', 'secret-submit']);
  expectMarkers('pages/project/repos/ReposPage.dialogs.tsx', [
    'repo-url-input',
    'repo-name-input',
    'repo-credential-select',
    'repo-submit',
  ]);

  const versions = expectGuide('projectVersions', [
    'ver-head',
    'ver-create',
    'ver-name',
    'ver-note',
    'ver-anchors',
    'ver-save',
  ]);
  assert.equal(versions.get('ver-name')?.target, '[data-onboarding="version-name-input"]');
  assert.equal(versions.get('ver-note')?.target, '[data-onboarding="version-note-input"]');
  assert.equal(versions.get('ver-anchors')?.target, '[data-onboarding="version-anchors-section"]');
  assert.equal(versions.get('ver-save')?.target, '[data-onboarding="version-save"]');
  assert.equal(versions.get('ver-save')?.advanceOnDisappear, true);
  expectMarkers('pages/project/versions/VersionsPage.dialogs.tsx', [
    'version-name-input',
    'version-note-input',
    'version-anchors-section',
    'version-save',
  ]);

});
