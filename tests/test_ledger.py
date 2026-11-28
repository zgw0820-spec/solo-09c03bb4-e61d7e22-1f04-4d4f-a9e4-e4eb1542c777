"""写验证台账单元测试：重叠后写覆盖、验证器匹配确认、补写计划。"""
from app.ledger import FileLedger


def test_overlapping_writes_last_wins_in_pending():
    led = FileLedger("f")
    led.apply_write(0, b"0123456789", "v1")
    led.apply_write(4, b"ABCD", "v2")  # 覆盖 [4,8)
    pending = led.pending_ranges()
    assert pending == [(0, 10)]
    # 段被切成 [0,4)v1 与 [4,8)v2、[8,10)v1
    by_verifier = {}
    for seg in led.pending:
        by_verifier.setdefault(seg.verifier, []).append(seg)
    assert {s.start for s in by_verifier["v1"]} == {0, 8}
    assert by_verifier["v2"][0].payload == b"ABCD"


def test_mark_confirmed_verifier_mismatch_keeps_pending():
    led = FileLedger("f")
    led.apply_write(0, b"01234", "v1")
    # COMMIT 返回了新验证器（存储重启），不匹配 -> 不确认
    confirmed = led.mark_confirmed(0, 5, "v2")
    assert confirmed == []
    assert led.unconfirmed_ranges() == [(0, 5)]
    # 匹配后确认
    confirmed = led.mark_confirmed(0, 5, "v1")
    assert confirmed == [(0, 5)]
    assert led.unconfirmed_ranges() == []
    assert led.confirmed == [(0, 5)]


def test_partial_commit_and_rewrite_plan_skips_confirmed():
    led = FileLedger("f")
    led.apply_write(0, b"0123456789", "v1")
    led.mark_confirmed(0, 4, "v1")  # 只确认 [0,4)
    assert led.unconfirmed_ranges() == [(4, 10)]
    plan = led.rewrite_plan((0, 10))
    assert [(p.start, p.end) for p in plan] == [(4, 10)]
    assert plan[0].payload == b"456789"


def test_rewrite_after_restart_preserves_later_confirmed_bytes():
    """重叠场景：后写的部分已经落盘，补写旧范围时不得覆盖它。"""
    led = FileLedger("f")
    led.apply_write(0, b"0123456789", "v1")          # 旧写入
    led.apply_write(5, b"XYZ", "v2")                  # 后来的重叠写入
    led.mark_confirmed(5, 8, "v2")                    # 后来内容已落盘
    # 存储重启，v1 失效；对 [0,10) 做补写计划
    plan = led.rewrite_plan((0, 10))
    covered = b""
    for seg in plan:
        covered += seg.payload
    # 已确认的 [5,8) 不在计划内，待补的是 [0,5) 与 [8,10)
    assert [(s.start, s.end) for s in plan] == [(0, 5), (8, 10)]
    assert b"".join(s.payload for s in plan) == b"0123489"


def test_selection_bounds_queries():
    led = FileLedger("f")
    led.apply_write(0, b"0123456789", "v1")
    assert led.pending_ranges((3, 7)) == [(3, 7)]
    plan = led.rewrite_plan((2, 6))
    assert [(p.start, p.end) for p in plan] == [(2, 6)]
    assert plan[0].payload == b"2345"
