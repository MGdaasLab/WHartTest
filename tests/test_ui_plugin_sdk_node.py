"""直接跑前端逻辑的 node --test 用例（仓库没有浏览器自动化依赖，页面流程的纯逻辑在这里跑）。

- T2 iframe RPC 白名单：ui-plugin-sdk/tests/iframe-bridge.test.ts，pytest -q 必须能覆盖到它，
  否则这条安全白名单只存在于一个没人执行的脚本里。
- apps/web/tests/：PluginIframe 状态机、版本控制页的流程逻辑（版本列表共享 store 的重拉规则、保存失败分类、行内动作）、
  项目概览页的布局规则（合并规则、拖动落点 / 尺寸 / 隐藏的纯操作与查看态 / 自定义态的状态机）与自定义态的动效几何（FLIP 位移与账、拖动落点）、
  项目配置三页共用的错误文案查表（只认表里的自有键）、变更集提交时间的 epoch 秒 → ISO（越出 Date 范围给空串、不抛）、
  API 密钥页的范围树归约与响应归一化、剪贴板写入叶子的回落挂载点（模态弹窗内复制，WHTEST-691）、
  代码仓库页的行状态（「状态」列的两档 + 成功行不带残留旧错误）；版本详情里「版本 × 仓库」Webhook 的规则
  （进行中才有按钮、开关打哪条接口、一次性令牌只在开 / 重新生成后显示）；凭据配置页键值对弹窗的表单归约、
  版本对比详情的锚点对齐 / 按仓库分组 / 行状态（apps/web/tests/versionsCompare.test.ts，规则在 VersionsPage.compare.ts）、
  「关于」弹窗产品版本的服务端响应归一化与展示格式（apps/web/tests/productVersion.test.ts，WHTEST-815）。
本机没有 node 时跳过。
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
SDK_DIR = REPO_ROOT / "packages" / "ui-plugin-sdk"
WEB_DIR = REPO_ROOT / "apps" / "web"


def test_ui_plugin_sdk_iframe_bridge_allowlist() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过 ui-plugin-sdk 的白名单用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "tests/iframe-bridge.test.ts",
        ],
        cwd=SDK_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert "fail 0" in result.stdout, result.stdout[-2000:]


def test_web_plugin_iframe_state_machine() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过 PluginIframe 状态机用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "tests/pluginIframeState.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert "fail 0" in result.stdout, result.stdout[-2000:]


def test_web_nav_capability_gate() -> None:
    """WHTEST-722 / WHTEST-727（WHTEST-732 缺陷链）：平台静态菜单「按页面实际可读权限显隐」的能力位门控
    （apps/web/tests/navCapabilityGate.test.ts）。

    把 routes.ts 的 ROUTES 表与 routeCapabilityHeld 原样抽出驱动：未声明 capability 的菜单常显；
    单能力位持有才展示；多能力位为「或」；composition 未下发 fail-closed 隐藏；插件市场映射
    plugin.manage / license.manage（仅 project.view 的无权限用户看不到，WHTEST-722）；只读用户（仅 project.view）
    保留智能中心等可浏览菜单、manage 持有者同样可见，模块 view 只读用户保留对应治理 / 通知 / 节点 / 环境依赖菜单、
    治理菜单按模块收窄（WHTEST-727）；各平台菜单逐一映射能力位；仪表盘 / 外观 / 版本更新占位页与深链路由不声明
    capability；AppShell.isVisible 接线不回归。
    本机没有 node 时跳过；有 node 时必须真的执行（按 TAP 汇总核对条数，空跑不算通过）。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过菜单能力位门控用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/navCapabilityGate.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\nnode --test 菜单能力位门控：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    # 合成后的条数 12（只增不减；少于它说明有用例没跑到）。
    assert int(summary.get("tests", "0")) >= 12, result.stdout[-2000:]


def test_web_version_page_flow_logic() -> None:
    """版本控制页的流程逻辑：版本列表共享 store 的重拉规则（apps/web/tests/versionStore.test.ts）、
    「当前版本」偏好的回落规则与跨标签页写入规则（apps/web/tests/versionPreference.test.ts）、
    保存失败分类 / 版本动作的落点与状态流转（行内给出详情、推进动作与归档 / 删除，详情弹窗不放写操作）/ 弹窗锚点表的行、「当前提交」列、
    编辑保存带的修订号与请求体（apps/web/tests/versionsPageFlow.test.ts）、「引用」列自定义下拉的建议清单 / 过滤 / 分组与弹层落点
    （同一文件，规则在 VersionsPage.refOptions.ts），由 node --test 执行。

    页面这一侧没有浏览器自动化依赖，弹窗、Toast 与列表重拉的接线在仓外冒烟里验；这里跑的是它们依据的纯函数 / 纯数据。
    本机没有 node 时跳过；有 node 时必须真的执行（按 TAP 汇总核对条数，空跑不算通过）。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过版本控制页的流程逻辑用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/versionStore.test.ts",
            "tests/versionPreference.test.ts",
            "tests/versionsPageFlow.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\node --test 版本控制页流程逻辑：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    # 合成后的条数：versionStore 16 + versionPreference 21 + versionsPageFlow 29 = 66（只增不减；少于它说明有用例没跑到）。
    assert int(summary.get("tests", "0")) >= 66, result.stdout[-2000:]


def test_web_versions_page_hook_logic() -> None:
    """版本详情里「版本 × 仓库」Webhook 的规则（apps/web/tests/versionsPageHook.test.ts；纯规则在零依赖的
    pages/project/versions/VersionsPage.hookRules.ts），由 node --test 执行：只有进行中且有 project.version.manage
    才出「Webhook」按钮（锁定 / 发布 / 归档一律没有，后端对它们也一律 409）；开关打同一条
    `/versions/{id}/hooks/{repo_id}`（两段都 URL 编码），POST 开启 / 重新生成、DELETE 关闭，shared/api.ts 的两个函数
    用的就是这两个方法与这个路径；一次性明文令牌只在开启 / 重新生成的那一次响应之后显示——打开弹窗（含重开已开启的行）
    没有令牌，重新生成发出前先收起旧令牌，关闭即清；通知地址按当前访问源拼。接线（组件在哪个文件、与详情弹窗平级渲染）
    用读源码断言锁住；弹窗本身在仓外浏览器冒烟里验。

    本机没有 node 时跳过；有 node 时必须真的执行（按 TAP 汇总核对条数，空跑不算通过）。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过版本 Webhook 的规则用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/versionsPageHook.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\nnode --test 版本 Webhook 规则：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    # 合成后的条数 9（只增不减；少于它说明有用例没跑到）。
    assert int(summary.get("tests", "0")) >= 9, result.stdout[-2000:]


def test_web_project_overview_layout_logic() -> None:
    """项目概览页的布局规则（apps/web/tests/overviewLayout.test.ts；规则在零依赖的
    pages/project/overview/OverviewPage.layout.ts），由 node --test 执行：自由网格的布局是
    `{v, items: [{id, x, y, w, h}], hidden}`（x / y 是格子坐标、w / h 是跨格数，以 12 列方形格画布为基准；v1 存档读取时
    横向 ×4、纵向 ×2）——插件贡献 data.minSize（{w, h} 或 [w, h]）→ 最小尺寸（缺省 1×1），默认尺寸取旧版版面 4×2 与最小尺寸的较大者；
    底座卡写死最小 1×1 与默认矩形；第一个不重叠的空位、矩形相交、收进画布的边界；没有服务端布局 = 底座卡默认矩形 +
    插件卡按插槽顺序追加到空位，存过的矩形原样保留（含指向已不存在卡片的项）、旧版 {id, w} 存档按旧宽高放大后落位、
    形状不对的项丢掉、一个 id 只有一条、合并完消一次重叠；arrange（标准画布按保存的矩形、窄屏按阅读顺序重新打包，不改保存的布局）；
    自由摆放的操作——placeAt / resizeItem（卡片不允许重叠，撞到的卡片按阅读顺序向下让位；钳到最小尺寸与画布列数）、
    setHidden（显示落到第一个空位）、恢复默认；手势起点（grab / release，落格从起点重算、让位的卡片会回位）；进布局的卡片 id
    先过与服务端同一条校验（1–120 个字符、^[A-Za-z0-9_.:-]+$），过不了的插件卡不进布局；与底座卡撞名的贡献
    （versions / repos / changes 是保留字）也不进布局、页面不渲染；「添加卡片」的候选 = hidden 里现在还存在的卡片；
    查看态 / 自定义态的状态机——布局落定前不渲染卡片（GET 失败回落默认布局）、自定义态的改动只改本地草稿、不碰服务端那份；
    取消丢掉草稿；完成（PUT 成功）才把服务端那份换成刚存的；点「完成」后进入保存中，这期间的编辑动作一律忽略，
    失败解除保存中、草稿还在；草稿就是默认布局时存空布局；隐藏一张卡片之后焦点交给哪张卡（focusAfterHide）。
    页面怎样接线只锁几条源码断言：按 arrange 的矩形渲染、拖动 / 缩放 / 添加都经 reducer、落点预览、保存中工具条与卡片
    全部禁用并显示「保存中…」、隐藏时淡出的 ghost 整张 inert 且焦点转到下一张卡（没有下一张就是「添加卡片」）、
    自定义态显示底座格子线、卡片外壳的方向键 / Shift+方向键与三个缩放手柄、插件 iframe 铺满画布并经 T2 桥收到当前跨格数
    （PluginIframe 建桥后推一次 host.slot、变了再推；自由画布下插件报的 resize 不采纳）。

    指针拖动、FLIP、Toast 与布局 PUT 的接线在仓外浏览器冒烟里验；这里跑的是它们依据的纯函数。
    本机没有 node 时跳过；有 node 时必须真的执行（按 TAP 汇总核对条数，空跑不算通过）。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过项目概览布局规则用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/overviewLayout.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\nnode --test 项目概览布局规则：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    # 合成后的条数 38（只增不减；少于它说明有用例没跑到）。基线取 108c98f6 对
    # overviewLayout.test.ts 的有意精简（52→38），防继续侵蚀而非锁旧条数。
    assert int(summary.get("tests", "0")) >= 38, result.stdout[-2000:]


def test_web_project_overview_motion_geometry() -> None:
    """项目概览自定义态的动效几何与 FLIP 的账（apps/web/tests/overviewMotion.test.ts；零依赖的
    pages/project/overview/OverviewPage.geom.ts），由 node --test 执行：FLIP 的反向位移 / 缩放（只动 transform、原点左上，
    完全一致不动画、零尺寸不除零）；FLIP 的账（FlipBook）——布局对象换了一个才算一次布局变化（停旧动画、从旧格子滑到新格子、
    新出现的放大淡入），没放完又变一次以卡片此刻看到的位置为起点、已放完的不再当在途，布局对象没变的提交（拿起 / 松手、保存状态、
    卡片数据到货引起的重渲染）不停在途的过渡（别的卡片不中途跳到终点）、只停被拿起来拖的那一张上的；减少动效、栅格改宽、
    停掉全部的边界；在跟指针 / 落位中的卡片照样量——格子进基线（漏了它，下一次布局变化会把它当成新出现的卡片淡入），
    但永不做过渡；自由网格的吸附——cellMetricsOf 从盒子与跨格数反推格子尺寸，snapPlacement 把卡片左上角吸附到最近的格子
    （横坐标不离画布、纵坐标不为负、不超过服务端上限），snapSize 把指针决定的宽高换算成跨格数（四舍五入、不小于最小尺寸、
    宽不超过画布剩余列数）；时长常量落在规格的 150–250ms；接线只锁几条源码断言：拖动 / 落位中的卡片也量、量到的原样交给
    FlipBook，拖动走 snapPlacement、缩放走 snapSize，缩放手柄按下即开始、拖动走长按。

    指针事件的挂 / 摘、每次提交后怎样调账、量与放的接线在仓外浏览器冒烟里验；这里跑的是它们依据的纯函数。
    本机没有 node 时跳过；有 node 时必须真的执行（按 TAP 汇总核对条数，空跑不算通过）。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过项目概览动效几何用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/overviewMotion.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\nnode --test 项目概览动效几何：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    # 合成后的条数 26（只增不减；少于它说明有用例没跑到）。基线取 108c98f6 对
    # overviewMotion.test.ts 的有意精简（27→26），防继续侵蚀而非锁旧条数。
    assert int(summary.get("tests", "0")) >= 26, result.stdout[-2000:]


def test_web_project_config_error_lookup() -> None:
    """项目配置三个模块页共用的错误文案表与查表（apps/web/tests/configLookup.test.ts；表与查表在零依赖的
    pages/project/shared/configLookup.ts），由 node --test 执行：按服务端错误码查表只认表里的自有键——
    `constructor` / `__proto__` / `toString` / `hasOwnProperty` 这类键取不到东西，已知码照常查到。

    挑文案的那一段（configErrors.ts）运行时 import lib/api，node 里加载不了，由仓外冒烟覆盖。
    本机没有 node 时跳过；有 node 时必须真的执行（按 TAP 汇总核对条数，空跑不算通过）。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过项目配置错误文案查表用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/configLookup.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\nnode --test 项目配置错误文案查表：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    assert int(summary.get("tests", "0")) >= 5, result.stdout[-2000:]


def test_web_project_changeset_epoch_logic() -> None:
    """变更集提交时间的 epoch 秒 → ISO（apps/web/tests/projectEpoch.test.ts；函数在零依赖的 pages/project/shared/epoch.ts），
    由 node --test 执行：范围内（含 1970 年前的负值与 ±8.64e12 秒的两端）照常给 ISO；越出 JS Date 范围的秒数、NaN / Infinity
    给空串、不抛；对比详情的提交表走这一个函数，源码里不留裸的 `new Date(秒 * 1000)`
    （守护对 !154 的发现 WHTEST-697：越界的时间戳让 toISOString 抛 RangeError，整站白屏且随变更集缓存持久）。

    页面的渲染在仓外冒烟里验；这里跑的是它依据的纯函数。
    本机没有 node 时跳过；有 node 时必须真的执行（按 TAP 汇总核对条数，空跑不算通过）。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过变更集提交时间格式化用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/projectEpoch.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\nnode --test 变更集提交时间格式化：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    # 合成后的条数 4（只增不减；少于它说明有用例没跑到）。
    assert int(summary.get("tests", "0")) >= 4, result.stdout[-2000:]


def test_web_apikey_scopes_tree_logic() -> None:
    """API 密钥页的纯逻辑（apps/web/tests/apiKeyScopes.test.ts；类型 + 归一化 + 范围树归约在零依赖的
    pages/settings/panes/apikeys/ApiKeyManagement.types.ts，文案与范围说明在同目录的 ApiKeyManagement.copy.ts），
    由 node --test 执行：响应归一化只认 camelCase 字段并丢弃没有 id 的行、范围树的全选 / 半选 / 单选归约、
    列表状态按过期时间判、按服务端下发的键查表只认自有键、后端可授予范围每一项都有分组名与说明、zh / en 文案键对称。

    弹窗（表单 → 已签发）、复制与列表重拉的接线在仓外冒烟里验；这里跑的是它们依据的纯函数 / 纯数据。
    本机没有 node 时跳过；有 node 时必须真的执行（按 TAP 汇总核对条数，空跑不算通过）。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过 API 密钥页范围树逻辑用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/apiKeyScopes.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\nnode --test API 密钥页范围树逻辑：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    assert int(summary.get("tests", "0")) >= 13, result.stdout[-2000:]


def test_web_clipboard_fallback_logic() -> None:
    """剪贴板写入叶子（apps/web/tests/clipboard.test.ts；实现在零依赖的 lib/clipboard.ts），
    由 node --test 执行：安全上下文优先 Clipboard API；不可用或被拒时回落 execCommand，回落的临时
    textarea 必须挂进非 inert 的子树——优先当前焦点所在的打开弹窗（叠放时就是最上面那个），
    否则按 DOM 顺序取最后一个打开的 <dialog>，没有弹窗才挂 body。模态弹窗打开时 body 其余部分是
    inert，挂在 body 上选不中、复制不到明文（WHTEST-691 API 密钥、WHTEST-947 版本详情与复制全部）；
    用完即移除、焦点还原，execCommand 失败 / 抛错都如实报失败。

    弹窗里复制按钮的接线在仓外冒烟里验；这里跑的是它依据的叶子函数（node 里用最小 DOM 桩驱动）。
    本机没有 node 时跳过；有 node 时必须真的执行（按 TAP 汇总核对条数，空跑不算通过）。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过剪贴板回落逻辑用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/clipboard.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\node --test 剪贴板回落逻辑：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    # 合成后的条数 8（只增不减；少于它说明有用例没跑到）。
    assert int(summary.get("tests", "0")) >= 8, result.stdout[-2000:]


def test_web_repos_page_rows_logic() -> None:
    """代码仓库页的行状态（apps/web/tests/reposPageRows.test.ts；规则在零依赖的 pages/project/repos/ReposPage.rows.ts），
    由 node --test 执行：「状态」列只读 syncStatus / syncError（成功 → 正常、异常 → 带原因，成功行不把残留的旧错误码
    带出来），行上不再有 defaultBranch / headSha。仓库行不再有页面内的写回：Webhook 已挪到「版本 × 仓库」
    （版本详情弹窗的锚点表），原来的 withHook 一并删除；同步入口也在版本控制页。

    弹窗与列表的接线在仓外浏览器冒烟里验；这里跑的是它依据的纯函数。
    本机没有 node 时跳过；有 node 时必须真的执行（按 TAP 汇总核对条数，空跑不算通过）。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过代码仓库页行合并用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/reposPageRows.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\nnode --test 代码仓库页行合并：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    # 合成后的条数 3（「状态」列的三条；withHook 两条已随仓库级 Webhook 删除）。
    assert int(summary.get("tests", "0")) >= 3, result.stdout[-2000:]


def test_web_secrets_page_form_logic() -> None:
    """凭据配置页键值对弹窗的表单归约（apps/web/tests/secretsPageForm.test.ts；规则在零依赖的 pages/project/secrets/SecretsPage.form.ts），
    由 node --test 执行：新建的请求体拼装与本地必填校验（名称必填、至少一行、键必填且精确去重、新增行的值必填、1–50 行）；
    编辑态按服务端给的键名列出已有行（值永不回显）、留空 = 保留原值、标记删除进 removeKeys 且不需要旧值、
    改名 / 覆盖 / 新增 / 删除各自落在请求体的哪一部分、名称没改且没有任何改动即 noChange（保存禁用的依据）、
    新增行不能复用已有键（含已标记删除的）、键值都空的误点新增行当作不存在；各个归约函数都不改输入；
    已有行的 id 带命名空间（existing:）——已有键恰好叫 r1（与弹窗给新增行的 id 同名）或 name（与名称字段的失败落点同名）时，
    在新增行里输入不改写已有键的键名、删新增行不把已有键标记删除、表单里没有重复的行 id。

    弹窗本身的接线（焦点落点、失败显示、类型选择的开关）在仓外浏览器冒烟里验；这里跑的是它们依据的纯函数。
    本机没有 node 时跳过；有 node 时必须真的执行（按 TAP 汇总核对条数，空跑不算通过）。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过凭据配置页键值对表单用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/secretsPageForm.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\nnode --test 凭据配置页键值对表单：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    # 合成后的条数 12（只增不减；少于它说明有用例没跑到）。
    assert int(summary.get("tests", "0")) >= 12, result.stdout[-2000:]


def test_web_secrets_database_form_logic() -> None:
    """凭据配置页数据库凭证弹窗的表单归约（apps/web/tests/secretsPageDatabaseForm.test.ts；规则在零依赖的
    pages/project/secrets/SecretsPage.databaseForm.ts），由 node --test 执行：新建三项必填、名称与用户名 trim、
    密码沿用 `secret` 字段名、编辑只发改动字段、密码留空保留原值、没改动即 noChange、不改输入。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过凭据配置页数据库凭证表单用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/secretsPageDatabaseForm.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\nnode --test 凭据配置页数据库凭证表单：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    assert int(summary.get("tests", "0")) >= 3, result.stdout[-2000:]


def test_web_voice_composer_logic() -> None:
    """语音输入 WAV 编码与对话输入栏插槽纯逻辑（apps/web/tests/voiceComposer.test.ts）。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过语音输入纯逻辑用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/voiceComposer.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\nnode --test 语音输入与输入栏插槽逻辑：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    assert int(summary.get("tests", "0")) >= 6, result.stdout[-2000:]


def test_web_project_confirm_copy_completeness() -> None:
    """确认框正文的文案完整性（apps/web/tests/projectConfirmCopy.test.ts；词典在零依赖的 SecretsPage.copy.ts、ReposPage.copy.ts、
    VersionsPage.copy.ts 与 ProjectsPage.i18n.ts），由 node --test 执行：密钥删除、仓库解除关联在没有清单时用的那句说明
    zh / en 都有且非空、英文不夹中文，带清单时的引导句照旧；版本控制页的四个确认与项目管理页的归档 / 恢复各有说明；
    删除类与版本控制页同一口径。接线（没有清单时也把这句传给正文）在 tests/test_project_layer_current_project_sync.py。

    确认框只有标题、正文空白（用户 2026-11-30 报的缺陷）就是这两个模块缺了没有清单时的那句说明。
    本机没有 node 时跳过；有 node 时必须真的执行（按 TAP 汇总核对条数，空跑不算通过）。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过确认框正文文案完整性用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/projectConfirmCopy.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\nnode --test 确认框正文文案完整性：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    # 合成后的条数 5（只增不减；少于它说明有用例没跑到）。
    assert int(summary.get("tests", "0")) >= 5, result.stdout[-2000:]


def test_web_version_compare_logic() -> None:
    """版本对比详情的纯逻辑（apps/web/tests/versionsCompare.test.ts；规则在零依赖的 pages/project/versions/VersionsPage.compare.ts），
    由 node --test 执行：两个版本的锚点先按 repoId、任一侧对不上再按 repoUrl 对齐（与服务端同一规则），行键取目标锚点的 repoId、
    没有再取起始侧的、再没有取 `url:<repoUrl>`；只有两端锚点都在且 sha 不同的行才取数（提交相同、只有引用不同的行不取数）；
    响应里的条目按仓库分组（repoId 非空按 repoId，仓库已解除关联、为 null 时按 repoName），行先按目标锚点的 repoId 找自己那组、
    没有再按仓名；行状态（取到 / 没取到 / 响应里没有）与「差异」列标签后面跟的那一句（不取数的行不会被当成没取到）；
    哪些行能展开（取数在途或已经取到；没取到的行不展开，展开着的行在结果变成没取到时收起）；
    只有一个有范围的行时默认展开；范围的 key 随锚点变；响应在边界归一化（旧服务端、不是数组的清单、不是字符串的 repoId）；
    对比文案 zh / en 对称。

    对比弹窗、展开与重试的接线在仓外浏览器冒烟里验；这里跑的是它们依据的纯函数。
    本机没有 node 时跳过；有 node 时必须真的执行（按 TAP 汇总核对条数，空跑不算通过）。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过版本对比详情逻辑用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/versionsCompare.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\nnode --test 版本对比详情逻辑：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    # 合成后的条数 13（只增不减；少于它说明有用例没跑到）。
    assert int(summary.get("tests", "0")) >= 13, result.stdout[-2000:]


def test_web_version_change_doc_logic() -> None:
    """对比详情下方「差异说明」的纯逻辑（apps/web/tests/versionsChangeDoc.test.ts；规则在零依赖的
    pages/project/versions/VersionsPage.changeDoc.ts），由 node --test 执行：这一块只在这一对取到了变更（ready 且提交或文件不为零）
    时才出，变更加载中 / 没取到 / 没有变更都不出；取到的响应在边界归一化（认不出的状态按 unavailable，ready / stale 却没有
    可渲染的文档按 none，不带文档的状态即便带着文档也不渲染，文本与依据里的数不是约定的类型按安全值）；此刻处于哪个状态
    （不出 / 加载中 / 取状态失败 / 还没有文档 / 有文档——过期的也照常渲染）；任何时刻至多一颗「生成」按钮，它落在解释原因的
    那句话旁边（没有文档在正文开头、文档过期或上一次生成失败在那条提示里、其余在标题行）；要不要强制重跑只看手里的文档过没过期；
    元信息行的项、顺序与清单被截断时的说明；文案 zh / en 对称；差异说明的三个失败码与 agent_runner_unavailable 在两种语言里
    都有本地文案（服务端只给中文静态文案，英文界面不能回落到它）。

    区块的接线（取状态、生成、换了一对版本后迟到回包的丢弃、复制反馈落在弹窗页脚）在仓外浏览器冒烟里验；这里跑的是它依据的纯函数。
    本机没有 node 时跳过；有 node 时必须真的执行（按 TAP 汇总核对条数，空跑不算通过）。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过差异说明逻辑用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/versionsChangeDoc.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\nnode --test 差异说明逻辑：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    # 合成后的条数 8（只增不减；少于它说明有用例没跑到）。
    assert int(summary.get("tests", "0")) >= 8, result.stdout[-2000:]


def test_web_plugin_interop_bridge_allowlist() -> None:
    """跨插件桥接白名单错误码回传与参数构造（apps/web/tests/pluginInteropBridge.test.ts）。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过跨插件桥接用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/pluginInteropBridge.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    assert int(summary.get("tests", "0")) >= 4, result.stdout[-2000:]


def test_web_chat_auto_scroll_state_machine() -> None:
    """流式对话吸底自动滚动状态机（apps/web/tests/chatAutoScroll.test.ts）。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过对话自动滚动状态机用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/chatAutoScroll.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    assert int(summary.get("tests", "0")) >= 6, result.stdout[-2000:]


def test_web_chat_markdown_json_collapse() -> None:
    """对话 Markdown 中 JSON 代码块首次展开、复访默认收起规则（apps/web/tests/chatMarkdownCode.test.ts）。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过 Markdown JSON 折叠用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/chatMarkdownCode.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    assert int(summary.get("tests", "0")) >= 2, result.stdout[-2000:]


def test_web_product_version_from_server() -> None:
    """「关于 WHartTest」弹窗与账户菜单徽章的产品版本（WHTEST-815；归一化在零依赖的 host/productVersion.ts），
    由 node --test 执行：服务端 `GET /api/health` 的 `3.0.0` 展示成 `V3.0.0`（与原写死文案一致）、已带 V / v 前缀的不重复加，
    空串 / 非字符串 / 响应不是对象 / 老服务端缺字段都给占位符 `—` 且不抛；接线只锁几条源码断言：AppShell 不再留写死的版本号、
    初始值是占位符、取数走 /api/health 并经 readProductVersion 归一，账户菜单的 version 与「关于」弹窗的两处都读同一个 state。

    请求本身与弹窗渲染在仓外浏览器冒烟里验；这里跑的是归一化纯函数。
    本机没有 node 时跳过；有 node 时必须真的执行（按 TAP 汇总核对条数，空跑不算通过）。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过产品版本归一化用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/productVersion.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\nnode --test 产品版本归一化：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    # 合成后的条数 4（只增不减；少于它说明有用例没跑到）。
    assert int(summary.get("tests", "0")) >= 4, result.stdout[-2000:]


def test_web_tree_select_expand_only_rows_stay_clickable() -> None:
    """树形下拉（antd TreeSelect）只展开的行（`selectable: false` 的分类 / 父级）不被画成禁用态
    （apps/web/tests/treeSelectExpandOnlyRows.test.ts）。

    antd 自己把这类行画成禁用态；共享的 `_ant.scss` 覆盖在宿主、五个内置插件、脚手架与 create-plugin 模板里各有一份，
    逐份钉住：盖回普通行（含悬停底色）的规则在，且没有任何树形下拉规则再写成「占位灰字 / not-allowed / muted 底色」
    ——2026-12-21 一份批量样式提交曾把修好的规则盖回去，测试用例的模块下拉分类行又变回「看着像不能点」。
    层叠与悬停的真实观感只能在浏览器里看，这里钉的是源码。
    本机没有 node 时跳过；有 node 时必须真的执行（按 TAP 汇总核对条数，空跑不算通过）。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过树形下拉只展开行样式用例")

    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--test",
            "--test-reporter=tap",
            "tests/treeSelectExpandOnlyRows.test.ts",
        ],
        cwd=WEB_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )
    summary = dict(re.findall(r"^# (tests|pass|fail|skipped) (\d+)$", result.stdout, re.MULTILINE))
    print(f"\nnode --test 树形下拉只展开行样式：{summary}")
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert summary.get("fail") == "0", result.stdout[-2000:]
    assert summary.get("skipped") == "0", result.stdout[-2000:]
    # 每份 _ant.scss 一条，共 8 条（只增不减；少于它说明有样式表没跑到）。
    assert int(summary.get("tests", "0")) >= 8, result.stdout[-2000:]
