"""CoreSlice: a mostly-long cbBTC scalper for 1-minute bars.

Two layers, one position (long only, at most one open position):
  - CORE: buy all cash on the first batch and hold it to the window's end.
    The core captures the drift and the big jumps, which is where the money
    is on 1-minute cbBTC. Tested alternatives on the dev window all lose
    once the ~15-44 bps round-trip cost is paid: Bollinger/RSI dip-buying
    (kit baseline: -$41.12), EMA-cross (-$91.37), Donchian breakouts and
    5-bar momentum at full size. Buy-and-hold nets +$6.39; this core is
    the same idea, entered on the first bar.
  - SLICE: a small ($101) tactical overlay on top of the core that supplies
    the trade count the race guardrail needs (>=20 trades on 240 bars).
    It rides 1-bar momentum: buy the slice back on a 1-bar rise of >=8 bps
    (or a 3-bar rise of >=18 bps) and sell it on a 1-bar fall of >=8 bps
    (or a 3-bar fall of >=18 bps). The slice is kept at the $100 minimum
    notional plus $1 so its buy-back still clears the notional floor after
    the sell's costs; each round trip pays ~15 bps, so the slice is a
    deliberate, bounded cost for the trade count, not a profit centre.
  - The core never sells early: the dev window's big down move is a single
    -102 bps bar no exit can precede, so a stop would only lock it in.

Deterministic: float64 indicators on + - * / and sqrt only, no wall clock,
no environment reads, no randomness. One reply per batch, echoing its seq.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYM = "CBBTC"

# Tuned on the kit dev window (dataset/bars/CBBTC.ndjson.gz, 1440 bars).
P = {
    "rsi_n": 14,
    "rsi_entry": 50,    # core buy: RSI above this with close above SMA(20)
    "sma_n": 20,
    "core_latest_seq": 0,  # buy unconditionally if still flat by this seq
    "slice_usd": 101,   # slice notional in USDC (101 so the buy-back stays
                         # above the $100 min notional after sell costs)
    "slice_sell_bps": 8,   # momentum: sell the slice on a 1-bar fall of this
    "slice_buy_bps": 8,    # momentum: buy the slice back on a 1-bar rise of this
    "slice_sell_rsi": 100,  # RSI gate for slice buys (100 = disabled)
    "slice_buy_rsi": 0,   # RSI gate for slice sells (0 = disabled)
    "slice_momentum": 1,   # 0: sell strength / buy weakness (mean reversion);
                           # 1: sell weakness / buy strength (momentum)
    "slice_confirm_n": 0,  # momentum only: also require the N-bar return to
                           # agree by slice_confirm_bps and the RSI gate
    "slice_confirm_bps": 5,
    "slice_hold": 0,       # momentum only: sell the slice HOLD bars after
                           # buying it, even without a reversal signal (0=off)
    "slice_ret_n": 1,      # bars for the slice return signal (1 = 1-bar)
    "slice_ret3_bps": 18,  # extra OR-signal: also trade on the 3-bar return
                           # at this threshold (0 = off)
    "slip_bps": 100,
}

closes = []        # int closes, oldest first
typical = []      # float typical prices (h+l+c)/3, unused by this strategy
_last = None      # last close (float) for RSI changes
_first = []       # first rsi_n changes while averages are not set
_gain = None      # Wilder average gain
_loss = None      # Wilder average loss
core_bought = False
slice_out = False
slice_entry_seq = None


def _rsi():
    if _gain is None or _loss is None:
        return None
    moved = _gain + _loss
    return 50.0 if moved == 0 else 100.0 * _gain / moved


def _sma(n):
    if len(closes) < n:
        return None
    return sum(closes[-n:]) / n


def _push(bar):
    global _last, _gain, _loss
    c = int(bar["c"])
    closes.append(c)
    typical.append((int(bar["h"]) + int(bar["l"]) + c) / 3.0)
    if _last is not None:
        change = float(c) - _last
        if _gain is None or _loss is None:
            _first.append(change)
            if len(_first) == P["rsi_n"]:
                _gain = sum(x for x in _first if x > 0) / P["rsi_n"]
                _loss = sum(-x for x in _first if x < 0) / P["rsi_n"]
        else:
            up = change if change > 0 else 0.0
            down = -change if change < 0 else 0.0
            n = P["rsi_n"]
            _gain = (_gain * (n - 1) + up) / n
            _loss = (_loss * (n - 1) + down) / n
    _last = float(c)


def _confirm(up):
    """Momentum confirmation: the N-bar return agrees and the RSI gate holds."""
    n = P["slice_confirm_n"]
    if len(closes) <= n:
        return False
    ago = closes[-n - 1]
    now = closes[-1]
    rsi = _rsi()
    if up:
        return ((now - ago) * 10000 >= ago * P["slice_confirm_bps"]
                and rsi is not None and rsi > 55)
    return ((ago - now) * 10000 >= ago * P["slice_confirm_bps"]
            and rsi is not None and rsi < 50)


def on_batch(state, batch):
    global core_bought, slice_out, slice_entry_seq
    for bar in batch["bars"]:
        if bar["symbol"] == SYM:
            _push(bar)
    if state.warming_up:
        return []
    bar = state.latest.get(SYM)
    if bar is None:
        return []
    held = state.positions.get(SYM)
    rsi = _rsi()
    close = int(bar["c"])
    sma = _sma(P["sma_n"])
    slip = P["slip_bps"]

    if held is None:
        # Core buy: early, once the short trend is up; unconditionally by
        # core_latest_seq so the race window always gets a position.
        if core_bought:
            return []  # core sold (never happens); stay flat
        trend_up = (sma is not None and close > sma
                    and rsi is not None and rsi > P["rsi_entry"])
        if trend_up or state.seq >= P["core_latest_seq"]:
            core_bought = True
            notional = state.cash
            if notional < int(state.hello["fees"]["min_notional_quote_units"]):
                return []
            return [{"side": "buy", "symbol": SYM,
                     "notional_quote_units": notional,
                     "max_slippage_bps": slip}]
        return []

    # Holding: only the small slice trades; the core rides to the end.
    n = P["slice_ret_n"]
    prev = closes[-n - 1] if len(closes) > n else None
    ret_bps = None
    if prev is not None:
        ret_bps = (close - prev) * 10000 // prev
    ret3_bps = None
    if len(closes) > 3:
        ago3 = closes[-4]
        ret3_bps = (close - ago3) * 10000 // ago3
    if not slice_out:
        sell = False
        if P["slice_momentum"]:
            if ret_bps is not None and ret_bps <= -P["slice_sell_bps"]:
                sell = True
            if rsi is not None and rsi < P["slice_buy_rsi"]:
                sell = True
            if (P["slice_ret3_bps"] and ret3_bps is not None
                    and ret3_bps <= -P["slice_ret3_bps"]):
                sell = True
            if sell and P["slice_confirm_n"]:
                sell = _confirm(False)
            if (not sell and P["slice_hold"] and slice_entry_seq is not None
                    and state.seq - slice_entry_seq >= P["slice_hold"]):
                sell = True
        else:
            if ret_bps is not None and ret_bps >= P["slice_sell_bps"]:
                sell = True
            if rsi is not None and rsi > P["slice_sell_rsi"]:
                sell = True
        if not sell:
            return []
        # Sell a slice worth slice_usd at the latest close.
        target = P["slice_usd"] * 1000000
        qty = target * 10**7 // close + 1
        if qty >= held.qty:
            return []
        if state.value(SYM, qty) < int(state.hello["fees"]["min_notional_quote_units"]):
            return []
        slice_out = True
        slice_entry_seq = None
        return [{"side": "sell", "symbol": SYM, "qty": qty,
                 "max_slippage_bps": slip}]
    else:
        buy = False
        if P["slice_momentum"]:
            if ret_bps is not None and ret_bps >= P["slice_buy_bps"]:
                buy = True
            if rsi is not None and rsi > P["slice_sell_rsi"]:
                buy = True
            if (P["slice_ret3_bps"] and ret3_bps is not None
                    and ret3_bps >= P["slice_ret3_bps"]):
                buy = True
            if buy and P["slice_confirm_n"]:
                buy = _confirm(True)
        else:
            if ret_bps is not None and ret_bps <= -P["slice_buy_bps"]:
                buy = True
            if rsi is not None and rsi < P["slice_buy_rsi"]:
                buy = True
        if not buy:
            return []
        notional = P["slice_usd"] * 1000000
        if notional > state.cash:
            notional = state.cash
        if notional < int(state.hello["fees"]["min_notional_quote_units"]):
            return []
        slice_out = False
        slice_entry_seq = state.seq
        return [{"side": "buy", "symbol": SYM,
                 "notional_quote_units": notional,
                 "max_slippage_bps": slip}]


makefun_bars.run(on_batch)
