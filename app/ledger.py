"""单文件写验证台账（write verification ledger）。

台账只追踪两类状态：

* ``pending``：以 UNSTABLE 方式提交、尚未由验证器匹配的 COMMIT 确认的字节段，
  每段记录其 WRITE 响应带回的写验证器；
* ``confirmed``：已确认落盘的字节段。

同一片字节可同时出现在新旧两段中（后写覆盖前写），段之间允许重叠；
``confirmed`` 段始终互不相交。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from . import ranges as R
from .ranges import Range


@dataclass
class PendingSeg:
    start: int
    end: int
    verifier: str
    payload: bytes

    def range(self) -> Range:
        return (self.start, self.end)


class FileLedger:
    def __init__(self, filename: str):
        self.filename = filename
        self.pending: List[PendingSeg] = []
        self.confirmed: List[Range] = []

    # ------------------------------------------------------------------ WRITE
    def apply_write(self, start: int, payload: bytes, verifier: str) -> Range:
        """登记一次被存储端受理的 UNSTABLE 写入。

        重叠处保留后受理的内容：先把既有 pending 段中被本次写入覆盖的部分挖掉。
        """
        end = start + len(payload)
        survivors: List[PendingSeg] = []
        for seg in self.pending:
            for lo, hi in R.subtract([seg.range()], start, end):
                survivors.append(PendingSeg(
                    lo, hi, seg.verifier,
                    seg.payload[lo - seg.start:hi - seg.start],
                ))
        survivors.append(PendingSeg(start, end, verifier, payload))
        self.pending = survivors
        return (start, end)

    # ----------------------------------------------------------------- COMMIT
    def mark_confirmed(self, commit_start: int, commit_end: int,
                       verifier: str) -> List[Range]:
        """验证器匹配后，把所选范围内携带该验证器的 pending 段转为 confirmed。

        其余验证器的 pending 段（例如重启后的旧验证器段）原样保留，等待补写。
        返回本次新确认的区间。
        """
        newly: List[Range] = []
        survivors: List[PendingSeg] = []
        for seg in self.pending:
            hit = R.intersect([seg.range()], commit_start, commit_end)
            if not hit:
                survivors.append(seg)
                continue
            if seg.verifier != verifier:
                # 旧/不匹配验证器：本段不被本次 COMMIT 确认，整体留下待补写
                survivors.append(seg)
                continue
            confirmed_parts: List[Range] = []
            leftovers = [seg.range()]
            for lo, hi in hit:
                confirmed_parts.append((lo, hi))
                leftovers = R.subtract(leftovers, lo, hi)
            newly.extend(confirmed_parts)
            for lo, hi in leftovers:
                survivors.append(PendingSeg(lo, hi, seg.verifier,
                                            seg.payload[lo - seg.start:hi - seg.start]))
        self.pending = survivors
        if newly:
            self.confirmed = R.union(list(self.confirmed) + newly)
        return R.union(newly)

    # ---------------------------------------------------------------- QUERIES
    def pending_ranges(self, bound: Optional[Range] = None) -> List[Range]:
        rs = R.union(seg.range() for seg in self.pending)
        return R.intersect(rs, *bound) if bound else rs

    def unconfirmed_ranges(self, bound: Optional[Range] = None) -> List[Range]:
        """pending 中尚未确认的部分（已确认字节从待确认视图中扣除）。"""
        rs = self.pending_ranges()
        for lo, hi in self.confirmed:
            rs = R.subtract(rs, lo, hi)
        return R.intersect(rs, *bound) if bound else rs

    def rewrite_plan(self, selection: Optional[Range] = None) -> List[PendingSeg]:
        """生成补写计划：只含仍待确认的字节，已确认字节跳过。"""
        plan: List[PendingSeg] = []
        for seg in self.pending:
            pieces = (R.intersect([seg.range()], *selection)
                      if selection else [seg.range()])
            for lo, hi in pieces:
                # 扣除该段内已经确认落盘的字节，保住后来已确认的内容
                unconfirmed = [(lo, hi)]
                for clo, chi in self.confirmed:
                    unconfirmed = R.subtract(unconfirmed, clo, chi)
                for rlo, rhi in unconfirmed:
                    plan.append(PendingSeg(
                        rlo, rhi, seg.verifier,
                        seg.payload[rlo - seg.start:rhi - seg.start],
                    ))
        return plan

    def snapshot(self) -> dict:
        return {
            "filename": self.filename,
            "confirmed": [{"start": s, "end": e} for s, e in self.confirmed],
            "pending": [
                {"start": seg.start, "end": seg.end, "verifier": seg.verifier}
                for seg in sorted(self.pending, key=lambda x: x.start)
            ],
        }
