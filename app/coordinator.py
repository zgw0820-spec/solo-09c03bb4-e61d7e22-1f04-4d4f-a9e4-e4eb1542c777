"""FastAPI 单文件写回演练编排服务（渲染节点侧）。

流程对应 NFSv3 语义：

1. ``POST /files/{name}/write`` —— 按偏移提交 UNSTABLE 写入，
   存储端 WRITE 响应带回写验证器，登记进该文件的验证台账；
2. ``POST /files/{name}/commit`` —— 按字节范围 COMMIT；只有 WRITE 与
   COMMIT 返回同一个写验证器时，才把对应字节标记为已确认落盘；
3. 验证器不符（存储重启）则自动补写所选范围内的待确认字节，重叠处由
   存储端“后受理覆盖”保证后来已落盘的字节不被破坏；
4. 补写期间存储再次重启时返回 HTTP 409 与仍待确认的范围，供调用方重试。
"""
from __future__ import annotations

import asyncio
import base64
import os
from contextlib import asynccontextmanager
from typing import Dict, List, Optional, Tuple

from fastapi import Body, FastAPI, HTTPException

from . import ranges as R
from .ledger import FileLedger, PendingSeg
from .storage_client import StorageClient, StorageError

STORAGE_URL = os.environ.get("STORAGE_URL", "http://storage:8081")
MAX_COMMIT_ROUNDS = int(os.environ.get("MAX_COMMIT_ROUNDS", "2"))


class CoordinatorState:
    def __init__(self) -> None:
        self.ledgers: Dict[str, FileLedger] = {}
        self.locks: Dict[str, asyncio.Lock] = {}

    def ledger(self, filename: str) -> FileLedger:
        if filename not in self.ledgers:
            self.ledgers[filename] = FileLedger(filename)
        return self.ledgers[filename]

    def lock(self, filename: str) -> asyncio.Lock:
        if filename not in self.locks:
            self.locks[filename] = asyncio.Lock()
        return self.locks[filename]


state = CoordinatorState()
client: Optional[StorageClient] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global client
    client = StorageClient(STORAGE_URL)
    yield
    await client.aclose()


app = FastAPI(title="NFSv3 single-file write-back drill", version="1.0",
              lifespan=lifespan)


def cl() -> StorageClient:
    assert client is not None
    return client


def _range_dicts(rs: List[Tuple[int, int]]) -> List[dict]:
    return [{"start": s, "end": e} for s, e in rs]


# --------------------------------------------------------------------- 写操作
@app.post("/files/{filename}/write")
async def unstable_write(
    filename: str,
    start: int = Body(..., embed=True),
    data_b64: str = Body(..., embed=True),
):
    """按偏移提交一次 UNSTABLE 写入，并保存 WRITE 响应的写验证器。"""
    if start < 0:
        raise HTTPException(400, "start must be >= 0")
    try:
        payload = base64.b64decode(data_b64)
    except Exception as exc:
        raise HTTPException(400, f"invalid base64 payload: {exc}") from exc

    async with state.lock(filename):
        try:
            resp = await cl().write(filename, start, payload)
        except StorageError as exc:
            raise HTTPException(502, str(exc)) from exc
        verifier = resp["verifier"]
        ledger = state.ledger(filename)
        written = ledger.apply_write(start, payload, verifier)
        return {
            "filename": filename,
            "unstable_accepted": {"start": written[0], "end": written[1]},
            "write_verifier": verifier,
            "storage_restarted_during_write":
                resp.get("verifier_changed_after_write", False),
            "unconfirmed_ranges": _range_dicts(ledger.unconfirmed_ranges()),
        }


# ------------------------------------------------------------------- COMMIT 面
async def _commit_once(ledger: FileLedger, filename: str,
                       selection: Tuple[int, int]) -> dict:
    """按验证器分组对所选范围发 COMMIT，返回每一组的结果。"""
    groups: Dict[str, List[PendingSeg]] = {}
    for seg in ledger.rewrite_plan(selection):
        groups.setdefault(seg.verifier, []).append(seg)
    results = []
    for verifier, segs in groups.items():
        bound = R.union(seg.range() for seg in segs)
        lo = min(s for s, _ in bound)
        hi = max(e for _, e in bound)
        resp = await cl().commit(filename, lo, hi, verifier)
        matched = bool(resp["matched"])
        newly: List[Tuple[int, int]] = []
        if matched:
            newly = ledger.mark_confirmed(lo, hi, resp["verifier"])
        results.append({
            "verifier_sent": verifier,
            "verifier_returned": resp["verifier"],
            "matched": matched,
            "committed_bound": {"start": lo, "end": hi},
            "newly_confirmed": _range_dicts(newly),
        })
    return {"groups": results}


async def _rewrite_unconfirmed(ledger: FileLedger, filename: str,
                               selection: Tuple[int, int]) -> int:
    """对所选范围内仍待确认的字节重新提交 UNSTABLE 写入。

    已确认字节不在补写计划中，因此后来已落盘的字节不会被旧内容覆盖；
    存储端对重叠写入按最后受理处理。返回补写字节数。
    """
    rewritten = 0
    for seg in ledger.rewrite_plan(selection):
        resp = await cl().write(filename, seg.start, seg.payload)
        if resp.get("verifier_changed_after_write"):
            # 补写期间存储再次重启：本次受理数据随 overlay 一并丢失，
            # 台账保持旧段不动，立刻停止并由上层返回仍待确认的范围
            raise StorageRestartedDuringRewrite(resp["current_verifier"])
        # 重新登记：旧段中本次覆盖的部分被挖掉，替换为带新验证器的新段
        ledger.apply_write(seg.start, seg.payload, resp["verifier"])
        rewritten += len(seg.payload)
    return rewritten


class StorageRestartedDuringRewrite(Exception):
    def __init__(self, verifier: str):
        self.verifier = verifier
        super().__init__(f"storage restarted during rewrite; verifier={verifier}")


@app.post("/files/{filename}/commit")
async def commit_range(
    filename: str,
    start: int = Body(..., embed=True),
    end: int = Body(..., embed=True),
):
    """按字节范围刷盘并确认；验证器不符时自动补写后重试一轮。"""
    if end < start:
        raise HTTPException(400, "end must be >= start")
    async with state.lock(filename):
        ledger = state.ledger(filename)
        selection = (start, end)
        rounds_log: List[dict] = []
        try:
            first = await _commit_once(ledger, filename, selection)
            rounds_log.append({"round": 1, **first})
            rewritten_bytes = 0

            for round_no in range(2, MAX_COMMIT_ROUNDS + 1):
                remaining = ledger.unconfirmed_ranges(selection)
                if not remaining:
                    break
                # 验证器不符 -> 补写所选范围的待确认字节后再 COMMIT
                rewritten_bytes += await _rewrite_unconfirmed(
                    ledger, filename, selection)
                again = await _commit_once(ledger, filename, selection)
                rounds_log.append({"round": round_no,
                                   "rewritten_bytes": rewritten_bytes,
                                   **again})

            remaining = ledger.unconfirmed_ranges(selection)
            body = {
                "filename": filename,
                "selection": {"start": start, "end": end},
                "confirmed_ranges": _range_dicts(
                    R.intersect(ledger.confirmed, start, end)),
                "unconfirmed_ranges": _range_dicts(remaining),
                "rounds": rounds_log,
                "retry_hint": "POST /files/%s/retry with the same range"
                              % filename if remaining else None,
            }
            if remaining:
                # 补写期间再次重启等原因：把仍待确认的范围交回调用方
                raise HTTPException(
                    status_code=409,
                    detail={"code": "still_unconfirmed", **body},
                )
            body["status"] = "all_confirmed"
            return body
        except StorageRestartedDuringRewrite as exc:
            remaining = ledger.unconfirmed_ranges(selection)
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "storage_restarted_during_rewrite",
                    "filename": filename,
                    "verifier_after_restart": exc.verifier,
                    "selection": {"start": start, "end": end},
                    "unconfirmed_ranges": _range_dicts(remaining),
                    "retry_hint": "POST /files/%s/retry then re-commit"
                                  % filename,
                    "rounds": rounds_log,
                },
            ) from exc
        except StorageError as exc:
            raise HTTPException(502, str(exc)) from exc


@app.post("/files/{filename}/retry")
async def retry_rewrite(
    filename: str,
    start: int = Body(..., embed=True),
    end: int = Body(..., embed=True),
):
    """显式补写接口：重发所选范围内仍待确认的字节，返回剩余待确认范围。"""
    async with state.lock(filename):
        ledger = state.ledger(filename)
        try:
            rewritten = await _rewrite_unconfirmed(ledger, filename,
                                                   (start, end))
        except StorageRestartedDuringRewrite as exc:
            raise HTTPException(409, detail={
                "code": "storage_restarted_during_rewrite",
                "verifier_after_restart": exc.verifier,
                "unconfirmed_ranges": _range_dicts(
                    ledger.unconfirmed_ranges((start, end))),
            }) from exc
        except StorageError as exc:
            raise HTTPException(502, str(exc)) from exc
        return {
            "filename": filename,
            "rewritten_bytes": rewritten,
            "unconfirmed_ranges": _range_dicts(
                ledger.unconfirmed_ranges((start, end))),
            "confirmed_ranges": _range_dicts(
                R.intersect(ledger.confirmed, start, end)),
        }


# --------------------------------------------------------------------- 读/状态
@app.get("/files/{filename}/readback")
async def read_back(filename: str, start: int = 0, length: Optional[int] = None):
    """回读已确认落盘（stable）字节；另附 ledger 的确认/待确认视图。"""
    async with state.lock(filename):
        ledger = state.ledger(filename)
        if length is None:
            confirmed = ledger.confirmed
            length = (max(e for _, e in confirmed) - start) if confirmed else 0
        try:
            resp = await cl().read(filename, start, length, view="stable")
        except StorageError as exc:
            raise HTTPException(502, str(exc)) from exc
        return {
            "filename": filename,
            "view": "stable",
            "start": start,
            "length": resp["length"],
            "data_b64": resp["data_b64"],
            "data_text": _maybe_text(base64.b64decode(resp["data_b64"])),
            "storage_stable_size": resp["stable_size"],
            "confirmed_ranges": _range_dicts(ledger.confirmed),
            "unconfirmed_ranges": _range_dicts(ledger.unconfirmed_ranges()),
        }


def _maybe_text(raw: bytes) -> Optional[str]:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


@app.get("/files/{filename}/state")
async def file_state(filename: str):
    async with state.lock(filename):
        ledger = state.ledger(filename)
        snap = ledger.snapshot()
        snap["unconfirmed_ranges"] = _range_dicts(ledger.unconfirmed_ranges())
        return snap


@app.get("/health")
async def health():
    try:
        storage = await cl().health()
        return {"status": "ok", "storage": storage}
    except StorageError as exc:
        raise HTTPException(502, f"storage unhealthy: {exc}") from exc


# --------------------------------------------------------------------- 管理面
@app.post("/admin/reset")
async def admin_reset():
    """清空编排侧全部台账（存储侧文件不受影响，测试用）。"""
    state.ledgers.clear()
    return {"reset": True}


@app.post("/admin/storage/restart")
async def admin_storage_restart():
    """通过编排服务触发存储替身重启（演练用）。"""
    try:
        return await cl().restart()
    except StorageError as exc:
        raise HTTPException(502, str(exc)) from exc


@app.post("/admin/storage/arm-restart-after-writes")
async def admin_arm(count: int = Body(..., embed=True)):
    try:
        return await cl().arm_restart_after_writes(count)
    except StorageError as exc:
        raise HTTPException(502, str(exc)) from exc
