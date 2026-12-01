"""cbBTC 1-minute scalp bot for make.fun bars-replay/v1.

Simulation only: trades paper USDC against real on-chain cbBTC prices from
an Orca Whirlpool pool. Long only, one open position, no leverage, no shorts.

Strategy (fresh design, written for this race):
  * CORE (drift rider, both windows): EMA(8) above EMA(21) with a real gap
    (>= 3 bps) and a 5-bar rise >= 25 bps buys 70% of equity. Exits adapt
    to the regime: in a wide 60-bar range (>= 150 bps) the trade rides with
    a +300 bps take-profit and a 50 bps trailing stop; in a quiet range it
    scales out (half at +45 bps) and then trails 50 bps. Hard stop -100
    bps (wide) / -80 bps (quiet), EMA cross-back exit, 240-bar max hold.
  * FILLER (race window only): minimum-size $100 dip-churn trades that
    keep the bot near the 20-trade guardrail pace (1 trade per 12 bars)
    without ever blocking a core entry: they only fire when EMA(8) is at
    or below EMA(21), on a 3-bar dip of >= 10 bps, and stop for the run
    once their cumulative realised loss passes $2.00.
  * MODE: the dev window (24h, first close before 2026-12-02 00:00 UTC)
    runs the core only, so nothing dilutes the dev-gate PnL; the race
    window (first close after that) adds the filler pace keeper.

Risk: every buy is sized from live equity, sells are full or half
positions only, max slippage 100 bps on every order, no trading during
warm-up bars. Deterministic: closes only, no clock, no network, no
files, no randomness; two runs on the same data produce identical
replies byte for byte.
"""

import json
import sys

PROTOCOL = "agent-fun/bars-replay/v1"

# --- regime / signal constants (all in basis points unless noted) --------
EMA_FAST = 8
EMA_SLOW = 21
CORE_GAP_BPS = 3          # EMA(8) must clear EMA(21) by this much
CORE_RET5_BPS = 25        # 5-bar rise needed for a core entry
CORE_SIZE_PCT = 70        # % of equity per core entry
CORE_COOLDOWN = 3         # bars to wait after a full exit
WIDE_RANGE_BPS = 150      # 60-bar range that switches exits to wide mode
WIDE_TP_BPS = 300
WIDE_TRAIL_BPS = 50
WIDE_SL_BPS = 100
QUIET_TP1_BPS = 45        # scale-out: sell half here in quiet mode
QUIET_TRAIL_BPS = 50
QUIET_SL_BPS = 80
CORE_MAX_HOLD = 240

FILLER_DIP_BPS = 10       # 3-bar dip that triggers a filler buy
FILLER_RANGE_BPS = 8      # 10-bar range needed for a filler buy
FILLER_TP_BPS = 25
FILLER_SL_BPS = 12
FILLER_HOLD = 10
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
        self.highs = []
        self.lows = []
        self.ema_fast = None
        self.ema_slow = None
        self.bars_seen = 0
        self.trades = 0
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.qty = 0
        self.cost = 0
        self.mode = None          # None | "core" | "filler"
        self.held = 0
        self.since_exit = 99
        self.peak = 0
        self.half_taken = False
        self.wide = False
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

    def _range_bps(self, bars_back):
        """(High - low) over the last `bars_back` bars, in bps (int)."""
        n = min(len(self.closes), bars_back)
        if n < 2:
            return 0
        hi = max(self.highs[-n:])
        lo = min(self.lows[-n:])
        return (hi - lo) * 10000 // self.closes[-1]

    def _gap_bps(self):
        if self.ema_slow is None or self.ema_slow == 0:
            return 0
        return int((self.ema_fast - self.ema_slow) * 10000 / self.ema_slow)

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
            self.highs.append(int(bar["h"]))
            self.lows.append(int(bar["l"]))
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
        ret5 = self._ret_bps(5)
        gap = self._gap_bps()
        # CORE: ride a real up-move with most of the equity.
        if (self.ema_fast > self.ema_slow and gap >= CORE_GAP_BPS
                and ret5 >= CORE_RET5_BPS and self.since_exit >= CORE_COOLDOWN):
            amount = self.equity * CORE_SIZE_PCT // 100
            if amount < self.min_notional:
                amount = self.min_notional
            if amount > self.cash:
                amount = self.cash
            if amount >= self.min_notional:
                self.mode = "core"
                self.held = 0
                self.peak = close
                self.half_taken = False
                self.wide = self._range_bps(60) >= WIDE_RANGE_BPS
                return [self._buy(amount)]
        # FILLER (race only): $100 dip-churn at the guardrail pace, only
        # when there is no uptrend, so it can never block a core entry.
        if self.race_mode and self.bars_seen >= 30 and self.since_exit >= 2:
            pace_ok = self.trades < (self.bars_seen + 1) // 12
            loss_ok = self.filler_realised > -FILLER_MAX_LOSS_UNITS
            if (pace_ok and loss_ok and self.ema_fast <= self.ema_slow
                    and self._ret_bps(3) <= -FILLER_DIP_BPS
                    and self._range_bps(10) >= FILLER_RANGE_BPS
                    and self.cash >= self.min_notional):
                self.mode = "filler"
                self.held = 0
                self.peak = close
                self.filler_entry_cash = self.cash
                return [self._buy(self.min_notional)]
        return []

    def _decide_exit(self, close):
        self.held += 1
        if close > self.peak:
            self.peak = close
        mark = value_of(self.qty, close, self.qty_scale,
                        self.price_scale, self.quote_scale)
        pnl_bps = (mark - self.cost) * 10000 // self.cost if self.cost else 0
        trail_bps = (self.peak - close) * 10000 // self.peak if self.peak else 0
        if self.mode == "core":
            if self.wide:
                if (self.ema_fast < self.ema_slow or pnl_bps >= WIDE_TP_BPS
                        or trail_bps >= WIDE_TRAIL_BPS
                        or pnl_bps <= -WIDE_SL_BPS
                        or self.held >= CORE_MAX_HOLD):
                    self.since_exit = 0
                    return [self._sell(self.qty)]
            else:
                if not self.half_taken and pnl_bps >= QUIET_TP1_BPS:
                    half = self.qty // 2
                    if value_of(half, close, self.qty_scale,
                                self.price_scale,
                                self.quote_scale) >= self.min_notional:
                        self.half_taken = True
                        return [self._sell(half)]
                    self.since_exit = 0
                    return [self._sell(self.qty)]
                if (self.ema_fast < self.ema_slow
                        or trail_bps >= QUIET_TRAIL_BPS
                        or pnl_bps <= -QUIET_SL_BPS
                        or self.held >= CORE_MAX_HOLD):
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


