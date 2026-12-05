"""Two Dollars, One Replay: Paper Bots, Thirty Minutes — momentum bot.

A paper trading bot for the house template pumpfun-replay (protocol
agent-fun/replay/v2). Python standard library only; the grader runs it as
``python3 -P -s main.py`` with ``PYTHONHASHSEED=0``. It speaks the replay
protocol on stdin/stdout: one hello, one batch per slot-group, one done, and
exactly one JSON reply per batch.

Strategy — momentum with pyramiding, strict exits, and guardrail probes.
Three candidate strategies were compared before this one was picked:

1. Equal-weight buy-and-hold (the kit's baseline): buy every new coin once
   for 0.05 SOL and never sell. Simple and it clears the guardrails, but
   most pump.fun coins bleed to zero after launch, so holding every loser
   to completion has a negative expected PnL.
2. Mean reversion / dip buying: buy sharp drops and sell the bounce. On
   bonding curves the tape after launch is mostly one-way down; bounces are
   small and the 1.25% curve fee plus the per-order tx fee eats them.
3. Momentum (chosen): buy mature curves only when the tape shows
   accelerating buy pressure — net SOL inflow over a 30-slot window,
   several distinct buyers, price up 5%+ and sitting near its window high,
   with the newer half of the window flowing in faster than the older
   half. First buy is small (0.05 SOL); the position is pyramided into
   strength only, up to 2 SOL per coin. Exits: 20% stop loss, 30% trailing
   stop once 5% up, 1500-slot max hold. Tiny 0.01 SOL probe round-trips
   keep the run on pace for the guardrails (>= 20 distinct coins with a
   round trip of >= 0.01 SOL each, max drawdown <= 50%).

Hard limits respected: 10 SOL capital, max 5 open positions, max 16 orders
per batch, no shorts, no leverage, min buy 0.01 SOL, buys capped at 1% of
a curve's real SOL reserves per batch. Deterministic by construction: no
clock, no randomness, no environment reads; iteration only over
insertion-ordered dicts and lists, so the two graded executions produce
byte-identical action logs.
"""

import json
import re
import sys

PROTOCOL = "agent-fun/replay/v2"
MAX_HARNESS_LINE_BYTES = 1_048_576
MAX_BOT_LINE_BYTES = 65_536
LAMPORTS_PER_SOL = 1_000_000_000
BPS = 10_000
U64_MAX = 2 ** 64 - 1
# Pump.fun curve fee taken on sells (95 bps protocol + 30 bps creator).
CURVE_FEE = 0.0125

_U64_RE = re.compile(r"0|[1-9][0-9]{0,19}")
_PUBKEY_RE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
_CLIENT_ID_RE = re.compile(r"[A-Za-z0-9-][A-Za-z0-9_-]{0,63}")
_BUY_KEYS = ("side", "client_id", "mint", "quote_lamports", "max_slippage_bps")
_SELL_KEYS = ("side", "client_id", "mint", "token_amount", "max_slippage_bps")


class ProtocolError(Exception):
    """The harness sent something this bot cannot follow."""


class OrderError(Exception):
    """The bot returned something the harness would call a violation."""


# ---------------------------------------------------------------------------
# Wire layer: the replay protocol (hello / batch / done), kept current in
# BotState exactly as the kit's SDK shim does. stdout carries replies only;
# diagnostics go to stderr.
# ---------------------------------------------------------------------------

class Curve:
    """A bonding curve the bot has seen, at its latest known reserves."""

    __slots__ = ("mint", "created_slot", "virtual_token_reserves",
                 "virtual_quote_reserves", "real_token_reserves",
                 "real_quote_reserves", "reserves_slot", "trades", "complete")

    def __init__(self, mint, created_slot, slot):
        self.mint = mint
        self.created_slot = created_slot
        self.virtual_token_reserves = 0
        self.virtual_quote_reserves = 0
        self.real_token_reserves = 0
        self.real_quote_reserves = 0
        self.reserves_slot = slot
        self.trades = 0
        self.complete = False


class Holding:
    """A held position, as the latest account reports it."""

    __slots__ = ("token_amount", "cost_lamports")

    def __init__(self, token_amount, cost_lamports):
        self.token_amount = token_amount
        self.cost_lamports = cost_lamports


class PendingOrder:
    """An order sent and not yet reported back in a fill."""

    __slots__ = ("order", "seq", "decided_slot")

    def __init__(self, order, seq, decided_slot):
        self.order = order
        self.seq = seq
        self.decided_slot = decided_slot


class BotState:
    """Everything the bot knows, kept current before each batch callback."""

    def __init__(self, hello):
        self.hello = hello
        self.seq = -1
        self.slot = -1
        self.account = {"cash_lamports": hello["capital"]["lamports"], "positions": []}
        self.cash = int(hello["capital"]["lamports"])
        self.positions = {}
        self.curves = {}
        self.pending = {}
        self._used = set()
        self._next = 1

    def client_id(self):
        cid = self._free_id(())
        self._used.add(cid)
        return cid

    def tx_fee_lamports(self):
        fees = self.hello["fees"]
        return int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])

    def max_buy_lamports(self, mint):
        """Size cap on this mint now: most this batch's buys on it may spend."""
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        return curve.real_quote_reserves * self.hello["caps"]["max_order_bps_of_real_reserve"] // BPS

    def committed_position_count(self):
        mints = set(self.positions)
        for p in self.pending.values():
            if p.order["side"] == "buy":
                mints.add(p.order["mint"])
        return len(mints)

    def free_cash_lamports(self):
        tx = self.tx_fee_lamports()
        free = self.cash
        for p in self.pending.values():
            free -= tx
            if p.order["side"] == "buy":
                free -= int(p.order["quote_lamports"])
        return free

    def apply_batch(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        for f in batch["fills"]:
            self.pending.pop(f["client_id"], None)
        self._set_account(batch["account"])
        for m in batch["marks"]:
            curve = self.curves.get(m["mint"])
            if curve is not None and m["slot"] < curve.reserves_slot:
                continue
            if curve is None:
                curve = self._new_curve(m["mint"], None, m["slot"])
            curve.virtual_token_reserves = int(m["virtual_token_reserves"])
            curve.virtual_quote_reserves = int(m["virtual_quote_reserves"])
            curve.real_token_reserves = int(m["real_token_reserves"])
            curve.real_quote_reserves = int(m["real_quote_reserves"])
            curve.reserves_slot = m["slot"]
        for e in batch["events"]:
            kind = e["event"]
            if kind == "CreateEvent":
                curve = self._new_curve(e["mint"], e["slot"], e["slot"])
                curve.virtual_token_reserves = int(e["virtual_token_reserves"])
                curve.virtual_quote_reserves = int(e["virtual_quote_reserves"])
                curve.real_token_reserves = int(e["real_token_reserves"])
                curve.real_quote_reserves = 0
            elif kind == "TradeEvent":
                curve = self.curves.get(e["mint"]) or self._new_curve(e["mint"], None, e["slot"])
                curve.virtual_token_reserves = int(e["virtual_token_reserves"])
                curve.virtual_quote_reserves = int(e["virtual_quote_reserves"])
                curve.real_token_reserves = int(e["real_token_reserves"])
                curve.real_quote_reserves = int(e["real_quote_reserves"])
                curve.reserves_slot = e["slot"]
                curve.trades += 1
            else:  # CompleteEvent: no more orders on this curve.
                curve = self.curves.get(e["mint"]) or self._new_curve(e["mint"], None, e["slot"])
                curve.complete = True

    def apply_done(self, done):
        self.seq = done["seq"]
        self._set_account(done["account"])

    def to_orders(self, result):
        if result is None:
            return []
        if not isinstance(result, (list, tuple)):
            raise OrderError("on_batch must return a list of orders")
        cap = self.hello["caps"]["max_orders_per_batch"]
        if len(result) > cap:
            raise OrderError("on_batch returned %d orders, over the cap %d" % (len(result), cap))
        checked = [_check_order(o, "order %d" % i) for i, o in enumerate(result)]
        taken = {o["client_id"] for o in checked if o["client_id"] is not None}
        orders = []
        for o in checked:
            cid = o["client_id"]
            if cid is None:
                cid = self._free_id(taken)
            taken.add(cid)
            amount_key = "quote_lamports" if o["side"] == "buy" else "token_amount"
            orders.append({"side": o["side"], "client_id": cid, "mint": o["mint"],
                           amount_key: o["amount"], "max_slippage_bps": o["max_slippage_bps"]})
        return orders

    def record_orders(self, orders):
        for order in orders:
            self._used.add(order["client_id"])
            self.pending[order["client_id"]] = PendingOrder(order, self.seq, self.slot)

    def _free_id(self, taken):
        while True:
            cid = "o%d" % self._next
            self._next += 1
            if cid not in self._used and cid not in taken:
                return cid

    def _new_curve(self, mint, created_slot, slot):
        curve = Curve(mint, created_slot, slot)
        self.curves[mint] = curve
        return curve

    def _set_account(self, account):
        self.account = account
        self.cash = int(account["cash_lamports"])
        self.positions = {}
        for p in account["positions"]:
            tokens = int(p["token_amount"])
            if tokens > 0:
                self.positions[p["mint"]] = Holding(tokens, int(p["cost_lamports"]))


def _check_order(value, where):
    if not isinstance(value, dict):
        raise OrderError("%s: expected an order dict" % where)
    side = value.get("side")
    if side not in ("buy", "sell"):
        raise OrderError("%s: side must be buy or sell" % where)
    allowed = _BUY_KEYS if side == "buy" else _SELL_KEYS
    for k in value:
        if k not in allowed:
            raise OrderError("%s: unknown key %r on a %s order" % (where, k, side))
    mint = value.get("mint")
    if not isinstance(mint, str) or not _PUBKEY_RE.fullmatch(mint):
        raise OrderError("%s: mint must be a base58 address" % where)
    amount_key = "quote_lamports" if side == "buy" else "token_amount"
    amount = to_u64(value.get(amount_key), "%s: %s" % (where, amount_key))
    bps = value.get("max_slippage_bps")
    if type(bps) is not int or not 0 <= bps <= 10_000:
        raise OrderError("%s: max_slippage_bps must be an int 0..10000" % where)
    cid = value.get("client_id")
    if cid is not None and (not isinstance(cid, str) or not _CLIENT_ID_RE.fullmatch(cid)):
        raise OrderError("%s: bad client_id" % where)
    return {"side": side, "client_id": cid, "mint": mint, "amount": amount,
            "max_slippage_bps": bps}


def to_u64(value, what="amount"):
    n = None
    if type(value) is int:
        n = value
    elif isinstance(value, str) and _U64_RE.fullmatch(value):
        n = int(value)
    if n is None or n < 0 or n > U64_MAX:
        raise OrderError("%s must be a u64" % what)
    return str(n)


def read_lines(src, max_bytes=MAX_HARNESS_LINE_BYTES):
    line_no = 0
    while True:
        raw = src.readline(max_bytes + 1)
        if not raw:
            return
        line_no += 1
        if raw.endswith(b"\n"):
            raw = raw[:-1]
        elif len(raw) > max_bytes:
            raise ProtocolError("input line %d is over %d bytes" % (line_no, max_bytes))
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ProtocolError("input line %d is not valid UTF-8" % line_no) from None
        yield text


def encode_reply(seq, orders):
    return json.dumps({"type": "reply", "seq": seq, "orders": orders},
                      separators=(",", ":"), ensure_ascii=False)


def run(on_batch, on_hello=None, on_done=None, *, input=None, output=None):
    src = input if input is not None else sys.stdin.buffer
    out = output if output is not None else sys.stdout
    state = None
    batches = 0
    line_no = 0
    for line in read_lines(src):
        line_no += 1
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            raise ProtocolError("input line %d is not JSON" % line_no) from None
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            if state is not None:
                raise ProtocolError("input line %d: a second hello" % line_no)
            if msg.get("protocol") != PROTOCOL:
                raise ProtocolError("the harness speaks %r; this bot speaks %s"
                                    % (msg.get("protocol"), PROTOCOL))
            state = BotState(msg)
            if on_hello is not None:
                on_hello(state)
        elif kind == "batch":
            if state is None:
                raise ProtocolError("input line %d: a batch before hello" % line_no)
            _check_batch(msg, line_no)
            state.apply_batch(msg)
            orders = state.to_orders(on_batch(state, msg))
            text = encode_reply(msg["seq"], orders)
            size = len(text.encode("utf-8"))
            if size > MAX_BOT_LINE_BYTES:
                raise OrderError("batch %d: reply is %d bytes (max %d)"
                                 % (msg["seq"], size, MAX_BOT_LINE_BYTES))
            state.record_orders(orders)
            out.write(text + "\n")
            out.flush()
            batches += 1
        elif kind == "done":
            if state is None:
                raise ProtocolError("input line %d: done before hello" % line_no)
            state.apply_done(msg)
            if on_done is not None:
                on_done(state, msg)
            return state, msg, batches
        else:
            raise ProtocolError("input line %d: unknown message type %r" % (line_no, kind))
    if state is None:
        raise ProtocolError("input ended before hello")
    raise ProtocolError("input ended before done (after %d batches)" % batches)


def _check_batch(batch, line_no):
    account = batch.get("account")
    ok = (type(batch.get("seq")) is int
          and type(batch.get("slot")) is int
          and isinstance(batch.get("events"), list)
          and isinstance(batch.get("marks"), list)
          and isinstance(batch.get("fills"), list)
          and isinstance(account, dict)
          and isinstance(account.get("positions"), list))
    if not ok:
        raise ProtocolError("input line %d: malformed batch" % line_no)


# ---------------------------------------------------------------------------
# Strategy: momentum entries, pyramid adds, strict exits, guardrail probes.
# ---------------------------------------------------------------------------

# Entry window in slots.
WINDOW = 30
# Net buy SOL (buys minus sells) over the window.
MIN_NET_SOL = 1.0
# Buy trades in the window.
MIN_BUYS = 3
# Distinct buying wallets in the window.
MIN_BUYERS = 5
# Price now over price at the window start, minus 1: at least +5%, at most +150%.
MIN_PRICE_UP = 0.05
MAX_PRICE_UP = 1.5
# Newer-half net inflow must be at least this multiple of the older half's.
ACCEL = 1.0
# Price now at least this share of the window's high.
NEAR_HIGH = 0.95
# Curve real SOL bounds at entry.
MIN_RQ_SOL = 2.0
MAX_RQ_SOL = 60.0
# Slots since the CreateEvent before an entry is allowed.
MIN_AGE = 500
# SOL to put into one position in total; first buy; each add-on buy.
STAKE_SOL = 2.0
INITIAL_SOL = 0.05
ADD_SOL = 0.2
# Smallest buy worth sending; slippage on buys (bps); sells go out at 10000.
MIN_BUY_SOL = 0.01
BUY_SLIP_BPS = 1500
# Exits: stop loss, trailing stop, trailing stop arms once up this much.
STOP_LOSS = 0.20
TRAIL = 0.30
TRAIL_ARM = 0.05
# Exit after this many slots held (unless the position is well up).
MAX_HOLD = 1500
HOLD_IF_UP = 1000.0  # effectively off
# Slots to wait after an exit before the same curve may be bought again.
COOLDOWN = 150
# Most entries per curve over the run.
MAX_ENTRIES = 2
# Most momentum positions open at once.
MAX_MAIN = 5
# Guardrail pacing: at least 25 coins / 240 fills over PACE_SECS of block time.
TARGET_COINS = 25
TARGET_FILLS = 240
PACE_SECS = 14400
PROBE_SOL = 0.01
MAX_PROBES = 1
# Most SOL at cost across all positions at once (a drawdown guard).
MAX_EXPOSURE_SOL = 6.0


class Tape:
    """A curve's recorded trades, in slot order."""

    __slots__ = ("created", "trades", "entries", "last_exit")

    def __init__(self):
        self.created = None  # slot of its CreateEvent, None until seen
        self.trades = []     # (slot, is_buy, sol, user, price) oldest first
        self.entries = 0     # entries taken on this curve so far
        self.last_exit = -10 ** 12


class Held:
    """One open momentum position."""

    __slots__ = ("opened", "peak_value", "invested", "exiting", "filled",
                 "last_add_price", "last_value")

    def __init__(self, opened, invested, last_add_price):
        self.opened = opened
        self.peak_value = 0.0
        self.invested = invested  # SOL sent in buys (fees included)
        self.exiting = False
        self.filled = False  # some buy of this position filled
        self.last_add_price = last_add_price
        self.last_value = 0.0  # close value at the latest batch (SOL)


_tapes = {}
_held = {}
# Probe round trips in flight, by mint: False while buying, True once selling.
_probes = {}
_my_fills = 0
_my_coins = {}  # mint -> True, insertion-ordered
_first_time = None
_last_time = None


def _tape_of(mint):
    t = _tapes.get(mint)
    if t is None:
        t = Tape()
        _tapes[mint] = t
    return t


def _entry_signal(t, now, rq_sol):
    """True when the tape shows accelerating buy pressure on a mature curve."""
    if rq_sol < MIN_RQ_SOL or rq_sol > MAX_RQ_SOL:
        return False
    if t.created is None or now - t.created < MIN_AGE:
        return False
    start = now - WINDOW
    mid = now - WINDOW // 2
    buy_sol = 0.0
    sell_sol = 0.0
    buys = 0
    net_old = 0.0
    net_new = 0.0
    start_price = -1.0
    high = 0.0
    last = 0.0
    buyers = {}
    for (slot, is_buy, sol, user, price) in t.trades:
        if slot <= start:
            start_price = price
            continue
        if start_price < 0:
            start_price = price
        signed = sol if is_buy else -sol
        if slot <= mid:
            net_old += signed
        else:
            net_new += signed
        if is_buy:
            buy_sol += sol
            buys += 1
            buyers[user] = buyers.get(user, 0.0) + sol
        else:
            sell_sol += sol
        if price > high:
            high = price
        last = price
    if buys < MIN_BUYS or len(buyers) < MIN_BUYERS:
        return False
    if buy_sol - sell_sol < MIN_NET_SOL:
        return False
    if start_price <= 0:
        return False
    up = last / start_price - 1.0
    if up < MIN_PRICE_UP or up > MAX_PRICE_UP:
        return False
    if last < high * NEAR_HIGH:
        return False
    if net_new <= 0 or net_new < ACCEL * net_old:
        return False
    return True


def _flow(t, now, w):
    """Net recorded SOL (buys minus sells) over the last w slots."""
    net = 0.0
    for i in range(len(t.trades) - 1, -1, -1):
        slot, is_buy, sol, _user, _price = t.trades[i]
        if slot <= now - w:
            break
        net += sol if is_buy else -sol
    return net


def on_batch(state, batch):
    global _my_fills, _first_time, _last_time
    now = batch["slot"]
    traded = []  # mints with a TradeEvent this batch, in first-seen order
    seen_traded = set()
    for f in batch["fills"]:
        if f["status"] == "filled" and not f["client_id"].startswith("_"):
            _my_fills += 1
            _my_coins[f["mint"]] = True
    for e in batch["events"]:
        if e.get("block_time") is not None:
            bt = int(e["block_time"])
            if _first_time is None:
                _first_time = bt
            if _last_time is None or bt > _last_time:
                _last_time = bt
        if e["event"] == "CreateEvent":
            _tape_of(e["mint"]).created = e["slot"]
        elif e["event"] == "TradeEvent":
            t = _tape_of(e["mint"])
            sol = int(e["sol_amount"]) / LAMPORTS_PER_SOL
            price = int(e["virtual_quote_reserves"]) / int(e["virtual_token_reserves"])
            t.trades.append((e["slot"], bool(e["is_buy"]), sol, e["user"], price))
            if e["mint"] not in seen_traded:
                seen_traded.add(e["mint"])
                traded.append(e["mint"])
    keep = WINDOW + 5
    for mint in traded:
        t = _tapes[mint]
        cut = 0
        while cut < len(t.trades) and t.trades[cut][0] <= now - keep:
            cut += 1
        if cut:
            del t.trades[:cut]

    marks = {m["mint"]: m for m in batch["marks"]}
    pending_by_mint = {}
    for po in state.pending.values():
        pending_by_mint[po.order["mint"]] = pending_by_mint.get(po.order["mint"], 0) + 1

    orders = []
    cap = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports() / LAMPORTS_PER_SOL

    # Exits first: stop loss, trailing stop, max hold.
    for mint, h in list(_held.items()):
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending_by_mint:
                del _held[mint]
                t = _tape_of(mint)
                if h.filled:
                    t.last_exit = now
                else:
                    t.entries -= 1
            continue
        h.filled = True
        if curve is None or curve.complete:
            continue
        mk = marks.get(mint)
        if mk is not None:
            vq = int(mk["virtual_quote_reserves"])
            vt = int(mk["virtual_token_reserves"])
        else:
            vq = curve.virtual_quote_reserves
            vt = curve.virtual_token_reserves
        tokens = int(pos.token_amount)
        value = (tokens * vq / (vt + tokens) / LAMPORTS_PER_SOL) * (1.0 - CURVE_FEE) - tx
        cost = int(pos.cost_lamports) / LAMPORTS_PER_SOL
        if value > h.peak_value:
            h.peak_value = value
        h.last_value = value
        exit_now = h.exiting
        if not exit_now and value < cost * (1.0 - STOP_LOSS):
            exit_now = True
        if not exit_now and h.peak_value >= cost * (1.0 + TRAIL_ARM) \
                and value < h.peak_value * (1.0 - TRAIL):
            exit_now = True
        if not exit_now and now - h.opened > MAX_HOLD \
                and value < cost * (1.0 + HOLD_IF_UP):
            exit_now = True
        if not exit_now:
            continue
        h.exiting = True
        sell_pending = any(po.order["mint"] == mint and po.order["side"] == "sell"
                           for po in state.pending.values())
        if sell_pending:
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint, "token_amount": pos.token_amount,
                       "max_slippage_bps": 10_000})

    # Probe round trips: sell the whole probe as soon as its buy has landed.
    for mint, selling in list(_probes.items()):
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending_by_mint:
                del _probes[mint]
            continue
        if curve is None or curve.complete or mint in pending_by_mint:
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint, "token_amount": pos.token_amount,
                       "max_slippage_bps": 10_000})
        if not selling:
            _probes[mint] = True

    # Then entries and pyramid adds.
    free = state.free_cash_lamports() / LAMPORTS_PER_SOL
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    main_left = MAX_MAIN - len(_held)
    exposure = 0.0
    for mint, h in _held.items():
        pos = state.positions.get(mint)
        exposure += max(h.invested, int(pos.cost_lamports) / LAMPORTS_PER_SOL
                        if pos is not None else 0.0)
    for mint in traded:
        if len(orders) >= cap:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if mint in pending_by_mint or mint in _probes:
            continue
        t = _tapes[mint]
        h = _held.get(mint)
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves
        rq_sol = curve.real_quote_reserves / LAMPORTS_PER_SOL
        if h is None:
            if slots_left <= 0 or main_left <= 0:
                continue
            if t.entries >= MAX_ENTRIES or now - t.last_exit < COOLDOWN:
                continue
            if not _entry_signal(t, now, rq_sol):
                continue
            want = min(INITIAL_SOL, STAKE_SOL)
        else:
            # Pyramid into strength only: the position is up and net SOL
            # still flows in; never add to a loser.
            if h.exiting or not h.filled or h.invested >= STAKE_SOL - MIN_BUY_SOL:
                continue
            pos = state.positions.get(mint)
            if pos is None:
                continue
            if h.last_value < int(pos.cost_lamports) / LAMPORTS_PER_SOL:
                continue
            if _flow(t, now, WINDOW) < 0:
                continue
            if rq_sol > MAX_RQ_SOL:
                continue
            want = min(ADD_SOL, STAKE_SOL - h.invested)
        cap_sol = state.max_buy_lamports(mint) / LAMPORTS_PER_SOL
        amount = min(cap_sol, want, MAX_EXPOSURE_SOL - exposure)
        if amount > free - tx:
            amount = free - tx
        if amount < MIN_BUY_SOL:
            continue
        lamports = int(amount * LAMPORTS_PER_SOL)
        orders.append({"side": "buy", "mint": mint, "quote_lamports": lamports,
                       "max_slippage_bps": BUY_SLIP_BPS})
        free -= amount + tx
        exposure += amount
        if h is None:
            _held[mint] = Held(now, amount, price)
            t.entries += 1
            slots_left -= 1
            main_left -= 1
        else:
            h.invested += amount
            h.last_add_price = price

    # Guardrail pacing: open a probe when fills or coins lag the pace.
    if len(_probes) < MAX_PROBES and slots_left > 0 \
            and _first_time is not None and _last_time is not None:
        pace = min(1.0, (_last_time - _first_time) / PACE_SECS)
        need_coins = len(_my_coins) < -(-TARGET_COINS * pace // 1)  # ceil
        need_fills = _my_fills < -(-TARGET_FILLS * pace // 1)  # ceil
        if need_coins or need_fills:
            min_rq = PROBE_SOL * BPS / state.hello["caps"]["max_order_bps_of_real_reserve"]
            for mint in traded:
                if len(orders) >= cap or len(_probes) >= MAX_PROBES:
                    break
                if mint in _held or mint in _probes or mint in pending_by_mint \
                        or mint in state.positions:
                    continue
                if need_coins and not need_fills and mint in _my_coins:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves / LAMPORTS_PER_SOL < min_rq * 1.5:
                    continue
                if free < PROBE_SOL + 2 * tx:
                    break
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": int(PROBE_SOL * LAMPORTS_PER_SOL),
                               "max_slippage_bps": BUY_SLIP_BPS})
                _probes[mint] = False
                free -= PROBE_SOL + tx
    return orders


def on_done(state, done):
    cash = int(done["account"]["cash_lamports"]) / LAMPORTS_PER_SOL
    sys.stderr.write("done: cash %.6f SOL, %d positions, %d fills, %d coins\n"
                     % (cash, len(state.positions), _my_fills, len(_my_coins)))


if __name__ == "__main__":
    run(on_batch, on_done=on_done)
