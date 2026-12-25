"""密钥值加密（``project_config/secretbox.py``）：AES-256-GCM、密文格式、AAD 绑定与主密钥来源。

不联网、不连库。走密钥文件的用例一律把 ``data_dir`` 指到 ``tmp_path``，绝不写进仓库的 ``data/``。
"""

from __future__ import annotations

import base64
import errno
import inspect
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag
from wharttest_services.project_config import secretbox
from wharttest_services.project_config.secretbox import (
    KEY_FILE_NAME,
    MasterKey,
    SecretBox,
    SecretKeyUnavailable,
    SecretUndecryptable,
    key_file_path,
    kid_of_key,
    resolve_master_key,
    secret_aad,
)

pytestmark = pytest.mark.heavy

KEY_A = bytes(range(32))
KEY_B = bytes(range(32, 64))
KEY_A_B64 = base64.b64encode(KEY_A).decode("ascii")
AAD = secret_aad("t-1", "p-1", "sec-1")
_BLOB_SHAPE = re.compile(r"^v1:[0-9a-f]{8}:[A-Za-z0-9_-]+:[A-Za-z0-9_-]+$")


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _file_key(key: bytes, source: str = "file") -> MasterKey:
    return MasterKey(key, kid_of_key(key), source)


def _box_with_key(key: bytes) -> SecretBox:
    box = SecretBox()
    box.bind(lambda: _file_key(key))
    return box


def _file_box(
    tmp_path: Path, table_empty: Callable[[], bool], env_value: str | None = None
) -> SecretBox:
    box = SecretBox()
    box.bind(
        lambda: resolve_master_key(
            data_dir=str(tmp_path), memory_only=False, table_empty=table_empty, env_value=env_value
        )
    )
    return box


def _keys_dir(tmp_path: Path) -> Path:
    return tmp_path / "keys"


def _write_key_file(tmp_path: Path, raw: bytes) -> Path:
    path = _keys_dir(tmp_path) / KEY_FILE_NAME
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)
    return path


class _Counter:
    """``table_empty`` 回调：固定答案，并统计被调用了几次。"""

    def __init__(self, empty: bool) -> None:
        self.empty = empty
        self.calls = 0

    def __call__(self) -> bool:
        self.calls += 1
        return self.empty


def _run_threads(worker: Callable[[], None], count: int) -> None:
    """并发跑 ``count`` 个线程：先在栅栏处对齐，再同时进入 ``worker``；线程里的异常在主线程重抛。"""
    start = threading.Barrier(count)
    errors: list[BaseException] = []

    def _wrapped() -> None:
        try:
            start.wait(timeout=15)
            worker()
        except BaseException as exc:  # noqa: BLE001 - 汇总后在主线程抛出
            errors.append(exc)

    threads = [threading.Thread(target=_wrapped) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
        assert not thread.is_alive(), "工作线程卡住（锁内不应有长时间等待）"
    if errors:
        raise errors[0]


def _run_together(workers: list[Callable[[], None]]) -> None:
    """每个 worker 一个线程，先在栅栏处对齐再同时进入；线程里的异常在主线程重抛。"""
    start = threading.Barrier(len(workers))
    errors: list[BaseException] = []

    def _wrapped(worker: Callable[[], None]) -> None:
        try:
            start.wait(timeout=15)
            worker()
        except BaseException as exc:  # noqa: BLE001 - 汇总后在主线程抛出
            errors.append(exc)

    threads = [threading.Thread(target=_wrapped, args=(worker,)) for worker in workers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not thread.is_alive(), "工作线程卡住（锁内不应有长时间等待）"
    if errors:
        raise errors[0]


def _memory_box() -> SecretBox:
    """绑定到显式内存模式的来源（不查表、不落盘）。"""
    box = SecretBox()
    box.bind(lambda: resolve_master_key(data_dir=".", memory_only=True, table_empty=lambda: True, env_value=None))
    return box


# ----------------------------------------------------------------------
# 加解密
# ----------------------------------------------------------------------


def test_encrypt_decrypt_roundtrip_and_random_nonce() -> None:
    box = _box_with_key(KEY_A)
    blob_a = box.encrypt("dummy-token-0123456789abcdef", aad=AAD)
    blob_b = box.encrypt("dummy-token-0123456789abcdef", aad=AAD)
    assert blob_a != blob_b, "同明文两次密文必须不同（随机 nonce）"
    assert box.decrypt(blob_a, aad=AAD) == "dummy-token-0123456789abcdef"
    assert box.decrypt(blob_b, aad=AAD) == "dummy-token-0123456789abcdef"
    assert "glpat" not in blob_a


def test_encrypt_decrypt_handles_unicode_empty_and_max_length() -> None:
    box = _box_with_key(KEY_A)
    for plaintext in ("", "  前后带空白  ", "令牌🔒with'quote\"and\\backslash", "x" * 8192):
        assert box.decrypt(box.encrypt(plaintext, aad=AAD), aad=AAD) == plaintext


def test_ciphertext_is_bound_to_its_row_by_aad() -> None:
    box = _box_with_key(KEY_A)
    blob = box.encrypt("token-value", aad=secret_aad("t-1", "p-1", "sec-1"))
    for other in (
        secret_aad("t-2", "p-1", "sec-1"),  # 换租户
        secret_aad("t-1", "p-2", "sec-1"),  # 换项目
        secret_aad("t-1", "p-1", "sec-2"),  # 换行
        "",
    ):
        with pytest.raises(SecretUndecryptable):
            box.decrypt(blob, aad=other)
    assert box.decrypt(blob, aad=AAD) == "token-value"


def test_secret_aad_is_a_stable_prefix_joined_string() -> None:
    assert secret_aad("t-1", "p-1", "sec-1") == "project-secret:t-1:p-1:sec-1"


def test_blob_is_pg_safe_text_and_survives_row_to_json() -> None:
    box = _box_with_key(KEY_A)
    blob = box.encrypt("007", aad=AAD)
    assert blob.startswith("v1:")
    assert _BLOB_SHAPE.match(blob), blob
    assert blob.split(":")[1] == box.kid
    assert "=" not in blob, "base64url 不带填充"
    assert "\\x" not in blob
    assert not blob.isdigit() and not blob[3:].isdigit()
    # pg_driver 逐列读取的两个改写规则（纯数字 → int、\x 开头 → bytes）都不会被触发；
    # row_to_json 的 payload 是 JSON 文本，解出来原样无损（前导零、反斜杠、引号）。
    row = {
        "id": "sec-1",
        "name": "007",
        "username": "000123",
        "description": "a\\b 'c' \"d\" 换行\n",
        "secret_enc": blob,
    }
    payload = json.dumps(row)  # row_to_json 在 wire 上的形态
    assert not payload.startswith("\\x") and not payload.isdigit()
    assert json.loads(payload) == row


def test_kid_of_reads_only_the_prefix() -> None:
    box = _box_with_key(KEY_A)
    assert box.kid_of(box.encrypt("x", aad=AAD)) == box.kid == kid_of_key(KEY_A)
    for malformed in (
        "",
        "garbage",
        "v1:abcd1234",
        "v2:abcd1234:AAAA:BBBB",
        "v1:ABCD1234:AAAA:BBBB",  # kid 必须是小写十六进制
        None,
    ):
        assert box.kid_of(malformed) is None


def test_ciphertext_of_another_key_is_reported_by_kid_without_decrypting() -> None:
    old = _box_with_key(KEY_A).encrypt("token", aad=AAD)
    new = _box_with_key(KEY_B)
    assert new.kid_of(old) == kid_of_key(KEY_A) != new.kid
    with pytest.raises(SecretUndecryptable):
        new.decrypt(old, aad=AAD)


def test_tampered_or_malformed_ciphertext_is_undecryptable() -> None:
    box = _box_with_key(KEY_A)
    prefix, kid, nonce, sealed = box.encrypt("token-value", aad=AAD).split(":")
    for malformed in ("", "v1:x", f"{kid}::", f"{kid}:{nonce}:", f"{kid}:!!!:{sealed}"):
        with pytest.raises(SecretUndecryptable):
            box.decrypt(malformed, aad=AAD)
    # 带着 v1: 前缀但形状不对（nonce 不是 12 字节 / 密文为空 / kid 不是小写十六进制）：停在格式校验，不进 AES-GCM
    for malformed in (f"v1:{kid}:AAAA:{sealed}", f"{prefix}:{kid}:{nonce}:", f"v1:ABCD1234:{nonce}:{sealed}"):
        with pytest.raises(SecretUndecryptable) as excinfo:
            box.decrypt(malformed, aad=AAD)
        assert str(excinfo.value) == "密文格式不符" and excinfo.value.__cause__ is None
    # 篡改密文的一字节：格式仍然合法，必须走到 AES-GCM 的标签校验才被拒（不能只是缺 v1: 前缀的格式错）
    flipped = sealed[:-2] + ("A" if sealed[-2] != "A" else "B") + sealed[-1]
    with pytest.raises(SecretUndecryptable) as excinfo:
        box.decrypt(f"{prefix}:{kid}:{nonce}:{flipped}", aad=AAD)
    assert str(excinfo.value) == "密文被改写或不属于这一行"
    assert isinstance(excinfo.value.__cause__, InvalidTag)


# ----------------------------------------------------------------------
# 主密钥来源
# ----------------------------------------------------------------------


def test_env_key_has_priority_over_key_file(tmp_path: Path) -> None:
    path = _write_key_file(tmp_path, KEY_B)
    master = resolve_master_key(
        data_dir=str(tmp_path), memory_only=False, table_empty=lambda: True, env_value=KEY_A_B64
    )
    assert master == _file_key(KEY_A, "env")
    # 环境变量非法时也轮不到密钥文件：状态是 invalid，原文件原样保留。
    bad = resolve_master_key(
        data_dir=str(tmp_path), memory_only=False, table_empty=lambda: True, env_value="not base64!!"
    )
    assert bad == MasterKey(b"", "", "invalid")
    assert path.read_bytes() == KEY_B


@pytest.mark.parametrize(
    "value",
    [
        "not base64!!",
        _b64(bytes(31)),
        _b64(bytes(33)),
        base64.urlsafe_b64encode(b"\xfb" * 32).decode("ascii").rstrip("="),  # URL 字母表
        f"{KEY_A_B64} {KEY_A_B64}",
    ],
)
def test_invalid_env_key_is_invalid(value: str, tmp_path: Path) -> None:
    counter = _Counter(empty=True)
    master = resolve_master_key(
        data_dir=str(tmp_path), memory_only=False, table_empty=counter, env_value=value
    )
    assert master == MasterKey(b"", "", "invalid")
    assert counter.calls == 0 and not _keys_dir(tmp_path).exists()


def test_env_key_accepts_optional_padding_and_surrounding_space(tmp_path: Path) -> None:
    master = resolve_master_key(
        data_dir=str(tmp_path),
        memory_only=False,
        table_empty=lambda: True,
        env_value=f"  {KEY_A_B64.rstrip('=')}  ",
    )
    assert master == _file_key(KEY_A, "env")


@pytest.mark.parametrize("value", ["", "   "])
def test_blank_env_key_counts_as_unset(value: str, tmp_path: Path) -> None:
    """compose 的 ``${WHARTTEST_SECRET_KEY:-}`` 会给出空串：空串等于未设置，不能落成 invalid。"""
    _write_key_file(tmp_path, KEY_B)
    master = resolve_master_key(
        data_dir=str(tmp_path), memory_only=False, table_empty=lambda: True, env_value=value
    )
    assert master == _file_key(KEY_B, "file")


def test_existing_32_byte_key_file_is_used(tmp_path: Path) -> None:
    _write_key_file(tmp_path, KEY_B)
    master = resolve_master_key(
        data_dir=str(tmp_path), memory_only=False, table_empty=lambda: True, env_value=None
    )
    assert master == _file_key(KEY_B, "file")
    assert key_file_path(str(tmp_path)) == str(tmp_path / "keys" / KEY_FILE_NAME)


def test_wrong_length_key_file_is_invalid_and_never_overwritten(tmp_path: Path) -> None:
    path = _write_key_file(tmp_path, b"too-short")
    master = resolve_master_key(
        data_dir=str(tmp_path), memory_only=False, table_empty=lambda: True, env_value=None
    )
    assert master == MasterKey(b"", "", "invalid")
    assert path.read_bytes() == b"too-short"
    assert [item.name for item in _keys_dir(tmp_path).iterdir()] == [KEY_FILE_NAME]


def test_missing_key_file_with_empty_table_is_generated_exactly_once(tmp_path: Path) -> None:
    counter = _Counter(empty=True)
    first = resolve_master_key(
        data_dir=str(tmp_path), memory_only=False, table_empty=counter, env_value=None
    )
    second = resolve_master_key(
        data_dir=str(tmp_path), memory_only=False, table_empty=counter, env_value=None
    )
    assert first.source == second.source == "file"
    assert len(first.key) == 32 and first.kid == second.kid == kid_of_key(first.key)
    assert (_keys_dir(tmp_path) / KEY_FILE_NAME).read_bytes() == first.key
    assert counter.calls == 1, "第二次直接读已有文件，不再查表"
    assert [item.name for item in _keys_dir(tmp_path).iterdir()] == [KEY_FILE_NAME], "不留临时文件"


def test_missing_key_file_with_rows_in_table_is_missing_and_generates_nothing(
    tmp_path: Path,
) -> None:
    counter = _Counter(empty=False)
    master = resolve_master_key(
        data_dir=str(tmp_path), memory_only=False, table_empty=counter, env_value=None
    )
    assert master == MasterKey(b"", "", "missing")
    assert not _keys_dir(tmp_path).exists(), "有密文却没有密钥时绝不生成新密钥"
    assert counter.calls == 1


def test_memory_only_generates_one_key_per_process_and_touches_no_disk(tmp_path: Path) -> None:
    def _boom() -> bool:
        raise AssertionError("内存模式不应查表")

    def _resolve() -> MasterKey:
        return resolve_master_key(data_dir=str(tmp_path), memory_only=True, table_empty=_boom, env_value=None)

    first, second = _resolve(), _resolve()
    assert first.source == second.source == "memory"
    assert len(first.key) == 32 and first.kid == kid_of_key(first.key)
    assert first == second, "显式内存模式每个进程一把随机密钥：只生成一次，所有实例共享"
    assert list(tmp_path.iterdir()) == []


def test_concurrent_first_encrypt_generates_a_single_key_file(tmp_path: Path) -> None:
    box = _file_box(tmp_path, _Counter(empty=True))
    blobs: list[str] = []
    _run_threads(lambda: blobs.append(box.encrypt("token", aad=AAD)), count=2)
    assert len(blobs) == 2
    assert [item.name for item in _keys_dir(tmp_path).iterdir()] == [KEY_FILE_NAME]
    assert len((_keys_dir(tmp_path) / KEY_FILE_NAME).read_bytes()) == 32
    for blob in blobs:
        assert box.kid_of(blob) == box.kid
        assert box.decrypt(blob, aad=AAD) == "token"


def _widen_the_publish_window(monkeypatch: pytest.MonkeyPatch, seconds: float = 0.3) -> None:
    """把「已确认文件不存在 → 发布」的窗口撑开：并发各方都挤在这个窗口里，竞争才是确定性的。"""
    original = secretbox._write_key_file

    def _slow(path: str, key: bytes) -> tuple[bytes, bool]:
        time.sleep(seconds)
        return original(path, key)

    monkeypatch.setattr(secretbox, "_write_key_file", _slow)


def test_concurrent_first_determination_across_instances_yields_a_single_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """合并守护第 1 条：多个 SecretBox 同时首次确定同一数据目录的主密钥——只落盘一个密钥文件，
    所有实例是同一把（落盘的那把），互相可解，只查一次表。"""
    _widen_the_publish_window(monkeypatch)
    counter = _Counter(empty=True)
    boxes = [_file_box(tmp_path, counter) for _ in range(8)]
    blobs: list[tuple[SecretBox, str]] = []
    guard = threading.Lock()

    def _encrypt(box: SecretBox) -> None:
        blob = box.encrypt("token", aad=AAD)
        with guard:
            blobs.append((box, blob))

    _run_together([lambda box=box: _encrypt(box) for box in boxes])
    kids = {box.kid for box in boxes}
    assert len(kids) == 1 and len(blobs) == 8
    assert [item.name for item in _keys_dir(tmp_path).iterdir()] == [KEY_FILE_NAME], "不留临时文件"
    stored = (_keys_dir(tmp_path) / KEY_FILE_NAME).read_bytes()
    assert len(stored) == 32 and kid_of_key(stored) in kids, "落盘的就是大家共用的那把"
    assert counter.calls == 1
    for _, blob in blobs:
        for other in boxes:
            assert other.decrypt(blob, aad=AAD) == "token"


_RACE_SCRIPT = """
import sys, time
start_at, data_dir = float(sys.argv[1]), sys.argv[2]
from wharttest_services.project_config import secretbox
original = secretbox._write_key_file
def slow(path, key):
    time.sleep(0.6)
    return original(path, key)
secretbox._write_key_file = slow
time.sleep(max(0.0, start_at - time.time()))
master = secretbox.resolve_master_key(
    data_dir=data_dir, memory_only=False, table_empty=lambda: True, env_value=None
)
print("KID", master.kid, master.source, flush=True)
"""


def test_concurrent_processes_publish_a_single_key_file(tmp_path: Path) -> None:
    """跨进程的独占创建：几个进程同时首次确定同一数据目录的主密钥，先发布的那把落盘，其余读到它
    （进程内的锁管不到这里，靠的是发布本身「目标已存在就失败」）。"""
    env = {**os.environ, "WHARTTEST_MEMORY_ONLY": "1", "PYTHONIOENCODING": "utf-8"}
    start_at = time.time() + 3.0
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", _RACE_SCRIPT, str(start_at), str(tmp_path)],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        for _ in range(4)
    ]
    outputs = [process.communicate(timeout=90) for process in processes]
    for process, (stdout, stderr) in zip(processes, outputs, strict=True):
        assert process.returncode == 0, stderr
        assert stdout.split()[:1] == ["KID"], stdout
    kids = {stdout.split()[1] for stdout, _ in outputs}
    assert len(kids) == 1, [stdout.split() for stdout, _ in outputs]
    assert {stdout.split()[2] for stdout, _ in outputs} == {"file"}
    stored = (_keys_dir(tmp_path) / KEY_FILE_NAME).read_bytes()
    assert len(stored) == 32 and kid_of_key(stored) in kids
    assert [item.name for item in _keys_dir(tmp_path).iterdir()] == [KEY_FILE_NAME]


def test_key_file_creation_never_overwrites_an_existing_file(tmp_path: Path) -> None:
    """独占创建：文件已存在就放弃自己这把、返回现有的那一把；现有文件原样保留，不留临时文件。"""
    path = _write_key_file(tmp_path, KEY_B)
    adopted, created = secretbox._write_key_file(str(path), KEY_A)
    assert (adopted, created) == (KEY_B, False)
    assert path.read_bytes() == KEY_B
    assert [item.name for item in _keys_dir(tmp_path).iterdir()] == [KEY_FILE_NAME]


def test_key_file_creation_reports_the_generated_key(tmp_path: Path) -> None:
    path = key_file_path(str(tmp_path))
    stored, created = secretbox._write_key_file(path, KEY_A)
    assert (stored, created) == (KEY_A, True)
    assert Path(path).read_bytes() == KEY_A
    assert [item.name for item in _keys_dir(tmp_path).iterdir()] == [KEY_FILE_NAME]


@pytest.mark.parametrize(
    "failure",
    [
        None,  # link 成功：临时文件以硬链接发布，随后删掉临时名
        OSError(errno.EEXIST, os.strerror(errno.EEXIST)),  # 目标已被别的进程发布 → 采用它
        OSError(errno.EOPNOTSUPP, os.strerror(errno.EOPNOTSUPP)),  # 文件系统不支持硬链接 → 退回 rename
    ],
)
def test_publish_by_link_handles_existing_target_and_unsupported_filesystems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: OSError | None
) -> None:
    """POSIX 分支的发布：目标已存在即采用现有文件（绝不覆盖）；硬链接不可用时退回 rename，同样不覆盖。"""
    monkeypatch.setattr(secretbox, "_PUBLISH_MODE", "link")
    existing = None
    if isinstance(failure, OSError) and failure.errno == errno.EEXIST:
        existing = _write_key_file(tmp_path, KEY_B)
    else:
        _keys_dir(tmp_path).mkdir()
    real_link, real_rename = os.link, os.rename

    def _link(src: str, dst: str) -> None:
        if failure is not None:
            raise failure
        real_link(src, dst)

    def _rename(src: str, dst: str) -> None:
        if os.path.exists(dst):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst)
        real_rename(src, dst)

    monkeypatch.setattr(secretbox.os, "link", _link)
    monkeypatch.setattr(secretbox.os, "rename", _rename)  # POSIX 的 rename 会覆盖：模拟成不覆盖
    stored, created = secretbox._write_key_file(key_file_path(str(tmp_path)), KEY_A)
    assert stored == (KEY_B if existing is not None else KEY_A)
    assert created is (existing is None)
    assert (existing or _keys_dir(tmp_path) / KEY_FILE_NAME).read_bytes() == stored
    assert [item.name for item in _keys_dir(tmp_path).iterdir()] == [KEY_FILE_NAME]


def test_publish_failure_without_an_existing_target_cleans_up_and_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """发布失败且最终文件并不存在（不是输给别的进程）：上抛、不留临时文件、不造出密钥文件。"""
    _keys_dir(tmp_path).mkdir()

    def _refused(src: str, dst: str) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(secretbox, "_PUBLISH_MODE", "rename")
    monkeypatch.setattr(secretbox.os, "rename", _refused)
    with pytest.raises(PermissionError):
        secretbox._write_key_file(key_file_path(str(tmp_path)), KEY_A)
    assert list(_keys_dir(tmp_path).iterdir()) == []


def test_unusable_results_are_not_registered_process_wide(tmp_path: Path) -> None:
    """missing / invalid 不是确定下来的密钥：不进登记表，条件变了就重新判定（实例内照旧缓存自己的结论）。"""
    missing = _file_box(tmp_path, _Counter(empty=False))
    with pytest.raises(SecretKeyUnavailable):
        missing.encrypt("token", aad=AAD)
    assert missing.source() == "missing"
    recovered = _file_box(tmp_path, _Counter(empty=True))
    assert recovered.source() == "pending" and recovered.kid, "表空了，另一个实例就能生成"
    assert recovered.source() == "file"
    bad_env = _file_box(tmp_path, _Counter(empty=True), env_value="not base64!!")
    with pytest.raises(SecretKeyUnavailable):
        bad_env.encrypt("token", aad=AAD)
    assert bad_env.source() == "invalid"
    assert recovered.kid == kid_of_key((_keys_dir(tmp_path) / KEY_FILE_NAME).read_bytes())


def test_determined_key_is_shared_by_later_instances(tmp_path: Path) -> None:
    """同一数据目录只确定一次：后来的实例直接拿到已登记的那把，不再查表、不再读文件。"""
    counter = _Counter(empty=True)
    first = _file_box(tmp_path, counter)
    blob = first.encrypt("token", aad=AAD)
    counter.empty = False  # 若重新确定，结论会是 missing
    second = _file_box(tmp_path, counter)
    assert second.kid == first.kid and second.decrypt(blob, aad=AAD) == "token"
    assert counter.calls == 1


def test_unreadable_key_file_is_invalid_without_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_key_file(tmp_path, KEY_B)

    def _refused(path: str) -> bytes | None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(secretbox, "_read_key_file", _refused)
    master = resolve_master_key(
        data_dir=str(tmp_path), memory_only=False, table_empty=lambda: True, env_value=None
    )
    assert master == MasterKey(b"", "", "invalid")
    assert path.read_bytes() == KEY_B


def test_unwritable_key_file_location_is_invalid_without_raising(tmp_path: Path) -> None:
    # 让 keys 成为一个普通文件：新密钥写不进去。
    (tmp_path / "keys").write_text("not a directory", encoding="utf-8")
    master = resolve_master_key(
        data_dir=str(tmp_path), memory_only=False, table_empty=lambda: True, env_value=None
    )
    assert master == MasterKey(b"", "", "invalid")
    assert (tmp_path / "keys").read_text(encoding="utf-8") == "not a directory"


@pytest.mark.skipif(os.name == "nt", reason="POSIX 文件权限语义")
def test_generated_key_file_is_owner_only(tmp_path: Path) -> None:
    resolve_master_key(
        data_dir=str(tmp_path), memory_only=False, table_empty=lambda: True, env_value=None
    )
    mode = stat.S_IMODE((_keys_dir(tmp_path) / KEY_FILE_NAME).stat().st_mode)
    assert mode == 0o600


def test_table_check_failure_propagates_out_of_resolve_master_key(tmp_path: Path) -> None:
    def _pg_down() -> bool:
        raise ConnectionError("pg down")

    with pytest.raises(ConnectionError):
        resolve_master_key(
            data_dir=str(tmp_path), memory_only=False, table_empty=_pg_down, env_value=None
        )
    assert not _keys_dir(tmp_path).exists(), "没查清表是否为空就不能生成密钥"


# ----------------------------------------------------------------------
# SecretBox：惰性确定
# ----------------------------------------------------------------------


def test_secretbox_module_never_reads_environment_itself() -> None:
    # 环境变量的原值由调用方（服务的 bind_persistence）传入：主密钥来源只在此刻取值一次。
    assert "environ" not in inspect.getsource(secretbox)


def test_secretbox_construction_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("构造 SecretBox 不得读取任何外部状态")

    with monkeypatch.context() as patched:
        patched.setattr(secretbox, "resolve_master_key", _boom)
        patched.setattr(secretbox.os.path, "exists", _boom)
        patched.setattr(secretbox.os, "urandom", _boom)
        patched.setattr(secretbox.os, "replace", _boom)
        patched.setattr("builtins.open", _boom)
        box = SecretBox()
        assert box.source() == "pending"
        assert box.kid_of("v1:abcd1234:AAAA:BBBB") == "abcd1234"
        box.bind(_boom)
        assert box.source() == "pending"


def test_unbound_box_refuses_to_encrypt_or_decrypt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """合并守护第 2 条：接线遗漏（没 bind）必须在第一次使用时立刻报错，绝不产生密文、绝不落盘。"""

    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("未绑定的 SecretBox 不得碰加密原语或随机源")

    with monkeypatch.context() as patched:
        patched.setattr(secretbox, "AESGCM", _boom)
        patched.setattr(secretbox.os, "urandom", _boom)
        box = SecretBox()
        assert box.source() == "pending"
        for attempt in (
            lambda: box.encrypt("token", aad=AAD),
            lambda: box.decrypt("v1:abcd1234:AAAA:BBBB", aad=AAD),
            lambda: box.kid,
        ):
            with pytest.raises(SecretKeyUnavailable) as excinfo:
                attempt()
            assert "尚未绑定" in str(excinfo.value)
        assert box.source() == "pending", "没确定下来，也就不缓存"
    assert list(tmp_path.iterdir()) == []


def test_unbound_box_cannot_decrypt_what_a_bound_box_encrypted(tmp_path: Path) -> None:
    blob = _memory_box().encrypt("token", aad=AAD)
    with pytest.raises(SecretKeyUnavailable):
        SecretBox().decrypt(blob, aad=AAD)  # 没绑定的实例没有密钥，不是「另一把随机密钥」
    rebound = SecretBox()
    rebound.bind(lambda: resolve_master_key(data_dir=str(tmp_path), memory_only=True, table_empty=lambda: True, env_value=None))
    assert rebound.decrypt(blob, aad=AAD) == "token"  # 绑定到同一来源（进程内的那一把）后才可用


def test_memory_key_is_only_available_after_binding_memory_mode() -> None:
    """一次性随机密钥只属于显式内存模式，且要经 bind 才可用（来源标记为 memory）。"""
    first, second = _memory_box(), _memory_box()
    assert first.source() == second.source() == "pending"
    blob = first.encrypt("token", aad=AAD)
    assert first.source() == "memory" and second.source() == "pending", "各自由首次使用触发确定"
    assert second.decrypt(blob, aad=AAD) == "token"  # 同一进程的所有实例共用进程内的那一把
    assert second.source() == "memory"
    assert first.kid == second.kid == first.kid_of(blob) and re.fullmatch(r"[0-9a-f]{8}", first.kid)


def test_bound_box_resolves_lazily_exactly_once() -> None:
    calls = 0

    def _source() -> MasterKey:
        nonlocal calls
        calls += 1
        return _file_key(KEY_A)

    box = SecretBox()
    box.bind(_source)
    assert box.source() == "pending" and calls == 0, "source() 不触发确定"
    assert box.kid_of("v1:abcd1234:AAAA:BBBB") == "abcd1234" and calls == 0
    blob = box.encrypt("token", aad=AAD)
    assert calls == 1 and box.source() == "file"
    assert box.decrypt(blob, aad=AAD) == "token"
    assert box.kid == kid_of_key(KEY_A) and calls == 1
    assert MasterKey(b"", "", "missing").usable is False
    assert _file_key(KEY_A, "env").usable is True


def test_concurrent_first_use_calls_the_key_source_once(tmp_path: Path) -> None:
    counter = _Counter(empty=True)
    box = _file_box(tmp_path, counter)
    kids: list[str] = []
    _run_threads(lambda: kids.append(box.kid), count=4)
    assert len(set(kids)) == 1 and counter.calls == 1


def test_missing_key_rejects_encrypt_and_decrypt(tmp_path: Path) -> None:
    box = _file_box(tmp_path, _Counter(empty=False))
    with pytest.raises(SecretKeyUnavailable):
        box.encrypt("token", aad=AAD)
    with pytest.raises(SecretKeyUnavailable):
        box.decrypt("v1:abcd1234:AAAA:BBBB", aad=AAD)
    assert box.source() == "missing" and box.kid == ""
    assert not _keys_dir(tmp_path).exists()
    assert list(tmp_path.iterdir()) == []


def test_invalid_key_rejects_encrypt_and_decrypt(tmp_path: Path) -> None:
    box = _file_box(tmp_path, _Counter(empty=True), env_value="not base64!!")
    with pytest.raises(SecretKeyUnavailable):
        box.encrypt("token", aad=AAD)
    with pytest.raises(SecretKeyUnavailable):
        box.decrypt("v1:abcd1234:AAAA:BBBB", aad=AAD)
    assert box.source() == "invalid" and box.kid == ""
    assert list(tmp_path.iterdir()) == []


def test_key_source_exception_is_raised_and_not_cached() -> None:
    attempts = 0

    def _source() -> MasterKey:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError("pg down")
        return _file_key(KEY_A)

    box = SecretBox()
    box.bind(_source)
    with pytest.raises(ConnectionError):
        box.encrypt("token", aad=AAD)
    assert box.source() == "pending", "没确定下来就不缓存"
    assert box.decrypt(box.encrypt("token", aad=AAD), aad=AAD) == "token"
    assert box.source() == "file" and attempts == 2


def test_invalid_master_key_from_source_is_rejected_and_not_cached() -> None:
    keys = iter([MasterKey(b"short", "x", "file"), _file_key(KEY_A)])
    box = SecretBox()
    box.bind(lambda: next(keys))
    with pytest.raises(ValueError):
        _ = box.kid
    assert box.source() == "pending"
    assert box.kid == kid_of_key(KEY_A)


def test_rebind_redetermines_from_the_new_source() -> None:
    box = _box_with_key(KEY_A)
    old = box.encrypt("token", aad=AAD)
    box.bind(lambda: _file_key(KEY_B, "env"))
    assert box.source() == "pending"
    assert box.kid == kid_of_key(KEY_B)
    with pytest.raises(SecretUndecryptable):
        box.decrypt(old, aad=AAD)
