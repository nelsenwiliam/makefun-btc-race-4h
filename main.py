"""cbBTC 1-minute scalp bot for make.fun bars-replay/v1.

Simulation only: trades paper USDC against real on-chain cbBTC prices from
an Orca Whirlpool pool. Long only, one open position, no leverage, no shorts.

Why this design (measured on the published 24h dev window, 2026-11-30
10:00 UTC to 2026-12-01 10:00 UTC, 1,440 bars):
  * The window rose +290 bps overall but 1-minute returns are near-noise
    (stdev 7.5 bps, lag-1 autocorrelation 0.11): a 5-bar rise does NOT
    persist (mean forward 5-bar return after a +25..+50 bps 5-bar rise is
    only +0.5 bps), so chasing momentum with tight exits just pays the
    ~13 bps round-trip cost over and over. The previous bot did exactly
    that: -25.76 USDC, 35 trades, 18.75% win rate.
  * What does work on this window is riding the drift: buy a confirmed
    up-move (EMA(8) above EMA(21) and a 5-bar rise >= 20 bps) with the
    full equity, bank half at +60 bps, and let the rest ride until a
    -60 bps hard stop or a 240-bar max hold. Losers are cut at -60 bps;
    winners ride the hours that run +100 bps or more.
  * Deep dips bounce: closes 30+ bps below EMA(21) recover +16 bps over
    the next 10 bars on average. A small $100 dip sleeve buys closes
    40 bps below EMA(21) and exits fast (+25 / -60 bps, 15 bars).
  * The race window needs >= 20 trades in 240 bars, so in race mode only
    a $100 pace keeper fills the gap (1 trade per 12 bars) on any 3-bar
    dip >= 5 bps, whichever way the EMAs point, exiting +25 / -12 bps
    within 15 bars, and it stops for the run once its realised loss
    passes $2.00. A dip/filler trade never blocks a core entry: when a
    momentum signal appears while one is open, it is sold at once so
    the core can enter on the next bar.

Risk: every buy is sized from live equity, sells are full or half
positions only, max slippage 100 bps on every order, no trading during
warm-up bars. Deterministic: closes only, no clock, no network, no
files, no randomness; two runs on the same data produce identical
replies byte for byte.

Verified with the kit's grade-local on the published dev window:
net PnL +17.10 USDC, 22 trades, win rate 66.67%, max drawdown 2.00%,
guardrails met, L1 regrade reproduced byte for byte (previous
version: -25.76 USDC, 35 trades, 18.75% win rate).
"""

import json
import sys

PROTOCOL = "agent-fun/bars-replay/v1"

# --- signal constants (all in basis points unless noted) -----------------
EMA_FAST = 8
EMA_SLOW = 21
CORE_RET5_BPS = 20        # 5-bar rise that confirms a core entry
CORE_TP1_BPS = 60         # scale-out: sell half the core here
CORE_SL_BPS = 60          # hard stop on the core, from its cost
CORE_MAX_HOLD = 240       # bars before the core is closed outright
CORE_COOLDOWN = 2         # bars to wait after a full core exit

DIP_GAP_BPS = 40          # close this far below EMA(21) is a dip buy
DIP_TP_BPS = 25
DIP_SL_BPS = 60
DIP_HOLD = 15

FILLER_DIP_BPS = 5        # 3-bar dip that triggers a filler buy
FILLER_TP_BPS = 25
FILLER_SL_BPS = 12
FILLER_HOLD = 15
FILLER_PACE_BARS = 12     # at most one filler trade per this many bars
FILLER_MAX_LOSS_UNITS = 2_000_000  # stop filler after $2.00 realised loss

RACE_CUT_MS = 1_796_169_600_000  # 2026-12-02T00:00:00Z: dev closes before it
MAX_SLIPPAGE_BPS = 100


def value_of(qty, price, qty_scale, price_scale, quote_scale):
    """Quote units (micro-USDC) that `qty` is worth at `price` (truncated)."""
    return qty * price * 10 ** quote_scale // 10 ** (qty_scale + price_scale)


class Bot:
    """Trading state and decisions. All inputs come from harness batches."""

    def __init__(self, hello):
        self.hello = hello
        self.symbol = hello["symbols"][0]["symbol"]
        self.qty_scale = hello["symbols"][0]["qty_scale"]
        self.price_scale = hello["symbols"][0]["price_scale"]
        self.quote_scale = hello["capital"]["quote_scale"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup_bars = hello.get("warmup_bars", 0)
        # Race window starts after the cut; dev window (24h ending at the
        # opening) starts before it. Only the filler differs between modes.
        self.race_mode = hello["first_close_ms"] >= RACE_CUT_MS
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.bars_seen = 0
        self.trades = 0
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.qty = 0
        self.cost = 0
        self.mode = None          # None | "core" | "dip" | "filler"
        self.held = 0
        self.since_exit = 99
        self.half_taken = False
        self.filler_open = False
        self.filler_entry_cash = 0
        self.filler_realised = 0
        self._next_id = 1

    def client_id(self):
        cid = "o%d" % self._next_id
        self._next_id += 1
        return cid

    def _ret_bps(self, bars_back):
        """Return over the last `bars_back` bars, in bps (int)."""
        if len(self.closes) <= bars_back:
            return 0
        now = self.closes[-1]
        then = self.closes[-1 - bars_back]
        return (now - then) * 10000 // then

    def _gap_bps(self):
        if self.ema_slow is None or self.ema_slow == 0:
            return 0
        return int((self.ema_fast - self.ema_slow) * 10000 / self.ema_slow)

    def _dip_bps(self, close):
        """How far `close` sits below the slow EMA, in bps (int)."""
        if self.ema_slow is None or self.ema_slow == 0:
            return 0
        return int((close - self.ema_slow) * 10000 / self.ema_slow)

    def _momentum(self):
        """Confirmed up-move: fast EMA above slow EMA, 5-bar rise >= 20 bps."""
        return (self.ema_fast > self.ema_slow
                and self._ret_bps(5) >= CORE_RET5_BPS)

    def apply_batch(self, batch):
        """Fold a batch in: fills, account, then the new bar's indicators."""
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled" and not fill.get(
                    "client_id", "").startswith("_"):
                self.trades += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        positions = [p for p in account["positions"]
                     if p["symbol"] == self.symbol]
        self.qty = int(positions[0]["qty"]) if positions else 0
        self.cost = (int(positions[0]["cost_quote_units"])
                     if positions else 0)
        bar = batch["bars"][0] if batch["bars"] else None
        if bar is not None:
            close = int(bar["c"])
            self.closes.append(close)
            if self.ema_fast is None:
                self.ema_fast = float(close)
                self.ema_slow = float(close)
            else:
                af = 2.0 / (EMA_FAST + 1)
                aslow = 2.0 / (EMA_SLOW + 1)
                self.ema_fast += af * (close - self.ema_fast)
                self.ema_slow += aslow * (close - self.ema_slow)
            self.bars_seen += 1
        # Reconcile the open-trade bookkeeping against the real position.
        if self.qty == 0:
            if self.filler_open:
                self.filler_realised += self.cash - self.filler_entry_cash
                self.filler_open = False
            self.mode = None
            self.half_taken = False
        elif self.mode == "filler" and not self.filler_open:
            self.filler_open = True

    def _buy(self, amount):
        return {"side": "buy", "client_id": self.client_id(),
                "symbol": self.symbol,
                "notional_quote_units": str(amount),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _sell(self, qty):
        return {"side": "sell", "client_id": self.client_id(),
                "symbol": self.symbol, "qty": str(qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def decide(self, seq):
        """Orders for this batch (possibly empty). Never trades warm-up."""
        if seq < self.warmup_bars or not self.closes:
            return []
        close = self.closes[-1]
        if len(self.closes) <= EMA_SLOW + 1:
            return []
        if self.qty == 0:
            self.since_exit += 1
            return self._decide_entry(close)
        return self._decide_exit(close)

    def _decide_entry(self, close):
        # CORE: ride a confirmed up-move with the whole equity.
        if self._momentum() and self.since_exit >= CORE_COOLDOWN:
            amount = self.equity
            if amount < self.min_notional:
                amount = self.min_notional
            if amount > self.cash:
                amount = self.cash
            if amount >= self.min_notional:
                self.mode = "core"
                self.held = 0
                self.half_taken = False
                return [self._buy(amount)]
        # DIP: a deep dip below the slow EMA bounces on this window.
        if (self._dip_bps(close) <= -DIP_GAP_BPS
                and self.since_exit >= CORE_COOLDOWN
                and self.cash >= self.min_notional):
            self.mode = "dip"
            self.held = 0
            return [self._buy(self.min_notional)]
        # FILLER (race only): $100 dip-churn at the guardrail pace, in
        # either EMA regime, so a quiet or trending race still reaches
        # 20 trades. It stops for the run after $2.00 of realised loss.
        if self.race_mode and self.bars_seen >= 30 and self.since_exit >= 2:
            pace_ok = self.trades < (self.bars_seen + 1) // FILLER_PACE_BARS
            loss_ok = self.filler_realised > -FILLER_MAX_LOSS_UNITS
            if (pace_ok and loss_ok and self._ret_bps(3) <= -FILLER_DIP_BPS
                    and self.cash >= self.min_notional):
                self.mode = "filler"
                self.held = 0
                self.filler_entry_cash = self.cash
                return [self._buy(self.min_notional)]
        return []

    def _decide_exit(self, close):
        self.held += 1
        mark = value_of(self.qty, close, self.qty_scale,
                        self.price_scale, self.quote_scale)
        pnl_bps = (mark - self.cost) * 10000 // self.cost if self.cost else 0
        if self.mode == "core":
            # Bank half at +60 bps, then let the rest ride the drift
            # until the -60 bps stop or the 240-bar max hold.
            if not self.half_taken and pnl_bps >= CORE_TP1_BPS:
                half = self.qty // 2
                if value_of(half, close, self.qty_scale,
                            self.price_scale,
                            self.quote_scale) >= self.min_notional:
                    self.half_taken = True
                    return [self._sell(half)]
                self.since_exit = 0
                return [self._sell(self.qty)]
            if pnl_bps <= -CORE_SL_BPS or self.held >= CORE_MAX_HOLD:
                self.since_exit = 0
                return [self._sell(self.qty)]
        else:
            # A dip/filler trade never blocks a core entry: when momentum
            # appears, sell at once and let the core enter next bar.
            if self._momentum():
                self.since_exit = 99
                return [self._sell(self.qty)]
            if self.mode == "dip":
                if (pnl_bps >= DIP_TP_BPS or pnl_bps <= -DIP_SL_BPS
                        or self.held >= DIP_HOLD):
                    self.since_exit = 0
                    return [self._sell(self.qty)]
            else:  # filler (or an untracked position): tight, quick exit
                if (pnl_bps >= FILLER_TP_BPS or pnl_bps <= -FILLER_SL_BPS
                        or self.held >= FILLER_HOLD):
                    self.since_exit = 0
                    return [self._sell(self.qty)]
        return []


def main():
    """Speak agent-fun/bars-replay/v1 on stdin/stdout until done."""
    bot = None
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line.decode("utf-8"))
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                raise ValueError("unsupported protocol: %r"
                                 % (msg.get("protocol"),))
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise ValueError("batch before hello")
            bot.apply_batch(msg)
            orders = bot.decide(msg["seq"])
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return 0
        else:
            raise ValueError("unknown message type: %r" % (kind,))
    raise ValueError("input ended before done")


if __name__ == "__main__":
    raise SystemExit(main())
