'''Pure helpers for the AI probe-page flow (ai/probe-page, t-1095 slice 1).

「AI 生成用例先探真实页面再编写」：生成前先在真实浏览器里打开被测系统抓取可交互元素，
再基于真实页面快照编写生成提示词。本模块只放**纯函数**（不碰 Playwright、不碰存储）：

* 「extract_start_target」— 从自然语言目标 / 用例文本中提取起始地址（http(s) 绝对 URL
  或以 / 开头的相对路径）；提取不到返回 None，由调用方回落到环境地址首页。
* 「is_login_page」— 依据抓取到的元素形状判断当前页是否像登录页（存在密码输入框）。
* 「build_login_plan」— 依据元素形状 + 环境测试账号推导登录三件套（用户名框 / 密码框 /
  提交按钮）的元素定位计划；推不出完整计划返回 None（绝不猜测字段）。

所有判定都基于浏览器引擎已经抓回来的元素库形状（name / tag / locator / fallbacks /
description），页面正文永远不进这里 —— 页面内容是不可信数据，只在引擎侧做脱敏与截断。
'''

from __future__ import annotations

import re
from typing import Any

# 单条提取结果的上限：与 store 的 url_path 上限（1000）同口径，超长视为噪声直接丢弃。
MAX_TARGET_CHARS = 1000

# http(s) 绝对地址：停在首个空白 / 中英文括引号 / 尖括号处；尾部标点在匹配后修剪。
_ABSOLUTE_URL_RE = re.compile(r"https?://[^\s（）()【】「」『』,，;；。．]+", re.IGNORECASE)

# 以 / 开头的站内路径：左侧不能紧贴字母数字或另一个斜杠（避免把 https://a/b 的 /b、
# 普通单词里的 /1/2 当路径）；首个字符后不允许再是 /（// 开头是协议相对地址，不是站内路径）。
_PATH_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_/])/(?!/)[^\s（）()【】「」『』{},，;；。．]+")

# 提取结果的尾部修剪：标点、引号、Markdown 链接右括号等不属地址本身。
_TRAILING_JUNK_RE = re.compile("[.,;:!?\\'\")】」』>]}。，、；：！？…〔〕]+$", re.IGNORECASE)

# 登录页判定：唯一强信号是密码输入框（引擎抓取的 tag 形如 input[password]）。只靠按钮
# 文案「登录」太容易误判（导航栏也有登录链接），没有密码框就不尝试登录。
_PASSWORD_TAG = "input[password]"

# 用户名框关键词（元素可见文本 / 定位表达式里命中其一即视为用户名输入框）。
_USERNAME_HINTS = ("user", "email", "account", "login", "phone", "mobile", "username", "用户", "账号", "帐号", "手机", "邮箱")
# 提交按钮关键词（元素可见文本 / 去空白后文本命中其一即视为登录提交按钮；
# Ant Design 2 字按钮会自动插空格如「登 录」「确 定」，因此匹配时同时检查去空白版本）。
_SUBMIT_HINTS = ("登录", "登陆", "登 录", "登 陆", "sign in", "signin", "log in", "login", "submit", "确 定", "确定", "提交")


def _clean_target(raw: str) -> str | None:
    """Trim match junk and reject overlong / meaningless targets."""
    text = _TRAILING_JUNK_RE.sub("", raw.strip())
    if not text or text == "/":
        # 裸 / 就是站点首页：视为「没有提取到」，让调用方走环境地址首页的回落。
        return None
    if len(text) > MAX_TARGET_CHARS:
        return None
    return text


def extract_start_target(*texts: Any) -> str | None:
    """Extract the first start target (absolute http(s) URL or leading-slash path).

    按入参顺序扫描（调用方应先传 goal、再按顺序传用例文本），先命中绝对 URL 就不再看
    路径；整段文本都提取不到返回 None。纯函数：不做网络与白名单判定，地址合法性由
    出网守卫（outbound.validate_url）在浏览器打开前统一裁决。
    """
    absolute: str | None = None
    relative: str | None = None
    for text in texts:
        if not isinstance(text, str):
            continue
        if absolute is None:
            match = _ABSOLUTE_URL_RE.search(text)
            if match:
                absolute = _clean_target(match.group(0))
        if relative is None:
            match = _PATH_TOKEN_RE.search(text)
            if match:
                relative = _clean_target(match.group(0))
        if absolute is not None:
            break
    return absolute or relative


def _element_text(element: dict[str, Any]) -> str:
    """One-line haystack of the human-visible texts of a scraped element (lowercased)."""
    parts = [
        str(element.get("name") or ""),
        str(element.get("description") or ""),
        str((element.get("locator") or {}).get("value") or ""),
    ]
    parts.extend(str((fb or {}).get("value") or "") for fb in element.get("fallbacks") or [])
    return " ".join(part.lower() for part in parts if part)


def _element_tag(element: dict[str, Any]) -> str:
    return str(element.get("tag") or "").strip().lower()


def _is_textbox(element: dict[str, Any]) -> bool:
    tag = _element_tag(element)
    return tag in ("input", "input[text]", "input[search]", "input[tel]", "input[email]", "textarea")


def is_login_page(elements: Any) -> bool:
    """True when the scraped elements contain a password input (the login-page signal).

    元素列表来自引擎抓取结果（不可信数据）：非字典条目一律忽略，不做任何抛错。
    """
    if not isinstance(elements, list):
        return False
    for element in elements:
        if isinstance(element, dict) and _element_tag(element) == _PASSWORD_TAG:
            return True
    return False


def build_login_plan(elements: Any, account: dict[str, Any] | None) -> dict[str, Any] | None:
    """Derive the fill-and-submit plan (username / password / submit elements) for one account.

    三个位置都明确推导得到才返回计划；密码框缺失、提交按钮缺失或账号缺账号 / 密码时
    返回 None —— 宁可不登录也不猜字段。用户名框优先按关键词命中，其次取密码框之前
    最后一个文本输入框（登录表单里用户名通常紧挨密码框）。
    """
    if not isinstance(elements, list) or not isinstance(account, dict):
        return None
    login_name = str(account.get("account") or "").strip()
    password = str(account.get("password") or "").strip()
    if not login_name or not password:
        return None
    typed = [element for element in elements if isinstance(element, dict)]
    password_el = next((el for el in typed if _element_tag(el) == _PASSWORD_TAG), None)
    if password_el is None:
        return None
    password_at = typed.index(password_el)

    username_el: dict[str, Any] | None = None
    for el in typed[:password_at]:
        if _is_textbox(el) and any(hint in _element_text(el) for hint in _USERNAME_HINTS):
            username_el = el
    if username_el is None:
        before = [el for el in typed[:password_at] if _is_textbox(el)]
        username_el = before[-1] if before else None
    if username_el is None:
        return None

    submit_el: dict[str, Any] | None = None
    for el in typed:
        tag = _element_tag(el)
        if not (tag == "button" or tag.startswith("button[") or tag in ("input[submit]", "input[button]", "a")):
            continue
        haystack = _element_text(el)
        compact = re.sub(r"\s+", "", haystack)
        if any(hint in haystack or hint in compact for hint in _SUBMIT_HINTS):
            submit_el = el
            break
    if submit_el is None:
        return None
    return {"username": username_el, "password": password_el, "submit": submit_el}
