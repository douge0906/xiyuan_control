"""Private internet rooms. Device IDs identify seats and never leave the server."""

import json
import re
import secrets
import time
from contextlib import contextmanager

from fastapi import APIRouter, Header, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .api import db, require_device
from .doudizhu_game import EXPIRES, GameError, Player, Room


router = APIRouter(prefix="/api/v1/doudizhu")
ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
CODE = re.compile(f"[{ALPHABET}]{{8}}")
OFFICIAL = "OFFICIAL"


def init(database):
    with database as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS doudizhu_rooms (
            code TEXT PRIMARY KEY,
            host INTEGER NOT NULL UNIQUE REFERENCES devices(id) ON DELETE CASCADE,
            expires INTEGER NOT NULL,
            state TEXT NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_doudizhu_expires ON doudizhu_rooms(expires)")
        conn.execute("""CREATE TABLE IF NOT EXISTS doudizhu_official_room (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            state TEXT NOT NULL
        )""")
        conn.execute(
            "INSERT OR IGNORE INTO doudizhu_official_room VALUES (1, ?)",
            (encode(Room([None, None, None])),),
        )


def fail(status: int, code: str) -> HTTPException:
    return HTTPException(status, detail={"code": code})


async def read_body(request: Request) -> dict:
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > 2048:
            raise fail(413, "bad_request")
        buf.extend(chunk)
    try:
        data = json.loads(buf)
    except (UnicodeError, ValueError, RecursionError):
        raise fail(400, "bad_request") from None
    if not isinstance(data, dict):
        raise fail(400, "bad_request")
    return data


def nickname(body: dict) -> str:
    name = body.get("name")
    if isinstance(name, str):
        name = name.strip()
        if 1 <= len(name) <= 12 and all(
            ord(c) >= 32 and ord(c) != 127 and not 0xD800 <= ord(c) <= 0xDFFF for c in name
        ):
            return name
    raise fail(400, "nickname")


@contextmanager
def transaction(request):
    with db(request) as conn:
        conn.execute("BEGIN IMMEDIATE")
        yield conn, int(time.time())


def encode(room: Room) -> str:
    return json.dumps(room.dump(), separators=(",", ":"))


def create(request: Request, device: int, name: str) -> dict:
    with transaction(request) as (conn, now):
        conn.execute("DELETE FROM doudizhu_rooms WHERE expires <= ?", (now,))
        existing = conn.execute(
            "SELECT * FROM doudizhu_rooms WHERE host = ?", (device,)
        ).fetchone()
        if existing:
            code = existing["code"]
            room = Room.load(json.loads(existing["state"]))
            room.maintain(now)
            room.players[0].seen = now
            save(conn, code, room)
        else:
            room = Room([Player(device, name, now, ready=True), None, None])
            for _ in range(4):
                code = "".join(secrets.choice(ALPHABET) for _ in range(8))
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO doudizhu_rooms VALUES (?, ?, ?, ?)",
                    (code, device, now + EXPIRES, encode(room)),
                )
                if cursor.rowcount:
                    break
            else:
                raise fail(503, "server_error")
        return {"code": code, "room": room.snapshot(0, now)}


def save(conn, code: str, room: Room):
    if code == OFFICIAL:
        conn.execute("UPDATE doudizhu_official_room SET state = ? WHERE id = 1", (encode(room),))
        return
    conn.execute(
        "UPDATE doudizhu_rooms SET expires = ?, state = ? WHERE code = ?",
        (room.players[0].seen + EXPIRES, encode(room), code),
    )


def official_room(conn, now: int) -> Room:
    row = conn.execute("SELECT state FROM doudizhu_official_room WHERE id = 1").fetchone()
    room = Room.load(json.loads(row["state"]))
    room.maintain(now)
    host = room.players[0]
    if host and now - host.seen >= EXPIRES:
        room.promote_next_host()
    return room


def listing(code: str, room: Room, device: int, now: int) -> dict:
    count = sum(p is not None and now - p.seen < EXPIRES for p in room.players)
    host = room.players[0]
    return {
        "code": code,
        "official": code == OFFICIAL,
        "hostName": host.name if host else "",
        "phase": room.round.phase,
        "players": count,
        "joined": room.seat(device) is not None,
        "canJoin": room.round.phase == "lobby" and count < 3,
    }


def operate(request: Request, device: int, code: str, action: str, body: dict) -> dict:
    if code != OFFICIAL and not CODE.fullmatch(code):
        raise fail(404, "room_not_found")
    name = nickname(body) if action == "join" else None
    error = None
    result = None
    with transaction(request) as (conn, now):
        if code == OFFICIAL:
            room = official_room(conn, now)
        else:
            row = conn.execute("SELECT * FROM doudizhu_rooms WHERE code = ?", (code,)).fetchone()
            if not row or row["expires"] <= now:
                raise fail(404, "room_not_found")
            room = Room.load(json.loads(row["state"]))
        version = room.version
        room.maintain(now)
        seat = room.seat(device)
        saved = False
        try:
            if action == "join":
                seat = room.join(device, name, now)
                saved = True
            elif seat is None:
                raise fail(403, "seat_expired")
            elif action == "leave":
                if seat == 0 and code == OFFICIAL:
                    room.promote_next_host()
                elif seat == 0:
                    conn.execute("DELETE FROM doudizhu_rooms WHERE code = ?", (code,))
                    return {"left": True}
                else:
                    room.leave(seat)
                result = {"left": True}
            else:
                player = room.players[seat]
                if action != "state" or now - player.seen >= 2:
                    player.seen = now
                    saved = True
                if action != "state":
                    room.act(seat, action, body, now)
            if result is None:
                result = {"code": code, "room": room.snapshot(seat, now)}
        except GameError as exc:
            # Let an expired seat removal commit even when it makes this action stale.
            error = fail(409, str(exc))
        if saved or room.version != version:
            save(conn, code, room)
    if error:
        raise error
    return result


@router.get("/status")
def status(request: Request, authorization: str | None = Header(default=None)):
    require_device(request, authorization)
    return {"enabled": True, "seats": 3}


@router.get("/rooms")
def room_list(request: Request, authorization: str | None = Header(default=None)):
    device = require_device(request, authorization)["id"]
    now = int(time.time())
    with db(request) as conn:
        rooms = [listing(OFFICIAL, official_room(conn, now), device, now)]
        rows = conn.execute(
            """SELECT code, state FROM doudizhu_rooms
               WHERE expires > ? ORDER BY expires DESC, code LIMIT 80""",
            (now,),
        )
        for row in rows:
            room = Room.load(json.loads(row["state"]))
            room.maintain(now)
            entry = listing(row["code"], room, device, now)
            if entry["canJoin"] or entry["joined"]:
                rooms.append(entry)
    return {"rooms": rooms}


@router.post("/rooms")
async def create_room(request: Request, authorization: str | None = Header(default=None)):
    device = await run_in_threadpool(require_device, request, authorization)
    return await run_in_threadpool(create, request, device["id"], nickname(await read_body(request)))


@router.get("/rooms/{code}")
def room_state(code: str, request: Request, authorization: str | None = Header(default=None)):
    device = require_device(request, authorization)
    return operate(request, device["id"], code, "state", {})


@router.post("/rooms/{code}/{action}")
async def room_action(code: str, action: str, request: Request,
                      authorization: str | None = Header(default=None)):
    device = await run_in_threadpool(require_device, request, authorization)
    if action not in ("join", "ready", "start", "bid", "play", "pass", "again", "leave"):
        raise fail(404, "unsupported")
    body = await read_body(request)
    return await run_in_threadpool(operate, request, device["id"], code, action, body)
