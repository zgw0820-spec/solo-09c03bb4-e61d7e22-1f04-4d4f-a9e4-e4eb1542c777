"""存储替身的 HTTP 客户端（渲染节点侧）。"""
from __future__ import annotations

import base64
from typing import Optional

import httpx


class StorageError(RuntimeError):
    """存储端不可达或返回非预期状态。"""


class StorageClient:
    def __init__(self, base_url: str, timeout: float = 10.0):
        self._client = httpx.AsyncClient(base_url=base_url.rstrip("/"),
                                         timeout=timeout)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def health(self) -> dict:
        try:
            r = await self._client.get("/health")
            r.raise_for_status()
            return r.json()
        except httpx.HTTPError as exc:
            raise StorageError(f"storage unreachable: {exc}") from exc

    async def write(self, filename: str, start: int, payload: bytes,
                    client_verifier: Optional[str] = None) -> dict:
        try:
            r = await self._client.post(
                f"/files/{filename}/write",
                json={"start": start,
                      "data_b64": base64.b64encode(payload).decode(),
                      "client_verifier": client_verifier},
            )
            r.raise_for_status()
            return r.json()
        except httpx.HTTPError as exc:
            raise StorageError(f"WRITE failed: {exc}") from exc

    async def commit(self, filename: str, start: int, end: int,
                     verifier: str) -> dict:
        try:
            r = await self._client.post(
                f"/files/{filename}/commit",
                json={"start": start, "end": end, "verifier": verifier},
            )
            r.raise_for_status()
            return r.json()
        except httpx.HTTPError as exc:
            raise StorageError(f"COMMIT failed: {exc}") from exc

    async def read(self, filename: str, start: int, length: int,
                   view: str = "stable") -> dict:
        try:
            r = await self._client.get(
                f"/files/{filename}",
                params={"start": start, "length": length, "view": view},
            )
            r.raise_for_status()
            return r.json()
        except httpx.HTTPError as exc:
            raise StorageError(f"READ failed: {exc}") from exc

    async def restart(self) -> dict:
        try:
            r = await self._client.post("/admin/restart")
            r.raise_for_status()
            return r.json()
        except httpx.HTTPError as exc:
            raise StorageError(f"restart failed: {exc}") from exc

    async def arm_restart_after_writes(self, count: int) -> dict:
        try:
            r = await self._client.post(
                "/admin/arm-restart-after-writes", json={"count": count})
            r.raise_for_status()
            return r.json()
        except httpx.HTTPError as exc:
            raise StorageError(f"arm failed: {exc}") from exc
