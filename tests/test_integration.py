"""端到端写回演练：真实 uvicorn 进程 + 存储替身重启。"""
from __future__ import annotations

import base64


def b64(s: bytes) -> str:
    return base64.b64encode(s).decode()


def _write(api, name, start, payload):
    return api.post(f"/files/{name}/write",
                    json={"start": start, "data_b64": b64(payload)}).json()


def test_happy_path_write_commit_verifiers_match(api):
    r = _write(api, "frameA.raw", 0, b"0123456789")
    verifier = r["write_verifier"]
    assert r["unconfirmed_ranges"] == [{"start": 0, "end": 10}]

    c = api.post("/files/frameA.raw/commit",
                 json={"start": 0, "end": 10})
    assert c.status_code == 200
    body = c.json()
    assert body["status"] == "all_confirmed"
    assert body["confirmed_ranges"] == [{"start": 0, "end": 10}]
    assert body["unconfirmed_ranges"] == []
    # WRITE 与 COMMIT 返回同一写验证器才确认
    g = body["rounds"][0]["groups"][0]
    assert g["matched"] is True
    assert g["verifier_sent"] == verifier == g["verifier_returned"]

    rb = api.get("/files/frameA.raw/readback").json()
    assert base64.b64decode(rb["data_b64"]) == b"0123456789"


def test_storage_restart_loses_unstable_and_rewrite_recovers(api):
    _write(api, "frameB.raw", 0, b"abcdefghij")

    # 存储重启：换验证器、丢掉未刷盘 overlay
    restart = api.post("/admin/storage/restart").json()
    new_verifier = restart["verifier"]

    c = api.post("/files/frameB.raw/commit",
                 json={"start": 0, "end": 10})
    assert c.status_code == 200
    body = c.json()
    assert body["status"] == "all_confirmed"
    # 第 1 轮验证器不符，自动补写后第 2 轮匹配
    assert body["rounds"][0]["groups"][0]["matched"] is False
    assert body["rounds"][1]["groups"][0]["matched"] is True
    assert body["rounds"][1]["rewritten_bytes"] == 10
    assert body["rounds"][1]["groups"][0]["verifier_returned"] == new_verifier

    rb = api.get("/files/frameB.raw/readback").json()
    assert base64.b64decode(rb["data_b64"]) == b"abcdefghij"


def test_partial_commit_then_restart_keeps_confirmed_bytes(api):
    # 先写 [0,10) 并只确认 [0,4)
    _write(api, "frameC.raw", 0, b"0123456789")
    c1 = api.post("/files/frameC.raw/commit",
                  json={"start": 0, "end": 4}).json()
    assert c1["confirmed_ranges"] == [{"start": 0, "end": 4}]

    # 重启后再对整个 [0,10) 提交：已落盘的 [0,4) 不补写、不丢失
    api.post("/admin/storage/restart")
    c2 = api.post("/files/frameC.raw/commit",
                  json={"start": 0, "end": 10})
    assert c2.status_code == 200
    body = c2.json()
    assert body["status"] == "all_confirmed"
    # 补写只针对剩余 6 字节
    assert body["rounds"][1]["rewritten_bytes"] == 6
    assert body["confirmed_ranges"] == [{"start": 0, "end": 10}]

    rb = api.get("/files/frameC.raw/readback").json()
    assert base64.b64decode(rb["data_b64"]) == b"0123456789"


def test_overlapping_writes_last_accepted_content_survives(api):
    # 旧写入 [0,10)，后来的重叠写入 [5,8)=XYZ 已确认落盘
    _write(api, "frameD.raw", 0, b"0123456789")
    _write(api, "frameD.raw", 5, b"XYZ")
    api.post("/files/frameD.raw/commit",
             json={"start": 5, "end": 8}).raise_for_status()
    api.post("/admin/storage/restart")

    # 重启后补写整个范围：已落盘的 XYZ 必须保住
    c = api.post("/files/frameD.raw/commit",
                 json={"start": 0, "end": 10})
    assert c.status_code == 200
    body = c.json()
    assert body["status"] == "all_confirmed"
    assert body["rounds"][1]["rewritten_bytes"] == 7  # [0,5)+[8,10)

    rb = api.get("/files/frameD.raw/readback").json()
    assert base64.b64decode(rb["data_b64"]) == b"01234XYZ89"


def test_restart_during_rewrite_returns_pending_ranges_409(api):
    write_verifier = _write(api, "frameE.raw", 0,
                            b"abcdefghij")["write_verifier"]
    api.post("/admin/storage/restart")

    # 演练钩子：下一次 WRITE（即补写）受理后存储再次重启
    armed = api.post("/admin/storage/arm-restart-after-writes",
                     json={"count": 1}).json()
    assert armed["armed"] is True

    c = api.post("/files/frameE.raw/commit",
                 json={"start": 0, "end": 10})
    assert c.status_code == 409
    detail = c.json()["detail"]
    assert detail["code"] == "storage_restarted_during_rewrite"
    # 补写受理的数据随重启丢失，整段仍待确认并交回调用方重试
    assert detail["unconfirmed_ranges"] == [{"start": 0, "end": 10}]

    # 台账里不得留下重启后新验证器的“幽灵段”：pending 仍持有旧验证器
    state = api.get("/files/frameE.raw/state").json()
    assert {p["verifier"] for p in state["pending"]} == {write_verifier}
    assert state["confirmed"] == []

    # 调用方按返回范围重试 + 重新 COMMIT 后成功
    r = api.post("/files/frameE.raw/retry",
                 json={"start": 0, "end": 10})
    assert r.status_code == 200
    c2 = api.post("/files/frameE.raw/commit",
                  json={"start": 0, "end": 10})
    assert c2.status_code == 200
    assert c2.json()["status"] == "all_confirmed"

    rb = api.get("/files/frameE.raw/readback").json()
    assert base64.b64decode(rb["data_b64"]) == b"abcdefghij"


def test_readback_views_on_storage(api):
    name = "frameF.raw"
    _write(api, name, 0, b"unstable!!")
    # 通过编排服务的 readback（stable 视图）此时应读不到数据
    rb = api.get(f"/files/{name}/readback").json()
    assert rb["storage_stable_size"] == 0
    assert rb["data_b64"] == ""
    # 确认后即可读回
    api.post(f"/files/{name}/commit", json={"start": 0, "end": 10})
    rb = api.get(f"/files/{name}/readback").json()
    assert base64.b64decode(rb["data_b64"]) == b"unstable!!"
