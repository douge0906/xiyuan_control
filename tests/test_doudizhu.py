"""Online rooms against the real SQLite and device authentication layer."""

import gc
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db, doudizhu, security
from app.config import Config
from app.doudizhu_game import Player, Room, Round, beats, pattern


BASE = "/api/v1/doudizhu"


class DoudizhuTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(gc.collect)
        self.cfg = Config(root=Path(tmp.name))
        db.init(self.cfg.db_path)
        self.database = db.DB(self.cfg.db_path)
        doudizhu.init(self.database)
        now = security.iso()
        with self.database as conn:
            for device in range(1, 7):
                conn.execute(
                    """INSERT INTO devices
                    (id, installation_id, public_key, device_serial, created_at, last_seen)
                    VALUES (?, ?, 'test', ?, ?, ?)""",
                    (device, f"install-{device}", f"serial-{device}", now, now),
                )
                conn.execute(
                    "INSERT INTO device_tokens (device_id, token_hash, created_at) VALUES (?, ?, ?)",
                    (device, security.token_hash(f"local-test-{device}", self.cfg.token_secret), now),
                )
        clock_patch = patch.object(doudizhu, "time")
        self.clock = clock_patch.start().time
        self.clock.return_value = 1000
        self.addCleanup(clock_patch.stop)
        self.client = self.new_app()

    def new_app(self):
        application = FastAPI()
        application.state.config = self.cfg
        application.state.db = db.DB(self.cfg.db_path)
        application.include_router(doudizhu.router)
        client = TestClient(application)
        self.addCleanup(client.close)
        return client

    def request(self, device, operation=None, *, code=None, **body):
        headers = {"Authorization": f"Device local-test-{device}"} if device else {}
        path = f"{BASE}/rooms"
        if code:
            path += f"/{code}"
        if operation:
            path += f"/{operation}"
        if not operation and code:
            return self.client.get(path, headers=headers)
        return self.client.post(path, headers=headers, json=body)

    def room(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["room"]

    def rejected(self, response, status, code):
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.json()["detail"]["code"], code)

    def start(self):
        created = self.request(1, name="甲").json()
        code, state = created["code"], created["room"]
        for device in (2, 3):
            state = self.room(self.request(device, "join", code=code, name=f"玩家{device}"))
            state = self.room(self.request(device, "ready", code=code, version=state["version"]))
        return code, self.room(self.request(1, "start", code=code, version=state["version"]))

    def test_authenticated_room_full_round_and_restart(self):
        self.assertEqual(self.request(None, name="匿名").status_code, 401)
        code, state = self.start()
        self.assertRegex(code, r"^[2-9A-HJ-NP-Z]{8}$")
        self.assertEqual(self.request(1, name="甲").json()["code"], code)
        self.rejected(self.request(4, code=code), 403, "seat_expired")
        self.rejected(self.request(4, "join", code=code, name="额外玩家"), 409, "already_started")
        hands = [self.room(self.request(i, code=code))["hand"] for i in (1, 2, 3)]
        self.assertEqual([len(h) for h in hands], [17, 17, 17])
        self.assertEqual(len(set(sum(hands, []))), 51)
        self.assertEqual(state["bottom"], [])
        for _ in range(3):
            state = self.room(self.request(
                state["turn"] + 1, "bid", code=code, version=state["version"], bid=0
            ))
        self.assertEqual((state["deal"], state["reason"]), (2, "redeal"))
        landlord = state["turn"] + 1
        previous = state["version"]
        state = self.room(self.request(landlord, "bid", code=code, version=previous, bid=3))
        self.assertEqual((len(state["hand"]), len(state["bottom"])), (20, 3))
        self.rejected(self.request(landlord, "bid", code=code, version=previous, bid=3), 409, "stale")
        other = landlord % 3 + 1
        self.rejected(self.request(other, "play", code=code, version=state["version"], cards=[0]), 409, "turn")
        stolen = next(iter(set(range(54)) - set(state["hand"])))
        self.rejected(self.request(landlord, "play", code=code, version=state["version"], cards=[stolen]), 409, "not_owned")
        self.rejected(self.request(landlord, "play", code=code, version=state["version"], cards=[True]), 409, "pattern")
        while state["phase"] == "playing":
            device = state["turn"] + 1
            # A fresh app instance can resume the same stored room and seats.
            if state["version"] == previous + 1:
                self.client = self.new_app()
            if device == landlord:
                hand = self.room(self.request(landlord, code=code))["hand"]
                state = self.room(self.request(device, "play", code=code, version=state["version"], cards=hand[:1]))
            else:
                state = self.room(self.request(device, "pass", code=code, version=state["version"]))
        self.assertEqual((state["winner"], state["spring"]), (landlord - 1, "spring"))
        self.assertEqual(state["scores"][landlord - 1], 12)
        self.assertEqual(sum(state["scores"]), 0)
        rematch = self.room(self.request(1, "again", code=code, version=state["version"]))
        self.assertEqual(rematch["phase"], "lobby")
        self.assertEqual(rematch["hand"], [])
        self.assertEqual([p["ready"] for p in rematch["players"]], [True, False, False])
        self.assertEqual(self.request(1, "leave", code=code).json(), {"left": True})
        self.rejected(self.request(2, code=code), 404, "room_not_found")

    def test_concurrent_join_reserves_unique_seats(self):
        code = self.request(1, name="甲").json()["code"]
        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(
                lambda i: self.request(i, "join", code=code, name=f"玩家{i}"),
                (2, 3, 4, 5),
            ))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 200, 409, 409])
        self.assertEqual(sorted(r.json()["room"]["you"] for r in responses if r.is_success), [1, 2])

    def lobby(self, device):
        response = self.client.get(
            f"{BASE}/rooms", headers={"Authorization": f"Device local-test-{device}"}
        )
        self.assertEqual(response.status_code, 200)
        return response.json()["rooms"]

    def test_public_lobby_and_permanent_official_table(self):
        code = self.request(1, name="玩家1").json()["code"]
        public = self.lobby(2)
        self.assertEqual([(r["code"], r["players"]) for r in public], [
            (doudizhu.OFFICIAL, 0), (code, 1),
        ])
        self.assertTrue(public[0]["official"])
        self.assertEqual(public[1]["hostName"], "玩家1")
        self.assertNotIn("hand", public[1])
        for player in (2, 3):
            self.room(self.request(player, "join", code=code, name=f"玩家{player}"))
        self.assertEqual(len(self.lobby(4)), 1)
        self.assertTrue(self.lobby(2)[1]["joined"])
        self.assertFalse(self.lobby(2)[1]["canJoin"])

        official = doudizhu.OFFICIAL
        owner = self.room(self.request(1, "join", code=official, name="玩家1"))
        self.assertTrue(owner["players"][0]["ready"])
        for player in (2, 3):
            joined = self.room(self.request(player, "join", code=official, name=f"玩家{player}"))
            state = self.room(self.request(player, "ready", code=official, version=joined["version"]))
        started = self.room(self.request(1, "start", code=official, version=state["version"]))
        self.assertEqual(started["phase"], "bidding")
        self.assertEqual(self.lobby(4)[0]["players"], 3)
        self.assertFalse(self.lobby(4)[0]["canJoin"])
        self.assertTrue(self.request(1, "leave", code=official).json()["left"])
        successor = self.room(self.request(2, code=official))
        self.assertEqual((successor["you"], successor["phase"], successor["hand"]), (0, "lobby", []))
        self.assertEqual(successor["reason"], "host_changed")
        self.room(self.request(4, "join", code=official, name="玩家4"))
        self.clock.return_value = 1070
        self.assertEqual(self.lobby(5)[0]["players"], 0)
        newcomer = self.room(self.request(5, "join", code=official, name="玩家5"))
        self.assertEqual((newcomer["you"], newcomer["phase"]), (0, "lobby"))

    def test_reconnect_pause_expiry_and_expired_host(self):
        code, state = self.start()
        self.clock.return_value = 1008
        waiting = self.room(self.request(1, code=code))
        self.assertEqual(waiting["pause"], 58)
        self.room(self.request(2, code=code))
        resumed = self.room(self.request(3, "join", code=code, name="玩家3"))
        self.assertIsNone(resumed["pause"])
        self.assertEqual(resumed["version"], state["version"])
        self.clock.return_value = 1040
        self.room(self.request(1, code=code))
        self.room(self.request(2, code=code))
        self.clock.return_value = 1074
        aborted = self.room(self.request(1, code=code))
        self.assertEqual((aborted["phase"], aborted["reason"]), ("aborted", "disconnect"))
        self.assertIsNone(aborted["players"][2])
        self.assertIsNone(aborted["scores"])
        self.clock.return_value = 1140
        self.rejected(self.request(2, code=code), 404, "room_not_found")

    def test_classify_compare_and_reverse_spring(self):
        cases = {
            "single": [0], "pair": [0, 1], "triple": [0, 1, 2],
            "tripleSingle": [0, 1, 2, 4], "triplePair": [0, 1, 2, 4, 5],
            "straight": [0, 4, 8, 12, 16], "pairs": [0, 1, 4, 5, 8, 9],
            "triples": [0, 1, 2, 4, 5, 6],
            "planeSingles": [0, 1, 2, 4, 5, 6, 8, 9],
            "planePairs": [0, 1, 2, 4, 5, 6, 8, 9, 12, 13],
            "fourSingles": [0, 1, 2, 3, 4, 5],
            "fourPairs": [0, 1, 2, 3, 4, 5, 8, 9],
            "bomb": [0, 1, 2, 3], "rocket": [52, 53],
        }
        for kind, cards in cases.items():
            self.assertEqual(pattern(cards)[0], kind)
        for cards in ([0, 0], [36, 40, 44, 48, 52], [0, 1, 2, 3, 52, 53], [54], [[]]):
            self.assertIsNone(pattern(cards))
        self.assertTrue(beats(pattern(cases["rocket"]), pattern(cases["bomb"])))
        self.assertFalse(beats(pattern([4, 8, 12, 16, 20, 24]), pattern(cases["straight"])))
        room = Room(
            [Player(1, "甲", 1, hand=[0, 1], plays=1),
             Player(2, "乙", 1, hand=[52, 53]), Player(3, "丙", 1, hand=[2])],
            round=Round(phase="playing", landlord=0, turn=1, bid=2, trick=[4]),
        )
        room.act(1, "play", {"version": 0, "cards": [52, 53]}, 1)
        self.assertEqual((room.round.spring, room.round.scores), ("reverse_spring", [-16, 8, 8]))


if __name__ == "__main__":
    unittest.main()
