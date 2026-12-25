"""内置插件的清单必须都能被内核 ``PluginLoader`` 解析并校验——这是全部内置能力的入口，坏了没有兜底。

2026-12-22 主干 ``a6b45f63`` 给需求管理 / UI 自动化两份清单新加的 ``descriptionEn`` 值里有裸的 ``: ``，
在 YAML 平文本标量里非法，整份清单解析失败。宿主同步内置插件时「单个条目异常绝不阻断启动」，这两个
插件只在启动日志里留下一行「预置插件 … 同步失败，已跳过」就不见了，服务照常健康。按插件分的端到端
用例要起子进程，在 Windows / 重负载下本来就常红，没人从一片红里看出这次是清单坏了。

本文件只走内核加载器（纯函数：不依赖子进程 / 端口 / 平台特性），任何环境下都应当稳定通过。
清单里任何新增的文本字段（``descriptionEn`` / ``nameEn`` / ``reasonEn`` …）值里会出现 ``: `` 时都要加引号。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from wharttest_kernel import ManifestError, PluginLoader

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFESTS = sorted((REPO_ROOT / "bundled-plugins").glob("*/wharttest.plugin.yaml"))
_CJK = re.compile(r"[\u4e00-\u9fff]")


def test_bundled_manifests_are_discovered() -> None:
    # 五个内置插件：需求管理 / 测试用例 / 接口测试 / UI 自动化 / 语音输入。目录结构变了先在这里红。
    assert len(MANIFESTS) >= 5, [path.parent.name for path in MANIFESTS]


@pytest.mark.parametrize("manifest_path", MANIFESTS, ids=[path.parent.name for path in MANIFESTS])
def test_bundled_manifest_parses_and_validates(manifest_path: Path) -> None:
    loader = PluginLoader()
    manifest = loader.load_manifest_file(manifest_path)
    loader.validate_manifest(manifest)
    assert manifest.id.startswith("com.wharttest.")


def test_bundled_manifest_english_display_fields_are_parsed_as_text() -> None:
    """声明了英文展示字段就必须被读成一段完整的英文文本：原文被 YAML 截断或误读时这里先红。"""
    for manifest_path in MANIFESTS:
        manifest = PluginLoader().load_manifest_file(manifest_path)
        if manifest.name_en:
            assert manifest.name_en == manifest.name_en.strip(), manifest.id
            assert not _CJK.search(manifest.name_en), manifest.id
        if manifest.description_en:
            assert manifest.description_en == manifest.description_en.strip(), manifest.id
            assert not _CJK.search(manifest.description_en), manifest.id
            assert len(manifest.description_en) >= 20, manifest.id


def test_unquoted_colon_in_english_display_field_is_rejected(tmp_path: Path) -> None:
    """反例：英文展示字段的值里有裸的 ``: `` 又没加引号——正是 2026-12-22 那次事故的形状。"""
    source = next(path for path in MANIFESTS if path.parent.name == "requirements")
    text = source.read_text(encoding="utf-8")
    unquoted, replaced = re.subn(
        r'^descriptionEn: "(.*)"$', r"descriptionEn: \1", text, count=1, flags=re.MULTILINE
    )
    assert replaced == 1, "正例清单的 descriptionEn 应当是加了引号的一行；写法变了就同步调整这条反例"
    broken = tmp_path / "wharttest.plugin.yaml"
    broken.write_text(unquoted, encoding="utf-8")
    with pytest.raises(ManifestError):
        PluginLoader().load_manifest_file(broken)
