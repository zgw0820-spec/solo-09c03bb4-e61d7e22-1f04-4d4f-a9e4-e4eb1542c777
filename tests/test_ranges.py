"""区间工具单元测试。"""
from app.ranges import format_ranges, intersect, subtract, total_len, union


def test_union_sorts_and_merges():
    assert union([(10, 20), (0, 5), (5, 10)]) == [(0, 20)]
    assert union([(0, 4), (8, 9), (3, 8)]) == [(0, 9)]
    assert union([(1, 1), (5, 6)]) == [(5, 6)]  # 空区间丢弃


def test_subtract_splits():
    assert subtract([(0, 10)], 3, 7) == [(0, 3), (7, 10)]
    assert subtract([(0, 10)], 0, 5) == [(5, 10)]
    assert subtract([(0, 10)], 10, 20) == [(0, 10)]
    assert subtract([(0, 5), (8, 12)], 4, 9) == [(0, 4), (9, 12)]


def test_intersect_and_len():
    assert intersect([(0, 10), (20, 30)], 5, 25) == [(5, 10), (20, 25)]
    assert total_len([(0, 10), (20, 30)]) == 20


def test_format():
    assert format_ranges([(0, 3), (8, 9)]) == "0:3,8:9"
    assert format_ranges([]) == "-"
