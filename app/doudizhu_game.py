"""Server rules for the same 54 card IDs and combinations as the Android LAN game."""

from collections import Counter
from dataclasses import asdict, dataclass, field
from random import SystemRandom


OFFLINE = 6
EXPIRES = 66
RNG = SystemRandom()


class GameError(Exception):
    pass


def pattern(cards: list[int]) -> tuple[str, int, int] | None:
    size = len(cards)
    if not 1 <= size <= 20 or any(type(card) is not int or not 0 <= card < 54 for card in cards):
        return None
    if len(set(cards)) != size:
        return None
    counts = Counter(card // 4 if card < 52 else card - 39 for card in cards)
    used = sorted(counts)
    high = used[-1]
    if len(counts) == 1:
        return ("single", "pair", "triple", "bomb")[size - 1], high, size
    jokers = 13 in counts and 14 in counts
    if size == 2 and jokers:
        return "rocket", high, size
    if len(counts) == 2 and size in (4, 5):
        for rank, count in counts.items():
            if count == 3:
                return ("tripleSingle" if size == 4 else "triplePair"), rank, size
    if high <= 11 and high - used[0] == len(used) - 1:
        kinds = {1: ("straight", 5), 2: ("pairs", 3), 3: ("triples", 2)}
        kind, minimum = kinds.get(counts[high], ("", 21))
        if len(used) >= minimum and all(counts[rank] == counts[high] for rank in used):
            return kind, high, size
    if size in (6, 8):
        for rank in used:
            if counts[rank] != 4:
                continue
            wings = [counts[other] for other in used if other != rank]
            if size == 6 and not jokers:
                return "fourSingles", rank, size
            if size == 8 and wings == [2, 2]:
                return "fourPairs", rank, size
    for stride, kind in ((4, "planeSingles"), (5, "planePairs")):
        width, remainder = divmod(size, stride)
        if width < 2 or remainder:
            continue
        for top in range(11, width - 2, -1):
            start = top - width + 1
            if any(counts[rank] != 3 for rank in range(start, top + 1)):
                continue
            wings = [counts[rank] for rank in used if rank < start or rank > top]
            if stride == 4 and not jokers and all(count <= 2 for count in wings):
                return kind, top, size
            if stride == 5 and wings == [2] * width:
                return kind, top, size
    return None


def beats(move: tuple, target: tuple) -> bool:
    kind, rank, size = move
    other, other_rank, other_size = target
    if other == "rocket":
        return False
    if kind == "rocket" or (kind == "bomb" and other != "bomb"):
        return True
    return kind == other and size == other_size and rank > other_rank


@dataclass
class Player:
    device: int
    name: str
    seen: int
    ready: bool = False
    hand: list[int] = field(default_factory=list)
    plays: int = 0
    action: str | None = None


@dataclass
class Round:
    phase: str = "lobby"
    turn: int | None = None
    landlord: int | None = None
    leader: int | None = None
    winner: int | None = None
    high_bidder: int | None = None
    bid: int = 0
    bids: int = 0
    passes: int = 0
    multiplier: int = 1
    spring: str | None = None
    reason: str | None = None
    scores: list[int] | None = None
    bottom: list[int] = field(default_factory=list)
    trick: list[int] = field(default_factory=list)


@dataclass
class Room:
    players: list[Player | None]
    version: int = 0
    deal: int = 0
    round: Round = field(default_factory=Round)

    @classmethod
    def load(cls, state: dict):
        return cls(
            [Player(**player) if player else None for player in state["players"]],
            state["version"],
            state["deal"],
            Round(**state["round"]),
        )

    def dump(self) -> dict:
        return asdict(self)

    def seat(self, device: int) -> int | None:
        return next((i for i, p in enumerate(self.players) if p and p.device == device), None)

    @property
    def active(self) -> bool:
        return self.round.phase in ("bidding", "playing")

    def abort(self, reason: str):
        self.round.phase = "aborted"
        self.round.turn = None
        self.round.reason = reason

    def maintain(self, now: int):
        for i in (1, 2):
            player = self.players[i]
            if player and now - player.seen >= EXPIRES:
                if self.active:
                    self.abort("disconnect")
                self.players[i] = None
                self.version += 1

    def join(self, device: int, name: str, now: int) -> int:
        seat = self.seat(device)
        if seat is not None:
            self.players[seat].seen = now
            return seat
        if self.round.phase != "lobby":
            raise GameError("already_started")
        if None not in self.players:
            raise GameError("full")
        seat = self.players.index(None)
        self.players[seat] = Player(device, name, now, ready=seat == 0)
        self.version += 1
        return seat

    def leave(self, seat: int):
        if self.active:
            self.abort("left")
        self.players[seat] = None
        self.version += 1

    def promote_next_host(self):
        seated = [p for p in self.players[1:] if p]
        self.players = seated + [None] * (3 - len(seated))
        self.reopen()
        if seated:
            self.round.reason = "host_changed"
        self.version += 1

    def reopen(self):
        self.round = Round()
        for i, p in enumerate(self.players):
            if p:
                p.ready = i == 0
                p.hand = []
                p.plays = 0
                p.action = None

    def pause(self, now: int) -> int | None:
        ages = [now - p.seen for p in self.players if p]
        age = max(ages, default=0)
        return EXPIRES - age if self.active and age >= OFFLINE else None

    def snapshot(self, seat: int, now: int) -> dict:
        turn = self.round
        return {
            "version": self.version, "deal": self.deal, "you": seat,
            "phase": turn.phase, "turn": turn.turn, "landlord": turn.landlord,
            "leader": turn.leader, "winner": turn.winner, "bid": turn.bid,
            "multiplier": turn.multiplier, "spring": turn.spring, "reason": turn.reason,
            "scores": turn.scores, "pause": self.pause(now), "trick": turn.trick,
            "bottom": turn.bottom if turn.landlord is not None else [],
            "hand": self.players[seat].hand,
            "players": [
                {"name": p.name, "ready": p.ready, "remaining": len(p.hand),
                 "online": now - p.seen < OFFLINE, "action": p.action}
                if p else None for p in self.players
            ],
        }

    def act(self, seat: int, action: str, body: dict, now: int):
        if type(body.get("version")) is not int or body["version"] != self.version:
            raise GameError("stale")
        if self.pause(now) is not None:
            raise GameError("paused")
        phase = self.round.phase
        player = self.players[seat]
        if action == "ready":
            if phase != "lobby" or seat == 0:
                raise GameError("stage")
            player.ready = not player.ready
        elif action == "start":
            if phase != "lobby" or seat != 0 or any(
                not p or not p.ready or now - p.seen >= OFFLINE for p in self.players
            ):
                raise GameError("not_ready")
            self.deal_cards(RNG.randrange(3))
        elif action == "again":
            if seat != 0 or phase not in ("finished", "aborted"):
                raise GameError("stage")
            self.reopen()
        elif action in ("bid", "play", "pass"):
            if phase != ("bidding" if action == "bid" else "playing"):
                raise GameError("stage")
            if self.round.turn != seat:
                raise GameError("turn")
            if action == "bid":
                self.bid(seat, body.get("bid"))
            elif action == "play":
                self.play(seat, body.get("cards"))
            else:
                self.pass_turn(seat)
        else:
            raise GameError("unsupported")
        self.version += 1

    def deal_cards(self, first: int):
        deck = list(range(54))
        RNG.shuffle(deck)
        for seat, player in enumerate(self.players):
            player.hand = sorted(deck[seat * 17:(seat + 1) * 17])
            player.plays = 0
            player.action = None
        self.round = Round(phase="bidding", turn=first, bottom=deck[51:])
        self.deal += 1

    def bid(self, seat: int, value):
        turn = self.round
        if type(value) is not int or not 0 <= value <= 3 or (value and value <= turn.bid):
            raise GameError("bid")
        self.players[seat].action = f"bid_{value}" if value else "no_bid"
        turn.bids += 1
        if value > turn.bid:
            turn.bid = value
            turn.high_bidder = seat
        if value < 3 and turn.bids < 3:
            turn.turn = (seat + 1) % 3
        elif turn.high_bidder is None:
            self.deal_cards((seat + 2) % 3)
            self.round.reason = "redeal"
        else:
            turn.turn = turn.landlord = turn.high_bidder
            turn.phase = "playing"
            turn.reason = None
            self.players[turn.landlord].hand = sorted(
                self.players[turn.landlord].hand + turn.bottom
            )
            self.clear_actions()

    def clear_actions(self):
        for player in self.players:
            player.action = None

    def play(self, seat: int, cards):
        turn = self.round
        player = self.players[seat]
        move = pattern(cards) if isinstance(cards, list) else None
        if move is None:
            raise GameError("pattern")
        if not set(cards) <= set(player.hand):
            raise GameError("not_owned")
        if turn.trick and not beats(move, pattern(turn.trick)):
            raise GameError("too_small")
        player.hand = [card for card in player.hand if card not in cards]
        player.plays += 1
        self.clear_actions()
        turn.trick = sorted(cards)
        turn.leader = seat
        turn.passes = 0
        if move[0] in ("bomb", "rocket"):
            turn.multiplier *= 2
        if player.hand:
            turn.turn = (seat + 1) % 3
        else:
            self.settle(seat)

    def pass_turn(self, seat: int):
        turn = self.round
        if not turn.trick:
            raise GameError("must_lead")
        self.players[seat].action = "pass"
        turn.passes += 1
        turn.turn = (seat + 1) % 3
        if turn.passes == 2:
            turn.turn = turn.leader
            turn.trick = []
            turn.passes = 0
            self.clear_actions()

    def settle(self, seat: int):
        turn = self.round
        landlord_won = seat == turn.landlord
        if landlord_won and all(i == turn.landlord or not p.plays for i, p in enumerate(self.players)):
            turn.spring = "spring"
        elif not landlord_won and self.players[turn.landlord].plays == 1:
            turn.spring = "reverse_spring"
        if turn.spring:
            turn.multiplier *= 2
        base = turn.bid * turn.multiplier * (1 if landlord_won else -1)
        turn.scores = [2 * base if i == turn.landlord else -base for i in range(3)]
        turn.phase = "finished"
        turn.winner = seat
        turn.turn = None
