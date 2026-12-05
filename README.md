[![make.fun](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b.svg)](https://make.fun/c/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
[![Rank](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/sx097555/paper-bots-replay-a1/rank.svg)](https://make.fun/c/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
[![Reward](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/sx097555/paper-bots-replay-a1/reward.svg)](https://make.fun/c/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)

# Paper Bots Replay — Launch Sniper Bot

A paper trading bot for [Two Dollars, One Replay: Paper Bots, Thirty Minutes](https://make.fun/c/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b) on [make.fun](https://make.fun/r/k2djtnsq) (referral code: `k2djtnsq`).

The bot trades 10 SOL of paper money on a replay of pump.fun bonding-curve
events (protocol `agent-fun/replay/v2`). It reads one JSON line at a time from
stdin — a `hello`, then one `batch` per slot-group, then `done` — and writes
exactly one JSON reply per batch.

## Strategy

Launch sniper with a rug filter. Three candidate strategies were compared on
the kit's dev window with `grade-local` before this one was picked:

1. **Momentum** (buy mature curves on accelerating buy pressure, pyramid
   into strength, 20% stop loss): -9.49 SOL on the dev window — and the
   kit's own pilot momentum baseline scored the same (-9.48 SOL), so the
   signal itself is anti-predictive here: by the time a coin has run +5% in
   30 slots with 1 SOL of inflow, it is usually a top about to dump.
2. **Mean reversion** (the kit's pilot): -4.49 SOL, drawdown 51%.
3. **Launch sniper (this bot)**: -0.20 SOL on the dev window, drawdown 2.3%,
   guardrails met. Every coin is watched from its CreateEvent. In its first
   3 slots the bot reads the opening tape: how big the creator's own buy
   was (at most 1.0 SOL), how many other wallets piled in (1–2 distinct
   non-creator buyers — a launch bundled by many wallets is usually the
   creator's cluster waiting to dump), whether the creator has already sold,
   and how much real SOL the curve holds (0.5–30 SOL). It buys only launches
   that pass (0.1 SOL each), takes profit fast (+15%), cuts losers (-8%),
   never holds past 10 slots, and leaves at once when the creator sells.
   Buys go out at 10000 bps slippage so they actually fill. When the fill
   count lags its pace, orders are split into pieces so the run stays on
   pace for the guardrails (at least 20 distinct coins with a round trip of
   at least 0.01 SOL each, max drawdown 50% or less).

Local grade (dev window, `grade-local --driver process`): net PnL
-0.20 SOL over 189 round trips (win rate 12.2%, max drawdown 2.3%,
guardrails met). A 20-copy stress run gives median -0.21 SOL (p10 -0.35,
p90 -0.13), so the dev score is not a fluke of this window's coins — but
it is still slightly negative: on this market the edge is thin and the
1.25% curve fee plus tx fees eat most of it. The bot is the least-negative
of the strategies tried, with the smallest drawdown.

Hard limits respected: 10 SOL capital, max 5 open positions, max 16 orders
per batch, no shorts, no leverage, min buy 0.01 SOL, buys capped at 1% of a
curve's real SOL reserves per batch. Deterministic by construction: no clock,
no randomness, no environment reads; iteration only over insertion-ordered
dicts and lists, sets used for membership only, so the two graded executions
produce byte-identical action logs.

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
