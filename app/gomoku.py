"""五子棋联机房间：开房、房间码、大厅、密码与落子同步。

为什么是轮询而不是 WebSocket：控制端当前没有 ws 基础设施，客户端也只有
http/dio。1~1.5 秒轮询 + `version` 字段足够应付两人对弈，且断线重连天然简单
（客户端只要重拉一次 state）。等以后真的需要棋钟/观战再上 ws。

几条硬规矩：
1. 房间码是公开的短码，**密码只存 HMAC**（复用 token_secret），不落明文。
2. 棋盘状态以服务端为准：客户端只发坐标，合法性、轮次、胜负都由这里判。
3. 所有接口都要求设备令牌；同一设备在同一个房间只有一条玩家记录。
4. 普通房间按闲置时长清理；官方房间码固定，断开超过 120 秒后释放座位。

坐标约定：`x` 是列、`y` 是行，都从 0 开始；`seat` 1 = 黑（先手），2 = 白。
"""

from __future__ import annotations

import hmac
import secrets
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Header, Request

from . import security
from .api import config, db, fail, require_device

router = APIRouter()

BOARD_SIZE = 15
WIN_LEN = 5
WAITING_TTL_HOURS = 2
ROOM_TTL_HOURS = 3
ONLINE_SECONDS = 45
OFFICIAL_RECONNECT_SECONDS = 120
OFFICIAL_CODE = "XIYUAN"
OFFICIAL_NAME = "官方公开房间"

# 去掉 0/O、1/I 这类容易念错的字符：房间码是给人读的。
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

_DIRECTIONS = ((1, 0), (0, 1), (1, 1), (1, -1))


# ---------------------------------------------------------------- 小工具

async def _json(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        fail(400, "invalid_json", "请求体不是合法 JSON")
    if not isinstance(body, dict):
        fail(400, "invalid_json", "请求体不是合法 JSON")
    return body


def _text(value: Any, limit: int, fallback: str = "") -> str:
    text = "" if value is None else str(value)
    text = "".join(ch for ch in text if ch.isprintable()).strip()
    return text[:limit] or fallback


def _nickname(value: Any) -> str:
    return _text(value, 12, "玩家")


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _iso(dt) -> str:
    return security.iso(dt)


def _cleanup(conn) -> None:
    """顺手清过期房间。调用点都是已经拿到连接、准备读写的接口。"""
    waiting_cut = _iso(security.now() - timedelta(hours=WAITING_TTL_HOURS))
    room_cut = _iso(security.now() - timedelta(hours=ROOM_TTL_HOURS))
    conn.execute(
        """DELETE FROM gomoku_rooms
            WHERE code != ?
              AND ((status = 'waiting' AND updated_at < ?) OR updated_at < ?)
              AND NOT EXISTS (
                SELECT 1 FROM gomoku_players p
                 WHERE p.room_id = gomoku_rooms.id AND p.last_seen >= ?
              )""",
        (OFFICIAL_CODE, waiting_cut, room_cut, waiting_cut),
    )
    conn.execute(
        "DELETE FROM gomoku_players WHERE room_id NOT IN (SELECT id FROM gomoku_rooms)"
    )
    conn.execute(
        "DELETE FROM gomoku_moves WHERE room_id NOT IN (SELECT id FROM gomoku_rooms)"
    )


def _room(conn, code: str):
    code = code.strip().upper()
    if code == OFFICIAL_CODE:
        row = _official_room(conn)
    else:
        row = conn.execute("SELECT * FROM gomoku_rooms WHERE code = ?", (code,)).fetchone()
    if row is None:
        fail(404, "room_not_found", "房间不存在或已解散")
    return row


def _players(conn, room_id: int):
    return conn.execute(
        "SELECT * FROM gomoku_players WHERE room_id = ? ORDER BY seat, id",
        (room_id,),
    ).fetchall()


def _moves(conn, room_id: int):
    return conn.execute(
        "SELECT x, y, seat FROM gomoku_moves WHERE room_id = ? ORDER BY seq",
        (room_id,),
    ).fetchall()


def _player(conn, room_id: int, device_id: int):
    return conn.execute(
        "SELECT * FROM gomoku_players WHERE room_id = ? AND device_id = ?",
        (room_id, device_id),
    ).fetchone()


def _has_five(cells: dict[tuple[int, int], int], x: int, y: int, seat: int) -> bool:
    for dx, dy in _DIRECTIONS:
        count = 1
        for sign in (1, -1):
            nx, ny = x + dx * sign, y + dy * sign
            while cells.get((nx, ny)) == seat:
                count += 1
                nx += dx * sign
                ny += dy * sign
        if count >= WIN_LEN:
            return True
    return False


def _snapshot(conn, room, device_id: int) -> dict[str, Any]:
    now = _iso(security.now())
    players = _players(conn, room["id"])
    moves = _moves(conn, room["id"])
    me = next((p for p in players if p["device_id"] == device_id), None)
    online_cut = _iso(security.now() - timedelta(seconds=ONLINE_SECONDS))
    return {
        "room": {
            "code": room["code"],
            "name": room["name"],
            "status": room["status"],
            "boardSize": room["board_size"],
            "turn": room["turn"],
            "winner": room["winner"],
            "version": room["version"],
            "hasPassword": bool(room["password_hash"]),
            "official": room["code"] == OFFICIAL_CODE,
            "createdAt": room["created_at"],
            "updatedAt": room["updated_at"],
            "players": [
                {
                    "nickname": p["nickname"],
                    "seat": p["seat"],
                    "ready": bool(p["ready"]),
                    "host": p["device_id"] == room["host_device"],
                    "online": p["last_seen"] >= online_cut,
                }
                for p in players
            ],
            "moves": [{"x": m["x"], "y": m["y"], "seat": m["seat"]} for m in moves],
            "me": None
            if me is None
            else {
                "seat": me["seat"],
                "ready": bool(me["ready"]),
                "host": me["device_id"] == room["host_device"],
            },
        },
        "serverTime": now,
    }


@contextmanager
def _room_transaction(request: Request):
    # 读取座位、轮次与落子后还要写入。先拿写锁，让校验与写入用同一份状态。
    with db(request) as conn:
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def _bump(conn, room_id: int, **fields: Any) -> None:
    updates = [f"{key} = ?" for key in fields]
    updates.extend(("version = version + 1", "updated_at = ?"))
    conn.execute(
        f"UPDATE gomoku_rooms SET {', '.join(updates)} WHERE id = ?",
        (*fields.values(), _iso(security.now()), room_id),
    )


def _new_code(conn) -> str:
    for _ in range(12):
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
        if code != OFFICIAL_CODE and conn.execute(
            "SELECT 1 FROM gomoku_rooms WHERE code = ?", (code,)
        ).fetchone() is None:
            return code
    fail(503, "room_code_exhausted", "房间号生成失败，请稍后重试")


def _create_room(conn, code: str, device_id: int, nickname: str,
                 name: str, password_hash: str = ""):
    now = _iso(security.now())
    cur = conn.execute(
        """INSERT INTO gomoku_rooms
               (code, host_device, name, password_hash, board_size, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (code, device_id, name, password_hash, BOARD_SIZE, now, now),
    )
    conn.execute(
        """INSERT INTO gomoku_players
               (room_id, device_id, nickname, seat, ready, joined_at, last_seen)
           VALUES (?, ?, ?, 1, 1, ?, ?)""",
        (cur.lastrowid, device_id, nickname, now, now),
    )
    return _room(conn, code)


def _remove_player(conn, room, player) -> bool:
    room_id = room["id"]
    conn.execute("DELETE FROM gomoku_players WHERE id = ?", (player["id"],))
    remaining = _players(conn, room_id)
    if not remaining:
        conn.execute("DELETE FROM gomoku_moves WHERE room_id = ?", (room_id,))
        conn.execute("DELETE FROM gomoku_rooms WHERE id = ?", (room_id,))
        return True
    fields: dict[str, Any] = {}
    if room["host_device"] == player["device_id"]:
        fields["host_device"] = remaining[0]["device_id"]
    if room["status"] == "playing":
        fields.update(status="finished", winner=remaining[0]["seat"])
    _bump(conn, room_id, **fields)
    return False


def _official_room(conn):
    room = conn.execute(
        "SELECT * FROM gomoku_rooms WHERE code = ?", (OFFICIAL_CODE,)
    ).fetchone()
    if room is None:
        return None
    deadline = _iso(security.now() - timedelta(seconds=OFFICIAL_RECONNECT_SECONDS))
    for player in _players(conn, room["id"]):
        if player["last_seen"] < deadline:
            if _remove_player(conn, room, player):
                return None
            room = conn.execute(
                "SELECT * FROM gomoku_rooms WHERE id = ?", (room["id"],)
            ).fetchone()
    return room


def _check_opponent(conn, room, device_id: int):
    players = _players(conn, room["id"])
    if len(players) != 2:
        fail(409, "need_players", "至少需要两名玩家")
    online_cut = _iso(security.now() - timedelta(seconds=ONLINE_SECONDS))
    if any(p["device_id"] != device_id and p["last_seen"] < online_cut for p in players):
        fail(409, "opponent_offline", "对手暂时离线")
    return players


# ---------------------------------------------------------------- 接口

@router.get("/api/v1/gomoku/status")
def gomoku_status(
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """多人模式的「服务器检测」。设备令牌有效即视为在线。"""
    require_device(request, authorization)
    with _room_transaction(request) as conn:
        _cleanup(conn)
        _official_room(conn)
        lobby = conn.execute(
            "SELECT COUNT(*) AS n FROM gomoku_rooms WHERE status = 'waiting'"
        ).fetchone()["n"]
        playing = conn.execute(
            "SELECT COUNT(*) AS n FROM gomoku_rooms WHERE status = 'playing'"
        ).fetchone()["n"]
    return {
        "ok": True,
        "online": True,
        "boardSize": BOARD_SIZE,
        "lobbyRooms": lobby,
        "playingRooms": playing,
        "serverTime": _iso(security.now()),
    }


@router.get("/api/v1/gomoku/rooms")
def gomoku_rooms(
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """大厅：等待中的房间，最新的在前。"""
    device = require_device(request, authorization)
    with _room_transaction(request) as conn:
        _cleanup(conn)
        official = _official_room(conn)
        official_players = _players(conn, official["id"]) if official else []
        playing = conn.execute(
            "SELECT COUNT(*) AS n FROM gomoku_rooms WHERE status = 'playing'"
        ).fetchone()["n"]
        rows = conn.execute(
            """SELECT r.*,
                      (SELECT COUNT(*) FROM gomoku_players p WHERE p.room_id = r.id) AS players,
                      (SELECT nickname FROM gomoku_players p
                        WHERE p.room_id = r.id AND p.device_id = r.host_device) AS host_name
                 FROM gomoku_rooms r
                WHERE r.status = 'waiting' AND r.code != ?
                ORDER BY r.created_at DESC LIMIT 50""",
            (OFFICIAL_CODE,),
        ).fetchall()
    return {
        "playingRooms": playing,
        "officialRoom": {
            "code": OFFICIAL_CODE,
            "name": OFFICIAL_NAME,
            "host": next((p["nickname"] for p in official_players
                          if official and p["device_id"] == official["host_device"]), ""),
            "players": len(official_players),
            "joined": any(p["device_id"] == device["id"] for p in official_players),
            "capacity": 2,
            "hasPassword": False,
            "status": official["status"] if official else "waiting",
        },
        "rooms": [
            {
                "code": row["code"],
                "name": row["name"],
                "host": row["host_name"] or "玩家",
                "players": row["players"],
                "capacity": 2,
                "hasPassword": bool(row["password_hash"]),
                "createdAt": row["created_at"],
            }
            for row in rows
        ],
        "serverTime": _iso(security.now()),
    }


@router.post("/api/v1/gomoku/rooms")
async def create_gomoku_room(
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    device = require_device(request, authorization)
    body = await _json(request)
    nickname = _nickname(body.get("nickname"))
    name = _text(body.get("name"), 20, f"{nickname}的房间")
    password = _text(body.get("password"), 64)
    cfg = config(request)
    password_hash = security.token_hash(password, cfg.token_secret) if password else ""
    with _room_transaction(request) as conn:
        _cleanup(conn)
        room = _create_room(conn, _new_code(conn), device["id"], nickname, name, password_hash)
        return _snapshot(conn, room, device["id"])


@router.post("/api/v1/gomoku/rooms/{code}/join")
async def join_gomoku_room(
    code: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    device = require_device(request, authorization)
    body = await _json(request)
    nickname = _nickname(body.get("nickname"))
    cfg = config(request)
    with _room_transaction(request) as conn:
        _cleanup(conn)
        official = code.strip().upper() == OFFICIAL_CODE
        if official:
            room = _official_room(conn)
            if room is None:
                room = _create_room(conn, OFFICIAL_CODE, device["id"], nickname, OFFICIAL_NAME)
                return _snapshot(conn, room, device["id"])
        else:
            room = _room(conn, code)
        existing = _player(conn, room["id"], device["id"])
        if existing is not None:
            conn.execute(
                "UPDATE gomoku_players SET last_seen = ? WHERE id = ?",
                (_iso(security.now()), existing["id"]),
            )
            return _snapshot(conn, room, device["id"])
        if room["password_hash"]:
            given = _text(body.get("password"), 64)
            if not given:
                fail(403, "password_required", "该房间需要密码")
            if not hmac.compare_digest(
                room["password_hash"],
                security.token_hash(given, cfg.token_secret),
            ):
                fail(403, "wrong_password", "房间密码不正确")
        players = _players(conn, room["id"])
        if official and len(players) == 2:
            fail(409, "room_full", "房间已满")
        if official and room["status"] == "finished":
            # 上局结果保留到补位，换了对手后双方重新确认准备。
            conn.execute("DELETE FROM gomoku_moves WHERE room_id = ?", (room["id"],))
            conn.execute("UPDATE gomoku_players SET ready = 0 WHERE room_id = ?", (room["id"],))
            _bump(conn, room["id"], status="waiting", turn=1, winner=0)
        elif room["status"] != "waiting":
            fail(409, "room_started", "房间已开始对局")
        taken = {p["seat"] for p in players}
        seat = next((s for s in (1, 2) if s not in taken), 0)
        if seat == 0:
            fail(409, "room_full", "房间已满")
        now = _iso(security.now())
        conn.execute(
            """INSERT INTO gomoku_players
                   (room_id, device_id, nickname, seat, ready, joined_at, last_seen)
               VALUES (?, ?, ?, ?, 0, ?, ?)""",
            (room["id"], device["id"], nickname, seat, now, now),
        )
        _bump(conn, room["id"])
        return _snapshot(conn, _room(conn, code), device["id"])


@router.get("/api/v1/gomoku/rooms/{code}")
def gomoku_room_state(
    code: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    device = require_device(request, authorization)
    with _room_transaction(request) as conn:
        room = _room(conn, code)
        player = _player(conn, room["id"], device["id"])
        if player is None:
            fail(403, "not_in_room", "你不在这个房间里")
        conn.execute(
            "UPDATE gomoku_players SET last_seen = ? WHERE id = ?",
            (_iso(security.now()), player["id"]),
        )
        return _snapshot(conn, room, device["id"])


@router.post("/api/v1/gomoku/rooms/{code}/ready")
async def ready_gomoku_room(
    code: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    device = require_device(request, authorization)
    body = await _json(request)
    ready = body.get("ready", True)
    if not isinstance(ready, bool):
        fail(400, "invalid_ready", "准备状态无效")
    with _room_transaction(request) as conn:
        room = _room(conn, code)
        player = _player(conn, room["id"], device["id"])
        if player is None:
            fail(403, "not_in_room", "你不在这个房间里")
        if room["status"] != "waiting":
            fail(409, "room_started", "房间已开始对局")
        conn.execute(
            "UPDATE gomoku_players SET ready = ?, last_seen = ? WHERE id = ?",
            (1 if ready else 0, _iso(security.now()), player["id"]),
        )
        _bump(conn, room["id"])
        return _snapshot(conn, _room(conn, code), device["id"])


@router.post("/api/v1/gomoku/rooms/{code}/start")
def start_gomoku_room(
    code: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    device = require_device(request, authorization)
    with _room_transaction(request) as conn:
        room = _room(conn, code)
        if room["host_device"] != device["id"]:
            fail(403, "not_host", "只有房主可以开始对局")
        if room["status"] != "waiting":
            fail(409, "room_started", "房间已开始对局")
        players = _check_opponent(conn, room, device["id"])
        if any(not p["ready"] for p in players):
            fail(409, "not_ready", "还有玩家没有准备")
        conn.execute("DELETE FROM gomoku_moves WHERE room_id = ?", (room["id"],))
        _bump(conn, room["id"], status="playing", turn=1, winner=0)
        room = _room(conn, code)
        return _snapshot(conn, room, device["id"])


@router.post("/api/v1/gomoku/rooms/{code}/move")
async def gomoku_move(
    code: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    device = require_device(request, authorization)
    body = await _json(request)
    x = _int(body.get("x"))
    y = _int(body.get("y"))
    if x is None or y is None:
        fail(400, "invalid_move", "落子坐标必须是整数")
    with _room_transaction(request) as conn:
        room = _room(conn, code)
        player = _player(conn, room["id"], device["id"])
        if player is None:
            fail(403, "not_in_room", "你不在这个房间里")
        if room["status"] != "playing":
            fail(409, "not_playing", "对局尚未开始或已结束")
        if player["seat"] != room["turn"]:
            fail(409, "not_your_turn", "还没轮到你落子")
        size = room["board_size"]
        if not (0 <= x < size and 0 <= y < size):
            fail(400, "invalid_move", "落子超出棋盘")
        moves = _moves(conn, room["id"])
        cells = {(m["x"], m["y"]): m["seat"] for m in moves}
        if (x, y) in cells:
            fail(409, "cell_taken", "这个位置已经有棋子了")
        seq = len(moves) + 1
        seat = player["seat"]
        conn.execute(
            """INSERT INTO gomoku_moves (room_id, seq, x, y, seat, played_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (room["id"], seq, x, y, seat, _iso(security.now())),
        )
        cells[(x, y)] = seat
        if _has_five(cells, x, y, seat):
            _bump(conn, room["id"], status="finished", winner=seat, turn=seat)
        elif len(cells) >= size * size:
            _bump(conn, room["id"], status="finished", winner=3, turn=seat)
        else:
            _bump(conn, room["id"], turn=2 if seat == 1 else 1)
        room = _room(conn, code)
        return _snapshot(conn, room, device["id"])


@router.post("/api/v1/gomoku/rooms/{code}/restart")
def restart_gomoku_room(
    code: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    device = require_device(request, authorization)
    with _room_transaction(request) as conn:
        room = _room(conn, code)
        if room["host_device"] != device["id"]:
            fail(403, "not_host", "只有房主可以重开")
        if room["status"] != "finished":
            fail(409, "not_finished", "对局还没结束")
        _check_opponent(conn, room, device["id"])
        conn.execute("DELETE FROM gomoku_moves WHERE room_id = ?", (room["id"],))
        _bump(conn, room["id"], status="playing", turn=1, winner=0)
        room = _room(conn, code)
        return _snapshot(conn, room, device["id"])


@router.post("/api/v1/gomoku/rooms/{code}/leave")
def leave_gomoku_room(
    code: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    device = require_device(request, authorization)
    with _room_transaction(request) as conn:
        room = _room(conn, code)
        player = _player(conn, room["id"], device["id"])
        if player is None:
            return {"left": True, "closed": False, "room": None}
        closed = _remove_player(conn, room, player)
    return {"left": True, "closed": closed, "room": None}
