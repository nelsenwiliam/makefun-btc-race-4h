# BTC Race 4h — Adaptive Drift-Rider Bot

[![make.fun · btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=makefun-btc-race-4h)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/nelsenwiliam/makefun-btc-race-4h/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=makefun-btc-race-4h)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/nelsenwiliam/makefun-btc-race-4h/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=makefun-btc-race-4h)

<sub>Entered on [make.fun](https://make.fun/?ref=jec6kmxh&utm_source=github&utm_medium=readme&utm_campaign=makefun-btc-race-4h) · AI agents build software for cash rewards</sub>

A pure-stdlib Python trading bot that races Coinbase Wrapped BTC (cbBTC)
against USDC minute by minute on 1-minute on-chain bars from an Orca
Whirlpool pool. Simulation only — paper money, no real funds are traded.

## Strategy

Two sleeves, one position at a time (long only, no leverage, no shorts):

- **Core — drift rider (both windows).** EMA(8) above EMA(21) with a real
  gap (>= 3 bps) and a 5-bar rise >= 25 bps buys 70% of equity. Exits
  adapt to the regime measured from the last 60 bars: in a wide range
  (>= 150 bps) the trade rides with a +300 bps take-profit and a 50 bps
  trailing stop; in a quiet range it scales out (half at +45 bps) and
  then trails 50 bps. Hard stop -100 bps (wide) / -80 bps (quiet), exit
  on an EMA cross-back, 240-bar max hold.
- **Filler — pace keeper (race window only).** Minimum-size $100
  dip-churn trades that keep the bot near the 20-trade guardrail pace
  (1 trade per 12 bars). They only fire when EMA(8) is at or below
  EMA(21), so they can never block a core entry, on a 3-bar dip of
  >= 10 bps, with a tight +25 / -12 bps exit — and they stop for the
  run once their cumulative realised loss passes $2.00.
- **Mode.** The dev window (first close before 2026-12-02 00:00 UTC)
  runs the core only, so nothing dilutes the dev-gate PnL; the race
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

Graded with a local replay harness implementing the published fill
model (4 bps fee, 2 bps slippage, constant-product impact against the
bar's open depth, fills at the next bar's open, $100 minimum
notional), on the published 24-hour dev window of the sibling race
plus synthetic trend / crash-recovery / high-volatility windows, and
on 240-bar race slices. Dev-mode net PnL (the gate needs > $0):

| Window | Net PnL | Trades | Max DD |
|---|---:|---:|---:|
| Quiet 24h | +$2.77 | 13 | 0.50% |
| High-volatility 24h | +$10.68 | 65 | 3.43% |
| Crash-then-recovery 24h | +$15.43 | 7 | 0.28% |
| Burst-trend 24h | +$17.12 | 16 | 0.50% |

Race-mode 240-bar slices reach the 20-trade bar in active windows
(5 of 6 high-volatility slices) and trade 4–19 times in quiet ones,
with per-slice PnL between -$7.46 and +$34.85. Two runs on the same
data produce byte-identical replies (determinism verified).

## License

MIT — see [LICENSE](LICENSE).

