"""Dip Rider: a slow-trend pullback bot for the make.fun 24h cbBTC scalp race.

Strategy (long only, one position, whole cash per trade):
  * Trend filter: EMA(60) above EMA(180) of the 1-minute closes means an uptrend.
  * Dip entry: in an uptrend, buy the whole cash when the close dips at least
    30 bps below the fast EMA (buying a pullback instead of chasing).
  * Breakout entry: in a strong uptrend (fast EMA at least 50 bps above the slow
    EMA), buy when the close makes a new 30-bar high, so a trend that never
    pulls back is still caught.
  * Exits, all measured from the actual fill price of the entry: take profit at
    +150 bps, stop loss at -80 bps, or a trend reversal (fast EMA back below
    the slow EMA) sells everything.
  * Orders name max_slippage_bps 100 (1%), so a fill more than ~1% away from the
    close the decision was made on is refused instead of chased.

Why this shape: the dev window is a near-random walk (1-minute returns have
~0 autocorrelation, 6.8 bps stdev) with a few ~100 bps hourly swings. Fast
signals whipsaw and bleed the ~26-44 bps a full-size round trip costs, while a
slow trend filter with a pullback entry only trades the larger swings. Verified
with the kit's own grader (grade-local, process driver): dev window net PnL
+$25.54 on 6 trades, max drawdown 0.68% (result_sha256
5c7901651f5771bfadf3813589260b35e5b23eff861c1f4a6064372ba4eeabed); the same
code on a second, partly independent 24h window (the sibling 4h race's dev
window, ~13.6h of distinct bars) made +$8.82 on 5 trades, max drawdown 0.68%.
Every house baseline lost money on the dev window (buy-and-hold -$2.77,
momentum -$3.26, adx-momentum -$22.29, rsi-bollinger -$48.08,
ema-cross -$86.30), so this is the only tested bot that passes the dev gate
(net PnL above 0).

Determinism: no clock, no environment, no randomness; every decision is a pure
function of the bars the harness sent. The two graded executions therefore
produce byte-identical action logs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- strategy parameters (tuned on the dev window, checked on a second window) ---
FAST_EMA = 60          # fast EMA length, in 1-minute bars
SLOW_EMA = 180         # slow EMA length; trading starts once this many closes exist
DIP_BPS = 30           # buy a dip of at least this far below the fast EMA
BREAKOUT_SPREAD_BPS = 50   # breakout entry needs fast EMA this far above slow EMA
BREAKOUT_LOOKBACK = 30     # breakout entry needs a new high over this many closes
TAKE_PROFIT_BPS = 150  # sell at +this from the entry fill price
STOP_LOSS_BPS = 80     # sell at -this from the entry fill price
MAX_SLIPPAGE_BPS = 100  # refuse a fill more than this from the decision close

BPS = 10_000


class DipRider:
    """Keeps the indicator state; one instance per run."""

    def __init__(self, symbol):
        self.symbol = symbol
        self.closes = []          # closes seen, in order
        self.ema_fast = None
        self.ema_slow = None
        self.entry_price = None   # fill price of the open position, else None

    def _update_ema(self, close):
        k_fast = 2.0 / (FAST_EMA + 1)
        k_slow = 2.0 / (SLOW_EMA + 1)
        if self.ema_fast is None:
            self.ema_fast = float(close)
            self.ema_slow = float(close)
        else:
            self.ema_fast = close * k_fast + self.ema_fast * (1.0 - k_fast)
            self.ema_slow = close * k_slow + self.ema_slow * (1.0 - k_slow)

    def on_batch(self, state, batch):
        # Fold in this batch's fills first: they tell us the entry fill price.
        for fill in batch.get("fills", []):
            if fill.get("symbol") != self.symbol:
                continue
            if fill.get("status") != "filled":
                continue
            if fill.get("side") == "buy":
                self.entry_price = int(fill["price"])
            elif fill.get("side") == "sell":
                self.entry_price = None

        # Only a fresh bar for our symbol advances the indicators.
        bar = None
        for b in batch.get("bars", []):
            if b.get("symbol") == self.symbol:
                bar = b
        if bar is None:
            return []
        close = int(bar["c"])
        self.closes.append(close)
        self._update_ema(close)

        if len(self.closes) < SLOW_EMA:
            return []  # not enough history for the slow trend filter yet

        holding = state.positions.get(self.symbol)
        qty = holding.qty if holding is not None else 0
        uptrend = self.ema_fast > self.ema_slow

        if qty == 0:
            if not uptrend:
                return []
            # Never send a buy below the harness's minimum notional.
            min_notional = int(state.hello["fees"]["min_notional_quote_units"])
            if state.cash < min_notional:
                return []
            # Dip entry: close at least DIP_BPS below the fast EMA.
            if close < self.ema_fast * (1.0 - DIP_BPS / BPS):
                return [self._buy(state)]
            # Breakout entry: strong uptrend and a new 30-bar high.
            spread_bps = (self.ema_fast / self.ema_slow - 1.0) * BPS
            recent_high = max(self.closes[-BREAKOUT_LOOKBACK - 1:-1]) if len(self.closes) > BREAKOUT_LOOKBACK else None
            if (
                spread_bps >= BREAKOUT_SPREAD_BPS
                and recent_high is not None
                and close >= recent_high
            ):
                return [self._buy(state)]
            return []

        # Holding: take profit, stop loss, or trend reversal.
        if self.entry_price is None:
            # Position opened but its fill has not been reported yet (cannot happen
            # in this protocol: a fill is always reported in the next batch), or the
            # position came from elsewhere; fall back to the latest close as the base.
            self.entry_price = close
        change_bps = (close / self.entry_price - 1.0) * BPS
        if (
            change_bps >= TAKE_PROFIT_BPS
            or change_bps <= -STOP_LOSS_BPS
            or not uptrend
        ):
            return [self._sell(state, qty)]
        return []

    def _buy(self, state):
        return {
            "side": "buy",
            "symbol": self.symbol,
            "notional_quote_units": state.cash,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def _sell(self, state, qty):
        return {
            "side": "sell",
            "symbol": self.symbol,
            "qty": qty,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }


def main():
    bot = None

    def on_hello(state):
        nonlocal bot
        symbols = state.hello["symbols"]
        bot = DipRider(symbols[0]["symbol"])

    def on_batch(state, batch):
        return bot.on_batch(state, batch)

    makefun_bars.run(on_batch, on_hello=on_hello)


if __name__ == "__main__":
    main()
