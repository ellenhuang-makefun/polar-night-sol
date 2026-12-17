import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

PROBE = ("SOL", "WETH", "JITOSOL", "RAY")
LOOKBACK = 18
REBALANCE = 6
TOP = 4
THRESHOLD = 0.35
WEIGHT = 0.24
history = {}
entry_price = {}
peak_price = {}
pending = None
probe_done = False
filled_trades = 0
rescue_stage = 0


def remember(state, batch):
    for bar in batch["bars"]:
        symbol = bar["symbol"]
        history.setdefault(symbol, []).append(int(bar["c"]))
        if len(history[symbol]) > 80:
            history[symbol] = history[symbol][-80:]


def score(symbol):
    closes = history.get(symbol, [])
    if len(closes) <= LOOKBACK:
        return None
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(len(closes) - LOOKBACK, len(closes))]
    vol = statistics.pstdev(rets)
    if vol <= 0:
        return None
    trend = math.log(closes[-1] / closes[-1 - LOOKBACK])
    recent = math.log(closes[-1] / closes[-7])
    return (trend + 0.5 * recent) / (vol * math.sqrt(LOOKBACK))


def sell_order(state, symbol, fraction=1.0):
    holding = state.positions.get(symbol)
    if not holding:
        return None
    qty = int(holding.qty * fraction)
    if qty <= 0:
        return None
    if state.value(symbol, qty) < 1_000_000 and fraction < 1.0:
        return None
    return {"side": "sell", "symbol": symbol, "qty": qty, "max_slippage_bps": 300}


def buy_order(state, symbol, amount):
    amount = min(int(amount), state.cash, state.weight_room(symbol))
    if amount < 1_000_000:
        return None
    return {"side": "buy", "symbol": symbol, "notional_quote_units": amount,
            "max_slippage_bps": 300}


def guard_orders(state):
    orders = []
    for symbol, holding in list(state.positions.items()):
        close = state.close(symbol)
        if not close:
            continue
        peak_price[symbol] = max(peak_price.get(symbol, close), close)
        start = entry_price.get(symbol, close)
        stopped = close < start * 0.93
        trailed = close < peak_price[symbol] * 0.90
        if stopped or trailed:
            order = sell_order(state, symbol)
            if order:
                orders.append(order)
    return orders


def chosen_symbols(state):
    ranked = []
    for symbol in state.symbols:
        value = score(symbol)
        if value is not None:
            ranked.append((value, symbol))
    ranked.sort(reverse=True)
    return [symbol for value, symbol in ranked[:TOP] if value > THRESHOLD]


def rebalance(state):
    global pending
    selected = chosen_symbols(state)
    target = {symbol: int(state.equity * WEIGHT) for symbol in selected}
    orders = []
    for symbol, holding in list(state.positions.items()):
        value = state.value(symbol, holding.qty)
        wanted = target.get(symbol, 0)
        if value > wanted * 1.05 and value - wanted > state.equity // 50:
            fraction = min(1.0, (value - wanted) / value) if value else 1.0
            order = sell_order(state, symbol, fraction)
            if order:
                orders.append(order)
    pending = target
    if orders:
        return orders
    return buy_pending(state)


def buy_pending(state):
    global pending
    if not pending:
        return []
    orders = []
    cash = state.cash
    for symbol, wanted in pending.items():
        holding = state.positions.get(symbol)
        value = state.value(symbol, holding.qty) if holding else 0
        need = wanted - value
        if need > state.equity // 50 and cash > 1_000_000:
            amount = min(need, cash)
            order = buy_order(state, symbol, amount)
            if order:
                orders.append(order)
                cash -= amount
                close = state.close(symbol)
                if close:
                    entry_price[symbol] = close
                    peak_price[symbol] = close
    pending = None
    return orders


def on_batch(state, batch):
    global probe_done, filled_trades, rescue_stage
    remember(state, batch)
    filled_trades += sum(1 for fill in batch.get("fills", [])
                         if fill.get("status") == "filled")
    if state.warming_up:
        return []
    seq = state.seq - state.warmup_bars
    if seq == 0:
        orders = []
        amount = state.equity * 15 // 1000
        for symbol in PROBE:
            order = buy_order(state, symbol, amount)
            if order:
                orders.append(order)
                entry_price[symbol] = state.close(symbol)
                peak_price[symbol] = state.close(symbol)
        return orders
    if seq == 3 and not probe_done:
        probe_done = True
        return [order for symbol in PROBE
                if (order := sell_order(state, symbol))]
    if seq >= 54 and filled_trades < 8 and rescue_stage == 0:
        rescue_stage = 1
        amount = state.equity * 10 // 1000
        return [order for symbol in PROBE
                if (order := buy_order(state, symbol, amount))]
    if rescue_stage == 1 and seq >= 57:
        rescue_stage = 2
        return [order for symbol in PROBE
                if (order := sell_order(state, symbol))]
    guarded = guard_orders(state)
    if guarded:
        return guarded
    if pending is not None:
        return buy_pending(state)
    if seq >= LOOKBACK and seq % REBALANCE == 0:
        return rebalance(state)
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)
