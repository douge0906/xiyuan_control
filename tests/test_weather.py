"""天气代理与天气公告的单测（自带 runner，仓库里没有 pytest）。

跑法：``python tests/test_weather.py``
"""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import weather, weather_brief  # noqa: E402

TZ = timezone(timedelta(hours=8))

SAMPLE = {
    "current": {
        "temperature_2m": 9.6,
        "relative_humidity_2m": 66,
        "apparent_temperature": 7.2,
        "is_day": 1,
        "weather_code": 2,
        "wind_speed_10m": 12.4,
    },
    "daily": {
        "time": ["2026-12-09"],
        "weather_code": [2],
        "temperature_2m_max": [11.2],
        "temperature_2m_min": [3.6],
        "precipitation_probability_max": [20],
    },
    "hourly": {
        "time": ["2026-12-09T12:00"],
        "temperature_2m": [10.1],
        "weather_code": [2],
        "precipitation_probability": [15],
    },
}


def test_describe() -> None:
    assert weather.describe(0) == "晴"
    assert weather.describe(2) == "多云"
    assert weather.describe(45) == "雾"
    assert weather.describe(63) == "雨"
    assert weather.describe(95) == "雷阵雨"
    assert weather.describe(1234) == "未知"


def test_fetch_cache_and_stale() -> None:
    weather._cache = None
    weather._cached_at = 0
    calls: list[int] = []
    original = weather._request
    try:
        weather._request = lambda: calls.append(1) or dict(SAMPLE)
        first = weather.fetch()
        second = weather.fetch()
        assert len(calls) == 1, "TTL 内应只打一次上游"
        assert first["stale"] is False and second["stale"] is False

        # 过期后上游失败：回退旧缓存并标 stale。
        weather._cached_at = 0

        def boom() -> dict:
            raise RuntimeError("upstream down")

        weather._request = boom
        stale = weather.fetch()
        assert stale["stale"] is True
        assert stale["current"]["temperature_2m"] == 9.6

        # 没有缓存时失败必须抛 WeatherError，而不是返回空数据。
        weather._cache = None
        try:
            weather.fetch()
        except weather.WeatherError:
            pass
        else:
            raise AssertionError("没有缓存时应当抛 WeatherError")
    finally:
        weather._request = original
        weather._cache = None
        weather._cached_at = 0


def test_brief_build() -> None:
    msg = weather_brief.build(SAMPLE, now=datetime(2026, 12, 9, 7, tzinfo=TZ))
    assert msg["id"] == "weather-20261209"
    assert msg["date"] == "2026-12-09"
    assert msg["title"] == "今天 4–11°，多云"
    assert "现在 10°，多云" in msg["body"]
    assert "降水概率 20%" in msg["body"]
    credited = weather_brief.build(dict(SAMPLE, source="和风天气", credits=["credit"]))
    assert "来源 · 和风天气 · credit" in credited["body"]


def test_brief_upsert_prunes_only_weather() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        content_dir = Path(tmp)
        (content_dir / "messages.json").write_text(
            json.dumps(
                [
                    {"id": "welcome-001", "title": "欢迎", "body": "普通公告"},
                    {"id": "weather-20261201", "title": "上上周", "body": "x"},
                    {"id": "weather-20261202", "title": "上周", "body": "x"},
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        msg = weather_brief.build(SAMPLE, now=datetime(2026, 12, 9, 7, tzinfo=TZ))
        weather_brief.upsert(content_dir, msg, keep=2)
        items = json.loads((content_dir / "messages.json").read_text(encoding="utf-8"))
        ids = [m["id"] for m in items]
        assert ids[0] == "weather-20261209"
        assert "welcome-001" in ids, "普通公告不能被裁掉"
        assert "weather-20261202" in ids, "最近一条旧天气公告保留"
        assert "weather-20261201" not in ids, "超过保留数量的旧天气公告应删除"

        # 同一天重复执行：更新同一条，不产生重复。
        weather_brief.upsert(content_dir, msg, keep=2)
        items = json.loads((content_dir / "messages.json").read_text(encoding="utf-8"))
        assert [m["id"] for m in items].count("weather-20261209") == 1


if __name__ == "__main__":
    tests = [
        (name, fn)
        for name, fn in sorted(globals().items())
        if name.startswith("test_") and callable(fn)
    ]
    for name, fn in tests:
        fn()
        print(f"ok  {name}")
    print(f"\n{len(tests)} passed")
