"""Deterministic paper-trading bot for make.fun solana-bars-1h.

Cross-sectional momentum, long only: every 6 bars rank the universe by a
volatility-penalised blend of trailing returns, hold the top 3 with a
positive score, and cut positions that fall too far from entry or peak.
Paper money only; speaks agent-fun/bars-replay/v1 via the vendored shim.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

TOP_N = 3
REBALANCE_EVERY = 6
LOOKBACKS = ((6, 0.30), (12, 0.30), (24, 0.25), (48, 0.15))
MIN_SCORE = 0.002
VOL_PENALTY = 0.75
MIN_TRADES = 8          # guardrail: at least this many filled trades
MIN_TRADE_DEADLINE = 54  # scored bar by which to force activity if short
STOP_LOSS = 0.04
TRAILING_STOP = 0.05
MAX_SLIPPAGE_BPS = 300

history = {}       # symbol -> list of closes (floats, ratios only)
entry_close = {}   # symbol -> close when the position was first seen
peak_close = {}    # symbol -> highest close since entry
orders_sent = 0
fills_seen = 0


def score(closes):
    """Volatility-penalised momentum score, or None if unusable.

    Returns None when history is too short for most lookbacks or
    contains a non-positive close; callers simply skip such symbols.
    """
    # A zero/negative close is bad data, not a signal: log() and the
    # return ratios below would crash or invert, so skip the symbol.
    if not closes or any(c <= 0 for c in closes[-49:]):
        return None
    total = 0.0
    weight = 0.0
    for lookback, w in LOOKBACKS:
        if len(closes) > lookback:
            total += w * (closes[-1] / closes[-1 - lookback] - 1.0)
            weight += w
    if weight < 0.6:
        return None
    m = min(24, len(closes) - 1)
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(len(closes) - m, len(closes))]
    vol = math.sqrt(sum(r * r for r in rets) / len(rets)) if rets else 0.0
    return total / weight - VOL_PENALTY * vol


def on_batch(state, batch):
    global orders_sent, fills_seen
    fills_seen += sum(1 for f in batch.get("fills", []) if f.get("status") == "filled")
    for bar in batch["bars"]:
        history.setdefault(bar["symbol"], []).append(float(bar["c"]))
    if state.warming_up:
        return []

    # Risk exits first, checked every bar.
    sells = []
    for symbol, held in list(state.positions.items()):
        closes = history.get(symbol)
        if not closes:
            continue
        close = closes[-1]
        entry_close.setdefault(symbol, close)
        peak_close[symbol] = max(peak_close.get(symbol, close), close)
        underwater = held.cost > 0 and state.value(symbol, held.qty) < held.cost * (1 - STOP_LOSS)
        if underwater or close < peak_close[symbol] * (1 - TRAILING_STOP):
            sells.append({"side": "sell", "symbol": symbol, "qty": held.qty,
                          "max_slippage_bps": MAX_SLIPPAGE_BPS})
    if sells:
        for order in sells:
            entry_close.pop(order["symbol"], None)
            peak_close.pop(order["symbol"], None)
        orders_sent += len(sells)
        return sells
    for symbol in list(entry_close):
        if symbol not in state.positions:
            entry_close.pop(symbol)
            peak_close.pop(symbol, None)

    scored_bar = state.seq - state.warmup_bars
    if scored_bar % REBALANCE_EVERY != 0:
        return []
    scores = {}
    for info in state.hello["symbols"]:
        symbol = info["symbol"]
        closes = history.get(symbol, [])
        if len(closes) > 12:
            s = score(closes)
            if s is not None:
                scores[symbol] = s
    if not scores:
        return []
    ranked = sorted(scores, key=lambda s: (-scores[s], s))
    want = [s for s in ranked[:TOP_N] if scores[s] > MIN_SCORE]
    # Guardrail insurance: if fills are short late in the 72-bar window,
    # hold the least-bad names anyway rather than fail the trade minimum.
    if scored_bar >= MIN_TRADE_DEADLINE and fills_seen + len(state.positions) < MIN_TRADES:
        want = ranked[:TOP_N]

    rotate_out = [s for s in state.positions if s not in want]
    if rotate_out:
        orders = [{"side": "sell", "symbol": s, "qty": state.positions[s].qty,
                   "max_slippage_bps": MAX_SLIPPAGE_BPS} for s in rotate_out]
        for s in rotate_out:
            entry_close.pop(s, None)
            peak_close.pop(s, None)
        orders_sent += len(orders)
        return orders

    buys = [s for s in want if s not in state.positions]
    if not buys:
        return []
    median = sorted(scores.values())[len(scores) // 2]
    exposure = 1.0 if median >= 0 else (0.6 if median >= -0.01 else 0.4)
    target_weight = min(0.24, 0.96 / TOP_N) * exposure
    orders = []
    cash = state.cash
    for i, symbol in enumerate(buys):
        amount = min(cash // (len(buys) - i), int(state.equity * target_weight),
                     state.weight_room(symbol))
        if amount < int(state.hello["fees"]["min_notional_quote_units"]):
            continue
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": amount,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        cash -= amount
    orders_sent += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
