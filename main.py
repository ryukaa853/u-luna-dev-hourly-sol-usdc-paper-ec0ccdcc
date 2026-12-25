"""Hourly SOL-universe paper bot: dip-reversion core + trend sleeve, cash otherwise.

Design notes (written for the solana-bars-1h replay: 7 symbols, hourly bars,
orders decided on a close fill at the next open, ~15 bps/side fee+slippage
plus pool impact, 25% max weight per symbol, long only):

* Hourly crypto returns in the dev window mean-revert far more than they
  trend (12h momentum correlates about -0.26 with the next 12h). So the
  core sleeve buys *washouts*: assets down >= 3% over 12h, sized by dip
  depth and inverse volatility, held for a +4% bounce, a -6% stop, a
  trailing give-back, or a 16h time exit -- whichever comes first.
* A trend sleeve only arms when the median symbol is actually rising
  (median 12h return > +1%): then the top-3 by 6h/12h momentum get
  near-cap weight, so a genuinely rising final window is not watched
  from cash while buy-and-hold runs away.
* Everything else sits in cash. In a falling window that alone beats
  buy-and-hold; the dip sleeve is there to add positive PnL on bounces
  rather than merely lose less.
* Entries are checked every 8 bars with a no-trade band, so turnover
  (and the ~30-50 bps round-trip cost) stays low. A late activity guard
  opens small positions if the trade count is still short of the
  competition's 8-trade minimum late in the window.

Deterministic: no clock, no randomness, no network, stdlib only.
"""

import math
import os
import statistics
import sys

# --- parameters (chosen on rolling 72h windows of the dev set, not one window)
DIP_MIN = 0.03          # 12h drop that qualifies as a washout
DIP_BASE_W = 0.20        # weight at the qualifying dip
DIP_W_PER = 3.0          # extra weight per unit of extra dip depth
TREND_REGIME_MIN = 0.01  # median 12h return that arms the trend sleeve
TREND_MOM_MIN = 0.008    # 6h/12h momentum a trend candidate needs
TREND_W = 0.22
TREND_N = 3
MAX_POSITIONS = 5
MAX_WEIGHT = 0.24        # stay a touch under the 25% cap
GROSS_MAX = 0.98
TAKE_PROFIT = 0.04
STOP = -0.06
TRAIL_ARM = 0.02         # peak gain that arms the trailing exit
TRAIL_GIVE = 0.022       # give-back from peak that exits
TIME_EXIT = 16           # bars
GUARD_SEQ = 48           # activity guard starts checking here
GUARD_W = 0.06
REBAL_EVERY = 8
RECOVERY_EXIT = True
BAND = 0.04              # no-trade band, fraction of equity


def _mom(closes, h):
    if len(closes) < 2:
        return 0.0
    back = closes[-1 - h] if len(closes) > h else closes[0]
    return closes[-1] / back - 1.0 if back else 0.0


def _vol(closes):
    rets = [math.log(closes[i] / closes[i - 1])
            for i in range(max(1, len(closes) - 12), len(closes))
            if closes[i - 1] > 0 and closes[i] > 0]
    return statistics.pstdev(rets) if len(rets) > 1 else 0.008


class Bot:
    """Pure decision logic, separated from the wire protocol for testing.

    on_bar(seq, closes, values, cash, equity) -> [(side, symbol, amount)]
    closes: symbol -> list of closes so far (oldest first, current last)
    values: symbol -> current position value in USDC (0/absent if flat)
    amount: USDC notional for a buy, 1.0 (whole position) for a sell.
    """

    def __init__(self, symbols):
        self.symbols = list(symbols)
        self.entry = {}      # symbol -> {seq, price, peak, kind}
        self.cooldown = {}   # symbol -> seq until which re-entry is blocked
        self.trades = 0

    def on_bar(self, seq, closes, values, cash, equity):
        orders = []
        held = {s for s in self.symbols if values.get(s, 0.0) > 1.0}
        # Adopt any held position we have no record of (e.g. a rejected sell).
        for s in held:
            if s not in self.entry and closes.get(s):
                self.entry[s] = {"seq": seq, "price": closes[s][-1],
                                 "peak": 1.0, "kind": "dip"}
        for s in list(self.entry):
            if s not in held:
                del self.entry[s]

        # ---- exits, checked every bar
        sold = False
        for s in sorted(held):
            info = self.entry[s]
            ratio = closes[s][-1] / info["price"] if info["price"] else 1.0
            info["peak"] = max(info["peak"], ratio)
            age = seq - info["seq"]
            recovered = _mom(closes[s], 12) > -0.002 and ratio > 0.995
            if (ratio - 1.0 >= TAKE_PROFIT or ratio - 1.0 <= STOP
                    or age >= TIME_EXIT
                    or (info["peak"] - 1.0 >= TRAIL_ARM
                        and ratio < info["peak"] * (1.0 - TRAIL_GIVE))
                    or (RECOVERY_EXIT and info["kind"] == "dip" and age >= 6 and recovered)
                    or (info["kind"] == "guard" and age >= 14)):
                orders.append(("sell", s, 1.0))
                self.trades += 1
                self.cooldown[s] = seq + (2 if ratio > 1.0 else 5)
                del self.entry[s]
                sold = True
        if sold or seq < 2 or equity <= 0:
            return orders  # sell proceeds land next bar; buy then, not now

        # ---- activity guard: never finish short of the trade minimum
        if seq >= GUARD_SEQ and seq % REBAL_EVERY == 2 \
                and self.trades + len(held) < 9:
            scored = []
            for s in self.symbols:
                if s in held or not closes.get(s):
                    continue
                scored.append((max(-_mom(closes[s], 12),
                                   0.5 * _mom(closes[s], 6)
                                   + 0.5 * _mom(closes[s], 12)), s))
            for _, s in sorted(scored, reverse=True)[:4]:
                amt = min(GUARD_W * equity, cash)
                if amt < 10.0:
                    break
                orders.append(("buy", s, amt))
                cash -= amt
                self.trades += 1
                self.entry[s] = {"seq": seq, "price": closes[s][-1],
                                 "peak": 1.0, "kind": "guard"}
            return orders

        if seq % REBAL_EVERY != 2:
            return orders

        # ---- scores
        mom12 = {s: _mom(closes[s], 12) for s in self.symbols if closes.get(s)}
        if not mom12:
            return orders
        regime = statistics.median(mom12.values())
        targets = {}  # symbol -> (weight, kind)

        dips = sorted(((-mom12[s], s) for s in mom12
                       if -mom12[s] >= DIP_MIN), reverse=True)
        for dip, s in dips[:MAX_POSITIONS]:
            vol_tilt = min(1.3, max(0.7, 0.008 / max(_vol(closes[s]), 1e-6)))
            w = min(MAX_WEIGHT, (DIP_BASE_W + DIP_W_PER * (dip - DIP_MIN))
                    * vol_tilt)
            targets[s] = (w, "dip")

        if regime > TREND_REGIME_MIN:
            trend = sorted(
                ((0.5 * _mom(closes[s], 6) + 0.5 * mom12[s], s)
                 for s in mom12), reverse=True)
            for score, s in trend[:TREND_N]:
                if score >= TREND_MOM_MIN and s not in targets:
                    targets[s] = (TREND_W, "trend")

        # Holdings keep their place; new names fill the remaining slots.
        slots = MAX_POSITIONS - len(held)
        buys = []
        for s, (w, kind) in sorted(targets.items(),
                                   key=lambda kv: -kv[1][0]):
            if seq < self.cooldown.get(s, -1):
                continue
            cur_w = values.get(s, 0.0) / equity
            if s in held:
                # Add a tranche only if still washed out and underweight.
                if kind == "dip" and w - cur_w > 2 * BAND:
                    buys.append((s, w, kind))
            elif slots > 0:
                buys.append((s, w, kind))
                slots -= 1

        gross = sum(values.get(s, 0.0) for s in held) / equity
        for s, w, kind in buys:
            room = max(0.0, GROSS_MAX - gross)
            want = min(w - values.get(s, 0.0) / equity, room)
            amt = min(want * equity, cash)
            if amt < max(10.0, BAND * equity * 0.5):
                continue
            orders.append(("buy", s, amt))
            cash -= amt
            gross += amt / equity
            self.trades += 1
            if s not in self.entry:
                self.entry[s] = {"seq": seq, "price": closes[s][-1],
                                 "peak": 1.0, "kind": kind}
        return orders


def main():
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "vendor"))
    import makefun_bars

    bot = None
    closes = {}

    def on_hello(state):
        nonlocal bot
        bot = Bot([s["symbol"] for s in state.hello["symbols"]])
        for s in bot.symbols:
            closes[s] = []

    def on_batch(state, batch):
        if bot is None:
            on_hello(state)
        for bar in batch["bars"]:
            closes.setdefault(bar["symbol"], []).append(float(bar["c"]))
        if state.warming_up:
            return []
        values = {}
        for s in bot.symbols:
            pos = state.positions.get(s)
            values[s] = state.value(s, pos.qty) / 1e6 if pos else 0.0
        orders = bot.on_bar(state.seq, closes, values,
                            state.cash / 1e6, state.equity / 1e6)
        out = []
        for side, symbol, amount in orders:
            if side == "buy":
                room = state.weight_room(symbol)
                notional = min(int(amount * 1e6), room, state.cash)
                if notional >= 1_000_000:  # min notional: 1 USDC
                    out.append({"side": "buy", "symbol": symbol,
                                "notional_quote_units": notional,
                                "max_slippage_bps": 300})
            else:
                pos = state.positions.get(symbol)
                if pos and pos.qty > 0:
                    out.append({"side": "sell", "symbol": symbol,
                                "qty": pos.qty, "max_slippage_bps": 300})
        return out

    makefun_bars.run(on_batch, on_hello=on_hello)


if __name__ == "__main__":
    main()
