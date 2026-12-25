import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { PROJECTS_COPY } from '../src/pages/projects/ProjectsPage.i18n.ts';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

function readWeb(relPath: string): string {
  return readFileSync(path.join(ROOT, relPath), 'utf8');
}

test('ProjectsPage.i18n models copy stays key-symmetric between zh and en', () => {
  const zhKeys = Object.keys(PROJECTS_COPY.zh.drawer.models).sort();
  const enKeys = Object.keys(PROJECTS_COPY.en.drawer.models).sort();
  assert.deepEqual(zhKeys, enKeys);
  for (const key of zhKeys) {
    const zhVal = (PROJECTS_COPY.zh.drawer.models as Record<string, unknown>)[key];
    const enVal = (PROJECTS_COPY.en.drawer.models as Record<string, unknown>)[key];
    assert.equal(typeof zhVal, typeof enVal, `type mismatch on drawer.models.${key}`);
  }
  assert.match(PROJECTS_COPY.zh.drawer.models.deleteConfirmTitle('Alpha'), /Alpha/);
  assert.match(PROJECTS_COPY.en.drawer.models.deleteConfirmTitle('Alpha'), /Alpha/);
  assert.match(PROJECTS_COPY.zh.drawer.models.keyConfigured('sk-***1234'), /sk-\*\*\*1234/);
  assert.match(PROJECTS_COPY.en.drawer.models.keyConfigured('sk-***1234'), /sk-\*\*\*1234/);
});

test('chatApi.listModels only passes project_id when explicitly scoped to a project', () => {
  const apiSrc = readWeb('src/pages/chat/ChatPage.api.ts');
  assert.match(apiSrc, /listModels\(projectId\?:\s*string\s*\|\s*null\)/);
  assert.match(
    apiSrc,
    /\? `\?project_scope=true&project_id=\$\{encodeURIComponent\(pid\)\}`\s*:\s*'\?project_scope=true'/,
  );

  const quickChatSrc = readWeb('src/host/quickchat/QuickChatWidget.tsx');
  assert.match(quickChatSrc, /chatApi\s*\n\s*\.listModels\(layerProjectId\)/);

  const chatPageSrc = readWeb('src/pages/chat/ChatPage.tsx');
  assert.match(chatPageSrc, /useChatModels\(activeSessionProjectId\)/);
});

test('ProjectDialog renders ModelConfigEditor and delete confirmation AppDialog outside the main dialog', () => {
  const dialogSrc = readWeb('src/pages/projects/ProjectsPage.drawer.tsx');
  const mainDialogCloseIdx = dialogSrc.indexOf('</AppDialog>');
  const editorIdx = dialogSrc.indexOf('<ModelConfigEditor');
  const confirmDialogIdx = dialogSrc.indexOf('<AppDialog', mainDialogCloseIdx + 1);

  assert.ok(dialogSrc.includes('export function ProjectDialog'), 'ProjectDialog should be the exported form container');
  assert.doesNotMatch(dialogSrc, /<Drawer\b/, 'ProjectDialog should not render an Ant Design Drawer');
  assert.ok(mainDialogCloseIdx > 0, 'ProjectDialog should render AppDialog');
  assert.ok(editorIdx > mainDialogCloseIdx, 'ModelConfigEditor must render as a sibling after the main AppDialog to avoid nested forms');
  assert.ok(confirmDialogIdx > mainDialogCloseIdx, 'Delete confirm AppDialog must render as a sibling after the main AppDialog');
  assert.match(dialogSrc.slice(confirmDialogIdx), /autoFocus/);
});

test('Platform model changes notify QuickChat/ChatPage and disabled models cannot be picked in selectors', () => {
  const modelApiSrc = readWeb('src/pages/settings/panes/models/ModelConfigApi.ts');
  assert.match(modelApiSrc, /export const AI_MODELS_CHANGED_EVENT = 'wharttest:models-changed'/);
  assert.match(modelApiSrc, /export function subscribeAiModelsChanged/);

  const quickChatSrc = readWeb('src/host/quickchat/QuickChatWidget.tsx');
  assert.match(quickChatSrc, /subscribeAiModelsChanged\(/);

  const chatApiSrc = readWeb('src/pages/chat/ChatPage.api.ts');
  assert.match(chatApiSrc, /subscribeAiModelsChanged\(/);

  const panesSrc = readWeb('src/pages/projects/ProjectsPage.drawer.panes.tsx');
  assert.match(panesSrc, /m\.enabled &&\s*m\.modelType !== 'embedding'/);

  const routingSrc = readWeb('src/pages/settings/panes/models/ModelConfigRoutingPanel.tsx');
  // 选项取值是模型名，同名模型并存时是记录 ID（WHTEST-1242）；停用的模型照旧不可选（antd Select options 形态）。
  assert.match(routingSrc, /value: routingModelValue\(model, options\),/);
});
