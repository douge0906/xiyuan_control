"""当天 0 点起的活跃曲线与 device_hours 写入的单测（自带 runner）。

跑法：``python tests/test_active_hours.py``
"""

from __future__ import annotations

import sys
import tempfile
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db, security, stats  # noqa: E402


def _seed(conn) -> str:
    now = security.now().replace(minute=0, second=0, microsecond=0)
    day = now.strftime("%Y-%m-%d")
    h0, h1 = f"{day}T00", f"{day}T01"
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%dT23")
    stamp = security.iso()

    for uid in (1, 2):
        conn.execute(
            """INSERT INTO users (id, student_hash, student_alias, account_key,
                                  display_name, status, created_at)
               VALUES (?, ?, ?, ?, '', 'active', ?)""",
            (uid, f"v2:k{uid}", f"user{uid}", f"k{uid}", stamp),
        )
    for device_id, serial, status, uid in ((1, "ser-1", "active", 1),
                                          (2, "ser-2", "active", 1),
                                          (3, "ser-3", "removed", 1),
                                          (4, "ser-4", "active", 2)):
        conn.execute(
            """INSERT INTO devices (id, installation_id, public_key, device_serial,
                                    status, created_at, last_seen)
               VALUES (?, ?, 'pk', ?, ?, ?, ?)""",
            (device_id, f"inst-{device_id}", serial, status, stamp, stamp),
        )
        conn.execute(
            """INSERT INTO sessions (user_id, device_id, access_hash, access_exp,
                                     refresh_hash, refresh_exp, created_at, last_seen)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (uid, device_id, f"a{device_id}", stamp, f"r{device_id}", stamp,
             stamp, stamp),
        )

    # 今天 0 点：同一用户两台在线设备只算 1，归档设备不算。
    # 1 点：同一用户继续活跃，累计不应增加。
    # 昨天 23 点：另一个用户，不应进今天的累计（过零点重置）。
    conn.executemany(
        "INSERT INTO device_hours (device_id, hour) VALUES (?, ?)",
        [(1, h0), (2, h0), (1, h1), (3, h0), (4, yesterday)],
    )
    return day


def test_hourly_is_today_from_midnight() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "control.db"
        conn = db.connect(path)
        try:
            conn.executescript(db.SCHEMA)
            day = _seed(conn)
            items = stats.hourly(conn)
            conn.commit()
        finally:
            conn.close()

        assert len(items) == 24
        assert items[0]["hour"] == f"{day}T00"
        assert items[0]["label"] == "00:00"
        assert items[-1]["hour"] == f"{day}T23"
        assert items[0]["active"] == 1, "两台设备同一用户只算 1，归档设备不算"
        assert items[1]["active"] == 1
        assert items[2]["active"] == 0
        cum = [x["cumulative"] for x in items]
        assert cum == sorted(cum), "累计值必须单调不减"
        assert cum[0] == 1 and cum[1] == 1, "同一用户跨小时只累计一次"
        assert cum[-1] == 1, "昨天 23 点的用户不应进今天的累计"
        assert [x["current"] for x in items].count(True) == 1
        assert items[security.now().hour]["current"] is True


def test_touch_device_day_also_writes_hour() -> None:
    from app import api  # 依赖 fastapi，放到用例里，纯统计用例可单独跑

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "control.db"
        conn = db.connect(path)
        try:
            conn.executescript(db.SCHEMA)
            api.touch_device_day(conn, 7)
            api.touch_device_day(conn, 7)  # 幂等：同小时不重复
            days = conn.execute("SELECT day FROM device_days WHERE device_id = 7").fetchall()
            hours = conn.execute("SELECT hour FROM device_hours WHERE device_id = 7").fetchall()
            conn.commit()
        finally:
            conn.close()

        assert [r["day"] for r in days] == [security.today()]
        assert [r["hour"] for r in hours] == [security.now().strftime("%Y-%m-%dT%H")]


def test_calendar_paging_and_midnight() -> None:
    from unittest.mock import patch
    from datetime import datetime
    from contextlib import closing
    with tempfile.TemporaryDirectory() as tmp, closing(db.connect(Path(tmp) / "test.db")) as conn:
        conn.executescript(db.SCHEMA)
        midnight = datetime(2027, 1, 1, tzinfo=security.TZ)
        with patch.object(security, "now", return_value=midnight):
            _seed(conn)
            page = stats.hourly_page(conn)
            assert page["day"] == "2027-01-01"
            assert page["firstDay"] == "2026-12-31"
            assert page["items"][0]["current"]
            assert sum(i["future"] for i in page["items"]) == 23
            old = stats.hourly_page(conn, "2026-12-31")["items"]
            assert len(old) == 24 and old[-1]["active"] == 1
            assert old[0]["cumulative"] == 0 and old[-1]["cumulative"] == 1
            assert not any(i["current"] or i["future"] for i in old)
            assert page["firstRecord"] == "2026-12-31T23"
            conn.execute("INSERT INTO device_hours VALUES (1, '2026-12-01T01')")
            assert stats.hourly_page(conn)["firstDay"] == "2026-12-03"
            for day in ["2026-12-02", "2027-01-02", "2026-12-32", "20261231", ""]:
                try:
                    stats.hourly_page(conn, day)
                except ValueError:
                    continue
                raise AssertionError(day)


if __name__ == "__main__":
    wanted = set(sys.argv[1:])
    tests = [
        (name, fn)
        for name, fn in sorted(globals().items())
        if name.startswith("test_") and callable(fn)
        and (not wanted or name in wanted)
    ]
    for name, fn in tests:
        fn()
        print(f"ok  {name}")
    print(f"\n{len(tests)} passed")
