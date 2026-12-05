[![make.fun](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b.svg)](https://make.fun/c/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
[![Rank](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/sx097555/paper-bots-replay-a1/rank.svg)](https://make.fun/c/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
[![Reward](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/sx097555/paper-bots-replay-a1/reward.svg)](https://make.fun/c/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)

# Paper Bots Replay — Momentum Bot

A paper trading bot for [Two Dollars, One Replay: Paper Bots, Thirty Minutes](https://make.fun/c/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b) on [make.fun](https://make.fun/r/k2djtnsq) (referral code: `k2djtnsq`).

The bot trades 10 SOL of paper money on a replay of pump.fun bonding-curve
events (protocol `agent-fun/replay/v2`). It reads one JSON line at a time from
stdin — a `hello`, then one `batch` per slot-group, then `done` — and writes
exactly one JSON reply per batch.

## Strategy

Momentum with pyramiding, strict exits, and guardrail probes. Three candidate
strategies were compared and this one was picked as the most robust:

1. **Equal-weight buy-and-hold** (the kit's baseline): buy every new coin once
   for 0.05 SOL and never sell. Simple and it clears the guardrails, but most
   pump.fun coins bleed to zero after launch, so holding every loser to
   completion has a negative expected PnL.
2. **Mean reversion / dip buying**: buy sharp drops and sell the bounce. On
   bonding curves the tape after launch is mostly one-way down; bounces are
   small and the 1.25% curve fee plus the per-order tx fee eats them.
3. **Momentum (this bot)**: buy mature curves only when the tape shows
   accelerating buy pressure — net SOL inflow over a 30-slot window, several
   distinct buyers, price up 5%+ and sitting near its window high, with the
   newer half of the window flowing in faster than the older half. First buy
   is small (0.05 SOL); the position is pyramided into strength only, up to
   2 SOL per coin. Exits: 20% stop loss, 30% trailing stop once 5% up,
   1500-slot max hold. Tiny 0.01 SOL probe round-trips keep the run on pace
   for the guardrails (at least 20 distinct coins with a round trip of at
   least 0.01 SOL each, max drawdown 50% or less).

Hard limits respected: 10 SOL capital, max 5 open positions, max 16 orders
per batch, no shorts, no leverage, min buy 0.01 SOL, buys capped at 1% of a
curve's real SOL reserves per batch. Deterministic by construction: no clock,
no randomness, no environment reads; iteration only over insertion-ordered
dicts and lists, so the two graded executions produce byte-identical action
logs.

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

The bot speaks the replay protocol on stdin/stdout. To grade it on the dev
window with the kit:

```sh
node cli/makefun.mjs grade-local --kit <kit-dir> --bot <this-repo> --driver process
```

## Files

- `main.py` — the whole bot: wire layer (hello / batch / done) plus strategy.
- `LICENSE` — MIT.
- `.makefun/owner.json` — the entry's payout wallet.

Built for [make.fun](https://make.fun/r/k2djtnsq).
