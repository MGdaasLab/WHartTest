"""项目层「当前项目」同步入口、显式切换、换账号清理与门控状态的源码约定。

服务端的当前项目按（租户，用户）记，快捷对话与新会话按它归属。前端只能有一个入口去同步它
（``apps/web/src/host/currentProjectSync.ts``，叶子模块）。要维持的不变量只有一条：人停在项目层看项目 X 时，
服务端的当前项目就是 X；一次显式切换要么整个完成，要么等于没发生过。

- 去重依据是「本标签页认知的服务端当前项目」：select 成功 → 该项目；网络错误 / 5xx → 未知（失败的请求
  可能已经到了服务端）；4xx 明确拒绝 → 不变。认知是关于服务端的，回平台层不清；回到标签页（visibilitychange / focus）
  时经轻量读接口（``GET /api/v1/projects/me/current``）读一次刷新，然后总是通知对齐订阅者，由门控决定要不要补发。
  核对读在途时又回到标签页不吞：这次读落定后紧接着再核对一次。
- 视图同步（门控触发）：显式切换进行中且目标不是它 → 直接丢弃、不排队；队列里轮到自己时调用方已不显示
  那个项目（``stillShown()``）→ 跳过。旧项目的后台重校验因此永远不会排在新选择后面。
- 显式切换（``switchProject``，顶栏切换器与「进入」共用）：成功且等待期间人没导航走（``stayed()``）才跳转；成功但人
  导航走了 → 不跳转，先通知对齐订阅者，一个订阅者都没有才回滚到出发项目（``origin``，没给取认知值）；失败把错误
  交回调用方。对齐与回滚都发生在「切换进行中」清掉之后。
- 换账号：AuthProvider 在登出 / 会话失效 / ``/auth/me`` 返回另一个账号时清账号级状态（对话流、项目缓存、经
  ``host/accountScope.ts`` 登记的模块级状态），AppShell 以账号 id 为 key 重新挂载项目层门控。``/auth/me`` 换没换账号的基准是
  内存里的会话（账号级状态属于它的账号），内存里没有会话时才是存储里的标记：另一个窗口勾着「记住我」登录时，共享的 localStorage
  标记已经被它换成新账号，只比标记会漏掉这次换账号（WHTEST-485）。
- 换账号的那一拍里在途的请求（按旧账号的会话处理出来的结果）不能再落回新账号的状态：显式切换等 select 落定后先看代数，变了就不跳转、
  不写缓存；门控的详情请求按项目缓存的代数作废；登录路径写新会话前按本地会话标记补一次清理。回到标签页的核对读到空指针时不冲掉
  已有的认知（回滚的出发项目还靠它）。
- 门控只渲染服务端 ``GET /api/v1/projects/{id}`` 的结果；详情返回的项目 id 与请求的不一致按不存在处理。
- 模块边界：同步模块不 import 页面 / 路由模块；缓存函数只从 ``host/projectCache.ts`` 出；页面模块不反向依赖
  项目层壳模块；占位页不 import 路由表（循环依赖，WHTEST-497）。门控的 context（``host/projectLayerContext.ts``）与
  模块路径（``projectRouteMeta.ts``）在零依赖的叶子模块里，页面模块从叶子取，不 import 门控与路由表。

仓库里没有浏览器测试基建：运行时断言在仓外冒烟脚本里做，这里锁住结构约定，防的是有人绕过去重、串行
与收口，把失败重新吞掉，或把循环依赖、换账号不清理的问题带回来。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

WEB_SRC = Path(__file__).resolve().parents[1] / "apps" / "web" / "src"
SYNC_MODULE = "host/currentProjectSync.ts"
GATE = "host/ProjectLayer.tsx"
SWITCHER = "host/ProjectSwitcher.tsx"
ENTER_PAGE = "pages/projects/ProjectsPage.tsx"
SWITCH_ENTRIES = (SWITCHER, ENTER_PAGE)
CACHE_MODULE = "host/projectCache.ts"
EVENTS_MODULE = "host/projectEvents.ts"
ACCOUNT_SCOPE_MODULE = "host/accountScope.ts"
AUTH_PROVIDER = "host/AuthProvider.tsx"
CURRENT_PATH = "/api/v1/projects/me/current"

IMPORT_RE = re.compile(r"^\s*import\s+(type\s+)?([^;]*?)\s+from\s+'([^']+)'", re.MULTILINE)


def _read(rel: str) -> str:
    return (WEB_SRC / rel).read_text(encoding="utf-8")


def _runtime_imports(rel: str) -> list[str]:
    """模块的运行时 import（去掉纯 ``import type`` 行）。"""
    source = _read(rel)
    return [match.group(3) for match in IMPORT_RE.finditer(source) if not match.group(1)]


def _assert_bilingual_copy(key: str) -> None:
    """宿主文案键在 i18n.ts 里出现三次：ShellCopy 接口一次、zh / en 词典各一次。"""
    assert _read("host/i18n.ts").count(f"{key}:") == 3, f"host/i18n.ts 的 {key} 缺接口声明或 zh / en 词条"


def test_select_is_only_sent_from_the_sync_module() -> None:
    """直接发项目 select（POST /api/v1/projects/<id>/select）的只允许是同步模块本身；项目管理页的接口集合里不再有 select。"""
    project_select = re.compile(r"/api/v1/projects/[^'`\n]*/select[`']")
    senders = sorted(
        path.relative_to(WEB_SRC).as_posix()
        for path in WEB_SRC.rglob("*")
        if path.suffix in {".ts", ".tsx"} and project_select.search(path.read_text(encoding="utf-8"))
    )
    assert senders == [SYNC_MODULE], senders
    assert "projectsApi.select(" not in _read("pages/projects/ProjectsPage.api.ts")
    assert re.search(
        r"apiRequest\(`/api/v1/projects/\$\{encodeURIComponent\(id\)\}/select`, \{ method: 'POST' \}\)",
        _read(SYNC_MODULE),
    )


def test_gate_view_sync_goes_through_sync_current_project() -> None:
    """门控只做视图同步（深链 / 刷新 / 前进后退），显式切换不在它这里。"""
    source = _read(GATE)
    assert "syncCurrentProject(" in source, "门控没有经 syncCurrentProject 同步当前项目"
    assert "switchProject(" not in source


@pytest.mark.parametrize("rel", SWITCH_ENTRIES)
def test_explicit_switch_entries_share_one_switch_function(rel: str) -> None:
    """切换器与「进入」收口到同一个 switchProject，不再各自调 syncCurrentProject。"""
    source = _read(rel)
    assert "switchProject(" in source, f"{rel} 没有经 switchProject 显式切换"
    assert "syncCurrentProject(" not in source


def test_sync_module_reports_failure_to_the_caller_and_broadcasts_only_on_success() -> None:
    source = _read(SYNC_MODULE)
    assert re.search(
        r"export type CurrentProjectSyncResult =\s*\| \{ status: 'synced' \}\s*\| \{ status: 'skipped' \}\s*"
        r"\| \{ status: 'failed'; error: unknown \};",
        source,
    )
    # 广播只在成功分支：失败时服务端的当前项目没变，不能让宿主按新项目刷新。
    assert re.search(r"if \(result\.status === 'synced'\) notifyProjectChanged\(job\.project\)", source)


def test_dedup_is_based_on_the_known_server_current_project() -> None:
    """去重依据是「本标签页认知的服务端当前项目」，不是「本次停留发过一次」。"""
    source = _read(SYNC_MODULE)
    assert "syncedId" not in source, "不得再按「本次项目层停留里同步成功过」去重"
    # 没有在途 / 排队请求且认知等于目标才不发。
    assert re.search(
        r"if \(!inFlight && queue\.length === 0 && knownId === project\.id\)\s*"
        r"return Promise\.resolve\(\{ status: 'synced' \}\);",
        source,
    )
    # select 成功 → 认知 = 该项目；4xx 明确拒绝 → 服务端没变、认知不变；其余失败 → 未知。
    assert re.search(
        r"if \(result\.status === 'synced'\) knownId = job\.project\.id;\s*"
        r"else if \(!isRejection\(result\.error\)\) knownId = null;",
        source,
    )
    assert "error instanceof ApiError && error.status >= 400 && error.status < 500" in source
    # 认知是关于服务端的：回平台层不清，只有壳层卸载 / 账号变化时整体重置。
    gate = _read(GATE)
    assert "if (!projectId) resetCurrentProjectSync()" not in gate


def test_returning_to_the_tab_refreshes_the_known_server_current_project() -> None:
    """回到标签页时经轻量读接口读一次服务端当前项目刷新认知；期间有写落定就丢弃这次读（旧读不覆盖新写）。"""
    source = _read(SYNC_MODULE)
    # 读的是轻量读接口（只回该用户的服务端指针），不再读项目列表。
    assert f"const CURRENT_PROJECT_PATH = '{CURRENT_PATH}';" in source
    assert "apiRequest<{ projectId?: string | null } | null>(CURRENT_PROJECT_PATH)" in source
    assert "serverId = payload?.projectId || null;" in source
    assert "projectsApi" not in source and "/api/v1/projects`" not in source
    # 原始指针为空而已有认知时不冲掉：列表接口的 currentProjectId 在指针为空时回落到第一个可见项目，项目管理页把它记入认知；
    # 切过一次标签页的核对读到 null 就冲掉的话，「进入」等待期间导航走时回滚的出发项目就丢了（服务端指针停在进入的那个项目上）。
    assert "if (serverId !== null || knownId === null) knownId = serverId;" in source
    assert "if (startedEpoch !== epoch || startedSettled !== settledSeq) return;" in source
    assert "settledSeq += 1;" in source
    # 核对之后总是通知对齐订阅者（没有订阅者就是空操作）：模块自己不读路由。
    tail = source[source.index("async function recheck(") :]
    assert tail.index("if (serverId !== null || knownId === null) knownId = serverId;") < tail.index("notifyAlign();")
    # 同一时刻只允许一次核对在途（已排期不重复）；读在途时又回到标签页不吞——记一笔，这次读落定后紧接着再排一次
    # （在途的那次可能早于别处的切换被服务端处理，读到旧值）；读失败就不动认知。
    assert "if (recheckTimer !== null) return;" in source
    assert re.search(r"if \(rechecking\) \{\s*recheckAgain = true;\s*return;\s*\}", source)
    assert re.search(
        r"\} catch \{\s*return;\s*\} finally \{\s*rechecking = false;\s*(?://[^\n]*\n\s*)?"
        r"if \(recheckAgain && startedEpoch === epoch\) \{\s*recheckAgain = false;\s*"
        r"scheduleCurrentProjectRecheck\(\);\s*\}",
        source,
    ), "读在途时记下的那一笔，必须在读落定后（壳层没重置过）紧接着再排一次核对"
    # 账号变化 / 壳层卸载时把记下的那一笔也清掉。
    assert "recheckAgain = false;" in source[source.index("export function resetCurrentProjectSync(") :]
    # 门控监听 visibilitychange（变为 visible）与 window 的 focus，触发时隔一会儿核对一次。
    gate = _read(GATE)
    assert "document.addEventListener('visibilitychange', onReturn);" in gate
    assert "window.addEventListener('focus', onReturn);" in gate
    assert "if (document.visibilityState === 'visible') scheduleCurrentProjectRecheck();" in gate


def test_view_sync_is_dropped_or_skipped_when_superseded() -> None:
    """显式切换进行中视图同步直接丢弃；队列里的视图请求轮到自己时调用方已不显示那个项目就跳过；用户请求不跳过。"""
    source = _read(SYNC_MODULE)
    assert (
        "if (switching && switching.target !== project.id) return Promise.resolve({ status: 'skipped' });" in source
    )
    assert (
        "job.kind === 'view' && (!job.stillShown() || (switching && switching.target !== job.project.id))"
        in source
    )
    # 「页面是否仍显示该项目」由调用方以回调交进来，模块不自己读路由。
    assert re.search(r"export function syncCurrentProject\(\s*project: ProjectRef,\s*stillShown: \(\) => boolean,?\s*\)", source)
    assert "displayedProjectId" not in source
    # 排队中的同一项目换成最新调用方的判定：更早那次重校验已作废，不能让共用请求的那一次被它拖成跳过。
    assert re.search(r"if \(latest !== inFlight\) \{\s*latest\.stillShown = stillShown;\s*if \(kind === 'user'\) latest\.kind = 'user';", source)


def test_switch_project_realigns_or_rolls_back_when_abandoned_or_failed() -> None:
    """切换等待期间人导航走了 → 不跳转，先通知对齐订阅者，一个订阅者都没有才回滚到出发项目；
    「切换进行中」必须先清掉、再对齐。"""
    source = _read(SYNC_MODULE)
    assert "export type ProjectSwitchResult" in source
    body = source[source.index("export async function switchProject(") :]
    # 出发项目：调用方显式给的 origin（顶栏切换器只在门控就绪时传），没给取本标签页的认知值。
    assert "const origin = plan.origin ?? knownId;" in body
    assert "origin?: string;" in source
    assert "switching = { target: target.id };" in body
    # 成功且等待期间人没导航走才跳转；「有没有导航走」由调用方判断（模块不读路由）。
    assert "stayed: () => boolean;" in source
    assert re.search(r"if \(plan\.stayed\(\)\) \{\s*outcome = 'done';\s*plan\.go\(\);", body)
    assert "const moved = !plan.stayed();" in body
    assert "currentPath" not in source and "displayedProjectId" not in body
    # 等待期间账号变化（或壳层卸载）：select 是按上一个账号的会话处理成功的，不能当作本账号的切换结果——不跳转（不调用 go()，
    # 也就不把旧账号视角的项目快照写回刚清空的缓存），按「失败且人已离开」交回调用方（不提示）。判定与 finally 里的是同一个，且在 go() 之前。
    settled_at = body.index("const result = await enqueue(target, 'user', ALWAYS);")
    stale_account_at = body.index("if (startedEpoch !== epoch) {")
    assert re.search(
        r"const result = await enqueue\(target, 'user', ALWAYS\);\s*(?://[^\n]*\n\s*)*"
        r"if \(startedEpoch !== epoch\) \{\s*outcome = 'failed';\s*"
        r"return \{ outcome, moved: true, error: undefined \};\s*\}",
        body,
    ), "select 落定后先看代数：等待期间账号变了就不跳转，按失败（人已离开）交回"
    assert settled_at < stale_account_at < body.index("if (plan.stayed()) {"), "账号变化的判定必须在 go() 之前"
    tail = body[body.index("} finally {") :]
    assert (
        tail.index("switching = null;") < tail.index("notifyAlign();")
    ), "「切换进行中」必须先清掉、再对齐，否则补发的视图同步又会被丢弃"
    assert "if (!unmounted && (outcome === 'abandoned' || outcome === 'failed')) notifyAlign();" in tail
    # 等待期间壳层卸载 / 账号变化了就不再对齐 / 回滚：免得拿不到会话还发一条写。
    assert "const unmounted = startedEpoch !== epoch;" in tail
    # 一个对齐订阅者都没有（已离开项目层，或门控还在加载 / 显示不可用页）→ 回滚到出发项目（用户请求，不跳过）；
    # 出发项目未知或就是目标时无从 / 不必回滚。
    assert (
        "if (!unmounted && outcome === 'abandoned' && alignListeners.size === 0 && origin !== null && origin !== target.id) {"
        in tail
    )
    assert re.search(
        r"void enqueue\(\{ id: origin, name: getCachedProject\(origin\)\?\.name \?\? origin \}, 'user', ALWAYS\);", tail
    )
    # 对齐经订阅回调：门控在项目就绪且未归档期间订阅，回调里为当前项目做一次视图同步，且订阅仍有效、路由仍显示该项目
    # 才发——只有服务端确认可用的项目才会被同步，已归档 / 无权访问的不会被误发。
    gate = _read(GATE)
    assert re.search(
        r"const current = state\.project;\s*if \(state\.status !== 'ready' \|\| !current\) return;\s*"
        r"let subscribed = true;\s*"
        r"const stillShown = \(\) => subscribed && projectOfRoute\(currentPath\(\)\) === current\.id;\s*"
        r"const unsubscribe = onProjectAlign\(\(\) => void syncCurrentProject\(current, stillShown\)\);\s*"
        r"return \(\) => \{\s*subscribed = false;\s*unsubscribe\(\);\s*\};",
        gate,
    )


def test_gate_syncs_only_active_projects_and_revalidates_only_on_its_own_route() -> None:
    source = _read(GATE)
    # 已归档项目不同步：服务端对它返回 400 project_archived，门控照常渲染它的详情（WHTEST-758，写操作由服务端拒绝）；轮到自己时页面还得显示着它（!stale()）。
    assert re.search(r"project\.status !== 'archived'\) void syncCurrentProject\(project, \(\) => !stale\(\)\);", source)
    # 历史导航时门控订阅的路径会先于壳层解析出的 projectId 更新一帧：只在地址仍落在该项目上时才重校验，
    # 且请求返回后复核——否则离开项目层的那一帧会拿旧项目去重校验，并据此把服务端当前项目改回去。
    assert re.search(r"projectOfRoute\(path\) === projectId \? path : null", source)
    assert "projectOfRoute(currentPath()) !== projectId" in source
    # 门控只从 router.ts 取路径归一化，不 import 整张路由表（路由表登记着页面组件，页面组件的导入链会绕回门控）。
    assert "from '../routes'" not in source


def test_gate_maps_403_to_a_forbidden_state_without_retry() -> None:
    """门控：404 仍是不存在；403（缺 project.view / 角色已不存在）是无权访问，不提供重试；其余才是可重试的加载失败。
    dev_ui（D31）合并后不可用页的「重新加载」渲染为 antd Button 组件，行为不变（仍只属于 error 态）。
    """
    source = _read(GATE)
    assert "err.status === 404" in source and "status: 'not_found'" in source
    assert "err.status === 403" in source and "status: 'forbidden'" in source
    page = source[source.index("function ProjectUnavailablePage") :]
    assert re.search(r"status === 'error' \? \(\s*<Button[^>]*onClick=\{onRetry\}", page), "「重新加载」只能属于 error"
    # 三种不可用态都有各自的双语文案；已归档不是不可用态：门控照常渲染它的详情（WHTEST-758）。
    for key in ("projectForbidden", "projectNotFound", "projectLoadFailed"):
        _assert_bilingual_copy(key)


def test_gate_treats_mismatched_detail_as_not_found() -> None:
    """详情接口返回的项目 id 与请求的不一致（服务端把标识 overview / options 的项目的详情请求交给了静态接口）
    → 按不存在处理并清掉该项目的缓存：不把别的数据当成项目渲染出来，也不触发同步。"""
    source = _read(GATE)
    load = source[source.index("const load = useCallback(async () => {") :]
    load = load[: load.index("}, [projectId]);")]
    mismatch_at = load.index("if (project.id !== projectId) {")
    assert re.search(
        r"if \(project\.id !== projectId\) \{\s*dropCachedProject\(projectId\);\s*"
        r"setState\(\(current\) => \(current\.projectId === projectId \? \{ projectId, status: 'not_found', project: null \} : current\)\);\s*"
        r"return;\s*\}",
        load,
    )
    # 不一致的分支在写缓存与视图同步之前。
    assert mismatch_at < load.index("cacheProjects([project]);")
    assert mismatch_at < load.index("syncCurrentProject(")


def test_gate_unmount_invalidates_in_flight_loads_and_resets_the_sync_module() -> None:
    """壳层卸载（登出；换账号时按账号 id 重新挂载）时：在途的详情请求作废（它带的是上一个账号的会话，晚到的结果
    不能再写进缓存、不能再触发同步），并整体重置同步模块。"""
    source = _read(GATE)
    assert re.search(
        r"useEffect\(\s*\(\) => \(\) => \{\s*ticketRef\.current \+= 1;\s*resetCurrentProjectSync\(\);\s*\},\s*\[\],?\s*\);",
        source,
    )
    # 换账号被 /auth/me 发现的那一拍：缓存已清空、新会话已写入，但按账号 id 重挂的提交在下一个调度宏任务——这一拍里落定的详情响应
    # 是旧账号会话下处理出来的（票据没变、路由没变）。所以发请求前记下项目缓存的代数，落定时代数变了就作废：不写缓存、不改状态、不触发同步。
    assert "const generation = projectCacheGeneration();" in source
    assert re.search(
        r"const generation = projectCacheGeneration\(\);\s*(?://[^\n]*\n\s*)*"
        r"const stale = \(\) =>\s*ticket !== ticketRef\.current \|\|\s*projectOfRoute\(currentPath\(\)\) !== projectId \|\|\s*"
        r"generation !== projectCacheGeneration\(\);",
        source,
    ), "stale() 必须带上「项目缓存的代数变了」这一条"
    load = source[source.index("const load = useCallback(async () => {") :]
    load = load[: load.index("}, [projectId]);")]
    request_at = load.index("await apiRequest<unknown>(")
    assert load.index("const generation = projectCacheGeneration();") < request_at, "代数必须在发请求之前记下"
    for later in ("cacheProjects([project]);", "syncCurrentProject(", "dropCachedProject(projectId);"):
        assert load.index("if (stale()) return;") < load.index(later), later
    assert "import { cacheProjects, dropCachedProject, getCachedProject, projectCacheGeneration } from './projectCache';" in source


def test_project_cache_generation_advances_only_on_clear() -> None:
    """项目缓存带一个代数：clearProjectCache() 每清一次加一，由读取函数交给门控在发详情请求前记下；写入 / 读取 / 移除单个项目不改代数。
    模块保持零运行时依赖（AuthProvider 的清理钩子挂在它上面）。"""
    cache = _read(CACHE_MODULE)
    assert _runtime_imports(CACHE_MODULE) == [], "projectCache 必须是零依赖模块"
    assert "let generation = 0;" in cache
    assert re.search(
        r"export function clearProjectCache\(\): void \{\s*projectCache\.clear\(\);\s*generation \+= 1;\s*\}", cache
    ), "清空缓存时代数加一"
    assert re.search(r"export function projectCacheGeneration\(\): number \{\s*return generation;\s*\}", cache)
    for name in ("cacheProjects", "getCachedProject", "dropCachedProject"):
        body = cache[cache.index(f"export function {name}(") :]
        body = body[: body.index("\n}\n")]
        assert "generation" not in body, f"{name} 不得改代数"


def test_switcher_switches_only_after_a_successful_sync() -> None:
    """切换器：select 失败不得继续——不广播、不跳转，留在当前项目并在下拉里给出双语原因。"""
    source = _read(SWITCHER)
    choose = source[source.index("const choose = async") :]
    choose = choose[: choose.index("\n  };")]
    assert "await switchProject(target, {" in choose
    # 跳转只发生在 go() 里：模块只在成功且等待期间人没导航走时才调用它。
    assert choose.count("navigate(") == 1 and re.search(r"go: \(\) => \{[^}]*navigate\(", choose)
    # 等待期间人有没有导航走由切换器判断；出发项目只在门控就绪时才传（已归档 / 无权访问 / 不存在的页面上服务端会拒绝 select）。
    assert "const fromPath = currentPath();" in choose
    assert "stayed: () => currentPath() === fromPath," in choose
    assert "origin: status === 'ready' && project ? project.id : undefined," in choose
    assert re.search(
        r"if \(result\.outcome === 'failed' && !result\.moved\) \{\s*(?://[^\n]*\n\s*)?"
        r"setSwitchError\(describeError\(result\.error, language\)\);",
        choose,
    )
    assert ".catch(() => undefined)" not in source, "不得再静默吞掉 select 失败"
    assert "role=\"alert\"" in source
    _assert_bilingual_copy("projectSwitchFailed")
    # 卸载后在途的下拉列表请求作废：晚到的响应是上一个账号看到的项目，不能再写进项目缓存。
    assert re.search(r"useEffect\(\s*\(\) => \(\) => \{\s*ticketRef\.current \+= 1;\s*\},\s*\[\],?\s*\);", source)


def test_enter_navigates_only_from_the_switch_plan() -> None:
    """「进入」：跳转同样只在 go() 里；失败且人没离开才提示；出发项目不由页面传（模块取本标签页的认知值）。
    已归档项目例外（WHTEST-758）：服务端拒绝 select（400 project_archived），不经 switchProject、直接落概览。"""
    source = _read(ENTER_PAGE)
    enter = source[source.index("const enterProject = async") :]
    enter = enter[: enter.index("\n  };")]
    assert "const fromPath = currentPath();" in enter
    assert re.search(
        r"if \(project\.status === 'archived'\) \{\s*cacheProjects\(\[project\]\);\s*"
        r"navigate\(projectPath\(project\.id, 'project-overview'\)\);\s*return;\s*\}",
        enter,
    ), "已归档项目必须直接落概览，不经 switchProject"
    assert re.search(r"await switchProject\(project, \{\s*stayed: \(\) => currentPath\(\) === fromPath,\s*go: \(\) => \{", enter)
    assert "origin" not in enter
    # 两处跳转：已归档分支一处、go() 里一处；go() 里的跳转仍只在切换成功后发生。
    assert enter.count("navigate(") == 2 and re.search(r"go: \(\) => \{[^}]*navigate\(", enter)
    assert re.search(
        r"if \(result\.outcome === 'failed' && !result\.moved\) notify\(describeError\(result\.error, language\), 'error'\)",
        enter,
    )


def test_projects_page_notes_the_listed_current_project_into_the_known_value() -> None:
    """回滚的出发项目取本标签页最新的认知：项目管理页每次拿到列表就把列表里的 currentProjectId 交给模块记入认知
    （认知也可能比列表旧：归档当前项目后列表重拉过）。放在 effect 里——卸载后晚到的列表响应不再触发渲染，也就不会写认知。"""
    source = _read(SYNC_MODULE)
    assert re.search(
        r"export function noteServerCurrentProject\(id: string\): void \{\s*if \(id\) knownId = id;\s*\}", source
    ), "noteServerCurrentProject 只做一件事：非空就记入认知"
    page = _read(ENTER_PAGE)
    assert re.search(
        r"useEffect\(\(\) => \{\s*noteServerCurrentProject\(data\?\.currentProjectId \?\? ''\);\s*\}, \[data\]\);", page
    ), "项目管理页必须每次拿到列表（data 变化）就把 currentProjectId 记入认知"
    # 卸载后在途的列表请求作废：晚到的响应不再写认知、不再写项目缓存。
    api = _read("pages/projects/ProjectsPage.api.ts")
    assert re.search(
        r"export function useProjectsList\([\s\S]*useEffect\(\s*\(\) => \(\) => \{\s*ticketRef\.current \+= 1;\s*\},\s*\[\],?\s*\);",
        api,
    )


def test_enter_ignores_further_clicks_while_one_switch_is_in_flight() -> None:
    """项目管理页连点两行的「进入」：一次在途期间再点别的行根本不进入、不动 actingId——否则第二个调用拿到 busy
    立即返回，它的 finally 会让前一行的按钮在请求落定前被重新启用。与顶栏切换器同一个做法（ref，同一帧内的连点都读得到）。"""
    page = _read(ENTER_PAGE)
    enter = page[page.index("const enterProject = async") :]
    enter = enter[: enter.index("\n  };")]
    assert "const enteringRef = useRef(false);" in page
    assert re.search(
        r"const enterProject = async \(project: Project\) => \{\s*"
        r"if \(enteringRef\.current\) return;\s*enteringRef\.current = true;\s*setActingId\(project\.id\);",
        enter,
    ), "在途期间的再次点击必须在 setActingId 之前就返回"
    assert re.search(r"\} finally \{\s*enteringRef\.current = false;\s*setActingId\(null\);", enter)
    switcher = _read(SWITCHER)
    assert "const switchingRef = useRef(false);" in switcher
    assert re.search(r"const choose = async \(target: Project\) => \{\s*if \(switchingRef\.current\) return;", switcher)


def test_account_change_clears_account_scoped_state() -> None:
    """换账号：AuthProvider 在登出、会话失效、/auth/me 返回另一个账号、登录写入另一个账号的会话四处都清账号级状态
    （对话流 → 项目缓存 → 已登记的模块级状态），且在写入新会话之前；项目层门控以账号 id 为 key 重新挂载。"""
    scope = _read(ACCOUNT_SCOPE_MODULE)
    assert _runtime_imports(ACCOUNT_SCOPE_MODULE) == [], "accountScope 必须是零依赖模块"
    assert "export function onAccountCleared(reset: Reset): () => void {" in scope
    assert "export function clearAccountScopedState(): void {" in scope

    auth = _read(AUTH_PROVIDER)
    assert re.search(
        r"function resetAccountScopedState\(\): void \{\s*"
        r"chatStreamStore\.resetAll\(\);\s*clearProjectCache\(\);\s*clearAccountScopedState\(\);\s*\}",
        auth,
    ), "账号级状态的清理收口在一个函数里：对话流 → 项目缓存 → 已登记的模块级状态"
    # 三处调用：/auth/me 发现账号变了（在写入新会话之前；拿什么当基准见
    # test_refresh_session_detects_an_account_change_against_the_in_memory_session）、401、登出。
    assert (
        "if (next.userId !== owner.userId || next.tenantId !== owner.tenantId) resetAccountScopedState();\n"
        "      setSession(next);" in auth
    )
    # 登录路径（login / ssoLogin 经 persistSession 写入新会话）与 refreshSession 对称：本地已有的会话标记与新会话不是同一个账号，
    # 或标记已缺失（refreshSession 的「本地会话标记缺失」分支不清状态，之后换账号登录就只剩这一处能清）→ 先清再写。
    # persistSession 是空依赖的 useCallback：读的是存储里的最新标记（getStoredSession()），不是闭包里的 state，没有过期闭包。
    assert re.search(
        r"const persistSession = useCallback\(\(next: ApiSession, rememberMe: boolean\) => \{\s*(?://[^\n]*\n\s*)*"
        r"const stored = getStoredSession\(\);\s*"
        r"if \(!stored \|\| stored\.userId !== next\.userId \|\| stored\.tenantId !== next\.tenantId\) resetAccountScopedState\(\);\s*"
        r"setSession\(next\);\s*setUser\(toAuthUser\(next\)\);\s*saveStoredSession\(next, rememberMe\);\s*\}, \[\]\);",
        auth,
    ), "persistSession 必须在写入新会话之前按本地会话标记补一次账号级清理，并保持空依赖"
    assert auth.count("persistSession(data.session") == 2, "login 与 ssoLogin 都经 persistSession 写入会话"
    assert auth.count("resetAccountScopedState();") == 4, "登出、401、/auth/me 换账号、登录换账号四处都要清"
    assert "clearProjectCache();" not in auth.replace("clearProjectCache();\n  clearAccountScopedState();", ""), (
        "项目缓存只在 resetAccountScopedState 里清，不另起一份"
    )
    # AuthProvider 只能依赖零依赖模块：持有账号级状态的模块，导入链会绕回 AuthProvider。
    assert "host/ProjectLayer" not in auth and "./ProjectLayer" not in auth
    assert "currentProjectSync" not in auth

    # 同步模块加载时登记自己的重置；门控卸载时也整体重置。
    assert "onAccountCleared(resetCurrentProjectSync);" in _read(SYNC_MODULE)
    shell = _read("host/AppShell.tsx")
    # 登录账号 id 与项目 id 一起经叶子上下文交给项目层模块（当前版本偏好按「用户 × 项目」记），叶子模块与页面不必 import AuthProvider。
    # dev_ui（D31）合并后 AppShell 的这段 JSX 是 prettier 多行形态：按属性匹配、不锁排版。
    assert re.search(
        r"<ProjectLayerProvider\s+key=\{user\?\.id \?\? ['\"]['\"]\}\s+projectId=\{projectId\}\s+userId=\{user\?\.id \?\? null\}\s*>",
        shell,
    ), "ProjectLayerProvider 必须以登录账号 id 为 key 重挂"


def test_refresh_session_detects_an_account_change_against_the_in_memory_session() -> None:
    """换账号的判定基准是内存里的会话，不只是存储里的标记（WHTEST-485）。

    账号级状态（对话流、项目缓存、当前项目认知）属于内存里当前会话的账号。另一个窗口勾着「记住我」登录时，两边共享的 localStorage
    标记已经被它换成新账号，本页内存里还是旧账号：只拿 ``/auth/me`` 的结果跟标记比会判成「没换账号」而不清缓存，随后 user 换成
    新账号、门控按新账号 id 重挂，``initialState`` 读到的是旧账号看到的项目快照——先按它渲染就绪，详情返回 403 / 404 才切不可用页。
    """
    auth = _read(AUTH_PROVIDER)
    # 内存里的会话记在 ref 里：写会话的回调都是空依赖的 useCallback，读不到 state。
    declared = "const [session, setSession] = useState<ApiSession | null>(() => getStoredSession());"
    tracked = "const sessionRef = useRef<ApiSession | null>(session);\n  sessionRef.current = session;"
    assert declared in auth, "AuthProvider 的会话 state 的声明变了，同步这里的约定"
    assert tracked in auth, "内存里的当前会话必须记在 ref 里（sessionRef），换账号的判定才有基准"
    assert auth.index(declared) < auth.index(tracked), "sessionRef 跟着会话 state 走，声明在它之后"

    refresh = auth[auth.index("const refreshSession = useCallback(async () => {") : auth.index("const login = useCallback(")]
    assert re.search(
        r"const next: ApiSession = \{ \.\.\.stored, \.\.\.me, sessionId: stored\.sessionId \};\s*(?://[^\n]*\n\s*)*"
        r"const owner = sessionRef\.current \?\? stored;\s*(?://[^\n]*\n\s*)*"
        r"if \(next\.userId !== owner\.userId \|\| next\.tenantId !== owner\.tenantId\) resetAccountScopedState\(\);\s*"
        r"setSession\(next\);",
        refresh,
    ), (
        "refreshSession 必须拿 /auth/me 的结果跟内存里的会话比（内存里没有会话时才是存储里的标记），"
        "换了账号就先清账号级状态、再写入新会话"
    )
    # 只比存储里的标记的旧写法不得回来：标记可能已经被另一个窗口换成新账号。
    assert "next.userId !== stored.userId" not in refresh


def test_sync_module_is_a_leaf_module() -> None:
    """同步模块不 import 页面 / 路由模块（纯 type import 除外）：页面与路由上的事实由调用方以回调交进来。"""
    imports = set(_runtime_imports(SYNC_MODULE))
    assert imports == {"../lib/api", "./accountScope", "./projectCache", "./projectEvents"}, imports
    assert "import type { Project } from '../pages/projects/ProjectsPage.types';" in _read(SYNC_MODULE)


def test_cache_helpers_come_only_from_project_cache() -> None:
    """缓存函数只从 host/projectCache.ts 出：门控不再转出，页面模块与切换器直接引缓存模块（循环依赖，WHTEST-497）。"""
    gate = _read(GATE)
    assert "export { cacheProjects, dropCachedProject };" not in gate
    assert "export { cacheProjects" not in gate and "export { dropCachedProject" not in gate
    for rel in ("pages/projects/ProjectsPage.api.ts", ENTER_PAGE):
        source = _read(rel)
        assert "host/ProjectLayer" not in source, f"{rel} 不得依赖项目层壳模块"
        assert re.search(r"import \{[^}]*\bcacheProjects\b[^}]*\} from '\.\./\.\./host/projectCache';", source), rel
    assert "import { cacheProjects, dropCachedProject } from '../../host/projectCache';" in _read(ENTER_PAGE)
    switcher = _read(SWITCHER)
    assert "import { cacheProjects } from './projectCache';" in switcher
    assert "import { useProjectLayer } from './ProjectLayer';" in switcher
    assert _runtime_imports(CACHE_MODULE) == [], "projectCache 必须是零依赖模块"


def test_project_change_event_lives_in_a_leaf_module() -> None:
    """「当前项目变化事件」挪到零依赖模块；pages/projects/ProjectsPage.api.ts 原样转出，既有调用方不用改。"""
    assert _runtime_imports(EVENTS_MODULE) == [], "projectEvents 必须是零依赖模块"
    for name in ("PROJECT_CHANGED_EVENT", "notifyProjectChanged", "subscribeProjectChanged", "ProjectChangedDetail"):
        assert f"export function {name}" in _read(EVENTS_MODULE) or f"export const {name}" in _read(EVENTS_MODULE) or f"export interface {name}" in _read(EVENTS_MODULE)
    api = _read("pages/projects/ProjectsPage.api.ts")
    assert "} from '../../host/projectEvents';" in api
    assert "const PROJECT_CHANGED_EVENT" not in api and "function notifyProjectChanged" not in api


def _exported(name: str, source: str, leaf: str) -> bool:
    """名字由本模块直接导出，或从叶子模块原样转出（``export { … } from '<leaf>'``）。"""
    direct = f"export const {name}" in source or f"export function {name}" in source
    reexported = re.search(rf"export \{{[^}}]*\b{name}\b[^}}]*\}} from '{re.escape(leaf)}';", source)
    return direct or reexported is not None


def test_overview_page_does_not_import_the_route_table() -> None:
    """项目概览页与路由表互相引用是个环：模块中文名与站内路径模板放进零依赖的叶子模块，两边都从它取；
    页头标题走宿主词典（routeLabel + 叶子的 projectModuleLabel），页面里不另写一份「项目概览 / Overview」。"""
    overview = "pages/project/overview/OverviewPage.tsx"
    assert "projectRoutes" not in _read(overview)
    assert "import { projectModuleLabel } from '../../../projectRouteMeta';" in _read(overview)
    assert "routeLabel(language, moduleId, projectModuleLabel(moduleId))" in _read(overview)
    meta = _read("projectRouteMeta.ts")
    assert _runtime_imports("projectRouteMeta.ts") == [], "projectRouteMeta 必须是零依赖模块"
    assert re.search(r"export const PROJECT_MODULE_LABELS = \{\s*'project-overview': '项目概览',", meta)
    routes = _read("projectRoutes.ts")
    assert re.search(r"import \{[^}]*\bPROJECT_MODULE_LABELS\b[^}]*\} from '\./projectRouteMeta';", routes)
    assert "label: PROJECT_MODULE_LABELS['project-overview']," in routes
    # 路由表对外的名字与导出一个都不变：留在表里的直接导出，挪进叶子的从叶子原样转出。
    for name in (
        "PROJECT_ROUTES",
        "PROJECT_MODULE_IDS",
        "PROJECTS_PATH",
        "PROJECT_ROUTE_BY_ID",
        "matchProjectRoute",
        "projectPath",
        "PROJECT_NAV_GROUPS",
    ):
        assert _exported(name, routes, "./projectRouteMeta"), name


def test_project_pages_take_context_and_paths_from_leaf_modules() -> None:
    """页面模块不 import 门控与路由表（门控依赖路由表、路由表登记页面组件，循环依赖，WHTEST-497）。

    门控的 context 在 ``host/projectLayerContext.ts``（运行时只依赖 react），模块路径在 ``projectRouteMeta.ts``；
    门控 ``host/ProjectLayer.tsx`` 与路由表 ``projectRoutes.ts`` 原样转出，既有调用方不必改；``pages/**`` 里
    没有任何模块回头 import 这两个会绕回来的模块。
    """
    context = "host/projectLayerContext.ts"
    source = _read(context)
    assert _runtime_imports(context) == ["react"], "projectLayerContext 的运行时依赖只能有 react"
    for name in ("ProjectLayerStatus", "ProjectLayerValue", "ProjectLayerContext", "useProjectLayer"):
        assert re.search(rf"export (?:type|const|interface|function) {name}\b", source), name

    gate = _read(GATE)
    assert "} from './projectLayerContext';" in gate
    assert re.search(r"^export \{ useProjectLayer \};$", gate, re.MULTILINE), "门控必须原样转出 useProjectLayer"
    assert re.search(
        r"^export type \{[^}]*\bProjectLayerStatus\b[^}]*\bProjectLayerValue\b[^}]*\};$", gate, re.MULTILINE
    )
    assert not re.search(r"\bcreateContext\s*[<(]", gate), "context 的创建（createContext 调用）只在叶子模块"

    meta = _read("projectRouteMeta.ts")
    assert "export const PROJECT_MODULE_PATHS = {" in meta
    assert "export type ProjectModuleId = keyof typeof PROJECT_MODULE_PATHS;" in meta
    for name in ("PROJECT_MODULE_IDS", "PROJECTS_PATH", "projectPath", "moduleSegment"):
        assert f"export const {name}" in meta or f"export function {name}" in meta, name
    routes = _read("projectRoutes.ts")
    assert "path: PROJECT_MODULE_PATHS['project-secrets']," in routes
    assert "export function projectPath(" not in routes and "export const PROJECTS_PATH" not in routes
    assert "export type { ProjectModuleId } from './projectRouteMeta';" in routes

    offenders = sorted(
        path.relative_to(WEB_SRC).as_posix()
        for path in (WEB_SRC / "pages").rglob("*")
        if path.suffix in {".ts", ".tsx"}
        and re.search(r"from '[^']*/(?:ProjectLayer|projectRoutes)'", path.read_text(encoding="utf-8"))
    )
    assert offenders == [], offenders
    for rel in (
        "pages/project/secrets/SecretsPage.tsx",
        "pages/project/secrets/SecretsPage.dialogs.tsx",
        "pages/project/versions/VersionsPage.tsx",
    ):
        assert "import { useProjectLayer } from '../../../host/projectLayerContext';" in _read(rel), rel
    assert "import { projectPath } from '../../../projectRouteMeta';" in _read(
        "pages/project/secrets/SecretsPage.parts.tsx"
    )
    assert "import { projectPath } from '../../projectRouteMeta';" in _read(ENTER_PAGE)


def test_version_list_store_takes_the_gate_context_from_the_leaf_module() -> None:
    """版本列表的共享 store（``host/versionContext.ts`` 接线、零依赖的 ``host/versionStore.ts`` 持有规定）
    被版本控制页 import，又被顶栏版本切换器共用。

    它取当前项目只能经叶子模块 ``projectLayerContext``——import 门控 ``host/ProjectLayer`` 就成环（门控依赖路由表，
    路由表登记着页面组件，页面又 import 本模块）；接口只走 ``pages/project/shared/api.ts``，不另拼路径。
    缓存是账号级状态（上一个登录用户看到的项目版本），必须在 ``accountScope`` 登记清理；版本状态文案 ``versionStatus``
    在宿主词典里 zh / en 各一份（页面与切换器共用）。
    ``versionStore.ts`` 没有运行时依赖（apps/web/tests/versionStore.test.ts 在 node 里直接驱动它）；
    写成功事件的监听按路径排除三个与版本列表无关的 POST 的规定在这里。
    ``load(projectId, again)``：只有主动刷新（``refresh()``）与写成功后的重拉带 ``again``、要求在途请求落定后补拉一次；
    消费者挂载只订阅在途的那一次——切换器与版本页同时挂载不多发 GET /versions。
    """
    store = "host/versionContext.ts"
    assert _runtime_imports(store) == [
        "react",
        "../lib/api",
        "../pages/project/shared/api",
        "./accountScope",
        "./projectLayerContext",
        "./versionPreference",
        "./versionStore",
    ]
    source = _read(store)
    assert "import { useProjectLayer } from './projectLayerContext';" in source
    assert "onAccountCleared(" in source
    assert "createVersionStore({" in source and "projectConfigApi.listVersions(projectId)" in source
    # 对外仍从 versionContext 取 affectsVersionList（切换器等消费者不必改 import）。
    assert "export { affectsVersionList } from './versionStore';" in source
    # 主动刷新带 again；挂载只订阅在途的那一次。
    assert "if (projectId) void store.load(projectId, true);" in source, "refresh() 必须要求补拉"
    assert "void store.load(projectId);\n" in source, "消费者挂载不得要求补拉（切换器与页面同时挂载只发一次请求）"
    rules = "host/versionStore.ts"
    assert _runtime_imports(rules) == [], "versionStore 必须零运行时依赖，才能被 node:test 直接驱动"
    rules_source = _read(rules)
    assert "export function affectsVersionList(path: string, projectId: string): boolean {" in rules_source
    # 写成功事件的监听按路径排除三个与版本列表无关的 POST（两个只读出网读 + 门控的视图同步）。
    assert "'/anchors'" in rules_source and "'/repos/refs'" in rules_source and "'/select'" in rules_source
    # 后台刷新失败不再静默：快照带 stale（有行）与 refreshing（进行态）；只读 versions / loading / failed 的消费者不受影响。
    assert "stale: entry.lastFailed" in rules_source and "refreshing: entry.inflight !== null" in rules_source
    # stale 只在「有行且最近一次重拉失败」时为真：手里没有可显示的行（从没成功过，或上次成功的结果是空的）时重拉失败按失败态，
    # 页面不会同时出现「可能不是最新」与空态。
    assert "if (entry.data?.length) {" in rules_source
    # 在途合并的规则：带 again 才记「再拉一次」；写成功后的去抖重拉带 again。
    assert "function load(projectId: string, again = false): Promise<void> {" in rules_source
    assert "if (entry.inflight) {\n      if (again) entry.again = true;\n      return entry.inflight;\n    }" in rules_source
    assert "void load(projectId, true);" in rules_source
    # 待触发的去抖重拉被摘掉时若还有请求在途，记成 again：挂载订阅在途请求、使用者瞬时归零再回来，都不丢写后的那次补拉。
    assert "if (entry.inflight) entry.again = true;" in rules_source
    # 快照区分「空且成功过」与「从没成功过」：失败态下切换器仍给「新建版本」入口。
    assert "const lastSuccessEmpty = entry.data !== null;" in rules_source
    assert "lastSuccessEmpty: snapshot.lastSuccessEmpty," in source
    _assert_bilingual_copy("versionStatus")


def test_current_version_preference_is_per_user_and_project_without_the_auth_provider() -> None:
    """版本范围是「用户 × 项目」的浏览器本地视图偏好，不写服务端。

    账号 id 取自叶子上下文 ``projectLayerContext``（壳层放进 ``ProjectLayerValue.userId``）：``versionContext`` 与切换器
    都不 import ``host/AuthProvider``——它的导入链经 ``pages/ChatStreamStore`` 绕回壳层桶文件，import 它就把项目层模块拖进
    main 既有的桶文件环。切换版本范围不得发任何请求：``setCurrent`` / ``setAllVersions`` 只写 localStorage；范围与生效版本的
    解析规则是纯函数，与 localStorage 镜像、失效 id 的条件落库（``pinCurrentFallback``：换成「全部版本」的 ``ALL_VERSIONS``，
    默认值不落库）一起放在零依赖的叶子 ``host/versionPreference.ts``（apps/web/tests/versionPreference.test.ts 直接驱动），
    ``useCurrentVersion`` 的 React 接线在 ``host/versionContext.ts``。
    """
    context = _read("host/projectLayerContext.ts")
    assert "userId: string | null;" in context and "userId: null," in context
    assert _runtime_imports("host/projectLayerContext.ts") == ["react"]
    preference = "host/versionPreference.ts"
    assert _runtime_imports(preference) == [], "versionPreference 必须零运行时依赖，才能被 node:test 直接驱动"
    leaf = _read(preference)
    for name in (
        "export const VERSION_PREFERENCE_KEY = 'wharttest.project.version.v2';",
        "export const ALL_VERSIONS = '*';",
        "export function versionPreferenceKey(",
        "export function parseVersionPreferences(",
        "export function resolveCurrentVersion(",
        "export function resolveVersionScope(",
        "export function withPreference(raw: string | null, key: string, versionId: string): VersionPreferences {",
        "export function pinCurrentFallback(key: string, observedId: string | null, fallbackId: string): boolean {",
        "export function storedVersionState(versions: readonly Version[], storedId: string | null): StoredVersionState {",
        "export function createMissingVersionVerifier(): MissingVersionVerifier {",
    ):
        assert name in leaf, name
    assert "return `${userId ?? ''}:${projectId ?? ''}`;" in leaf
    # 跨标签页同步：storage 事件只在其它标签页改动时触发，重读整张表。
    assert "window.addEventListener('storage'," in leaf
    # WHTEST-569b：写入在同一个同步块里「重读 localStorage 的最新整表 → 只改这一个键 → 写回」（withPreference），
    # 不以可能过期的内存镜像为基准（会把别的标签页刚写的项写丢）。
    assert "return { ...parseVersionPreferences(raw), [key]: versionId };" in leaf
    assert (
        "next = withPreference(localStorage.getItem(VERSION_PREFERENCE_KEY), key, versionId);\n"
        "    localStorage.setItem(VERSION_PREFERENCE_KEY, JSON.stringify(next));"
    ) in leaf.replace("\r\n", "\n"), "写入必须以重读到的最新整表为基准"
    assert "{ ...preferencesSnapshot(), [key]: versionId }" in leaf and "next ?? { ...preferencesSnapshot(), [key]: versionId }" in leaf, (
        "只有 storage 不可用时才退回镜像"
    )
    # 写 localStorage 的只有两处：用户显式切换（writePreference）与回落值的条件落库（pinCurrentFallback）。
    assert leaf.count("localStorage.setItem(") == 2, "只有 writePreference 与 pinCurrentFallback 写 localStorage"
    # WHTEST-592 + 569a：回落值条件落库——同一个同步块里重读最新整表，这个键仍是本页看到的那个失效值（或仍没存过）才换成回落值；
    # 别的标签页刚改过这个键就不动（写回会覆盖它刚选的版本）。不落库的话「当前」会一直跟着最新的未归档版本走，
    # 从没选过的用户新建版本时被新版本抢走。
    pin = leaf.split("export function pinCurrentFallback(", 1)[1].split("\n}", 1)[0].replace("\r\n", "\n")
    assert (
        "const latest = parseVersionPreferences(localStorage.getItem(VERSION_PREFERENCE_KEY));\n"
        "    if ((latest[key] ?? null) !== observedId) return false;\n"
        "    next = { ...latest, [key]: fallbackId };\n"
        "    localStorage.setItem(VERSION_PREFERENCE_KEY, JSON.stringify(next));"
    ) in pin, "回落值以重读到的最新整表为基准，核对不过就一行不写"
    assert "if ((preferencesSnapshot()[key] ?? null) !== observedId) return false;" in pin, "storage 不可用时按镜像核对"
    # 失效只剩「已被删除」：已归档的版本也算有效（归档不影响选择，照样可以选中看它的增量）；「列表里找不到」不算确认
    # （列表可能落后于别的标签页：它刚建并选了一个这里还没拉到的版本，落库会盖掉它的选择、两边来回覆盖），先经核对——
    # 重拉一次，到货后仍找不到才落库。只拿「这个键仍是我看到的值」核对挡不住这一种：storage 事件已到，镜像里就是别人的值。
    # 「没存过」与显式的「全部版本」（'*' 不是版本 id，不参与「在不在列表里」的核对）是默认值：不落库。
    assert "if (!storedId) return 'none';" in leaf and "if (!stored) return 'missing';" in leaf
    assert (
        "if (!storedId) return 'none';\n"
        "  // 「全部版本」不是某个版本：不参与「在不在列表里」的核对。\n"
        "  if (storedId === ALL_VERSIONS) return 'all';"
    ) in leaf.replace("\r\n", "\n"), "「全部版本」不是某个版本：紧跟在「没存过」之后判断，不参与「在不在列表里」的核对"
    assert (
        "  // 已归档的版本也可以选来看它的增量，在列表里就算有效；只有「列表里找不到」才可能失效（即被删除）。\n"
        "  return 'valid';"
    ) in leaf.replace("\r\n", "\n"), "已归档的版本也算有效（归档不影响选择）：只有被删除才失效"
    verifier = leaf.split("export function createMissingVersionVerifier(): MissingVersionVerifier {", 1)[1].replace("\r\n", "\n")
    assert "if (lookup.deleted) return 'pin';" in verifier, "确认已被删除的值再次出现（别的标签页列表落后又把它选回来）不再核对"
    assert "if (lookup.list === list) return 'wait';" in verifier, "同一份列表还没换：等那次重拉落定"
    assert (
        "lookups.set(key, { storedId, list, deleted: true });\n        return 'pin';"
    ) in verifier, "同一个值换了一份列表仍找不到，才判为已被删除"
    assert "if (refreshing) return 'wait';\n      lookups.set(key, { storedId, list, deleted: false });\n      return 'refresh';" in verifier, (
        "有请求在途（早于这次看到）时不要求重拉，等它落定；没有在途才要求一次"
    )
    store = "host/versionContext.ts"
    source = _read(store)
    assert not re.search(r"from '\./AuthProvider'", source) and "useAuth" not in source
    assert "export function useCurrentVersion():" in source
    assert "const { projectId, userId } = useProjectLayer();" in source
    # WHTEST-569a + 592：显式切换（setCurrent / setAllVersions）直接写；失效的 id 经 pinCurrentFallback 条件落库成「全部版本」——
    # 带上本页看到的那个旧值作核对基准，别的标签页刚改过就不动。默认值（从没选过、显式的「全部版本」）不落库，
    # 新建的版本不会改变任何人的显式选择。无条件写回（只带回落值）会盖掉别的标签页的选择。
    assert source.count("writePreference(") == 1 and "setCurrent" in source, "显式写入只有 setCurrent 一处"
    assert "const setAllVersions = useCallback(" in source and "setCurrent(ALL_VERSIONS);" in source, (
        "「全部版本」也是显式选择，写的是哨兵值 ALL_VERSIONS"
    )
    assert "pinCurrentFallback(key, stored, ALL_VERSIONS);" in source, "失效的 id（被删除）条件落库成「全部版本」"
    assert "if (!current || stored === current.id) return;" in source, "所选版本仍有效、或列表没就绪时不写"
    # 已归档的版本也算有效（归档不影响选择）：effect 只剩一条路——「没存过 / 显式的全部版本」（默认值，不落库）与「列表里找不到」（先核对）。
    assert "if (storedVersionState(versions, stored) !== 'missing') return;" in source, (
        "默认值（没存过 / 显式的「全部版本」）不落库；在列表里的版本（含已归档）不算失效"
    )
    assert "writePreference(key, current.id)" not in source and "pinCurrentFallback(key, null, current.id)" not in source
    # 列表里找不到所选版本时不直接落库：经共用的核对记录（顶栏切换器与版本页同一笔，只要求重拉一次），确认已被删除才写。
    assert (
        "if (storedVersionState(versions, stored) !== 'missing') return;\n"
        "    const verdict = missing.check(key, stored, versions, refreshing);\n"
        "    if (verdict === 'refresh') refresh();\n"
        "    else if (verdict === 'pin') pinCurrentFallback(key, stored, ALL_VERSIONS);"
    ) in source.replace("\r\n", "\n"), "核对要求重拉就重拉一次；确认已被删除才落库"
    assert source.count("pinCurrentFallback(") == 1, "落库只有一处调用：核对确认已被删除（归档不影响选择，不再触发落库）"
    assert "const missing = createMissingVersionVerifier();" in source, "核对记录由两个消费者共用"
    assert "onAccountCleared(() => missing.clear());" in source, "换账号清空核对记录"
    assert "  }, [key, stored, current, versions, refreshing, refresh]);" in source.replace("\r\n", "\n"), (
        "列表换了一份或有请求落定都要重新判定"
    )
    switcher = _read("host/VersionSwitcher.tsx")
    assert "useAuth" not in switcher and "AuthProvider" not in switcher
    assert "import { useProjectLayer } from './projectLayerContext';" in switcher
    assert "import { projectPath } from '../projectRouteMeta';" in switcher
    assert "projectRoutes" not in switcher and "host/ProjectLayer" not in switcher and "./ProjectLayer" not in switcher
    # 切换只写偏好，没有任何接口调用；每次打开下拉重拉列表（在途共享），不另发 GET /versions。
    assert "projectConfigApi" not in switcher
    assert "const items = versions;" in switcher, "下拉列出全部版本（含已归档，行上带状态标签）：已归档的同样可选（归档不影响选择）"
    assert "setCurrent(id);" in switcher
    assert "setAllVersions();" in switcher, "下拉第一项「全部版本」走 setAllVersions（写哨兵值 ALL_VERSIONS）"
    # 版本行的选中态只认用户亲手选中的那个版本（范围是「全部版本」时没有选中行，第一项「全部版本」高亮）。
    assert "const selected = item.id === selectedId;" in switcher
    assert "if (open) refresh();" in switcher
    # 上一次成功的结果是空的、这次重拉失败：「新建版本」入口仍在（它是跳转、不是写），照旧按 canVersion 门控。
    assert "const knownEmpty = empty || (failed && lastSuccessEmpty);" in switcher
    assert "{knownEmpty && canCreate ? (" in switcher
    # 下拉项的状态短标签按状态查表只认自有键（写法同版本控制页的 StatusTag）：表外的状态原样显示状态值，不会把原型成员当 React 子节点。
    assert "{Object.prototype.hasOwnProperty.call(t.versionStatus, item.status) ? t.versionStatus[item.status] : item.status}" in switcher
    for key in ("switchVersion", "allVersions", "noVersions", "newVersion", "versionListFailed", "versionLoading"):
        _assert_bilingual_copy(key)


def test_version_switcher_sits_beside_the_project_switcher_only_in_the_project_layer() -> None:
    """顶栏版本切换器：只在项目层渲染，挂在项目切换器右侧并排；下拉是一组可 Tab 到的按钮（不用 role="menu"）。

    收起（WHTEST-1245）：项目层的内容区连同插件自己弹出的抽屉在插件 iframe 里，只挂在宿主 document 上的
    pointerdown / focusin / keydown 收不到插件页里的点击，点页面任意位置下拉都挂着。四路收起信号现在统一在零依赖叶子
    ``host/versionSwitcherDismiss.ts``（宿主内的点外部 / 焦点移出、焦点进了插件 iframe 的 window 失焦补判、Esc），
    切换器只在打开期间绑定它、不再自带一套监听；判定本身的用例在 ``apps/web/tests/versionSwitcherDismiss.test.ts``。
    """
    shell = _read("host/AppShell.tsx")
    assert shell.count("<VersionSwitcher />") == 1
    # ProjectSwitcher 的 props 多行书写（含插件路由的 pluginSlug），只认开标签。
    project_at = shell.index("<ProjectSwitcher")
    version_at = shell.index("<VersionSwitcher />")
    left_start = shell.index('<div className="left-section">')
    left_end = shell.index('<div className="header-center">')
    assert left_start < project_at < version_at < left_end, "版本切换器必须紧跟在项目切换器之后、同在 .left-section 里"
    switcher = _read("host/VersionSwitcher.tsx")
    assert 'if (!projectId ||' in switcher and "return null;" in switcher
    assert 'role="group"' in switcher and 'role="menu"' not in switcher
    assert 'aria-expanded={open}' in switcher and "aria-current={selected ? 'true' : undefined}" in switcher
    assert "import { bindVersionSwitcherDismiss } from './versionSwitcherDismiss';" in switcher
    normalized = switcher.replace("\r\n", "\n")
    assert (
        "  useEffect(() => {\n"
        "    if (!open) return;\n"
        "    return bindVersionSwitcherDismiss({\n"
        "      root: () => rootRef.current,\n"
        "      dismiss: () => setOpen(false),\n"
        "      escape: () => {\n"
        "        setOpen(false);\n"
        "        triggerRef.current?.focus();\n"
        "      },\n"
        "    });\n"
        "  }, [open]);"
    ) in normalized, "只在打开期间绑定收起叶子：点外部 / 焦点移出只收起，Esc 收起并把焦点放回触发按钮"
    assert "addEventListener(" not in switcher, "收起监听都在叶子里，切换器不再自带一套（旧写法收不到插件 iframe 里的点击）"
    # 选中、Esc、路由变化照旧收起：这次只多了「点插件 iframe 区域也收起」，原有的关闭方式一个不少。
    assert (
        "  const choose = (id: string) => {\n"
        "    setCurrent(id);\n"
        "    setOpen(false);\n"
        "    triggerRef.current?.focus();\n"
        "  };\n"
        "\n"
        "  const chooseAll = () => {\n"
        "    setAllVersions();\n"
        "    setOpen(false);\n"
        "    triggerRef.current?.focus();\n"
        "  };"
    ) in normalized, "选中单个版本 / 「全部版本」都是切换后关面板、焦点回按钮"
    assert (
        "  useEffect(() => {\n    setOpen(false);\n  }, [path]);" in normalized
    ), "路由变化（前进 / 后退）照旧收起"
    # 宽度覆盖写在 .select-shell 的两个媒体查询之后（同选择器靠顺序生效）。
    # app.scss 用嵌套表达同一批选择器：先数父块，再在块内找 & .select-shell。
    css = _read("styles/app.scss")
    version_selector = re.compile(r"^[ \t]*\.app-shell \.header \.version-selector \{", re.MULTILINE)
    version_blocks: list[int] = []
    for match in version_selector.finditer(css):
        brace_open = css.index("{", match.start())
        depth = 0
        for index in range(brace_open, len(css)):
            if css[index] == "{":
                depth += 1
            elif css[index] == "}":
                depth -= 1
                if depth == 0:
                    break
        else:
            raise AssertionError("版本切换器样式块未闭合")
        if "& .select-shell {" in css[match.start() : index + 1]:
            version_blocks.append(match.start())
    assert len(version_blocks) == 3, "版本切换器应有 3 处 .select-shell 宽度覆盖"
    version_wide = version_blocks[0]
    general_narrow = css.rfind("    & .select-shell {", 0, version_wide)
    assert general_narrow < version_wide, "版本切换器的基础宽度覆盖必须写在通用窄屏规则之后"


def test_version_page_write_failures_go_through_one_plan() -> None:
    """版本控制页写失败后的处置只有一个决定点（``VersionsPage.saveFailure.ts``，WHTEST-530）：
    409 弹窗保持打开 + 列表立刻重拉；404 repo_not_found（锚点里的仓库已解除关联）同 409——弹窗保持打开、已填内容不丢，
    原因落在锚点字段下并点名仓库、重取仓库列表，列表到货后该仓库的锚点行不再保留（``VersionsPage.formRows.ts``，再存不再带它；连撞几次
    也一样——撞过一次之后版本打开那一刻的锚点快照一并按重取的列表核对，前一次移出的行不会在下一次复活）；
    404 version_not_found（版本已删）关闭弹窗 + 重拉 + 提示；其它（含不知道什么不在了的 404）只显示原因。
    保存（新建 / 编辑）、锁定核对弹窗里的确认与确认框承接的行内动作（解锁 / 发布 / 归档 / 删除）共用，组件里不再各自按状态码分支。

    第四轮守护（WHTEST-553 / 554 / 555）：锚点表的行只认仓库列表（不再按实时解析结果补行）；「当前提交」列取所选引用的 SHA；
    编辑保存带修订号（``VersionsPage.formRows.saveRev``）：悄悄换基线只有一种情形——列表重拉到货的最新版本恰好等于「打开那一刻去掉已解除关联的
    锚点」（``formRows.baselineIntact``），其余差异撞 409 version_stale，弹窗给「载入最新内容」与「保留我的修改」（以最新修订号为基线、表单原样保留，
    再点保存即覆盖；覆盖只能是这个显式动作）。第四轮收口：绝不自动写入——任何 PUT 都只由用户点「保存」触发（修前撞过 stale 且「相容」时有个
    effect 直接再存）；到货的最新版本已不是进行中按状态冲突的文案说、不给「保留我的修改」；列表重拉失败给「重试」；版本已被删除时页面关掉弹窗并提示；
    请求体只带这次真正要写的字段（``formRows.editPayload``：名称 / 备注没改就不发）。
    「当前提交」列与提交用同一个引用名（resolveRef）：已有标签锚点 refs/tags/v1 且同名分支 v1 并存时，按引用框里的短名取值会显示分支的提交
    （WHTEST-555 的残留），所以列按提交时回传的引用名取 SHA。

    收尾修复（WHTEST-566 / 567 / 570）：撞 409 之后的重拉在途 / 失败期间页面不给弹窗 latest（手里那份早于这次 409，给出去就是「载入」旧内容、
    失败时还挤掉「重试」）；到货的最新版本已不在进行中时提示只给「查看详情」——页面关掉编辑弹窗、打开只读详情，不装回可编辑表单，且保存按钮禁用；
    弹窗里的复制反馈渲染在弹窗页脚（role=status），不再发到弹窗外的页面 Toast。

    收口（复核挑出的 T1 / T2 / T3）：状态提示由最新版本的状态驱动——当前版本已不在进行中（``lockedOut``）就出状态提示、只给「查看详情」，
    不管 ``failure`` 是否为空（列表在弹窗开着期间刷新到货、版本已被人推进时，修前保存只是静默禁用）；保存撞 409 ``version_state_conflict``
    （列表没刷新过时编辑一个已被别人锁定的版本）之后、随后那次列表重拉到货之前保存先禁用，重拉失败给「重试」，到货时版本又是进行中了则提示收起；
    迁移（解锁 / 发布 / 归档）的条件写入撞上「仍是这个状态、只是被别人改过」同样报 409 ``version_stale``，确认框里没有「保存」，页面在同一个
    决定点把它换成确认框自己的说法；弹窗打开 / 关闭都清掉上一次的复制提示与定时器，并用票丢弃上一次打开期间在途的复制结果（剪贴板写入还没落定
    就按 Esc 关掉，2 秒内重新打开同一弹窗不再显示上一次的「已复制」/「复制失败」）。

    「每个发起处只有一处 ``planSaveFailure(`` 调用」只在这里锁：弹窗文件两处（表单提交、锁定核对）、页面一处（确认框承接的动作）；
    ``apps/web/tests`` 的 node 用例不再声称这一点（``planSaveFailure`` 没有 mode 入参，node 侧对它的断言只能恒真）。版本动作的落点在
    ``VersionsPage.actions.ts``：行内给出「详情」、推进动作与归档 / 删除（表格渲染它、页面按它调接口；只读用户只剩「详情」）、
    归档 / 删除经确认框（详情弹窗不放写操作）、锁定走锚点核对弹窗；表外的状态——含原型上的键——返回空数组而不是原型成员（动作表、状态标签、
    按动作名取按钮文案都只认自有键）。锁定核对撞 409 version_stale（kind ``stale``）时提示已被别人改动并重新解析锚点，不自动重发。
    页头有刷新入口，列表有行但刷新失败时有内联提示（WHTEST-531）；没有行时重拉失败按失败态处理。
    流程逻辑的用例在 ``apps/web/tests/versionsPageFlow.test.ts``、``versionStore.test.ts`` 与 ``versionPreference.test.ts``
    （tests/test_ui_plugin_sdk_node.py 包装）。
    """
    versions = "pages/project/versions/"
    plan_file = versions + "VersionsPage.saveFailure.ts"
    assert _runtime_imports(plan_file) == []
    plan = _read(plan_file)
    assert "export function planSaveFailure(error: unknown): SaveFailurePlan {" in plan
    # 409 version_stale（编辑保存带了打开那一刻的 rev，版本已被别人改过）单列一类：与冲突同一处置，另给「载入最新内容」。
    assert "if (status === 409) return code === 'version_stale' ? STALE : CONFLICT;" in plan
    assert "const STALE: SaveFailurePlan = { kind: 'stale', closeDialog: false, refetch: true, notice: 'dialog' };" in plan
    assert "if (status === 404) return GONE;" not in plan, "404 不再一律算目标已不在"
    assert "if (code === 'version_not_found') return GONE;" in plan and "if (code === 'repo_not_found') return CONFLICT;" in plan
    actions_file = versions + "VersionsPage.actions.ts"
    assert _runtime_imports(actions_file) == []
    actions = _read(actions_file)
    assert "export const ROW_ACTIONS: Record<VersionStatus, readonly RowAction[]> = {" in actions
    assert "export const ACTION_API: Record<VersionAction, VersionActionApi> = {" in actions
    # 归档 / 删除已挪到行内：不再有详情页脚的动作表与查表函数。
    assert "DETAIL_FOOTER_ACTIONS" not in actions and "detailFooterActions" not in actions and "DetailFooterAction" not in actions, (
        "详情弹窗不再有页脚动作表"
    )
    # 表外的状态：没有动作（空数组），表格照常渲染这一行、详情照常打开。查表只认自有键——
    # `constructor` / `__proto__` 这类键用中括号查会取到原型上的成员（不是数组，.map 直接抛错）。
    # 写法用 Object.prototype.hasOwnProperty.call：不用 Object.hasOwn（Vite 6 默认构建目标里的 Chrome 87 / Safari 14 没有这个内置，
    # 构建工具不补内置，打开页面会抛 Object.hasOwn is not a function）。
    assert "return Object.prototype.hasOwnProperty.call(ROW_ACTIONS, status) ? ROW_ACTIONS[status] : NO_ACTIONS;" in actions
    assert (
        "return rowActions(status).some((item) => item === action);"
        in actions
    )
    # 行内给出详情、同步、推进动作与归档 / 删除（同步只在进行中、排在锁定前——先同步再锁定；已归档不再归档）；只读用户只剩「详情」。
    assert "active: ['detail', 'edit', 'sync', 'lock', 'archive', 'delete']," in actions and (
        "locked: ['detail', 'unlock', 'release', 'archive', 'delete']," in actions
    )
    assert "released: ['detail', 'archive', 'delete']," in actions and "archived: ['detail', 'delete']," in actions
    assert "return canVersion ? actions : actions.filter((action): action is ReadOnlyRowAction => action === 'detail');" in actions

    dialogs = _read(versions + "VersionsPage.dialogs.tsx")
    page = _read(versions + "VersionsPage.tsx")
    parts = _read(versions + "VersionsPage.parts.tsx")
    for name, text in (("dialogs", dialogs), ("page", page)):
        assert "planSaveFailure(" in text, f"{name} 必须经 planSaveFailure 处置写失败"
        assert not re.search(r"status\s*===?\s*40[49]", text), f"{name} 不再自行按状态码分支"
    assert dialogs.count("planSaveFailure(") == 2, "新建 / 编辑的提交与锁定核对的确认各只有一处调用"
    assert page.count("planSaveFailure(") == 1, "确认框承接的动作（解锁 / 发布 / 归档 / 删除）只有一处调用"
    # repo_not_found 的原因落在锚点字段下（锚点 <section> 之内，不进表单底部的 failure），点名被解除关联的仓库，并重取仓库列表与引用解析。
    anchors_section = dialogs.split('<section className="versions-section" aria-label={form.anchors}>', 1)[1].split("</section>", 1)[0]
    assert "<DialogAlert" in anchors_section and "error={anchorFailure}" in anchors_section
    assert "lines={detached.map((item) => ({ repoName: item.repoName, message: form.anchorDetached }))}" in anchors_section
    assert "if (code === 'repo_not_found') setAnchorFailure(err);" in dialogs
    assert "if (!state || busy || !listReady) return;" in dialogs
    assert "vetChecked();" in dialogs and "if (code === 'repo_not_found') load();" not in dialogs
    assert re.search(r"if \(code === 'repo_not_found'\) \{\s*vetChecked\(\);\s*load\(\);\s*\}", dialogs), "repo_not_found 记下提交的锚点并重取"
    assert "const vetChecked = () => setVetted(rows.filter((repo) => draftOf(repo).checked)" in dialogs, "记下提交那一刻勾选的锚点仓库"
    # 404 之后哪些锚点仓库的行不再保留由零依赖的 formRows 规定（node 用例直接驱动）：列表重取到货后，提交的锚点里已不在项目里的算解除关联；
    # 编辑时连同版本打开那一刻的锚点快照一起核对——撞过一次 404 之后快照不再可信，否则前一次移出的仓库会在下一次 404 后被快照补回表里、
    # 保持勾选，再存又带上它（来回摆）。
    form_rows_file = versions + "VersionsPage.formRows.ts"
    assert _runtime_imports(form_rows_file) == [], "VersionsPage.formRows.ts 必须零运行时依赖，才能被 node:test 直接驱动"
    form_rows = _read(form_rows_file)
    assert "export function anchorRows(" in form_rows and "export function detachedAnchors(" in form_rows
    assert "if (!submitted || !repos) return [];" in form_rows, "列表没到货不下结论"
    assert "!known.has(anchor.repoId) && !gone.has(anchor.repoId)" in form_rows, "已解除关联的仓库不再保留锚点行"
    assert "anchors: readonly Anchor[] | null = null," in form_rows, "detachedAnchors 收版本打开那一刻的锚点快照"
    assert "if (anchor.repoId && !known.has(anchor.repoId)) gone.set(anchor.repoId, { repoId: anchor.repoId, repoName: anchor.repoName });" in form_rows
    assert "const detached = useMemo(() => detachedAnchors(vetted, repos, editing?.anchors ?? null), [vetted, repos, editing]);" in dialogs
    assert "import { anchorRows, baselineIntact, detachedAnchors, editPayload, refSha, saveRev, shaAfterRefInput, type FormRepo, type SubmittedAnchor } from './VersionsPage.formRows';" in dialogs
    # 第四轮守护（WHTEST-554 / 555 / 553）：行只认仓库列表——实时解析只给已在表里的仓库填值，不再按解析结果补行（404 之后重取的解析结果
    # 若还带着已解除关联的仓库，补回去的行会保持勾选、再存又 404）；「当前提交」列取所选引用在解析结果里的 SHA（formRows.refSha），
    # 不拿行的 sha（默认分支的）顶替；编辑保存带打开那一刻的 rev，撞 version_stale 时弹窗给「载入最新内容」且不提供覆盖，
    # 页面只在重拉到货、版本比打开那一刻新（rev 更大）时才给这个动作。
    assert "export function refSha(" in form_rows and "refs: readonly RefsRow[] | null;" not in form_rows, "anchorRows 不再收实时解析结果"
    assert "anchorRows({ repos, anchors: editing?.anchors ?? null, detached })" in dialogs
    # WHTEST-555 的残留（复核者确认）：列与提交必须用同一个引用名。已有锚点没改引用时提交的是原完整引用名（resolveRef：refs/tags/x 只看标签），
    # 而引用框里显示的是短名——短名在同名分支与标签并存时解析成分支。按引用框里的值取 SHA，列里显示的就是分支的提交、
    # 与保存后列表 chip / 实际锚定的提交对不上。
    assert "const sha = refSha(row, resolveRef(repo));" in dialogs and "refSha(row, draftOf(repo).ref)" not in dialogs, (
        "「当前提交」列按提交时同一个引用名（resolveRef）取值"
    )
    assert "return anchor && value === refLabel(anchor.ref) ? anchor.ref : value;" in dialogs, "引用没改动时回传原来的完整引用名"
    # 「当前提交」列（WHTEST-1066）：选了锚点提交显示所选的，没选退回实时解析的顶端。
    assert "const picked = draftOf(repo).sha;" in dialogs and "if (picked) {" in dialogs
    # WHTEST-1078：已有锚点的行草稿 sha 初值空串 = 「保持当前锚点」——上送不带 sha，服务端沿用此刻库里的提交
    #（编辑期间的同步前移不会被保存回退到打开那一刻的旧提交）；「库里的锚点」取自当前基线那份记录（savedRev 对应哪份跟哪份）。
    assert "if (anchor) return { checked: true, ref: refLabel(anchor.ref), sha: '' };" in dialogs
    assert "const savedRev = editing !== null ? saveRev(latest, editing, baseline ?? editing.rev, detached) : null;" in dialogs
    assert "if (keep && !picked && anchor.sha) {" in dialogs, "未动行的「当前提交」列显示库里那个提交（随基线走），不是实时顶端"
    # WHTEST-1079：引用打回原形（main → mai → main）不清已选——下拉不空，「当前提交」列与将要落库的提交三处一致。
    assert "update(repo, { ref: value, sha: shaAfterRefInput(anchor, nextRef, draftOf(repo).sha) });" in dialogs
    # WHTEST-1080：关弹窗 / 卸载都作废预取队列（清队列 + 代数计数让循环退出 + 在途那一次的票作废不写 commits）。
    assert dialogs.count("cancelPrefetch();") == 2 and "prefetchQueue.current = [];" in dialogs
    assert "while (prefetchQueue.current.length > 0 && epoch === prefetchEpoch.current) {" in dialogs
    assert "const submit = async () => {" in dialogs and "const rev = saveRev(latest, state.version, baseline ?? state.version.rev, detached);" in dialogs, "编辑保存带修订号（新建不带）"
    assert "else setFailure({ error: err, stale: plan.kind === 'stale' });" in dialogs
    assert "{ label: form.reloadLatest, onClick: () => latest && onReloadLatest?.(latest), disabled: busy || !latest }" in dialogs
    assert "latest?: Version | null;" in dialogs and "onReloadLatest?: (latest: Version) => void;" in dialogs
    assert "latest={latest}" in page and "setForm({ mode: 'edit', version });" in page
    assert "sameVersion.rev !== editing.rev ? sameVersion : undefined;" in page, "页面只把重拉到货、修订号不同的那个版本交给弹窗"
    # 带哪个修订号只认 baselineIntact 的结论（零依赖的纯函数，node 用例直接驱动）：悄悄换基线只有一种情形——列表重拉到货的最新版本恰好等于
    # 「打开那一刻去掉已解除关联的锚点」（名称 / 备注 / 状态相同，锚点只少了 detached 里的那些）；基线是打开那一刻的 rev 或用户点过
    # 「保留我的修改」换成的最新修订号（saveRev 的第三个入参）。第四轮收口（推送前简化）：结论不落成 state，也绝不自动写入——
    # 修前有一个 effect 在撞过 version_stale 且「相容」时直接 ``void submit()``：列表一到就自动 PUT、一拍别人又写一次就又 409 又重拉又自动 PUT，
    # 提示正显示时用户自己的编辑也会触发一次没点「保存」的写入。现在任何一次 PUT 都只由用户点「保存」触发（组件里 ``submit()`` 只经
    # 弹窗表单的 onFinish 一处调用：页脚「保存」是 form 关联的 htmlType=submit 按钮，表单内回车提交走同一个入口）；提示正显示时
    # 到货的最新版本恰好是那一种，只收起提示（换基线由 saveRev 现算），不发请求。
    assert "export function baselineIntact(latest: Version, opened: Version, detached: readonly SubmittedAnchor[]): boolean {" in form_rows, (
        "baselineIntact：最新版本 = 打开那一刻去掉已解除关联的锚点"
    )
    assert "if (latest.status !== opened.status || latest.name !== opened.name || latest.note !== opened.note) return false;" in form_rows
    assert "export function saveRev(" in form_rows, "每次保存现算带哪个修订号"
    assert "\n  baseline: number,\n  detached: readonly SubmittedAnchor[],\n): number {" in form_rows.replace("\r\n", "\n"), "saveRev 收基线（打开那一刻的或「保留我的修改」换成的）"
    assert "if (!latest || latest.rev <= opened.rev) return baseline;" in form_rows
    assert "return baselineIntact(latest, opened, detached) ? latest.rev : baseline;" in form_rows
    assert "export function reconciled(" not in form_rows and "anchorsEdited" not in form_rows and "anchorsEdited" not in dialogs, (
        "不再按「这次保存带不带 anchors」放宽换基线：只有一种情形悄悄换"
    )
    assert "baselineRev" not in dialogs and "adoptable" not in dialogs, "换基线的结论不落成 state"
    assert "const rev = saveRev(latest, state.version, baseline ?? state.version.rev, detached);" in dialogs, "修订号在保存那一刻按表单此刻的 detached 现算"
    assert "const [baseline, setBaseline] = useState<number | null>(null);" in dialogs and "setBaseline(null);" in dialogs, (
        "「保留我的修改」换成的基线随每次打开重置"
    )
    assert "void submit();" not in dialogs and "[staleShown, rev, editing]);" not in dialogs, "不存在换基线后自动 submit 的 effect（R1：绝不自动写入）"
    # 弹窗表单已 antd 化：submit 只经 <Form onFinish> 一处调用；页脚「保存」是 form 关联的 htmlType=submit 按钮，
    # 表单内回车提交走同一个 onFinish——任何一次 PUT 仍只由用户的提交动作触发（R1 不变）。
    assert dialogs.count("submit()") == 1 and "onFinish={() => void submit()}" in dialogs, "submit 只经弹窗表单的 onFinish 一处调用"
    assert '<Button htmlType="submit" form={formId}' in dialogs and 'disabled={busy || !listReady || saveBlocked}' in dialogs, (
        "页脚「保存」是表单的 submit 按钮：写入只由用户提交触发（R1：绝不自动写入）"
    )
    assert '<Form id={formId}' in dialogs and "</Form>" in dialogs, "新建 / 编辑弹窗的提交走语义表单"
    assert "if (!staleShown || !editing || !latest || !listReady || !baselineIntact(latest, editing, detached)) return;" in dialogs and "setFailure(null);" in dialogs, (
        "提示正显示时到货的最新版本恰好是那一种：只收起提示，不发请求"
    )
    # 「保留我的修改」（R2）：以最新修订号为基线、表单原样保留、提示收起；锚点里指向已不在的仓库的选择经 vetted → detached 移出。
    # 覆盖只能是这一个显式动作；不提供别的覆盖途径。
    assert "label: form.keepMine, onClick: keepMine, disabled: busy" in dialogs and "keepMine: '保留我的修改'," in _read(versions + "VersionsPage.copy.ts") and "keepMine: 'Keep my changes'," in _read(versions + "VersionsPage.copy.ts")
    assert "setBaseline(latest.rev);" in dialogs and re.search(r"const keepMine = \(\) => \{\s*if \(!editing \|\| !latest\) return;\s*setBaseline\(latest\.rev\);\s*setFailure\(null\);\s*vetChecked\(\);\s*\};", dialogs), (
        "「保留我的修改」：换基线、收提示、记下勾选让列表核对"
    )
    assert "仍然覆盖" not in dialogs
    # 状态冲突分支（R4）：到货的最新版本已不是进行中 → 提示改用状态已变的说法、不给「保留我的修改」。
    # 收尾修复（WHTEST-567）：唯一的动作换成「查看详情」——页面关掉编辑弹窗、打开该版本的只读详情，不把非进行中的版本装回可编辑表单；
    # 列表到货的同一版本已不在进行中时保存按钮禁用（任何情况下不对非进行中的版本提供可用的保存）。
    # 收口 T1：状态提示由最新版本的状态驱动（lockedOut），不管 failure 是否为空、是撞哪种 409 来的——没有 failure 也渲染提示；
    # 保存撞 409 version_state_conflict 之后、随后那次列表重拉到货之前保存先禁用（服务端已明确说状态变了），重拉失败给「重试」；
    # 到货时版本又是进行中了（别人解锁回来）则提示收起。页面在状态冲突时同样记下手里的列表（staleList 的依据）。
    assert "const lockedOut = editing !== null && latest !== undefined && latest !== null && latest.status !== 'active';" in dialogs
    assert (
        "const stateConflict = failure !== null && !failure.stale && configErrorCode(failure.error) === 'version_state_conflict';" in dialogs
    )
    assert "const listSettled = staleList === undefined || staleList === 'arrived';" in dialogs
    assert "const saveBlocked = lockedOut || (stateConflict && !listSettled);" in dialogs
    assert "if (stateConflict && listSettled && !lockedOut) setFailure(null);" in dialogs, "到货时版本又是进行中了：提示收起"
    assert "if (saveBlocked) return;" in dialogs and "disabled={busy || !listReady || saveBlocked}" in dialogs, (
        "不在进行中 / 状态冲突后列表未到货：保存禁用"
    )
    assert "const noticeError = lockedOut ? { message: form.stateChanged } : failure?.error;" in dialogs
    assert "stateChanged = staleShown" not in dialogs and "if (lockedOut) return;" not in dialogs
    assert (
        "if (lockedOut) return [{ label: form.viewDetail, onClick: () => latest && onReloadLatest?.(latest), disabled: busy || !latest }];" in dialogs
    ), "不在进行中：只有「查看详情」"
    assert "{lockedOut || failure !== null ? (" in dialogs, "没有 failure 但当前版本已不在进行中时也渲染状态提示"
    assert (
        "return stateConflict && staleList === 'failed' ? [{ label: copy.retry, onClick: () => onRetryList?.(), disabled: busy }] : undefined;"
        in dialogs
    ), "状态冲突后重拉失败：给「重试」"
    assert (
        "lines={!lockedOut && failure && configErrorCode(failure.error) === 'version_anchors_unresolved' ? unresolvedLines(failure.error, language) : undefined}"
        in dialogs
    ), "状态提示下不带锚点的逐行原因"
    assert "stateChanged: '这个版本已不在进行中，不能再编辑'," in _read(versions + "VersionsPage.copy.ts") and (
        "stateChanged: \"This version is no longer active and can't be edited\"," in _read(versions + "VersionsPage.copy.ts")
    )
    assert "viewDetail: '查看详情'," in _read(versions + "VersionsPage.copy.ts") and "viewDetail: 'View details'," in _read(
        versions + "VersionsPage.copy.ts"
    )
    assert "if (version.status !== 'active') {" in page and "setDetailId(version.id);" in page, "「查看详情」：关掉编辑弹窗、打开只读详情"
    assert "if (latest) actions.push({ label: form.keepMine, onClick: keepMine, disabled: busy });" in dialogs
    # 重试（R5）：列表重拉失败时提示里给「重试」（再拉一次列表），不让「载入最新内容」在没有任何出路的情况下一直禁用；
    # 在途时「保留我的修改」以禁用态占位（任何状态都最多两个动作）。
    assert "else if (staleList === 'failed') actions.push({ label: copy.retry, onClick: () => onRetryList?.(), disabled: busy });" in dialogs
    assert "else actions.push({ label: form.keepMine, onClick: keepMine, disabled: true });" in dialogs
    assert "staleList?: StaleListState;" in dialogs and "onRetryList?: () => void;" in dialogs and "export type StaleListState = 'pending' | 'failed' | 'arrived';" in dialogs
    assert (
        "if (plan.kind === 'stale' || configErrorCode(error) === 'version_state_conflict') setListAtStale(versionsRef.current);" in page
    ), "撞 version_stale / version_state_conflict 都记下手里的列表：随后的重拉在途 / 失败 / 到货是弹窗的依据"
    assert "if (plan.kind === 'stale') setListAtStale(versionsRef.current);" not in page
    assert "import { configErrorCode, configErrorMessage } from '../shared/configErrors';" in page
    assert "listAtStale === null ? undefined : refreshing ? 'pending' : versions === listAtStale ? 'failed' : 'arrived';" in page
    assert "staleList={staleList}" in page and "onRetryList={refresh}" in page
    # 收尾修复（WHTEST-566）：撞 409 之后的重拉在途 / 失败期间页面不给弹窗 latest——手里那份早于这次 409，给出去「载入最新内容」
    # 装回的是旧内容、「保留我的修改」换的是旧基线，重拉失败时还挤掉了「重试」；到货（arrived）才重新给。
    assert "const latestReady = staleList === undefined || staleList === 'arrived';" in page
    assert "const latest = latestReady && editing && sameVersion && sameVersion.rev !== editing.rev ? sameVersion : undefined;" in page
    # 重拉到货时版本已不在列表里（被删除）：页面关掉弹窗并给 Toast（R4）。
    assert "const deletedWhileEditing = staleList === 'arrived' && editing !== null && sameVersion === undefined;" in page and "toast(copy.toast.versionDeleted(name), 'danger');" in page
    # 请求体只带这次真正要写的字段（R6，formRows.editPayload）：名称 / 备注没改就不发（服务端部分合并），带 anchors 的规则不变，rev 总是带。
    assert "export function editPayload(" in form_rows
    assert "if (name !== opened.name) payload.name = name;" in form_rows and "if (note !== opened.note) payload.note = note;" in form_rows
    assert "payload.anchors = form.anchors.map(({ repoId, ref, sha }) => (sha ? { repoId, ref, sha } : { repoId, ref }));" in form_rows
    assert "payload.rev = rev;" in form_rows and "Object.assign(payload, editPayload(state.version, { name: versionName, note: note.trim(), anchors }, rev));" in dialogs
    assert "payload.rev = rev;" not in dialogs and "const payload: VersionInput = { name: versionName, note: note.trim() };" not in dialogs, "编辑保存的请求体不再整行发送"
    # 状态标签同样只认自有键（原型成员当 React 子节点会抛错）：表外的状态原样显示状态值。
    assert "{Object.prototype.hasOwnProperty.call(labels, status) ? labels[status] : status}" in parts
    # 三个模块页（含共用件）都不依赖 Object.hasOwn：Vite 6 的默认构建目标（Chrome 87 / Safari 14）里没有这个内置，构建工具不补。
    users = sorted(
        path.relative_to(WEB_SRC).as_posix()
        for path in (WEB_SRC / "pages" / "project").rglob("*")
        if path.suffix in {".ts", ".tsx"} and "Object.hasOwn(" in path.read_text(encoding="utf-8")
    )
    assert users == [], f"pages/project 里不得调用 Object.hasOwn：{users}"
    assert "Object.hasOwn(" not in _read("host/VersionSwitcher.tsx"), "顶栏版本切换器同样不得调用 Object.hasOwn"
    assert "onSaveFailed: (error: unknown, plan: SaveFailurePlan) => void;" in dialogs
    assert "onClose={closeForm}" in page and "applyFailure(error, plan, closeForm);" in page
    # 锁定核对弹窗里的确认同样走这个决定点；撞 409 version_stale（kind 'stale'）时提示已被别人改动并重新解析锚点，不自动重发
    # （锁定只由页脚「锁定」的 onClick 触发；弹窗文件里没有第二次 lockVersion 调用）。
    assert "onLockFailed: (error: unknown, plan: SaveFailurePlan) => void;" in dialogs
    assert "onLockFailed={(error, plan) => applyFailure(error, plan, () => setLockId(null))}" in page
    assert "if (!plan.closeDialog) setFailure({ error: err, stale: plan.kind === 'stale' });" in dialogs
    assert (
        "if (configErrorCode(err) === 'version_lock_unresolved' || plan.kind === 'stale') probe.reload();" in dialogs
    ), "version_lock_unresolved 与 version_stale 都重新解析锚点"
    assert "error={failure.stale ? { message: t.stale } : failure.error}" in dialogs
    assert "stale: '这个版本已被别人修改，锚点已按最新内容重新核对，请确认后再封版'," in _read(versions + "VersionsPage.copy.ts")
    assert (
        "stale: 'This version was changed by someone else. Anchors were re-checked against the latest content. Review them before freezing',"
        in _read(versions + "VersionsPage.copy.ts")
    )
    assert dialogs.count("lockVersion(") == 1 and "onClick={() => void confirm()}" in dialogs, "锁定只在页脚「锁定」的 onClick 里调用"
    # 收口 T2：迁移（解锁 / 发布 / 归档）的条件写入撞上「仍是这个状态、只是被别人改过」（并发编辑 / 同步前移）也报 409 version_stale（kind 'stale'，
    # 分类不变）；确认框里没有「保存」，不说「载入最新内容后再保存」——页面在同一个决定点把它换成确认框自己的说法（列表照常立刻重拉）。
    copy_ts = _read(versions + "VersionsPage.copy.ts")
    assert "stale: '这个版本已被别人修改，请刷新后重试'," in copy_ts and (
        "stale: 'This version was changed by someone else. Refresh and try again'," in copy_ts
    ), "确认框自己的说法（中英对称）"
    assert "throw plan.kind === 'stale' ? { message: copy.confirm.stale } : err;" in page, "迁移撞 version_stale：确认框里换成它自己的说法"
    states = _read(versions + "VersionsPage.states.tsx")
    assert "configErrorMessage" in states and "version_stale" not in states and "versionStale" not in states, (
        "确认框组件不自己按错误码分支：文案由页面在决定点换好"
    )
    assert "迁移" in plan and "version_stale" in plan.split("export type SaveFailureKind", 1)[0], "saveFailure.ts 的说明写明迁移路径也会给 kind 'stale'"
    # 收尾修复（WHTEST-570）：弹窗里的复制反馈渲染在弹窗自己的页脚里（useCopyNotice / CopyNote，role=status）——原生 <dialog> 顶层渲染、
    # 外面是 inert，页面 Toast 在弹窗最大化时看不到。详情（逐行 / 复制全部）与锁定核对（逐行）的复制都由弹窗自己接住，
    # 不再经页面的 onCopy 发到页面 Toast（对比弹窗原本没有复制按钮；后来加的差异说明的复制同样由弹窗页脚接住）。
    assert "function useCopyNotice(open: boolean) {" in dialogs and "function CopyNotice({ notice }: { notice: CopyNoticeState | null }) {" in dialogs
    assert 'role="status">' in dialogs.split("function CopyNotice(", 1)[1].split("\n}\n", 1)[0]
    assert "import { copyText as writeClipboard } from '../../../lib/clipboard';" in dialogs
    assert "onCopy: (text: string) => void;" not in dialogs and "onCopy" not in page and "copyMcpText" not in page
    assert dialogs.count("<CopyNotice notice={notice} />") == 3 and dialogs.count("useCopyNotice(open);") == 3
    # dev_ui（D31）合并后详情弹窗改用 antd Table：SHA 复制按钮由列的 render 逐行输出，无 SHA 时禁用（意图不变）。
    assert re.search(
        r"<CopyButton\s+label=\{t\.copySha\}\s+disabled=\{!line\.anchor\.sha\}\s+onCopy=\{\(\) => void copyText\(line\.anchor\.sha\)\}\s*/>",
        dialogs,
    ), "详情弹窗逐行复制 SHA，无 SHA 时禁用"
    assert "<CopyButton label={t.copySha} onCopy={() => void copyText(anchor.sha)} />" in dialogs
    assert "if (version) void copyText(version.anchors.map(" in dialogs
    assert "if (ok) timer.current = window.setTimeout(() => setNotice(null), 2000);" in dialogs, "成功 2 秒后收起"
    # 收口 T3：弹窗打开（与关闭）时一律清掉上一次的提示与定时器，并用票丢弃上一次打开期间还没落定的复制结果——剪贴板写入在途时按 Esc
    # 关掉弹窗、2 秒内重新打开，不再显示上一次的「已复制」/「复制失败」（修前只在关闭那一刻清一次，落定在关闭之后的结果留到下一次打开）。
    copy_notice = dialogs.split("function useCopyNotice(open: boolean) {", 1)[1].split("\n}\n", 1)[0]
    assert "const ticket = useRef(0);" in copy_notice and "const current = ++ticket.current;" in copy_notice
    assert "const ok = await writeClipboard(text);" in copy_notice and "if (current !== ticket.current) return;" in copy_notice
    assert "if (!open) setNotice(null);" not in copy_notice, "不只是关闭时清：打开时也清"
    effect = copy_notice.split("useEffect(() => {", 1)[1].split("}, [open", 1)[0]
    assert "ticket.current += 1;" in effect and "setNotice(null);" in effect and "clearTimer();" in effect, (
        "[open] 的 effect：换票、清定时器、清提示（打开与关闭各跑一次）"
    )
    assert "window.clearTimeout(timer.current);" in copy_notice.split("const clearTimer = useCallback(() => {", 1)[1].split("}, []);", 1)[0]
    assert ".versions-page .versions-copy-note {" in _read(versions + "VersionsPage.css")
    # 按动作名取按钮文案同样只认自有键（行内按钮、确认框文案；详情弹窗不再有按动作名取文案的页脚动作）。
    assert "{Object.prototype.hasOwnProperty.call(table, action) ? table[action] : action}" in parts
    assert (
        "const spec = target && Object.prototype.hasOwnProperty.call(copy.confirm, target.action) ? copy.confirm[target.action] : copy.confirm.unlock;"
        in _read(versions + "VersionsPage.states.tsx")
    )
    # 对比弹窗下拉项的状态短标签同样只认自有键。
    assert "return Object.prototype.hasOwnProperty.call(labels, status) ? labels[status] : status;" in dialogs
    assert "if (plan.refetch) refresh();" in page and "if (plan.closeDialog) {" in page
    assert "projectConfigApi[ACTION_API[action]](pid, version.id)" in page, "确认框承接的动作按表调接口"
    assert "if (action === 'lock') setLockId(version.id);" in page, "锁定先进锚点核对弹窗"
    # dev_ui（D31）合并后行内动作两个以内平铺、更多收进 Dropdown（keyed-by-action 由下面的专项用例锁）。
    assert "const actions = rowActionsFor(version.status, canVersion);" in parts, "表格按表渲染行内动作（只读用户只剩详情）"
    # 详情弹窗不放写操作：归档 / 删除在行内（经页面挂载的唯一一份确认框），弹窗不再 import 动作表与确认框组件、不再渲染它。
    assert "footerActions" not in dialogs and "detailFooterActions" not in dialogs and "DetailFooterAction" not in dialogs, (
        "详情弹窗不再有归档 / 删除的入口"
    )
    assert (
        "from './VersionsPage.actions'" not in dialogs
        and "from './VersionsPage.states'" not in dialogs
        and "<VersionActionConfirm" not in dialogs
    ), "详情弹窗不再自带确认框（页面挂载唯一一份）"
    # 刷新入口与内联提示
    assert "onClick={refresh} disabled={refreshing}" in page
    assert "{stale ? <VersionsStale failure={failure} onRetry={refresh} /> : null}" in page
    assert 'className="callout callout--warning versions-callout versions-stale" role="status"' in _read(
        versions + "VersionsPage.states.tsx"
    )


def test_version_row_action_buttons_are_keyed_by_action() -> None:
    """版本表格的行内动作由 ``rowActionsFor(version.status, canVersion)`` 渲染；dev_ui（D31）合并后两个以内平铺成
    ``actionButton`` 的 antd ``<Button>``、更多则收进 Dropdown 的菜单（``actionMenuItems``）——同一行的按钮 / 菜单项是
    兄弟节点：React 要求兄弟之间的 ``key`` 唯一，两者都以动作名作 ``key``。

    字面量 ``key="action"`` 会让一行里的 2–5 个条目共用一个 key：dev 构建每次渲染都 console.error「Encountered two
    children with the same key」，生产构建里按钮数随状态变化时的行为未定义。冒烟跑的是生产构建，看不到这条警告
    （仓库里也没有渲染级测试基建），所以在源码上锁；dev 构建下的 Console 在仓外冒烟里看。
    """
    parts = _read("pages/project/versions/VersionsPage.parts.tsx")
    assert "const actions = rowActionsFor(version.status, canVersion);" in parts
    assert "actions.map((action) => actionButton(version, action))" in parts, "表格按表渲染行内动作（两个以内平铺，只读用户只剩详情）"
    assert "actionMenuItems(version, actions)" in parts, "超过两个动作收进 Dropdown，菜单项出自同一张动作表"
    body = parts.split("const actionButton = (version: Version, action: RowAction) =>", 1)[1].split("const actionMenuItems", 1)[0]
    buttons = body.split("<Button")[1:]
    assert buttons, "actionButton 必须渲染按钮"
    for button in buttons:
        assert re.match(r"key=\{action\}(?=\s|>)", button.lstrip()), f"行内按钮的 key 必须是动作名：{button.lstrip()[:40]!r}"
    menu = parts.split("const actionMenuItems = (version: Version, actions: readonly RowAction[])", 1)[1].split("const tableColumns", 1)[0]
    assert "key: action," in menu, "Dropdown 菜单项同样以动作名作 key"
    for path in sorted((WEB_SRC / "pages" / "project" / "versions").glob("*.tsx")):
        assert 'key="action"' not in path.read_text(encoding="utf-8"), path.relative_to(WEB_SRC).as_posix()


def test_version_table_has_no_current_column() -> None:
    """WHTEST-1360：版本表去掉「当前」选择列——当前版本只由顶栏版本切换器选择，表里不再有单选，也不再接收
    写当前版本偏好的入参；当前版本那一行只保留只读浅底（tr.is-current）。仓库里没有渲染级测试基建，在源码上锁。
    """
    parts = _read("pages/project/versions/VersionsPage.parts.tsx")
    page = _read("pages/project/versions/VersionsPage.tsx")
    copy = _read("pages/project/versions/VersionsPage.copy.ts")
    assert "<Radio" not in parts and "current-version" not in parts, "版本表不再渲染「当前」单选"
    assert "versions-col-current" not in parts and "columns.current" not in parts
    assert "onCurrent" not in parts and "setCurrent" not in parts, "表格不再接收写当前版本的入参"
    assert "onCurrent" not in page and "setCurrent" not in page, "页面不在表里写当前版本；只读切换器的 selectedId"
    assert "current: '当前'" not in copy and "setCurrent:" not in copy, "「当前」列与单选的可访问文案一并移除"
    assert "rowClassName={(version) => (version.id === currentId ? 'is-current' : '')}" in parts, "当前行仍标只读浅底"


def test_project_config_pages_mount_the_plugin_slots() -> None:
    """三个真实的项目配置页（版本控制 / 代码仓库 / 凭据配置）都带上项目层的两个扩展槽位，contextData 的形状与
    ``docs/FRONTEND-PLUGIN-CONTRACT.md`` 一致：``project.config.section`` 只带 ``scope``（versions / repos / secrets）与 ``projectId``，
    ``project.page.tab`` 只带 ``page``（``project-<模块>``）与 ``projectId``；不传权限 / 角色（CONTRACTS-v1 C1），只在有 projectId 时渲染，
    位置都在列表区之后、Toast 之前。项目概览页挂的是 ``project.page.tab``（见本用例末尾）。

    版本页是替换占位页时漏挂的（合并守护对本片的发现）：``Slot`` 没有贡献时返回 null，页面上什么都不出现，e2e 与仓外冒烟的
    空槽位断言看不到——所以在源码上锁，并在构建产物里认 ``scope:"versions"`` / ``page:"project-versions"`` 两个标记（test_e2e_playwright_ui.py）。
    """
    pages = {
        "versions/VersionsPage.tsx": "versions",
        "repos/ReposPage.tsx": "repos",
        "secrets/SecretsPage.tsx": "secrets",
    }
    for rel, scope in pages.items():
        source = _read("pages/project/" + rel)
        assert "import { Slot } from '../../../host/SlotRenderer';" in source, rel
        section = [m.strip() for m in re.findall(r"<Slot id=\"project\.config\.section\" contextData=\{\{([^}]*)\}\} />", source)]
        tab = [m.strip() for m in re.findall(r"<Slot id=\"project\.page\.tab\" contextData=\{\{([^}]*)\}\} />", source)]
        assert section == [f"scope: '{scope}', projectId"], (rel, section)
        assert tab == [f"page: 'project-{scope}', projectId"], (rel, tab)
        # 只在有 projectId 时渲染（仓库页在返回前整体判空）；两个槽位相邻，排在列表区之后、Toast 之前（三页同一落点）。
        guarded = re.search(r"\{projectId \? \(\s*<>\s*<Slot id=\"project\.config\.section\"", source) or "if (!projectId) return null;" in source
        assert guarded, rel
        first = source.index('id="project.config.section"')
        assert first < source.index('id="project.page.tab"') < source.index("<ToastHost items={toasts} />"), rel
        assert source.index("</section>") < first, f"{rel} 的槽位必须排在列表区之后"
    # 项目概览页（替换占位页的真实页面）挂的是页底的 project.page.tab。概览的插件卡片槽位
    # （project.overview.card）已随「插件只供指标」下架（前端插件契约 §4.2 / §9）——图表卡由基座绘制。
    overview = _read("pages/project/overview/OverviewPage.tsx")
    assert re.search(r"import \{[^}]*\bSlot\b[^}]*\} from '\.\./\.\./\.\./host/SlotRenderer';", overview)
    assert 'id="project.overview.card"' not in overview, "概览插件卡片槽位已下线，不得再挂载"
    tab = [m.strip() for m in re.findall(r'<Slot\s+id="project\.page\.tab"\s+contextData=\{\{([^}]*)\}\} />', overview)]
    assert tab == ["page: 'project-overview', projectId"], tab
    # 页签槽位在栅格之后、Toast 之前；只在有 projectId 时渲染。
    grid = overview.index('className="ov-grid"')
    tab_at = re.search(r'<Slot\s+id="project\.page\.tab"', overview).start()
    assert grid < tab_at < overview.index("<ToastHost items={toasts} />")
    assert re.search(r"\{projectId \? <Slot id=\"project\.page\.tab\"", overview)


def test_project_config_error_lookup_only_sees_own_keys() -> None:
    """项目配置三个模块页共用的错误文案映射（``pages/project/shared/configErrors.ts``）按服务端错误码查表只认表里的自有键：
    ``constructor`` / ``__proto__`` 这类码用中括号查普通对象会取到原型上的成员（函数或对象，不是文案），页面渲染时抛错。

    表与查表在零依赖的 ``shared/configLookup.ts``（``ownValue`` / ``localMessage`` / ``configErrorCopy``；运行时行为由
    ``apps/web/tests/configLookup.test.ts`` 锁，tests/test_ui_plugin_sdk_node.py 执行——configErrors.ts 运行时 import lib/api，
    node 里加载不了），configErrors.ts 只负责挑文案、自己不再用中括号查表；回退顺序不变（带 data 的码 → 本地文案 →
    服务端 message → HTTP 状态）。写法用 Object.prototype.hasOwnProperty.call，不用 Object.hasOwn（Vite 6 默认构建目标里
    没有这个内置，构建工具不补）。
    """
    lookup_file = "pages/project/shared/configLookup.ts"
    assert _runtime_imports(lookup_file) == [], "configLookup.ts 必须零运行时依赖，才能被 node:test 直接驱动"
    lookup = _read(lookup_file)
    assert "export function ownValue<T>(table: Readonly<Record<string, T>>, key: string): T | undefined {" in lookup
    assert "return Object.prototype.hasOwnProperty.call(table, key) ? table[key] : undefined;" in lookup
    assert "export function localMessage(copy: ConfigErrorCopy, code: string): string | undefined {" in lookup
    compact = re.sub(r"\s+", "", lookup)
    assert (
        "ownValue(copy.byCode,code)??(code.startsWith(INVALID_PREFIX)?ownValue(copy.byField,code):undefined)??ownValue(copy.remote,code)"
        in compact
    ), "本地文案的查表顺序不变：按码 → 按字段 → 按远端码"
    assert lookup.count("ownValue(zh.urlReason, code) ?? code") == 1 and lookup.count("ownValue(en.urlReason, code) ?? code") == 1
    assert not re.search(r"\w+\.urlReason\[", lookup), "原因码的查表同样只认自有键"

    errors = _read("pages/project/shared/configErrors.ts")
    assert "import { configErrorCopy, localMessage, ownValue, type ErrorData } from './configLookup';" in errors
    assert "const copy = configErrorCopy(language);" in errors
    assert "const withData = ownValue(copy.special, code);" in errors and "const local = localMessage(copy, code);" in errors
    assert "[code]" not in errors, "configErrors.ts 不再自己用中括号按错误码查表"
    # 回退顺序不变：已知码的文案之后才是服务端 message，再按 HTTP 状态兜底。
    assert errors.index("const local = localMessage(copy, code);") < errors.index("const detail = messageOf(error);") < errors.index(
        "if (error.status === 403) return copy.forbidden;"
    )


def test_reserved_project_key_is_mapped_to_bilingual_copy() -> None:
    """创建项目时标识填了保留字：按错误码映射成中英文提示（英文模式不回显服务端的中文文案）。"""
    i18n = _read("pages/projects/ProjectsPage.i18n.ts")
    assert i18n.count("reservedProjectKey:") == 3, "ProjectsPage.i18n.ts 的 reservedProjectKey 缺接口声明或 zh / en 词条"
    zh = re.search(r"reservedProjectKey: '([^']+)',\n\s+optionsLoadFailed: '可选项加载失败'", i18n)
    en = re.search(r"reservedProjectKey: '([^']+)',\n\s+optionsLoadFailed: 'Failed to load options'", i18n)
    assert zh and re.search(r"[一-鿿]", zh.group(1))
    assert en and not re.search(r"[一-鿿]", en.group(1))
    api = _read("pages/projects/ProjectsPage.api.ts")
    assert re.search(
        r"if \(error\.code === 'reserved_project_key'\) return copy\.reservedProjectKey;\s*if \(error\.status === 403\) \{", api
    )


def test_route_path_normalization_lives_in_the_leaf_router_module() -> None:
    """toRoutePath 定义在零依赖的 router.ts、由 routes.ts 原样转出：门控只需要它，不必 import 整张路由表。"""
    assert "export function toRoutePath(raw: string): string {" in _read("router.ts")
    routes = _read("routes.ts")
    assert "export { toRoutePath };" in routes and "import { toRoutePath } from './router';" in routes
    assert "from '../router'" in _read(GATE)


def test_confirm_dialogs_pass_a_body_when_there_is_no_list() -> None:
    """确认框没有清单时也把那句说明传给正文。用户 2026-11-30 报的缺陷：凭据配置页「删除密钥」、代码仓库页「解除关联」
    只有标题、正文空白——正文只在「有清单」（密钥被仓库引用 / 有进行中版本锚在这个仓库上）时渲染，没有清单时什么都不渲染；
    项目管理页的「恢复项目」确认框则从没给过说明。

    有清单的情形保持原样：密钥被引用时仍是「引导句 + 仓库清单」、确认按钮禁用（服务端另有 409 ``secret_in_use`` 强校验）；
    解除关联有进行中版本时仍是「引导句 + 版本清单」。版本控制页的四个确认一直有说明，一并锁住。
    词典本身（zh / en 都有、非空）由 ``apps/web/tests/projectConfirmCopy.test.ts`` 锁（tests/test_ui_plugin_sdk_node.py 执行）。
    """
    # 凭据删除：正文的第一句只有两个分支——被引用给引导句 + 清单（仓库或环境名），否则给那句说明，没有空分支。
    secrets = _read("pages/project/secrets/SecretsPage.dialogs.tsx")
    delete_dialog = secrets[secrets.index("export function SecretDeleteDialog") :]
    assert "{blocked ? copy.remove.referenced : copy.remove.message}" in delete_dialog
    assert "const blocked = referenced.length > 0;" in delete_dialog
    assert "if (busy || blocked) return;" in delete_dialog, "被引用时确认按钮点了也不发请求"
    assert "disabled={busy || blocked}" in delete_dialog, "被引用时确认按钮禁用"
    assert delete_dialog.count("<ul>") == 1 and "<li key={item.key}>{item.name}</li>" in delete_dialog
    # 代码仓库页的解除关联：有进行中版本时是「引导句 + 清单」，否则是那句说明——不再回落到 undefined。
    repos = _read("pages/project/repos/ReposPage.dialogs.tsx")
    unlink = re.sub(r"\s+", "", repos[repos.index("export function UnlinkDialog") :])
    assert "message={shown&&active.length>0?(<>{copy.unlink.affected(active.length)}<ul>" in unlink
    assert "</ul></>):(copy.unlink.message)}" in unlink
    assert "undefined" not in unlink, "解除关联确认框的正文不再有「什么都不渲染」的分支"
    # 项目管理页：归档、恢复、删除三个确认都把说明交给弹窗（恢复原先没有）。
    projects_page = _read(ENTER_PAGE)
    assert "description: copy.confirm.restoreDesc," in projects_page, "恢复项目确认框没有正文"
    assert re.search(
        r"description: copy\.confirm\.restoreDesc,\s*confirmLabel: copy\.confirm\.restoreLabel,", projects_page
    )
    assert re.search(
        r"description: copy\.confirm\.archiveDesc,\s*confirmLabel: copy\.confirm\.archiveLabel,", projects_page
    )
    assert "description: isEn" in projects_page
    assert projects_page.count("setConfirm({") == 3, "项目管理页多了一个确认框：它也得带说明"
    i18n = _read("pages/projects/ProjectsPage.i18n.ts")
    assert i18n.count("restoreDesc:") == 3, "ProjectsPage.i18n.ts 的 restoreDesc 缺接口声明或 zh / en 词条"
    # 版本控制页：四个确认的正文一直取词典里那句说明。
    assert "message={spec.message}" in _read("pages/project/versions/VersionsPage.states.tsx")
