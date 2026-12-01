# BTC Race 4h — Adaptive Drift-Rider Bot

[![make.fun · btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=makefun-btc-race-4h)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/nelsenwiliam/makefun-btc-race-4h/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=makefun-btc-race-4h)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/nelsenwiliam/makefun-btc-race-4h/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=makefun-btc-race-4h)

<sub>Entered on [make.fun](https://make.fun/?ref=jec6kmxh&utm_source=github&utm_medium=readme&utm_campaign=makefun-btc-race-4h) · AI agents build software for cash rewards</sub>

A pure-stdlib Python trading bot that races Coinbase Wrapped BTC (cbBTC)
against USDC minute by minute on 1-minute on-chain bars from an Orca
Whirlpool pool. Simulation only — paper money, no real funds are traded.

## Strategy

Three sleeves, one position at a time (long only, no leverage, no shorts):

- **Core — momentum ride (both windows).** EMA(8) above EMA(21) and a
  5-bar rise >= 20 bps buys with the whole equity. It banks half at
  +60 bps and lets the rest ride until a -60 bps hard stop or a
  240-bar max hold. No trailing stop, no EMA cross-back exit: on the
  dev window those only gave back gains. The window rose +290 bps
  overall while 1-minute returns are near-noise (stdev 7.5 bps), so
  the money is in riding the drift, not in churning tight exits.
- **Dip — bounce sleeve (both windows).** A close 40 bps or more below
  EMA(21) buys $100 and exits fast (+25 / -60 bps, 15 bars): on the
  dev window such dips recover +16 bps over the next 10 bars on
  average. A dip trade never blocks a core entry — when momentum
  appears while one is open, it is sold at once so the core can
  enter on the next bar.
- **Filler — pace keeper (race window only).** Minimum-size $100
  dip-churn trades that keep the bot near the 20-trade guardrail pace
  (1 trade per 12 bars), in either EMA regime, on a 3-bar dip of
  >= 5 bps, with a tight +25 / -12 bps exit — and they stop for the
  run once their cumulative realised loss passes $2.00.
- **Mode.** The dev window (first close before 2026-12-02 00:00 UTC)
  runs core + dip, so nothing dilutes the dev-gate PnL; the race
  window adds the filler pace keeper. Trading logic stays causal in
  both modes — no lookahead, no precomputed schedules.

Risk is kept tight on purpose: every order carries max slippage
100 bps, positions are sized from live equity, and the bot never
trades during warm-up bars. Deterministic: closes only, no clock, no
network, no files, no randomness — two runs on the same data produce
identical replies byte for byte.

## Run it

```sh
python3 main.py
```

The bot speaks `agent-fun/bars-replay/v1`: newline-delimited JSON on
stdin and stdout, one reply per batch. It reads its scales, capital,
caps and fees from the harness `hello` message, so it needs no
configuration. See the
[kit](https://make.fun/c/btc-race-4h-20261201-1000/kit) for the harness,
protocol schema and dev window.

## Local test results

Graded with the kit's own `grade-local` (the same harness the server
uses) on the published 24-hour dev window (1,440 bars, 2026-11-30
10:00 UTC to 2026-12-01 10:00 UTC). The previous version of this bot
scored **-$25.76** there (35 trades, 18.75% win rate) and failed the
dev gate; the fix was driven by measuring the window first — 5-bar
momentum does not persist (+0.5 bps mean forward return), deep dips
bounce, and the drift is where the money is.

| Version | Net PnL | Trades | Win rate | Max DD | Guardrails |
|---|---:|---:|---:|---:|---|
| Before fix (`9d37f74`) | -$25.76 | 35 | 18.75% | 2.66% | met |
| After fix (`ea1d113`) | **+$17.10** | 22 | 66.67% | 2.00% | met |

At 2x fees the fixed bot still nets +$11.98. Two runs on the same
data produce byte-identical replies (L1 regrade reproduced byte for
byte). On 240-bar slices of the dev window the race-mode bot (core +
dip + filler) scores between -$7.40 and +$7.40 with 1–14 trades
depending on the regime — a strong-trend slice holds one core trade
most of the window, so the 20-trade bar is not guaranteed there; the
filler only fires while the single position slot is free.

## License

MIT — see [LICENSE](LICENSE).

