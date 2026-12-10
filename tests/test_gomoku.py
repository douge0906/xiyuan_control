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
from pathlib import Path

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db, gomoku  # noqa: E402
from app.config import Config  # noqa: E402

#: 当前请求「是谁」。require_device 在测试里被换成就读这个。
_CURRENT = {"id": 1}


def _app() -> TestClient:
    tmp = Path(tempfile.mkdtemp(prefix="gomoku-test-"))
    cfg = Config(root=tmp)
    db.init(cfg.db_path)
    app = FastAPI()
    app.state.config = cfg
    app.state.db = db.DB(cfg.db_path)
    app.include_router(gomoku.router)
    _CURRENT["id"] = 1
    gomoku.require_device = lambda request, authorization: {"id": _CURRENT["id"]}
    return TestClient(app)


def _as(client: TestClient, device: int) -> TestClient:
    _CURRENT["id"] = device
    return client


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
