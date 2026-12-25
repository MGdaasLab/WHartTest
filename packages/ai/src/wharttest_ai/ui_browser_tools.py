"""Step-by-step interactive Playwright browser exploration & case-recording AI tools.

Tools exposed to AgentScope chat (registered under domain builtin tools):
1. ``wharttest__ui_browser_open``      (写, approval=always) — Launch persistent Chromium on the
   selected execution node (headed or headless), navigate to startUrl, return live Playwright-verified
   elements + optional screenshot + project environment test accounts.
2. ``wharttest__ui_browser_step``      (写, approval=never, self-managed within an approved session) —
   Execute ONE real Playwright step (goto/click/fill/select/upload/press/hover/wait/assert/...) on
   the live page, append to server-side ``recorded_steps`` ONLY on success, and return fresh
   verified elements (+ optional screenshot for vision models). ``upload`` uploads a persisted
   project base-file (``fileId`` from the open snapshot's ``uploadFiles`` or the handoff task data)
   into a real ``<input type="file">`` via ``setInputFiles``.
3. ``wharttest__ui_browser_save_case`` (写, approval=always) — Persist a UI test case into the
   ``com.wharttest.ui-automation`` plugin EXCLUSIVELY from server-recorded passed steps (forbids
   hallucinated or unexecuted locators), then close the exploration browser and release any
   ``casegen_job`` lock.
4. ``wharttest__ui_browser_close``     (写, approval=never, self-managed) — Close the node browser
   early or after abandonment and clean up temporary session files / ``casegen_job`` lock.
"""

from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, Field
from wharttest_contracts import ServiceError

from .domain_plugin_common import (
    DomainActionError,
    DomainDeps,
    ProjectScopedToolInput,
    clean_text,
    invoke_action,
    payload_project_id,
    resolve_project_or_error,
)
from .tools import ToolDefinition, define_tool
from .ui_browser_session import (
    DEFAULT_BROWSER_SESSION_MANAGER,
    DEFAULT_STEP_TIMEOUT_MS,
    NodeBrowserSessionManager,
)

logger = logging.getLogger("wharttest.ai.ui_browser_tools")

UI_AUTOMATION_PLUGIN_ID = "com.wharttest.ui-automation"
UI_CASEGEN_PAGE_RUN_KIND = "casegen_job"
# 「从测试用例导入」生成时，参考的测试用例及其需求坐标在这两个插件里（只读查询）。
TEST_CASES_PLUGIN_ID = "com.wharttest.test-cases"
REQUIREMENTS_PLUGIN_ID = "com.wharttest.requirements"

# 来源测试用例的目录链上限 / 单段长度：与 UI 自动化 worker 的 MAX_MODULE_PATH_DEPTH /
# MAX_MODULE_NAME 同口径（worker 侧另有一道归一兜底）。
SOURCE_DIRECTORY_MAX_DEPTH = 8
_SOURCE_DIRECTORY_SEGMENT_CHARS = 120
# 旧快照只存了需求 id（没有文档 / 模块坐标）时，逐条回查需求坐标的条数上限。
_SOURCE_REQUIREMENT_LOOKUPS = 5


def _split_module_path(raw: Any) -> list[str]:
    """测试用例 module 字段（` / ` 分隔的多级路径）→ 目录段；反斜杠同样当分隔符，空白折叠。"""
    segments: list[str] = []
    for part in re.split(r"[\\/]", str(raw or "")):
        text = " ".join(part.split())
        if text:
            segments.append(text)
    return segments


def source_case_directory(
    case: Mapping[str, Any],
    coords_by_requirement: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[str]:
    """测试用例在其左侧树里的目录链（不含需求点这一层叶子）——UI 自动化按它复制目录并归档。

    测试用例插件的树是「需求文档 → 功能模块 → 需求点」+「未关联需求 → 模块路径」：
    - 关联了需求（取首条带坐标的需求）：[文档名, 功能模块名]；用例自己的模块路径首段与功能
      模块同名时，把余下各段接在后面（「登录 / 异常登录」→ [文档, 登录, 异常登录]），不同名
      的模块路径不参与（以需求坐标为准）；
    - 没有任何带坐标的需求：用例自己的模块路径；也没有 = 未分类，返回空目录链。
    快照缺坐标（旧数据只存需求 id）或名字不全（旧批次只有 documentId / moduleName）时用
    ``coords_by_requirement``（需求 id → 坐标）回补；名字最终仍取不到就不落这一级——
    **绝不拿 documentId / moduleId 当目录名**（裸 id 目录是用户不可读的脏数据）。
    相邻同名段折叠（文档与功能模块同名不产生「A / A」），最多 SOURCE_DIRECTORY_MAX_DEPTH 段。
    """
    refs = case.get("requirements") if isinstance(case.get("requirements"), list) else []
    segments: list[str] | None = None
    for ref in refs:
        if not isinstance(ref, Mapping):
            continue
        ref_id = clean_text(ref.get("id"), max_len=128)
        if not ref_id:
            continue
        # 快照坐标优先（保存时的归属），缺了才用回补的当前坐标。
        merged = {**(coords_by_requirement or {}).get(ref_id, {}), **{k: v for k, v in ref.items() if v}}
        document = clean_text(merged.get("documentName"), max_len=_SOURCE_DIRECTORY_SEGMENT_CHARS)
        module = clean_text(merged.get("moduleName"), max_len=_SOURCE_DIRECTORY_SEGMENT_CHARS)
        if document or module:
            segments = [text for text in (document, module) if text]
            break
    own = _split_module_path(case.get("module"))
    if segments is None:
        segments = own
    elif own and segments[-1].casefold() == own[0].casefold():
        segments = [*segments, *own[1:]]
    out: list[str] = []
    for segment in segments:
        text = segment[:_SOURCE_DIRECTORY_SEGMENT_CHARS].strip()
        if not text or (out and out[-1].casefold() == text.casefold()):
            continue
        out.append(text)
        if len(out) >= SOURCE_DIRECTORY_MAX_DEPTH:
            break
    return out

UI_BROWSER_OPEN_TOOL_NAME = "wharttest__ui_browser_open"
UI_BROWSER_STEP_TOOL_NAME = "wharttest__ui_browser_step"
UI_BROWSER_SAVE_CASE_TOOL_NAME = "wharttest__ui_browser_save_case"
UI_BROWSER_CLOSE_TOOL_NAME = "wharttest__ui_browser_close"

UI_BROWSER_TOOL_NAMES: frozenset[str] = frozenset(
    {
        UI_BROWSER_OPEN_TOOL_NAME,
        UI_BROWSER_STEP_TOOL_NAME,
        UI_BROWSER_SAVE_CASE_TOOL_NAME,
        UI_BROWSER_CLOSE_TOOL_NAME,
    }
)
UI_BROWSER_WRITE_TOOL_NAMES: frozenset[str] = UI_BROWSER_TOOL_NAMES

# Steps and close happen strictly inside an already-approved open session owned by the caller;
# exempt them from the default "写操作需审批" prompt so multi-step exploration isn't interrupted
# on every single click (explicit ask/deny rules and "全部需审批" still take precedence).
SELF_MANAGED_UI_BROWSER_SESSION_TOOLS: frozenset[str] = frozenset(
    {
        UI_BROWSER_STEP_TOOL_NAME,
        UI_BROWSER_CLOSE_TOOL_NAME,
    }
)

UI_BROWSER_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": UI_BROWSER_OPEN_TOOL_NAME,
        "label": "UI 自动化 · 打开节点探索浏览器",
        "mode": "写",
        "approval": "always",
        "category": "UI 自动化",
        "risk": "中风险",
        "scope": "ui_automation",
        "projectMcpGovernable": True,
        "description": (
            "在所选执行节点上启动持久 Playwright 浏览器会话（支持有头/无头）并打开项目环境起始页，"
            "返回 exploreSessionId、当前页经 Playwright 验活的可交互元素清单（带 ref 与定位器）、"
            "环境测试账号与可选截图。供 AI 按「操作一步、看一步结果」的方式真实探索页面并录制可执行 UI 用例。"
        ),
    },
    {
        "name": UI_BROWSER_STEP_TOOL_NAME,
        "label": "UI 自动化 · 节点单步操作浏览器",
        "mode": "写",
        "approval": "never",
        "category": "UI 自动化",
        "risk": "低风险",
        "scope": "ui_automation",
        "projectMcpGovernable": True,
        "description": (
            "在已打开的节点探索浏览器会话（exploreSessionId）里真实执行 1 步或一组（steps，1–20 步）Playwright 操作"
            "（goto / click / dblclick / fill / type / clear / upload / press / select / check / uncheck / "
            "hover / wait / scroll / assert / extract / screenshot / network / scan_apis）。表单多字段填写+提交+断言推荐直接传 steps 数组在单次往返内批量跑完（遇错即停并返回最新现场，节省 60%+ 轮次）；upload 动作需传 fileId（来自 "
            "wharttest__ui_browser_open 返回的 uploadFiles 或任务数据段 files 里已上传的项目文件，禁止编造），"
            "ref / locator 指向文件输入框（input[type=file]，常见为隐藏的原生 input）；缺文件时先向用户说明，"
            "不要猜测 fileId。每步会自动捕获并脱敏页面触发的 "
            "XHR/Fetch 接口请求摘要（networkRequests）；传 action='scan_apis' 可主动探测同源 OpenAPI/Swagger 文档与已加载前端 JS 中的静态接口路径并合并进 capturedApis（扫不出也不报错，不记入 UI 步骤）；"
            "传 action='network' 可随时拉取整场会话去重汇总的 "
            "capturedApis（不记入 UI 用例步骤），配合 wharttest__api_testing_import_apis 直接落库接口清单。"
            "其余操作仅执行成功时服务端才会将该步与实际命中的定位器记入轨迹（recordedStepIndex）。"
        ),
    },
    {
        "name": UI_BROWSER_SAVE_CASE_TOOL_NAME,
        "label": "UI 自动化 · 保存探索录制用例",
        "mode": "写",
        "approval": "always",
        "category": "UI 自动化",
        "risk": "中风险",
        "scope": "ui_automation",
        "projectMcpGovernable": True,
        "description": (
            "把节点探索会话里服务端实际见证执行通过的步骤轨迹（recordedStepIndex）整理保存为"
            "真实可执行的 UI 自动化用例并落库：禁止编造任何未在节点浏览器中真实操作成功过的元素或定位器，"
            "可用 stepIndices 剔除中间试错步并用 stepNames 润色步骤名称；默认保存后自动关闭探索浏览器。"
        ),
    },
    {
        "name": UI_BROWSER_CLOSE_TOOL_NAME,
        "label": "UI 自动化 · 关闭节点探索浏览器",
        "mode": "写",
        "approval": "never",
        "category": "UI 自动化",
        "risk": "低风险",
        "scope": "ui_automation",
        "projectMcpGovernable": True,
        "description": (
            "关闭指定的节点探索浏览器会话并清理节点临时目录（若仍保留着 casegen_job 并发占位也一并释放）。"
        ),
    },
)


# ---------------------------------------------------------------------------
# Input Schemas
# ---------------------------------------------------------------------------

class UiBrowserLocatorInput(BaseModel):
    strategy: Literal["css", "xpath", "testid", "role", "text", "label", "placeholder"] = Field(
        default="css",
        description="定位策略：css / xpath / testid / role / text / label / placeholder。",
    )
    value: str = Field(
        min_length=1,
        max_length=500,
        description="定位器表达式（如 '#loginEmail'、'button:登 录'、'请输入邮箱'）。",
    )


class UiBrowserOpenInput(ProjectScopedToolInput):
    environmentId: str | None = Field(
        default=None,
        max_length=80,
        description="项目环境 ID（如 env-xxx）；省略时使用目标项目的默认环境。",
    )
    nodeId: str | None = Field(
        default=None,
        max_length=80,
        description="执行节点 ID（如 node-xxx）；省略且仅有一个在线节点时自动选用。",
    )
    startUrl: str | None = Field(
        default=None,
        max_length=1000,
        description="可选起始页面路径或完整 URL（如 '/app/projects'）；省略时打开环境 baseUrl。",
    )
    headless: bool = Field(
        default=True,
        description="是否以无头模式运行浏览器；false 为有头模式（会在节点桌面弹出可见浏览器窗口）。",
    )
    captureScreenshot: bool = Field(
        default=False,
        description="是否在打开首页后附带页面截图（仅视觉模型生效；非视觉模型会自动省略并按元素清单继续）。",
    )
    runKey: str | None = Field(
        default=None,
        max_length=200,
        description="可选页面转交并发占位钥匙（来自转交数据段，用于保存/关闭后自动释放占位）。",
    )
    reuseAuthFromSessionId: str | None = Field(
        default=None,
        max_length=80,
        description="可选：复用同用户、同项目、同节点上另一个已登录探索会话的登录态（cookies/localStorage），供子智能体按模块并行探索或免重复登录开启新会话。",
    )


class UiBrowserBatchSubStepInput(BaseModel):
    """单条批量微步骤（用于同页多字段填表 + 提交 + 断言一次往返跑完）。"""

    action: Literal[
        "goto",
        "click",
        "dblclick",
        "fill",
        "type",
        "clear",
        "press",
        "select",
        "check",
        "uncheck",
        "hover",
        "wait",
        "scroll",
        "screenshot",
        "extract",
        "assert",
    ] = Field(description="微步骤动作类型。")
    name: str | None = Field(default=None, max_length=200, description="步骤可读名称。")
    ref: str | None = Field(default=None, max_length=20, description="当前页元素短引用（如 'e1'）。")
    locator: UiBrowserLocatorInput | None = Field(default=None, description="可选显式定位器。")
    value: str | None = Field(default=None, max_length=2000, description="输入值/URL/按键/等待毫秒等。")
    assertType: Literal[
        "visible",
        "hidden",
        "enabled",
        "disabled",
        "checked",
        "textContains",
        "textEquals",
        "valueEquals",
        "attrEquals",
        "urlContains",
        "urlEquals",
        "titleContains",
        "countEquals",
    ] | None = Field(default=None, description="action='assert' 时的断言类型。")
    expected: str | None = Field(default=None, max_length=1000, description="action='assert' 时的预期值。")
    attrName: str | None = Field(default=None, max_length=80, description="HTML 属性名。")
    extractSource: Literal["text", "value", "attr", "url", "title", "count"] | None = Field(
        default=None, description="提取来源。"
    )
    extractVar: str | None = Field(default=None, max_length=64, description="提取保存的变量名。")
    timeoutMs: int = Field(default=12000, ge=1000, le=60000, description="单步超时（毫秒）。")


class UiBrowserStepInput(ProjectScopedToolInput):
    exploreSessionId: str = Field(
        min_length=1,
        max_length=80,
        description="wharttest__ui_browser_open 返回的 exploreSessionId。",
    )
    action: Literal[
        "goto",
        "click",
        "dblclick",
        "fill",
        "type",
        "clear",
        "upload",
        "press",
        "select",
        "check",
        "uncheck",
        "hover",
        "wait",
        "scroll",
        "screenshot",
        "extract",
        "assert",
        "network",
        "scan_apis",
    ] | None = Field(
        default=None,
        description=(
            "单步动作类型（与 steps 二选一：填表+提交+断言推荐直接传 steps 批量执行；传 network 读取会话已捕获的去重接口清单；"
            "传 scan_apis 主动探测同源 OpenAPI/Swagger 文档与前端 JS 静态接口路径并合并进接口清单，可选 value 传自定义探测路径如 '/api/v3/api-docs'；"
            "network 与 scan_apis 均不记入 UI 步骤；upload 需同时提供 fileId 与指向 input[type=file] 的 ref / locator）。"
        ),
    )
    steps: list[UiBrowserBatchSubStepInput] | None = Field(
        default=None,
        min_length=1,
        max_length=20,
        description="批量微步骤（1–20 步，与 action 二选一）：一次工具调用按序执行完当前页多字段 fill/select/click/assert，遇错即停并返回最新现场快照。",
    )
    fileId: str | None = Field(
        default=None,
        max_length=128,
        description=(
            "action='upload' 时必填：要上传的项目文件 ID，取自 wharttest__ui_browser_open 返回的 uploadFiles "
            "或任务数据段 files 里的 id；禁止编造，没有匹配文件时先向用户说明或请其上传测试文件。"
        ),
    )
    name: str | None = Field(
        default=None,
        max_length=200,
        description="本步骤的可读中文/英文名称（例如「输入管理员邮箱」「点击登录按钮」），会随成功轨迹保留进用例。",
    )
    ref: str | None = Field(
        default=None,
        max_length=20,
        description="优先使用上一步返回 elements 里的元素短引用（如 'e1'、'e5'），服务端会自动解析其已验活定位器，避免手写拼错。",
    )
    locator: UiBrowserLocatorInput | None = Field(
        default=None,
        description="显式定位器（当不用 ref 或需自定义断言/CSS/Role 定位器时提供）。",
    )
    value: str | None = Field(
        default=None,
        max_length=2000,
        description="输入文本 / 目标 URL（goto）/ 按键名（press，如 'Enter'）/ 下拉选项值（select）/ 等待毫秒或状态（wait）。支持环境变量 {{var}}。",
    )
    assertType: Literal[
        "visible",
        "hidden",
        "enabled",
        "disabled",
        "checked",
        "textContains",
        "textEquals",
        "valueEquals",
        "attrEquals",
        "urlContains",
        "urlEquals",
        "titleContains",
        "countEquals",
    ] | None = Field(
        default=None,
        description="action='assert' 时的断言类型（默认 visible；验证跳转常用 urlContains / visible / textContains）。",
    )
    expected: str | None = Field(
        default=None,
        max_length=1000,
        description="action='assert' 时的预期值（如 urlContains='/projects' 或 textContains='创建成功'）。",
    )
    attrName: str | None = Field(
        default=None,
        max_length=80,
        description="attrEquals / extract(attr) 时要读取的 HTML 属性名（默认 href）。",
    )
    extractSource: Literal["text", "value", "attr", "url", "title", "count"] | None = Field(
        default=None,
        description="action='extract' 时的提取来源。",
    )
    extractVar: str | None = Field(
        default=None,
        max_length=64,
        description="action='extract' 时保存到的变量名。",
    )
    timeoutMs: int = Field(
        default=DEFAULT_STEP_TIMEOUT_MS,
        ge=1000,
        le=60_000,
        description="单步等待超时（毫秒，默认 12000，范围 1000–60000）。",
    )
    captureScreenshot: bool = Field(
        default=False,
        description="本步完成后是否截取当前视口截图供视觉模型查看（按需开启，节省上下文）。",
    )


class UiBrowserStepNameOverride(BaseModel):
    stepIndex: int = Field(ge=1, description="recordedStepIndex 序号。")
    name: str = Field(min_length=1, max_length=200, description="润色后的步骤名称。")


class UiBrowserSaveCaseInput(ProjectScopedToolInput):
    exploreSessionId: str = Field(
        min_length=1,
        max_length=80,
        description="wharttest__ui_browser_open 返回的 exploreSessionId。",
    )
    name: str = Field(
        min_length=1,
        max_length=200,
        description="要保存的 UI 自动化用例名称（例如「管理员账号密码登录并创建测试项目」）。",
    )
    module: str | None = Field(
        default=None,
        max_length=100,
        description=(
            "所属功能模块名（如「登录认证」）。任务数据段带 sources（参考的测试用例）时不要填："
            "改传 sourceCaseId，用例会按该测试用例的目录结构自动归档。"
        ),
    )
    sourceCaseId: str | None = Field(
        default=None,
        max_length=128,
        description=(
            "参考的测试用例 ID（取自任务数据段 sources 里对应条目的 id）。传入后本用例按该测试用例"
            "在「测试用例」里的目录结构归档：目录在 UI 自动化里按原层级复制，用例放到对应目录下。"
        ),
    )
    sourceCaseCode: str | None = Field(
        default=None,
        max_length=64,
        description="参考的测试用例编号（如 TC-0012）；没有 caseId 时可改传它。",
    )
    priority: Literal["P0", "P1", "P2"] = Field(
        default="P1",
        description="用例优先级：P0 / P1 / P2。",
    )
    description: str | None = Field(
        default=None,
        max_length=1000,
        description="用例简要说明或覆盖场景摘要。",
    )
    projectVersionId: str | None = Field(
        default=None,
        max_length=80,
        description="项目版本 ID；省略时落入目标项目最新未归档版本。",
    )
    stepIndices: list[int] | None = Field(
        default=None,
        max_length=120,
        description=(
            "可选：从服务端已记录通过的步骤序号（recordedStepIndex）里精选并按序排列要写入用例的步骤；"
            "省略时按序保存全部通过步骤。只能引用实际执行通过的序号，严禁编造未执行步骤。"
        ),
    )
    stepNames: list[UiBrowserStepNameOverride] | None = Field(
        default=None,
        max_length=120,
        description="可选：为部分 recordedStepIndex 润色更清晰的步骤名称（不改动作和定位器）。",
    )
    closeBrowser: bool = Field(
        default=True,
        description="保存成功后是否自动关闭节点探索浏览器（默认 true；若还要继续录制下一条用例可传 false）。",
    )
    language: Literal["zh", "en"] = Field(default="zh", description="语言偏好。")


class UiBrowserCloseInput(ProjectScopedToolInput):
    exploreSessionId: str = Field(
        min_length=1,
        max_length=80,
        description="要关闭的 exploreSessionId。",
    )


# ---------------------------------------------------------------------------
# Tool Builder
# ---------------------------------------------------------------------------

def error_payload(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "code": str(code or "error"), "message": str(message or "")}


def _attach_multimodal_screenshot(
    payload: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    label: str,
) -> None:
    shot_b64 = str(snapshot.pop("screenshotB64", "") or "").strip()
    if shot_b64:
        payload["_multimodalImages"] = [
            {
                "mediaType": "image/jpeg",
                "dataB64": shot_b64,
                "name": label,
            }
        ]
        payload["hasScreenshot"] = True


def _format_upload_files(items: Any, *, limit: int = 30) -> list[dict[str, Any]]:
    """Project base-file metadata for upload steps (metadata only, never bytes)."""
    out: list[dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        file_id = str(item.get("id") or item.get("fileId") or "").strip()
        if not file_id:
            continue
        out.append(
            {
                "fileId": file_id,
                "filename": clean_text(item.get("filename") or "file", max_len=200),
                "contentType": clean_text(item.get("contentType") or "", max_len=120),
                "size": int(item.get("size") or 0),
                "purpose": clean_text(item.get("purpose") or "", max_len=40),
                "createdAt": str(item.get("createdAt") or ""),
            }
        )
        if len(out) >= limit:
            break
    return out


def _format_test_accounts(environment: dict[str, Any] | None) -> list[dict[str, str]]:
    if not isinstance(environment, dict):
        return []
    out: list[dict[str, str]] = []
    for item in environment.get("testAccounts") or []:
        if not isinstance(item, dict):
            continue
        account = str(item.get("account") or "").strip()
        if not account:
            continue
        out.append(
            {
                "account": account,
                "password": str(item.get("password") or ""),
                "role": str(item.get("role") or ""),
            }
        )
    return out


def build_ui_browser_tools(
    *,
    deps: DomainDeps,
    default_project_version: Any | None = None,
    session_manager: NodeBrowserSessionManager | None = None,
) -> list[ToolDefinition]:
    """Build the 4 interactive node-Playwright exploration & recording tools."""
    manager = session_manager or DEFAULT_BROWSER_SESSION_MANAGER

    def _current_user_id() -> str:
        fn = deps.current_user_id
        if callable(fn):
            try:
                uid = str(fn() or "").strip()
                if uid:
                    return uid
            except Exception:  # noqa: BLE001
                pass
        return "u-admin"

    async def _default_version(tenant_id: str, project_id: str) -> str:
        if callable(default_project_version):
            try:
                raw = default_project_version(tenant_id, project_id)
                if inspect.isawaitable(raw):
                    raw = await raw
                vid = str(raw or "").strip()
                if vid:
                    return vid
            except Exception:  # noqa: BLE001
                pass
        return ""

    async def _require_node_and_env(
        *,
        tenant_id: str,
        project_id: str,
        user_id: str,
        node_id: str | None,
        environment_id: str | None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, tuple[str, ...]]:
        if deps.node_gateway is None or deps.resolve_execution_node is None:
            raise DomainActionError(
                "node_gateway_unavailable",
                "当前运行环境未注入执行节点通道，无法在节点上启动交互式浏览器。",
            )
        try:
            node_res = deps.resolve_execution_node(tenant_id, user_id, node_id)
            if inspect.isawaitable(node_res):
                node_res = await node_res
        except ServiceError as exc:
            raise DomainActionError(exc.code, exc.message) from exc
        if not isinstance(node_res, dict):
            raise DomainActionError("node_resolve_failed", "执行节点解析返回异常。")
        if "candidates" in node_res and not node_res.get("node"):
            return node_res, None, ()
        node = node_res.get("node")
        if not isinstance(node, dict) or not node.get("nodeId"):
            raise DomainActionError("node_not_found", "未找到可用的在线执行节点。")

        env_dict: dict[str, Any] | None = None
        outbound_targets: tuple[str, ...] = ()
        if deps.resolve_project_environment is not None:
            try:
                env_res = deps.resolve_project_environment(tenant_id, project_id, environment_id)
                if inspect.isawaitable(env_res):
                    env_res = await env_res
            except ServiceError as exc:
                raise DomainActionError(exc.code, exc.message) from exc
            if isinstance(env_res, dict):
                raw_env = env_res.get("environment") if "environment" in env_res else env_res
                if isinstance(raw_env, dict):
                    env_dict = raw_env
                raw_targets = env_res.get("outboundTargets")
                if isinstance(raw_targets, (list, tuple)):
                    outbound_targets = tuple(str(t).strip() for t in raw_targets if str(t).strip())
        return node, env_dict, outbound_targets

    async def _recheck_node_access(tenant_id: str, user_id: str, node_id: str) -> None:
        if deps.node_gateway is None or deps.resolve_execution_node is None:
            raise DomainActionError("node_gateway_unavailable", "当前运行环境未注入执行节点通道。")
        try:
            res = deps.resolve_execution_node(tenant_id, user_id, node_id)
            if inspect.isawaitable(res):
                await res
        except ServiceError as exc:
            raise DomainActionError(exc.code, exc.message) from exc

    async def _release_casegen_lock_best_effort(project_id: str, run_key: str) -> None:
        if not run_key:
            return
        try:
            await invoke_action(
                deps,
                UI_AUTOMATION_PLUGIN_ID,
                "ai/page-run-delete",
                {"kind": UI_CASEGEN_PAGE_RUN_KIND, "runKey": run_key},
                project_id=project_id,
                action_label="释放用例生成并发占位",
            )
        except Exception:  # noqa: BLE001
            pass

    async def _requirement_coordinates(
        project_id: str, refs: Any
    ) -> dict[str, dict[str, str]]:
        """关联需求快照里缺坐标的需求（旧数据只存了 id）→ 按需求 id 回查当前坐标。

        每条缺坐标的需求查一次需求插件；任何一条查不到都跳过（需求已删除 / 插件停用），
        不影响保存。
        """
        coords: dict[str, dict[str, str]] = {}
        if not isinstance(refs, list):
            return coords
        for ref in refs:
            if len(coords) >= _SOURCE_REQUIREMENT_LOOKUPS:
                break
            if not isinstance(ref, Mapping):
                continue
            ref_id = clean_text(ref.get("id"), max_len=128)
            if not ref_id:
                continue
            # 名字齐了才跳过：有 id 缺名字的半截快照（工具链旧批次没存 documentName）也要回查，
            # 否则下游取名会退化成裸 id 建目录（线上出现过「doc-xxx」目录）。
            if str(ref.get("documentName") or "").strip() and str(ref.get("moduleName") or "").strip():
                continue
            try:
                detail = await invoke_action(
                    deps,
                    REQUIREMENTS_PLUGIN_ID,
                    "requirements/get",
                    {"id": ref_id},
                    project_id=project_id,
                    action_label="参考用例的需求坐标查询",
                )
            except DomainActionError:
                continue
            requirement = detail.get("requirement") if isinstance(detail.get("requirement"), dict) else None
            if requirement is None:
                continue
            coords[ref_id] = {
                key: str(requirement.get(key) or "")
                for key in ("documentId", "documentName", "moduleId", "moduleName")
            }
        return coords

    async def _source_case_directory(
        *, project_id: str, case_id: str, case_code: str
    ) -> tuple[list[str] | None, dict[str, str]]:
        """参考测试用例 → (目录链, 来源引用)。

        目录链交给 UI 自动化 worker 逐级复制并归档（cases/apply-ai 的 modulePath）。查询失败
        （测试用例插件停用 / 未授权 / 用例已删除）返回 ``(None, {})``：不阻断保存，回落到模型
        给的 module；空目录链表示来源用例未分类，照常以来源为准（落未分组）。
        """
        try:
            detail = await invoke_action(
                deps,
                TEST_CASES_PLUGIN_ID,
                "cases/tool-get",
                {"caseId": case_id or None, "caseCode": case_code or None},
                project_id=project_id,
                action_label="参考测试用例查询",
            )
        except DomainActionError:
            return None, {}
        source = detail.get("case") if isinstance(detail.get("case"), dict) else None
        if not source:
            return None, {}
        coords = await _requirement_coordinates(project_id, source.get("requirements"))
        return source_case_directory(source, coords_by_requirement=coords), {
            "caseId": clean_text(source.get("id"), max_len=64),
            "caseCode": clean_text(source.get("code"), max_len=64),
        }

    async def _browser_open(payload: UiBrowserOpenInput) -> dict[str, Any]:
        try:
            tenant_id, project_id, project_name = resolve_project_or_error(deps, payload_project_id(payload))
            user_id = _current_user_id()
            node_or_candidates, env_dict, outbound_targets = await _require_node_and_env(
                tenant_id=tenant_id,
                project_id=project_id,
                user_id=user_id,
                node_id=clean_text(payload.nodeId, max_len=80).strip() or None,
                environment_id=clean_text(payload.environmentId, max_len=80).strip() or None,
            )
            if "candidates" in node_or_candidates and not node_or_candidates.get("nodeId"):
                return {
                    "ok": False,
                    "code": "node_selection_required",
                    "message": "当前有多个在线执行节点，请明确指定 nodeId 后再打开浏览器。",
                    "onlineNodes": node_or_candidates["candidates"],
                }

            node = node_or_candidates
            start_url = clean_text(payload.startUrl, max_len=1000).strip()
            if not start_url and not str((env_dict or {}).get("baseUrl") or "").strip():
                raise DomainActionError(
                    "environment_required",
                    "请提供项目环境（含 baseUrl）或显式传入 startUrl。",
                )

            run_key = clean_text(payload.runKey, max_len=200).strip()
            reuse_from = clean_text(payload.reuseAuthFromSessionId, max_len=80).strip() or None
            session, snap = await manager.open_session(
                node_gateway=deps.node_gateway,
                tenant_id=tenant_id,
                project_id=project_id,
                user_id=user_id,
                node_id=str(node["nodeId"]),
                node_name=str(node.get("name") or node["nodeId"]),
                os_name=str(node.get("osName") or ""),
                environment=env_dict,
                start_url=start_url,
                headless=bool(payload.headless),
                capture_screenshot=bool(payload.captureScreenshot),
                allowed_targets=outbound_targets,
                casegen_run_key=run_key,
                reuse_auth_from_session_id=reuse_from,
            )
            if run_key:
                # Adopt handoff placeholder best-effort so list page polling stays aware of the live task.
                try:
                    await invoke_action(
                        deps,
                        UI_AUTOMATION_PLUGIN_ID,
                        "ai/page-run-save",
                        {
                            "kind": UI_CASEGEN_PAGE_RUN_KIND,
                            "runKey": run_key,
                            "progress": {"stage": "exploring", "exploreSessionId": session.session_id},
                            "acquire": True,
                            "adoptHandoff": True,
                        },
                        project_id=project_id,
                        action_label="认领页面探索占位",
                    )
                except Exception:  # noqa: BLE001
                    pass

            upload_files: list[dict[str, Any]] = []
            if deps.list_project_files is not None:
                try:
                    listed = deps.list_project_files(tenant_id, project_id, 30)
                    if inspect.isawaitable(listed):
                        listed = await listed
                    upload_files = _format_upload_files(listed)
                except Exception:  # noqa: BLE001 - advisory file list must never block opening the browser
                    upload_files = []

            result: dict[str, Any] = {
                "ok": True,
                "exploreSessionId": session.session_id,
                "project": {"id": project_id, "name": project_name},
                "uploadFiles": upload_files,
                "node": {
                    "nodeId": session.node_id,
                    "name": session.node_name,
                    "osName": session.os_name,
                },
                "environment": {
                    "id": str((env_dict or {}).get("id") or ""),
                    "name": str((env_dict or {}).get("name") or ""),
                    "baseUrl": session.base_url,
                    "testAccounts": _format_test_accounts(env_dict),
                    "variableKeys": sorted(session.variables.keys()),
                },
                "headless": session.headless,
                **({"authReusedFrom": reuse_from} if reuse_from else {}),
                "recordedStepsTotal": len(session.recorded_steps),
                "recordedStepIndex": 1,
                "recordedStep": {
                    "stepIndex": 1,
                    "action": "goto",
                    "name": session.recorded_steps[0]["name"],
                    "value": session.recorded_steps[0]["value"],
                },
                **snap,
                "guidance": (
                    "浏览器已在节点上打开并停留在起始页（stepIndex=1 已自动记录为打开起始页面 goto 步骤）。"
                    "接下来请逐步调用 wharttest__ui_browser_step 真实操作页面（优先传 elements 中的 ref，"
                    "每次一步并观察返回的新页面元素与 networkRequests 捕获的接口）；页面需要上传文件时，"
                    "调用 wharttest__ui_browser_step 传 action='upload'、fileId（取自 uploadFiles 或任务数据段 files）、"
                    "并用 ref 或 locator 指向文件输入框（input[type=file]，含隐藏的原生 file input）；"
                    "没有匹配的 fileId 时先向用户说明，禁止编造；可随时传 action='network' "
                    "获取整场会话去重接口清单并用 wharttest__api_testing_import_apis 落库；完成操作并做好断言验证后，"
                    "调用 wharttest__ui_browser_save_case 将已通过的真实轨迹落库为用例（传 stepIndices 时请包含 1，服务端也会兜底确保首步为 goto）。"
                ),
            }
            _attach_multimodal_screenshot(result, result, label=f"{session.session_id}-open.jpg")
            return result
        except DomainActionError as exc:
            return error_payload(exc.code, exc.message)
        except ServiceError as exc:
            return error_payload(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001
            logger.exception("ui_browser_open failed")
            return error_payload("browser_open_failed", clean_text(str(exc), max_len=400))

    async def _browser_step(payload: UiBrowserStepInput) -> dict[str, Any]:
        try:
            tenant_id, project_id, _ = resolve_project_or_error(deps, payload_project_id(payload))
            user_id = _current_user_id()
            session = await manager.get_owned_session(
                payload.exploreSessionId,
                tenant_id=tenant_id,
                project_id=project_id,
                user_id=user_id,
            )
            await _recheck_node_access(tenant_id, user_id, session.node_id)

            if payload.steps:
                if payload.action is not None:
                    raise DomainActionError(
                        "ambiguous_step_mode",
                        "不能同时传入 action 与 steps，请选择单步（action）或批量微步骤（steps）。",
                    )
                batch_dicts = [s.model_dump(exclude_none=True) for s in payload.steps]
                step_res = await manager.execute_batch_steps(
                    node_gateway=deps.node_gateway,
                    session=session,
                    steps=batch_dicts,
                    capture_screenshot=bool(payload.captureScreenshot),
                    screenshot_on_fail=True,
                )
                result = {
                    "exploreSessionId": session.session_id,
                    "action": "batch",
                    **step_res,
                }
                _attach_multimodal_screenshot(
                    result,
                    result,
                    label=f"{session.session_id}-batch-{session.seq}.jpg",
                )
                return result

            if not payload.action:
                raise DomainActionError(
                    "missing_step_action",
                    "请传入单步动作 action，或传入批量微步骤数组 steps。",
                )

            loc_dict = (
                {"strategy": payload.locator.strategy, "value": payload.locator.value}
                if payload.locator is not None
                else None
            )
            upload_file: dict[str, Any] | None = None
            if payload.action == "upload":
                file_id = str(payload.fileId or "").strip()
                if not file_id:
                    raise DomainActionError(
                        "missing_file_id",
                        "upload 动作必须提供 fileId：从 wharttest__ui_browser_open 返回的 uploadFiles 或任务数据段 files 中选择已上传文件。",
                    )
                if deps.read_project_file is None:
                    raise DomainActionError(
                        "file_store_unavailable",
                        "当前运行环境未接入基座文件服务，无法执行上传步骤。",
                    )
                loaded = deps.read_project_file(tenant_id, project_id, file_id)
                if inspect.isawaitable(loaded):
                    loaded = await loaded
                if not isinstance(loaded, dict) or not loaded.get("content"):
                    raise DomainActionError(
                        "file_not_found",
                        "上传步骤引用的文件不存在或已被删除，请重新上传后再试。",
                    )
                upload_file = {
                    "fileId": file_id,
                    "fileName": str(loaded.get("filename") or "file").strip()[:200] or "file",
                    "content": bytes(loaded.get("content") or b""),
                }
            step_res = await manager.execute_step(
                node_gateway=deps.node_gateway,
                session=session,
                action=payload.action,
                name=payload.name or "",
                ref=payload.ref or "",
                locator=loc_dict,
                value=payload.value or "",
                assert_type=payload.assertType or "",
                expected=payload.expected or "",
                attr_name=payload.attrName or "",
                extract_source=payload.extractSource or "",
                extract_var=payload.extractVar or "",
                timeout_ms=payload.timeoutMs,
                capture_screenshot=bool(payload.captureScreenshot),
                screenshot_on_fail=True,
                upload_file=upload_file,
            )
            result: dict[str, Any] = {
                "exploreSessionId": session.session_id,
                "action": payload.action,
                **step_res,
            }
            _attach_multimodal_screenshot(
                result,
                result,
                label=f"{session.session_id}-step-{session.seq}.jpg",
            )
            return result
        except DomainActionError as exc:
            return error_payload(exc.code, exc.message)
        except ServiceError as exc:
            return error_payload(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001
            logger.exception("ui_browser_step failed")
            return error_payload("browser_step_failed", clean_text(str(exc), max_len=400))

    async def _browser_save_case(payload: UiBrowserSaveCaseInput) -> dict[str, Any]:
        try:
            tenant_id, project_id, project_name = resolve_project_or_error(deps, payload_project_id(payload))
            user_id = _current_user_id()
            session = await manager.get_owned_session(
                payload.exploreSessionId,
                tenant_id=tenant_id,
                project_id=project_id,
                user_id=user_id,
            )

            name_overrides: dict[int, str] = {}
            for ov in payload.stepNames or []:
                name_overrides[int(ov.stepIndex)] = ov.name

            verified_steps = manager.build_verified_case_steps(
                session,
                step_indices=payload.stepIndices,
                step_names=name_overrides,
            )

            version_id = clean_text(payload.projectVersionId, max_len=80).strip() or await _default_version(
                tenant_id, project_id
            )
            if not version_id:
                raise DomainActionError("version_required", "未能解析当前项目版本 ID，请显式指定 projectVersionId。")

            # 「从测试用例导入」生成：带了参考测试用例就按它在测试用例插件里的目录结构归档
            # （目录链交给 worker 逐级复制），模型自己填的 module 不再参与。
            directory: list[str] | None = None
            source_ref: dict[str, str] = {}
            if payload.sourceCaseId or payload.sourceCaseCode:
                directory, source_ref = await _source_case_directory(
                    project_id=project_id,
                    case_id=clean_text(payload.sourceCaseId or "", max_len=128).strip(),
                    case_code=clean_text(payload.sourceCaseCode or "", max_len=64).strip(),
                )
            case_entry: dict[str, Any] = {
                "name": clean_text(payload.name, max_len=200).strip(),
                "priority": payload.priority,
                "description": clean_text(payload.description or "", max_len=1000).strip(),
                "steps": verified_steps,
            }
            if directory is None:
                case_entry["module"] = clean_text(payload.module or "", max_len=100).strip()
            else:
                if directory:
                    case_entry["modulePath"] = directory
                if source_ref:
                    case_entry["sourceRef"] = source_ref
            applied = await invoke_action(
                deps,
                UI_AUTOMATION_PLUGIN_ID,
                "cases/apply-ai",
                {
                    "projectVersionId": version_id,
                    "items": [case_entry],
                    "origin": "ai",
                    "language": payload.language,
                },
                project_id=project_id,
                action_label="保存节点探索录制的 UI 用例",
            )
            created_list = [c for c in (applied.get("created") or []) if isinstance(c, dict)]
            skipped_list = [s for s in (applied.get("skipped") or []) if isinstance(s, dict)]

            created_summary = [
                {
                    "id": str(item.get("id") or ""),
                    "code": str(item.get("code") or ""),
                    "name": str(item.get("name") or ""),
                    "module": str(item.get("module") or ""),
                    "priority": str(item.get("priority") or ""),
                    "stepCount": len(item.get("steps") or verified_steps),
                }
                for item in created_list
            ]
            if not created_summary and skipped_list:
                # 保留探索会话不关闭，方便 AI 换一个不重名的用例名立即重试保存而无需重新探索。
                reason = str(skipped_list[0].get("reason") or "duplicate")
                return {
                    "ok": False,
                    "code": "case_duplicate" if reason == "duplicate" else "case_skipped",
                    "message": (
                        f"用例「{case_entry['name']}」在当前版本已存在同名用例（已跳过），"
                        "探索会话仍保持打开，请换一个不重名的用例名称再次调用 wharttest__ui_browser_save_case。"
                        if reason == "duplicate"
                        else f"用例保存被跳过（原因：{reason}），探索会话仍保持打开。"
                    ),
                    "skipped": skipped_list,
                    "browserClosed": False,
                }

            closed_browser = False
            if payload.closeBrowser:
                await manager.close_session(
                    node_gateway=deps.node_gateway,
                    session_id=session.session_id,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    user_id=user_id,
                )
                closed_browser = True
                await _release_casegen_lock_best_effort(project_id, session.casegen_run_key)
            elif created_list:
                # Release handoff lock once at least one case is persisted so list auto-refreshes cleanly.
                await _release_casegen_lock_best_effort(project_id, session.casegen_run_key)

            return {
                "ok": True,
                "project": {"id": project_id, "name": project_name},
                "projectVersionId": version_id,
                "nodeId": session.node_id,
                "createdCount": len(created_summary),
                "created": created_summary,
                "skipped": skipped_list,
                "verifiedStepCount": len(verified_steps),
                "browserClosed": closed_browser,
                # 归档到的目录链（按参考测试用例复制；来源未分类为空串），便于模型如实汇报。
                **({"moduleDirectory": " / ".join(directory)} if directory is not None else {}),
            }
        except DomainActionError as exc:
            return error_payload(exc.code, exc.message)
        except ServiceError as exc:
            return error_payload(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001
            logger.exception("ui_browser_save_case failed")
            return error_payload("browser_save_case_failed", clean_text(str(exc), max_len=400))

    async def _browser_close(payload: UiBrowserCloseInput) -> dict[str, Any]:
        try:
            tenant_id, project_id, _ = resolve_project_or_error(deps, payload_project_id(payload))
            user_id = _current_user_id()
            closed = await manager.close_session(
                node_gateway=deps.node_gateway,
                session_id=payload.exploreSessionId,
                tenant_id=tenant_id,
                project_id=project_id,
                user_id=user_id,
            )
            if closed is not None and closed.casegen_run_key:
                await _release_casegen_lock_best_effort(project_id, closed.casegen_run_key)
            return {
                "ok": True,
                "exploreSessionId": payload.exploreSessionId,
                "closed": closed is not None,
                "recordedStepsTotal": len(closed.recorded_steps) if closed is not None else 0,
            }
        except DomainActionError as exc:
            return error_payload(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001
            return error_payload("browser_close_failed", clean_text(str(exc), max_len=300))

    return [
        define_tool(
            domain="ui",
            action="browser_open",
            description=UI_BROWSER_TOOL_SPECS[0]["description"],
            input_model=UiBrowserOpenInput,
            handler=_browser_open,
            mode="写",
            approval="always",
        ),
        define_tool(
            domain="ui",
            action="browser_step",
            description=UI_BROWSER_TOOL_SPECS[1]["description"],
            input_model=UiBrowserStepInput,
            handler=_browser_step,
            mode="写",
            approval="never",
        ),
        define_tool(
            domain="ui",
            action="browser_save_case",
            description=UI_BROWSER_TOOL_SPECS[2]["description"],
            input_model=UiBrowserSaveCaseInput,
            handler=_browser_save_case,
            mode="写",
            approval="always",
        ),
        define_tool(
            domain="ui",
            action="browser_close",
            description=UI_BROWSER_TOOL_SPECS[3]["description"],
            input_model=UiBrowserCloseInput,
            handler=_browser_close,
            mode="写",
            approval="never",
        ),
    ]
