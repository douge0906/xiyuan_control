"""天气：Open-Meteo 代理 + 短缓存。

仅当和风天气与有效缓存均不可用时，由校园采集器调用。
- 坐标固定为无锡学院（校园所在地，不需要定位权限）；
- 10 分钟内存缓存，避免每台设备都打一次上游；
- 上游失败时回退到过期缓存，并标 ``stale: true``；
- 返回结构与 Open-Meteo 原始 JSON 一致，客户端一套解析两处复用。
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

LAT = 31.58517
LON = 120.4656
TZ_NAME = "Asia/Shanghai"
TZ = timezone(timedelta(hours=8))
UPSTREAM = "https://api.open-meteo.com/v1/forecast"
CACHE_TTL = 600  # 10 分钟
TIMEOUT = 8.0

_lock = threading.Lock()
_cache: dict[str, Any] | None = None
_cached_at = 0.0


class WeatherError(RuntimeError):
    """上游不可用且没有可回退的缓存。"""


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def _params() -> dict[str, str]:
    return {
        "latitude": str(LAT),
        "longitude": str(LON),
        "current": (
            "temperature_2m,relative_humidity_2m,apparent_temperature,"
            "is_day,weather_code,wind_speed_10m"
        ),
        "daily": (
            "weather_code,temperature_2m_max,temperature_2m_min,"
            "precipitation_probability_max"
        ),
        "hourly": "temperature_2m,weather_code,precipitation_probability,is_day",
        "forecast_hours": "36",
        "minutely_15": "precipitation",
        "forecast_minutely_15": "10",
        "timezone": TZ_NAME,
        "forecast_days": "7",
    }


def _request() -> dict[str, Any]:
    with httpx.Client(timeout=TIMEOUT) as client:
        res = client.get(UPSTREAM, params=_params())
        res.raise_for_status()
        data = res.json()
    if not isinstance(data, dict):
        raise WeatherError("天气数据格式异常")
    return data


def fetch(force: bool = False) -> dict[str, Any]:
    """返回天气数据；同一次结果带 ``updatedAt`` 与 ``stale``。"""
    global _cache, _cached_at
    now = time.time()
    with _lock:
        if not force and _cache is not None and now - _cached_at < CACHE_TTL:
            return {**_cache, "stale": False}
    try:
        data = _request()
    except Exception as exc:  # noqa: BLE001 - 上游什么错都可能抛
        with _lock:
            if _cache is not None:
                return {**_cache, "stale": True}
        raise WeatherError("天气服务暂时不可用") from exc
    payload = dict(data)
    payload["updatedAt"] = now_iso()
    payload["stale"] = False
    with _lock:
        _cache = payload
        _cached_at = now
    return payload


def describe(code: int) -> str:
    """WMO 天气代码 → 中文短描述（与客户端 ``WeatherService.describe`` 一致）。"""
    if code == 0:
        return "晴"
    if code == 1:
        return "晴间多云"
    if code == 2:
        return "多云"
    if code == 3:
        return "阴"
    if code in (45, 48):
        return "雾"
    if 51 <= code <= 57:
        return "毛毛雨"
    if 61 <= code <= 67:
        return "雨"
    if 71 <= code <= 77:
        return "雪"
    if 80 <= code <= 82:
        return "阵雨"
    if code in (85, 86):
        return "阵雪"
    if code == 95:
        return "雷阵雨"
    if code in (96, 99):
        return "雷暴冰雹"
    return "未知"
