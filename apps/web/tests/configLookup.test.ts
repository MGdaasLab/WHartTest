/**
 * 项目配置三个模块页共用的错误文案表与查表（pages/project/shared/configLookup.ts，零运行时依赖）：查表只认表里的自有键。
 *
 * 码来自服务端响应。`constructor` / `__proto__` / `toString` / `hasOwnProperty` 这类键用中括号查普通对象会取到原型上的成员——
 * 函数或对象，不是文案——当成文案返回时页面渲染会抛错。服务端现在不返回这类码；这里锁的是查表本身。
 * 挑哪条文案（configErrorMessage：已知码优先本地文案 → 未知码回退服务端 message → 按 HTTP 状态兜底）在 configErrors.ts，
 * 它运行时 import lib/api，node 里加载不了；那一段的回退顺序由仓外冒烟覆盖。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import { configErrorCopy, localMessage, ownValue } from '../src/pages/project/shared/configLookup.ts';

const PROTOTYPE_KEYS = ['constructor', '__proto__', 'toString', 'hasOwnProperty'];
const LANGUAGES = ['zh', 'en'] as const;

test('the copy tables hand back nothing for keys that exist only on the prototype', () => {
  for (const language of LANGUAGES) {
    const copy = configErrorCopy(language);
    for (const key of PROTOTYPE_KEYS) {
      // 五张表逐一：值是文案或出文案的函数，原型成员不是。
      for (const table of [copy.byCode, copy.byField, copy.remote, copy.urlReason]) {
        assert.equal(ownValue(table, key), undefined, `${language} ${key}`);
      }
      assert.equal(ownValue(copy.special, key), undefined, `${language} special ${key}`);
      // 三张按码的表合成的一次查表（byCode → byField → remote）同样什么都取不到。
      assert.equal(localMessage(copy, key), undefined, `${language} ${key}`);
    }
  }
});

test('ownValue returns the own value of a key and nothing for a key outside the table', () => {
  const table = { known: 'value' };
  assert.equal(ownValue(table, 'known'), 'value');
  assert.equal(ownValue(table, 'missing'), undefined);
  assert.equal(ownValue(table, 'constructor'), undefined);
});

test('known codes resolve as before: by code, then by invalid_<field>, then by remote code; unknown codes resolve to nothing', () => {
  for (const language of LANGUAGES) {
    const copy = configErrorCopy(language);
    assert.equal(localMessage(copy, 'repo_not_found'), copy.byCode.repo_not_found);
    assert.equal(localMessage(copy, 'invalid_url'), copy.byField.invalid_url);
    assert.equal(localMessage(copy, 'remote_unreachable'), copy.remote.remote_unreachable);
    assert.equal(localMessage(copy, 'something_else'), undefined);
    assert.equal(localMessage(copy, 'invalid_something_else'), undefined);
  }
});

test('codes with data: a known code gives its message function and a prototype key gives nothing; an unknown url reason falls back to the reason text', () => {
  for (const language of LANGUAGES) {
    const copy = configErrorCopy(language);
    const withData = ownValue(copy.special, 'repo_url_invalid');
    assert.ok(withData, `${language}：已知码照常取到出文案的函数`);
    const tooLong = language === 'zh' ? '仓库地址不合法（超过 2048 个字符）' : 'Invalid repository URL (exceeds 2048 characters)';
    assert.equal(withData({ reason: 'too_long' }), tooLong);
    // 原因是原型上的键：表里没有这个原因，回退成原因原文（修之前取到的是原型成员，被当成文案拼进括号）。
    for (const key of PROTOTYPE_KEYS) {
      const raw = language === 'zh' ? `仓库地址不合法（${key}）` : `Invalid repository URL (${key})`;
      assert.equal(copy.special.repo_url_invalid({ reason: key }), raw, `${language} ${key}`);
    }
  }
});

test('version_stale (the edit would overwrite someone else\'s save) and invalid_rev have copy in both languages, distinct from the state-conflict copy', () => {
  // 第四轮守护（WHTEST-553）：编辑保存撞 409 version_stale 时弹窗按这个码出「已被别人修改」的原因并给「载入最新内容」——
  // 中英文案都要有，且与 version_state_conflict（状态不允许）的文案分开，否则弹窗分不清该给哪个动作。
  const expected = {
    zh: { version_stale: '这个版本已被别人修改，请载入最新内容后再保存', invalid_rev: '修订号必须是不小于 0 的整数' },
    en: { version_stale: 'This version was changed by someone else. Load the latest content before saving', invalid_rev: 'The revision must be an integer of at least 0' },
  };
  for (const language of LANGUAGES) {
    const copy = configErrorCopy(language);
    assert.equal(localMessage(copy, 'version_stale'), expected[language].version_stale, language);
    assert.equal(localMessage(copy, 'invalid_rev'), expected[language].invalid_rev, language);
    assert.notEqual(copy.byCode.version_stale, copy.byCode.version_state_conflict, language);
  }
});


test('the key-value secret codes invalid_kind and invalid_items resolve by field in both languages', () => {
  // 两类密文共用 /secrets：kind 不合法与条目不合法是两个新码，服务端只给 data.field，前端按 invalid_<field> 查本地文案。
  for (const language of LANGUAGES) {
    const copy = configErrorCopy(language);
    assert.equal(localMessage(copy, 'invalid_kind'), copy.byField.invalid_kind, language);
    assert.equal(localMessage(copy, 'invalid_items'), copy.byField.invalid_items, language);
    assert.ok(copy.byField.invalid_kind && copy.byField.invalid_items, `${language}：两个码都要有文案`);
    assert.notEqual(copy.byField.invalid_kind, copy.byField.invalid_items, language);
  }
});

test('invalid_base (compare details: the starting version is the target itself) has copy in both languages', () => {
  // 对比详情（GET …/changeset?base=）：起始版本与目标版本相同时服务端给 400 invalid_base。对比弹窗不发这种请求，
  // 这里只锁「这个码在两种语言里都有本地文案」，免得英文界面回落到中文的服务端文案。
  const expected = {
    zh: '起始版本与目标版本不能相同',
    en: 'The starting version and the target version must be different',
  };
  for (const language of LANGUAGES) {
    assert.equal(localMessage(configErrorCopy(language), 'invalid_base'), expected[language], language);
  }
});

test('invalid_commit_page (the commit list paging parameters are out of range) has copy in both languages', () => {
  // POST …/repos/commits：offset 0–950、limit 1–100、offset + limit ≤ 1000，不是整数（bool 不算）或越界时
  // 服务端给 400 invalid_commit_page（data.field = "offset"）。两种语言都要有本地文案，按 invalid_<field> 查表。
  const expected = {
    zh: '提交列表的分页参数不合法',
    en: 'Invalid paging parameters for the commit list',
  };
  for (const language of LANGUAGES) {
    assert.equal(localMessage(configErrorCopy(language), 'invalid_commit_page'), expected[language], language);
    assert.equal(configErrorCopy(language).byField.invalid_commit_page, expected[language], language);
  }
});

test('invalid_insecure_skip_verify (the TLS skip flag is not a boolean) has copy in both languages', () => {
  // 环境新建 / 编辑的 insecureSkipVerify 只收布尔（2026-12-17 起接口测试的 TLS 跳过随环境统一管理），
  // 非布尔时服务端给 400 invalid_insecure_skip_verify（data.field = "insecureSkipVerify"）。
  const expected = {
    zh: '跳过 TLS 证书校验只能是布尔值',
    en: 'Skip TLS certificate verification must be a boolean',
  };
  for (const language of LANGUAGES) {
    assert.equal(localMessage(configErrorCopy(language), 'invalid_insecure_skip_verify'), expected[language], language);
    assert.equal(configErrorCopy(language).byField.invalid_insecure_skip_verify, expected[language], language);
  }
});

test('invalid_anchor_sha (the pinned anchor commit is not 40 lowercase hex) has copy in both languages, distinct from invalid_anchors', () => {
  // 锚点显式指定的提交格式不对（版本新建 / 编辑的「锚点」下拉/API）：独立错误码 invalid_anchor_sha，
  // 与「同一仓库只能出现一次」的 invalid_anchors 分开——两种语言都要有本地文案（按 invalid_<field> 查表）。
  const expected = {
    zh: '锚点的提交必须是 40 位小写十六进制',
    en: 'The anchor commit must be 40 lowercase hex characters',
  };
  for (const language of LANGUAGES) {
    assert.equal(localMessage(configErrorCopy(language), 'invalid_anchor_sha'), expected[language], language);
    assert.equal(configErrorCopy(language).byField.invalid_anchor_sha, expected[language], language);
    assert.notEqual(configErrorCopy(language).byField.invalid_anchor_sha, configErrorCopy(language).byField.invalid_anchors, language);
  }
});

test('remote_commit_missing (the pinned anchor commit is not on the remote) has copy in both languages', () => {
  // 锚点显式指定提交（版本新建 / 编辑的「锚点」下拉）：远端拒绝这次 want 或取到了通告里却没有它时，
  // 服务端给行内 remote_commit_missing（计入 data.unresolved）。按远端码查表，两种语言都要有本地文案。
  const expected = {
    zh: '远端没有这个提交',
    en: 'The remote has no such commit',
  };
  for (const language of LANGUAGES) {
    assert.equal(localMessage(configErrorCopy(language), 'remote_commit_missing'), expected[language], language);
    assert.equal(configErrorCopy(language).remote.remote_commit_missing, expected[language], language);
  }
});

test('changes_range_reversed (the ref was rolled back, so this version sits inside the previous version’s history) has copy in both languages', () => {
  // 守护 WHTEST-627：变更集里某一对是反向范围（当前版本锚在上一版所指提交的祖先上）。远端没有出错，服务端给的是
  // changes_range_reversed 而不是 remote_protocol_error；两种语言都要有本地文案，且与「远端协议」那条分开。
  const expected = {
    zh: '目标提交在基准提交的历史里（分支被回退过），暂不支持反向比较',
    en: "The target commit is in the baseline commit's history (the branch was rolled back); reverse comparison isn't supported yet",
  };
  for (const language of LANGUAGES) {
    const copy = configErrorCopy(language);
    assert.equal(localMessage(copy, 'changes_range_reversed'), expected[language], language);
    assert.notEqual(localMessage(copy, 'changes_range_reversed'), copy.remote.remote_protocol_error, language);
  }
});

test('member_user_not_found and member_user_disabled (member rows the platform can no longer resolve) have copy in both languages', () => {
  // WHTEST-726 收紧成员校验后：存量项目里「只有姓名」的成员行在再次保存成员时撞这两个码
  // （identity/projects._resolve_member_identity）。两种语言都要有本地文案，免得英文界面回落到
  // 中文的服务端文案（disabled 的服务端文案还会把用户 id 拼进提示里）。
  const expected = {
    zh: {
      member_user_not_found: '有成员不是平台的在用用户，请将其移除后重新从候选列表中添加',
      member_user_disabled: '有成员已被停用，无法保留在项目中',
    },
    en: {
      member_user_not_found: 'A member is not an active platform user. Remove them and add them again from the list.',
      member_user_disabled: 'A member has been disabled and can no longer stay in this project.',
    },
  };
  for (const language of LANGUAGES) {
    const copy = configErrorCopy(language);
    assert.equal(localMessage(copy, 'member_user_not_found'), expected[language].member_user_not_found, language);
    assert.equal(localMessage(copy, 'member_user_disabled'), expected[language].member_user_disabled, language);
    assert.notEqual(copy.byCode.member_user_not_found, copy.byCode.member_user_disabled, language);
  }
});
