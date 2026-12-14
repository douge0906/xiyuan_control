"""生成/更新今天的天气公告。

用法（在仓库根目录）：
    python tools/weather_brief.py
    python tools/weather_brief.py --content-dir content --force

建议用 cron 每天早上跑一次，例如 06:30：
    30 6 * * * cd /srv/xiyuan_control && .venv/bin/python tools/weather_brief.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import campus_weather, weather_brief  # noqa: E402
from app.config import Config  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="把今天的天气写进控制台公告")
    parser.add_argument(
        "--content-dir",
        default=str(ROOT / "content"),
        help="内容目录（默认仓库下的 content/）",
    )
    parser.add_argument("--force", action="store_true", help="兼容旧任务，仍使用共享快照")
    args = parser.parse_args()

    payload = campus_weather.snapshot(Config(ROOT))
    if not payload or payload.get("stale"):
        print("校区快照未就绪，跳过天气公告")
        return 1

    message = weather_brief.build(payload)
    weather_brief.upsert(Path(args.content_dir), message)
    print(f"已写入公告：{message['id']} {message['title']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
