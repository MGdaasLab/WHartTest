/**
 * 确认框正文的文案完整性（zh / en）：密钥删除、仓库解除关联、版本控制页的四个确认与项目管理页的归档 / 恢复，
 * 每个确认动作在两种语言里都有一句非空的说明。
 *
 * 起因（用户 2026-11-30 报的缺陷）：确认框只有标题、正文空白——密钥删除与仓库解除关联只在「有清单」时给正文，没有清单时
 * 什么都不渲染；项目管理页的「恢复项目」确认框从没给过说明。这里锁词典：没有清单时用的那句（message / restoreDesc）
 * 两种语言都有、非空、英文不夹中文；带清单时的引导句照旧；删除类与版本控制页同一口径。
 * 词典都是零依赖模块（只 import 类型）。接线——没有清单时也把这句传给正文——由
 * tests/test_project_layer_current_project_sync.py 的源码约定锁；弹窗里的实际渲染在仓外浏览器实测里看。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import { PROJECTS_COPY } from '../src/pages/projects/ProjectsPage.i18n.ts';
import { reposCopy } from '../src/pages/project/repos/ReposPage.copy.ts';
import { secretsCopy } from '../src/pages/project/secrets/SecretsPage.copy.ts';
import { versionsCopy } from '../src/pages/project/versions/VersionsPage.copy.ts';

const LANGUAGES = ['zh', 'en'] as const;
const CJK = /[一-鿿]/;

/** 非空文案；顺带锁住语言——英文词条不夹中文，中文词条得有中文。 */
function copyText(text: string, what: string, language: (typeof LANGUAGES)[number]): string {
  assert.equal(typeof text, 'string', `${what} 不是字符串`);
  assert.ok(text.trim().length > 0, `${what} 为空`);
  assert.equal(CJK.test(text), language === 'zh', `${what} 的语言不对：${language}`);
  return text;
}

test('deleting a secret has a one-line body when no repository references it', () => {
  for (const language of LANGUAGES) {
    const { remove } = secretsCopy(language);
    const message = copyText(remove.message, `${language} secrets.remove.message`, language);
    copyText(remove.referenced, `${language} secrets.remove.referenced`, language);
    copyText(remove.confirm, `${language} secrets.remove.confirm`, language);
    assert.notEqual(message, remove.referenced, `${language} 没有清单时的说明不该是被引用时的引导句`);
    assert.ok(remove.title('db').includes('db'));
  }
});

test('unlinking a repository has a one-line body when no active version is anchored on it', () => {
  for (const language of LANGUAGES) {
    const { unlink } = reposCopy(language);
    const message = copyText(unlink.message, `${language} repos.unlink.message`, language);
    copyText(unlink.confirm, `${language} repos.unlink.confirm`, language);
    assert.ok(unlink.title('api').includes('api'));
    for (const count of [1, 2]) {
      const lead = copyText(unlink.affected(count), `${language} repos.unlink.affected(${count})`, language);
      assert.ok(lead.includes(String(count)), `${language} affected(${count}) 没带上个数`);
      assert.notEqual(lead, message);
    }
  }
});

test('the version confirmations each carry a message', () => {
  const actions = ['unlock', 'release', 'archive', 'delete'] as const;
  for (const language of LANGUAGES) {
    const { confirm } = versionsCopy(language);
    for (const action of actions) {
      const spec = confirm[action];
      copyText(spec.message, `${language} versions.confirm.${action}.message`, language);
      copyText(spec.confirmLabel, `${language} versions.confirm.${action}.confirmLabel`, language);
      assert.ok(spec.title('v1.0.0').includes('v1.0.0'));
    }
  }
});

test('archiving and restoring a project each describe the consequence', () => {
  for (const language of LANGUAGES) {
    const { confirm } = PROJECTS_COPY[language];
    const archive = copyText(confirm.archiveDesc, `${language} projects.confirm.archiveDesc`, language);
    const restore = copyText(confirm.restoreDesc, `${language} projects.confirm.restoreDesc`, language);
    assert.notEqual(archive, restore, `${language} 归档与恢复的说明不该是同一句`);
    copyText(confirm.restoreLabel, `${language} projects.confirm.restoreLabel`, language);
    assert.ok(confirm.restoreTitle('demo').includes('demo'));
  }
});

test('the delete confirmations share one wording with the versions page', () => {
  for (const language of LANGUAGES) {
    assert.equal(secretsCopy(language).remove.message, versionsCopy(language).confirm.delete.message, language);
  }
});
