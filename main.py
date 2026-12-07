"""BTC Ledger bot: conservative multi-signal trading with drawdown control.

Reads 15-minute candles (ETH/SOL/RAY, quoted in pBTC) on stdin, one JSON line
each, and answers each with exactly one JSON decision line.

Design (see STRATEGY.md):
- Two entry signals, both validated on the practice window:
  * Momentum: the asset rose strongly over the last few candles (short-horizon
    momentum persists ~1-2 hours in these series).
  * Mean reversion: the asset fell hard over the last ~4 hours (oversold
    bounces follow sharp multi-hour drops).
- Exits: take-profit from the fill price, trailing stop below the peak since
  entry, or a time stop — never a lagging crossover exit.
- A portfolio drawdown guard sells everything when equity falls a set
  fraction below its peak.
- An exact internal ledger (balance, quantities, pending fills) mirrors the
  house engine, so orders are only sent when they can fill.
- Pure deterministic arithmetic: no randomness, no clock, no network.
  Floats are used only for price ratios; every operation order is fixed.
"""

import json
import sys

STEP_MS = 15 * 60_000
PBTC = 10**12

# --- Tuned parameters (see STRATEGY.md for the tuning procedure) ---
PARAMS = {
    "mom_n": 4,         # momentum lookback, in candles
    "mom_thr": 0.010,   # enter momentum when past mom_n return >= this
    "mr_m": 16,         # mean-reversion lookback, in candles
    "mr_thr": 0.015,    # enter mean-reversion when past mr_m return <= -this
    "use_mom": True,
    "use_mr": False,
    "long": 0,          # long EMA period for the momentum regime filter (0 = off)
    "tp": 1.0,          # take profit: exit when price >= fill * (1 + tp) (1.0 = off)
    "stop": 1.0,        # trailing stop: exit when price < peak * (1 - stop) (1.0 = off)
    "max_hold": 12,     # time stop: exit after this many candles held
    "rev_thr": 0.0,     # momentum-reversal exit: past 4-candle return <= -this (0 = off)
    "buy_pct": 35,      # buy size, % of total holdings
    "max_pos": 2,       # max simultaneous positions (0 = no cap)
    "guard": 0.02,      # drawdown guard: sell all if equity < peak*(1-guard)
    "cooldown": 2,      # candles to wait after an exit before re-entering
    "hist": 32,         # closes kept per asset
}


def _after_fee(x):
    return x * 9970 // 10000


class AssetState:
    __slots__ = ("closes", "ema_l", "n", "peak", "cooldown",
                 "pending", "entry_open", "held_n")

    def __init__(self):
        self.closes = []
        self.ema_l = None
        self.n = 0
        self.peak = 0.0       # highest close since entry (0 = not holding)
        self.cooldown = 0
        self.pending = None   # (side, amount, t) amount: buy=spend pBTC, sell=qty
        self.entry_open = 0.0
        self.held_n = 0


class Bot:
    def __init__(self, params=None):
        p = dict(PARAMS)
        if params:
            p.update(params)
        self.p = p
        self.balance = PBTC
        self.qty = {"ETH": 0, "SOL": 0, "RAY": 0}
        self.latest = {}
        self.assets = {a: AssetState() for a in self.qty}
        self.peak_equity = PBTC
        self.al = 2.0 / (p["long"] + 1.0) if p["long"] else 0.0

    def equity(self):
        e = self.balance
        for a, q in self.qty.items():
            if q and a in self.latest:
                e += q * self.latest[a] // PBTC
        return e

    def _settle_pending(self, asset, t, open_):
        """Fill or reject this asset's pending order at this candle's open."""
        st = self.assets[asset]
        pend = st.pending
        if pend is None:
            return
        side, amount, pt = pend
        if t != pt + STEP_MS:
            # No candle at the next step (or later): the order was rejected.
            st.pending = None
            return
        st.pending = None
        if side == "buy":
            q = _after_fee(amount) * PBTC // open_
            if q:
                self.balance -= amount
                self.qty[asset] += q
                st.peak = float(open_)
                st.entry_open = float(open_)
                st.held_n = 0
        else:
            gross = amount * open_ // PBTC
            self.balance += _after_fee(gross)
            self.qty[asset] -= amount
            st.peak = 0.0
            st.held_n = 0

    def decide(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return {"action": "hold"}
        if not isinstance(c, dict):
            return {"action": "hold"}
        asset = c.get("asset")
        t = c.get("t")
        open_ = c.get("open")
        close = c.get("close")
        if asset not in self.assets or type(t) is not int:
            return {"action": "hold"}
        if not (isinstance(open_, str) and open_.isdigit()
                and isinstance(close, str) and close.isdigit()):
            return {"action": "hold"}
        if len(open_) > 20 or len(close) > 20:
            return {"action": "hold"}
        o = int(open_)
        k = int(close)
        if o <= 0 or k <= 0:
            return {"action": "hold"}

        p = self.p
        st = self.assets[asset]
        self._settle_pending(asset, t, o)
        self.latest[asset] = k
        price = float(k)

        st.closes.append(price)
        if len(st.closes) > p["hist"]:
            st.closes.pop(0)
        if st.ema_l is None:
            st.ema_l = price
        elif p["long"]:
            st.ema_l += self.al * (price - st.ema_l)
        st.n += 1
        if st.cooldown > 0:
            st.cooldown -= 1

        holding = self.qty[asset] > 0
        if holding:
            st.held_n += 1
            if price > st.peak:
                st.peak = price

        # --- equity / drawdown guard ---
        eq = self.equity()
        if eq > self.peak_equity:
            self.peak_equity = eq
        guard_hit = p["guard"] < 1.0 and eq < self.peak_equity * (1.0 - p["guard"])

        if st.pending is not None:
            return {"action": "hold"}

        # --- exits ---
        if holding:
            take_profit = p["tp"] < 1.0 and st.entry_open > 0.0 and price >= st.entry_open * (1.0 + p["tp"])
            stopped = p["stop"] < 1.0 and st.peak > 0.0 and price < st.peak * (1.0 - p["stop"])
            timed_out = p["max_hold"] > 0 and st.held_n >= p["max_hold"]
            reversed_ = False
            if p["rev_thr"] > 0.0 and len(st.closes) > 4:
                reversed_ = st.closes[-1] / st.closes[-5] - 1.0 <= -p["rev_thr"]
            if guard_hit or take_profit or stopped or timed_out or reversed_:
                st.cooldown = p["cooldown"]
                st.peak = 0.0
                st.pending = ("sell", self.qty[asset], t)
                return {"action": "sell", "pct": 100}
            return {"action": "hold"}

        # --- entries ---
        if guard_hit or st.cooldown > 0:
            return {"action": "hold"}
        cs = st.closes
        mom_ok = False
        if p["use_mom"] and len(cs) > p["mom_n"]:
            mom_ok = cs[-1] / cs[-1 - p["mom_n"]] - 1.0 >= p["mom_thr"]
            if mom_ok and p["long"] and price <= st.ema_l:
                mom_ok = False
        mr_ok = False
        if p["use_mr"] and len(cs) > p["mr_m"]:
            mr_ok = cs[-1] / cs[-1 - p["mr_m"]] - 1.0 <= -p["mr_thr"]
        if not (mom_ok or mr_ok):
            return {"action": "hold"}
        if p["max_pos"] > 0:
            open_pos = sum(1 for a in self.qty
                           if self.qty[a] > 0 or (self.assets[a].pending is not None and self.assets[a].pending[0] == "buy"))
            if open_pos >= p["max_pos"]:
                return {"action": "hold"}
        pct = p["buy_pct"]
        # Only send what the BTC balance can actually cover.
        pending_buys = sum(
            astate.pending[1] for astate in self.assets.values()
            if astate.pending is not None and astate.pending[0] == "buy")
        afford = (self.balance - pending_buys) * 100 // eq if eq > 0 else 0
        if afford < 20:
            return {"action": "hold"}
        if pct > afford:
            pct = afford
        st.pending = ("buy", eq * pct // 100, t)
        return {"action": "buy", "pct": pct}


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
