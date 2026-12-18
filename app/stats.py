"""统计查询：概览、趋势、分布、列表。

DAU/WAU/MAU 自 2026-11-04 起按「去重用户」统计（此前是 device_days 的设备数）：
device_days 只记 device_id，设备归谁要靠 sessions 反查 —— 取该设备上最后一次
登录的那条会话。查不到用户的设备（从没登录过的纯匿名设备）按设备本身各计 1，
不让它们凭空消失。一个用户换了几台设备仍只算 1；归档设备依旧不进任何统计。
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

from . import security

# 2026-11-02：归档设备（status='removed'）是设备去重留下的历史记录，
# 只是为了让旧记录可追溯，不代表一台在用的设备。
# 它不能进任何统计：概览卡片、版本/平台分布、新增趋势、DAU/WAU/MAU。
_NOT_REMOVED = "status != 'removed'"
_LIVE_DEVICE_IDS = "SELECT id FROM devices WHERE status != 'removed'"

# 设备 → 用户。同一台设备可能被多个学号登录过（换人用、重装重登），
# 取最后登录的那条会话（last_seen 打平时用 id 兜底，和 devices() 的排序同规矩）。
# 刻意不过滤 revoked_at：令牌被撤销（归档重复设备、refresh 轮换、封禁）不代表
# 「这个人没在这台设备上活跃过」，一过滤就会把历史用户全漏成匿名设备。
_DEVICE_USER = """(
        SELECT s.device_id AS device_id,
               (SELECT s2.user_id FROM sessions s2
                 WHERE s2.device_id = s.device_id
                 ORDER BY s2.last_seen DESC, s2.id DESC LIMIT 1) AS user_id
          FROM sessions s GROUP BY s.device_id
    )"""

# 一行 device_days 折算成一个「活跃用户」：能对上用户按用户去重，对不上退回设备。
# 'u7' 和 'd12' 是两套互不冲突的键，COUNT(DISTINCT ...) 不会把人和设备串味。
_ACTIVE_KEY = """COUNT(DISTINCT CASE WHEN du.user_id IS NOT NULL
                                 THEN 'u' || du.user_id
                                 ELSE 'd' || dd.device_id END)"""
_ACTIVE_FROM = """FROM device_days dd
             JOIN devices d ON d.id = dd.device_id AND d.status != 'removed'
             LEFT JOIN """ + _DEVICE_USER + """ du ON du.device_id = dd.device_id"""


def overview(conn: sqlite3.Connection, content_dir) -> dict[str, Any]:
    today = security.today()
    d7 = (security.now() - timedelta(days=6)).strftime("%Y-%m-%d")
    d30 = (security.now() - timedelta(days=29)).strftime("%Y-%m-%d")

    def one(sql: str, *args) -> int:
        row = conn.execute(sql, args).fetchone()
        return int(row[0] or 0) if row else 0

    def active_since(day: str, exact: bool = False) -> int:
        return one(
            "SELECT " + _ACTIVE_KEY + " " + _ACTIVE_FROM + " WHERE dd.day "
            + ("= ?" if exact else ">= ?"),
            day,
        )

    return {
        "generatedAt": security.iso(),
        "users": {
            "total": one("SELECT COUNT(*) FROM users"),
            "banned": one("SELECT COUNT(*) FROM users WHERE status='banned'"),
            "newToday": one("SELECT COUNT(*) FROM users WHERE created_at >= ?", today),
        },
        "devices": {
            "total": one("SELECT COUNT(*) FROM devices WHERE " + _NOT_REMOVED),
            "newToday": one(
                "SELECT COUNT(*) FROM devices WHERE created_at >= ? AND " + _NOT_REMOVED,
                today,
            ),
            "banned": one("SELECT COUNT(*) FROM devices WHERE status='banned'"),
        },
        "active": {
            # 口径见模块说明：去重用户，无主设备各自算 1 台。
            "dau": active_since(today, exact=True),
            "wau": active_since(d7),
            "mau": active_since(d30),
        },
        "events": {
            "today": one("SELECT COUNT(*) FROM events WHERE ts LIKE ?", f"{today}%"),
            "total": one("SELECT COUNT(*) FROM events"),
        },
        "pending": {
            "feedback": one("SELECT COUNT(*) FROM feedback WHERE status='new'"),
            "resources": one("SELECT COUNT(*) FROM resource_uploads WHERE status='pending'"),
            "reports": one("SELECT COUNT(*) FROM resource_reports WHERE status='pending'"),
            "timetables": one("SELECT COUNT(*) FROM timetable_uploads WHERE status='pending'"),
        },
        "risk": {
            "open": one("SELECT COUNT(*) FROM risk_events WHERE cleared_at IS NULL"),
        },
        "versions": breakdown(conn, "app_version"),
        "platforms": breakdown(conn, "platform"),
    }


def _base_version(version: str) -> str:
    """把精确版本收敛为版本号：1.2.0+88 → 1.2.0（只去掉 + 构建信息）。"""
    text = str(version or "").strip()
    if not text:
        return "未知"
    base = text.split("+", 1)[0].strip()
    return base or text


def breakdown(conn: sqlite3.Connection, column: str, limit: int = 8) -> list[dict[str, Any]]:
    if column not in ("app_version", "platform"):
        raise ValueError("unsupported column")
    rows = conn.execute(
        f"""SELECT COALESCE(NULLIF({column}, ''), '未知') AS name, COUNT(*) AS value
            FROM devices WHERE {_NOT_REMOVED} GROUP BY name"""
    ).fetchall()
    limit = max(0, int(limit))
    if column == "platform":
        ordered = sorted((dict(r) for r in rows), key=lambda r: (-r["value"], str(r["name"])))
        return ordered[:limit]
    # 版本按「版本号」收敛统计：先汇总所有精确版本，再按版本号合并、截断，
    # 避免 SQL 的 LIMIT 先截掉同一版本号下的其他构建号。
    groups: dict[str, dict[str, Any]] = {}
    for row in rows:
        exact = str(row["name"])
        base = _base_version(exact)
        group = groups.setdefault(base, {"name": base, "value": 0, "details": []})
        count = int(row["value"])
        group["value"] += count
        group["details"].append({"name": exact, "value": count})
    ordered = sorted(groups.values(), key=lambda g: (-g["value"], g["name"]))
    for group in ordered:
        group["details"].sort(key=lambda d: (-d["value"], d["name"]))
    return ordered[:limit]


def app_ratings(conn: sqlite3.Connection) -> dict[str, Any]:
    """五星评价按版本聚合（同一用户同一版本只算一次）。

    用户口径是「按版本评分」，平台只作为该版本的附加信息展示；
    不按版本+平台拆行，避免同一版本在控制台出现多条重复统计。
    `app_ratings` 里存内部 `user_id` 仅用于去重；不返回、不展示学号/姓名。
    """
    overall = conn.execute(
        """SELECT COUNT(DISTINCT user_id) AS users,
                  COUNT(*) AS ratings,
                  AVG(rating) AS avg
           FROM app_ratings"""
    ).fetchone()
    rows = conn.execute(
        """SELECT COALESCE(NULLIF(app_version, ''), '未知') AS version,
                  GROUP_CONCAT(DISTINCT COALESCE(NULLIF(platform, ''), '未知')) AS platform,
                  COUNT(DISTINCT user_id) AS users,
                  COUNT(*) AS ratings,
                  AVG(rating) AS avg,
                  SUM(CASE WHEN rating = 1 THEN 1 ELSE 0 END) AS r1,
                  SUM(CASE WHEN rating = 2 THEN 1 ELSE 0 END) AS r2,
                  SUM(CASE WHEN rating = 3 THEN 1 ELSE 0 END) AS r3,
                  SUM(CASE WHEN rating = 4 THEN 1 ELSE 0 END) AS r4,
                  SUM(CASE WHEN rating = 5 THEN 1 ELSE 0 END) AS r5
           FROM app_ratings
           GROUP BY version
           ORDER BY version DESC"""
    ).fetchall()

    def item(r: sqlite3.Row) -> dict[str, Any]:
        return {
            "version": r["version"],
            "platform": r["platform"] or "",
            "users": int(r["users"] or 0),
            "ratings": int(r["ratings"] or 0),
            "average": round(float(r["avg"] or 0), 2),
            "distribution": {
                "1": int(r["r1"] or 0),
                "2": int(r["r2"] or 0),
                "3": int(r["r3"] or 0),
                "4": int(r["r4"] or 0),
                "5": int(r["r5"] or 0),
            },
        }

    return {
        "overall": {
            "users": int(overall["users"] or 0),
            "ratings": int(overall["ratings"] or 0),
            "average": round(float(overall["avg"] or 0), 2),
        },
        "versions": [item(r) for r in rows],
    }


def series(conn: sqlite3.Connection, days: int = 30) -> list[dict[str, Any]]:
    days = max(1, min(days, 90))
    start = (security.now() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    new_devices = {
        r["day"]: r["value"] for r in conn.execute(
            """SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS value
               FROM devices WHERE created_at >= ? AND status != 'removed' GROUP BY day""",
            (start,),
        )
    }
    active = {
        r["day"]: r["value"] for r in conn.execute(
            "SELECT dd.day AS day, " + _ACTIVE_KEY + " AS value " + _ACTIVE_FROM
            + " WHERE dd.day >= ? GROUP BY dd.day",
            (start,),
        )
    }
    events = {
        r["day"]: r["value"] for r in conn.execute(
            """SELECT substr(ts, 1, 10) AS day, COUNT(*) AS value
               FROM events WHERE ts >= ? GROUP BY day""",
            (start,),
        )
    }
    out = []
    for i in range(days):
        day = (security.now() - timedelta(days=days - 1 - i)).strftime("%Y-%m-%d")
        out.append({
            "day": day,
            "newDevices": new_devices.get(day, 0),
            "activeDevices": active.get(day, 0),
            "events": events.get(day, 0),
        })
    return out


def hourly_page(conn: sqlite3.Connection, day: str | None = None) -> dict[str, Any]:
    """按服务器北京时间翻页，起止日期和当前小时共用同一时刻。"""
    now = security.now()
    today = now.date()
    start = today - timedelta(days=29)
    earliest = conn.execute("SELECT MIN(hour) FROM device_hours").fetchone()[0]
    if earliest:
        start = max(start, min(today, date.fromisoformat(earliest[:10])))
    selected = date.fromisoformat(day) if day is not None else today
    if (day is not None and day != selected.isoformat()) or not start <= selected <= today:
        raise ValueError("invalid day")
    return {
        "day": selected.isoformat(), "today": today.isoformat(),
        "firstDay": start.isoformat(), "hours": 24,
        "firstRecord": earliest, "items": hourly(conn, selected, now),
    }


def hourly(conn: sqlite3.Connection, selected: date | None = None,
           now: datetime | None = None) -> list[dict[str, Any]]:
    """当天 0–23 点的活跃用户曲线：每小时去重，并给出从 0 点起的累计值。

    口径与 DAU 相同：能对上用户按用户，否则按设备。
    ``active`` 是这一小时的人数；``cumulative`` 是当天 0 点到该小时的去重总人数
    （同一用户跨小时只算一次），因此累计值单调不减，23 点即当天日活。
    过了零点自然从 0 重新累计。``current`` 标出此刻所在的小时。
    """
    now = now or security.now()
    selected = selected or now.date()
    day = selected.isoformat()
    current_day = selected == now.date()
    rows = conn.execute(
        """SELECT dh.hour AS hour,
                  CASE WHEN du.user_id IS NOT NULL
                       THEN 'u' || du.user_id
                       ELSE 'd' || dh.device_id END AS who
             FROM device_hours dh
             JOIN devices d ON d.id = dh.device_id AND d.status != 'removed'
             LEFT JOIN """ + _DEVICE_USER + """ du ON du.device_id = dh.device_id
            WHERE dh.hour >= ? AND dh.hour <= ?
            GROUP BY dh.hour, who""",
        (f"{day}T00", f"{day}T23"),
    ).fetchall()
    per_hour: dict[str, set[str]] = {}
    for row in rows:
        per_hour.setdefault(row["hour"], set()).add(row["who"])
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for h in range(24):
        key = f"{day}T{h:02d}"
        here = per_hour.get(key, set())
        seen |= here
        out.append({
            "hour": key,
            "label": f"{h:02d}:00",
            "active": len(here),
            "cumulative": len(seen),
            "current": current_day and h == now.hour,
            "future": current_day and h > now.hour,
        })
    return out


def devices(conn: sqlite3.Connection, query: str = "", limit: int = 50,
            include_removed: bool = False) -> list[dict[str, Any]]:
    # 2026-11-01 设备去重：status 多了一个 'removed'（归档的重复设备）。
    # 默认不列出来，免得用户重装几次就把列表刷满；需要核对时带 include_removed。
    sql = """SELECT d.id, d.installation_id, d.platform, d.app_version, d.device_serial,
                    d.status, d.created_at, d.last_seen, d.merged_into,
                    (SELECT COUNT(*) FROM sessions s WHERE s.device_id = d.id
                       AND s.revoked_at IS NULL) AS sessions
             FROM devices d
             WHERE 1 = 1"""
    args: list = []
    if not include_removed:
        sql += " AND d.status != 'removed'"
    if query:
        sql += " AND (d.device_serial LIKE ? OR d.installation_id LIKE ?)"
        args += [f"%{query}%", f"%{query}%"]
    # last_seen 只精确到秒，同一秒内注册的多台会打平 —— 再用 id 兜底，
    # 保证「保留最近活跃那台」这个判断始终确定（打平时保留更晚创建的那条）。
    sql += " ORDER BY d.last_seen DESC, d.id DESC LIMIT ?"
    return [dict(r) for r in conn.execute(sql, (*args, limit))]


def users(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT u.id, u.student_alias, u.display_name, u.status,
                  u.created_at, u.last_login_at,
                  (SELECT COUNT(DISTINCT device_id) FROM sessions s
                     WHERE s.user_id = u.id AND s.revoked_at IS NULL) AS devices
           FROM users u ORDER BY u.last_login_at DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def risk_events(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT r.*, d.device_serial, u.student_alias
           FROM risk_events r
           LEFT JOIN devices d ON d.id = r.device_id
           LEFT JOIN users u ON u.id = r.user_id
           ORDER BY r.id DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def feedback(conn: sqlite3.Connection, status: str = "", limit: int = 100) -> list[dict[str, Any]]:
    sql = """SELECT f.*, d.device_serial
             FROM feedback f
             LEFT JOIN devices d ON d.id = f.device_id"""
    args: tuple = ()
    if status:
        sql += " WHERE f.status = ?"
        args = (status,)
    sql += " ORDER BY f.id DESC LIMIT ?"
    return [dict(r) for r in conn.execute(sql, (*args, limit))]


def audit(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return [dict(r) for r in rows]
