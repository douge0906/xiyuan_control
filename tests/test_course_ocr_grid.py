"""课表截图还原的网格回归（自带 runner，仓库里没有 pytest）。

跑法：`python tests/test_course_ocr_grid.py`

覆盖三处曾经真实发生过、并且会让整条记录错的缺陷：
1. 表头剥离把「星期一」截成「一」（表头名恰好是值的字面前缀）；
2. 合班格比列宽，按文字中心吸附把 `26测试1、26测试2` 吸进「教师」列，
   教师变成 `26测试1、26测试2教师甲`、班级反而空了；
3. 节次和周次挤在同一格（`9-10节2周`）时只解析出 9-10 节，周次整条丢失。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import course_ocr as ocr  # noqa: E402


def _line(text: str, left: float, top: float, width: float | None = None) -> dict:
    w = width if width is not None else max(6.0, len(text) * 8.0)
    return {"text": text, "left": float(left), "right": float(left + w),
            "top": float(top), "bottom": float(top + 14)}


def _table(cols: list[float], rows: list[list[str]],
           top0: float = 30.0, dy: float = 30.0) -> list[dict]:
    out: list[dict] = []
    for r, row in enumerate(rows):
        for c, cell in enumerate(row):
            if cell:
                out.append(_line(cell, cols[c], top0 + r * dy))
    return out


HEADER = ["课程名称", "班级名称", "教师", "教室", "星期", "节次", "周次"]


def test_header_strip_keeps_weekday_value() -> None:
    """「星期一」不能被当表头前缀剥成「一」。"""
    lines = _table([20, 200, 340, 470, 600, 660, 780], [
        HEADER,
        ["示例课程实验", "26测试1", "教师甲",
         "实验楼201", "星期一", "9-10节2周", ""],
    ])
    recs = ocr._table_courses(lines)
    assert len(recs) == 1, recs
    rec = recs[0]
    assert rec["weekday"] == 1, f"星期一 被剥成 一，weekday={rec['weekday']}"
    assert rec["startSlot"] == 9 and rec["endSlot"] == 10, rec
    assert rec["weeks"] == "2周", f"节次格里的周次丢了：{rec['weeks']!r}"


def test_wide_class_cell_stays_in_class_column() -> None:
    """合班文字比列宽时按左边界落列，教师不能被班级串污染。"""
    lines = _table([20, 200, 340, 470, 600, 660, 780], [
        HEADER,
        ["示例课程实验", "26测试1、26测试2教师甲", "教师甲",
         "实验楼202", "星期六", "3-4节14周", ""],
    ])
    recs = ocr._table_courses(lines)
    assert len(recs) == 1, recs
    rec = recs[0]
    assert rec["className"] == "26测试1、26测试2", rec["className"]
    assert rec["teacher"] == "教师甲", rec["teacher"]
    assert rec["weekday"] == 6, f"星期六 被日期反推盖掉：{rec['weekday']}"
    assert rec["startSlot"] == 3 and rec["endSlot"] == 4, rec
    assert rec["weeks"] == "14周", rec["weeks"]


def test_date_cell_not_used_as_course_name() -> None:
    """课程名列里出现纯日期时不能当成课程名。"""
    lines = _table([20, 200, 340, 470, 600, 660, 780], [
        HEADER,
        ["2026-09-16", "26测试1", "教师甲",
         "实验楼202", "星期六", "3-4节14周", ""],
    ])
    recs = ocr._table_courses(lines)
    assert all("2026" not in r["name"] for r in recs), recs


def test_excel_date_slot_glued_still_parses() -> None:
    """Excel 截图把日期和节次粘成 `202609151-2` 时仍然解析正确。"""
    lines = _table([20, 200, 340, 470, 600, 660, 780], [
        HEADER,
        ["PLC原理及应用", "26测试1", "张三", "实验楼302",
         "星期二", "202609151-2", "1-16周"],
    ])
    recs = ocr._table_courses(lines)
    assert len(recs) == 1, recs
    rec = recs[0]
    assert (rec["startSlot"], rec["endSlot"]) == (1, 2), rec
    assert rec["weekday"] == 2, rec
    assert rec["academicYear"] == "2026-2027", rec


def test_merged_weekday_slots_weeks_token() -> None:
    """OCR 把「星期一」「9-10节」「2周」三格连成一个 token 时不能丢字段。

    实测：窄列相邻时 RapidOCR 会把它们合成一行 `星期—9-10节2周`，该行只落进
    最左的「星期」列，节次和周次两列因此空着。同时「星期一」的「一」会被认成
    横线。
    """
    lines = _table([20, 512, 748, 862, 1330, 1412, 1490], [
        ["课程名称", "班级名称", "教师", "教室", "星期", "节次", "周次"],
        ["示例课程实验", "26测试1", "教师甲",
         "实验楼201", "星期—9-10节2周", "", ""],
    ], dy=110.0)
    recs = ocr._table_courses(lines)
    assert len(recs) == 1, recs
    rec = recs[0]
    assert rec["weekday"] == 1, rec
    assert (rec["startSlot"], rec["endSlot"]) == (9, 10), rec
    assert rec["weeks"] == "2周", rec


def test_weekday_dash_variants() -> None:
    """`星期一` 的「一」被认成各种横线时都按周一处理，但别把「星期三」认成周一。"""
    for raw in ("星期—", "星期–", "星期-", "星期一", "周—"):
        assert ocr._cell_weekday(raw) == 1, raw
    assert ocr._cell_weekday("星期三") == 3
    assert ocr._cell_weekday("星期六3-4节14周") == 6


def _main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
        except AssertionError as exc:
            failed += 1
            print(f"FAIL {fn.__name__}: {exc}")
        else:
            print(f"ok   {fn.__name__}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_main())
