"""深翻页的两端扫描规划：大表 ``LIMIT ? OFFSET ?`` 列表共用的分页修复（WHTEST-2581）。

操作日志、大模型请求日志等逐条直写 PostgreSQL 的大表列表都按 ``ORDER BY … LIMIT ? OFFSET ?``
分页。OFFSET 的扫描量随页码线性增长：切到最后一页要逐行跳过 ≈ 全表行数，每一行都是一次
堆取页，几十万行的大表（NFS 存储、超出 shared_buffers）上必然撞语句超时、整页读取降级。
``page_scan_plan`` 决定一页数据从哪一端扫描，让最后一页回到 O(page_size)；查询侧按返回的
方向构造互为逆序的两个 ORDER BY 表达式，从最老端取回后反转为页内倒序。
"""

from __future__ import annotations

_OPPOSITE_DIR = {"ASC": "DESC", "DESC": "ASC"}


def opposite_dir(direction: str) -> str:
    """排序方向的相反方向（仅接受 ASC / DESC）。"""
    return _OPPOSITE_DIR[direction]


def page_scan_plan(total: int, page: int, page_size: int) -> tuple[bool, int, int]:
    """决定一页数据从哪一端扫描，返回 (是否从最老端扫描, LIMIT, OFFSET)。

    OFFSET 深翻页的扫描量随页码线性增长：最后一页要逐行跳过 ≈ 全表行数，每一行都是一次
    堆取页，几十万行的大表（NFS 存储、超出 shared_buffers）上必然撞语句超时、整页
    读取降级（WHTEST-2581）。从跳过行数更少的一端扫描后，最后一页从 O(全表) 变成
    O(page_size)。

    ``total`` 为估算值时（如操作日志无筛选大表走 reltuples），它只决定"从哪端扫"与窗口
    长度——页内容的归属本就随估算漂移，页码越深越准的含义由「跳到最后一页 = 看最老的
    记录」承接：估算偏高时窗口钳到最老端，最后一页仍返回真实的最早记录而不是空页。

    从最老端扫描时窗口可能是尾部残页（LIMIT < page_size）或整页越界（LIMIT 0 返回空，
    等价于翻过最后一页）；取回的行由调用方反转为页内倒序。
    """
    skip_desc = (page - 1) * page_size  # 从最新端（DESC）跳过的行数
    skip_asc = total - page * page_size  # 从最老端（ASC）跳过的行数；负数=窗口越过最老端
    if max(0, skip_asc) < skip_desc:
        return True, max(0, page_size + min(0, skip_asc)), max(0, skip_asc)
    return False, page_size, skip_desc
