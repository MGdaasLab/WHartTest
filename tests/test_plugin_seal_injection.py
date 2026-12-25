"""密封原语的宿主半边（WHTEST-827）：每插件派生密钥的稳定性与 T1 worker 环境注入。

不联网、不连库；派生用绑定固定主密钥的 :class:`SecretBox`，注入用真实 spawn 的回显 worker
（只回密钥的存在性与 SHA-256 摘要，密钥本体不过管道）。
"""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from wharttest_kernel import PLUGIN_SEAL_ENV, T1Supervisor
from wharttest_kernel.rpc import build_worker_env
from wharttest_services.project_config.plugin_seal import (
    PLUGIN_SEAL_INFO,
    derive_plugin_seal_key,
    plugin_seal_key_provider,
)
from wharttest_services.project_config.secretbox import (
    MasterKey,
    SecretBox,
    kid_of_key,
)

MASTER_A = bytes(range(32))
MASTER_B = bytes(range(32, 64))
ECHO_WORKER = Path(__file__).resolve().parent / "fixtures" / "t1_env_echo_worker.py"
ECHO_PLUGIN_ID = "com.acme.seal.echo"


def _bound_box(master: bytes) -> SecretBox:
    box = SecretBox()
    box.bind(lambda: MasterKey(master, kid_of_key(master), "file"))
    return box


def _expected(master: bytes, plugin_id: str) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=plugin_id.encode("utf-8"),
        info=PLUGIN_SEAL_INFO,
    ).derive(master)


def test_derivation_is_stable_and_plugin_isolated() -> None:
    """同插件同钥、异插件异钥、异主密钥异钥；结果与手工 HKDF 完全一致且恰为 32 字节。"""
    box = _bound_box(MASTER_A)
    first = derive_plugin_seal_key(box, "com.wharttest.api-testing")
    second = derive_plugin_seal_key(box, "com.wharttest.api-testing")
    assert first == second  # 同插件同钥（派生确定，无随机性）
    assert base64.b64decode(first or "") == _expected(MASTER_A, "com.wharttest.api-testing")
    assert len(base64.b64decode(first or "")) == 32

    other_plugin = derive_plugin_seal_key(box, "com.wharttest.other")
    assert other_plugin != first  # 跨插件隔离：salt=plugin_id 派生出不同数据密钥
    assert base64.b64decode(other_plugin or "") == _expected(MASTER_A, "com.wharttest.other")

    other_master = derive_plugin_seal_key(_bound_box(MASTER_B), "com.wharttest.api-testing")
    assert other_master != first  # 换了主密钥，派生钥跟着换
    assert base64.b64decode(other_master or "") == _expected(MASTER_B, "com.wharttest.api-testing")


def test_derivation_returns_none_when_master_unavailable() -> None:
    """主密钥不可得（未绑定 / missing）一律返回 None：不注入，插件按密封不可用失败关闭。"""
    pending = SecretBox()  # 未 bind：主密钥待定
    assert derive_plugin_seal_key(pending, "com.wharttest.api-testing") is None

    missing = SecretBox()
    missing.bind(lambda: MasterKey(b"", "", "missing"))
    assert derive_plugin_seal_key(missing, "com.wharttest.api-testing") is None

    # 抛 SecretKeyUnavailable 的来源同样按 None 处理，绝不把异常抛进 spawn 路径。
    def _broken() -> MasterKey:
        raise RuntimeError("key source exploded")

    exploded = SecretBox()
    exploded.bind(_broken)
    assert derive_plugin_seal_key(exploded, "com.wharttest.api-testing") is None

    resolver = plugin_seal_key_provider(_bound_box(MASTER_A))
    assert isinstance(resolver(ECHO_PLUGIN_ID), str)
    assert plugin_seal_key_provider(missing)(ECHO_PLUGIN_ID) is None


def test_build_worker_env_injects_seal_key_only_when_given(tmp_path: Path) -> None:
    """给了 seal_key 才有 WHARTTEST_PLUGIN_SEAL_KEY；没给时保持「零 WHARTTEST_*」的既有不变量。"""
    env = build_worker_env(tmp_path, seal_key="derived-key-b64")
    assert env[PLUGIN_SEAL_ENV] == "derived-key-b64"

    plain = build_worker_env(tmp_path)
    assert not [name for name in plain if name.startswith("WHARTTEST_")]
    assert PLUGIN_SEAL_ENV not in plain

    # 空串与 None 等价：主密钥缺失时绝不注入空值占位。
    assert PLUGIN_SEAL_ENV not in build_worker_env(tmp_path, seal_key=None)
    assert PLUGIN_SEAL_ENV not in build_worker_env(tmp_path, seal_key="")


async def test_spawned_worker_receives_the_derived_key() -> None:
    """真实 spawn：worker 环境里拿到的正是宿主按 plugin_id 派生的那把（按摘要比对）；派生不出则不注入。"""
    box = _bound_box(MASTER_A)
    derived = derive_plugin_seal_key(box, ECHO_PLUGIN_ID)
    assert derived is not None
    expected_digest = hashlib.sha256(derived.encode("ascii")).hexdigest()[:16]

    supervisor = T1Supervisor(seal_key_resolver=plugin_seal_key_provider(box))
    try:
        client = await supervisor.spawn_stdio_worker(ECHO_PLUGIN_ID, ECHO_WORKER)
        health = await client.health()
        assert health["ok"] is True
        assert health["hasSealKey"] is True
        assert health["sealKeyDigest"] == expected_digest

        # 另一个插件 id 派生出的另一把：同 supervisor 路径，worker 拿到的是它自己的那把。
        other_id = "com.acme.seal.echo2"
        other = await supervisor.spawn_stdio_worker(other_id, ECHO_WORKER)
        other_health = await other.health()
        assert other_health["hasSealKey"] is True
        assert other_health["sealKeyDigest"] != expected_digest
    finally:
        await supervisor.stop_all()

    # 派生不出（宿主侧密钥不可得）：不注入，worker 按无密封密钥启动。
    missing = SecretBox()
    missing.bind(lambda: MasterKey(b"", "", "missing"))
    none_supervisor = T1Supervisor(seal_key_resolver=plugin_seal_key_provider(missing))
    try:
        client = await none_supervisor.spawn_stdio_worker(ECHO_PLUGIN_ID, ECHO_WORKER)
        health = await client.health()
        assert health["ok"] is True and health["hasSealKey"] is False
    finally:
        await none_supervisor.stop_all()


def test_platform_runtime_wires_the_seal_resolver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """运行时装配：supervisor 的 seal_key_resolver 已接上项目配置的 SecretBox（内存模式即可派生）。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    from wharttest_server.runtime import PlatformRuntime

    rt = PlatformRuntime(plugins_dir=tmp_path / "plugins", bundled_plugins_dir=None)
    key_a = rt.plugin_seal_key_resolver("com.wharttest.api-testing")
    key_b = rt.plugin_seal_key_resolver("com.wharttest.other")
    assert isinstance(key_a, str) and len(base64.b64decode(key_a)) == 32
    assert key_a != key_b
    assert rt.supervisor._seal_key_resolver is rt.plugin_seal_key_resolver
