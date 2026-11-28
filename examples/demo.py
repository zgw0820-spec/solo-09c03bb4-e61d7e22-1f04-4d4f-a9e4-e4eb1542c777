#!/usr/bin/env python3
"""端到端 API 演练脚本（仅用标准库，可对容器或本地进程运行）。

演示完整剧情：

1. 按偏移提交 UNSTABLE 写入，保存 WRITE 响应的写验证器；
2. 存储重启 -> 验证器不符，COMMIT 自动补写待确认字节后确认；
3. 重叠写入中后来已落盘的字节在补写时被保住；
4. 补写期间再次重启 -> 收到 409 与待确认范围，按范围重试成功；
5. 回读已确认落盘的字节（文本可读输出）。

用法：
    python examples/demo.py                 # 默认 http://127.0.0.1:8080
    python examples/demo.py http://api:8080
"""
from __future__ import annotations

import base64
import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8080"


def call(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def show(title: str, status: int, body: dict) -> None:
    print(f"\n=== {title} -> HTTP {status} ===")
    print(json.dumps(body, indent=2, ensure_ascii=False))


def b64(s: bytes) -> str:
    return base64.b64encode(s).decode()


def main() -> None:
    name = "frame.demo"
    call("POST", "/admin/reset")
    call("POST", "/admin/storage/restart")

    # 1) UNSTABLE 写入 [0,10)，其中 [5,8) 后来被 XYZ 覆盖
    show("WRITE [0,10)", *call("POST", f"/files/{name}/write",
                               {"start": 0, "data_b64": b64(b"0123456789")}))
    show("WRITE [5,8)=XYZ", *call("POST", f"/files/{name}/write",
                                  {"start": 5, "data_b64": b64(b"XYZ")}))

    # 2) 先确认后来写入的 [5,8)
    show("COMMIT [5,8)", *call("POST", f"/files/{name}/commit",
                               {"start": 5, "end": 8}))

    # 3) 存储重启：换验证器、丢未刷盘内容
    show("STORAGE RESTART", *call("POST", "/admin/storage/restart"))

    # 4) 对整个 [0,10) COMMIT：验证器不符 -> 自动补写（跳过已确认的 XYZ）
    show("COMMIT [0,10) after restart",
         *call("POST", f"/files/{name}/commit",
               {"start": 0, "end": 10}))

    # 5) 新文件只写不提交；武装“下一次 WRITE 后重启”，让补写期间再次重启，
    #    观察 409 与返回的待确认范围
    name2 = "frame.restart-midrewrite"
    show("WRITE second file [0,10)",
         *call("POST", f"/files/{name2}/write",
               {"start": 0, "data_b64": b64(b"abcdefghij")}))
    call("POST", "/admin/storage/restart")
    call("POST", "/admin/storage/arm-restart-after-writes", {"count": 1})
    show("COMMIT while storage restarts mid-rewrite",
         *call("POST", f"/files/{name2}/commit",
               {"start": 0, "end": 10}))

    # 6) 按 409 返回的范围显式重试，再 COMMIT
    show("RETRY rewrite [0,10)", *call("POST", f"/files/{name2}/retry",
                                       {"start": 0, "end": 10}))
    show("RE-COMMIT [0,10)", *call("POST", f"/files/{name2}/commit",
                                   {"start": 0, "end": 10}))

    # 7) 可读回读：data_text 为已落盘字节的 UTF-8 文本
    status, body = call("GET", f"/files/{name}/readback?start=0&length=10")
    show("READBACK stable bytes (file 1)", status, body)
    raw = base64.b64decode(body["data_b64"])
    print(f"\n落盘内容文本视图: {raw.decode('utf-8')!r}  (期望 '01234XYZ89')")
    assert raw == b"01234XYZ89", raw

    status, body2 = call("GET", f"/files/{name2}/readback?start=0&length=10")
    show("READBACK stable bytes (file 2)", status, body2)
    raw2 = base64.b64decode(body2["data_b64"])
    print(f"落盘内容文本视图: {raw2.decode('utf-8')!r}  (期望 'abcdefghij')")
    assert raw2 == b"abcdefghij", raw2
    print("演示通过 ✓")


if __name__ == "__main__":
    main()
