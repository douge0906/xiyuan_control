"""五子棋联机房间的自检脚本（无需 pytest）。

覆盖：
1. 胜负判定（横 / 竖 / 两斜 / 长连 / 不足五子 / 被堵的线）；
2. 开房：6 位房间码、房主坐黑、密码只存哈希；
3. 大厅列表与加入：第二人坐白、满员拒绝第三人、重复加入是幂等的；
4. 密码：缺失 / 错误都拒绝，正确才放行；
5. 大厅流程：未准备不能开始，两人都准备后房主才能开始；
6. 落子：轮次、越界、占位、五连后终局、非房主不能重开；
7. 退出：等待中房主退出会把房主转给剩下的人，最后一人退出房间消失。

跑法（仓库根目录下）::

    .venv/Scripts/python.exe tests/test_gomoku.py

也兼容 pytest（函数名以 ``test_`` 开头）。任何一项失败都会打印 ``FAIL``，
并以非零退出码结束。
"""

from __future__ import annotations

import os
import sys
import tempfile
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db, gomoku, security  # noqa: E402
from app.config import Config  # noqa: E402

def _token(device: int) -> str:
    return f"local-gomoku-test-device-{device}"


def _app() -> TestClient:
    tmp = Path(tempfile.mkdtemp(prefix="gomoku-test-"))
    cfg = Config(root=tmp)
    db.init(cfg.db_path)
    app = FastAPI()
    app.state.config = cfg
    app.state.db = db.DB(cfg.db_path)
    app.include_router(gomoku.router)
    now = security.iso()
    with app.state.db as conn:
        for device in (1, 2, 3):
            conn.execute(
                """INSERT INTO devices
                       (id, installation_id, public_key, device_serial, created_at, last_seen)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (device, f"sim-install-{device}", "local-test", f"sim-{device}", now, now),
            )
            conn.execute(
                "INSERT INTO device_tokens (device_id, token_hash, created_at) VALUES (?, ?, ?)",
                (device, security.token_hash(_token(device), cfg.token_secret), now),
            )
    return TestClient(app)


def _as(client: TestClient, device: int) -> TestClient:
    return TestClient(client.app, headers={"Authorization": f"Device {_token(device)}"})


def _create(client: TestClient, **extra) -> dict:
    body = {"nickname": "甲", **extra}
    r = _as(client, 1).post("/api/v1/gomoku/rooms", json=body)
    assert r.status_code == 200, r.text
    return r.json()["room"]


def _join(client: TestClient, code: str, device: int = 2, **extra) -> dict:
    body = {"nickname": f"玩家{device}", **extra}
    r = _as(client, device).post(f"/api/v1/gomoku/rooms/{code}/join", json=body)
    return {"status": r.status_code, "room": r.json().get("room") if r.status_code == 200 else None}


def _ready(client: TestClient, code: str, device: int, ready: bool = True) -> int:
    return _as(client, device).post(
        f"/api/v1/gomoku/rooms/{code}/ready", json={"ready": ready}
    ).status_code


def _start(client: TestClient, code: str, device: int = 1) -> int:
    return _as(client, device).post(f"/api/v1/gomoku/rooms/{code}/start").status_code


def _move(client: TestClient, code: str, device: int, x: int, y: int) -> int:
    return _as(client, device).post(
        f"/api/v1/gomoku/rooms/{code}/move", json={"x": x, "y": y}
    ).status_code


# ---------------------------------------------------------------- 1. 胜负

def test_win_detection() -> None:
    def cells(points):
        return {(x, y): 1 for x, y in points}

    assert gomoku._has_five(cells([(3, 3), (4, 3), (5, 3), (6, 3), (7, 3)]), 5, 3, 1)
    assert gomoku._has_five(cells([(3, 3), (3, 4), (3, 5), (3, 6), (3, 7)]), 3, 5, 1)
    assert gomoku._has_five(cells([(1, 1), (2, 2), (3, 3), (4, 4), (5, 5)]), 3, 3, 1)
    assert gomoku._has_five(cells([(1, 5), (2, 4), (3, 3), (4, 2), (5, 1)]), 3, 3, 1)
    # 长连也算赢（无禁手规则）。
    assert gomoku._has_five(cells([(1, 1), (2, 1), (3, 1), (4, 1), (5, 1), (6, 1)]), 3, 1, 1)
    # 被对手堵住、只有四子 → 不算。
    four = {(1, 1): 1, (2, 1): 1, (3, 1): 1, (4, 1): 1, (0, 1): 2, (5, 1): 2}
    assert not gomoku._has_five(four, 2, 1, 1)


# ---------------------------------------------------------------- 2. 开房

def test_create_room() -> None:
    client = _app()
    room = _create(client, name="测试房", password="s3cret")
    assert len(room["code"]) == 6
    assert room["status"] == "waiting"
    assert room["hasPassword"] is True
    assert room["me"]["seat"] == 1 and room["me"]["host"] is True
    assert [p["seat"] for p in room["players"]] == [1]
    # 密码不落明文：库里只有 64 位十六进制哈希。
    with client.app.state.db as conn:
        row = conn.execute(
            "SELECT password_hash FROM gomoku_rooms WHERE code = ?", (room["code"],)
        ).fetchone()
    assert len(row["password_hash"]) == 64
    assert "s3cret" not in row["password_hash"]


# ---------------------------------------------------------------- 3. 大厅 / 加入

def test_lobby_and_join() -> None:
    client = _app()
    room = _create(client)
    code = room["code"]
    lobby = _as(client, 2).get("/api/v1/gomoku/rooms").json()["rooms"]
    assert any(item["code"] == code for item in lobby)
    joined = _join(client, code)
    assert joined["status"] == 200
    assert joined["room"]["me"]["seat"] == 2
    # 重复加入是幂等的，不会占第三個座位。
    again = _join(client, code)
    assert again["status"] == 200 and again["room"]["me"]["seat"] == 2
    full = _join(client, code, device=3)
    assert full["status"] == 409


def test_password_gate() -> None:
    client = _app()
    code = _create(client, password="1234")["code"]
    assert _join(client, code)["status"] == 403
    assert _join(client, code, password="0000")["status"] == 403
    assert _join(client, code, password="1234")["status"] == 200


# ---------------------------------------------------------------- 5. 大厅流程

def test_ready_and_start() -> None:
    client = _app()
    code = _create(client)["code"]
    assert _start(client, code) == 409  # 只有一人
    _join(client, code)
    assert _start(client, code) == 409  # 对方未准备
    assert _ready(client, code, 2) == 200
    assert _start(client, code, device=2) == 403  # 非房主
    assert _start(client, code) == 200
    state = _as(client, 1).get(f"/api/v1/gomoku/rooms/{code}").json()["room"]
    assert state["status"] == "playing" and state["turn"] == 1


# ---------------------------------------------------------------- 6. 落子 / 终局

def test_moves_and_win() -> None:
    client = _app()
    code = _create(client)["code"]
    _join(client, code)
    _ready(client, code, 2)
    _start(client, code)
    assert _move(client, code, 2, 0, 0) == 409  # 没轮到白
    assert _move(client, code, 1, -1, 0) == 400  # 越界
    assert _move(client, code, 1, 0, 0) == 200
    assert _move(client, code, 2, 0, 0) == 409  # 占位
    assert _move(client, code, 1, 1, 1) == 409  # 又没轮到黑
    # 黑 (3,3)..(7,3) 五连；白在旁边陪跑。
    for seat, x, y in [
        (2, 3, 4), (1, 3, 3),
        (2, 4, 4), (1, 4, 3),
        (2, 5, 4), (1, 5, 3),
        (2, 6, 4), (1, 6, 3),
        (2, 6, 5), (1, 7, 3),
    ]:
        assert _move(client, code, seat, x, y) == 200, (seat, x, y)
    state = _as(client, 1).get(f"/api/v1/gomoku/rooms/{code}").json()["room"]
    assert state["status"] == "finished"
    assert state["winner"] == 1
    assert _move(client, code, 1, 9, 9) == 409  # 终局后不能再落子


def test_restart() -> None:
    client = _app()
    code = _create(client)["code"]
    _join(client, code)
    _ready(client, code, 2)
    _start(client, code)
    assert _move(client, code, 1, 7, 7) == 200
    # 直接判终局：手动改库，避免写一局完整棋。
    with client.app.state.db as conn:
        conn.execute(
            "UPDATE gomoku_rooms SET status = 'finished', winner = 1 WHERE code = ?",
            (code,),
        )
    assert _as(client, 2).post(f"/api/v1/gomoku/rooms/{code}/restart").status_code == 403
    assert _as(client, 1).post(f"/api/v1/gomoku/rooms/{code}/restart").status_code == 200
    state = _as(client, 1).get(f"/api/v1/gomoku/rooms/{code}").json()["room"]
    assert state["status"] == "playing" and state["moves"] == [] and state["winner"] == 0


# ---------------------------------------------------------------- 7. 退出

def test_leave() -> None:
    client = _app()
    code = _create(client)["code"]
    _join(client, code)
    assert _as(client, 1).post(f"/api/v1/gomoku/rooms/{code}/leave").status_code == 200
    state = _as(client, 2).get(f"/api/v1/gomoku/rooms/{code}").json()["room"]
    assert state["me"]["host"] is True  # 房主转给剩下的人
    assert _as(client, 2).post(f"/api/v1/gomoku/rooms/{code}/leave").status_code == 200
    assert _as(client, 1).get(f"/api/v1/gomoku/rooms/{code}").status_code == 404


def test_device_identity_and_versions() -> None:
    client = _app()
    assert client.get("/api/v1/gomoku/status").status_code == 401
    assert _as(client, 1).get("/api/v1/gomoku/status").status_code == 200
    created = _create(client, password="dummy-room")
    code = created["code"]
    path = f"/api/v1/gomoku/rooms/{code}"
    guest = _as(client, 2)
    host = _as(client, 1)
    assert guest.get(path).status_code == 403
    assert guest.post(f"{path}/join", json={"password": "wrong"}).status_code == 403
    joined = guest.post(f"{path}/join", json={"password": "dummy-room"}).json()["room"]
    assert joined["version"] > created["version"]
    assert joined["me"]["seat"] == 2
    assert guest.post(f"{path}/ready", json={"ready": "false"}).status_code == 400
    ready = guest.post(f"{path}/ready", json={"ready": True}).json()["room"]
    assert ready["version"] > joined["version"]
    assert host.get(path).json()["room"]["version"] == ready["version"]
    assert guest.post(f"{path}/leave").status_code == 200
    assert guest.get(path).status_code == 403
    assert host.get(path).json()["room"]["version"] > ready["version"]


def test_concurrent_moves_and_no_restart_without_opponent() -> None:
    client = _app()
    code = _create(client)["code"]
    _join(client, code)
    _ready(client, code, 2)
    assert _start(client, code) == 200
    barrier = Barrier(2)

    def first_move(x: int) -> int:
        barrier.wait(timeout=5)
        return _move(client, code, 1, x, 7)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(first_move, (7, 8))) == [200, 409]
    path = f"/api/v1/gomoku/rooms/{code}"
    host = _as(client, 1)
    assert len(host.get(path).json()["room"]["moves"]) == 1
    assert _as(client, 2).post(f"{path}/leave").status_code == 200
    finished = host.get(path).json()["room"]
    assert finished["status"] == "finished" and finished["winner"] == 1
    restart = host.post(f"{path}/restart")
    assert restart.status_code == 409
    assert restart.json()["detail"]["code"] == "need_players"
    assert host.get(path).json()["room"]["moves"] == finished["moves"]


def test_official_room_can_be_reused_after_exit_or_timeout() -> None:
    client = _app()
    host, guest, newcomer = [_as(client, n) for n in (1, 2, 3)]
    root = "/api/v1/gomoku/rooms"
    path = f"{root}/{gomoku.OFFICIAL_CODE}"

    empty = host.get(root).json()
    assert empty["officialRoom"]["players"] == 0
    assert empty["officialRoom"]["code"] == gomoku.OFFICIAL_CODE
    assert empty["rooms"] == []
    first = host.post(path.lower() + "/join", json={"nickname": "甲"}).json()["room"]
    assert first["official"] and not first["hasPassword"]
    assert first["me"]["host"] and first["me"]["seat"] == 1
    second = guest.post(f"{path}/join", json={"nickname": "乙"}).json()["room"]
    assert second["me"]["seat"] == 2
    assert newcomer.post(f"{path}/join", json={}).status_code == 409
    assert host.get(root).json()["officialRoom"]["players"] == 2
    _ready(client, gomoku.OFFICIAL_CODE, 2)
    assert _start(client, gomoku.OFFICIAL_CODE) == 200
    assert _move(client, gomoku.OFFICIAL_CODE, 1, 7, 7) == 200

    assert guest.post(f"{path}/leave").status_code == 200
    assert host.get(path).json()["room"]["winner"] == 1
    swapped = newcomer.post(f"{path}/join", json={}).json()["room"]
    assert swapped["status"] == "waiting" and not swapped["moves"]
    assert swapped["version"] > second["version"]
    assert all(not player["ready"] for player in swapped["players"])

    # 掉线超过宽限期后，仍在线的一方保留，过期座位可以重新加入。
    with client.app.state.db as conn:
        conn.execute(
            """UPDATE gomoku_players SET last_seen = '2000-01-01T00:00:00Z'
               WHERE device_id = 3"""
        )
    still_here = host.get(path).json()["room"]
    assert len(still_here["players"]) == 1
    assert guest.post(f"{path}/join", json={}).status_code == 200
    assert host.post(f"{path}/leave").status_code == 200
    assert guest.post(f"{path}/leave").status_code == 200
    assert host.get(root).json()["officialRoom"]["players"] == 0


def test_official_play_rejoin_finish_restart_and_expire() -> None:
    client = _app()
    host, guest, other = [_as(client, n) for n in (1, 2, 3)]
    root = "/api/v1/gomoku/rooms"
    code = gomoku.OFFICIAL_CODE
    path = f"{root}/{code}"
    assert _join(client, code, 1)["status"] == 200
    assert _join(client, code)["status"] == 200
    assert _ready(client, code, 2) == 200
    assert _start(client, code) == 200
    lobby = other.get(root).json()
    assert not lobby["officialRoom"]["joined"] and lobby["playingRooms"] == 1
    assert host.get(root).json()["officialRoom"]["joined"]
    assert other.get(path).status_code == 403
    for x in range(4):
        assert _move(client, code, 1, x, 6) == 200
        assert _move(client, code, 2, x, 7) == 200
    resumed = _join(client, code)["room"]
    assert len(resumed["moves"]) == 8 and resumed["me"]["seat"] == 2
    assert _move(client, code, 1, 4, 6) == 200
    final = guest.get(path).json()["room"]
    assert final["winner"] == 1 and len(final["moves"]) == 9
    assert guest.post(path + "/restart").status_code == 403
    new = host.post(path + "/restart").json()["room"]
    assert new["turn"] == 1 and not new["moves"] and not new["winner"]
    assert new["version"] > final["version"]
    # 活跃房间不会因为总时长超限而解散。
    with client.app.state.db as conn:
        conn.execute("UPDATE gomoku_rooms SET updated_at = '2000-01-01T00:00:00Z'")
    assert other.get(root).json()["officialRoom"]["players"] == 2
    with client.app.state.db as conn:
        conn.execute("UPDATE gomoku_players SET last_seen = '2000-01-01T00:00:00Z'")
    assert host.get(path).status_code == 404
    assert _move(client, code, 1, 0, 0) == 404
    replacement = _join(client, code, 3)["room"]
    assert replacement["me"]["host"] and replacement["me"]["seat"] == 1
    assert len(replacement["players"]) == 1 and not replacement["moves"]


def test_official_simultaneous_join() -> None:
    client = _app()
    barrier = Barrier(3)

    def join(device: int):
        barrier.wait(timeout=5)
        return _join(client, gomoku.OFFICIAL_CODE, device)

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(join, (1, 2, 3)))
    assert sorted(r["status"] for r in results) == [200, 200, 409]
    seats = [r["room"]["me"]["seat"] for r in results if r["room"]]
    assert sorted(seats) == [1, 2]


# ---------------------------------------------------------------- runner

def main() -> int:
    failed = 0
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    for name, fn in tests:
        try:
            fn()
            print(f"ok   {name}")
        except Exception:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
