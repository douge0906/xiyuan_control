"""把当日天气写进控制台公告（messages.json）。

由 ``tools/weather_brief.py`` 或 cron 调用：
- 同一天重复运行只更新同一条（id = ``weather-YYYYMMDD``）；
- 只保留最近几条天气公告，其它公告一条不动；
- 新公告放在最前面，控制台「公告」编辑器里可直接改或删。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import content, content_store, weather

TZ = timezone(timedelta(hours=8))
ID_PREFIX = "weather-"
KEEP = 5


def _round(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return round(float(value))
    except (TypeError, ValueError):
        return None


def build(payload: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """从天气数据生成一条公告（不落盘）。"""
    moment = now or datetime.now(TZ)
    day = moment.astimezone(TZ).date()
    cur = payload.get("current") or {}
    daily = payload.get("daily") or {}
    highs = daily.get("temperature_2m_max") or []
    lows = daily.get("temperature_2m_min") or []
    rains = daily.get("precipitation_probability_max") or []
    temp = _round(cur.get("temperature_2m"))
    code = cur.get("weather_code")
    desc = weather.describe(int(code)) if code is not None else "未知"
    high = _round(highs[0]) if highs else None
    low = _round(lows[0]) if lows else None
    rain = _round(rains[0]) if rains else None
    wind = _round(cur.get("wind_speed_10m"))

    if low is not None and high is not None:
        title = f"今天 {low}–{high}°，{desc}"
    elif temp is not None:
        title = f"现在 {temp}°，{desc}"
    else:
        title = desc

    lines: list[str] = []
    if temp is not None:
        lines.append(f"现在 {temp}°，{desc}。")
    if low is not None and high is not None:
        lines.append(f"今天 {low}–{high}°。")
    if rain is not None:
        lines.append(f"降水概率 {rain}%。")
    if wind is not None:
        lines.append(f"风速 {wind} km/h。")
    lines.append("打开 App 首页的天气卡片可以看未来 7 天。")
    if payload.get("source"):
        lines.append("来源 · " + " · ".join([payload["source"], *payload.get("credits", [])]))

    return {
        "id": f"{ID_PREFIX}{day.strftime('%Y%m%d')}",
        "title": title,
        "body": "\n\n".join(lines),
        "date": day.isoformat(),
        "pinned": False,
    }


def upsert(
    content_dir: Path,
    message: dict[str, Any],
    keep: int = KEEP,
) -> list[dict[str, Any]]:
    """插入/更新当天公告并裁剪旧天气公告，返回写入后的完整列表。"""
    items = content.load(content_dir, "messages") or []
    if not isinstance(items, list):
        items = []
    message_id = str(message.get("id") or "")
    kept = [
        m for m in items
        if isinstance(m, dict) and str(m.get("id") or "") != message_id
    ]
    old = [m for m in kept if str(m.get("id") or "").startswith(ID_PREFIX)]
    old.sort(key=lambda m: str(m.get("id") or ""), reverse=True)
    drop = {str(m.get("id")) for m in old[max(0, keep - 1):]}
    kept = [m for m in kept if str(m.get("id") or "") not in drop]
    result = [message, *kept]
    content_store.save(content_dir, "messages", result)
    return result
