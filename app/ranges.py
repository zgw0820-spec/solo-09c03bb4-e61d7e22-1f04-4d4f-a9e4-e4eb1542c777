"""半开字节区间工具。

区间统一用 ``(start, end)`` 元组表示，覆盖字节 ``[start, end)``。
所有函数均不修改入参，返回已排序、互不相交的区间列表。
"""
from __future__ import annotations

from typing import Iterable, List, Tuple

Range = Tuple[int, int]


def union(ranges: Iterable[Range]) -> List[Range]:
    """合并重叠/相邻区间。"""
    merged: List[List[int]] = []
    for start, end in sorted(ranges):
        if end <= start:
            continue
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        elif end > merged[-1][1]:
            merged[-1][1] = end
    return [(start, end) for start, end in merged]


def subtract(ranges: Iterable[Range], cut_start: int, cut_end: int) -> List[Range]:
    """从每个区间中挖掉 ``[cut_start, cut_end)``。"""
    out: List[Range] = []
    for start, end in ranges:
        if cut_end <= start or cut_start >= end:
            out.append((start, end))
            continue
        if start < cut_start:
            out.append((start, min(end, cut_start)))
        if end > cut_end:
            out.append((max(start, cut_end), end))
    return union(out)


def intersect(ranges: Iterable[Range], bound_start: int, bound_end: int) -> List[Range]:
    """取与 ``[bound_start, bound_end)`` 相交的部分。"""
    out: List[Range] = []
    for start, end in ranges:
        lo, hi = max(start, bound_start), min(end, bound_end)
        if lo < hi:
            out.append((lo, hi))
    return union(out)


def total_len(ranges: Iterable[Range]) -> int:
    return sum(end - start for start, end in ranges)


def format_ranges(ranges: Iterable[Range]) -> str:
    """便于日志/JSON 展示的 ``start:end`` 串。"""
    return ",".join(f"{start}:{end}" for start, end in ranges) or "-"
