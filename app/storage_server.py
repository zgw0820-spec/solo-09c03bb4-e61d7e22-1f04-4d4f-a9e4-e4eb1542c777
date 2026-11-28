"""NFSv3 存储替身。

模拟一台 NFSv3 服务端的最小行为：

* WRITE 仅携带 ``unstable=True``，数据进入进程内 overlay（不稳定存储），
  响应回当前服务端写验证器；
* COMMIT 把 overlay 中**携带相同验证器**的字节刷入磁盘文件；
* 重启（``POST /admin/restart`` 或演练钩子 ``restart_after_writes``）会
  重新生成验证器并清空 overlay —— 未刷盘内容全部丢失，已落盘文件保留。

磁盘文件保存在 ``STORAGE_DIR``（compose 中挂载为命名卷）。
"""
from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from fastapi import Body, FastAPI, HTTPException

from . import ranges as R
from .ranges import Range

STORAGE_DIR = Path(os.environ.get("STORAGE_DIR", "/data/stable"))


@dataclass
class OverlaySeg:
    start: int
    end: int
    verifier: str
    payload: bytes


class UnstableOverlay:
    """进程内不稳定存储，重叠处后写覆盖先写（last write wins）。"""

    def __init__(self) -> None:
        self.segments: List[OverlaySeg] = []

    def write(self, start: int, payload: bytes, verifier: str) -> None:
        end = start + len(payload)
        survivors: List[OverlaySeg] = []
        for seg in self.segments:
            for lo, hi in R.subtract([(seg.start, seg.end)], start, end):
                survivors.append(OverlaySeg(
                    lo, hi, seg.verifier,
                    seg.payload[lo - seg.start:hi - seg.start],
                ))
        survivors.append(OverlaySeg(start, end, verifier, payload))
        self.segments = survivors

    def segments_with_verifier(self, verifier: str,
                               bound: Range) -> List[OverlaySeg]:
        out = []
        for seg in self.segments:
            for lo, hi in R.intersect([(seg.start, seg.end)], *bound):
                if seg.verifier == verifier:
                    out.append(OverlaySeg(
                        lo, hi, seg.verifier,
                        seg.payload[lo - seg.start:hi - seg.start],
                    ))
        return out

    def drop_segments(self, verifier: str, bound: Range) -> None:
        survivors: List[OverlaySeg] = []
        for seg in self.segments:
            if seg.verifier != verifier:
                survivors.append(seg)
                continue
            for lo, hi in R.subtract([(seg.start, seg.end)], *bound):
                survivors.append(OverlaySeg(
                    lo, hi, seg.verifier,
                    seg.payload[lo - seg.start:hi - seg.start],
                ))
        self.segments = survivors

    def clear(self) -> None:
        self.segments = []

    def ranges(self) -> List[Range]:
        return R.union((seg.start, seg.end) for seg in self.segments)


class StorageState:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.overlay = UnstableOverlay()
        self.verifier = self._new_verifier()
        self.restarts = 0
        # 演练钩子：下 N 次 WRITE 受理后自动重启
        self.arm_after_restart = 0

    @staticmethod
    def _new_verifier() -> str:
        # NFSv3 cookie/verifier 为 8 字节；这里用 16 个十六进制字符表示
        return uuid.uuid4().hex[:16]

    def _path(self, filename: str) -> Path:
        if "/" in filename or filename in ("", ".", ".."):
            raise HTTPException(status_code=400, detail="invalid filename")
        return self.data_dir / filename

    def restart(self) -> str:
        """换验证器并丢掉全部未刷盘内容（磁盘文件不动）。"""
        self.verifier = self._new_verifier()
        self.overlay.clear()
        self.arm_after_restart = 0
        self.restarts += 1
        return self.verifier

    # ------------------------------------------------------------- stable IO
    def read_stable(self, filename: str, start: int, length: int) -> bytes:
        path = self._path(filename)
        if not path.exists():
            return b""
        with path.open("rb") as fh:
            fh.seek(start)
            return fh.read(length)

    def stable_size(self, filename: str) -> int:
        path = self._path(filename)
        return path.stat().st_size if path.exists() else 0

    def flush(self, filename: str, segs: List[OverlaySeg]) -> int:
        """把 overlay 段按受理顺序写入磁盘文件（重叠处后者覆盖前者）。"""
        path = self._path(filename)
        written = 0
        with path.open("r+b") if path.exists() else path.open("w+b") as fh:
            for seg in segs:
                fh.seek(seg.start)
                fh.write(seg.payload)
                written += len(seg.payload)
            fh.flush()
            os.fsync(fh.fileno())
        return written


state: Optional[StorageState] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global state
    state = StorageState(STORAGE_DIR)
    yield


app = FastAPI(title="NFSv3 storage stand-in", version="1.0", lifespan=lifespan)


def st() -> StorageState:
    assert state is not None
    return state


# ----------------------------------------------------------------- NFS 语义面
@app.post("/files/{filename}/write")
def write_file(
    filename: str,
    start: int = Body(..., embed=True),
    data_b64: str = Body(..., embed=True),
    client_verifier: Optional[str] = Body(default=None, embed=True),
):
    import base64

    payload = base64.b64decode(data_b64)
    if start < 0:
        raise HTTPException(400, "start must be >= 0")
    s = st()
    s.overlay.write(start, payload, s.verifier)
    armed_restart = False
    accepted_verifier = s.verifier
    if s.arm_after_restart > 0:
        # 演练钩子：WRITE 受理后立刻重启 —— 刚写入的 overlay 随重启丢失，
        # 响应里带回的是受理时的验证器，并显式标注数据已丢失
        s.arm_after_restart -= 1
        armed_restart = True
        s.restart()
    # 无论客户端带什么 verifier，WRITE 响应回的都是受理时服务端的 verifier
    return {
        "accepted": {"start": start, "end": start + len(payload)},
        "verifier": accepted_verifier,
        "current_verifier": s.verifier,
        "verifier_changed_after_write": armed_restart,
    }


@app.post("/files/{filename}/commit")
def commit_file(
    filename: str,
    start: int = Body(..., embed=True),
    end: int = Body(..., embed=True),
    verifier: str = Body(..., embed=True),
):
    s = st()
    matched = verifier == s.verifier
    flushed = 0
    flushed_ranges: List[Range] = []
    if matched:
        segs = s.overlay.segments_with_verifier(verifier, (start, end))
        # 按偏移排序后落盘，保证重叠处最后受理的内容胜出
        segs.sort(key=lambda x: x.start)
        if segs:
            flushed = s.flush(filename, segs)
            for seg in segs:
                s.overlay.drop_segments(verifier, (seg.start, seg.end))
            flushed_ranges = R.union((seg.start, seg.end) for seg in segs)
    return {
        "matched": matched,
        "verifier": s.verifier,
        "flushed_bytes": flushed,
        "flushed_ranges": [{"start": lo, "end": hi} for lo, hi in flushed_ranges],
    }


@app.get("/files/{filename}")
def read_file(filename: str, start: int = 0, length: Optional[int] = None,
              view: str = "stable"):
    import base64

    s = st()
    size = s.stable_size(filename)
    if length is None:
        length = max(size - start, 0)
    if view not in ("stable", "unstable", "merged"):
        raise HTTPException(400, "view must be stable|unstable|merged")
    if view == "stable":
        raw = s.read_stable(filename, start, length)
        return _read_response(filename, start, raw, s)

    # unstable / merged：把相关 overlay 段叠到结果缓冲上
    if view == "merged":
        buf = bytearray(s.read_stable(filename, start, length))
    else:  # unstable：未被 overlay 覆盖的位置没有可读字节，以零字节占位
        buf = bytearray(length)
    for seg in s.overlay.segments:
        for lo, hi in R.intersect([(seg.start, seg.end)], start, start + length):
            off = lo - start
            buf[off:off + (hi - lo)] = seg.payload[lo - seg.start:hi - seg.start]
    return _read_response(filename, start, bytes(buf), s)


def _read_response(filename: str, start: int, raw: bytes, s: StorageState) -> dict:
    import base64

    return {
        "filename": filename,
        "start": start,
        "length": len(raw),
        "data_b64": base64.b64encode(raw).decode(),
        "stable_size": s.stable_size(filename),
        "verifier": s.verifier,
    }


@app.get("/files/{filename}/ranges")
def file_ranges(filename: str):
    s = st()
    stable_size = s.stable_size(filename)
    return {
        "filename": filename,
        "verifier": s.verifier,
        "stable_size": stable_size,
        "stable_ranges": [{"start": 0, "end": stable_size}] if stable_size else [],
        "unstable_ranges": [{"start": lo, "end": hi} for lo, hi in s.overlay.ranges()],
    }


# --------------------------------------------------------------------- 管理面
@app.post("/admin/restart")
def admin_restart():
    new_verifier = st().restart()
    return {"restarted": True, "verifier": new_verifier,
            "restarts": st().restarts}


@app.post("/admin/arm-restart-after-writes")
def arm_restart(count: int = Body(..., embed=True)):
    if count < 1:
        raise HTTPException(400, "count must be >= 1")
    st().arm_after_restart = count
    return {"armed": True, "restart_after_writes": count,
            "verifier": st().verifier}


@app.get("/health")
def health():
    s = st()
    return {"status": "ok", "verifier": s.verifier, "restarts": s.restarts}
